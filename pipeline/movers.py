"""Moving-object search across repeat exposures of the same sky area.

1. Load per-exposure catalogs: STScI L4 PSF catalogs (default, --source l4) or
   our own extraction from the L2 image (--source own).
2. 'Orphans': clean, compact sources (SNR >= --min-snr) with no counterpart
   within --static-radius in any *other* exposure that covers that position
   (and covered by >= 2 other exposures).
3. Link orphans from >= --min-points different exposures into constant-velocity
   tracks (tangent-plane fit, rms <= --max-rms arcsec, mag scatter <= --max-mag-std).
4. Null test: relink with the exposure times shuffled. Real movers don't survive;
   the number of shuffled tracks estimates the false-track rate.

Caveat: fast movers trail within one exposure (30"/h -> ~2.4" in 285 s) and
point-source catalogs may drop them; this finds slow/moderate movers.

Usage: python -I pipeline/movers.py --keys-file keys.txt --out candidates/movers_<tag>.parquet
       (keys = L2 *_cal.asdf keys; the L4 catalog key is derived from each)
"""
import argparse
import itertools
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.spatial import ConvexHull, Delaunay, cKDTree

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fetch import catalog_for, s3  # noqa: E402
import l4cat  # noqa: E402


def tangent(ra, dec, ra0, dec0):
    """Gnomonic projection, arcsec."""
    ra, dec, ra0, dec0 = map(np.radians, (ra, dec, ra0, dec0))
    cosc = np.sin(dec0) * np.sin(dec) + np.cos(dec0) * np.cos(dec) * np.cos(ra - ra0)
    xi = np.cos(dec) * np.sin(ra - ra0) / cosc
    eta = (np.cos(dec0) * np.sin(dec) - np.sin(dec0) * np.cos(dec) * np.cos(ra - ra0)) / cosc
    return np.degrees(xi) * 3600, np.degrees(eta) * 3600


def footprint(cat):
    """Approximate exposure footprint: convex hull of its source positions."""
    pts = np.column_stack([cat.xi, cat.eta])
    return Delaunay(pts[ConvexHull(pts).vertices])


def find_orphans(cats, static_radius, min_snr, edge_px=25, max_fwhm=0.8):
    trees = [cKDTree(np.column_stack([c.xi, c.eta])) for c in cats]
    foots = [footprint(c) for c in cats]
    out = []
    for i, c in enumerate(cats):
        # Not point_like: movers trail within an exposure (ellipticity ~0.4 at ~45"/h in 60 s) and the
        # STScI catalog marks them is_extended. Compact (fwhm) instead; static galaxies fail the orphan test.
        compact = (c.fwhm <= max_fwhm) if "fwhm" in c else c.point_like
        ok = c.mover_ok if "mover_ok" in c else c.clean
        cand = c[ok & compact & (c.snr >= min_snr) & (c.edge_dist >= edge_px)]
        pts = np.column_stack([cand.xi, cand.eta])
        covered = np.zeros(len(cand), int)
        seen = np.zeros(len(cand), bool)
        for j, (t, f) in enumerate(zip(trees, foots)):
            if j == i:
                continue
            inside = f.find_simplex(pts) >= 0
            covered += inside
            d, _ = t.query(pts, distance_upper_bound=static_radius)
            seen |= inside & np.isfinite(d)
        keep = (covered >= 2) & ~seen
        o = cand[keep].copy()
        o["exp_index"] = i
        o["n_covering"] = covered[keep]
        out.append(o)
    return pd.concat(out, ignore_index=True)


def mag_scatter(mags, filters):
    """Largest within-filter std (asteroids have colours, so never compare across filters).
    NaN if no filter has >= 2 points."""
    out = [np.std(mags[filters == f], ddof=1) for f in np.unique(filters) if (filters == f).sum() >= 2]
    return float(max(out)) if out else float("nan")


def link(orph, min_points, max_rate, tol, max_rms, min_rate=0.5, max_seed_dt_h=None):
    """Seed on pairs of exposures, predict into the rest, fit. Rates in arcsec/hour."""
    orph = orph.reset_index(drop=True)
    t = orph.mjd_mid.values * 24.0
    xi, eta, mag = orph.xi.values, orph.eta.values, orph.mag.values
    filt = orph["filter"].values
    exps = sorted(orph.exp_index.unique())
    idx = {e: np.flatnonzero(orph.exp_index.values == e) for e in exps}
    tree = {e: cKDTree(np.column_stack([xi[idx[e]], eta[idx[e]]])) for e in exps}
    texp = {e: t[idx[e][0]] for e in exps}
    used, tracks = set(), []
    for e1, e2 in itertools.combinations(exps, 2):
        dt = texp[e2] - texp[e1]
        if dt == 0 or (max_seed_dt_h and abs(dt) > max_seed_dt_h):
            continue  # seeds from nearby epochs only; distant epochs still join via prediction
        pairs = tree[e2].query_ball_point(np.column_stack([xi[idx[e1]], eta[idx[e1]]]), r=max_rate * abs(dt))
        for ia, nb in enumerate(pairs):
            a = idx[e1][ia]
            if a in used:
                continue
            for ib in nb:
                b = idx[e2][ib]
                if b in used:
                    continue
                vx, vy = (xi[b] - xi[a]) / dt, (eta[b] - eta[a]) / dt
                if np.hypot(vx, vy) < min_rate:
                    continue
                members = [a, b]
                for e3 in exps:
                    if e3 in (e1, e2):
                        continue
                    d, k = tree[e3].query([xi[a] + vx * (texp[e3] - t[a]), eta[a] + vy * (texp[e3] - t[a])],
                                          distance_upper_bound=tol)
                    if np.isfinite(d):
                        members.append(idx[e3][k])
                if len(members) < min_points:
                    continue
                tt = t[members] - t[members].mean()
                A = np.column_stack([np.ones_like(tt), tt])
                cx = np.linalg.lstsq(A, xi[members], rcond=None)[0]
                cy = np.linalg.lstsq(A, eta[members], rcond=None)[0]
                rms = float(np.sqrt(np.mean((xi[members] - A @ cx) ** 2 + (eta[members] - A @ cy) ** 2)))
                if rms > max_rms:
                    continue
                used.update(members)
                tracks.append(dict(n=len(members), rate_arcsec_h=float(np.hypot(cx[1], cy[1])),
                                   pa_deg=float(np.degrees(np.arctan2(cx[1], cy[1])) % 360),
                                   rms_arcsec=rms, mean_mag=float(np.mean(mag[members])),
                                   mag_std=mag_scatter(mag[members], filt[members]), members=members))
                break
    return tracks


def load_catalogs(keys, source):
    client = s3()
    cats = []
    for k in keys:
        if source == "l4":
            c = l4cat.load(l4cat.cal_to_cat_key(k), client)
        else:
            c = pd.read_parquet(catalog_for(k, client))
            if "point_like" not in c:  # catalogs cached before standard columns existed
                c["mag"], c["snr"] = c.mag_ap3, c.snr_ap3
                c["point_like"] = c.sharpness.between(0.4, 0.95) & (c.roundness1.abs() < 0.5)
        cats.append(c)
        print(f"  {k.split('/')[-1]}: {len(c):,} sources, {int(c.clean.sum()):,} clean", flush=True)
    return cats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--keys-file", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--source", choices=["l4", "own"], default="l4")
    ap.add_argument("--min-snr", type=float, default=6.0)
    ap.add_argument("--static-radius", type=float, default=0.4)
    ap.add_argument("--min-points", type=int, default=3)
    ap.add_argument("--max-rate", type=float, default=150.0, help="arcsec/hour")
    ap.add_argument("--tol", type=float, default=0.5, help="arcsec")
    ap.add_argument("--max-rms", type=float, default=0.15, help="arcsec")
    ap.add_argument("--max-mag-std", type=float, default=0.3, help="photometric consistency cut")
    ap.add_argument("--null-trials", type=int, default=20)
    a = ap.parse_args()

    keys = [k.strip() for k in open(a.keys_file) if k.strip()]
    cats = load_catalogs(keys, a.source)
    ra0 = np.mean([c.ra.mean() for c in cats])
    dec0 = np.mean([c.dec.mean() for c in cats])
    for c in cats:
        c["xi"], c["eta"] = tangent(c.ra.values, c.dec.values, ra0, dec0)

    orph = find_orphans(cats, a.static_radius, a.min_snr)
    print(f"orphans: {len(orph):,} (per exposure: {orph.exp_index.value_counts().sort_index().tolist()})")

    def good(trs):
        return [t for t in trs if not t["mag_std"] > a.max_mag_std]  # NaN (untestable) passes

    def summary(trs):
        return {k: sum(t["n"] >= k for t in good(trs)) for k in (3, 4, 5)}

    tracks = link(orph, a.min_points, a.max_rate, a.tol, a.max_rms)
    real = summary(tracks)
    print(f"tracks: {len(tracks)} raw; passing mag_std <= {a.max_mag_std}, by min points: {real}")

    rng = np.random.default_rng(42)
    exp_mjd = orph.groupby("exp_index").mjd_mid.first()
    nulls = []
    for _ in range(a.null_trials):
        perm = dict(zip(exp_mjd.index, rng.permutation(exp_mjd.values)))
        o2 = orph.copy()
        o2["mjd_mid"] = o2.exp_index.map(perm)
        nulls.append(summary(link(o2, a.min_points, a.max_rate, a.tol, a.max_rms)))
    if nulls:
        nm = {k: float(np.mean([n[k] for n in nulls])) for k in (3, 4, 5)}
        print(f"null (time-shuffled, {a.null_trials} trials) mean tracks by min points: "
              + ", ".join(f"n>={k}: {v:.1f}" for k, v in nm.items()))

    rows = []
    for tid, tr in enumerate(tracks):
        for mi in tr["members"]:
            r = orph.loc[mi]
            rows.append(dict(track=tid, n=tr["n"], rate_arcsec_h=tr["rate_arcsec_h"], pa_deg=tr["pa_deg"],
                             rms_arcsec=tr["rms_arcsec"], mean_mag=tr["mean_mag"], mag_std=tr["mag_std"],
                             passes_mag=not tr["mag_std"] > a.max_mag_std,
                             ra=r.ra, dec=r.dec, x=r.x, y=r.y, mjd=r.mjd_mid, mag=r.mag, snr=r.snr,
                             filter=r["filter"], s3_key=r.s3_key))
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_parquet(a.out, index=False)
    keep_cols = [c for c in orph.columns if not c.startswith("gaia_")]
    orph[keep_cols].to_parquet(a.out.replace(".parquet", "_orphans.parquet"), index=False)
    for tid, tr in enumerate(tracks):
        flag = "" if not tr["mag_std"] > a.max_mag_std else "  (fails mag consistency)"
        print(f"  track {tid}: n={tr['n']} rate={tr['rate_arcsec_h']:.1f}\"/h PA={tr['pa_deg']:.0f} "
              f"rms={tr['rms_arcsec']*1000:.0f} mas mag={tr['mean_mag']:.2f}±{tr['mag_std']:.2f}{flag}")


if __name__ == "__main__":
    main()
