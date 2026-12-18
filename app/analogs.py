"""Similar situations: what followed the past closes that looked most like the latest one.

The library (data/analogs.csv) holds, for each close since December 2007, fifteen measures of the
market's state and what the S&P 500 did over the next 5, 20 and 60 sessions. The latest close is
described by the same fifteen measures and compared with every close in the library; the 25 nearest,
at least ten sessions apart, are its analogs.

Tested walk-forward on 2017-2026 (each day matched only against earlier ones): the analogs' average
outcome had a correlation of about 0.1 with what followed at 20 sessions and 0.1 to 0.2 at 60, and
none at one session. So this is shown as a range of outcomes, not a forecast.
"""
from __future__ import annotations

import csv
import math
from pathlib import Path

from . import barometer

FEATURES = ("dd", "low", "r5", "r20", "r60", "vix", "vpk", "vts", "rsi", "a50", "nl", "uv", "y2", "ma", "ld")
HORIZONS = (5, 20, 60)
K, GAP = 25, 10
SKILL = ("Tested on 2017-2026, matching each day only against earlier ones: the analogs' average outcome had a correlation "
         "of about 0.1 with what followed over 20 sessions and 0.1 to 0.2 over 60, and none for the next session. "
         "Read it as the range of what has followed, not as a forecast.")
_LIB: dict | None = None


def library(path: Path | None = None) -> dict:
    """The library, read once: dates, feature rows, outcomes, and each feature's mean and spread."""
    global _LIB
    if _LIB is None or path:
        rows = list(csv.DictReader((path or Path(__file__).parent / "data" / "analogs.csv").open()))
        num = lambda v: float(v) if v not in ("", None) else None
        x = [[float(r[f]) for f in FEATURES] for r in rows]
        mu = [sum(c) / len(c) for c in zip(*x)]
        sd = [math.sqrt(sum((v - m) ** 2 for v in c) / len(c)) or 1.0 for c, m in zip(zip(*x), mu)]
        lib = {"d": [r["d"] for r in rows], "z": [[(v - m) / s for v, m, s in zip(r, mu, sd)] for r in x], "x": x,
               "out": {h: [num(r[f"f{h}"]) for r in rows] for h in HORIZONS}, "mu": mu, "sd": sd}
        if path:
            return lib
        _LIB = lib
    return _LIB


def features(spx: dict[str, float] | None, vix: dict[str, float] | None, vix3m: dict[str, float] | None,
             ust2: dict[str, float] | None, br: dict | None, leaders: dict[str, list[float]] | None) -> dict | None:
    """The fifteen measures for the latest close in spx, from series already cut to that close. None when one is missing."""
    c = [spx[d] for d in sorted(spx or {})]
    v, v3, y = ([s[d] for d in sorted(s or {})] for s in (vix, vix3m, ust2))
    r = barometer.rsi(c[-250:])
    a50, lows = ([x for x in (br or {}).get(k) or [] if x is not None] for k in ("above50", "lows"))
    uv = [x for x in (br or {}).get("upvol") or [] if x is not None]
    lead = [s for s in (leaders or {}).values() if len(s) >= 20]
    if len(c) < 250 or len(v) < 60 or not v3 or len(y) < 20 or not r or not a50 or not lows or len(uv) < 20 or len(lead) < 2:
        return None
    w = [(1 - 2 / 11) ** i for i in range(len(uv))][::-1]                 # 10-session exponential average of up-volume
    return {"dd": c[-1] / max(c[-250:]) - 1, "low": c[-1] / min(c[-60:]) - 1,
            "r5": c[-1] / c[-6] - 1, "r20": c[-1] / c[-21] - 1, "r60": c[-1] / c[-61] - 1,
            "vix": math.log(v[-1]), "vpk": v[-1] / max(v[-60:]), "vts": v[-1] / v3[-1], "rsi": r[-1],
            "a50": a50[-1], "nl": math.log1p(lows[-1]), "uv": sum(a * b for a, b in zip(uv, w)) / sum(w),
            "y2": y[-1] - sum(y[-20:]) / 20, "ma": c[-1] / (sum(c[-200:]) / 200) - 1,
            "ld": sum(s[-1] / (sum(s[-20:]) / 20) - 1 for s in lead) / len(lead)}


def _q(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    i = p * (len(xs) - 1)
    lo = int(i)
    return xs[lo] + (xs[min(lo + 1, len(xs) - 1)] - xs[lo]) * (i - lo)


def nearest(f: dict, asof: str, lib: dict | None = None, k: int = K, gap: int = GAP) -> dict | None:
    """The k closest earlier closes, at least `gap` sessions apart, whose next 60 sessions had ended
    before `asof`; and what followed them at each horizon."""
    lib = lib or library()
    q = [(f[name] - m) / s for name, m, s in zip(FEATURES, lib["mu"], lib["sd"])]
    upto = sum(1 for d in lib["d"] if d < asof) - max(HORIZONS)            # the last row whose outcome was known by asof
    cand = sorted((math.dist(q, lib["z"][i]), i) for i in range(max(0, upto)) if lib["out"][max(HORIZONS)][i] is not None)
    pick: list[tuple[float, int]] = []
    for dist, i in cand:
        if all(abs(i - j) >= gap for _, j in pick):
            pick.append((dist, i))
            if len(pick) == k:
                break
    if len(pick) < min(10, k):                 # too few earlier closes to say anything
        return None
    hz = []
    for h in HORIZONS:
        o = [lib["out"][h][i] for _, i in pick]
        hz.append({"sessions": h, "up": round(100 * sum(x > 0 for x in o) / len(o)), "median": round(_q(o, .5), 1),
                   "low": round(_q(o, .25), 1), "high": round(_q(o, .75), 1), "worst": round(min(o), 1), "best": round(max(o), 1)})
    col = {name: n for n, name in enumerate(FEATURES)}
    cases = [{"d": lib["d"][i], "drawdown": round(lib["x"][i][col["dd"]] * 100, 1), "vix": round(math.exp(lib["x"][i][col["vix"]]), 1),
              **{f"f{h}": lib["out"][h][i] for h in HORIZONS}} for _, i in sorted(pick, key=lambda p: p[1])]
    return {"asOf": asof, "n": len(pick), "horizons": hz, "cases": cases, "skill": SKILL,
            "now": {"drawdown": round(f["dd"] * 100, 1), "vix": round(math.exp(f["vix"]), 1), "above50": round(f["a50"])},
            "library": {"from": lib["d"][0], "to": lib["d"][max(0, upto) - 1] if upto > 0 else None, "closes": max(0, upto)}}
