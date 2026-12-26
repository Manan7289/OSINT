"""backend/collectors/feed_client.py - Shared HTTP helpers for the fixed-URL geospatial feeds."""

from __future__ import annotations

import datetime
import gzip
import json
import logging
import urllib.request
import zlib
from typing import Any, Callable, Dict, Iterable, List, Optional

from backend.core import config
from backend.core.tls import tls_context

logger = logging.getLogger(__name__)

USER_AGENT = "LocalOSINT/3.0"
MAX_FEED_BYTES = 40 * 1024 * 1024


def is_offline(database: Any) -> bool:
    """True when outbound requests are disabled by OFFLINE_MODE or in Settings."""
    return config.OFFLINE_MODE or database.get_settings().get("offline_mode", "").lower() == "true"


def fetch_text(url: str, timeout: float = 8.0) -> str:
    """Downloads a feed, with a size cap that also applies after decompression."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(request, timeout=timeout, context=tls_context()) as response:
        stream = gzip.GzipFile(fileobj=response) if response.headers.get("Content-Encoding") == "gzip" else response
        try:
            body = stream.read(MAX_FEED_BYTES + 1)
        except (EOFError, zlib.error) as exc:
            raise ValueError("Corrupt compressed response") from exc
    if len(body) > MAX_FEED_BYTES:
        raise ValueError(f"Feed exceeds {MAX_FEED_BYTES // (1024 * 1024)} MB")
    return body.decode("utf-8", errors="replace")


def fetch_json(url: str, timeout: float = 8.0) -> Any:
    return json.loads(fetch_text(url, timeout))


def normalize_records(
    records: Iterable[Any], normalizer: Callable[[Any], Optional[Dict[str, Any]]]
) -> List[Dict[str, Any]]:
    """Normalizes feed records, skipping malformed ones instead of losing the whole feed."""
    tracks = []
    for record in records:
        try:
            track = normalizer(record)
        except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
            logger.debug("Skipped a malformed feed record: %s", exc)
            continue
        if track:
            tracks.append(track)
    return tracks


def report_time(epoch_seconds: Any) -> datetime.datetime:
    """The time a position was reported. Falls back to now if the feed's value is missing or implausible."""
    now = datetime.datetime.now(datetime.timezone.utc)
    try:
        reported = datetime.datetime.fromtimestamp(float(epoch_seconds), tz=datetime.timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return now
    return reported if datetime.datetime(2000, 1, 1, tzinfo=datetime.timezone.utc) < reported <= now else now
