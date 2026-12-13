"""Short-arc orbit constraints for mover candidates by statistical ranging.

A single-night arc (hours) cannot give a unique orbit. We fix the topocentric
distance rho on a grid and, for each rho, least-squares fit the remaining five
parameters (RA, Dec, their rates, and rho_dot at the epoch) with two-body
heliocentric motion, light-time, and Roman's actual position at every exposure.
The chi^2(rho) profile then says which distances, and so which orbit classes
(NEO, main belt, Trojan, Centaur/TNO), the astrometry allows.

Observer: Roman barycentric = Earth barycentric (astropy) + geocentric spacecraft
position from data/exposures.parquet (from L2 meta.ephemeris).

    python3 -I pipeline/orbitfit.py RWC-1083-0002 RWC-1083-0055 --plot

CALIBRATION RESULT (2026-12-13), DO NOT TRUST DISTANCES FROM SINGLE-NIGHT ARCS:
on four known main-belt asteroids tracked 10-14 h on 1083 WFI01 (2001 VW62,
2022 UQ134, 2009 UT192, 2003 BR68; true rho 2.1-2.6 au from JPL Horizons) the
chi^2 minimum lands at 3.2-27 au, and no error model tried (cross-track floor
0.03-0.04", trail-dependent along-track error, free per-visit offsets) contains
the true distance for all four. Our two-body model reproduces Horizons to the
data's noise, so the cause is astrometric systematics of ~0.02-0.04" between
visits (WCS/dither), comparable to the curvature that carries the distance
information. Use this tool only with multi-night arcs, and run the known-object
control (known_points) first.
"""
import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from astropy import units as u
from astropy.coordinates import get_body_barycentric, get_body_barycentric_posvel
from astropy.time import Time
from scipy.optimize import least_squares

sys.path.insert(0, str(Path(__file__).resolve().parent))

REPO = Path(__file__).resolve().parent.parent
GM = 2.959122082855911e-4  # au^3 / d^2 (Sun)
C_AU_D = 173.1446326846693  # speed of light, au/d
KM_AU = 1 / 149597870.7
OBLIQ = np.radians(23.43928)  # ICRS -> ecliptic (J2000)
K_TRAIL = 0.12  # along-track centroid error per arcsec of trail (see ranging())


def stumpff(z):
    c = np.empty_like(z)
    s = np.empty_like(z)
    pos, neg, zero = z > 1e-8, z < -1e-8, np.abs(z) <= 1e-8
    sz = np.sqrt(z[pos])
    c[pos], s[pos] = (1 - np.cos(sz)) / z[pos], (sz - np.sin(sz)) / sz ** 3
    sz = np.sqrt(-z[neg])
    c[neg], s[neg] = (np.cosh(sz) - 1) / -z[neg], (np.sinh(sz) - sz) / sz ** 3
    c[zero], s[zero] = 0.5, 1 / 6
    return c, s


def kepler(r0, v0, dt):
    """Two-body propagation (universal variables), one state to many dt (days). Returns positions (n, 3)."""
    dt = np.atleast_1d(dt).astype(float)
    r0n = np.linalg.norm(r0)
    vr0 = r0 @ v0 / r0n
    alpha = 2 / r0n - v0 @ v0 / GM
    sq = np.sqrt(GM)
    x = sq * abs(alpha) * dt if alpha > 1e-6 else sq * dt / r0n
    for _ in range(50):
        z = alpha * x ** 2
        c, s = stumpff(z)
        f = r0n * vr0 / sq * x ** 2 * c + (1 - alpha * r0n) * x ** 3 * s + r0n * x - sq * dt
        fp = r0n * vr0 / sq * x * (1 - alpha * x ** 2 * s) + (1 - alpha * r0n) * x ** 2 * c + r0n
        step = f / fp
        x = x - step
        if np.all(np.abs(step) < 1e-12):
            break
    z = alpha * x ** 2
    c, s = stumpff(z)
    fl = 1 - x ** 2 / r0n * c
    gl = dt - x ** 3 / sq * s
    return fl[:, None] * r0 + gl[:, None] * v0


def elements(r, v):
    """a (au), e, i (deg, ecliptic) from heliocentric ICRS state."""
    rot = np.array([[1, 0, 0], [0, np.cos(OBLIQ), np.sin(OBLIQ)], [0, -np.sin(OBLIQ), np.cos(OBLIQ)]])
    r, v = rot @ r, rot @ v
    h = np.cross(r, v)
    ev = np.cross(v, h) / GM - r / np.linalg.norm(r)
    e = np.linalg.norm(ev)
    en = v @ v / 2 - GM / np.linalg.norm(r)
    a = -GM / (2 * en) if en < 0 else np.inf
    i = np.degrees(np.arccos(h[2] / np.linalg.norm(h)))
    return a, e, i


def unit(ra, dec):
    return np.array([np.cos(dec) * np.cos(ra), np.cos(dec) * np.sin(ra), np.sin(dec)])


def candidate_points(cid):
    ev = json.loads((REPO / "candidates" / cid / "evidence.json").read_text())
    return pd.DataFrame(ev["points"]), ev


def known_points(name, group_prefix):
    """Control: detections linked to a known asteroid in the scan (clean tracks only)."""
    t = pd.read_parquet(REPO / "candidates" / "scan" / "tracks_n4.parquet")
    t = t[(t.known_id == name) & t.group.str.startswith(group_prefix) & (t.known_frac >= 0.75) & (t.rms_arcsec <= 0.08)]
    return t.drop_duplicates("cat_key"), dict(fit_rms_arcsec=float(t.rms_arcsec.median()))


def observations(p, ev, exps):
    p = p.sort_values("mjd").drop_duplicates("mjd").copy()
    p["cal_key"] = p.cat_key.str.replace("/L4/", "/L2/").str.replace("_cat.parquet", "_cal.asdf")
    e = exps.loc[p.cal_key]
    t = Time(p.mjd.values, format="mjd", scale="utc")
    earth = get_body_barycentric("earth", t).xyz.to(u.au).value.T
    sun = get_body_barycentric("sun", t).xyz.to(u.au).value.T
    geo = e[["sc_geo_x", "sc_geo_y", "sc_geo_z"]].values * KM_AU
    obs_h = earth + geo - sun  # observer heliocentric (au, ICRS)
    return p, t.tdb.mjd, obs_h, ev


def fit_rho(rho, t, ra, dec, obs_h, sigma, t0, x0, visits=None):
    """sigma = (sig_along, sig_cross, along_unit (n,2)): trailed sources are much less precise along the trail."""
    """For fixed rho: fit (ra0, dec0, ra_rate, dec_rate, rho_dot) at epoch t0. Returns (result, state)."""
    i0 = np.argmin(abs(t - t0))
    # observer heliocentric velocity at t0: Earth's barycentric velocity minus the Sun's (+ spacecraft, small)
    tt = Time(t0, format="mjd", scale="tdb")
    _, ve = get_body_barycentric_posvel("earth", tt)
    _, vs = get_body_barycentric_posvel("sun", tt)
    v_obs = (ve.xyz - vs.xyz).to(u.au / u.d).value
    r_obs0 = obs_h[i0] + (t0 - t[i0]) * v_obs
    cosd = np.cos(dec)

    def state(q):
        a0, d0, ad, dd, rd = q
        uu = unit(a0, d0)
        du_da = np.array([-np.cos(d0) * np.sin(a0), np.cos(d0) * np.cos(a0), 0.0])
        du_dd = np.array([-np.sin(d0) * np.cos(a0), -np.sin(d0) * np.sin(a0), np.cos(d0)])
        udot = du_da * ad + du_dd * dd
        return r_obs0 + rho * uu, v_obs + rd * uu + rho * udot

    def resid(q):
        r0, v0 = state(q)
        lt = rho / C_AU_D
        for _ in range(2):  # light time
            pos = kepler(r0, v0, (t - lt) - t0)
            d = pos - obs_h
            lt = np.linalg.norm(d, axis=1) / C_AU_D
        rap = np.arctan2(d[:, 1], d[:, 0])
        decp = np.arcsin(d[:, 2] / np.linalg.norm(d, axis=1))
        dra = ((rap - ra + np.pi) % (2 * np.pi) - np.pi) * cosd * 206264.806
        ddec = (decp - dec) * 206264.806
        sa, sc, ua = sigma
        along = dra * ua[:, 0] + ddec * ua[:, 1]
        cross = -dra * ua[:, 1] + ddec * ua[:, 0]
        if visits is not None:  # profile out a free astrometric offset per visit (calibration systematics)
            for m in visits:
                along[m] -= np.average(along[m], weights=1 / sa[m] ** 2)
                cross[m] -= cross[m].mean()
        return np.concatenate([along / sa, cross / sc])

    # optimise offsets from x0 in natural units: arcsec, arcsec, arcsec/h, arcsec/h, 0.001 au/d
    scale = np.array([1 / 206264.806, 1 / 206264.806, 24 / 206264.806, 24 / 206264.806, 1e-3])

    def resid_scaled(z):
        return resid(x0 + z * scale)

    z = least_squares(resid_scaled, np.zeros(5), method="lm", xtol=1e-12, ftol=1e-12, gtol=1e-12, max_nfev=20000)
    z.x = x0 + z.x * scale
    return z, state(z.x)


def ranging(cid, exps, sigma_floor=0.03, rhos=None, points=None, visit_offsets=False):
    pts, ev = points if points is not None else candidate_points(cid)
    p, t, obs_h, ev = observations(pts, ev, exps)
    ra, dec = np.radians(p.ra.values), np.radians(p.dec.values)
    t0 = t[len(t) // 2]
    # starting guess from a linear fit
    cd = np.cos(dec.mean())
    fa = np.polyfit(t - t0, np.unwrap(ra), 1)
    fd = np.polyfit(t - t0, dec, 1)
    x_lin = np.array([fa[1], fd[1], fa[0], fd[0], 0.0])
    x0 = x_lin.copy()
    # errors: sigma_floor across the motion; along it add K_TRAIL x trail length (calibrated on known
    # asteroids against JPL Horizons: along-track scatter 0.14" for a 1.2" trail, cross-track 0.02-0.03")
    rate_v = np.array([fa[0] * cd, fd[0]]) * 206264.806 / 24  # arcsec/h
    ua = np.tile(rate_v / np.linalg.norm(rate_v), (len(t), 1))
    trail = np.linalg.norm(rate_v) * exps.loc[p.cal_key].exptime.values / 3600
    sigma = (np.sqrt(sigma_floor ** 2 + (K_TRAIL * trail) ** 2), sigma_floor, ua)
    vid = p.cat_key.str.extract(r"r(\d{19})_")[0].values
    visits = [vid == v for v in np.unique(vid)] if visit_offsets and len(np.unique(vid)) > 1 else None
    rhos = np.logspace(-2.3, 2.0, 70) if rhos is None else rhos
    rows = []
    for rho in rhos:
        # two starts: the linear-motion guess and the previous distance's solution; keep the better
        fits = [fit_rho(rho, t, ra, dec, obs_h, sigma, t0, x, visits) for x in (x_lin, x0)]
        res, (r, v) = min(fits, key=lambda f: f[0].cost)
        a, e, i = elements(r, v)
        rows.append(dict(rho_au=rho, chi2=float(2 * res.cost), a_au=a, e=e, i_deg=i,
                         r_helio_au=float(np.linalg.norm(r)), bound=bool(e < 1)))
        x0 = res.x
    d = pd.DataFrame(rows)
    d["dchi2"] = d.chi2 - d.chi2.min()
    meta = dict(id=cid, n_obs=len(p), arc_h=float((t.max() - t.min()) * 24), sigma_arcsec=sigma_floor,
                sigma_along_median=float(np.median(sigma[0])), trail_arcsec_median=float(np.median(trail)),
                chi2_min=float(d.chi2.min()), dof=2 * len(p) - 6, mjd_epoch_tdb=float(t0))
    return d, meta


def classify(a, e, i, q=None):
    q = a * (1 - e) if q is None else q
    if q < 1.3:
        return "NEO"
    if a < 2.0:
        return "Hungaria/inner"
    if a < 3.3 and q >= 1.3:
        return "main belt"
    if a < 5.0:
        return "outer belt/Hilda"
    if 5.0 <= a < 5.4:
        return "Jupiter Trojan"
    if a < 30:
        return "Centaur"
    return "TNO"


def summarize(d, meta, dchi2_max=9.0):
    ok = d[(d.dchi2 <= dchi2_max) & d.bound]
    s = dict(meta)
    s["rho_best_au"] = float(d.loc[d.chi2.idxmin(), "rho_au"])
    s["rho_range_au"] = [float(ok.rho_au.min()), float(ok.rho_au.max())] if len(ok) else None
    s["classes_allowed"] = sorted({classify(r.a_au, r.e, r.i_deg) for r in ok.itertuples()}) if len(ok) else []
    s["reduced_chi2_min"] = meta["chi2_min"] / max(meta["dof"], 1)
    best = d.loc[d.chi2.idxmin()]
    s["best"] = dict(a_au=float(best.a_au), e=float(best.e), i_deg=float(best.i_deg))
    return s


def plot(d, meta, out):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(1, 2, figsize=(9, 3.4))
    b = d.bound
    ax[0].semilogx(d.rho_au, d.dchi2, "-", color="0.6")
    ax[0].semilogx(d.rho_au[b], d.dchi2[b], ".", color="C0", label="bound orbit")
    ax[0].axhline(9, ls="--", color="C3", lw=0.8, label=r"$\Delta\chi^2=9$")
    ax[0].set_ylim(-1, max(50, min(d.dchi2.max(), 400)))
    ax[0].set_xlabel("distance from Roman ρ (au)")
    ax[0].set_ylabel(r"$\Delta\chi^2$")
    ax[0].legend(fontsize=7)
    ok = d[(d.dchi2 <= 9) & b]
    ax[1].plot(ok.a_au, ok.e, "o-", ms=3)
    for r in ok.iloc[:: max(1, len(ok) // 6)].itertuples():
        ax[1].annotate(f"{r.rho_au:.2g}", (r.a_au, r.e), fontsize=6)
    ax[1].set_xlabel("a (au)")
    ax[1].set_ylabel("e")
    ax[1].set_title("orbits allowed (Δχ² ≤ 9), labelled by ρ", fontsize=8)
    fig.suptitle(f"{meta['id']}: {meta['n_obs']} detections, {meta['arc_h']:.1f} h arc, "
                 f"σ cross/along = {meta['sigma_arcsec']:.3f}/{meta['sigma_along_median']:.3f}\"", fontsize=9)
    fig.tight_layout()
    fig.savefig(out, dpi=110)
    plt.close(fig)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("ids", nargs="+")
    ap.add_argument("--plot", action="store_true")
    a = ap.parse_args()
    exps = pd.read_parquet(REPO / "data" / "exposures.parquet").set_index("key")
    for cid in a.ids:
        d, meta = ranging(cid, exps)
        s = summarize(d, meta)
        outdir = REPO / "candidates" / cid
        (outdir / "orbit_ranging.json").write_text(json.dumps(dict(summary=s, profile=d.to_dict("records")),
                                                              indent=1, default=float))
        if a.plot:
            plot(d, meta, outdir / "orbit_ranging.png")
        print(json.dumps(s, default=float))


if __name__ == "__main__":
    main()
