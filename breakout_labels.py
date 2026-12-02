"""
breakout_labels.py — the single, deterministic source of truth for outcomes
===========================================================================

Every module in the breakout stack (scanner backtest, daily tracker, walk-forward
harness, model trainer) MUST label outcomes through this module. Nothing else is
allowed to decide what "success" means. No LLM is involved at any point.

WHY THIS EXISTS
---------------
The previous definition was ``max(High, next 5 days) >= R * 1.005`` while the
selection gate admitted stocks trading up to 4% *above* R. For 53% of picks the
test was already satisfied at the moment of selection, so the measured "success
rate" of 81.7% was below an 85.1% random-draw control on the same tickers and
dates. A metric that a dart throw beats is not a metric.

THE HONEST DEFINITION
---------------------
A setup is a *trade*, not a prophecy. Relative to the detected resistance ``R``:

    trigger = R * (1 + BREAKOUT_THRESHOLD)   entry only if High reaches it
    target  = R * (1 + TARGET_PCT)           the win condition
    stop    = R * (1 - STOP_PCT)             the loss condition

Walking bars forward from the scan date:

  * no bar reaches ``trigger`` within ENTRY_WINDOW_DAYS  -> ``NO_ENTRY``
  * after entry, ``stop`` touched first                  -> ``STOP``
  * after entry, ``target`` touched first                -> ``TARGET``
  * neither within HORIZON_DAYS                          -> ``TIMEOUT`` (exit at close)

``success`` is True only for ``TARGET``. ``NO_ENTRY`` is excluded from accuracy
entirely — a setup that never triggered was never a trade, and counting it either
way corrupts the number.

THE THREE ANTI-CHEAT RULES
--------------------------
1. SAME-BAR AMBIGUITY RESOLVES TO STOP. Daily bars cannot tell us whether the
   high or the low came first. Assuming the good outcome is the single most
   common way backtests lie. When a bar straddles both levels we book the loss.
2. ENTRY IS AT THE TRIGGER, NOT AT THE CLOSE. Gap-ups are filled at the bar's
   open when the open is already above the trigger, so a stock that gaps 8% past
   the level is entered 8% worse, not at the level we wished for. If the open is
   at or beyond the *target*, the whole intended move happened in the gap and the
   setup is labelled ``GAP_THROUGH`` and excluded — booking that as a win (which
   the naive version did, while the trade actually lost 4.9%) is precisely the
   kind of accounting that produces a fake 90%.
3. COSTS ARE ALWAYS CHARGED. ``COST_BPS`` round-trip is deducted from every
   realised return. An edge that dies to costs was never an edge.

The legacy metric is still computed and returned as ``legacy_touch_R`` so the old
and new numbers can be printed side by side. It must never be used for a decision.

RECOVERY NOTE
-------------
This file was never committed and was deleted from disk. It was rebuilt from the
surviving CPython 3.11 bytecode (``__pycache__/breakout_labels.cpython-311.pyc``)
and differentially tested against it; source comments were not recoverable.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Optional

import pandas as pd

LABEL_SCHEMA_VERSION = 2


@dataclass(frozen=True)
class LabelParams:
    """Outcome-labelling rules. Frozen so a run cannot mutate them mid-flight."""
    BREAKOUT_THRESHOLD: float = 0.005
    TARGET_PCT: float = 0.03
    STOP_PCT: float = 0.04
    ENTRY_WINDOW_DAYS: int = 10
    HORIZON_DAYS: int = 10
    COST_BPS: float = 25.0
    AMBIGUOUS_BAR: str = "stop"

    def fingerprint(self) -> str:
        """Stable short string identifying this rule set, for provenance stamps."""
        parts = [f"{k}={v}" for k, v in sorted(asdict(self).items())]
        return f"v{LABEL_SCHEMA_VERSION}|" + ",".join(parts)


DEFAULT_LABEL_PARAMS = LabelParams()

OUTCOME_TARGET = "TARGET"
OUTCOME_STOP = "STOP"
OUTCOME_TIMEOUT = "TIMEOUT"
OUTCOME_NO_ENTRY = "NO_ENTRY"
OUTCOME_GAP_THROUGH = "GAP_THROUGH"
OUTCOME_NO_DATA = "NO_DATA"

_EMPTY = {
    "outcome": OUTCOME_NO_DATA,
    "success": None,
    "entered": False,
    "entry_price": None,
    "exit_price": None,
    "trigger": None,
    "target": None,
    "stop": None,
    "days_to_entry": None,
    "days_to_exit": None,
    "gross_return_pct": None,
    "net_return_pct": None,
    "r_multiple": None,
    "max_gain_pct": 0.0,
    "max_drawdown_pct": 0.0,
    "legacy_touch_R": None,
    "already_above_R": None,
    "ambiguous_bar": False,
    "bars_available": 0,
}


def label_outcome(df: pd.DataFrame, scan_date, R: float,
                  params: LabelParams = DEFAULT_LABEL_PARAMS) -> dict:
    """Label one setup deterministically from forward OHLC bars.

    Args:
        df: OHLCV frame for the ticker, DatetimeIndex ascending. May extend
            before and after ``scan_date``; only bars strictly after are used
            for the outcome, so this is safe to call with full history.
        scan_date: the date the setup was identified (exclusive lower bound).
        R: detected resistance level.
        params: labelling rules. Defaults to the honest rule set.

    Returns:
        dict with the keys documented in the module docstring. ``success`` is
        None when the setup never triggered, so callers can drop those rows
        rather than silently scoring them as wins or losses.
    """
    if df is None or df.empty or R is None or not _finite_positive(R):
        return dict(_EMPTY)

    ts = pd.Timestamp(scan_date)
    hist = df[df.index <= ts]
    future = df[df.index > ts]
    if hist.empty or future.empty:
        return dict(_EMPTY)

    scan_close = _f(hist["Close"].iloc[-1])
    if not _finite_positive(scan_close):
        return dict(_EMPTY)

    trigger = R * (1.0 + params.BREAKOUT_THRESHOLD)
    target = R * (1.0 + params.TARGET_PCT)
    stop = R * (1.0 - params.STOP_PCT)

    window = future.head(params.ENTRY_WINDOW_DAYS + params.HORIZON_DAYS)
    out = dict(_EMPTY)
    out.update(
        outcome=OUTCOME_NO_ENTRY,
        success=None,
        trigger=round(trigger, 4),
        target=round(target, 4),
        stop=round(stop, 4),
        already_above_R=bool(scan_close >= trigger),
        bars_available=int(len(window)),
    )

    entry_window = future.head(params.ENTRY_WINDOW_DAYS)
    if not entry_window.empty:
        mx = _f(entry_window["High"].max())
        mn = _f(entry_window["Low"].min())
        out["max_gain_pct"] = round((mx - scan_close) / scan_close * 100.0, 2)
        out["max_drawdown_pct"] = round((scan_close - mn) / scan_close * 100.0, 2)
        out["legacy_touch_R"] = bool(mx >= trigger)

    entry_idx = None
    entry_price = None
    for i, (_, bar) in enumerate(entry_window.iterrows(), 1):
        high = _f(bar["High"])
        if high >= trigger:
            entry_idx = i
            open_px = _f(bar["Open"]) if "Open" in bar else trigger
            entry_price = max(trigger, open_px) if _finite_positive(open_px) else trigger
            break

    if entry_idx is None:
        return out

    if entry_price >= target:
        out.update(
            outcome=OUTCOME_GAP_THROUGH,
            success=None,
            entered=False,
            days_to_entry=entry_idx,
            entry_price=round(entry_price, 4),
        )
        return out

    out["entered"] = True
    out["days_to_entry"] = entry_idx
    out["entry_price"] = round(entry_price, 4)

    risk = entry_price - stop
    held = future.iloc[entry_idx - 1: entry_idx - 1 + params.HORIZON_DAYS]

    exit_price = None
    exit_reason = OUTCOME_TIMEOUT
    days_to_exit = len(held)
    ambiguous = False

    for j, (_, bar) in enumerate(held.iterrows(), 1):
        high, low = _f(bar["High"]), _f(bar["Low"])
        hit_target = high >= target
        hit_stop = low <= stop
        if hit_target and hit_stop:
            ambiguous = True
            if params.AMBIGUOUS_BAR == "target":
                exit_price, exit_reason = target, OUTCOME_TARGET
            else:
                exit_price, exit_reason = stop, OUTCOME_STOP
            days_to_exit = j
            break
        elif hit_stop:
            exit_price, exit_reason = stop, OUTCOME_STOP
            days_to_exit = j
            break
        elif hit_target:
            exit_price, exit_reason = target, OUTCOME_TARGET
            days_to_exit = j
            break

    if exit_price is None:
        exit_price = _f(held["Close"].iloc[-1]) if not held.empty else entry_price
        exit_reason = OUTCOME_TIMEOUT

    gross = (exit_price - entry_price) / entry_price * 100.0
    net = gross - params.COST_BPS / 100.0

    out.update(
        outcome=exit_reason,
        success=bool(exit_reason == OUTCOME_TARGET),
        exit_price=round(exit_price, 4),
        days_to_exit=int(days_to_exit),
        gross_return_pct=round(gross, 3),
        net_return_pct=round(net, 3),
        r_multiple=round((exit_price - entry_price) / risk, 3) if risk > 0 else None,
        ambiguous_bar=ambiguous,
    )

    return out


def legacy_outcome(df: pd.DataFrame, scan_date, R: float,
                   outcome_days: int = 5, breakout_threshold: float = 0.005) -> dict:
    """Reproduce the original (broken) metric verbatim, for side-by-side reporting.

    Kept so the honest number can always be shown next to the number the project
    used to quote. Never call this to make a decision.
    """
    ts = pd.Timestamp(scan_date)
    future = df[df.index > ts].head(outcome_days)
    if future.empty:
        return {"success": False, "max_gain_pct": 0, "days_to_breakout": 0,
                "max_drawdown_pct": 0}
    scan_close = _f(df[df.index <= ts].iloc[-1]["Close"])
    target = R * (1 + breakout_threshold)
    max_high = _f(future["High"].max())
    min_low = _f(future["Low"].min())
    days_to_bo = 0
    for i, (_, row) in enumerate(future.iterrows(), 1):
        if _f(row["High"]) >= target:
            days_to_bo = i
            break
    return {
        "success": bool(max_high >= target),
        "max_gain_pct": round((max_high - scan_close) / scan_close * 100, 2),
        "days_to_breakout": days_to_bo,
        "max_drawdown_pct": round((scan_close - min_low) / scan_close * 100, 2),
    }


def summarise(labels: list) -> dict:
    """Aggregate a list of ``label_outcome`` dicts into headline statistics.

    Accuracy is computed over TRIGGERED trades only. ``no_entry_rate`` and
    ``gap_through_rate`` are reported separately because both mean the scanner
    produced something untradeable — a breakout that never came, or one that ran
    away before it could be entered. An entry-conditional hit rate would hide
    both, so they are surfaced next to it, never folded into it.
    """
    n = len(labels)
    if not n:
        return {"n": 0}
    entered = [x for x in labels if x.get("entered")]
    wins = [x for x in entered if x.get("outcome") == OUTCOME_TARGET]
    stops = [x for x in entered if x.get("outcome") == OUTCOME_STOP]
    timeouts = [x for x in entered if x.get("outcome") == OUTCOME_TIMEOUT]
    gaps = [x for x in labels if x.get("outcome") == OUTCOME_GAP_THROUGH]
    no_entry = [x for x in labels if x.get("outcome") == OUTCOME_NO_ENTRY]
    nets = [x["net_return_pct"] for x in entered if x.get("net_return_pct") is not None]
    rs = [x["r_multiple"] for x in entered if x.get("r_multiple") is not None]
    legacy = [x["legacy_touch_R"] for x in labels if x.get("legacy_touch_R") is not None]
    return {
        "n": n,
        "n_entered": len(entered),
        "no_entry_rate": round(len(no_entry) / n * 100, 1),
        "gap_through_rate": round(len(gaps) / n * 100, 1),
        "win_rate": round(len(wins) / len(entered) * 100, 1) if entered else None,
        "stop_rate": round(len(stops) / len(entered) * 100, 1) if entered else None,
        "timeout_rate": round(len(timeouts) / len(entered) * 100, 1) if entered else None,
        "avg_net_return_pct": round(sum(nets) / len(nets), 3) if nets else None,
        "expectancy_r": round(sum(rs) / len(rs), 3) if rs else None,
        "ambiguous_bars": sum(1 for x in entered if x.get("ambiguous_bar")),
        "legacy_success_rate": round(sum(legacy) / len(legacy) * 100, 1) if legacy else None,
    }


def _f(x) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return float("nan")


def _finite_positive(x) -> bool:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return False
    return v == v and v not in (float("inf"), float("-inf")) and v > 0
