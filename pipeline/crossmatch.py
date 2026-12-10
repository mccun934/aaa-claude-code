"""Cross-match a Roman source catalog against Gaia DR3.

Gaia positions (epoch J2016.0) are propagated with proper motion to the Roman
exposure epoch before matching. Adds columns gaia_source_id, gaia_sep_arcsec,
gaia_g, gaia_pm, gaia_dra/ddec (Roman - Gaia@epoch, mas), and saves the Gaia
cone used (for 'Gaia source not seen by Roman' checks).

Usage: python -I pipeline/crossmatch.py <catalog.parquet> [--radius-arcsec 0.3]
"""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd
from astropy import units as u
from astropy.coordinates import SkyCoord
from astropy.time import Time
from astroquery.gaia import Gaia

Gaia.ROW_LIMIT = -1


def gaia_cone(ra, dec, radius_deg):
    q = f"""SELECT source_id, ra, dec, pmra, pmdec, parallax, phot_g_mean_mag, bp_rp, ruwe,
                   astrometric_params_solved
            FROM gaiadr3.gaia_source
            WHERE 1=CONTAINS(POINT('ICRS', ra, dec), CIRCLE('ICRS', {ra}, {dec}, {radius_deg}))"""
    return Gaia.launch_job_async(q).get_results().to_pandas()


def propagate(g, mjd):
    dt_yr = (Time(mjd, format="mjd").jyear - 2016.0)
    pmra = np.nan_to_num(g.pmra.values)   # mas/yr, includes cos(dec)
    pmdec = np.nan_to_num(g.pmdec.values)
    dec = g.dec.values + pmdec * dt_yr / 3.6e6
    ra = g.ra.values + pmra * dt_yr / 3.6e6 / np.cos(np.radians(g.dec.values))
    return ra, dec


def crossmatch(cat, radius_arcsec=0.3, cache=None):
    ra0, dec0 = cat.ra.mean(), cat.dec.mean()
    rad = float(np.hypot((cat.ra.max() - cat.ra.min()) * np.cos(np.radians(dec0)),
                         cat.dec.max() - cat.dec.min())) / 2 + 0.01
    if cache and Path(cache).exists():
        g = pd.read_parquet(cache)
    else:
        g = gaia_cone(ra0, dec0, rad)
        if cache:
            g.to_parquet(cache, index=False)
    g["ra_ep"], g["dec_ep"] = propagate(g, cat.mjd_mid.iloc[0])

    rc = SkyCoord(cat.ra.values * u.deg, cat.dec.values * u.deg)
    gc = SkyCoord(g.ra_ep.values * u.deg, g.dec_ep.values * u.deg)
    idx, sep, _ = rc.match_to_catalog_sky(gc)
    ok = sep.arcsec <= radius_arcsec
    # keep only the closest Roman source per Gaia source (one-to-one)
    cand = pd.DataFrame({"i": np.arange(len(cat)), "g": idx, "s": sep.arcsec})[ok]
    best = cand.sort_values("s").drop_duplicates("g")["i"].values
    keep = np.zeros(len(cat), bool)
    keep[best] = True

    m = g.iloc[idx]
    cat = cat.copy()
    cat["gaia_source_id"] = np.where(keep, m.source_id.values, -1)
    cat["gaia_sep_arcsec"] = np.where(keep, sep.arcsec, np.nan)
    cat["gaia_g"] = np.where(keep, m.phot_g_mean_mag.values, np.nan)
    cat["gaia_bp_rp"] = np.where(keep, m.bp_rp.values, np.nan)
    cat["gaia_pm"] = np.where(keep, np.hypot(m.pmra.values, m.pmdec.values), np.nan)
    cat["gaia_ruwe"] = np.where(keep, m.ruwe.values, np.nan)
    cosd = np.cos(np.radians(cat.dec.values))
    cat["gaia_dra_mas"] = np.where(keep, (cat.ra.values - m.ra_ep.values) * cosd * 3.6e6, np.nan)
    cat["gaia_ddec_mas"] = np.where(keep, (cat.dec.values - m.dec_ep.values) * 3.6e6, np.nan)
    return cat, g


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("catalog")
    ap.add_argument("--radius-arcsec", type=float, default=0.3)
    a = ap.parse_args()
    cat = pd.read_parquet(a.catalog)
    cache = a.catalog.replace(".parquet", "_gaia.parquet")
    out, g = crossmatch(cat, a.radius_arcsec, cache)
    out.to_parquet(a.catalog, index=False)
    n = (out.gaia_source_id >= 0).sum()
    print(f"Gaia cone: {len(g):,} sources; matched {n:,} of {len(out):,} Roman sources")
    mm = out[out.gaia_source_id >= 0]
    print(f"median offset dRA={mm.gaia_dra_mas.median():.1f} mas dDec={mm.gaia_ddec_mas.median():.1f} mas, "
          f"MAD sep={mm.gaia_sep_arcsec.median()*1000:.1f} mas")


if __name__ == "__main__":
    main()
