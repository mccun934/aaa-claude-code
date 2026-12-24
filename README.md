# Roman WFI discovery pipeline

Searching the public Nancy Grace Roman Space Telescope data
(`s3://stpubdata/roman/public/`, no account needed) for moving objects, variable
sources, and other things worth a human look. Built to be driven by Claude Code;
the rules it works by are in [`CLAUDE.md`](CLAUDE.md).

Reports: [`reports/index.html`](reports/index.html), one page with a plain-language summary, the candidate pictures and the full technical reports. Download it and open it in a browser; GitHub shows only the source.

## Setup

```bash
pip install -r requirements.txt
```

## Pipeline

| Script | What it does |
|---|---|
| `pipeline/inventory.py` | Lists the whole bucket into `data/manifest.parquet` (~20 min; not committed, 106 MB) |
| `pipeline/l4cat.py` | Loads STScI's official per-exposure L4 catalogs (default input) |
| `pipeline/extract.py` | Our own source extraction from L2 `cal.asdf` pixels |
| `pipeline/fetch.py` | Streams an L2 image, extracts it, deletes the image |
| `pipeline/crossmatch.py` | Gaia DR3 cross-match with proper-motion propagation |
| `pipeline/movers.py` | Moving-object search with a time-shuffled false-alarm test |
| `pipeline/known_ssos.py` | Known asteroids (SkyBoT) predicted from Roman's position; recovery check |
| `pipeline/exposures.py` | Per-exposure metadata (times, filter, footprint, spacecraft position) from L2 `wcs.asdf` into `data/exposures.parquet` |
| `pipeline/scan.py` | Program-wide movers scan: groups repeat exposures per detector, links orphans, null test, known-object recovery (resumable) |
| `pipeline/vet.py` | Merges tracks into candidate objects, assigns `RWC-<program>-<seq>` IDs and tiers, writes `evidence.json` + cutouts |
| `pipeline/nullrate.py` | False-alarm calibration: real vs time-shuffled tracks per program after the tier-A cuts |
| `pipeline/mpccheck.py` | Independent known-object check: JPL `sb_ident` queried from Roman's own position (one query per scan group) |
| `pipeline/orbitfit.py` | Short-arc statistical ranging. **Calibrated negative for single-night arcs**: see its docstring |
| `pipeline/wideview.py` | Wide-field pictures of one candidate (whole detector photo + star-locked frames) into `reports/wide/<id>/` |
| `pipeline/build_reports.py` | Builds `reports/index.html` from `reports/parts/`, `reports/review.json` and the cutouts |

Example:

```bash
export ROMAN_SCRATCH=/tmp/roman_scratch
python -I pipeline/movers.py --keys-file work/keys_1049_t2_wfi04.txt --out candidates/movers_1049_t2_wfi04_l4.parquet
python -I pipeline/known_ssos.py --keys-file work/keys_1049_t2_wfi04.txt --out candidates/known_ssos_1049_t2_wfi04.parquet

# whole programs
python -I pipeline/exposures.py 1049 1083
python -I pipeline/scan.py --programs 1049 1083
python -I pipeline/vet.py --scan-dir candidates/scan --cutouts 3
python -I pipeline/nullrate.py --scan-dir candidates/scan
python -I pipeline/mpccheck.py --tier A
```

## Layout

```
CLAUDE.md          goals, false-positive checklist, data facts, lessons
data/programs.csv  per-program summary of the bucket
work/keys_*.txt    the exact S3 keys each run used
candidates/        candidates.parquet, RWC-*/ (evidence.json, cutouts.png), scan/ (groups, tracks, known, nulls)
reports/           index.html (all reports, built), parts/ (its sources), review.json, figures/
```

Data credit: Roman data from MAST/STScI (AURA, NASA contract NAS5-26555).
