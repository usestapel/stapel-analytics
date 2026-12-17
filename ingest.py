"""Wire format: what ``@stapel/analytics`` sends, and what gets stored.

This module is the compatibility contract with the frontend facade that
shipped first (analytics-standard v1, ``@stapel/analytics``
``providers.ts``). The facade POSTs::

    POST /analytics/api/v1/events        (and the /analytics/api/events alias)
    {
      "write_key": "…",                        # only when the host set one
      "events": [
        {"id": "1723..-1", "kind": "track",
         "name": "listing.published",
         "props": {...},
         "userHash": "<sha256 hex>",           # only after identify()
         "ts": 1723000000000}                  # epoch MILLISECONDS
      ]
    }

A client may also send a batch-level ``context`` object describing the
emitter — ``platform``, ``app_version``, ``os_version``, ``locale``,
``sdk`` — which is copied onto every stored event of the batch (a native
collector has no other place for it short of stuffing ``props`` of every
event). Other keys in it are not stored; a ``context`` that is not an object
refuses the batch.

Three fields the design's storage row wants (``anon_id``, ``session_id``,
``source``) are NOT in that payload — the shipped facade has no notion of
them. They are therefore accepted, never required, at two levels: on the
batch (applying to every event) and on the event (overriding the batch).
Both ``camelCase`` and ``snake_case`` spellings are read, because the
facade speaks the first and every server-side producer speaks the second,
and a module that made the two disagree would be handing somebody a
translation layer to write by hand.

Normalization refuses rather than guesses. A batch that is too large, an
event with no name, a timestamp from next year, a prop tree that looks like
a phone number — each is refused BY NAME, per event where the fault is per
event, and the response says how many were accepted and why the rest were
not. Silence about a dropped event is the one thing an ingest may not do:
the whole point of the layer is to be the record.
"""
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .privacy import PiiRefused, guard_label, guard_props
from .registry import is_registered, registry_mode

logger = logging.getLogger(__name__)

#: The three event kinds the facade produces. ``track`` is the only one
#: validated against the event registry: a ``page`` event's ``name`` is a
#: page path chosen at render time and an ``identify`` event's name is the
#: literal string "identify" (see ``createAnalytics.ts``), so registering
#: either would mean registering the transport instead of the vocabulary.
KINDS = ("track", "page", "identify")
REGISTERED_KINDS = ("track",)

#: The batch-level ``context`` keys stored on each event, in this order.
CONTEXT_KEYS = ("platform", "app_version", "os_version", "locale", "sdk")


#: Widest key part the event store's claim table holds
#: (``stapel_core.eventstore.claims.MAX_KEY_LENGTH``). A composed key past it
#: is hashed, never truncated: two truncated keys would merge two events.
CLAIM_KEY_LIMIT = 255


def _fit(value: str) -> str:
    if len(value) <= CLAIM_KEY_LIMIT:
        return value
    return "h:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def _compose(*, event_id, anon_id=None, session_id=None, global_id: bool = False) -> str | None:
    """The unambiguous ``(kind, emitter, event id)`` string a key is made of.

    ``a<len>:<anon>:<id>`` / ``s<len>:<session>:<id>`` / ``g:<id>``: the kind
    letter and the length prefix keep the parts from running into each other.
    Never stored: only its digest is (see :func:`dedupe_key`).
    """
    event_id = str(event_id)
    if global_id:
        return f"g:{event_id}"
    if anon_id:
        return f"a{len(str(anon_id))}:{anon_id}:{event_id}"
    if session_id:
        return f"s{len(str(session_id))}:{session_id}:{event_id}"
    return None


def _digest(composed: str) -> str:
    return "h:" + hashlib.sha256(composed.encode("utf-8")).hexdigest()


def dedupe_key(
    *,
    source,
    event_id,
    anon_id=None,
    session_id=None,
    global_id: bool = False,
) -> tuple[str, str] | None:
    """The ``(source, key)`` an event is de-duplicated on, or ``None``.

    Client event ids are only unique PER INSTALLATION: the native hub mints
    ``"<epoch ms>-<seq>"`` with a counter that restarts at 0, so two devices
    produce the same id the moment they emit in the same millisecond. The
    key therefore scopes the id to the emitter: the anon id, else the
    session id. An event with neither is not de-duplicated — it is stored
    every time, as before. An id the SERVER minted from a globally unique
    value (an outbox event id, ``global_id``) needs no scope.

    The key is ALWAYS a digest, ``h:`` + the SHA-256 hex of the composed
    ``(kind, emitter, id)`` string (:func:`_compose`): the claim table is
    stapel-core's, outside this module's erasure, and an anon or session id
    stored in it in clear would outlive the erasure of its subject. Server
    ids carry no personal data and are hashed the same way, so there is one
    code path and one key shape (fixed 66 characters, so nothing is ever
    cut). Used for the write-time claim and for the dashboard's read-time
    pass alike, so both agree on what "the same event" means (the read-time
    pass sees no ``global_id``: server events are de-duplicated at write
    time only).
    """
    if not event_id or not source:
        return None
    composed = _compose(
        event_id=event_id, anon_id=anon_id, session_id=session_id, global_id=global_id
    )
    if composed is None:
        return None
    return _fit(str(source)), _digest(composed)


def legacy_dedupe_key(
    *,
    source,
    event_id,
    anon_id=None,
    session_id=None,
    global_id: bool = False,
) -> tuple[str, str] | None:
    """The key 0.10.0 wrote: the composed string in clear (hashed past 255).

    Read only by the transition lookup in ``store.append_unique``.
    TRANSITION(0.11.0): delete this function, ``NormalizedEvent.
    legacy_dedupe_key`` and ``store.legacy_claimed`` once every 0.10.0 claim
    has aged out (``CLAIM_RETENTION_DAYS``, 7 days after the last 0.10.0 node
    stopped). A composed string past 255 characters was already hashed by
    0.10.0 with the very same digest, so ``None`` is returned for those:
    nothing to look up under another name.
    """
    if not event_id or not source:
        return None
    composed = _compose(
        event_id=event_id, anon_id=anon_id, session_id=session_id, global_id=global_id
    )
    if composed is None or len(composed) > CLAIM_KEY_LIMIT:
        return None
    return _fit(str(source)), composed


class IngestRefused(Exception):
    """The whole batch is refused (size, encoding, write key).

    Distinguished from a per-event rejection on purpose: a batch-level fault
    is the caller's request being wrong, and answering 202 with "0 accepted"
    would let a misconfigured collector retry forever against a 2xx.
    """

    def __init__(self, error_key: str, params: dict | None = None, status: int = 400):
        super().__init__(error_key)
        self.error_key = error_key
        self.params = params or {}
        self.status = status


@dataclass
class NormalizedEvent:
    """One event on its way into the store."""

    name: str
    kind: str
    ts: datetime
    props: dict = field(default_factory=dict)
    anon_id: str | None = None
    user_hash: str | None = None
    session_id: str | None = None
    source: str = "web"
    event_id: str | None = None
    unregistered: bool = False
    context: dict = field(default_factory=dict)
    #: Position in the ingest body (the receipt names duplicates by it).
    #: Not stored.
    index: int | None = None
    #: ``event_id`` was minted by the server from a globally unique value
    #: (an outbox event id): it de-duplicates without an emitter scope. Not
    #: stored — such events are de-duplicated at write time only.
    global_id: bool = False

    def dedupe_key(self) -> tuple[str, str] | None:
        return dedupe_key(
            source=self.source,
            event_id=self.event_id,
            anon_id=self.anon_id,
            session_id=self.session_id,
            global_id=self.global_id,
        )

    def legacy_dedupe_key(self) -> tuple[str, str] | None:
        """TRANSITION(0.11.0): see :func:`legacy_dedupe_key`."""
        return legacy_dedupe_key(
            source=self.source,
            event_id=self.event_id,
            anon_id=self.anon_id,
            session_id=self.session_id,
            global_id=self.global_id,
        )

    def payload(self) -> dict:
        """The event-store payload — the row as it is queried and erased.

        ``unregistered`` is written only when true. A boolean that is false
        on 99.9% of rows is bytes in every row of a table that grows without
        bound, and its absence reads identically.
        """
        row = {
            "name": self.name,
            "kind": self.kind,
            "props": self.props,
            "source": self.source,
        }
        for key, value in (
            ("anon_id", self.anon_id),
            ("user_hash", self.user_hash),
            ("session_id", self.session_id),
            ("event_id", self.event_id),
        ):
            if value:
                row[key] = value
        if self.context:
            row["context"] = self.context
        if self.unregistered:
            row["unregistered"] = True
        return row


@dataclass
class Rejection:
    """One refused event and why — echoed back so a client can fix it."""

    index: int
    name: str
    reason: str
    detail: str = ""

    def as_dict(self) -> dict:
        row = {"index": self.index, "name": self.name, "reason": self.reason}
        if self.detail:
            row["detail"] = self.detail
        return row


def default_subject(row: dict) -> str | None:
    """The funnel subject of a stored row: user hash, else anon, else session.

    The order is the identity ladder, strongest first. It is the
    ``SUBJECT_RESOLVER`` seam's default because "the same person" is exactly
    the definition a deployment with its own identity model has to be able
    to change without forking the funnel engine.
    """
    return row.get("user_hash") or row.get("anon_id") or row.get("session_id") or None


def _pick(source: dict, *names):
    """First present, non-empty value among *names* — camelCase or snake."""
    for name in names:
        value = source.get(name)
        if value not in (None, ""):
            return value
    return None


def _clean_id(value, limit: int) -> str | None:
    if value in (None, ""):
        return None
    text = str(value)
    return text[:limit] if len(text) > limit else text


def _parse_ts(raw, now: datetime, skew: int, max_age: int):
    """``(ts, reason|None)`` for one client timestamp.

    Milliseconds since the epoch (what ``Date.now()`` produces) is the
    contract; an ISO-8601 string is accepted too, because a server-side
    producer writing JSON by hand will reach for one. A clock ahead of the
    server is CORRECTED rather than refused — browser clocks are wrong all
    the time and dropping those users' events would silently bias every
    funnel toward people with working NTP. A timestamp older than
    ``MAX_EVENT_AGE_SECONDS`` IS refused: at that age it is somebody
    replaying a stale offline buffer, and admitting it rewrites a closed
    reporting period.
    """
    if raw in (None, ""):
        return now, None
    parsed = None
    if isinstance(raw, bool):
        parsed = None
    elif isinstance(raw, (int, float)):
        try:
            parsed = datetime.fromtimestamp(float(raw) / 1000.0, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            parsed = None
    elif isinstance(raw, str):
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            parsed = None
        else:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
    if parsed is None:
        return now, "invalid_ts"
    if parsed > now + timedelta(seconds=skew):
        # A clock ahead of ours: keep the event, use server time.
        return now, None
    if max_age and parsed < now - timedelta(seconds=max_age):
        return parsed, "too_old"
    return parsed, None


def _parse_context(raw, limit: int) -> tuple[dict, list[str]]:
    """``(context, redacted_paths)`` of a batch: known keys with non-empty
    values.

    Every value goes through the PII guard (a phone number in
    ``app_version`` would be shown to staff on the dashboard's clients
    table). A PII-shaped value is replaced by ``[redacted]`` and the events
    are kept: a context value is never a reason to refuse a batch, so an
    upgrade cannot start dropping a client's traffic over one field. The
    caller counts each redaction under the reason ``pii_context``.
    """
    if raw is None:
        return {}, []
    if not isinstance(raw, dict):
        raise IngestRefused("batch_context_not_object")
    context = {}
    redacted = []
    for key in CONTEXT_KEYS:
        value = raw.get(key)
        if value in (None, "") or isinstance(value, (dict, list, bool)):
            continue
        value = _clean_id(value, limit)
        cleaned = guard_label(value, path=f"context.{key}", field=key, redactable=True)
        if cleaned != value:
            redacted.append(f"context.{key}")
        context[key] = cleaned
    return context, redacted


def resolve_source(write_key, fallback: str | None = None) -> tuple[str, bool]:
    """``(source_name, key_was_recognized)`` for a batch's write key."""
    from .conf import analytics_settings

    keys = analytics_settings.WRITE_KEYS or {}
    if write_key and str(write_key) in keys:
        return str(keys[str(write_key)]), True
    return str(fallback or analytics_settings.DEFAULT_SOURCE or "web"), False


def normalize_batch(body: dict, *, default_source: str | None = None):
    """``(events, rejections)`` for one ingest body.

    Raises :class:`IngestRefused` for a fault of the batch itself; a fault
    of one event becomes a :class:`Rejection` and the rest of the batch is
    still accepted. Partial acceptance is deliberate — an offline buffer
    that accumulated one bad event must not be condemned whole, because the
    facade will simply retry the same batch until it gives up and drops all
    twenty of them.
    """
    from django.utils import timezone as django_timezone

    from .conf import analytics_settings

    if not isinstance(body, dict):
        raise IngestRefused("batch_not_object")

    raw_events = body.get("events")
    if raw_events is None:
        raise IngestRefused("batch_missing_events")
    if not isinstance(raw_events, list):
        raise IngestRefused("batch_events_not_list")

    max_batch = int(analytics_settings.MAX_BATCH_SIZE or 500)
    if len(raw_events) > max_batch:
        raise IngestRefused("batch_too_large", {"max": max_batch, "got": len(raw_events)})

    max_name = int(analytics_settings.MAX_NAME_LENGTH or 200)
    max_id = int(analytics_settings.MAX_ID_LENGTH or 128)
    max_props = int(analytics_settings.MAX_PROPS_BYTES or 16384)
    skew = int(analytics_settings.MAX_CLOCK_SKEW_SECONDS or 0)
    max_age = int(analytics_settings.MAX_EVENT_AGE_SECONDS or 0)
    mode = registry_mode()
    now = django_timezone.now()

    batch_source = default_source or str(analytics_settings.DEFAULT_SOURCE or "web")
    batch_anon = _clean_id(_pick(body, "anon_id", "anonId"), max_id)
    batch_session = _clean_id(_pick(body, "session_id", "sessionId"), max_id)
    batch_context, redacted = _parse_context(body.get("context"), max_id)
    if redacted:
        from .store import record_refusal

        # Not a refusal: the events are kept with the value redacted. The
        # counter is how an operator sees that a client sends PII there.
        record_refusal(batch_source, "pii_context", len(redacted))

    events: list[NormalizedEvent] = []
    rejections: list[Rejection] = []

    for index, raw in enumerate(raw_events):
        if not isinstance(raw, dict):
            rejections.append(Rejection(index, "", "not_an_object"))
            continue

        name = _pick(raw, "name", "event")
        kind = str(_pick(raw, "kind") or "track").lower()
        if kind not in KINDS:
            rejections.append(Rejection(index, str(name or ""), "unknown_kind", kind))
            continue
        if not name:
            # identify() carries no caller-chosen name; the facade sends the
            # literal "identify" and a hand-rolled producer forgets to.
            if kind == "identify":
                name = "identify"
            else:
                rejections.append(Rejection(index, "", "missing_name"))
                continue
        name = str(name)
        if len(name) > max_name:
            rejections.append(Rejection(index, name[:max_name], "name_too_long"))
            continue
        # Names, page paths and sources are shown to staff verbatim (the
        # dashboard's top-events, top-pages, unregistered and clients
        # tables): the PII guard judges them like a prop value. The
        # rejection does not echo a refused name back.
        raw_source = _pick(raw, "source")
        try:
            guard_label(name, path="name", field="page" if kind == "page" else "name")
            if raw_source not in (None, ""):
                guard_label(str(raw_source), path="source", field="source")
        except PiiRefused as exc:
            rejections.append(Rejection(index, "", "pii", exc.path))
            continue

        props = raw.get("props")
        if props is None:
            props = raw.get("traits") or {}
        if not isinstance(props, dict):
            rejections.append(Rejection(index, name, "props_not_an_object"))
            continue
        try:
            encoded = len(json.dumps(props, default=str).encode("utf-8"))
        except (TypeError, ValueError):
            rejections.append(Rejection(index, name, "props_not_serializable"))
            continue
        if encoded > max_props:
            rejections.append(
                Rejection(index, name, "props_too_large", f"{encoded} > {max_props}")
            )
            continue

        try:
            props = guard_props(props, event_name=name)
        except PiiRefused as exc:
            rejections.append(Rejection(index, name, "pii", exc.path))
            continue

        ts, ts_problem = _parse_ts(_pick(raw, "ts", "timestamp"), now, skew, max_age)
        if ts_problem == "too_old":
            rejections.append(Rejection(index, name, "too_old", ts.isoformat()))
            continue
        if ts_problem == "invalid_ts":
            rejections.append(Rejection(index, name, "invalid_ts"))
            continue

        raw_id = _pick(raw, "event_id", "id")
        if raw_id is not None and len(str(raw_id)) > max_id:
            # Refused, not cut: two ids sharing their first MAX_ID_LENGTH
            # characters would turn into one, and the second event would be
            # dropped as a duplicate of the first.
            rejections.append(Rejection(index, name, "id_too_long", str(max_id)))
            continue

        unregistered = False
        if kind in REGISTERED_KINDS and mode != "off" and not is_registered(name):
            if mode == "reject":
                rejections.append(Rejection(index, name, "unregistered"))
                continue
            unregistered = True
            logger.warning(
                "analytics: event %r is not in the registry "
                "(analytics-standard §1.1) — stored and marked unregistered", name,
            )

        events.append(
            NormalizedEvent(
                name=name,
                kind=kind,
                ts=ts,
                props=props,
                anon_id=_clean_id(_pick(raw, "anon_id", "anonId"), max_id) or batch_anon,
                user_hash=_clean_id(_pick(raw, "user_hash", "userHash"), max_id),
                session_id=(
                    _clean_id(_pick(raw, "session_id", "sessionId"), max_id)
                    or batch_session
                ),
                source=str(raw_source or batch_source)[:max_name],
                event_id=_clean_id(_pick(raw, "event_id", "id"), max_id),
                unregistered=unregistered,
                context=dict(batch_context),
                index=index,
            )
        )

    return events, rejections


__all__ = [
    "CONTEXT_KEYS",
    "KINDS",
    "REGISTERED_KINDS",
    "IngestRefused",
    "NormalizedEvent",
    "Rejection",
    "default_subject",
    "normalize_batch",
    "resolve_source",
]
