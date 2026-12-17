"""The admin dashboard: access, tiles, the bound, the funnel, privacy."""
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.test import Client
from django.utils import timezone

from stapel_analytics import dashboard, store
from stapel_analytics.ingest import NormalizedEvent

URL = "/admin/analytics/analyticsdashboard/"
DECLARED = {
    "app.opened": {"description": "opened"},
    "app.step_two": {"description": "second step"},
    "app.done": {"description": "done"},
}
#: Subject ids seeded below. The page must never contain any of them.
SUBJECT_IDS = (
    "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90",
    "f0e1d2c3b4a5968778695a4b3c2d1e0ff0e1d2c3b4a5968778695a4b3c2d1e0f",
    "anon-7c1f2b9e-device",
    "anon-55aa66bb-device",
    "sess-0c0ffee0",
    "sess-1deadbee",
)
USER_A, USER_B, ANON_A, ANON_B, SESS_A, SESS_B = SUBJECT_IDS


@pytest.fixture(autouse=True)
def _declared(settings):
    settings.STAPEL_ANALYTICS = {"EVENTS": dict(DECLARED)}
    cache.clear()
    yield
    cache.clear()


def ev(name, *, at=None, kind="track", source="web", **payload):
    return NormalizedEvent(name=name, kind=kind, ts=at or timezone.now(),
                           source=source, **payload)


def seed():
    """Two subjects on two clients, a duplicate, a page, an unregistered."""
    now = timezone.now()
    earlier = now - timedelta(minutes=30)
    store.append([
        ev("app.opened", at=earlier, user_hash=USER_A, anon_id=ANON_A,
           session_id=SESS_A, event_id="e1",
           context={"platform": "ios", "app_version": "1.2.0"}, source="app"),
        ev("app.step_two", at=earlier + timedelta(minutes=1), user_hash=USER_A,
           anon_id=ANON_A, session_id=SESS_A, event_id="e2",
           context={"platform": "ios", "app_version": "1.2.0"}, source="app"),
        # The same event id again from the same source: a retried batch.
        ev("app.step_two", at=earlier + timedelta(minutes=1), user_hash=USER_A,
           anon_id=ANON_A, session_id=SESS_A, event_id="e2",
           context={"platform": "ios", "app_version": "1.2.0"}, source="app"),
        ev("app.done", at=earlier + timedelta(minutes=2), user_hash=USER_A,
           anon_id=ANON_A, session_id=SESS_A, event_id="e3", source="app"),
        ev("app.opened", at=earlier + timedelta(minutes=3), anon_id=ANON_B,
           session_id=SESS_B, event_id="e4"),
        ev("/items/:id", kind="page", at=earlier + timedelta(minutes=4),
           anon_id=ANON_B, session_id=SESS_B, event_id="e5"),
        ev("typo.event", at=earlier + timedelta(minutes=5), anon_id=ANON_B,
           session_id=SESS_B, event_id="e6", unregistered=True),
        ev("app.opened", at=now - timedelta(days=3), user_hash=USER_B,
           anon_id=ANON_B, event_id="old1"),
    ])


def make_user(username, *, staff=False, superuser=False, perm=False):
    user = get_user_model().objects.create(
        username=username, email=f"{username}@example.com",
        is_staff=staff, is_superuser=superuser,
    )
    if perm:
        user.user_permissions.add(Permission.objects.get(
            codename="view_analyticsdashboard", content_type__app_label="analytics"))
    return user


def client_for(user):
    client = Client()
    if user is not None:
        client.force_login(user)
    return client


@pytest.mark.django_db
class TestAccess:
    def test_the_permission_exists_on_the_proxy(self):
        perm = Permission.objects.get(codename="view_analyticsdashboard")
        assert perm.content_type.app_label == "analytics"
        assert not Permission.objects.filter(codename="add_analyticsdashboard").exists()

    def test_anonymous_goes_to_the_login(self):
        response = client_for(None).get(URL)
        assert response.status_code == 302 and "login" in response["Location"]

    def test_non_staff_never_gets_in_even_with_the_permission(self):
        response = client_for(make_user("member", perm=True)).get(URL)
        assert response.status_code == 302 and "login" in response["Location"]

    def test_staff_without_the_permission_is_refused(self):
        assert client_for(make_user("ops", staff=True)).get(URL).status_code == 403

    def test_staff_with_the_permission_gets_the_page(self):
        response = client_for(make_user("analyst", staff=True, perm=True)).get(URL)
        assert response.status_code == 200
        assert b"Ingestion health" in response.content

    def test_superuser_gets_the_page(self):
        response = client_for(make_user("root", staff=True, superuser=True)).get(URL)
        assert response.status_code == 200

    def test_the_admin_index_lists_it_only_for_holders(self):
        holder = client_for(make_user("analyst", staff=True, perm=True)).get("/admin/")
        other = client_for(make_user("ops", staff=True)).get("/admin/")
        assert URL.encode() in holder.content
        assert URL.encode() not in other.content

    def test_no_add_change_or_delete_urls(self):
        client = client_for(make_user("root", staff=True, superuser=True))
        assert client.get(URL + "add/").status_code in (302, 404)

    def test_the_page_has_no_script_and_no_external_asset(self):
        seed()
        html = client_for(make_user("root", staff=True, superuser=True)).get(URL).content.decode()
        body = html.split('id="content-main"', 1)[1].split("<!-- END Content -->", 1)[0]
        assert "<script" not in body
        assert "http://" not in body and "https://" not in body
        assert " style=" not in body
        assert "stapel_analytics/dashboard.css" in html


@pytest.mark.django_db
class TestTiles:
    def test_numbers_on_a_seeded_stream(self):
        seed()
        data = dashboard.compute("7d")
        assert data.duplicates == 1
        assert data.totals == {"events": 7, "users": 2, "devices": 2, "sessions": 2}
        assert data.truncated is False
        assert {row["name"]: row["count"] for row in data.unregistered} == {"typo.event": 1}
        assert {row["name"] for row in data.top_pages} == {"/items/:id"}
        top = {row["name"]: row for row in data.top_events}
        assert top["app.opened"]["count"] == 3 and top["app.opened"]["subjects"] == 3
        assert top["app.step_two"]["count"] == 1
        sources = {row["source"]: row for row in data.sources}
        assert sources["app"]["events"] == 3 and sources["app"]["last_hour"] == 3
        assert sources["web"]["last_hour"] == 3
        platforms = {(r["source"], r["platform"], r["app_version"]): r["count"]
                     for r in data.platforms}
        assert platforms[("app", "ios", "1.2.0")] == 2
        assert sum(row.events for row in data.days) == 7
        assert len(data.days) == 7

    def test_today_excludes_older_days(self):
        seed()
        data = dashboard.compute("today")
        assert len(data.days) == 1
        assert data.totals["events"] <= 6

    def test_the_window_is_cut_at_local_midnight(self, settings):
        settings.TIME_ZONE = "Asia/Tokyo"
        start, end, days = dashboard.window_bounds("7d")
        assert len(days) == 7
        assert timezone.localtime(start).hour == 0
        assert str(timezone.localtime(start).tzinfo) == "Asia/Tokyo"

    def test_the_cap_truncates_the_oldest_part_and_says_so(self, settings):
        settings.STAPEL_ANALYTICS = {"EVENTS": dict(DECLARED), "DASHBOARD_MAX_EVENTS": 3,
                                     "DASHBOARD_PAGE_SIZE": 2}
        seed()
        data = dashboard.compute("7d")
        assert data.truncated is True and data.scanned == 3 and data.cap == 3
        # Newest first: the three-day-old row is the one left out.
        assert all(row["name"] != "app.opened" or row["count"] < 3
                   for row in data.top_events)
        html = client_for(make_user("root", staff=True, superuser=True)).get(URL).content
        assert b"Window truncated." in html

    def test_results_are_cached_and_refresh_recomputes(self):
        seed()
        first, hit = dashboard.cached("7d")
        assert hit is False
        store.append([ev("app.opened", event_id="late")])
        again, hit = dashboard.cached("7d")
        assert hit is True and again.totals["events"] == first.totals["events"]
        fresh, hit = dashboard.cached("7d", refresh=True)
        assert hit is False and fresh.totals["events"] == first.totals["events"] + 1

    def test_the_cache_key_separates_windows_and_funnels(self):
        keys = {dashboard.cache_key("7d", None, None),
                dashboard.cache_key("30d", None, None),
                dashboard.cache_key("7d", ["app.opened", "app.done"], None)}
        assert len(keys) == 3


@pytest.mark.django_db
class TestFunnel:
    def test_steps_are_counted_per_subject_in_order(self):
        seed()
        data = dashboard.compute("7d", ["app.opened", "app.step_two", "app.done"])
        counts = [step["count"] for step in data.funnel["steps"]]
        assert counts == [3, 1, 1]
        assert data.funnel["conversion"] == pytest.approx(1 / 3, abs=1e-5)

    def test_the_page_renders_a_picked_funnel(self):
        seed()
        client = client_for(make_user("root", staff=True, superuser=True))
        html = client.get(URL, {"step1": "app.opened", "step2": "app.done"}).content
        assert b"Save funnel" in html and b"app.done" in html

    def test_an_undeclared_step_is_refused(self):
        client = client_for(make_user("root", staff=True, superuser=True))
        html = client.get(URL, {"step1": "app.opened", "step2": "typo.event"}).content
        assert b"Not a declared event" in html

    def test_one_step_is_not_a_funnel(self):
        client = client_for(make_user("root", staff=True, superuser=True))
        html = client.get(URL, {"step1": "app.opened"}).content
        assert b"Pick at least two steps." in html

    def test_saving_creates_a_funnel_row_with_event_names_only(self):
        from stapel_analytics.models import Funnel

        client = client_for(make_user("root", staff=True, superuser=True))
        response = client.post(URL, {"name": "Open to done", "step1": "app.opened",
                                     "step2": "app.done", "window": "30d"})
        assert response.status_code == 302 and "funnel=open-to-done" in response["Location"]
        row = Funnel.objects.get(slug="open-to-done")
        assert row.steps == ["app.opened", "app.done"]
        page = client.get(response["Location"]).content
        assert b"open-to-done" in page

    def test_saving_needs_the_add_funnel_permission(self):
        from stapel_analytics.models import Funnel

        client = client_for(make_user("analyst", staff=True, perm=True))
        response = client.post(URL, {"name": "x", "step1": "app.opened", "step2": "app.done"})
        assert response.status_code == 403
        assert not Funnel.objects.exists()

    def test_saving_refuses_undeclared_steps(self):
        from stapel_analytics.models import Funnel

        client = client_for(make_user("root", staff=True, superuser=True))
        client.post(URL, {"name": "bad", "step1": "app.opened", "step2": "nope"})
        assert not Funnel.objects.exists()


@pytest.mark.django_db
class TestPrivacy:
    def test_the_html_never_contains_a_subject_id(self):
        seed()
        client = client_for(make_user("root", staff=True, superuser=True))
        pages = [
            client.get(URL, {"window": window}).content.decode()
            for window in ("today", "7d", "30d")
        ]
        pages.append(client.get(URL, {"step1": "app.opened", "step2": "app.done"}).content.decode())
        for html in pages:
            for subject in SUBJECT_IDS:
                assert subject not in html

    def test_the_computed_result_holds_no_subject_id(self):
        import pickle

        seed()
        blob = pickle.dumps(dashboard.compute("30d", ["app.opened", "app.done"]))
        for subject in SUBJECT_IDS:
            assert subject.encode() not in blob
