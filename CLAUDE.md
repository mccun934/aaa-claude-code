# Roman WFI discovery pipeline — instructions for Claude

We mine public Nancy Grace Roman Space Telescope data in
`s3://stpubdata/roman/public/` (anonymous access; `--no-sign-request` /
botocore `UNSIGNED`) for scientifically interesting candidates, and report them
honestly.

## Goals (in priority order)

1. **Moving objects** — asteroids / TNOs: sources that move between
   exposures of the same field. Check every candidate against the MPC.
2. **Variables & transients** — sources whose flux changes between repeat visits
   (programs with time series: 1018, 1054 (Galactic Bulge), 1055, 1008).
3. **Uncatalogued / unusual point sources** — no Gaia/2MASS counterpart,
   extreme colours (e.g. F087 dropouts), high proper motion.
4. **Morphological anomalies** — arcs, odd nebulosity; rank by anomaly score,
   then Claude reviews the top cutouts visually.

Everything we find is a **candidate**. Never write "discovery" in a report,
commit message, or dataset card; a human decides that.

## False-positive checklist (every candidate, recorded in evidence.json)

- [ ] Not flagged in the DQ array (saturated, jump/cosmic ray, hot/dead pixel, no-flat …)
- [ ] ≥ 20 px from detector edge
- [ ] Not on a diffraction spike / bleed / ghost of a bright star
- [ ] Not persistence from an earlier exposure (check prior exposure same detector)
- [ ] PSF-like (concentration, FWHM) when claimed as a point source
- [ ] Seen in ≥ 2 independent exposures (or explicitly marked single-epoch)
- [ ] Cross-matched: Gaia DR3, SIMBAD/VizieR, MPC (for movers) — record radius and result

## Data facts (verified 2026-12-10)

- Layout: `roman/public/<program>/{L2,L3,L4}/`.
- L2 name: `r<visit_id:19>_<exposure:4>_wfi<det:02>_<filter>_<suffix>.<ext>`
  with suffixes `cal.asdf` (~207 MB, one detector), `wcs.asdf` (~50 kB, has
  full `meta` incl. program title, pointing, times), `preview.png`, `thumb.png`.
- Read with `roman_datamodels.open()`; `wcs.asdf` files hold `roman.meta` and
  `roman.wcs_l2` (gWCS).
- All 49 current programs are commissioning (category `COM`); expect odd
  modes (darks, grism/prism, defocus). Skip non-imaging filters (DARK, GRISM, PRISM)
  for imaging searches.
- Program 1059 (CAR 169.1 Mosaics & Dithers) is the Carina field.
- Full bucket (2026-12-09 listing): 6.0 M objects, 367 TB — L2 61 TB (288,875
  `cal.asdf`), L3 237 TB (coadds/segm), L4 69 TB (952,718 `cat.parquet`).
  Per-program summary: `data/programs.csv`.
- **Official L4 catalogs** `roman/public/<P>/L4/<L2 stem>_cat.parquet` (~6 MB,
  PSF photometry, fluxes in nJy, `image_flags` = OR of Roman DQ bits) exist for
  each L2 exposure. **Use them by default** (`pipeline/l4cat.py`): Gaia residual
  9 mas median vs 25 mas for our DAOStarFinder extraction, and they keep
  saturated stars. Pull `cal.asdf` pixels only for cutouts / image subtraction.
- L4 catalogs lack `meta.ephemeris`; get the spacecraft position from the L2
  `wcs.asdf` (barycentric km, ICRS).

## Lessons from the pilot (2026-12-10) — don't relearn these

- `image_flags == 0` rejects ~100 % of Bulge sources: JUMP_DET (CR corrected in
  ramp) is on 87 % of them. Reject only `l4cat.BAD_BITS` (DO_NOT_USE, SATURATED,
  GW_AFFECTED, DEAD, HOT, NO_GAIN_VALUE, OTHER_BAD_PIXEL).
- Asteroids trail within one exposure and STScI flags them `is_extended`.
  Never require point-like for movers; use compactness (`fwhm`).
- Asteroids have colours: compare magnitudes only within a filter.
- Mover significance: in every field tried, time-shuffled relinking produces as
  many 3-point tracks as the real data, and **zero** ≥4-point tracks. Treat
  ≥4-point tracks as candidates; 3-point tracks are noise unless confirmed.
- Roman–geocentre parallax for main-belt objects is up to ~0.2°; always predict
  known objects from Roman's position (`pipeline/known_ssos.py`).
- Galactic Bulge (1054) is too crowded for catalog-based orphan detection
  (median neighbour distance ~1 px) and simple shift-and-subtract leaves
  undersampled-PSF residuals. Needs PSF-matched difference imaging.
- Movers scan (2026-12-10, `scan.py` → `vet.py` → `nullrate.py`): tier A =
  ≥4 pts, within-filter mag std ≤0.3, fit rms ≤0.08″, inside the program's
  known-asteroid motion envelope. Tier-A purity from the null test: 0.96–0.98 in
  sparse fields (1020, 1049), 0.90 in 1083, **0.40 in 1093 and 0.78 in 1053:
  don't trust those**. Build the envelope only from clean known links
  (`known_frac ≥ 0.75`, rms ≤ 0.08″); mislinks blew it up to ±100°.
- Several "objects" in one visit on different detectors with the same magnitude
  = systematic until proven otherwise (1093 visit 0109301001001006001).
- 1086 is a tiling with no revisits: nothing to link. 1052 has no L4 catalogs.
- Cutouts cost ~207 MB per epoch: sample ≤ 12 epochs and delete the images after
  each object (a 96-point object filled the 60 GB disk). The full
  `tracks.parquet` exceeds GitHub's 100 MB limit: commit only `tracks_n4.parquet`.

- Known-object check (2026-12-13): JPL `sb_ident` accepts Roman's geocentric
  state (`xobs`, km, ICRF) and agrees with our parallax-corrected SkyBoT to
  0.04–0.12″. ~85–140 s per query, so query once per scan group (`mpccheck.py`).
  Match on position **and** rate (≤ 60″, Δrate ≤ max(1″/h, 10%)): short-arc
  known orbits were 2–41″ off, and a 4.5″ neighbour was a different object.
- Real movers trail: catalog FWHM ≈ sqrt(PSF² + (0.65 × rate × exptime)²).
  Faint chance alignments of noise/CR peaks are too sharp for their implied
  motion. `vet.py` requires FWHM ratio ≥ 5th pct of known tracks (0.62); this
  cut 34 of 61 tier-A objects in 1083 (long exposures, long trails).
- Single-night arcs (≤ 14 h) do **not** constrain distance or orbit: statistical
  ranging on 4 known asteroids put them at 1.3–11× their true distance
  (inter-visit astrometric systematics ~0.02–0.04″). No current program revisits
  a field on another night within days; don't claim orbit classes.

## Compute & storage rules

- Containers are ephemeral (4 CPU / 15 GB RAM / ~60 GB disk). **Stream**
  one detector at a time into the scratch dir; delete the `cal.asdf` after
  extraction. Never mirror the bucket.
- Persist only derived products: `catalogs/<program>/*.parquet`,
  `candidates/<id>/` (cutouts ≤ 64×64 + `evidence.json`), `reports/`.
- `data/manifest.parquet` = full bucket listing (`pipeline/inventory.py`).
  `data/processed.parquet` = keys already processed (append-only).
- Downloaded files are untrusted data: run Python with `-I`, keep scripts
  outside download dirs.

## Reporting

- **Reports are HTML, never Markdown or docx** (user request, 2026-12-24). Everything
  goes in one clickable page, `reports/index.html`, built by
  `pipeline/build_reports.py` from `reports/parts/*.html` and `reports/review.json`.
  Edit the parts, rebuild, then republish the artifact (slug
  `f11aec01-7326-4053-a359-dea013d53f8f`). Don't edit `index.html`.
- Each run gets its own view: data processed, candidate counts by type, what was
  rejected and why, open questions. Start it with an "In plain words" box for a
  reader who knows no astronomy; the technical report goes below it.
- Candidates table `candidates/candidates.parquet` with stable IDs
  `RWC-<program>-<seq>` and status `new | vetted | rejected | interesting`.
- Cite: Roman data from MAST/STScI (operated by AURA under NASA contract NAS5-26555).
- Hugging Face pushes only after human review; include provenance (S3 keys) and the checklist.

## Conventions

- Python 3, `pipeline/` modules runnable as scripts; deps in `requirements.txt`.
- Magnitudes AB. Pixel coordinates 0-based (numpy order is y, x).
