"""The storage seam — this module's whole relationship with the event store.

stapel-analytics owns no event table. Rows go to
``stapel_core.eventstore``, the fleet's append-only stream primitive (the
module-roadmap row says analytics writes through the eventstore seam; storage
design §1). That seam is already the design's "partitionable table, retention
is a setting": the default Postgres backend time-partitions the
raw table, and a deployment at scale routes the ``analytics`` stream to
another backend with one settings line and no release here::

    STAPEL_EVENTSTORE = {"ROUTES": {"analytics": "…ClickHouseEventStore"}}

Everything analytics-shaped therefore lives in the row's JSON payload
(``name``/``kind``/``props``/``anon_id``/``user_hash``/``session_id``/
``source``), which is also what makes subject-scoped erasure work: the store
purges by payload key, so "forget this person" is one call and not a
migration (see ``erasure.py``).

Keeping the seam in one small module is the point — no other file in this
package imports ``stapel_core.eventstore``, so the day a deployment needs a
different store, there is exactly one file to read.
"""
from __future__ import annotations

import atexit
import logging
import os
import threading
import time
from datetime import datetime
from typing import Iterable, Iterator, Mapping

logger = logging.getLogger(__name__)


def _rekey_unsupported():
    """The store's "this backend cannot re-key" type, re-exported.

    A caller has to be able to name the condition to handle it, and naming it
    by importing ``stapel_core.eventstore`` would put the store API back into
    a second file — the one thing this module exists to prevent (and the
    thing ``tests/test_store.py::TestSeamIsolation`` fails on). So the type
    comes through here, like everything else about the store does.
    """
    from stapel_core.eventstore import RekeyUnsupported

    return RekeyUnsupported


def __getattr__(name):
    """Lazy module attribute: ``store.RekeyUnsupported``.

    Lazy because importing the store API at module import time would make
    this package require Django's settings to be configured just to be
    imported, which ``append``/``query``/``purge`` all deliberately avoid.
    """
    if name == "RekeyUnsupported":
        return _rekey_unsupported()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def stream_name() -> str:
    """The event-store stream every analytics row is appended to."""
    from .conf import analytics_settings

    return str(analytics_settings.STREAM or "analytics")


def append(events: Iterable) -> int:
    """Append normalized events; return how many were buffered.

    Writes go through the store's buffer (batched by size/interval), so an
    ingest request never pays for an INSERT per event. A read flushes
    first, which is what makes a funnel report include the batch that was
    just accepted.
    """
    from stapel_core import eventstore

    stream = stream_name()
    rows = [
        eventstore.Event(stream=stream, payload=event.payload(), ts=event.ts)
        for event in events
    ]
    if not rows:
        return 0
    eventstore.append_batch(rows)
    schedule_flush()
    return len(rows)


def dedupe_available() -> bool:
    """Whether the installed stapel-core can de-duplicate at write time.

    ``eventstore.append_unique`` arrived in stapel-core 0.107, which is this
    package's floor; the check stays as a safety for an environment that
    installed an older core anyway. Asked by attribute rather than by
    version number, so such a core keeps the previous behaviour (every copy
    stored) instead of failing.
    """
    from stapel_core import eventstore

    return callable(getattr(eventstore, "append_unique", None))


_claims_ready = False
_claims_missing_logged = False


def claim_table_ready() -> bool:
    """Whether stapel-core's claim table exists in its database.

    Code can be deployed before ``stapel_eventstore.0002`` is applied. The
    claim would then fail INSIDE the ingest transaction, and on PostgreSQL a
    failed statement poisons the transaction, so the error cannot be caught
    and recovered from in place. The table is looked up instead (one catalog
    query, until it is found once per process — a positive answer is
    cached, a negative one is asked again on the next batch so a migration
    applied later takes effect without a restart). Missing: logged loudly
    once per process, and the batch is appended without de-duplication.
    """
    global _claims_ready, _claims_missing_logged

    if _claims_ready:
        return True
    from django.db import DatabaseError, connections, router

    try:
        from stapel_core.django.eventstore.models import EventIdClaim
    except ImportError:  # pragma: no cover - a core without the model
        return False
    alias = router.db_for_write(EventIdClaim) or "default"
    connection = connections[alias]
    try:
        with connection.cursor() as cursor:
            tables = connection.introspection.table_names(cursor)
    except DatabaseError:  # pragma: no cover - the append will report it
        return False
    if EventIdClaim._meta.db_table in tables:
        _claims_ready = True
        return True
    if not _claims_missing_logged:
        _claims_missing_logged = True
        logger.error(
            "analytics: the event id claim table %r does not exist (migration "
            "stapel_eventstore.0002_eventidclaim not applied) — re-sent "
            "events are stored again until `manage.py migrate` runs",
            EventIdClaim._meta.db_table,
        )
    return False


def dedupe_enabled() -> bool:
    """``DEDUPE_EVENT_IDS`` is on and the store can do it here.

    "Here" is the database engine: claims need PostgreSQL or SQLite 3.35+
    (``eventstore.claims_supported``, core's ``stapel_eventstore.W001``).
    On any other engine the ingest stores every copy rather than failing.
    """
    from .conf import analytics_settings

    if not (bool(analytics_settings.DEDUPE_EVENT_IDS) and dedupe_available()):
        return False
    from stapel_core import eventstore

    supported = getattr(eventstore, "claims_supported", None)
    return True if supported is None else bool(supported())


def append_unique(events) -> tuple[list, list]:
    """Append normalized events, skipping already stored event ids.

    Returns ``(stored, duplicates)`` — the events written now and the ones
    whose ``(source, event_id)`` the stream already holds (or that repeat an
    earlier event of the batch). Events without an ``event_id`` are always
    stored. Call it inside the ingest transaction: the store claims the ids
    and writes the new events in that transaction, so a crash before the
    commit leaves neither claim nor row and the client's re-send is stored.

    With ``DEDUPE_EVENT_IDS`` off, or on a stapel-core without
    ``append_unique``, every event is appended through the buffer as before
    and none is a duplicate.
    """
    from stapel_core import eventstore

    events = list(events)
    if not events:
        return [], []
    if not dedupe_enabled():
        append(events)
        return events, []
    stream = stream_name()
    rows = [
        eventstore.Event(stream=stream, payload=event.payload(), ts=event.ts)
        for event in events
    ]
    keys = [event.dedupe_key() for event in events]
    if all(key is None for key in keys) or not claim_table_ready():
        append(events)
        return events, []
    # TRANSITION(0.11.0): events whose 0.10.0 clear-format claim is still held.
    legacy = legacy_claimed(stream, events, keys)
    live = [i for i in range(len(events)) if i not in legacy]
    stored: list[int] = []
    duplicates: set[int] = set(legacy)
    if live:
        live_keys = [keys[i] for i in live]
        result = eventstore.append_unique([rows[i] for i in live], live_keys)
        stored = [live[i] for i in result.stored]
        duplicates.update(live[i] for i in result.duplicates)
        if any(key is None for key in live_keys):
            schedule_flush()  # the keyless events went through the buffer
    return [events[i] for i in stored], [events[i] for i in sorted(duplicates)]


def _claim_model_and_alias():
    from django.db import router
    from stapel_core.django.eventstore.models import EventIdClaim

    return EventIdClaim, router.db_for_write(EventIdClaim) or "default"


#: TRANSITION(0.11.0): how long a probe that found no pre-0.10.1 rows is
#: trusted before the next one. Five minutes bounds how long a 0.10.0 node
#: still running during a rolling deploy can have its claims overlooked,
#: and costs one stream-wide scan per process per window.
LEGACY_REPROBE_SECONDS = 300.0
_legacy_clean_at: float | None = None


def legacy_rows_remain(stream) -> bool:
    """Whether the stream still holds claims not in digest format (cached).

    A probe that finds none is trusted for :data:`LEGACY_REPROBE_SECONDS`
    per process, and :func:`legacy_claimed` then skips its query. Rows found
    (``a…``/``s…`` emitter keys and ``g:`` server ids alike) keep the lookup
    on. TRANSITION(0.11.0): removed with it.
    """
    global _legacy_clean_at

    now = time.monotonic()
    if _legacy_clean_at is not None and now - _legacy_clean_at < LEGACY_REPROBE_SECONDS:
        return False
    model, alias = _claim_model_and_alias()
    remain = (
        model.objects.using(alias)
        .filter(stream=stream)
        .exclude(event_id__startswith="h:")
        .exists()
    )
    _legacy_clean_at = None if remain else now
    return remain


def reset_legacy_probe() -> None:
    """Forget the cached probe (tests, and a purge run in this process)."""
    global _legacy_clean_at
    _legacy_clean_at = None


def legacy_claimed(stream, events, keys) -> set[int]:
    """Indexes of events whose 0.10.0 claim (the key in clear) is still held.

    TRANSITION(0.11.0): remove this function, its call in
    :func:`append_unique`, ``ingest.legacy_dedupe_key`` and
    ``NormalizedEvent.legacy_dedupe_key`` together with
    ``analytics_purge_clear_claims`` and ``analytics.W019`` once the claims
    written by 0.10.0 have aged out (``CLAIM_RETENTION_DAYS``).

    One existence query per batch (served by the unique
    ``(stream, source, event_id)`` index, which is why ``source`` is in the
    filter), read-only, inside the ingest transaction.
    An event found here is a duplicate and is not claimed again under the
    digest: the old row already lives as long as a new one would.
    """
    wanted: dict[tuple[str, str], list[int]] = {}
    for index, (event, key) in enumerate(zip(events, keys)):
        if key is None:
            continue
        legacy = event.legacy_dedupe_key()
        if legacy is not None:
            wanted.setdefault(legacy, []).append(index)
    if not wanted:
        return set()
    if not legacy_rows_remain(stream):
        return set()
    model, alias = _claim_model_and_alias()
    held = set(
        model.objects.using(alias)
        .filter(
            stream=stream,
            source__in={source for source, _ in wanted},
            event_id__in={key for _, key in wanted},
        )
        .values_list("source", "event_id")
    )
    return {index for legacy, indexes in wanted.items() if legacy in held for index in indexes}


def clear_claims(stream: str | None = None):
    """Queryset of this stream's claims still in the pre-0.10.1 clear format.

    Digests start with ``h:``; server ids (``g:``) hold no personal data and
    are left to age out. What remains is ``a<len>:<anon>:<id>`` and
    ``s<len>:<session>:<id>``, the rows that hold an emitter id in clear.
    Goes through core's ``EventIdClaim`` model (its documented ``stream`` and
    ``event_id`` columns, no raw SQL, no table name): core has no key-scoped
    delete, and ``prune_claims`` takes only a cutoff for all streams.
    """
    model, alias = _claim_model_and_alias()
    return (
        model.objects.using(alias)
        .filter(stream=stream or stream_name())
        .exclude(event_id__startswith="h:")
        .exclude(event_id__startswith="g:")
    )


def is_serialization_failure(exc: BaseException) -> bool:
    """Whether a database error is a serialization failure (SQLSTATE 40001)
    — what a claim raises under REPEATABLE READ / SERIALIZABLE when a
    concurrent transaction claimed the same id first."""
    from stapel_core.eventstore.claims import is_serialization_failure as check

    return check(exc)


def flush() -> None:
    """Force-persist buffered appends (tests, management commands)."""
    from stapel_core import eventstore

    eventstore.flush()


def iter_events(
    *,
    time_range: tuple[datetime | None, datetime | None] | None = None,
    filters: Mapping[str, object] | None = None,
    limit: int | None = None,
    reverse: bool = False,
    page_size: int | None = None,
    stream: str | None = None,
) -> Iterator[dict]:
    """Walk stored rows oldest-first, paging through the store's cursor.

    Yields the raw payload dict with ``ts`` injected — the shape every
    consumer here (funnels, erasure, re-fan-out) actually wants. *limit*
    caps the total number of rows walked so a report can never become an
    unbounded scan triggered from a dashboard. ``reverse`` walks newest
    first, so a capped walk drops the OLDEST rows of the range. ``stream``
    reads another stream of this module (the ingest counters).
    """
    from stapel_core import eventstore

    from .conf import analytics_settings

    stream = stream or stream_name()
    page_size = int(page_size or analytics_settings.QUERY_PAGE_SIZE or 1000)
    seen = 0
    cursor = None
    while True:
        remaining = page_size if limit is None else min(page_size, limit - seen)
        if remaining <= 0:
            return
        page = eventstore.query(
            stream,
            after=cursor,
            limit=remaining,
            time_range=_narrowed(time_range, cursor, reverse),
            filters=filters,
            reverse=reverse,
        )
        for event in page.events:
            row = dict(event.payload or {})
            row["ts"] = event.ts
            yield row
            seen += 1
        if not page.has_more:
            return
        cursor = page.cursor


def _narrowed(time_range, cursor, reverse: bool):
    """The time range of the next page, tightened to the cursor.

    The store's keyset condition (``ts < c.ts OR (ts = c.ts AND id < c.id)``)
    is an OR, which PostgreSQL applies as a FILTER on the ``(stream, ts, id)``
    index scan rather than as a range bound: page k re-reads every row of
    pages 1..k-1 and a long walk turns quadratic (measured: 64 s for a
    one-million-row walk, 3.5 s for 220 000). Repeating the cursor time as an
    inclusive range bound turns it into an index condition; the OR then only
    breaks ties at that one timestamp. Same rows, same order.
    """
    if cursor is None:
        return time_range
    from datetime import timedelta

    start, end = time_range or (None, None)
    if reverse:
        # The range end is exclusive; one microsecond past the cursor keeps
        # the rows that share its timestamp for the tie-break.
        bound = cursor.ts + timedelta(microseconds=1)
        return (start, bound if end is None or bound < end else end)
    return (cursor.ts if start is None or cursor.ts > start else start, end)


def rollup(
    *,
    group_by,
    time_range: tuple[datetime | None, datetime | None] | None = None,
    filters: Mapping[str, object] | None = None,
) -> list:
    """Group-by counts over the stream — the dashboard's cheap half."""
    from stapel_core import eventstore

    return eventstore.rollup(
        stream_name(),
        group_by=list(group_by),
        sum_fields=[],
        time_range=time_range,
        filters=filters,
    )


def purge(
    *,
    older_than: datetime | None = None,
    filters: Mapping[str, object] | None = None,
    stream: str | None = None,
) -> int:
    """Delete rows — retention (``older_than``) or erasure (``filters``).

    The store refuses an unbounded purge, and this does not try to talk it
    out of that: a call with neither bound would be "delete the analytics of
    everybody who ever used this deployment", which no caller here means.
    """
    from stapel_core import eventstore

    return eventstore.purge(
        stream or stream_name(), older_than=older_than, filters=filters
    )


def rekey_subject(*, from_user_hash: str, to_user_hash: str) -> int:
    """Move one subject's whole history onto another subject key.

    The merge half of the identity story. ``erasure`` answers "forget this
    person"; this answers "these two hashes are one person" — a guest
    absorbed into the account it just proved it owns.

    One call, atomic in the store, idempotent under redelivery, and it
    appends nothing: see ``eventstore.rekey``. What it replaces — read-all,
    re-append under the new hash, purge the old — is three calls with no
    transaction across them, which under at-least-once delivery counts the
    moved history twice, permanently, in rows whose only purpose is to be
    counted.

    Raises :data:`RekeyUnsupported` if the deployment routed the analytics
    stream to a backend that cannot re-key; the caller decides what that
    means, exactly as it does for ``PurgeFiltersUnsupported``.
    """
    from stapel_core import eventstore

    return eventstore.rekey(
        stream_name(),
        field="user_hash",
        from_value=from_user_hash,
        to_value=to_user_hash,
    )


# ── Ingest refusal counters ──────────────────────────────────────────
#
# A refused batch or event leaves nothing in the analytics stream, so the
# receipt the client got was the only record of it. These counters are that
# record: (source, reason) -> count, coalesced in this process and written
# as one row per key to INGEST_STATS_STREAM. No payload, no IP, no subject.
#
# Refusals are what an unauthenticated flood produces, so the counters never
# write on the request path: they are flushed by their own timer (at most
# one row per (source, reason) per FLUSH_TIMER_SECONDS per process, with or
# without BUFFER_SYNC), at exit, or by an explicit flush_refusals(). The key
# space is bounded too: a source that is not a configured one collapses into
# "unknown", and past MAX_REFUSAL_KEYS distinct keys in one window the rest
# is counted under ("unknown", "overflow").

#: Distinct (source, reason) keys held per flush window, per process.
MAX_REFUSAL_KEYS = 64
#: Longest source name a counter row carries.
MAX_REFUSAL_SOURCE_LENGTH = 64
#: Flush delay of the counters when FLUSH_TIMER_SECONDS is 0/None: the
#: counters are always coalesced, even when the event buffer is not.
DEFAULT_REFUSAL_FLUSH_SECONDS = 5.0
OVERFLOW_KEY = ("unknown", "overflow")

_stats_lock = threading.Lock()
_stats_pending: dict[tuple[str, str], int] = {}
_atexit_registered = False
_refusal_timer: threading.Timer | None = None
_refusal_timer_pid: int | None = None


def stats_stream_name() -> str | None:
    """The stream refusal counters go to, or ``None`` when recording is off."""
    from .conf import analytics_settings

    name = analytics_settings.INGEST_STATS_STREAM
    return str(name) if name else None


def _known_sources() -> set[str]:
    """Source names a counter may carry: the configured ones, nothing else."""
    from .conf import analytics_settings

    known = {"unknown", "unkeyed", str(analytics_settings.DEFAULT_SOURCE or "web")}
    known.update(str(value) for value in (analytics_settings.WRITE_KEYS or {}).values())
    return known


def refusal_key(source, reason) -> tuple[str, str]:
    """The bounded counter key for a refusal.

    *source* may come from a client: anything that is not a configured
    source (a write-key value or ``DEFAULT_SOURCE``) is counted as
    ``unknown``, and every name is cut to ``MAX_REFUSAL_SOURCE_LENGTH``.
    """
    source = str(source or "unknown")
    if source not in _known_sources():
        source = "unknown"
    return source[:MAX_REFUSAL_SOURCE_LENGTH], str(reason or "unknown")[:64]


def record_refusal(source: str, reason: str, count: int = 1) -> None:
    """Count *count* refusals of *reason* for *source*.

    Never writes: the count joins this process's pending counters and the
    refusal timer writes them, one row per key, at most once per
    ``FLUSH_TIMER_SECONDS``.
    """
    global _atexit_registered

    if count <= 0 or stats_stream_name() is None:
        return
    key = refusal_key(source, reason)
    with _stats_lock:
        if key not in _stats_pending and len(_stats_pending) >= MAX_REFUSAL_KEYS:
            key = OVERFLOW_KEY
        _stats_pending[key] = _stats_pending.get(key, 0) + int(count)
        if not _atexit_registered:
            # Registered after the event store's own atexit flush, so it runs
            # before it (LIFO) and its rows are still written at exit.
            from stapel_core import eventstore  # noqa: F401

            atexit.register(flush_refusals)
            _atexit_registered = True
    _schedule_refusal_flush()


#: ``kind`` of a counter row that counts write-time duplicates. Rows without
#: it are refusals; a duplicate is not a refusal (the client's re-send
#: succeeded) and is never summed with them.
DUPLICATE_KIND = "duplicate"

_dup_pending: dict[str, int] = {}


def record_duplicates(source: str, count: int = 1) -> None:
    """Count *count* events of *source* dropped as already stored.

    Same coalescing, timer and bounded source names as the refusal
    counters, in a separate tally: one row per source per flush window,
    ``{"source", "kind": "duplicate", "count"}``.
    """
    global _atexit_registered

    if count <= 0 or stats_stream_name() is None:
        return
    source, _ = refusal_key(source, DUPLICATE_KIND)
    with _stats_lock:
        _dup_pending[source] = _dup_pending.get(source, 0) + int(count)
        if not _atexit_registered:
            from stapel_core import eventstore  # noqa: F401

            atexit.register(flush_refusals)
            _atexit_registered = True
    _schedule_refusal_flush()


def _refusal_delay() -> float:
    delay = _flush_delay()
    return delay if delay > 0 else DEFAULT_REFUSAL_FLUSH_SECONDS


def _schedule_refusal_flush() -> bool:
    """Arm the counters' one-shot timer unless one is pending; True if armed."""
    global _refusal_timer, _refusal_timer_pid

    pid = os.getpid()
    with _timer_lock:
        if (_refusal_timer is not None and _refusal_timer_pid == pid
                and _refusal_timer.is_alive()):
            return False
        _refusal_timer = threading.Timer(_refusal_delay(), _refusal_timer_flush)
        _refusal_timer.daemon = True
        _refusal_timer_pid = pid
        _refusal_timer.start()
    return True


def _refusal_timer_flush() -> None:
    """Timer body: write the counters, then drop this thread's connection.

    ``flush_refusals`` hands the rows to the event store, which without
    ``BUFFER_SYNC`` only buffers them; nothing else writes that buffer in a
    quiet process, so the store is flushed here too.
    """
    global _refusal_timer

    from django.db import connections
    from stapel_core import eventstore

    with _timer_lock:
        _refusal_timer = None
    try:
        if flush_refusals():
            eventstore.flush()
    except Exception:
        logger.exception("analytics: timed flush of the refusal counters failed")
    finally:
        connections.close_all()


def flush_refusals() -> int:
    """Move the coalesced counters into the event store; return rows written."""
    from django.utils import timezone
    from stapel_core import eventstore

    stream = stats_stream_name()
    with _stats_lock:
        pending = dict(_stats_pending)
        _stats_pending.clear()
        duplicates = dict(_dup_pending)
        _dup_pending.clear()
    if not (pending or duplicates) or stream is None:
        return 0
    now = timezone.now()
    rows = [
        eventstore.Event(
            stream=stream,
            payload={"source": source, "reason": reason, "count": count},
            ts=now,
        )
        for (source, reason), count in sorted(pending.items())
    ]
    rows.extend(
        eventstore.Event(
            stream=stream,
            payload={"source": source, "kind": DUPLICATE_KIND, "count": count},
            ts=now,
        )
        for source, count in sorted(duplicates.items())
    )
    eventstore.append_batch(rows)
    return len(rows)


def reset_refusals() -> None:
    """Drop pending counters and disarm the counters' timer (tests)."""
    global _refusal_timer

    with _timer_lock:
        timer, _refusal_timer = _refusal_timer, None
    if timer is not None:
        timer.cancel()
    with _stats_lock:
        _stats_pending.clear()
        _dup_pending.clear()


# ── Bounded buffer residence ─────────────────────────────────────────
#
# The event store's buffer flushes on size, on a later append past its
# interval, on a read, or at exit. A lone batch in a quiet worker would wait
# for the next of those; the timer below bounds that wait to
# FLUSH_TIMER_SECONDS. The loss window on a killed worker (SIGKILL, OOM) is
# what is buffered at that moment: at most FLUSH_TIMER_SECONDS of accepted
# events in that process. BUFFER_SYNC makes it zero.

_timer_lock = threading.Lock()
_timer: threading.Timer | None = None
_timer_pid: int | None = None


def _buffer_sync() -> bool:
    from stapel_core.eventstore.conf import eventstore_settings

    return bool(eventstore_settings.BUFFER_SYNC)


def _flush_delay() -> float:
    from .conf import analytics_settings

    try:
        return float(analytics_settings.FLUSH_TIMER_SECONDS or 0)
    except (TypeError, ValueError):
        return 0.0


def schedule_flush() -> bool:
    """Arm the one-shot flush timer unless one is pending; True if armed."""
    global _timer, _timer_pid

    if _buffer_sync():
        return False
    delay = _flush_delay()
    if delay <= 0:
        return False
    pid = os.getpid()
    with _timer_lock:
        # A timer object inherited across fork() never fires in the child.
        if _timer is not None and _timer_pid == pid and _timer.is_alive():
            return False
        _timer = threading.Timer(delay, _timer_flush)
        _timer.daemon = True
        _timer_pid = pid
        _timer.start()
    return True


def _timer_flush() -> None:
    """Timer body: write the event buffer, then drop this thread's database
    connection (a timer thread is not a request thread, nothing else would
    close it). The refusal counters have their own timer."""
    global _timer

    from django.db import connections
    from stapel_core import eventstore

    # Disarm first: an append that lands while this flush runs arms a fresh
    # timer instead of trusting one that is already past its flush.
    with _timer_lock:
        _timer = None
    try:
        eventstore.flush()
    except Exception:
        logger.exception("analytics: timed flush of the event buffer failed")
    finally:
        connections.close_all()


def _after_fork_in_child() -> None:
    """A forked child starts with no counters and fresh locks.

    The parent still owns (and flushes) the counts it held at fork time; a
    child that kept its copy would write them a second time. A lock held by
    another parent thread at fork time stays held forever in the child, so
    both locks are re-created rather than trusted.
    """
    global _stats_lock, _timer_lock, _timer, _timer_pid
    global _refusal_timer, _refusal_timer_pid

    _stats_lock = threading.Lock()
    _timer_lock = threading.Lock()
    _stats_pending.clear()
    _dup_pending.clear()
    _timer = None
    _timer_pid = None
    _refusal_timer = None
    _refusal_timer_pid = None


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)


def uses_default_backend() -> bool:
    """Whether the analytics stream resolves to the built-in Postgres store.

    Asked by ``checks.py``: that backend keeps its rows in
    ``stapel_core.django.eventstore``'s table, so a host that mounted this
    module without adding that app to ``INSTALLED_APPS`` has an ingest
    endpoint that raises on every batch — and nothing else about the
    deployment looks wrong.
    """
    from stapel_core import eventstore
    from stapel_core.eventstore.backends.postgres import PostgresEventStore

    try:
        return isinstance(eventstore.resolve_backend(stream_name()), PostgresEventStore)
    except Exception:  # pragma: no cover - a broken backend is E-checked elsewhere
        return False


__all__ = [
    "append",
    "append_unique",
    "dedupe_available",
    "dedupe_enabled",
    "flush",
    "is_serialization_failure",
    "record_duplicates",
    "flush_refusals",
    "record_refusal",
    "refusal_key",
    "schedule_flush",
    "stats_stream_name",
    "iter_events",
    "purge",
    "rollup",
    "stream_name",
    "uses_default_backend",
]
