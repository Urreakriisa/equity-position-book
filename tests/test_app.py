import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from app import analytics, ideas
from app.av import (AVError, parse_calendar, parse_intraday, parse_daily, parse_earnings, parse_estimates, parse_etf,
                    parse_news, parse_overview, parse_quote, rating_label)
from app.main import create_app
from app.store import Store
from tests.fake_av import FakeAV


def test_parse_quote_delayed_wrapper():
    data = {"Global Quote - DATA DELAYED BY 15 MINUTES": {
        "01. symbol": "NVDA", "02. open": "237.6500", "03. high": "239.0800", "04. low": "236.3800",
        "05. price": "237.0650", "07. latest trading day": "2026-10-07", "08. previous close": "239.2400"}}
    q = parse_quote(data, "NVDA")
    assert q == {"last": 237.065, "prevClose": 239.24, "day": "2026-10-07", "o": 237.65, "h": 239.08, "l": 236.38}
    with pytest.raises(AVError):
        parse_quote(data, "AMZN")
    with pytest.raises(AVError):
        parse_quote({"Global Quote": {}}, "NVDA")


def test_parse_daily_adjusts_for_splits_only():
    row = lambda o, c, split="1.0": {"1. open": str(o), "2. high": str(max(o, c)), "3. low": str(min(o, c)),
                                     "4. close": str(c), "7. dividend amount": "0.5", "8. split coefficient": split}
    data = {"Meta Data": {}, "Time Series (Daily)": {
        "2026-01-02": row(100, 102), "2026-01-05": row(102, 104), "2026-01-06": row(52, 53, "2.0"), "2026-01-07": row(53, 54)}}
    rows = parse_daily(data)
    assert [r[0] for r in rows] == ["2026-01-02", "2026-01-05", "2026-01-06", "2026-01-07"]
    assert rows[0][1:] == [50, 51, 50, 51] and rows[1][4] == 52      # halved before the split
    assert rows[2][4] == 53 and rows[3][4] == 54                      # untouched from the split on


def test_ratings_and_overview():
    assert rating_label(10, 48, 2, 1, 0) == "Strong Buy"
    assert rating_label(2, 10, 8, 0, 0) == "Buy"
    assert rating_label(0, 3, 9, 1, 0) == "Hold"
    assert rating_label(0, 1, 3, 4, 2) == "Sell"
    assert rating_label(0, 0, 0, 0, 0) is None
    ov = parse_overview({"Symbol": "NVDA", "Name": "NVIDIA Corporation", "AnalystTargetPrice": "328.72",
                         "AnalystRatingStrongBuy": "10", "AnalystRatingBuy": "48", "AnalystRatingHold": "2",
                         "AnalystRatingSell": "1", "AnalystRatingStrongSell": "0", "Beta": "2.216", "PERatio": "None"})
    assert ov["target"] == {"avg": 328.72, "analysts": 61, "rating": "Strong Buy", "split": [10, 48, 2, 1, 0]}
    assert ov["beta5y"] == 2.216 and ov["pe"] is None
    assert parse_overview({}) == {}


def test_parse_news_filters_by_relevance():
    feed = {"feed": [
        {"title": "About LLY", "url": "https://x.test/a", "time_published": "20261007T211957", "source": "S",
         "ticker_sentiment": [{"ticker": "LLY", "relevance_score": "0.9"}]},
        {"title": "Barely LLY", "url": "https://x.test/b", "time_published": "20261007T100000", "source": "S",
         "ticker_sentiment": [{"ticker": "LLY", "relevance_score": "0.05"}, {"ticker": "PFE", "relevance_score": "1.0"}]},
        {"title": "Bad link", "url": "javascript:alert(1)", "time_published": "20261007T100000",
         "ticker_sentiment": [{"ticker": "LLY", "relevance_score": "0.9"}]}]}
    items = parse_news(feed, "LLY")
    assert [i["title"] for i in items] == ["About LLY"] and items[0]["date"] == "2026-10-07"


@pytest.fixture
def client(tmp_path, monkeypatch, request):
    import app.engine as engine_mod
    monkeypatch.setattr(engine_mod.Engine, "index_source", lambda self, code: _fake_index(self, code))
    monkeypatch.setattr(engine_mod.Engine, "market_source", lambda self, code: _fake_market(self, code))
    monkeypatch.setenv("INDEXES_PAGE", "on" if getattr(request, "param", None) == "indexes" else "off")
    monkeypatch.setenv("APP_PASSWORD", "edit-pass")
    monkeypatch.setenv("VIEW_PASSWORD", "view-pass")
    monkeypatch.setenv("SECRET_KEY", "test-secret")
    monkeypatch.delenv("ALLOW_NO_AUTH", raising=False)
    monkeypatch.setenv("SEED_LOTS", json.dumps([{"ticker": t, "qty": 10 + i, "cost": 100.0 + i, "date": "2026-10-06"}
                                                for i, t in enumerate(["GOOG", "GOOG", "CEG", "AMZN", "BAC", "AVGO", "CRDO", "LLY", "MSFT", "NVDA"])]))
    store = Store(f"sqlite:///{tmp_path}/t.db")
    av = FakeAV()
    app = create_app(store, av=None)                 # no background loops in tests
    app.state.engine.av = av
    c = TestClient(app, follow_redirects=False)
    c.fake, c.engine = av, app.state.engine
    return c


async def _fake_index(engine, code):
    engine.av.calls.append(("idx", code))
    return engine.av.index_closes(code)


async def _fake_market(engine, code):
    engine.av.calls.append(("fs", code))
    return dict(engine.market[code])


def load(engine, symbols):
    async def run():
        for s in symbols:
            await engine._fresh("quote", s, 0, engine._load_quote)
            await engine._fresh("ov", s, 0, engine._load_overview)
            await engine._ensure_history(s)
            await engine._fresh("news", s, 0, engine._load_news)
        await engine._fresh("rates", "", 0, engine._load_rates)
    asyncio.run(run())


def test_everything_needs_a_sign_in(client):
    assert client.get("/").status_code == 303
    assert client.get("/api/state").status_code == 401
    assert client.get("/api/history").status_code == 401
    assert client.put("/api/lots", json={"lots": []}).status_code == 401
    hz = client.get("/healthz").json()
    assert hz["ok"] is True and isinstance(hz["build"], int) and hz["build"] >= 3
    assert client.post("/login", data={"password": "nope"}).status_code == 401
    assert client.get("/api/state").status_code == 401


def test_seed_edit_and_state(client):
    assert client.post("/login", data={"password": "edit-pass"}).status_code == 303
    st = client.get("/api/state").json()
    assert len(st["lots"]) == 10 and st["canWrite"] is True and st["quotes"] == {}
    assert st["build"]["number"] >= 3 and st["build"]["started"] > 0
    held = sorted({l["ticker"] for l in st["lots"]})
    load(client.engine, held + client.engine.etfs())
    st = client.get("/api/state").json()
    assert sorted(st["quotes"]) == held and set(st["idx"]) == {"SPX", "DJI", "IXIC"}
    q = st["quotes"]["NVDA"]
    assert q["last"] > 0 and q["prevClose"] > 0 and q["target"]["avg"] > 0 and q["ma200"] > 0
    assert st["live"]["NVDA"]["day"] == "2026-10-07" and st["market"]["rates"]["tbill3m"] == 4.21
    assert len(st["market"]["indexes"]["list"]) == 5 and len(st["news"]) == 3 * len(held)
    hist = client.get("/api/history").json()
    assert set(hist) == set(held) | {"SPY", "DIA", "ONEQ", "QQQ", "IWM"} and len(hist["NVDA"]["c"]) == 320
    assert hist["NVDA"]["d"][-1] == "2026-10-06"

    # edit: change one lot, drop one, add one
    lots = st["lots"]
    lots[0]["qty"] = 1
    new = lots[:-1] + [{"ticker": "tsm", "qty": 5, "cost": 470.5, "date": "2026-10-07"}]
    r = client.put("/api/lots", json={"lots": new})
    assert r.status_code == 200
    after = r.json()["lots"]
    assert len(after) == 10 and any(l["ticker"] == "TSM" for l in after)
    assert next(l for l in after if l["id"] == lots[0]["id"])["qty"] == 1
    assert lots[-1]["id"] not in {l["id"] for l in after}

    for bad in ([{"ticker": "NVDA", "qty": -1, "cost": 1, "date": "2026-10-07"}],
                [{"ticker": "<script>", "qty": 1, "cost": 1, "date": "2026-10-07"}],
                [{"ticker": "NVDA", "qty": 1, "cost": 1, "date": "tomorrow"}], "x"):
        assert client.put("/api/lots", json={"lots": bad}).status_code == 400
    assert client.put("/api/lots", content="lots=1", headers={"content-type": "text/plain"}).status_code == 415
    assert client.put("/api/watchlist", json={"tickers": ["mu", "STX"]}).json()["watchlist"] == ["MU", "STX"]


def test_view_password_cannot_edit(client):
    client.post("/login", data={"password": "view-pass"})
    assert client.get("/api/state").json()["canWrite"] is False
    assert client.put("/api/lots", json={"lots": []}).status_code == 403
    assert client.put("/api/watchlist", json={"tickers": []}).status_code == 403
    assert client.post("/logout").status_code == 303
    assert client.get("/api/state").status_code == 401


def test_failed_symbol_does_not_break_state(client):
    client.post("/login", data={"password": "edit-pass"})
    client.put("/api/lots", json={"lots": [{"ticker": "BADTICKER", "qty": 1, "cost": 1, "date": "2026-10-07"}]})
    load(client.engine, ["BADTICKER"])
    st = client.get("/api/state").json()
    assert st["quotes"] == {} and "BADTICKER" in st["error"]


def test_login_lockout(client):
    for _ in range(8):
        assert client.post("/login", data={"password": "x"}).status_code == 401
    assert client.post("/login", data={"password": "edit-pass"}).status_code == 429


def test_price_alerts(client):
    client.post("/login", data={"password": "edit-pass"})
    held = sorted({l["ticker"] for l in client.get("/api/state").json()["lots"]})
    load(client.engine, held)
    st = client.get("/api/state").json()
    moves = {t: (st["live"][t]["last"] / st["live"][t]["prevClose"] - 1) * 100 for t in held}
    big = max(held, key=lambda t: abs(moves[t]))
    small = min(held, key=lambda t: abs(moves[t]))
    assert st["alerts"] == {"default": None, "watchDefault": None, "by": {}, "earnDays": 3, "price": {}} and st["alertEvents"] == []

    # a general level just under the biggest move: only holdings past it fire
    level = round(abs(moves[big]) - 0.01, 2)
    st = client.put("/api/alerts", json={"default": level, "by": {small: 99}}).json()
    fired = {e["ticker"]: e for e in st["alertEvents"]}
    assert big in fired and small not in fired
    assert all(abs(moves[t]) >= level for t in fired)
    assert fired[big]["threshold"] == level and abs(fired[big]["pct"] - moves[big]) < 0.01

    # the same crossing is not recorded twice on the next price refresh
    load(client.engine, held)
    again = client.get("/api/state").json()["alertEvents"]
    assert len(again) == len(st["alertEvents"])

    # a per-holding level overrides the general one
    st = client.put("/api/alerts", json={"default": None, "by": {small: 0.0001}}).json()
    assert st["alerts"] == {"default": None, "watchDefault": None, "by": {small: 0.0001}, "earnDays": 3, "price": {}}
    assert small in {e["ticker"] for e in st["alertEvents"]}

    for bad in ({"default": -1}, {"default": "abc"}, {"default": 150}, {"by": {"<x>": 2}}, {"by": [1]}):
        assert client.put("/api/alerts", json=bad).status_code == 400
    client.post("/logout")
    client.post("/login", data={"password": "view-pass"})
    assert client.put("/api/alerts", json={"default": 2}).status_code == 403


def test_watchlist_prices_and_alerts(client):
    client.post("/login", data={"password": "edit-pass"})
    st = client.put("/api/watchlist", json={"tickers": ["MU", "STX", "NVDA"]}).json()
    assert st["watchlist"] == ["MU", "NVDA", "STX"]   # prices for new names load in the background
    load(client.engine, ["MU", "STX"])
    st = client.get("/api/state").json()
    assert set(st["watch"]) >= {"MU", "STX"} and st["watch"]["MU"]["prevClose"] > 0 and "MU" in st["live"]
    assert {"MU", "STX"} <= set(client.get("/api/history").json())
    move = lambda t: abs(st["live"][t]["last"] / st["live"][t]["prevClose"] - 1) * 100

    # the holdings level does not apply to the watchlist; the watchlist level does
    st2 = client.put("/api/alerts", json={"default": 0.0001}).json()
    assert not {"MU", "STX"} & {e["ticker"] for e in st2["alertEvents"]}
    st3 = client.put("/api/alerts", json={"watchDefault": round(min(move("MU"), move("STX")) - 0.001, 3)}).json()
    assert {"MU", "STX"} <= {e["ticker"] for e in st3["alertEvents"]}
    assert st3["alerts"]["watchDefault"] > 0 and st3["alerts"]["default"] is None
    assert client.put("/api/alerts", json={"watchDefault": 500}).status_code == 400


def test_watchlist_starts_empty_and_preset_is_cleared_once(tmp_path, monkeypatch):
    from app.engine import PRESET_WATCH
    monkeypatch.setenv("APP_PASSWORD", "edit-pass")
    url = f"sqlite:///{tmp_path}/w.db"
    assert create_app(Store(url), av=None).state.store.list_watch() == []

    # an untouched preset list from an earlier build is removed
    old = Store(f"sqlite:///{tmp_path}/old.db")
    old.put("seeded", {"at": 1})
    old.replace_watch(PRESET_WATCH)
    assert create_app(old, av=None).state.store.list_watch() == []
    # but a list the user has edited is left alone, now and on later starts
    mine = Store(f"sqlite:///{tmp_path}/mine.db")
    mine.put("seeded", {"at": 1})
    mine.replace_watch(PRESET_WATCH + ["PLTR"])
    assert "PLTR" in create_app(mine, av=None).state.store.list_watch()
    old.replace_watch(PRESET_WATCH)
    assert len(create_app(old, av=None).state.store.list_watch()) == len(PRESET_WATCH)


def test_chart_any_ticker(client):
    assert client.get("/api/lookup?symbol=TSM").status_code == 401
    client.post("/login", data={"password": "view-pass"})          # viewers may look tickers up
    r = client.get("/api/lookup?symbol=tsm")
    assert r.status_code == 200
    body = r.json()
    assert body["symbol"] == "TSM" and len(body["hist"]["c"]) == 320 and len(body["hist"]["o"]) == 320
    assert body["quote"]["last"] > 0 and body["quote"]["name"] and body["live"]["day"] == "2026-10-07"
    st = client.get("/api/state").json()
    assert "TSM" not in st["quotes"] and "TSM" not in st["watchlist"] and "TSM" not in st["watch"]
    assert client.get("/api/lookup?symbol=BADTICKER").status_code == 404
    assert client.get("/api/lookup?symbol=a%20b").status_code == 400
    assert client.get("/api/lookup").status_code == 400


SUB = {"endpoint": "https://fcm.googleapis.com/fcm/send/abc123", "keys": {"p256dh": "BPubKey", "auth": "authsecret"}}


def test_push_subscribe_alert_and_prune(client, monkeypatch):
    import app.push as push_mod
    push = client.app.state.push
    sent = []

    class Gone(Exception):
        response = type("R", (), {"status_code": 410})()

    def fake_webpush(**kw):
        if "dead" in kw["subscription_info"]["endpoint"]:
            raise Gone()
        sent.append(kw)

    monkeypatch.setattr(push_mod, "_webpush", fake_webpush)
    monkeypatch.setattr(push, "send", lambda *a: push.deliver(*a))       # deliver inline, no thread

    assert client.get("/api/push/pubkey").status_code == 401
    assert client.post("/api/push/subscribe", json=SUB).status_code == 401
    assert client.get("/sw.js").status_code == 200 and "showNotification" in client.get("/sw.js").text
    client.post("/login", data={"password": "view-pass"})                 # any signed-in device may opt in
    key = client.get("/api/push/pubkey").json()["key"]
    assert len(key) == 87 and client.get("/api/push/pubkey").json()["key"] == key    # 65-byte point, stable
    assert "private" not in client.get("/api/push/pubkey").text

    for bad in ({"endpoint": "https://evil.example.com/x", "keys": SUB["keys"]},
                {"endpoint": "http://fcm.googleapis.com/x", "keys": SUB["keys"]},
                {"endpoint": SUB["endpoint"]}, {"endpoint": SUB["endpoint"], "keys": {"p256dh": "", "auth": "a"}}, {}):
        assert client.post("/api/push/subscribe", json=bad).status_code == 400
    assert client.post("/api/push/subscribe", json=SUB).json() == {"devices": 1}
    assert client.post("/api/push/subscribe", json=SUB).json() == {"devices": 1}      # same device twice = once
    dead = {"endpoint": "https://web.push.apple.com/dead", "keys": SUB["keys"]}
    assert client.post("/api/push/subscribe", json=dead).json() == {"devices": 2}

    assert client.post("/api/push/test", json={"endpoint": SUB["endpoint"]}).json() == {"ok": True}
    assert json.loads(sent[-1]["data"])["title"] == "Test alert" and sent[-1]["vapid_claims"]["sub"].startswith("https://")
    assert client.post("/api/push/test", json={"endpoint": "https://fcm.googleapis.com/other"}).status_code == 404

    # a price alert reaches the live device, and the dead one is dropped
    client.post("/logout")
    client.post("/login", data={"password": "edit-pass"})
    held = sorted({l["ticker"] for l in client.get("/api/state").json()["lots"]})
    load(client.engine, held)
    sent.clear()
    st = client.put("/api/alerts", json={"default": 0.0001}).json()
    assert len(st["alertEvents"]) == len(held) == len(sent)
    note = json.loads(sent[0]["data"])
    assert "% today" in note["title"] and note["body"].startswith("Past your 0.0001% alert. Price ")
    assert [s["endpoint"] for s in push.subscriptions()] == [SUB["endpoint"]]
    # the same crossings do not notify again
    sent.clear()
    load(client.engine, held)
    assert sent == []
    assert client.post("/api/push/unsubscribe", json={"endpoint": SUB["endpoint"]}).json() == {"devices": 0}


def test_push_real_encryption_and_vapid_signing(tmp_path, monkeypatch):
    """Run the real library (without sending) to prove the stored key signs."""
    monkeypatch.chdir(tmp_path)          # the library writes its payload file to the working directory
    pytest.importorskip("pywebpush")
    import base64
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from pywebpush import webpush
    from app.push import Push
    b64 = lambda raw: base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    device = ec.generate_private_key(ec.SECP256R1())
    sub = {"endpoint": "https://fcm.googleapis.com/fcm/send/abc",
           "keys": {"p256dh": b64(device.public_key().public_bytes(serialization.Encoding.X962,
                                                                   serialization.PublicFormat.UncompressedPoint)),
                    "auth": b64(b"0123456789abcdef")}}
    push = Push(Store(f"sqlite:///{tmp_path}/p.db"), "https://example.test")
    key = push._vapid()
    curl = webpush(subscription_info=sub, data='{"title":"t"}', vapid_private_key=key["private"],
                   vapid_claims={"sub": push.subject}, ttl=60, curl=True)
    assert "fcm.googleapis.com" in curl and "vapid" in curl.lower() and key["public"] in curl
    # a second app instance on the same database reuses the same key pair
    assert Push(push.store, "x")._vapid()["public"] == key["public"]


# ---- build 10: earnings, valuation, analytics, ideas ---------------------------
def test_parse_fundamentals():
    ov = parse_overview({"Symbol": "NVDA", "Name": "NVIDIA Corporation", "Sector": "TECHNOLOGY", "Industry": "SEMICONDUCTORS",
                         "MarketCapitalization": "5734188188000", "SharesOutstanding": "24147000000", "PEGRatio": "0.479",
                         "ForwardPE": "24.88", "EVToEBITDA": "23.18", "ProfitMargin": "0.637", "ReturnOnEquityTTM": "1.172",
                         "QuarterlyRevenueGrowthYOY": "1.059", "52WeekHigh": "243.37", "52WeekLow": "163.9",
                         "ExDividendDate": "None", "DividendYield": "None"})
    assert ov["px"] == 237.47 and ov["industry"] == "SEMICONDUCTORS"
    v = ov["val"]
    assert (v["peg"], v["evEbitda"], v["margin"], v["roe"], v["hi52"], v["lo52"]) == (0.479, 23.18, 0.637, 1.172, 243.37, 163.9)
    assert v["exDiv"] is None and v["divYield"] is None

    q = parse_earnings({"quarterlyEarnings": [
        {"fiscalDateEnding": "2026-07-31", "reportedDate": "2026-08-26", "reportedEPS": "2.22", "estimatedEPS": "2.09",
         "surprisePercentage": "6.2201", "reportTime": "post-market"},
        {"fiscalDateEnding": "2006-07-31", "reportedDate": "2006-08-10", "reportedEPS": "0.0038", "estimatedEPS": "None",
         "surprisePercentage": "None", "reportTime": "pre-market"},
        {"fiscalDateEnding": "x", "reportedDate": "2000-01-01", "reportedEPS": "None"}]})
    assert q[0] == {"fiscal": "2026-07-31", "date": "2026-08-26", "eps": 2.22, "est": 2.09, "surp": 6.2201, "time": "post-market"}
    assert len(q) == 2 and q[1]["est"] is None and q[1]["surp"] is None

    cal = parse_calendar("symbol,name,reportDate,fiscalDateEnding,estimate,currency,timeOfTheDay\r\n"
                         "NVDA,NVIDIA CORP,2026-11-18,2026-10-31,2.47,USD,\r\n"
                         "NVDA,NVIDIA CORP,2027-02-24,2027-01-31,,USD,post-market\r\n"
                         "MSFT,MICROSOFT,2026-10-27,2026-09-30,,USD,post-market\r\n")
    assert cal["NVDA"] == {"date": "2026-11-18", "fiscal": "2026-10-31", "est": 2.47, "time": None}
    assert cal["MSFT"]["est"] is None and cal["MSFT"]["time"] == "post-market"
    with pytest.raises(AVError):
        parse_calendar("")

    e = lambda date, horizon, eps, d30, d90: {
        "date": date, "horizon": horizon, "eps_estimate_average": eps, "eps_estimate_analyst_count": "50.0",
        "eps_estimate_average_30_days_ago": d30, "eps_estimate_average_90_days_ago": d90,
        "eps_estimate_revision_up_trailing_30_days": "39.0", "eps_estimate_revision_down_trailing_30_days": None,
        "revenue_estimate_average": "411556323240.00"}
    est = parse_estimates({"estimates": [
        e("2028-01-31", "fiscal year", "15.6951", "15.4043", "12.7102"), e("2027-01-31", "fiscal year", "9.3073", "9.2944", "8.9374"),
        e("2026-10-31", "fiscal quarter", "2.4733", "2.4698", "0.2"), e("2026-07-31", "fiscal quarter", "2.09", "2.08", "2.07")]},
        "2026-10-08")
    assert est["fy1"]["date"] == "2027-01-31" and est["fy2"]["date"] == "2028-01-31" and est["q1"]["date"] == "2026-10-31"
    assert est["fy1"]["chg30"] == round(9.3073 / 9.2944 - 1, 4) and est["fy1"]["up30"] == 39 and est["fy1"]["down30"] == 0
    assert est["q1"]["chg90"] is None                      # a 12x jump is a data glitch, not a revision
    assert parse_estimates({"estimates": []}, "2026-10-08") == {}

    assert parse_etf({"holdings": [{"symbol": "NVDA"}, {"symbol": "n/a", "description": "CASH"}, {"symbol": "BRK.B"},
                                   {"symbol": "NVDA"}]}) == ["NVDA", "BRK-B"]
    with pytest.raises(AVError):
        parse_etf({"holdings": []})
    n = parse_news({"feed": [{"title": "T", "url": "https://x.test/a", "time_published": "20261007T211957",
                              "ticker_sentiment": [{"ticker": "LLY", "relevance_score": "0.9", "ticker_sentiment_score": "0.31",
                                                    "ticker_sentiment_label": "Bullish"}]}]}, "LLY")
    assert n[0]["sent"] == 0.31 and n[0]["label"] == "Bullish"


def load_fundamentals(engine, symbols):
    async def run():
        for s in symbols:
            await engine._fresh("earn", s, 0, engine._load_earnings)
            await engine._fresh("est", s, 0, engine._load_estimates)
        await engine._fresh("ecal", "", 0, engine._load_calendar)
    asyncio.run(run())


def test_earnings_valuation_and_earnings_alerts(client, monkeypatch):
    push = client.app.state.push
    sent = []
    monkeypatch.setattr(push, "send", lambda *a: sent.append(a))
    client.post("/login", data={"password": "edit-pass"})
    held = sorted({l["ticker"] for l in client.get("/api/state").json()["lots"]})
    load(client.engine, held)
    load_fundamentals(client.engine, held)
    st = client.get("/api/state").json()
    q = st["quotes"]["NVDA"]
    assert q["sector"] in ("Technology", "Healthcare", "Financial Services", "Utilities") and q["val"]["peg"] > 0
    assert q["val"]["hi52"] > q["val"]["lo52"] and q["fpe"] > 0 and q["mktcap"] > 0
    assert len(q["earn"]["hist"]) == 4 and q["earn"]["hist"][0]["eps"] == 1.0
    assert q["earn"]["next"]["days"] >= 0 and q["earn"]["next"]["date"] and q["est"]["fy1"]["eps"] == 8.0
    assert st["news"][0]["label"] and st["feeds"]["earn"]["state"] == "ok" and st["dataVersion"]
    assert st["news"][0]["ts"].startswith("2026100") and "T" in st["news"][0]["ts"]   # the page sorts "All" news by this

    # holdings that report within the alert window get one alert each, with a push
    days = {t: st["quotes"][t]["earn"]["next"]["days"] for t in held}
    assert st["alertEvents"] == []                           # nothing checked yet
    client.engine.check_earnings()
    due = {t for t in held if days[t] <= 3}
    events = client.get("/api/state").json()["alertEvents"]
    assert {e["ticker"] for e in events} == due and all(e["kind"] == "earnings" for e in events)
    assert len(sent) == len(due)
    if sent:
        assert "reports earnings" in sent[0][0] and "after the close" in sent[0][1] and "EPS estimate" in sent[0][1]
    # widening the window adds the rest of that window once; saving again adds nothing
    wide = max(days.values())
    st = client.put("/api/alerts", json={"earnDays": wide}).json()
    assert st["alerts"]["earnDays"] == wide and {e["ticker"] for e in st["alertEvents"]} == set(held)
    assert len(sent) == len(held)
    assert len(client.put("/api/alerts", json={}).json()["alertEvents"]) == len(held)
    assert client.get("/api/state").json()["alerts"]["earnDays"] == wide      # kept when not sent
    assert client.put("/api/alerts", json={"earnDays": 0}).json()["alerts"]["earnDays"] == 0
    for bad in (-1, 31, "soon"):
        assert client.put("/api/alerts", json={"earnDays": bad}).status_code == 400

    # the lookup carries the same fundamentals, and fetches a date for a stock nobody follows
    body = client.get("/api/lookup?symbol=TSM").json()
    assert body["quote"]["val"]["peg"] > 0 and body["quote"]["earn"]["next"]["date"] and len(body["quote"]["earn"]["hist"]) == 4


def rows(start, moves, first="2026-01-05"):
    import datetime as dt
    day, out, px = dt.date.fromisoformat(first), [], start
    for m in moves:
        while day.weekday() >= 5:
            day += dt.timedelta(days=1)
        px = round(px * (1 + m), 6)
        out.append([day.isoformat(), px, px, px, px])
        day += dt.timedelta(days=1)
    return out


def test_analytics_returns_sectors_and_correlation():
    n = 60
    up, flat = rows(100, [0.0] + [0.01] * (n - 1)), rows(50, [0.0] * n)
    wave = rows(20, [0.0] + [0.02 if i % 2 else -0.02 for i in range(n - 1)])
    spy = rows(400, [0.0] + [0.005] * (n - 1))
    d = [r[0] for r in spy]
    # 10 shares of UP bought at the close of day 10 (so no gain that day), then FLAT added on day 30 at a 10% discount
    lots = [{"ticker": "UP", "qty": 10, "cost": up[10][4], "date": d[10]},
            {"ticker": "FLAT", "qty": 40, "cost": 45.0, "date": d[30]}]
    a = analytics.compute(lots, {"UP": up, "FLAT": flat, "WAVE": wave}, spy,
                          {"UP": "TECHNOLOGY", "FLAT": None}, {"UP": "Up Inc"})
    assert a["ready"] and a["asOf"] == d[-1]
    w_up = 10 * up[-1][4] / (10 * up[-1][4] + 40 * 50)
    assert a["sectors"][0]["name"] in ("Technology", "Unclassified") and {s["name"] for s in a["sectors"]} == {"Technology", "Unclassified"}
    assert abs(sum(s["weight"] for s in a["sectors"]) - 1) < 1e-3
    assert a["concentration"]["count"] == 2 and abs(a["concentration"]["top1"] - max(w_up, 1 - w_up)) < 1e-3
    assert 1 < a["concentration"]["effective"] <= 2

    # time-weighted: UP alone compounds 1% a day for 19 sessions; on day 30 the book earns UP's 1% on its value
    # plus FLAT's (50-45)*40 gain over the money then at work; afterwards FLAT dilutes UP's 1%
    act = a["actual"]
    assert act["dates"][0] == d[9] and act["dates"][-1] == d[-1] and act["sessions"] == n - 10
    idx, value = 100.0, 10 * up[10][4]
    for i in range(11, n):
        if i == 30:
            pnl, base = 10 * (up[i][4] - up[i - 1][4]) + 40 * (50 - 45), value + 40 * 45
        else:
            pnl, base = 10 * (up[i][4] - up[i - 1][4]), value
        idx *= 1 + pnl / base
        value = 10 * up[i][4] + (40 * 50 if i >= 30 else 0)
    assert abs(act["port"][-1] - idx) < 0.02
    since = next(p for p in a["periods"] if p["key"] == "ALL")
    assert since["mode"] == "actual" and abs(since["port"] - (idx / 100 - 1)) < 1e-3
    assert abs(since["bench"] - (spy[-1][4] / spy[9][4] - 1)) < 1e-3
    # the 1-month window starts before FLAT was bought but after the first purchase: still the actual book
    m1 = next(p for p in a["periods"] if p["key"] == "1M")
    assert m1["mode"] == "actual" and m1["from"] == d[-22]
    assert act["drawdown"]["pct"] == 0 and a["backcast"]["drawdown"]["pct"] == 0     # nothing ever fell

    # a book bought on the last day has no month of its own: the month is a backcast at today's weights
    late = analytics.compute([{"ticker": "UP", "qty": 1, "cost": up[-1][4], "date": d[-1]},
                              {"ticker": "WAVE", "qty": 5, "cost": wave[-1][4], "date": d[-1]}],
                             {"UP": up, "WAVE": wave}, spy, {})
    m1 = next(p for p in late["periods"] if p["key"] == "1M")
    assert m1["mode"] == "backcast" and late["backcast"]["drawdown"]["pct"] < 0
    c = late["correlation"]
    assert c["tickers"] == sorted(["UP", "WAVE"], key=lambda s: -(up[-1][4] if s == "UP" else 5 * wave[-1][4]))
    assert c["matrix"][0][0] == 1.0 and c["matrix"][0][1] == c["matrix"][1][0] and c["sessions"] == n - 1
    att = {r["t"]: r for r in late["attribution"]}
    assert att["UP"]["pl"] == 0 and att["UP"]["ret1y"] > 0.7 and abs(att["UP"]["contrib1y"] - att["UP"]["weight"] * att["UP"]["ret1y"]) < 1e-3
    assert analytics.compute([], {}, spy, {}) == {"ready": False}

    # drawdown: 100 -> 120 -> 90 -> 130 is a 25% fall from the second point to the third
    assert analytics._drawdown([100, 120, 90, 130], ["a", "b", "c", "d"]) == {"pct": -0.25, "peak": "b", "trough": "c"}


def test_ideas_ranking():
    def ov(name, peg, fpe, roe, trend, off, cap=1e11):
        return {"name": name, "mktcap": cap, "px": 100.0, "fpe": fpe, "ma50": 100 * (1 + trend), "ma200": 100.0,
                "sector": "TECHNOLOGY", "target": {"avg": 120.0, "rating": "Buy"},
                "val": {"peg": peg, "roe": roe, "opMargin": roe / 2, "margin": roe / 3, "hi52": 100 / (1 + off)}}
    est = lambda chg: {"fy1": {"chg30": chg, "chg90": chg * 2, "up30": 5 if chg > 0 else 0, "down30": 0 if chg > 0 else 5, "n": 10}}
    uni = [f"S{i:02d}" for i in range(30)]
    # S00 is best on everything, S29 worst: cheaper, better returns, stronger trend, rising estimates
    ovs = {s: ov(s, 0.5 + i / 10, 10 + i, 0.6 - i / 60, 0.2 - i / 100, -i / 100) for i, s in enumerate(uni)}
    ests = {s: est(0.1 - i / 150) for i, s in enumerate(uni)}
    ovs["ETF"] = {}                                           # no fundamentals: left out
    ovs["GOOG"], ovs["GOOGL"] = ov("Alphabet C", 0.1, 5, 0.9, 0.5, 0.0), ov("Alphabet A", 0.1, 5, 0.9, 0.5, 0.0)
    ests["GOOG"] = ests["GOOGL"] = est(0.3)
    out = ideas.rank(uni + ["ETF", "GOOG", "GOOGL", "NODATA"], ovs, ests, held={"S00", "GOOG"}, watch={"S02"})
    picks = [r["t"] for r in out["picks"]]
    assert picks[:3] == ["S01", "S02", "S03"] and len(picks) == 20
    assert "S00" not in picks and "GOOG" not in picks and "GOOGL" not in picks      # held, and the other share class
    assert [r["t"] for r in out["held"]] == ["GOOG", "S00"] and out["held"][1]["rank"] == 3
    top = out["picks"][0]
    assert min(top["f"].values()) >= 80 and set(top["f"]) == {"rev", "val", "qual", "mom"}
    assert top["score"] > out["picks"][-1]["score"] and out["picks"][1]["watch"] is True and top["upside"] == 0.2
    assert out["universe"] == 34 and out["scored"] == 32 and out["revisions"] is True

    # with no estimates the screen still ranks, on three factors, and says so
    three = ideas.rank(uni, ovs, {}, set(), set())
    assert three["revisions"] is False and "rev" not in three["picks"][0]["f"] and three["picks"][0]["t"] == "S00"
    # a stock missing a required factor is not ranked
    ovs["S05"]["val"]["roe"] = ovs["S05"]["val"]["opMargin"] = ovs["S05"]["val"]["margin"] = None
    assert "S05" not in [r["t"] for r in ideas.rank(uni, ovs, ests, {"S05"}, set())["picks"]]
    assert ideas.rank(uni, ovs, ests, {"S05"}, set())["notRanked"] == ["S05"]
    assert ideas._percentiles({"a": 1, "b": 1, "c": 3}) == {"a": 25.0, "b": 25.0, "c": 100.0}


def test_screen_loads_members_and_survives_a_missing_feed(client):
    eng, fake = client.engine, client.fake
    eng.universe_pause = 0
    assert client.get("/api/ideas").status_code == 401 and client.get("/api/analytics").status_code == 401
    client.post("/login", data={"password": "view-pass"})
    empty = client.get("/api/ideas").json()
    assert empty["picks"] == [] and empty["universe"] == 0 and empty["feeds"]["etf"] == "pending"
    assert asyncio.run(eng.screen_pass()) == 0                 # no member list: nothing to do, no crash
    assert client.get("/healthz").json()["feeds"]["etf"] == "failed"

    fake.members = [f"U{i:02d}" for i in range(45)] + ["NVDA", "BADTICKER"]
    fake.no_estimates = set(fake.members)                      # the estimates feed is not on the plan
    eng._failed.clear()
    assert asyncio.run(eng.screen_pass()) == 47
    hz = client.get("/healthz").json()
    assert hz["screen"] == {"members": 47} and hz["feeds"]["etf"] == "ok" and hz["feeds"]["est"] == "failed"
    assert hz["feeds"]["ov"] == "partial" and "U00" not in json.dumps(hz)
    assert sum(1 for c in fake.calls if c[0] == "est") == 5    # stopped asking after five refusals
    out = client.get("/api/ideas").json()
    assert out["revisions"] is False and len(out["picks"]) == 20 and out["loaded"] == 46 and out["scored"] == 46
    assert "NVDA" not in [r["t"] for r in out["picks"]] and [r["t"] for r in out["held"]] == ["NVDA"]
    assert out["picks"][0]["score"] >= out["picks"][1]["score"] and out["picks"][0]["name"].endswith("Corporation")
    assert asyncio.run(eng.screen_pass()) == 0                 # all fresh for a week; failures back off

    # analytics over the seeded book
    held = sorted({l["ticker"] for l in client.get("/api/state").json()["lots"]})
    load(eng, held + ["SPY"])
    a = client.get("/api/analytics").json()
    assert a["ready"] and len(a["attribution"]) == len(held) and len(a["correlation"]["matrix"]) == len(held)
    assert {p["key"] for p in a["periods"]} >= {"1M", "YTD", "1Y"} and abs(sum(s["weight"] for s in a["sectors"]) - 1) < 1e-3
    assert a["backcast"]["drawdown"]["pct"] <= 0 and a["backcast"]["vol"] > 0


def test_economic_calendar(client):
    import datetime as dt
    from app import econ
    ev = econ.events()
    assert len({e["date"] + e["kind"] for e in ev}) == len(ev) and ev == sorted(ev, key=lambda e: e["date"])
    for e in ev:
        dt.date.fromisoformat(e["date"])                    # every date parses
        assert e["kind"] in econ.KINDS and e["title"] and e["detail"]
    fed = [e for e in ev if e["kind"] == "fomc"]
    assert len(fed) == 16 and fed[1]["date"] == "2026-03-18" and "projections" in fed[1]["detail"]
    assert next(e for e in ev if e["date"] == "2026-11-10" and e["kind"] == "cpi")["detail"] == "October 2026 data, 8:30 AM ET"
    sept = {(e["kind"], e["date"]) for e in econ.upcoming(dt.date(2026, 10, 13))}
    assert {("cpi", "2026-10-14"), ("ppi", "2026-10-15"), ("retail", "2026-10-15")} <= sept   # the September data
    assert max(e["days"] for e in econ.upcoming(dt.date(2026, 10, 13))) <= 14
    up = econ.upcoming(dt.date(2026, 10, 27), 7)
    assert [(e["date"], e["kind"], e["days"]) for e in up] == [("2026-10-28", "fomc", 1), ("2026-10-29", "gdp", 2), ("2026-10-29", "pce", 2)]
    assert econ.upcoming(dt.date(2030, 1, 1)) == []
    assert econ.coverage()["cpi"] == "2027-12-10"
    client.post("/login", data={"password": "view-pass"})
    st = client.get("/api/state").json()
    assert st["econ"]["through"]["fomc"] == "2027-12-08" and all(e["days"] >= 0 for e in st["econ"]["events"])


def test_hourly_bars_for_the_month_chart(client):
    bar = lambda o, c: {"1. open": str(o), "2. high": str(max(o, c)), "3. low": str(min(o, c)), "4. close": str(c), "5. volume": "1"}
    rows = parse_intraday({"Meta Data": {}, "Time Series (60min)": {
        "2026-10-13 11:00:00": bar(101, 102), "2026-10-13 10:00:00": bar(100, 101), "2026-10-12 16:00:00": bar(99, 100)}})
    assert [r[0] for r in rows] == ["2026-10-12 16:00", "2026-10-13 10:00", "2026-10-13 11:00"] and rows[-1][4] == 102 and rows[-1][5] == 1
    with pytest.raises(AVError):
        parse_intraday({"Information": "x"})
    assert client.get("/api/intraday?symbol=NVDA").status_code == 401
    client.post("/login", data={"password": "view-pass"})
    body = client.get("/api/intraday?symbol=nvda").json()
    assert body["symbol"] == "NVDA" and len(body["c"]) == 154 and body["d"][-1].endswith(" 16:00") and body["h"][0] >= body["c"][0]
    client.get("/api/intraday?symbol=NVDA")
    assert sum(1 for c in client.fake.calls if c[0] == "intra") == 1           # cached between calls
    assert client.get("/api/intraday?symbol=BADTICKER").status_code == 404
    assert client.get("/api/intraday?symbol=1x").status_code == 400


def test_price_level_alerts_fire_once_and_clear(client, monkeypatch):
    sent = []
    monkeypatch.setattr(client.app.state.push, "send", lambda *a: sent.append(a))
    client.post("/login", data={"password": "edit-pass"})
    load(client.engine, ["NVDA", "MSFT"])
    st = client.get("/api/state").json()
    last = st["live"]["NVDA"]["last"]
    # a level on the wrong side of the price is refused, with the price in the message
    r = client.put("/api/alerts", json={"price": {"NVDA": {"above": last - 1}}})
    assert r.status_code == 400 and f"{last:,.2f}" in r.json()["detail"]
    assert client.put("/api/alerts", json={"price": {"NVDA": {"below": last + 1}}}).status_code == 400
    assert client.put("/api/alerts", json={"price": {"NVDA": {"above": "x"}}}).status_code == 400
    # levels are kept, and other settings saved without "price" leave them alone
    st = client.put("/api/alerts", json={"price": {"NVDA": {"above": last * 1.02, "below": last * 0.98}, "MSFT": {"above": 1e6}}}).json()
    assert st["alerts"]["price"]["NVDA"] == {"above": round(last * 1.02, 10), "below": round(last * 0.98, 10)} and st["alertEvents"] == []
    assert client.put("/api/alerts", json={"default": 50}).json()["alerts"]["price"]["MSFT"] == {"above": 1e6}
    # the price reaches the upper level: one event, one push, the level is cleared, the lower one stays
    q = client.engine.store.get("quote:NVDA")
    client.engine._check_alert("NVDA", {**q, "last": round(last * 1.03, 2)})
    st = client.get("/api/state").json()
    ev = [e for e in st["alertEvents"] if e.get("kind") == "price"]
    assert len(ev) == 1 and ev[0]["dir"] == "above" and ev[0]["ticker"] == "NVDA"
    assert st["alerts"]["price"]["NVDA"] == {"below": round(last * 0.98, 10)}
    assert len(sent) == 1 and sent[0][0].startswith("NVDA reached") and "Above your" in sent[0][1]
    client.engine._check_alert("NVDA", {**q, "last": round(last * 1.04, 2)})
    assert len([e for e in client.get("/api/state").json()["alertEvents"] if e.get("kind") == "price"]) == 1
    # the lower level fires and NVDA drops out of the price map entirely
    client.engine._check_alert("NVDA", {**q, "last": round(last * 0.9, 2)})
    st = client.get("/api/state").json()
    assert "NVDA" not in st["alerts"]["price"] and len(sent) == 2 and "fell to" in sent[1][0]


def test_index_levels_from_fred(client):
    from app.fred import parse
    closes = parse("observation_date,NASDAQCOM\n2026-10-23,22810.12\n2026-10-24,.\n" + "".join(f"2026-09-{d:02d},2{d:04d}.5\n" for d in range(1, 29)))
    assert closes["2026-10-23"] == 22810.12 and "2026-10-24" not in closes and len(closes) == 29
    with pytest.raises(AVError):
        parse("observation_date,X\n2026-10-23,1\n")
    client.post("/login", data={"password": "view-pass"})
    load(client.engine, client.engine.etfs())
    tape = {x["sym"]: x for x in client.get("/api/state").json()["market"]["indexes"]["list"]}
    assert tape["SPX"]["scaled"] is False and "(SPY)" in tape["SPX"]["name"]        # nothing from FRED yet
    asyncio.run(client.engine._fresh("idx", "IXIC", 0, client.engine._load_index))
    asyncio.run(client.engine._fresh("idx", "SPX", 0, client.engine._load_index))
    st = client.get("/api/state").json()
    tape = {x["sym"]: x for x in st["market"]["indexes"]["list"]}
    lv = client.engine.index_levels("IXIC")
    etf_last = st["live"]["ONEQ"]["last"]
    assert tape["IXIC"]["scaled"] and tape["IXIC"]["name"] == "Nasdaq Composite" and lv["close"] > 10000
    assert abs(tape["IXIC"]["last"] - lv["close"] * etf_last / lv["etfClose"]) < 0.02
    assert tape["RUT"]["scaled"] is False and "(IWM)" in tape["RUT"]["name"]        # not on FRED
    assert st["idx"]["IXIC"]["index"]["date"] == lv["date"] and st["idx"]["DJI"]["index"] is None
    hist = client.get("/api/history").json()
    assert "^IXIC" in hist and "^SPX" in hist and "^DJI" not in hist and len(hist["^IXIC"]["d"]) == len(hist["^IXIC"]["c"])
    assert hist["^IXIC"]["d"][-1] < hist["ONEQ"]["d"][-1]                            # FRED lags a day


@pytest.mark.parametrize("client", ["indexes"], indirect=True)
def test_after_hours_index_rebuild(client):
    from app import afterhours
    from app.av import parse_etf_weights
    # the pure rebuild: a price-weighted index of two stocks, one trades after hours
    bars = {"A": [["2026-12-07 15:55", 10, 10, 10, 10, 500], ["2026-12-07 16:00", 10, 10, 10, 10, 1500], ["2026-12-07 16:30", 11, 11, 11, 11, 200]],
            "B": [["2026-12-07 15:55", 30, 30, 30, 30, 1000], ["2026-12-07 16:00", 30, 30, 30, 30, 1000]],
            "C": []}
    r = afterhours.rebuild("DJI", {"A": 1, "B": 1, "C": 1}, bars, 1000.0)
    v = r["volume"]
    assert v["shares"] == 200 and v["dollars"] == 2200 and v["regularShares"] == 4000 and v["vsRegular"] == 0.05
    assert v["byHour"] == [("2026-12-07 16:00", 200)] and v["active"] == [{"t": "A", "shares": 200, "dollars": 2200, "chg": 0.1}]
    assert r["ready"] and r["priced"] == 2 and r["traded"] == 1 and r["missing"] == ["C"]
    assert r["ratio"] == round(41 / 40, 6) and r["level"] == 1025.0 and r["asOf"] == "2026-12-07 16:30"
    assert r["up"] == [{"t": "A", "chg": 0.1}] and r["down"] == [] and r["levels"] == [["2026-12-07 16:30", 1025.0]]
    # cap-weighted: weights, not prices, decide
    r = afterhours.rebuild("SPX", {"A": 0.9, "B": 0.1}, bars, 100.0)
    assert abs(r["ratio"] - (0.9 * 1.1 + 0.1 * 1.0)) < 1e-6 and r["covered"] == 1.0
    # the next morning's pre-market bars belong to the previous close, regular bars are skipped
    sp = afterhours.split_bars([["2026-12-05 16:00", 1, 1, 1, 50], ["2026-12-05 17:00", 1, 1, 1, 51],
                                ["2026-12-08 08:00", 1, 1, 1, 52], ["2026-12-08 09:35", 1, 1, 1, 60]])
    assert sp["closeDay"] == "2026-12-08" and sp["close"] == 60 and sp["ext"] == []
    sp = afterhours.split_bars([["2026-12-05 16:00", 1, 1, 1, 50], ["2026-12-05 17:00", 1, 1, 1, 51], ["2026-12-08 08:00", 1, 1, 1, 52]])
    assert sp["close"] == 50 and [r[1] for r in sp["ext"]] == [51, 52]
    assert afterhours.split_bars([["2026-12-05 08:00", 1, 1, 1, 1]]) is None
    import datetime as dt
    ny = lambda h, m=0, wd=0: dt.datetime(2026, 12, 7 + wd, h, m)      # Dec 7 2026 is a Monday
    assert [afterhours.session(ny(h)) for h in (3, 4, 9, 10, 16, 19, 20)] == ["overnight", "pre", "pre", "regular", "after", "after", "overnight"]
    assert afterhours.session(ny(10, 0, 5)) == "closed" and afterhours.extended_active(ny(17)) and not afterhours.extended_active(ny(12))
    assert parse_etf_weights({"holdings": [{"symbol": "GS", "weight": "0.099"}, {"symbol": "n/a", "weight": "0.001"}]}) == {"GS": 0.099}

    # through the engine: member lists with weights, one intraday call per member, cached four minutes
    eng, fake = client.engine, client.fake
    fake.members = [f"M{i:02d}" for i in range(35)]
    assert client.get("/api/afterhours").status_code == 200 and client.get("/indexes").status_code == 200   # public, no sign-in
    assert client.get("/api/state").status_code == 401
    assert "Portfolio" not in client.get("/indexes").text.split("<body>")[1].split("<section")[0]
    client.post("/login", data={"password": "view-pass"})
    load(eng, eng.etfs())
    asyncio.run(eng._fresh("idx", "DJI", 0, eng._load_index))
    asyncio.run(eng.extended_pass(codes=("DJI",), cadence=60))
    D = client.get("/api/afterhours").json()
    dji = next(x for x in D["indexes"] if x["code"] == "DJI")
    assert dji["ready"] and dji["members"] == 30 and dji["priced"] == 30 and 0 < dji["traded"] < 30
    assert dji["asOf"].endswith("18:04")                                   # the Dow runs on 1-minute prints
    assert sum(1 for c in fake.calls if c[0] == "xh") == 2 * 31           # 5-minute close + 1-minute prints per member
    assert dji["level"] > 10000 and abs(dji["level"] / dji["close"] - dji["ratio"]) < 1e-6 and dji["etf"]["symbol"] == "DIA"
    assert "path" not in dji and D["session"] in ("pre", "regular", "after", "overnight", "closed")
    p = client.get("/api/afterhours/path?code=DJI").json()
    assert p["path"] and p["path"][-1][1] == dji["level"] and client.get("/api/afterhours/path?code=XXX").status_code == 404
    n = sum(1 for c in fake.calls if c[0] == "xh")
    asyncio.run(eng.extended_pass(codes=("DJI",), cadence=60))
    assert sum(1 for c in fake.calls if c[0] == "xh") == n                  # bars cached, no new calls
    tape = {x["sym"]: x for x in client.get("/api/state").json()["market"]["indexes"]["list"]}
    assert tape["DJI"]["ext"]["level"] == dji["level"] and tape["NDX"]["name"].startswith("Nasdaq-100")
    assert client.get("/indexes").status_code == 200 and client.get("/indexes.webmanifest").json()["start_url"] == "/indexes"


def test_extended_hours_prices_for_the_book(client):
    eng = client.engine
    client.post("/login", data={"password": "view-pass"})
    held = sorted({l["ticker"] for l in client.get("/api/state").json()["lots"]})
    load(eng, held)
    async def load_all():
        async def load(s):
            return {"rows": await eng.av.intraday_extended(s)}
        for s in held:
            await eng._fresh("xh", s, 0, load)
    asyncio.run(load_all())
    q = client.get("/api/state").json()["quotes"]
    traded = [s for s in held if q[s]["ext"]]
    quiet = [s for s in held if not q[s]["ext"]]
    assert traded and all(q[s]["ext"]["asOf"].endswith("18:00") and q[s]["ext"]["session"] == "after" for s in traded)
    s0 = traded[0]
    e = q[s0]["ext"]
    assert e["close"] > 0 and abs(e["chgPct"] - (e["last"] / e["close"] - 1) * 100) < 0.01 and abs(e["chgPct"]) <= 0.5
    assert all(sum(map(ord, s)) % 7 == 0 for s in quiet)          # the stand-in gives those no after-hours trades


def test_splice_one_minute_prints_onto_the_close():
    from app.afterhours import splice, split_bars
    coarse = [["2026-12-07 15:55", 1, 1, 1, 99], ["2026-12-07 16:00", 1, 1, 1, 100], ["2026-12-07 16:05", 1, 1, 1, 101]]
    fine = [["2026-12-07 18:31", 1, 1, 1, 102], ["2026-12-07 18:32", 1, 1, 1, 103]]      # no close bar in the fine feed
    rows = splice(coarse, fine)
    sp = split_bars(rows)
    assert sp["close"] == 100 and [r[1] for r in sp["ext"]] == [102, 103]
    assert splice(coarse, []) == coarse and splice([], fine) == fine
    # 1-minute regular bars (09:31 onward) count as regular, not pre-market
    sp = split_bars([["2026-12-08 09:29", 1, 1, 1, 1], ["2026-12-08 09:31", 1, 1, 1, 2], ["2026-12-08 09:32", 1, 1, 1, 3]])
    assert sp["close"] == 3 and sp["ext"] == []


def test_index_page_is_switched_off_by_default(client):
    assert client.get("/indexes").status_code == 404 and "switched off" in client.get("/indexes").text
    assert client.get("/api/afterhours").status_code == 404 and client.get("/api/afterhours/path?code=DJI").status_code == 404
    assert client.get("/indexes.webmanifest").status_code == 404
    client.post("/login", data={"password": "view-pass"})
    load(client.engine, client.engine.etfs())
    client.engine.store.put("ah:DJI", {"ready": True, "asOf": "2099-01-01 18:00", "closeDay": "2099-01-01", "chgPct": 0.1, "level": 1.0})
    st = client.get("/api/state").json()
    assert st["indexesPage"] is False and all(x["ext"] is None for x in st["market"]["indexes"]["list"])
    assert client.engine.indexes is False and "/indexes" in client.get("/").text      # the link is drawn only when on


def test_barometer_scoring():
    from app import barometer as b
    from app.av import parse_daily_cv
    row = lambda c, v, split="1.0": {"4. close": str(c), "6. volume": str(v), "8. split coefficient": split}
    rows = parse_daily_cv({"Time Series (Daily)": {"2026-01-02": row(100, 10), "2026-01-05": row(104, 20),
                                                   "2026-01-06": row(53, 60, "2.0"), "2026-01-07": row(54, 70)}})
    assert rows == [["2026-01-02", 50.0, 20], ["2026-01-05", 52.0, 40], ["2026-01-06", 53.0, 60], ["2026-01-07", 54.0, 70]]
    with pytest.raises(AVError):
        parse_daily_cv({"Time Series (Daily)": {"2026-01-02": row(100, 10)}})
    # one record per stock: newer rows join on, a restated close (a split) forces a full reload
    rec = b.compact(rows[:3])
    assert rec == {"end": "2026-01-06", "c": [50.0, 52.0, 53.0], "v": [20, 40, 60]}
    assert b.merge(rec, rows[1:]) == {"end": "2026-01-07", "c": [50.0, 52.0, 53.0, 54.0], "v": [20, 40, 60, 70]}
    assert b.merge(rec, rows[:3]) == rec and b.merge(rec, rows[3:]) is None and b.merge(None, rows) is None
    assert b.merge(rec, [["2026-01-06", 26.5, 120], ["2026-01-07", 27.0, 140]]) is None
    # breadth: 60 stocks falling for 300 sessions and 40 rising; on the last session the fallers bounce
    def rec_for(up, n=320):
        c = [100 * (1.002 if up else 0.998) ** i for i in range(n)]
        if not up:
            c[-1] = c[-2] * 1.01
        return {"end": "2026-12-14", "c": c, "v": [1000] * 15}
    recs = {f"D{i}": rec_for(False) for i in range(60)} | {f"U{i}": rec_for(True) for i in range(40)}
    recs["STALE"] = {"end": "2026-12-01", "c": [1.0] * 320, "v": [1] * 15}
    br = b.breadth(recs, [f"2026-12-{d:02d}" for d in range(1, 15)])
    assert br["stocks"] == 100 and br["end"] == "2026-12-14" and len(br["above50"]) == len(br["lows"]) == 60
    assert br["above50"][-1] == 40.0 and br["lows"][-2] == 60.0 and br["lows"][-1] == 0.0      # the bounce ends the new lows
    assert br["upvol"][-1] == 100.0 and br["upvol"][-2] == 70.4 and br["upvol"][0] is None and br["dates"][-1] == "2026-12-14"   # by dollar volume: the risers are the dearer stocks
    assert b.breadth({"A": rec_for(True)}) is None and b.breadth({}) is None                   # too few stocks to count
    # the reading: a volatility spike, a retest on calmer volatility, nothing else yet
    days = [f"2026-{m:02d}-{d:02d}" for m in (9, 10, 11) for d in range(1, 29)]
    n = len(days)
    spx = {d: 7000 - 10 * min(i, 60) + (30 if i > 78 else 0) for i, d in enumerate(days)}
    vix = {d: 36.0 if i == 60 else 22.0 for i, d in enumerate(days)}
    flat = {d: 4.5 for d in days}
    r = b.score(spx, vix, flat, {d: 3.0 + i / 100 for i, d in enumerate(days)}, None, None, None, None, days[-1])
    by = {s["key"]: s for s in r["signals"]}
    assert by["vixSpike"]["score"] == 1 and by["vixDiv"]["score"] == 1 and by["ust2"]["score"] == 0 and by["credit"]["score"] == 0
    assert {k for k, s in by.items() if s["score"] is None} == {"volCurve", "aaii", "putCall", "washout", "lowsDiv", "thrust", "zweig", "leaders", "estimates"}
    assert by["rsi"]["score"] == 1 and len(r["signals"]) == 15                # a straight fall is as oversold as it gets
    assert by["trend"]["score"] == 1 and by["trend"]["reading"] == "Above its 20-day average" and "rising" in by["trend"]["detail"]   # the late bounce
    assert r["coverage"] == 41 and r["score"] == round(100 * 25 / 41) and r["zone"] == "Forming" and r["asOf"] == days[-1]
    falling = b.score({d: 7000 - 10 * i for i, d in enumerate(days)}, vix, flat, flat, None, None, None, None, days[-1])
    assert {x["key"]: x for x in falling["signals"]}["trend"]["score"] == 0
    flatline = dict(zip(days, [7200] * (n - 20) + [7000] * 19 + [7150]))  # a one-day bounce above a 20-day average that is still falling
    assert {x["key"]: x for x in b.score(flatline, vix, flat, flat, None, None, None, None, days[-1])["signals"]}["trend"]["score"] == 0.5
    assert sum(w for *_, w in b.SIGNALS) == 100 and set(b.RULES) == {k for k, *_ in b.SIGNALS}
    # hand-entered readings count while fresh; rates and credit easing, leadership turning
    manual = {"aaii": {"value": 52.0, "date": days[-3]}, "putCall": {"value": 1.0, "date": "2026-10-01"}}
    easing = {d: 4.9 - (0.4 if i > n - 6 else 0) for i, d in enumerate(days)}
    r = b.score(spx, vix, easing, easing, br, {"Banks": [10.0] * 20 + [11.0], "Semiconductors": [10.0] * 21}, manual, 60.0, days[-1])
    by = {s["key"]: s for s in r["signals"]}
    assert by["aaii"]["score"] == 1 and by["putCall"]["score"] is None and "Out of date" in by["putCall"]["reading"]
    assert by["ust2"]["score"] == 1 and by["credit"]["score"] == 1 and by["leaders"]["score"] == 0.5 and by["estimates"]["score"] == 1
    assert by["thrust"]["score"] == 1 and by["washout"]["score"] == 0 and r["coverage"] == 82       # all but put/call, the volatility curve and the breadth thrust
    assert by["zweig"]["score"] is None                                                             # too few sessions of volume here
    surge = {"above50": [50.0] * 60, "lows": [1.0] * 60, "upvol": [30.0] * 40 + [80.0] * 10 + [62.0] * 10}
    z = {x["key"]: x for x in b.score(spx, vix, flat, flat, surge, None, None, None, days[-1])["signals"]}["zweig"]
    assert z["score"] == 1 and "up-volume" in z["reading"]                                           # from under 40% to over 61.5% inside ten sessions
    calm_br = {**surge, "upvol": [52.0] * 60}
    assert {x["key"]: x for x in b.score(spx, vix, flat, flat, calm_br, None, None, None, days[-1])["signals"]}["zweig"]["score"] == 0
    v3 = {d: 25.0 for d in days}                                                                    # the VIX spiked above the 3-month VIX ten sessions ago, then fell back under it
    spike = {d: 36.0 if i == n - 10 else 22.0 for i, d in enumerate(days)}
    curve = {x["key"]: x for x in b.score(spx, spike, flat, flat, None, None, None, None, days[-1], None, v3)["signals"]}["volCurve"]
    assert curve["score"] == 1 and "88%" in curve["reading"]
    assert b.rsi([100 + i for i in range(80)])[-1] == 100.0 and b.rsi([100.0] * 10) == [] and 40 < b.rsi([100 + (i % 2) for i in range(80)])[-1] < 60
    assert [b.zone(x) for x in (0, 34, 35, 64, 65, 100)] == ["Too early"] * 2 + ["Forming"] * 2 + ["Confirmed"] * 2
    # the hypothetical stance: by the 0 (bearish) to 100 (bullish) reading, once enough of the weights are measured
    # never short. The reading's band alone: cash under 50, half long to 64, fully long from 65
    names = [b.stance(x, 100)["name"] for x in (0, 19, 20, 34, 35, 49, 50, 64, 65, 100)]
    assert names == ["Neutral"] * 6 + ["Conservative long"] * 2 + ["Aggressive long"] * 2
    assert b.stance(80, 59)["name"] == "No stance" and b.stance(None, 0)["exposure"] == 0.0 and b.stance(80, 60)["exposure"] == 1.0
    assert min(e for *_, e in b.STANCES) == 0.0
    # a new band counts only after three closes in a row; a one- or two-day visit changes nothing
    assert b.confirmed([0, 2, 2, 0, 2, 2, 2, 1, 1, 1, 0]) == [0, 0, 0, 0, 0, 0, 2, 2, 2, 1, 1] and b.confirmed([]) == []
    assert b.confirmed([1, 0, 0, 2, 0, 0, 0]) == [1, 1, 1, 1, 1, 1, 0]                                # the count restarts when the band changes
    # the stance. In a selloff (and with no side given) the confirmed band alone sets it: no 200-day half
    assert b.trend_up([100.0] * 199 + [101.0]) is True and b.trend_up([100.0] * 199 + [99.0]) is False and b.trend_up([1.0] * 50) is None
    assert [b.stance(70, 100, k, t, "bottom")["exposure"] for k, t in ((2, True), (2, False), (1, True), (1, False), (0, True), (0, False), (1, None))] == [1.0, 1.0, 0.5, 0.5, 0.0, 0.0, 0.5]
    assert b.stance(70, 100, 0, False, "bottom")["name"] == "Neutral" and "needs 3 closes" in b.stance(70, 100, 0, False, "bottom")["why"]
    # near the highs the top signs do not set it: fully long above the 200-day average, half below, whatever the band
    assert [b.stance(x, 100, k, t, "top")["exposure"] for x, k, t in ((90, 2, True), (20, 0, True), (90, 2, False), (20, 0, False))] == [1.0, 1.0, 0.5, 0.5]
    assert "not the top signs" in b.stance(20, 100, 0, True, "top")["why"] and b.stance(20, 100, 0, None, "top")["exposure"] == 0.0     # no 200-day history: the band
    # a confirmed low is held at 100% whatever the reading does next
    held = b.stance(30, 100, 0, False, "bottom", {"since": "2026-12-17", "ref": 7196.6})
    assert held["exposure"] == 1.0 and held["name"] == "Aggressive long" and "7,196.60" in held["why"] and held["hold"]["since"] == "2026-12-17"
    assert b.stance(30, 100, 0, False, "bottom")["hold"] is None
    # the whole series: a selloff whose low is confirmed, fades, fails, and is confirmed again lower down
    ds = [f"2030-01-{i:02d}" for i in range(1, 15)]
    px = dict(zip(ds, [100, 100, 100, 101, 102, 103, 104, 99, 98, 97, 96, 97, 98, 99]))
    rd = [70, 70, 70, 40, 40, 40, 40, 40, 40, 70, 70, 70, 40, 40]
    sts = b.stances([{"d": d, "score": r, "cov": 100, "side": "bottom"} for d, r in zip(ds, rd)], px)
    #       confirmed at 100 on the 3rd ...held through the fade... failed at 99 (cash: the band is 0) ...confirmed again at 97, held
    assert [x["exposure"] for x in sts] == [1.0] * 7 + [0.0] * 4 + [1.0] * 3
    assert sts[6]["hold"] == {"since": "2030-01-01", "ref": 100} and sts[7]["hold"] is None and sts[-1]["hold"] == {"since": "2030-01-12", "ref": 97}
    assert sts[-1]["outlook"]["label"] == "No change in sight" and "closes below 97.00, 2.1% under the latest close" in sts[-1]["outlook"]["why"]
    top = b.stances([{"d": d, "score": r, "cov": 100, "side": "bottom" if i < 7 else "top"} for i, (d, r) in enumerate(zip(ds, rd))], px)
    assert top[6]["hold"] and top[7]["hold"] is None and b.stances([], px) == []                      # back near the highs: the hold is over
    # the heads-up: where the stance is heading before it changes
    quiet = [30.0] * 12
    o = b.outlook(quiet + [46.0], [0] * 13, 0)
    assert o["label"] == "Trending towards a buy" and "4 points below 50" in o["why"] and "10-session average of 32" in o["why"]
    assert b.outlook(quiet, [0] * 12, 0)["label"] == "No change in sight"
    o = b.outlook(quiet + [52.0, 53.0], [0] * 12 + [1, 1], 0)                                       # two closes into the next band
    assert o["label"] == "Trending towards a buy" and "2 of the 3 sessions" in o["why"] and "50% long" in o["why"]
    o = b.outlook([70.0] * 10 + [66.0], [2] * 11, 2)
    assert o["label"] == "Trending towards a sell" and "1 point above 65" in o["why"]
    assert b.outlook([70.0] * 10 + [60.0], [2] * 10 + [1], 2)["label"] == "Trending towards a sell"
    near = b.outlook(quiet, [0] * 12, 0, -1.2, "top")                                                # near the highs, the index just under its 200-day average
    assert near["label"] == "Trending towards a buy" and "1.2% below its 200-day average" in near["why"] and "restore 100%" in near["why"]
    assert b.outlook([80.0] * 12, [2] * 12, 2, 1.0, "top")["label"] == "Trending towards a sell" and b.outlook(quiet, [0] * 12, 0, -9.0, "top")["label"] == "No change in sight"
    assert b.outlook(quiet, [0] * 12, 0, -1.2, "bottom")["label"] == "No change in sight"            # in a selloff the 200-day average sets nothing
    closing = b.outlook(quiet, [0] * 12, 0, None, "bottom", {"since": "2030-01-12", "ref": 97}, 98.0)
    assert closing["label"] == "Trending towards a sell" and "1.0% under the latest close" in closing["why"]   # within 2% of the hold's floor
    # which side speaks: this index sits 9% under its high, a selloff, so the bottom score is the reading
    assert r["index"]["drawdown"] < -5 and r["side"] == "bottom" and r["bull"] == r["score"] and r["bullZone"] == r["zone"]
    assert "Selloff" in r["regime"] and r["stance"] == b.stance(r["score"], r["coverage"]) and len(r["top"]["signals"]) == 12
    # the top side: a calm market at its high, then the same market with every sign of a top in place
    up = {d: 7000 + 5 * i for i, d in enumerate(days)}
    calm = b.score(up, {d: 17.0 for d in days}, flat, flat, {"above50": [80.0] * 60, "lows": [0.2] * 60, "upvol": [55.0] * 60},
                   {"Banks": [10.0] * 20 + [11.0], "Semiconductors": [10.0] * 20 + [11.0]},
                   {"aaiiBulls": {"value": 35.0, "date": days[-1]}, "putCall": {"value": 0.95, "date": days[-1]}}, 70.0, days[-1])
    assert calm["side"] == "top" and calm["index"]["drawdown"] == 0 and calm["top"]["score"] == 0 and calm["top"]["coverage"] == 100
    assert calm["bull"] == 100 and calm["bullZone"] == "No top signs" and calm["stance"]["name"] == "Aggressive long" and "Near the highs" in calm["regime"]
    rolling = {d: 7400 - (2 * (i - (n - 12)) if i > n - 12 else 0) for i, d in enumerate(days)}          # 0.3% off the high, under a falling average
    rising = lambda lo, hi: {d: lo + (hi - lo if i > n - 4 else 0) for i, d in enumerate(days)}
    toppy = b.score(rolling, {d: 12.0 if i < n - 3 else 16.0 for i, d in enumerate(days)}, rising(4.2, 4.6), rising(3.0, 3.4),
                    {"above50": [50.0] * 60, "lows": [4.0] * 60, "upvol": [55.0] * 59 + [8.0]},
                    {"Banks": [10.0] * 20 + [9.0], "Semiconductors": [10.0] * 20 + [9.0]},
                    {"aaiiBulls": {"value": 55.0, "date": days[-1]}, "putCall": {"value": 0.65, "date": days[-1]}}, 40.0, days[-1])
    tby = {x["key"]: x["score"] for x in toppy["top"]["signals"]}
    assert toppy["side"] == "top" and tby == {k: 1 for k, *_ in b.TOP_SIGNALS}, tby
    assert toppy["top"]["score"] == 100 and toppy["top"]["zone"] == "Top confirmed" and toppy["bull"] == 0 and toppy["stance"]["name"] == "Neutral" and toppy["stance"]["exposure"] == 0.0
    assert sum(w for *_, w in b.TOP_SIGNALS) == 100 and set(b.TOP_RULES) == {k for k, *_ in b.TOP_SIGNALS}
    # the paper portfolio: yesterday's exposure times today's index move, against buy and hold
    px = {"d1": 100.0, "d2": 110.0, "d3": 99.0, "d4": 99.0, "d5": 108.9}
    hist = [{"d": "d1", "stance": "Aggressive long", "exp": 1.0, "score": 70}, {"d": "d2", "stance": "Conservative short", "exp": -0.5, "score": 25},
            {"d": "d3", "stance": "Neutral", "exp": 0.0, "score": 40}, {"d": "d4", "stance": "Conservative short", "exp": -0.5, "score": 30},
            {"d": "d5", "stance": "Neutral", "exp": 0.0, "score": 40}, {"d": "d0", "score": 5}, {"d": "dX", "stance": "Neutral", "exp": 0.0}]
    bk = b.book(hist, px)
    assert [x["value"] for x in bk["rows"]] == [1000.0, 1100.0, 1155.0, 1155.0, 1097.25] and bk["bench"] == 1089.0
    assert abs(bk["ret"] - 9.725) < 0.006 and bk["benchRet"] == 8.9 and (bk["right"], bk["wrong"], bk["hit"]) == (2, 1, 67) and bk["changes"] == 4
    assert bk["since"] == "d1" and bk["sessions"] == 4 and bk["drawdown"] == -5.0 and bk["rows"][2]["chg"] == -10.0
    assert b.book([], px)["value"] == 1000.0 and b.book(hist, None)["since"] is None
    empty = b.score(None, None, None, None, None, None, None, None, days[-1])
    assert empty["score"] is None and empty["zone"] is None and empty["coverage"] == 0
    assert b.estimates_up([{"fy1": {"chg30": 0.01}}] * 30 + [{"fy1": {"chg30": -0.01}}] * 30) == 50.0 and b.estimates_up([]) is None


def test_barometer_through_the_engine(client, monkeypatch):
    eng, fake = client.engine, client.fake
    eng.breadth_pause = 0
    assert client.get("/api/barometer").status_code == 401
    client.post("/login", data={"password": "view-pass"})
    first = client.get("/api/barometer").json()
    assert first["score"] is None and first["breadth"]["members"] == 0 and len(first["signals"]) == 15
    assert [z["name"] for z in first["zones"]] == ["Too early", "Forming", "Confirmed"] and set(first["manual"]) == {"aaii", "aaiiBulls", "putCall"}

    fake.members = [f"B{i:02d}" for i in range(60)]
    days = [r[0] for r in fake._rows("SPY")]
    eng.market = {"VIX": {d: 36.0 if i == len(days) - 12 else 21.0 for i, d in enumerate(days)},
                  "UST2": {d: 4.6 for d in days}, "HY": {d: 3.5 for d in days}}
    async def feeds():
        for s in eng.etfs() + ["KBE", "SOXX"]:
            await eng._ensure_history(s)
        await eng._fresh("idx", "SPX", 0, eng._load_index)
        await eng._fresh("idx", "NDX", 0, eng._load_index)
        for code in eng.market:
            await eng._fresh("fs", code, 0, eng._load_market)
    asyncio.run(feeds())
    assert asyncio.run(eng.breadth_pass()) == 60
    assert sum(1 for c in fake.calls if c[0] == "cvfull") == 60 and not any(c[0] == "cv" for c in fake.calls)
    assert asyncio.run(eng.breadth_pass()) == 60                      # the stand-in history never reaches today, so each is asked again
    assert sum(1 for c in fake.calls if c[0] == "cvfull") == 60 and sum(1 for c in fake.calls if c[0] == "cv") == 60   # 100 sessions, not the whole history
    b = client.get("/api/barometer").json()
    by = {s["key"]: s for s in b["signals"]}
    assert b["breadth"]["stocks"] == 60 and b["breadth"]["loaded"] == 60 and b["breadth"]["end"] == days[-1]
    assert len(b["breadth"]["series"]["above50"]) == 60 and b["breadth"]["series"]["dates"][-1] == days[-1]
    assert b["score"] is not None and b["coverage"] == 78 and by["vixSpike"]["score"] == 1 and by["washout"]["score"] is not None
    assert by["aaii"]["reading"] == "Not entered" and by["estimates"]["score"] is None and by["leaders"]["score"] is not None
    assert b["asOf"] == days[-1] and b["history"] == [{"d": days[-1], "score": b["bull"], "zone": b["bullZone"], "cov": b["bullCoverage"],
                                                       "side": b["side"], "stance": b["stance"]["name"], "exp": b["stance"]["exposure"],
                                                       **({"prov": True} if b["side"] == "bottom" else {})}]      # a selloff's reading waits for the outlook
    assert b["side"] in ("bottom", "top") and b["bull"] == (b["score"] if b["side"] == "bottom" else 100 - b["top"]["score"])
    assert b["top"]["coverage"] == 80 and len(b["top"]["signals"]) == 12 and [z["from"] for z in b["gaugeZones"]] == [0, 35, 65]
    assert b["stance"]["name"] in [x["name"] for x in b["stances"]] and [x["exposure"] for x in b["stances"]] == [0.0, 0.5, 1.0]
    assert b["book"]["since"] == days[-1] and b["book"]["value"] == 1000.0 and b["book"]["sessions"] == 0 and len(b["book"]["rows"]) == 1
    assert b["stanceRules"] == {"correction": 5.0, "minCoverage": 60, "confirm": 3, "trendDays": 200}
    assert b["stance"]["outlook"]["label"] in ("Trending towards a buy", "Trending towards a sell", "No change in sight") and b["stance"]["outlook"]["why"]
    assert b["stance"]["exposure"] in (0.0, 0.25, 0.5, 0.75, 1.0) and b["stance"]["trend"] in (True, False) and b["stance"]["band"] in (0, 1, 2)
    assert [(k["code"], k["name"], k["value"], k["since"]) for k in b["books"]] == [("SPX", "S&P 500", 1000.0, days[-1]), ("NDX", "Nasdaq-100", 1000.0, days[-1])]
    assert client.get("/healthz").json()["feeds"]["bd"] == "ok" and client.get("/healthz").json()["feeds"]["fs"] == "ok"

    # the public feed: no sign-in, three small tables, nothing about the real book
    anon = TestClient(client.app, follow_redirects=False)
    assert anon.get("/api/barometer").status_code == 401
    feed = anon.get("/api/barometer/feed")
    f = feed.json()
    assert feed.status_code == 200 and set(f) == {"asOf", "build", "summary", "signals", "book", "social", "history", "backtest", "verify", "pending", "analogs", "blend", "signRecord"}
    assert f["blend"] is None and b["outlook"] is None and b["signsScore"] == b["bull"]      # no backdrop loaded: the signs stand alone
    wait = [{"key": "cx", "name": "the similar-situations outlook", "through": None}] if b["side"] == "bottom" else []
    assert f["pending"] == wait and b["pending"] == wait and ("Provisional" in f["summary"][0]["why"]) == bool(wait)      # every dated input reaches the close
    bt = f["backtest"]
    assert bt and [w["sessions"] for w in bt] == sorted({w["sessions"] for w in bt}) and bt[0]["sessions"] == 30 and bt[0]["asked"] == 30
    for w in bt:
        assert [x["code"] for x in w["indexes"]] == ["SPX", "NDX"]
        for x in w["indexes"]:
            assert x["long"] + x["short"] + x["cash"] == w["sessions"] and x["bench"] > 0 and x["value"] > 0 and x["drawdown"] <= 0
    last = f["history"][-1]
    assert {k: last[k] for k in ("d", "reading", "est")} == {"d": days[-1], "reading": b["bull"], "est": False} and len(f["history"]) > 30
    assert last["spx"] == f["book"][0]["spx"] and last["ndx"] == f["book"][0]["ndx"] and all(h["spx"] and h["ndx"] for h in f["history"])
    assert all(h["est"] and 0 <= h["reading"] <= 100 for h in f["history"][:-1]) and [h["d"] for h in f["history"]] == sorted(h["d"] for h in f["history"])
    assert b["trend"][-1]["est"] is False and len(b["history"]) == 1 and len(b["books"][0]["rows"]) == 1      # reconstruction never reaches the paper portfolios
    assert len(f["signals"]) == 27 and {x["side"] for x in f["signals"]} == {"bottom", "top"} and f["verify"]["signals"] == 27
    page = anon.get("/barometer")
    assert page.status_code == 200 and "Market barometer" in page.text and "/api/barometer/feed" in page.text
    assert not any(t in page.text for t in ("/api/state", "Positions", "edit-pass")) and anon.get("/").status_code in (302, 303, 307, 401)
    assert set(f["social"]) == {"latest", "avg5", "sessions", "needed", "extremes", "panic5", "euphoria5", "attention", "volume", "hours"}
    sm = f["summary"][0]
    assert sm["reading"] == b["bull"] and sm["side"] == b["side"] and sm["stance"] == b["stance"]["name"] and sm["signs"] == (15 if b["side"] == "bottom" else 12)
    assert sm["met"] + sm["partly"] + sm["notYet"] + sm["unmeasured"] == sm["signs"] and f["verify"]["weights"] == sm["coverage"]
    assert f["book"] == [{"date": days[-1], "reading": b["bull"], "stance": b["stance"]["name"], "exposure": b["stance"]["exposure"],
                          "spx": f["book"][0]["spx"], "dayChange": None, "portfolio": 1000.0, "buyAndHold": 1000.0,
                          "ndx": f["book"][0]["ndx"], "ndxChange": None, "ndxPortfolio": 1000.0, "ndxBuyAndHold": 1000.0}]
    assert not any(t in feed.text for t in ("GOOG", "lots", "qty", "edit-pass")) and f["book"][0]["ndx"] > 3 * f["book"][0]["spx"]

    # hand-entered readings: edit access only, validated, clearable
    put = lambda body: client.put("/api/barometer/manual", json=body)
    assert put({"aaii": 51}).status_code == 403
    client.post("/login", data={"password": "edit-pass"})
    assert put({"aaii": 140}).status_code == 400 and put({"putCall": "high"}).status_code == 400
    b2 = put({"aaii": 51, "putCall": "1.15"}).json()
    by = {s["key"]: s for s in b2["signals"]}
    assert by["aaii"]["score"] == 1 and by["putCall"]["score"] == 1 and b2["coverage"] == 90 and b2["score"] > b["score"]
    assert b2["manual"]["aaii"]["value"] == 51 and b2["manual"]["aaii"]["date"] and len(b2["history"]) == 1
    assert put({"aaii": ""}).json()["coverage"] == 84
    assert put({"aaiiBulls": 48}).json()["top"]["coverage"] == 94       # bulls and put/call now count on the top side

    # one alert when the hypothetical stance changes from the previous session's
    sent = []
    monkeypatch.setattr(client.app.state.push, "send", lambda title, body, tag: sent.append((title, body, tag)))
    now = client.get("/api/barometer").json()
    other = next(x for x in now["stances"] if x["name"] != now["stance"]["name"] and x["exposure"])
    spx_days = sorted(eng._spx_closes())
    eng.store.put("baro:hist", {"v": eng.HIST_V, "items": [{"d": spx_days[-2], "score": 1, "zone": "Too early", "cov": 90, "stance": other["name"], "exp": other["exposure"]}]})
    eng.barometer_tick()
    eng.barometer_tick()
    assert len(sent) == 1 and now["stance"]["name"] in sent[0][0] and other["name"] in sent[0][1]
    assert sent[0][2] == f'baro-{days[-1]}-{now["stance"]["name"]}'
    assert [h["d"] for h in eng.store.get("baro:hist")["items"]] == [spx_days[-2], days[-1]]
    # the paper portfolio earned the index's move times the earlier exposure
    bk, px = client.get("/api/barometer").json()["book"], eng._spx_closes()
    move = px[days[-1]] / px[spx_days[-2]] - 1
    assert bk["since"] == spx_days[-2] and bk["sessions"] == 1 and abs(bk["value"] - 1000 * (1 + other["exposure"] * move)) < 0.011
    assert abs(bk["bench"] - 1000 * (1 + move)) < 0.011 and bk["right"] + bk["wrong"] == 1 and bk["changes"] == 1
    ndx, nq = client.get("/api/barometer").json()["books"][1], eng._index_closes("NDX")
    nmove = nq[days[-1]] / nq[spx_days[-2]] - 1
    assert ndx["code"] == "NDX" and ndx["sessions"] == 1 and abs(ndx["value"] - 1000 * (1 + other["exposure"] * nmove)) < 0.011
    assert abs(ndx["bench"] - 1000 * (1 + nmove)) < 0.011 and nq[days[-1]] > 3 * px[days[-1]]      # its own index level, not the S&P's
    st = client.get("/api/state").json()
    assert not any(e.get("kind") == "barometer" for e in st["alertEvents"])
    page = client.get("/").text
    assert 'data-tab="barometer"' in page and 'id="tab-barometer"' in page


def test_barometer_reads_every_input_at_its_own_close(client, monkeypatch):
    """No input may run ahead of the close being scored, a reading whose inputs lag is provisional,
    and a reading is settled once: never rewritten with a later session's data."""
    from app import barometer as bm
    eng, fake = client.engine, client.fake
    eng.breadth_pause = 0
    fake.members = [f"B{i:02d}" for i in range(60)]
    days = [r[0] for r in fake._rows("SPY")]
    eng.market = {"VIX": {d: 36.0 if i == len(days) - 12 else 21.0 for i, d in enumerate(days)},
                  "UST2": {d: 4.6 for d in days}, "HY": {d: 3.5 for d in days}, "VIX3M": {d: 23.0 for d in days}}
    async def feeds():
        for s in eng.etfs() + ["KBE", "SOXX"]:
            await eng._ensure_history(s)
        for code in ("SPX", "NDX"):
            await eng._fresh("idx", code, 0, eng._load_index)
        for code in eng.market:
            await eng._fresh("fs", code, 0, eng._load_market)
    asyncio.run(feeds())
    asyncio.run(eng.breadth_pass())
    asof, prev, later = days[-1], days[-2], "2999-01-04"
    sig = lambda b: {x["key"]: (x["score"], x["reading"]) for x in b["signals"] + b["top"]["signals"]}
    base = eng._barometer_at()
    # in a selloff the reading also needs the similar-situations outlook: until its backdrop loads, the signs stand in provisionally
    wait = [{"key": "cx", "name": "the similar-situations outlook", "through": None}] if base["side"] == "bottom" else []
    assert base["asOf"] == asof and base["pending"] == wait and not any("through" in x for x in base["signals"])

    # a later session's data, already in the store, never reaches this close's reading
    vix, br = eng.store.get("fs:VIX")["c"], eng.store.get("baro:breadth")
    eng.store.put("fs:VIX", {"c": {**vix, later: 99.0}})
    eng.store.put("baro:breadth", {**br, "end": asof, "dates": br["dates"][1:], **{f: br[f][1:] for f in ("above50", "lows", "upvol")}})
    want = eng._barometer_at()
    eng.store.put("baro:breadth", {**br, "end": later, "dates": br["dates"][1:] + [later],
                                   "above50": br["above50"][1:] + [0.0], "lows": br["lows"][1:] + [90.0], "upvol": br["upvol"][1:] + [99.0]})
    for etf in ("KBE", "SOXX"):
        h = eng.store.get(f"hist:{etf}")
        eng.store.put(f"hist:{etf}", {**h, "rows": h["rows"] + [[later, 1, 1, 1, 1]]})
    got = eng._barometer_at()
    assert sig(got) == sig(want) and got["bull"] == want["bull"] and got["pending"] == wait and sig(got)["vixSpike"] == sig(base)["vixSpike"]
    eng.store.put("baro:breadth", br)

    # similar situations: the same cut inputs, matched against the library of past closes
    an = client.get("/api/barometer/feed").json()["analogs"]
    assert an["asOf"] == asof and an["n"] == 25 and [h["sessions"] for h in an["horizons"]] == [5, 20, 60] and an["provisional"] is False
    assert len(an["cases"]) == 25 and all(c["d"] < asof and c["f60"] is not None for c in an["cases"]) and an["library"]["to"] < asof
    assert all(h["worst"] <= h["low"] <= h["median"] <= h["high"] <= h["best"] and 0 <= h["up"] <= 100 for h in an["horizons"])
    assert an["now"]["vix"] == 21.0 and "not as a forecast" in an["skill"] and an == eng.barometer()["analogs"]
    assert an["context"] is False and an["measures"] == 15                      # no backdrop series loaded yet: the market measures alone
    months = [f"{y}-{m:02d}-01" for y in (2024, 2025, 2026) for m in range(1, 13)]
    for code, c in (("FF", {d: 4.0 for d in days}), ("T10", {d: 4.5 for d in days}), ("T3M", {d: 4.2 for d in days}),
                    ("CPI", {d: 300.0 + i for i, d in enumerate(months)}), ("UNEMP", {d: 4.1 for d in months})):
        eng.store.put(f"cx:{code}", {"c": {**c, later: 9.9}})
    full = eng.barometer_analogs()
    assert full["context"] is True and full["measures"] == 21 and full["now"]["fed"] == 4.0 and full["now"]["fed6"] == 0 and full["now"]["curve"] == 0.3
    assert full["now"]["jobless"] == 4.1 and 3 < full["now"]["inflation"] < 5 and all("episode" in c and "inflation" in c for c in full["cases"])
    # with the backdrop in, a selloff's reading is the average of the signs and the similar-situations outlook
    assert "mean60" not in full and 0 <= full["score"] <= 100 and full["episodes"] == [e for e in full["episodes"] if e["news"] and e["closes"] > 0]
    mixed = eng._barometer_at()
    if mixed["side"] == "bottom":
        assert mixed["outlook"] == full["score"] and mixed["signsScore"] == base["bull"] and mixed["bull"] == int((base["bull"] + full["score"]) / 2 + 0.5)
        assert "averages the signs" in mixed["regime"] and client.get("/api/barometer/feed").json()["blend"] == {"signs": base["bull"], "outlook": full["score"], "reading": mixed["bull"]}
    else:
        assert mixed["outlook"] is None and mixed["bull"] == base["bull"]
    assert mixed["pending"] == []
    base = mixed

    # the note on what is driving the market: written once per close by the language model, checked before it is kept
    from app import social as so
    assert eng.note_due() is False and full["note"] is None                      # no model key configured
    eng.social = so.Social("", "llm-key")
    asked = []
    async def fake_note(key, model, today, episodes):
        asked.append((key, episodes))
        return so.parse_note('{"drivers": "The Fed raised rates on December 9 and inflation held at 3.7% in November. <b>AI</b> financing worries hit chip makers https://x.test/a", '
                             '"alike": [{"episode": "EP", "why": "Rates were rising then too."}, {"episode": "Not on the list", "why": "x"}], "unlike": []}'.replace("EP", episodes[0][0]), [n for n, _ in episodes])
    monkeypatch.setattr(so, "market_note", fake_note)
    assert eng.note_due() is True
    note = asyncio.run(eng.note_pass())
    assert asked[0][0] == "llm-key" and asked[0][1] == [(e["name"], e["news"]) for e in full["episodes"]] and eng.note_due() is False
    assert note["d"] == asof and "<b>" not in note["drivers"] and "https://" not in note["drivers"] and [x["episode"] for x in note["alike"]] == [full["episodes"][0]["name"]]
    assert eng.barometer_analogs()["note"]["drivers"] == note["drivers"] and client.get("/api/barometer/feed").json()["analogs"]["note"]["d"] == asof
    with pytest.raises(so.SocialError):
        so.parse_note('{"drivers": "too short"}', [])
    with pytest.raises(so.SocialError):
        so.parse_note("no json here", [])
    eng.social = None

    # an input that has not reached the close: the signs that read it and the reading are provisional
    eng.store.put("fs:VIX", {"c": {d: v for d, v in vix.items() if d < asof}})
    late = eng.barometer_tick()
    assert eng.barometer_analogs()["provisional"] is True and eng.barometer_analogs()["waiting"] == ["the VIX"]
    by = {x["key"]: x for x in late["signals"] + late["top"]["signals"]}
    assert late["pending"] == [{"key": "VIX", "name": "the VIX", "through": prev}]
    assert by["vixSpike"]["through"] == prev and by["vixSpike"]["detail"] == f"Now 21.0. Provisional: data through {prev}." and by["lowVol"]["through"] == prev
    assert "through" not in by["washout"] and "through" not in by["ust2"] and "Provisional: the VIX is not in for this close yet" in late["stance"]["why"]
    assert eng._baro_hist()[-1]["d"] == asof and eng._baro_hist()[-1]["prov"] is True
    feed = client.get("/api/barometer/feed").json()
    assert feed["pending"][0]["through"] == prev and "Provisional" in feed["summary"][0]["why"]
    # the late value arrives: the same close is scored again and is final
    eng.store.put("fs:VIX", {"c": vix})
    final = eng.barometer_tick()
    assert final["pending"] == [] and "prov" not in eng._baro_hist()[-1] and eng._baro_hist()[-1]["score"] == base["bull"]

    # an earlier close left provisional is settled from data up to that close; a final one is never touched
    was = eng._barometer_at(prev)
    assert was["asOf"] == prev and was["pending"] == []
    eng.store.put("baro:hist", {"v": eng.HIST_V, "items": [
        {"d": days[-3], "score": 1, "zone": "Too early", "cov": 90, "side": "bottom", "stance": "Neutral", "exp": 0.0},
        {"d": prev, "score": 2, "zone": "Too early", "cov": 90, "side": "bottom", "stance": "Neutral", "exp": 0.0, "prov": True}]})
    eng.barometer_tick()
    h = {x["d"]: x for x in eng._baro_hist()}
    assert h[days[-3]]["score"] == 1 and h[prev]["score"] == was["bull"] and "prov" not in h[prev] and list(h) == [days[-3], prev, asof]
    assert h[prev]["stance"] in ("Neutral", "Conservative long", "Aggressive long") and h[prev]["exp"] in (0.0, 0.25, 0.5, 0.75, 1.0)
    # still waiting, but SETTLE_AFTER sessions on: closed as it stands
    eng.store.put("fs:VIX", {"c": {d: v for d, v in vix.items() if d < days[-5]}})
    eng.store.put("baro:hist", {"v": eng.HIST_V, "items": [{**h[days[-3]], "d": days[-4], "prov": True}, {**h[days[-3]], "d": prev, "prov": True}]})
    eng.barometer_tick()
    h = {x["d"]: x for x in eng._baro_hist()}
    assert "prov" not in h[days[-4]] and h[prev]["prov"] is True and h[asof]["prov"] is True
    eng.store.put("fs:VIX", {"c": vix})

    # a history kept by the build that mixed dates is scored again in place, once
    eng.store.put("baro:hist", {"v": eng.HIST_RESCORE, "items": [
        {"d": prev, "score": 99, "zone": "Confirmed", "cov": 100, "side": "bottom", "stance": "Aggressive long", "exp": 1.0}]})
    assert eng._baro_hist() == []
    eng.barometer_tick()
    kept = eng.store.get("baro:hist")
    assert kept["v"] == eng.HIST_V and [x["d"] for x in kept["items"]] == [prev, asof]
    assert kept["items"][0]["score"] == was["bull"] and kept["items"][0]["cov"] == was["bullCoverage"] and "prov" not in kept["items"][0]

    # FRED two sessions behind (a Monday): the sessions in between come from the ETF's closes, not only the latest
    eng.barometer_tick()
    whole, idx = eng._spx_closes(), eng.store.get("idx:SPX")
    eng.store.put("idx:SPX", {**idx, "c": {d: v for d, v in idx["c"].items() if d < prev}})
    short = eng._spx_closes()
    assert max(idx["c"]) >= prev and sorted(short) == sorted(whole) and abs(short[prev] / whole[prev] - 1) < 0.02
    eng.store.put("idx:SPX", idx)
    # the index series steps back a session: the reading already on record for the later close is not erased
    before = eng._baro_hist()
    assert [x["d"] for x in before][-2:] == [prev, asof]
    real = eng._index_closes
    monkeypatch.setattr(eng, "_index_closes", lambda code: {d: v for d, v in real(code).items() if d <= prev})
    assert eng.barometer_tick()["asOf"] == prev and eng._baro_hist() == before
    monkeypatch.setattr(eng, "_index_closes", real)
    # a session missing inside the history is scored from data up to its close and put back
    eng.store.put("baro:hist", {"v": eng.HIST_V, "items": [{**before[-1], "d": days[-3]}, before[-1]]})
    eng.barometer_tick()
    back = {x["d"]: x for x in eng._baro_hist()}
    assert list(back) == [days[-3], prev, asof] and back[prev]["score"] == was["bull"] and "prov" not in back[prev]
    assert back[prev]["stance"] and not any("gap" in x or "drop" in x for x in back.values())

    # every sign's score is kept per close, so each sign can be checked against what the index did next
    eng.store.put("baro:signs", {"items": []})
    eng.store.put("fs:VIX", {"c": {d: v for d, v in vix.items() if d < asof}})
    eng.barometer_tick()                                                         # provisional: the VIX is a session behind
    log = eng.store.get("baro:signs")["items"]
    assert log[-1]["d"] == asof and log[-1]["prov"] is True and log[-1]["p"] == log[-1]["s"] and len(log[-1]["s"]) == 27
    eng.store.put("fs:VIX", {"c": vix})
    eng.barometer_tick()                                                         # final: the first provisional scores stay beside it
    log = eng.store.get("baro:signs")["items"]
    assert "prov" not in log[-1] and len(log[-1]["p"]) == 27 and log[-1]["reading"] == eng._baro_hist()[-1]["score"] and [x["d"] for x in log] == sorted(x["d"] for x in log)
    eng.store.put("baro:signs", {"items": [{**log[-1], "d": d} for d in days[-30:-25]] + log[-1:]})
    rec = eng.sign_record()
    px = eng._spx_closes()
    want = round(sum((px[days[days.index(d) + 5]] / px[d] - 1) * 100 for d in days[-30:-25]) / 5, 2)
    assert rec["closes"] == 6 and rec["since"] == days[-30] and rec["all"]["f5"] == {"n": 5, "avg": want} and rec["all"]["f20"]["n"] == 5
    assert len(rec["signs"]) == 27 and rec["provisional"]["closes"] == 6 and rec["provisional"]["signsChanged"] >= 0
    one = next(x for x in rec["signs"] if x["key"] == "vixSpike")
    assert one["side"] == "bottom" and sum(v["closes"] for v in one["levels"].values()) == 6 and sum(v["f5"]["n"] for v in one["levels"].values()) == 5
    assert client.get("/api/barometer/feed").json()["signRecord"]["closes"] == 6
    eng.store.put("baro:signs", {"items": []})

    # halves round up
    total = lambda a, b: bm._total({"x": {"score": 1}, "y": {"score": 0}}, (("x", "g", "n", a), ("y", "g", "n", b)), {"x": "", "y": ""})[0]
    assert total(1, 199) == 1 and total(93, 107) == 47 and total(91, 109) == 46 and total(1, 1) == 50


def test_economic_series_from_alpha_vantage():
    """The backdrop's second source: the same series by date, the last three years, blanks left out."""
    from app.av import ECONOMIC, parse_economic
    rows = [{"date": f"{2020 + m // 12}-{m % 12 + 1:02d}-01", "value": "." if m == 40 else str(100 + m)} for m in range(72)]
    got = parse_economic({"name": "x", "data": rows[::-1]})
    assert list(got) == sorted(got) and min(got) == "2022-12-01" and max(got) == "2025-12-01" and "2023-05-01" not in got and got["2025-12-01"] == 171.0
    with pytest.raises(AVError):
        parse_economic({"data": rows[:5]})
    assert set(ECONOMIC) == {"FF", "T10", "T3M", "CPI", "UNEMP"}


def test_analogs(tmp_path):
    """Similar situations: the fifteen measures, the library, and the choice of the nearest earlier closes."""
    import csv, datetime as dt, math
    from app import analogs as an
    lib = an.library()
    assert len(lib["d"]) > 4500 and lib["d"] == sorted(lib["d"]) and lib["d"][0] == "2007-12-04" and len(lib["x"][0]) == 21 and len(lib["shown"]["ffl"]) == len(lib["d"])
    assert all(math.isfinite(v) for r in lib["x"] for v in r) and all(abs(sum(c) / len(c)) < 1e-6 for c in zip(*lib["z"]))
    assert [i for i, v in enumerate(lib["out"][60]) if v is None] == list(range(len(lib["d"]) - 59, len(lib["d"])))      # only the latest closes have no outcome yet
    days = [(dt.date(2020, 1, 1) + dt.timedelta(days=i)).isoformat() for i in range(300)]
    spx = {d: 100.0 + i for i, d in enumerate(days)}
    flat = lambda v: {d: v for d in days}
    br = {"above50": [40.0] * 60, "lows": [1.0] * 60, "upvol": [None] * 15 + [50.0] * 45}
    f = an.features(spx, flat(20.0), flat(25.0), flat(4.0), br, {"Banks": [10.0] * 30, "Semiconductors": [10.0] * 19 + [11.0]})
    assert set(f) == set(an.FEATURES) and f["dd"] == 0 and abs(f["low"] - (399 / 340 - 1)) < 1e-12 and abs(f["r5"] - (399 / 394 - 1)) < 1e-12
    assert f["vpk"] == 1 and f["vts"] == 0.8 and f["y2"] == 0 and f["a50"] == 40 and abs(f["uv"] - 50) < 1e-9 and f["rsi"] == 100
    assert abs(f["vix"] - math.log(20)) < 1e-12 and abs(f["nl"] - math.log(2)) < 1e-12 and abs(f["ld"] - (11 / 10.05 - 1) / 2) < 1e-12
    assert an.features({d: spx[d] for d in days[:200]}, flat(20.0), flat(25.0), flat(4.0), br, {"Banks": [1.0] * 30, "Semiconductors": [1.0] * 30}) is None
    assert an.features(spx, flat(20.0), {}, flat(4.0), br, {"Banks": [1.0] * 30, "Semiconductors": [1.0] * 30}) is None
    # a small library: row i sits at distance |i - 100| from the query in the first measure
    path = tmp_path / "lib.csv"
    with path.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["d", *an.FEATURES, *an.CONTEXT, "f5", "f20", "f60", "ffl", "une"])
        for i in range(260):
            w.writerow([f"d{i:03d}", i, *[0] * 14, 260 - i, *[0] * 5, 1, i % 7 - 3, "" if i >= 200 else i - 100, 2.5, 4.0])
    small = an.library(path)
    got = an.nearest({**{k: 0 for k in an.FEATURES}, "dd": 100}, "d230", small, k=5, gap=10)
    assert [c["d"] for c in got["cases"]] == ["d080", "d090", "d100", "d110", "d120"] and got["n"] == 5      # nearest first, then ten sessions apart
    h60 = got["horizons"][2]
    assert (h60["worst"], h60["low"], h60["median"], h60["high"], h60["best"], h60["up"]) == (-20, -10, 0, 10, 20, 40) and got["horizons"][0]["up"] == 100
    assert got["library"] == {"from": "d000", "to": "d169", "closes": 170}
    assert got["context"] is False and got["measures"] == 15 and got["skill"] == an.SKILL_MARKET and got["cases"][0]["fed"] == 2.5
    # with a backdrop the economy counts too: here the first backdrop measure pulls the match towards later rows
    env = {**{k: 0 for k in an.CONTEXT}, "ff6": 260 - 130, "ffl": 3.0, "une": 4.1}
    both = an.nearest({**{k: 0 for k in an.FEATURES}, "dd": 100}, "d230", small, k=5, gap=10, backdrop=env)
    assert [c["d"] for c in both["cases"]] == ["d095", "d105", "d115", "d125", "d135"] and both["context"] is True and both["measures"] == 21
    assert both["now"]["fed"] == 3.0 and both["now"]["fed6"] == 130 and both["now"]["jobless"] == 4.1 and both["skill"] == an.SKILL
    assert an.episode("2008-10-10") == "Global financial crisis" and an.episode("2020-03-23") == "Pandemic crash and rebound" and an.episode("2017-06-01") is None
    # the backdrop measures: a monthly figure counts only once published, and a missing month is filled between its neighbours
    sess = [(dt.date(2025, 1, 1) + dt.timedelta(days=i)).isoformat() for i in range(400)]
    daily = lambda a, b: {d: (a if i < 300 else b) for i, d in enumerate(sess)}
    mon = [f"{2023 + (m // 12)}-{m % 12 + 1:02d}-01" for m in range(38)]
    cpi = {d: 100.0 * 1.002 ** i for i, d in enumerate(mon)}
    un = {d: 4.0 + (0.5 if d == "2025-12-01" else 0) for d in mon}
    del cpi["2025-06-01"]
    cx = an.context({"FF": daily(4.0, 4.5), "T10": daily(4.2, 4.6), "T3M": daily(4.1, 4.3), "CPI": cpi, "UNEMP": un}, sess)
    assert cx["ff6"] == 0.5 and abs(cx["crv"] - 0.3) < 1e-9 and abs(cx["t10"] - 0.4) < 1e-9 and cx["ffl"] == 4.5
    assert abs(cx["cpi"] - (1.002 ** 12 - 1) * 100) < 1e-3 and abs(cx["cpi6"]) < 1e-3
    assert cx["une"] == 4.5 and cx["job"] == 0.5                      # sess ends 2026-02-04: December's figure is out, January's is not
    assert an.context({"FF": daily(4.0, 4.5), "T10": daily(4.2, 4.6), "T3M": {}, "CPI": cpi, "UNEMP": un}, sess) is None
    assert an.context({"FF": daily(4.0, 4.5), "T10": daily(4.2, 4.6), "T3M": daily(4.1, 4.3), "CPI": cpi, "UNEMP": un}, sess[:100]) is None
    # the outlook as a score: where a mean outcome ranks among the outlooks recorded for earlier closes
    assert an.rank(-99.0, "2026-12-01") == 0 and an.rank(99.0, "2026-12-01") == 100 and an.rank(1.0, "2009-06-01") is None
    assert 0 <= an.stored("2026-12-16") <= 100 and an.stored("2008-01-02") is None and an.stored("1999-01-01") is None
    assert both["mean60"] == sum(c["f60"] for c in both["cases"]) / 5 and both["episodes"] == []
    early = an.nearest({**{k: 0 for k in an.FEATURES}, "dd": 100}, "d150", small, k=5, gap=10)      # only closes whose 60 sessions had ended by then
    assert max(c["d"] for c in early["cases"]) <= "d089" and an.nearest({k: 0 for k in an.FEATURES}, "d065", small) is None


def test_social_sentiment_index(client):
    """Our own X index: cleaning, tallying, label parsing, the daily pass and the run-now endpoint."""
    import asyncio
    from app import social as so

    word = lambda i: "w" + "".join(chr(97 + (i // 26 ** k) % 26) for k in range(3))          # a different word per post: templates that differ only by a number count once
    posts = ([{"id": i, "author_id": f"a{i}", "w": 2, "text": f"{word(i)} says stocks are going much higher from here, buying"} for i in range(40)]
             + [{"id": 100 + i, "author_id": f"b{i}", "w": 8, "text": f"{word(i + 50)} says this market is about to crash hard, shorting it"} for i in range(20)]
             + [{"id": 0, "author_id": "dup", "w": 3, "text": "The very same post returned again by a later take of the sample"}]
             + [{"id": 200 + i, "author_id": "spam", "text": "JOIN my trading group for free signals today!! https://t.co/x"} for i in range(5)]
             + [{"id": 300, "author_id": "c", "text": "too short"}]
             + [{"id": 400 + i, "author_id": "busy", "text": f"{word(i + 90)} is another different long thought about the market"} for i in range(5)]
             + [{"id": 500 + i, "author_id": f"p{i}", "text": f"$AB{i} $CD{i} If you hold any of these you should pay attention to him; I made ${i}0,000 with @x{i}"} for i in range(6)])
    kept = so.clean(posts)
    assert len(kept) == 40 + 20 + 1 + 2 + 1                # each spam template collapses to one, short dropped, two per author
    assert not any(w in " ".join(so.QUERIES).lower() for w in (" spy", " qqq", "crash", "rally")) and "$SPY" in so.QUERIES[0]   # tickers only as cashtags; no mood words
    assert so.tally(["B"] * 40 + ["S"] * 20 + ["N"] * 3) == {"n": 63, "bull": 40, "bear": 20, "neither": 3, "panic": 0, "euphoric": 0, "index": 33, "v": so.VERSION}
    ext = so.tally(["P"] * 30 + ["S"] * 20 + ["B"] * 5 + ["E"] * 5 + ["N"] * 40)           # the extremes count toward their side
    assert (ext["bear"], ext["bull"], ext["panic"], ext["euphoric"], ext["index"]) == (50, 10, 30, 5, -67)
    assert all(len(q) <= 512 for q in so.QUERIES) and not any(w in so.TOPICS.lower() for w in ("crash", "rally", "bull", "bear"))
    assert so.tally(["B"] * 10 + ["S"] * 5 + ["N"] * 50)["index"] is None          # too few took a side
    assert so.parse_labels('Here: ["B", "s", "x", "N", "p", "E"]', 6) == ["B", "S", "N", "N", "P", "E"]
    assert so.parse_labels(["B", "S", "N"], 3) == ["B", "S", "N"]                  # the tool's answer arrives as a list
    numbered = [{"n": i, "label": "B"} for i in range(1, 51)] + [{"n": 51, "label": "S"}]      # one entry too many: ignored
    assert so.parse_labels(numbered, 50) == ["B"] * 50
    assert so.parse_labels([{"n": i, "label": "E"} for i in range(1, 50)], 50) == ["E"] * 49 + ["N"]   # one missing: neither
    with pytest.raises(so.SocialError):
        so.parse_labels([{"n": i, "label": "B"} for i in range(1, 30)], 50)
    assert so.parse_labels('Post [1] is spam. Labels: ["B","N"]', 2) == ["B", "N"]
    with pytest.raises(so.SocialError):
        so.parse_labels('["B","S"]', 3)
    sm = so.summary([{"d": "2026-12-04", "index": 90, "v": 1}]             # an older method's session is not counted
                    + [{"d": f"2026-12-{d:02d}", "index": v, "v": so.VERSION} for d, v in ((7, 10), (8, None), (9, -30), (10, -50))])
    assert sm["sessions"] == 3 and sm["avg5"] == -23 and sm["needed"] == 40 and sm["scored"] is False and len(sm["history"]) == 4

    class Fake(so.Social):
        calls = 0
        async def posts(self, day):
            Fake.calls += 1
            return posts
        async def classify(self, kept):
            return ["B" if "higher" in p["text"] else "S" if "crash" in p["text"] else "N" for p in kept]

    eng = client.engine
    assert client.get("/api/barometer").status_code == 401
    client.post("/login", data={"password": "edit-pass"})
    off = client.get("/api/barometer").json()["social"]
    assert off["configured"] is False and off["sessions"] == 0 and off["latest"] is None and not eng.social_due()
    assert client.post("/api/barometer/social/run").status_code == 502         # no keys: nothing is sampled
    eng.social = Fake("x-token", "llm-key")
    assert eng.social_due()
    b = client.post("/api/barometer/social/run").json()
    row = b["social"]["latest"]
    assert row == {"d": row["d"], "fetched": 78, "n": 64, "bull": 40, "bear": 20, "neither": 4, "panic": 0, "euphoric": 0,
                   "index": 33, "v": so.VERSION, "am": 100, "pm": -100, "takes": 10, "model": so.MODEL}       # bullish morning, bearish afternoon
    assert so.SAMPLE == 500 and len(so.WINDOWS) == 10 and so.SAMPLE // len(so.WINDOWS) == 50
    assert b["social"]["sessions"] == 1 and b["social"]["configured"] and not eng.social_due() and Fake.calls == 1
    assert len(b["signals"]) == 15 and len(b["top"]["signals"]) == 12          # shown, not scored
    # the headline is the extremes: panic and euphoria as shares of the posts that took a side
    assert so.shares({"bull": 20, "bear": 60, "panic": 24, "euphoric": 4}) == {"panic": 30, "euphoria": 5}
    assert so.shares({"bull": 5, "bear": 5, "panic": 5, "euphoric": 0}) == {"panic": None, "euphoria": None} and so.shares(None)["panic"] is None
    assert b["social"]["extremes"] == {"panic": 0, "euphoria": 0} and b["social"]["panic5"] == 0
    # fear and greed attention: shares of market posts, each against the average of the earlier days
    rows = [{"d": f"2026-12-{d:02d}", "fear": 100, "greed": 300, "base": 10000} for d in range(1, 8)] + [{"d": "2026-12-08", "fear": 450, "greed": 150, "base": 15000}]
    av = so.attention_view(rows)
    assert av["days"] == 8 and av["latest"]["d"] == "2026-12-08" and av["latest"]["posts"] == 15000
    assert av["latest"]["fear"] == {"share": 3.0, "avg": 1.0, "times": 3.0} and av["latest"]["greed"] == {"share": 1.0, "avg": 3.0, "times": 0.33}
    assert so.attention_view([]) == {"latest": None, "days": 0, "history": []} and so.attention_view(rows[:1])["latest"]["fear"]["times"] is None
    assert av["latest"]["actions"] == [] and set(so.ATTENTION) == {"fear", "greed", "base", "capitulation", "dip", "hedging", "excess"}
    acted = [{**r, "capitulation": 10, "dip": 20, "hedging": 5, "excess": 0} for r in rows[:7]] + [{**rows[7], "capitulation": 60, "dip": 15, "hedging": 15, "excess": 0}]
    act = {a["key"]: a for a in so.attention_view(acted)["latest"]["actions"]}
    assert act["capitulation"] == {"key": "capitulation", "name": "Capitulation", "eg": "sold everything, I'm out", "per1000": 4.0, "avg": 1.0, "times": 4.0, "posts": 60}
    assert act["dip"]["times"] == 0.5 and act["excess"]["times"] is None and so.attention_view(acted)["history"][-1]["capitulation"] == 4.0
    assert all(len(q) <= 512 for q in so.ATTENTION.values())
    # the same count by the hour: New York session hours, against the usual for each hour
    hrs = {}
    for dday, bump in (("2026-12-07", 1), ("2026-12-08", 1), ("2026-12-09", 1)):
        for h in range(0, 24):
            n = 1000 + (4000 if dday == "2026-12-09" and h == 19 else 0)             # 19:00 UTC is 2 pm in New York in December
            hrs[f"{dday}T{h:02d}:00:00Z"] = n
    hv = so.hours_view(hrs)
    assert hv["d"] == "2026-12-09" and hv["days"] == 3 and hv["posts"] == 12000 and hv["times"] == 1.5 and len(hv["hours"]) == 8
    assert hv["peak"] == {"hour": "2 pm", "posts": 5000, "times": 5.0} and hv["hot"] == {"hour": "2 pm", "times": 5.0} and hv["surge"] == {"hour": "2 pm", "change": 400}
    assert so.hours_view({}) is None and so.hours_view({"2026-12-09T15:00:00Z": 5}) is None
    # how loud the crowd is: weekdays only, against its own average, with the change and whether it is speeding up
    wk = [{"d": d, "fear": 1, "greed": 1, "base": n} for d, n in (("2026-12-01", 50000), ("2026-12-02", 50000), ("2026-12-03", 50000), ("2026-12-04", 50000),
          ("2026-12-05", 9000), ("2026-12-06", 9000), ("2026-12-07", 50000), ("2026-12-08", 60000), ("2026-12-09", 90000))]
    vv = so.volume_view(wk, -45)
    assert vv["d"] == "2026-12-09" and vv["weekdays"] == 7 and vv["avg"] == 51667 and vv["times"] == 1.74          # the weekend is left out
    assert vv["change"] == 50.0 and vv["accel"] == 30.0 and vv["mood"].startswith("Loud and bearish") and len(vv["history"]) == 7
    assert so.volume_view(wk, 40)["mood"].startswith("Loud and bullish") and so.volume_view(wk, None)["mood"] == "Loud, with no clear lean"
    assert so.volume_view(wk[:-2] + [{"d": "2026-12-08", "fear": 1, "greed": 1, "base": 30000}], 0)["mood"] == "Quiet: apathy"
    assert so.volume_view(wk[:3], 0)["mood"] == "Too little history to judge" and so.volume_view([]) is None
    async def counts():
        return rows
    async def by_hour():
        return hrs
    eng.social.attention, eng.social.hourly = counts, by_hour
    assert eng.attention_due() and asyncio.run(eng.attention_pass()) == 8 and eng.feed_status()["attn"] == "ok"
    assert client.get("/api/barometer").json()["social"]["attention"]["latest"]["fear"]["times"] == 3.0
    assert client.get("/api/barometer").json()["social"]["hours"]["peak"]["hour"] == "2 pm" and not eng.attention_due()
    stored = json.dumps(eng.store.get("soc:hist"))
    assert "x-token" not in stored and "llm-key" not in stored and "crash" not in stored    # counts only
    assert eng.feed_status()["soc"] == "ok"
    view = TestClient(client.app, follow_redirects=False)
    view.post("/login", data={"password": "view-pass"})
    assert view.post("/api/barometer/social/run").status_code == 403


def test_put_call_feed(client):
    """SPY put/call from the data feed, ranked against its own past year; the hand-entered reading is the fallback."""
    import asyncio
    import datetime as dt
    from app import barometer as b
    days = [(dt.date(2026, 1, 1) + dt.timedelta(days=i)).isoformat() for i in range(200)]
    calm = {d: 1.0 + 0.01 * (i % 5) for i, d in enumerate(days)}
    assert b.put_call({d: 1.0 for d in days[:50]}, days[49]) is None and b.put_call(calm, "2027-03-01") is None    # too short; stale
    fear = {**calm, **{d: 1.6 for d in days[-5:]}}
    hi = b.put_call(fear, days[-1])
    assert hi["value"] == 1.6 and hi["pct"] == 100 and "higher than 100% of the past year" in hi["reading"]
    lo = b.put_call({**calm, **{d: 0.7 for d in days[-5:]}}, days[-1])
    assert lo["pct"] == 0
    r = b.score(None, None, None, None, None, None, {"putCall": {"value": 0.5, "date": days[-1]}}, None, days[-1], fear)
    by = {x["key"]: x for x in r["signals"]}
    top = {x["key"]: x for x in r["top"]["signals"]}
    assert by["putCall"]["score"] == 1 and top["putCallLow"]["score"] == 0 and "SPY" in by["putCall"]["detail"]     # the feed wins over the typed value
    r2 = b.score(None, None, None, None, None, None, {"putCall": {"value": 0.5, "date": days[-1]}}, None, days[-1], None)
    assert {x["key"]: x for x in r2["top"]["signals"]}["putCallLow"]["score"] == 1                                # no feed: the typed value is used

    eng = client.engine
    eng.breadth_pause = 0
    asyncio.run(eng._fresh("idx", "SPX", 0, eng._load_index))
    missing = eng.pc_missing()
    assert missing and missing == sorted(missing, reverse=True) and len(missing) <= eng.PC_KEEP
    got = asyncio.run(eng.pc_pass())
    assert got == len(missing) and not eng.pc_missing() and eng.feed_status()["pc"] == "ok"
    assert set(eng.pc_series()) == set(missing) and all(1.0 <= v <= 1.6 for v in eng.pc_series().values())
    assert asyncio.run(eng.pc_pass()) == 0                                         # nothing left to load


def test_aaii_survey_is_read_automatically(client, monkeypatch):
    import asyncio
    from app import social as so
    ok = so.parse_aaii('Here it is: {"week_ending": "2026-12-09", "bullish": 41.5, "neutral": 22.7, "bearish": 35.8}', "2026-12-15")
    assert ok == {"week": "2026-12-09", "bullish": 41.5, "bearish": 35.8, "neutral": 22.7}
    for bad in ('nothing found', '{"week_ending": "2026-10-01", "bullish": 40, "neutral": 25, "bearish": 35}',        # stale week
                '{"week_ending": "2026-12-09", "bullish": 60, "neutral": 30, "bearish": 35}',                           # does not add to 100
                '{"week_ending": "2026-12-20", "bullish": 40, "neutral": 25, "bearish": 35}'):                          # in the future
        with pytest.raises(so.SocialError):
            so.parse_aaii(bad, "2026-12-15")

    eng = client.engine
    assert not eng.aaii_due()                                   # no language-model key: nothing is looked up
    eng.social = so.Social("", "llm-key")
    assert eng.aaii_due()
    today = eng_today = __import__("app.engine", fromlist=["now_ny"]).now_ny().date()
    week = (today - __import__("datetime").timedelta(days=3)).isoformat()
    async def fake(key, model, day):
        return {"week": week, "bullish": 41.5, "bearish": 52.0, "neutral": 6.5}
    monkeypatch.setattr(so, "aaii_lookup", fake)
    asyncio.run(eng.aaii_pass())
    m = eng.barometer_manual()
    assert m["aaii"] == {"value": 52.0, "date": week, "auto": True} and m["aaiiBulls"]["value"] == 41.5 and not eng.aaii_due()
    client.post("/login", data={"password": "view-pass"})
    b = client.get("/api/barometer").json()
    row = next(x for x in b["signals"] if x["key"] == "aaii")
    assert row["score"] == 1 and row["reading"] == "52.0% bears" and "read automatically" in row["detail"] and eng.feed_status()["aaii"] == "ok"


def test_eps_normalisation_takes_out_revaluation_gains():
    """Alphabet, 2026 Q2: a ~$98bn revaluation gain lifted GAAP net income to $112bn
    against ~$41bn of operating income.  The adjusted EPS drops back toward the
    operating run-rate; a quarter with ordinary non-operating income is left alone,
    and a pass-through structure (net income a small share of pre-tax) is skipped."""
    from app import normalize
    usual = [{"fiscal": f"2024-{m:02d}-30", "oi": 30e9, "pbt": 33e9, "tax": 5e9, "ni": 28e9} for m in (12, 9, 6, 3)]
    income = [{"fiscal": "2026-06-30", "oi": 40.77e9, "pbt": 138.75e9, "tax": 26.56e9, "ni": 112.19e9},
              {"fiscal": "2026-03-31", "oi": 39.7e9, "pbt": 42.7e9, "tax": 7.5e9, "ni": 35.2e9}] + usual
    hist = [{"fiscal": "2026-06-30", "eps": 9.20, "est": 2.90, "surp": 217.2},
            {"fiscal": "2026-03-31", "eps": 2.90, "est": 2.80, "surp": 3.6}]
    out = normalize.adjusted(hist, income)
    q2, q1 = out
    assert 2.5 < q2["epsAdj"] < 3.5 and q2["excl"] > 5 and -20 < q2["surpAdj"] < 20
    assert "epsAdj" not in q1
    # pass-through: most pre-tax income belongs to non-controlling interests
    ibkr = [{"fiscal": "2026-06-30", "oi": 2.55e9, "pbt": 1.46e9, "tax": 0.1e9, "ni": 0.31e9}] + usual
    assert "epsAdj" not in normalize.adjusted([{"fiscal": "2026-06-30", "eps": 0.6, "est": 0.55, "surp": 9}], ibkr)[0]
    # a quarter missing from the income statement passes through unchanged
    assert normalize.adjusted([{"fiscal": "2030-01-01", "eps": 1, "est": 1, "surp": 0}], income)[0] == {"fiscal": "2030-01-01", "eps": 1, "est": 1, "surp": 0}


def test_adjusted_trailing_pe_uses_adjusted_quarters():
    from app import normalize
    hist = [{"fiscal": "2026-09-30", "eps": 2.19, "epsAdj": 3.23}, {"fiscal": "2026-06-30", "eps": 9.21, "epsAdj": 2.92},
            {"fiscal": "2026-03-31", "eps": 5.15, "epsAdj": 2.84}, {"fiscal": "2025-12-31", "eps": 2.82}]
    pe = normalize.trailing_pe(hist, 300.0)
    assert pe["eps"] == 11.81 and pe["pe"] == round(300 / 11.81, 2) and pe["reported"] == round(300 / 19.37, 2)
    assert normalize.trailing_pe([{"eps": 1.0}] * 4, 50.0) is None          # nothing adjusted: the feed's P/E stands
    assert normalize.trailing_pe(hist[:3], 300.0) is None                   # fewer than four quarters


def test_quote_dated_before_the_market_day_shows_no_day_move(client):
    """A thinly traded stock whose quote is still dated an earlier session must not
    show that session's move as today's (NWBO showed Friday's +6.6% on Monday)."""
    client.post("/login", data={"password": "edit-pass"})
    held = sorted({l["ticker"] for l in client.get("/api/state").json()["lots"]})
    load(client.engine, held + client.engine.etfs())
    eng = client.engine
    q = dict(eng.store.get("quote:CEG"))
    eng.store.put("quote:CEG", {**q, "day": "2026-10-03", "prevClose": q["last"] / 1.066})
    st = client.get("/api/state").json()
    ceg = st["quotes"]["CEG"]
    assert ceg["stale"] == "2026-10-03" and ceg["prevClose"] == ceg["last"] and ceg["asOf"].startswith("2026-10-03")
    assert "CEG" not in st["live"] and "NVDA" in st["live"]
    nvda = st["quotes"]["NVDA"]
    assert "stale" not in nvda and nvda["prevClose"] != nvda["last"]


def test_mirror_sends_every_request_to_the_one_app(monkeypatch):
    """A second Railway address must not run a second copy: with MIRROR_OF set it only redirects."""
    monkeypatch.setenv("MIRROR_OF", "https://main.example.app/")
    app = create_app()                                # no store, no engine, no keys needed
    assert not hasattr(app.state, "engine")
    c = TestClient(app, follow_redirects=False)
    assert c.get("/healthz").json()["mirrorOf"] == "https://main.example.app" and c.get("/healthz").status_code == 200
    for path, to in (("/", "https://main.example.app/"), ("/barometer", "https://main.example.app/barometer"),
                     ("/api/barometer/feed?t=1", "https://main.example.app/api/barometer/feed?t=1")):
        r = c.get(path)
        assert r.status_code == 307 and r.headers["location"] == to and r.headers["cache-control"] == "no-store"
    assert c.post("/login", data={"password": "x"}).status_code == 307
    monkeypatch.setenv("MIRROR_OF", "main.example.app/path")
    with pytest.raises(RuntimeError):
        create_app()
