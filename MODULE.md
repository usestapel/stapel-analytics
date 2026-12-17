# MODULE.md — stapel-analytics

Integration reference for **stapel-analytics**: what it stores, what it
exposes, what it asks of a host, and which of its switches are decisions
rather than tuning. `README.md` is the introduction; this is the contract.

Design of record: `docs/pending/analytics-standard-v2.md` in the stapel
workspace (the backend half; the frontend half is `docs/done/
analytics-standard-v1.md`, shipped as `@stapel/analytics`), plus the
`stapel-analytics` row of `docs/reference/module-roadmap.md`.

---

## 1. What it is

The **backend half of the analytics standard**. The frontend facade shipped
first — `@stapel/analytics` already does `track` / `identify` / `page`, a
consent gate, an offline queue and client-side provider fan-out. What was
missing was everything on the other side of the wire:

```
browser (@stapel/analytics)                 server modules
   │ track / page / identify                    │ analytics.track
   ▼                                            ▼
POST /analytics/api/v1/events  ──►  registry check + PII guard
                                            │
   host comm Actions ──► COMM_BRIDGE ────────┤
   (payment.completed, …)                    │
                                             ▼
                                  stapel_core.eventstore  ("analytics" stream)
                                             │
                    ┌────────────────────────┼────────────────────┐
                    ▼                        ▼                    ▼
              funnels / reports      analytics.events.recorded   erasure
              (conversion by step)   ──► adapter fan-out         (GDPR Art. 17)
```

An **L2 data-plane module** with exactly **two tables**:

| Model | Table | Role |
|---|---|---|
| `Funnel` | `analytics_funnel` | the DEFINITION: ordered event names + a window |
| `ConversionUpload` | `analytics_conversionupload` | the OUTBOX: one offline click conversion on its way to Google Ads (§8) |

The events themselves have **no model here**. They go to
`stapel_core.eventstore` — the fleet's append-only stream primitive, which
is already the design's "partitionable table, retention is a setting". A second unbounded time-series table per deployment, with its
own partitioning and its own scale-out story, would be three problems core
solved once.

App label `analytics`. UUID primary key on `Funnel`, `@access.standard`: a
funnel names business milestones, never personal data. `ConversionUpload`
is `@access.sensitive` and admin-read-only — a click id IS an advertising
identifier of one person, and a hand-edited outbox row is a conversion
uploaded twice or not at all. The EVENT rows are personal data, and they
are administered (and erased) through the event store — see §7.

---

## 2. Mounting

```python
INSTALLED_APPS = [
    ...,
    "stapel_core.django.eventstore",   # REQUIRED: the event rows live here
    "stapel_analytics",
]

# urls.py — the module bakes in the api/v1 segment (api-versioning.md §2)
path("analytics/", include("stapel_analytics.urls"))   # -> /analytics/api/v1/...
```

Forgetting `stapel_core.django.eventstore` is the one mounting mistake that
looks like a working install — the endpoint answers, the registry lists, the
funnels save, and every batch raises on a missing table. `analytics.E001`
refuses to let that boot quietly.

---

## 3. The event registry — the vocabulary this deployment admits

Merge-registry, same semantics as everywhere in the fleet:

```
built-ins  <-  EVENTS_FILE  <-  EVENTS_FILES[0..n]  <-  EVENTS  <-  register_event()
```

`EVENTS_FILE` is one path; `EVENTS_FILES` is a list, one generated catalog per
client (a web app's `analytics/events.json`, a native app's), merged in order
after `EVENTS_FILE`. Both unwrap the `{"events": [...]}` envelope, and
`analytics.E002` names every file that cannot be read or parsed.

Last layer wins; a definition of `None` REMOVES an entry, including a
built-in one. Names may be **patterns**: a trailing `*` matches a prefix, and
an exact name beats a pattern (longest prefix wins among patterns).

A definition is the same literal shape `@stapel/analytics`' `defineEvent`
projects into `analytics/events.json`:

```json
{"name": "listing.published",
 "description": "A seller published a listing",
 "props": {"listing_id": {"type": "string", "description": "…"}},
 "flow": "sell"}
```

That is the point: the frontend declares events next to the code that fires
them, `gen:events` projects them into `events.json`, and the same file is the
backend's registry. **One vocabulary, two runtimes, no hand-maintained copy.**
Both shapes load — a list (what `events.json` contains) and a map (what a
settings dict is), with or without a `{"events": [...]}` envelope.

Built-ins: `flow.*` (the frontend flow auto-instrumentation of
analytics-standard §1.2) and `identify` (the facade's own event kind).

**Validation is a WARNING by default.** An unregistered `track` is stored and
marked `unregistered`, never dropped: losing the event and the evidence of
the mistake at the same time is the one outcome an ingest must not have.
`REGISTRY_MODE = "reject"` refuses instead; `"off"` disables the check (and
says so at boot). Only `kind: "track"` is validated — a `page` name is a path
chosen at render time and an `identify` name is the literal string
`"identify"`.

Three ways to ask:

```python
from stapel_analytics import event_registry
event_registry()["listing.published"]["props"]     # in-process

call("analytics.event_registry", {})               # over comm
GET /analytics/api/v1/event-registry               # over HTTP
python manage.py analytics_event_registry          # from a shell
```

---

## 4. HTTP surface

| Route | Method | Access | Notes |
|---|---|---|---|
| `/events` | POST | **anonymous** | the collector — `@stapel/analytics` posts here |
| `/event-registry` | GET | mandate | the vocabulary, the mode, live adapters, bridged actions |
| `/funnels` | GET, POST | mandate | the caller's funnels + the declared ones (`?mine=`, `?limit=`); POST authors one |
| `/funnels/<slug>` | GET, PATCH, DELETE | owner/staff | PATCH re-validates the WHOLE rule |
| `/funnels/<slug>/report` | GET | owner/staff | `?start=&end=&compare=` |
| `/reports/events` | GET | staff | counts by `name` / `source` / `kind` |
| `/error-keys/` | GET | staff/service | the listing the stapel-translate collector reads |
| `/conversions/google-ads.csv` | GET | **feed token** | the offline-conversion file an ad platform pulls (§8); 404 when no token is configured |

"mandate" is `HasWorkspaceMandateIfScoped` — the library-shaped gate: where a
deployment can answer the mandate question it enforces the third principal
state (a registered account belonging to no workspace is a guest, not a
user), and where nothing can answer it, nobody holds one and it admits. The
strict class would 503 everyone in a single-tenant host, and analytics must
be installable there. Ownership is the scope layered on top.

A stranger's funnel answers **404, not 403**: a slug is guessable, and
"exists but not yours" is an oracle for which funnels another tenant runs —
which is a description of their product roadmap. An *unowned* funnel (created
in code, or by an erased account) answers 403: it is an operator's object.

### Why ingest is open, and what guards it instead

`AllowAny`, and by default an **empty authenticator list**
(`INGEST_AUTHENTICATION`). Three reasons, all of them structural:

1. the identity of an analytics event is the `user_hash` INSIDE the payload,
   already hashed by the browser — a session adds nothing;
2. the last batch of a session arrives via `navigator.sendBeacon`, which
   carries no CSRF token, and DRF's `SessionAuthentication` enforces CSRF
   from inside authentication;
3. the authorization that matters is the SOURCE (`WRITE_KEYS`), not the
   visitor.

What guards it: `MAX_BODY_BYTES`, `MAX_BATCH_SIZE`, `MAX_PROPS_BYTES`,
`MAX_NAME_LENGTH`, `MAX_ID_LENGTH`, the age/skew bounds, the PII guard and —
when a host turns it on — `REQUIRE_WRITE_KEY`. A host that wants
token-authenticated ingest names its classes in `INGEST_AUTHENTICATION`.

### The wire format

```json
POST /analytics/api/v1/events
{
  "write_key": "wk_live_…",          // optional; names the source
  "anon_id": "…", "session_id": "…", // optional batch-level defaults
  "context": {"platform": "ios", "app_version": "1.4.0",
              "os_version": "18.1", "locale": "en-US",
              "sdk": "…"},           // optional; stored on every event
  "events": [
    {"id": "1755000000000-1",        // the facade's own id
     "kind": "track",                // track | page | identify
     "name": "listing.published",
     "props": {"listing_id": "abc"},
     "userHash": "<sha256 hex>",     // camelCase — what the facade sends
     "ts": 1755000000000}            // epoch MILLISECONDS
  ]
}
```

Every per-event field is read in **both spellings** (`userHash`/`user_hash`,
`anonId`/`anon_id`, `sessionId`/`session_id`): the facade speaks the first,
every server-side producer speaks the second, and making them disagree would
hand somebody a translation layer to write by hand. `traits` is read as
`props` (that is what `identify()` sends). `ts` accepts epoch milliseconds
(what `Date.now()` produces) or an ISO-8601 string.

`context` describes the emitter once per batch (a native collector has no
other place for it): its five keys are copied onto every stored event as
`context`, other keys are not stored, and a `context` that is not an object
refuses the batch (`error.400.analytics_batch_shape`). The committed contract
is `docs/schema.json` (profile 1) and `docs/schema.v2.json` (profile 2, the
one a native client generator reads), emitted by `make contract`.

**Answer: 202 with a receipt**, even when some events were refused.

```json
{"accepted": 18,
 "rejected": [{"index": 7, "name": "checkout.paid", "reason": "pii",
               "detail": "props.contact"}],
 "duplicate": 1,
 "duplicates": [{"index": 3, "name": "listing.published"}],
 "unregistered": ["checkout.paid"],
 "source": "web"}
```

**A re-sent event is a success, not a refusal** (0.10.0). Clients deliver at
least once: a batch whose answer was lost (network error after the write, a
page killed with the request in flight) is sent again with the same event
ids. An event already stored is not stored again; it is listed under
`duplicates` (`index` in the request body, `name`) and counted in
`duplicate`, and the answer is still 202. `accepted` counts the events
stored now.

**What "the same event" means** (`ingest.dedupe_key`): the same source,
the same emitter and the same id. The id is the event's `event_id` or the
facade's `id`; the source is the event's `source` or the batch's; the
emitter is the event's anon id, else its session id (per-event or the
batch's). Client ids are assumed unique only **per installation** — the
native hub mints `"<epoch ms>-<seq>"` with a counter that restarts, so two
devices emitting in one millisecond share an id, and scoping by the emitter
keeps both events. An event with an id but neither anon nor session id is
**not de-duplicated** (stored every time). The composed string is
`a<len>:<anon>:<id>` / `s<len>:<session>:<id>` (kind letter plus length
prefix keep the parts apart), and **only its digest is stored**:
`h:<sha256 hex>`, always 66 characters, never cut. Since 0.10.1 the claim
table holds no identifier in clear — it is stapel-core's table, outside the
erasure of §7, and 0.10.0 kept anon and session ids in it for the claim
window. Server-side `track(event_id=…)` and the comm bridge (which passes
`action:<type>:<outbox event id>`) use a globally unique id with no emitter
scope (composed as `g:<id>`; it carries no personal data and is hashed like
the rest, for one code path), so an outbox redelivery of a bridged action is stored
once; `track()` without `event_id` stores every call. An event id longer
than `MAX_ID_LENGTH` is refused with the reason `id_too_long` (it used to
be cut, which could merge two ids into one). The same key drives the
dashboard's read-time pass. Duplicates are not fanned out
(§8) and are not refusal counters; they have their own counter (§11).

Mechanism: stapel-core's `eventstore.append_unique` (core ≥ the release
that ships it). In `services._persist`, inside the ingest transaction, the
store claims the batch's keys in an unpartitioned claim table (one
`INSERT … ON CONFLICT DO NOTHING RETURNING`) and writes the newly claimed
events through, in the same transaction as the outbox emit. A worker killed
before the commit leaves neither claim nor row, so the client's re-send is
stored; killed after it, the re-send is a duplicate. Keyed events are
therefore written before the 202 rather than buffered; keyless ones still
go through the buffer. The claim is kept for
`STAPEL_EVENTSTORE["CLAIM_RETENTION_DAYS"]` (default 7 = the default
`MAX_EVENT_AGE_SECONDS`; `analytics.W017` fires when it is shorter) and is
pruned by core's `sweep_eventstore`; a re-send after that window is refused
as `too_old` unless its timestamp was replaced by server time (a client
clock ahead of the server), in which case it is stored again.
`DEDUPE_EVENT_IDS = False` switches it off. On a stapel-core without
`append_unique` the package keeps the 0.9 behaviour (every copy stored)
and never fails. Deployed before core's migration
`stapel_eventstore.0002_eventidclaim`: the claim table is looked up
(cached once found), a missing table logs one error per process and the
batch is appended without de-duplication (`analytics.W018` warns at
boot); the table appearing later takes effect without a restart. Rows stored twice before the upgrade stay; the dashboard
still skips them at read time (§11).

**Upgrading from 0.10.0 (transition, removed in 0.11.0).** Claims written by
0.10.0 are in the old clear format. (1) A re-send of an event claimed under
the old format is still a duplicate: `store.legacy_claimed` asks for the old
key with one extra read-only query per batch (`TRANSITION(0.11.0)` marks it
and its companions: `ingest.legacy_dedupe_key`, `analytics.W019`, the purge
command). (2) The old rows hold anon/session ids in clear until they age out
(`CLAIM_RETENTION_DAYS`, 7 days); `analytics.W019` warns while they exist and
`manage.py analytics_purge_clear_claims [--dry-run]` deletes them now,
idempotently (cost: a re-send of such an event in the rest of its window is
stored once more). It goes through core's `EventIdClaim` model by its
`stream` and `event_id` columns, never raw SQL: core's public
`prune_claims` takes only a cutoff for every stream, so it cannot do this
selectively, and a migration here would put a data change on a table of
core's in this package's migration graph. Only this stream's `a…`/`s…` rows
are removed; digests and `g:` server-id rows stay.

Partial acceptance is deliberate. The facade retries a batch until its ladder
gives up and DROPS all twenty events, so condemning nineteen good ones for
one bad one loses nineteen. A batch-level fault (bad shape, oversized, missing
write key) is a real 4xx — that one IS the caller's request being wrong.

Rejection reasons: `pii`, `unregistered`, `missing_name`, `name_too_long`,
`unknown_kind`, `not_an_object`, `props_not_an_object`,
`props_not_serializable`, `props_too_large`, `invalid_ts`, `too_old`, `id_too_long`. Each
maps to an i18n key (`stapel_analytics.errors.REJECTION_KEYS`).

### The legacy alias

`@stapel/analytics` 0.1 hardcodes `COLLECTOR_PATH = "/analytics/api/events"`
— an un-versioned path the fleet canon does not have, and it shipped before
this module existed. So the same view is ALSO mounted there:

```
/analytics/api/v1/events      canon (api-versioning.md §2)
/analytics/api/events         compatibility alias, LEGACY_INGEST_ALIAS
```

It is a compatibility surface with an end date, not a second API — it goes
when the facade targets `api/v1` (§10). `LEGACY_INGEST_ALIAS = False` drops
it today.

---

## 5. Funnels

A funnel is an ordered list of event names plus a conversion window. Two
sources, merged, authored OVER declared:

- **declared** — `STAPEL_ANALYTICS["FUNNELS"]`, the Studio project-spec path
  (analytics-standard §4: the CTO agent declares a funnel together with the
  feature). Read-only over the API: its home is the spec, and an edit the
  next deploy silently reverts is worse than a refusal (409).
- **authored** — rows of the `Funnel` table, created over the API.

**Computation.** One pass over the stream for the step names in the period,
grouped by SUBJECT (`SUBJECT_RESOLVER`: user hash, else anonymous id, else
session id). Per subject, steps are walked in order: the earliest step-1
event opens the window; each later step counts only if it happened at or
after the previous step and **within `window_seconds` of the FIRST one**.
That is the classic conversion window; stating it matters because the
alternative (window from the previous step) gives different numbers for the
same data and neither is "wrong". `window_seconds = 0` means unbounded.

`?compare=true` computes the same funnel over the **equal-length period
immediately preceding** the requested one — the only definition that stays
honest when somebody asks for eleven days.

Bounded by `MAX_REPORT_EVENTS`: a report that hits the bound comes back
`truncated: true` rather than becoming an unbounded scan somebody triggers by
widening a date picker.

Steps are validated **at authoring time** against the registry. A funnel with
a step nothing can emit reports 100% to step 1 and 0% after it forever, and
looks like a product problem rather than a typo.

---

## 6. The comm bridge — server steps of the same funnels

```python
STAPEL_ANALYTICS = {
    "COMM_BRIDGE": {
        # the short form: action name -> analytics event name
        "payment.completed": "payment_completed",
        # the long form
        "email.delivered": {
            "event": "welcome_email_delivered",
            "props": ["template"],                     # payload allowlist
            "mapper": "app.analytics.map_email",       # or a dotted path
        },
    }
}
```

This is what makes a funnel able to END in something that happens on a
server. The subject is taken from the payload the way the fleet names people:
`user_id` (hashed HERE, exactly as the browser hashes it, so the server step
joins the clicks that preceded it), or `user_hash` / `anon_id` / `session_id`
when the emitter already speaks analytics. The raw `user_id` never reaches
the store.

Without an allowlist or a mapper, the bridge carries the payload's **scalar**
keys only. Nested structures are dropped rather than flattened: a bridged
event should read like a milestone, not like a copy of somebody else's
aggregate.

Configured-but-broken is loud: an unimportable or non-callable mapper raises
`ImproperlyConfigured` at `ready()`, because a bridge that quietly does not
fire looks exactly like a funnel with a bad conversion rate.

Server modules can also call it directly:

```python
from stapel_analytics import track
track("payment_completed", {"amount": 10}, user_id=user.id)

call("analytics.track", {"name": "payment_completed", "user_id": str(user.id)})
```

Both go through the same registry check and the same PII guard as HTTP
ingest — an app-layer module that could bypass either would be the hole the
guard exists to close.

---

## 7. Privacy and erasure

**Analytics rows are user data.** A behavioural stream keyed to a person is
personal data whether or not a name appears in it; hashing the user id is
pseudonymisation, not anonymisation. So the erasure provider ships in the
same release as the ingest.

- **PII guard** (`PII_MODE`, default `reject`): prop VALUES that look like an
  email or a phone number refuse the event and the receipt names the prop
  (`props.contact.phone`). `strip` redacts and stores; `warn` logs and
  stores; `off` disables (and `analytics.W002` says so). Keys are never
  judged — `{"email_verified": true}` is not PII and
  `{"note": "call 555-0100"}` is. Same heuristics as the frontend's `pii.ts`,
  with one deliberate one-directional refinement: an ISO-8601 date matches
  the phone SHAPE and is exempted here (the browser still redacts it, so the
  two tiers never disagree about a value that actually travels).
- **Labels are judged too** (0.9.0). An event name, a `page` name (route
  pattern), a per-event `source` and the batch `context` values are shown to
  staff verbatim on the admin dashboard, so the same guard
  (`privacy.label_looks_like_pii`, built on `PII_GUARD`) runs over them at
  ingest.
  - **Names, pages, sources**: `reject` and `strip` refuse the event with
    reason `pii` and a detail of `name` or `source` (an event stored under
    `[redacted]` would be a different event); `warn` keeps it and logs the
    path, never the value. The receipt does not echo a refused name back;
    the dashboard's "Rejected by reason" table counts it as
    `(source, pii)`.
  - **Context values are never a reason to refuse**: a PII-shaped value is
    replaced by `[redacted]` in every mode but `off`, the events are kept,
    and the batch is counted once per redacted key under the reason
    `pii_context` (no value stored), so an operator sees it on the
    dashboard.
  - **Detection**: an email anywhere in the label; a phone-shaped whole
    label; and per segment of a name, path or source (split on
    `/ : ? # & =`): a segment starting with `+` judged on its own, a run of
    10 or more digits, or a phone-shaped segment with 10+ digits
    (`/users/89991234567`, `/call/8 (999) 123-45-67`,
    `user_89991234567`). 10 because phone numbers carry 10-15 digits in
    national or E.164 form; route ids up to 9 digits stay legal. UUID
    segments are exempt. A **10+ digit id in a concrete path is refused**:
    clients send route PATTERNS (`/users/:id`), which is the ingest
    contract for `page` names.
  - **Not refused**: dotted names (`appeals.list.item.opened`), route
    patterns (`/appeals/:id`), ids up to 9 digits (`/orders/1234567`),
    UUIDs, dates (`/archive/2024-12-15`), device models (`SM-G991B`),
    version slugs (`/docs/v2.4.1`). In `app_version` / `os_version` / `sdk`
    a value that reads as a version is a version: dotted (`2.4.1`,
    `10.0.19045.1234`, `1.2.3 (4567)`) or a bare build number (`20241215`,
    `1234567`); only the email check applies to it.
  - Known gaps: a phone written as a version (dots only, or digits only) in
    a version field; a phone of fewer than 10 digits split by separators
    inside a longer segment. Anon, session and event ids are opaque and not
    judged (a numeric device id is phone-shaped).
- **User hash**: `sha256(USER_HASH_SALT + user_id)`, and the salt is EMPTY by
  default because `@stapel/analytics`' `hash.ts` hashes unsalted. A salt is a
  real privacy improvement and a real break of the client/server funnel join
  — `analytics.W008` states the trade on every boot.
- **Erasure** (`stapel_analytics.erasure`): owner name `analytics`, subject
  types `account` and `anon`. The policy is **hard delete**, not anonymize —
  an analytics row stripped of its subject cannot be attributed, funnelled or
  reported on, so keeping it is "we kept a little bit".
  `erase_account` also purges the anonymous sessions the person was ever seen
  under, collected BEFORE the first pass because the linking rows are about
  to go. Both protocols reach the same code: the 0.5.0 bus request (wired by
  `stapel_core.gdpr.register_gdpr_owner` in `apps.py` — erasure request,
  owner probe, legacy `user.deleted`) and the in-process
  `AnalyticsGDPRProvider`. The write-time de-duplication claims (§4) are in
  stapel-core's table, which erasure does not touch, and there is nothing to
  erase in it: since 0.10.1 a claim is a SHA-256 digest of the emitter and
  event id, never the id (a test searches the table for the erased anon and
  session ids after `erase_account`). Claims written by 0.10.0 carry the ids
  in clear until they age out or `analytics_purge_clear_claims` runs.
- **Retention** (`RETENTION_DAYS`, default 400 days), applied by
  `manage.py purge_analytics` / `stapel_analytics.tasks.purge_analytics_events`.
  `None` means keep forever, which for personal data is a decision —
  `analytics.W005` accepts either this horizon or the event store's own
  per-stream `RETENTION`.

- **A merge is not a delete** (`actions.handle_user_merged`, `user.merged`
  from stapel-auth). A guest account absorbed into an existing one on
  sign-in is the other half of an account's life cycle, and an app that
  answers only `user.deleted` has a silent wrong answer for it
  (`stapel_core.lifecycle.E001`). This module re-owns `Funnel.owner_id` onto
  the survivor — otherwise the survivor gets 403 on a funnel they authored
  as a guest, because an unowned funnel reads as an operator's object.

  **The event stream is re-keyed too**, through `store.rekey_subject` onto
  `eventstore.rekey` (core **0.54.0**): every row whose `user_hash` is the
  guest's becomes the survivor's, in one atomic, idempotent, silent call.
  `hash_user_id` is a FORWARD hash and the payload carries both raw ids, so
  both hashes are computable in the handler — the pseudonymisation never
  blocked this. What blocked it was the storage seam: the store was append /
  query / rollup / purge with **no update**, so a re-key meant read-all,
  append-under-the-new-hash, purge-the-old — three calls with no transaction
  spanning them, driven by an at-least-once handler, which counts one
  person's history TWICE when interrupted between the append and the purge.
  0.2.0 shipped that gap open rather than take the double count; core grew
  the primitive; 0.3.0 closed it.

  **The ad attribution moves too** (`attribution.merge_accounts`, 0.7.0).
  The guest half is often the one that arrived from an ad — it is the
  session that landed on the paid page and enrolled without signing up — so
  leaving its click on a row keyed to an id nothing will look up again means
  the survivor pays and the campaign that bought them is credited with
  nothing. The newer click becomes the survivor's, the other joins the
  survivor's `history`, and the guest's own history travels with it.

  The three writes are **not** in one transaction and cannot be — the funnel
  is in the platform database, the stream may be routed to another engine
  entirely. They do not need to be: every half is idempotent, so a
  redelivery after a partial success finishes the job and all three return 0.
  The stream half runs first, because it is the half that can fail for a
  reason outside this deployment's control; the attribution half runs last
  and its failure is logged, never raised — a marketing record must not
  replay a merge that is already done.

  A deployment that routed the analytics stream to a backend without `rekey`
  gets `RekeyUnsupported`, which is logged at ERROR and **not** raised (a
  poison pill the bus replays forever, over a storage choice rather than a
  transient fault); the funnel half still runs, and the residue is the old
  gap — the guest's rows keep their own `user_hash`, a funnel counts them as
  a second subject, and a later erasure of the survivor reaches them only by
  the anon linkage (`erasure.linked_anon_ids`), which is a side effect of
  same-device promotion, not a guarantee.
  `tests/test_user_merged.py::TestTheEventStreamFollowsTheSurvivor` and
  `::TestAStoreThatCannotReKey` are the two sides.

Declare the owner in the host:

```python
STAPEL_GDPR = {"DATA_OWNERS": [..., "analytics"]}
```

---

## 8. Server-side fan-out

Open adapter registry, same merge semantics as the event registry:

```
built-ins  <-  ADAPTERS  <-  register_adapter()
```

An entry merges OVER its built-in and `config` merges one level deep, so a
host names a URL without restating a handler it did not write. `None`
removes.

```python
STAPEL_ANALYTICS = {
    "ADAPTERS": {
        "webhook": {"enabled": True, "config": {"url": "https://collect…"}},
        "posthog": {"handler": "app.analytics.posthog", "enabled": True},
    }
}
```

Built-ins: `webhook` (POST the batch as JSON, through the fleet's SSRF guard)
and `log` (dev mirror of the frontend's console provider). **Both ship
disabled** — the webhook has no URL to send to, and writing every analytics
event into the application log puts the data the PII guard just protected
into a log aggregator nobody scoped.

**Delivery is out of band, never inline** (design §3: delivery goes through
the outbox, not inline). Recording appends to the store and emits
`analytics.events.recorded` inside the same transaction; that Action travels
comm's transactional outbox and the consumer in `actions.py` calls the
adapters. Nothing a third-party adapter does can be paid for by the browser
that sent the batch.

A failing adapter is **contained**, not retried: the store is the record,
fan-out is a mirror, and re-raising would re-deliver the batch to the
adapters that succeeded. Recovery is explicit and idempotent by range:

```
python manage.py analytics_fanout --since 2026-08-24T00:00:00Z --adapter posthog
```

A vendor SDK is never a built-in: it is one file in the app layer plus one
line of settings — which is exactly the fast-track contribution class
analytics-standard §5 describes.

### Offline click conversions — the same seam, pointing the other way

Fan-out mirrors *events* to vendors. The conversion uploader sends
*outcomes* back to one: Google Ads offline conversion import. A click is
measured in the browser; the deal it led to closes on the phone a week
later, and until that outcome is reported back the bidding is optimizing
for form submissions instead of for revenue.

```python
call("analytics.upload_click_conversion", {
    "click_id": "Cj0KCQ…",            # gclid | gbraid | wbraid
    "click_id_type": "gclid",
    "conversion_action": "customers/1234567890/conversionActions/42",
    "conversion_at": "2026-09-04T11:02:00Z",
    "clicked_at": "2026-08-30T09:14:00Z",   # optional, and load-bearing — see below
    "value": 4900, "currency": "EUR",
})
# -> {"status": "uploaded" | "rejected" | "skipped" | "pending", "reason"?: str}
```

**Why this one is durable when fan-out is not.** A failing fan-out adapter
is contained because the event store is the record and the mirror can be
rebuilt from it (`analytics_fanout --since`). A conversion upload has no
such second copy: the outcome exists in the host's own domain, and if this
module drops it nothing reconstructs it. So the conversion is written to
`ConversionUpload` first and uploaded second, and
`(click_id, conversion_action, conversion_at)` is unique — the same
conversion reported twice (a retried webhook, a replayed Action, an
operator re-running an importer) is one row and at most one upload.

**An order id is one conversion per action.** `conversions.enqueue(...,
order_id="", ad_user_data="", ad_personalization="")` stores the caller's
transaction id (at most 64 characters) and the two consent signals
(`""` / `"GRANTED"` / `"DENIED"`). A non-blank `order_id` is unique per
`conversion_action` (partial constraint `anl_conv_order_uniq`): a second
enqueue with a taken order id creates nothing and returns
`(existing_row, False)`, logging a WARNING when its click or time differ.
The order id never carries customer information — derive it (a hash), do
not paste an account id. These fields reach the feed (below); the push
door does not send them.

**The push door is the Google Ads API.** `deliver` (and the
`upload_click_conversions` task) call `ConversionUploadService`. Google is
migrating offline imports through that API to the Data Manager API
(support.google.com/google-ads/answer/14274408); a deployment starting now
should report through the conversion feed below. The scheduled file import
is a Data manager source and is not affected.

**Four statuses, and the fourth is the honest one.** `uploaded` and
`rejected` (Google's own message, verbatim) are terminal. `skipped` means
this module refused to send it. `pending` means the upload could not be
**attempted** — transport, quota, an expired token — the row is durable,
and the command retries it on an exponential, capped backoff. "Google said
no" and "we could not ask" must not share a status: the first is a fact
about the conversion, the second is a fact about the afternoon.

```
python manage.py analytics_upload_conversions --dry-run     # lists, writes NOTHING
python manage.py analytics_upload_conversions --limit 500
```

`--dry-run` writes nothing at all — not a status, not a reason, not the
attempt counter. An operator asking "what would go out" must not spend an
attempt from the budget that decides when a row is given up on.

**The drain is scheduled, not left to the host.** A library that owns a
retry owns the thing that runs it: `get_analytics_beat_schedule()` carries
the sweep alongside the retention purge, so a host that wires the schedule
gets the drain with it.

| entry | task | cadence |
|---|---|---|
| `analytics-purge` | `stapel_analytics.tasks.purge_analytics_events` | `PURGE_SCHEDULE` — `{"hour": 4, "minute": 30}` |
| `analytics-upload-conversions` | `stapel_analytics.tasks.upload_click_conversions` | `CONVERSION_UPLOAD_SCHEDULE` — `{"minute": "*/15"}` |

Quarter-hourly is a **quota** decision, not a latency one. Offline
conversions are reported against a 90-day window, so nothing is bought by
sweeping every minute and something is spent: one conversion is one Google
Ads API operation, and a Basic-access developer token gets 15,000 a day for
the whole deployment. At the task's default limit of 100 rows a pass, `*/15`
tops out near 9,600 uploads a day and leaves the rest of the budget for
everything else the host does with that token. An idle pass costs Google
nothing — `due()` is a database query, and no API call happens when nothing
is pending. It also sits above `GOOGLE_ADS_RETRY_BASE_SECONDS` (300), so the
sweep never races a row's own backoff.

The command and the beat entry are **one code path**:
`analytics_upload_conversions` calls `tasks.upload_click_conversions`
rather than reimplementing the loop, because two copies of "which rows are
due and what happens to them" would eventually disagree about exactly the
thing an operator runs the command to check. `--dry-run` is the one branch
that stays out of it — it must write nothing, and the task writes.

**The 90-day window, and what this module can honestly enforce.** Google
refuses a conversion whose CLICK is older than
`GOOGLE_ADS_CONVERSION_WINDOW_DAYS`. That distance is click → conversion,
and a conversion event does not carry the click time — hence the optional
`clicked_at`:

| input | rule enforced locally | what it proves |
|---|---|---|
| `clicked_at` given | `conversion_at - clicked_at > window` | Google's actual rule |
| `clicked_at` absent | `now - conversion_at > window` | strictly weaker: never skips a conversion Google would have taken, but lets through ones it rejects |

The fallback is documented rather than dressed up. A conversion that
passes it and fails at Google comes back `rejected` with Google's reason,
not silently. Supplying `clicked_at` is the difference between a local
refusal and a wasted API call.

**Skips, and which of them are terminal.** `window` is terminal (time only
moves one way). A blank `conversion_action` is terminal — no configuration
change supplies an action the row never carried. Missing **credentials**
are NOT: the answer is `skipped` / `not_configured`, and the row stays
`pending`, because credentials arriving tomorrow should still upload
today's conversions, which are well inside the window. `analytics.W011`
warns when a backlog exists and nothing can send it.

**The SDK is optional.** `google-ads` carries a protobuf runtime; a library
that made every host install it to import `stapel_analytics.models` is a
library nobody mounts. The import happens inside
`conversions._client_class`, at call time — one seam, which is also the one
the tests stub. Install it with the extra:

```
pip install "stapel-analytics[google-ads]"
```

Without it, an upload attempt comes back `pending` with a reason naming the
missing package, and the row waits rather than dying.

---

### The attribution cookie — where the click id comes from

An upload needs a click identifier and, to be judged by the real rule, a
click *time*. Both arrive today through the narrowest door in the funnel:
the frontend reads them off the landing URL and posts them with the
registration. That works only when the visitor lands and signs up in the
same session on the same device. A visitor who lands on the marketing site
on Monday and signs up on Friday brings nothing, and the campaign that paid
for them is credited with nothing.

`AttributionCookieMiddleware` closes that gap by reading a cookie the
marketing site left on the apex domain:

```python
STAPEL_ANALYTICS = {
    "ATTRIBUTION_COOKIE": {
        "NAME": "acme_attr",          # empty (default) = capture is off
        "FORMAT": "base64url_json",
        "FIELDS": {"id": "id", "type": "src", "ts": "ts"},
        "FIRST_TOUCH": False,         # default; True = the 0.6.0 rule
        "URL_PARAM": "click_id",
    },
}
MIDDLEWARE = [..., "stapel_analytics.middleware.AttributionCookieMiddleware"]
```

The site writes `NAME=base64url({"id": "<click id>", "src": "gclid", "ts":
<unix seconds>})` on `Domain=.example.com`, `HttpOnly`, `Secure`,
`SameSite=Lax`, ninety days — so every request the browser makes to the
application carries it and no script on any subdomain can read it. That
`HttpOnly` is why the decode is a server job at all.

**What the middleware does, per request.** On any request whose user is
authenticated — an anonymous *account* included, because a guest enrolment
is an account and it can pay — with a decodable cookie present, it compares
that cookie's click against whatever the account is already attributed to
and writes one `UserAttribution` row when the cookie is newer: `click_id`,
`click_id_type`, `clicked_at` (from `ts`), `captured_at` (now),
`source="cookie"`, plus the record it replaced appended to `history`. It
runs **after** the view, so it sees whichever of the fleet's two
authentication paths resolved the user, and mount it after the
authentication middleware — the end of `MIDDLEWARE` is the usual answer.
`analytics.W013` fires when the cookie is named and the class is not
mounted.

**Last touch wins** (it was first touch through 0.6.0). The platform is
being told which click produced a payment, and that is the click that closed
the sale, not the one that opened the account: a person who landed in July,
returned through a September ad and subscribed that evening was bought by
September. So a stored attribution is replaced by a **strictly newer** click
— by `clicked_at`, never by arrival order — whichever door it came through,
and the door stops being the tiebreaker: an explicit attribution the
frontend posted keeps its precedence only while it is also the newer click.
Equal is not newer, which is what keeps the cookie from costing a write on
every request it rides. `FIRST_TOUCH: True` restores the old rule.

The `URL_PARAM` still stands the cookie down, but for one request and for a
narrower reason: the explicit write is in flight (in the view this wraps, or
in another service entirely), so there is nothing stored yet to compare
click times against. From the next request on the ordinary rule decides.

**The first touch is kept, not lost.** Each superseded record is appended to
`history` on the row — `{click_id, click_id_type, clicked_at, captured_at,
source, expired}`, oldest first, bounded at `attribution.HISTORY_LIMIT`
(10). The cap drops from the **middle**: the oldest entry survives however
many clicks follow it, because a cap that evicted the first touch would
throw away the one thing the column exists for. `attribution_as_dict` — and
therefore the DSAR export — carries it.

**A merged guest brings its attribution with it.** `user.merged` is the one
place a second attribution for the same person turns up, and the guest half
is often the paid one: the session that landed on the ad and enrolled
without signing up. `attribution.merge_accounts` (wired into
`actions.handle_user_merged`) moves it onto the survivor under the same
rule — the newer click becomes the survivor's, the other joins the history,
and the guest's own history travels with it. An anonymous account that
*upgrades in place* keeps its user id, so its row is already the right row
and nothing moves.

**Enqueue the conversion against the current click.**
`conversions.enqueue_for_user(user, conversion_action=…, conversion_at=…,
value=…, currency=…)` reads the row and enqueues the click id **and** the
click time that are stored *now* — which under last touch is the click that
closed the sale. A payment path that cached an identifier at registration
and enqueued it weeks later would report the wrong one. It answers `None`
when the account has no attribution (the ordinary case) or carries an
identifier this feed has no column for.

**Ninety days is checked at capture.** A cookie lives ninety days, so a
click read out of one is routinely at the edge of Google's window. Such a
record is stored with `expired=True` rather than dropped: it is still the
honest answer to "where did this account come from", and the flag is what
keeps a conversion path from enqueueing an upload that can only ever be
settled `expired`. The conversion path reads the row at payment time — a
Stripe webhook carries no cookie — and passes `clicked_at`, which is what
turns the module's weaker fallback rule into the platform's real one.

**Malformed is never an error.** The cookie is somebody else's string. Every
decode failure is dropped and counted
(`analytics.attribution_cookie.malformed`, labelled by reason; captures
count as `analytics.attribution_cookie.captured`), and nothing it can
contain may fail a request.

**Every platform is stored; only Google's are fed.** `CLICK_ID_TYPES`
admits `yclid`, `fbclid` and `ttclid` alongside the three Google takes,
because where an account came from is worth knowing whatever platform sent
it. The conversion feed filters by type, so a `yclid` row never reaches a
file whose columns are Google's. **Follow-up:** a Yandex Direct feed is a
separate file with its own columns and its own upload rules — it is not a
widening of this one.

The row is personal data and leaves the same way everything else here does:
`erasure.erase_account` deletes it and the DSAR export carries it.

### The conversion feed — the same outbox, pulled instead of pushed

The uploader above needs an OAuth client, a refresh token and a developer
token that is granted per account and can be refused. A deployment that
cannot get one has no way to report an offline conversion at all, and the
rows pile up in a table nothing drains. So the same outbox is also servable
as a **file the ad platform fetches itself** — its data manager connects to
an HTTPS source on a schedule it owns, and no credential of ours is
involved.

```
GET /<mount>/api/v1/conversions/google-ads.csv
Authorization: Basic base64(<any username>:<CONVERSION_FEED_TOKEN>)
# or: Authorization: Bearer <CONVERSION_FEED_TOKEN>
# or, for a fetcher that can only be given a URL: ?token=<...>
```

Basic is the door Google's data manager walks through — its HTTPS
connector offers a URL, a username and a password, no bearer and no custom
header — so the token is the **password** and the username is ignored
unless `CONVERSION_FEED_USERNAME` pins it. A fetcher that can send a
password must not be given the token in the URL.

```
Google Click ID,GBRAID,WBRAID,Conversion Name,Conversion Time,Conversion Value,Conversion Currency,Order ID,Ad User Data,Ad Personalization
Cj0KCQjw…,,,Purchase (offline import),2026-09-04 11:02:00+03:00,49,EUR,,,
Cj0KCQjx…,,,Signup (offline import),2026-09-05 08:40:00+03:00,,,9f86d081884c7d659a2feaa0c55ad015,Granted,Granted
```

The three identifier columns are adjacent and first because the rule they
express is "exactly one of these is filled" — a gbraid written into the
gclid column is not a mistyped value, it is a row the import drops. Column
ORDER is not load-bearing: a data-manager connection maps columns by header
name in its wizard, which is also where these spellings are compared
against the template that account is shown.

**Two windows, and they are different in kind.**

| bound | setting | what it says |
|---|---|---|
| the click window | `GOOGLE_ADS_CONVERSION_WINDOW_DAYS` (90) | the platform refuses a conversion whose click is older, so such a row never reaches the file |
| the feed window | `CONVERSION_FEED_WINDOW_DAYS` (120) | how much history one response carries |

The feed window is deliberately **wider** than the click window. The puller
owns its own schedule and its own retries; a feed that dropped a row the
moment our retention said so would turn one missed fetch into one
permanently lost conversion. So a conversion appears in many consecutive
files and the platform deduplicates on (click id, conversion name,
conversion time).

**Serving does not consume.** The response is a pure function of (now, the
outbox): a re-read answers the same rows, and reading the feed never
changes a row's status. Two things it does do, both bookkeeping:

- it writes a **`ConversionFeedFetch`** receipt — `at`, `rows`, `remote`.
  A push knows it happened; a pull does not, and "has the first load
  landed yet" is the question this endpoint exists to make answerable. Ask
  it with `manage.py analytics_conversion_feed_status`, which prints the
  configuration and the last fetch and never prints the token.
- it settles rows whose click has aged out (below). A pull-only deployment
  runs no drain, so if the feed did not do this the outbox would only grow.

**`expired`, and why it is not `window`.** `window` says the conversion
happened too long after its click — a fact about the pair, true the moment
it was written down. `expired` says the pair was reportable when it arrived
and is not any more, because nobody reported it in time. One is the
caller's data, the other is our latency, and a backlog that could not tell
them apart could not be acted on. Both are terminal — nothing later makes a
click younger — so `conversions.expire_stale()` settles them `skipped` with
a log line naming the row, its click time and the window. It runs on both
doors: at the top of `tasks.upload_click_conversions` (where such a row
would otherwise spend a pass's `--limit` and an attempt from its own
give-up budget every quarter hour) and on every feed fetch.

**It ships off, and off means gone.** `CONVERSION_FEED_TOKEN` is empty by
default, and an empty token is a **404** — the file carries click
identifiers and payment values, and a library that shipped that open would
publish one deployment's conversions to anybody who guessed the path. A
configured feed answers **401** with `WWW-Authenticate: Basic
realm="conversions feed"` to a wrong or missing credential — the challenge a
fetcher may need before it sends the password it holds — compared with
`hmac.compare_digest` because a compare that returns early hands the token
over one character at a time. Every attempt is logged at INFO
(`stapel_analytics.feed`: scheme, status, rows, remote, user-agent — never
the credential), so "the first successful fetch by Google's connector" is a
line a host can grep for. Responses carry `Cache-Control: no-store`.

**Mounting the feed alone.** A service that installs this module only to
hand a platform a file has no collector to expose, and mounting the full
URLconf would put an anonymous ingest route on it as a side effect:

```python
path("billing/analytics/", include("stapel_analytics.urls_feed"))
# -> /billing/analytics/api/v1/conversions/google-ads.csv
```

`urls_feed` re-exports the very same pattern objects `urls_v1` mounts, so
the two doors can never become two different paths. It is also its own
capability gate (`analytics.conversion_feed`).

**The `Conversion Name` column is the whole match.** The import finds the
conversion action by its DISPLAY name in the ad account, character for
character — not by the resource name the API path uses, which stays
`conversion_action` on the row. A mismatch is not an error anywhere: the
fetch succeeds, the file parses, every row is dropped, and the conversion
count simply stays at zero. `analytics.W012` fires when the feed is on, no
`CONVERSION_FEED_CONVERSION_NAMES` map is set, and
`CONVERSION_FEED_CONVERSION_NAME` is empty or still the shipped
placeholder.

**One name per conversion action, and the feed fails closed.** A host that
reports more than one action (say a purchase and a signup) names each by
its resource name:

```python
STAPEL_ANALYTICS = {
    "CONVERSION_FEED_CONVERSION_NAMES": {
        "customers/1234567890/conversionActions/42": "Purchase (offline import)",
        "customers/1234567890/conversionActions/43": "Signup (offline import)",
    },
}
```

The serve rule is decided in `feed.feed_rows` on **every** fetch:

- a row with a non-empty `conversion_action` is served only under its entry
  in the map; a row whose action is not there is **not served** — it waits
  in the outbox (the next fetch re-reads it), and every fetch logs an ERROR
  with the count and the unmapped actions;
- `CONVERSION_FEED_CONVERSION_NAME` names only rows with an **empty**
  action — it never reaches a row that carries one;
- two map entries with one display name (compared case-insensitively) serve
  **nothing**, with an ERROR — the importer could not tell the actions apart.

A row under another action's name is a conversion bidding learns from and
cannot unlearn; a held-back row costs a delay. `analytics.E003` (equal
display names) and `analytics.W014` (outbox rows with an unmapped action,
a database check) repeat the rule at boot; the fetch never relies on them.
`analytics_conversion_feed_status` prints the map and what is held back.

`feed.FEED_SUPPORTS_ACTION_NAMES = True` (re-exported as
`stapel_analytics.conversions.FEED_SUPPORTS_ACTION_NAMES`) marks a feed with
this rule. A host that enqueues several actions checks it before enqueuing:
an older feed serves every row under the one name.

**Order ID and consent.** `Order ID`, `Ad User Data` and `Ad Personalization`
follow the click-conversion template
(support.google.com/google-ads/answer/7014069). The consent cells read
`Granted` / `Denied`, empty when the row carries no signal (the account's
import default applies); `Order ID` is the row's `order_id`, empty when
unset. `Conversion Value` is an empty cell — never `0` — when the row has no
value.

---

## 9. Settings — `STAPEL_ANALYTICS`

| Key | Default | What it decides |
|---|---|---|
| `EVENTS` | `{}` | merge-registry of event definitions; `None` removes |
| `EVENTS_FILE` | `None` | path to the project's `analytics/events.json` |
| `EVENTS_FILES` | `[]` | list of catalog paths (one per client), merged in order after `EVENTS_FILE` |
| `REGISTRY_MODE` | `"warn"` | `warn` (store+mark) / `reject` / `off` |
| `MAX_BATCH_SIZE` | `500` | events per batch; larger is refused whole |
| `MAX_BODY_BYTES` | `1048576` | request body cap (413) |
| `MAX_PROPS_BYTES` | `16384` | per-event props cap |
| `MAX_NAME_LENGTH` | `200` | longest event/page/source name |
| `WRITE_KEYS` | `{}` | `{write_key: source_name}` |
| `REQUIRE_WRITE_KEY` | `False` | **decision**: refuse an unkeyed batch (401) |
| `DEFAULT_SOURCE` | `"web"` | source when no key names one |
| `INGEST_AUTHENTICATION` | `[]` | authenticator dotted paths for the ingest view only |
| `MAX_CLOCK_SKEW_SECONDS` | `300` | a clock further ahead is corrected to server time |
| `MAX_EVENT_AGE_SECONDS` | `604800` | older events are refused as a stale replay; `0` disables |
| `DEDUPE_EVENT_IDS` | `True` | store an event whose `(source, event_id)` is already stored at most once (receipt `duplicates`, §4); env `DEDUPE_EVENT_IDS`; a no-op on a stapel-core without `eventstore.append_unique` |
| `INGEST_THROTTLE_RATE` | `None` | per-client-IP DRF rate for the ingest view (`"120/min"`); `None` = off |
| `INGEST_STATS_STREAM` | `"analytics.ingest"` | stream of the refusal counters (§11); `None` = not recorded |
| `FLUSH_TIMER_SECONDS` | `5.0` | upper bound on buffer residence of accepted events in one process; `0` = no timer |
| `PII_MODE` | `"reject"` | **decision**: `reject` / `strip` / `warn` / `off` |
| `USER_HASH_SALT` | `""` | **decision**: a salt breaks the frontend funnel join |
| `MAX_ID_LENGTH` | `128` | anon/session id truncation |
| `STREAM` | `"analytics"` | event-store stream name |
| `RETENTION_DAYS` | `400` | **decision**: `None` = keep forever |
| `PURGE_SCHEDULE` | `{"hour": 4, "minute": 30}` | beat cadence for the purge |
| `CONVERSION_UPLOAD_SCHEDULE` | `{"minute": "*/15"}` | beat cadence for the conversion-outbox drain (§8) |
| `QUERY_PAGE_SIZE` | `1000` | rows per store page on a report/erasure pass |
| `MAX_REPORT_EVENTS` | `200000` | scan ceiling; a report past it is `truncated` |
| `DASHBOARD_ENABLED` | `True` | register the admin dashboard (§11) |
| `DASHBOARD_MAX_EVENTS` | `200000` | rows one dashboard render reads, newest first; past it the page says "window truncated" |
| `DASHBOARD_PAGE_SIZE` | `5000` | rows per store page during the dashboard pass |
| `DASHBOARD_CACHE_SECONDS` | `300` | cache lifetime of a computed dashboard (per window + funnel) |
| `DASHBOARD_TOP_N` | `20` | rows in the top-events / top-pages / clients tables |
| `FUNNELS` | `{}` | funnels declared by the project spec (read-only over the API) |
| `DEFAULT_FUNNEL_WINDOW_SECONDS` | `604800` | window when a funnel names none |
| `MAX_FUNNEL_STEPS` | `12` | steps per funnel |
| `MAX_FUNNELS_PER_OWNER` | `50` | authored funnels per user |
| `ADAPTERS` | `{}` | merge-registry of fan-out adapters; `None` removes |
| `FANOUT_ENABLED` | `True` | emit `analytics.events.recorded` at all |
| `FANOUT_BATCH_SIZE` | `200` | events per fan-out Action |
| `COMM_BRIDGE` | `{}` | `{action_name: event_name \| spec}` |
| `SERVER_SOURCE` | `"server"` | source on bridged / `track()` events |
| `MAX_PAGE_SIZE` | `100` | cap on the funnel listing (`?limit=` may ask for less) |
| `LEGACY_INGEST_ALIAS` | `True` | mount `/analytics/api/events` for the shipped facade |
| `GOOGLE_ADS_DEVELOPER_TOKEN` | `""` | **secret**, from the environment; empty = uploads answer `not_configured` |
| `GOOGLE_ADS_CLIENT_ID` | `""` | **secret**, OAuth client of the uploading app |
| `GOOGLE_ADS_CLIENT_SECRET` | `""` | **secret** |
| `GOOGLE_ADS_REFRESH_TOKEN` | `""` | **secret**, the offline OAuth grant |
| `GOOGLE_ADS_LOGIN_CUSTOMER_ID` | `""` | manager (MCC) account, only when one is in the path |
| `GOOGLE_ADS_CUSTOMER_ID` | `""` | the advertiser account uploads are written to (dashes stripped) |
| `GOOGLE_ADS_API_VERSION` | `None` | pin the Google Ads API version; `None` = the SDK's default |
| `GOOGLE_ADS_CONVERSION_WINDOW_DAYS` | `90` | Google's click→conversion horizon (§8) |
| `GOOGLE_ADS_RETRY_BASE_SECONDS` | `300` | backoff base for an upload that could not be attempted |
| `GOOGLE_ADS_RETRY_MAX_SECONDS` | `86400` | backoff cap |
| `GOOGLE_ADS_MAX_ATTEMPTS` | `8` | attempts before a row is given up on (`rejected` / `max_attempts`) |
| `ATTRIBUTION_COOKIE` | see §8 | the advertising cookie to capture; `NAME` empty = capture off |
| `CONVERSION_FEED_TOKEN` | `""` | **secret**, the feed's token — Basic password, bearer or `?token=`; empty = the endpoint 404s |
| `CONVERSION_FEED_USERNAME` | `""` | the Basic-auth username the feed insists on; empty = any username |
| `CONVERSION_FEED_WINDOW_DAYS` | `120` | how much history one feed response carries |
| `CONVERSION_FEED_CONVERSION_NAME` | `"Offline conversion"` | the `Conversion Name` of rows with NO conversion action — must match the ad account's display name |
| `CONVERSION_FEED_CONVERSION_NAMES` | `{}` | `{conversion action resource name: display name}`; a row with an action is served only under its entry, an unmapped action is not served, equal display names serve nothing |
| `SUBJECT_RESOLVER` | `…ingest.default_subject` | dotted path: what "the same person" means |
| `PII_GUARD` | `…privacy.looks_like_pii` | dotted path: the PII heuristic |

`SUBJECT_RESOLVER` and `PII_GUARD` are `import_strings` members: they NAME
CODE, so they are never readable from an environment variable.

### System checks

| Id | Level | Fires when |
|---|---|---|
| `analytics.E001` | Error | the default event store is used and `stapel_core.django.eventstore` is not installed |
| `analytics.E002` | Error | a catalog file (`EVENTS_FILE` or an entry of `EVENTS_FILES`) cannot be read or parsed; one finding per file |
| `analytics.E003` | Error | the feed is on and `CONVERSION_FEED_CONVERSION_NAMES` maps two actions to one display name (the feed serves nothing) |
| `analytics.W001` | Warning | nothing beyond the built-ins is declared |
| `analytics.W002` | Warning | `PII_MODE = "off"` |
| `analytics.W003` | Warning | `REGISTRY_MODE = "off"` |
| `analytics.W004` | Warning | a funnel names steps outside the registry |
| `analytics.W005` | Warning | no retention horizon anywhere |
| `analytics.W006` | Warning | an enabled adapter cannot deliver |
| `analytics.W007` | Warning | the comm bridge targets unregistered events |
| `analytics.W008` | Warning | `USER_HASH_SALT` is set (the join breaks) |
| `analytics.W009` | Warning | `analytics` is not in `STAPEL_GDPR["DATA_OWNERS"]` |
| `analytics.W010` | Warning | `REQUIRE_WRITE_KEY` on with no `WRITE_KEYS`; silent when no URL routes to the collector (`IngestView` not mounted, e.g. a feed-only service) |
| `analytics.W011` | Warning | click conversions are queued and the Google Ads credentials are incomplete |
| `analytics.W012` | Warning | the conversion feed is on, no name map is set, and its conversion name is empty or still the placeholder |
| `analytics.W014` | Warning | database check: the feed is on and outbox rows carry a conversion action missing from `CONVERSION_FEED_CONVERSION_NAMES` (held back) |
| `analytics.W013` | Warning | `ATTRIBUTION_COOKIE['NAME']` is set and `AttributionCookieMiddleware` is not in `MIDDLEWARE` |
| `analytics.W015` | Warning | the host set `DASHBOARD_ENABLED` itself (settings dict, flat setting or environment) and no event is declared: the funnel builder is empty and every track counts as unregistered. With the default value W001 alone reports the missing catalog (its hint names the dashboard) |
| `analytics.W016` | Warning | `check --deploy` only: `REQUIRE_WRITE_KEY` is off; silent when `REQUIRE_WRITE_KEY` is on or the stapel-core posture declares the `prototype` stage. New in 0.9.0: a deployment running `check --deploy --fail-level WARNING` fails until it sets write keys. Silent, like W010, when the collector is not mounted |
| `analytics.W018` | Warning | write-time de-duplication is on and stapel-core's migration `stapel_eventstore.0002_eventidclaim` is not applied (ingest appends without de-duplication until it is) |
| `analytics.W019` | Warning | the claim table still holds 0.10.0 claims with anon/session ids in clear (until they age out or `manage.py analytics_purge_clear_claims` runs; removed in 0.11.0) |
| `analytics.W017` | Warning | write-time de-duplication is on and `STAPEL_EVENTSTORE["CLAIM_RETENTION_DAYS"]` is shorter than `MAX_EVENT_AGE_SECONDS` (a re-send arriving in between is stored twice) |

---

## 10. comm surface, commands, and the open follow-ups

**Functions** (`schemas/functions/`): `analytics.track`,
`analytics.event_registry`, `analytics.funnel_report`,
`analytics.upload_click_conversion`.
**Emits** (`schemas/emits/`): `analytics.events.recorded`, plus the GDPR
receipts `gdpr.section.erased` / `gdpr.owner.alive`.
**Consumes** (`schemas/consumes/`, documentation only — `autoload_schemas`
registers `emits/` and `functions/`): `gdpr.erasure.requested`,
`gdpr.owner.probe`, `user.deleted`, `user.merged`, plus whatever
`COMM_BRIDGE` names.

**Commands**: `analytics_event_registry`, `analytics_funnel_report`,
`analytics_fanout`, `analytics_upload_conversions`,
`analytics_conversion_feed_status`, `purge_analytics`.

**Follow-ups filed here rather than left implicit:**

1. `@stapel/analytics` should target `/analytics/api/v1/events` and send
   `anon_id` / `session_id`; then `LEGACY_INGEST_ALIAS` can default to
   `False` and be removed a minor later.
2. The frontend's `pii.ts` should adopt the ISO-8601 exemption this module
   ships (§7), so the two guards are identical again rather than
   one-directionally compatible.
3. `post_json` in `transport.py` duplicates the POST shape stapel-webhooks
   also carries around core's GET-only `fetch_bytes`. Both are waiting on a
   `post_bytes` in `stapel_core.net`.
4. ~~The funnel DASHBOARD of analytics-standard §3 is not built~~ — **done
   in 0.9.0** as a Django admin page (§11). Residual: no period-over-period
   comparison on the page (the `/funnels/<slug>/report?compare=1` API has
   it), and no daily pre-aggregate (§11 says when to add one).
5. Erasure purges by a JSON payload key, which is correct on every backend
   and slow on a large Postgres stream. The scale-out answer is the event
   store's own (`STAPEL_EVENTSTORE["ROUTES"]` to a column-store backend),
   not a schema here.
6. ~~`stapel_core.eventstore` needs an **atomic subject re-key**~~ —
   **done, core 0.54.0 / analytics 0.3.0.** `eventstore.rekey()` shipped and
   `user.merged` now moves the stream as well as the funnels (§7). The
   primitive went into core, as argued: every library that meters through
   that seam had the same hole. Residual: a deployment that ROUTES the
   analytics stream to a backend without `rekey` still keeps two subject keys
   for one person, logged at ERROR rather than silently.

7. **`ConversionUpload` is outside the erasure provider, and that is a gap
   this release states rather than hides.** A click id is an online
   identifier: rows here are personal data by the same argument §7 makes
   about event rows. They are not erasable today because the row carries
   no subject key — it holds a click id and nothing that says whose click
   it was, deliberately, so it cannot pretend to know. Two honest ways
   out, and the next minor picks one: give the row an optional
   `user_hash` filled by callers that have it (erasable, and one more
   place the hash exists), or give the table a short retention of its own
   — a settled upload has no reason to outlive the window it was uploaded
   against. Until then a deployment that uploads conversions should treat
   the table as in scope for its own retention policy and say so in its
   record of processing.

8. **A host that keeps a SECOND attribution store has to apply the same
   rule, and this library cannot make it.** Last touch (0.7.0) is enforced
   over the rows in `UserAttribution`. A deployment whose registration path
   also stores a click identifier elsewhere — `stapel_auth.attribution`,
   answered over comm as `auth.signup_attribution` — resolves the two at
   conversion time in its own code, and if that resolution still prefers
   the explicit door unconditionally then the deployment is first-touch no
   matter what this module stores. The rule to port is the one in
   `attribution.is_newer`: compare click times, and treat a record that
   knows only `captured_at` as beaten by a click made after that capture.
   The clean answer is for the signup door to write THROUGH
   `attribution.record(user, decoded, source="signup")` so there is one row
   and one rule; that is a fleet change, not a change here.

---

## 11. The admin dashboard

A small server-rendered page in the Django admin over first-party analytics:
`/admin/analytics/analyticsdashboard/` (wherever the host mounts the admin).
No JavaScript, no external asset, no chart library: charts are inline SVG
built from presenter-computed geometry, styles are one same-origin
stylesheet (`static/stapel_analytics/dashboard.css`), tooltips are SVG
`<title>`. It follows the stock admin theme, light and dark. Strings go
through Django i18n; a `ru` catalog ships in `locale/`.

### Enabling it

```python
INSTALLED_APPS = [..., "django.contrib.admin", "stapel_core.django.eventstore",
                  "stapel_analytics"]
STAPEL_ANALYTICS = {
    "EVENTS_FILES": [BASE_DIR / "analytics/catalogs/web.events.json",
                     BASE_DIR / "analytics/catalogs/app.events.json"],
    # DASHBOARD_ENABLED is True by default
}
```

`manage.py migrate` applies `analytics.0007` — a proxy model
(`AnalyticsDashboard`), no table — which creates the permission. Then grant
it to the people who may see it:

```python
from django.contrib.auth.models import Group, Permission
group, _ = Group.objects.get_or_create(name="Analytics viewers")
group.permissions.add(Permission.objects.get(
    content_type__app_label="analytics", codename="view_analyticsdashboard"))
user.groups.add(group)     # user.is_staff must be True as well
```

**Access** = `is_active` + `is_staff` + `analytics.view_analyticsdashboard`
(superusers hold every permission). Anyone else: the admin's login redirect
(non-staff) or 403 (staff without the permission). The admin index lists the
entry only for holders. **Never grant it to a tenant-level role** (a
workspace admin, a moderator): the page aggregates
every tenant's events of the deployment. No stapel-core nav link is
registered, because a nav link's audience is all staff; a host whose staff
all hold the permission adds one via `STAPEL_ADMIN["NAV_LINKS"]`. Saving a
funnel from the page additionally needs `analytics.add_funnel`.

### Tiles

Over a window of **today / 7 days / 30 days**, cut at local midnight in the
project `TIME_ZONE`:

- **Ingestion health**: per source, the last event time (within the window)
  and events in the last hour; unregistered event names with counts;
  rejected events and refused requests by reason (from the counters below);
  duplicate event ids seen.
- **Events per day**; **active per day**: signed-in users (`user_hash`),
  devices (`anon_id`), sessions — with a table view.
- **Top events** (count, distinct subjects, share), **top pages** (the
  `page` names, i.e. route patterns), **clients** (source x platform x app
  version from the batch `context`).
- **Funnel**: pick 2-5 declared events in order (or open a saved / declared
  funnel); counts and conversion per step within the window, per subject
  (`SUBJECT_RESOLVER`: user hash, else anon id, else session), with the
  funnel's conversion window measured from the first step. There is **no
  anonymous-to-signed-in stitching**: a person who starts anonymous and
  signs in mid-funnel is two subjects (anon id, then user hash), so that
  path reads as not converting; the page says so under the funnel. "Save
  funnel" writes an ordinary `Funnel` row (the name as the title, ordered
  event names validated against the registry) — the existing table, so no
  new model. The slug is ASCII (`SlugField`, routed as `<slug:…>`): an ASCII
  name is slugified (`Open to done` → `open-to-done`); a name with any
  non-ASCII character gets its ASCII part plus a short hash of the whole
  name (`Café checkout` → `cafe-checkout-<8 hex>`, an emoji or a Cyrillic
  name → `funnel-<8 hex>` or `<ascii part>-<8 hex>`). A slug that already exists is refused, never
  overwritten.

Only aggregates are rendered. No `user_hash`, anon id or session id ever
reaches the template, and there is no per-subject drill-down; raw rows stay
in the event-store admin at HIGH clearance. Tests assert that the HTML of
every window and the cached object contain none of the seeded subject ids.
Every client-chosen string (event and page names, sources, platform, app
version) is autoescaped, in tables and in SVG `<title>`s alike.

### What the page exposes, and what it does not

- **Aggregates at n = 1.** Counts are not suppressed below a threshold. A
  staff member who knows one person's habits (the only user of a rare
  platform/version, the only event in "today") can single out that
  person's behaviour from the aggregates in a narrow window. That is
  acceptable for the named platform staff the permission is granted to, and
  it is the reason the permission must never go to a tenant-level role.
  k-anonymity suppression of small cells is a follow-up, not in 0.9.0.
- **No tenant filter.** Every tenant's events of the deployment are counted
  together (see "Access" above).
- **Not delivered vs the plan**: a source filter, a custom date range,
  stacked per-source bars, and period comparison for saved funnels. The
  page offers today / 7 days / 30 days over all sources.

### Query design and limits

The rows live in stapel-core's event store: one table, stream `analytics`,
an index on `(stream, ts, id)`, everything else in a JSON payload. The
dashboard therefore makes **one bounded pass** per render: a newest-first
walk of the window (`DASHBOARD_PAGE_SIZE` rows per keyset page), capped at
`DASHBOARD_MAX_EVENTS` rows, every tile computed from that walk in Python.
A capped walk drops the OLDEST part of the window and the page shows a
"window truncated" banner naming the cut-off time. Duplicate event ids are
removed at read time by the same key as at write time (source, emitter,
id — §4; before 0.10.0 it was `(source, event_id)`, which collapsed two
installations sharing an id into one): since 0.10.0 the ingest drops
them at write time (§4), so the read-time pass only catches rows stored
before that (or with `DEDUPE_EVENT_IDS` off) and is removable once they age
out. A second, small walk reads the refusal counters and the write-time
duplicate counter ("Re-sent events dropped at ingest"). The result is cached for
`DASHBOARD_CACHE_SECONDS` per (window, funnel steps, active time zone,
package version); `?refresh=1` recomputes. A cache miss is single-flight per
process: one request computes a key, concurrent ones wait and read its
result (concurrent refreshes share one compute too). The locks are 32
stripes, so two keys in one stripe also wait for each other. "Window truncated"
means rows were actually left out: the walk reads one row past the cap to
tell "exactly `DASHBOARD_MAX_EVENTS` rows" from "more".

Measured on PostgreSQL 16 (synthetic rows spread evenly over 30 days, one
worker, uncached render of `compute()`), see the 0.9.0 CHANGELOG for the
table. Roughly 10-12 microseconds per row: 200 000 rows is about 2.5 s,
which is why the cap is 200 000.

**No index is added.** The event-store table belongs to stapel-core, and the
time-range walk is already served by `(stream, ts, id)`. Day bucketing
happens in Python (bisecting the timestamp into local midnights), so no
expression index is needed for it. What core WOULD need for SQL-side
aggregation: an expression index on `(stream, (payload->>'name'), ts)` for
per-name counts, and on `(payload->>'user_hash')` for erasure (§10, item 5) —
both on the partitioned `EventRecord`, both core's decision.

### When to add a daily pre-aggregate (extension point)

Add it when a window regularly hits the cap (the banner shows up on the
7-day view) or an uncached render takes more than about 3 s. The shape: a
nightly beat task writing, per closed local day, counts per (source, name,
kind), per-day distinct users / devices / sessions, and the per-source
counts the health tile needs, into core's `EventRollup` (`into=
"analytics_daily"`); the live walk then covers only today. The seam is
`stapel_analytics.dashboard.compute`: replace the walk for closed days with
a read of the aggregate. Distinct counts over a multi-day window cannot be
summed from daily distincts; the aggregate stores per-day values (as the
page shows them) and the window totals either come from a sketch
(HyperLogLog) or stay "sum of daily". Funnels keep using the raw walk,
bounded by `MAX_REPORT_EVENTS`. Not built in 0.9.0.

### Ingest visibility

- **Refusal counters.** Every refused event (`pii`, `props_too_large`,
  `too_old`, `invalid_ts`, `unregistered` in `reject` mode, ...) and every
  refused request (`write_key`, `batch_shape`, `batch_too_large`,
  `body_too_large`, `rate`), plus each batch whose context was redacted
  (`pii_context`, events kept), is counted as `(source, reason, count)` in the
  stream `INGEST_STATS_STREAM` (default `analytics.ingest`). Counters are
  coalesced per process and NEVER written on the request path, with or
  without `BUFFER_SYNC`: their own timer writes at most one row per
  (source, reason) per `FLUSH_TIMER_SECONDS` per process (5 s when that is
  0), and flushes the event store's buffer right after, so the rows reach
  the table within one interval even without `BUFFER_SYNC`; plus a flush at
  exit. The key space is bounded: a source that is not
  a configured one (a `WRITE_KEYS` value, `DEFAULT_SOURCE`, `unknown`,
  `unkeyed`) is counted as `unknown`, names are cut to 64 characters, and
  past 64 distinct keys in one window the rest goes to
  `("unknown", "overflow")`. An unauthenticated flood therefore costs a
  handful of rows per worker per interval, not one INSERT per refused
  request. A forked worker starts with no pending counts (the parent keeps
  and writes its own). The dashboard shows counters up to one interval
  late. No payload, no IP, no user agent, no subject id. A bad write key is
  counted under the source `unkeyed` (the key itself is not stored); a
  throttled or oversized request under `unknown` (the body is not read). The
  stream is purged by `purge_analytics` with `RETENTION_DAYS`. A 429 from a
  throttle in front of this service (an edge proxy, a host middleware) is
  invisible here.
- **Duplicate counter.** Events the ingest did not store because their
  `(source, event_id)` already was (§4) are counted per source in the same
  stream, same timer and bounds, as rows `{"source", "kind": "duplicate",
  "count"}` (no `reason`). They are not refusals and the refusal tile never
  sums them; the dashboard shows them as "Re-sent events dropped at ingest"
  next to the read-time "Duplicate event ids" tile.
- **Throttle.** `INGEST_THROTTLE_RATE = "120/min"` adds a per-client-IP DRF
  throttle (`stapel_analytics.throttle.IngestRateThrottle`) to the ingest
  view, AFTER the host's own `DEFAULT_THROTTLE_CLASSES` (they keep applying;
  before 0.9.0 the view had no throttles of its own and the host's applied
  alone). Off by default. The IP exists only in the cache key for the rate
  window. Consumer notes:
  - It keys on `stapel_core.security.proxy.client_ip`. Behind a proxy, set
    `STAPEL_SECURITY["TRUSTED_PROXY_HEADER"]` AND make the proxy OVERWRITE
    that header (nginx `proxy_set_header X-Real-IP $remote_addr;`), never
    append to a client-supplied one: an appended `X-Forwarded-For` lets a
    client choose its own key and walk past the limit.
  - It counts in the default cache. With `LocMemCache` every worker process
    counts on its own (the effective limit is rate x workers); use a shared
    cache (Redis, Memcached, the database cache) for the throttle and for
    the dashboard cache, which otherwise computes once per worker.
- **Buffer residence.** Events that carry an id are written before the 202
  whenever write-time de-duplication is active (§4): their claim and their
  row commit together, so no buffer holds them. The rest of this item
  applies to keyless events, and to every event with dedupe off.
  `STAPEL_EVENTSTORE["BUFFER_SYNC"] = True` writes
  every accepted batch before the 202 (one bulk INSERT per batch; loss
  window on a killed worker: none). Without it, the event store buffers
  writes per process, and this module arms a one-shot timer on each
  buffered append: the buffer (and the refusal counters) are flushed at most
  `FLUSH_TIMER_SECONDS` (default 5 s) after the first pending row, by a
  daemon thread that closes its own database connection. Loss window on a
  SIGKILL / OOM-killed worker: the rows accepted by that process in the last
  `FLUSH_TIMER_SECONDS`. A graceful exit flushes (atexit).

### Hash golden vectors

`docs/vectors/hash_user_id.json` (shipped in the wheel) holds golden vectors
for `hash_user_id`: `hex(sha256(utf8(str(salt) + str(user_id))))`, plain
concatenation, unsalted and salted, including a case-sensitivity case and a
non-ASCII id. Client libraries (the web facade, the native collector) copy
this file into their tests and must produce the same values; the backend
suite asserts it (`tests/test_ingest_visibility.py`). Hash the canonical
form of the account id (a UUID lowercase with hyphens), or the erasure join
breaks silently.
