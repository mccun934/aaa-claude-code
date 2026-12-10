"""False-alarm calibration for the mover scan.

Compares real unknown >=4-point tracks with time-shuffled null tracks, per program,
after the same cuts vet.py uses for tier A (within-filter mag std, fit rms, motion
envelope). Null counts are scaled to the whole scan: x (groups / null groups) / trials.

    python3 -I pipeline/nullrate.py --scan-dir candidates/scan
"""
import argparse
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from vet import MAX_RMS_A, SCAN, in_envelope, load_tracks, motion_envelope  # noqa: E402


def table(scan_dir, max_mag_std=0.3, trials=5):
    tracks = load_tracks(scan_dir)
    groups = pd.read_parquet(scan_dir / "groups.parquet")
    nulls = pd.read_parquet(scan_dir / "nulls.parquet")
    env = motion_envelope(tracks)
    t = tracks.drop_duplicates(["group", "track"])
    t = t[(t.n >= 4) & t.passes_mag.astype(bool) & (t.known_id == "")]
    nulls = nulls[(nulls.n >= 4) & (nulls.mag_std <= max_mag_std)]
    rows = []
    for prog, g in groups.groupby("program"):
        prog = str(prog)
        ng = int(g.null_run.astype(bool).sum())
        scale = len(g) / max(ng, 1) / trials
        e = env.get(prog)

        def counts(d):
            a = d.rms_arcsec <= MAX_RMS_A
            inenv = [in_envelope(r, p, e) for r, p in zip(d.rate_arcsec_h, d.pa_deg)] if e else [False] * len(d)
            return len(d), int(a.sum()), int((a & pd.Series(inenv, index=d.index)).sum())

        real = counts(t[t.group.str.split("_").str[0] == prog])
        nul = counts(nulls[nulls.group.str.split("_").str[0] == prog])
        rows.append(dict(program=prog, groups=len(g), null_groups=ng, median_nn_px=g.median_nn_px.median(),
                         real_n4=real[0], null_n4=nul[0] * scale,
                         real_rms=real[1], null_rms=nul[1] * scale,
                         real_tierA=real[2], null_tierA=nul[2] * scale,
                         envelope_from_known=(e or {}).get("n_known", 0)))
    out = pd.DataFrame(rows)
    out["tierA_purity"] = (1 - out.null_tierA / out.real_tierA.clip(lower=1)).clip(lower=0)
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--scan-dir", default=str(SCAN))
    a = ap.parse_args()
    print(table(Path(a.scan_dir)).round(2).to_string(index=False))
