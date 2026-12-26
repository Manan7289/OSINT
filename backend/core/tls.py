"""backend/core/tls.py - Trust store for outgoing HTTPS."""

from __future__ import annotations

import functools
import ssl

import certifi


@functools.lru_cache(maxsize=1)
def tls_context() -> ssl.SSLContext:
    """The system's certificates plus the Mozilla list from certifi. Certificate and host name checks stay on.

    Windows fetches root certificates only when one of its own programs needs them. Until then Python does not
    see them, and sites with a valid certificate are refused.
    """
    context = ssl.create_default_context()
    context.load_verify_locations(cafile=certifi.where())
    return context
