"""
valuation_models — pure valuation maths (no network, no files)
==============================================================

SUMMARY
-------
The calculations behind fair value, intrinsic value and forward P/E, kept free of
I/O so they can be unit-tested and shared. Used by forensic_accounting.py (per
stock report) and valuation_screen.py (holdings-wide sheet).

MODELS
------
* ``dcf_value``        3-stage free-cash-flow DCF: 5 years at ``high_growth``, 5
                       years fading linearly to ``terminal_growth``, then a
                       Gordon terminal value. Identical to the maths that lived
                       inline in forensic_accounting.dcf_valuation.
* ``dcf_sensitivity``  Re-values over a WACC x terminal-growth grid so a result
                       is a RANGE, not a point. Cells where WACC - g < 3% are
                       dropped: the terminal value explodes there and says nothing.
* ``implied_growth``   Reverse DCF: the stage-1 growth the market price implies.
* ``pb_roe_value``     Justified P/B = (ROE - g) / (CoE - g), times book value per
                       share. For banks, NBFCs and insurers, where free cash flow
                       is not meaningful because lending/float is the business.
                       Asset managers, exchanges and brokers stay on the DCF.
* ``graham_number``    sqrt(22.5 x EPS x BVPS).
* ``fcf_is_volatile``  True when a free-cash-flow series has a year <= 0 or a
                       best/worst ratio above 5; caps DCF confidence at medium.
* ``historical_pe_points``  Split-safe P/E at each financial-year end (market cap /
                       net income), the base of the historical P/E band.
* ``forward_eps``      MODEL estimate of next-12-month EPS = trailing EPS x
                       (1 + g), with g the LOWER of the growth candidates supplied
                       and clamped to [-20%, +25%]. It is not consensus and must
                       be labelled as a model estimate wherever it is shown.

ASSUMPTIONS (module constants, unchanged from the original inline code)
------------------------------------------------------------------------
Risk-free 7% (India 10Y G-Sec), equity risk premium 6%, terminal growth 5%
(India nominal GDP), WACC floor 8%. They are inputs of a model, not facts.
"""
from __future__ import annotations

import math
from typing import Dict, Iterable, List, Optional

RISK_FREE = 0.07
EQUITY_RISK_PREMIUM = 0.06
TERMINAL_GROWTH = 0.05
WACC_FLOOR = 0.08
MIN_COE = 0.10                  # P/B-ROE cost-of-equity floor: Yahoo betas of 0.1-0.3 for banks give CoE ~8%, which inflates fair P/B
HIGH_GROWTH_MIN = 0.05
HIGH_GROWTH_MAX = 0.35
MIN_WACC_SPREAD = 0.03          # WACC - terminal growth below this is not meaningful
FWD_EPS_GROWTH_MIN = -0.20
FWD_EPS_GROWTH_MAX = 0.25

_LENDER_WORDS = ("banks", "bank", "credit services", "consumer finance", "specialized finance",
                 "home financing", "mortgage", "insurance", "nbfc", "thrift")
# Asset-light financials have real free cash flow; they stay on the DCF.
_ASSET_LIGHT_WORDS = ("investment banking", "brokerage", "broker", "asset management",
                      "exchange", "capital markets", "ratings", "data")


def _ok(x) -> bool:
    return x is not None and isinstance(x, (int, float)) and not math.isnan(x) and not math.isinf(x)


def cost_of_equity(beta: Optional[float], risk_free: float = RISK_FREE,
                   erp: float = EQUITY_RISK_PREMIUM) -> float:
    """CAPM cost of equity; a missing or zero beta is treated as 1.0."""
    b = beta if _ok(beta) and beta else 1.0
    return risk_free + b * erp


def blended_wacc(coe: float, equity_value: float, total_debt: float,
                 cost_of_debt: float, tax_rate: float,
                 floor: float = WACC_FLOOR) -> float:
    """Capital-structure weighted cost of capital, never below ``floor``."""
    total = equity_value + total_debt
    we = equity_value / total if total and total == total else 0.8
    wd = total_debt / total if total and total == total else 0.2
    return max(we * coe + wd * cost_of_debt * (1 - tax_rate), floor)


def dcf_value(fcf0: float, high_growth: float, terminal_growth: float, wacc: float,
              total_debt: float, cash: float, shares: float) -> Dict[str, float]:
    """3-stage DCF. Returns PVs, enterprise value, equity value, per-share value."""
    if wacc <= terminal_growth:
        raise ValueError("wacc must exceed terminal growth")
    cf = fcf0
    pv1 = 0.0
    for yr in range(1, 6):
        cf *= (1 + high_growth)
        pv1 += cf / (1 + wacc) ** yr
    pv2 = 0.0
    for yr in range(6, 11):
        fade = high_growth - (high_growth - terminal_growth) * ((yr - 5) / 5)
        cf *= (1 + fade)
        pv2 += cf / (1 + wacc) ** yr
    terminal_value = cf * (1 + terminal_growth) / (wacc - terminal_growth)
    pv_terminal = terminal_value / (1 + wacc) ** 10
    ev = pv1 + pv2 + pv_terminal
    equity = ev - total_debt + cash
    return {"pv_stage1": pv1, "pv_stage2": pv2, "pv_terminal": pv_terminal,
            "ev": ev, "equity_value": equity,
            "per_share": equity / shares if shares and shares > 0 else 0.0}


def dcf_sensitivity(fcf0: float, high_growth: float, terminal_growth: float, wacc: float,
                    total_debt: float, cash: float, shares: float,
                    wacc_steps: Iterable[float] = (-0.01, 0.0, 0.01),
                    g_steps: Iterable[float] = (-0.02, -0.01, 0.0)) -> Dict[str, object]:
    """Per-share value over a WACC x terminal-growth grid (invalid cells skipped)."""
    cells: List[Dict[str, float]] = []
    for dw in wacc_steps:
        for dg in g_steps:
            w, g = wacc + dw, terminal_growth + dg
            if w - g < MIN_WACC_SPREAD:
                continue
            v = dcf_value(fcf0, high_growth, g, w, total_debt, cash, shares)["per_share"]
            cells.append({"wacc": w, "terminal_growth": g, "per_share": v})
    vals = [c["per_share"] for c in cells]
    return {"cells": cells, "low": min(vals) if vals else None,
            "high": max(vals) if vals else None}


def implied_growth(market_ev: float, fcf0: float, wacc: float, terminal_growth: float,
                   lo: float = -0.10, hi: float = 0.60, iterations: int = 50) -> float:
    """Stage-1 growth at which the DCF enterprise value equals ``market_ev``."""
    for _ in range(iterations):
        mid = (lo + hi) / 2
        cf, pv_sum = fcf0, 0.0
        for yr in range(1, 11):
            growth = mid - (mid - terminal_growth) * max(0, (yr - 5)) / 5 if yr > 5 else mid
            cf *= (1 + growth)
            pv_sum += cf / (1 + wacc) ** yr
        pv_sum += cf * (1 + terminal_growth) / (wacc - terminal_growth) / (1 + wacc) ** 10
        if pv_sum < market_ev:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def value_plausible(fair: float, price: float, bound: float = 5.0) -> bool:
    """False when a model value is more than ``bound`` x away from the market price
    (either way). A DCF of Rs. 0.22 against a Rs. 94 stock means the inputs (usually
    debt against thin cash flow) broke the model, not that the stock is worth 0.22."""
    if not (_ok(fair) and _ok(price)) or fair <= 0 or price <= 0:
        return False
    return price / bound <= fair <= price * bound


def fcf_is_volatile(fcf: Iterable[float], ratio: float = 5.0) -> bool:
    """True when a DCF's cash-flow base is unstable: any year <= 0 in the window, or
    the biggest positive year is more than ``ratio`` x the smallest. A DCF grown from
    such a series (BSE: 2589, 261, 2513, -281 Cr) cannot be called high confidence."""
    vals = [f for f in fcf if _ok(f)]
    if not vals:
        return False
    if min(vals) <= 0:
        return True
    return max(vals) / min(vals) > ratio


def graham_number(eps: float, bvps: float) -> float:
    """sqrt(22.5 * EPS * BVPS); 0 when either input is not positive."""
    return (22.5 * eps * bvps) ** 0.5 if _ok(eps) and _ok(bvps) and eps > 0 and bvps > 0 else 0.0


def justified_pb(roe: float, coe: float, growth: float) -> Optional[float]:
    """(ROE - g) / (CoE - g), floored at 0; None when CoE - g is under 2%."""
    if coe - growth < 0.02:
        return None
    return max((roe - growth) / (coe - growth), 0.0)


def pb_roe_value(bvps: float, roe: float, coe: float,
                 growth: float = TERMINAL_GROWTH) -> Dict[str, Optional[float]]:
    """Fair value per share from book value and sustainable ROE, plus a CoE +/-1% range."""
    out: Dict[str, Optional[float]] = {"justified_pb": None, "fair_value": None,
                                       "low": None, "high": None}
    if not (_ok(bvps) and bvps > 0 and _ok(roe) and roe > 0):
        return out
    base = justified_pb(roe, coe, growth)
    if base is None:
        return out
    out["justified_pb"] = base
    out["fair_value"] = base * bvps
    cells = [justified_pb(roe, coe + d, growth) for d in (-0.01, 0.01)]
    cells = [c * bvps for c in cells if c is not None]
    if cells:
        out["low"], out["high"] = min(cells + [out["fair_value"]]), max(cells + [out["fair_value"]])
    return out


def forward_eps(trailing_eps: float, growth_candidates: Iterable[Optional[float]],
                lo: float = FWD_EPS_GROWTH_MIN, hi: float = FWD_EPS_GROWTH_MAX
                ) -> Optional[Dict[str, float]]:
    """MODEL next-12-month EPS: trailing EPS x (1 + g), g = lowest candidate, clamped.

    Returns None when EPS is not positive or no candidate is usable.
    """
    if not (_ok(trailing_eps) and trailing_eps > 0):
        return None
    cands = [g for g in growth_candidates if _ok(g)]
    if not cands:
        return None
    g = min(max(min(cands), lo), hi)
    return {"growth": g, "eps": trailing_eps * (1 + g)}


def is_financial(sector: Optional[str], industry: Optional[str] = None) -> bool:
    """True for banks, NBFCs, housing and consumer lenders and insurers.

    These are valued on P/B-ROE because lending or float IS the business and free
    cash flow is meaningless. Asset managers, exchanges, brokers and ratings firms
    are asset-light and stay on the DCF. A bare "Financial Services" or
    "Diversified Financials" label is ambiguous and returns False.
    """
    text = ("%s %s" % (sector or "", industry or "")).lower()
    if any(w in text for w in _ASSET_LIGHT_WORDS):
        return False
    return any(w in text for w in _LENDER_WORDS)


def historical_pe_points(fy_dates, net_income, shares, close, splits,
                         tolerance: float = 0.25) -> List[Dict[str, float]]:
    """Financial-year-end P/E points, safe against stock splits and bonus issues.

    ``fy_dates`` / ``net_income`` / ``shares`` are aligned lists, newest first
    (rupees, share counts). ``close`` is a split-ADJUSTED daily close (Series) and
    ``splits`` a Series of split ratios (2.0 = 2-for-1) indexed by date.

    P/E_t = market cap_t / net income_t, where market cap_t = adjusted close_t x
    the share count in TODAY's units. Vendors restate old share counts for some
    splits and not others, so each year's count is tried both ways (as given, and
    multiplied by the splits since that year-end) and the one closest to the most
    recent count is kept; a year where neither lands within ``tolerance`` is
    skipped rather than guessed.
    """
    import pandas as pd

    valid = [i for i, s in enumerate(shares) if _ok(s) and s > 0]
    if not valid or close is None or len(close) == 0:
        return []
    i0 = valid[0]
    ref_date, ref_shares = pd.Timestamp(fy_dates[i0]), float(shares[i0])
    spl = splits[splits > 0] if splits is not None else pd.Series(dtype=float)

    def prod_between(lo, hi):
        sel = spl[(spl.index > lo) & (spl.index <= hi)] if len(spl) else spl
        out = 1.0
        for v in sel:
            out *= float(v)
        return out

    after_ref = prod_between(ref_date, pd.Timestamp.max)
    points: List[Dict[str, float]] = []
    for i, d in enumerate(fy_dates):
        ni, sh = net_income[i], shares[i]
        if not (_ok(ni) and ni > 0 and _ok(sh) and sh > 0):
            continue
        t = pd.Timestamp(d)
        factor = 1.0 if i == i0 else prod_between(t, ref_date)
        as_given, scaled = float(sh), float(sh) * factor
        norm = min((as_given, scaled), key=lambda c: abs(c / ref_shares - 1))
        if abs(norm / ref_shares - 1) > tolerance:
            continue
        px = close[close.index <= t]
        if len(px) == 0:
            continue
        price = float(px.iloc[-1])
        mcap = price * norm * after_ref
        points.append({"date": t, "pe": mcap / float(ni), "price": price,
                       "shares": norm * after_ref})
    return points
