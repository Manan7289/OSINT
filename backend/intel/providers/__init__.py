"""backend/intel/providers - Every source the intelligence layer can read. See docs/PROVIDERS.md."""

from __future__ import annotations

from typing import Dict, List

from backend.intel.news import configured_feeds
from backend.intel.providers.base import Provider, ProviderError
from backend.intel.providers.feeds import GoogleFactChecks, NewsFeed
from backend.intel.providers.hazards import Gdacs, NasaEonet, UsgsEarthquakes, UsWeatherAlerts
from backend.intel.providers.human import Acled, GdeltEvents, IodaOutages, ReliefWeb, WhoOutbreaks


class DerivedInterference(Provider):
    """Filled by the sweep from aircraft reports. It makes no requests of its own."""

    id = "gps_derived"
    name = "Navigation interference (derived)"
    categories = ("INFRASTRUCTURE",)
    reliability = "C"
    kind = "DERIVED"
    coverage = "Computed from low position accuracy that aircraft report. Only where volunteers receive aircraft. A faulty receiver looks the same."
    licence = "Derived from ADS-B data"


class AnalystReports(Provider):
    id = "analyst"
    name = "Your own entries"
    categories = ("CONFLICT", "UNREST", "POLITICAL", "WEATHER", "GEOLOGICAL", "CONNECTIVITY", "ENVIRONMENT", "INFRASTRUCTURE", "HUMANITARIAN")
    reliability = "F"
    kind = "MANUAL"
    coverage = "Only what you enter, with the source you name."
    licence = "Yours"


def build_providers() -> Dict[str, Provider]:
    providers: List[Provider] = [
        UsgsEarthquakes(), NasaEonet(), Gdacs(), UsWeatherAlerts(), GdeltEvents(), Acled(), WhoOutbreaks(), ReliefWeb(),
        IodaOutages(), GoogleFactChecks(), DerivedInterference(), AnalystReports(), *(NewsFeed(f) for f in configured_feeds()),
    ]
    return {p.id: p for p in providers}


__all__ = ["Provider", "ProviderError", "build_providers"]
