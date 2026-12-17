"""Django system checks for stapel-analytics configuration.

Policy (docs/library-standard.md §3.7): E-level for configuration the
service cannot run with; W-level for entries that degrade lazily.

Every check here describes a configuration that LOOKS like a working one. An
event store whose table was never installed, a registry nobody filled, a PII
guard somebody switched off in a dev branch, a funnel whose steps no event
can ever match, an unbounded retention on personal data, an erasure owner
the host never declared, a fan-out adapter enabled with nowhere to send —
all of them boot cleanly, serve 202s, and are wrong. That is precisely the
class of defect a check exists for.

No check reads the database at import; the one that queries does it lazily,
inside the check function, and swallows database errors — a check that
explodes on a fresh install replaces a useful warning with a broken boot.
"""
from django.core import checks


@checks.register(checks.Tags.compatibility)
def check_event_store_installed(app_configs, **kwargs):
    """E001 — the default event store's app is not installed.

    The analytics stream routes to ``PostgresEventStore``, whose rows live
    in ``stapel_core.django.eventstore``'s table. Without that app in
    ``INSTALLED_APPS`` there is no table, so every batch raises — while the
    endpoint, the registry and the funnels all look perfectly healthy.
    """
    from django.apps import apps

    from .store import stream_name, uses_default_backend

    if not uses_default_backend():
        return []
    if apps.is_installed("stapel_core.django.eventstore"):
        return []
    return [checks.Error(
        f"the analytics stream {stream_name()!r} uses the default event store, "
        "but 'stapel_core.django.eventstore' is not in INSTALLED_APPS — every "
        "ingest batch will fail on a missing table.",
        hint="INSTALLED_APPS = [..., 'stapel_core.django.eventstore', "
             "'stapel_analytics'], then run migrate. Or route the stream to "
             "another backend with STAPEL_EVENTSTORE['ROUTES'].",
        id="analytics.E001",
    )]


@checks.register(checks.Tags.compatibility)
def check_events_file(app_configs, **kwargs):
    """E002 — a catalog file (``EVENTS_FILE`` / ``EVENTS_FILES``) cannot be
    read or parsed. One finding per broken file.

    The registry the deployment believes it has and does not is the whole
    failure mode the declare-don't-scatter rule exists to prevent, and it is
    invisible: every event simply lands marked ``unregistered``.
    """
    from django.core.exceptions import ImproperlyConfigured

    from .registry import _read_events_file, catalog_files

    try:
        files = catalog_files()
    except ImproperlyConfigured as exc:
        files, errors = [], [str(exc)]
    else:
        errors = []
    for setting, path in files:
        try:
            _read_events_file(path, setting)
        except ImproperlyConfigured as exc:
            errors.append(str(exc))
    return [checks.Error(
        message,
        hint="Point STAPEL_ANALYTICS['EVENTS_FILE'] (one path) or "
             "['EVENTS_FILES'] (a list) at the events.json your clients' "
             "`gen:events` produce, or declare events in "
             "STAPEL_ANALYTICS['EVENTS'].",
        id="analytics.E002",
    ) for message in errors]


@checks.register(checks.Tags.compatibility)
def check_registry_declared(app_configs, **kwargs):
    """W001 — nothing but the built-ins is declared.

    A deployment in this state accepts every event and marks every one of
    them unregistered, so the registry-as-contract (analytics-standard §1.1)
    is switched off in practice while looking switched on.
    """
    from .registry import declared_events, registry_mode

    if registry_mode() == "off" or declared_events():
        return []
    return [checks.Warning(
        "the analytics event registry declares nothing beyond the built-ins — "
        "every track() will be stored as 'unregistered'.",
        hint="Point STAPEL_ANALYTICS['EVENTS_FILE'] / ['EVENTS_FILES'] at the "
             "project's analytics/events.json catalogs, or fill "
             "STAPEL_ANALYTICS['EVENTS']. Until then the admin dashboard's "
             "funnel builder has no steps to offer.",
        id="analytics.W001",
    )]


@checks.register(checks.Tags.security)
def check_pii_guard(app_configs, **kwargs):
    """W002 — the PII guard is off.

    ``PII_MODE = "off"`` stores prop values verbatim, including the ones
    that look like an email or a phone number. It is a legitimate setting
    for a deployment whose props are machine-generated and a serious one
    everywhere else, so it says so on every boot rather than sitting silent
    in a settings file somebody copied.
    """
    from .privacy import pii_mode

    mode = pii_mode()
    if mode != "off":
        return []
    return [checks.Warning(
        "STAPEL_ANALYTICS['PII_MODE'] is 'off': event properties are stored "
        "verbatim, including values that look like emails or phone numbers "
        "(analytics-standard §1.4 bans PII in props).",
        hint="Use 'reject' (the default) or 'strip' outside development.",
        id="analytics.W002",
    )]


@checks.register(checks.Tags.compatibility)
def check_registry_mode(app_configs, **kwargs):
    """W003 — event-name validation is disabled entirely."""
    from .registry import registry_mode

    if registry_mode() != "off":
        return []
    return [checks.Warning(
        "STAPEL_ANALYTICS['REGISTRY_MODE'] is 'off': no event name is checked "
        "against the registry, so a typo becomes a new event nobody notices.",
        hint="Leave it at 'warn' (stores and marks) or use 'reject'.",
        id="analytics.W003",
    )]


@checks.register(checks.Tags.compatibility)
def check_funnel_steps(app_configs, **kwargs):
    """W004 — funnels whose steps no declared event can ever match.

    Both sources are checked: the funnels the project spec declares, and the
    authored rows. A step outside the registry makes a funnel that reports
    100% to step 1 and 0% after it, forever, and looks like a product
    problem rather than a typo.
    """
    from .funnels import declared_funnels
    from .registry import is_registered, registry_mode

    if registry_mode() == "off":
        return []
    problems = {}
    for slug, spec in declared_funnels().items():
        unknown = [step for step in spec.steps if not is_registered(step)]
        if unknown:
            problems[slug] = unknown
    for slug, steps in _authored_funnel_steps():
        unknown = [step for step in steps if not is_registered(step)]
        if unknown:
            problems[slug] = unknown
    if not problems:
        return []
    named = ", ".join(f"{slug}: {steps}" for slug, steps in sorted(problems.items()))
    return [checks.Warning(
        f"funnels name steps that are not in the event registry — {named}. "
        "They can never convert past the missing step.",
        hint="Declare the events (EVENTS_FILE / EVENTS) or fix the step names.",
        id="analytics.W004",
    )]


@checks.register(checks.Tags.security)
def check_retention(app_configs, **kwargs):
    """W005 — analytics rows are kept forever.

    They are personal data (``erasure.py``), so "forever" is a decision
    somebody has to make on purpose rather than a default that happens.
    Satisfied by either horizon: this module's ``RETENTION_DAYS`` (applied
    by ``purge_analytics``) or the event store's own per-stream retention.
    """
    from stapel_core.eventstore.conf import eventstore_settings

    from .conf import analytics_settings
    from .store import stream_name

    if analytics_settings.RETENTION_DAYS:
        return []
    if (eventstore_settings.RETENTION or {}).get(stream_name()):
        return []
    return [checks.Warning(
        "no retention horizon for analytics events: STAPEL_ANALYTICS"
        "['RETENTION_DAYS'] is unset and the stream is absent from "
        "STAPEL_EVENTSTORE['RETENTION'] — behavioural rows keyed to people "
        "will be kept forever.",
        hint="Set STAPEL_ANALYTICS['RETENTION_DAYS'] and schedule "
             "stapel_analytics.tasks.purge_analytics_events, or give the "
             "stream a retention in STAPEL_EVENTSTORE.",
        id="analytics.W005",
    )]


@checks.register(checks.Tags.compatibility)
def check_adapters(app_configs, **kwargs):
    """W006 — an enabled fan-out adapter that cannot deliver.

    An adapter with no handler, an unimportable dotted path, or the built-in
    webhook adapter enabled with no URL: each one fails on the first batch,
    in a background consumer, where the only evidence is a log line.
    """
    from django.utils.module_loading import import_string

    from .adapters import active_adapters

    problems = []
    for name, spec in sorted(active_adapters().items()):
        handler = spec.get("handler")
        if not handler:
            problems.append(f"{name}: no handler")
            continue
        if isinstance(handler, str):
            try:
                import_string(handler)
            except ImportError:
                problems.append(f"{name}: handler {handler!r} cannot be imported")
                continue
        if name == "webhook" and not (spec.get("config") or {}).get("url"):
            problems.append(f"{name}: enabled with no config['url']")
    if not problems:
        return []
    return [checks.Warning(
        "analytics fan-out adapters are enabled but cannot deliver — "
        + "; ".join(problems) + ".",
        hint="Fix the adapter spec in STAPEL_ANALYTICS['ADAPTERS'], or remove "
             "it with {'<name>': None}.",
        id="analytics.W006",
    )]


@checks.register(checks.Tags.compatibility)
def check_bridge_targets(app_configs, **kwargs):
    """W007 — the comm bridge produces events the registry does not declare.

    A bridged server milestone that is not in the registry lands marked
    ``unregistered`` and cannot be a funnel step, which defeats the only
    reason the bridge exists (analytics-standard §1: server steps of the
    same funnels).
    """
    from .actions import bridged_actions
    from .registry import is_registered, registry_mode

    if registry_mode() == "off":
        return []
    unknown = sorted(
        {
            entry[0]
            for entry in bridged_actions().values()
            if not is_registered(entry[0])
        }
    )
    if not unknown:
        return []
    return [checks.Warning(
        f"STAPEL_ANALYTICS['COMM_BRIDGE'] maps host actions to events that are "
        f"not in the registry: {unknown}. They cannot be funnel steps.",
        hint="Declare them alongside the frontend events (EVENTS_FILE / EVENTS).",
        id="analytics.W007",
    )]


@checks.register(checks.Tags.compatibility)
def check_user_hash_salt(app_configs, **kwargs):
    """W008 — a salted user hash cannot join the frontend's unsalted one.

    ``@stapel/analytics`` hashes ``sha256(userId)`` in the browser. With a
    salt configured here, a bridged server step and the clicks that led to
    it get different subject keys, and every mixed funnel silently reports a
    conversion of zero past its first server step.
    """
    from .conf import analytics_settings

    if not analytics_settings.USER_HASH_SALT:
        return []
    return [checks.Warning(
        "STAPEL_ANALYTICS['USER_HASH_SALT'] is set: server-side events hash "
        "user ids differently from @stapel/analytics (which hashes unsalted), "
        "so client and server steps of one person will not join in a funnel.",
        hint="Leave it empty for cross-tier funnels, or hash user ids the same "
             "way in the frontend before calling identify().",
        id="analytics.W008",
    )]


@checks.register(checks.Tags.security)
def check_gdpr_owner_declared(app_configs, **kwargs):
    """W009 — the host never declared this module as a data owner.

    stapel-gdpr only creates an ``ErasurePart`` for owners named in
    ``DATA_OWNERS``, so an undeclared analytics module answers no erasure
    request — and the deployment is left holding a behavioural store nobody
    can be forgotten from.
    """
    from django.conf import settings

    from .erasure import OWNER

    gdpr = getattr(settings, "STAPEL_GDPR", None)
    if not gdpr:
        # No stapel-gdpr in this deployment: the provider is still
        # registered and `user.deleted` still erases. Nothing to warn about.
        return []
    owners = gdpr.get("DATA_OWNERS") or []
    names = {
        entry.get("name") if isinstance(entry, dict) else entry for entry in owners
    }
    if OWNER in names:
        return []
    return [checks.Warning(
        f"STAPEL_GDPR['DATA_OWNERS'] does not list {OWNER!r}: erasure requests "
        "will never reach this module, and its behavioural rows will survive "
        "an account's deletion.",
        hint=f"Add {OWNER!r} to STAPEL_GDPR['DATA_OWNERS'] — it claims the "
             "subject types 'account' and 'anon'.",
        id="analytics.W009",
    )]


def _ingest_mounted() -> bool:
    """Whether the root URLconf routes any path to the collector.

    Walks the resolved URL patterns for a view built from ``IngestView``
    (the v1 route and the legacy alias are both that view), so a host that
    mounts the package under its own prefix or namespace is still seen. A
    URLconf that cannot be loaded counts as mounted: a check that cannot
    tell keeps warning rather than going quiet.
    """
    from django.urls import URLResolver, get_resolver

    from .views import IngestView

    def walk(patterns) -> bool:
        for pattern in patterns:
            if isinstance(pattern, URLResolver):
                if walk(pattern.url_patterns):
                    return True
                continue
            view_class = getattr(pattern.callback, "view_class", None)
            if isinstance(view_class, type) and issubclass(view_class, IngestView):
                return True
        return False

    try:
        return walk(get_resolver().url_patterns)
    except Exception:  # noqa: BLE001 — an unloadable URLconf is reported elsewhere
        return True


@checks.register(checks.Tags.security)
def check_write_keys(app_configs, **kwargs):
    """W010 — write keys are required and none are configured.

    Every ingest request answers 401 and the frontend's offline buffer fills
    until it drops. The endpoint is up, the frontend is correct, and nothing
    is ever recorded. Quiet when no URL routes to the collector: a service
    that mounts only the feed or records server-side ``track()`` calls has
    no ingest request to refuse.
    """
    from .conf import analytics_settings

    if not analytics_settings.REQUIRE_WRITE_KEY:
        return []
    if analytics_settings.WRITE_KEYS:
        return []
    if not _ingest_mounted():
        return []
    return [checks.Warning(
        "STAPEL_ANALYTICS['REQUIRE_WRITE_KEY'] is on but WRITE_KEYS is empty — "
        "every ingest request will be refused with 401.",
        hint="Fill STAPEL_ANALYTICS['WRITE_KEYS'] = {'<key>': '<source>'} and "
             "give the key to the frontend's stapelCollectorProvider.",
        id="analytics.W010",
    )]


def _authored_funnel_steps():
    """``[(slug, steps)]`` for authored funnels; empty on any database error.

    Swallows every database error on purpose: system checks run before
    migrations on a fresh install.
    """
    from django.db import Error as DatabaseError

    from .models import Funnel

    try:
        return list(
            Funnel.objects.filter(is_active=True).values_list("slug", "steps")[:200]
        )
    except (DatabaseError, Exception):  # noqa: B014 — includes ImproperlyConfigured
        return []


@checks.register(checks.Tags.compatibility)
def check_conversion_upload_credentials(app_configs, **kwargs):
    """W011 — conversions are queuing up and nothing can upload them.

    The configuration that looks healthiest of all: the comm function
    answers, the rows are written, the command runs and reports, and not
    one conversion has ever reached Google — because a credential is
    missing and every row comes back ``not_configured``. The warning fires
    only when there is actually a backlog, so a deployment that does not
    use the uploader never sees it.
    """
    from .conversions import is_configured

    if is_configured():
        return []
    pending = _pending_conversion_uploads()
    if not pending:
        return []
    return [checks.Warning(
        f"{pending} offline click conversion(s) are queued for Google Ads and "
        "the credentials are incomplete — every upload comes back "
        "'not_configured' and the rows will expire against the 90-day window.",
        hint="Set STAPEL_ANALYTICS['GOOGLE_ADS_DEVELOPER_TOKEN'], "
             "['GOOGLE_ADS_CLIENT_ID'], ['GOOGLE_ADS_CLIENT_SECRET'], "
             "['GOOGLE_ADS_REFRESH_TOKEN'] and ['GOOGLE_ADS_CUSTOMER_ID'] "
             "(the environment is their home), then run "
             "`manage.py analytics_upload_conversions`.",
        id="analytics.W011",
    )]


@checks.register(checks.Tags.compatibility)
def check_conversion_feed_name(app_configs, **kwargs):
    """W012 — the feed is on and still carries the placeholder name.

    The import matches a conversion action by its DISPLAY name, character
    for character. A file whose ``Conversion Name`` column says something
    the ads account never heard of is not an error anywhere: the fetch
    succeeds, the file parses, every row is dropped, and the only symptom
    is a conversion count that stays at zero. That is the exact shape of
    failure this module warns about elsewhere, so it warns about it here.

    Fires only when a token is configured — a deployment that never turned
    the feed on has nothing to name — and no ``CONVERSION_FEED_CONVERSION_
    NAMES`` map is set: with a map, this name labels only action-less rows.
    """
    from .feed import (
        PLACEHOLDER_CONVERSION_NAME,
        conversion_name,
        conversion_names,
        is_enabled,
    )

    if not is_enabled() or conversion_names():
        return []
    name = conversion_name()
    if name and name != PLACEHOLDER_CONVERSION_NAME:
        return []
    return [checks.Warning(
        "The conversion feed is enabled and "
        + (
            "STAPEL_ANALYTICS['CONVERSION_FEED_CONVERSION_NAME'] is empty"
            if not name
            else "its conversion name is still the shipped placeholder "
                 f"{PLACEHOLDER_CONVERSION_NAME!r}"
        )
        + " — the ad platform matches the conversion action by its display "
          "name, so every row of the served file will be dropped on import "
          "and the conversion count will simply stay at zero.",
        hint="Set STAPEL_ANALYTICS['CONVERSION_FEED_CONVERSION_NAME'] to the "
             "conversion action's name exactly as it is spelled in the ads "
             "account (capitalisation included).",
        id="analytics.W012",
    )]


@checks.register(checks.Tags.compatibility)
def check_conversion_feed_names_distinct(app_configs, **kwargs):
    """E003 — two conversion actions share one display name.

    The fetch serves nothing in that state (``feed.feed_rows``); this says
    so at boot instead of at the first empty import.
    """
    from .feed import conversion_names, duplicate_display_names, is_enabled

    if not is_enabled():
        return []
    duplicates = duplicate_display_names(conversion_names())
    if not duplicates:
        return []
    return [checks.Error(
        "STAPEL_ANALYTICS['CONVERSION_FEED_CONVERSION_NAMES'] maps several "
        f"conversion actions to the display name(s) {duplicates!r} — the "
        "conversion feed serves nothing until every action has its own name.",
        hint="Give each conversion action its own display name, spelled as "
             "in the ads account.",
        id="analytics.E003",
    )]


@checks.register(checks.Tags.database)
def check_conversion_feed_actions_mapped(app_configs, databases=None, **kwargs):
    """W014 — the outbox holds rows whose conversion action has no name.

    Those rows are not served (``feed.feed_rows``) until the action is added
    to ``CONVERSION_FEED_CONVERSION_NAMES``; they wait, they are not lost.
    A database check: it runs where Django runs those (``migrate``,
    ``check --database``).
    """
    from django.db import DatabaseError

    from .feed import is_enabled, select_rows

    if not databases or not is_enabled():
        return []
    try:
        selection = select_rows()
    except DatabaseError:
        return []
    if not selection.unmapped:
        return []
    return [checks.Warning(
        f"{selection.unmapped} conversion feed row(s) are held back: their "
        "conversion action is not in "
        "STAPEL_ANALYTICS['CONVERSION_FEED_CONVERSION_NAMES'] "
        f"({', '.join(selection.unmapped_actions)}).",
        hint="Map each conversion action resource name to its display name "
             "in the ads account.",
        id="analytics.W014",
    )]


#: Dotted path of the capture middleware, as a host writes it in MIDDLEWARE.
ATTRIBUTION_MIDDLEWARE = (
    "stapel_analytics.middleware.AttributionCookieMiddleware"
)


@checks.register(checks.Tags.compatibility)
def check_attribution_middleware(app_configs, **kwargs):
    """W013 — the attribution cookie is named and nothing reads it.

    Naming the cookie is the whole configuration of the capture, so a host
    that named one has decided to capture. Without the middleware mounted
    that decision costs nothing and does nothing, and the symptom — an
    attribution table that stays empty — looks exactly like "the marketing
    site is not setting the cookie", which is a different problem someone
    will go and debug on a different machine.
    """
    from django.conf import settings

    from .attribution import cookie_name

    name = cookie_name()
    if not name:
        return []
    mounted = [
        entry for entry in (getattr(settings, "MIDDLEWARE", None) or [])
        if str(entry).endswith("AttributionCookieMiddleware")
    ]
    if mounted:
        return []
    return [checks.Warning(
        f"STAPEL_ANALYTICS['ATTRIBUTION_COOKIE']['NAME'] names the cookie "
        f"{name!r}, but {ATTRIBUTION_MIDDLEWARE} is not in MIDDLEWARE — "
        "nothing reads it, and the attribution table will stay empty for a "
        "reason that looks like the marketing site's fault.",
        hint=f"Add {ATTRIBUTION_MIDDLEWARE!r} to MIDDLEWARE, after the "
             "authentication middleware (the end of the list is the usual "
             "answer) — or clear the NAME if capture was not intended.",
        id="analytics.W013",
    )]


def _pending_conversion_uploads() -> int:
    """Queued uploads, or 0 on a database this check cannot read.

    Same discipline as ``_authored_funnel_steps``: a check that explodes on
    a fresh install replaces a useful warning with a broken boot.
    """
    from django.db import DatabaseError

    from .models import ConversionUpload

    try:
        return ConversionUpload.objects.filter(
            status=ConversionUpload.STATUS_PENDING
        ).count()
    except (DatabaseError, Exception):  # noqa: B014 — includes ImproperlyConfigured
        return 0




def _set_by_host(key: str) -> bool:
    """Did the host set *key*, rather than inherit its default?"""
    import os

    from django.conf import settings

    overrides = getattr(settings, "STAPEL_ANALYTICS", None) or {}
    return key in overrides or hasattr(settings, key) or key in os.environ


@checks.register(checks.Tags.compatibility)
def check_dashboard_catalog(app_configs, **kwargs):
    """W015 — the host turned the admin dashboard on and declared no event.

    The dashboard's funnel builder offers declared events only, and its
    health tile counts every track() as unregistered: the page renders and
    every number on it is about the missing catalog.

    Fires only when the host set ``DASHBOARD_ENABLED`` itself (the settings
    dict, a flat setting or the environment). With the default, W001
    already reports the missing catalog and its hint names the dashboard;
    a second warning for a page nobody opted into would be noise.
    """
    from .conf import analytics_settings
    from .registry import declared_events

    if (not analytics_settings.DASHBOARD_ENABLED or not _set_by_host("DASHBOARD_ENABLED")
            or declared_events()):
        return []
    return [checks.Warning(
        "the analytics admin dashboard is enabled but no events catalog is "
        "registered — its funnel builder has no steps to offer and every "
        "tracked event is shown as unregistered.",
        hint="Set STAPEL_ANALYTICS['EVENTS_FILES'] to your clients' generated "
             "events.json files (or EVENTS_FILE / EVENTS), or turn the "
             "dashboard off with DASHBOARD_ENABLED = False.",
        id="analytics.W015",
    )]


@checks.register(checks.Tags.security, deploy=True)
def check_write_key_in_production(app_configs, **kwargs):
    """W016 — ``manage.py check --deploy``: anonymous ingest is accepted.

    With ``REQUIRE_WRITE_KEY`` off, anybody who can reach the endpoint
    writes rows under ``DEFAULT_SOURCE`` and the dashboard cannot tell them
    from the deployment's own clients. A deployment that declares the
    ``prototype`` stage (stapel-core posture) is exempt.
    """
    from .conf import analytics_settings

    if analytics_settings.REQUIRE_WRITE_KEY:
        return []
    if not _ingest_mounted():
        return []
    try:
        from stapel_core.django.presets import stage
    except ImportError:  # pragma: no cover - older core without postures
        current = None
    else:
        current = stage()
    if current == "prototype":
        return []
    return [checks.Warning(
        "STAPEL_ANALYTICS['REQUIRE_WRITE_KEY'] is off in a deployment checked "
        "for production: any client can post events, attributed to "
        "DEFAULT_SOURCE.",
        hint="Give each client a write key (WRITE_KEYS = {'<key>': '<source>'}) "
             "and set REQUIRE_WRITE_KEY = True.",
        id="analytics.W016",
    )]


@checks.register(checks.Tags.compatibility)
def check_claim_retention(app_configs, **kwargs):
    """W017 — duplicates are dropped for a shorter time than events are taken.

    The store forgets a claimed event id after
    ``STAPEL_EVENTSTORE["CLAIM_RETENTION_DAYS"]``; the ingest accepts an event
    up to ``MAX_EVENT_AGE_SECONDS`` old. With the claim window shorter, a
    re-send that arrives between the two is stored a second time.
    """
    from .conf import analytics_settings
    from .store import dedupe_enabled

    if not dedupe_enabled():
        return []
    try:
        from stapel_core.eventstore.conf import eventstore_settings

        claim_days = float(eventstore_settings.CLAIM_RETENTION_DAYS)
        max_age = float(analytics_settings.MAX_EVENT_AGE_SECONDS or 0)
    except (AttributeError, TypeError, ValueError):
        return []
    if not max_age or claim_days * 86400 >= max_age:
        return []
    return [checks.Warning(
        f"STAPEL_EVENTSTORE['CLAIM_RETENTION_DAYS'] ({claim_days:g} days) is "
        f"shorter than STAPEL_ANALYTICS['MAX_EVENT_AGE_SECONDS'] "
        f"({max_age / 86400:g} days): a client re-send arriving in between is "
        "stored twice.",
        hint="Raise CLAIM_RETENTION_DAYS to at least MAX_EVENT_AGE_SECONDS, or "
             "lower MAX_EVENT_AGE_SECONDS.",
        id="analytics.W017",
    )]


@checks.register(checks.Tags.compatibility)
def check_claim_migration(app_configs, **kwargs):
    """W018 — de-duplication is on and core's claim table is not migrated.

    The ingest still works (it appends without de-duplication and logs an
    error once per process), so nothing else looks wrong: re-sent events are
    stored again until ``manage.py migrate`` runs.
    """
    from .store import dedupe_enabled

    if not dedupe_enabled():
        return []
    from django.db import DatabaseError, connections, router

    try:
        from django.db.migrations.recorder import MigrationRecorder
        from stapel_core.django.eventstore.models import EventIdClaim

        alias = router.db_for_write(EventIdClaim) or "default"
        applied = MigrationRecorder(connections[alias]).applied_migrations()
    except (ImportError, DatabaseError, Exception):  # noqa: B014 — never break boot
        return []
    if ("stapel_eventstore", "0002_eventidclaim") in applied:
        return []
    return [checks.Warning(
        "write-time de-duplication is on but stapel-core's migration "
        "stapel_eventstore.0002_eventidclaim is not applied: re-sent events "
        "are stored again (logged once per process).",
        hint="Run `manage.py migrate stapel_eventstore`, or set "
             "STAPEL_ANALYTICS['DEDUPE_EVENT_IDS'] = False.",
        id="analytics.W018",
    )]


@checks.register(checks.Tags.compatibility, deploy=True)
def check_clear_claims(app_configs, **kwargs):
    """W019 — claim rows written by 0.10.0 still hold anon/session ids in clear.

    TRANSITION(0.11.0): removed with ``store.legacy_claimed``. Quiet once
    the rows have aged out or ``analytics_purge_clear_claims`` has run. A
    deploy check (``check --deploy``): it scans the stream's claims, which
    must not run at every ``manage.py`` command.
    """
    from . import store

    if not store.dedupe_enabled():
        return []
    try:
        if not store.claim_table_ready() or not store.clear_claims().exists():
            return []
    except Exception:  # noqa: BLE001 — a check never breaks boot
        return []
    return [checks.Warning(
        "the event id claim table holds claims in the 0.10.0 format, which "
        "contain anonymous or session ids in clear and are not reached by "
        "erasure; they age out after CLAIM_RETENTION_DAYS.",
        hint="Run `manage.py analytics_purge_clear_claims` to remove them now "
             "(a re-send of such an event is then stored once more).",
        id="analytics.W019",
    )]


__all__ = [
    "check_adapters",
    "check_claim_migration",
    "check_clear_claims",
    "check_claim_retention",
    "check_attribution_middleware",
    "check_bridge_targets",
    "check_conversion_feed_actions_mapped",
    "check_conversion_feed_name",
    "check_conversion_feed_names_distinct",
    "check_conversion_upload_credentials",
    "check_dashboard_catalog",
    "check_event_store_installed",
    "check_events_file",
    "check_funnel_steps",
    "check_gdpr_owner_declared",
    "check_pii_guard",
    "check_registry_declared",
    "check_registry_mode",
    "check_retention",
    "check_user_hash_salt",
    "check_write_key_in_production",
    "check_write_keys",
]
