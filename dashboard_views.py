"""The admin dashboard page: request parsing, chart geometry, rendering.

Server-rendered, no JavaScript, no external asset: the charts are inline SVG
whose geometry is computed here and written by the template as plain
attributes, the styles are one static stylesheet of this package (same
origin), and a hover tooltip is the SVG ``<title>`` element. Colours come
from CSS custom properties with light and dark values, following the stock
admin's ``data-theme`` switch and the OS preference.
"""
from __future__ import annotations

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.utils.text import slugify
from django.utils.translation import gettext as _

from . import dashboard

#: SVG canvas of the time-series charts (viewBox units; the CSS scales it).
CHART_W = 720
CHART_H = 180
PAD_L = 44
PAD_R = 8
PAD_T = 10
PAD_B = 22
SERIES = ("users", "devices", "sessions")


def _nice_max(value: int) -> int:
    """A round axis maximum at or above *value* (1, 2, 5 x 10^n)."""
    if value <= 0:
        return 1
    magnitude = 1
    while magnitude * 10 <= value:
        magnitude *= 10
    for step in (1, 2, 5, 10):
        if step * magnitude >= value:
            return step * magnitude
    return 10 * magnitude  # pragma: no cover


def _day_label(day) -> str:
    return f"{day.day:02d}.{day.month:02d}"


def _x_labels(days, slot, plot_left):
    """Day labels under the bars: all of them up to 10 days, else ~6."""
    n = len(days)
    every = 1 if n <= 10 else max(n // 6, 1)
    labels = []
    for i, row in enumerate(days):
        if i % every == 0 or i == n - 1:
            labels.append({"x": round(plot_left + slot * (i + 0.5), 1),
                           "text": _day_label(row.day)})
    return labels


def bar_chart(days) -> dict:
    """Geometry of the events-per-day bars."""
    plot_w = CHART_W - PAD_L - PAD_R
    plot_h = CHART_H - PAD_T - PAD_B
    top = _nice_max(max((row.events for row in days), default=0))
    slot = plot_w / max(len(days), 1)
    width = max(min(slot * 0.7, 40), 2)
    bars = []
    for i, row in enumerate(days):
        height = plot_h * row.events / top if top else 0
        bars.append({
            "x": round(PAD_L + slot * i + (slot - width) / 2, 1),
            "y": round(PAD_T + plot_h - height, 1),
            "w": round(width, 1),
            "h": round(height, 1),
            "title": f"{_day_label(row.day)}: {row.events}",
        })
    return {
        "w": CHART_W, "h": CHART_H, "bars": bars,
        "axis": _axis(top, plot_h),
        "labels": _x_labels(days, slot, PAD_L),
        "base_y": PAD_T + plot_h, "left": PAD_L, "right": CHART_W - PAD_R,
        "label_y": CHART_H - 6,
    }


def grouped_chart(days) -> dict:
    """Geometry of the users / devices / sessions bars, three per day."""
    plot_w = CHART_W - PAD_L - PAD_R
    plot_h = CHART_H - PAD_T - PAD_B
    top = _nice_max(max(
        (getattr(row, name) for row in days for name in SERIES), default=0
    ))
    slot = plot_w / max(len(days), 1)
    group = min(slot * 0.8, 60)
    gap = 1 if slot < 12 else 2
    width = max((group - gap * 2) / 3, 1)
    bars = []
    for i, row in enumerate(days):
        left = PAD_L + slot * i + (slot - group) / 2
        for j, name in enumerate(SERIES):
            value = getattr(row, name)
            height = plot_h * value / top if top else 0
            bars.append({
                "x": round(left + j * (width + gap), 1),
                "y": round(PAD_T + plot_h - height, 1),
                "w": round(width, 1),
                "h": round(height, 1),
                "series": name,
                "title": f"{_day_label(row.day)} {_series_label(name)}: {value}",
            })
    return {
        "w": CHART_W, "h": CHART_H, "bars": bars,
        "axis": _axis(top, plot_h),
        "labels": _x_labels(days, slot, PAD_L),
        "base_y": PAD_T + plot_h, "left": PAD_L, "right": CHART_W - PAD_R,
        "label_y": CHART_H - 6,
    }


def _series_label(name: str) -> str:
    return {
        "users": _("Users"),
        "devices": _("Devices"),
        "sessions": _("Sessions"),
    }[name]


def _axis(top: int, plot_h: float) -> list:
    """Three recessive grid lines: 0, half, top."""
    return [
        {"y": round(PAD_T + plot_h - plot_h * fraction, 1),
         "text": _compact(int(top * fraction))}
        for fraction in (0, 0.5, 1)
    ]


def _compact(value: int) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:g}M"
    if value >= 1_000:
        return f"{value / 1_000:g}k"
    return str(value)


def funnel_chart(funnel: dict | None) -> list:
    """Horizontal bar widths (percent of the first step) for the funnel."""
    if not funnel:
        return []
    first = funnel["entered"] or 0
    rows = []
    for step in funnel["steps"]:
        share = step["count"] / first if first else 0
        rows.append({**step, "width": round(max(share * 100, 0.5 if step["count"] else 0), 2),
                     "pct_first": round(step["rate_from_first"] * 100, 1),
                     "pct_prev": round(step["rate_from_previous"] * 100, 1)})
    return rows


def _funnel_choice(request):
    """``(steps, window_seconds, slug, error)`` from the query string."""
    from .funnels import UnknownFunnel, resolve_funnel

    slug = (request.GET.get("funnel") or "").strip()
    if slug:
        try:
            spec = resolve_funnel(slug)
        except UnknownFunnel:
            return [], None, "", _("Unknown funnel.")
        return list(spec.steps), int(spec.window_seconds or 0), slug, None
    picked = [
        (request.GET.get(f"step{i}") or "").strip()
        for i in range(1, dashboard.MAX_DASHBOARD_FUNNEL_STEPS + 1)
    ]
    steps = [name for name in picked if name]
    if not steps:
        return [], None, "", None
    allowed = set(dashboard.selectable_events())
    unknown = [name for name in steps if name not in allowed]
    if unknown:
        return [], None, "", _("Not a declared event: %(names)s") % {
            "names": ", ".join(unknown)}
    if len(steps) < dashboard.MIN_FUNNEL_STEPS:
        return [], None, "", _("Pick at least two steps.")
    return steps, None, "", None


def funnel_slug(name: str) -> str:
    """The slug of a funnel saved under the human *name* ("" for no name).

    The ``Funnel`` slug is an ASCII ``SlugField`` and the funnel API routes
    it with ``<slug:…>``, so it stays ASCII. ``slugify`` drops every
    non-ASCII character, which would leave a Cyrillic or emoji name with no
    slug at all and make two names that differ only there collide; for a
    name with any non-ASCII character (or nothing left), a short hash of the whole name is appended (or is
    the slug: ``funnel-<hash>``). The name itself is kept as the title.
    """
    import hashlib

    name = (name or "").strip()
    if not name:
        return ""
    ascii_slug = slugify(name)
    if ascii_slug and name.isascii():
        return ascii_slug[:100]
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:8]
    return f"{(ascii_slug or 'funnel')[:90].rstrip('-')}-{digest}"


def _save_funnel(model_admin, request):
    """POST: save the picked steps as a Funnel row; redirect to it."""
    from .services import AnalyticsError, save_funnel

    if not request.user.has_perm("analytics.add_funnel"):
        raise PermissionDenied
    name = (request.POST.get("name") or "").strip()[:200]
    steps = [
        (request.POST.get(f"step{i}") or "").strip()
        for i in range(1, dashboard.MAX_DASHBOARD_FUNNEL_STEPS + 1)
    ]
    steps = [step for step in steps if step]
    slug = funnel_slug(name)
    back = request.path + "?" + request.POST.get("query", "")
    if not slug:
        messages.error(request, _("Give the funnel a name."))
        return HttpResponseRedirect(back)
    allowed = set(dashboard.selectable_events())
    if len(steps) < dashboard.MIN_FUNNEL_STEPS or any(s not in allowed for s in steps):
        messages.error(request, _("Pick two to five declared events."))
        return HttpResponseRedirect(back)
    try:
        save_funnel(slug=slug, steps=steps, title=name, owner_id=request.user.pk)
    except AnalyticsError as exc:
        messages.error(request, _("The funnel was not saved (%(reason)s).") % {
            "reason": exc.error_key})
        return HttpResponseRedirect(back)
    messages.success(request, _("Funnel saved."))
    window = request.POST.get("window") or dashboard.DEFAULT_WINDOW
    return HttpResponseRedirect(f"{request.path}?window={window}&funnel={slug}")


def dashboard_view(model_admin, request, extra_context=None):
    from .admin import can_view_dashboard
    from .funnels import list_funnels

    if not can_view_dashboard(request.user):
        raise PermissionDenied
    if request.method == "POST":
        return _save_funnel(model_admin, request)

    window = request.GET.get("window") or dashboard.DEFAULT_WINDOW
    if window not in dashboard.WINDOWS:
        window = dashboard.DEFAULT_WINDOW
    steps, window_seconds, funnel_slug, funnel_error = _funnel_choice(request)
    refresh = request.GET.get("refresh") == "1"
    data, from_cache = dashboard.cached(
        window, steps, refresh=refresh, funnel_window_seconds=window_seconds,
    )

    picked = list(steps) + [""] * (dashboard.MAX_DASHBOARD_FUNNEL_STEPS - len(steps))
    query = request.GET.copy()
    query.pop("refresh", None)
    context = {
        **model_admin.admin_site.each_context(request),
        "opts": model_admin.opts,
        "title": _("Analytics dashboard"),
        "data": data,
        "from_cache": from_cache,
        "windows": [
            ("today", _("Today")), ("7d", _("7 days")), ("30d", _("30 days")),
        ],
        "window": window,
        "events_chart": bar_chart(data.days),
        "active_chart": grouped_chart(data.days),
        "series": [(name, _series_label(name)) for name in SERIES],
        "funnel_rows": funnel_chart(data.funnel),
        "funnel_window_label": _span(data.funnel["window_seconds"]) if data.funnel else "",
        "funnel_error": funnel_error,
        "funnel_slug": funnel_slug,
        "step_slots": [
            {"index": i + 1, "value": value} for i, value in enumerate(picked)
        ],
        "selectable": dashboard.selectable_events(),
        "saved_funnels": list_funnels(),
        "can_save_funnel": request.user.has_perm("analytics.add_funnel"),
        "query": query.urlencode(),
        "refresh_query": _with(query, refresh="1"),
        "cache_minutes": max(int(dashboard._settings().DASHBOARD_CACHE_SECONDS or 0) // 60, 0),
        **(extra_context or {}),
    }
    return TemplateResponse(request, "admin/analytics/dashboard.html", context)


def _span(seconds: int) -> str:
    """A conversion window in words ("7 days", "2 hours"); 0 = unbounded."""
    from django.utils.translation import ngettext

    seconds = int(seconds or 0)
    if not seconds:
        return _("any time")
    if seconds % 86400 == 0:
        days = seconds // 86400
        return ngettext("%(n)d day", "%(n)d days", days) % {"n": days}
    if seconds % 3600 == 0:
        hours = seconds // 3600
        return ngettext("%(n)d hour", "%(n)d hours", hours) % {"n": hours}
    minutes = max(seconds // 60, 1)
    return ngettext("%(n)d minute", "%(n)d minutes", minutes) % {"n": minutes}


def _with(query, **params) -> str:
    copy = query.copy()
    for key, value in params.items():
        copy[key] = value
    return copy.urlencode()


__all__ = ["dashboard_view", "bar_chart", "grouped_chart", "funnel_chart"]
