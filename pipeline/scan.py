"""Batch moving-object scan over whole programs.

1. Group exposures (data/exposures.parquet) into repeat-coverage sets: same
   detector, footprint centres within --group-sep deg and consecutive times
   within --group-dt h; split sets larger than --max-group by time; keep sets
   with >= 4 exposures (a >= 4-point track is our candidate threshold).
2. Per group: stream the L4 catalogs, run movers.find_orphans + movers.link,
   a time-shuffled null test, and SkyBoT known-object predictions from Roman's
   position (no extra downloads: ephemeris is in the exposure table).
3. Cross-identify every track point with predicted known objects.
4. Checkpoint to candidates/scan/{groups,tracks,known}.parquet; resumable.

Usage: python -I pipeline/scan.py --programs 1049 1083 [--workers 4] [--limit N]
"""
import argparse
import sys
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import known_ssos  # noqa: E402
import l4cat  # noqa: E402
import movers  # noqa: E402
from fetch import s3  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
OUTDIR = REPO / "candidates" / "scan"
P = dict(min_snr=6.0, static_radius=0.25, min_points=3, max_rate=150.0, tol=0.5, max_rms=0.15,
         max_mag_std=0.3, null_trials=5, known_match_arcsec=1.5, max_seed_dt_h=0.35,
         null_every=4)  # null test on every 4th group: enough to calibrate the false-track rate


# ---------------------------------------------------------------- grouping
def make_groups(exp, sep_deg, dt_h, max_group):
    exp = exp[(exp.error == "") & (exp.defocus == 0) & (exp.engineering_quality == "OK")].copy()
    exp["tmid"] = (exp.t_start + exp.t_end) / 2
    groups = []
    for (prog, det), d in exp.groupby(["program", "detector"]):
        d = d.sort_values("tmid").reset_index(drop=True)
        parent = list(range(len(d)))

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i
        ra, dec, t = d.ra_c.values, d.dec_c.values, d.tmid.values * 24
        for i in range(len(d)):
            j = i + 1
            while j < len(d) and t[j] - t[i] <= dt_h:
                sep = np.hypot((ra[j] - ra[i]) * np.cos(np.radians(dec[i])), dec[j] - dec[i])
                if sep <= sep_deg:
                    parent[find(j)] = find(i)
                j += 1
        roots = np.array([find(i) for i in range(len(d))])
        for r in np.unique(roots):
            members = d[roots == r].sort_values("tmid")
            for k in range(0, len(members), max_group):
                chunk = members.iloc[k:k + max_group]
                if len(chunk) >= 4:
                    gid = f"{prog}_{det}_{chunk.key.iloc[0].split('/')[-1][1:20]}_{chunk.key.iloc[0].split('_')[1]}"
                    groups.append(dict(group=gid, program=prog, detector=det, n_exp=len(chunk),
                                       t0=chunk.tmid.min(), span_h=(chunk.tmid.max() - chunk.tmid.min()) * 24,
                                       filters=",".join(sorted(chunk["filter"].unique())),
                                       keys=chunk.key.tolist()))
    out = pd.DataFrame(groups)
    out["seq"] = np.arange(len(out))
    return out


# ---------------------------------------------------------------- one group
def known_predictions(rows):
    """SkyBoT once per group, propagated + parallax-corrected to every exposure."""
    ra_c, dec_c = rows.ra_c.mean(), rows.dec_c.mean()
    t_ref = rows.tmid.min()
    sso = known_ssos.skybot(t_ref + 2400000.5, ra_c, dec_c, 0.9)
    out = []
    if sso.empty:
        return pd.DataFrame()
    from matplotlib.path import Path as MplPath
    for i, r in enumerate(rows.itertuples()):
        dt_h = (r.tmid - t_ref) * 24
        dec_g = sso.dec_geo + sso.ddec * dt_h / 3600
        ra_g = sso.ra_geo + sso.dra_cosd * dt_h / 3600 / np.cos(np.radians(sso.dec_geo))
        ra_o, dec_o = known_ssos.to_observer(ra_g.values, dec_g.values, sso.dg_au.values,
                                             np.array([r.sc_geo_x, r.sc_geo_y, r.sc_geo_z]))
        poly = np.array(r.s_region.split(), float).reshape(-1, 2)
        inside = MplPath(poly).contains_points(np.column_stack([ra_o, dec_o]))
        for j in np.flatnonzero(inside):
            s = sso.iloc[j]
            out.append(dict(exp_index=i, name=s["name"], num=s.num, V=s.V, cls=s.cls,
                            rate_arcsec_h=float(np.hypot(s.dra_cosd, s.ddec)),
                            ra_pred=ra_o[j], dec_pred=dec_o[j], pos_err_arcsec=s.pos_err_arcsec))
    return pd.DataFrame(out)


def process_group(g, exp_rows):
    t0 = time.time()
    client = s3()
    rows = exp_rows.set_index("key").loc[g["keys"]].reset_index()
    rows["tmid"] = (rows.t_start + rows.t_end) / 2
    cat_keys = [l4cat.cal_to_cat_key(k) for k in g["keys"]]
    with ThreadPoolExecutor(8) as ex:
        cats = list(ex.map(lambda k: l4cat.load(k, client), cat_keys))
    for k in cat_keys:  # stream: never keep catalogs on disk
        (l4cat.SCRATCH / "cat" / k.split("/")[-1]).unlink(missing_ok=True)
    stats = dict(group=g["group"], n_sources=int(sum(len(c) for c in cats)))
    # crowding guard: catalog-based orphans fail when neighbours are ~1 px apart
    stats["median_nn_px"] = float(np.nanmedian(np.concatenate([c.nn_distance.values for c in cats])))

    ra0 = np.mean([c.ra.mean() for c in cats])
    dec0 = np.mean([c.dec.mean() for c in cats])
    for c in cats:
        c["xi"], c["eta"] = movers.tangent(c.ra.values, c.dec.values, ra0, dec0)
    orph = movers.find_orphans(cats, P["static_radius"], P["min_snr"])
    stats["n_orphans"] = len(orph)

    def good(trs):
        return [t for t in trs if not t["mag_std"] > P["max_mag_std"]]
    link_args = (P["min_points"], P["max_rate"], P["tol"], P["max_rms"], 0.5, P["max_seed_dt_h"])
    tracks = movers.link(orph, *link_args) if len(orph) else []
    stats["tracks_n3"] = sum(t["n"] >= 3 for t in good(tracks))
    stats["tracks_n4"] = sum(t["n"] >= 4 for t in good(tracks))
    rng = np.random.default_rng(42)
    n3, n4 = [], []
    do_null = int(g.get("seq", 0)) % int(g.get("null_every", P["null_every"])) == 0
    stats["null_run"] = bool(do_null)
    null_rows = []
    if len(orph) and do_null:
        exp_mjd = orph.groupby("exp_index").mjd_mid.first()
        for trial in range(P["null_trials"]):
            perm = dict(zip(exp_mjd.index, rng.permutation(exp_mjd.values)))
            o2 = orph.copy()
            o2["mjd_mid"] = o2.exp_index.map(perm)
            nt = good(movers.link(o2, *link_args))
            null_rows += [dict(group=g["group"], trial=trial, n=t["n"], rate_arcsec_h=t["rate_arcsec_h"],
                               pa_deg=t["pa_deg"], rms_arcsec=t["rms_arcsec"], mean_mag=t["mean_mag"],
                               mag_std=t["mag_std"]) for t in nt if t["n"] >= 4]
            n3.append(sum(t["n"] >= 3 for t in nt))
            n4.append(sum(t["n"] >= 4 for t in nt))
    stats["null_n3"] = float(np.mean(n3)) if n3 else np.nan
    stats["null_n4"] = float(np.mean(n4)) if n4 else np.nan

    # known objects: predictions + catalog recovery (completeness) + track cross-ID
    try:
        kp = known_predictions(rows)
        stats["skybot_ok"] = True
    except Exception as ex:
        kp, stats["skybot_ok"] = pd.DataFrame(), False
        stats["skybot_error"] = str(ex)[:200]
    known_rows = []
    if len(kp):
        from scipy.spatial import cKDTree
        for i, c in enumerate(cats):
            ki = kp[kp.exp_index == i]
            if ki.empty:
                continue
            kxi, keta = movers.tangent(ki.ra_pred.values, ki.dec_pred.values, ra0, dec0)
            d, j = cKDTree(np.column_stack([c.xi, c.eta])).query(np.column_stack([kxi, keta]))
            for (_, s), dd, jj in zip(ki.iterrows(), d, j):
                known_rows.append(dict(group=g["group"], exposure=g["keys"][i].split("/")[-1], **s.to_dict(),
                                       sep_arcsec=float(dd), recovered=bool(dd <= 0.5),
                                       cat_mag=float(c.mag.iloc[jj]), filter=c["filter"].iloc[0]))
    stats["known_on_field"] = int(kp.name.nunique()) if len(kp) else 0
    stats["known_pred_points"] = len(known_rows)
    stats["known_recovered_points"] = int(sum(r["recovered"] for r in known_rows))

    track_rows = []
    for tid, tr in enumerate(tracks):
        m = orph.loc[tr["members"]]
        ids = []
        for _, r in m.iterrows():
            ki = kp[kp.exp_index == r.exp_index] if len(kp) else kp
            if len(ki):
                d = np.hypot((ki.ra_pred - r.ra) * np.cos(np.radians(r.dec)), ki.dec_pred - r.dec) * 3600
                ids.append(ki.name.iloc[int(d.argmin())] if d.min() <= P["known_match_arcsec"] else None)
            else:
                ids.append(None)
        named = [x for x in ids if x]
        known = max(set(named), key=named.count) if named else ""
        for (_, r), kid in zip(m.iterrows(), ids):
            track_rows.append(dict(group=g["group"], track=tid, n=tr["n"], rate_arcsec_h=tr["rate_arcsec_h"],
                                   pa_deg=tr["pa_deg"], rms_arcsec=tr["rms_arcsec"], mean_mag=tr["mean_mag"],
                                   mag_std=tr["mag_std"], passes_mag=not tr["mag_std"] > P["max_mag_std"],
                                   known_id=known, known_frac=named.count(known) / len(ids) if known else 0.0,
                                   ra=r.ra, dec=r.dec, x=r.x, y=r.y, mjd=r.mjd_mid, mag=r.mag, snr=r.snr,
                                   fwhm=r.fwhm, ellipticity=r.ellipticity, filter=r["filter"],
                                   cat_key=r.s3_key))
    stats["seconds"] = round(time.time() - t0, 1)
    return stats, track_rows, known_rows, null_rows


# ---------------------------------------------------------------- driver
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--programs", nargs="+", required=True)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--limit", type=int, default=0, help="process at most N new groups")
    ap.add_argument("--group-sep", type=float, default=0.1, help="deg")
    ap.add_argument("--group-dt", type=float, default=2.0, help="hours between consecutive exposures")
    ap.add_argument("--max-group", type=int, default=20)
    ap.add_argument("--exposures", default=str(REPO / "data" / "exposures.parquet"))
    ap.add_argument("--outdir", default=str(OUTDIR))
    ap.add_argument("--null-every", type=int, default=P["null_every"])
    a = ap.parse_args()

    exp = pd.read_parquet(a.exposures)
    exp = exp[exp.program.isin(a.programs)]
    man = pd.read_parquet(REPO / "data" / "manifest.parquet", columns=["program", "suffix", "key"])
    cats = set(man.key[(man.suffix == "cat") & man.program.isin(a.programs)])
    has_cat = exp.key.map(l4cat.cal_to_cat_key).isin(cats)
    print(f"{int(has_cat.sum()):,} of {len(exp):,} exposures have an L4 catalog", flush=True)
    exp = exp[has_cat]
    groups = make_groups(exp, a.group_sep, a.group_dt, a.max_group)
    outdir = Path(a.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    gfile, tfile, kfile = outdir / "groups.parquet", outdir / "tracks.parquet", outdir / "known.parquet"
    nfile = outdir / "nulls.parquet"
    done_n = pd.read_parquet(nfile) if nfile.exists() else pd.DataFrame()
    P["null_every"] = a.null_every
    done_g = pd.read_parquet(gfile) if gfile.exists() else pd.DataFrame(columns=["group"])
    done_t = pd.read_parquet(tfile) if tfile.exists() else pd.DataFrame()
    done_k = pd.read_parquet(kfile) if kfile.exists() else pd.DataFrame()
    todo = groups[~groups.group.isin(done_g.group)]
    if a.limit:
        todo = todo.head(a.limit)
    todo = todo.assign(null_every=a.null_every)
    print(f"{len(groups):,} groups ({groups.n_exp.sum():,} exposures) in {a.programs}; "
          f"{len(todo):,} to do", flush=True)

    exp = exp.copy()
    new_g, new_t, new_k, new_n = [], [], [], []

    def checkpoint():
        g = pd.concat([done_g, pd.DataFrame(new_g)], ignore_index=True)
        g.to_parquet(gfile, index=False)
        if new_t or len(done_t):
            t = pd.concat([done_t, pd.DataFrame(new_t)], ignore_index=True)
            t.to_parquet(tfile, index=False)  # all tracks: local only (gitignored, can exceed 100 MB)
            t[t.n >= 4].to_parquet(outdir / "tracks_n4.parquet", index=False)  # committed subset vet.py needs
        if new_n or len(done_n):
            pd.concat([done_n, pd.DataFrame(new_n)], ignore_index=True).to_parquet(nfile, index=False)
        if new_k or len(done_k):
            pd.concat([done_k, pd.DataFrame(new_k)], ignore_index=True).to_parquet(kfile, index=False)

    t_start = time.time()
    with ProcessPoolExecutor(a.workers) as ex:
        futs = {ex.submit(process_group, g, exp[exp.key.isin(g["keys"])]): g for g in todo.to_dict("records")}
        for i, f in enumerate(as_completed(futs)):
            g = futs[f]
            meta = {k: g[k] for k in ("group", "program", "detector", "n_exp", "t0", "span_h", "filters")}
            try:
                s, tr, kn, nl = f.result()
                meta.update(s, error="")
                new_t += tr
                new_n += nl
                new_k += kn
            except Exception as e:
                meta.update(error=f"{type(e).__name__}: {e}"[:300])
                traceback.print_exc()
            new_g.append(meta)
            if (i + 1) % 10 == 0 or i + 1 == len(futs):
                checkpoint()
                el = time.time() - t_start
                print(f"  {i + 1}/{len(futs)} groups, {el / 60:.1f} min, "
                      f"n>=4 tracks so far: {sum(x.get('tracks_n4', 0) for x in new_g)}", flush=True)
    checkpoint()


if __name__ == "__main__":
    main()
