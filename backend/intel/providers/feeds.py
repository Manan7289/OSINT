"""backend/intel/providers/feeds.py - Sources that deliver articles and claims instead of events."""

from __future__ import annotations

import datetime
import os
import urllib.parse
from typing import Any, Dict, List

from backend.intel.claims import from_google
from backend.intel.news import parse_feed
from backend.intel.providers.base import Provider, ProviderError


class NewsFeed(Provider):
    """One RSS or Atom feed. Every feed is its own provider, so one broken feed affects no other."""

    kind = "NEWS"
    interval_minutes = 20
    requests_per_minute = 2

    def __init__(self, feed: Dict[str, Any]) -> None:
        self.feed = feed
        self.id, self.name = f"feed:{feed['id']}", feed["name"]
        self.reliability = feed.get("reliability", "B")
        self.homepage = feed["url"]
        self.licence = "Publisher's own terms. Only headline, summary and link are stored."
        fact_checks = feed.get("kind") == "FACT_CHECK"
        self.coverage = ("Recent fact-checks" if fact_checks else "Recent articles") + f" in language '{feed.get('language', '?')}'. What an editor did not publish does not appear."

    def fetch(self) -> List[Dict[str, Any]]:
        data = self.get(self.feed["url"], headers={"Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9"})
        try:
            return parse_feed(data, self.feed)
        except Exception as exc:  # the XML parsers raise several unrelated types, also for forbidden entities
            raise ProviderError(f"{self.name} sent a feed that cannot be read ({type(exc).__name__})") from None


FACT_CHECK_SITES = ("snopes.com", "politifact.com", "fullfact.org", "factcheck.org", "leadstories.com", "factcheck.afp.com",
                    "boomlive.in", "altnews.in", "factly.in", "chequeado.com", "correctiv.org", "africacheck.org")


class GoogleFactChecks(Provider):
    id = "google_factcheck"
    name = "Google Fact Check Tools"
    kind = "CLAIMS"
    categories = ("MISINFORMATION",)
    reliability = "B"
    interval_minutes = 360
    requests_per_minute = 30
    covers_days = 180
    coverage = ("Claims that fact-checkers marked up for search engines. It does not say where a claim circulated, "
                "so these claims alone never colour a region.")
    licence = "Google APIs terms. A free API key is required."
    homepage = "https://toolbox.google.com/factcheck/apis"
    required_env = ("GOOGLE_FACTCHECK_API_KEY",)
    optional = True

    def fetch(self) -> List[Dict[str, Any]]:
        sites = [s.strip() for s in os.environ.get("LOCALOSINT_FACTCHECK_SITES", ",".join(FACT_CHECK_SITES)).split(",") if s.strip()]
        claims: List[Dict[str, Any]] = []
        failures: List[str] = []
        for site in sites:
            query = urllib.parse.urlencode({"reviewPublisherSiteFilter": site, "maxAgeDays": int(self.covers_days), "pageSize": 100})
            try:
                # The key travels in a header, so it cannot end up in a logged address
                answer = self.get_json(f"https://factchecktools.googleapis.com/v1alpha1/claims:search?{query}",
                                       headers={"X-Goog-Api-Key": os.environ["GOOGLE_FACTCHECK_API_KEY"]})
            except ProviderError as exc:
                failures.append(str(exc))
                continue
            claims += [from_google(c) for c in answer.get("claims") or [] if c.get("text")]
        if failures and len(failures) == len(sites):
            raise ProviderError(failures[0])
        return claims


def covers_from(provider: Provider, now: datetime.datetime) -> datetime.datetime:
    return now - datetime.timedelta(days=provider.covers_days)
