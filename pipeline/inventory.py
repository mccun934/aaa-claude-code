"""Build a manifest of every object under s3://stpubdata/roman/public/.

Writes data/manifest.parquet with one row per object and parsed filename fields.
Anonymous (unsigned) access; no AWS account needed.

Usage: python -I pipeline/inventory.py [--out data/manifest.parquet]
"""
import argparse
import re
from pathlib import Path

import boto3
import pandas as pd
from botocore import UNSIGNED
from botocore.config import Config

BUCKET = "stpubdata"
PREFIX = "roman/public/"

# r<program5><plan2><pass3><segment3><obs3><visit3>_<exposure4>_wfi<det2>_<filter>_<suffix>.<ext>
# e.g. r0100601001001001001_0001_wfi01_f213_cal.asdf
L2_RE = re.compile(
    r"r(?P<visit_id>\d{19})_(?P<exposure>\d{4})_wfi(?P<detector>\d{2})_(?P<filter>[a-z0-9]+)_(?P<suffix>[a-z_]+)\.(?P<ext>\w+)$"
)


def s3_client():
    return boto3.client("s3", config=Config(signature_version=UNSIGNED, region_name="us-east-1"))


def list_all(client):
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=BUCKET, Prefix=PREFIX):
        for obj in page.get("Contents", []):
            yield obj["Key"], obj["Size"], obj["LastModified"]


def parse(key):
    parts = key[len(PREFIX):].split("/")
    row = {"program": parts[0], "level": parts[1] if len(parts) > 2 else None, "filename": parts[-1]}
    m = L2_RE.match(parts[-1])
    if m:
        row.update(m.groupdict())
        vid = m["visit_id"]
        row.update(plan=vid[5:7], pass_=vid[7:10], segment=vid[10:13], observation=vid[13:16], visit=vid[16:19])
    else:
        # L3/L4 and other products: keep suffix/ext best-effort
        stem, _, ext = parts[-1].rpartition(".")
        row.update(ext=ext, suffix=stem.rsplit("_", 1)[-1] if "_" in stem else stem)
    return row


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="data/manifest.parquet")
    args = ap.parse_args()

    rows = []
    for key, size, modified in list_all(s3_client()):
        r = parse(key)
        r.update(key=key, size=size, last_modified=modified)
        rows.append(r)
    df = pd.DataFrame(rows)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(args.out, index=False)
    print(f"{len(df):,} objects, {df['size'].sum() / 1e12:.3f} TB -> {args.out}")


if __name__ == "__main__":
    main()
