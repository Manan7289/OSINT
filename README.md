# LocalOSINT

LocalOSINT is a self-hosted workstation for open-source intelligence work. It collects public
records about domains, addresses, companies and vulnerabilities, links them into a graph where
every relationship points back to its evidence, and shows aircraft, vessels, satellites and
natural hazards on a map. It runs as one Python process with an SQLite database on your own machine.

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

**Map**
- 2D map and 3D globe with aircraft (OpenSky, ADSB.lol), vessels (Digitraffic), satellites (CelesTrak
  elements propagated with SGP4), hazards (USGS, NASA EONET) and traffic cameras (Caltrans).
- Matching of vessels and aircraft against the OFAC SDN list.
- Scheduled sweeps every 15 minutes that report what changed: sanctions matches, emergency squawks,
  geofence entries, reporting gaps and an overall escalation score.
- Replay of stored positions, and proximity search around an asset.
- Alerts in the browser over server-sent events, and optionally through Telegram or Discord.

**Images**
- EXIF and GPS extraction, perceptual hashes and detection of C2PA markers.
- Face detection with automatic blurring.
- Comparison of one face against a gallery of people whose consent has been recorded.

When a live feed cannot be reached, its layer falls back to bundled sample data labelled
`OFFLINE_BOOTSTRAP` on the map and `[Sample data]` in sweep results. A few sample cameras are
always listed next to the live ones, with the same label.

## Stack

Python 3.10+, FastAPI, SQLite (WAL, FTS5, R*Tree), httpx, NumPy, OpenCV with the YuNet and SFace ONNX
models, Pillow, sgp4 and cryptography. The frontend is plain JavaScript with Leaflet, Globe.gl,
Cytoscape, marked and DOMPurify. There is no build step.

## Architecture

```text
Browser (frontend/)
   |  REST and server-sent events
FastAPI (backend/main.py), behind a Host, Origin and body-size check
   |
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
The face models are included in the repository (37 MB). The browser loads the map libraries from
unpkg.com and map tiles from their providers.

Configuration is optional: copy `.env.example` to `.env`. The main settings are

| Variable | Default | Purpose |
|---|---|---|
| `LOCALOSINT_HOST`, `LOCALOSINT_PORT` | `127.0.0.1`, `8000` | Address to listen on |
| `LOCALOSINT_DATA_DIR` | `./data` | Database and vault key location |
| `LOCALOSINT_SECRET_KEY` | none | Encrypts stored API keys. Without it a random key file is created |
| `LOCALOSINT_ALLOWED_HOSTS` | none | Extra host names the server may be reached under |
| `LOCALOSINT_TRACK_RETENTION_DAYS` | `0` | Days of positions to keep. 0 keeps everything |
| `OFFLINE_MODE` | `false` | Never contact outside services |

## Usage

The first start creates a small demonstration case. Pick a case at the top right, search it, and select
a result or a map marker to inspect it. The left panel switches layers, starts a sweep and lists
changes. "Draw Geofence" adds a watch zone and "Visual Studio" analyses an image. New cases and
lookups are started through the API.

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
scripts/        PowerShell install, start and stop scripts
docs/           planning documents from earlier versions; not a description of the current code
run.py          starts the server
```

## Testing

```bash
python -m pytest
```

The suite needs no network access. It covers storage, connectors against canned responses, the SSRF
guard, feed parsing, sweeps, API validation, exports, and the blur and consent rules. A syntax check
of the frontend scripts runs if Node.js is installed. Live services and browser behaviour are not
covered by automated tests.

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
- In the inspector, the confidence bars for map assets are placeholders, and merges can only be undone through the API.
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
come from the OpenCV Zoo and have their own licences.
