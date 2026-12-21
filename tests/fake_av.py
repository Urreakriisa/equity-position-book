"""A stand-in for Alpha Vantage so the app can run and be tested offline."""
import csv
import datetime as dt
import math
import random
from pathlib import Path
from zoneinfo import ZoneInfo

from app.av import AVError, rating_label


def synthetic(seed: int, start: float, days: int = 320, end: dt.date | None = None) -> list[list]:
    rnd, rows, price = random.Random(seed), [], start
    day, dates = end or dt.date(2026, 10, 6), []
    while len(dates) < days:
        if day.weekday() < 5:
            dates.append(day)
        day -= dt.timedelta(days=1)
    for day in reversed(dates):
        o = price * (1 + rnd.gauss(0, 0.004))
        c = o * (1 + rnd.gauss(0.0005, 0.015))
        rows.append([day.isoformat(), round(o, 2), round(max(o, c) * 1.006, 2), round(min(o, c) * 0.994, 2), round(c, 2)])
        price = c
    return rows


class FakeAV:
    def __init__(self, history: dict[str, list[list]] | None = None, today: str = "2026-10-07"):
        self.history, self.today, self.calls = history or {}, today, []
        self.members: list[str] = []         # what the index ETFs "hold"
        self.no_estimates: set[str] = set()

    @classmethod
    def from_csv_dir(cls, folder: str, **kw):
        hist = {}
        for f in Path(folder).glob("*.csv"):
            rows = [[r[0], *map(float, r[1:5])] for r in csv.reader(f.open()) if r and r[0][:1] in "12"]
            hist[f.stem.upper()] = rows
        return cls(hist, **kw)

    def _rows(self, sym):
        if sym == "BADTICKER":
            raise AVError("no quote returned")
        if sym not in self.history:
            self.history[sym] = synthetic(sum(map(ord, sym)), 40 + sum(map(ord, sym)) % 400)
        return self.history[sym]

    async def quote(self, sym):
        self.calls.append(("quote", sym))
        rows = self._rows(sym)
        prev = rows[-1][4]
        move = math.sin(sum(map(ord, sym))) * 0.02
        last = round(prev * (1 + move), 2)
        o = round(prev * (1 + move / 3), 2)
        return {"last": last, "prevClose": prev, "day": self.today, "o": o,
                "h": round(max(o, last) * 1.004, 2), "l": round(min(o, last) * 0.996, 2)}

    async def daily(self, sym):
        self.calls.append(("daily", sym))
        return [list(r) for r in self._rows(sym)]

    async def daily_cv(self, sym, full=False):
        """[date, close, volume]; volume is steady so up-volume follows the price moves."""
        self.calls.append(("cvfull" if full else "cv", sym))
        rows = self._rows(sym)
        return [[r[0], r[4], 1_000_000 + 1000 * (sum(map(ord, sym)) % 50)] for r in (rows if full else rows[-100:])]

    async def put_call(self, sym, date):
        self.calls.append(("pc", date))
        return 1.0 + (int(date[-2:]) % 7) / 10          # 1.0 to 1.6, by day of the month

    async def intraday(self, sym):
        self.calls.append(("intra", sym))
        out = []
        for day in self._rows(sym)[-22:]:
            o, c = day[1], day[4]
            for k, hour in enumerate(range(10, 17)):
                p0 = o + (c - o) * k / 7
                p1 = o + (c - o) * (k + 1) / 7
                out.append([f"{day[0]} {hour:02d}:00", round(p0, 2), round(max(p0, p1) * 1.002, 2),
                            round(min(p0, p1) * 0.998, 2), round(p1, 2)])
        return out

    async def overview(self, sym):
        self.calls.append(("ov", sym))
        if sym in ("SPY", "DIA", "ONEQ", "IWM"):
            return {}
        last = self._rows(sym)[-1][4]
        k = sum(map(ord, sym))
        counts = [k % 12, 20 + k % 25, k % 9, k % 3, 0]
        return {"name": f"{sym} Corporation",
                "target": {"avg": round(last * (1.05 + (k % 40) / 100), 2), "analysts": sum(counts),
                           "rating": rating_label(*counts), "split": counts},
                "beta5y": round(0.5 + (k % 30) / 10, 2), "ma50": last, "ma200": last * 0.9,
                "mktcap": 1e11 + k * 1e9, "pe": 25.0, "fpe": 12.0 + k % 30, "industry": "TEST INDUSTRY",
                "px": last, "sector": ("TECHNOLOGY", "HEALTHCARE", "FINANCIAL SERVICES", "UTILITIES")[k % 4],
                "val": {"peg": round(0.6 + (k % 23) / 10, 2), "evEbitda": 18.0 + k % 9, "evRev": 6.0, "ps": 7.0, "pb": 9.0,
                        "eps": round(last / 25, 2), "revGrowth": round((k % 40) / 100, 3), "epsGrowth": round((k % 55) / 100, 3),
                        "margin": round(0.08 + (k % 31) / 100, 3), "opMargin": round(0.1 + (k % 37) / 100, 3),
                        "roe": round(0.05 + (k % 45) / 100, 3), "roa": 0.1, "divYield": 0.01, "revenue": 5e10,
                        "hi52": round(last * (1.02 + (k % 17) / 100), 2), "lo52": round(last * 0.7, 2), "exDiv": None}}

    async def earnings(self, sym):
        self.calls.append(("earn", sym))
        k = sum(map(ord, sym))
        return [{"fiscal": f"2026-0{9 - 3 * i}-30" if i < 3 else "2025-12-31", "date": f"2026-0{10 - 3 * i}-2{i}" if i < 3 else "2026-01-25",
                 "eps": round(1.0 + i / 10, 2), "est": 1.0, "surp": round(((k + i) % 7 - 2) * 2.5, 2), "time": "post-market"}
                for i in range(4)]

    async def income_statement(self, sym):
        self.calls.append(("inc", sym))
        return [{"fiscal": f"2026-0{9 - 3 * i}-30" if i < 3 else f"202{5 - (i - 3) // 4}-{12 - 3 * ((i - 3) % 4):02d}-31",
                 "oi": 1e9, "pbt": 1.1e9, "tax": 0.2e9, "ni": 0.9e9} for i in range(12)]

    async def earnings_calendar(self, symbol=None):
        self.calls.append(("ecal", symbol))
        base = dt.datetime.now(ZoneInfo("America/New_York")).date()   # the app counts days in New York time
        syms = [symbol] if symbol else sorted(set(self.history) | set(self.members))
        return {s: {"date": (base + dt.timedelta(days=sum(map(ord, s)) % 25)).isoformat(), "fiscal": "2026-09-30",
                    "est": round(1 + sum(map(ord, s)) % 9 / 10, 2), "time": "post-market"} for s in syms}

    async def estimates(self, sym, today):
        self.calls.append(("est", sym))
        if sym in self.no_estimates:
            raise AVError("This is a premium endpoint")
        k = sum(map(ord, sym))
        row = lambda eps, n: {"date": "2026-12-31", "eps": eps, "n": n, "d30": round(eps / (1 + (k % 11 - 4) / 100), 4),
                              "d90": round(eps / (1 + (k % 13 - 5) / 100), 4), "chg30": round((k % 11 - 4) / 100, 4),
                              "chg90": round((k % 13 - 5) / 100, 4), "up30": k % 9, "down30": k % 4, "rev": 1e10}
        return {"fy1": row(8.0, 30), "fy2": row(9.5, 28), "q1": row(2.1, 25)}

    async def etf_holdings(self, sym):
        return list(await self.etf_weights(sym))

    async def etf_weights(self, sym):
        self.calls.append(("etf", sym))
        if not self.members:
            raise AVError("no ETF holdings returned")
        names = self.members[:40] if sym == "QQQ" else self.members[:30] if sym == "DIA" else self.members
        n = len(names)
        return {s: round(2 * (n - i) / (n * (n + 1)), 6) for i, s in enumerate(names)}   # descending, sums to 1

    async def intraday_extended(self, sym, interval="5min"):
        """5-minute bars: a regular day closing at 16:00, then after-hours prints that drift
        by a per-symbol amount; a few symbols have no after-hours trades at all."""
        self.calls.append(("xh", sym))
        k = sum(map(ord, sym))
        day = self._rows(sym)[-1] if sym in self.history else None
        close = day[4] if day else 100.0 + k % 50
        d = self.today                                   # the same day the stand-in quote reports
        out = [[f"{d} 15:55", close, close, close, close], [f"{d} 16:00", close, close, close, close]]
        if k % 7 == 0:
            return out                                    # no extended-hours trades
        drift = ((k % 11) - 5) / 1000                      # -0.5% .. +0.5%
        if interval == "1min":                           # the last prints only, no close bar
            out = []
        for j, hm in enumerate(("16:05", "16:30", "17:00", "18:00") if interval != "1min" else ("18:01", "18:02", "18:03", "18:04")):
            p = round(close * (1 + drift * (j + 1) / 4), 4)
            out.append([f"{d} {hm}", p, p, p, p])
        return out

    async def news(self, sym):
        self.calls.append(("news", sym))
        return [{"ticker": sym, "title": f"{sym} headline {i}", "source": "Example Wire",
                 "url": f"https://example.com/{sym.lower()}/{i}", "date": "2026-10-0%d" % (7 - i), "ts": "2026100%dT120000" % (7 - i),
                 "sent": round(0.3 - i * 0.25, 2), "label": ("Bullish", "Neutral", "Somewhat-Bearish")[i]}
                for i in range(3)]

    def index_closes(self, code):
        """Index closes in step with the ETF history, at an index-like level, through yesterday."""
        etf = {"SPX": "SPY", "DJI": "DIA", "IXIC": "ONEQ", "NDX": "QQQ"}[code]
        mult = {"SPX": 8.6, "DJI": 92.0, "IXIC": 212.0, "NDX": 40.0}[code]
        rows = self._rows(etf)
        return {r[0]: round(r[4] * mult * (1 + 0.0002 * (i % 7)), 2) for i, r in enumerate(rows[:-1])}

    async def tbill(self):
        return {"tbill3m": 4.21, "asOf": "2026-10-06"}

    async def aclose(self):
        pass
