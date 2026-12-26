# Architecture

One Python process, one SQLite file, one page without a build step.

```text
Provider adapters     backend/intel/providers/    one class per source: fetch, parse
  Validation          model.py                    one event record, bad records are rejected one by one
  Deduplication       store.py                    stable ids, repeated readings change nothing
  Attribution         geography.py                country, state, district from the bundled boundaries
  Evidence            store.py, news.py           original source of every report
  Aggregation         scoring.py, claims.py       pure functions of (events, moment)
  Storage             migrations.py, SQLite       R*Tree for place, indexes for time
  API                 backend/routers/intel.py    /api/v1/intel
  Page                frontend/assets/            one scene, drawn as a map or a globe
```

## Server

- `pipeline.py` runs each source on its own schedule in a worker thread. A failing source backs off (doubling, at most 4 hours) and does
  not touch the others. `Retry-After` is respected.
- `store.py` keeps every revision of an event with the time at which it became known. That is what makes the replay honest.
- `service.py` answers questions: areas, one area, comparison, timeline, briefing. Results are cached until new data arrives.
- `sample.py` builds an invented dataset in a separate temporary database, only when it is asked for.
- `personal.py` holds watchlists, alerts and saved items.
- `migrations.py` runs numbered migrations, each in one transaction. They only add tables and indexes. Existing records are not touched.

The older parts (lookups, cases, entity resolution, image analysis, sweeps) are described in the README. Their endpoints are unchanged.

## Page

| File | Role |
|---|---|
| `store.js` | The one state: period, filters, layers, moment, selection. Everything else listens to it |
| `api.js`, `load.js` | Reading data. A newer question cancels the older one with the same key, so an old answer can never replace a new one |
| `globe_map.js` | The scene: what is visible, selected, hovered |
| `paint.js`, `circles.js`, `marks.js`, `style.js` | Drawing of borders, activity circles, labels and markers on a canvas |
| `map2d.js`, `globe3d.js` | Two cameras on the same scene. The map uses Leaflet, the globe paints areas into the texture of the sphere |
| `inspector.js`, `panels.js`, `timeline_4d.js`, `dialogs.js`, `commands.js` | The parts around the map |

**Why canvas.** The former page created one element per asset. Ten thousand elements cannot be moved at a useful speed. Now a marker is a stamped
picture. The map is drawn larger than the window, so that moving it costs nothing until its edge comes near. The globe draws only
the part of the world in sight into its texture, at the resolution of the screen, and rests when nothing moves.

**Text from outside** only reaches the page through the `html` template function in `html.js`, which escapes every value.

**No code from outside.** Libraries, the typeface and the boundaries are part of the repository, and the Content-Security-Policy allows
scripts and data only from the server itself. Map tiles are the one exception. They are off by default and blocked in offline mode.

## Performance

`scripts/benchmark/` runs one identical scenario against any version. Results are in [BENCHMARKS.md](BENCHMARKS.md).
