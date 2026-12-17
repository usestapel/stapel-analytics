"""The PII guard — the backend half of analytics-standard §1.4.

The frontend facade already redacts PII-shaped prop VALUES before a batch
leaves the browser (``@stapel/analytics``' ``pii.ts``). This is the
backstop, and it exists because the frontend guard is advice: anyone can
POST to the ingest endpoint, and an app-layer server module calling
``track()`` never went through the browser at all.

The heuristics are deliberately the same two the frontend uses — an email
shape and a phone shape, judged on VALUES and never on keys. Keys are not
judged because ``{"email_verified": true}`` is not PII and
``{"note": "call me at 555-0100"}`` is; the value is where the person is.

Default mode is ``reject``: the event does not enter the store and the
response says which prop refused it. "Store it and warn" is the wrong
default for a table that is personal data by construction — a warning nobody
reads is how a phone number ends up in a five-year retention window.
"""
from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

#: Same expressions as ``@stapel/analytics``' ``pii.ts``, so a value the
#: browser would have redacted is a value this refuses.
_EMAIL_RE = re.compile(r"[^\s@]+@[^\s@]+\.[a-zA-Z]{2,}")
_PHONE_SHAPE_RE = re.compile(r"^\+?[\d\s\-().]{7,}$")

#: One deliberate, one-directional refinement over the frontend heuristic:
#: an ISO-8601 date or timestamp matches the phone SHAPE (``2026-08-24`` is
#: eight digits and two dashes) and is not a phone number. The frontend
#: redacts such a value, so this module never sees it from a browser; where
#: it is reached — ``track()`` from a server module, a non-facade producer —
#: refusing it would drop a legitimate event under the default ``reject``
#: mode. Leniency in this direction is safe (the browser is still strict);
#: the reverse would not be. The frontend guard should adopt the same
#: exemption — filed in MODULE.md §10.
_ISO_DATE_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?)?$"
)

#: What ``strip`` mode leaves behind. Byte-identical to the frontend's
#: ``PII_REDACTED`` so a redacted value reads the same wherever it happened.
PII_REDACTED = "[redacted]"


class PiiRefused(Exception):
    """A prop value looked like PII and the mode is ``reject``.

    Carries the dotted path of the offending prop so the refusal can name it
    ("props.contact.phone") instead of saying "something in there".
    """

    def __init__(self, path: str):
        super().__init__(path)
        self.path = path


def looks_like_pii(value: str) -> bool:
    """The default heuristic, swappable through ``PII_GUARD``."""
    if _EMAIL_RE.search(value):
        return True
    trimmed = value.strip()
    if _ISO_DATE_RE.match(trimmed):
        return False
    if not _PHONE_SHAPE_RE.match(trimmed):
        return False
    return len(re.sub(r"\D", "", trimmed)) >= 7


def pii_mode() -> str:
    """``"reject"`` | ``"strip"`` | ``"warn"`` | ``"off"``."""
    from .conf import analytics_settings

    mode = str(analytics_settings.PII_MODE or "reject").lower()
    return mode if mode in ("reject", "strip", "warn", "off") else "reject"


def _guard() -> callable:
    from .conf import analytics_settings

    return analytics_settings.PII_GUARD


def guard_props(props, *, event_name: str, mode: str | None = None):
    """Return *props* with PII handled per *mode*; raise in ``reject`` mode.

    Recurses through nested objects and arrays: the frontend guard does, and
    a guard that stops at the first level is a guard somebody routes around
    by nesting one dict deeper.
    """
    mode = mode or pii_mode()
    if mode == "off" or not props:
        return props
    guard = _guard()

    def walk(value, path: str):
        if isinstance(value, str):
            if not guard(value):
                return value
            if mode == "reject":
                raise PiiRefused(path)
            logger.warning(
                "analytics: PII-shaped value at %s of event %r (%s)",
                path, event_name, "redacted" if mode == "strip" else "kept",
            )
            return PII_REDACTED if mode == "strip" else value
        if isinstance(value, list):
            return [walk(item, f"{path}[{i}]") for i, item in enumerate(value)]
        if isinstance(value, tuple):
            return [walk(item, f"{path}[{i}]") for i, item in enumerate(value)]
        if isinstance(value, dict):
            return {key: walk(item, f"{path}.{key}") for key, item in value.items()}
        return value

    return walk(props, "props")


#: Batch ``context`` keys that carry a version (the keys ``ingest.CONTEXT_KEYS``
#: knows). A dotted version (``2.4.1``, ``10.0.19045.1234``,
#: ``1.2.3 (4567)``) and a bare build number (``20241215``, ``1234567``) have
#: the phone SHAPE, so in these fields only the email heuristic applies to a
#: value that reads as a version. A phone written as a version (dots only,
#: or digits only) passes; one written any other way (``+79161234567``,
#: ``8 (916) 123-45-67``) does not.
VERSION_FIELDS = ("app_version", "os_version", "sdk")
_VERSION_RE = re.compile(r"^v?\d+((\.\d+)+([-+ _(].*)?)?$")

#: A contiguous digit run this long inside a name or a path segment is
#: treated as a phone number. Phone numbers in national or E.164 form carry
#: 10 to 15 digits (a Russian mobile is 10 after the trunk prefix, 11 with
#: it); route ids of up to 9 digits stay legal. A 10+ digit database id in a
#: concrete path is refused: clients send route PATTERNS (``/users/:id``),
#: which is the ingest contract.
PHONE_DIGITS_MIN = 10
_DIGIT_RUN_RE = re.compile(r"\d{%d,}" % PHONE_DIGITS_MIN)
_SEGMENT_SPLIT_RE = re.compile(r"[/:?#&=]")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _segment_looks_like_phone(segment: str) -> bool:
    segment = segment.strip()
    if not segment or _UUID_RE.match(segment):
        return False
    if _DIGIT_RUN_RE.search(segment):
        return True
    digits = len(re.sub(r"\D", "", segment))
    return digits >= PHONE_DIGITS_MIN and bool(_PHONE_SHAPE_RE.match(segment))


def label_looks_like_pii(value, *, field: str) -> bool:
    """The PII guard applied to a label: an event name, a page name, a
    source, a context value.

    The configured ``PII_GUARD`` judges the whole string (its email check is
    a search, so ``search:someone@example.com`` and
    ``/users/someone@example.com/profile`` are caught). Refinements:

    - version fields are judged as versions (above);
    - a name, a page path or a source is also judged per segment (split on
      ``/ : ? # & =``): a segment that starts with ``+`` goes to the guard on
      its own, and a segment holding a digit run of ``PHONE_DIGITS_MIN`` or
      more, or phone-shaped with that many digits, is a phone
      (``/users/89991234567``, ``/call/8 (999) 123-45-67``,
      ``user_89991234567``). UUID segments are exempt.
    """
    text = str(value)
    if field in VERSION_FIELDS and _VERSION_RE.match(text.strip()):
        return bool(_EMAIL_RE.search(text))
    guard = _guard()
    if guard(text):
        return True
    if field in ("name", "page", "source"):
        for segment in _SEGMENT_SPLIT_RE.split(text):
            if segment.startswith("+") and guard(segment):
                return True
            if _segment_looks_like_phone(segment):
                return True
    return False


def guard_label(value, *, path: str, field: str, redactable: bool = False,
                mode: str | None = None):
    """Return *value*, its redaction, or raise :class:`PiiRefused`.

    A *redactable* label (a batch context value) is never a reason to refuse
    events: unless the mode is ``off`` it comes back as ``[redacted]`` in
    every mode. A label that is not redactable (an event name, a page name,
    a source: an event stored under ``[redacted]`` is a different event) is
    refused in ``reject`` and ``strip`` mode, kept and logged in ``warn``
    mode (the path, never the value). ``off`` does nothing.
    """
    mode = mode or pii_mode()
    if mode == "off" or value in (None, "") or not label_looks_like_pii(value, field=field):
        return value
    if redactable:
        logger.warning("analytics: PII-shaped value at %s (redacted)", path)
        return PII_REDACTED
    if mode == "warn":
        logger.warning("analytics: PII-shaped value at %s (kept)", path)
        return value
    raise PiiRefused(path)


def hash_user_id(user_id) -> str:
    """``sha256(salt + str(user_id))`` in hex — the subject key of a person.

    Unsalted by default, and that is a wire-compatibility decision rather
    than an oversight: ``@stapel/analytics``' ``hash.ts`` computes
    ``sha256Hex(userId)`` in the browser, so an unsalted server hash is the
    only way a bridged server step (``payment.completed``) lands on the same
    funnel subject as the clicks that preceded it. ``USER_HASH_SALT`` makes
    the store unlinkable to an id guesser and breaks that join; ``W008``
    states the trade at boot.
    """
    import hashlib

    from .conf import analytics_settings

    salt = str(analytics_settings.USER_HASH_SALT or "")
    return hashlib.sha256((salt + str(user_id)).encode("utf-8")).hexdigest()


__all__ = [
    "PII_REDACTED",
    "PiiRefused",
    "guard_label",
    "guard_props",
    "hash_user_id",
    "label_looks_like_pii",
    "looks_like_pii",
    "pii_mode",
]
