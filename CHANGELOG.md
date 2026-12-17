# Changelog

## [Unreleased]

## [0.10.1] — unreleased

Patch. No migration of this package. Privacy fix to 0.10.0's write-time
de-duplication; the wire and the receipt are unchanged.

### Fixed

- **The claim table never holds an identifier in clear.** 0.10.0 stored the
  de-duplication key as `a<len>:<anon id>:<event id>` /
  `s<len>:<session id>:<event id>` in stapel-core's `EventIdClaim` table
  (only keys over 255 characters were hashed). Erasure does not touch that
  table, so after `erase_account` / `erase_anonymous` the ids of the erased
  subject stayed there for up to `CLAIM_RETENTION_DAYS` (7 days). The key is
  now always `h:` + the SHA-256 hex of the same length-prefixed composition
  (server ids, `g:<id>`, are hashed too: one code path). The dashboard's
  read-time pass uses the same `ingest.dedupe_key`, so it still collapses
  stored rows. Tests: no raw id in the table after ingest, and after
  `erase_account`.

### Upgrade

- A re-send of an event claimed by 0.10.0 is still a duplicate: for this
  transition the ingest also looks up the old key (one read-only query per
  batch; `TRANSITION(0.11.0)`, removed in 0.11.0).
- Old rows hold ids in clear until they age out (7 days).
  `analytics.W019` warns while they exist; run
  `manage.py analytics_purge_clear_claims` (`--dry-run` counts) to delete
  them now. Idempotent. A re-send of such an event during the rest of its
  window is then stored once more. The command goes through core's
  `EventIdClaim` model, not raw SQL, because core's `prune_claims` takes only
  a cutoff for every stream.

## [0.10.0] — 2026-12-17

Minor: the ingest receipt gains fields and re-sent events are no longer
stored; both change what a client and the dashboard observe, which is a
minor under this repo's pre-1.0 semver (a patch here is a fix with no new
surface). No migration of this package. Requires stapel-core 0.107.0
(was 0.99.3): the release that ships `eventstore.append_unique` and its claim
table.

### Added

- **Write-time de-duplication of re-sent events** (`DEDUPE_EVENT_IDS`,
  default on, env `DEDUPE_EVENT_IDS`). An event the stream already holds —
  same source, same emitter (anon id, else session id), same id — is not
  stored again. Client ids are unique per installation only (the native
  hub mints `<ms>-<seq>`), so the emitter is part of the key; an event with
  an id but neither anon nor session id is not de-duplicated. A key past
  255 characters is hashed, never truncated. The answer stays 202; the
  receipt gains `duplicate` (count) and `duplicates` (`[{index, name}]`),
  and `accepted` counts the events stored now. A duplicate is not a
  refusal: it is not in `rejected`, not in the refusal counters, and not
  fanned out (the claim and the emit share the ingest transaction). The
  same id from another source is another event; events without an id are
  stored as before; the legacy `api/events` alias is the same view. On a
  stapel-core without `eventstore.append_unique`, or with the setting off,
  every copy is stored exactly as in 0.9.
- **Duplicate counter and tile.** Dropped re-sends are counted per source in
  `INGEST_STATS_STREAM` as `{"source", "kind": "duplicate", "count"}` rows
  (same timer and bounds as the refusal counters, never summed with them);
  the dashboard shows them as "Re-sent events dropped at ingest" next to
  "Duplicate event ids", which keeps de-duplicating rows stored before the
  upgrade at read time.
- **Server ids.** `track(event_id=…)` and the comm function's `event_id`
  take a globally unique id of the fact; the comm bridge passes the
  originating outbox event id, so a redelivered bridged action is stored
  once. `track()` returns `duplicate` too.
- **`analytics.W018`**: de-duplication is on and core's claim migration is
  not applied. The ingest then appends without de-duplication (one error
  log per process) instead of answering 500.
- **`analytics.W017`**: de-duplication is on and
  `STAPEL_EVENTSTORE["CLAIM_RETENTION_DAYS"]` is shorter than
  `MAX_EVENT_AGE_SECONDS`.
- `docs/schema.json` / `docs/schema.v2.json`: `IngestReceipt.duplicate`,
  `IngestReceipt.duplicates`. The `@stapel/analytics` web client reads any
  2xx as delivered; the native collector decodes with `WireJson`
  (`ignoreUnknownKeys = true`), so the new fields are ignored there: no
  client release is needed.

### Changed

- **Events that carry an id are written before the 202** while
  de-duplication is active (their claim and their row commit together, so a
  worker killed before the commit leaves neither and the client's re-send
  is stored). Keyless events keep the buffered path and its
  `FLUSH_TIMER_SECONDS` loss window.
- **The core floor is `stapel-core>=0.107.0,<1.0`** (was 0.99.3), so
  de-duplication works for every install; the feature check stays as a
  safety for an environment that pins an older core anyway (every copy is
  then stored, as in 0.9).
- **`analytics.W010` and `analytics.W016` are quiet when no URL routes to
  the collector** (`IngestView` not mounted: a feed-only service, a service
  that records only server-side `track()` calls). Detected by walking the
  URLconf, so a host prefix or namespace is still seen.

### Fixed

- **The dashboard's read-time duplicate pass undercounted across
  installations**: it collapsed rows by `(source, event_id)`, so two
  devices that minted the same id counted once. It now uses the write-time
  key (source, emitter, id).
- **An event id longer than `MAX_ID_LENGTH` is refused (`id_too_long`)**
  instead of cut: two ids sharing their first 128 characters became one.
- **A re-send racing the first copy under REPEATABLE READ / SERIALIZABLE
  no longer answers 500.** The claim then fails with a serialization
  failure (SQLSTATE 40001) instead of seeing the conflict; the ingest
  transaction is run once more and the re-send is answered as duplicates.
  Retried only when the ingest owns the transaction and only for a failure
  of the claim; inside a caller's transaction the error is the caller's.
- **The wheel no longer ships `stapel_analytics/conftest.py`.** The repo
  root is the package, so the test harness was installed as a module; it
  moved to `tests/conftest.py`, which is not packaged.

### Upgrade notes

- **Order:** upgrade stapel-core to 0.107 (the new floor) and apply its
  migrations (`stapel_eventstore.0002`) with or before this release, and
  schedule core's `sweep_eventstore` (it prunes the claims; unscheduled,
  the claim table grows without bound). Deployed before the migration,
  ingest falls back to a plain append without de-duplication and logs an
  error once per process; `analytics.W018` says so at boot.
- **The receipt changes:** it gains `duplicate` (count) and `duplicates`
  (`[{index, name}]`), and `accepted` counts only the events stored now — a
  re-sent event is no longer in it. The status stays 202.
- **De-duplication is on by default** (`DEDUPE_EVENT_IDS`). The key is
  scoped per emitter: the anon id, else the session id; an event with
  neither is never de-duplicated, and neither is an event without an id.
- **An id longer than `MAX_ID_LENGTH` is rejected as `id_too_long`**, not
  truncated; a client that sent longer ids sees them in `rejected`.
- Rows stored twice before the upgrade stay until retention removes them
  (no backfill); the dashboard's read-time pass still skips them.

## [0.9.0] — 2026-12-17

Minor. One migration, `analytics.0007`: a proxy model (no table) that creates
the permission `analytics.view_analyticsdashboard`. Requires stapel-core
0.99.3 (unchanged).

### Upgrade notes

- **New `check --deploy` warning `analytics.W016`** (`REQUIRE_WRITE_KEY` off).
  A deployment that runs `manage.py check --deploy --fail-level WARNING`
  fails after the upgrade until it gives each client a write key and sets
  `REQUIRE_WRITE_KEY = True` (or declares the `prototype` posture stage).
- **The PII guard now judges labels** (MODULE.md §7). Under the default
  `PII_MODE = "reject"` an event whose name, page name or per-event
  `source` contains an email, is phone-shaped, or holds a run of 10+ digits
  in one segment (`/users/89991234567`, `user_89991234567`) is refused:
  the receipt lists it with reason `pii` and detail `name` / `source` (the
  name is not echoed), and the dashboard's "Rejected by reason" table counts
  it. A client that sends concrete paths with long numeric ids must send
  route patterns (`/users/:id`), which was already the contract.
- **Batch context is redacted, not refused.** A PII-shaped `context` value
  becomes `[redacted]` and the events are accepted; the batch is counted
  under the reason `pii_context`. Numeric builds in `app_version` /
  `os_version` / `sdk` (`20241215`, `1234567`) are versions and pass
  unchanged.
- **The ingest throttle is added to the host's throttles**, not instead of
  them: a host with `DEFAULT_THROTTLE_CLASSES` keeps them on the ingest
  view, and `INGEST_THROTTLE_RATE` adds one more.
- Use a shared cache (not `LocMemCache`) for the throttle and the dashboard
  cache, and behind a proxy make it OVERWRITE the trusted client-IP header
  (MODULE.md §11, "Ingest visibility").

### Added — the admin dashboard (MODULE.md §11)

- A Django admin page at `admin/analytics/analyticsdashboard/` for active
  staff holding `analytics.view_analyticsdashboard` (superusers implicitly).
  Server-rendered, inline SVG charts, no JavaScript, no external asset,
  light and dark admin themes, English strings with a `ru` catalog
  (`locale/`, new). Never grant the permission to a tenant-level role.
- Tiles over today / 7 / 30 days in the project time zone: ingestion health
  (last event and last-hour count per source, unregistered names, refusals
  by reason, duplicate event ids), events per day, users / devices /
  sessions per day, top events, top pages, clients (source x platform x app
  version), and a 2-5 step funnel per subject with "save" into the existing
  `Funnel` table (needs `analytics.add_funnel`). Aggregates only.
- One bounded pass per render: newest-first walk of the window, capped at
  `DASHBOARD_MAX_EVENTS` (200 000) with a "window truncated" banner, dedupe
  by `(source, event_id)` at read time, cached `DASHBOARD_CACHE_SECONDS`
  (300) per window + funnel, `?refresh=1` to recompute. No index added: the
  event-store table is stapel-core's.
- Measured on PostgreSQL 16, synthetic rows spread over 30 days, uncached
  `compute()` (median): 50k rows in the store: 7 d 0.11 s, 30 d (49k rows
  read) 0.7 s; 200k: 7 d (44k) 0.45 s, 30 d (198k) 2.2-2.5 s; 1M: today
  (21k) 0.2 s, 7 d capped at 200k 2.1 s, 30 d capped at 200k 2.2 s
  (uncapped: 988k rows, 13 s). About 11 microseconds per row.
- The cache key carries the active time zone and the package version; a
  cache miss is single-flight per process (one compute per key, concurrent
  requests wait for it). The "window truncated" banner shows only when rows
  were left out (the walk reads one row past the cap).
- A funnel can be saved under any name: the name is the title, the slug is
  ASCII (a name with non-ASCII characters gets its ASCII part plus a short
  hash, `funnel-<hash>` when nothing ASCII is left).
- Stated on the page and in MODULE.md: funnel subjects are not stitched
  (anonymous then signed-in reads as not converting), counts are not
  suppressed at n = 1, no tenant filter. Not delivered vs the plan: source
  filter, custom range, stacked per-source bars, comparison for saved
  funnels.
- Settings: `DASHBOARD_ENABLED` (True), `DASHBOARD_MAX_EVENTS` (200000),
  `DASHBOARD_PAGE_SIZE` (5000), `DASHBOARD_CACHE_SECONDS` (300),
  `DASHBOARD_TOP_N` (20).

### Added — ingest visibility

- Refusal counters: every refused event and refused request is counted as
  `(source, reason, count)` in the stream `INGEST_STATS_STREAM`
  (`"analytics.ingest"`). No payload, IP, user agent or subject id. Purged
  with `RETENTION_DAYS`. Never written on the request path (also under
  `BUFFER_SYNC`): their own timer writes at most one row per
  (source, reason) per `FLUSH_TIMER_SECONDS` per process (5 s when that is
  0), and flushes the event store's buffer after appending them, so
  without `BUFFER_SYNC` they still reach the table within one interval.
  Unconfigured sources count as `unknown`, at most 64 keys per window
  (then `("unknown", "overflow")`); a forked child starts with none.
- `INGEST_THROTTLE_RATE` (None = off): a per-client-IP DRF throttle on the
  ingest view (`stapel_analytics.throttle.IngestRateThrottle`), appended to
  the host's `DEFAULT_THROTTLE_CLASSES`; a 429 is counted under the reason
  `rate`.
- `EVENTS_FILES`: a list of catalog paths merged in order after
  `EVENTS_FILE` (which keeps working). `analytics.E002` names each broken file.
- `FLUSH_TIMER_SECONDS` (5.0): a one-shot timer flushes the event-store
  buffer at most this long after a buffered append, so a lone batch no
  longer waits in one worker's memory for its next append. Loss window on a
  killed worker: that interval (zero with `BUFFER_SYNC`).
- `docs/vectors/hash_user_id.json`: golden vectors for `hash_user_id`
  (unsalted and salted), shipped in the wheel for client libraries' tests.

### Added — privacy

- The PII guard runs over event names, page names and per-event sources at
  ingest (reason `pii`, detail `name` / `source`; the receipt does not echo
  a refused name), including per segment (10+ digit runs, phone-shaped
  segments with 10+ digits, `+`-prefixed segments; UUIDs exempt). Batch
  context values are redacted to `[redacted]` and counted as
  `pii_context`, never refused. Version fields accept dotted versions and
  bare build numbers. `privacy.guard_label` /
  `privacy.label_looks_like_pii`.

### Added — checks

- `analytics.W015`: the host set `DASHBOARD_ENABLED` itself and no event is
  declared. With the default value W001 alone reports it (its hint names
  the dashboard).
- `analytics.W016` (`check --deploy`): `REQUIRE_WRITE_KEY` is off; silent
  when it is on or in the `prototype` posture stage. See the upgrade notes.

### Tests and CI

- A PostgreSQL 16 job in CI (`STAPEL_TEST_DB=postgres`, the users app
  migrated rather than synced) runs the whole suite, including the threaded
  timer test that SQLite cannot run.

### Fixed

- `store.iter_events` walked long ranges in quadratic time on PostgreSQL:
  the store's keyset condition is an OR that the planner applies as a filter,
  so page k re-read pages 1..k-1 (one million rows: 64 s). The cursor time is
  now repeated as an inclusive range bound (an index condition); same rows,
  same order, 13 s. Funnel reports and erasure walks benefit too. The
  general fix belongs in stapel-core's `PostgresEventStore.query`.
- `iter_events` takes `reverse`, `page_size` and `stream`; `purge` takes
  `stream`.

## [0.8.4] — 2026-11-20

Patch. No migration. Contract only; the wire is unchanged.

### Fixed — funnel rates are declared as bounded ratios

- `FunnelStep.rate_from_first` / `rate_from_previous` carry `minimum: 0`,
  `maximum: 1` and a description saying they are ratios (step counts never
  grow along a funnel). They were a bare `number/double`, which a client
  generator's money-by-name rule reads as a money amount in a double.

## [0.8.3] — 2026-11-20

Patch. No migration. Requires stapel-core 0.99.3.

### Added — the HTTP contract triad, on contract profile 2

- `make contract` emits `docs/schema.json` (profile 1), `docs/schema.v2.json`
  (contract profile 2: bearer scheme, error codes bound per operation) and
  `docs/flows.json` beside `docs/errors.json`, from a single-module instance
  at `/analytics/api/v1/` (`_codegen.py`, `codegen_urls.py`);
  `make contract-check` (in CI) emits into a temporary directory and diffs.
- The ingest request is typed (`IngestEvent`, `IngestContext`), and binds the
  batch refusals a collector must handle: `error.400.analytics_batch_shape`,
  `error.400.analytics_batch_too_large`, `error.401.analytics_write_key`,
  `error.413.analytics_body_too_large`.
- Gates: `tests/test_contract_profile2.py` (stapel-tools 0.84.0
  `contract_gates`) and `tests/test_contract_wire.py`, which performs every
  JSON operation of the profile-2 schema and validates the body.

### Added — batch-level `context`

- `POST /events` accepts an optional `context` (`platform`, `app_version`,
  `os_version`, `locale`, `sdk`), copied onto every stored event and onto
  `analytics.events.recorded`. Other keys are not stored; a non-object
  `context` refuses the batch with `error.400.analytics_batch_shape`.

### Fixed

- `GET /funnels` was declared as one funnel while it answers an array.
- The conversion feed declared a JSON string; it declares `text/csv`, a
  stable operationId without a dot, and its 404.

## [0.8.2] — 2026-11-20

Patch. No migration, no consumer edit. Requires stapel-core 0.99.2.

- `errors.json` regenerated under stapel-core 0.99 (`error.429.rate_limit`
  text, `param_types`, core's `error.400.too_many_ids`); the committed-shape
  test accepts `param_types` (it failed on the new field). CI's stapel-tools
  floor is 0.84.0.

## [0.8.1] — 2026-11-13

### Added — `docs/capabilities.json`, emitted and drift-gated

The module had no capabilities document, so the fleet's capability index
could not see it. With no OpenAPI triad yet, `_capabilities.py` builds it on
`stapel_tools.surface.build_static_capabilities` (as stapel-core does) and
reads the axes — `REGISTRY_MODE`, `REQUIRE_WRITE_KEY`, `PII_MODE`,
`RETENTION_DAYS`, `FANOUT_ENABLED` — from `conf.DEFAULTS` rather than
retyping them; only prose is curated in `docs/capabilities.meta.json`. The
surface is derived from `services.py` / `privacy.py`. `make contract` /
`make contract-check` and `tests/test_capabilities.py` gate drift (CI now
installs stapel-tools for it); the wheel ships the document.

## [0.8.0] — 2026-10-14

### Changed — the conversion feed names each row by its action, and fails closed

Breaking for a feed whose outbox rows carry a `conversion_action`: they are
served only once that action is in the new map. One migration,
`0006_conversionupload_order_consent`: three added columns and one partial
unique constraint, nothing altered or dropped.

- `CONVERSION_FEED_CONVERSION_NAMES = {<conversion action resource name>:
  <display name>}`. Decided in `feed.feed_rows` on every fetch: a row with a
  conversion action is served only under its mapped name; a row whose action
  is missing is not served (it waits; ERROR with the count on every fetch);
  two entries with one display name (case-insensitive) serve nothing (ERROR).
  `CONVERSION_FEED_CONVERSION_NAME` now names only rows without an action.
- System checks: `analytics.E003` (equal display names, feed on) and
  `analytics.W014` (database check: outbox rows with an unmapped action).
  `analytics.W012` no longer fires when a map is set.
- `FEED_SUPPORTS_ACTION_NAMES = True` in `stapel_analytics.feed`, re-exported
  from `stapel_analytics.conversions`, so a host can refuse to enqueue
  against an older feed.

### Added — order id and consent per conversion

- `ConversionUpload.order_id` (max 64), `ad_user_data` and
  `ad_personalization` (`""` / `GRANTED` / `DENIED`). A non-blank order id
  is unique per conversion action (`anl_conv_order_uniq`).
- `conversions.enqueue(..., order_id="", ad_user_data="",
  ad_personalization="")` (and `enqueue_for_user`). A taken
  `(conversion_action, order_id)` creates nothing and returns
  `(existing_row, False)`; a differing click or time is logged as a WARNING.
  Unknown consent values and order ids over 64 characters raise `ValueError`.
- Feed columns `Order ID`, `Ad User Data`, `Ad Personalization`
  (`Granted` / `Denied`, empty when unset), the click-conversion template's
  spelling. `Conversion Value` stays an empty cell when the row has no value.
- `feed_status()` and `analytics_conversion_feed_status` report the map and
  the rows held back.

### Docs

- The push door (`deliver`) uses the Google Ads API, whose offline-import
  path is being migrated to the Data Manager API
  (support.google.com/google-ads/answer/14274408); the scheduled file import
  is not affected.

## [0.7.1] — 2026-09-17

Patch: delete this module's copies of `gdpr.section.erased` and
`gdpr.owner.alive`.

`stapel-core` owns both facts and has shipped schemas for them since 0.81.0.
These copies validated identically to core's — they differed only in prose —
so nothing was being refused here. They go because identical copies are how
divergent ones start: two sibling modules had already drifted theirs into
pinning `owner` to their own name, which rejects every other owner's receipt
inside the erasure's own transaction, rolling the erasure back while the
orchestrator counts a success.

Floor moves to `stapel-core>=0.81.0`, the release that ships the two schemas.

All notable changes to stapel-analytics are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Pre-1.0 semver: **minor = breaking**, patch = compatible.

## [0.7.0] — 2026-09-14

### Changed — attribution is LAST touch: the click that made the person pay

Minor (pre-1.0: minor = breaking, and the shipped behaviour of every
deployment that captures the cookie changes). One migration,
`0005_userattribution_history`: one added column, nothing altered, nothing
dropped.

0.6.0 stored the FIRST click and never looked again. The record it produced
answers "where did we first meet this person", and that is not the question
Google Ads is asking. The platform is being told which click produced a
payment so that Smart Bidding can fund the ad that closes sales — and for
somebody who landed in July, came back through a September ad and
subscribed that evening, first touch credits July, starves September, and
teaches the bidding model the opposite of what happened.

**The rule.** A stored attribution is now replaced by a **strictly newer**
click, and the record it replaced is kept. Newer means `clicked_at` and
nothing else — never arrival order, which a retry, a second tab and a proxy
each reorder while none of them reorders the clock. Equal is **not** newer:
the cookie rides every request, so a repeat of the same click is the
ordinary case and must not cost a write.

* **`FIRST_TOUCH` now defaults to `False`.** The flag stays, so a host that
  wants the old behaviour is one setting away from it — but a host that
  set `"FIRST_TOUCH": True` **explicitly** keeps first touch and will not
  get this release's behaviour until that line is removed. The default is
  the only thing that moved.
* **Which door a record came through stops being the tiebreaker.** An
  explicit attribution the frontend posted (`source="signup"`, or any
  host's own word) keeps its precedence over the cookie only while it is
  also the newer click. `URL_PARAM` still stands the cookie down, but for
  one request and for a narrower reason: the explicit write is in flight —
  in the view this middleware wraps, or in another service — so there is
  nothing stored yet to compare click times against, and a comparison
  against nothing is how the wide net wins a race it should have had to
  earn. From the next request on the ordinary rule decides.
* **A stored record with no click time** — the ordinary shape of the
  explicit door, which often knows only when the identifier was handed
  over — is beaten by the one comparison that holds without it: a click
  made after that record was *captured*. Anything earlier cannot be ordered
  against it at all and loses. A missing timestamp never decides a winner
  (`attribution.is_newer`, and it is public because a host resolving two
  attribution stores needs the same rule).

### Added — the first touch is kept, not lost

`UserAttribution.history`: a JSON list of the records this account was
attributed to **before** the current one, oldest first, in the shape
`attribution_as_dict` uses (`click_id`, `click_id_type`, `clicked_at`,
`captured_at`, `source`, `expired`). Overwriting is what the ad platform
needs; forgetting is not what reporting needs.

Bounded at `attribution.HISTORY_LIMIT` (10), and the cap **drops from the
middle**: the oldest entry survives however many clicks follow it, because a
plain "keep the last ten" would evict the first touch on the eleventh click
— precisely the entry the column exists to keep. A JSON column rather than a
second table because it is read by whoever reads the row, never queried
across accounts, and bounded; three properties that make a table a join
nobody needed.

`attribution_as_dict` answers one key more (`history`), so the DSAR export
carries it: a superseded click is as much this person's advertising record
as the current one. `erasure.erase_account` already deleted the row and
still does.

### Added — the rule runs on every authenticated request

`AttributionCookieMiddleware` used to be a no-op the moment a row existed.
It now runs the comparison each time, which is what makes "the click that
made the person pay" true for somebody who clicks a second ad while already
signed in. The ordinary case costs one indexed SELECT and no write: the
cookie an account is already attributed to is not newer than itself
(`tests/…::test_a_repeat_of_the_same_cookie_writes_nothing` asserts the row
is not rewritten).

`attribution.record` therefore returns `(row, **written**)` rather than
`(row, created)` — `True` when the row was created **or** replaced.
`attribution.capture` returns the row on both, where it previously returned
one only on the first write. A caller that could only ever see a first write
could not tell an overwrite from a no-op.

### Added — `conversions.enqueue_for_user`

The door a host's payment path should use: it reads the account's attribution
and enqueues the click id **and** the click time stored *now*, which under
last touch is the click that closed the sale. A path that cached an
identifier at registration and enqueued it weeks later reports the wrong one.
Answers `None` when there is no attribution (the ordinary case — most
accounts never came from an ad) or when the identifier is one this feed has
no column for (a `yclid` is a correct record and a Yandex feed is a different
file); neither is an error and neither warns.

### Added — a merged guest carries its attribution onto the survivor

`attribution.merge_accounts`, wired into `actions.handle_user_merged`, so
`user.merged` now moves three things rather than two. The guest half is
frequently the paid one: it is the session that landed on the ad and
enrolled without signing up, and leaving its click on a row keyed to an id
nothing will ever look up again means the survivor pays and the campaign
that bought them is credited with nothing.

Survivor with no attribution: the guest's row moves whole, history included.
Survivor with one: the newer click wins by the same rule, the loser joins the
history, and the guest's own history travels with it — the guest's first
touch is the account's first touch. Idempotent (the guest row is deleted, so
a redelivery answers 0), and its failure is logged rather than raised: a
marketing record must not replay a merge whose other two halves are done.

An anonymous account that **upgrades in place** keeps its user id, so its row
is already the right row and nothing moves —
`tests/…::test_an_upgraded_anonymous_account_keeps_its_row` pins that,
because "nothing happens" is exactly the kind of guarantee that quietly stops
being true.

### Upgrading

* A host that set `"FIRST_TOUCH": True` explicitly **must remove that line**
  to get last touch. The default flip does not reach it.
* A host that resolves between **two** attribution stores (an auth-side
  signup attribution and this cookie row) resolves them in its own code, and
  a resolution that still prefers the explicit door unconditionally is
  first-touch whatever this module stores. Port `attribution.is_newer`
  — MODULE.md follow-up 8.
* Apply `0005_userattribution_history` before the code that reads
  `history`; the column defaults to `[]` so an existing row is a valid row
  with no first touch recorded, which is the honest answer for a click
  captured before this release.

## [0.6.0] — 2026-09-12

### Added — the ad click that produced an account, read off a cookie the server owns

Minor (pre-1.0: minor = breaking, and one shipped behaviour does change —
see *Changed*). One migration, `0004_userattribution`: a new table, nothing
altered, nothing dropped.

Until now a click identifier could only reach this module through the door
the frontend controls: read off the landing URL, posted with a registration.
That path works when the visitor lands and signs up in the same session on
the same device, and it is the narrowest point in the funnel. A visitor who
lands on the marketing site and signs up a week later brings nothing with
them, and the campaign that paid for them is credited with nothing.

`AttributionCookieMiddleware` (`middleware.py`) + `attribution.py` read a
cookie the marketing site leaves on the apex domain instead —
`NAME=base64url({"id": …, "src": "gclid", "ts": <unix seconds>})`,
`HttpOnly`, which is exactly why the decode has to be a server job — and
store one `UserAttribution` row per account: `click_id`, `click_id_type`,
`clicked_at` (the real click time, from `ts`), `captured_at`,
`source="cookie"`, `expired`.

* configured by `STAPEL_ANALYTICS["ATTRIBUTION_COOKIE"]`
  (`NAME`/`FORMAT`/`FIELDS`/`FIRST_TOUCH`/`URL_PARAM`), merged one level deep
  over the shipped defaults. **`NAME` is empty by default and that disables
  capture**: the cookie belongs to the site that writes it.
* the middleware runs **after** the view, so it sees whichever of the
  fleet's two authentication paths resolved the user — a capture in
  `process_request` would find `AnonymousUser` on exactly the doors that
  matter. Mount it after the authentication middleware.
* an **anonymous account** is an account: a guest enrolment can pay, so it is
  attributed.
* **first touch wins.** A stored attribution is never overwritten by a
  cookie, and a request carrying the explicit `URL_PARAM` (the frontend's
  own attribution) stands the cookie down. `FIRST_TOUCH: False` inverts it to
  newest-click-by-`clicked_at`.
* a click already past `GOOGLE_ADS_CONVERSION_WINDOW_DAYS` at capture is
  stored with `expired=True`, not dropped — the conversion path passes
  `clicked_at` on, so the 90-day rule stops being the weaker fallback and
  becomes Google's real one.
* a malformed cookie is **never** an error: dropped and counted
  (`analytics.attribution_cookie.malformed`, labelled by reason; captures
  and expired captures counted too). Nothing a stranger's cookie contains
  can fail a request, and the whole capture is wrapped besides.
* `attribution_for(user)` is the accessor a host's conversion path calls; it
  takes a user object or a bare id.
* the row is personal data from the first release: `erasure.erase_account`
  deletes it (new `attribution` count in the receipt) and the DSAR export
  carries it.
* `analytics.W013` — the cookie is named and the middleware is not mounted,
  which looks exactly like "the marketing site is not setting it".

### Changed — the Google feed filters by click-id type

`feed.feed_rows` now selects only the three identifier kinds this file has
columns for (`gclid`/`gbraid`/`wbraid`). `CLICK_ID_TYPES` in `attribution.py`
is wider — `yclid`, `fbclid`, `ttclid` are stored, because where an account
came from is worth knowing whatever platform sent it — and a row carrying
one of those previously raised `ValueError` inside `row_values` rather than
being skipped. **Follow-up:** a Yandex Direct feed is its own file with its
own columns; it is not a widening of this one.

`erasure.erase_account` / `export_account` answer one key more
(`attribution`), which is why this is a minor rather than a patch.

## [0.5.3] — 2026-09-08

### Fixed — the refusals no view raises answer the fleet envelope

Patch, no API change, no dependency change. One shipped file moves:
`_codegen_settings.py`, which defined **no** `REST_FRAMEWORK` key at all — and
it is the single settings block the whole suite and the management harnesses
run on.

DRF then falls back to `rest_framework.views.exception_handler`, so every
refusal **no view code raises** — 401/403 from authenticators and permission
classes, 404 from `get_object_or_404`, 405/406/415 from dispatch, 429 from a
throttle — answers a bare `{"detail": …}` instead of
`{localizable_error, error, params, error_language}`. A frontend that reads
`localizable_error` finds nothing there.
`stapel_core.error_envelope.W001` (stapel-core 0.61.1) reports it.

`tests/test_api.py::TestEventRegistryEndpoint::test_anonymous_callers_are_refused`
already fired the anonymous GET, but asserted the status code alone — a
reading identical with or without the handler.
`test_the_anonymous_refusal_is_the_fleet_envelope` now asserts the body, and
fails on the previous harness with
`{'detail': 'Authentication credentials were not provided.'}`.

No pre-existing test changed behaviour.

The key is read off `stapel_core.testing.BASE_REST_FRAMEWORK` rather than
re-typed, and it is the only key set — DRF's own defaults stay where the
harness had them, so no permission, renderer or authentication behaviour
changes.

## [0.5.2] — 2026-09-07

Patch. The conversion feed accepts HTTP Basic auth, which is the only
credential Google's data manager can send.

### The gap

The feed shipped with two doors — `Authorization: Bearer` and `?token=`.
Google Ads Data Manager's «HTTPS → Conversions → offline import» connector
offers exactly three fields: URL, username, password. No bearer, no custom
header. So a host wiring the connector had one option, the token in the
URL — the door `feed.py` itself calls the weakest, because a URL lands in
access logs and referrers. And a refusal was a bare 403: no
`WWW-Authenticate`, so a fetcher that waits to be challenged before
sending its password was never going to send it.

### Changed

- **`Authorization: Basic base64(user:password)`** opens the feed when the
  password matches `CONVERSION_FEED_TOKEN` (constant time). The username
  is ignored — any username works — unless the new
  **`CONVERSION_FEED_USERNAME`** pins it. `Bearer`/`Token` and `?token=`
  keep working. **A host whose fetcher can send a password must not put
  the token in the URL.**
- **A missing or wrong credential answers 401**, not 403, and carries
  `WWW-Authenticate: Basic realm="conversions feed"`. The error key moves
  with the status: **`error.401.analytics_feed_token`** replaces
  `error.403.analytics_feed_token` in the registry (`docs/errors.json`) and
  both catalogs. A disabled feed still 404s.
- **Every fetch attempt is logged at INFO** by `stapel_analytics.feed`:
  scheme (`basic`/`bearer`/`query`/`none`), status, rows served, remote
  address and user-agent — never the credential. A host watches for the
  first `status=200` from the connector's user-agent to flip its purchase
  goal to secondary; a stream of `status=401` is a misconfigured connector
  seen in the same place.

### Added

- `feed.presented_credential` / `feed.Credential` (scheme, token, username),
  `feed.credential_matches`, `feed.log_fetch`, `feed.CHALLENGE`;
  `feed.presented_token` stays as the token-only view of the same thing.
- README: the Data Manager setup in three lines (URL, any username,
  password = token).

## [0.5.1] — 2026-09-07

Patch. The module now ships the error-key registry its translations were
always keyed by.

### The gap

Since 0.3 this module has owned 23 `error.<status>.analytics_*` keys and
shipped their `ru`/`es` catalogs in the wheel — and no `docs/errors.json`.
A host frontend that compiles the fleet's error catalogs reads each
installed library's registry (owner, code, HTTP status, English text) and
pairs it with the library's `translations/errors.<lang>.json`; with no
registry to enumerate, every analytics code was invisible to it, and the
catalogs beside them were strings nobody could render. The registry is the
denominator the catalogs divide by; shipping one half was shipping neither.

### Added

- **`docs/errors.json`** — emitted by stapel-core's `generate_error_keys`
  from the live registry: every key with `status`, `params`, `remediation`,
  `en` and `owner` (`stapel_analytics` for the 23 owned keys, `stapel_core`
  for the shared ones the instance can also raise). Packaged in the wheel
  next to the translations.
- **`tests/test_error_keys.py`** — the drift gate: the committed artifact
  must be byte-identical to a fresh emission (`STAPEL_REGEN_ERROR_KEYS=1`
  regenerates), every owned key must appear with this package as owner and
  the registry literal as text, every translated key must be declared, and
  every localized text must keep the canon's `{param}` slots. The existing
  catalog parity test (`ru`/`es` cover every owned key) stays.

## [0.5.0] — 2026-09-06

Minor. The conversion outbox gets a **second door**: instead of this
deployment calling an ad platform's API, the platform reads the outbox
itself as a CSV file over HTTPS.

### Why a second delivery shape

The push path (`0.4.0`) needs an OAuth client, a refresh token and a
**developer token that is granted per account and can be refused**. A
deployment that cannot get one has no way to report an offline conversion
at all — the comm function answers, the rows are written, and the table
fills with conversions that expire against a 90-day window nothing is
counting down. That is not a rare shape: an advertiser without API access
is the normal case, and every ad platform now ships a data manager that
connects to an HTTPS source on a schedule it owns.

So the two are not alternatives ranked by taste. They are the same fact
offered through two doors, reading the same rows, and a host opens
whichever one its account can walk through. Opening both is legal: the
platform deduplicates on (click id, conversion name, conversion time).

### Added

- **`GET /<mount>/api/v1/conversions/google-ads.csv`**
  (`views.ConversionFeedView`) — the offline click-conversion outbox as a
  file, in the click-import template's columns:

  ```
  Google Click ID,GBRAID,WBRAID,Conversion Name,Conversion Time,Conversion Value,Conversion Currency
  ```

  The three identifier columns are adjacent and first because the rule they
  express is "exactly one of these is filled" — a gbraid written into the
  gclid column is not a mistyped value, it is a row the import drops.
  Column ORDER is not load-bearing (a connection maps by header name in its
  wizard); the click-id → column mapping is, and one test asserts the whole
  of it.
- **`feed.py`** — the file, the windows, the token and the receipt.
- **`CONVERSION_FEED_TOKEN`** (`""`), **`CONVERSION_FEED_WINDOW_DAYS`**
  (`120`), **`CONVERSION_FEED_CONVERSION_NAME`** (`"Offline conversion"`).
- **`ConversionFeedFetch`** (`{at, rows, remote}`) + migration `0003` —
  one row per served response.
- **`manage.py analytics_conversion_feed_status`** — configuration and last
  fetch, and never the token.
- **`stapel_analytics.urls_feed`** — the feed mountable ALONE, for a service
  that installs this module only to hand a platform a file and must not get
  an anonymous ingest route as a side effect. It re-exports the same pattern
  objects `urls_v1` mounts, so the two doors cannot become two paths. Its
  own capability gate, `analytics.conversion_feed`.
- **`error.403.analytics_feed_token`**, with ru/es catalogues.
- **`analytics.W012`** — the feed is on and its conversion name is empty or
  still the shipped placeholder.

### It ships off, and off means gone

`CONVERSION_FEED_TOKEN` is empty by default and an empty token is a **404**,
not a 401 and not an open file. The response carries click identifiers and
payment values; a library that shipped that reachable by anybody who
guessed the path would be handing one deployment's revenue data to the
internet. A configured feed answers **403** to a wrong or missing token,
compared with `hmac.compare_digest` — a comparison that returns early hands
the token over one character at a time to anybody willing to time it.
`Cache-Control: no-store`, because a cached copy is a file that reports
yesterday's conversions forever to a fetcher whose caching rules we cannot
see.

### A re-read answers the same file

The response is a pure function of (now, the outbox) over
`CONVERSION_FEED_WINDOW_DAYS`, not a queue that drains as it is read.
That window is deliberately **wider** (120) than the platform's 90-day click
window: the puller owns its own schedule and its own retries, and a feed
that dropped a row the moment our retention said so would turn one missed
fetch into one permanently lost conversion.

Serving does two pieces of bookkeeping and changes nothing else. It writes
the receipt — a push knows it happened, a pull does not, and "has the first
load landed yet" is a question no amount of uptime answers — and it settles
the rows below.

### `expired`: the outbox stops keeping what can never go

**New terminal reason, and it is not `window`.** `window` says the
conversion happened too long after its click — a fact about the pair, true
the moment it was written down. `expired` says the pair was reportable when
it arrived and is not any more, because nobody reported it in time. One is
the caller's data, the other is our latency, and a backlog that cannot tell
them apart cannot be acted on.

`conversions.expire_stale()` settles such rows `skipped` / `expired` with a
log line naming the row, its click time and the window. It runs on **both**
doors — at the top of `tasks.upload_click_conversions` and on every feed
fetch — precisely because a deployment may run only one: a host with no
credentials never drains, a host whose puller reads the file never uploads,
and neither may accumulate rows forever. In the drain it also matters for a
second reason: a row that can never go was spending a pass's `--limit` and
an attempt from its own give-up budget every quarter hour, pushing the
reportable rows behind it further down the queue.

`upload_click_conversions` now reports those separately, as
`{"expired": n, ...}`.

### The one thing a deployment must get exactly right

The `Conversion Name` column. The import finds the conversion action by its
**display name** in the ad account, character for character — not by the
resource name the row carries for the API path. A mismatch is not an error
anywhere: the fetch succeeds, the file parses, every row is dropped, and
the conversion count simply stays at zero. `analytics.W012` says so at boot
while the placeholder is still in place, because that failure is invisible
from this side of the fence.

## [0.4.1] — 2026-09-05

Patch. 0.4.0 shipped a durable outbox, a backoff and a command to run it —
and no scheduled thing that runs the command. This adds the drain.

### The gap

`get_analytics_beat_schedule()` had exactly one entry, the retention purge.
A host that wired it got the conversion outbox with **no sweep**: rows land
`pending`, the backoff sets `next_attempt_at`, and nothing ever comes back
for them unless an operator remembers to type
`manage.py analytics_upload_conversions`. The failure is silent in the worst
way — a pending queue looks exactly like a healthy one, and the rows expire
against Google's 90-day window in the meantime.

**A library that owns a retry owns the thing that runs it.** This module
knows the rows exist, knows when they are due and owns the backoff that
decides it; leaving the last link to each host is the "documented but never
wired" class of defect, and it is not a host's mistake to make.

### Added

- **`stapel_analytics.tasks.upload_click_conversions(limit=100)`** — drains
  `conversions.due(limit)` through `conversions.deliver`, returns counts by
  status, logs them when there is anything to log. Registered as a
  `shared_task` under the stable `UPLOAD_TASK_NAME`
  (`stapel_analytics.tasks.upload_click_conversions`), the same way
  `purge_analytics_events` is, and a plain callable when celery is absent.
- **`analytics-upload-conversions`** — a second entry in
  `get_analytics_beat_schedule()`.
- **`CONVERSION_UPLOAD_SCHEDULE`** (`{"minute": "*/15"}`) — crontab kwargs,
  the same shape and conventions as `PURGE_SCHEDULE`.

### Why quarter-hourly

It is a **quota** decision, not a latency one. Offline conversions are
reported against a 90-day window, so nothing is bought by sweeping every
minute — and something is spent: one conversion is one Google Ads API
operation, and a Basic-access developer token gets 15,000 a day for the
whole deployment. At the task's default limit of 100 rows a pass, `*/15`
tops out near 9,600 uploads a day and leaves the rest of that budget for
everything else the host does with the token. An idle pass costs Google
nothing at all — `due()` is a database query, and no API call happens when
nothing is pending. The cadence also sits above
`GOOGLE_ADS_RETRY_BASE_SECONDS` (300), so the sweep never races a row's own
backoff and re-attempts it early.

### One code path, not two

`manage.py analytics_upload_conversions` now calls
`tasks.upload_click_conversions` instead of reimplementing the loop. Two
copies of "which rows are due and what happens to them" would eventually
disagree about exactly the thing an operator runs the command to check. The
command stays the manual door, its output is unchanged, and **`--dry-run` is
untouched** — it is the one branch that deliberately does not go through the
shared path, because it must write nothing and the task writes. A test
asserts the dry run never reaches the drain.

The task never raises for an empty outbox and never raises for a row Google
refuses: a scheduled task that died on one bad click id would stop
delivering the good rows queued behind it.

Compatible: nothing removed, nothing renamed, no migration.

## [0.4.0] — 2026-09-05

Minor (pre-1.0: minor = breaking, patch = compatible). A new table, a new
comm Function, a new command — and a packaging bug that meant none of this
module's commands were ever in the wheel.

### Offline click conversions go back to Google Ads

Until now this module measured the click and stopped there. The deal the
click led to closes on the phone a week later, in a CRM, at a counter — and
until that outcome is reported back, the ad platform's bidding is
optimizing for form submissions instead of for revenue. Google Ads calls
the fix an offline conversion import: hand back the click identifier it
gave you (`gclid`, or the privacy-preserving `gbraid` / `wbraid` that
replaced it for iOS app↔web journeys) with what the click was eventually
worth.

- **`analytics.upload_click_conversion`** (Function, schema committed) —
  `{click_id, click_id_type, conversion_action, conversion_at, clicked_at?,
  value?, currency?}` in, `{status, reason?}` out.
- **`ConversionUpload`** (`analytics_conversionupload`, migration
  `0002_conversionupload`, additive) — the durable outbox row.
- **`manage.py analytics_upload_conversions`** — `--dry-run`, `--limit`,
  exponential capped backoff honouring `next_attempt_at`.
- **`conversions.py`** — the vendor mapping, and the only place the SDK is
  named.
- **`[google-ads]` extra** — `pip install "stapel-analytics[google-ads]"`.
  Deliberately not in `all`: the tests stub the client at
  `conversions._client_class` precisely so the mapping is proven WITHOUT
  the SDK, and adding a grpc build to every CI matrix leg to test code that
  never calls it is a cost with no verdict attached.

### Why this one is durable when fan-out is not

A failing fan-out adapter is CONTAINED: the event store is the record, the
mirror is rebuildable from it (`analytics_fanout --since`). A conversion
upload has no second copy — the outcome lives in the host's own domain, and
if this module drops it nothing reconstructs it. So the conversion is
written down first and uploaded second, and
`(click_id, conversion_action, conversion_at)` is unique: the same
conversion reported twice, by a retried webhook or a replayed Action or an
operator re-running an importer, is one row and at most one upload.

### Four statuses, because three of them would have required a lie

`uploaded` and `rejected` (Google's message, verbatim) are terminal.
`skipped` means this module refused to send it. **`pending` is the fourth**,
and it is the one the design needs: an upload that could not be ATTEMPTED —
transport, quota, an expired token — is not a verdict about the conversion,
it is a fact about the afternoon. The row is durable and the command retries
it. Reporting `rejected` for a socket error would put a permanent lie in an
outbox row; reporting `skipped` would say a retry is not coming.

### The 90-day window: what is enforced, and what is only approximated

Google refuses a conversion whose CLICK is older than
`GOOGLE_ADS_CONVERSION_WINDOW_DAYS` (90). That distance is click →
conversion, and a conversion event does not carry the click time. So the
input gained an optional **`clicked_at`**, and the module is explicit about
which rule it is actually applying:

- with `clicked_at`: `conversion_at - clicked_at > window` → `skipped` /
  `window`. Google's real rule, enforced locally.
- without it: `now - conversion_at > window`. **Strictly weaker** — a
  conversion older than the window implies a click older than the window,
  so the fallback never skips one Google would have taken, but it does let
  through ones Google rejects.

Those come back `rejected` with Google's own reason rather than silently.
The docstring, MODULE.md §8 and CONFIG.MD all say this rather than
advertising a 90-day guarantee the input cannot support.

### Which skips are terminal, and which are an operator's homework

`window` is terminal (time moves one way). A blank `conversion_action` is
terminal — no configuration change supplies an action the row never
carried. **Missing credentials are not.** The answer is `skipped` /
`not_configured`, but the row stays `pending`: credentials arriving
tomorrow should still upload today's conversions, which are well inside the
window. `analytics.W011` warns at boot when a backlog exists and nothing
can send it.

### Settings

Eleven new keys, all in `STAPEL_ANALYTICS`, all with working defaults or
empty:

`GOOGLE_ADS_DEVELOPER_TOKEN`, `GOOGLE_ADS_CLIENT_ID`,
`GOOGLE_ADS_CLIENT_SECRET`, `GOOGLE_ADS_REFRESH_TOKEN`,
`GOOGLE_ADS_LOGIN_CUSTOMER_ID`, `GOOGLE_ADS_CUSTOMER_ID`,
`GOOGLE_ADS_API_VERSION`, `GOOGLE_ADS_CONVERSION_WINDOW_DAYS` (90),
`GOOGLE_ADS_RETRY_BASE_SECONDS` (300), `GOOGLE_ADS_RETRY_MAX_SECONDS`
(86400), `GOOGLE_ADS_MAX_ATTEMPTS` (8).

The credentials are the one group in this module meant to arrive from the
environment, and that is consistent with the house rule rather than an
exception to it: `stapel_core.conf` closes the environment door for keys
that NAME CODE, because a stray `export` must not decide which module the
process loads. A refresh token decides nothing about control flow. It is a
value, it is a secret, and a secret's home is the environment — not a
settings file baked into an image.

### Fixed: this module's management commands were never in the wheel

`[tool.setuptools] packages` listed `stapel_analytics` and
`stapel_analytics.migrations` and nothing else, so `management/` and
`management/commands/` were absent from every wheel this project has
published. `purge_analytics`, `analytics_fanout`,
`analytics_event_registry` and `analytics_funnel_report` have worked for
everyone running from a checkout and for nobody running from an install —
Django says "Unknown command" and nothing else. Both packages are now
declared, and two contract tests pin it: one for the two package names, one
that walks `management/` and asserts every command module lives inside a
declared package.

### Known gap, stated rather than hidden

`ConversionUpload` is **outside the erasure provider**. A click id is an
online identifier, so these rows are personal data by the same argument §7
makes about event rows; they are not erasable today because the row carries
no subject key — it holds a click id and nothing that says whose click it
was. MODULE.md §10 follow-up 7 names the two honest ways out and commits
the next minor to picking one. A deployment that uploads conversions should
meanwhile treat the table as in scope for its own retention policy.

## [0.3.2] — 2026-09-02

Patch. Corrects what 0.3.1 said. The floor itself stays at
`stapel-core>=0.54.1` — for a different, real reason.

**0.3.1's changelog was wrong.** It claimed stapel-core 0.51.0–0.53.0 shipped
wheels missing `stapel_core.django.sites`. The published wheels were checked
afterwards and all of them contain the module; nothing on PyPI was ever
broken. What actually happened is that core's main briefly carried a
`pyproject.toml` whose `[tool.setuptools] packages` list had lost that line to
a rebase conflict resolution — tagged core 0.54.0, caught by core's own CI,
never published, fixed in 0.54.1. Siblings whose CI builds core from git main
rather than PyPI failed at `django.setup()` while it was there.

**The floor is still right, and 0.3.0 stated it wrong.** 0.3.0 declared
`>=0.54.0` because that is the release that added `eventstore.rekey`, which
this module now depends on. 0.54.0 was never published, so the first core on
PyPI carrying the primitive is **0.54.1** — which is what a floor should
name. A floor pointing at a version that does not exist is satisfiable by
accident (pip resolves the next one up) rather than by statement.

## [0.3.1] — 2026-09-02

Patch. Raised `stapel-core` to `>=0.54.1`. **Superseded by 0.3.2 — the floor
is correct, the stated reason was not; see that entry.**

## [0.3.0] — 2026-09-02

Minor (pre-1.0: minor = breaking, patch = compatible). The floor moves to
stapel-core **0.54.0** — the release is a use of a primitive that does not
exist below it.

### The gap 0.2.0 documented is closed

0.2.0 shipped `user.merged` carrying `Funnel.owner_id` and deliberately NOT
re-keying the event stream, with the reasoning written out in three places and
pinned by `TestTheEventStreamIsNotReKeyed`. The reason was never the
pseudonymisation — `hash_user_id` is a forward hash and the payload carries
both raw ids, so both hashes were always computable in the handler. The reason
was the storage seam: `stapel_core.eventstore` was append / query / rollup /
purge with **no update**, so a re-key meant read-all,
append-under-the-new-hash, purge-the-old — three calls with no transaction
across them, run by an at-least-once handler. Interrupted between the append
and the purge, that counts one person's history twice, permanently, in rows
whose only purpose is to be counted.

Core 0.54.0 added `eventstore.rekey()`: atomic, idempotent, silent. So:

### `user.merged` now moves both halves

- `Funnel.owner_id` → the survivor, as before.
- **Every event row's `user_hash`** → the survivor, via the new
  `store.rekey_subject()`. One call, all-or-nothing, and a redelivery moves 0
  the second time because nothing reads the guest's hash any more.

The two writes are **not** in one transaction and cannot be: the funnel lives
in the platform database, the stream may be routed to another engine entirely
(`STAPEL_EVENTSTORE["ROUTES"]`). They do not need to be — both halves are
idempotent, so a redelivery after a partial success finishes the job. The
stream half runs first, deliberately: it is the half that can fail for a
reason outside this deployment's control, and failing before the funnel move
leaves the merge visibly unfinished for the redelivery rather than
half-applied with nothing to show it.

### A routed backend that cannot re-key is loud, not fatal

`RekeyUnsupported` is logged at ERROR, naming both ids and the consequence,
and the funnel half still runs. It is not raised: an escaping exception is a
poison pill the bus replays forever, and the condition is a deployment's
storage choice, not a transient fault. Refusing the funnel move as well would
fix nothing and add a 403. The residue in that deployment is exactly the old
gap, and now it says so at ERROR instead of in a docstring.

### Changed

- `store.rekey_subject(*, from_user_hash, to_user_hash) -> int` — new, and
  the only way this package re-keys. The store API still lives in exactly one
  file: `store.RekeyUnsupported` re-exports the exception type lazily so
  `actions.py` never imports `stapel_core.eventstore` itself
  (`tests/test_store.py::TestSeamIsolation` is what enforces that, and it
  caught the first draft of this change).
- `TestTheEventStreamIsNotReKeyed` → `TestTheEventStreamFollowsTheSurvivor`,
  assertions inverted. `test_no_row_is_duplicated_by_the_merge` is unchanged:
  it was never a statement about the gap, it was the property the gap existed
  to protect, and it still holds now that the gap is shut. New:
  `TestAStoreThatCannotReKey` for the degraded path.
- MODULE.md §10 follow-up 6 closed.

## [0.2.0] — 2026-08-30

### Fixed — a merge is not a delete: the guest's funnels follow the survivor

This module knew half of an account's life cycle. `user.deleted` was
answered from the first release; `user.merged` — stapel-auth folding an
anonymous guest into an existing account when the guest signs in — was not
answered at all, and silence there is not neutrality, it is a wrong answer
given quietly.

`stapel_analytics.actions.handle_user_merged` now re-owns `Funnel.owner_id`
onto the surviving account. Without it the survivor gets **403 on a funnel
they authored as a guest**: `owner_id` keeps pointing at an id that can no
longer sign in, and the API reads an unowned funnel as an operator's object
rather than a user's. Idempotent, and a malformed or missing id is logged and
dropped rather than raised — an escaping exception is a poison pill the bus
would replay forever, and `UUIDField` raises `ValidationError`, which is not
a `ValueError`.

### Not done, and why — the event stream is not re-keyed

The interesting half of this module's merge, written down instead of left to
be discovered.

**The pseudonymisation is not the blocker.** `privacy.hash_user_id` is a
FORWARD hash and `user.merged` carries both raw ids, so
`hash_user_id(from_user_id)` and `hash_user_id(into_user_id)` are both
computable inside the handler, salt or no salt. Nothing about the hashing
stops a merge, and saying otherwise would be an excuse rather than a reason.

**The storage seam is.** Analytics owns no event table; rows live in
`stapel_core.eventstore`, whose contract is append / query / rollup / purge
with **no update**. A re-key would therefore have to be read-all,
append-under-the-new-hash, purge-the-old — three calls with no transaction
spanning them, driven by an at-least-once handler. Interrupted between the
append and the purge it counts one person's history TWICE, in a store whose
whole job is arithmetic; and a deployment that routed the `analytics` stream
elsewhere may refuse a filtered purge outright (`PurgeFiltersUnsupported`). A
silent double-count is worse than a documented gap, so this release does not
attempt it.

**What the gap costs**: the guest's pre-merge rows keep their own
`user_hash`, so a funnel sees them as a second subject, and a later erasure
of the survivor does not reach them *by hash*. It reaches some of them by the
anon linkage — `erasure.linked_anon_ids` collects the anonymous ids seen
beside the survivor's hash, and a guest promoted in the same browser shares
one — but that is a side effect of same-device promotion, not a guarantee,
and it must not be read as one.

Closing it needs an **atomic subject re-key in `stapel_core.eventstore`**,
which is where the primitive belongs: every library metering through that
seam has the same hole. Filed as follow-up 6 in MODULE.md §10, and pinned by
`tests/test_user_merged.py::TestTheEventStreamIsNotReKeyed` so closing it is
a deliberate edit.

### Changed — `stapel-core>=0.52.1`

Core 0.52.1 adds the `stapel_core.lifecycle.E001` system check (tag
`stapel_lifecycle`): an app that subscribes `user.deleted` and not
`user.merged` is a boot-time ERROR. This module's `user.deleted` subscriber
is a closure core registers on its behalf from `register_gdpr_owner`, and
core stamps it with this module's name so the pair is charged here rather
than to core — which is exactly what `tests/test_user_merged.py::
TestSubscription::test_the_lifecycle_pair_check_is_green` asserts. The floor
is raised so that gate can never be skipped for want of the check.

## [0.1.0] — 2026-08-24

First release. The backend half of the analytics standard
(`docs/pending/analytics-standard-v2.md`); the frontend half shipped earlier
as `@stapel/analytics` (`docs/done/analytics-standard-v1.md`).

### Added

- **The event registry** (`registry.py`) with the fleet's merge semantics:
  built-ins ← `EVENTS_FILE` ← `STAPEL_ANALYTICS["EVENTS"]` ←
  `register_event()`, a definition of `None` removing an entry. Definitions
  are the same literal shape `@stapel/analytics`' `defineEvent` projects into
  `analytics/events.json`, so a project's generated registry is the
  backend's registry with no hand-maintained copy in between. Names may be
  prefix patterns (`flow.*`), an exact name beating a pattern. Validation is
  a WARNING by default — an unregistered event is stored and marked, never
  dropped.

- **Ingest** — `POST /analytics/api/v1/events`, accepting the batch
  `@stapel/analytics`' `stapelCollectorProvider` already sends
  (`{events: [{id, kind, name, props, userHash, ts}], write_key}`, `ts` in
  epoch milliseconds). Both camelCase and snake_case spellings are read;
  `anon_id` / `session_id` are accepted at batch and event level for
  producers that have them. Anonymous and CSRF-free by default so
  `navigator.sendBeacon` works; write keys name the source. Answers **202
  with a receipt** — partial acceptance, because the facade retries a batch
  until it drops all of it.

- **The legacy ingest alias** `/analytics/api/events`, the un-versioned path
  the shipped facade hardcodes. Switchable (`LEGACY_INGEST_ALIAS`) and
  documented as a compatibility surface with an end date.

- **The PII guard** (`privacy.py`), refusing rather than warning by default:
  prop VALUES that look like an email or a phone number refuse the event and
  the receipt names the prop. Same heuristics as the frontend's `pii.ts`,
  with one one-directional refinement (an ISO-8601 timestamp matches the
  phone shape and is exempted here).

- **Storage through `stapel_core.eventstore`** (`store.py`) — the fleet's
  append-only stream primitive, which is already the design's partitionable
  table with configurable retention. This module owns no event table, and
  exactly one file imports the seam.

- **Funnels** (`funnels.py`, `Funnel`): conversion by step over a window
  measured from a subject's first step, with an equal-length comparison
  period. Definitions merge authored rows OVER the funnels a project spec
  declares (`FUNNELS`), which are read-only over the API. Steps are
  validated against the registry at authoring time. Reports are bounded and
  report their own truncation.

- **The comm bridge** (`actions.py`): `COMM_BRIDGE` maps a host's Actions to
  analytics events, so a payment or an email becomes a step of the same
  funnel as the clicks that led to it. `user_id` is hashed exactly the way
  the browser hashes it — that unsalted equality is what makes the
  cross-tier join work. A prop allowlist or a dotted-path mapper shapes the
  payload; a broken mapper raises at `ready()`.

- **Server-side fan-out** (`adapters.py`): an open merge-registry of
  adapters with `webhook` and `log` built in (both disabled — one has no URL
  and the other would put guarded data in a log aggregator). Delivery rides
  the `analytics.events.recorded` Action through comm's transactional
  outbox, never the ingest request thread. A failing adapter is contained;
  `manage.py analytics_fanout` replays a range.

- **Erasure from day one** (`erasure.py`, `gdpr.py`): analytics rows are
  user data. Owner `analytics`, subject types `account` and `anon`, hard
  delete (an analytics row without its subject cannot be attributed,
  funnelled or reported on). Erasing an account also purges the anonymous
  sessions it was ever seen under, collected before the first pass. Both
  protocols are wired: the 0.5.0 bus request via
  `stapel_core.gdpr.register_gdpr_owner`, and the in-process
  `AnalyticsGDPRProvider` for the export archive.

- **comm surface**: Functions `analytics.track` (the server-side `track()`
  of the design), `analytics.event_registry` (what a Studio verifier reads
  to compare the declared registry with the calls the code makes) and
  `analytics.funnel_report`. Emits `analytics.events.recorded`.

- **Twelve system checks**, each describing a configuration that looks like
  a working one: the event store's app missing (`E001`), an unreadable
  events file (`E002`), an undeclared vocabulary (`W001`), the PII guard or
  the registry check switched off (`W002`/`W003`), funnels naming steps
  nothing can emit (`W004`), no retention horizon on personal data
  (`W005`), an enabled adapter that cannot deliver (`W006`), bridge targets
  outside the registry (`W007`), a salt that breaks the frontend join
  (`W008`), an undeclared GDPR owner (`W009`), and required write keys with
  none configured (`W010`).

- **Commands**: `analytics_event_registry`, `analytics_funnel_report`,
  `analytics_fanout`, `purge_analytics`. Retention also runs as
  `stapel_analytics.tasks.purge_analytics_events` (celery optional).

### Not in this release

- The funnel **dashboard** of analytics-standard §3 — this ships the data
  behind it (`/funnels/<slug>/report`, `/reports/events`) and Studio renders
  it (MODULE.md §10).
- The **auto-PR contour** of analytics-standard §5, which depends on
  gateway/contrib_open and is a platform mechanism rather than a module one.
