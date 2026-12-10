"""Stream an L2 cal.asdf from the public bucket, extract its catalog, delete the image.

Catalogs are cached at catalogs/<program>/<stem>.parquet, so reruns are cheap.
"""
import os
import sys
from pathlib import Path

import boto3
from botocore import UNSIGNED
from botocore.config import Config

sys.path.insert(0, str(Path(__file__).resolve().parent))
from extract import extract  # noqa: E402

BUCKET = "stpubdata"
REPO = Path(__file__).resolve().parent.parent
SCRATCH = Path(os.environ.get("ROMAN_SCRATCH", "/tmp/roman_scratch"))


def s3():
    return boto3.client("s3", config=Config(signature_version=UNSIGNED, region_name="us-east-1"))


def catalog_for(key, client=None, nsigma=5.0, keep_image=False):
    """Return path to the catalog parquet for S3 key `key` (a *_cal.asdf)."""
    program = key.split("/")[2]
    stem = key.split("/")[-1].replace("_cal.asdf", "")
    out = REPO / "catalogs" / program / f"{stem}.parquet"
    if out.exists():
        return out
    out.parent.mkdir(parents=True, exist_ok=True)
    dl = SCRATCH / "cal"
    dl.mkdir(parents=True, exist_ok=True)
    img = dl / key.split("/")[-1]
    if not img.exists():
        (client or s3()).download_file(BUCKET, key, str(img))
    df, _ = extract(str(img), nsigma)
    df["s3_key"] = key
    df.to_parquet(out, index=False)
    if not keep_image:
        img.unlink()
    return out
