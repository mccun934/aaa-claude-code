# Run report: 2026-12-10, near-ecliptic movers scan

**Goal:** run the moving-object search from the pilot over every repeat-visit
program near the ecliptic, on all 18 detectors, and measure how many of the
resulting tracks are real.

**Bottom line:** 15,156 exposures from 5 programs produced **1,691 candidate
moving objects** with no SkyBoT match. **283 of them are tier A**: they pass the
cuts that keep 95% of known asteroids. The time-shuffled null test predicts
about 57 false tracks among the ~710 tier-A tracks behind them (8%). Most of that
false-alarm budget is in program 1083.

> **Update 2026-12-13:** after a trail-consistency cut, tier A is 216 objects, and
> the JPL known-object check has been run. See [2026-12-13](2026-12-13.md).

Visual review of 15 cutout sets:

- 9 look like real compact sources moving across the sky.
- 1 is plausible but marginal.
- 2 are artefacts (now `rejected`).
- 3 look clean one by one, but belong to a cluster of 4 tier-A objects from a
  single visit that is more likely a systematic (flagged).

Nothing here is confirmed. Every object still needs an MPC check and human review.

## 1. Data processed

| Program | Field | Exposures | Groups¹ | Median neighbour distance (px) | Known asteroids on field² |
|---|---|---|---|---|---|
| 1020 | CAR-168 Backgrounds | 6,552 | 576 | 3.1 | 1,664 |
| 1049 | COSMOS (RAPID CAR-198) | 864 | 108 | 3.6 | 325 |
| 1053 | High-extinction guiding field | 1,044 | 126 | **0.8** | 41 |
| 1083 | CAR-916.5 | 3,888 | 396 | 2.5 | 366 |
| 1093 | Bright spectrophotometric standards | 2,808 | 144 | 4.2 | 78 |
| 1086 | HLWAS tiling checkout | 1,728 | 0 | — | — |
| 1052 | Bright standards (defocus) | — | — | — | — |

¹ A group is ≥ 4 exposures of the same detector and pointing within 2 h, split
at 20 exposures (`pipeline/scan.py`).
² Summed over groups, so an asteroid seen in several groups counts more than once.

- **Inputs:** official L4 catalogs only (~6 MB each, streamed and deleted).
  Pixels were downloaded only for cutouts, 12 epochs per object.
- **1086** is a tiling in which no field is revisited, so there is nothing to link.
- **1052** has no L4 catalogs.
- **Run time:** scan 75 min (4 CPU) plus 1049 earlier; 0 group errors.
- **SkyBoT:** 2 of 1,350 queries failed (both in 1020) and are flagged in the evidence.

## 2. Calibration

### Known-asteroid recovery

SkyBoT positions are corrected for Roman's parallax.

| Program | Predicted points | Recovered | Rate |
|---|---|---|---|
| 1049 | 1,118 | 947 | 85% |
| 1083 | 5,661 | 4,058 | 72% |
| 1053 | 348 | 194 | 56% |
| 1093 | 1,490 | 713 | 48% |
| 1020 | 7,994 | 2,363 | 30% |

"Predicted" includes objects below our detection limit, so the low 1020 rate
mostly reflects faint predictions, not missed detections.

### False alarms

Each group was re-linked 5 times with exposure times shuffled. That was done for
every 4th group, and for every group in 1049. Counts are ≥ 4-point unknown
tracks, scaled to the full scan (`pipeline/nullrate.py`).

| Program | Real ≥4-pt | Null ≥4-pt | Real, rms ≤ 0.08″ | Null, rms ≤ 0.08″ | **Real tier A** | **Null tier A** | Tier-A purity |
|---|---|---|---|---|---|---|---|
| 1049³ | 83 | 19.0 | 71 | 4.2 | 67 | 1.6 | 0.98 |
| 1020 | 573 | 138 | 341 | 46 | 228 | 8.0 | 0.96 |
| 1083 | 901 | 182 | 447 | 82 | 396 | 38.4 | 0.90 |
| 1053 | 658 | 447 | 78 | 56 | 7 | 1.6 | 0.78 |
| 1093 | 291 | 129 | 36 | 21 | 12 | 7.2 | **0.40** |

³ Full null test on all 108 groups (`candidates/scan_1049_fullnull`).

- **Units:** these counts are tracks. One object seen in several groups gives
  several tracks, so the object counts below are smaller.
- **Tier A** means all of:
  - ≥ 4 points;
  - magnitudes consistent within each filter (std ≤ 0.3);
  - line-fit rms ≤ 0.08″;
  - motion inside the program's known-asteroid envelope (central 95% of known
    position angles + 10°, rates 0.7–1.3× the 2.5–97.5% range);
  - not on a fixed detector pixel.
- **1053** is too crowded (median neighbour 0.8 px) for catalog-based search,
  as in the Bulge. Its 651 tier-B objects are almost all chance alignments.
- **1093** tier A is not trustworthy (purity 0.40). See section 4.

## 3. Candidates

`candidates/candidates.parquet`; one `candidates/RWC-*/evidence.json` per object.

| Program | Tier A | Tier B | Rejected (same pixel, or visual) |
|---|---|---|---|
| 1020 | 150 | 302 | 4 |
| 1049 | 59 | 13 | 0 |
| 1083 | 61 | 161 | 0 |
| 1053 | 5 | 633 | 20 |
| 1093 | 6 | 205 | 72 |
| **Total** | **281** | **1,314** | **96** |

The 283 tier-A objects quoted above include the 2 that visual review rejected.

1083 stands out: the same faint objects are re-detected over about 14 h. For example:

- RWC-1083-0002: 96 detections in 3 filters over 13.8 h. A single quadratic path
  fits all of them with 0.04″ rms.
- RWC-1083-0055: 100 detections.
- RWC-1083-0023: 104 detections.

Long arcs like these are the strongest candidates in the set. Arcs of 14 h may
be enough for a preliminary orbit.

> **Update 2026-12-13:** they are not. Tested on known asteroids, single-night
> arcs give biased distances, and tier A now also requires trail-consistent
> FWHM (216 objects). See [2026-12-13](2026-12-13.md).

## 4. Visual review of the cutouts

Each cutout set shows 12 epochs, 64×64 px, centred on the predicted position.

| ID | Rate (″/h), PA | Points | Mag (AB) | Verdict |
|---|---|---|---|---|
| RWC-1049-0070, -0067, -0008 | 13–15, 123–143 | 8 | 23.8–24.8 | Compact source in every epoch, 2 filters |
| RWC-1020-0224 | 8.5, 3 | 28 | 25.3 | Faint compact source in all 12 epochs, 7 filters. Tier B: PA is outside the envelope |
| RWC-1020-0346 | 3.4, 75 | 27 | 24.9 | Clean source, 7 filters |
| RWC-1020-0441 | 5.8, 356 | 26 | 24.3 | Clean source; background stars drift past it. Tier B (PA) |
| RWC-1083-0023, -0055 | 4–10, 90–128 | 100–104 | 25.3–25.7 | Clean faint source over 14 h |
| RWC-1083-0076 | 5.9, 74 | 99 | 25.8 | Plausible but marginal: barely visible in a few epochs (SNR 6–8); field has nebulosity streaks |
| RWC-1053-0070 | 28, 97 | 5 | 24.3 | Plausible |
| RWC-1053-0065 | 58, 89 | 4 | 22.3 | **Rejected:** on diffraction spikes and nebulosity |
| RWC-1053-0504 | 30, 119 | 4 | 22.4 | **Rejected:** bright-star halo and spike |
| RWC-1093-0128, -0135, -0218, -0245 | 17–36, 103–123 | 13–28 | 22.6–22.7 | **Suspected systematic** (below) |

**The 1093 cluster.** All four objects:

- are in the same visit (`0109301001001006001`), at the same time, on four different detectors;
- have the same magnitude (22.65 ± 0.03);
- are unusually sharp (FWHM 0.22″ vs 0.30″ for the other candidates);
- move in similar directions.

Four uncatalogued asteroids this bright at once is implausible. Something in this
visit, such as a WCS or drift problem, or a ghost, is the more likely cause.
They stay `new` with a review note until that is checked.

## 5. Caveats and open questions

1. **MPC check pending.** SkyBoT covers the MPC orbit catalogue, but it may lack
   objects catalogued very recently. Run MPChecker (or `mpc_checker` via the MPC
   API) on the tier-A list before calling anything unknown.
2. **Same object, different IDs.** Objects are merged only within 6 h. The same
   asteroid seen on different days, or on two detectors, still gets two IDs.
   Orbit-based linking is next.
3. **Retrograde and stationary-point motion.** The motion envelope is built from
   known asteroids, so unusual movers (possible TNOs, NEOs) land in tier B.
   RWC-1020-0224 and RWC-1020-0441 are examples worth a look.
4. **The 1093 systematic** needs a WCS check of that visit.
5. **Crowded fields (1053, Bulge)** need difference imaging.

## 6. Next steps

1. **Human review** of the tier-A cutouts. Make cutouts for every tier-A object;
   about 2.5 GB of downloads each.
2. **MPC cross-check** of all tier-A objects.
3. **Fit orbits** (e.g. `find_orb`) to the long 1083 arcs. Link objects across
   days and detectors.
4. **WCS check** of 1093 visit `0109301001001006001`.

## Provenance

- Roman data: MAST/STScI, operated by AURA under NASA contract NAS5-26555.
- Known-object ephemerides: IMCCE SkyBoT.
- Scan outputs: `candidates/scan/` (groups, tracks ≥ 4 points, known recoveries,
  null tracks). The full track table (116 MB) is kept local only.
- S3 keys for every detection: `evidence.json` → `points[].cat_key`.
