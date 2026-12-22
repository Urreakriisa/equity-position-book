"""Market barometer, two-sided. The bottom side: twelve signs that a market selloff is ending,
each scored 0 (not yet), 0.5 (partly) or 1 (met), combined into one 0-100 reading.

The signs come in the order they tend to appear:
  capitulation   sellers are exhausted (volatility spike, sentiment, options)
  internals      fewer stocks are falling (breadth washout, fewer new lows)
  rates & credit the pressure eases (two-year yield, high-yield spread)
  confirmation   buyers return (90% up-volume day, leadership, estimates)

Everything here is a pure function of daily closing data; the engine fetches,
stores and schedules. All readings are end of day.
"""
from __future__ import annotations

KEEP_CLOSES = 320          # per stock: enough for a 252-day low on each of the last 60 sessions
KEEP_VOLUMES = 45          # sessions of volume per stock: enough for the breadth-thrust sign
MIN_VOLUMES = 40           # a record with fewer is reloaded in full once
SERIES_DAYS = 60
MIN_STOCKS = 50            # fewer than this and the breadth counts are not shown

ZONES = ((65, "Confirmed"), (35, "Forming"), (0, "Too early"))
# The hypothetical stance: the share of the portfolio invested. Never short: an 18-year test (2008-2026)
# found that shorting lost money in every variant tried, and that daily switching whipsawed.
#   Near the highs (the top signs are being read): 100% long while the S&P 500 is above its
#     TREND_DAYS-day average, 50% below it. The top signs do not set the stance: on 2008-2026 the
#     sessions after a high top score returned no less than the others.
#   In a selloff (the bottom signs are being read): 100% long at 65 or more, 50% at 50 to 64, cash
#     below 50, and a new band counts only after CONFIRM consecutive closes in it.
#   After a low is confirmed (the top band in force in a selloff) the stance is held at 100% until the
#     S&P 500 closes below the close where the low was confirmed, or the selloff ends. The signs of a
#     low fade as the market recovers, and without the hold that fading read as a reason to sell.
# Tested on every close from March 2008 to December 2026 with the signs that have a history (no
# surveys, put/call, credit spread or estimates), $1,000 in the S&P 500, no costs or dividends:
#   buy and hold 9.2% a year, worst drawdown -52%; the earlier rule (average of a barometer leg and a
#   200-day leg) 8.8% and -24%; with the hold 10.7% and -24%; with all three changes 11.4% and -24%.
# Since 2010 alone it is 11.3% against buy and hold's 11.6%, with a -24% drawdown against -34%.
# Most of the hold's gain came from two recoveries (2009 and 2020).
STANCES = ((65, "Aggressive long", 1.0), (50, "Conservative long", 0.5), (0, "Neutral", 0.0))
CONFIRM = 3
TREND_DAYS = 200
CORRECTION = 5.0           # a selloff: the index at least this many % below its one-year high
MIN_COVERAGE = 60          # % of the weights that must be measured before a stance is taken
BOOK_START = 1000.0
# The same stance is paper-traded in each of these indexes: (code, name)
BOOK_INDEXES = (("SPX", "S&P 500"), ("NDX", "Nasdaq-100"))
GROUPS = (("capitulation", "Capitulation", "Sellers are exhausted"),
          ("internals", "Internals", "Fewer stocks are falling"),
          ("rates", "Rates and credit", "The pressure eases"),
          ("confirmation", "Confirmation", "Buyers return"))
# key, group, name, weight
SIGNALS = (
    ("vixSpike", "capitulation", "Volatility spike", 6),
    ("vixDiv", "capitulation", "Volatility divergence", 6),
    ("volCurve", "capitulation", "Volatility curve (VIX vs 3-month VIX)", 6),
    ("rsi", "capitulation", "Oversold (RSI)", 6),
    ("aaii", "capitulation", "Investor survey (AAII bears)", 6),
    ("putCall", "capitulation", "Put/call ratio", 6),
    ("washout", "internals", "Breadth washout", 9),
    ("lowsDiv", "internals", "New-lows divergence", 8),
    ("ust2", "rates", "Two-year Treasury yield", 9),
    ("credit", "rates", "High-yield credit spread", 7),
    ("thrust", "confirmation", "90% up-volume day", 8),
    ("zweig", "confirmation", "Breadth thrust", 6),
    ("trend", "confirmation", "Index trend (technical)", 7),
    ("leaders", "confirmation", "Banks and semiconductors", 6),
    ("estimates", "confirmation", "Earnings estimates", 4),
)
RULES = {
    "vixSpike": "VIX above 35 in the last 30 sessions; above 28 counts half.",
    "vixDiv": "Index within 3% of its 60-session low while the VIX stays at least 20% under its peak; within 6% counts half.",
    "volCurve": "The VIX closed above the 3-month VIX in the last 20 sessions and is now back under 95% of it; back under 100% counts half.",
    "rsi": "14-day RSI of the S&P 500 under 30 in the last 10 sessions; under 35 counts half.",
    "zweig": "The 10-day average share of volume in rising stocks went from under 40% to over 61.5% within 10 sessions, in the last 20; reaching 55% counts half.",
    "aaii": "Bears at 50% or more; 42% counts half.",
    "putCall": "SPY put/call volume, 5-session average, in the top tenth of its past year; the top quarter counts half. (Hand-entered Cboe total: 1.10, or 0.95 for half.)",
    "washout": "Under 20% of S&P 500 stocks above their 50-day average in the last 20 sessions; under 30% counts half.",
    "lowsDiv": "Index near its low with half as many stocks at new lows as at the peak; three quarters counts half.",
    "ust2": "Below its 20-day average and 0.25 points under its 60-session high; below the average alone counts half.",
    "credit": "Below its 10-day average and 0.20 points under its 60-session high; no longer widening counts half.",
    "thrust": "A session in the last 10 with 90% of volume in rising stocks; 80% counts half.",
    "trend": "S&P 500 above its 20-day average with that average higher than five sessions ago; above the average alone counts half.",
    "leaders": "Bank and semiconductor ETFs both above their 20-day average; one counts half.",
    "estimates": "55% of companies with a rising current-year estimate; 45% counts half.",
}
MANUAL = {"aaii": {"label": "AAII bearish %", "min": 0, "max": 100, "maxAgeDays": 10},
          "aaiiBulls": {"label": "AAII bullish %", "min": 0, "max": 100, "maxAgeDays": 10},
          "putCall": {"label": "Total put/call ratio", "min": 0.2, "max": 3, "maxAgeDays": 6}}

# ---- the top side: signs that a rally is ending, used while the index is near its high ----
TOP_ZONES = ((65, "Top confirmed"), (35, "Top forming"), (0, "No top signs"))
TOP_GROUPS = (("complacency", "Complacency", "Buyers are exhausted"),
              ("internals", "Internals", "Fewer stocks are rising"),
              ("rates", "Rates and credit", "The pressure builds"),
              ("confirmation", "Confirmation", "Sellers take over"))
TOP_SIGNALS = (
    ("lowVol", "complacency", "Low volatility", 8),
    ("volTurn", "complacency", "Volatility turning up at the highs", 8),
    ("bulls", "complacency", "Investor survey (AAII bulls)", 7),
    ("putCallLow", "complacency", "Put/call ratio", 7),
    ("narrow", "internals", "Narrow breadth at the highs", 11),
    ("lowsRise", "internals", "New lows at the highs", 9),
    ("ust2Up", "rates", "Two-year Treasury yield", 10),
    ("creditWide", "rates", "High-yield credit spread", 8),
    ("downDay", "confirmation", "90% down-volume day", 11),
    ("trendDown", "confirmation", "Index trend (technical)", 8),
    ("leadersDown", "confirmation", "Banks and semiconductors", 7),
    ("estCuts", "confirmation", "Earnings estimates", 6),
)
TOP_RULES = {
    "lowVol": "VIX under 13 in the last 10 sessions; under 15 counts half.",
    "volTurn": "Index within 2% of its one-year high while the VIX is 10% above its 20-day average; above the average alone counts half.",
    "bulls": "Bulls at 50% or more; 45% counts half.",
    "putCallLow": "SPY put/call volume, 5-session average, in the bottom tenth of its past year; the bottom quarter counts half. (Hand-entered Cboe total: 0.70, or 0.80 for half.)",
    "narrow": "Index within 2% of its high with under 55% of S&P 500 stocks above their 50-day average; under 65% counts half.",
    "lowsRise": "Index within 2% of its high with 3% of stocks at new one-year lows; 1.5% counts half.",
    "ust2Up": "Above its 20-day average and 0.25 points over its 60-session low; above the average alone counts half.",
    "creditWide": "Above its 10-day average and 0.20 points over its 60-session low; widening at all counts half.",
    "downDay": "A session in the last 10 with 90% of volume in falling stocks; 80% counts half.",
    "trendDown": "S&P 500 below its 20-day average with that average lower than five sessions ago; below the average alone counts half.",
    "leadersDown": "Bank and semiconductor ETFs both below their 20-day average; one counts half.",
    "estCuts": "45% or fewer companies with a rising current-year estimate; 55% counts half.",
}
NEAR_HIGH = 2.0            # "at the highs": the index within this many % of its one-year high


def zone(score: float) -> str:
    return next(name for floor, name in ZONES if score >= floor)


def band(bull: float | None, coverage: float = 100) -> int:
    """0 cash, 1 half long, 2 fully long: the reading's band."""
    if bull is None or coverage < MIN_COVERAGE:
        return 0
    return 2 if bull >= STANCES[0][0] else 1 if bull >= STANCES[1][0] else 0


def confirmed(bands: list[int], n: int = CONFIRM) -> list[int]:
    """The band in force at each close: a new band takes over only after n consecutive closes in it."""
    out, cur, pend, run = [], bands[0] if bands else 0, None, 0
    for k in bands:
        if k == cur:
            pend, run = None, 0
        else:
            run = run + 1 if k == pend else 1
            pend = k
            if run >= n:
                cur, pend, run = k, None, 0
        out.append(cur)
    return out


def trend_up(closes: list[float], n: int = TREND_DAYS) -> bool | None:
    """Is the latest close above its n-day average? None with too little history."""
    return closes[-1] > sum(closes[-n:]) / n if len(closes) >= n else None


LEG = (0.0, 0.5, 1.0)
NEAR = 8                    # points from a band's edge that count as close to it
AVG_DAYS = 10               # the reading's simple moving average, as drawn on the trend chart
TREND_NEAR = 2.0            # % from the 200-day average that counts as close to the trend rule switching


HOLD_NEAR = 2.0             # % above the hold's floor that counts as close to ending it


def outlook(scores: list[float], raw: list[int], in_force: int, trend_gap: float | None = None,
            side: str | None = None, hold: dict | None = None, price: float | None = None) -> dict:
    """A heads-up on where the stance is heading, before it changes.
    scores and raw are the readings and their own bands up to today; in_force is the confirmed band.
    In a selloff: 'Trending towards a buy' when a move to a higher band is being confirmed, or the
    reading is rising (above its 10-session average) and within NEAR points of the next band; the
    mirror for a sell. While a confirmed low is held, only the hold's floor matters. Near the highs,
    only the 200-day average does (trend_gap: % the index is above it)."""
    today, score = raw[-1], scores[-1]
    avg = sum(scores[-AVG_DAYS:]) / len(scores[-AVG_DAYS:])
    if hold:
        gap = 100 * (price / hold["ref"] - 1) if price else None
        close = gap is not None and gap <= HOLD_NEAR
        why = (f"Held at 100% since the low confirmed on {hold['since']}. The hold ends if the S&P 500 closes below {hold['ref']:,.2f}"
               + (f", {gap:.1f}% under the latest close" if gap is not None else "")
               + f", or once the index is back within {CORRECTION:g}% of its one-year high.")
        return {"label": "Trending towards a sell" if close else "No change in sight", "why": why, "avg": round(avg, 1)}
    if side == "top" and trend_gap is not None:
        up = trend_gap > 0
        why = (f"The S&P 500 is {abs(trend_gap):.1f}% {'above' if up else 'below'} its {TREND_DAYS}-day average; "
               f"a close {'below' if up else 'above'} it would {'cut the stance to 50%' if up else 'restore 100%'}.")
        near = abs(trend_gap) <= TREND_NEAR
        return {"label": ("Trending towards a sell" if up else "Trending towards a buy") if near else "No change in sight",
                "why": why, "avg": round(avg, 1)}
    floors = (None, STANCES[1][0], STANCES[0][0])          # the reading at which band 1 and band 2 start
    if today != in_force:
        run = 0
        for k in reversed(raw):
            if k != today:
                break
            run += 1
        run = min(run, CONFIRM - 1)
        label = "Trending towards a buy" if today > in_force else "Trending towards a sell"
        why = (f"The reading has closed {run} of the {CONFIRM} sessions in a row needed to move the stance "
               f"to {LEG[today]:.0%} long." if today > in_force else
               f"The reading has closed {run} of the {CONFIRM} sessions in a row that would cut the stance to {LEG[today]:.0%} long.")
    elif in_force < 2 and floors[in_force + 1] - score <= NEAR and score > avg:
        gap = floors[in_force + 1] - score
        label = "Trending towards a buy"
        why = (f"The reading is {gap:g} point{'s' if gap != 1 else ''} below {floors[in_force + 1]}, where the stance would start moving to "
               f"{LEG[in_force + 1]:.0%} long, and above its {AVG_DAYS}-session average of {avg:.0f}.")
    elif in_force > 0 and score - floors[in_force] <= NEAR and score < avg:
        gap = score - floors[in_force]
        label = "Trending towards a sell"
        why = (f"The reading is {gap:g} point{'s' if gap != 1 else ''} above {floors[in_force]}, below which the stance would start moving to "
               f"{LEG[in_force - 1]:.0%} long, and under its {AVG_DAYS}-session average of {avg:.0f}.")
    else:
        label = "No change in sight"
        why = f"The reading is {'above' if score > avg else 'below' if score < avg else 'at'} its {AVG_DAYS}-session average of {avg:.0f} and not close to another band."
    return {"label": label, "why": why, "avg": round(avg, 1)}


def stance(bull: float | None, coverage: float, in_force: int | None = None, trend: bool | None = None,
           side: str | None = None, hold: dict | None = None) -> dict:
    """The hypothetical stance (see the rules above STANCES). in_force is the confirmed band (today's own
    band when no history is given); trend is whether the S&P 500 is above its 200-day average; side is
    which signs are being read ('top' near the highs, 'bottom' in a selloff); hold is {since, ref} while
    a confirmed low is being held."""
    if bull is None or coverage < MIN_COVERAGE:
        return {"name": "No stance", "exposure": 0.0, "why": f"Fewer than {MIN_COVERAGE}% of the weights are measured."}
    today = band(bull, coverage)
    k = today if in_force is None else in_force
    leg = LEG[k]
    if side == "top" and trend is not None:
        exp = 1.0 if trend else 0.5
        why = (f"Near the highs the stance follows the trend, not the top signs: {exp:.0%} long with the S&P 500 "
               f"{'above' if trend else 'below'} its {TREND_DAYS}-day average")
    elif hold:
        exp = 1.0
        why = (f"100% long: a low was confirmed on {hold['since']} and is held until the S&P 500 closes below "
               f"{hold['ref']:,.2f} or the selloff ends (reading {bull:g})")
    else:
        exp = leg
        why = f"{leg:.0%} long on the confirmed band of the reading (reading {bull:g}"
        why += ")" if k == today else f"; a move to the {LEG[today]:.0%} band needs {CONFIRM} closes in a row)"
    name = "Aggressive long" if exp > 0.5 else "Conservative long" if exp > 0 else "Neutral"
    return {"name": name, "exposure": exp, "why": why + ".", "leg": leg, "trend": trend, "band": k, "raw": today,
            "hold": hold or None}


def stances(series: list[dict], closes: dict[str, float]) -> list[dict]:
    """The stance at each close of a reading series ({d, score, cov, side}), given the S&P 500's closes:
    the confirmed band, the 200-day trend, and the hold that follows a confirmed low. The last one
    carries the heads-up on where the stance is heading."""
    if not series:
        return []
    days = sorted(closes)
    pos = {d: i for i, d in enumerate(days)}
    raw = [band(h["score"], h.get("cov") or 0) for h in series]
    inforce = confirmed(raw)
    out, held, was2, start = [], None, False, None
    for h, k in zip(series, inforce):
        i, px, side = pos.get(h["d"]), closes.get(h["d"]), h.get("side")
        trend = trend_up([closes[d] for d in days[max(0, i - TREND_DAYS + 1):i + 1]]) if i is not None else None
        if side != "bottom":
            held = None                                        # the selloff is over: the trend rule takes it from here
        elif px is not None:
            if held and px < held["ref"]:
                held = None                                    # the low failed
            if k == 2:
                if not was2:
                    start = {"since": h["d"], "ref": px}       # the close where this low was confirmed
                if not held and start and px >= start["ref"]:
                    held = start
        was2 = side == "bottom" and k == 2
        out.append(stance(h["score"], max(h.get("cov") or 0, MIN_COVERAGE), k, trend, side, held))
    i, gap = pos.get(series[-1]["d"]), None
    if i is not None and i + 1 >= TREND_DAYS:
        window = [closes[d] for d in days[i - TREND_DAYS + 1:i + 1]]
        gap = 100 * (window[-1] / (sum(window) / len(window)) - 1)
    out[-1]["outlook"] = outlook([h["score"] for h in series], raw, inforce[-1], gap, series[-1].get("side"), out[-1].get("hold"),
                                 closes.get(series[-1]["d"]))
    return out


def book(history: list[dict], spx: dict[str, float] | None, start: float = BOOK_START) -> dict:
    """The paper portfolio: each session it earns the S&P 500's move times the
    exposure set at the previous close. No costs, no interest, no dividends."""
    rows = [h for h in sorted(history, key=lambda h: h["d"]) if h.get("exp") is not None and (spx or {}).get(h["d"])]
    out, value, bench, peak, worst = [], start, start, start, 0.0
    right = wrong = changes = 0
    for i, h in enumerate(rows):
        px, chg = spx[h["d"]], None
        if i:
            prev = rows[i - 1]
            chg = px / spx[prev["d"]] - 1
            value *= 1 + prev["exp"] * chg
            bench *= 1 + chg
            if prev["exp"] and chg:
                right += (prev["exp"] > 0) == (chg > 0)
                wrong += (prev["exp"] > 0) != (chg > 0)
            changes += h.get("stance") != prev.get("stance")
        peak = max(peak, value)
        worst = min(worst, value / peak - 1)
        out.append({"d": h["d"], "stance": h.get("stance"), "exp": h["exp"], "score": h.get("score"), "spx": px,
                    "chg": round(chg * 100, 2) if chg is not None else None,
                    "value": round(value, 2), "bench": round(bench, 2)})
    return {"start": start, "since": rows[0]["d"] if rows else None, "sessions": max(0, len(rows) - 1),
            "value": round(value, 2), "bench": round(bench, 2),
            "ret": round((value / start - 1) * 100, 2), "benchRet": round((bench / start - 1) * 100, 2),
            "changes": changes, "right": right, "wrong": wrong,
            "hit": round(100 * right / (right + wrong)) if right + wrong else None,
            "drawdown": round(worst * 100, 2), "rows": out[-250:]}


# ---- breadth: one compact record per stock ----------------------------------
def compact(rows: list[list]) -> dict:
    """[date, close, volume] rows -> what is kept per stock."""
    rows = rows[-KEEP_CLOSES:]
    return {"end": rows[-1][0], "c": [r[1] for r in rows], "v": [r[2] for r in rows[-KEEP_VOLUMES:]]}


def merge(cur: dict | None, rows: list[list]) -> dict | None:
    """Add newer rows to a stored record. Returns None when the new rows do not
    join up with it (a gap, or a split that restated the closes): reload in full."""
    if not cur or not cur.get("c"):
        return None
    by_day = {r[0]: r for r in rows}
    joint = by_day.get(cur["end"])
    if not joint or abs(joint[1] / cur["c"][-1] - 1) > 0.005:
        return None
    new = [r for r in rows if r[0] > cur["end"]]
    if not new:
        return cur
    return {"end": new[-1][0], "c": (cur["c"] + [r[1] for r in new])[-KEEP_CLOSES:],
            "v": (cur.get("v", []) + [r[2] for r in new])[-KEEP_VOLUMES:]}


def breadth(records: dict[str, dict], dates: list[str] | None = None) -> dict | None:
    """Daily counts over the last sessions, oldest first:
    above50  % of stocks above their own 50-day average
    lows     % of stocks at a new 252-day closing low
    upvol    % of volume in stocks that rose that day (last sessions only)
    Only stocks whose history ends on the latest session are counted."""
    ends = [r["end"] for r in records.values() if r.get("c")]
    if not ends:
        return None
    end = max(ends)
    live = [r for r in records.values() if r.get("end") == end and len(r["c"]) >= 50]
    if len(live) < MIN_STOCKS:
        return None
    out = {"end": end, "stocks": len(live), "above50": [], "lows": [], "upvol": []}
    for k in range(SERIES_DAYS - 1, -1, -1):              # k sessions back from the latest
        above = n50 = low = nlow = 0
        up = down = 0.0
        for r in live:
            c = r["c"]
            i = len(c) - 1 - k                             # index of that session
            if i >= 49:
                n50 += 1
                above += c[i] > sum(c[i - 49:i + 1]) / 50
            if i >= 252:
                nlow += 1
                low += c[i] <= min(c[i - 252:i])
            v = r.get("v") or []
            j = len(v) - 1 - k
            if j >= 0 and i >= 1 and v[j] > 0:
                if c[i] > c[i - 1]:
                    up += v[j] * c[i]                      # dollar volume, so share price does not skew it
                elif c[i] < c[i - 1]:
                    down += v[j] * c[i]
        out["above50"].append(round(100 * above / n50, 1) if n50 >= MIN_STOCKS else None)
        out["lows"].append(round(100 * low / nlow, 1) if nlow >= MIN_STOCKS else None)
        out["upvol"].append(round(100 * up / (up + down), 1) if up + down > 0 else None)
    if dates:
        d = [x for x in dates if x <= end][-SERIES_DAYS:]
        out["dates"] = [None] * (SERIES_DAYS - len(d)) + d
    return out


# ---- scoring ------------------------------------------------------------------
def _vals(series: dict[str, float] | None, n: int) -> list[float]:
    return [series[d] for d in sorted(series)[-n:]] if series else []


def _last(xs):
    ys = [x for x in xs if x is not None]
    return ys[-1] if ys else None


def _sig(key, score, reading, detail=""):
    return {"key": key, "score": score, "reading": reading, "detail": detail}


def _na(key, why):
    return {"key": key, "score": None, "reading": why, "detail": ""}


def score(spx: dict[str, float] | None, vix: dict[str, float] | None, ust2: dict[str, float] | None,
          hy: dict[str, float] | None, br: dict | None, leaders: dict[str, list[float]] | None,
          manual: dict | None, est_up: float | None, today: str, pc: dict[str, float] | None = None,
          vix3m: dict[str, float] | None = None) -> dict:
    """One reading from the data in hand. Signs with no data are left out of
    the total and listed as not measured, so the reading never pretends."""
    s = _vals(spx, 60)
    year = _vals(spx, 250)
    drawdown = round((year[-1] / max(year) - 1) * 100, 2) if len(year) >= 20 else None   # % below the one-year high
    dist = s[-1] / min(s) - 1 if len(s) >= 20 else None    # how far the index sits above its 60-session low
    near = dist is not None and dist <= 0.03
    sig = {}

    v30, v60 = _vals(vix, 30), _vals(vix, 60)
    if len(v60) >= 20:
        peak30, peak60, cur = max(v30), max(v60), v60[-1]
        sig["vixSpike"] = _sig("vixSpike", 1 if peak30 >= 35 else 0.5 if peak30 >= 28 else 0,
                               f"30-session peak {peak30:.1f}", f"Now {cur:.1f}")
        if dist is None:
            sig["vixDiv"] = _na("vixDiv", "Waiting for index data")
        else:
            calm = peak60 >= 28 and cur <= 0.8 * peak60
            sig["vixDiv"] = _sig("vixDiv", 1 if calm and near else 0.5 if calm and dist <= 0.06 else 0,
                                 f"VIX {cur:.1f} vs {peak60:.1f} peak", f"Index {dist * 100:.1f}% above its 60-session low")
    else:
        sig["vixSpike"], sig["vixDiv"] = _na("vixSpike", "Waiting for VIX data"), _na("vixDiv", "Waiting for VIX data")

    # Volatility curve: panic shows as the VIX above the 3-month VIX; the turn back is the tell.
    days3 = sorted(d for d in (vix3m or {}) if d in (vix or {}))[-20:]
    if len(days3) >= 20:
        ratios = [vix[d] / vix3m[d] for d in days3]
        cur, top20 = ratios[-1], max(ratios)
        sig["volCurve"] = _sig("volCurve", (1 if cur < 0.95 else 0.5 if cur < 1 else 0) if top20 >= 1 else 0,
                               f"VIX at {cur:.0%} of the 3-month VIX", f"20-session high {top20:.0%}")
    else:
        sig["volCurve"] = _na("volCurve", "Waiting for 3-month VIX data")
    r = rsi(_vals(spx, 250))
    if r:
        low10 = min(r[-10:])
        sig["rsi"] = _sig("rsi", 1 if low10 < 30 else 0.5 if low10 < 35 else 0, f"10-session low {low10:.0f}", f"Now {r[-1]:.0f}")
    else:
        sig["rsi"] = _na("rsi", "Waiting for index data")
    uv_all = [x for x in (br or {}).get("upvol") or [] if x is not None]
    if len(uv_all) >= 30:
        e, ema = uv_all[0], []
        for x in uv_all:
            e = e + (x - e) * 2 / 11
            ema.append(e)
        best = 0.0                                   # in the last 20 sessions: the most the average rose within 10 sessions of being under 40
        for i in range(max(0, len(ema) - 20), len(ema)):
            if any(v < 40 for v in ema[max(0, i - 10):i]):
                best = max(best, ema[i])
        sig["zweig"] = _sig("zweig", 1 if best > 61.5 else 0.5 if best >= 55 else 0,
                            f"10-day average of up-volume {ema[-1]:.0f}%", f"20-session low {min(ema[-20:]):.0f}%, high {max(ema[-20:]):.0f}%")
    else:
        sig["zweig"] = _na("zweig", "Building breadth data")

    auto = put_call(pc, max(spx) if spx else today)
    for key, hi, mid, fmt in (("aaii", 50, 42, "{:.1f}% bears"), ("putCall", 1.10, 0.95, "{:.2f}")):
        if key == "putCall" and auto:
            sig[key] = _sig(key, 1 if auto["pct"] >= 90 else 0.5 if auto["pct"] >= 75 else 0, auto["reading"], auto["detail"])
            continue
        m = (manual or {}).get(key) or {}
        if m.get("value") is None or not m.get("date"):
            sig[key] = _na(key, "Not entered")
        elif _days(m["date"], today) > MANUAL[key]["maxAgeDays"]:
            sig[key] = _na(key, f"Out of date ({m['date']})")
        else:
            x = m["value"]
            sig[key] = _sig(key, 1 if x >= hi else 0.5 if x >= mid else 0, fmt.format(x), f"Week ending {m['date']}, read automatically" if m.get("auto") else f"Entered {m['date']}")

    if br:
        a50 = [x for x in br["above50"][-20:] if x is not None]
        if a50:
            low20 = min(a50)
            sig["washout"] = _sig("washout", 1 if low20 <= 20 else 0.5 if low20 <= 30 else 0,
                                  f"{a50[-1]:.0f}% above 50-day", f"20-session low {low20:.0f}%")
        lows = [x for x in br["lows"] if x is not None]
        if len(lows) >= 20 and dist is not None:
            peak, cur = max(lows), lows[-1]
            since = len(lows) - 1 - max(i for i, x in enumerate(lows) if x == peak)
            real = peak >= 5 and since >= 5                 # a real wave of new lows, at least a week ago
            sig["lowsDiv"] = _sig("lowsDiv", 1 if real and near and cur <= 0.5 * peak else
                                  0.5 if real and near and cur <= 0.75 * peak else 0,
                                  f"{cur:.1f}% at new lows", f"Peak {peak:.1f}%, {since} sessions ago")
        uv = [x for x in br["upvol"][-10:] if x is not None]
        if uv:
            best = max(uv)
            sig["thrust"] = _sig("thrust", 1 if best >= 90 else 0.5 if best >= 80 else 0,
                                 f"Best of 10 sessions {best:.0f}%", f"Latest {uv[-1]:.0f}%")
    for key in ("washout", "lowsDiv", "thrust"):
        sig.setdefault(key, _na(key, "Building breadth data"))

    for key, series, drop, band, unit in (("ust2", ust2, 0.25, None, "%"), ("credit", hy, 0.20, 0.03, "%")):
        x = _vals(series, 60)
        if len(x) < 20:
            sig[key] = _na(key, "Waiting for data")
            continue
        n = 20 if key == "ust2" else 10
        cur, avg, high = x[-1], sum(x[-n:]) / n, max(x)
        if key == "ust2":
            sc = 1 if cur < avg and cur <= high - drop else 0.5 if cur < avg else 0
        else:
            sc = 1 if cur < avg and cur <= high - drop else 0.5 if cur <= avg + band else 0
        extra = " Above 5%: credit stress." if key == "credit" and cur >= 5 else ""
        sig[key] = _sig(key, sc, f"{cur:.2f}{unit}", f"{n}-day average {avg:.2f}{unit}, 60-session high {high:.2f}{unit}.{extra}")

    t = _vals(spx, 25)
    if len(t) >= 25:
        ma, before = sum(t[-20:]) / 20, sum(t[-25:-5]) / 20
        above, rising = t[-1] > ma, ma > before
        sig["trend"] = _sig("trend", 1 if above and rising else 0.5 if above else 0,
                            f"{'Above' if above else 'Below'} its 20-day average",
                            f"Index {t[-1]:,.0f} vs {ma:,.0f}; the average is {'rising' if rising else 'falling'}.")
    else:
        sig["trend"] = _na("trend", "Waiting for index data")

    got = {name: c for name, c in (leaders or {}).items() if len(c) >= 21}
    if len(got) >= 2:
        above = [name for name, c in got.items() if c[-1] > sum(c[-21:-1]) / 20]
        sig["leaders"] = _sig("leaders", 1 if len(above) == len(got) else 0.5 if above else 0,
                              f"{len(above)} of {len(got)} above 20-day average",
                              ("Above: " + ", ".join(above)) if above else "Neither has turned up")
    else:
        sig["leaders"] = _na("leaders", "Waiting for price history")

    if est_up is None:
        sig["estimates"] = _na("estimates", "Waiting for estimates")
    else:
        sig["estimates"] = _sig("estimates", 1 if est_up >= 55 else 0.5 if est_up >= 45 else 0,
                                f"{est_up:.0f}% of companies revised up", "Current-year EPS estimate, last 30 days")

    value, weight, rows = _total(sig, SIGNALS, RULES)
    top = score_top(spx, vix, ust2, hy, br, leaders, manual, est_up, today, drawdown, auto)
    # Which side speaks: the bottom signs during a selloff, the top signs otherwise.
    selloff = drawdown is not None and drawdown <= -CORRECTION
    side = "bottom" if selloff else "top"
    if side == "bottom":
        bull, cov, zone_now = value, weight, zone(value) if value is not None else None
    else:
        bull = 100 - top["score"] if top["score"] is not None else None
        cov, zone_now = top["coverage"], top["zone"]
    regime = (None if drawdown is None else
              f"Selloff: the S&P 500 is {abs(drawdown):.1f}% below its one-year high, so the bottom signs are read." if selloff else
              f"Near the highs: the S&P 500 is {abs(drawdown):.1f}% below its one-year high, so the top signs are read.")
    return {"score": value, "zone": zone(value) if value is not None else None, "coverage": weight,
            "signals": rows, "asOf": max(spx) if spx else None,
            "top": top, "side": side, "regime": regime, "bull": bull, "bullZone": zone_now, "bullCoverage": cov,
            "stance": stance(bull, cov),
            "index": {"last": s[-1] if s else None, "low": min(s) if s else None,
                      "abovePct": round(dist * 100, 2) if dist is not None else None,
                      "high": max(year) if year else None, "drawdown": drawdown}}


def _total(sig: dict, signals: tuple, rules: dict) -> tuple:
    rows, total, weight = [], 0.0, 0
    for key, group, name, w in signals:
        r = {**sig[key], "group": group, "name": name, "weight": w, "rule": rules[key]}
        rows.append(r)
        if r["score"] is not None:
            total += w * r["score"]
            weight += w
    return (int(100 * total / weight + 0.5) if weight else None), weight, rows      # halves round up (round() sends them to the even number)


def score_top(spx, vix, ust2, hy, br, leaders, manual, est_up, today: str, drawdown: float | None, auto: dict | None = None) -> dict:
    """The mirror image: twelve signs that a rally is ending. 0 = none, 100 = all."""
    near = drawdown is not None and drawdown >= -NEAR_HIGH
    how_near = f"Index {abs(drawdown):.1f}% below its one-year high" if drawdown is not None else ""
    sig = {}
    v = _vals(vix, 60)
    if len(v) >= 20:
        low10, cur, avg = min(v[-10:]), v[-1], sum(v[-20:]) / 20
        sig["lowVol"] = _sig("lowVol", 1 if low10 < 13 else 0.5 if low10 < 15 else 0, f"10-session low {low10:.1f}", f"Now {cur:.1f}")
        sig["volTurn"] = (_na("volTurn", "Waiting for index data") if drawdown is None else
                          _sig("volTurn", 1 if near and cur >= 1.1 * avg else 0.5 if near and cur > avg else 0,
                               f"VIX {cur:.1f} vs {avg:.1f} average", how_near))
    else:
        sig["lowVol"], sig["volTurn"] = _na("lowVol", "Waiting for VIX data"), _na("volTurn", "Waiting for VIX data")
    for key, mkey, test, fmt in (("bulls", "aaiiBulls", lambda x: 1 if x >= 50 else 0.5 if x >= 45 else 0, "{:.1f}% bulls"),
                                 ("putCallLow", "putCall", lambda x: 1 if x <= 0.70 else 0.5 if x <= 0.80 else 0, "{:.2f}")):
        if key == "putCallLow" and auto:
            sig[key] = _sig(key, 1 if auto["pct"] <= 10 else 0.5 if auto["pct"] <= 25 else 0, auto["reading"], auto["detail"])
            continue
        m = (manual or {}).get(mkey) or {}
        if m.get("value") is None or not m.get("date"):
            sig[key] = _na(key, "Not entered")
        elif _days(m["date"], today) > MANUAL[mkey]["maxAgeDays"]:
            sig[key] = _na(key, f"Out of date ({m['date']})")
        else:
            sig[key] = _sig(key, test(m["value"]), fmt.format(m["value"]), f"Week ending {m['date']}, read automatically" if m.get("auto") else f"Entered {m['date']}")
    if br and drawdown is not None:
        a50, lows, uv = _last(br["above50"]), _last(br["lows"]), [x for x in br["upvol"][-10:] if x is not None]
        if a50 is not None:
            sig["narrow"] = _sig("narrow", 1 if near and a50 < 55 else 0.5 if near and a50 < 65 else 0, f"{a50:.0f}% above 50-day", how_near)
        if lows is not None:
            sig["lowsRise"] = _sig("lowsRise", 1 if near and lows >= 3 else 0.5 if near and lows >= 1.5 else 0, f"{lows:.1f}% at new lows", how_near)
        if uv:
            worst = min(uv)
            sig["downDay"] = _sig("downDay", 1 if worst <= 10 else 0.5 if worst <= 20 else 0,
                                  f"Worst of 10 sessions {100 - worst:.0f}% down-volume", f"Latest {100 - uv[-1]:.0f}%")
    for key in ("narrow", "lowsRise", "downDay"):
        sig.setdefault(key, _na(key, "Building breadth data"))
    for key, series, n, rise, band in (("ust2Up", ust2, 20, 0.25, 0.0), ("creditWide", hy, 10, 0.20, 0.03)):
        x = _vals(series, 60)
        if len(x) < 20:
            sig[key] = _na(key, "Waiting for data")
            continue
        cur, avg, low = x[-1], sum(x[-n:]) / n, min(x)
        sig[key] = _sig(key, 1 if cur > avg and cur >= low + rise else 0.5 if cur > avg + band else 0,
                        f"{cur:.2f}%", f"{n}-day average {avg:.2f}%, 60-session low {low:.2f}%.")
    t = _vals(spx, 25)
    if len(t) >= 25:
        ma, before = sum(t[-20:]) / 20, sum(t[-25:-5]) / 20
        below, falling = t[-1] < ma, ma < before
        sig["trendDown"] = _sig("trendDown", 1 if below and falling else 0.5 if below else 0,
                                f"{'Below' if below else 'Above'} its 20-day average",
                                f"Index {t[-1]:,.0f} vs {ma:,.0f}; the average is {'falling' if falling else 'rising'}.")
    else:
        sig["trendDown"] = _na("trendDown", "Waiting for index data")
    got = {name: c for name, c in (leaders or {}).items() if len(c) >= 21}
    if len(got) >= 2:
        under = [name for name, c in got.items() if c[-1] < sum(c[-21:-1]) / 20]
        sig["leadersDown"] = _sig("leadersDown", 1 if len(under) == len(got) else 0.5 if under else 0,
                                  f"{len(under)} of {len(got)} below 20-day average",
                                  ("Below: " + ", ".join(under)) if under else "Both are holding up")
    else:
        sig["leadersDown"] = _na("leadersDown", "Waiting for price history")
    sig["estCuts"] = (_na("estCuts", "Waiting for estimates") if est_up is None else
                      _sig("estCuts", 1 if est_up <= 45 else 0.5 if est_up <= 55 else 0,
                           f"{est_up:.0f}% of companies revised up", "Current-year EPS estimate, last 30 days"))
    value, weight, rows = _total(sig, TOP_SIGNALS, TOP_RULES)
    return {"score": value, "zone": next(n for f, n in TOP_ZONES if value >= f) if value is not None else None,
            "coverage": weight, "signals": rows}


def rsi(closes: list[float], n: int = 14) -> list[float]:
    """Wilder's RSI for each close after the first n; empty with too little history."""
    if len(closes) < n * 4:
        return []
    out, g, l = [], 0.0, 0.0
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        up, dn = max(d, 0.0), max(-d, 0.0)
        if i <= n:
            g, l = g + up / n, l + dn / n
        else:
            g, l = (g * (n - 1) + up) / n, (l * (n - 1) + dn) / n
        if i >= n:
            out.append(100.0 if l == 0 else 100 - 100 / (1 + g / l))
    return out


PC_MIN, PC_STALE = 120, 6          # sessions of history needed for a percentile; days before the feed counts as stale


def put_call(pc: dict[str, float] | None, asof: str) -> dict | None:
    """The automatic put/call reading: the 5-session average of SPY's put/call volume ratio and where it
    ranks among the 5-session averages of the past year (0 = lowest, 100 = highest). None when there is
    too little history or the latest value is stale, so the hand-entered reading is used instead."""
    days = sorted(d for d in (pc or {}) if d <= asof)[-250:]
    if len(days) < PC_MIN or _days(days[-1], asof) > PC_STALE:
        return None
    v = [pc[d] for d in days]
    avgs = [sum(v[i - 4:i + 1]) / 5 for i in range(4, len(v))]
    cur = avgs[-1]
    pct = round(100 * sum(a <= cur for a in avgs[:-1]) / (len(avgs) - 1))
    return {"value": round(cur, 2), "pct": pct, "reading": f"{cur:.2f}, higher than {pct}% of the past year",
            "detail": f"SPY put/call volume, 5-session average through {days[-1]}; latest session {v[-1]:.2f}."}


def _days(a: str, b: str) -> int:
    import datetime as dt
    try:
        return (dt.date.fromisoformat(b) - dt.date.fromisoformat(a)).days
    except ValueError:
        return 10 ** 6


def estimates_up(ests: list[dict]) -> float | None:
    """% of companies whose current-year EPS estimate rose over 30 days."""
    chg = [e["fy1"]["chg30"] for e in ests if e and e.get("fy1") and e["fy1"].get("chg30") is not None]
    return round(100 * sum(1 for x in chg if x > 0) / len(chg), 1) if len(chg) >= MIN_STOCKS else None
