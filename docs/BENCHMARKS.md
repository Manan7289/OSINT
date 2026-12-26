# Benchmarks

The same scenario ran against commit `ac87255` (before) and the redesign (after): a new database with the same generated tracks, a window of
1440 × 900, the same clicks and movements. Each value is one run of the script, in which the server is asked repeatedly and the median is taken.

Machine: 4 cores at 2.1 GHz, 16 GB, headless Chromium **without a graphics card**. Everything, including WebGL, was drawn by the processor.
A normal computer will be faster, most of all with the globe. That has not been measured.

| Before → after | 1,000 assets | 5,000 assets | 10,000 assets |
|---|---|---|---|
| Page ready (ms) | 1,049 → 295 | 2,439 → 407 | 6,296 → 759 |
| Refresh of all assets, until drawn (ms) | 362 → 33.1 | 2,304 → 33.3 | 8,684 → 33.4 |
| Switching a layer, until drawn (ms) | 280 → 33.4 | 1,308 → 33.3 | 8,796 → 33.2 |
| Moving the map (frames/s) | 6.1 → 60 | 1.3 → 60 | 0.3 → 60 |
| Moving the map, 95th percentile of a frame (ms) | 297 → 16.9 | 1,225 → 16.8 | 5,436 → 16.9 |
| Zooming the map (frames/s) | 12.2 → 57.3 | 1.2 → 57.3 | 0.6 → 56.5 |
| Elements in the page | 2,822 → 1,121 | 12,492 → 1,141 | 24,610 → 1,156 |
| Script memory, map (MB) | 48 → 5.7 | 60 → 8.2 | 74.6 → 11.2 |
| First switch to the globe (ms) | 2,580 → 848 | 1,708 → 795 | 15,718 → 857 |
| Turning globe (frames/s) | 8.5 → 28.8 | 6.2 → 29.4 | 3.1 → 34.4 |
| Draw calls of the globe | 1,003 → 2 | 5,003 → 2 | 10,003 → 2 |
| Script memory, globe (MB) | 50.3 → 47.4 | 67.3 → 49.9 | 96.5 → 52.9 |
| Server start (ms) | 1,502 → 750 | 653 → 716 | 628 → 713 |
| Latest positions, median (ms) | 46.5 → 24.9 | 230 → 100 | 531 → 199 |
| Latest positions, 95th percentile (ms) | 55.7 → 29 | 313 → 144 | 701 → 248 |
| Replayed positions, median (ms) | 45 → 20.1 | 218 → 94.8 | 242 → 112 |
| Neighbours of an asset, median (ms) | 13.4 → 14.4 | 55.3 → 55.2 | 108 → 116 |
| Requests to other hosts at start | 33 → 0 | 33 → 0 | 33 → 0 |

## How to read this

- **The map** moves at 60 frames per second in this scenario, because it is drawn on a canvas larger than the window and only redrawn near its edge.
  Assets are grouped when zoomed out. With grouping switched off, 10,000 assets still move at 58.4 frames per second, zoom at 52.1 and refresh in 87.6 ms.
- **The globe** does not reach 60 frames per second without a graphics card: 34.4 with grouping, 17.6 without. It rests while nothing moves.
- **Server:** the search for neighbours was not changed, so its small differences are noise. The answer with all positions is about 3 % larger, because it now carries the state of each record.
- The former page only ever asked for the newest 5,000 positions. The script raises that limit, so that both versions show the same number. The replay stops at 5,000 in both.
- In the "before" runs, libraries came from a local copy instead of unpkg.com. Over a real connection the page started later than shown.
- Only tracked assets are measured, because the former page had no events of the new kind.

## Repeat it

```bash
node scripts/benchmark/bench.mjs --repo . --out after.json
```

`--repo` takes the folder of any checkout. For old versions that load libraries from unpkg.com, `--vendor` takes a folder with copies of the packages.
