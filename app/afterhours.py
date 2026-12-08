"""Extended-hours index levels rebuilt from the members.

Alpha Vantage's quotes stop at the 4 pm close, but its intraday bars with
extended hours carry pre-market, after-hours and overnight trades, 15 minutes
delayed. So each index is rebuilt from its members: one intraday call per
member, each member's latest extended-hours price against its regular close,
weighted the way the index is weighted (market value for the S&P 500 and the
Nasdaq-100, share price for the Dow), applied to the index's closing level.

Pure functions here; the engine does the fetching and scheduling.
"""
from __future__ import annotations

import datetime as dt

INDEXES = {
    "DJI": {"name": "Dow Jones Industrial Average", "etf": "DIA", "method": "price", "fred": "DJI"},
    "SPX": {"name": "S&P 500", "etf": "SPY", "method": "cap", "fred": "SPX"},
    "NDX": {"name": "Nasdaq-100", "etf": "QQQ", "method": "cap", "fred": "NDX"},
}
REGULAR_OPEN, REGULAR_CLOSE = dt.time(9, 30), dt.time(16, 0)
PRE_OPEN, POST_CLOSE = dt.time(4, 0), dt.time(20, 0)


def session(now: dt.datetime) -> str:
    """Which session New York is in: pre, regular, after, overnight or closed (weekend)."""
    t = now.time()
    if now.weekday() >= 5:
        return "closed"
    if PRE_OPEN <= t < REGULAR_OPEN:
        return "pre"
    if REGULAR_OPEN <= t < REGULAR_CLOSE:
        return "regular"
    if REGULAR_CLOSE <= t < POST_CLOSE:
        return "after"
    return "overnight"


def extended_active(now: dt.datetime) -> bool:
    """When the rebuild is worth running: pre-market and after-hours on weekdays."""
    return session(now) in ("pre", "after")


def split_bars(rows: list[list]) -> dict | None:
    """From one member's intraday bars (ascending [ts, o, h, l, c], timestamps
    marking the END of each bar, Eastern time) find the latest regular close and
    every extended-hours bar after it. Returns None without a regular close.

    A bar labelled 16:00 is the last regular bar; 16:05 onward is after hours;
    the next day's bars before 09:35 are overnight and pre-market.
    """
    close_i = None
    for i in range(len(rows) - 1, -1, -1):
        t = rows[i][0][11:16]
        if "09:31" <= t <= "16:00":
            close_i = i
            break
    if close_i is None:
        return None
    close_day, close = rows[close_i][0][:10], rows[close_i][4]
    ext = [r for r in rows[close_i + 1:] if not ("09:31" <= r[0][11:16] <= "16:00")]   # outside regular hours only
    return {"closeDay": close_day, "close": close, "closeTs": rows[close_i][0],
            "ext": [[r[0], r[4], r[5] if len(r) > 5 else 0] for r in ext],
            "regVol": sum((r[5] if len(r) > 5 else 0) for r in rows
                          if r[0][:10] == close_day and "09:31" <= r[0][11:16] <= "16:00")}


def splice(coarse: list[list], fine: list[list]) -> list[list]:
    """5-minute bars (which reach back to the regular close) up to the close,
    then 1-minute bars after it. The 1-minute feed only covers the last hour
    and forty minutes, so on its own it loses the close late in the session."""
    sp = split_bars(coarse) if coarse else None
    if not sp:
        return fine or coarse
    head = [r for r in coarse if r[0] <= sp["closeTs"]]
    tail = [r for r in (fine or []) if r[0] > sp["closeTs"]]
    if not tail:                                     # no fine prints yet: keep the coarse ones
        tail = [r for r in coarse if r[0] > sp["closeTs"]]
    return head + tail


def rebuild(code: str, members: dict[str, float], bars: dict[str, list[list]], close_level: float | None,
            grid_minutes: int = 5) -> dict:
    """Combine members into one index path.

    members: ticker -> weight (ignored for the Dow, where the share price is the weight).
    bars: ticker -> intraday rows as parse_intraday returns them.
    close_level: the index's own level at the regular close (None -> ratios only).
    """
    spec = INDEXES[code]
    parts, missing = {}, []
    for sym in members:
        sp = split_bars(bars.get(sym) or []) if bars.get(sym) else None
        if not sp:
            missing.append(sym)
            continue
        parts[sym] = sp
    if not parts:
        return {"code": code, "name": spec["name"], "ready": False, "missing": missing}
    # the session everyone is in: the most common regular-close day
    days = {}
    for sp in parts.values():
        days[sp["closeDay"]] = days.get(sp["closeDay"], 0) + 1
    close_day = max(days, key=days.get)
    parts = {s: sp for s, sp in parts.items() if sp["closeDay"] == close_day}
    # weights at the close
    if spec["method"] == "price":
        w = {s: sp["close"] for s, sp in parts.items()}
    else:
        w = {s: members[s] for s in parts}
    tot = sum(w.values())
    covered = (sum(members[s] for s in parts) / sum(members.values())) if spec["method"] == "cap" and sum(members.values()) else len(parts) / len(members)
    # the time grid: every extended bar end seen for any member
    stamps = sorted({r[0] for sp in parts.values() for r in sp["ext"]})
    last_px = {s: sp["close"] for s, sp in parts.items()}
    path, movers = [], {}
    for ts in stamps:
        for s, sp in parts.items():
            for r in sp["ext"]:
                if r[0] == ts:
                    last_px[s] = r[1]
        ratio = sum(w[s] * last_px[s] / parts[s]["close"] for s in parts) / tot
        path.append([ts, round(ratio, 6)])
    ratio = path[-1][1] if path else 1.0
    for s, sp in parts.items():
        movers[s] = round(last_px[s] / sp["close"] - 1, 5)
    traded = sum(1 for s, sp in parts.items() if sp["ext"])
    top = sorted(movers.items(), key=lambda kv: kv[1])
    # Extended-hours volume: shares and dollars traded outside 9:30-4:00 since the close, by member.
    vol = {s: sum(r[2] for r in sp["ext"]) for s, sp in parts.items()}
    dollars = {s: sum(r[1] * r[2] for r in sp["ext"]) for s, sp in parts.items()}
    by_hour: dict[str, int] = {}
    for sp in parts.values():
        for ts, _, v in sp["ext"]:
            h = ts[:13] + ":00"
            by_hour[h] = by_hour.get(h, 0) + v
    reg = sum(sp["regVol"] for sp in parts.values())
    active = sorted(dollars.items(), key=lambda kv: -kv[1])[:5]
    volume = {"shares": sum(vol.values()), "dollars": round(sum(dollars.values())),
              "regularShares": reg, "vsRegular": round(sum(vol.values()) / reg, 4) if reg else None,
              "byHour": sorted(by_hour.items()),
              "active": [{"t": s, "shares": vol[s], "dollars": round(d), "chg": movers[s]} for s, d in active if d > 0]}
    out = {"code": code, "name": spec["name"], "ready": True, "closeDay": close_day,
           "ratio": round(ratio, 6), "chgPct": round((ratio - 1) * 100, 3),
           "asOf": stamps[-1] if stamps else None, "session": None,
           "members": len(members), "priced": len(parts), "traded": traded, "covered": round(covered, 4),
           "missing": missing, "path": path, "volume": volume,
           "up": [{"t": s, "chg": v} for s, v in top[::-1][:5] if v > 0],
           "down": [{"t": s, "chg": v} for s, v in top[:5] if v < 0]}
    if close_level:
        out["close"] = round(close_level, 2)
        out["level"] = round(close_level * ratio, 2)
        out["chg"] = round(close_level * (ratio - 1), 2)
        out["levels"] = [[ts, round(close_level * r, 2)] for ts, r in path]
    return out
