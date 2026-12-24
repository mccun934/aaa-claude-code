"""Build reports/index.html: every report and the candidate pictures in one clickable page.

Sources: reports/parts/template.html (layout + plain-language pages),
reports/parts/{first-test,big-search,double-check}.html (full technical reports),
reports/review.json (ids, grades and notes of the visually reviewed candidates),
candidates/<id>/{evidence.json,cutouts.png} and reports/wide/ (from wideview.py). Output is self-contained.

    python -I pipeline/build_reports.py
"""

import base64
import io
import json
import re
from pathlib import Path

import pandas as pd
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
REP, PARTS = ROOT / "reports", ROOT / "reports" / "parts"
# frame positions inside cutouts.png as drawn by vet.py (6 columns, 2 rows)
X0, Y0, SIZE = [23, 306, 588, 871, 1153, 1436], [99, 433], 258
REPORTS = ["first-test", "big-search", "double-check"]
LINKS = {"2026-12-10.md": "#first-test", "2026-12-10-movers-scan.md": "#big-search", "2026-12-13.md": "#double-check"}


def uri(data, mime):
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def sprite(cid, n):
    """Repack the frames of cutouts.png into a gap-free 6x2 sheet."""
    src = Image.open(ROOT / "candidates" / cid / "cutouts.png").convert("RGB")
    out = Image.new("RGB", (6 * SIZE, 2 * SIZE), "#1d1b20")
    for k in range(n):
        x, y = X0[k % 6], Y0[k // 6]
        f = src.crop((x, y, x + SIZE, y + SIZE))
        # frames cut by the detector edge are narrower: darken the white margin
        cols = [c for c in range(SIZE) if f.crop((c, 0, c + 1, SIZE)).getextrema() != ((255, 255),) * 3]
        out.paste(f.crop((cols[0], 0, cols[-1] + 1, SIZE)), (k % 6 * SIZE + cols[0], k // 6 * SIZE))
    buf = io.BytesIO()
    out.save(buf, "WEBP", quality=72, method=6)
    return uri(buf.getvalue(), "image/webp")


def stem(key):
    return re.sub(r"_(cal\.asdf|cat\.parquet)$", "", key.rsplit("/", 1)[-1])


def candidate(cid, grade, plain, tech, mpc):
    ev = json.loads((ROOT / "candidates" / cid / "evidence.json").read_text())
    pts = pd.DataFrame(ev["points"]).sort_values("mjd")
    when = {stem(k): t for k, t in zip(pts.cat_key, pts.mjd)}
    shown = [when[stem(d["cal_key"])] for d in ev["cutout_dq"]]
    near = "none in the queried field"
    if cid in mpc.index and pd.notna(mpc.loc[cid].nearest_sep_arcsec):
        near = f"{mpc.loc[cid].nearest}, {mpc.loc[cid].nearest_sep_arcsec:.0f}″ away, different motion"
    return dict(
        id=cid, grade=grade, plain=plain, tech=tech, near=near, n=len(pts),
        minutes=round((pts.mjd.max() - pts.mjd.min()) * 1440),
        t=[round((t - pts.mjd.min()) * 1440) for t in shown],
        rate=round(ev["rate_arcsec_h"], 1), pa=round(ev["pa_deg"]), mag=round(ev["mean_mag_ab"], 1),
        rms=round(ev["fit_rms_arcsec"], 3), trail=ev["checklist"]["trail_consistent_with_motion"]["fwhm_ratio"],
        img=sprite(cid, len(shown)),
    )


def wide():
    """Wide-field views made by wideview.py, one per folder in reports/wide/."""
    out = []
    for d in sorted((REP / "wide").glob("*/")):
        w = json.loads((d / "wide.json").read_text())
        w["sky"] = [uri((d / f"sky{i}.webp").read_bytes(), "image/webp") for i in range(len(w["frames"]))]
        w["img"] = uri((d / "full.webp").read_bytes(), "image/webp")
        out.append(w)
    return out


def report(name):
    t = (PARTS / f"{name}.html").read_text()
    t = re.sub(r"<h1.*?</h1>", "", t, flags=re.S)
    t = re.sub(r"(<h[2-4]) id=\"[^\"]*\"", r"\1", t)
    t = t.replace("<table>", '<div class="scroll"><table>').replace("</table>", "</table></div>")
    for old, new in LINKS.items():
        t = t.replace(f'href="{old}"', f'href="{new}"')
    return re.sub(r'src="figures/([^"]+)"', lambda m: f'src="{uri((REP / "figures" / m[1]).read_bytes(), "image/png")}"', t)


def main():
    mpc = pd.read_parquet(ROOT / "candidates" / "mpccheck.parquet").set_index("id")
    cands = [candidate(mpc=mpc, **{"cid" if k == "id" else k: v for k, v in r.items()})
             for r in json.loads((REP / "review.json").read_text())]
    page = (PARTS / "template.html").read_text()
    for name in REPORTS:
        page = page.replace(f"<!--{name}-->", report(name))
    page = page.replace("/*DATA*/[]", json.dumps(cands, ensure_ascii=False).replace("<", "\\u003c"))
    page = page.replace("/*WIDE*/[]", json.dumps(wide()))
    (REP / "index.html").write_text(page)
    print(f"{len(cands)} candidates, {len(page) / 1e6:.1f} MB -> reports/index.html")


if __name__ == "__main__":
    main()
