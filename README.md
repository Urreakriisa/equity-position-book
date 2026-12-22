# Equity Position Book

A private portfolio dashboard in six tabs:

- **Overview:** summary strip (value, day and total P&L, the book against the
  S&P 500 today and year to date), a heat map of the holdings, upcoming earnings
  and the latest news.
- **Positions:** sortable positions table and a watchlist. Selecting any stock
  opens its detail: your lots, chart, valuation, earnings and estimates.
- **Chart:** candlesticks with 50 and 200-day averages and a chart-formation screen.
- **Performance:** time-weighted returns against the S&P 500, volatility, drawdown,
  beta and Sharpe ratio, sector weights, correlation between holdings, and
  attribution by position.
- **Research:** earnings dates and beat/miss history, valuation and fundamentals,
  consensus targets, and news grouped by holding with sentiment.
- **Ideas:** a ranked screen of S&P 500 and Nasdaq 100 members, where your own
  holdings rank in it, and rule-based add/drop suggestions.

- **Server:** Python (FastAPI). It polls Alpha Vantage in the background and
  keeps everything in a database, so every device sees the same prices.
- **Page:** one HTML file, no build step. It works on phone and desktop and can
  be added to the iPhone home screen.
- **Hosting:** Railway, deployed from this GitHub repository.

## Deploy on Railway

1. In Railway, choose **New Project → Deploy from GitHub repo** and pick this repository.
2. In the same project, add a database: **New → Database → PostgreSQL**.
3. Open the app service's **Variables** tab and add:

   | Variable | Value |
   |---|---|
   | `ALPHAVANTAGE_API_KEY` | your Alpha Vantage premium key |
   | `APP_PASSWORD` | the password for signing in (can edit positions) |
   | `SECRET_KEY` | any long random string |
   | `DATABASE_URL` | `${{Postgres.DATABASE_URL}}` (a reference to the database service) |
   | `VIEW_PASSWORD` | optional: a second password that can look but not edit |
   | `SEED_LOTS` | optional: starting positions as a JSON list, e.g. `[{"ticker":"NVDA","qty":10,"cost":240.5,"date":"2026-10-06"}]`. Read once, on the first start |
   | `AV_ENTITLEMENT` | optional: `delayed` (default), `realtime`, or `none` |
   | `QUOTE_INTERVAL` | optional: seconds between price refreshes, default `60` |

4. In **Settings → Networking**, click **Generate Domain**. That address is the app.
5. Keep the service at **one replica**: the price refresh runs inside the app.
6. Run the app as **one service only**. A second service has its own database and its own
   background fetching, so the two addresses drift apart. If a second address must keep
   working, set `MIRROR_OF` on that extra service to the main address
   (for example `https://name.up.railway.app`): it then loads no data and sends every
   request on to the main one.

The first start loads the positions in `SEED_LOTS` (if set) and then fetches quotes,
about three years of daily history, analyst targets and news. Allow two or three
minutes before every panel is filled.

## What the data is

- **Prices:** Alpha Vantage `GLOBAL_QUOTE`, every minute while the US market is
  open and every 15 minutes otherwise. With the `delayed` entitlement they are
  15 minutes behind.
- **History:** `TIME_SERIES_DAILY_ADJUSTED`, adjusted for splits but not dividends.
- **Targets, ratings, beta:** `OVERVIEW`, refreshed daily. Alpha Vantage gives the
  average analyst target and the rating split, not the low and high targets.
- **Indexes:** the S&P 500, Dow and Nasdaq Composite closes come from FRED
  (the St. Louis Fed's free data service, about a day behind). The app scales
  the tracking ETF's bars (SPY, DIA, ONEQ) to those closes, so charts and the
  tape show the index at its own level, with the ETF supplying the live move.
  The Russell 2000 is not on FRED and stays as IWM. Alpha Vantage index data
  needs a higher plan.
- **News:** `NEWS_SENTIMENT`, hourly, with each story's sentiment for the stock.
- **Earnings:** `EARNINGS_CALENDAR` (one call covers every stock, twice a day),
  `EARNINGS` for past results against estimates and `EARNINGS_ESTIMATES` for the
  full-year estimate and its revisions, daily for holdings and the watchlist.
- **Ideas screen:** the members come from `ETF_PROFILE` for SPY and QQQ. Once a
  week the app loads `OVERVIEW` and `EARNINGS_ESTIMATES` for each member, a few
  stocks at a time (about half an hour for the first pass), and ranks them on
  estimate revisions, valuation against growth, quality and momentum. If the
  estimates feed is not on the plan the rank uses the other three factors.

About 15 requests a minute are used for prices during market hours with ten
holdings; the weekly screen adds up to about 35 a minute while it runs. Set
`AV_RPM` (default 60) to the plan's limit.

`/healthz` reports each data feed as `ok`, `partial`, `failed` or `pending`
(no positions and no messages), which is the quickest way to see whether an
Alpha Vantage endpoint is missing from the plan.

## Market barometer (the Barometer tab)

The barometer is two-sided and gives one reading from 0 (bearish) to 100
(bullish) at each close.

- **During a selloff** (the S&P 500 at least 5% below its one-year high) it reads
  the *bottom signs*: fifteen signs that the selloff is ending, each scored met
  (1), partly (0.5) or not yet (0) and weighted. The reading is that score:
  under 35 "Too early", 35 to 64 "Forming", 65 or more "Confirmed".
- **Otherwise** it reads the *top signs*, the mirror image (low volatility,
  bullish surveys, narrowing breadth near the high, rising yields, widening
  credit, a 90% down-volume day, a broken trend, weak leaders, falling
  estimates). The reading is 100 minus the top score: 65 or more "No top
  signs", 35 to 64 "Top forming", under 35 "Top confirmed".

The side not being read is shown underneath for reference. The bottom signs:

| Group | Sign | Source |
| --- | --- | --- |
| Capitulation | Volatility spike; volatility divergence at a retest | VIX from FRED (`VIXCLS`), S&P 500 from FRED |
| Capitulation | AAII bearish % (and bullish %, for the top side), total put/call ratio | Typed in on the tab (no data feed); they count for 10 and 6 days |
| Internals | Breadth washout; new-lows divergence | Counted over the S&P 500's members |
| Rates and credit | Two-year Treasury yield; high-yield spread | FRED (`DGS2`, `BAMLH0A0HYM2`) |
| Confirmation | 90% up-volume day | Counted over the S&P 500's members, by dollar volume |
| Confirmation | Index trend (technical) | S&P 500 against its 20-day average, and whether that average is rising |
| Confirmation | Banks and semiconductors | KBE and SOXX against their 20-day averages |
| Confirmation | Earnings estimates | Share of screened companies whose current-year estimate rose in 30 days |

The exact thresholds are shown beside each sign and live in `app/barometer.py`.

- **Put/call ratio:** read automatically: SPY's put/call volume ratio for each
  session (`HISTORICAL_PUT_CALL_RATIO`), averaged over five sessions and ranked
  against the 5-session averages of the past year. Top tenth counts toward a
  low, bottom tenth toward a high. The first load fetches about 260 sessions;
  after that one call a day. The value runs a session behind. The hand-entered
  Cboe total is used only if this feed has too little history or is stale.
  `/healthz` reports it as `pc`.
- **AAII survey:** read automatically. Once a day, while the stored survey is
  more than six days old, the tracker asks the language model (Anthropic
  Messages API with its web search tool limited to aaii.com) for the latest
  weekly result, checks that the three shares add to 100 and that the week is
  current, and stores bears and bulls. It needs `ANTHROPIC_API_KEY`; a typed
  value still works as a correction. `/healthz` reports it as `aaii`.
- **Breadth data:** once a day after the close the app loads closes and volumes
  for every S&P 500 member (`TIME_SERIES_DAILY_ADJUSTED`): the whole history the
  first time (about ten minutes), then 100 sessions per stock, about 500
  requests a day. A stock whose closes were restated by a split is reloaded.
- **Timing:** every reading is end of day, and every input is cut to the close
  being scored, so data published later never reaches an earlier reading. The
  FRED series (VIX, 3-month VIX, two-year yield, credit spread) and the put/call
  ratio are published a session late. Until they reach the close, the reading
  is **provisional**: the signs that are waiting say "Provisional: data through
  …", and so does the stance. It is scored again from data up to that close as
  the late inputs arrive, becomes final when all are in (or three sessions on),
  and is never rewritten after that. The paper portfolios use the final reading.
  The feed lists what is still awaited in `pending` (empty when final).
- A score that lands on a half rounds up.
- **Context in the reading:** in a selloff the reading is the average of two
  scores from 0 to 100: the signs, and the similar-situations outlook, which
  ranks the mean 60-session outcome of the latest close's 25 analogs (matched
  on the market and the economic backdrop, below) against the outlook of every
  earlier close. Outside selloffs the signs stand alone. In a selloff, until
  the backdrop series have loaded the signs stand in and the reading is
  provisional. The backdrop comes from FRED, and from Alpha Vantage, which
  republishes the same series, when FRED cannot be reached. The feed gives the two parts in `blend`. Tested on
  2011-2026 against the signs alone: the correlation with the next 60 sessions
  in selloffs rose from 0.11 to 0.36 and the stance's return from 7.1% to 8.0%
  a year, but its worst drawdown deepened from 16% to 21%, because the outlook
  is usually favourable after a fall and keeps the stance invested more often.
- **What is driving the market now:** once per close the language model (the
  one that reads the AAII survey) searches the news and writes a short note: the
  events driving the market, and which of the analogs' episodes resemble today
  in cause and which do not. It is checked for shape, stripped of markup and
  links, shown with its date and labelled as machine-written. Each episode in
  the analog list carries a fixed summary of the main news of its time
  (`EPISODES` in `app/analogs.py`).
- **Similar situations:** a panel on the Barometer tab and the public page shows
  what the S&P 500 did over the next 5, 20 and 60 sessions after the 25 past
  closes most like the latest one: how many rose, the median, the middle half,
  and the worst and best cases, with each close's date, what was happening, the
  Fed's rate and inflation. A close is described by 21 measures. Fifteen are of
  the market: drawdown, distance from the 60-session low, 5/20/60-session
  returns, the VIX, its level against its 60-session peak and against the
  3-month VIX, RSI, stocks above their 50-day average, new lows, up-volume, the
  two-year yield against its 20-day average, the index against its 200-day
  average, and the bank and semiconductor ETFs against their 20-day averages.
  Six are of the backdrop, from FRED (`DFF`, `DGS10`, `DGS3MO`, `CPIAUCNS`,
  `UNRATE`): the federal funds rate against six months earlier, the 10-year
  yield less the 3-month, the 10-year yield against six months earlier,
  inflation over a year and its change in six months, and unemployment above
  its twelve-month low. A monthly figure counts only once it would have been
  published. Until the backdrop series load, the match uses the market measures
  alone. The library is `app/data/analogs.csv`: every close since December 2007,
  with breadth from a 250-stock sample of today's S&P 500 members and the index
  proxied by SPY. Analogs are at least ten sessions apart, and only closes whose
  60 sessions had already ended are used. It is not part of the score. Tested
  walk-forward on 2017-2026, the analogs' average outcome had a correlation
  with what followed of about 0.1 to 0.2 at 20 sessions and 0.2 to 0.45 at 60
  (market measures alone: 0.1 and 0.1 to 0.2), and none at one session; on
  2010-2016, with few years to match against, nothing at 60. So it is shown as
  a range, not a forecast. The library is a fixed file: it does not grow by
  itself, so rebuild it now and then to add recent closes. `/healthz` reports
  the backdrop series as `cx`.
- A sign with no data is left out and the reading is scored on the remaining
  weights; the tab says how much of the weight was scored.
- Every sign's score is kept for each close (`baro:signs`), with the first
  provisional scoring beside the final one. The public feed's `signRecord`
  shows, sign by sign, what the S&P 500 did over the next 5 and 20 sessions
  after closes where the sign was met, partly met or not met. It is there to
  test the signs and their weights as closes accumulate; a few dozen closes
  show nothing yet.
- One reading per session is kept for the history line. When the reading moves
  into a new zone, a push alert goes to every device with alerts enabled.
- **Hypothetical stance and paper portfolio:** never short. The stance is the
  share invested. *Near the highs* (the top signs are being read) it is 100%
  long while the S&P 500 is above its 200-day average and 50% below it; the
  top signs do not set it. *In a selloff* it is 100% long at a reading of 65 or
  more, 50% from 50 to 64 and in cash below 50, and a new band takes effect
  only after three consecutive closes in it. *After a low is confirmed* (65 or
  more for three closes in a selloff) the stance is held at 100% until the
  S&P 500 closes below the close where the low was confirmed, or the index is
  back within 5% of its high: the signs of a low fade as the market recovers,
  and without the hold that fading read as a reason to sell. Tested on every
  close from March 2008 to December 2026 (`tools/barometer_backtest.py`; no
  dividends, interest or costs; only the signs with a history): buy and hold
  returned 9.2% a year with a worst drawdown of 52%; the earlier rule (the
  average of a barometer leg and a 200-day leg) 8.8% and 24%; these rules
  11.4% and 24%. Since 2010 alone they returned 11.3% against buy and hold's
  11.6%, with a 24% drawdown against 34%. Most of the hold's gain came from
  two recoveries, 2009 and 2020, and about 35 variants were tried, so part of
  the result is luck; the confirmation count and the 65 threshold were left
  alone because their alternatives helped one half of the history and hurt
  the other. The stance is named Neutral (0%), Conservative long (up to 50%)
  or Aggressive long (above 50%). An earlier 18-year test found that shorting
  lost money in all sixteen variants tried and that daily switching
  whipsawed. Changing the rules bumps `Engine.HIST_V`; the readings on record
  are kept and their stances set again under the new rules, which
  restates the paper portfolios. A stance is taken only once
  60% of the active side's weights are measured. Two $1,000 paper portfolios, one in the S&P 500 and one in the
  Nasdaq-100, each earn their index's move each session times the exposure set
  at the previous close, and are shown against $1,000 held in that index, with the share of sessions in
  which a position paid. No costs, dividends or interest are counted. It is a
  test of the barometer, not advice. The push alert fires when the stance changes.
- `/healthz` reports the two feeds as `fs` (FRED market series) and `bd` (breadth).
- **Social sentiment index (X):** our own index, built once per session after
  the close. About 500 posts mentioning the market are sampled in ten
  takes of 50 from the open to just after the close, from X's recent-search
  API (pay-per-use, $0.005 a post, about $2.50 a session), de-duplicated, and classed bullish, bearish or neither by
  a language model (Anthropic Messages API) with five labels: panic, bearish,
  neither, bullish, euphoric. Index = 100 x (bullish - bearish) / (bullish +
  bearish), with the extremes counted on their side and also reported alone.
  The search words are topics only (never mood words such as "crash"), and
  posts with links are left out. Changing the query or labels bumps
  `social.VERSION`, which starts a new history. Only the counts are stored. It needs `X_BEARER_TOKEN`
  and `ANTHROPIC_API_KEY` in the Railway variables (`SOCIAL_MODEL` optionally
  names the classifier model) and stays off without them. It is shown on the
  tab but **not scored**: thresholds can only be set from its own history, so
  it collects 40 sessions first. `/healthz` reports it as `soc`.
- **Heads-up label:** beside the stance, "Trending towards a buy", "Trending
  towards a sell" or "No change in sight". It fires when a move to another
  band is part-way through its three-close confirmation, when the reading is
  within 8 points of the next band and on the right side of its 10-session
  average, or when the S&P 500 is within 2% of its 200-day average.
- **Trend chart:** the reading at each close for the last 30, 60 or 120
  sessions. Sessions before live tracking began are reconstructed from the
  stored series and drawn dashed; a reconstruction leaves out earnings
  estimates, the hand-entered surveys and breadth older than its 60-session
  record, and never feeds the paper portfolios.
- **Backtest:** what $1,000 following the stance would have become over the
  last 30, 60, 90 and 120 sessions on each index, against buy and hold. It uses
  the reconstructed readings, so it is approximate and built with hindsight;
  the live paper portfolios are the real test.
- **Public page:** `/barometer` shows the barometer alone with no sign-in, for
  sharing: the reading, both sets of signs, the hypothetical stance, the paper
  portfolios and the social index. It reads the public feed and shows nothing
  about positions.
- **Fear and greed attention (X):** once a day the tracker asks X's counts
  endpoint (three requests, about $0.015) how many posts used crash words, boom
  words, and any stock-market words on each of the last seven days. It shows
  each as a share of market posts and against the average of earlier days.
  The count of all market posts is also tracked as a volume measure:
  weekdays only, against its own average, with the change on the weekday
  before and whether that change is speeding up. Loud crowds go with panic or
  euphoria and quiet ones with apathy; the classified sentiment says which.
  The same count is also read by the hour (one more request): the busiest
  New York session hour, the sharpest hour-on-hour jump, and each hour against
  its usual level on earlier weekdays.
  Four more counts track first-person action phrases tied to a market word
  (capitulation, hedging, dip-buying, excess), per 1,000 market posts. They
  run beside the classified sample so the two can be compared.
  Unscored. The social panel's headline is now the share of panic and of
  euphoria among posts that took a side. `/healthz` reports it as `attn`.
- **Public feed:** `GET /api/barometer/feed` needs no sign-in and returns the
  reading, every sign of both sides and the paper portfolios as three small
  tables, with check totals. It carries market data and the typed-in survey
  readings only, never positions. It exists so the barometer can be mirrored
  on another page.

## After-hours indexes (`/indexes`): switched off

This page is off unless the `INDEXES_PAGE` variable is set to `on`. While off,
`/indexes` and its endpoints answer 404, the link on the index tape is hidden,
and nothing is fetched for it; its code and stored readings stay in place.

When on, a second page, public (no password) and installable to the Home Screen as its
own app, shows the Dow,
S&P 500 and Nasdaq-100 in pre-market and after-hours trading. Alpha Vantage's
quotes stop at the close, so each index is rebuilt from its members' intraday
bars with extended hours (`TIME_SERIES_INTRADAY`, 5-minute, 15 minutes
delayed): each member's latest extended-hours price against its regular close,
weighted as the index is (market value from the ETF holdings list for the S&P
500 and Nasdaq-100, share price for the Dow), applied to the closing level.
In pre-market and after hours the Dow refreshes every minute (1-minute
bars), the Nasdaq-100 every three and the S&P 500 every ten, which together
use most of a 75-requests-a-minute key (set `AV_RPM=75`); overnight, every half
hour. The Nasdaq
Composite (about 3,000 members) is not rebuilt. `/healthz` reports the feed as
`xh`.

## How returns are measured

- A period that begins after the first purchase uses the book as it was built:
  each lot joins on its purchase date at its entry price, and money added does
  not count as return (time-weighted).
- A period that begins earlier is marked **backcast**: today's holdings at
  today's weights, rebalanced daily.
- Sold positions are not recorded and dividends are left out, for the book and
  for the S&P 500 (SPY) alike.

## Price alerts and notifications

Set alert levels under **Alerts** (a general level for holdings, one for
the watchlist, and per-stock overrides). When a stock's move for the day passes
its level, the app shows a banner and sends a web push to every device that has
tapped **Enable alerts**. The same window sets how many days before an earnings
report to be alerted (3 by default, 0 for none); each report alerts once.

- Push is ported from Tlalocai (Estacion Virreyes): a VAPID key pair created on
  first use, one subscription per device, delivery in a background thread, dead
  endpoints pruned. Here the key pair and subscriptions live in the database,
  not on a volume, and this app has its own key pair.
- iPhone and iPad: add the app to the Home Screen first (iOS 16.4 or later),
  open it from there, then tap **Enable alerts**.
- `VAPID_SUBJECT` (optional) overrides the contact address sent to push
  services. By default it is the app's own Railway address.

## Run it on your own computer

```
pip install -r requirements.txt
cp .env.example .env        # fill in the key and a password
set -a; . ./.env; set +a
uvicorn app.server:app --reload
```

Without `DATABASE_URL` it stores data in a local `portfolio.db` file. To try it
with made-up market data and no key, run the `tests/run_local.py` module
(password `local`). `pytest` runs the tests.

## Security notes

- Everything except the sign-in page and `/healthz` needs the password. The
  after-hours index page (`/indexes` and its two read-only endpoints, which
  carry no portfolio data) is public when it is switched on.
- The Alpha Vantage key lives only in Railway's variables. It is never sent to
  the browser or written to logs.
- No positions or keys are stored in this repository. Positions live in the
  database; enter them in the app or pass them once through `SEED_LOTS`.
