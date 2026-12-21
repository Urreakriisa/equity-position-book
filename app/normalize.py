"""Earnings per share with unusual non-operating gains and losses taken out.

Companies such as Alphabet carry large stakes in other companies at market value,
so a quarter's GAAP EPS can be doubled by a revaluation that has nothing to do
with the business and that analysts' estimates never include.  Alpha Vantage
only gives the reported figure, so the adjustment is made here from the income
statement:

    non-operating = income before tax - operating income     (the OI&E line)
    unusual       = non-operating - the company's usual non-operating income
                    (median of the previous eight quarters)
    adjusted EPS  = reported EPS x (net income - unusual x (1 - tax rate)) / net income

The adjustment is only applied when it is material (more than 5% of EPS), when
net income is a normal share of pre-tax income (so pass-through structures such
as IBKR, where most pre-tax income belongs to non-controlling interests, are left
alone), and when the quarter is not a loss.
"""
from __future__ import annotations

from statistics import median

MATERIAL = 0.05          # share of EPS below which the reported figure stands
MIN_HISTORY = 4          # quarters needed to know what "usual" non-operating income is


def _usual(quarters: list[dict], i: int) -> float | None:
    prev = [q["nonop"] for q in quarters[i + 1:i + 9] if q.get("nonop") is not None]
    return median(prev) if len(prev) >= MIN_HISTORY else None


def adjusted(hist: list[dict], income: list[dict]) -> list[dict]:
    """hist: parse_earnings rows (newest first); income: parse_income rows (newest first,
    fiscal/oi/pbt/tax/ni).  Returns hist with epsAdj/surpAdj/excl added where the
    quarter had an unusual non-operating gain or loss."""
    rows = [dict(q, nonop=(q["pbt"] - q["oi"]) if q.get("pbt") is not None and q.get("oi") is not None else None)
            for q in income]
    by_fiscal = {q["fiscal"]: (i, q) for i, q in enumerate(rows)}
    out = []
    for h in hist:
        h = dict(h)
        hit = by_fiscal.get(h.get("fiscal"))
        if hit and h.get("eps"):
            i, q = hit
            usual = _usual(rows, i)
            ni, pbt, tax = q.get("ni"), q.get("pbt"), q.get("tax")
            if (usual is not None and q["nonop"] is not None and ni and pbt and ni > 0 and pbt > 0
                    and 0.5 <= ni / pbt <= 1.0 and h["eps"] > 0):
                rate = min(max((tax or 0) / pbt, 0.0), 0.35)
                unusual = (q["nonop"] - usual) * (1 - rate)
                adj = h["eps"] * (ni - unusual) / ni
                if abs(adj - h["eps"]) >= MATERIAL * abs(h["eps"]):
                    h["epsAdj"] = round(adj, 2)
                    h["excl"] = round(h["eps"] - adj, 2)          # per-share amount taken out
                    if h.get("est"):
                        h["surpAdj"] = round((adj / h["est"] - 1) * 100, 2)
        out.append(h)
    return out
