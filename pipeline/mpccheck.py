"""Independent known-object check for mover candidates: NASA/JPL Small-Body
Identification API (sb_ident), queried from Roman's own position.

SkyBoT (used by scan.py) is geocentric and we correct it for parallax ourselves.
sb_ident instead accepts the observer's geocentric ICRF state vector (`xobs`),
so it predicts positions as seen from Roman directly. JPL's small-body database
is synchronized daily with the MPC, so it includes recently designated objects.

One query per scan group (~85 s each): FOV around the group's candidates at a
reference exposure, two-pass (n-body) positions, spacecraft velocity included so
rates come back. Each candidate's position is interpolated to the reference time;
we record the nearest known object, its separation, V and rate, and everything
within 60".

    python3 -I pipeline/mpccheck.py --tier A --out candidates/mpccheck.parquet
    python3 -I pipeline/mpccheck.py --control 20   # run on known-asteroid detections first
"""
import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
import requests
from astropy.coordinates import Angle
from astropy.time import Time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from vet import CANDS  # noqa: E402

API = "https://ssd-api.jpl.nasa.gov/sb_ident.api"
REPO = Path(__file__).resolve().parent.parent
EXPOSURES = REPO / "data" / "exposures.parquet"


def _hms(ra_deg):
    h, m, s = Angle(ra_deg, "deg").hms
    return f"{int(h):02d}-{int(m):02d}-{s:05.2f}"


def _dms(dec_deg):
    sign = "M" if dec_deg < 0 else ""
    d, m, s = Angle(abs(dec_deg), "deg").dms
    return f"{sign}{int(d):02d}-{int(m):02d}-{s:05.2f}"


def _sexa_to_deg(ra, dec):
    from astropy.coordinates import SkyCoord
    import astropy.units as u
    c = SkyCoord(ra, dec.replace("'", " ").replace('"', ""), unit=(u.hourangle, u.deg))
    return c.ra.deg, c.dec.deg


def sb_ident(mjd_utc, xobs_km, ra, dec, hw_deg=0.03, retries=3):
    """Objects predicted within +-hw_deg of (ra, dec) as seen from geocentric position xobs_km."""
    t = Time(mjd_utc, format="mjd", scale="utc").strftime("%Y-%m-%d_%H:%M:%S")
    params = {"xobs": ",".join(f"{v:.6f}" for v in xobs_km), "obs-time": t,
              "fov-ra-center": _hms(ra), "fov-dec-center": _dms(dec),
              "fov-ra-hwidth": f"{hw_deg / max(np.cos(np.radians(dec)), 0.05):.5f}",
              "fov-dec-hwidth": f"{hw_deg:.5f}",
              "two-pass": "true", "suppress-first-pass": "true"}
    for i in range(retries):
        try:
            r = requests.get(API, params=params, timeout=300)
            if r.status_code == 200:
                break
        except requests.RequestException:
            pass
        time.sleep(10 * (i + 1))
    else:
        raise RuntimeError(f"sb_ident failed: {getattr(r, 'status_code', 'no response')}")
    d = r.json()
    if "data_second_pass" not in d:  # no object in the field
        return []
    f = d["fields_second"]
    out = []
    for row in d["data_second_pass"]:
        o = dict(zip(f, row))
        a, b = _sexa_to_deg(o["Astrometric RA (hh:mm:ss)"], o["Astrometric Dec (dd mm'ss\")"])
        rr, rd = o.get('RA rate ("/h)'), o.get('Dec rate ("/h)')
        out.append(dict(name=o["Object name"], ra=a, dec=b, V=o.get("Visual magnitude (V)"),
                        ra_rate=float(rr) if rr else None, dec_rate=float(rd) if rd else None))
    return out


def _sep_arcsec(ra1, dec1, ra2, dec2):
    dra = (ra2 - ra1 + 180) % 360 - 180
    return 3600 * np.hypot(dra * np.cos(np.radians(dec1)), dec2 - dec1)


def check_points(pts, exps, hw_deg):
    """pts: rows with mjd, ra, dec, cal_key. Returns list of result dicts."""
    res = []
    for _, p in pts.iterrows():
        e = exps.loc[p.cal_key]
        xobs = (e.sc_geo_x, e.sc_geo_y, e.sc_geo_z)
        try:
            objs = sb_ident(p.mjd, xobs, p.ra, p.dec, hw_deg)
            err = ""
        except Exception as ex:  # record and continue
            objs, err = [], f"{type(ex).__name__}: {ex}"[:200]
        for o in objs:
            o["sep_arcsec"] = float(_sep_arcsec(p.ra, p.dec, o["ra"], o["dec"]))
        objs.sort(key=lambda o: o["sep_arcsec"])
        res.append(dict(mjd=p.mjd, ra=p.ra, dec=p.dec, cal_key=p.cal_key, n_objects=len(objs),
                        nearest=objs[0]["name"] if objs else "", nearest_sep_arcsec=objs[0]["sep_arcsec"] if objs else np.nan,
                        nearest_V=objs[0]["V"] if objs else "", objects=json.dumps(objs[:10]), error=err))
    return res


def identify(res, max_sep=60.0, max_dv=1.0, max_dv_frac=0.10):
    """A known object is the same as the candidate only if it is near AND moves the same way:
    sep <= max_sep" and rate difference <= max(max_dv "/h, max_dv_frac x rate). Position alone is not
    enough (2026-12-13: a 4.5" neighbour moved at 2.4x the candidate's rate; true matches of
    short-arc orbits were 2-41" off but agreed to <= 0.7"/h)."""
    ident, sep, dv = [], [], []
    for r in res.itertuples():
        v = np.hypot(r.cand_ra_rate, r.cand_dec_rate)
        best = None
        for o in json.loads(r.within_60arcsec):
            if o.get("ra_rate") is None or not np.isfinite(v) or o["sep_arcsec"] > max_sep:
                continue
            d = float(np.hypot(r.cand_ra_rate - o["ra_rate"], r.cand_dec_rate - o["dec_rate"]))
            if d <= max(max_dv, max_dv_frac * v) and (best is None or d < best[2]):
                best = (o["name"], o["sep_arcsec"], d)
        ident.append(best[0] if best else "")
        sep.append(best[1] if best else np.nan)
        dv.append(best[2] if best else np.nan)
    return res.assign(identified_as=ident, identified_sep_arcsec=sep, identified_dv_arcsec_h=dv,
                      known_match=[bool(i) for i in ident])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tier", default="A")
    ap.add_argument("--ids", nargs="*")
    ap.add_argument("--hw-deg", type=float, default=0.03, help="FOV half-width (deg)")
    ap.add_argument("--match-arcsec", type=float, default=5.0)
    ap.add_argument("--control", type=int, default=0, help="instead: check N recovered known-asteroid detections")
    ap.add_argument("--out", default=str(REPO / "candidates" / "mpccheck.parquet"))
    ap.add_argument("--workers", type=int, default=3, help="concurrent queries (be polite to JPL)")
    a = ap.parse_args()

    exps = pd.read_parquet(EXPOSURES).set_index("key")
    if a.control:
        k = pd.read_parquet(REPO / "candidates" / "scan" / "known.parquet")
        k = k[k.recovered].drop_duplicates("name").sample(a.control, random_state=1)
        k["cal_key"] = [f"roman/public/{g.split('_')[0]}/L2/{x}" for g, x in zip(k.group, k.exposure)]
        k["mjd"] = [(exps.loc[c].t_start + exps.loc[c].t_end) / 2 for c in k.cal_key]
        pts = k.rename(columns={"ra_pred": "ra", "dec_pred": "dec"})
        res = check_points(pts, exps, a.hw_deg)
        for (_, kk), r in zip(k.iterrows(), res):
            print(f"{kk['name']:>14s} V={kk.V:<5} SkyBoT-pred vs JPL nearest: {r['nearest']} "
                  f"{r['nearest_sep_arcsec']:.2f}\" n={r['n_objects']} {r['error']}")
        return

    cands = pd.read_parquet(CANDS)
    cands = cands[cands.id.isin(a.ids)] if a.ids else cands[(cands.tier == a.tier) & (cands.status != "rejected")]
    out_f = Path(a.out)
    done = pd.read_parquet(out_f) if out_f.exists() else pd.DataFrame(columns=["id", "error"])
    done = done[done.error == ""]  # retry failures
    cands = cands[~cands.id.isin(done.id)]
    jobs = [group_job(g, c, exps) for g, c in cands.groupby("group")]
    print(f"{len(cands)} candidates in {len(jobs)} fields to check", flush=True)
    rows = []
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(a.workers) as ex:
        for i, res in enumerate(ex.map(lambda j: run_job(j, a.match_arcsec), jobs)):
            rows += res
            for r in res:
                print(f"  {r['id']}: {r['n_objects']} objects in field, nearest {r['nearest'] or '-'} "
                      f"{r['nearest_sep_arcsec']:.1f}\" {r['error']}", flush=True)
            if (i + 1) % 5 == 0 or i == len(jobs) - 1:
                pd.concat([done, pd.DataFrame(rows)], ignore_index=True).to_parquet(out_f, index=False)
    res = identify(pd.read_parquet(out_f))
    res.to_parquet(out_f, index=False)
    print(f"{len(res)} checked; {int(res.known_match.sum())} identified with a known object (position + rate); "
          f"{int((res.error != '').sum())} errors")


def group_job(group, cands, exps):
    """One sb_ident query per scan group: reference exposure near the middle of the candidates' points,
    each candidate's position interpolated to that time from a linear fit of its points in this group."""
    det = group.split("_")[1].lower()
    tracks = []
    for _, c in cands.iterrows():
        ev = json.loads((REPO / "candidates" / c.id / "evidence.json").read_text())
        p = pd.DataFrame(ev["points"])
        p = p[p.cat_key.str.contains(f"_{det}_") & (abs(p.mjd - c.mjd) < 0.5)].sort_values("mjd")
        p["cal_key"] = p.cat_key.str.replace("/L4/", "/L2/").str.replace("_cat.parquet", "_cal.asdf")
        tracks.append((c, p))
    allp = pd.concat([p for _, p in tracks]).sort_values("mjd")
    ref = allp.iloc[len(allp) // 2]
    e = exps.loc[ref.cal_key]
    # spacecraft velocity from neighbouring exposures of the same group (km/s), so sb_ident returns rates
    keys = allp.drop_duplicates("cal_key").cal_key
    t = np.array([(exps.loc[k].t_start + exps.loc[k].t_end) / 2 for k in keys])
    xyz = np.array([[exps.loc[k].sc_geo_x, exps.loc[k].sc_geo_y, exps.loc[k].sc_geo_z] for k in keys])
    vel = np.polyfit(t * 86400.0, xyz, 1)[0] if len(set(t)) > 1 else np.zeros(3)
    t_ref = (e.t_start + e.t_end) / 2
    pos = []
    for c, p in tracks:
        if len(p) >= 2:
            cd = np.cos(np.radians(p.dec.mean()))
            fx = np.polyfit(p.mjd - t_ref, p.ra * cd, 1)
            fy = np.polyfit(p.mjd - t_ref, p.dec, 1)
            pos.append((c.id, fx[1] / cd, fy[1], fx[0] * 3600 / 24, fy[0] * 3600 / 24))
        else:
            pos.append((c.id, c.ra, c.dec, np.nan, np.nan))
    ras = np.array([q[1] for q in pos])
    decs = np.array([q[2] for q in pos])
    ra0 = np.degrees(np.angle(np.exp(1j * np.radians(ras)).mean())) % 360
    dec0 = decs.mean()
    spread = max(_sep_arcsec(ra0, dec0, r, d) for r, d in zip(ras, decs)) / 3600
    return dict(group=group, mjd=t_ref, xobs=(e.sc_geo_x, e.sc_geo_y, e.sc_geo_z, *vel), ra0=ra0, dec0=dec0,
                hw=max(0.05, spread + 0.03), cands=pos)


def run_job(j, match_arcsec):
    try:
        objs, err = sb_ident(j["mjd"], j["xobs"], j["ra0"], j["dec0"], j["hw"]), ""
    except Exception as ex:  # record and continue
        objs, err = [], f"{type(ex).__name__}: {ex}"[:200]
    out = []
    for cid, ra, dec, vra, vdec in j["cands"]:
        near = sorted(({**o, "sep_arcsec": float(_sep_arcsec(ra, dec, o["ra"], o["dec"]))} for o in objs),
                      key=lambda o: o["sep_arcsec"])
        n0 = near[0] if near else {}
        out.append(dict(id=cid, group=j["group"], mjd_ref=j["mjd"], ra_ref=ra, dec_ref=dec,
                        cand_ra_rate=vra, cand_dec_rate=vdec, n_objects=len(objs), fov_hw_deg=j["hw"],
                        nearest=n0.get("name", ""), nearest_sep_arcsec=n0.get("sep_arcsec", np.nan),
                        nearest_V=n0.get("V", ""), nearest_ra_rate=n0.get("ra_rate"), nearest_dec_rate=n0.get("dec_rate"),
                        known_match=bool(n0.get("sep_arcsec", np.inf) <= match_arcsec), match_radius_arcsec=match_arcsec,
                        within_60arcsec=json.dumps([o for o in near if o["sep_arcsec"] <= 60]),
                        service="JPL sb_ident two-pass; observer = Roman geocentric ICRF state", error=err))
    return out

if __name__ == "__main__":
    main()
