"""Extract a point-source catalog from one Roman WFI L2 cal.asdf file.

Detection: photutils DAOStarFinder on a background-subtracted image.
Photometry: circular apertures r=1.5 and r=3 px; AB magnitudes from
meta.photometry (MJy/sr per DN/s) — r=3 aperture, *no* aperture correction
(record it as mag_ap3; apply corrections downstream).
Quality columns: DQ flags within r=3, edge distance, concentration
F(1.5)/F(3), sharpness/roundness from DAOStarFinder.

Usage: python -I pipeline/extract.py <cal.asdf> <out.parquet> [--nsigma 5]
"""
import argparse
import warnings

import numpy as np
import pandas as pd
import roman_datamodels as rdm
from astropy.stats import SigmaClip
from photutils.aperture import CircularAperture, aperture_photometry
from photutils.background import Background2D, MedianBackground
from photutils.detection import DAOStarFinder

warnings.filterwarnings("ignore")

FWHM_PX = {"F062": 1.3, "F087": 1.4, "F106": 1.5, "F129": 1.6, "F146": 1.7, "F158": 1.8, "F184": 2.0, "F213": 2.2}
EDGE_PX = 20  # cal images include 4-px reference border already trimmed to 4088


def ab_mag(flux_dn_s, conv_mjy_sr, pixel_area_sr):
    jy = flux_dn_s * conv_mjy_sr * 1e6 * pixel_area_sr
    with np.errstate(divide="ignore", invalid="ignore"):
        return -2.5 * np.log10(jy / 3631.0)


def extract(path, nsigma=5.0):
    m = rdm.open(path)
    data = np.asarray(m.data, dtype=np.float32)
    err = np.asarray(m.err, dtype=np.float32)
    dq = np.asarray(m.dq)
    filt = str(m.meta.instrument.optical_element)
    fwhm = FWHM_PX.get(filt, 2.0)

    bad = (dq != 0) | ~np.isfinite(data)
    bkg = Background2D(data, (128, 128), filter_size=(3, 3), mask=bad,
                       sigma_clip=SigmaClip(sigma=3.0), bkg_estimator=MedianBackground())
    sub = data - bkg.background
    sub[~np.isfinite(sub)] = 0.0

    finder = DAOStarFinder(fwhm=fwhm, threshold=nsigma * bkg.background_rms_median,
                           exclude_border=True)
    src = finder(sub, mask=bad)
    if src is None or len(src) == 0:
        return pd.DataFrame(), m

    xy = np.column_stack([src["x_centroid"], src["y_centroid"]])
    var = np.where(np.isfinite(err), err, 0.0) ** 2
    out = {}
    for r, tag in [(1.5, "ap15"), (3.0, "ap3")]:
        ap = CircularAperture(xy, r=r)
        ph = aperture_photometry(sub, ap)
        ev = aperture_photometry(var, ap)
        out[f"flux_{tag}"] = np.asarray(ph["aperture_sum"])
        out[f"fluxerr_{tag}"] = np.sqrt(np.asarray(ev["aperture_sum"]))
    # DQ: OR of flags inside r=3
    dqap = CircularAperture(xy, r=3.0).to_mask(method="center")
    dq_or = np.array([np.bitwise_or.reduce(mk.get_values(dq).astype(np.int64)) if mk.get_values(dq).size else 0
                      for mk in dqap])

    ny, nx = data.shape
    x, y = xy[:, 0], xy[:, 1]
    ra, dec = m.meta.wcs(x, y)
    ph = m.meta.photometry
    df = pd.DataFrame({
        "x": x, "y": y, "ra": ra, "dec": dec,
        "flux_ap15": out["flux_ap15"], "flux_ap3": out["flux_ap3"],
        "fluxerr_ap3": out["fluxerr_ap3"],
        "snr_ap3": out["flux_ap3"] / out["fluxerr_ap3"],
        "mag_ap3": ab_mag(out["flux_ap3"], ph.conversion_megajanskys, ph.pixel_area),
        "conc": out["flux_ap15"] / out["flux_ap3"],
        "peak": np.asarray(src["peak"]),
        "sharpness": np.asarray(src["sharpness"]),
        "roundness1": np.asarray(src["roundness1"]),
        "dq_or": dq_or,
        "edge_dist": np.minimum.reduce([x, y, nx - 1 - x, ny - 1 - y]),
    })
    df["clean"] = (df.dq_or == 0) & (df.edge_dist >= EDGE_PX) & (df.snr_ap3 >= nsigma)
    # standard columns shared with pipeline/l4cat.py
    df["mag"], df["snr"] = df.mag_ap3, df.snr_ap3
    df["point_like"] = df.sharpness.between(0.4, 0.95) & (df.roundness1.abs() < 0.5)
    meta = dict(filename=str(m.meta.filename), program=int(m.meta.observation.program),
                detector=str(m.meta.instrument.detector), filter=filt,
                mjd_mid=float((m.meta.exposure.start_time.mjd + m.meta.exposure.end_time.mjd) / 2),
                exptime=float(m.meta.exposure.exposure_time),
                bkg_median=float(bkg.background_median), bkg_rms=float(bkg.background_rms_median))
    for k, v in meta.items():
        df[k] = v
    return df, m


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cal")
    ap.add_argument("out")
    ap.add_argument("--nsigma", type=float, default=5.0)
    a = ap.parse_args()
    df, _ = extract(a.cal, a.nsigma)
    df.to_parquet(a.out, index=False)
    print(f"{len(df):,} sources ({df['clean'].sum():,} clean) -> {a.out}")


if __name__ == "__main__":
    main()
