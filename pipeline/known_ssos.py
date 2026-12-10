"""Predict known solar-system objects in Roman exposures (IMCCE SkyBoT) and check
whether each exposure's catalog recovered them.

SkyBoT returns *geocentric* positions; Roman orbits L2 (~1.5e6 km), which shifts
a main-belt asteroid by up to ~0.2 deg. We correct with the spacecraft's
barycentric ephemeris from the file metadata (meta.ephemeris, km, ICRS/BCRS).

Used for: (a) positive control of mover searches, (b) the "known object?" step
of the false-positive checklist for any moving candidate.

Usage: python -I pipeline/known_ssos.py --keys-file keys.txt --out candidates/known_ssos_<tag>.parquet
"""
import argparse
import io
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import requests
from astropy import units as u
from astropy.coordinates import SkyCoord, get_body_barycentric
from astropy.time import Time
from matplotlib.path import Path as MplPath

sys.path.insert(0, str(Path(__file__).resolve().parent))
import l4cat  # noqa: E402
from fetch import s3  # noqa: E402

SKYBOT = "https://ssp.imcce.fr/webservices/skybot/api/conesearch.php"
AU_KM = 149597870.7


def skybot(jd, ra, dec, radius_deg):
    r = requests.get(SKYBOT, params={"-ep": f"{jd:.6f}", "-ra": ra, "-dec": dec, "-rd": radius_deg,
                                     "-mime": "text", "-output": "basic", "-loc": "500", "-objFilter": "111"},
                     timeout=120)
    r.raise_for_status()
    lines = [ln for ln in r.text.splitlines() if ln and not ln.startswith("#")]
    rows = []
    for ln in lines:
        f = [x.strip() for x in ln.split("|")]
        c = SkyCoord(f[2], f[3], unit=(u.hourangle, u.deg))
        rows.append(dict(num=f[0], name=f[1], ra_geo=c.ra.deg, dec_geo=c.dec.deg, cls=f[4], V=float(f[5]),
                         pos_err_arcsec=float(f[6]), dra_cosd=float(f[8]), ddec=float(f[9]), dg_au=float(f[10])))
    return pd.DataFrame(rows)


def to_observer(ra, dec, dg_au, obs_geo_km):
    """Geocentric RA/Dec + distance -> as seen from an observer at obs_geo_km (ICRS, km)."""
    ra, dec = np.radians(ra), np.radians(dec)
    v = dg_au[:, None] * AU_KM * np.column_stack([np.cos(dec) * np.cos(ra), np.cos(dec) * np.sin(ra), np.sin(dec)])
    v = v - obs_geo_km[None, :]
    r = np.linalg.norm(v, axis=1)
    return (np.degrees(np.arctan2(v[:, 1], v[:, 0])) % 360, np.degrees(np.arcsin(v[:, 2] / r)))


def exposure_meta(cal_key, client):
    """Mid-time, Roman geocentric position (km), footprint polygon — from the ~50 kB L2 wcs.asdf
    (the L4 catalogs don't carry meta.ephemeris)."""
    import asdf
    wk = cal_key.replace("_cal.asdf", "_wcs.asdf")
    local = l4cat.SCRATCH / "wcs" / wk.split("/")[-1]
    local.parent.mkdir(parents=True, exist_ok=True)
    if not local.exists():
        client.download_file(l4cat.BUCKET, wk, str(local))
    with asdf.open(local) as af:
        m = af.tree["roman"]["meta"]
        t0, t1 = Time(m["exposure"]["start_time"]), Time(m["exposure"]["end_time"])
        e = m["ephemeris"]
        sc = np.array([e["spatial_x"], e["spatial_y"], e["spatial_z"]], float)
        poly = np.array(m["wcsinfo"]["s_region"].split()[2:], float).reshape(-1, 2)
    tmid = t0 + (t1 - t0) / 2
    earth = get_body_barycentric("earth", tmid).xyz.to(u.km).value
    return tmid, sc - earth, poly


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--keys-file", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--match-arcsec", type=float, default=0.5)
    a = ap.parse_args()
    keys = [k.strip() for k in open(a.keys_file) if k.strip()]
    client = s3()

    cats, metas = [], []
    for k in keys:
        ck = l4cat.cal_to_cat_key(k)
        cats.append(l4cat.load(ck, client))
        metas.append(exposure_meta(k, client))
    poly0 = metas[0][2]
    ra_c, dec_c = poly0[:, 0].mean(), poly0[:, 1].mean()
    t_ref = metas[0][0]
    sso = skybot(t_ref.jd, ra_c, dec_c, 0.8)  # wide: Roman-vs-geocentre parallax up to ~0.2 deg
    print(f"SkyBoT: {len(sso)} known objects within 0.8 deg (geocentric) at {t_ref.isot}")
    if sso.empty:
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame().to_parquet(a.out, index=False)
        return

    rows = []
    for k, cat, (tmid, obs_geo, poly) in zip(keys, cats, metas):
        dt_h = (tmid - t_ref).to(u.hour).value
        dec_g = sso.dec_geo + sso.ddec * dt_h / 3600
        ra_g = sso.ra_geo + sso.dra_cosd * dt_h / 3600 / np.cos(np.radians(sso.dec_geo))
        ra_o, dec_o = to_observer(ra_g.values, dec_g.values, sso.dg_au.values, obs_geo)
        inside = MplPath(poly).contains_points(np.column_stack([ra_o, dec_o]))
        if not inside.any():
            continue
        cc = SkyCoord(cat.ra.values * u.deg, cat.dec.values * u.deg)
        pc = SkyCoord(ra_o[inside] * u.deg, dec_o[inside] * u.deg)
        idx, sep, _ = pc.match_to_catalog_sky(cc)
        for j, (si, ii) in enumerate(zip(sep.arcsec, idx)):
            s = sso[inside].iloc[j]
            hit = si <= a.match_arcsec
            rows.append(dict(exposure=k.split("/")[-1].replace("_cal.asdf", ""), mjd=tmid.mjd, name=s["name"],
                             num=s.num, V=s.V, rate_arcsec_h=float(np.hypot(s.dra_cosd, s.ddec)),
                             ra_pred=ra_o[inside][j], dec_pred=dec_o[inside][j], sep_arcsec=float(si),
                             recovered=bool(hit), cat_mag=float(cat.mag.iloc[ii]) if hit else np.nan,
                             cat_clean=bool(cat.clean.iloc[ii]) if hit else False))
    df = pd.DataFrame(rows)
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(a.out, index=False)
    if df.empty:
        print("no known objects on these exposures")
        return
    g = df.groupby(["name", "V", "rate_arcsec_h"]).agg(n_exp=("recovered", "size"), n_rec=("recovered", "sum"),
                                                        med_sep=("sep_arcsec", "median"), mag=("cat_mag", "median"))
    print(g.sort_values("V").to_string())


if __name__ == "__main__":
    main()
