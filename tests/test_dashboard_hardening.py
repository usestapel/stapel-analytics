"""Review hardening of the dashboard and the ingest counters: bounded
refusal writes, the truncation boundary, throttles that add up, the cache
key and single flight, fork safety, funnel names, escaping, access."""
import multiprocessing
import random
import re
import threading
import time
from datetime import datetime, timedelta
from unittest import mock

import pytest
from django.core.cache import cache
from django.test import Client
from django.utils import timezone

from stapel_analytics import dashboard, store
from stapel_analytics.tests.test_dashboard import (
    DECLARED, SUBJECT_IDS, URL, client_for, ev, make_user, seed,
)

INGEST = "/analytics/api/v1/events"
XSS = ['<script>alert(1)</script>', '"><svg onload=alert(2)>',
       "'><img src=x onerror=alert(3)>"]


@pytest.fixture(autouse=True)
def _declared(settings):
    settings.STAPEL_ANALYTICS = {"EVENTS": dict(DECLARED)}
    cache.clear()
    yield
    cache.clear()


def ingest_rows():
    from stapel_core.django.eventstore.models import EventRecord

    return EventRecord.objects.filter(stream="analytics.ingest")


def root_client():
    return client_for(make_user("root", staff=True, superuser=True))


# ── H1: refusals never write on the request path ─────────────────────


@pytest.mark.django_db
class TestRefusalWritesAreBounded:
    def test_a_refused_flood_under_buffer_sync_writes_one_row_per_key(self, api_client, settings):
        settings.STAPEL_EVENTSTORE = {"BUFFER_SYNC": True}
        settings.STAPEL_ANALYTICS = {"EVENTS": dict(DECLARED), "INGEST_THROTTLE_RATE": "2/min"}
        for _ in range(50):
            api_client.post(INGEST, {"events": "nope"}, format="json", REMOTE_ADDR="192.0.2.1")
        for _ in range(50):
            api_client.post(INGEST, {"events": []}, format="json", REMOTE_ADDR="192.0.2.2")
        # 98 refused requests, and not one INSERT on their path.
        assert ingest_rows().count() == 0
        written = store.flush_refusals()
        rows = {(r.payload["source"], r.payload["reason"]): r.payload["count"]
                for r in ingest_rows()}
        assert written == len(rows) == 2
        assert rows == {("web", "batch_shape"): 2, ("unknown", "rate"): 96}

    def test_the_timer_writes_at_most_one_row_per_key_per_interval(self, settings):
        settings.STAPEL_ANALYTICS = {"EVENTS": dict(DECLARED), "FLUSH_TIMER_SECONDS": 0.1}
        batches = []
        with mock.patch("stapel_core.eventstore.append_batch",
                        side_effect=lambda rows: batches.append(list(rows))), \
                mock.patch("django.db.connections.close_all"):
            deadline = time.monotonic() + 0.55
            recorded = 0
            while time.monotonic() < deadline:
                for reason in ("pii", "too_old", "rate"):
                    store.record_refusal("web", reason)
                    recorded += 1
                time.sleep(0.001)
            time.sleep(0.25)
        assert 1 <= len(batches) <= 7  # ~0.55 s / 0.1 s, plus the tail
        assert all(len(rows) <= 3 for rows in batches)
        assert sum(row.payload["count"] for rows in batches for row in rows) == recorded

    def test_the_counter_timer_also_writes_the_store_buffer(self, settings):
        """Without BUFFER_SYNC the store only buffers what the counters hand
        it; the counter timer flushes the store so nothing waits for the
        next unrelated append."""
        settings.STAPEL_EVENTSTORE = {"BUFFER_SYNC": False}
        settings.STAPEL_ANALYTICS = {"EVENTS": dict(DECLARED), "FLUSH_TIMER_SECONDS": 0.05}
        calls = []
        done = threading.Event()

        def flushed():
            calls.append("flush")
            done.set()

        with mock.patch("stapel_core.eventstore.append_batch",
                        side_effect=lambda rows: calls.append("append")), \
                mock.patch("stapel_core.eventstore.flush", side_effect=flushed), \
                mock.patch("django.db.connections.close_all"):
            store.record_refusal("web", "pii")
            assert done.wait(2)
        assert calls == ["append", "flush"]

    def test_the_counters_reach_the_table_within_an_interval_without_buffer_sync(self, settings):
        from stapel_core import eventstore

        settings.STAPEL_EVENTSTORE = {"BUFFER_SYNC": False, "BUFFER_SIZE": 1000,
                                      "BUFFER_INTERVAL": 3600}
        settings.STAPEL_ANALYTICS = {"EVENTS": dict(DECLARED), "FLUSH_TIMER_SECONDS": 0.05}
        written = []
        real_flush = eventstore.flush
        with mock.patch("stapel_analytics.store._refusal_timer_flush") as body:
            store.record_refusal("web", "pii")
            store._refusal_timer.join(2)
        assert body.call_count == 1
        # Run the real timer body on this thread (SQLite in memory is
        # per-connection): after it, the row is in the table, not the buffer.
        with mock.patch("django.db.connections.close_all"), \
                mock.patch("stapel_core.eventstore.flush",
                           side_effect=lambda: written.append(real_flush())):
            store._refusal_timer_flush()
        assert written
        assert ingest_rows().count() == 1

    def test_zero_flush_timer_still_coalesces_the_counters(self, settings):
        settings.STAPEL_ANALYTICS = {"EVENTS": dict(DECLARED), "FLUSH_TIMER_SECONDS": 0}
        with mock.patch("stapel_core.eventstore.append_batch") as append:
            store.record_refusal("web", "pii")
            assert store._refusal_timer is not None
            assert store._refusal_timer.interval == store.DEFAULT_REFUSAL_FLUSH_SECONDS
        assert append.call_count == 0

    def test_ten_thousand_random_sources_stay_bounded(self, settings):
        configured = {f"wk_{i}": f"client-{i}" for i in range(500)}
        settings.STAPEL_ANALYTICS = {"EVENTS": dict(DECLARED), "WRITE_KEYS": configured}
        rng = random.Random(7)
        sources = list(configured.values())
        for _ in range(10_000):
            source = rng.choice(sources) if rng.random() < 0.5 else (
                "junk-" + "".join(rng.choice("abcdef") for _ in range(12)))
            store.record_refusal(source, rng.choice(["pii", "too_old"]))
        assert len(store._stats_pending) <= store.MAX_REFUSAL_KEYS + 1
        assert store.OVERFLOW_KEY in store._stats_pending
        assert not any(source.startswith("junk-") for source, _ in store._stats_pending)
        assert sum(store._stats_pending.values()) == 10_000
        assert store.flush_refusals() <= store.MAX_REFUSAL_KEYS + 1

    def test_unknown_sources_collapse_and_names_are_bounded(self, settings):
        long_name = "x" * 300
        settings.STAPEL_ANALYTICS = {"EVENTS": dict(DECLARED), "WRITE_KEYS": {"k": long_name}}
        assert store.refusal_key("someone@example.com", "pii") == ("unknown", "pii")
        assert store.refusal_key(long_name, "pii") == ("x" * store.MAX_REFUSAL_SOURCE_LENGTH, "pii")
        assert store.refusal_key("web", "pii") == ("web", "pii")
        assert store.refusal_key("unkeyed", "write_key") == ("unkeyed", "write_key")


# ── L5: fork safety ──────────────────────────────────────────────────


def _child_report(conn):
    acquired = store._stats_lock.acquire(timeout=1)
    conn.send({"pending": dict(store._stats_pending), "acquired": acquired,
               "timer": store._refusal_timer})
    conn.close()


@pytest.mark.skipif("fork" not in multiprocessing.get_all_start_methods(),
                    reason="no fork start method on this platform")
def test_a_forked_child_starts_with_no_counts_and_free_locks():
    with store._stats_lock:
        store._stats_pending[("web", "pii")] = 5
    context = multiprocessing.get_context("fork")
    parent_end, child_end = context.Pipe()
    # The parent holds the lock across fork(), as another request thread
    # would: the child must not inherit it held.
    store._stats_lock.acquire()
    try:
        child = context.Process(target=_child_report, args=(child_end,))
        child.start()
    finally:
        store._stats_lock.release()
    assert parent_end.poll(10)
    report = parent_end.recv()
    child.join(10)
    assert report == {"pending": {}, "acquired": True, "timer": None}
    assert store._stats_pending == {("web", "pii"): 5}  # the parent keeps its own


# ── L1: the truncation boundary ──────────────────────────────────────


@pytest.mark.django_db
class TestTruncationBoundary:
    def _fill(self, settings, rows):
        settings.STAPEL_ANALYTICS = {"EVENTS": dict(DECLARED), "DASHBOARD_MAX_EVENTS": 5,
                                     "DASHBOARD_PAGE_SIZE": 2}
        now = timezone.now()
        store.append([ev("app.opened", at=now - timedelta(minutes=i), event_id=f"t{i}")
                      for i in range(rows)])

    def test_exactly_cap_rows_is_not_truncated(self, settings):
        self._fill(settings, 5)
        data = dashboard.compute("7d")
        assert (data.truncated, data.scanned, data.reached) == (False, 5, None)

    def test_one_row_past_the_cap_is(self, settings):
        self._fill(settings, 6)
        data = dashboard.compute("7d")
        assert (data.truncated, data.scanned) == (True, 5)
        assert data.totals["events"] == 5

    def test_the_refusal_walk_has_the_same_boundary(self, settings):
        settings.STAPEL_ANALYTICS = {"EVENTS": dict(DECLARED)}
        start = timezone.now() - timedelta(hours=1)
        for i in range(3):
            store.record_refusal("web", f"reason{i}")
        store.flush_refusals()
        _, truncated, _ = dashboard._refusals(start, timezone.now(), 3)
        assert truncated is False
        store.record_refusal("web", "reason3")
        store.flush_refusals()
        rows, truncated, _ = dashboard._refusals(start, timezone.now(), 3)
        assert truncated is True and len(rows) == 3


# ── L2: the ingest throttle is added to the host's ───────────────────


class DenyAll:
    def allow_request(self, request, view):
        return False

    def wait(self):
        return 30


@pytest.mark.django_db
class TestThrottlesAddUp:
    def test_the_hosts_default_throttles_still_apply(self, api_client):
        from rest_framework.views import APIView

        with mock.patch.object(APIView, "throttle_classes", [DenyAll]):
            response = api_client.post(INGEST, {"events": []}, format="json")
        assert response.status_code == 429

    def test_both_apply_together(self, api_client, settings):
        from rest_framework.views import APIView

        from stapel_analytics.throttle import IngestRateThrottle
        from stapel_analytics.views import IngestView

        settings.STAPEL_ANALYTICS = {"EVENTS": dict(DECLARED), "INGEST_THROTTLE_RATE": "1/min"}

        class AllowAll(DenyAll):
            def allow_request(self, request, view):
                return True

        with mock.patch.object(APIView, "throttle_classes", [AllowAll]):
            kinds = [type(t) for t in IngestView().get_throttles()]
            codes = [api_client.post(INGEST, {"events": []}, format="json").status_code
                     for _ in range(2)]
        assert kinds == [AllowAll, IngestRateThrottle]
        assert codes == [202, 429]


# ── L3 / L4: cache key and single flight ─────────────────────────────


class TestCacheKey:
    def test_the_time_zone_is_part_of_the_key(self):
        from django.utils import timezone as tz

        with tz.override("Asia/Tokyo"):
            tokyo = dashboard.cache_key("7d", None, None)
        with tz.override("America/New_York"):
            new_york = dashboard.cache_key("7d", None, None)
        assert tokyo != new_york

    def test_the_package_version_is_part_of_the_key(self):
        before = dashboard.cache_key("7d", None, None)
        with mock.patch.object(dashboard, "_package_version", return_value="99.0.0"):
            after = dashboard.cache_key("7d", None, None)
        assert before != after


class TestSingleFlight:
    def _race(self, n, **kwargs):
        calls = []
        gate = threading.Barrier(n)

        def slow_compute(window, steps=None, **_):
            calls.append(window)
            time.sleep(0.2)
            return dashboard.DashboardData(window=window, start=None, end=None,
                                           generated_at=None)

        results = []

        def worker():
            gate.wait()
            results.append(dashboard.cached("7d", **kwargs))

        with mock.patch.object(dashboard, "compute", side_effect=slow_compute):
            threads = [threading.Thread(target=worker) for _ in range(n)]
            [t.start() for t in threads]
            [t.join(10) for t in threads]
        return calls, results

    def test_a_cold_cache_computes_once_per_key(self):
        calls, results = self._race(6)
        assert len(calls) == 1
        assert sorted(hit for _, hit in results) == [False] + [True] * 5

    def test_concurrent_refreshes_share_one_compute(self):
        calls, results = self._race(4, refresh=True)
        assert len(calls) == 1 and len(results) == 4


# ── M1: funnel names in any script ───────────────────────────────────


@pytest.mark.django_db
class TestFunnelNames:
    def _save(self, client, name):
        return client.post(URL, {"name": name, "step1": "app.opened", "step2": "app.done"})

    def test_a_cyrillic_name_is_saved_under_an_ascii_slug(self):
        from stapel_analytics.models import Funnel

        client = root_client()
        name = "Регистрация"
        response = self._save(client, name)
        assert response.status_code == 302
        row = Funnel.objects.get()
        assert re.fullmatch(r"funnel-[0-9a-f]{8}", row.slug)
        assert row.title == name
        assert f"funnel={row.slug}" in response["Location"]
        page = client.get(response["Location"]).content.decode()
        assert name in page

    def test_an_emoji_name_keeps_its_ascii_part(self):
        from stapel_analytics.models import Funnel

        response = self._save(root_client(), "\U0001F680 Checkout")
        assert response.status_code == 302
        row = Funnel.objects.get()
        assert re.fullmatch(r"checkout-[0-9a-f]{8}", row.slug)
        assert row.title == "\U0001F680 Checkout"

    def test_names_that_differ_only_outside_ascii_do_not_collide(self):
        from stapel_analytics.dashboard_views import funnel_slug

        a = funnel_slug("Оплата v2")
        b = funnel_slug("Вход v2")
        assert a != b and a.startswith("v2-") and b.startswith("v2-")
        assert funnel_slug("Open to done") == "open-to-done"
        assert funnel_slug("   ") == ""

    def test_the_slug_is_routable_by_the_funnel_api(self):
        from django.urls import reverse

        from stapel_analytics.dashboard_views import funnel_slug

        slug = funnel_slug("Регистрация")
        assert slug in reverse("analytics-funnel", kwargs={"slug": slug})

    def test_saving_the_same_name_twice_does_not_overwrite(self):
        from stapel_analytics.models import Funnel

        client = root_client()
        self._save(client, "signup")
        client.post(URL, {"name": "signup", "step1": "app.opened", "step2": "app.step_two"})
        assert list(Funnel.objects.values_list("slug", "steps")) == [
            ("signup", ["app.opened", "app.done"])]


# ── Escaping ─────────────────────────────────────────────────────────


@pytest.mark.django_db
class TestEscaping:
    def test_client_strings_render_escaped(self):
        now = timezone.now()
        store.append([
            ev(bad, kind=kind, at=now - timedelta(minutes=i), event_id=f"x{i}{kind}",
               unregistered=kind == "track", source=XSS[(i + 1) % 3],
               context={"platform": XSS[(i + 2) % 3], "app_version": bad})
            for i, bad in enumerate(XSS) for kind in ("track", "page")
        ])
        html = root_client().get(URL).content.decode()
        for bad in XSS:
            assert bad not in html
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
        assert "&quot;&gt;&lt;svg onload=alert(2)&gt;" in html
        assert "<svg onload" not in html and "<img src=x" not in html
        for title in re.findall(r"<title>(.*?)</title>", html, re.S):
            assert "<" not in title and ">" not in title

    def test_declared_names_with_markup_render_escaped(self, settings):
        settings.STAPEL_ANALYTICS = {"EVENTS": {XSS[1]: {"description": "x"},
                                                "app.done": {"description": "y"}}}
        store.append([ev(XSS[1], event_id="d1", user_hash="u"),
                      ev("app.done", event_id="d2", user_hash="u")])
        html = root_client().get(URL, {"step1": XSS[1], "step2": "app.done"}).content.decode()
        assert XSS[1] not in html
        assert "<svg onload" not in html


# ── Page structure and wording ───────────────────────────────────────


@pytest.mark.django_db
class TestPageStructure:
    def test_every_table_has_a_header_row(self):
        seed()
        store.record_refusal("web", "pii")
        store.flush_refusals()
        html = root_client().get(URL).content.decode()
        body = html.split('id="content-main"', 1)[1]
        tables = re.findall(r"<table>(.*?)</table>", body, re.S)
        assert len(tables) >= 7
        assert all("<thead>" in table for table in tables)

    def test_charts_name_themselves_and_point_at_the_table(self):
        html = root_client().get(URL, {"window": "7d"}).content.decode()
        labels = re.findall(r'<svg class="sa-chart"[^>]*aria-label="([^"]+)"', html)
        assert len(labels) == 2
        assert labels[0].startswith("Bar chart: events per day,")
        assert labels[1].startswith("Grouped bar chart: signed-in users")
        assert all("per-day table" in label for label in labels)
        assert "<caption>Per day</caption>" in html

    def test_the_funnel_says_anonymous_and_signed_in_are_not_joined(self):
        html = root_client().get(URL, {"step1": "app.opened", "step2": "app.done"}).content
        assert b"Anonymous and signed-in activity is not joined" in html


# ── Access (ported from the review's probes) ─────────────────────────


@pytest.mark.django_db
class TestAccessMatrix:
    def test_staff_without_the_permission_cannot_refresh_or_save(self):
        from stapel_analytics.models import Funnel

        client = client_for(make_user("ops", staff=True))
        with mock.patch.object(dashboard, "compute") as compute:
            assert client.get(URL, {"refresh": "1"}).status_code == 403
        assert compute.call_count == 0
        response = client.post(URL, {"name": "x", "step1": "app.opened", "step2": "app.done"})
        assert response.status_code == 403
        assert not Funnel.objects.exists()

    def test_non_staff_with_both_permissions_cannot_save(self):
        from django.contrib.auth.models import Permission

        user = make_user("member", perm=True)
        user.user_permissions.add(Permission.objects.get(codename="add_funnel"))
        response = client_for(user).post(
            URL, {"name": "x", "step1": "app.opened", "step2": "app.done"})
        assert response.status_code == 302 and "login" in response["Location"]

    def test_an_inactive_holder_is_refused(self):
        user = make_user("gone", staff=True, perm=True)
        user.is_active = False
        user.save()
        client = Client()
        client.force_login(user)
        assert client.get(URL).status_code in (302, 403)

    def test_saving_needs_a_csrf_token(self):
        from stapel_analytics.models import Funnel

        client = Client(enforce_csrf_checks=True)
        client.force_login(make_user("root", staff=True, superuser=True))
        response = client.post(URL, {"name": "x", "step1": "app.opened", "step2": "app.done"})
        assert response.status_code == 403
        assert not Funnel.objects.exists()

    def test_the_cached_result_holds_no_subject_id(self):
        import pickle

        seed()
        for window in ("today", "7d", "30d"):
            data, _ = dashboard.cached(window, ["app.opened", "app.step_two"])
            blob = pickle.dumps(data)
            for subject in SUBJECT_IDS:
                assert subject.encode() not in blob


# ── Semantics pinned by the review ───────────────────────────────────


@pytest.mark.django_db
class TestSemantics:
    def test_day_buckets_across_a_dst_change(self, settings):
        settings.TIME_ZONE = "Europe/Berlin"
        timezone.deactivate()
        berlin = timezone.get_default_timezone()
        now = datetime(2026, 3, 30, 10, 0, tzinfo=berlin)
        moments = (datetime(2026, 3, 29, 0, 30, tzinfo=berlin),
                   datetime(2026, 3, 28, 23, 30, tzinfo=berlin),
                   datetime(2026, 3, 29, 23, 30, tzinfo=berlin))
        settings.STAPEL_ANALYTICS = {"EVENTS": dict(DECLARED), "MAX_EVENT_AGE_SECONDS": 0}
        store.append([ev("app.opened", at=at, event_id=f"dst{i}")
                      for i, at in enumerate(moments)])
        data = dashboard.compute("7d", now=now)
        by_day = {row.day.isoformat(): row.events for row in data.days}
        assert by_day["2026-03-28"] == 1 and by_day["2026-03-29"] == 2
        assert data.start == datetime(2026, 3, 24, 0, 0, tzinfo=berlin)

    def test_a_subject_converting_twice_counts_once_and_nothing_is_stitched(self):
        at = timezone.now() - timedelta(hours=2)
        minute = timedelta(minutes=1)
        store.append([
            ev("app.opened", at=at, user_hash="U1", event_id="f1"),
            ev("app.done", at=at + minute, user_hash="U1", event_id="f2"),
            ev("app.opened", at=at + 2 * minute, user_hash="U1", event_id="f3"),
            ev("app.done", at=at + 3 * minute, user_hash="U1", event_id="f4"),
            # Starts anonymous, signs in before the last step.
            ev("app.opened", at=at, anon_id="A2", event_id="f5"),
            ev("app.done", at=at + minute, anon_id="A2", user_hash="U2", event_id="f6"),
        ])
        data = dashboard.compute("7d", ["app.opened", "app.done"])
        assert [step["count"] for step in data.funnel["steps"]] == [2, 1]

    def test_the_erasure_walk_sees_every_tied_row(self, settings):
        from stapel_analytics import erasure

        settings.STAPEL_ANALYTICS = {"EVENTS": dict(DECLARED), "QUERY_PAGE_SIZE": 2}
        at = timezone.now() - timedelta(hours=1)
        store.append([ev("app.opened", at=at + timedelta(microseconds=i % 2), user_hash="H",
                         anon_id=f"anon{i}", event_id=f"g{i}") for i in range(23)])
        store.append([ev("app.opened", at=at, user_hash="other", anon_id="keep",
                         event_id="k")])
        assert sorted(erasure.linked_anon_ids("H")) == sorted(f"anon{i}" for i in range(23))

    @pytest.mark.parametrize("seed_value", range(12))
    def test_paging_returns_every_row_once_in_order(self, seed_value):
        rng = random.Random(seed_value)
        offsets = [rng.randint(0, 4) for _ in range(rng.randint(0, 40))]
        page, reverse, bounded = rng.randint(1, 7), rng.random() < 0.5, rng.random() < 0.5
        base = timezone.now().replace(microsecond=0) - timedelta(hours=1)
        store.append([ev("app.opened", at=base + timedelta(microseconds=o), event_id=f"r{i}")
                      for i, o in enumerate(offsets)])
        store.flush()
        span = (base, base + timedelta(microseconds=4)) if bounded else None
        rows = list(store.iter_events(time_range=span, page_size=page, reverse=reverse))
        got = [row["event_id"] for row in rows]
        expected = [f"r{i}" for i, o in enumerate(offsets) if not bounded or o < 4]
        assert sorted(got) == sorted(expected) and len(got) == len(set(got))
        stamps = [row["ts"] for row in rows]
        assert stamps == sorted(stamps, reverse=reverse)
        single = [row["event_id"] for row in
                  store.iter_events(time_range=span, page_size=10_000, reverse=reverse)]
        assert got == single


# ── Timers against a real database ───────────────────────────────────


@pytest.mark.django_db(transaction=True)
def test_timers_and_request_flushes_neither_lose_nor_duplicate(settings):
    from django.db import connection
    from stapel_core import eventstore

    import os

    if os.environ.get("STAPEL_TEST_DB", "").lower() != "postgres":
        pytest.skip("needs a database that threads share (the PostgreSQL CI leg)")
    assert connection.vendor == "postgresql"
    settings.STAPEL_EVENTSTORE = {"BUFFER_SYNC": False, "BUFFER_SIZE": 7,
                                  "BUFFER_INTERVAL": 0.01}
    settings.STAPEL_ANALYTICS = {"EVENTS": dict(DECLARED), "FLUSH_TIMER_SECONDS": 0.001}
    per_thread, threads_n = 300, 8
    errors = []

    def worker(k):
        from django.db import connections

        try:
            for i in range(per_thread):
                store.append([ev("app.opened", event_id=f"w{k}-{i}")])
                store.record_refusal("web", "pii")
                if i % 13 == 0:
                    eventstore.flush()
                    store.flush_refusals()
        except Exception as exc:  # pragma: no cover
            errors.append(exc)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=worker, args=(k,)) for k in range(threads_n)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    time.sleep(0.3)
    store.flush_refusals()
    eventstore.flush()
    assert not errors, errors
    ids = [row["event_id"] for row in store.iter_events(page_size=5000)]
    assert len(ids) == per_thread * threads_n == len(set(ids))
    total = sum(row["count"] for row in store.iter_events(stream=store.stats_stream_name()))
    assert total == per_thread * threads_n
