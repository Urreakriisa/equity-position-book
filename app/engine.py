"""Keeps market data fresh in the background and assembles what the page shows."""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import logging
import time
from zoneinfo import ZoneInfo

from . import afterhours, analogs, analytics, barometer, build, econ, fred, ideas, normalize, social
from .av import AVError
from .store import Store

log = logging.getLogger("engine")
NY = ZoneInfo("America/New_York")
HIST_ROWS = 760                       # about three years of sessions
# Each index is charted through the ETF that tracks it (index data itself
# needs a higher Alpha Vantage plan).
INDEX_ETFS = {"SPX": ("S&P 500", "SPY"), "DJI": ("Dow Jones", "DIA"),
              "IXIC": ("Nasdaq Composite", "ONEQ"), "NDX": ("Nasdaq-100", "QQQ"), "RUT": ("Russell 2000", "IWM")}
CHART_INDEXES = ("SPX", "DJI", "IXIC")
# The list earlier builds pre-filled; kept only so it can be cleared once.
OV_VERSION = 2                        # bump when the stored overview gains fields
UNIVERSE_ETFS = ("SPY", "QQQ")        # the screen covers what these two hold
MEMBER_ETFS = ("SPY", "QQQ", "DIA")   # index members, with weights, for the extended-hours rebuild
WEEK = 7 * 24 * 3600
FEEDS = {"quote": "Prices", "hist": "Price history", "ov": "Fundamentals and targets", "news": "News",
         "rates": "Treasury yield", "earn": "Earnings history", "ecal": "Earnings calendar",
         "est": "Earnings estimates", "inc": "Income statements", "etf": "Index members", "intra": "Hourly prices", "idx": "Index levels (FRED)", "xh": "Extended-hours bars", "xh1": "Extended-hours bars (1-minute)",
         "fs": "Volatility, yields and credit (FRED)", "bd": "Market breadth", "soc": "Social sentiment (X)", "pc": "Put/call ratio", "aaii": "AAII survey", "attn": "Fear and greed attention (X)",
         "cx": "Economic backdrop (FRED)"}
LEADERS = {"Banks": "KBE", "Semiconductors": "SOXX"}     # barometer: is leadership turning up
BREADTH_ETF = "SPY"                   # market breadth is counted over the S&P 500's members
PRESET_WATCH = ["STX", "MU", "IREN", "USAR", "META", "BABA", "STRL", "TSM", "TTMI", "SIMO"]


def now_ny() -> dt.datetime:
    return dt.datetime.now(NY)


def market_open(now: dt.datetime | None = None) -> bool:
    now = now or now_ny()
    return now.weekday() < 5 and dt.time(9, 30) <= now.time() < dt.time(16, 20)


def last_session(now: dt.datetime | None = None) -> str:
    """Date of the most recent session that should be complete (holidays are
    not known here; the staleness check below is throttled to allow for them)."""
    now = now or now_ny()
    day = now.date()
    if now.weekday() >= 5 or now.time() < dt.time(16, 20):
        day -= dt.timedelta(days=1)
    while day.weekday() >= 5:
        day -= dt.timedelta(days=1)
    return day.isoformat()


def sma(values: list[float], n: int) -> float | None:
    return round(sum(values[-n:]) / n, 4) if len(values) >= n else None


class Engine:
    def __init__(self, store: Store, av, quote_interval: int = 60, delayed: bool = True, indexes: bool = False):
        self.store, self.av = store, av
        self.indexes = indexes          # the after-hours index page and its background rebuild
        self.breadth_pause = 0.3        # seconds between stocks in the daily breadth pass
        self._breadth_tried = 0.0
        self.social = None              # app.social.Social, set when both API keys are configured
        self._social_tried = 0.0
        self._pc_tried = 0.0
        self._aaii_tried = 0.0
        self._note_tried = 0.0
        self._attn_tried = 0.0
        self.quote_interval = max(15, quote_interval)
        self.delayed = delayed
        self._failed: dict[str, float] = {}
        self.on_alert = None            # called with each new alert event
        self._tasks: list[asyncio.Task] = []
        self.last_error = ""
        self.feeds: dict[str, dict] = {}     # per data feed: last success, last failure
        self.universe_pause = 1.5            # seconds between stocks in the weekly screen
        self._est_off_until = 0.0
        self._cache: dict[str, tuple] = {}

    # ---- symbols -----------------------------------------------------------
    def held(self) -> list[str]:
        return sorted({l["ticker"] for l in self.store.list_lots()})

    def etfs(self) -> list[str]:
        return [etf for _, etf in INDEX_ETFS.values()]

    def watchlist(self) -> list[str]:
        return self.store.list_watch()

    # ---- lifecycle ---------------------------------------------------------
    def start(self):
        if self.av is None:
            return
        self._tasks = [asyncio.create_task(self._quote_loop()), asyncio.create_task(self._slow_loop()),
                       asyncio.create_task(self._universe_loop()), asyncio.create_task(self._breadth_loop()),
                       asyncio.create_task(self._social_loop())]
        if self.indexes:
            self._tasks.append(asyncio.create_task(self._extended_loop()))

    async def stop(self):
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def kick(self, symbols: list[str]):
        """A position was just added: load its data now instead of waiting."""
        if self.av is None or not symbols:
            return
        async def run():
            for s in symbols:
                self._failed = {k: v for k, v in self._failed.items() if not k.endswith(":" + s)}
                await self._fresh("quote", s, 0, self._load_quote)
                await self._fresh("ov", s, 0, self._load_overview)
                await self._ensure_history(s)
                await self._fresh("news", s, 0, self._load_news)
                await self._fresh("earn", s, 0, self._load_earnings)
                await self._fresh("est", s, 0, self._load_estimates)
            await self._fresh("ecal", "", 0, self._load_calendar)
            await asyncio.to_thread(self.check_earnings)
        self._tasks.append(asyncio.create_task(run()))

    async def _quote_loop(self):
        while True:
            try:
                symbols = await asyncio.to_thread(lambda: self.held() + self.etfs() + self.watchlist())
                await asyncio.gather(*(self._fresh("quote", s, 0, self._load_quote) for s in dict.fromkeys(symbols)))
                if afterhours.extended_active(now_ny()):
                    # extended-hours prices for the book: one intraday call per symbol, every four minutes
                    async def load(s):
                        return {"rows": await self.av.intraday_extended(s)}
                    for s in dict.fromkeys(symbols):
                        await self._fresh("xh", s, 240, load, quiet=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("quote loop")
            await asyncio.sleep(self.quote_interval if market_open() else
                                240 if afterhours.extended_active(now_ny()) else 900)

    async def _slow_loop(self):
        while True:
            try:
                held, watch = await asyncio.to_thread(self.held), await asyncio.to_thread(self.watchlist)
                for s in dict.fromkeys(held + self.etfs() + watch + list(LEADERS.values())):
                    await self._ensure_history(s)
                for s in dict.fromkeys(held + watch):
                    await self._fresh("ov", s, 24 * 3600, self._load_overview, ver=OV_VERSION)
                for s in held:
                    await self._fresh("news", s, 3600, self._load_news)
                await self._fresh("rates", "", 12 * 3600, self._load_rates)
                for code in fred.SERIES:
                    await self._fresh("idx", code, 4 * 3600, self._load_index, quiet=True)
                for code in fred.MARKET:
                    await self._fresh("fs", code, 4 * 3600, self._load_market, quiet=True)
                for code in fred.CONTEXT:
                    await self._fresh("cx", code, 12 * 3600, self._load_context, quiet=True)
                await asyncio.to_thread(self.barometer_tick)
                await self._fresh("ecal", "", 12 * 3600, self._load_calendar)
                for s in dict.fromkeys(held + watch):
                    # an empty result (the feed answered with nothing) is retried after an hour, not a day
                    await self._fresh("earn", s, 3600 if not (self.store.get(f"earn:{s}") or {}).get("q") else 24 * 3600, self._load_earnings)
                    await self._fresh("est", s, 3600 if not (self.store.get(f"est:{s}") or {}).get("fy1") else 24 * 3600, self._load_estimates)
                    await self._fresh("inc", s, 3600 if not (self.store.get(f"inc:{s}") or {}).get("q") else 7 * 86400, self._load_income, quiet=True)
                await asyncio.to_thread(self.check_earnings)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("slow loop")
            await asyncio.sleep(120)

    async def _universe_loop(self):
        """Once a week, refresh fundamentals and estimates for every member of
        the S&P 500 and Nasdaq 100, a few stocks at a time so prices keep their
        share of the rate limit."""
        await asyncio.sleep(60)                        # the book's own data goes first
        while True:
            try:
                await self.screen_pass()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("universe loop")
            await asyncio.sleep(1800)

    async def screen_pass(self) -> int:
        """Reload whatever the screen's data is missing or older than a week.
        Returns how many stocks were touched."""
        for etf in UNIVERSE_ETFS:
            await self._fresh("etf", etf, WEEK, self._load_etf, quiet=True)
        touched = 0
        for s in self.universe():
            a = await self._fresh("ov", s, WEEK, self._load_overview, ver=OV_VERSION, quiet=True)
            b = None
            if a is not False and time.time() >= self._est_off_until:
                b = await self._fresh("est", s, WEEK, self._load_estimates, quiet=True)
            if a is not None or b is not None:
                touched += 1
                await asyncio.sleep(self.universe_pause)
        return touched

    def universe(self) -> list[str]:
        out: dict[str, None] = {}
        for etf in UNIVERSE_ETFS:
            out.update(dict.fromkeys((self.store.get(f"etf:{etf}") or {}).get("symbols") or []))
        return list(out)

    # ---- loaders -----------------------------------------------------------
    async def _fresh(self, kind: str, sym: str, max_age: float, loader, ver: int | None = None,
                     quiet: bool = False) -> bool | None:
        """Reload one cached item if it is missing or old. Returns True when it
        was reloaded, False when the reload failed, None when nothing was due."""
        key = f"{kind}:{sym}" if sym else kind
        cur = self.store.get(key)
        if cur and max_age and time.time() - cur.get("at", 0) < max_age and (ver is None or cur.get("v") == ver):
            return None
        if time.time() - self._failed.get(key, 0) < (60 if kind == "quote" else 3 * 3600 if quiet else 600):
            return None                                # back off after a failure
        feed = self.feeds.setdefault(kind, {})
        try:
            value = await loader(sym)
            value["at"] = time.time()
            if ver is not None:
                value["v"] = ver
            await asyncio.to_thread(self.store.put, key, value)
            self._failed.pop(key, None)
            feed.update(ok=time.time(), streak=0)
            if kind == "quote":
                self.last_error = ""
            return True
        except AVError as e:
            self._failed[key] = time.time()
            feed.update(failed=time.time(), error=str(e), symbol=sym, streak=feed.get("streak", 0) + 1)
            if kind == "est" and feed["streak"] >= 5:  # not on the plan, or down: stop asking for a while
                self._est_off_until = time.time() + 6 * 3600
            if not quiet:
                self.last_error = f"{sym or kind}: {e}"
            log.warning("%s failed: %s", key, e)
            return False

    def feed_status(self, detail: bool = False) -> dict:
        """ok / failed / pending for each data feed. A feed counts as failed
        when its latest attempt failed and it has not worked since."""
        out = {}
        for kind, label in FEEDS.items():
            f = self.feeds.get(kind) or {}
            state = "pending" if not f else "failed" if f.get("failed", 0) > f.get("ok", 0) else "ok"
            if state == "failed" and f.get("ok"):
                state = "partial"                      # worked for some symbols, failed for the latest
            out[kind] = {"label": label, "state": state, "error": f.get("error") if state != "ok" else None,
                         "symbol": f.get("symbol") if state != "ok" else None} if detail else state
        return out

    async def _load_quote(self, sym):
        q = await self.av.quote(sym)
        await asyncio.to_thread(self._check_alert, sym, q)
        return q

    # ---- price alerts ------------------------------------------------------
    def alerts(self) -> dict:
        a = self.store.get("alerts") or {}
        return {"default": a.get("default"), "watchDefault": a.get("watchDefault"), "by": a.get("by") or {},
                "earnDays": a.get("earnDays", 3),       # 0 turns earnings alerts off
                "price": a.get("price") or {}}          # ticker -> {"above": x, "below": y}: fire once, then clear

    def set_alerts(self, default: float | None, watch_default: float | None, by: dict[str, float],
                   earn_days: int | None = None, price: dict | None = None) -> None:
        cur = self.alerts()
        self.store.put("alerts", {"default": default, "watchDefault": watch_default, "by": by,
                                  "earnDays": cur["earnDays"] if earn_days is None else earn_days,
                                  "price": cur["price"] if price is None else price})

    def _check_alert(self, sym: str, q: dict) -> None:
        """Record the first time a stock's move for the day reaches its alert
        level. One event per stock, per trading day, per level. A stock's own
        level wins; otherwise holdings and watchlist names each have a general one."""
        cfg = self.alerts()
        held = sym in self.held()
        if held:
            general = cfg["default"]
        elif sym in self.watchlist():
            general = cfg["watchDefault"]
        else:
            return
        level = cfg["by"].get(sym, general)
        move = (q["last"] / q["prevClose"] - 1) * 100
        if level and abs(move) >= level:
            self._fire({"id": f'{sym}-{q["day"]}-{level:g}', "ticker": sym, "day": q["day"], "pct": round(move, 2),
                        "threshold": level, "last": q["last"], "at": time.time(), "watch": not held})
        # Price levels: alert once when the price reaches the level, then clear it.
        px = dict(cfg["price"].get(sym) or {})
        hit = [d for d, lv in px.items() if lv and ((d == "above" and q["last"] >= lv) or (d == "below" and q["last"] <= lv))]
        if hit:
            for d in hit:
                self._fire({"id": f'px-{sym}-{d}-{px[d]:g}-{q["day"]}', "kind": "price", "ticker": sym, "day": q["day"],
                            "dir": d, "level": px[d], "last": q["last"], "pct": round(move, 2), "at": time.time(),
                            "watch": not held})
                px.pop(d)
            price = {**cfg["price"], sym: px} if px else {k: v for k, v in cfg["price"].items() if k != sym}
            self.store.put("alerts", {**self.store.get("alerts"), "price": price})

    def _fire(self, event: dict) -> None:
        """Record an alert event once, and notify."""
        events = (self.store.get("alert_events") or {}).get("items", [])
        if any(e["id"] == event["id"] for e in events):
            return
        events.append(event)
        self.store.put("alert_events", {"items": events[-100:]})
        if self.on_alert:
            try:
                self.on_alert(event)
            except Exception:                              # a notifier must never break pricing
                log.exception("alert notifier failed")
        log.info("alert: %s", event["id"])

    async def _load_overview(self, sym):
        return {**await self.av.overview(sym), "v": OV_VERSION}

    async def _load_news(self, sym):
        return {"items": await self.av.news(sym)}

    async def _load_index(self, code):
        return {"c": await self.index_source(code)}

    async def index_source(self, code):
        return await fred.closes(code)

    def index_levels(self, code: str) -> dict | None:
        """Latest known close of the index itself, and the ETF close on that day,
        so the page can scale the ETF's live move to the index's level."""
        closes = (self.store.get(f"idx:{code}") or {}).get("c") or {}
        etf = INDEX_ETFS[code][1]
        rows = (self.store.get(f"hist:{etf}") or {}).get("rows") or []
        etf_c = {r[0]: r[4] for r in rows}
        common = [d for d in closes if d in etf_c]
        if not common:
            return None
        d = max(common)
        return {"date": d, "close": closes[d], "etfClose": etf_c[d]}

    async def _load_rates(self, _):
        return await self.av.tbill()

    async def _load_earnings(self, sym):
        q = await self.av.earnings(sym)
        if not q:
            raise AVError("no earnings history returned")       # keep the old copy and retry later
        return {"q": q}

    async def _load_income(self, sym):
        q = await self.av.income_statement(sym)
        if not q:
            raise AVError("no income statement returned")
        return {"q": q}

    async def _load_estimates(self, sym):
        return await self.av.estimates(sym, now_ny().date().isoformat())

    async def _load_etf(self, sym):
        weights = await self.av.etf_weights(sym)
        return {"symbols": list(weights), "weights": weights}

    # ---- market barometer ------------------------------------------------
    async def _load_market(self, code):
        return {"c": await self.market_source(code)}

    async def market_source(self, code):
        return await fred.closes(code, years=1)

    async def _load_context(self, code):
        return {"c": await self.context_source(code)}

    async def context_source(self, code):
        """FRED, and Alpha Vantage (which republishes the same series) when FRED cannot be reached."""
        try:
            return await fred.closes(code, years=3)
        except AVError:
            if self.av is None:
                raise
            return await self.av.economic(code)

    # ---- put/call ratio (SPY, from Alpha Vantage) ----------------------------
    PC_SYMBOL, PC_KEEP = "SPY", 260

    def pc_series(self) -> dict[str, float]:
        return (self.store.get("baro:pc") or {}).get("c") or {}

    def pc_missing(self) -> list[str]:
        """Finished sessions of the past year with no stored ratio, newest first."""
        have, done = self.pc_series(), last_session()
        days = [d for d in sorted(self._spx_closes()) if d <= done][-self.PC_KEEP:]
        return [d for d in reversed(days) if d not in have]

    async def pc_pass(self, limit: int = 300) -> int:
        """Load the ratios still missing (the whole year the first time, then one a day)."""
        todo, got, feed = self.pc_missing()[:limit], 0, self.feeds.setdefault("pc", {})
        if not todo or self.av is None:
            return 0
        series = dict(self.pc_series())
        for i, day in enumerate(todo):
            try:
                series[day] = await self.av.put_call(self.PC_SYMBOL, day)
                got, feed["ok"] = got + 1, time.time()
            except Exception as e:
                feed["failed"] = time.time()
                if i == 0 or got == 0:
                    log.warning("put/call %s: %s", day, e)
                if i == 0 and len(todo) > 1 and got == 0:
                    continue                    # the newest session is often not published yet: try the earlier ones
                if got == 0:
                    break                       # the endpoint itself is failing: stop rather than spend calls
            if (i + 1) % 25 == 0:
                await asyncio.to_thread(self.store.put, "baro:pc", {"c": dict(sorted(series.items())[-self.PC_KEEP:]), "at": time.time()})
            await asyncio.sleep(self.breadth_pause)
        if not got and len(todo) == 1:
            feed["ok"] = time.time()            # only the newest session is missing: it is published a day late
        if got:
            await asyncio.to_thread(self.store.put, "baro:pc", {"c": dict(sorted(series.items())[-self.PC_KEEP:]), "at": time.time()})
            await asyncio.to_thread(self.barometer_tick)
        return got

    async def _breadth_loop(self):
        """Once a day after the close, reload closes and volumes for every S&P 500
        member and recount market breadth."""
        await asyncio.sleep(90)
        while True:
            try:
                if time.time() - self._pc_tried > 3 * 3600 and self.pc_missing():
                    self._pc_tried = time.time()
                    await self.pc_pass()
                if self.breadth_due():
                    await self.breadth_pass()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("breadth loop")
            await asyncio.sleep(600)

    # ---- social sentiment index (X) ------------------------------------------
    async def _social_loop(self):
        """Once per session, after the close: sample X and classify the posts."""
        await asyncio.sleep(150)
        while True:
            try:
                for due, run in ((self.attention_due, self.attention_pass), (self.aaii_due, self.aaii_pass), (self.note_due, self.note_pass)):
                    try:
                        if due():
                            await run()
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        pass                    # already logged; one feed failing must not hold up the others
                if self.social_due():
                    await self.social_pass()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("social loop")
            await asyncio.sleep(900)

    def social_items(self) -> list[dict]:
        return (self.store.get("soc:hist") or {}).get("items") or []

    def social_due(self) -> bool:
        if not (self.social and self.social.ready):
            return False
        have = max((h["d"] for h in self.social_items() if h.get("v") == social.VERSION), default="")
        return have < last_session() and time.time() - self._social_tried > 3 * 3600      # a failed pass is retried, not hammered

    async def social_pass(self) -> dict:
        """One paid sample for the latest finished session. Stores counts only."""
        if not (self.social and self.social.ready):
            raise social.SocialError("X_BEARER_TOKEN and ANTHROPIC_API_KEY are not both set")
        self._social_tried, day = time.time(), last_session()
        feed = self.feeds.setdefault("soc", {})
        try:
            row = await self.social.reading(day)
        except Exception as e:
            feed["failed"], feed["error"] = time.time(), str(e)[:200]
            log.warning("social sentiment: %s", e)
            raise
        feed["ok"] = time.time()
        items = [h for h in self.social_items() if h["d"] != day] + [row]
        self.store.put("soc:hist", {"items": sorted(items, key=lambda h: h["d"])[-400:], "at": time.time()})
        return row

    def attention_due(self) -> bool:
        if not (self.social and self.social.x_token) or time.time() - self._attn_tried < 6 * 3600:
            return False
        rows = (self.store.get("soc:attn") or {}).get("items") or []
        have = max((r["d"] for r in rows), default="")
        yesterday = (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=1)).isoformat()
        newest = next((r for r in rows if r["d"] == have), {})
        return have < yesterday or any(k not in newest for k in social.ATTENTION) or not self.store.get("soc:hours")   # also when a count is new

    async def attention_pass(self) -> int:
        """Three cheap count requests: the last week of daily fear, greed and base post counts."""
        self._attn_tried = time.time()
        feed = self.feeds.setdefault("attn", {})
        try:
            rows = await self.social.attention()
        except Exception as e:
            feed["failed"], feed["error"] = time.time(), str(e)[:200]
            log.warning("fear attention: %s", e)
            raise
        feed["ok"] = time.time()
        old = {r["d"]: r for r in (self.store.get("soc:attn") or {}).get("items") or []}
        old.update({r["d"]: r for r in rows})
        await asyncio.to_thread(self.store.put, "soc:attn", {"items": sorted(old.values(), key=lambda r: r["d"])[-400:], "at": time.time()})
        try:                                        # the same count by the hour; a failure here must not lose the daily counts
            hours = {**((self.store.get("soc:hours") or {}).get("h") or {}), **await self.social.hourly()}
            await asyncio.to_thread(self.store.put, "soc:hours", {"h": dict(sorted(hours.items())[-24 * 45:]), "at": time.time()})
        except Exception as e:
            log.warning("hourly counts: %s", e)
        return len(rows)

    def social_view(self) -> dict:
        f = self.feeds.get("soc") or {}
        return {**social.summary(self.social_items()), "configured": bool(self.social and self.social.ready),
                "attention": social.attention_view((self.store.get("soc:attn") or {}).get("items") or []),
                "hours": social.hours_view((self.store.get("soc:hours") or {}).get("h") or {}),
                "volume": social.volume_view((self.store.get("soc:attn") or {}).get("items") or [],
                                             next((h.get("index") for h in reversed(self.social_items()) if h.get("v") == social.VERSION), None)),
                "error": f.get("error") if f.get("failed", 0) > f.get("ok", 0) else None,
                "sample": social.SAMPLE, "minSided": social.MIN_SIDED}

    def breadth_due(self) -> bool:
        have = (self.store.get("baro:breadth") or {}).get("end") or ""
        now = now_ny()
        soon = now.weekday() < 5 and dt.time(16, 20) <= now.time() < dt.time(20, 0)   # the day's bars may not be out yet
        return have < last_session() and time.time() - self._breadth_tried > (1800 if soon else 6 * 3600)

    async def breadth_pass(self) -> int:
        """Returns how many stocks were loaded. A stock already up to date costs
        nothing; one that is behind costs one call (100 sessions), or its whole
        history the first time or after a split."""
        self._breadth_tried = time.time()
        await self._fresh("etf", BREADTH_ETF, WEEK, self._load_etf, quiet=True)
        want, done = last_session(), 0
        for sym in self.members(BREADTH_ETF):
            cur = self.store.get(f"bd:{sym}")
            if cur and cur.get("end", "") >= want:
                continue
            async def load(s, cur=cur):
                done_rows = lambda rows: [r for r in rows if r[0] <= want]     # drop an unfinished session
                enough = cur and len(cur.get("v") or []) >= barometer.MIN_VOLUMES       # older records kept too few volumes
                rec = barometer.merge(cur, done_rows(await self.av.daily_cv(s))) if enough else None
                if rec is None:
                    rows = done_rows(await self.av.daily_cv(s, full=True))
                    if len(rows) < 2:
                        raise AVError("too little history")
                    rec = barometer.compact(rows)
                return rec
            if await self._fresh("bd", sym, 0, load, quiet=True):
                done += 1
                await asyncio.sleep(self.breadth_pause)
        await asyncio.to_thread(self.breadth_count)
        await asyncio.to_thread(self.barometer_tick)
        return done

    def breadth_count(self) -> dict | None:
        records = {s: r for s in self.members(BREADTH_ETF) if (r := self.store.get(f"bd:{s}"))}
        dates = [r[0] for r in (self.store.get(f"hist:{BREADTH_ETF}") or {}).get("rows") or []]
        out = barometer.breadth(records, dates)
        if out:
            out["members"] = len(self.members(BREADTH_ETF))
            self.store.put("baro:breadth", {**out, "at": time.time()})
        return out

    def _index_closes(self, code: str) -> dict[str, float]:
        """An index's closes from FRED, plus the latest session scaled from its ETF when FRED is a day behind."""
        closes = dict((self.store.get(f"idx:{code}") or {}).get("c") or {})
        cl = self.close_level(code) if closes else None
        lv = self.index_levels(code) if closes else None
        if lv:
            # Every session FRED has not published yet, not only the latest: on a Monday FRED can still
            # end on Thursday while the ETF's quote is already on the new session, and Friday's close
            # must not fall out of the series (the barometer would step back a session and lose a reading).
            last = max(closes)
            for r in (self.store.get(f"hist:{INDEX_ETFS[code][1]}") or {}).get("rows") or []:
                if r[0] > last:
                    closes[r[0]] = round(lv["close"] * r[4] / lv["etfClose"], 2)
        if cl and cl["date"] and cl["date"] > max(closes):
            closes[cl["date"]] = round(cl["level"], 2)
        done = last_session()                    # a session still trading is not a close
        return {d: v for d, v in closes.items() if d <= done}

    def _spx_closes(self) -> dict[str, float]:
        return self._index_closes("SPX")

    def barometer_manual(self) -> dict:
        return (self.store.get("baro:manual") or {}).get("values") or {}

    def set_barometer_manual(self, values: dict) -> None:
        cur, today = self.barometer_manual(), now_ny().date().isoformat()
        for key, v in values.items():
            if v is None:
                cur.pop(key, None)
            else:
                cur[key] = {"value": v, "date": today}
        self.store.put("baro:manual", {"values": cur})
        self.barometer_tick()

    # ---- AAII survey, read automatically ------------------------------------
    def aaii_due(self) -> bool:
        """Look once a day while the stored survey is more than six days old (it is weekly, out on Thursdays)."""
        if not (self.social and self.social.llm_key) or time.time() - self._aaii_tried < 20 * 3600:
            return False
        cur = self.barometer_manual().get("aaii") or {}
        return not cur.get("date") or (now_ny().date() - dt.date.fromisoformat(cur["date"])).days > 6

    async def aaii_pass(self) -> dict:
        self._aaii_tried, today = time.time(), now_ny().date().isoformat()
        feed = self.feeds.setdefault("aaii", {})
        try:
            got = await social.aaii_lookup(self.social.llm_key, self.social.model, today)
        except Exception as e:
            feed["failed"], feed["error"] = time.time(), str(e)[:200]
            log.warning("AAII survey: %s", e)
            raise
        feed["ok"] = time.time()
        cur = self.barometer_manual()
        if (cur.get("aaii") or {}).get("date", "") < got["week"]:          # never replace a newer reading with an older one
            for key, v in (("aaii", got["bearish"]), ("aaiiBulls", got["bullish"])):
                cur[key] = {"value": v, "date": got["week"], "auto": True}
            await asyncio.to_thread(self.store.put, "baro:manual", {"values": cur})
            await asyncio.to_thread(self.barometer_tick)
        return got

    def barometer_trend(self, n: int = 120) -> list[dict]:
        """The reading by session for the trend chart: readings recorded live, preceded by readings
        reconstructed for earlier sessions from the stored series (est: True). A reconstruction leaves
        out what has no history (earnings estimates, hand-entered surveys, and breadth before its
        60-session record), and it never feeds the paper portfolios, which stay live-only."""
        live = self._baro_hist()
        raw, done = self._baro_raw(), last_session()
        first = live[0]["d"] if live else "9999"
        days = [d for d in sorted(raw["spx"]) if d <= done and d < first][-n:]
        key = (first, len(days), days[-1] if days else "", (raw["br"] or {}).get("end"), len(raw["pc"]), tuple(len(c) for c in raw["ctx"].values()))
        if self._cache.get("trend", (None,))[0] != key:
            back = []
            for d in days:
                r = self._score(self._baro_inputs(d, raw), None, None, d, past=True)
                if r["bull"] is not None and r["bullCoverage"] >= 50:
                    back.append({"d": d, "score": r["bull"], "side": r["side"], "cov": r["bullCoverage"], "est": True})
            self._cache["trend"] = (key, back)
        return self._cache["trend"][1] + [{"d": h["d"], "score": h["score"], "side": h.get("side"), "cov": h.get("cov"), "est": False, **({"prov": True} if h.get("prov") else {})} for h in live]

    def barometer_backtest(self, windows=(30, 60, 90, 120)) -> list[dict]:
        """What following the stance would have turned $1,000 into over the last N sessions, on each index.
        Past stances come from the reconstructed readings (see barometer_trend), so this is a backtest:
        approximate, built with hindsight, and separate from the live paper portfolios."""
        hist = self._stances(self.barometer_trend(n=130))
        out = []
        for n in windows:
            part = hist[-(n + 1):]
            row = {"sessions": max(0, len(part) - 1), "asked": n, "since": part[0]["d"] if part else None, "indexes": []}
            for code, name in barometer.BOOK_INDEXES:
                b = barometer.book(part, self._index_closes(code))
                days = [r["exp"] for r in b["rows"][:-1]]
                row["indexes"].append({"code": code, "name": name, "value": b["value"], "ret": b["ret"], "bench": b["bench"], "benchRet": b["benchRet"],
                                       "drawdown": b["drawdown"], "hit": b["hit"], "changes": b["changes"],
                                       "long": sum(e > 0 for e in days), "short": sum(e < 0 for e in days), "cash": sum(e == 0 for e in days)})
            if not out or row["sessions"] > out[-1]["sessions"]:          # a window longer than the history adds nothing new
                out.append(row)
        return out

    HIST_V = 7          # bumped when the stance rules change: the readings are kept and their stances set again (see HIST_RESCORE)
    HIST_RESCORE = 6    # an older history that is re-scored in place, not dropped (see _baro_settle)
    SETTLE_AFTER = 3    # sessions after which a reading still waiting for late data is closed as it stands

    def _baro_hist(self) -> list[dict]:
        h = self.store.get("baro:hist") or {}
        return (h.get("items") or []) if h.get("v") == self.HIST_V else []

    def _baro_put(self, items: list[dict]) -> None:
        self.store.put("baro:hist", {"v": self.HIST_V, "items": sorted(items, key=lambda h: h["d"])[-400:]})

    def _restance(self, items: list[dict], start: int = 0) -> None:
        """Set the stance again, from the whole series, for the live readings from `start` on (a reading changed there)."""
        if not items:
            return
        back = [h for h in self.barometer_trend() if h["est"] and h["d"] < items[0]["d"]]
        sts = self._stances(back + [{"d": h["d"], "score": h["score"], "cov": h.get("cov"), "side": h.get("side")} for h in items])[len(back):]
        for h, x in list(zip(items, sts))[start:]:
            st = x["st"] if (h.get("cov") or 0) >= barometer.MIN_COVERAGE else barometer.stance(h["score"], h.get("cov") or 0)
            h["stance"], h["exp"] = st["name"], st["exposure"]

    def _baro_settle(self) -> None:
        """Close the readings of earlier sessions that were still waiting for late data.
        A reading is provisional while an input (the FRED series, put/call) has not reached its
        close; it is scored again with data up to that close only, and becomes final when
        every input has arrived or SETTLE_AFTER sessions have passed. A final reading is never
        scored again. A history kept by an earlier build, whose readings mixed dates, is
        re-scored once the same way."""
        raw = self.store.get("baro:hist") or {}
        old = raw.get("v") == self.HIST_RESCORE
        items = [dict(h) for h in raw.get("items") or []] if old or raw.get("v") == self.HIST_V else []
        days = sorted(self._spx_closes())
        if not items or not days:
            return
        asof, first = days[-1], 0 if old else None
        # A session inside the live history with no reading (one was lost, or the app was down at that
        # close) is scored now from data up to its close, like a provisional one.
        have = {h["d"] for h in items}
        gaps = [d for d in days if items[0]["d"] < d < min(asof, items[-1]["d"]) and d not in have]
        items = sorted(items + [{"d": d, "prov": True, "gap": True} for d in gaps], key=lambda h: h["d"])
        for i, h in enumerate(items):
            if h["d"] >= asof or not (old or h.get("prov")):
                continue
            first = i if first is None else first
            gap = h.pop("gap", False)
            r = self._barometer_at(h["d"])
            if r["bull"] is not None and r["asOf"] == h["d"]:
                h.update({"score": r["bull"], "zone": r["bullZone"], "cov": r["bullCoverage"], "side": r["side"]})
                self._log_signs(r)
            elif gap:
                h["drop"] = True                       # that close cannot be scored: leave the gap
                continue
            if r["pending"] and sum(1 for d in days if d > h["d"]) < self.SETTLE_AFTER:
                h["prov"] = True
            else:
                h.pop("prov", None)
        if first is not None:
            items = [h for h in items if not h.get("drop")]
            first = min(first, len(items) - 1)
            if old:                                    # so the reconstruction stops where the live history starts
                self._baro_put(items)
            self._restance(items, first)
            self._baro_put(items)

    def _with_indexes(self, trend: list[dict]) -> list[dict]:
        """The trend series with each session's index closes, for the overlay on the chart."""
        spx, ndx = self._index_closes("SPX"), self._index_closes("NDX")
        return [{**h, "spx": spx.get(h["d"]), "ndx": ndx.get(h["d"])} for h in trend]

    def _stances(self, series: list[dict]) -> list[dict]:
        """The stance at each close of a reading series ({d, score, cov, side}): see barometer.stances."""
        sts = barometer.stances(series, self._spx_closes())
        return [{"d": h["d"], "score": h["score"], "stance": st["name"], "exp": st["exposure"], "st": st} for h, st in zip(series, sts)]

    def barometer_now(self) -> dict:
        b = self._barometer_raw()
        if b["bull"] is not None and b["asOf"] and b["bullCoverage"] >= barometer.MIN_COVERAGE:
            series = [h for h in self.barometer_trend() if h["d"] < b["asOf"]] + [{"d": b["asOf"], "score": b["bull"], "cov": b["bullCoverage"], "side": b["side"]}]
            b["stance"] = self._stances(series)[-1]["st"]
        if b["pending"]:
            b["stance"] = {**b["stance"], "why": (b["stance"].get("why") or "") + self._provisional_note(b)}
        return b

    # Which dated input each sign reads, for marking a sign whose input has not reached the close yet.
    SIGN_INPUT = {"vixSpike": ("VIX",), "vixDiv": ("VIX",), "volCurve": ("VIX", "VIX3M"), "ust2": ("UST2",), "credit": ("HY",),
                  "washout": ("bd",), "lowsDiv": ("bd",), "thrust": ("bd",), "zweig": ("bd",), "leaders": ("ld",), "putCall": ("pc",),
                  "lowVol": ("VIX",), "volTurn": ("VIX",), "ust2Up": ("UST2",), "creditWide": ("HY",),
                  "narrow": ("bd",), "lowsRise": ("bd",), "downDay": ("bd",), "leadersDown": ("ld",), "putCallLow": ("pc",)}
    INPUT_NAMES = {"VIX": "the VIX", "VIX3M": "the 3-month VIX", "UST2": "the two-year yield", "HY": "the credit spread",
                   "bd": "market breadth", "ld": "the bank and semiconductor ETFs", "pc": "the put/call ratio"}

    def _barometer_raw(self) -> dict:
        return self._barometer_at()

    def _baro_raw(self) -> dict:
        """Everything the reading uses, as stored: read once, then cut per close by _baro_inputs."""
        return {"spx": self._spx_closes(), "br": self.store.get("baro:breadth") or None, "pc": self.pc_series(),
                "mkt": {code: (self.store.get(f"fs:{code}") or {}).get("c") or {} for code in fred.MARKET},
                "ctx": {code: (self.store.get(f"cx:{code}") or {}).get("c") or {} for code in fred.CONTEXT},
                "rows": {name: (self.store.get(f"hist:{etf}") or {}).get("rows") or [] for name, etf in LEADERS.items()}}

    def _baro_inputs(self, day: str | None = None, raw: dict | None = None) -> dict:
        """Every dated input cut to the close being scored (the latest S&P 500 close, or `day`), so nothing
        published later can leak into it; 'last' is the latest date each one reaches."""
        raw = raw or self._baro_raw()
        spx = raw["spx"]
        if day:
            spx = {d: v for d, v in spx.items() if d <= day}
        asof = max(spx) if spx else None
        upto = lambda series: {d: v for d, v in (series or {}).items() if asof is None or d <= asof}
        mkt = {code: upto(c) for code, c in raw["mkt"].items()}
        last = {code: max(c) for code, c in mkt.items() if c}
        br = raw["br"]
        if br and asof and (br.get("end") or "") > asof:           # breadth already counted for a later session
            dates = br.get("dates") or []
            ahead = sum(1 for x in dates if x and x > asof)
            keep = [x for x in dates if x and x <= asof]
            br = ({**br, "end": keep[-1], "dates": dates[:len(dates) - ahead],
                   **{f: br[f][:len(br[f]) - ahead] for f in ("above50", "lows", "upvol")}} if keep else None)
        if br and br.get("end"):
            last["bd"] = br["end"]
        rows = {name: [r for r in rs if asof is None or r[0] <= asof] for name, rs in raw["rows"].items()}
        if all(rows.values()):
            last["ld"] = min(rs[-1][0] for rs in rows.values())
        pc = upto(raw["pc"])
        if len(pc) >= barometer.PC_MIN and asof and barometer._days(max(pc), asof) <= barometer.PC_STALE:
            last["pc"] = max(pc)                                    # only while the automatic reading is the one in use
        return {"asof": asof, "spx": spx, "mkt": mkt, "br": br, "pc": pc, "last": last,
                "ctx": {code: upto(c) for code, c in raw["ctx"].items()},
                "leaders": {name: [r[4] for r in rs] for name, rs in rows.items()},
                "late": {k: d for k, d in last.items() if asof and d < asof}}

    def _similar(self, i: dict) -> dict | None:
        """The analogs of the close in inputs i (see app/analogs.py); None until its measures have loaded."""
        f = analogs.features(i["spx"], i["mkt"]["VIX"], i["mkt"].get("VIX3M"), i["mkt"]["UST2"], i["br"], i["leaders"])
        return analogs.nearest(f, i["asof"], backdrop=analogs.context(i["ctx"], sorted(i["spx"]))) if f else None

    def _outlook(self, i: dict, past: bool = False) -> int | None:
        """The similar-situations outlook from 0 to 100: where the mean 60-session outcome of this close's
        analogs, matched on the market and the economic backdrop, ranks among the outlooks of all earlier
        closes. For a past close whose measures are no longer all stored, the library's own figure."""
        if not i["asof"]:
            return None
        res = self._similar(i)
        if res and res["context"]:
            return analogs.rank(res["mean60"], i["asof"])
        return analogs.stored(i["asof"]) if past else None

    def _score(self, i: dict, manual: dict | None, est_up: float | None, today: str, past: bool = False) -> dict:
        """The reading for the close in inputs i. In a selloff it is the average of two scores: the signs,
        and the similar-situations outlook (what followed past closes like this one, in a market and an
        economy like this one). Without an outlook, and outside selloffs, the signs stand alone."""
        mkt = i["mkt"]
        b = barometer.score(i["spx"], mkt["VIX"], mkt["UST2"], mkt["HY"], i["br"], i["leaders"], manual, est_up, today, i["pc"], mkt.get("VIX3M"))
        b["signsScore"], b["outlook"] = b["bull"], None
        look = self._outlook(i, past) if b["side"] == "bottom" and b["bull"] is not None else None
        if look is not None:
            b["outlook"] = look
            b["bull"] = int((b["signsScore"] + look) / 2 + 0.5)
            b["bullZone"] = barometer.zone(b["bull"])
            b["stance"] = barometer.stance(b["bull"], b["bullCoverage"])
            b["regime"] = f'{b["regime"]} The reading averages the signs (score {b["signsScore"]}) with what followed similar situations (score {look}).'
        return b

    def _barometer_at(self, day: str | None = None) -> dict:
        """One reading from inputs cut to the close being scored. 'pending' lists the inputs that have
        not reached that close yet: while it is not empty the reading is provisional."""
        i = self._baro_inputs(day)
        late = i["late"]
        ests = [self.store.get(f"est:{s}") for s in self.universe()]
        today = now_ny().date().isoformat() if day is None else day
        b = self._score(i, self.barometer_manual(), barometer.estimates_up([e for e in ests if e]), today, past=day is not None)
        for x in b["signals"] + b["top"]["signals"]:
            behind = [late[k] for k in self.SIGN_INPUT.get(x["key"], ()) if k in late]
            if behind and x["score"] is not None:
                x["through"] = min(behind)
                head = x["detail"] and x["detail"].rstrip(".") + ". "
                x["detail"] = f'{head}Provisional: data through {x["through"]}.'
        b["pending"] = [{"key": k, "name": self.INPUT_NAMES[k], "through": d} for k, d in late.items()]
        if b["side"] == "bottom" and b["bull"] is not None and b["outlook"] is None:
            # a selloff's reading needs the outlook too: until its measures have loaded the signs stand in, provisionally
            b["pending"].append({"key": "cx", "name": "the similar-situations outlook", "through": None})
        return b

    def barometer_analogs(self) -> dict | None:
        """What followed the past closes most like the latest one (see app/analogs.py), with the note on
        what is driving the market now. None until every measure it needs has loaded."""
        i = self._baro_inputs()
        key = (i["asof"], tuple(sorted(i["last"].items())), tuple((k, max(c) if c else "") for k, c in sorted(i["ctx"].items())))
        if self._cache.get("analogs", (None,))[0] != key:
            out = self._similar(i)
            if out:
                wait = [self.INPUT_NAMES[k] for k in ("VIX", "VIX3M", "UST2", "bd", "ld") if k in i["late"]]
                out["provisional"] = bool(wait)
                out["waiting"] = wait
                out["score"] = analogs.rank(out.pop("mean60"), i["asof"]) if out["context"] else None
            self._cache["analogs"] = (key, out)
        out = self._cache["analogs"][1]
        return {**out, "note": self.store.get("baro:note") or None} if out else None

    # ---- what is driving the market now: a short note written by the language model from a web search ----
    def note_due(self) -> bool:
        """Once per close, after it, while the analogs are there to compare with."""
        if not (self.social and self.social.llm_key) or time.time() - self._note_tried < 6 * 3600:
            return False
        a = self.barometer_analogs()
        return bool(a) and ((self.store.get("baro:note") or {}).get("d") or "") < a["asOf"]

    async def note_pass(self) -> dict:
        self._note_tried, today = time.time(), now_ny().date().isoformat()
        a = self.barometer_analogs()
        try:
            note = await social.market_note(self.social.llm_key, self.social.model, today, [(e["name"], e["news"]) for e in a["episodes"]])
        except Exception as e:
            log.warning("market note: %s", e)
            raise
        note = {"d": a["asOf"], "written": today, **note}
        await asyncio.to_thread(self.store.put, "baro:note", note)
        return note

    def _provisional_note(self, b: dict) -> str:
        names = [p["name"] for p in b["pending"]]
        text = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
        return f" Provisional: {text} {'is' if len(names) == 1 else 'are'} not in for this close yet; the reading is final once {'it arrives' if len(names) == 1 else 'they arrive'}."

    SIGNS_KEEP = 2000   # closes of sign scores kept: about eight years

    def _log_signs(self, b: dict) -> None:
        """Keep every sign's score for the close in reading b, so each sign can later be checked against
        what the market did next. 's' is the latest scoring of that close (final once nothing is pending);
        'p' is the first provisional one, kept to show how much late data moves a reading."""
        d = b.get("asOf")
        if not d or b.get("bull") is None:
            return
        items = (self.store.get("baro:signs") or {}).get("items") or []
        old = next((x for x in items if x["d"] == d), None)
        row = {"d": d, "side": b["side"], "reading": b["bull"], "signs": b.get("signsScore", b.get("score")), "look": b.get("outlook"),
               "top": b["top"]["score"], "s": {x["key"]: x["score"] for x in b["signals"] + b["top"]["signals"]}}
        if b.get("pending"):
            row["prov"] = True
        first = (old or {}).get("p") or ((old or {}).get("s") if (old or {}).get("prov") else None) or (row["s"] if row.get("prov") else None)
        if first:
            row["p"] = first
        if old != row:
            self.store.put("baro:signs", {"items": sorted([x for x in items if x["d"] != d] + [row], key=lambda x: x["d"])[-self.SIGNS_KEEP:]})

    def sign_record(self, horizons=(5, 20)) -> dict:
        """Each sign's record so far: after closes where it scored 1, 0.5 or 0, the S&P 500's average move
        over the next 5 and 20 sessions (%), with how many closes that rests on, against all recorded closes.
        Only settled closes count. With few closes it shows nothing yet: see 'closes'."""
        items = [x for x in (self.store.get("baro:signs") or {}).get("items") or [] if not x.get("prov")]
        spx = self._spx_closes()
        days = sorted(spx)
        pos = {d: i for i, d in enumerate(days)}

        def ahead(d: str, h: int) -> float | None:
            i = pos.get(d)
            return (spx[days[i + h]] / spx[d] - 1) * 100 if i is not None and i + h < len(days) else None

        def mean(rows: list[dict], h: int) -> dict:
            v = [f for x in rows if (f := ahead(x["d"], h)) is not None]
            return {"n": len(v), "avg": round(sum(v) / len(v), 2) if v else None}

        names = {k: (side, name) for side, sigs in (("bottom", barometer.SIGNALS), ("top", barometer.TOP_SIGNALS)) for k, _, name, _ in sigs}
        moved = [x for x in items if x.get("p")]
        return {"closes": len(items), "since": items[0]["d"] if items else None, "horizons": list(horizons),
                "all": {f"f{h}": mean(items, h) for h in horizons},
                # how far the first provisional reading of a close was from its final one, sign by sign
                "provisional": {"closes": len(moved),
                                "signsChanged": round(sum(sum(1 for k, v in x["s"].items() if x["p"].get(k) != v) for x in moved) / len(moved), 1) if moved else None},
                "signs": [{"key": k, "side": side, "sign": name,
                           "levels": {lv: {"closes": sum(1 for x in items if x["s"].get(k) == sc),
                                           **{f"f{h}": mean([x for x in items if x["s"].get(k) == sc], h) for h in horizons}}
                                      for lv, sc in (("met", 1), ("partly", 0.5), ("notYet", 0))}}
                          for k, (side, name) in names.items()]}

    def barometer_tick(self) -> dict:
        """Recompute, keep one reading per session, and alert when the zone changes.
        The latest close's reading is rewritten as its late inputs arrive, always from data up to
        that close; once a newer close exists it is settled by _baro_settle and left alone."""
        self._baro_settle()
        b = self.barometer_now()
        if b["bull"] is None or not b["asOf"]:
            return b
        self._log_signs(b)
        hist = self._baro_hist()
        prev = next((h for h in reversed(hist) if h["d"] < b["asOf"]), None)
        same = hist[-1] if hist and hist[-1]["d"] == b["asOf"] else None
        st = b["stance"]
        entry = {"d": b["asOf"], "score": b["bull"], "zone": b["bullZone"], "cov": b["bullCoverage"], "side": b["side"],
                 "stance": st["name"], "exp": st["exposure"]}
        if b["pending"]:
            entry["prov"] = True                       # an input has not reached this close yet: see _baro_settle
        if any(b["asOf"] < h["d"] <= last_session() for h in hist):
            # The index series ends before a close already on record (its source is a session behind):
            # the stored readings stand, and nothing is written until the series catches up.
            return b
        if same != entry:
            self._baro_put([h for h in hist if h["d"] < b["asOf"]] + [entry])      # also drops a reading taken mid-session
        # One alert when the hypothetical stance changes from the previous session's.
        if prev and prev.get("stance") and prev["stance"] != st["name"] and b["bullCoverage"] >= barometer.MIN_COVERAGE:
            self._fire({"id": f'baro-{b["asOf"]}-{st["name"]}', "kind": "barometer", "ticker": "MARKET",
                        "day": b["asOf"], "zone": b["bullZone"], "stance": st["name"], "was": prev["stance"],
                        "score": b["bull"], "at": time.time()})
        return b

    def barometer(self) -> dict:
        """Everything the Barometer tab shows."""
        b = self.barometer_now()
        br = self.store.get("baro:breadth") or {}
        members = self.members(BREADTH_ETF)
        loaded = sum(1 for s in members if self.store.get(f"bd:{s}"))
        series = {k: br.get(k) for k in ("dates", "above50", "lows", "upvol")} if br else None
        zones = [{"from": f, "name": n} for f, n in reversed(barometer.ZONES)]
        # On the 0-100 bullish scale the top side runs the other way: no top signs is the bullish end.
        top_gauge = [{"from": f, "name": n} for (f, _), (_, n) in zip(reversed(barometer.ZONES), barometer.TOP_ZONES)]
        return {**b, "zones": zones, "gaugeZones": zones if b["side"] == "bottom" else top_gauge,
                "groups": [{"key": k, "name": n, "note": t} for k, n, t in barometer.GROUPS],
                "topGroups": [{"key": k, "name": n, "note": t} for k, n, t in barometer.TOP_GROUPS],
                "manual": {k: {**spec, **(self.barometer_manual().get(k) or {})} for k, spec in barometer.MANUAL.items()},
                "history": self._baro_hist(),
                "analogs": self.barometer_analogs(),
                "trend": self._with_indexes(self.barometer_trend()),
                "backtest": self.barometer_backtest(),
                "stances": [{"from": f, "name": n, "exposure": e} for f, n, e in reversed(barometer.STANCES)],
                "stanceRules": {"correction": barometer.CORRECTION, "minCoverage": barometer.MIN_COVERAGE,
                                "confirm": barometer.CONFIRM, "trendDays": barometer.TREND_DAYS},
                "book": barometer.book(self._baro_hist(), self._spx_closes()),
                "books": [{"code": code, "name": name,
                           **barometer.book(self._baro_hist(), self._index_closes(code))}
                          for code, name in barometer.BOOK_INDEXES],
                "social": self.social_view(),
                "breadth": {"end": br.get("end"), "stocks": br.get("stocks"), "members": len(members),
                            "loaded": loaded, "series": series},
                "feeds": {k: self.feed_status()[k] for k in ("fs", "bd", "idx", "etf")}}

    def barometer_feed(self) -> dict:
        """The barometer as three small tables, for the read-only public feed: a
        one-row summary, every sign of both sides, and the paper portfolios by close.
        Market data and the two hand-entered survey readings only; nothing about the book."""
        b = self.barometer()
        active = b if b["side"] == "bottom" else b["top"]
        sigs = active["signals"]
        status = {1: "Met", 0.5: "Partly", 0: "Not yet", None: "Not measured"}
        groups = {"bottom": {g["key"]: f'{g["name"]}: {g["note"].lower()}' for g in b["groups"]},
                  "top": {g["key"]: f'{g["name"]}: {g["note"].lower()}' for g in b["topGroups"]}}
        rows = [{"key": x["key"], "side": side, "group": groups[side][x["group"]], "sign": x["name"], "weight": x["weight"],
                 "rule": x["rule"], "reading": x["reading"], "detail": x["detail"], "score": x["score"], "status": status[x["score"]]}
                for side, part in (("bottom", b), ("top", b["top"])) for x in part["signals"]]
        summary = {"asOf": b["asOf"], "side": b["side"], "regime": b["regime"], "reading": b["bull"], "zone": b["bullZone"],
                   "coverage": b["bullCoverage"], "signs": len(sigs),
                   "met": sum(1 for x in sigs if x["score"] == 1), "partly": sum(1 for x in sigs if x["score"] == 0.5),
                   "notYet": sum(1 for x in sigs if x["score"] == 0), "unmeasured": sum(1 for x in sigs if x["score"] is None),
                   "stance": b["stance"]["name"], "exposure": b["stance"]["exposure"], "why": b["stance"].get("why"),
                   "outlook": (b["stance"].get("outlook") or {}).get("label"), "outlookWhy": (b["stance"].get("outlook") or {}).get("why"),
                   "bottomScore": b["score"], "topScore": b["top"]["score"], "drawdown": b["index"]["drawdown"],
                   "zoneLow": b["gaugeZones"][0]["name"], "zoneMid": b["gaugeZones"][1]["name"], "zoneHigh": b["gaugeZones"][2]["name"]}
        by = {}
        for k in b["books"]:
            p = "" if k["code"] == "SPX" else "ndx"
            for r in k["rows"]:
                row = by.setdefault(r["d"], {"date": r["d"], "reading": r["score"], "stance": r["stance"], "exposure": r["exp"]})
                row.update({"spx": r["spx"], "dayChange": r["chg"], "portfolio": r["value"], "buyAndHold": r["bench"]} if not p else
                           {"ndx": r["spx"], "ndxChange": r["chg"], "ndxPortfolio": r["value"], "ndxBuyAndHold": r["bench"]})
        book = [r for r in sorted(by.values(), key=lambda r: r["date"]) if "portfolio" in r and "ndxPortfolio" in r]
        return {"asOf": b["asOf"], "build": build.BUILD, "summary": [summary], "signals": rows, "book": book,
                "pending": b["pending"],          # inputs not yet published for this close; empty when the reading is final
                "analogs": b["analogs"],          # what followed the most similar past closes; None until its data has loaded
                # in a selloff the reading is the average of the signs' score and the similar-situations outlook; None when the signs stand alone
                "blend": {"signs": b["signsScore"], "outlook": b["outlook"], "reading": b["bull"]} if b.get("outlook") is not None else None,
                "social": {k: v for k, v in self.social_view().items() if k in ("latest", "avg5", "sessions", "needed", "extremes", "panic5", "euphoria5", "attention", "volume", "hours")},
                "history": [{"d": h["d"], "reading": h["score"], "est": h["est"], "spx": h.get("spx"), "ndx": h.get("ndx")} for h in b["trend"]],
                "backtest": b["backtest"],
                "signRecord": self.sign_record(),      # each sign against what the S&P 500 did next, from the closes recorded so far
                "verify": {"signals": len(rows), "book": len(book), "reading": b["bull"],
                           "weights": sum(x["weight"] for x in sigs if x["score"] is not None),
                           "spxPortfolio": book[-1]["portfolio"] if book else None,
                           "ndxPortfolio": book[-1]["ndxPortfolio"] if book else None}}

    # ---- extended-hours indexes --------------------------------------------
    # Refresh cadence per index in extended hours, seconds. The key allows about 75
    # calls a minute: the Dow's 30 members every minute, the Nasdaq-100 every three,
    # the S&P 500's ~500 every ten, which together just fit.
    CADENCE = {"DJI": 60, "NDX": 180, "SPX": 600}
    # Overnight the venues are thin; a slower cadence per index, still independent, so none waits on the others.
    NIGHT_CADENCE = {"DJI": 300, "NDX": 600, "SPX": 1800}

    async def _extended_loop(self):
        """Rebuild the Dow, S&P 500 and Nasdaq-100 from their members' bars:
        continuously in pre-market and after-hours, half-hourly overnight, and
        once after a restart so the last session's reading is there."""
        await asyncio.sleep(45)
        while True:
            try:
                ses = afterhours.session(now_ny())
                if ses in ("pre", "after"):
                    await asyncio.gather(*(self._index_loop(code, self.CADENCE, ("pre", "after")) for code in self.CADENCE))
                elif ses == "overnight":
                    await asyncio.gather(*(self._index_loop(code, self.NIGHT_CADENCE, ("overnight",)) for code in self.CADENCE))
                elif self.extended_stale():
                    await self.extended_pass()
                    await asyncio.sleep(1800 if self.extended_stale() else 60)   # a holiday, or no bars yet
                else:
                    await asyncio.sleep(120)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("extended-hours loop")
                await asyncio.sleep(300)

    async def _index_loop(self, code: str, cadence: dict, sessions: tuple):
        """One index on its own cadence, until the session changes."""
        while afterhours.session(now_ny()) in sessions:
            started = time.monotonic()
            await self.extended_pass(codes=(code,), cadence=cadence[code])
            await asyncio.sleep(max(5.0, cadence[code] - (time.monotonic() - started)))

    def extended_stale(self) -> bool:
        """True when any index has no reading for the latest completed session,
        e.g. right after a restart: the bars for that session still exist."""
        day = last_session()
        for code in afterhours.INDEXES:
            x = self.store.get(f"ah:{code}") or {}
            if not x.get("ready") or (x.get("closeDay") or "") < day:
                return True
        return False

    async def extended_pass(self, codes=("DJI", "NDX", "SPX"), cadence: int | None = None) -> None:
        for etf in MEMBER_ETFS:
            await self._fresh("etf", etf, WEEK, self._load_etf, quiet=True)
        for code in codes:
            spec = afterhours.INDEXES[code]
            members = self.members(spec["etf"])
            if not members:
                continue
            bars = {}
            cadence = cadence or 240
            fine = cadence <= 60                          # 1-minute prints for the fastest index
            async def load5(s):
                return {"rows": await self.av.intraday_extended(s, "5min")}
            async def load1(s):
                return {"rows": await self.av.intraday_extended(s, "1min")}
            for sym in list(members) + [spec["etf"]]:
                # 5-minute bars carry the regular close; refreshed every few hours when 1-minute prints do the work
                await self._fresh("xh", sym, 3 * 3600 if fine else max(30, cadence - 10), load5, quiet=True)
                rows = (self.store.get(f"xh:{sym}") or {}).get("rows")
                if fine:
                    await self._fresh("xh1", sym, 45, load1, quiet=True)
                    rows = afterhours.splice(rows or [], (self.store.get(f"xh1:{sym}") or {}).get("rows") or [])
                if rows:
                    bars[sym] = rows
            await asyncio.to_thread(self._store_extended, code, members, bars)

    def members(self, etf: str) -> dict[str, float]:
        e = self.store.get(f"etf:{etf}") or {}
        w = e.get("weights")
        if not w and e.get("symbols"):                  # stored before weights were kept
            w = {s: 1.0 for s in e["symbols"]}
        return w or {}

    def close_level(self, code: str) -> dict | None:
        """The index's level at the latest regular close: the last FRED close
        scaled by the tracking ETF's close since (exact on the FRED day itself)."""
        lv = self.index_levels(code)
        if not lv:
            return None
        etf = INDEX_ETFS[code][1]
        rows = (self.store.get(f"hist:{etf}") or {}).get("rows") or []
        q = self.store.get(f"quote:{etf}") or {}
        day, px = (q.get("day"), q.get("last")) if q.get("day") and q["day"] > lv["date"] else (lv["date"], lv["etfClose"])
        if rows and rows[-1][0] > (day or ""):
            day, px = rows[-1][0], rows[-1][4]
        return {"date": day, "level": lv["close"] * px / lv["etfClose"], "exact": day == lv["date"]}

    def _store_extended(self, code: str, members: dict[str, float], bars: dict) -> None:
        spec = afterhours.INDEXES[code]
        cl = self.close_level(code)
        out = afterhours.rebuild(code, members, bars, cl["level"] if cl else None)
        if cl:
            out["closeDate"], out["closeExact"] = cl["date"], cl["exact"]
        etf_sp = afterhours.split_bars(bars.get(spec["etf"]) or []) if bars.get(spec["etf"]) else None
        if etf_sp and etf_sp["ext"]:
            out["etf"] = {"symbol": spec["etf"], "chgPct": round((etf_sp["ext"][-1][1] / etf_sp["close"] - 1) * 100, 3),
                          "asOf": etf_sp["ext"][-1][0]}
        out["at"] = time.time()
        self.store.put(f"ah:{code}", out)

    def extended(self) -> dict:
        """Everything the after-hours page shows."""
        now = now_ny()
        out = {"session": afterhours.session(now), "now": now.strftime("%Y-%m-%d %H:%M"), "indexes": []}
        for code in ("DJI", "SPX", "NDX"):
            x = self.store.get(f"ah:{code}")
            if x:
                out["indexes"].append({k: v for k, v in x.items() if k != "path"})
            else:
                out["indexes"].append({"code": code, "name": afterhours.INDEXES[code]["name"], "ready": False,
                                       "members": len(self.members(afterhours.INDEXES[code]["etf"]))})
        out["feeds"] = {k: self.feed_status()[k] for k in ("xh", "etf", "idx")}
        return out

    async def _load_calendar(self, _):
        """One call returns every scheduled report for three months; keep the
        ones for stocks the app follows."""
        cal = await self.av.earnings_calendar()
        keep = set(await asyncio.to_thread(lambda: self.held() + self.watchlist())) | set(self.universe())
        return {"by": {s: v for s, v in cal.items() if s in keep}}

    # ---- earnings ----------------------------------------------------------
    def next_earnings(self, sym: str) -> dict | None:
        today = now_ny().date().isoformat()
        for key in ("ecal", f"ecal1:{sym}"):
            e = ((self.store.get(key) or {}).get("by") or {}).get(sym)
            if e and e["date"] >= today:
                days = (dt.date.fromisoformat(e["date"]) - now_ny().date()).days
                return {**e, "days": days}
        return None

    def check_earnings(self) -> None:
        """Record one alert per stock and report date once the report is
        within the chosen number of days."""
        days = self.alerts()["earnDays"]
        if not days:
            return
        held = self.held()
        events = (self.store.get("alert_events") or {}).get("items", [])
        new = []
        for sym in dict.fromkeys(held + self.watchlist()):
            e = self.next_earnings(sym)
            if not e or e["days"] > days:
                continue
            eid = f'earn-{sym}-{e["date"]}'
            if any(x["id"] == eid for x in events):
                continue
            new.append({"id": eid, "kind": "earnings", "ticker": sym, "day": now_ny().date().isoformat(),
                        "date": e["date"], "days": e["days"], "est": e.get("est"), "time": e.get("time"),
                        "at": time.time(), "watch": sym not in held})
        if not new:
            return
        self.store.put("alert_events", {"items": (events + new)[-100:]})
        for event in new:
            if self.on_alert:
                try:
                    self.on_alert(event)
                except Exception:
                    log.exception("alert notifier failed")
            log.info("alert: %s reports earnings on %s", event["ticker"], event["date"])

    def fundamentals(self, sym: str) -> dict:
        """Valuation, earnings and estimates for one stock, as the page shows them."""
        ov = self.store.get(f"ov:{sym}") or {}
        hist = normalize.adjusted((self.store.get(f"earn:{sym}") or {}).get("q") or [],
                                  (self.store.get(f"inc:{sym}") or {}).get("q") or [])
        pe_adj = normalize.trailing_pe(hist, (self.store.get(f"quote:{sym}") or {}).get("last"))
        return {"sector": (ov.get("sector") or "").title() or None,
                "industry": (ov.get("industry") or "").title() or None,
                "val": ov.get("val"), "pe": ov.get("pe"), "peAdj": pe_adj, "fpe": ov.get("fpe"), "mktcap": ov.get("mktcap"),
                "earn": {"next": self.next_earnings(sym), "hist": hist},
                "est": {k: v for k, v in (self.store.get(f"est:{sym}") or {}).items() if k in ("fy1", "fy2", "q1")}}

    async def _ensure_history(self, sym: str):
        cur = self.store.get(f"hist:{sym}")
        want = last_session()
        if cur and cur.get("rows"):
            if cur["rows"][-1][0] >= want:
                return
            # Stale: retry soon just after the close, otherwise sparingly
            # (a market holiday looks stale all day).
            now = now_ny()
            soon = now.weekday() < 5 and dt.time(16, 20) <= now.time() < dt.time(19, 0)
            if time.time() - cur.get("at", 0) < (900 if soon else 6 * 3600):
                return
        async def load(s):
            rows = await self.av.daily(s)
            today = now_ny().date().isoformat()
            if rows and rows[-1][0] >= today and last_session() < today:
                rows = [r for r in rows if r[0] < today]      # drop the unfinished session
            if len(rows) < 2:
                raise AVError("too little history")
            return {"rows": rows[-HIST_ROWS:]}
        await self._fresh("hist", sym, 0, load)

    async def intraday(self, sym: str) -> dict:
        """Hourly bars for the last month, for the 1M chart. Fetched when asked
        for and kept half an hour while the market is open, six hours otherwise."""
        if self.av is None:
            raise AVError("Market data is off")
        async def load(s):
            return {"rows": (await self.av.intraday(s))[-200:]}
        await self._fresh("intra", sym, 1800 if market_open() else 6 * 3600, load, quiet=True)
        rows = (self.store.get(f"intra:{sym}") or {}).get("rows") or []
        if len(rows) < 2:
            raise AVError(f"No hourly data for {sym}")
        return {"symbol": sym, "d": [r[0] for r in rows], "o": [r[1] for r in rows], "h": [r[2] for r in rows],
                "l": [r[3] for r in rows], "c": [r[4] for r in rows]}

    async def lookup(self, sym: str) -> dict:
        """Price, history and consensus for any ticker, fetched on demand for
        the chart's ticker box. Nothing is added to the portfolio or watchlist."""
        if self.av is None:
            raise AVError("Market data is off")
        await self._fresh("quote", sym, 55, self._load_quote)
        await self._ensure_history(sym)
        await self._fresh("ov", sym, 24 * 3600, self._load_overview, ver=OV_VERSION)
        await self._fresh("earn", sym, 24 * 3600, self._load_earnings, quiet=True)
        await self._fresh("est", sym, 24 * 3600, self._load_estimates, quiet=True)
        if not self.next_earnings(sym):
            async def one(s):
                return {"by": await self.av.earnings_calendar(s)}
            await self._fresh("ecal1", sym, 24 * 3600, one, quiet=True)
        view, rows = self._quote_view(sym), (self.store.get(f"hist:{sym}") or {}).get("rows") or []
        if not view or len(rows) < 2:
            raise AVError(f"No price data found for {sym}")
        ov = self.store.get(f"ov:{sym}") or {}
        return {"symbol": sym, "live": self._live(sym),
                "quote": {**view, "name": ov.get("name") or sym, "target": ov.get("target"),
                          "beta5y": ov.get("beta5y"), **self.fundamentals(sym)},
                "hist": {"d": [r[0] for r in rows], "o": [r[1] for r in rows], "h": [r[2] for r in rows],
                         "l": [r[3] for r in rows], "c": [r[4] for r in rows]}}

    # ---- what the page reads -----------------------------------------------
    def _ext_view(self, sym: str, view: dict | None) -> dict | None:
        """The latest extended-hours price when it belongs to the session after
        the quote's own day: {last, asOf, close, chgPct}."""
        if not view:
            return None
        rows = (self.store.get(f"xh:{sym}") or {}).get("rows")
        sp = afterhours.split_bars(rows) if rows else None
        if not sp or not sp["ext"] or sp["closeDay"] < view["asOf"][:10]:
            return None
        ts, px = sp["ext"][-1][0], sp["ext"][-1][1]
        return {"last": px, "asOf": ts, "close": sp["close"], "chgPct": round((px / sp["close"] - 1) * 100, 2),
                "session": "pre" if ts[11:16] < "09:30" else "after"}

    def market_day(self) -> str | None:
        """The trading day the feed is on, taken from the S&P 500 ETF's quote: a thinly
        traded stock whose quote is still dated earlier has not traded since then."""
        return (self.store.get("quote:SPY") or {}).get("day") or None

    def _quote_view(self, sym: str) -> dict | None:
        """Latest price for a symbol: the live quote, else the last close."""
        q, h = self.store.get(f"quote:{sym}"), self.store.get(f"hist:{sym}")
        rows = (h or {}).get("rows") or []
        if q:
            at = dt.datetime.fromtimestamp(q["at"], NY)
            if self.delayed and market_open(at):
                at -= dt.timedelta(minutes=15)
            md = self.market_day()
            if md and q["day"] < md:
                # No trade recorded since an earlier session: that day's move is not today's.
                return {"last": q["last"], "prevClose": q["last"], "asOf": f'{q["day"]} 16:00 ET', "stale": q["day"]}
            closed = q["day"] < at.date().isoformat() or at.time() >= dt.time(16, 0)
            stamp = f'{q["day"]} 16:00 ET' if closed else f'{q["day"]} {at:%H:%M} ET'
            return {"last": q["last"], "prevClose": q["prevClose"], "asOf": stamp}
        if len(rows) >= 2:
            return {"last": rows[-1][4], "prevClose": rows[-2][4], "asOf": f"{rows[-1][0]} 16:00 ET"}
        return None

    def _live(self, sym: str) -> dict | None:
        q = self.store.get(f"quote:{sym}")
        if not q or ((md := self.market_day()) and q["day"] < md):
            return None
        return {"last": q["last"], "prevClose": q["prevClose"], "day": q["day"],
                "o": q.get("o"), "h": q.get("h"), "l": q.get("l"), "at": int(q["at"] * 1000)}

    def state(self, can_write: bool) -> dict:
        lots = self.store.list_lots()
        held = sorted({l["ticker"] for l in lots})
        quotes, live, news = {}, {}, []
        for s in held:
            view = self._quote_view(s)
            if not view:
                continue
            ov = self.store.get(f"ov:{s}") or {}
            closes = [r[4] for r in (self.store.get(f"hist:{s}") or {}).get("rows", [])]
            quotes[s] = {**view, "ext": self._ext_view(s, view), "name": ov.get("name") or s, "target": ov.get("target"),
                         "beta5y": ov.get("beta5y"), **self.fundamentals(s),
                         "ma50": sma(closes, 50) or ov.get("ma50"),
                         "ma200": sma(closes, 200) or ov.get("ma200")}
            if (lv := self._live(s)):
                live[s] = lv
            news += [{k: n.get(k) for k in ("ticker", "title", "source", "url", "date", "ts", "sent", "label")}
                     for n in (self.store.get(f"news:{s}") or {}).get("items", [])]
        idx, tape = {}, []
        for code, (name, etf) in INDEX_ETFS.items():
            view = self._quote_view(etf)
            if not view:
                continue
            if (lv := self._live(etf)):
                live[etf] = lv
            lv_idx = self.index_levels(code) if code in fred.SERIES else None
            if code in CHART_INDEXES:
                idx[code] = {**view, "name": name, "etf": etf, "index": lv_idx}
            # The tape shows the index at its own level when FRED closes are loaded: the last
            # index close scaled by the ETF's move since that close.
            level = round(lv_idx["close"] * view["last"] / lv_idx["etfClose"], 2) if lv_idx else view["last"]
            ah = self.store.get(f"ah:{code}") or {}
            ext = ({"level": ah.get("level"), "chgPct": ah["chgPct"], "asOf": ah["asOf"], "day": ah["closeDay"]}
                   if self.indexes and ah.get("ready") and ah.get("asOf") and ah["closeDay"] >= view["asOf"][:10] else None)
            tape.append({"sym": code, "name": name if lv_idx else f"{name} ({etf})", "last": level,
                         "chgPct": round((view["last"] / view["prevClose"] - 1) * 100, 2),
                         "asOf": view["asOf"][5:], "scaled": bool(lv_idx), "ext": ext})
        watch, watchlist = {}, self.watchlist()
        for s in watchlist:
            ov, view = self.store.get(f"ov:{s}") or {}, self._quote_view(s)
            if not view:
                continue
            closes = [r[4] for r in (self.store.get(f"hist:{s}") or {}).get("rows", [])]
            watch[s] = {**view, "ext": self._ext_view(s, view), "name": ov.get("name") or s, "target": ov.get("target"),
                        "beta5y": ov.get("beta5y"), "ma200": sma(closes, 200) or ov.get("ma200"),
                        **self.fundamentals(s)}
            if s not in live and (lv := self._live(s)):
                live[s] = lv
        rates = self.store.get("rates") or {}
        stamps = [v["at"] for v in live.values()]
        version = hashlib.sha1("|".join(
            f'{s}:{len(r)}:{r[-1][0] if r else ""}' for s in dict.fromkeys(held + self.etfs() + watchlist)
            for r in [(self.store.get(f"hist:{s}") or {}).get("rows", [])]).encode()).hexdigest()[:12]
        return {
            "lots": lots, "quotes": quotes, "live": live, "idx": idx, "watch": watch,
            "watchlist": watchlist, "news": news,
            "market": {"indexes": {"list": tape},
                       "rates": {"tbill3m": rates.get("tbill3m"), "asOf": rates.get("asOf")},
                       "meta": {"updated": max(stamps) if stamps else None}},
            "alerts": self.alerts(),
            "econ": {"events": econ.upcoming(now_ny().date()), "through": econ.coverage()},
            "alertEvents": [e for e in (self.store.get("alert_events") or {}).get("items", [])
                            if e["ticker"] in held or e["ticker"] in watchlist][-30:],
            "canWrite": can_write, "delayed": self.delayed, "histVersion": version,
            "configured": self.av is not None, "error": self.last_error, "indexesPage": self.indexes,
            "feeds": self.feed_status(detail=True), "dataVersion": self.data_version(lots, version),
            "build": build.info(),
        }

    def history(self) -> dict:
        out = {}
        for code in fred.SERIES:
            closes = (self.store.get(f"idx:{code}") or {}).get("c")
            if closes:
                days = sorted(closes)[-HIST_ROWS:]
                out["^" + code] = {"d": days, "c": [closes[d] for d in days]}
        for s in dict.fromkeys(self.held() + self.etfs() + self.watchlist()):
            rows = (self.store.get(f"hist:{s}") or {}).get("rows") or []
            if rows:
                out[s] = {"d": [r[0] for r in rows], "o": [r[1] for r in rows], "h": [r[2] for r in rows],
                          "l": [r[3] for r in rows], "c": [r[4] for r in rows]}
        return out

    # ---- analytics and ideas -------------------------------------------------
    def data_version(self, lots: list[dict], hist_version: str) -> str:
        """Changes when positions, price history or sector data change, so the
        page knows when to ask for analytics again."""
        text = hist_version + "|" + "|".join(f'{l["ticker"]}:{l["qty"]}:{l["cost"]}:{l["date"]}' for l in lots)
        text += "|" + ",".join(str((self.store.get(f"ov:{s}") or {}).get("sector")) for s in sorted({l["ticker"] for l in lots}))
        return hashlib.sha1(text.encode()).hexdigest()[:12]

    def analytics(self) -> dict:
        lots = self.store.list_lots()
        held = sorted({l["ticker"] for l in lots})
        hist = {s: (self.store.get(f"hist:{s}") or {}).get("rows") or [] for s in held}
        spy = (self.store.get("hist:SPY") or {}).get("rows") or []
        key = self.data_version(lots, f'{len(spy)}:{spy[-1][0] if spy else ""}:' +
                                ",".join(f'{s}{len(r)}{r[-1][0] if r else ""}' for s, r in hist.items()))
        if self._cache.get("analytics", (None,))[0] != key:
            ovs = {s: self.store.get(f"ov:{s}") or {} for s in held}
            self._cache["analytics"] = (key, analytics.compute(
                lots, hist, spy, {s: o.get("sector") for s, o in ovs.items()},
                {s: o.get("name") for s, o in ovs.items()}))
        return self._cache["analytics"][1]

    def ideas(self) -> dict:
        """The ranked screen, recomputed at most once a minute."""
        held, watch = set(self.held()), set(self.watchlist())
        uni = self.universe()
        ovs = {s: o for s in uni if (o := self.store.get(f"ov:{s}")) and o.get("v") == OV_VERSION}
        ests = {s: e for s in uni if (e := self.store.get(f"est:{s}"))}
        mark = (held, watch, len(uni), len(ovs), len(ests))
        cached = self._cache.get("ideas")
        if cached and time.time() - cached[0] < 60 and cached[1] == mark:
            return cached[2]
        out = ideas.rank(uni, ovs, ests, held, watch)
        for row in out["picks"] + out["held"]:
            row["earn"] = self.next_earnings(row["t"])
        stamps = [o["at"] for o in ovs.values()]
        out.update(loaded=len(ovs), updated=max(stamps) if stamps else None,
                   oldest=min(stamps) if stamps else None,
                   feeds={k: self.feed_status()[k] for k in ("etf", "ov", "est")})
        self._cache["ideas"] = (time.time(), mark, out)
        return out
