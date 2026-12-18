"""Similar situations: what followed the past closes that looked most like the latest one.

The library (data/analogs.csv) holds, for each close since December 2007, fifteen measures of the
market's state, six of the economic backdrop (what the Fed, yields, inflation and jobs were doing),
and what the S&P 500 did over the next 5, 20 and 60 sessions. The latest close is described by the
same measures and compared with every close in the library; the 25 nearest, at least ten sessions
apart, are its analogs.

Tested walk-forward (each day matched only against earlier ones). With the backdrop included, the
analogs' average outcome on 2017-2026 had a correlation with what followed of about 0.1 to 0.2 at
20 sessions and 0.2 to 0.45 at 60 (the higher figures in selloffs); market measures alone gave 0.1
and 0.1 to 0.2. On 2010-2016, with only a few years to match against, neither showed anything at 60
sessions, and neither says anything about the next session. So it is shown as a range of outcomes,
not a forecast.
"""
from __future__ import annotations

import csv
import datetime as dt
import math
from pathlib import Path

from . import barometer

FEATURES = ("dd", "low", "r5", "r20", "r60", "vix", "vpk", "vts", "rsi", "a50", "nl", "uv", "y2", "ma", "ld")
# The backdrop: the federal funds rate against six months earlier, the 10-year yield less the 3-month,
# the 10-year yield against six months earlier, inflation over a year and its change in six months,
# and unemployment above its twelve-month low.
CONTEXT = ("ff6", "crv", "t10", "cpi", "cpi6", "job")
SHOWN = ("ffl", "une")                         # carried for display only: the funds rate and the unemployment rate
HALF_YEAR = 126                                # sessions
CPI_LAG, JOBS_LAG = 45, 38                     # days after the month starts before its figure counts as published
HORIZONS = (5, 20, 60)
K, GAP = 25, 10
SKILL = ("Tested on 2017-2026, matching each day only against earlier ones: the analogs' average outcome had a correlation "
         "with what followed of about 0.1 to 0.2 over 20 sessions and 0.2 to 0.45 over 60, the higher figures in selloffs, and none "
         "for the next session. On 2010-2016, with few years to match against, it showed nothing at 60 sessions. "
         "Read it as the range of what has followed, not as a forecast.")
SKILL_MARKET = ("Tested on 2017-2026, matching each day only against earlier ones: the analogs' average outcome had a correlation "
                "of about 0.1 with what followed over 20 sessions and 0.1 to 0.2 over 60, and none for the next session. "
                "Read it as the range of what has followed, not as a forecast.")
# What was going on, for the list of analogs: (from, to, label). Well-known market episodes only.
EPISODES = (("2007-10-09", "2009-06-30", "Global financial crisis"), ("2010-04-23", "2010-09-10", "Euro debt crisis, flash crash"),
            ("2011-07-22", "2011-12-30", "US downgrade, euro crisis"), ("2012-04-02", "2012-07-31", "Euro crisis (Greece, Spain)"),
            ("2014-09-19", "2014-10-31", "Growth scare"), ("2015-08-17", "2016-03-11", "China devaluation, oil collapse"),
            ("2018-01-29", "2018-05-10", "Volatility shock, trade tariffs"), ("2018-09-21", "2019-02-01", "Fed tightening, trade war"),
            ("2020-02-20", "2020-08-18", "Pandemic crash and rebound"), ("2022-01-04", "2023-01-31", "Inflation and rate rises"),
            ("2023-03-08", "2023-03-31", "Regional bank failures"), ("2023-08-01", "2023-11-14", "Long-term yields surge"),
            ("2024-07-17", "2024-08-19", "Yen carry unwind"), ("2025-02-20", "2025-05-12", "Tariff shock"))
_LIB: dict | None = None


def library(path: Path | None = None) -> dict:
    """The library, read once: dates, feature rows, outcomes, and each feature's mean and spread."""
    global _LIB
    if _LIB is None or path:
        rows = list(csv.DictReader((path or Path(__file__).parent / "data" / "analogs.csv").open()))
        num = lambda v: float(v) if v not in ("", None) else None
        x = [[float(r[f]) for f in FEATURES + CONTEXT] for r in rows]
        mu = [sum(c) / len(c) for c in zip(*x)]
        sd = [math.sqrt(sum((v - m) ** 2 for v in c) / len(c)) or 1.0 for c, m in zip(zip(*x), mu)]
        lib = {"d": [r["d"] for r in rows], "z": [[(v - m) / s for v, m, s in zip(r, mu, sd)] for r in x], "x": x,
               "out": {h: [num(r[f"f{h}"]) for r in rows] for h in HORIZONS}, "mu": mu, "sd": sd,
               "shown": {k: [num(r.get(k)) for r in rows] for k in SHOWN}}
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


def context(series: dict[str, dict[str, float]], sessions: list[str]) -> dict | None:
    """The six backdrop measures at the last of `sessions`, from the FRED series cut to that close:
    FF, T10, T3M (daily) and CPI, UNEMP (monthly, keyed by the month's first day). A monthly figure
    counts only once it would have been published. None when a series is missing or too short."""
    if len(sessions) <= HALF_YEAR or any(not series.get(k) for k in ("FF", "T10", "T3M", "CPI", "UNEMP")):
        return None
    asof, then = sessions[-1], sessions[-1 - HALF_YEAR]

    def at(code: str, day: str) -> float | None:
        s = series[code]
        d = max((x for x in s if x <= day), default=None)
        return s[d] if d else None

    def months(code: str, lag: int) -> list[float]:
        """Monthly values in order up to the latest one published by asof, a missing month filled between its neighbours."""
        s = series[code]
        cut = (dt.date.fromisoformat(asof) - dt.timedelta(days=lag)).isoformat()
        keys = sorted(d for d in s if d <= cut)
        out: list[float] = []
        for a, b in zip(keys, keys[1:] + keys[-1:]):
            out.append(s[a])
            gap = (int(b[:4]) - int(a[:4])) * 12 + int(b[5:7]) - int(a[5:7])
            out.extend(s[a] + (s[b] - s[a]) * j / gap for j in range(1, gap))
        return out

    ff, ff0, t10, t100, t3m = at("FF", asof), at("FF", then), at("T10", asof), at("T10", then), at("T3M", asof)
    cpi, un = months("CPI", CPI_LAG), months("UNEMP", JOBS_LAG)
    if None in (ff, ff0, t10, t100, t3m) or len(cpi) < 19 or len(un) < 12:
        return None
    yoy = lambda i: (cpi[i] / cpi[i - 12] - 1) * 100
    return {"ff6": ff - ff0, "crv": t10 - t3m, "t10": t10 - t100, "cpi": yoy(-1), "cpi6": yoy(-1) - yoy(-7),
            "job": un[-1] - min(un[-12:]), "ffl": ff, "une": un[-1]}


def episode(day: str) -> str | None:
    return next((name for a, b, name in EPISODES if a <= day <= b), None)


def _q(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    i = p * (len(xs) - 1)
    lo = int(i)
    return xs[lo] + (xs[min(lo + 1, len(xs) - 1)] - xs[lo]) * (i - lo)


def nearest(f: dict, asof: str, lib: dict | None = None, k: int = K, gap: int = GAP, backdrop: dict | None = None) -> dict | None:
    """The k closest earlier closes, at least `gap` sessions apart, whose next 60 sessions had ended
    before `asof`; and what followed them at each horizon. With a backdrop (see context) the match
    covers the market and the economy; without one, the market measures alone."""
    lib = lib or library()
    names = FEATURES + (CONTEXT if backdrop else ())
    here = {**f, **(backdrop or {})}
    q = [(here[name] - m) / s for name, m, s in zip(names, lib["mu"], lib["sd"])]
    upto = sum(1 for d in lib["d"] if d < asof) - max(HORIZONS)            # the last row whose outcome was known by asof
    cand = sorted((math.dist(q, lib["z"][i][:len(q)]), i) for i in range(max(0, upto)) if lib["out"][max(HORIZONS)][i] is not None)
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
    col = {name: n for n, name in enumerate(FEATURES + CONTEXT)}
    rnd = lambda v, n=1: None if v is None else round(v, n)
    cases = [{"d": lib["d"][i], "drawdown": round(lib["x"][i][col["dd"]] * 100, 1), "vix": round(math.exp(lib["x"][i][col["vix"]]), 1),
              "episode": episode(lib["d"][i]), "fed": rnd(lib["shown"]["ffl"][i], 2), "fed6": round(lib["x"][i][col["ff6"]], 2),
              "inflation": round(lib["x"][i][col["cpi"]], 1), "jobless": rnd(lib["shown"]["une"][i]),
              **{f"f{h}": lib["out"][h][i] for h in HORIZONS}} for _, i in sorted(pick, key=lambda p: p[1])]
    now = {"drawdown": round(f["dd"] * 100, 1), "vix": round(math.exp(f["vix"]), 1), "above50": round(f["a50"])}
    if backdrop:
        now.update({"fed": round(backdrop["ffl"], 2), "fed6": round(backdrop["ff6"], 2), "curve": round(backdrop["crv"], 2),
                    "tenYear6": round(backdrop["t10"], 2), "inflation": round(backdrop["cpi"], 1), "inflation6": round(backdrop["cpi6"], 1),
                    "jobless": round(backdrop["une"], 1), "joblessGap": round(backdrop["job"], 1)})
    return {"asOf": asof, "n": len(pick), "horizons": hz, "cases": cases, "context": bool(backdrop),
            "skill": SKILL if backdrop else SKILL_MARKET, "now": now, "measures": len(names),
            "library": {"from": lib["d"][0], "to": lib["d"][max(0, upto) - 1] if upto > 0 else None, "closes": max(0, upto)}}
