"""Turn scan tracks into vetted candidate records with evidence.

Selection: tracks with n >= 4 points, within-filter mag scatter <= 0.3, and no
SkyBoT known-object match (known objects are kept as recoveries, not candidates).

For each candidate:
  * stable ID RWC-<program>-<seq> (re-runs keep IDs; keyed by group + first point)
  * checklist in candidates/<ID>/evidence.json
  * 64x64 px cutouts at every track point (from the L2 cal.asdf) -> cutouts.png
  * artifact tests: same detector pixel across dithers (hot pixel / persistence),
    DQ flags at the points, edge distance, motion consistent with known objects
    seen in the same group (asteroids in one field share similar rate/PA)
Appends/updates candidates/candidates.parquet (status 'new' unless already set).

Usage: python -I pipeline/vet.py [--no-cutouts]
"""
import argparse
import json
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fetch import BUCKET, SCRATCH, s3  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
SCAN = REPO / "candidates" / "scan"
CANDS = REPO / "candidates" / "candidates.parquet"


def load_tracks(scan_dir):
    """Full track table if present (local only, >100 MB), else the committed >=4-point subset."""
    f = scan_dir / "tracks.parquet"
    return pd.read_parquet(f if f.exists() else scan_dir / "tracks_n4.parquet")


def select(tracks):
    t = tracks.drop_duplicates(["group", "track"])
    sel = t[(t.n >= 4) & t.passes_mag & (t.known_id == "")]
    return tracks.merge(sel[["group", "track"]], on=["group", "track"])


def motion_fit(p):
    """Linear RA/Dec(t) fit of one track's points -> (t0, ra0, dec0, vra_cosd, vdec) in deg, deg/day."""
    t0 = p.mjd.mean()
    A = np.column_stack([np.ones(len(p)), p.mjd - t0])
    cd = np.cos(np.radians(p.dec.mean()))
    (ra0, vra), (dec0, vdec) = (np.linalg.lstsq(A, p.ra, rcond=None)[0], np.linalg.lstsq(A, p.dec, rcond=None)[0])
    return t0, ra0, dec0, vra * cd, vdec


def consolidate(pts, tol_arcsec=3.0):
    """Merge tracks that are the same object (split within a group, or seen on two
    detectors / tiles of one program): each track's linear motion must predict the
    other's mean position within tol_arcsec. Returns pts with an 'obj' column."""
    keys = list(pts.groupby(["group", "track"]).groups)
    fits = {k: motion_fit(pts[(pts.group == k[0]) & (pts.track == k[1])]) for k in keys}
    parent = {k: k for k in keys}

    def find(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k
    for i, a in enumerate(keys):
        for b in keys[i + 1:]:
            if a[0].split("_")[0] != b[0].split("_")[0]:
                continue  # same program only
            ta, raa, deca, vxa, vya = fits[a]
            tb, rab, decb, vxb, vyb = fits[b]
            if abs(tb - ta) * 24 > 6:
                continue
            cd = np.cos(np.radians(deca))
            px = (raa - rab) * cd + vxa * (tb - ta)
            py = (deca - decb) + vya * (tb - ta)
            if np.hypot(px, py) * 3600 <= tol_arcsec:
                parent[find(b)] = find(a)
    obj = {k: "|".join(map(str, find(k))) for k in keys}
    pts = pts.copy()
    pts["obj"] = [obj[(g, t)] for g, t in zip(pts.group, pts.track)]
    return pts


def motion_envelope(tracks):
    """Per program: rate/PA range of tracks linked to known asteroids (the real population)."""
    t = tracks.drop_duplicates(["group", "track"])
    # clean known links only: mislinks (a known object's point joined to unrelated orphans) inflate the envelope
    k = t[(t.known_id != "") & (t.n >= 4) & (t.known_frac >= 0.75) & (t.rms_arcsec <= MAX_RMS_A)].copy()
    k["program"] = k.group.str.split("_").str[0]
    env = {}
    for prog, d in k.groupby("program"):
        if len(d) < 5:
            continue
        pa = d.pa_deg.values
        c = np.degrees(np.arctan2(np.sin(np.radians(pa)).mean(), np.cos(np.radians(pa)).mean())) % 360
        dpa = (pa - c + 180) % 360 - 180
        r = d.rate_arcsec_h.values
        env[prog] = dict(pa_center=float(c), pa_halfwidth=float(np.percentile(np.abs(dpa), 95) + 10),
                         rate_min=float(np.percentile(r, 2.5) * 0.7), rate_max=float(np.percentile(r, 97.5) * 1.3),
                         n_known=len(d))
    return env


def in_envelope(rate, pa, e):
    if e is None:
        return None
    dpa = abs((pa - e["pa_center"] + 180) % 360 - 180)
    return bool(dpa <= e["pa_halfwidth"] and e["rate_min"] <= rate <= e["rate_max"])


TRAIL_K = 0.65  # FWHM grows as sqrt(psf^2 + (K * trail)^2); fitted on known asteroids, 2026-12-13
EXPOSURES = REPO / "data" / "exposures.parquet"


def _exptime(cat_keys, exptime):
    cal = cat_keys.str.replace("/L4/", "/L2/").str.replace("_cat.parquet", "_cal.asdf")
    return exptime.reindex(cal).values


def trail_ratio(p, rate, psf, exptime):
    """Median over detections of measured FWHM / FWHM expected for a source trailing at `rate` ("/h)."""
    trail = rate * _exptime(p.cat_key, exptime) / 3600
    f0 = p["filter"].map(psf).fillna(np.median(list(psf.values())))
    return float(np.nanmedian(p.fwhm.values / np.sqrt(f0 ** 2 + (TRAIL_K * trail) ** 2)))


def trail_calibration(tracks, exptime):
    """From clean known-asteroid tracks: PSF FWHM per filter (short trails) and the 5th percentile of the
    per-track trail ratio. Real movers trail; faint chance alignments of noise/CR peaks are too sharp."""
    k = tracks[(tracks.known_id != "") & (tracks.known_frac >= 0.75) & (tracks.rms_arcsec <= MAX_RMS_A)].copy()
    k["trail"] = k.rate_arcsec_h * _exptime(k.cat_key, exptime) / 3600
    psf = k[k.trail < 0.2].groupby("filter").fwhm.median().to_dict()
    r = [trail_ratio(d, d.rate_arcsec_h.iloc[0], psf, exptime) for _, d in k.groupby(["group", "track"])]
    return dict(psf_fwhm=psf, k=TRAIL_K, threshold=float(np.percentile(r, 5)), known_median=float(np.median(r)),
                n_known_tracks=len(r))


def assign_ids(pts, existing):
    first = pts.sort_values("mjd").groupby(["group", "track"]).first().reset_index()
    first["key"] = first.group + "|" + first.cat_key.str.split("/").str[-1] + "|" + \
        first.x.round(0).astype(int).astype(str) + "," + first.y.round(0).astype(int).astype(str)
    known = dict(zip(existing.key, existing.id)) if len(existing) else {}
    seq = {}
    for k in known.values():
        p, n = k.split("-")[1], int(k.split("-")[2])
        seq[p] = max(seq.get(p, 0), n)
    ids, used = [], set()
    first = first.sort_values(["group", "track"])
    for i, r in first.iterrows():
        if r.key in used:  # two objects branching from one detection (crowded fields): make the key unique
            r.key = f"{r.key}|t{r.track}"
            first.at[i, "key"] = r.key
        used.add(r.key)
        if r.key in known:
            ids.append(known[r.key])
        else:
            p = r.group.split("_")[0]
            seq[p] = seq.get(p, 0) + 1
            ids.append(f"RWC-{p}-{seq[p]:04d}")
    first["id"] = ids
    return first[["group", "track", "key", "id"]]


def cutouts(cid, pts, outdir, client):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import roman_datamodels as rdm
    from astropy.visualization import ZScaleInterval
    H = 32
    pts = pts.sort_values("mjd")
    if len(pts) > 12:  # long tracks: 12 epochs spread evenly in time
        pts = pts.iloc[np.unique(np.linspace(0, len(pts) - 1, 12).round().astype(int))]
    ncol = min(len(pts), 6)
    nrow = int(np.ceil(len(pts) / ncol))
    fig, ax = plt.subplots(nrow, ncol, figsize=(2.6 * ncol, 3.0 * nrow + 0.4), squeeze=False)
    ax = ax.ravel()
    for a in ax[len(pts):]:
        a.axis("off")
    info = []
    (SCRATCH / "cal").mkdir(parents=True, exist_ok=True)

    def fetch(cat_key):  # download all epochs in parallel (~207 MB each)
        cal_key = cat_key.replace("/L4/", "/L2/").replace("_cat.parquet", "_cal.asdf")
        local = SCRATCH / "cal" / cal_key.split("/")[-1]
        if not local.exists():
            client.download_file(BUCKET, cal_key, str(local))
        return cal_key, local

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(4) as ex:
        files = list(ex.map(fetch, pts.cat_key))
    for a, (_, r), (cal_key, local) in zip(ax, pts.iterrows(), files):
        m = rdm.open(str(local))
        d, dq = np.asarray(m.data), np.asarray(m.dq)
        xi, yi = int(round(r.x)), int(round(r.y))
        sl = (slice(max(yi - H, 0), yi + H), slice(max(xi - H, 0), xi + H))
        c = d[sl]
        lo, hi = ZScaleInterval().get_limits(c)
        a.imshow(c, origin="lower", cmap="gray", vmin=lo, vmax=hi)
        a.plot(r.x - sl[1].start, r.y - sl[0].start, "o", mfc="none", mec="r", ms=16)
        a.set_title(f"{r['filter']} MJD {r.mjd:.4f}\nmag {r.mag:.2f} SNR {r.snr:.0f}", fontsize=7)
        a.set_xticks([])
        a.set_yticks([])
        core = dq[max(yi - 2, 0):yi + 3, max(xi - 2, 0):xi + 3]
        info.append(dict(cal_key=cal_key, dq_or_5x5=int(np.bitwise_or.reduce(core.ravel().astype(np.int64)))))
    fig.suptitle(f"{cid}: {pts.rate_arcsec_h.iloc[0]:.1f}\"/h PA {pts.pa_deg.iloc[0]:.0f}  "
                 f"(cutouts {2 * H}x{2 * H} px = {2 * H * 0.11:.1f}\")", fontsize=9)
    fig.subplots_adjust(top=1 - 0.9 / (3.0 * nrow + 0.4), wspace=0.05, hspace=0.3, left=0.01, right=0.99, bottom=0.02)
    fig.savefig(outdir / "cutouts.png", dpi=110)
    plt.close(fig)
    return info


MAX_RMS_A = 0.08  # arcsec; keeps 95% of known-asteroid tracks, null rate 4.2 -> (1049 full null test)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--scan-dir", default=str(SCAN))
    ap.add_argument("--programs", nargs="*", help="limit to these programs")
    ap.add_argument("--cutouts", type=int, default=5, help="make cutouts for the N best tier-A objects per program (0 = none)")
    ap.add_argument("--keep-images", action="store_true")
    ap.add_argument("--cutout-ids", nargs="*", help="make cutouts for exactly these IDs (overrides --cutouts)")
    a = ap.parse_args()
    scan_dir = Path(a.scan_dir)

    tracks = load_tracks(scan_dir)
    groups = pd.read_parquet(scan_dir / "groups.parquet")
    if a.programs:
        tracks = tracks[tracks.group.str.split("_").str[0].isin(a.programs)]
    existing = pd.read_parquet(CANDS) if CANDS.exists() else pd.DataFrame(columns=["key", "id", "status"])

    pts = select(tracks)
    if pts.empty:
        print("no candidates")
        return
    pts = consolidate(pts)
    env = motion_envelope(tracks)
    exptime = pd.read_parquet(EXPOSURES, columns=["key", "exptime"]).set_index("key").exptime
    tcal = trail_calibration(tracks, exptime)
    print(f"trail calibration: {tcal['n_known_tracks']} known tracks, median ratio {tcal['known_median']:.2f}, "
          f"5th pct {tcal['threshold']:.2f}", flush=True)
    # representative track per object: most points, then best fit
    rep = (pts.drop_duplicates(["group", "track"]).sort_values(["n", "rms_arcsec"], ascending=[False, True])
           .drop_duplicates("obj")[["obj", "group", "track"]])
    ids = assign_ids(pts.merge(rep, on=["group", "track", "obj"]), existing)
    rep = rep.merge(ids, on=["group", "track"])
    pts = pts.merge(rep[["obj", "id"]], on="obj")
    kt = tracks.drop_duplicates(["group", "track"])
    kt = kt[kt.known_id != ""][["group", "known_id", "rate_arcsec_h", "pa_deg"]]

    rows = []
    for cid, p in pts.groupby("id"):
        p = p.sort_values("mjd").drop_duplicates(["cat_key", "x", "y"])
        r0 = p.sort_values(["n", "rms_arcsec"], ascending=[False, True]).iloc[0]  # representative track stats
        prog = r0.group.split("_")[0]
        g = groups[groups.group == r0.group].iloc[0]
        dxy = np.hypot(p.x.values[:, None] - p.x.values[None, :], p.y.values[:, None] - p.y.values[None, :])
        same_pixel = bool((dxy[np.triu_indices(len(p), 1)] < 2.0).any())
        e = env.get(prog)
        inenv = in_envelope(r0.rate_arcsec_h, r0.pa_deg, e)
        tr = trail_ratio(p, r0.rate_arcsec_h, tcal["psf_fwhm"], exptime)
        trail_ok = bool(tr >= tcal["threshold"])
        tier = "A" if (inenv and r0.rms_arcsec <= MAX_RMS_A and not same_pixel and trail_ok) else "B"
        kg = kt[kt.group.isin(p.group.unique())]
        rows.append(dict(id=cid, key=ids.set_index("id").key[cid], program=prog, tier=tier,
                         group=r0.group, n_tracks=int(p[["group", "track"]].drop_duplicates().shape[0]),
                         n_points=len(p), rate_arcsec_h=float(r0.rate_arcsec_h), pa_deg=float(r0.pa_deg),
                         fit_rms_arcsec=float(r0.rms_arcsec), mean_mag_ab=float(p.mag.mean()),
                         mag_std_within_filter=float(r0.mag_std), in_motion_envelope=inenv, same_pixel=same_pixel,
                         trail_ratio=tr, trail_consistent=trail_ok,
                         ra=float(p.ra.iloc[0]), dec=float(p.dec.iloc[0]), mjd=float(p.mjd.iloc[0]),
                         x_pts=p, x_g=g, x_known=[dict(known=x.known_id, rate=round(x.rate_arcsec_h, 1),
                                                   pa=round(x.pa_deg, 1)) for x in kg.itertuples()]))
    cand = pd.DataFrame(rows)
    cand["status"] = [existing.set_index("id").status.get(i, "new") if len(existing) and i in set(existing.id) else
                      ("rejected" if sp else "new") for i, sp in zip(cand.id, cand.same_pixel)]
    best = (cand[cand.tier == "A"].sort_values(["n_points", "fit_rms_arcsec"], ascending=[False, True])
            .groupby("program").head(a.cutouts).id)  # N per program
    if a.cutout_ids:
        best = pd.Series(a.cutout_ids)

    mpc = {}
    mf = REPO / "candidates" / "mpccheck.parquet"
    if mf.exists():  # independent JPL sb_ident check from Roman's position (pipeline/mpccheck.py)
        for m in pd.read_parquet(mf).itertuples():
            mpc[m.id] = dict(service=m.service, mjd_ref=m.mjd_ref, fov_halfwidth_deg=round(m.fov_hw_deg, 3),
                             objects_in_fov=int(m.n_objects), nearest=m.nearest,
                             nearest_sep_arcsec=None if pd.isna(m.nearest_sep_arcsec) else round(m.nearest_sep_arcsec, 2),
                             identified_as=getattr(m, "identified_as", ""),
                             rule="same object if sep <= 60\" and rate difference <= max(1\"/h, 10%)",
                             error=m.error)

    client = s3()
    for r in cand.itertuples():
        outdir = REPO / "candidates" / r.id
        outdir.mkdir(parents=True, exist_ok=True)
        p, g = r.x_pts, r.x_g
        ev = dict(
            id=r.id, tier=r.tier, status=r.status, program=r.program, groups=sorted(p.group.unique()),
            n_points=r.n_points, n_tracks=r.n_tracks, rate_arcsec_h=r.rate_arcsec_h, pa_deg=r.pa_deg,
            fit_rms_arcsec=r.fit_rms_arcsec, mean_mag_ab=r.mean_mag_ab, mag_std_within_filter=r.mag_std_within_filter,
            points=[dict(mjd=q.mjd, ra=q.ra, dec=q.dec, x=q.x, y=q.y, mag=q.mag, snr=q.snr, filter=q["filter"],
                         fwhm=q.fwhm, ellipticity=q.ellipticity, cat_key=q.cat_key) for _, q in p.iterrows()],
            checklist=dict(
                seen_in_independent_exposures=r.n_points,
                min_snr=float(p.snr.min()),
                not_same_detector_pixel=not r.same_pixel,
                edge_ok=True,  # orphans pre-filtered at >= 25 px from the edge
                fit_rms_le_0p08_arcsec=bool(r.fit_rms_arcsec <= MAX_RMS_A),
                in_known_asteroid_motion_envelope=r.in_motion_envelope,
                trail_consistent_with_motion=dict(ok=r.trail_consistent, fwhm_ratio=round(r.trail_ratio, 3),
                                                  threshold=round(tcal["threshold"], 3),
                                                  note="median FWHM / expected for rate x exptime trail; "
                                                       "threshold = 5th pct of known asteroids"),
                motion_envelope=env.get(r.program),
                skybot_known_match="none within 1.5 arcsec" if bool(g.get("skybot_ok", True)) else "SKYBOT QUERY FAILED",
                known_objects_linked_in_same_groups=r.x_known,
                mpc_check=mpc.get(r.id, "pending: run pipeline/mpccheck.py"),
                human_review="pending",
            ),
        )
        old_ev = outdir / "evidence.json"
        if old_ev.exists() and (outdir / "cutouts.png").exists():  # keep earlier cutout DQ on re-vet
            prev = json.loads(old_ev.read_text()).get("cutout_dq")
            if prev:
                ev["cutout_dq"] = prev
        if old_ev.exists():  # keep human/visual review notes across re-vets
            old = json.loads(old_ev.read_text())
            note = old.get("checklist", {}).get("review_note")
            if note:
                ev["checklist"]["review_note"] = note
            if old.get("visual_grade"):
                ev["visual_grade"] = old["visual_grade"]
        if r.id in set(best) and "cutout_dq" not in ev:
            ev["cutout_dq"] = cutouts(r.id, p, outdir, client)
            if not a.keep_images:  # ~207 MB each: free disk after every object
                for f in (SCRATCH / "cal").glob("*.asdf"):
                    f.unlink()
        (outdir / "evidence.json").write_text(json.dumps(ev, indent=2, default=float))
    if not a.keep_images:
        for f in (SCRATCH / "cal").glob("*.asdf"):
            f.unlink()
    out = cand.drop(columns=[c for c in cand.columns if c.startswith("x_")])
    keep = existing[~existing.id.isin(out.id) & ~existing.key.isin(out.key)] if len(existing) else existing
    pd.concat([keep, out], ignore_index=True).to_parquet(CANDS, index=False)
    print(out.groupby(["program", "tier"]).size().to_string())
    print(f"{len(out)} candidate objects -> {CANDS}; cutouts for {list(best)}")


if __name__ == "__main__":
    main()
