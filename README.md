# Roman WFI discovery pipeline

Searching the public Nancy Grace Roman Space Telescope data
(`s3://stpubdata/roman/public/`, no account needed) for moving objects, variable
sources, and other things worth a human look. Built to be driven by Claude Code;
the rules it works by are in [`CLAUDE.md`](CLAUDE.md).

Latest run: [`reports/2026-12-10.md`](reports/2026-12-10.md).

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

Example:

```bash
export ROMAN_SCRATCH=/tmp/roman_scratch
python -I pipeline/movers.py --keys-file work/keys_1049_t2_wfi04.txt --out candidates/movers_1049_t2_wfi04_l4.parquet
python -I pipeline/known_ssos.py --keys-file work/keys_1049_t2_wfi04.txt --out candidates/known_ssos_1049_t2_wfi04.parquet
```

## Layout

```
CLAUDE.md          goals, false-positive checklist, data facts, lessons
data/programs.csv  per-program summary of the bucket
work/keys_*.txt    the exact S3 keys each run used
candidates/        tracks, orphans, known-object checks (parquet)
reports/           one markdown report per run + figures
```

Data credit: Roman data from MAST/STScI (AURA, NASA contract NAS5-26555).
