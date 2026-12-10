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
    k = t[(t.known_id != "") & (t.n >= 4)].copy()
    k["program"] = k.group.str.split("_").str[0]
    env = {}
    for prog, d in k.groupby("program"):
        if len(d) < 5:
            continue
        pa = d.pa_deg.values
        c = np.degrees(np.arctan2(np.sin(np.radians(pa)).mean(), np.cos(np.radians(pa)).mean())) % 360
        dpa = (pa - c + 180) % 360 - 180
        env[prog] = dict(pa_center=float(c), pa_halfwidth=float(np.abs(dpa).max() + 10),
                         rate_min=float(d.rate_arcsec_h.min() * 0.7), rate_max=float(d.rate_arcsec_h.max() * 1.3),
                         n_known=len(d))
    return env


def in_envelope(rate, pa, e):
    if e is None:
        return None
    dpa = abs((pa - e["pa_center"] + 180) % 360 - 180)
    return bool(dpa <= e["pa_halfwidth"] and e["rate_min"] <= rate <= e["rate_max"])


def assign_ids(pts, existing):
    first = pts.sort_values("mjd").groupby(["group", "track"]).first().reset_index()
    first["key"] = first.group + "|" + first.cat_key.str.split("/").str[-1] + "|" + \
        first.x.round(0).astype(int).astype(str) + "," + first.y.round(0).astype(int).astype(str)
    known = dict(zip(existing.key, existing.id)) if len(existing) else {}
    seq = {}
    for k in known.values():
        p, n = k.split("-")[1], int(k.split("-")[2])
        seq[p] = max(seq.get(p, 0), n)
    ids = []
    for _, r in first.iterrows():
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
    fig, ax = plt.subplots(1, len(pts), figsize=(2.6 * len(pts), 3.2))
    ax = np.atleast_1d(ax)
    info = []
    for a, (_, r) in zip(ax, pts.iterrows()):
        cal_key = r.cat_key.replace("/L4/", "/L2/").replace("_cat.parquet", "_cal.asdf")
        local = SCRATCH / "cal" / cal_key.split("/")[-1]
        local.parent.mkdir(parents=True, exist_ok=True)
        if not local.exists():
            client.download_file(BUCKET, cal_key, str(local))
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
    fig.subplots_adjust(top=0.72, wspace=0.05, left=0.01, right=0.99, bottom=0.02)
    fig.savefig(outdir / "cutouts.png", dpi=110)
    plt.close(fig)
    return info


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-cutouts", action="store_true")
    ap.add_argument("--keep-images", action="store_true")
    a = ap.parse_args()

    tracks = pd.read_parquet(SCAN / "tracks.parquet")
    known = pd.read_parquet(SCAN / "known.parquet") if (SCAN / "known.parquet").exists() else pd.DataFrame()
    groups = pd.read_parquet(SCAN / "groups.parquet")
    existing = pd.read_parquet(CANDS) if CANDS.exists() else pd.DataFrame(columns=["key", "id", "status"])

    pts = select(tracks)
    if pts.empty:
        print("no candidates")
        return
    ids = assign_ids(pts, existing)
    pts = pts.merge(ids, on=["group", "track"])
    # motion of linked known objects per group (for the consistency check)
    kt = tracks.drop_duplicates(["group", "track"])
    kt = kt[kt.known_id != ""][["group", "known_id", "rate_arcsec_h", "pa_deg"]]

    client = s3()
    rows = []
    for cid, p in pts.groupby("id"):
        p = p.sort_values("mjd")
        g = groups[groups.group == p.group.iloc[0]].iloc[0]
        outdir = REPO / "candidates" / cid
        outdir.mkdir(parents=True, exist_ok=True)
        # same detector pixel across exposures with different pointings => detector artifact
        dxy = np.hypot(p.x.values[:, None] - p.x.values[None, :], p.y.values[:, None] - p.y.values[None, :])
        same_pixel = bool((dxy[np.triu_indices(len(p), 1)] < 2.0).any())
        kg = kt[kt.group == p.group.iloc[0]]
        motion = [dict(known=r.known_id, rate=round(r.rate_arcsec_h, 1), pa=round(r.pa_deg, 1)) for r in kg.itertuples()]
        dpa = [abs((p.pa_deg.iloc[0] - m["pa"] + 180) % 360 - 180) for m in motion]
        ev = dict(
            id=cid, group=p.group.iloc[0], program=p.group.iloc[0].split("_")[0], detector=g.detector,
            n_points=int(p.n.iloc[0]), rate_arcsec_h=float(p.rate_arcsec_h.iloc[0]), pa_deg=float(p.pa_deg.iloc[0]),
            fit_rms_arcsec=float(p.rms_arcsec.iloc[0]), mean_mag_ab=float(p.mean_mag.iloc[0]),
            mag_std_within_filter=float(p.mag_std.iloc[0]),
            points=[dict(mjd=r.mjd, ra=r.ra, dec=r.dec, x=r.x, y=r.y, mag=r.mag, snr=r.snr, filter=r["filter"],
                         fwhm=r.fwhm, ellipticity=r.ellipticity, cat_key=r.cat_key) for _, r in p.iterrows()],
            checklist=dict(
                seen_in_independent_exposures=int(p.n.iloc[0]),
                min_snr=float(p.snr.min()),
                not_same_detector_pixel=not same_pixel,
                edge_ok=True,  # catalogs pre-filtered at >= 25 px
                skybot_known_match="none within 1.5 arcsec" if g.get("skybot_ok", True) else "SKYBOT QUERY FAILED",
                group_null_test=dict(null_n4=None if pd.isna(g.null_n4) else float(g.null_n4),
                                     real_n4=int(g.tracks_n4)),
                known_objects_linked_in_group=motion,
                pa_diff_to_known_deg=[round(x, 1) for x in dpa],
                mpc_check="pending (SkyBoT covers MPC orbits; run MPChecker before reporting)",
                human_review="pending",
            ),
        )
        if not a.no_cutouts:
            ev["cutout_dq"] = cutouts(cid, p, outdir, client)
        (outdir / "evidence.json").write_text(json.dumps(ev, indent=2, default=float))
        status = existing.set_index("id").status.get(cid, "new") if len(existing) else "new"
        if same_pixel:
            status = "rejected"
        rows.append(dict(id=cid, key=ids.set_index("id").key[cid], status=status, program=ev["program"],
                         group=ev["group"], n_points=ev["n_points"], rate_arcsec_h=ev["rate_arcsec_h"],
                         pa_deg=ev["pa_deg"], mean_mag_ab=ev["mean_mag_ab"], fit_rms_arcsec=ev["fit_rms_arcsec"],
                         ra=float(p.ra.iloc[0]), dec=float(p.dec.iloc[0]), mjd=float(p.mjd.iloc[0]),
                         same_pixel=same_pixel))
        print(f"{cid}: {ev['n_points']} pts {ev['rate_arcsec_h']:.1f}\"/h PA {ev['pa_deg']:.0f} "
              f"mag {ev['mean_mag_ab']:.2f} rms {ev['fit_rms_arcsec'] * 1000:.0f} mas -> {status}", flush=True)
    if not a.keep_images:
        for f in (SCRATCH / "cal").glob("*.asdf"):
            f.unlink()
    new = pd.DataFrame(rows)
    keep = existing[~existing.id.isin(new.id)] if len(existing) else existing
    pd.concat([keep, new], ignore_index=True).to_parquet(CANDS, index=False)
    print(f"{len(new)} candidates -> {CANDS}")


if __name__ == "__main__":
    main()
