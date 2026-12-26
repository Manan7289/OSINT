"""backend/intel/providers/base.py - What every provider shares: identity, limits and safe fetching."""

from __future__ import annotations

import datetime
import email.utils
import gzip
import json
import logging
import os
import random
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from typing import Any, Dict, List, Optional, Tuple

from backend.core.config import rate_limiter
from backend.core.tls import tls_context
from backend.intel.model import IntelEvent, utcnow

logger = logging.getLogger(__name__)

USER_AGENT = "LocalOSINT/3.1 (self-hosted research workstation)"
MAX_BYTES = 40 * 1024 * 1024
RETRY_STATUS = {429, 500, 502, 503, 504}


class ProviderError(Exception):
    """The provider could not be read. The message is shown to the user and never contains a key."""


def http_get(url: str, *, headers: Optional[Dict[str, str]] = None, body: Optional[bytes] = None,
             timeout: float = 20.0, attempts: int = 3, sleep: Any = time.sleep) -> bytes:
    """GET (or POST with a body) with a size cap. Retries temporary failures with growing, jittered pauses."""
    host = urllib.parse.urlsplit(url).hostname
    for attempt in range(1, attempts + 1):
        try:
            request = urllib.request.Request(url, data=body, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip", **(headers or {})})
            with urllib.request.urlopen(request, timeout=timeout, context=tls_context()) as response:
                stream = gzip.GzipFile(fileobj=response) if response.headers.get("Content-Encoding") == "gzip" else response
                data = stream.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise ProviderError(f"{host} sent more than {MAX_BYTES // 1048576} MB")
            return data
        except urllib.error.HTTPError as exc:
            if exc.code not in RETRY_STATUS or attempt == attempts:
                raise ProviderError(f"{host} answered HTTP {exc.code}") from None
            pause = _retry_after(exc.headers.get("Retry-After"))
        except (OSError, EOFError, zlib.error) as exc:
            if attempt == attempts:
                reason = getattr(exc, "reason", None) or exc
                raise ProviderError(f"{host} could not be reached ({type(reason).__name__})") from None
            pause = None
        sleep(min(20.0, pause if pause is not None else 2 ** attempt * random.uniform(0.5, 1.0)))
    raise ProviderError(f"{host} could not be reached")


def _retry_after(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            return max(0.0, (email.utils.parsedate_to_datetime(value) - utcnow()).total_seconds())
        except (TypeError, ValueError):
            return None


class Provider:
    """One source. Subclasses describe it, build its requests in `fetch` and turn answers into events in `parse`."""

    id = ""
    name = ""
    categories: Tuple[str, ...] = ()
    reliability = "B"
    interval_minutes = 15
    requests_per_minute = 10
    covers_days = 0.0  # how far back one fetch reaches
    delay_days = 0.0  # how long it usually takes until an event is listed
    global_coverage = False  # True if silence means "nothing was detected" worldwide
    coverage = ""  # what it does and does not see
    licence = ""
    homepage = ""
    required_env: Tuple[str, ...] = ()
    optional = False  # needs an account, key or registration
    kind = "EVENTS"  # EVENTS, NEWS or CLAIMS

    @property
    def tolerance(self) -> datetime.timedelta:
        """How long a reading may be late before the time in between counts as not covered."""
        return datetime.timedelta(minutes=max(60, 3 * self.interval_minutes))

    def missing_configuration(self) -> List[str]:
        return [name for name in self.required_env if not os.environ.get(name)]

    def get(self, url: str, **kwargs: Any) -> bytes:
        allowed, wait = rate_limiter.acquire(f"intel:{self.id}", self.requests_per_minute)
        if not allowed:
            if wait > 30:
                raise ProviderError(f"Local rate limit reached. Next request in {wait:.0f} s")
            time.sleep(wait)
        return http_get(url, **kwargs)

    def get_json(self, url: str, **kwargs: Any) -> Any:
        try:
            return json.loads(self.get(url, **kwargs))
        except ValueError:
            raise ProviderError(f"{self.name} sent an answer that is not valid JSON") from None

    def fetch(self) -> List[Any]:
        """Downloads and returns raw records."""
        raise NotImplementedError

    def parse(self, record: Any, now: datetime.datetime) -> Optional[IntelEvent]:
        """Turns one raw record into an event. Returns None to skip it, raises on malformed input."""
        raise NotImplementedError

    def collect(self, now: datetime.datetime) -> Tuple[List[IntelEvent], int, int]:
        """Returns (events, records read, malformed records). One bad record never loses the others."""
        records = self.fetch()
        events, malformed = [], 0
        for record in records:
            try:
                event = self.parse(record, now)
            except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
                malformed += 1
                logger.debug("%s: skipped a malformed record: %s", self.id, exc)
                continue
            if event:
                events.append(event)
        if records and malformed == len(records):
            raise ProviderError(f"None of the {malformed} records had the expected format. The provider may have changed it.")
        return self.combine(events), len(records), malformed

    def combine(self, events: List[IntelEvent]) -> List[IntelEvent]:
        """Hook for providers whose records are single reports of an event."""
        return events
