# Dry run on every write tool: design

Branch: `feature/dry-run`, from `master` at `2c9a0b6`.

## Why

The write-safety PR left one question open: should deletes and activations need
a second, confirming call? The owner chose to match Meta's official server: no
forced confirmation. Instead every tool that changes something gets an optional
rehearsal, so a caller who wants to look first can.

Of the 63 tools that read-only mode blocks, 18 already have a rehearsal option
(`dry_run` or `validate_only`). The other 45 are:

- **Left out (3):** `exchange_code_for_token`, `generate_system_user_token`,
  `refresh_to_long_lived_token`. They change no ad object.
- **Get `dry_run` (42):**
  - `execution.py` (10): `delete_ad`, `delete_adset`, `set_ad_status`,
    `set_adset_status`, `set_campaign_status`, `update_adset_bid_amount`,
    `update_adset_bid_strategy`, `update_adset_budget`,
    `update_campaign_bid_strategy`, `update_campaign_budget`
  - `campaigns.py` (2): `delete_campaign`, `update_campaign`
  - `creatives.py` (6): `create_ad_creative`, `delete_creative`, `setup_ab_test`,
    `update_ad_creative`, `update_creative`, `upload_creative_asset`
  - `audiences.py` (6): `add_audience_users`, `create_custom_audience`,
    `create_lookalike_audience`, `delete_audience`, `remove_audience_users`,
    `update_custom_audience`
  - `catalogs.py` (8): `create_catalog`, `create_catalog_product`,
    `create_product_set`, `delete_catalog_product`, `delete_product_set`,
    `update_catalog`, `update_catalog_product`, `update_product_set`
  - `catalog_feeds.py` (7): `connect_catalog_event_source`, `create_feed_rule`,
    `create_product_feed`, `delete_feed_rule`, `delete_product_feed`,
    `disconnect_catalog_event_source`, `update_product_feed`
  - `experiments.py` (3): `cancel_ad_study`, `create_lift_study`,
    `update_ad_study`

The 18 tools that already have a rehearsal option keep their behaviour and their
response shape exactly.

## Rules for every part

- Graph API calls stay in `meta_ads_mcp/graph_api.py`. Tools return dicts and
  lists. Ids are strings.
- Purely additive. `dry_run` is a new optional parameter, last in each
  signature, default `False`. With `dry_run` false or absent, every tool does
  exactly what it does on `master`: same requests, same response. No entry in
  `tests/fixtures/intentional_contract_changes.json` should be needed; if one
  seems needed, stop and report instead.
- No code calls Meta during tests. No test reads a token. Any script or test
  that imports the server blocks outgoing HTTP first.
- The repository is public: no account ids, business ids, names or spend figures
  in code, tests, fixtures or documents.
- `uv run --extra dev pytest -q` passes in full before a part is reported done
  (9,752 passed, 32 skipped at the start of this branch).

## How it works: one guard, not 42 edits

Every request this server sends to Meta goes through one function,
`GraphAPIClient.request`. The rehearsal is enforced there.

A new module, `meta_ads_mcp/rehearsal.py`, holds:

- **A rehearsal state** kept in a `contextvars.ContextVar`, so it belongs to one
  call and cannot leak into another call running at the same time. It records
  every change request that was stopped, and anything a tool attaches.
- **The guard**, called at the top of `GraphAPIClient.request` before a token is
  resolved or anything is encoded. While a rehearsal is on, a request whose
  method is not `GET` is recorded (method, endpoint, `params`, `data` as the
  tool passed them, file names and sizes but never file contents, and the host
  when it is not the default) and then stopped by raising `RehearsalStop`. `GET`
  requests go through, so a rehearsal still makes the reads the tool needs to
  build its request (an account currency, a stored value).
- **`RehearsalStop`**, a subclass of `BaseException`, not of `Exception`. A tool
  that catches `Exception` around a write (to add context, or to fall back to
  another route) must not take a rehearsal for a failure. It is never shown to a
  caller.
- **`rehearsable`**, a decorator placed directly under `@mcp_server.tool()` (or
  under the tool's existing secrets decorator; see Secrets). It reads `dry_run`
  from the call. False: it calls the tool and does nothing else, with no
  rehearsal state set. True: it turns the rehearsal on, runs the tool, turns it
  off in a `finally`, and builds the response from what the guard recorded.
- **`attach(**fields)`** and **`rehearsing()`**, for a tool to add what it read
  to the response. `attach` does nothing when no rehearsal is on.

The response is built from the record, not from whether `RehearsalStop` reached
the decorator. If a tool swallowed the stop and went on, every later change
request was stopped and recorded too, and the response lists them all.

### What a rehearsal returns

```
{
  "ok": true,
  "action": "<tool name>",
  "dry_run": true,
  "sent": false,
  "would_send": {"method": "POST", "path": "<endpoint>", "data": {...}},
  "previous": {...},            # only where the tool attaches it
  "later_requests": "...",      # only on tools that send more than one change
  "message": "Nothing was changed. would_send is the first change request <tool> would send for these arguments."
}
```

- `would_send` has the keys the existing dry runs use: `method`, `path`, `data`.
  `params` is added only when the request has any; `files` (names and sizes)
  only when it has any; `host` only when it is not the default Graph host.
- `data` is what the tool passed to `request`, before form encoding, as the
  existing dry runs show it. It never holds the access token or
  `appsecret_proof`, because the guard runs before either exists.
- When more than one change request was recorded, `would_send` is the first and
  `requests` lists all of them in order (at most 20, with `requests_total` when
  there were more).
- **A tool that raises before any change request** (an invalid argument, an
  object Meta cannot read) raises the same error under `dry_run`. That is
  useful: the rehearsal says the real call would be refused.
- **A tool that finishes without attempting any change request** (it found
  nothing to send) returns its own response with `dry_run: true` and
  `sent: false` added, and `would_send: null`.

### Tools that send more than one change request

`RehearsalStop` ends the tool at its first change request, so a second request
that depends on the first answer (create, then rename the new object) is never
built. For each such tool the decorator takes one plain sentence,
`later_requests="..."`, saying what follows. The implementer finds these by
reading each tool; the sentence must be true for every argument combination or
say when it applies.

### What the tool read (`previous`)

- **Status tools** already read the object before changing it. They attach that
  read as `previous`, so a rehearsal shows the current status next to the one
  that would be set.
- **Update tools** that already read stored values before writing attach them as
  `previous` in the form their real response uses.
- **Five delete tools** (`delete_ad`, `delete_adset`, `delete_campaign`,
  `delete_creative`, `delete_audience`) read nothing today. Under a rehearsal
  only, each reads the object first and attaches it as `previous`, so the caller
  sees the name and state of what would be deleted. The fields are a short
  subset (id, name, the object's status fields, the parent id where the matching
  read has one) of the fields the matching `get_` tool already requests by
  default, because those are known to be accepted by Meta. The real delete still
  makes no read. If that read fails, the rehearsal raises its error.
- **The other four delete tools** (`delete_catalog_product`,
  `delete_product_set`, `delete_product_feed`, `delete_feed_rule`) already read
  the object before deleting it; they attach that read. `delete_feed_rule` also
  attaches a `warning`, because Meta's live API has answered that this delete is
  retired and a rehearsal cannot find that out.
- Tools attach, next to `previous`, the fields their real response uses to
  qualify it (for example `previous_unavailable`).
- **Units.** An amount shown the way Meta takes it, and not the way a person
  would write it, comes with a note in `money_units`. `previous` shows budgets,
  bids and spend caps in major units, as the real response does, while
  `would_send` is the request itself, usually in hundredths. Without the note, a
  budget cut from 50.0 to 12.50 shows `1250` beside `50.0` and reads as a raise.
  Prices in a product set filter are in hundredths on both sides. The check every
  rehearsal test goes through looks for budgets, bids, spend caps and prices and
  fails when the note is missing. Thresholds in an audience rule are left alone:
  Meta reads `1000` there as 1,000, and so does a person.
- **Notes shared with the real answer** are worded so that they are true of
  both. They say what the update does, never that it was sent or what it did.
- The five deletes that read only under a rehearsal refuse an answer that names
  a different object, because a person approves the delete on what it shows.
- No other new reads are added.

### Secrets and customer data

- `catalog_feeds.py` tools carry `@_secrets_masked`; `rehearsable` goes under
  it, so a feed password in `would_send` is masked the way it is in every other
  response of those tools. A test proves a feed password and the password of a
  URL login never appear in a rehearsal. A feed username is shown, as it is in
  the real responses of those tools.
- `add_audience_users` and `remove_audience_users` send hashed customer rows.
  `would_send.data` for these must not echo the rows: it shows the schema, the
  number of rows in the batch, and the session fields, and `later_requests` says
  how many batches the upload would take. The decorator takes an optional
  `show=` function for this, applied to each recorded request before it is
  returned. The same hook is used wherever an existing tool's response already
  hides part of what it sends.
- Tools with `@keeps_call_secrets` or `@_register_customer_upload_tool` keep
  those decorators working: the implementer reads each and places `rehearsable`
  so that neither the argument-privacy layer nor error scrubbing changes.

### What a rehearsal refuses, hides and shows

- **A rehearsal option inside `params` is refused.** `dry_run` or
  `validate_only` as a key of a tool's `params` map would be sent on to Meta as
  a field and the change would be real. `rehearsable` refuses it on the 42
  tools (whatever `dry_run` itself says), and `merge_graph_payload` refuses it
  for every tool that merges `params` into a Graph request, the 18 older tools
  included. `create_feed_rule` is exempt (`params_are_data=True`): its `params`
  is a map of the caller's own data keys. This is a declared contract change.
- **Authentication fields are not shown back.** The value of `access_token`,
  `appsecret_proof` or `client_secret` among a recorded request's own fields
  (the top level of its `data` or `params`, where Meta reads them) is replaced
  before the request is recorded. Deeper down the same name is the caller's
  data, such as a value in a feed rule's mapping, and is shown as it would be
  sent. The real request is unchanged.
- **Text is never rewritten.** A web address is the caller's own argument and
  already appears in the tool call; a rehearsal shows it whole, query included,
  as the 12 older dry runs do. Hiding `access_token=...` and the like inside
  text is not done: it changes ordinary ad copy (a rehearsal that shows
  something other than what would be sent), cannot follow every layer of
  encoding, and removes the `@` that the feed tools' own password masking looks
  for.
- **The tests' check that only `graph_api.py` can send a request** works from an
  approved list of imports, limits the client parts of approved libraries, and
  refuses raw connection functions by name. It exists to catch a new tool
  written the ordinary way with an HTTP library of its own. It is not a proof
  that no code can send: the guarantee that a rehearsal sends nothing comes
  from the per-tool tests, which run every guarded tool against the HTTP layer.

A rehearsal answer that is too large is saved to the export folder like any
other large answer. That is the behaviour of every tool and is not a change at
Meta, so it is left as it is and documented.

### What does not change

- **Read-only mode** still blocks every write tool, including a call with
  `dry_run=true`. This matches the 18 tools that already have a rehearsal
  option.
- **Tool markings** are unchanged. A hint describes the worst a tool can do.
- **The id check** and every other check run before a rehearsal as they do
  before a real call.

## Tests

1. **Coverage rule.** Every tool the read-only gate blocks has `dry_run` or
   `validate_only` in its input schema, except the three token tools, which are
   named in the test with the reason. A new write tool with neither fails the
   suite.
2. **Nothing leaves.** For each of the 42 tools, with `dry_run=true` and
   ordinary valid arguments, no request with a method other than `GET` reaches
   the HTTP layer. This is asserted at the HTTP layer (`httpx`), below the
   guard, so it would catch a write that did not go through
   `GraphAPIClient.request`.
3. **The rehearsal is truthful.** For each of the 42 tools, the same arguments
   are run twice against the same canned answers: once for real, once with
   `dry_run=true`. `would_send` (method, path, data) equals the first change
   request the real run passed to `GraphAPIClient.request`. For tools with
   `show=`, the comparison is against `show` applied to the real request.
4. **Off means off.** With `dry_run` false or absent, the requests and the
   response of each of the 42 tools are identical to `master`'s (the existing
   tests cover most of this; the test above's real run covers the rest).
5. **The guard.** `RehearsalStop` passes through `except Exception`; a tool that
   swallows it still returns the rehearsal and every later change request is
   stopped; two calls running at once, one rehearsal and one real, do not affect
   each other; the state is cleared after a call that raises; `GET` goes
   through; a non-`GET` to another host is stopped.
6. **Errors.** A tool that raises before its change request raises the same
   error with `dry_run=true`.
7. **Through the server.** A rehearsal called through an MCP client, directly
   and through `call_tool`, returns the same response; in read-only mode it is
   refused as blocked.
8. **Secrets.** No rehearsal response holds the access token, `appsecret_proof`,
   a feed password, or a customer row.

## Documents

- Each of the 42 tool descriptions gains one sentence in the wording the
  existing tools use: "dry_run returns what would be sent and sends nothing."
  The delete tools say instead: "dry_run reads the object and deletes nothing."
- `docs/reference.md` gains a short section, "Rehearsing a change", listing
  which option each write tool has (`dry_run` or `validate_only`), what a
  rehearsal returns, and that a rehearsal still makes reads.
- `get_capabilities` and `list_mutation_tools` text that mentions `dry_run` on
  particular tools is brought up to date.

## Not in this PR

A forced confirmation step; allowing rehearsals in read-only mode; changing the
18 existing rehearsal options; counting what a delete would cascade to; the
remaining items of the 2026-11-13 documentation comparison.
