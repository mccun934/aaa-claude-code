"""Wide-field view of one candidate: the whole detector photo plus star-locked frames.

Uses the exposures that share one dither position (same exposure number), so the
sky stays put and the object moves. Writes reports/wide/<id>/{full,sky0..n}.webp
and wide.json. Downloads ~207 MB per exposure and deletes each image after use.

    ROMAN_SCRATCH=... python -I pipeline/wideview.py RWC-1020-0101
"""

import argparse
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import boto3
import numpy as np
import pandas as pd
import roman_datamodels as rdm
from astropy.visualization import ZScaleInterval
from botocore import UNSIGNED
from botocore.config import Config
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
SCRATCH = Path(os.environ.get("ROMAN_SCRATCH", "/tmp/roman_scratch")) / "wide"
H = 240  # half-width of the star-locked frames, px


def to_image(d, lo, hi):
    """asinh stretch; same orientation as cutouts.png (y up)."""
    v = np.clip((np.nan_to_num(d, nan=lo) - lo) / (hi - lo), 0, None)
    v = np.clip(np.arcsinh(3 * v) / np.arcsinh(30), 0, 1)
    return Image.fromarray((255 * v[::-1]).astype(np.uint8))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("id")
    a = ap.parse_args()
    p = pd.DataFrame(json.loads((ROOT / "candidates" / a.id / "evidence.json").read_text())["points"]).sort_values("mjd")
    p["exp"] = p.cat_key.str.extract(r"_(\d{4})_wfi")[0]
    best = p.groupby("exp").snr.agg(["size", "median"]).sort_values(["size", "median"]).index[-1]
    p = p[p.exp == best].reset_index(drop=True)
    full_i = int(p.snr.idxmax())
    ra0, dec0 = p.ra.mean(), p.dec.mean()
    out = ROOT / "reports" / "wide" / a.id
    out.mkdir(parents=True, exist_ok=True)
    SCRATCH.mkdir(parents=True, exist_ok=True)
    s3 = boto3.client("s3", config=Config(signature_version=UNSIGNED))
    keys = [k.replace("/L4/", "/L2/").replace("_cat.parquet", "_cal.asdf") for k in p.cat_key]
    with ThreadPoolExecutor(6) as ex:
        list(ex.map(lambda k: s3.download_file("stpubdata", k, str(SCRATCH / k.rsplit("/", 1)[-1])), keys))
    frames, full = [], None
    for i, r in p.iterrows():
        key = keys[i]
        local = SCRATCH / key.rsplit("/", 1)[-1]
        m = rdm.open(str(local))
        d = np.asarray(m.data).astype(np.float32)
        cx, cy = (int(round(float(v))) for v in m.meta.wcs.numerical_inverse(ra0, dec0))
        px, py = (float(v) for v in m.meta.wcs.numerical_inverse(r.ra, r.dec))
        print(i, r["filter"], d.shape, "centre", cx, cy, "wcs-catalog offset px", round(px - r.x, 2), round(py - r.y, 2))
        lo, hi = ZScaleInterval().get_limits(d[::4, ::4])
        x0, y0 = cx - H, cy - H
        assert x0 >= 0 and y0 >= 0 and x0 + 2 * H <= d.shape[1] and y0 + 2 * H <= d.shape[0], "too close to the edge"
        c = d[y0:y0 + 2 * H, x0:x0 + 2 * H]
        med = np.nanmedian(c)
        sig = 1.4826 * np.nanmedian(np.abs(c - med))
        # linear and hard, like cutouts.png: these objects are only a few sigma per pixel
        v = np.clip((np.nan_to_num(c, nan=med) - med + 2 * sig) / (8 * sig), 0, 1)
        Image.fromarray((255 * v[::-1]).astype(np.uint8)).save(out / f"sky{i}.webp", quality=80, method=6)
        frames.append(dict(minutes=round((r.mjd - p.mjd[0]) * 1440), filter=r["filter"], key=key,
                           x=(r.x - x0 + .5) / (2 * H), y=1 - (r.y - y0 + .5) / (2 * H)))
        if i == full_i:
            to_image(d, lo, hi).save(out / "full.webp", quality=60, method=6)
            full = dict(frame=i, size=d.shape[0], x=(r.x + .5) / d.shape[1], y=1 - (r.y + .5) / d.shape[0],
                        box=[x0 / d.shape[1], 1 - (y0 + 2 * H) / d.shape[0], 2 * H / d.shape[1]])
        m.close()
        local.unlink()
    (out / "wide.json").write_text(json.dumps(dict(id=a.id, frames=frames, full=full, arcsec=2 * H * 0.11), indent=1))


if __name__ == "__main__":
    main()
