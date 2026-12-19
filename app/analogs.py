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
# What was going on, for the list of analogs: (from, to, label, the main news of the time).
EPISODES = (
    ("2007-10-09", "2009-06-30", "Global financial crisis",
     "Subprime mortgage losses spread through the banks: Bear Stearns was rescued in March 2008 and Lehman Brothers failed that September. "
     "The Fed cut rates to zero and Congress passed a $700 billion bank rescue."),
    ("2010-04-23", "2010-09-10", "Euro debt crisis, flash crash",
     "Greece needed a bailout in May 2010 and the May 6 flash crash briefly took about 9% off the Dow. "
     "Fears of a second recession eased after the Fed signalled more bond buying in late August."),
    ("2011-07-22", "2011-12-30", "US downgrade, euro crisis",
     "A debt-ceiling standoff ended with S&P cutting the US credit rating on August 5, 2011, while the euro crisis spread to Italy and Spain."),
    ("2012-04-02", "2012-07-31", "Euro crisis (Greece, Spain)",
     "Greek elections raised fears of a euro exit and Spain sought a rescue for its banks. On July 26, 2012 the ECB's Mario Draghi pledged to do whatever it takes."),
    ("2014-09-19", "2014-10-31", "Growth scare",
     "Worries about global growth, falling oil, the Ebola outbreak and the end of the Fed's bond buying; Treasury yields plunged on October 15, 2014."),
    ("2015-08-17", "2016-03-11", "China devaluation, oil collapse",
     "China devalued the yuan on August 11, 2015 and stocks fell sharply on August 24. The Fed raised rates in December for the first time in nine years, and oil dropped below $30 early in 2016."),
    ("2016-06-24", "2016-07-08", "Brexit vote",
     "The UK voted on June 23, 2016 to leave the EU; stocks fell for two sessions and recovered within weeks."),
    ("2016-11-01", "2016-11-30", "US election",
     "Donald Trump won the election on November 8, 2016; futures fell overnight, then stocks rallied on hopes of tax cuts and spending."),
    ("2018-01-29", "2018-05-31", "Volatility shock, trade tariffs",
     "A jump in wage growth and bond yields set off the February 5, 2018 volatility spike that wiped out short-volatility funds; steel, aluminium and China tariffs followed in March."),
    ("2018-09-21", "2019-02-01", "Fed tightening, trade war",
     "The Fed kept raising rates, with Jerome Powell saying on October 3, 2018 that they were a long way from neutral, as the US-China trade war escalated. "
     "Stocks fell about 20% to December 24; on January 4, 2019 the Fed signalled patience."),
    ("2019-05-01", "2019-09-05", "Trade war escalation",
     "New US tariffs on Chinese goods in May and August 2019; the yield curve inverted in August and the Fed began cutting rates."),
    ("2020-02-20", "2020-08-18", "Pandemic crash and rebound",
     "COVID-19 shut down economies worldwide. The S&P 500 fell 34% in 23 sessions to March 23, 2020, when the Fed promised unlimited bond buying; Congress passed the $2.2 trillion CARES Act that week."),
    ("2020-09-03", "2020-11-06", "Technology pullback, election",
     "A September 2020 selloff in large technology stocks, stalled stimulus talks and the presidential election."),
    ("2020-11-09", "2021-06-30", "Vaccines and stimulus",
     "COVID-19 vaccines were rolled out, Congress passed further stimulus and the Fed held rates near zero."),
    ("2022-01-04", "2023-01-31", "Inflation and rate rises",
     "Inflation reached 9.1% in June 2022, the highest in 40 years. Russia invaded Ukraine on February 24 and the Fed raised rates from near zero to over 4% within the year, including four moves of 0.75 points."),
    ("2023-03-08", "2023-03-31", "Regional bank failures",
     "Silicon Valley Bank failed on March 10, 2023, followed by Signature Bank and the forced sale of Credit Suisse."),
    ("2023-08-01", "2023-11-14", "Long-term yields surge",
     "The 10-year Treasury yield rose to 5% as the Fed signalled rates would stay high. Fitch cut the US credit rating on August 1, 2023 and the Israel-Hamas war began on October 7."),
    ("2024-07-17", "2024-08-19", "Yen carry unwind",
     "A weak July jobs report and a Bank of Japan rate rise unwound yen-funded trades; the VIX briefly spiked above 60 on August 5, 2024."),
    ("2025-02-20", "2025-05-12", "Tariff shock",
     "Sweeping US tariffs announced on April 2, 2025 took the S&P 500 about 19% below its high; most were paused for 90 days on April 9."),
    ("2026-02-17", "2026-04-10", "Iran war, oil shock",
     "War with Iran pushed oil above $100 a barrel. US indexes fell more than 5% in March 2026, the S&P 500 about 10% from its January record, and rebounded at the end of March on reports of ceasefire talks."),
)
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
               "shown": {k: [num(r.get(k)) for r in rows] for k in SHOWN},
               "a60": [num(r.get("a60")) for r in rows]}      # each close's own outlook, from closes before it only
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
    return next((name for a, b, name, _ in EPISODES if a <= day <= b), None)


def rank(mean60: float, asof: str, lib: dict | None = None) -> int | None:
    """The outlook as a score from 0 to 100: where a mean 60-session outcome ranks among the outlooks
    the library records for every close before `asof`. None with too few to rank against."""
    lib = lib or library()
    past = [v for d, v in zip(lib["d"], lib["a60"]) if v is not None and d < asof]
    return round(100 * sum(v <= mean60 for v in past) / len(past)) if len(past) >= 250 else None


def stored(day: str, lib: dict | None = None) -> int | None:
    """The outlook score the library holds for one of its own closes."""
    lib = lib or library()
    i = next((n for n, d in enumerate(lib["d"]) if d == day), None)
    return rank(lib["a60"][i], day, lib) if i is not None and lib["a60"][i] is not None else None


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
    count: dict[str, int] = {}
    for c in cases:
        if c["episode"]:
            count[c["episode"]] = count.get(c["episode"], 0) + 1
    last = [lib["out"][max(HORIZONS)][i] for _, i in pick]
    return {"asOf": asof, "n": len(pick), "horizons": hz, "cases": cases, "context": bool(backdrop), "mean60": sum(last) / len(last),
            "episodes": [{"name": name, "news": news, "closes": count[name]} for _, _, name, news in EPISODES if name in count],
            "skill": SKILL if backdrop else SKILL_MARKET, "now": now, "measures": len(names),
            "library": {"from": lib["d"][0], "to": lib["d"][max(0, upto) - 1] if upto > 0 else None, "closes": max(0, upto)}}
