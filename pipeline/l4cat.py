"""Load STScI's official per-exposure L4 source catalogs (…_cat.parquet, ~6 MB)
and normalize them to the pipeline's standard columns.

These are PSF-fitted (romancal source_catalog) and recover saturated stars;
astrometry vs Gaia DR3 ~9 mas median on the Carina pilot (ours: ~25 mas),
so they are the default input. Fluxes are nJy.

Standard columns: ra, dec, x, y, mag (AB, PSF), magerr, snr, clean, point_like,
edge_dist, mjd_mid, filter, detector, program, s3_key.
"""
import os
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
from astropy.time import Time

BUCKET = "stpubdata"
SCRATCH = Path(os.environ.get("ROMAN_SCRATCH", "/tmp/roman_scratch"))
NX = NY = 4088

# Roman DQ bits that disqualify a measurement. JUMP_DET (cosmic ray detected and
# corrected in the ramp; ~87% of sources in the crowded Bulge) and WARM are tolerated.
DQ = dict(DO_NOT_USE=0, SATURATED=1, GW_AFFECTED=4, DEAD=10, HOT=11, NO_GAIN_VALUE=19, OTHER_BAD_PIXEL=30)
BAD_BITS = sum(1 << b for b in DQ.values())
# Movers trail across many pixels and image_flags ORs the whole segment, so a single
# HOT/DEAD pixel under a trail would veto it (2015 TA76 lost 3 of 4 points this way).
# For mover candidates reject only saturation and ghost-affected data; the
# time-shuffled null test measures what the looser cut lets through.
MOVER_BAD_BITS = (1 << DQ["SATURATED"]) | (1 << DQ["GW_AFFECTED"])
# photutils PSF flag 1 = some fit-window pixels masked (benign); 2+ = fit problems


def cal_to_cat_key(cal_key):
    """roman/public/P/L2/<stem>_cal.asdf -> roman/public/P/L4/<stem>_cat.parquet"""
    return cal_key.replace("/L2/", "/L4/").replace("_cal.asdf", "_cat.parquet")


def load(cat_key, client):
    local = SCRATCH / "cat" / cat_key.split("/")[-1]
    local.parent.mkdir(parents=True, exist_ok=True)
    if not local.exists():
        client.download_file(BUCKET, cat_key, str(local))
    t = pq.read_table(local)
    md = {k.decode(): v.decode() for k, v in t.schema.metadata.items() if not k.startswith(b"table_meta")}
    o = t.to_pandas()

    have_psf = o.ra_psf.notna() & o.psf_flux.notna()
    ra = np.where(have_psf, o.ra_psf, o.ra)
    dec = np.where(have_psf, o.dec_psf, o.dec)
    x = np.where(have_psf, o.x_psf, o.x_centroid)
    y = np.where(have_psf, o.y_psf, o.y_centroid)
    flux = np.where(have_psf, o.psf_flux, o.kron_flux)
    ferr = np.where(have_psf, o.psf_flux_err, o.kron_flux_err)
    with np.errstate(divide="ignore", invalid="ignore"):
        mag = -2.5 * np.log10(flux * 1e-9 / 3631.0)
        magerr = 1.0857 * ferr / flux
        snr = flux / ferr
    t0 = Time(md["roman.meta.exposure.start_time"]).mjd
    t1 = Time(md["roman.meta.exposure.end_time"]).mjd
    df = pd.DataFrame(dict(
        ra=ra, dec=dec, x=x, y=y, mag=mag, magerr=magerr, snr=snr,
        flux_njy=flux, image_flags=o.image_flags.values, psf_flags=o.psf_flags.values,
        is_extended=o.is_extended.values, fwhm=o.fwhm.values, ellipticity=o.ellipticity.values,
        nn_distance=o.nn_distance.values,
    ))
    df["edge_dist"] = np.minimum.reduce([df.x, df.y, NX - 1 - df.x, NY - 1 - df.y])
    df["clean"] = ((df.image_flags.astype("int64") & BAD_BITS) == 0) & (df.psf_flags == 0) & np.isfinite(df.mag) & (df.edge_dist >= 20)
    df["point_like"] = ~df.is_extended
    df["mover_ok"] = (((df.image_flags.astype("int64") & MOVER_BAD_BITS) == 0) & df.psf_flags.isin([0, 1])
                      & np.isfinite(df.mag) & (df.edge_dist >= 20))
    df["mjd_mid"] = (t0 + t1) / 2
    df["filter"] = md["roman.meta.instrument.optical_element"]
    df["detector"] = md["roman.meta.instrument.detector"]
    df["program"] = int(md["roman.meta.observation.program"])
    df["s3_key"] = cat_key
    return df
