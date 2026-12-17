"""The PII guard on labels: event names, page paths, sources and batch
context values are shown to staff verbatim, so they are judged at ingest
like a prop value — without refusing a realistic catalog."""
import json

import pytest
from django.core.cache import cache

from stapel_analytics import store
from stapel_analytics.privacy import label_looks_like_pii

INGEST = "/analytics/api/v1/events"
EMAIL = "ivan.petrov@example.com"
PHONE = "+79161234567"


@pytest.fixture(autouse=True)
def _settings(settings):
    settings.STAPEL_ANALYTICS = {"EVENTS": {"app.opened": {"description": "x"}}}
    cache.clear()
    yield
    cache.clear()


def post(api_client, events, **batch):
    return api_client.post(INGEST, {"events": events, **batch}, format="json")


def stored():
    return list(store.iter_events())


def counters():
    store.flush_refusals()
    return {(r["source"], r["reason"]): r["count"]
            for r in store.iter_events(stream="analytics.ingest")}


@pytest.mark.django_db
class TestRefused:
    @pytest.mark.parametrize("event, detail", [
        ({"name": f"search:{EMAIL}"}, "name"),
        ({"name": f"/users/{EMAIL}/profile", "kind": "page"}, "name"),
        ({"name": f"/users/{PHONE}", "kind": "page"}, "name"),
        ({"name": "/search?q=" + EMAIL, "kind": "page"}, "name"),
        ({"name": PHONE}, "name"),
        ({"name": "app.opened", "source": EMAIL}, "source"),
    ])
    def test_a_pii_shaped_label_refuses_the_event(self, api_client, event, detail):
        response = post(api_client, [event, {"name": "app.opened"}])
        assert response.status_code == 202
        body = response.json()
        assert body["accepted"] == 1
        assert [(r["reason"], r.get("detail"), r["name"]) for r in body["rejected"]] == [
            ("pii", detail, "")]
        dump = json.dumps(stored(), default=str)
        assert EMAIL not in dump and PHONE not in dump
        assert counters() == {("web", "pii"): 1}

    @pytest.mark.parametrize("key, value", [
        ("app_version", PHONE), ("platform", EMAIL), ("os_version", EMAIL),
        ("sdk", f"sdk/{EMAIL}"), ("locale", PHONE),
    ])
    def test_a_pii_shaped_context_value_refuses_the_batch_events(self, api_client, key, value):
        response = post(api_client, [{"name": "app.opened"}, {"name": "app.opened"}],
                        context={"platform": "ios", key: value})
        body = response.json()
        assert body["accepted"] == 0
        assert {(r["reason"], r["detail"]) for r in body["rejected"]} == {
            ("pii", f"context.{key}")}
        assert stored() == []
        assert counters() == {("web", "pii"): 2}

    def test_the_counter_row_never_carries_the_value(self, api_client):
        post(api_client, [{"name": f"search:{EMAIL}", "source": EMAIL}])
        dump = json.dumps(list(store.iter_events(stream="analytics.ingest")), default=str)
        store.flush_refusals()
        dump += json.dumps(list(store.iter_events(stream="analytics.ingest")), default=str)
        assert EMAIL not in dump


@pytest.mark.django_db
class TestModes:
    def _set(self, settings, mode):
        settings.STAPEL_ANALYTICS = {**settings.STAPEL_ANALYTICS, "PII_MODE": mode}

    def test_strip_redacts_a_context_value_and_still_refuses_a_name(self, api_client, settings):
        self._set(settings, "strip")
        body = post(api_client, [{"name": "app.opened"}, {"name": f"search:{EMAIL}"}],
                    context={"app_version": PHONE, "platform": "ios"}).json()
        assert body["accepted"] == 1
        assert [(r["reason"], r["detail"]) for r in body["rejected"]] == [("pii", "name")]
        (row,) = stored()
        assert row["context"] == {"platform": "ios", "app_version": "[redacted]"}

    def test_warn_keeps_everything(self, api_client, settings):
        self._set(settings, "warn")
        body = post(api_client, [{"name": f"search:{EMAIL}"}],
                    context={"app_version": PHONE}).json()
        assert body["accepted"] == 1

    def test_off_does_not_judge_labels(self, api_client, settings):
        self._set(settings, "off")
        assert post(api_client, [{"name": f"search:{EMAIL}"}]).json()["accepted"] == 1


#: A realistic catalog: none of it may be refused.
NAMES = [
    "app.opened", "appeals.list.item.opened", "appeals.item.reply.sent",
    "checkout.step_2.completed", "app.v2.onboarding.done", "screen_view",
    "payment.completed", "listing.published", "search.performed", "identify",
    "auth.otp.requested", "feature_flag.evaluated", "push.received",
]
PAGES = [
    "/", "/appeals/:id", "/appeals/:id/messages/:messageId", "/users/:userId/profile",
    "/orders/1234567", "/orders/550e8400-e29b-41d4-a716-446655440000", "/catalog/2024/12",
    "/search?q=winter+tyres", "/help/faq#contacts", "/c/:category/p/:page",
    "/products/sku-12345678", "/en/pricing",
]
VERSIONS = [
    "2.4.1", "17.2", "17.2.1", "10.0.19045.1234", "1.2.3 (4567)", "2024.12.1",
    "v3.0.0-beta.2", "14.0.0+build.20261217", "6.1.0_rc1", "1.0", "123",
]
PLATFORMS = ["ios", "android", "web", "macos", "windows", "linux", "ipados", "server"]
SDKS = ["stapel-analytics-js/1.4.0", "stapel-kmp/0.12.3", "@stapel/analytics@2.1.0"]
LOCALES = ["ru-RU", "en", "pt_BR", "zh-Hant-TW"]


@pytest.mark.django_db
class TestNoFalsePositives:
    def test_a_realistic_catalog_is_accepted(self, api_client, settings):
        settings.STAPEL_ANALYTICS = {"EVENTS": {name: {"description": "x"} for name in NAMES}}
        events = [{"name": name} for name in NAMES] + [
            {"name": page, "kind": "page"} for page in PAGES]
        for version in VERSIONS:
            for platform, sdk, locale in zip(PLATFORMS, SDKS * 3, LOCALES * 2):
                body = post(api_client, events, context={
                    "platform": platform, "app_version": version, "os_version": version,
                    "sdk": sdk, "locale": locale,
                }).json()
                assert body["rejected"] == [], (version, platform, body["rejected"][:2])
                assert body["accepted"] == len(events)

    @pytest.mark.parametrize("value", NAMES + PAGES + PLATFORMS + SDKS + LOCALES)
    def test_labels(self, value):
        field = "page" if value.startswith("/") else "name"
        assert label_looks_like_pii(value, field=field) is False

    @pytest.mark.parametrize("value", VERSIONS)
    def test_versions(self, value):
        assert label_looks_like_pii(value, field="app_version") is False
        assert label_looks_like_pii(value, field="os_version") is False

    def test_a_version_field_still_catches_an_email_and_an_undotted_phone(self):
        assert label_looks_like_pii(EMAIL, field="app_version") is True
        assert label_looks_like_pii(PHONE, field="app_version") is True
        assert label_looks_like_pii("8 (916) 123-45-67", field="os_version") is True
