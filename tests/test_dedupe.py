"""Write-time de-duplication of re-sent events (``DEDUPE_EVENT_IDS``).

The store half is stapel-core's ``eventstore.append_unique``. On a core that
has it (this package's floor, 0.107, does), every test here runs against
it. On an older core installed anyway the receipt/fan-out/counter tests run against
:class:`StandIn`, an in-process stand-in with the same contract, and the
tests that are about the store's transaction or its claim table — rollback,
a crash between claim and append, concurrency, retention — skip; set
``STAPEL_ANALYTICS_REQUIRE_CORE_DEDUPE=1`` to make that skip a failure.
"""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field
from datetime import timedelta

import pytest
from django.db import connection, connections
from django.utils import timezone

from stapel_analytics import checks, dashboard, ingest, services, store

DECLARED = {"EVENTS": {"a.b": {"description": "x"}, "c.d": {"description": "y"}}}
INGEST = "/analytics/api/v1/events"
LEGACY = "/analytics/api/events"
REAL_CORE = store.dedupe_available()
REAL_CLAIM_TABLE_READY = store.claim_table_ready


@dataclass
class _Result:
    stored: list = field(default_factory=list)
    duplicates: list = field(default_factory=list)


class StandIn:
    """``eventstore.append_unique``'s contract, for a core that lacks it."""

    def __init__(self):
        self.claimed: set = set()

    def __call__(self, events, keys, *, now=None):
        from stapel_core import eventstore

        result = _Result()
        for index, (event, key) in enumerate(zip(events, keys)):
            if key is None:
                result.stored.append(index)
                continue
            triple = (event.stream, *key)
            if triple in self.claimed:
                result.duplicates.append(index)
            else:
                self.claimed.add(triple)
                result.stored.append(index)
        eventstore.append_batch([events[i] for i in result.stored])
        return result


@pytest.fixture(autouse=True)
def _declared(settings):
    settings.STAPEL_ANALYTICS = dict(DECLARED)


@pytest.fixture(autouse=True)
def append_unique(monkeypatch):
    """The real core API when installed, the stand-in otherwise."""
    if REAL_CORE:
        yield "core"
        return
    from stapel_core import eventstore

    monkeypatch.setattr(eventstore, "append_unique", StandIn(), raising=False)
    # The stand-in keeps its claims in memory: there is no table to look up.
    monkeypatch.setattr(store, "claim_table_ready", lambda: True)
    yield "stand-in"


@pytest.fixture
def real_core():
    if not REAL_CORE:
        message = ("needs a stapel-core with eventstore.append_unique (the "
                   "claim table and its transaction are the subject)")
        if os.environ.get("STAPEL_ANALYTICS_REQUIRE_CORE_DEDUPE"):
            pytest.fail(message)
        pytest.skip(message)


def _now_ms(delta=timedelta()):
    return int((timezone.now() + delta).timestamp() * 1000)


def _event(eid, name="a.b", **extra):
    row = {"kind": "track", "name": name, "ts": _now_ms(), "props": {}}
    if eid is not None:
        row["id"] = eid
    row.update(extra)
    return row


def _stored_ids():
    return sorted(
        (row.get("source"), row.get("event_id")) for row in store.iter_events()
    )


@pytest.mark.django_db
class TestReceipt:
    def test_the_same_batch_twice_stores_one_copy(self, api_client):
        body = {"anon_id": "dev-A", "events": [_event("e1"), _event("e2", name="c.d")]}
        first = api_client.post(INGEST, body, format="json")
        second = api_client.post(INGEST, body, format="json")
        assert first.status_code == second.status_code == 202
        assert first.json()["accepted"] == 2 and first.json()["duplicate"] == 0
        assert second.json()["accepted"] == 0
        assert second.json()["duplicate"] == 2
        assert second.json()["duplicates"] == [
            {"index": 0, "name": "a.b"}, {"index": 1, "name": "c.d"},
        ]
        assert second.json()["rejected"] == []
        assert _stored_ids() == [("web", "e1"), ("web", "e2")]

    def test_a_mixed_batch_stores_only_the_new_events(self):
        services.record_batch({"anon_id": "dev-A", "events": [_event("e1")]})
        result = services.record_batch(
            {"anon_id": "dev-A", "events": [_event("new"), _event("e1"), _event(None, ts="bad")]}
        )
        assert result["accepted"] == 1
        assert result["duplicates"] == [{"index": 1, "name": "a.b"}]
        assert [r["index"] for r in result["rejected"]] == [2]
        assert _stored_ids() == [("web", "e1"), ("web", "new")]

    def test_the_same_id_from_another_source_is_another_event(self):
        services.record_batch({"anon_id": "dev-A", "events": [_event("e1", source="ios")]})
        result = services.record_batch({"anon_id": "dev-A", "events": [_event("e1", source="android")]})
        assert result["accepted"] == 1 and result["duplicate"] == 0
        assert _stored_ids() == [("android", "e1"), ("ios", "e1")]

    def test_a_resend_with_another_client_timestamp_is_a_duplicate(self):
        # The second copy's clock runs ahead and is replaced by server time:
        # a different ts (the event table's partition key), the same event.
        services.record_batch({"anon_id": "dev-A", "events": [_event("e1", ts=_now_ms(-timedelta(hours=3)))]})
        result = services.record_batch({"anon_id": "dev-A", "events": [_event("e1", ts=_now_ms(timedelta(days=2)))]})
        assert result["duplicate"] == 1
        assert len(list(store.iter_events())) == 1

    def test_the_snake_case_event_id_is_the_same_key(self):
        services.record_batch({"anon_id": "dev-A", "events": [_event("e1")]})
        result = services.record_batch({"anon_id": "dev-A", "events": [_event(None, event_id="e1")]})
        assert result["duplicate"] == 1

    def test_events_without_an_id_are_stored_as_before(self):
        body = {"anon_id": "dev-A", "events": [_event(None), _event(None)]}
        services.record_batch(body)
        result = services.record_batch(body)
        assert result["accepted"] == 2 and result["duplicate"] == 0
        assert len(list(store.iter_events())) == 4

    def test_the_legacy_alias_drops_duplicates_too(self, api_client):
        body = {"anon_id": "dev-A", "events": [_event("e1")]}
        api_client.post(LEGACY, body, format="json")
        second = api_client.post(INGEST, body, format="json")
        third = api_client.post(LEGACY, body, format="json")
        assert second.json()["duplicate"] == third.json()["duplicate"] == 1
        assert len(list(store.iter_events())) == 1

    def test_the_setting_switches_it_off(self, settings):
        settings.STAPEL_ANALYTICS = {**DECLARED, "DEDUPE_EVENT_IDS": False}
        body = {"anon_id": "dev-A", "events": [_event("e1")]}
        services.record_batch(body)
        result = services.record_batch(body)
        assert result["accepted"] == 1 and result["duplicate"] == 0
        assert len(list(store.iter_events())) == 2

    def test_the_setting_reads_the_environment(self, monkeypatch, settings):
        settings.STAPEL_ANALYTICS = dict(DECLARED)
        monkeypatch.setenv("DEDUPE_EVENT_IDS", "false")
        from stapel_analytics.conf import analytics_settings

        analytics_settings.reload()
        try:
            assert store.dedupe_enabled() is False
        finally:
            monkeypatch.delenv("DEDUPE_EVENT_IDS")
            analytics_settings.reload()


@pytest.mark.django_db
class TestInstallationScope:
    """Client ids are unique per installation only (``<ms>-<seq>``)."""

    def test_two_installations_with_the_same_id_are_both_stored(self):
        event = _event("1755000000000-1")
        a = services.record_batch({"anon_id": "dev-A", "events": [event]})
        b = services.record_batch({"anon_id": "dev-B", "events": [event]})
        assert a["accepted"] == b["accepted"] == 1
        assert b["duplicate"] == 0
        assert sorted(r["anon_id"] for r in store.iter_events()) == ["dev-A", "dev-B"]

    def test_the_same_installation_resending_is_a_duplicate(self):
        event = _event("1755000000000-1")
        services.record_batch({"anon_id": "dev-A", "events": [event]})
        assert services.record_batch({"anon_id": "dev-A", "events": [event]})["duplicate"] == 1

    def test_the_session_id_scopes_an_event_without_an_anon_id(self):
        event = _event("1755000000000-1")
        services.record_batch({"session_id": "s-1", "events": [event]})
        assert services.record_batch({"session_id": "s-1", "events": [event]})["duplicate"] == 1
        assert services.record_batch({"session_id": "s-2", "events": [event]})["accepted"] == 1

    def test_without_anon_or_session_id_every_copy_is_stored(self):
        body = {"events": [_event("1755000000000-1")]}
        services.record_batch(body)
        result = services.record_batch(body)
        assert result["accepted"] == 1 and result["duplicate"] == 0
        assert len(list(store.iter_events())) == 2

    def test_a_composed_key_past_the_claim_width_is_hashed_and_still_dedupes(self, settings):
        settings.STAPEL_ANALYTICS = {**DECLARED, "MAX_ID_LENGTH": 200}
        body = {"anon_id": "a" * 200, "events": [_event("e" * 200)]}
        source, key = ingest.dedupe_key(source="web", event_id="e" * 200, anon_id="a" * 200)
        assert key.startswith("h:") and len(key) <= ingest.CLAIM_KEY_LIMIT
        assert services.record_batch(body)["accepted"] == 1
        assert services.record_batch(body)["duplicate"] == 1
        other = {"anon_id": "a" * 200, "events": [_event("e" * 199 + "f")]}
        assert services.record_batch(other)["accepted"] == 1

    def test_the_key_parts_cannot_run_into_each_other(self):
        assert ingest.dedupe_key(source="web", event_id="c:d", anon_id="a:b") != \
            ingest.dedupe_key(source="web", event_id="d", anon_id="a:b:c")


@pytest.mark.django_db
class TestIdLength:
    def test_an_over_length_id_is_refused_not_truncated(self, settings):
        settings.STAPEL_ANALYTICS = {**DECLARED, "MAX_ID_LENGTH": 8}
        result = services.record_batch(
            {"anon_id": "dev-A", "events": [_event("12345678"), _event("123456789")]}
        )
        assert result["accepted"] == 1
        assert [(r["index"], r["reason"]) for r in result["rejected"]] == [(1, "id_too_long")]

    def test_ids_sharing_a_long_prefix_stay_two_events(self):
        prefix = "p" * 127
        services.record_batch({"anon_id": "dev-A", "events": [_event(prefix + "A")]})
        result = services.record_batch({"anon_id": "dev-A", "events": [_event(prefix + "B")]})
        assert result["accepted"] == 1 and result["duplicate"] == 0

    def test_the_rejection_reason_has_an_error_key(self):
        from stapel_analytics.errors import REJECTION_KEYS

        assert REJECTION_KEYS["id_too_long"] == "error.400.analytics_event_id_too_long"


@pytest.mark.django_db
class TestServerIds:
    def test_a_redelivered_bridged_action_is_stored_once(self, settings):
        from types import SimpleNamespace

        from stapel_analytics import actions

        settings.STAPEL_ANALYTICS = {**DECLARED, "COMM_BRIDGE": {"order.paid": "a.b"}}
        actions.wire_comm_bridge()
        try:
            event = SimpleNamespace(event_type="order.paid", event_id="7d1c-uuid",
                                    payload={"user_id": "u1", "amount": 3})
            actions._handle_bridged(event)
            actions._handle_bridged(event)  # the outbox redelivers
            other = SimpleNamespace(event_type="order.paid", event_id="8e2d-uuid",
                                    payload={"user_id": "u1", "amount": 3})
            actions._handle_bridged(other)
        finally:
            actions.reset_comm_bridge()
        rows = list(store.iter_events())
        assert len(rows) == 2
        assert {r["source"] for r in rows} == {"server"}

    def test_track_with_an_id_is_idempotent_without_track_ids_unchanged(self):
        assert services.track("a.b", {}, event_id="fact-1")["accepted"] == 1
        assert services.track("a.b", {}, event_id="fact-1") == {
            "accepted": 0, "unregistered": False, "duplicate": True,
        }
        services.track("a.b", {})
        services.track("a.b", {})
        assert len(list(store.iter_events())) == 3


@pytest.mark.django_db
class TestReadTimeScope:
    def test_the_dashboard_counts_two_installations_sharing_an_id(self, settings):
        settings.STAPEL_ANALYTICS = {**DECLARED, "DEDUPE_EVENT_IDS": False}
        event = _event("1755000000000-1")
        services.record_batch({"anon_id": "dev-A", "events": [event]})
        services.record_batch({"anon_id": "dev-B", "events": [event]})
        services.record_batch({"anon_id": "dev-B", "events": [event]})  # a stored re-send
        data = dashboard.compute("7d")
        assert data.totals["events"] == 2
        assert data.duplicates == 1


@pytest.mark.django_db
class TestFanOut:
    def test_duplicates_are_not_fanned_out(self, recording_adapter):
        body = {"anon_id": "dev-A", "events": [_event("e1"), _event("e2")]}
        services.record_batch(body)
        services.record_batch({"anon_id": "dev-A", "events": [_event("e2"), _event("e3")]})
        services.record_batch(body)
        fanned = [e.get("event_id") for call in recording_adapter for e in call["events"]]
        assert sorted(fanned) == ["e1", "e2", "e3"]


@pytest.mark.django_db
class TestCounters:
    def test_a_duplicate_is_counted_apart_from_refusals(self):
        body = {"anon_id": "dev-A", "events": [_event("e1"), _event("e2")]}
        services.record_batch(body)
        services.record_batch(body)
        assert store._stats_pending == {}
        assert store._dup_pending == {"web": 2}
        store.flush_refusals()
        start = timezone.now() - timedelta(hours=1)
        refusals, truncated, dropped = dashboard._refusals(start, timezone.now(), 100)
        assert refusals == [] and truncated is False
        assert dropped == 2

    def test_the_dashboard_tile_shows_write_time_duplicates(self):
        body = {"anon_id": "dev-A", "events": [_event("e1")]}
        services.record_batch(body)
        services.record_batch(body)
        services.record_batch({"anon_id": "dev-A", "events": [_event("x", ts="bad")]})
        store.flush_refusals()
        data = dashboard.compute("7d")
        assert data.duplicates_dropped == 1
        assert data.duplicates == 0  # nothing stored twice: read-time pass is idle
        assert [(r["reason"], r["count"]) for r in data.refusals] == [("invalid_ts", 1)]

    def test_an_unknown_source_is_bounded_like_a_refusal(self):
        services.record_batch({"anon_id": "dev-A", "events": [_event("e1", source="junk-1")]})
        services.record_batch({"anon_id": "dev-A", "events": [_event("e1", source="junk-1")]})
        assert store._dup_pending == {"unknown": 1}


@pytest.mark.django_db
class TestOlderCore:
    def test_without_the_api_every_copy_is_stored_and_nothing_breaks(self, monkeypatch):
        from stapel_core import eventstore

        monkeypatch.delattr(eventstore, "append_unique", raising=False)
        assert store.dedupe_available() is False
        body = {"anon_id": "dev-A", "events": [_event("e1")]}
        first = services.record_batch(body)
        second = services.record_batch(body)
        assert first["accepted"] == second["accepted"] == 1
        assert second["duplicate"] == 0 and second["duplicates"] == []
        assert len(list(store.iter_events())) == 2
        assert checks.check_claim_retention(None) == []

    def test_an_engine_without_claims_stores_as_before(self, monkeypatch):
        from stapel_core import eventstore

        monkeypatch.setattr(eventstore, "claims_supported", lambda: False, raising=False)
        body = {"anon_id": "dev-A", "events": [_event("e1")]}
        services.record_batch(body)
        assert services.record_batch(body)["accepted"] == 1
        assert len(list(store.iter_events())) == 2

    def test_inversion_the_guard_is_what_keeps_an_older_core_working(self, monkeypatch):
        from stapel_core import eventstore

        monkeypatch.delattr(eventstore, "append_unique", raising=False)
        monkeypatch.setattr(store, "dedupe_available", lambda: True)
        with pytest.raises(AttributeError):
            services.record_batch({"anon_id": "dev-A", "events": [_event("e1")]})


@pytest.mark.django_db
class TestChecks:
    def test_w010_is_quiet_when_the_collector_is_not_mounted(self, settings):
        settings.STAPEL_ANALYTICS = {**DECLARED, "REQUIRE_WRITE_KEY": True}
        assert [m.id for m in checks.check_write_keys(None)] == ["analytics.W010"]
        settings.ROOT_URLCONF = "stapel_analytics.urls_feed"
        assert checks.check_write_keys(None) == []

    def test_w016_is_quiet_when_the_collector_is_not_mounted(self, settings):
        assert [m.id for m in checks.check_write_key_in_production(None)] == ["analytics.W016"]
        settings.ROOT_URLCONF = "stapel_analytics.urls_feed"
        assert checks.check_write_key_in_production(None) == []

    def test_w010_sees_the_legacy_alias_alone(self, settings):
        settings.STAPEL_ANALYTICS = {**DECLARED, "REQUIRE_WRITE_KEY": True}
        settings.ROOT_URLCONF = __name__
        assert [m.id for m in checks.check_write_keys(None)] == ["analytics.W010"]

    def test_w017_when_claims_expire_before_events_do(self, settings, real_core):
        settings.STAPEL_EVENTSTORE = {"BUFFER_SYNC": True, "CLAIM_RETENTION_DAYS": 3}
        assert [m.id for m in checks.check_claim_retention(None)] == ["analytics.W017"]
        settings.STAPEL_EVENTSTORE = {"BUFFER_SYNC": True}
        assert checks.check_claim_retention(None) == []


def _legacy_only_patterns():
    from django.urls import path

    from stapel_analytics.views import IngestView

    return [path("api/events", IngestView.as_view())]


urlpatterns = _legacy_only_patterns()


# ── the store's transaction (real core only) ─────────────────────────


class Crash(Exception):
    pass


@pytest.mark.django_db(transaction=True)
class TestTransaction:
    def test_a_crash_between_claim_and_append_stores_the_resend(self, real_core, monkeypatch):
        from stapel_core import eventstore

        def crash(batch):
            raise Crash()

        monkeypatch.setattr(eventstore, "_flush_batch", crash)
        body = {"anon_id": "dev-A", "events": [_event("e1"), _event("e2")]}
        with pytest.raises(Crash):
            services.record_batch(body)
        monkeypatch.undo()
        retry = services.record_batch(body)
        assert retry["accepted"] == 2 and retry["duplicate"] == 0
        assert _stored_ids() == [("web", "e1"), ("web", "e2")]

    def test_a_failed_announcement_releases_the_claims(self, real_core, monkeypatch):
        def fail(normalized):
            raise Crash()

        monkeypatch.setattr(services, "_announce", fail)
        body = {"anon_id": "dev-A", "events": [_event("e1")]}
        with pytest.raises(Crash):
            services.record_batch(body)
        monkeypatch.undo()
        assert services.record_batch(body)["accepted"] == 1
        assert len(list(store.iter_events())) == 1

    def test_after_the_claim_window_the_same_id_is_accepted_again(self, real_core):
        from stapel_core import eventstore

        body = {"anon_id": "dev-A", "events": [_event("e1")]}
        services.record_batch(body)
        assert services.record_batch(body)["duplicate"] == 1
        # Documented window: STAPEL_EVENTSTORE["CLAIM_RETENTION_DAYS"], pruned
        # by sweep_eventstore. Pruned here as if that window had passed.
        assert eventstore.prune_claims(older_than=timezone.now() + timedelta(seconds=1)) == 1
        assert services.record_batch(body)["accepted"] == 1
        assert len(list(store.iter_events())) == 2


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(
    os.environ.get("STAPEL_TEST_DB", "").lower() != "postgres",
    reason="needs a real Postgres (concurrent ingest requests)",
)
def test_concurrent_identical_batches_store_one_copy(real_core):
    ids = [f"c{n}" for n in range(40)]
    body = {"anon_id": "dev-A", "events": [_event(i) for i in ids]}
    workers = 5
    barrier = threading.Barrier(workers)
    receipts, errors = [], []
    lock = threading.Lock()

    def ingest():
        try:
            barrier.wait(10)
            receipt = services.record_batch(body)
            with lock:
                receipts.append(receipt)
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=ingest) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert not errors, errors
    assert connection.vendor == "postgresql"
    assert sum(r["accepted"] for r in receipts) == len(ids)
    assert sum(r["duplicate"] for r in receipts) == len(ids) * (workers - 1)
    assert sorted(i for _, i in _stored_ids()) == sorted(ids)


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(
    os.environ.get("STAPEL_TEST_DB", "").lower() != "postgres",
    reason="needs a real Postgres (isolation levels)",
)
@pytest.mark.parametrize("isolation", ["REPEATABLE READ", "SERIALIZABLE"])
def test_a_resend_racing_the_first_copy_under_strict_isolation_is_a_duplicate(
    real_core, monkeypatch, isolation
):
    """Under REPEATABLE READ / SERIALIZABLE the re-send that waited on the
    first copy's claims gets a serialization failure (SQLSTATE 40001), not
    a conflict. The ingest owns its transaction, so it runs it once more:
    the fresh snapshot sees the committed claims and the re-send is
    answered as duplicates instead of a 500."""
    ids = [f"s{n}" for n in range(5)]
    body = {"anon_id": "dev-A", "events": [_event(i) for i in ids]}
    first_claimed, release_first = threading.Event(), threading.Event()
    real_announce = services._announce

    def announce(stored):
        if threading.current_thread().name == "first":
            first_claimed.set()
            assert release_first.wait(20)
        real_announce(stored)

    monkeypatch.setattr(services, "_announce", announce)
    receipts, errors = {}, []

    def run(name, session_sql=None):
        try:
            if session_sql:
                with connection.cursor() as cursor:
                    cursor.execute(session_sql)
            receipts[name] = services.record_batch(body)
        except BaseException as exc:
            errors.append(exc)
        finally:
            connections.close_all()

    first = threading.Thread(target=run, args=("first",), name="first")
    first.start()
    assert first_claimed.wait(20), errors
    resend = threading.Thread(
        target=run,
        args=("resend", f"SET SESSION CHARACTERISTICS AS TRANSACTION ISOLATION LEVEL {isolation}"),
        name="resend",
    )
    resend.start()
    with connection.cursor() as cursor:  # the re-send waits on the first copy's claims
        for _ in range(200):
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE wait_event_type = 'Lock' AND datname = current_database()"
            )
            if cursor.fetchone()[0]:
                break
            threading.Event().wait(0.05)
        else:
            pytest.fail("the re-send never waited on the first copy's claims")
    release_first.set()
    first.join(30)
    resend.join(30)
    assert not errors, errors
    assert receipts["first"]["accepted"] == len(ids)
    assert receipts["resend"]["accepted"] == 0
    assert receipts["resend"]["duplicate"] == len(ids)
    assert sorted(i for _, i in _stored_ids()) == sorted(ids)


# ── code deployed before core's claim migration (real core only) ─────


@pytest.mark.django_db(transaction=True)
def test_a_missing_claim_table_falls_back_to_plain_append(real_core, monkeypatch, caplog, api_client):
    from stapel_core.django.eventstore.models import EventIdClaim

    monkeypatch.setattr(store, "_claims_ready", False)
    monkeypatch.setattr(store, "_claims_missing_logged", False)
    with connection.schema_editor() as editor:
        editor.delete_model(EventIdClaim)
    try:
        body = {"anon_id": "dev-A", "events": [_event("m1")]}
        with caplog.at_level("ERROR", logger="stapel_analytics.store"):
            first = api_client.post(INGEST, body, format="json")
            second = api_client.post(INGEST, body, format="json")
        assert first.status_code == second.status_code == 202
        assert first.json()["accepted"] == second.json()["accepted"] == 1
        assert len(list(store.iter_events())) == 2  # stored, not deduped
        errors = [r for r in caplog.records if "claim table" in r.getMessage()]
        assert len(errors) == 1  # once per process, loudly
    finally:
        with connection.schema_editor() as editor:
            editor.create_model(EventIdClaim)
    # Migrated later: no restart needed.
    body = {"anon_id": "dev-A", "events": [_event("m2")]}
    services.record_batch(body)
    assert services.record_batch(body)["duplicate"] == 1


@pytest.mark.django_db
def test_w018_when_the_claim_migration_is_not_applied(real_core):
    from django.db.migrations.recorder import MigrationRecorder

    assert checks.check_claim_migration(None) == []
    MigrationRecorder.Migration.objects.filter(
        app="stapel_eventstore", name="0002_eventidclaim"
    ).delete()
    assert [m.id for m in checks.check_claim_migration(None)] == ["analytics.W018"]


# ── the claim-table lookup itself (any core) ─────────────────────────


def _fake_claim_model(monkeypatch, table):
    from types import SimpleNamespace

    from stapel_core.django.eventstore import models

    fake = type("EventIdClaim", (), {"_meta": SimpleNamespace(db_table=table)})
    monkeypatch.setattr(models, "EventIdClaim", fake, raising=False)
    monkeypatch.setattr(store, "claim_table_ready", REAL_CLAIM_TABLE_READY)
    monkeypatch.setattr(store, "_claims_ready", False)
    monkeypatch.setattr(store, "_claims_missing_logged", False)


@pytest.mark.django_db
def test_the_claim_table_lookup_logs_once_and_caches_only_success(monkeypatch, caplog):
    _fake_claim_model(monkeypatch, "no_such_claim_table")
    with caplog.at_level("ERROR", logger="stapel_analytics.store"):
        assert store.claim_table_ready() is False
        assert store.claim_table_ready() is False
    assert len([r for r in caplog.records if "claim table" in r.getMessage()]) == 1
    _fake_claim_model(monkeypatch, "stapel_eventstore_eventrecord")  # a table that exists
    assert store.claim_table_ready() is True
    _fake_claim_model(monkeypatch, "no_such_claim_table")
    monkeypatch.setattr(store, "_claims_ready", True)
    assert store.claim_table_ready() is True  # cached: no lookup once found


@pytest.mark.django_db
def test_a_batch_falls_back_when_the_table_is_missing(monkeypatch):
    _fake_claim_model(monkeypatch, "no_such_claim_table")
    body = {"anon_id": "dev-A", "events": [_event("e1")]}
    services.record_batch(body)
    assert services.record_batch(body)["accepted"] == 1
    assert len(list(store.iter_events())) == 2


@pytest.mark.django_db
def test_w018_reads_the_migration_record(monkeypatch):
    from django.db.migrations.recorder import MigrationRecorder

    _fake_claim_model(monkeypatch, "no_such_claim_table")
    MigrationRecorder.Migration.objects.filter(
        app="stapel_eventstore", name="0002_eventidclaim"
    ).delete()
    assert [m.id for m in checks.check_claim_migration(None)] == ["analytics.W018"]
    MigrationRecorder.Migration.objects.create(app="stapel_eventstore", name="0002_eventidclaim")
    assert checks.check_claim_migration(None) == []
    settings_off = {**DECLARED, "DEDUPE_EVENT_IDS": False}
    from django.test import override_settings

    with override_settings(STAPEL_ANALYTICS=settings_off):
        assert checks.check_claim_migration(None) == []


def test_w017_reads_core_retention(monkeypatch):
    from stapel_core.eventstore.conf import eventstore_settings

    monkeypatch.setattr(eventstore_settings, "CLAIM_RETENTION_DAYS", 3, raising=False)
    assert [m.id for m in checks.check_claim_retention(None)] == ["analytics.W017"]
    monkeypatch.setattr(eventstore_settings, "CLAIM_RETENTION_DAYS", 7, raising=False)
    assert checks.check_claim_retention(None) == []


# ── the serialization-failure retry, on any engine ───────────────────


class _SerializationCause(Exception):
    sqlstate = "40001"


def _claim_failure(sqlstate="40001"):
    from django.db import OperationalError

    cause = _SerializationCause("could not serialize access")
    cause.sqlstate = sqlstate
    error = OperationalError("could not serialize access")
    error.__cause__ = cause
    return error


def _flaky_append_unique(monkeypatch, failures):
    """``store.append_unique`` failing its claim ``len(failures)`` times."""
    calls = []
    real = store.append_unique

    def flaky(events):
        calls.append(len(events))
        if len(calls) <= len(failures):
            raise failures[len(calls) - 1]
        return real(events)

    monkeypatch.setattr(store, "append_unique", flaky)
    return calls


@pytest.mark.django_db(transaction=True)
def test_a_serialization_failure_of_the_claim_is_retried_once(monkeypatch):
    calls = _flaky_append_unique(monkeypatch, [_claim_failure()])
    receipt = services.record_batch({"anon_id": "dev-A", "events": [_event("r1")]})
    assert len(calls) == 2
    assert receipt["accepted"] == 1


@pytest.mark.django_db(transaction=True)
def test_a_second_serialization_failure_propagates(monkeypatch):
    from django.db import OperationalError

    calls = _flaky_append_unique(monkeypatch, [_claim_failure(), _claim_failure()])
    with pytest.raises(OperationalError):
        services.record_batch({"anon_id": "dev-A", "events": [_event("r1")]})
    assert len(calls) == 2


@pytest.mark.django_db(transaction=True)
def test_another_database_error_is_not_retried(monkeypatch):
    from django.db import OperationalError

    calls = _flaky_append_unique(monkeypatch, [_claim_failure(sqlstate="40P01")])
    with pytest.raises(OperationalError):
        services.record_batch({"anon_id": "dev-A", "events": [_event("r1")]})
    assert len(calls) == 1


@pytest.mark.django_db(transaction=True)
def test_inside_a_callers_transaction_the_failure_is_the_callers(monkeypatch):
    from django.db import OperationalError, transaction

    calls = _flaky_append_unique(monkeypatch, [_claim_failure()])
    with pytest.raises(OperationalError):
        with transaction.atomic():
            services.record_batch({"anon_id": "dev-A", "events": [_event("r1")]})
    assert len(calls) == 1


# --- the claim table never holds an identifier in clear (0.10.1) ------------

_RAW_IDS = ("dev-A", "sess-1", "1755000000000-1", "srv-evt-1")


@pytest.fixture(autouse=True)
def _fresh_legacy_probe():
    store.reset_legacy_probe()
    yield
    store.reset_legacy_probe()


def _claim_rows():
    from stapel_core.django.eventstore.models import EventIdClaim

    return list(EventIdClaim.objects.values_list("stream", "source", "event_id"))


def _plant_legacy_claim(composed, *, source="web"):
    """A claim as 0.10.0 wrote it: the composed string in clear."""
    from stapel_core.django.eventstore.models import EventIdClaim

    EventIdClaim.objects.create(
        stream=store.stream_name(), source=source, event_id=composed,
        claimed_at=timezone.now(),
    )


@pytest.mark.django_db
class TestClaimDigest:
    def test_the_key_is_the_sha256_of_the_composed_string(self):
        import hashlib

        _, key = ingest.dedupe_key(source="web", event_id="e1", anon_id="dev-A")
        assert key == "h:" + hashlib.sha256(b"a5:dev-A:e1").hexdigest()
        _, key = ingest.dedupe_key(source="web", event_id="e1", session_id="s-1")
        assert key == "h:" + hashlib.sha256(b"s3:s-1:e1").hexdigest()
        _, key = ingest.dedupe_key(source="web", event_id="e1", global_id=True)
        assert key == "h:" + hashlib.sha256(b"g:e1").hexdigest()

    def test_the_key_has_one_width_whatever_the_ids(self):
        keys = {
            len(ingest.dedupe_key(source="web", event_id=e, anon_id=a)[1])
            for e, a in (("e", "a"), ("e" * 120, "a" * 120))
        }
        assert keys == {66}

    def test_the_kind_is_part_of_the_digest(self):
        by_anon = ingest.dedupe_key(source="web", event_id="x", anon_id="y")
        by_session = ingest.dedupe_key(source="web", event_id="x", session_id="y")
        server = ingest.dedupe_key(source="web", event_id="x", global_id=True)
        assert len({by_anon, by_session, server}) == 3

    def test_no_raw_id_is_in_the_table_after_ingest(self, settings):
        services.record_batch({"anon_id": "dev-A", "events": [_event("1755000000000-1")]})
        services.record_batch({"session_id": "sess-1", "events": [_event("1755000000000-1")]})
        services.track("a.b", {}, event_id="srv-evt-1")
        rows = _claim_rows()
        assert len(rows) == 3
        for _, _, event_id in rows:
            assert event_id.startswith("h:") and len(event_id) == 66
            assert not any(raw in event_id for raw in _RAW_IDS)

    def test_two_installations_sharing_an_id_are_both_stored(self):
        event = _event("1755000000000-1")
        services.record_batch({"anon_id": "dev-A", "events": [event]})
        result = services.record_batch({"anon_id": "dev-B", "events": [event]})
        assert result["accepted"] == 1 and result["duplicate"] == 0
        assert len(_claim_rows()) == 2

    def test_the_same_installation_resending_is_a_duplicate(self):
        event = _event("1755000000000-1")
        services.record_batch({"anon_id": "dev-A", "events": [event]})
        result = services.record_batch({"anon_id": "dev-A", "events": [event]})
        assert result["duplicate"] == 1 and len(_claim_rows()) == 1

    def test_the_dashboard_still_collapses_stored_rows(self, settings):
        """Read-time keys come from event rows, not from the claim table."""
        settings.STAPEL_ANALYTICS = {**DECLARED, "DEDUPE_EVENT_IDS": False}
        event = _event("1755000000000-1")
        for _ in range(2):  # a real stored re-send, no claim involved
            services.record_batch({"anon_id": "dev-A", "events": [event]})
        services.record_batch({"anon_id": "dev-B", "events": [event]})
        assert len(list(store.iter_events())) == 3
        data = dashboard.compute("7d")
        assert data.totals["events"] == 2
        assert data.duplicates == 1


@pytest.mark.django_db
class TestErasureLeavesNothingInTheClaimTable:
    def test_after_erase_account_no_claim_row_holds_the_erased_ids(self, real_core):
        from stapel_analytics.erasure import erase_account
        from stapel_analytics.privacy import hash_user_id

        services.record_batch({
            "anon_id": "dev-erased",
            "session_id": "sess-erased",
            "events": [
                _event("evt-1", userHash=hash_user_id("u-erased")),
                _event("evt-2"),
            ],
        })
        services.record_batch({"session_id": "sess-erased", "events": [_event("evt-3")]})
        counts = erase_account("u-erased")
        assert counts["anonymous_ids"] == 1
        for raw in ("dev-erased", "sess-erased", "evt-1", "evt-2", "evt-3"):
            assert not any(raw in event_id for _, _, event_id in _claim_rows()), raw
        assert len(_claim_rows()) == 3


@pytest.mark.django_db
class TestLegacyClaims:
    """TRANSITION(0.11.0): claims written by 0.10.0 in clear."""

    def test_a_resend_of_an_event_claimed_in_the_old_format_is_a_duplicate(self, real_core):
        _plant_legacy_claim("a5:dev-A:e1")
        result = services.record_batch({"anon_id": "dev-A", "events": [_event("e1")]})
        assert result["accepted"] == 0 and result["duplicate"] == 1
        assert result["duplicates"] == [{"index": 0, "name": "a.b"}]
        assert list(store.iter_events()) == []
        assert len(_claim_rows()) == 1  # nothing new claimed

    def test_the_legacy_lookup_is_scoped_to_source_and_emitter(self, real_core):
        _plant_legacy_claim("a5:dev-A:e1")
        other_emitter = services.record_batch({"anon_id": "dev-B", "events": [_event("e1")]})
        other_source = services.record_batch(
            {"anon_id": "dev-A", "events": [_event("e1", source="ios")]}
        )
        assert other_emitter["accepted"] == 1 and other_source["accepted"] == 1

    def test_a_mixed_batch_keeps_the_receipt_indexes(self, real_core):
        _plant_legacy_claim("a5:dev-A:old")
        result = services.record_batch({
            "anon_id": "dev-A",
            "events": [_event("new1"), _event("old"), _event("new2"), _event("new1")],
        })
        assert result["accepted"] == 2
        assert [d["index"] for d in result["duplicates"]] == [1, 3]

    def test_a_legacy_server_id_claim_is_honoured(self, real_core):
        _plant_legacy_claim("g:srv-evt-1", source="server")
        result = services.track("a.b", {}, event_id="srv-evt-1")
        assert result["accepted"] == 0 and result["duplicate"] is True

    def test_the_lookup_is_one_query_per_batch(self, real_core, django_assert_num_queries):
        from stapel_analytics.ingest import normalize_batch

        events, _ = normalize_batch({
            "anon_id": "dev-A", "events": [_event(f"e{i}") for i in range(20)],
        })
        keys = [e.dedupe_key() for e in events]
        with django_assert_num_queries(1):
            assert store.legacy_claimed(store.stream_name(), events, keys) == set()

    def test_purge_removes_clear_rows_only_and_is_idempotent(self, real_core, capsys):
        from django.core.management import call_command
        from stapel_core.django.eventstore.models import EventIdClaim

        services.record_batch({"anon_id": "dev-A", "events": [_event("e1")]})
        services.track("a.b", {}, event_id="srv-evt-1")
        _plant_legacy_claim("a5:dev-A:e0")
        _plant_legacy_claim("s5:sess-1:e0")
        EventIdClaim.objects.create(
            stream="another-stream", source="web", event_id="a5:dev-A:e0",
            claimed_at=timezone.now(),
        )
        call_command("analytics_purge_clear_claims", "--dry-run")
        assert "2 clear-format" in capsys.readouterr().out
        assert len(_claim_rows()) == 5
        call_command("analytics_purge_clear_claims")
        assert "2 clear-format" in capsys.readouterr().out
        ids = sorted(event_id for _, _, event_id in _claim_rows())
        assert len(ids) == 3 and sum(i.startswith("h:") for i in ids) == 2
        assert ("another-stream", "web", "a5:dev-A:e0") in _claim_rows()
        call_command("analytics_purge_clear_claims")
        assert "0 clear-format" in capsys.readouterr().out
        assert len(_claim_rows()) == 3

    def test_w019_warns_while_clear_rows_exist_and_not_after_the_purge(self, real_core):
        from django.core.management import call_command

        assert checks.check_clear_claims(None) == []
        _plant_legacy_claim("a5:dev-A:e0")
        assert [m.id for m in checks.check_clear_claims(None)] == ["analytics.W019"]
        call_command("analytics_purge_clear_claims")
        assert checks.check_clear_claims(None) == []

    def test_w019_is_quiet_with_only_server_ids_and_digests(self, real_core):
        _plant_legacy_claim("g:srv-evt-1", source="server")
        services.record_batch({"anon_id": "dev-A", "events": [_event("e1")]})
        assert checks.check_clear_claims(None) == []


@pytest.mark.django_db
class TestLegacyProbe:
    """TRANSITION(0.11.0): the per-process cache of "no old rows remain"."""

    def _batch(self, n=3):
        from stapel_analytics.ingest import normalize_batch

        events, _ = normalize_batch(
            {"anon_id": "dev-A", "events": [_event(f"e{i}") for i in range(n)]}
        )
        return events, [e.dedupe_key() for e in events]

    def test_a_clean_stream_costs_one_probe_then_no_query(self, real_core, django_assert_num_queries):
        events, keys = self._batch()
        with django_assert_num_queries(1):  # the probe
            assert store.legacy_claimed(store.stream_name(), events, keys) == set()
        with django_assert_num_queries(0):  # trusted for the window
            assert store.legacy_claimed(store.stream_name(), events, keys) == set()

    def test_rows_found_keep_the_lookup_on(self, real_core, django_assert_num_queries):
        _plant_legacy_claim("a5:dev-A:other")
        events, keys = self._batch()
        store.legacy_claimed(store.stream_name(), events, keys)
        with django_assert_num_queries(2):  # probe + lookup, every batch
            store.legacy_claimed(store.stream_name(), events, keys)

    def test_the_probe_is_repeated_after_the_window(self, real_core, monkeypatch):
        events, keys = self._batch()
        store.legacy_claimed(store.stream_name(), events, keys)
        _plant_legacy_claim("a5:dev-A:e0")  # a late 0.10.0 node
        assert store.legacy_claimed(store.stream_name(), events, keys) == set()
        clock = store.time.monotonic() + store.LEGACY_REPROBE_SECONDS + 1
        monkeypatch.setattr(store.time, "monotonic", lambda: clock)
        assert store.legacy_claimed(store.stream_name(), events, keys) == {0}

    def test_the_purge_resets_the_probe(self, real_core):
        from django.core.management import call_command

        _plant_legacy_claim("a5:dev-A:e0")
        events, keys = self._batch()
        assert store.legacy_claimed(store.stream_name(), events, keys) == {0}
        call_command("analytics_purge_clear_claims")
        assert store.legacy_claimed(store.stream_name(), events, keys) == set()

    def test_w019_is_a_deploy_check(self):
        from django.core.checks.registry import registry

        assert checks.check_clear_claims in registry.deployment_checks
        assert checks.check_clear_claims not in registry.registered_checks


@pytest.mark.skipif(
    os.environ.get("STAPEL_TEST_DB", "").lower() != "postgres",
    reason="the plan is PostgreSQL's",
)
@pytest.mark.django_db
def test_the_legacy_lookup_uses_the_claim_index(real_core):
    from django.db import connection as conn

    _plant_legacy_claim("a5:dev-A:e0")
    with conn.cursor() as cursor:
        cursor.execute("ANALYZE")
    model, alias = store._claim_model_and_alias()

    def index_condition(**extra):
        queryset = model.objects.using(alias).filter(
            stream=store.stream_name(), event_id__in={"a5:dev-A:e0"}, **extra,
        ).values_list("source", "event_id")
        sql, params = queryset.query.sql_with_params()
        with conn.cursor() as cursor:
            cursor.execute("SET enable_seqscan = off")
            cursor.execute("EXPLAIN " + sql, params)
            plan = "\n".join(row[0] for row in cursor.fetchall())
        return " ".join(line for line in plan.splitlines() if "Index Cond" in line), plan

    condition, plan = index_condition(source__in={"web"})
    assert "evt_claim_key_uniq" in plan and "source" in condition and "event_id" in condition, plan
    # Inversion: without the source the index is entered on the stream alone
    # and walked in full — the shape that was 10 ms at 300k rows.
    assert "source" not in index_condition()[0]
