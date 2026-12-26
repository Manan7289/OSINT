# Sources

What each source covers, what it needs and how it was checked. The Sources panel shows the current state of each one.

**How they were checked.** The adapters were built from the public documentation and are tested with hand-written answers in
`tests/test_intel_providers.py`. USGS, EONET and GDELT were also read live on 26 December 2026. The two GDACS requests were tried live on a
Windows computer on the same day, with every record readable. The other hosts could not be reached from the environment they were built in, so **a reading from the live service is still outstanding** for them. If a source changes its format, the
panel shows an error rather than an empty result.

## Events

| Source | Categories | Coverage and limits | Access | Read every | Grade | Live reading |
|---|---|---|---|---|---|---|
| [USGS](https://earthquake.usgs.gov/earthquakes/feed/) | Geological | Magnitude 4.5 and above, worldwide | Free, US public domain | 10 min | A | verified |
| [NASA EONET v3](https://eonet.gsfc.nasa.gov/docs/v3) | Fires, storms, volcanoes | Curated, not complete, listed about 5 days late | Free | 30 min | A | verified |
| [GDACS](https://www.gdacs.org/) | Disasters | Worldwide, automatic, first alerts are often revised. Two lists are read: the [100 most recent alerts of the last 4 days](https://www.gdacs.org/documents/2025/GDACS_MHEWS_guide.pdf) and the search list. If the first is full, only the time it reaches back to counts as covered | Free with attribution | 20 min | A | requests verified |
| [US National Weather Service](https://www.weather.gov/documentation/services-web-api) | Weather | United States only, severe and extreme alerts | Free, needs a User-Agent | 10 min | A | not verified |
| [GDELT 2.0](https://www.gdeltproject.org/data.html) | Conflict, unrest, politics | Read by software from world news. Places and types are often wrong, so a report only counts if a headline or another source supports it ([rule](METHODOLOGY.md#machine-read-reports)) | Free with a citation and link | 15 min | C | verified |
| [IODA](https://ioda.inetintel.cc.gatech.edu/) | Internet | Country-wide drops only. Brief drops of one signal stay unconfirmed, see [methodology](METHODOLOGY.md#internet-outages) | Free for research with attribution | 15 min | A | not verified |
| [WHO outbreak news](https://www.who.int/emergencies/disease-outbreak-news) | Health | Only outbreaks with a WHO notice | Free, non-commercial, with attribution | 6 h | A | not verified |
| [ReliefWeb](https://apidoc.reliefweb.int/) | Humanitarian | Disasters with a page by OCHA's editors, per country | **Approved application name** | 60 min | A | not verified |
| [ACLED](https://acleddata.com/api-documentation/getting-started) | Conflict, unrest | Coded by researchers, weekly | **Account**, commercial use needs a licence | 12 h | B | not verified |
| Navigation interference | Infrastructure | Worked out here from the position accuracy that aircraft report | none | 15 min | C | derived |
| Your own entries | any | What you record, each with a link to evidence | none | | as you grade it | |

## News and fact-checks

News feeds: UN News, BBC, Al Jazeera, Deutsche Welle (English, Spanish), France 24 (English, French), The Guardian, NPR, The Hindu.
Fact-check feeds: Full Fact, Snopes, PolitiFact, BOOM, Alt News. PolitiFact uses XML prefixes it does not declare. That one fault is repaired, any other broken feed is refused. The list is in `data/config/news_feeds.json`. Copy it to
`news_feeds.local.json` to change it. Only headline, summary, date and link are stored, and the rights stay with the publisher.

[Google Fact Check Tools](https://developers.google.com/fact-check/tools/api/reference/rest/v1alpha1/claims/search) needs a free API key and delivers claims
with their verdicts. Without it, claims can be imported as [ClaimReview](https://schema.org/ClaimReview) records with `POST /api/v1/intel/claims/import`.
Neither says where a claim spread. Record that by hand, with evidence, at the claim.

## Tracked assets

OpenSky and ADSB.lol (aircraft), Digitraffic (ships in Finnish waters), CelesTrak (orbits), Caltrans (cameras) and the OFAC sanctions list were part of
LocalOSINT before and are unchanged. On the same day ADSB.lol, Digitraffic and Caltrans delivered live data. OpenSky and CelesTrak did not answer, and
the sanctions list was blocked by the network.

## Keys

All keys go into `.env`, never into the browser. A source without its key is listed as "Needs a key" and is never replaced by samples.

| Source | Variables | Where to get it |
|---|---|---|
| ReliefWeb | `RELIEFWEB_APPNAME` | Request an application name through [apidoc.reliefweb.int](https://apidoc.reliefweb.int/). Required since November 2025 |
| ACLED | `ACLED_EMAIL`, `ACLED_PASSWORD` | Register at [acleddata.com](https://acleddata.com/) and accept the terms |
| Google Fact Check Tools | `GOOGLE_FACTCHECK_API_KEY` | Google Cloud console, enable "Fact Check Tools API" |

## Looked at and not used

| Source | Reason |
|---|---|
| Liveuamap, commercial risk feeds | Paid or no licence for reuse |
| NASA FIRMS | Free key. EONET and GDACS already cover large fires, so it is a candidate for later |
| Open-Meteo | Forecast values rather than events |
| Social networks | Terms, privacy, and no way to tell circulation from noise |
| Paid ship tracking for ports and straits | Paid. The sea passages show reported events nearby, not traffic |

## Adding a source

Write a class with `fetch()` and `parse()` in `backend/intel/providers/`, fill in coverage, licence and grade, and add it to the catalogue in
`providers/__init__.py`. Validation, retries, deduplication, storage and the panel come with it. `tests/test_intel_providers.py` fails if a field is missing.
