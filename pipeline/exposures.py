"""Exposure table for a set of programs, from the ~50 kB L2 wcs.asdf files.

One row per L2 exposure (detector): key of the cal.asdf, program, detector,
filter, start/end MJD, exposure time, footprint centre + s_region polygon,
Roman's geocentric position (km, ICRS), dither/defocus info.
Appends to data/exposures.parquet (committed; ~100 B/row).

Usage: python -I pipeline/exposures.py 1049 1083 ...  [--threads 48]
"""
import argparse
import os
import sys
import warnings
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import asdf
import numpy as np
import pandas as pd
from astropy import units as u
from astropy.coordinates import get_body_barycentric
from astropy.time import Time
from botocore.config import Config

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fetch  # noqa: E402

warnings.filterwarnings("ignore")
REPO = Path(__file__).resolve().parent.parent
OUT = REPO / "data" / "exposures.parquet"
SKIP_FILTERS = {"dark", "grism", "prism"}


def read_meta(path):
    # raw types: skip building gWCS/Time objects (2x faster); we only need metadata
    with asdf.open(path, _force_raw_types=True, lazy_load=True) as af:
        m = af.tree["roman"]["meta"]
        poly = np.array(m["wcsinfo"]["s_region"].split()[2:], float).reshape(-1, 2)
        e = m["ephemeris"]
        return dict(
            t_start=Time(str(m["exposure"]["start_time"])).mjd, t_end=Time(str(m["exposure"]["end_time"])).mjd,
            exptime=float(m["exposure"]["exposure_time"]),
            filter=str(m["instrument"]["optical_element"]), detector=str(m["instrument"]["detector"]),
            ra_c=float(poly[:, 0].mean()), dec_c=float(poly[:, 1].mean()),
            s_region=" ".join(f"{v:.7f}" for v in poly.ravel()),
            sc_bary_km=[float(e["spatial_x"]), float(e["spatial_y"]), float(e["spatial_z"])],
            defocus=float(m["visit"].get("wfi_acm_z_defocus_size", 0) or 0),
            dither=str(m["visit"]["dither"].get("primary_name", "")),
            visit_type=str(m["visit"].get("type", "")),
            engineering_quality=str(m["exposure"].get("engineering_quality", "")),
        )


def read_chunk(keys):
    """Worker: download + parse a chunk of wcs files (threads for I/O)."""
    import boto3
    from botocore import UNSIGNED
    client = boto3.client("s3", config=Config(signature_version=UNSIGNED, region_name="us-east-1",
                                              max_pool_connections=16))
    tmp = fetch.SCRATCH / "wcs"
    tmp.mkdir(parents=True, exist_ok=True)

    def one(key):
        local = tmp / key.split("/")[-1]
        cal = key.replace("_wcs.asdf", "_cal.asdf")
        try:
            if not local.exists():
                client.download_file(fetch.BUCKET, key, str(local))
            row = read_meta(local)
        except Exception as ex:  # record and move on; a bad file must not stop the run
            return dict(key=cal, program=key.split("/")[2], error=f"{type(ex).__name__}: {ex}"[:200])
        finally:
            local.unlink(missing_ok=True)
        row.update(key=cal, program=key.split("/")[2], error="")
        return row

    with ThreadPoolExecutor(16) as ex:
        return list(ex.map(one, keys))


def finalize(rows):
    df = pd.DataFrame(rows)
    ok = df[df.error == ""].copy()
    if len(ok):
        # Roman geocentric position at mid-exposure (for asteroid parallax)
        tmid = Time(((ok.t_start + ok.t_end) / 2).values, format="mjd")
        earth = get_body_barycentric("earth", tmid).xyz.to(u.km).value.T
        sc = np.array(ok.sc_bary_km.tolist())
        ok["sc_geo_x"], ok["sc_geo_y"], ok["sc_geo_z"] = (sc - earth).T
        ok = ok.drop(columns="sc_bary_km")
    return pd.concat([ok, df[df.error != ""]], ignore_index=True).drop(columns="sc_bary_km", errors="ignore")


def main():
    from concurrent.futures import ProcessPoolExecutor, as_completed
    ap = argparse.ArgumentParser()
    ap.add_argument("programs", nargs="+")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--chunk", type=int, default=500)
    a = ap.parse_args()

    man = pd.read_parquet(REPO / "data" / "manifest.parquet", columns=["program", "suffix", "filter", "key"])
    done = pd.read_parquet(OUT) if OUT.exists() else pd.DataFrame(columns=["key"])
    todo = man[man.program.isin(a.programs) & (man.suffix == "wcs") & ~man["filter"].isin(SKIP_FILTERS)]
    todo = todo[~todo.key.str.replace("_wcs.asdf", "_cal.asdf").isin(done.key)].key.tolist()
    print(f"{len(todo):,} wcs files to read ({len(done):,} already in table)", flush=True)
    chunks = [todo[i:i + a.chunk] for i in range(0, len(todo), a.chunk)]

    pending = []
    with ProcessPoolExecutor(a.workers) as ex:
        futs = [ex.submit(read_chunk, c) for c in chunks]
        for i, f in enumerate(as_completed(futs)):
            pending += f.result()
            if len(pending) >= 2000 or i + 1 == len(futs):
                done = pd.concat([done, finalize(pending)], ignore_index=True) if len(done) else finalize(pending)
                done.to_parquet(OUT, index=False)  # checkpoint: reruns resume from here
                pending = []
                print(f"  {len(done):,} rows, {int((done.error != '').sum())} errors", flush=True)
    print(f"done -> {OUT}")


if __name__ == "__main__":
    main()
