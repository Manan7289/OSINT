# LocalOSINT

LocalOSINT is a self-hosted workstation for open-source intelligence work. It collects public
records about domains, addresses, companies and vulnerabilities, links them into a graph where
every relationship points back to its evidence, and shows what public sources report from around the
world on a map: conflicts, protests, disasters, outages, outbreaks, aircraft, ships and satellites. It
runs as one Python process with an SQLite database on your own machine.

![World view with invented sample data](docs/images/map.png)

## The problem

Open-source research usually means copying results between many websites, and the link between a
conclusion and its source gets lost on the way. LocalOSINT stores the raw response of each lookup,
records which claims came from it, and keeps confidence, contradictions and merges reviewable.
Case data stays on your computer; only the lookups themselves leave it.

## Features

**Investigation**
- Lookups against ten sources: DNS over HTTPS, RDAP, crt.sh, RIPEstat, Shodan InternetDB, CISA KEV,
  FIRST EPSS, GLEIF, Nominatim and, switched off by default, the target's own web page.
- Bounded pivoting: a collection can follow in-scope hosts and addresses it discovers.
- Text, PDF, DOCX and image analysis that extracts domains, addresses, hashes, CVEs, wallets and metadata.
- Entity resolution with Fellegi-Sunter match scores, and merges that can be undone.
- Subjective-logic confidence scores, contradiction flags and a hash-chained audit log.
- Graph metrics: communities, PageRank, likely links and anomaly scores.
- Keyword and vector search combined with reciprocal rank fusion. The vectors are hashed words and
  letter groups, so they catch partial names, not meaning. No language model is involved: answers and
  reports are assembled from stored claims and cite their evidence.
- Export as JSON, CSV, STIX 2.1, PROV-style JSON and FollowTheMoney-style JSON lines.

**World view**
- Ten categories of events on a flat map and a globe that always show the same data. Colour is the category,
  strength the activity, texture the confidence. One event is a point, several close together a circle. No country is filled.
- Click a country or state for a summary, trends, events, evidence, contradictions, gaps and a
  comparison with earlier periods. Compare several areas side by side.
- Every event lists its sources. Copies of one agency text count as one source.
- News from public feeds, joined into stories, with changed headlines kept.
- Fact-checked claims with the verdict and link of each publisher, and a cautious measure of unusual
  misinformation that says "insufficient evidence" when that is the case.
- Replay that shows only what was known at that moment.
- Watchlists with alerts, bookmarks, notes, saved filters and layouts, a daily briefing, and export as
  PDF, CSV, JSON and GeoJSON.
- A panel with the state, age and limits of every source. Missing data is shown as missing.

How the numbers come about is in [docs/METHODOLOGY.md](docs/METHODOLOGY.md), the sources and their
limits in [docs/PROVIDERS.md](docs/PROVIDERS.md).

**Tracked assets**
- Aircraft (OpenSky, ADSB.lol), vessels (Digitraffic), satellites (CelesTrak elements propagated with
  SGP4) and traffic cameras (Caltrans), with their track, neighbours and case links in the inspector.
- Matching of vessels and aircraft against the OFAC SDN list.
- Scheduled sweeps every 15 minutes that report what changed: sanctions matches, emergency squawks,
  entries into watch zones, reporting gaps and a score of how much changed.
- Alerts in the browser over server-sent events, and optionally through Telegram or Discord.

**Images**
- EXIF and GPS extraction, perceptual hashes and detection of C2PA markers.
- Face detection with automatic blurring.
- Comparison of one face against a gallery of people whose consent has been recorded.

Sample data is separate. It appears only after "Show sample data" in the menu, under a banner, and never
counts in live figures, scores or alerts. The API marks bundled assets as `OFFLINE_BOOTSTRAP`.

## Stack

Python 3.10+, FastAPI, SQLite (WAL, FTS5, R*Tree), httpx, NumPy, OpenCV with the YuNet and SFace ONNX
models, Pillow, sgp4, ReportLab and cryptography. The page is plain JavaScript modules with Leaflet, Globe.gl,
Cytoscape, marked and DOMPurify, all bundled. There is no build step.

## Architecture

```text
Browser (frontend/)
   |  REST and server-sent events
FastAPI (backend/main.py), behind a Host, Origin and body-size check
   |
   |-- intel/        events, news, claims: sources, scoring, storage, replay
   |-- collectors/   lookups, live feeds, sanctions list, sweeps
   |-- nlp/          observable extraction and file forensics
   |-- visual/       face detection, blurring, consent-gated comparison
   |-- ai/           search and evidence-based reports
   |-- alerts/       event stream, Telegram, Discord
   |
   +-- core/         SQLite storage, entity resolution, confidence, graph, orbits, key vault
```

Lookups run asynchronously. Blocking work such as feeds, image analysis and SQLite-heavy sweeps runs
in worker threads. Outbound lookups pass a rate limiter, a circuit breaker and an SSRF guard.
More in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Setup

```bash
git clone https://github.com/Manan7289/OSINT.git
cd OSINT
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python run.py
```

Then open http://127.0.0.1:8000. On Windows, `install.bat` and `start.bat` do the same.
The face models, map libraries and boundaries are included in the repository. The page loads nothing from
the internet, unless you choose a street or satellite background in the settings.

Most sources need no key. Three optional ones do: ReliefWeb, ACLED and Google Fact Check Tools. `.env.example`
says where to get the keys. An existing database is upgraded at the first start without losing records.

Configuration is optional: copy `.env.example` to `.env`. The main settings are

| Variable | Default | Purpose |
|---|---|---|
| `LOCALOSINT_HOST`, `LOCALOSINT_PORT` | `127.0.0.1`, `8000` | Address to listen on |
| `LOCALOSINT_DATA_DIR` | `./data` | Database and vault key location |
| `LOCALOSINT_SECRET_KEY` | none | Encrypts stored API keys. Without it a random key file is created |
| `LOCALOSINT_ALLOWED_HOSTS` | none | Extra host names the server may be reached under |
| `LOCALOSINT_TRACK_RETENTION_DAYS` | `0` | Days of positions to keep. 0 keeps everything |
| `LOCALOSINT_INTEL_RETENTION_DAYS` | `120` | Days to keep events and articles. 0 keeps everything |
| `OFFLINE_MODE` | `false` | Never contact outside services. The page can also switch this |

## Usage

Open the menu and choose "Show sample data" to look around without any source. In live mode the first
readings take a minute or two. The Sources panel shows how far they are.

- **Left:** layers and filters, events, news, fact-checks, watchlists and zones, sweeps, sources, saved items.
- **Centre:** the map or the globe. Click an area, an event or an asset.
- **Right:** what is known about the selection, with its evidence.
- **Bottom:** activity per category over time. Drag to go back to an earlier moment, or press play.
- **Search** (Ctrl K) finds places, events, assets, case entities and every command. Press `?` for the shortcuts.

The first start also creates a small demonstration case. Pick a case at the top right to link assets to it. New
cases and lookups are started through the API.

District borders are optional: `python scripts/import_districts.py IN districts.geojson` adds them for one country.

## API examples

Interactive documentation is served at `/docs`.

```bash
curl -s http://127.0.0.1:8000/api/health
# Create a case and keep its id
WS=$(curl -s -X POST http://127.0.0.1:8000/api/workspaces \
  -H 'Content-Type: application/json' -d '{"name": "Example case"}' \
  | python -c 'import json,sys; print(json.load(sys.stdin)["id"])')

# Run the default lookups on a domain, following discoveries one step
curl -s -X POST http://127.0.0.1:8000/api/workspaces/$WS/collect \
  -H 'Content-Type: application/json' -d '{"target": "example.org", "depth": 1}'

# Extract observables from text
curl -s -X POST http://127.0.0.1:8000/api/workspaces/$WS/forensics/paste \
  -H 'Content-Type: application/json' -d '{"text": "Beacon to c2[.]example[.]com, see CVE-2024-3400"}'

# Search and export
curl -s "http://127.0.0.1:8000/api/workspaces/$WS/search?q=example&mode=hybrid"
curl -s "http://127.0.0.1:8000/api/workspaces/$WS/export?format=stix"

# Refresh the map layers and read them as GeoJSON
curl -s -X POST http://127.0.0.1:8000/api/v1/sweeps/run
curl -s "http://127.0.0.1:8000/api/v1/geospatial/layers?layers=VESSEL,AIRCRAFT"

# Areas with activity in the last week, and one country with its evidence
curl -s "http://127.0.0.1:8000/api/v1/intel/regions?hours=168"
curl -s "http://127.0.0.1:8000/api/v1/intel/regions/SD?hours=168"
curl -s "http://127.0.0.1:8000/api/v1/intel/export?format=geojson&hours=168"

# Analyse an image. Faces are blurred unless blur_bystanders is false
curl -s -X POST http://127.0.0.1:8000/api/v1/visual/analyze -F file=@photo.jpg
```

## Project structure

```text
backend/        application code (see Architecture)
frontend/       index.html and assets/
data/bootstrap/ sample data for offline use
data/models/    face detection and recognition models
tests/          pytest suite
scripts/        start scripts for Windows, benchmark, tools for boundaries
docs/           methodology, sources, architecture, benchmarks, and planning documents of earlier versions
run.py          starts the server
```

## Testing

```bash
python -m pytest
```

The suite needs no network access. It covers storage and migrations, connectors and event sources against canned
responses, scoring, replay, the SSRF guard, sweeps, API validation, exports, and the blur and consent rules. With
Node.js and Playwright installed it also checks the page in Chromium: equal filters in both views, replay, late
answers, outages, screen sizes, contrast and keyboard use. Live services are not covered by automated tests.

## Ethics and privacy

- Use it only for lawful research on public information, or with authorisation. Respect each source's terms.
- Faces are blurred by default. A caller can turn blurring off for one response, but the stored copy is always blurred.
- Face comparison needs a stated reason, exactly one face and a gallery entry with recorded consent.
  Entries expire after at most 90 days. A result that does not match never names anyone, and every comparison is audited.
- The server listens on localhost, rejects unknown host names and refuses writes from other websites.
- API keys are encrypted on disk and only shown masked.
- Lookups refuse private and internal addresses, also after redirects and DNS changes.
- The passive mode of a case blocks connectors that would contact the target itself.

## Known limitations

- There is no login. Anyone who can reach the port can use it, so do not expose it to a network.
- 18 further connectors are listed in the catalogue but not implemented. Running them reports `SKIPPED`.
- Bundled vessels, aircraft, cameras and sanctions entries are illustrative and unverified. Never rely on them.
- The event sources are tested with canned responses. See [docs/PROVIDERS.md](docs/PROVIDERS.md) for what has been read live.
- Public fact-check data rarely says where a claim spread, so the misinformation measure stays empty for most areas.
- News is matched by words within one language. Reports in different languages are not joined.
- District borders are not bundled, and activity is worked out per country and state only.
- Camera entries link to their source. Frames are not fetched.
- C2PA support only detects a marker and does not validate signatures. GNSS interference zones are a
  heuristic based on reported position accuracy.
- Community detection is a simple greedy method, not the full Leiden algorithm.
- Repeating a collection adds duplicate claims.
- The audit chain reveals edited entries, but not removal of the most recent ones.
- A passphrase in `LOCALOSINT_SECRET_KEY` is hashed without a salt, so use a long random value.
- Behind an HTTP proxy, the SSRF guard cannot pin the address the proxy connects to.
- Satellite positions depend on fresh orbital elements. The bundled ones are old.

## License

No license file has been added yet, so the code is not licensed for reuse. The bundled face models
come from the OpenCV Zoo and have their own licences. Bundled libraries are listed in
`frontend/assets/vendor/`, the typeface Atkinson Hyperlegible Next is under the SIL Open Font License, and boundaries
are from Natural Earth (public domain).
