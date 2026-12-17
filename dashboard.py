"""The admin dashboard's numbers: one bounded pass over the stream.

Storage, honestly: analytics rows are ``stapel_core.eventstore`` rows (one
table, stream ``analytics``, an index on ``(stream, ts, id)``, everything
else inside a JSON payload). The index serves a time-range walk and nothing
else, so the dashboard is ONE walk over the window, newest first, capped at
``DASHBOARD_MAX_EVENTS`` rows; every tile is computed from that walk in
Python. When the cap is hit, the oldest part of the window is what is not
counted, and the result says so (``truncated`` plus the time the walk
reached). The result is cached per (window, funnel steps).

What is never in the result: a ``user_hash``, an ``anon_id``, a session id,
or any per-subject row. Subject ids live in local sets for the duration of
the pass and leave it only as counts.

Extension point — the daily pre-aggregate. When a window regularly exceeds
the cap, or an uncached render takes seconds, closed days should come from a
pre-aggregate instead of the raw walk: a nightly job writing per (day,
source, name) counts and per-day distinct-subject counts, with the live walk
covering only today. :func:`compute` is the one function to change: replace
the walk for closed days with a read of that aggregate (see MODULE.md,
"Admin dashboard", "When to add a daily pre-aggregate").
"""
from __future__ import annotations

import bisect
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta

#: Window keys the page offers, and the calendar days each covers (today
#: included). "today" starts at local midnight in the project time zone.
WINDOWS = {"today": 1, "7d": 7, "30d": 30}
DEFAULT_WINDOW = "7d"
MIN_FUNNEL_STEPS = 2
MAX_DASHBOARD_FUNNEL_STEPS = 5


@dataclass
class DayRow:
    day: object  # datetime.date
    events: int = 0
    users: int = 0
    devices: int = 0
    sessions: int = 0


@dataclass
class DashboardData:
    """Aggregates only. Every field is a count, a name or a time."""

    window: str
    start: datetime
    end: datetime
    generated_at: datetime
    scanned: int = 0
    counted: int = 0
    cap: int = 0
    truncated: bool = False
    #: The oldest event time the capped walk reached (None if not truncated).
    reached: datetime | None = None
    days: list = field(default_factory=list)
    totals: dict = field(default_factory=dict)
    sources: list = field(default_factory=list)
    unregistered: list = field(default_factory=list)
    refusals: list = field(default_factory=list)
    refusals_truncated: bool = False
    duplicates: int = 0
    top_events: list = field(default_factory=list)
    top_pages: list = field(default_factory=list)
    platforms: list = field(default_factory=list)
    funnel: dict | None = None
    elapsed_ms: int = 0


def window_bounds(window: str, now: datetime | None = None):
    """``(start, end, day_starts)`` for *window* in the current time zone.

    ``day_starts`` are the aware local midnights of each day in the window,
    oldest first; a row's day is found by bisecting its timestamp into them.
    """
    from django.utils import timezone

    days = WINDOWS.get(window, WINDOWS[DEFAULT_WINDOW])
    now = now or timezone.now()
    local_now = timezone.localtime(now)
    today = local_now.date()
    tz = timezone.get_current_timezone()
    day_starts = []
    for offset in range(days - 1, -1, -1):
        date = today - timedelta(days=offset)
        day_starts.append(
            timezone.make_aware(datetime(date.year, date.month, date.day), tz)
        )
    return day_starts[0], now, day_starts


def _settings():
    from .conf import analytics_settings

    return analytics_settings


def _subject_resolver():
    return _settings().SUBJECT_RESOLVER


def compute(window: str = DEFAULT_WINDOW, funnel_steps=None, *, now=None,
            funnel_window_seconds: int | None = None) -> DashboardData:
    """Walk the window once and build every tile."""
    import time

    from django.utils import timezone

    from .funnels import _count_steps, _rate
    from .store import iter_events

    started = time.monotonic()
    settings = _settings()
    if window not in WINDOWS:
        window = DEFAULT_WINDOW
    start, end, day_starts = window_bounds(window, now)
    cap = max(int(settings.DASHBOARD_MAX_EVENTS or 200000), 1)
    page_size = max(int(settings.DASHBOARD_PAGE_SIZE or 5000), 1)
    hour_ago = end - timedelta(hours=1)
    subject_of = _subject_resolver()

    steps = list(funnel_steps or [])
    wanted = {name: index for index, name in enumerate(steps)}
    per_subject: dict = {}

    n_days = len(day_starts)
    day_events = [0] * n_days
    day_users = [set() for _ in range(n_days)]
    day_devices = [set() for _ in range(n_days)]
    day_sessions = [set() for _ in range(n_days)]
    all_users: set = set()
    all_devices: set = set()
    all_sessions: set = set()
    seen_ids: set = set()
    duplicates = 0
    names: Counter = Counter()
    name_subjects: dict = {}
    name_sources: dict = {}
    pages: Counter = Counter()
    platforms: Counter = Counter()
    unregistered: Counter = Counter()
    source_count: Counter = Counter()
    source_hour: Counter = Counter()
    source_last: dict = {}
    scanned = 0
    counted = 0
    reached = None

    for row in iter_events(time_range=(start, end), limit=cap, reverse=True,
                           page_size=page_size):
        scanned += 1
        ts = row.get("ts")
        reached = ts
        source = str(row.get("source") or "-")
        event_id = row.get("event_id")
        if event_id:
            key = (source, event_id)
            if key in seen_ids:
                duplicates += 1
                continue
            seen_ids.add(key)
        counted += 1
        index = bisect.bisect_right(day_starts, ts) - 1
        if index < 0:
            index = 0
        day_events[index] += 1
        user = row.get("user_hash")
        device = row.get("anon_id")
        session = row.get("session_id")
        if user:
            day_users[index].add(user)
            all_users.add(user)
        if device:
            day_devices[index].add(device)
            all_devices.add(device)
        if session:
            day_sessions[index].add(session)
            all_sessions.add(session)

        source_count[source] += 1
        if source not in source_last:
            source_last[source] = ts  # newest first: the first row is the last
        if ts >= hour_ago:
            source_hour[source] += 1

        name = str(row.get("name") or "")
        kind = row.get("kind") or "track"
        if kind == "page":
            pages[(source, name)] += 1
        else:
            names[name] += 1
            subject = subject_of(row)
            if subject:
                name_subjects.setdefault(name, set()).add(subject)
            name_sources.setdefault(name, set()).add(source)
        if row.get("unregistered"):
            unregistered[name] += 1
        context = row.get("context") or {}
        platforms[(
            source,
            str(context.get("platform") or "—"),
            str(context.get("app_version") or "—"),
        )] += 1

        if wanted:
            step = wanted.get(name)
            if step is not None:
                subject = subject_of(row)
                if subject:
                    first_seen = per_subject.setdefault(subject, {})
                    if step not in first_seen or ts < first_seen[step]:
                        first_seen[step] = ts

    truncated = scanned >= cap
    top_n = max(int(settings.DASHBOARD_TOP_N or 20), 1)
    tracked_total = sum(names.values()) or 0

    data = DashboardData(
        window=window,
        start=start,
        end=end,
        generated_at=timezone.now(),
        scanned=scanned,
        counted=counted,
        cap=cap,
        truncated=truncated,
        reached=reached if truncated else None,
        duplicates=duplicates,
    )
    data.days = [
        DayRow(
            day=day_starts[i].date(),
            events=day_events[i],
            users=len(day_users[i]),
            devices=len(day_devices[i]),
            sessions=len(day_sessions[i]),
        )
        for i in range(n_days)
    ]
    data.totals = {
        "events": counted,
        "users": len(all_users),
        "devices": len(all_devices),
        "sessions": len(all_sessions),
    }
    data.sources = [
        {
            "source": source,
            "last_event": source_last.get(source),
            "last_hour": source_hour.get(source, 0),
            "events": count,
        }
        for source, count in sorted(source_count.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    data.unregistered = [
        {"name": name, "count": count}
        for name, count in unregistered.most_common(top_n)
    ]
    data.top_events = [
        {
            "name": name,
            "count": count,
            "subjects": len(name_subjects.get(name, ())),
            "share": _rate(count, tracked_total),
            "sources": ", ".join(sorted(name_sources.get(name, ()))),
        }
        for name, count in names.most_common(top_n)
    ]
    data.top_pages = [
        {"source": source, "name": name, "count": count}
        for (source, name), count in pages.most_common(top_n)
    ]
    data.platforms = [
        {"source": source, "platform": platform, "app_version": version, "count": count}
        for (source, platform, version), count in platforms.most_common(top_n)
    ]
    data.refusals, data.refusals_truncated = _refusals(start, end, cap)

    if steps:
        window_seconds = (
            int(funnel_window_seconds)
            if funnel_window_seconds is not None
            else int(settings.DEFAULT_FUNNEL_WINDOW_SECONDS or 0)
        )
        counts = _count_steps(per_subject, steps, window_seconds)
        first = counts[0] if counts else 0
        data.funnel = {
            "steps": [
                {
                    "name": name,
                    "count": counts[i],
                    "rate_from_first": _rate(counts[i], first),
                    "rate_from_previous": (
                        _rate(counts[i], counts[i - 1]) if i else (1.0 if counts[i] else 0.0)
                    ),
                }
                for i, name in enumerate(steps)
            ],
            "entered": first,
            "completed": counts[-1] if counts else 0,
            "conversion": _rate(counts[-1], first) if counts else 0.0,
            "window_seconds": window_seconds,
        }
    data.elapsed_ms = int((time.monotonic() - started) * 1000)
    return data


def _refusals(start, end, cap):
    """``([{source, reason, count}], truncated)`` from the counters stream."""
    from .store import iter_events, stats_stream_name

    stream = stats_stream_name()
    if not stream:
        return [], False
    totals: Counter = Counter()
    rows = 0
    for row in iter_events(time_range=(start, end), limit=cap, reverse=True,
                           stream=stream):
        rows += 1
        totals[(str(row.get("source") or "-"), str(row.get("reason") or "-"))] += int(
            row.get("count") or 0
        )
    return (
        [
            {"source": source, "reason": reason, "count": count}
            for (source, reason), count in sorted(
                totals.items(), key=lambda kv: (-kv[1], kv[0])
            )
        ],
        rows >= cap,
    )


def cache_key(window: str, steps, window_seconds) -> str:
    import hashlib

    raw = "|".join([window, ",".join(steps or []), str(window_seconds)])
    return "stapel_analytics:dashboard:" + hashlib.sha256(raw.encode()).hexdigest()[:32]


def cached(window: str, steps=None, *, refresh: bool = False,
           funnel_window_seconds: int | None = None) -> tuple[DashboardData, bool]:
    """``(data, from_cache)``: the cached result, or a fresh pass stored for
    ``DASHBOARD_CACHE_SECONDS``."""
    from django.core.cache import cache

    ttl = int(_settings().DASHBOARD_CACHE_SECONDS or 0)
    key = cache_key(window, steps, funnel_window_seconds)
    if ttl > 0 and not refresh:
        hit = cache.get(key)
        if hit is not None:
            return hit, True
    data = compute(window, steps, funnel_window_seconds=funnel_window_seconds)
    if ttl > 0:
        cache.set(key, data, ttl)
    return data, False


def selectable_events() -> list[str]:
    """Declared event names a funnel step may be picked from (no patterns)."""
    from .registry import event_registry

    return sorted(name for name in event_registry() if not name.endswith("*"))


__all__ = [
    "DEFAULT_WINDOW",
    "DashboardData",
    "MAX_DASHBOARD_FUNNEL_STEPS",
    "MIN_FUNNEL_STEPS",
    "WINDOWS",
    "cached",
    "compute",
    "selectable_events",
    "window_bounds",
]
