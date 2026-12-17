"""Ingest visibility: refusal counters, the throttle, catalogs, the flush
timer, and the privacy invariants of everything new."""
import json
import pathlib
import threading
from unittest import mock

import pytest
from django.core.cache import cache
from django.utils import timezone

from stapel_analytics import checks, dashboard, registry, store

INGEST = "/analytics/api/v1/events"
ROOT = pathlib.Path(__file__).resolve().parent.parent
DECLARED = {"app.opened": {"description": "opened"}}
IP = "203.0.113.77"
UA = "UnitTestBrowser/9.9 (distinctive-agent-marker)"


@pytest.fixture(autouse=True)
def _declared(settings):
    settings.STAPEL_ANALYTICS = {"EVENTS": dict(DECLARED),
                                 "WRITE_KEYS": {"wk_web": "web"}}
    cache.clear()
    yield
    cache.clear()


def stats_rows():
    store.flush_refusals()
    return list(store.iter_events(stream="analytics.ingest"))


def post(api_client, body, **extra):
    return api_client.post(INGEST, body, format="json", REMOTE_ADDR=IP,
                           HTTP_USER_AGENT=UA, **extra)


@pytest.mark.django_db
class TestRefusalCounters:
    def test_per_event_rejections_are_counted_by_reason(self, api_client):
        response = post(api_client, {"write_key": "wk_web", "events": [
            {"name": "app.opened", "props": {"contact": "someone@example.com"}},
            {"name": "app.opened", "props": {"contact": "a@b.example"}},
            {"kind": "track"},
            {"name": "app.opened"},
        ]})
        assert response.status_code == 202
        counts = {(r["source"], r["reason"]): r["count"] for r in stats_rows()}
        assert counts == {("web", "pii"): 2, ("web", "missing_name"): 1}

    def test_a_bad_write_key_is_counted_as_unkeyed(self, api_client, settings):
        settings.STAPEL_ANALYTICS = {**settings.STAPEL_ANALYTICS, "REQUIRE_WRITE_KEY": True}
        response = post(api_client, {"write_key": "nope", "events": []})
        assert response.status_code == 401
        assert [(r["source"], r["reason"], r["count"]) for r in stats_rows()] == [
            ("unkeyed", "write_key", 1)]

    def test_shape_and_size_refusals_are_counted(self, api_client, settings):
        settings.STAPEL_ANALYTICS = {**settings.STAPEL_ANALYTICS, "MAX_BATCH_SIZE": 1}
        post(api_client, {"write_key": "wk_web", "events": "nope"})
        post(api_client, {"write_key": "wk_web", "events": [{"name": "a"}, {"name": "b"}]})
        reasons = {r["reason"] for r in stats_rows()}
        assert reasons == {"batch_shape", "batch_too_large"}

    def test_the_dashboard_shows_them(self, api_client):
        post(api_client, {"write_key": "wk_web", "events": [{"kind": "track"}]})
        store.flush_refusals()
        data = dashboard.compute("today")
        assert data.refusals == [{"source": "web", "reason": "missing_name", "count": 1}]

    def test_recording_can_be_turned_off(self, api_client, settings):
        settings.STAPEL_ANALYTICS = {**settings.STAPEL_ANALYTICS, "INGEST_STATS_STREAM": None}
        post(api_client, {"write_key": "wk_web", "events": [{"kind": "track"}]})
        assert stats_rows() == []
        assert dashboard.compute("today").refusals == []

    def test_counters_are_purged_with_the_retention(self, api_client):
        from datetime import timedelta

        from stapel_analytics import services

        post(api_client, {"write_key": "wk_web", "events": [{"kind": "track"}]})
        assert stats_rows()
        services.purge_events(older_than=timezone.now() + timedelta(seconds=1))
        assert stats_rows() == []


@pytest.mark.django_db
class TestThrottle:
    def test_off_by_default(self, api_client):
        for _ in range(5):
            assert post(api_client, {"write_key": "wk_web", "events": []}).status_code == 202

    def test_a_rate_limits_per_client_ip_and_is_counted(self, api_client, settings):
        settings.STAPEL_ANALYTICS = {**settings.STAPEL_ANALYTICS,
                                     "INGEST_THROTTLE_RATE": "2/min"}
        codes = [post(api_client, {"write_key": "wk_web", "events": []}).status_code
                 for _ in range(3)]
        assert codes == [202, 202, 429]
        other = api_client.post(INGEST, {"write_key": "wk_web", "events": []},
                                format="json", REMOTE_ADDR="198.51.100.2")
        assert other.status_code == 202
        assert [(r["reason"], r["count"]) for r in stats_rows()] == [("rate", 1)]

    def test_the_429_carries_the_fleet_envelope(self, api_client, settings):
        settings.STAPEL_ANALYTICS = {**settings.STAPEL_ANALYTICS,
                                     "INGEST_THROTTLE_RATE": "1/min"}
        post(api_client, {"events": []})
        response = post(api_client, {"events": []})
        assert response.status_code == 429
        assert "error" in json.dumps(response.json())


@pytest.mark.django_db
class TestNothingIdentifyingIsStored:
    def test_no_ip_or_user_agent_in_any_stream(self, api_client, settings):
        settings.STAPEL_ANALYTICS = {**settings.STAPEL_ANALYTICS,
                                     "INGEST_THROTTLE_RATE": "1/min"}
        post(api_client, {"write_key": "wk_web", "events": [
            {"name": "app.opened", "userHash": "h" * 64},
            {"name": "app.opened", "props": {"c": "x@y.example"}},
        ]})
        post(api_client, {"write_key": "wk_web", "events": []})  # throttled
        store.flush_refusals()
        from stapel_core.django.eventstore.models import EventRecord

        dump = json.dumps(list(EventRecord.objects.values("stream", "payload", "project",
                                                          "task", "container")))
        assert {"analytics", "analytics.ingest"} <= set(
            EventRecord.objects.values_list("stream", flat=True))
        assert IP not in dump and "distinctive-agent-marker" not in dump

    def test_counter_rows_carry_three_keys_only(self, api_client):
        post(api_client, {"write_key": "wk_web", "events": [{"kind": "track"}]})
        for row in stats_rows():
            assert set(row) == {"source", "reason", "count", "ts"}


@pytest.mark.django_db
class TestErasure:
    def test_erasure_clears_the_subject_and_leaves_funnels_and_counters(self, api_client):
        from stapel_analytics import services
        from stapel_analytics.erasure import erase_account
        from stapel_analytics.models import Funnel
        from stapel_analytics.privacy import hash_user_id

        user_hash = hash_user_id("3f2504e0-4f89-41d3-9a0c-0305e82c3301")
        post(api_client, {"write_key": "wk_web", "anon_id": "dev-1", "events": [
            {"name": "app.opened", "userHash": user_hash},
            {"kind": "track"},
        ]})
        post(api_client, {"write_key": "wk_web", "events": [
            {"name": "app.opened", "userHash": "other" * 12}]})
        services.save_funnel(slug="f", steps=["app.opened", "identify"])
        erase_account("3f2504e0-4f89-41d3-9a0c-0305e82c3301")
        rows = list(store.iter_events())
        assert all(row.get("user_hash") != user_hash for row in rows)
        assert all(row.get("anon_id") != "dev-1" for row in rows)
        assert len(rows) == 1
        assert Funnel.objects.get(slug="f").steps == ["app.opened", "identify"]
        assert len(stats_rows()) == 1
        assert user_hash not in json.dumps(stats_rows(), default=str)


class TestHashVectors:
    VECTORS = ROOT / "docs" / "vectors" / "hash_user_id.json"

    def test_the_fixture_matches_hash_user_id(self, settings):
        from stapel_analytics.privacy import hash_user_id

        vectors = json.loads(self.VECTORS.read_text(encoding="utf-8"))["vectors"]
        assert len(vectors) >= 5 and any(v["salt"] for v in vectors)
        for vector in vectors:
            settings.STAPEL_ANALYTICS = {"USER_HASH_SALT": vector["salt"]}
            assert hash_user_id(vector["user_id"]) == vector["user_hash"], vector["note"]

    def test_a_literal_independent_of_the_fixture(self):
        from stapel_analytics.privacy import hash_user_id

        assert hash_user_id("3f2504e0-4f89-41d3-9a0c-0305e82c3301") == (
            "16362f566387b3cf5a6e92fb0a986c76ca20eb3a0c12cbdfbd0b29501e0c18df")

    def test_it_ships_in_the_wheel(self):
        import tomllib

        data = tomllib.loads((ROOT / "pyproject.toml").read_text())
        patterns = data["tool"]["setuptools"]["package-data"]["stapel_analytics"]
        assert "docs/vectors/*.json" in patterns


class TestEventsFiles:
    def _write(self, tmp_path, name, events):
        path = tmp_path / name
        path.write_text(json.dumps({"schema": 1, "events": events}))
        return str(path)

    def test_several_catalogs_merge_in_order(self, settings, tmp_path):
        web = self._write(tmp_path, "web.json", [{"name": "web.a", "description": "1"},
                                                 {"name": "shared", "description": "web"}])
        app = self._write(tmp_path, "app.json", [{"name": "app.b", "description": "2"},
                                                 {"name": "shared", "description": "app"}])
        settings.STAPEL_ANALYTICS = {"EVENTS_FILES": [web, app]}
        merged = registry.event_registry()
        assert {"web.a", "app.b", "shared"} <= set(merged)
        assert merged["shared"]["description"] == "app"

    def test_events_file_still_works_and_comes_first(self, settings, tmp_path):
        one = self._write(tmp_path, "one.json", [{"name": "x", "description": "file"}])
        two = self._write(tmp_path, "two.json", [{"name": "x", "description": "files"}])
        settings.STAPEL_ANALYTICS = {"EVENTS_FILE": one, "EVENTS_FILES": [two]}
        assert registry.event_registry()["x"]["description"] == "files"

    def test_e002_names_each_broken_file(self, settings, tmp_path):
        good = self._write(tmp_path, "good.json", [{"name": "g", "description": "g"}])
        bad = tmp_path / "bad.json"
        bad.write_text("{nope")
        settings.STAPEL_ANALYTICS = {"EVENTS_FILES": [good, str(bad), str(tmp_path / "missing.json")]}
        errors = checks.check_events_file(None)
        assert [e.id for e in errors] == ["analytics.E002", "analytics.E002"]
        assert "bad.json" in errors[0].msg and "missing.json" in errors[1].msg

    def test_a_string_is_refused(self, settings, tmp_path):
        settings.STAPEL_ANALYTICS = {"EVENTS_FILES": "one.json"}
        assert [e.id for e in checks.check_events_file(None)] == ["analytics.E002"]


class TestNewChecks:
    def test_w015_fires_without_a_catalog_and_stays_quiet_with_one(self, settings):
        settings.STAPEL_ANALYTICS = {"DASHBOARD_ENABLED": True}
        assert [w.id for w in checks.check_dashboard_catalog(None)] == ["analytics.W015"]
        settings.STAPEL_ANALYTICS = {"DASHBOARD_ENABLED": True, "EVENTS": dict(DECLARED)}
        assert checks.check_dashboard_catalog(None) == []
        settings.STAPEL_ANALYTICS = {"DASHBOARD_ENABLED": False}
        assert checks.check_dashboard_catalog(None) == []

    def test_w015_does_not_repeat_w001_for_a_host_that_never_opted_in(self, settings):
        settings.STAPEL_ANALYTICS = {}
        assert checks.check_dashboard_catalog(None) == []
        w001 = checks.check_registry_declared(None)
        assert [w.id for w in w001] == ["analytics.W001"]
        assert "dashboard" in w001[0].hint

    def test_w015_reads_a_flat_setting_or_the_environment_as_opt_in(self, settings, monkeypatch):
        settings.STAPEL_ANALYTICS = {}
        settings.DASHBOARD_ENABLED = True
        assert [w.id for w in checks.check_dashboard_catalog(None)] == ["analytics.W015"]
        del settings.DASHBOARD_ENABLED
        monkeypatch.setenv("DASHBOARD_ENABLED", "true")
        assert [w.id for w in checks.check_dashboard_catalog(None)] == ["analytics.W015"]

    def test_w016_is_a_deploy_check(self, settings):
        from django.core import checks as django_checks

        deploy = django_checks.registry.registry.get_checks(include_deployment_checks=True)
        normal = django_checks.registry.registry.get_checks()
        assert checks.check_write_key_in_production in deploy
        assert checks.check_write_key_in_production not in normal

    def test_w016_fires_without_required_keys(self, settings):
        settings.STAPEL_ANALYTICS = {}
        assert [w.id for w in checks.check_write_key_in_production(None)] == ["analytics.W016"]
        settings.STAPEL_ANALYTICS = {"REQUIRE_WRITE_KEY": True, "WRITE_KEYS": {"k": "web"}}
        assert checks.check_write_key_in_production(None) == []

    def test_w016_is_silent_in_the_prototype_stage(self, settings):
        settings.STAPEL_ANALYTICS = {}
        with mock.patch("stapel_core.django.presets.stage", return_value="prototype"):
            assert checks.check_write_key_in_production(None) == []


class TestFlushTimer:
    def test_no_timer_when_the_buffer_is_synchronous(self):
        assert store.schedule_flush() is False

    def test_a_buffered_append_arms_one_timer_that_flushes(self, settings):
        settings.STAPEL_EVENTSTORE = {"BUFFER_SYNC": False}
        settings.STAPEL_ANALYTICS = {"FLUSH_TIMER_SECONDS": 0.05}
        done = threading.Event()
        with mock.patch("stapel_core.eventstore.flush", side_effect=lambda: done.set()) as flush, \
                mock.patch("django.db.connections.close_all"):
            assert store.schedule_flush() is True
            assert store.schedule_flush() is False  # one pending timer at most
            assert done.wait(2)
        assert flush.call_count == 1
        store._timer = None

    def test_zero_disables_it(self, settings):
        settings.STAPEL_EVENTSTORE = {"BUFFER_SYNC": False}
        settings.STAPEL_ANALYTICS = {"FLUSH_TIMER_SECONDS": 0}
        assert store.schedule_flush() is False


class TestCatalogFreshness:
    def test_the_compiled_ru_catalog_matches_the_po_file(self):
        import gettext
        import re

        po = (ROOT / "locale" / "ru" / "LC_MESSAGES" / "django.po").read_text(encoding="utf-8")
        mo = ROOT / "locale" / "ru" / "LC_MESSAGES" / "django.mo"
        catalog = gettext.GNUTranslations(mo.open("rb"))

        def unquote(block):
            return "".join(json.loads(f'"{part}"') for part in re.findall(r'"((?:[^"\\]|\\.)*)"', block))

        entries = re.findall(r'^msgid ((?:".*"\n)+)msgstr ((?:".*"\n?)+)', po, re.M)
        checked = 0
        for msgid, msgstr in entries:
            source, translated = unquote(msgid), unquote(msgstr)
            if not source:
                continue
            assert translated, f"untranslated: {source!r}"
            assert catalog.gettext(source) == translated
            checked += 1
        assert checked >= 40


@pytest.mark.django_db
class TestPagedWalk:
    """The cursor's time is repeated as a range bound (store._narrowed); the
    walk must still return every row exactly once, ties included."""

    def _seed(self):
        from datetime import timedelta

        from stapel_analytics.ingest import NormalizedEvent

        base = timezone.now() - timedelta(hours=1)
        moments = [base, base, base, base + timedelta(seconds=1),
                   base + timedelta(seconds=1), base + timedelta(seconds=2), base]
        store.append([
            NormalizedEvent(name="app.opened", kind="track", ts=at, event_id=f"p{i}")
            for i, at in enumerate(moments)
        ])
        return base

    @pytest.mark.parametrize("reverse", [False, True])
    def test_every_row_once_in_order(self, settings, reverse):
        from datetime import timedelta

        base = self._seed()
        rows = list(store.iter_events(
            time_range=(base - timedelta(minutes=1), timezone.now()),
            page_size=2, reverse=reverse))
        ids = [row["event_id"] for row in rows]
        assert sorted(ids) == sorted(f"p{i}" for i in range(7))
        times = [row["ts"] for row in rows]
        assert times == sorted(times, reverse=reverse)

    def test_an_open_range_works_too(self):
        self._seed()
        assert len(list(store.iter_events(page_size=3, reverse=True))) == 7
        assert len(list(store.iter_events(page_size=3))) == 7
