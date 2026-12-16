"""
valuation_screen.py — fair value, intrinsic value and forward P/E for every holding
====================================================================================

SUMMARY
-------
One row per held stock (Angel + Groww, via portfolio.holdings_loader): a fair /
intrinsic value, its range, margin of safety, a confidence grade and the forward
P/E with its source stated. Fast: uses valuation_inputs (Tickertape + a Yahoo
consensus lookup), not the full forensic PDF pipeline. The per-stock PDF in
forensic_accounting.py uses the same valuation_models maths on richer statements,
so the two can differ slightly (the PDF has interest cost, tax rate and 4+ years
of Yahoo statements; this sheet uses defaults for those).

METHOD PER STOCK
----------------
* Banks, NBFCs, insurers  -> P/B-ROE:  fair P/B = (ROE - g) / (CoE - g), times book
                             value per share. CoE = CAPM, floored at 10%.
* Everything else          -> 3-stage DCF on free cash flow, with a WACC +/-1% and
                             terminal-growth 3-5% range.
* Forward P/E              -> Yahoo consensus when 3+ analysts; "thin consensus" for
                             1-2; otherwise a MODEL estimate (trailing EPS x (1+g),
                             g clamped to -20%..+25%). The source column says which.

CONFIDENCE (DCF)
----------------
HIGH   : latest FCF used, 3+ positive FCF years, growth not capped, FCF stable
         (no year <= 0 and best year within 5x of the worst).
MEDIUM : latest FCF used but thin, volatile or growth capped.
LOW    : FCF substituted (latest year <= 0), shown for reference, verdict "Unreliable".
A stock with no usable fair value gets method "n/a" and the reason in Notes.

OUTPUT
------
run() -> {"sheets": {"Valuation": df, "Valuation Notes": df}}
CLI    python3 valuation_screen.py [--out valuation_screen.xlsx] [--only SYM1,SYM2]

SECTOR ROLL-UP
--------------
member_values(symbols) gives sector_breadth its per-stock inputs: fair/price ratio,
confidence and model profit growth, from Tickertape only (no Yahoo, no Screener),
cached 7 days in .cache/sector_member_valuation.json (failed fetches retried after 24h).

All inputs are public-source estimates; the model assumptions (risk-free 7%, ERP 6%,
terminal growth 5%) are in valuation_models.py. A model is not a price target.
"""
from __future__ import annotations

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, List, Optional

import pandas as pd

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import valuation_inputs as vin  # noqa: E402
import valuation_models as vm  # noqa: E402

DEFAULT_COST_OF_DEBT = 0.08
DEFAULT_TAX = 0.25


def _cagr(newest: float, oldest: float, years: int) -> Optional[float]:
    if newest and oldest and newest > 0 and oldest > 0 and years > 0:
        return (newest / oldest) ** (1.0 / years) - 1
    return None


def _verdict(mos: Optional[float], confidence: str) -> str:
    if mos is None:
        return "n/a"
    if confidence == "low":
        return "Unreliable (low confidence)"
    if mos > 20:
        return "Undervalued"
    if mos > -10:
        return "Fairly valued"
    return "Overvalued"


def _dcf(vi: vin.ValuationInputs) -> Dict[str, object]:
    """DCF for a non-financial; mirrors forensic_accounting.dcf_valuation."""
    fcf = vi.fcf
    if len(fcf) < 2:
        return {"note": "fewer than 2 years of free cash flow"}
    latest, basis = fcf[0], "latest annual FCF"
    if latest <= 0:
        pos = [f for f in fcf if f > 0]
        if not pos:
            return {"note": "no positive free cash flow year"}
        latest, basis = sum(pos) / len(pos), "average of positive years (latest FCF <= 0)"
    if not vi.price or not vi.shares:
        return {"note": "no price or share count"}

    from_fcf = len(fcf) >= 3 and fcf[0] > 0 and fcf[-1] > 0
    g = _cagr(fcf[0], fcf[-1], len(fcf) - 1) if from_fcf else None
    if g is None:
        ni = vi.net_income
        g = _cagr(ni[0], ni[min(3, len(ni) - 1)], min(3, len(ni) - 1)) if len(ni) >= 2 else None
        from_fcf = False
    if g is None:
        g = 0.10
    high = min(max(g, vm.HIGH_GROWTH_MIN), vm.HIGH_GROWTH_MAX)
    capped = high != g

    coe = vm.cost_of_equity(vi.beta)
    mcap = vi.market_cap or vi.price * vi.shares
    wacc = vm.blended_wacc(coe, mcap, vi.total_debt or 0.0, DEFAULT_COST_OF_DEBT, DEFAULT_TAX)
    args = (latest, high, vm.TERMINAL_GROWTH, wacc, vi.total_debt or 0.0, vi.cash or 0.0, vi.shares)
    val = vm.dcf_value(*args)["per_share"]
    sens = vm.dcf_sensitivity(*args)
    if val <= 0:
        return {"note": "DCF equity value <= 0 (debt exceeds the modelled cash flows; typical of groups with a captive finance arm)"}

    n_pos = sum(1 for f in fcf if f > 0)
    if basis != "latest annual FCF":
        conf = "low"
    elif from_fcf and n_pos >= 3:
        conf = "high"
    else:
        conf = "medium"
    if capped and conf != "low":
        conf = "medium" if conf == "high" else "low"
    if conf == "high" and vm.fcf_is_volatile(fcf):
        conf = "medium"
    detail = "%s; growth %.0f%%; WACC %.1f%%" % (basis, high * 100, wacc * 100)
    if vi.price and not vm.value_plausible(val, vi.price):
        conf, detail = "low", detail + "; model value is >5x away from price, not meaningful"
    return {"method": "DCF", "fair": val, "low": sens["low"], "high": sens["high"],
            "confidence": conf, "detail": detail,
            "coe": coe, "roe": None}


def _pb_roe(vi: vin.ValuationInputs) -> Dict[str, object]:
    roe_pct = vi.roe_avg_pct if vi.roe_avg_pct is not None else vi.roe_pct
    if not vi.bvps or roe_pct is None:
        return {"note": "no book value or ROE"}
    coe_raw = vm.cost_of_equity(vi.beta)
    coe = max(coe_raw, vm.MIN_COE)
    res = vm.pb_roe_value(vi.bvps, roe_pct / 100.0, coe)
    if res["fair_value"] is None:
        return {"note": "P/B-ROE not meaningful (ROE <= 0 or CoE - g < 2%)"}
    plausible = not vi.price or vm.value_plausible(res["fair_value"], vi.price)
    return {"method": "P/B-ROE", "fair": res["fair_value"], "low": res["low"], "high": res["high"],
            "confidence": "medium" if plausible else "low",
            "detail": "ROE %.1f%%; CoE %.1f%%%s%s" % (
                roe_pct, coe * 100, " (floored)" if coe > coe_raw else "",
                "" if plausible else "; model value is >5x away from price, not meaningful"),
            "coe": coe, "roe": roe_pct}


def _growth_candidates(vi: vin.ValuationInputs) -> List[Optional[float]]:
    """Last-year and 3-year profit growth, the inputs of the model forward EPS."""
    ni = vi.net_income
    cands: List[Optional[float]] = []
    if len(ni) >= 2 and ni[1] > 0:
        cands.append(ni[0] / ni[1] - 1)
    if len(ni) >= 2:
        k = min(3, len(ni) - 1)
        cands.append(_cagr(ni[0], ni[k], k))
    return cands


def fair_value(vi: vin.ValuationInputs) -> Dict[str, object]:
    """P/B-ROE for lenders and insurers, DCF for everything else."""
    return _pb_roe(vi) if vi.is_financial else _dcf(vi)


def _forward_pe(vi: vin.ValuationInputs) -> Dict[str, object]:
    n = vi.analysts
    est = vm.forward_eps(vi.eps_ttm or 0, _growth_candidates(vi))
    model_pe = vi.price / est["eps"] if est and vi.price else None
    if vi.yahoo_forward_pe and n >= 3:
        return {"pe": vi.yahoo_forward_pe, "source": "consensus (%d analysts)" % n, "model_pe": model_pe}
    if vi.yahoo_forward_pe:
        return {"pe": vi.yahoo_forward_pe, "source": ("thin consensus (%d analyst%s)" % (n, "" if n == 1 else "s"))
                if n else "Yahoo forward P/E (analyst count not given)", "model_pe": model_pe}
    if model_pe:
        return {"pe": model_pe, "source": "model estimate (EPS x (1 %+.0f%%)), not consensus" % (est["growth"] * 100),
                "model_pe": model_pe}
    return {"pe": None, "source": "n/a", "model_pe": None}


def value_one(symbol: str) -> Dict[str, object]:
    """Valuation row for one symbol; never raises."""
    row: Dict[str, object] = {"Symbol": symbol}
    if not symbol:
        row.update({"Method": "n/a", "Verdict": "n/a",
                    "Notes": "no NSE symbol could be mapped for this holding (ISIN not in the NSE master)"})
        return row
    try:
        vi = vin.fetch_inputs(symbol)
    except Exception as e:  # noqa: BLE001 — one bad symbol must not stop the run
        row.update({"Method": "n/a", "Verdict": "n/a", "Notes": "input fetch failed: %s" % e})
        return row
    res = fair_value(vi)
    fwd = _forward_pe(vi)
    row.update({
        "Company": vi.name, "Sector": vi.sector, "CMP": vi.price,
        "Trailing P/E": vi.trailing_pe, "Forward P/E": fwd["pe"], "Forward P/E Source": fwd["source"],
        "Beta": vi.beta, "Beta Source": vi.sources.get("beta", "n/a"),
    })
    notes = list(vi.warnings)
    if "fair" in res and vi.price:
        fair = res["fair"]
        mos = (fair - vi.price) / fair * 100
        row.update({
            "Method": res["method"], "Fair/Intrinsic Value": fair,
            "Range Low": res["low"], "Range High": res["high"],
            "Margin of Safety %": mos, "Upside to Fair %": (fair / vi.price - 1) * 100,
            "Confidence": res["confidence"].upper(),
            "Verdict": _verdict(mos, res["confidence"]), "Basis": res["detail"],
        })
    else:
        row.update({"Method": "n/a", "Verdict": "n/a"})
        notes.append(res.get("note", "no price"))
    row["Notes"] = "; ".join(notes)
    return row


def member_value(symbol: str) -> Dict[str, object]:
    """Light valuation record of one stock for the sector roll-up (Tickertape only).

    No Yahoo and no Screener: those add minutes per stock and the sector view only
    needs the fair/price ratio, a confidence grade and the model profit growth.
    """
    rec: Dict[str, object] = {"Symbol": symbol}
    try:
        vi = vin.fetch_inputs(symbol, use_screener=False, use_yahoo=False)
        res = fair_value(vi)
        est = vm.forward_eps(1.0, _growth_candidates(vi))
        rec.update({
            "Price": vi.price, "Method": res.get("method", "n/a"),
            "Fair": res.get("fair"), "Confidence": res.get("confidence", ""),
            "Growth": est["growth"] if est else None, "Note": res.get("note", ""),
            "Failed": not vi.price,
        })
    except Exception as e:  # noqa: BLE001 — one bad symbol must not stop the roll-up
        rec.update({"Method": "n/a", "Note": "fetch failed: %s" % e, "Failed": True})
    return rec


MEMBER_CACHE = ROOT / ".cache" / "sector_member_valuation.json"
MEMBER_TTL_DAYS = 7
MEMBER_RETRY_HOURS = 24     # records where the fetch itself failed are retried sooner


def member_values(symbols, workers: int = 6, verbose: bool = True) -> pd.DataFrame:
    """``member_value`` for every symbol, cached on disk; one row per symbol."""
    import json
    import time
    now = time.time()
    cache: Dict[str, Dict[str, object]] = {}
    try:
        cache = json.loads(MEMBER_CACHE.read_text())
    except (OSError, ValueError):
        pass

    def fresh(rec):
        age_h = (now - rec.get("ts", 0)) / 3600
        return age_h < (MEMBER_RETRY_HOURS if rec.get("Failed") else MEMBER_TTL_DAYS * 24)

    todo = [s for s in dict.fromkeys(symbols) if s and not (s in cache and fresh(cache[s]))]
    if verbose:
        print("  [sector-val] %d stocks, %d cached, fetching %d ..."
              % (len(set(symbols)), len(set(symbols)) - len(todo), len(todo)))
    try:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for i, rec in enumerate(ex.map(member_value, todo), 1):
                rec["ts"] = now
                cache[rec["Symbol"]] = rec
                if verbose and i % 100 == 0:
                    print("  [sector-val] %d/%d" % (i, len(todo)))
    finally:
        try:
            MEMBER_CACHE.parent.mkdir(exist_ok=True)
            MEMBER_CACHE.write_text(json.dumps(cache))
        except OSError:
            pass
    rows = [cache[s] for s in dict.fromkeys(symbols) if s in cache]
    return pd.DataFrame(rows)


def run(verbose: bool = True, only: Optional[List[str]] = None, workers: int = 4) -> Dict[str, Dict[str, pd.DataFrame]]:
    """Valuation sheets for the current holdings (or ``only`` symbols)."""
    if only:
        weights = {s.strip().upper(): None for s in only}
        meta: Dict[str, Dict[str, object]] = {}
    else:
        from portfolio.holdings_loader import load_holdings
        h = load_holdings()
        if h is None or h.empty:
            return {"sheets": {"Valuation": pd.DataFrame([{"Symbol": "-", "Notes": "No holdings"}])}}
        h = h[h["PresentValue"].fillna(0) > 0]
        g = h.groupby("Symbol", as_index=False).agg({"PresentValue": "sum", "Company": "first"})
        total = g["PresentValue"].sum()
        weights = {r.Symbol: (r.PresentValue / total * 100 if total else None) for r in g.itertuples()}
        meta = {r.Symbol: {"Company": r.Company} for r in g.itertuples()}

    syms = list(weights)
    if verbose:
        print("  [valuation] valuing %d stocks ..." % len(syms))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        rows = list(ex.map(value_one, syms))
    for r in rows:
        r["Weight %"] = weights.get(r["Symbol"])
        if not r.get("Company"):
            r["Company"] = meta.get(r["Symbol"], {}).get("Company", "")

    cols = ["Symbol", "Company", "Sector", "Weight %", "Method", "CMP", "Fair/Intrinsic Value",
            "Range Low", "Range High", "Margin of Safety %", "Upside to Fair %", "Confidence", "Verdict",
            "Trailing P/E", "Forward P/E", "Forward P/E Source", "Beta", "Beta Source", "Basis", "Notes"]
    df = pd.DataFrame(rows).reindex(columns=cols)
    num = ["Weight %", "CMP", "Fair/Intrinsic Value", "Range Low", "Range High",
           "Margin of Safety %", "Upside to Fair %", "Trailing P/E", "Forward P/E", "Beta"]
    df[num] = df[num].apply(pd.to_numeric, errors="coerce").round(2)
    df = df.sort_values("Weight %", ascending=False, na_position="last").reset_index(drop=True)

    notes = pd.DataFrame({"Note": [
        "Banks/NBFCs/insurers: P/B-ROE. Others: 3-stage FCF DCF. Neither is a price target.",
        "Margin of Safety % = (fair - CMP) / fair; it explodes when fair value is tiny, so Upside to Fair % = fair / CMP - 1 (never below -100%) is shown too.",
        "Confidence LOW (substituted FCF) is shown for reference and never called Undervalued/Overvalued.",
        "Forward P/E source: consensus (3+ analysts) > thin consensus > model estimate. Model is NOT a forecast.",
        "Assumptions: risk-free 7%, equity risk premium 6%, terminal growth 5%, WACC floor 8%, bank CoE floor 10%.",
        "Beta Source 'computed' = 2y weekly vs Nifty 500 from the local OHLCV cache; 1.0 is used when none exists.",
        "This sheet uses default cost of debt 8% and tax 25%; the per-stock PDF uses actuals, so values can differ.",
    ]})
    if verbose:
        ok = (df["Method"] != "n/a").sum()
        print("  [valuation] %d/%d stocks valued" % (ok, len(df)))
    return {"sheets": {"Valuation": df, "Valuation Notes": notes}}


def main() -> None:
    ap = argparse.ArgumentParser(description="Holdings-wide valuation sheet")
    ap.add_argument("--out", default=str(ROOT / "valuation_screen.xlsx"))
    ap.add_argument("--only", default="", help="comma-separated symbols instead of the holdings")
    args = ap.parse_args()
    result = run(only=[s for s in args.only.split(",") if s.strip()] or None)
    with pd.ExcelWriter(args.out, engine="openpyxl") as w:
        for name, df in result["sheets"].items():
            df.to_excel(w, sheet_name=name[:31], index=False)
    print("  Wrote %s" % args.out)


if __name__ == "__main__":
    main()
