"""The ingest throttle: a per-client-IP rate, off by default.

``STAPEL_ANALYTICS["INGEST_THROTTLE_RATE"] = "120/min"`` turns it on. The
client address comes from ``stapel_core.security.proxy.client_ip`` (the
fleet's one trust model for proxy headers) and exists only inside the cache
key for the rate window. Nothing about it is written to the database.
"""
from __future__ import annotations

from rest_framework.throttling import SimpleRateThrottle


class IngestRateThrottle(SimpleRateThrottle):
    """DRF throttle keyed on the client IP; the rate is read per request."""

    scope = "stapel_analytics_ingest"

    def get_rate(self):
        from .conf import analytics_settings

        return analytics_settings.INGEST_THROTTLE_RATE or None

    def allow_request(self, request, view):
        # The rate is re-read on every request: a settings override (tests,
        # a reload) applies without re-instantiating the view.
        self.rate = self.get_rate()
        if self.rate is None:
            return True
        self.num_requests, self.duration = self.parse_rate(self.rate)
        return super().allow_request(request, view)

    def get_cache_key(self, request, view):
        from stapel_core.security.proxy import client_ip

        ident = client_ip(request) or self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}


__all__ = ["IngestRateThrottle"]
