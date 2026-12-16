"""
valuation_inputs — valuation inputs for one NSE/BSE symbol, with provenance
===========================================================================

SUMMARY
-------
Collects what valuation_models needs (price, share count, EPS, book value, beta,
free-cash-flow / net-income / equity history, debt and cash) and records WHERE
each number came from, so a thin or substituted input is visible, never silent.

SOURCE ORDER
------------
* Tickertape (no login): ``fetch_info`` for price, market cap, EPS, BVPS, ROE, beta
  and ISIN; ``fetch_statements`` for 2-5 years of FCF, net income, equity, debt,
  cash and share count. Resolved by EXACT ticker (see tickertape_client).
* Screener.in (login, via forensic_accounting): deeper history, used only when
  Tickertape has fewer than 3 years of free cash flow. It carries no cash row and
  no share count, so those stay from Tickertape.
* Yahoo: forward P/E, forward EPS and the analyst count (consensus), plus sector
  and industry. Tried as SYMBOL.NS, SYMBOL-SM.NS, SYMBOL.BO only, and accepted
  only if its price agrees with Tickertape's (see ``validate_yf_candidate``).
* Beta, if no source has it: computed from the local OHLCV cache, 2 years of
  weekly returns against ^CRSLDX (Nifty 500), flagged "computed".

THE WRONG-COMPANY GUARD
-----------------------
Yahoo's fuzzy search once mapped AERON (Aeron Composite) to HAL.NS (Hindustan
Aeronautics). ``validate_yf_candidate`` rejects a Yahoo match whose price differs
from Tickertape's by more than 12% and whose name shares no word with it.

EPS BASIS
---------
Tickertape's ``eps`` is the last financial-year EPS; its ``ttmPe`` is a true
trailing P/E. When ``ttmPe`` exists the trailing EPS is price / ttmPe, otherwise
the FY EPS is used and ``sources['eps']`` says so.
"""
from __future__ import annotations

import gzip
import os
import re
import warnings
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import pandas as pd

import tickertape_client as tt
import valuation_models as vm

PRICE_TOLERANCE = 0.12
BETA_BENCH = "^CRSLDX"
BETA_MIN_WEEKS = 52
BETA_MAX_FLAT_SHARE = 0.40
_NAME_STOP = {"ltd", "limited", "pvt", "private", "india", "indian", "industries", "the", "and",
              "co", "corp", "corporation", "company", "of", "enterprises", "sme"}


@dataclass
class ValuationInputs:
    symbol: str
    name: str = ""
    isin: str = ""
    sector: str = ""
    industry: str = ""
    is_financial: bool = False
    price: Optional[float] = None
    shares: Optional[float] = None
    market_cap: Optional[float] = None          # rupees
    eps_ttm: Optional[float] = None
    bvps: Optional[float] = None
    beta: Optional[float] = None
    roe_pct: Optional[float] = None             # latest
    roe_avg_pct: Optional[float] = None         # mean of up to 3 years
    total_debt: Optional[float] = None          # rupees
    cash: Optional[float] = None                # rupees
    fcf: List[float] = field(default_factory=list)          # newest first, rupees
    net_income: List[float] = field(default_factory=list)   # newest first, rupees
    equity: List[float] = field(default_factory=list)       # newest first, rupees
    trailing_pe: Optional[float] = None
    yahoo_symbol: str = ""
    yahoo_forward_pe: Optional[float] = None
    yahoo_forward_eps: Optional[float] = None
    analysts: int = 0
    basis: str = ""                              # consolidated / standalone
    sources: Dict[str, str] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)


# ── wrong-company guard ─────────────────────────────────────────────────────
def _name_tokens(name: str) -> set:
    return {t for t in re.findall(r"[a-z0-9]+", str(name or "").lower())
            if len(t) >= 4 and t not in _NAME_STOP}


def _yf_price(info: dict) -> Optional[float]:
    for k in ("currentPrice", "regularMarketPrice", "previousClose"):
        v = (info or {}).get(k)
        if isinstance(v, (int, float)) and v > 0:
            return float(v)
    return None


def validate_yf_candidate(symbol: str, yf_symbol: str, yf_info: dict,
                          tt_info: Optional[dict] = None) -> Tuple[bool, str]:
    """Is ``yf_symbol`` the same company as ``symbol``? Checked against Tickertape.

    Accepts when there is nothing to compare (no Tickertape record or no Yahoo
    price), when prices agree within PRICE_TOLERANCE, or when the company names
    share a word. Rejects only when both price AND name disagree.
    """
    if tt_info is None:
        tt_info = tt.fetch_info(tt.resolve_sid(symbol))
    ref_price, y_price = (tt_info or {}).get("price"), _yf_price(yf_info)
    if not ref_price or not y_price:
        return True, "nothing to compare"
    if abs(y_price / ref_price - 1) <= PRICE_TOLERANCE:
        return True, "price agrees"
    y_name = (yf_info or {}).get("longName") or (yf_info or {}).get("shortName") or ""
    if _name_tokens(y_name) & _name_tokens((tt_info or {}).get("name")):
        return True, "name agrees (price differs)"
    return False, "%s: price %.2f vs Tickertape %.2f and name %r differs" % (
        yf_symbol, y_price, ref_price, y_name)


# ── beta from the local OHLCV cache ─────────────────────────────────────────
def _read_close(ticker: str) -> Optional[pd.Series]:
    import ohlcv_cache
    path = ohlcv_cache._cache_file(ohlcv_cache._normalize_ticker(ticker), "1d")
    if not os.path.exists(path):
        return None
    try:
        with gzip.open(path, "rt") as fh:
            fh.readline()
            df = pd.read_csv(fh, index_col=0, parse_dates=[0])
        return df["Close"].dropna().sort_index()
    except Exception:
        return None


def compute_beta(symbol: str, years: int = 2) -> Optional[Tuple[float, int]]:
    """(beta, weeks) from weekly returns vs Nifty 500, or None if not reliable.

    Rejected when under BETA_MIN_WEEKS paired weeks or when more than
    BETA_MAX_FLAT_SHARE of the weeks show no price change (illiquid scrip: the
    zeros drag beta towards 0 and it would look like a defensive stock).
    """
    bench = _read_close(BETA_BENCH)
    stock = _read_close(symbol + ".NS")
    if stock is None:
        stock = _read_close(symbol + ".BO")
    if bench is None or stock is None:
        return None
    end = min(stock.index.max(), bench.index.max())
    start = end - pd.DateOffset(years=years)
    s = stock[(stock.index > start) & (stock.index <= end)].resample("W-FRI").last()
    b = bench[(bench.index > start) & (bench.index <= end)].resample("W-FRI").last()
    r = pd.concat([s.pct_change(), b.pct_change()], axis=1, keys=["s", "b"]).dropna()
    if len(r) < BETA_MIN_WEEKS or (r["s"] == 0).mean() > BETA_MAX_FLAT_SHARE:
        return None
    var = r["b"].var()
    if not var or var != var:
        return None
    return float(r["s"].cov(r["b"]) / var), int(len(r))


# ── statements ──────────────────────────────────────────────────────────────
def _series(records: list, name: str) -> List[float]:
    """Newest-first values of one Tickertape row, skipping periods without it."""
    out = [(r["date"], r["values"].get(name)) for r in records or []]
    return [v for _, v in sorted(out, reverse=True) if v is not None]


def _frame_series(df, row: str) -> List[float]:
    """Non-null values of one row of a yfinance-shaped frame, newest first.

    Relies on the frames' own column order (newest first, as every builder in
    forensic_accounting makes them): Screener frames mix Timestamp and text
    period labels, which cannot be sorted together.
    """
    if df is None or getattr(df, "empty", True) or row not in df.index:
        return []
    return [float(v) for v in df.loc[row].tolist() if pd.notna(v)]


def _roe_pct(net_income: List[float], equity: List[float], n: int = 3) -> List[float]:
    """ROE per year = net income / average of opening and closing equity."""
    out = []
    for i in range(min(n, len(net_income), len(equity) - 1)):
        avg = (equity[i] + equity[i + 1]) / 2
        if avg > 0:
            out.append(net_income[i] / avg * 100)
    if not out and net_income and equity and equity[0] > 0:
        out.append(net_income[0] / equity[0] * 100)
    return out


def fetch_inputs(symbol: str, use_screener: bool = True, use_yahoo: bool = True
                 ) -> ValuationInputs:
    """Gather every valuation input for ``symbol``; never raises on missing data."""
    sym = re.sub(r"(-SM|\.NS|\.BO)$", "", str(symbol).strip().upper())
    vi = ValuationInputs(symbol=sym)
    sid = tt.resolve_sid(sym)
    info = tt.fetch_info(sid) if sid else {}
    if not sid:
        vi.warnings.append("not on Tickertape")

    # Tickertape snapshot
    if info:
        vi.name, vi.isin, vi.sector = info.get("name") or "", info.get("isin") or "", info.get("sector") or ""
        vi.price, vi.bvps, vi.beta = info.get("price"), info.get("bvps"), info.get("beta")
        for k in ("price", "bvps", "beta"):
            if info.get(k):
                vi.sources[k] = "tickertape"
        if info.get("market_cap_cr"):
            vi.market_cap = info["market_cap_cr"] * 1e7
            vi.sources["market_cap"] = "tickertape"
        vi.roe_pct = info.get("roe_pct")
        if vi.price and info.get("ttm_pe") and info["ttm_pe"] > 0:
            vi.eps_ttm, vi.sources["eps"] = vi.price / info["ttm_pe"], "tickertape (price / TTM P/E)"
            vi.trailing_pe = info["ttm_pe"]
        elif info.get("eps"):
            vi.eps_ttm, vi.sources["eps"] = info["eps"], "tickertape (last FY EPS)"
            vi.trailing_pe = info.get("pe")

    # Statements: Tickertape first
    raw = tt.fetch_statements(sid) if sid else {}
    inc, bal, cfl = (raw.get("income_annual") or [], raw.get("balance_annual") or [],
                     raw.get("cashflow_annual") or [])
    vi.fcf = _series(cfl, "Free Cash Flow")
    vi.net_income = _series(inc, "Net Income")
    vi.equity = _series(bal, "Stockholders Equity")
    shares = _series(bal, "Ordinary Shares Number")
    debt, cash = _series(bal, "Total Debt"), _series(bal, "Cash Cash Equivalents And Short Term Investments")
    vi.total_debt = debt[0] if debt else None
    vi.cash = cash[0] if cash else None
    bases = {r.get("reporting") for r in inc if r.get("reporting")}
    vi.basis = bases.pop() if len(bases) == 1 else ("mixed" if bases else "")
    for k, v in (("fcf", vi.fcf), ("net_income", vi.net_income), ("equity", vi.equity)):
        if v:
            vi.sources[k] = "tickertape (%d yrs)" % len(v)
    if shares:
        vi.shares, vi.sources["shares"] = shares[0], "tickertape balance sheet"
    elif vi.market_cap and vi.price:
        vi.shares, vi.sources["shares"] = vi.market_cap / vi.price, "market cap / price"

    # Screener only when Tickertape history is thin
    if use_screener and len(vi.fcf) < 3:
        try:
            import contextlib, io
            import forensic_accounting as fa
            with contextlib.redirect_stdout(io.StringIO()):
                sc = fa.fetch_screener_financials(sym)
            sc_fcf = _frame_series(sc.get("cashflow_annual"), "Free Cash Flow")
            if len(sc_fcf) > len(vi.fcf):
                vi.fcf, vi.sources["fcf"] = sc_fcf, "screener (%d yrs, %s)" % (len(sc_fcf), sc.get("view", ""))
                sc_ni = _frame_series(sc.get("income_annual"), "Net Income")
                sc_eq = _frame_series(sc.get("balance_annual"), "Stockholders Equity")
                if sc_ni:
                    vi.net_income, vi.sources["net_income"] = sc_ni, "screener (%d yrs)" % len(sc_ni)
                if sc_eq:
                    vi.equity, vi.sources["equity"] = sc_eq, "screener (%d yrs)" % len(sc_eq)
                if vi.basis and sc.get("view") and sc["view"] != vi.basis:
                    vi.warnings.append("statement basis differs: tickertape %s, screener %s"
                                       % (vi.basis, sc["view"]))
        except Exception as e:
            vi.warnings.append("screener fallback failed: %s" % e)

    roes = _roe_pct(vi.net_income, vi.equity)
    if roes:
        vi.roe_avg_pct = sum(roes) / len(roes)

    # Yahoo: consensus forward P/E + sector, with the wrong-company guard
    if use_yahoo:
        _attach_yahoo(vi, info)

    # Beta fallback
    if not vi.beta:
        b = compute_beta(sym)
        if b:
            vi.beta, vi.sources["beta"] = b[0], "computed (%dw vs Nifty 500)" % b[1]
        else:
            vi.warnings.append("beta unavailable; model uses 1.0")

    if not vi.price:
        vi.warnings.append("no price")
    vi.is_financial = vm.is_financial(vi.sector, vi.industry)
    return vi


def _attach_yahoo(vi: ValuationInputs, tt_info: dict) -> None:
    import yfinance as yf
    for cand in (vi.symbol + ".NS", vi.symbol + "-SM.NS", vi.symbol + ".BO"):
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                yinfo = yf.Ticker(cand).info or {}
        except Exception:
            continue
        if not _yf_price(yinfo):
            continue
        ok, why = validate_yf_candidate(vi.symbol, cand, yinfo, tt_info)
        if not ok:
            vi.warnings.append("yahoo match rejected: " + why)
            continue
        vi.yahoo_symbol = cand
        vi.industry = yinfo.get("industry") or vi.industry
        if not vi.price:
            vi.price, vi.sources["price"] = _yf_price(yinfo), "yahoo"
        if not vi.beta and yinfo.get("beta"):
            vi.beta, vi.sources["beta"] = float(yinfo["beta"]), "yahoo"
        n = yinfo.get("numberOfAnalystOpinions")
        vi.analysts = int(n) if isinstance(n, (int, float)) and n == n else 0
        fp, fe = yinfo.get("forwardPE"), yinfo.get("forwardEps")
        vi.yahoo_forward_pe = float(fp) if isinstance(fp, (int, float)) and fp > 0 else None
        vi.yahoo_forward_eps = float(fe) if isinstance(fe, (int, float)) and fe > 0 else None
        return
