"""Backtest the barometer's stance over every close in the analog library (December 2007 on).

    python tools/barometer_backtest.py DIR

DIR holds five CSV files from Alpha Vantage (keep them out of the repository):
    SPY.csv QQQ.csv KBE.csv SOXX.csv   TIME_SERIES_DAILY_ADJUSTED, outputsize=full, datatype=csv
    UST2.csv                           TREASURY_YIELD, interval=daily, maturity=2year, datatype=csv

Each close is scored with the app's own code (barometer.score) from the library's measures, and the
stance comes from barometer.stances, so a rule changed there is tested as it will run. What it cannot
see: the signs with no history (AAII surveys, put/call, credit spread, earnings estimates), so about
three quarters of the weights are scored; the similar-situations outlook before February 2010; and
late data (it uses final figures at each close, where the live reading starts provisional).
No dividends, interest or trading costs. Re-run it before changing a stance rule, and judge a change
on both halves of the history, not on the total: with a few dozen variants tried, some gains are luck.
"""
from __future__ import annotations

import bisect
import csv
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import barometer as bm  # noqa: E402


def prices(path: Path) -> dict[str, float]:
    """Closes adjusted for splits only (no dividends), by date."""
    rows = sorted(csv.DictReader(path.open()), key=lambda r: r["timestamp"])
    out, f = {}, 1.0
    for r in reversed(rows):
        out[r["timestamp"]] = float(r["close"]) / f
        f *= float(r["split_coefficient"])
    return dict(sorted(out.items()))


def readings(folder: Path) -> tuple[list[dict], dict[str, float], dict[str, float]]:
    lib = list(csv.DictReader((Path(bm.__file__).parent / "data" / "analogs.csv").open()))
    spy, qqq = prices(folder / "SPY.csv"), prices(folder / "QQQ.csv")
    lead = {"Banks": prices(folder / "KBE.csv"), "Semiconductors": prices(folder / "SOXX.csv")}
    u2 = {r["timestamp"]: float(r["value"]) for r in csv.DictReader((folder / "UST2.csv").open()) if r["value"] not in ("", ".")}
    days, sd, ud = [r["d"] for r in lib], sorted(spy), sorted(u2)
    ld = {k: sorted(v) for k, v in lead.items()}
    vix = {r["d"]: math.exp(float(r["vix"])) for r in lib}
    v3 = {r["d"]: vix[r["d"]] / float(r["vts"]) for r in lib}
    a50, lows = [float(r["a50"]) for r in lib], [math.expm1(float(r["nl"])) for r in lib]
    e, a = [float(r["uv"]) for r in lib], 2 / 11                    # the library keeps a 10-session average of up-volume: undo it
    up = [e[0]] + [min(100.0, max(0.0, (e[i] - (1 - a) * e[i - 1]) / a)) for i in range(1, len(e))]
    seen, look = [], []                                             # each close's outlook, ranked against earlier closes only
    for r in lib:
        v = float(r["a60"]) if r["a60"] else None
        look.append(round(100 * bisect.bisect_right(seen, v) / len(seen)) if v is not None and len(seen) >= 250 else None)
        if v is not None:
            bisect.insort(seen, v)
    out = []
    for i, d in enumerate(days):
        if i < 60 or d not in spy:
            continue
        j, k, w = bisect.bisect_right(sd, d), bisect.bisect_right(ud, d), days[i - 59:i + 1]
        closes = {n: [lead[n][x] for x in ld[n][max(0, bisect.bisect_right(ld[n], d) - 25):bisect.bisect_right(ld[n], d)]] for n in lead}
        br = {"above50": a50[i - 59:i + 1], "lows": lows[i - 59:i + 1], "upvol": up[i - 59:i + 1]}
        b = bm.score({x: spy[x] for x in sd[max(0, j - 250):j]}, {x: vix[x] for x in w}, {x: u2[x] for x in ud[max(0, k - 60):k]},
                     None, br, closes, None, None, d, None, {x: v3[x] for x in w})
        rd = b["bull"]
        if b["side"] == "bottom" and rd is not None and look[i] is not None:
            rd = int((rd + look[i]) / 2 + 0.5)
        out.append({"d": d, "score": rd, "cov": max(b["bullCoverage"], bm.MIN_COVERAGE), "side": b["side"],
                    "signs": b["score"], "top": b["top"]["score"], "look": look[i]})
    return out, spy, qqq


def result(exp: list[float], px: list[float], a: int = 0, b: int | None = None) -> dict:
    b = len(px) if b is None else b
    v = peak = 1.0
    worst, rs = 0.0, []
    for i in range(a + 1, b):
        x = exp[i - 1] * (px[i] / px[i - 1] - 1)                     # the exposure set at the previous close
        rs.append(x)
        v *= 1 + x
        peak = max(peak, v)
        worst = min(worst, v / peak - 1)
    mu = sum(rs) / len(rs)
    sdv = (sum((x - mu) ** 2 for x in rs) / len(rs)) ** .5
    return {"cagr": (v ** (252 / len(rs)) - 1) * 100, "drawdown": worst * 100, "sharpe": mu / sdv * 252 ** .5 if sdv else 0.0,
            "value": 1000 * v, "invested": 100 * sum(exp[a:b - 1]) / len(rs), "changes": sum(exp[i] != exp[i - 1] for i in range(a + 1, b))}


def main(folder: str) -> None:
    series, spy, qqq = readings(Path(folder))
    days = [h["d"] for h in series]
    exp = [st["exposure"] for st in bm.stances(series, spy)]
    px, qx = [spy[d] for d in days], [qqq[d] for d in days]
    cut = bisect.bisect_left(days, "2018-01-01")
    print(f"{len(days)} closes, {days[0]} to {days[-1]}. Return a year / worst drawdown; S&P 500 unless marked.")
    for name, e in (("buy and hold", [1.0] * len(days)), ("the stance", exp)):
        whole, first, second, ndx = result(e, px), result(e, px, 0, cut), result(e, px, cut), result(e, qx)
        print(f"{name:13} all {whole['cagr']:5.1f}% / {whole['drawdown']:6.1f}%  $1,000 -> ${whole['value']:,.0f}   to 2017 {first['cagr']:5.1f}% / {first['drawdown']:6.1f}%"
              f"   2018 on {second['cagr']:5.1f}% / {second['drawdown']:6.1f}%   Nasdaq-100 {ndx['cagr']:5.1f}%   invested {whole['invested']:.0f}%"
              f"   changes {whole['changes']}   Sharpe {whole['sharpe']:.2f}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
