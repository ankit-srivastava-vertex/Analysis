"""
breakout_validation — Walk-forward validation with a random control baseline.
=============================================================================

SIGNAL UNDER TEST
-----------------
The picks come from ``breakout_scanner_angel.scan()`` run point-in-time on
the cached universe (strict gates, ``use_llm=False``). Strategy and control draw
from the same liquidity-filtered pool. ``--hc-only`` restricts the strategy to
the scanner's ``high_conviction`` rows. The old v5 scanner is no longer used.

WHY THIS MODULE EXISTS
----------------------
The old evidence for this system was a single number produced by scanning a
period, labelling the picks with a rule that was nearly always true, and
averaging. That number was 81.7%. A universe-and-date-matched random dart throw
over the same period scored 85.1%. The strategy was measurably worse than
chance, and nothing in the codebase was capable of noticing.

This module exists so that can never happen again. Every result it produces
comes with the four things the old one lacked:

1. **A control.** For every real pick on date D, a random liquid stock is drawn
   on date D. If the strategy cannot beat that, it has no edge, however good its
   absolute hit rate looks. Bull markets flatter everything.
2. **Walk-forward folds.** Performance is reported per time period, not as one
   pooled average. A strategy that worked for six months and then died shows up
   here as a declining fold sequence. A pooled average hides it completely.
3. **A locked holdout.** The most recent ``HOLDOUT_MONTHS`` are excluded from
   every reported fold and must be touched exactly once, at the end, after all
   decisions are final. Anything tuned against the holdout is no longer a
   holdout.
4. **Costs and honest labels.** Outcomes come from :mod:`breakout_labels`:
   entry at the trigger (or worse on a gap), same-bar ambiguity booked as a
   loss, round-trip costs deducted.

WHAT COUNTS AS A PASS
---------------------
Not a hit rate. Three conditions, all required:

* ``expectancy_r > 0`` after costs, on the holdout;
* ``edge_vs_control`` positive and statistically significant (two-proportion
  z-test, p < 0.05), so the result is not a market-wide drift;
* fold results consistent in sign — an edge that only exists in one fold is a
  discovery about that fold.

STATISTICAL TRAPS HANDLED
-------------------------
* **Pseudo-replication.** The same ticker picked on ten consecutive days is not
  ten independent observations. ``--collapse`` reports a per-symbol-episode
  view alongside the raw one; the gap between them is the amount of the sample
  that was duplication.
* **Survivorship.** The cached universe contains today's listed names. That
  cannot be fixed without point-in-time constituent data, so it is measured and
  stated rather than ignored: the control draws from the same biased universe,
  so the *difference* between strategy and control is unaffected by it even
  though both absolute numbers are inflated.
* **Multiple testing.** Every configuration tried is logged to the run journal.
  Trying twenty configurations and reporting the best one is how a p-value of
  0.05 becomes meaningless.

Usage:
  python3 breakout_validation.py                    # walk-forward, holdout locked
  python3 breakout_validation.py --folds 6
  python3 breakout_validation.py --collapse         # per-episode view too
  python3 breakout_validation.py --unlock-holdout   # FINAL test. Once. Ever.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import gzip
import io
import json
import math
import os
import random
from dataclasses import dataclass, asdict
from typing import Dict, List, Optional, Tuple

import pandas as pd

import breakout_scanner_angel as sc
import ohlcv_cache
from breakout_labels import (
    DEFAULT_LABEL_PARAMS, LabelParams, label_outcome, summarise,
    OUTCOME_TARGET, OUTCOME_NO_ENTRY, OUTCOME_GAP_THROUGH, OUTCOME_NO_DATA,
)

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_DIR = os.path.join(SCRIPT_DIR, "Output")
JOURNAL_PATH = os.path.join(OUTPUT_DIR, "breakout_validation_journal.json")
REPORT_PATH = os.path.join(OUTPUT_DIR, "breakout_validation.xlsx")

HOLDOUT_MONTHS = 6
CONTROL_SEED = 20260101

# Pool floors carried over from breakout_v5 so strategy and control share one universe.
MIN_PRICE = 5.0
MIN_AVG_TURNOVER = 500_000
MIN_HISTORY_DAYS = sc.MIN_HISTORY_DAYS
BENCH_TICKER = "^CRSLDX"


# ═══════════════════════════════════════════════════════════════════════════════
# DATA LOADING
# ═══════════════════════════════════════════════════════════════════════════════

def _read_cache_file(path: str) -> Optional[pd.DataFrame]:
    """Read one ``ohlcv_cache`` gzip CSV, tolerating its ``# ohlcv_cache`` header."""
    with gzip.open(path, "rt") as f:
        header = f.readline()
        if not header.startswith("# ohlcv_cache"):
            f.seek(0)
        df = pd.read_csv(f, parse_dates=["Date"], index_col="Date")
    return df if not df.empty else None


def load_cached_ohlcv() -> Tuple[Dict[str, pd.DataFrame], Optional[pd.DataFrame]]:
    """Load every cached NSE/BSE stock plus the Nifty 500 benchmark, from disk only.

    Returns ``({ticker: OHLCV}, bench_df)``. Stocks need Open/High/Low/Close/Volume,
    positive volume, High >= Low and 30+ bars. ``bench_df`` is None if the
    ``^CRSLDX`` series is not cached; the scanner's RS-rising gate then rejects
    everything, so callers must treat that as fatal.
    """
    cache_dir = ohlcv_cache.CACHE_DIR
    if not os.path.isdir(cache_dir):
        print(f"  ERROR: cache directory {cache_dir} not found")
        return {}, None
    suffix = "__1d.csv.gz"
    files = [f for f in os.listdir(cache_dir) if f.endswith(suffix)]
    print(f"  Loading {len(files)} cached OHLCV files...")
    data: Dict[str, pd.DataFrame] = {}
    bench: Optional[pd.DataFrame] = None
    required = ["Open", "High", "Low", "Close", "Volume"]
    for fname in files:
        parts = fname[:-len(suffix)].rsplit("_", 1)
        if len(parts) != 2:
            continue
        ticker = parts[0]
        is_bench = ticker == BENCH_TICKER
        if not (is_bench or ticker.endswith(".NS") or ticker.endswith(".BO")):
            continue
        try:
            df = _read_cache_file(os.path.join(cache_dir, fname))
            if df is None:
                continue
            if is_bench:
                if "Close" in df.columns:
                    b = df[["Close"]].dropna().sort_index()
                    bench = b[~b.index.duplicated(keep="last")]
                continue
            if len(df) < 30 or not all(c in df.columns for c in required):
                continue
            df = df[required].dropna()
            df = df[df["Volume"] > 0]
            df = df[df["High"] >= df["Low"]].sort_index()
            df = df[~df.index.duplicated(keep="last")]
            if len(df) >= 30:
                data[ticker] = df
        except Exception:
            continue
    print(f"  Loaded {len(data)} tickers with valid data")
    return data, bench


def slice_data(ohlcv: Dict[str, pd.DataFrame], as_of: datetime.date) -> Dict[str, pd.DataFrame]:
    """Every ticker's bars up to and including ``as_of``, dropping short histories."""
    ts = pd.Timestamp(as_of)
    out = {}
    for tk, df in ohlcv.items():
        past = df[df.index <= ts]
        if len(past) >= MIN_HISTORY_DAYS:
            out[tk] = past
    return out


# ═══════════════════════════════════════════════════════════════════════════════
# STATISTICS
# ═══════════════════════════════════════════════════════════════════════════════

def two_proportion_z(s1: int, n1: int, s2: int, n2: int) -> Tuple[Optional[float],
                                                                  Optional[float]]:
    """Two-proportion z-test. Returns ``(z, two_sided_p)``.

    Used to ask the only question that matters: is the strategy's win rate
    distinguishable from the control's, or is the difference noise? Returns
    ``(None, None)`` when either sample is empty or the pooled variance is zero.
    """
    if n1 <= 0 or n2 <= 0:
        return None, None
    p1, p2 = s1 / n1, s2 / n2
    p = (s1 + s2) / (n1 + n2)
    denom = p * (1 - p) * (1 / n1 + 1 / n2)
    if denom <= 0:
        return None, None
    z = (p1 - p2) / math.sqrt(denom)
    # Two-sided p from the normal CDF via erfc; no scipy dependency needed.
    p_val = math.erfc(abs(z) / math.sqrt(2))
    return round(z, 3), round(p_val, 5)


def wilson_interval(successes: int, n: int, z: float = 1.96) -> Optional[Tuple[float, float]]:
    """Wilson score interval for a proportion, in percent.

    Preferred over the normal approximation because it stays inside [0, 1] and
    behaves sanely at small n — which matters here, since fold-level samples are
    small and a naive interval would happily report a lower bound below zero.
    """
    if n <= 0:
        return None
    p = successes / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (round(max(0.0, centre - half) * 100, 1),
            round(min(1.0, centre + half) * 100, 1))


# ═══════════════════════════════════════════════════════════════════════════════
# UNIVERSE & DATES
# ═══════════════════════════════════════════════════════════════════════════════

def eligible_universe(ohlcv: Dict[str, pd.DataFrame], as_of: pd.Timestamp,
                      min_bars: int = 150) -> List[str]:
    """Tickers with enough history and liquidity as of ``as_of``.

    The control must be drawn from the SAME pool the strategy could have picked
    from. Drawing controls from a different (e.g. wider or more liquid) pool
    would make the comparison meaningless — any difference could then be a
    universe effect rather than a signal effect.
    """
    out = []
    for tk, df in ohlcv.items():
        past = df[df.index <= as_of]
        if len(past) < min_bars:
            continue
        tail = past.tail(20)
        try:
            close = float(tail["Close"].iloc[-1])
            turnover = float((tail["Close"] * tail["Volume"]).mean())
        except (IndexError, ValueError, TypeError):
            continue
        if close < MIN_PRICE or turnover < MIN_AVG_TURNOVER:
            continue
        out.append(tk)
    return out


def month_edges(start: pd.Timestamp, end: pd.Timestamp) -> List[pd.Timestamp]:
    """Month boundaries between two dates, used to cut walk-forward folds."""
    return list(pd.date_range(start.normalize(), end.normalize(), freq="MS"))


# ═══════════════════════════════════════════════════════════════════════════════
# CORE EVALUATION
# ═══════════════════════════════════════════════════════════════════════════════

@dataclass
class FoldResult:
    """One walk-forward fold: what the strategy did vs what chance did."""
    fold: int
    start: str
    end: str
    n_scans: int
    strat_n: int
    strat_entered: int
    strat_win_rate: Optional[float]
    strat_expectancy_r: Optional[float]
    strat_avg_net_pct: Optional[float]
    ctrl_n: int
    ctrl_entered: int
    ctrl_win_rate: Optional[float]
    ctrl_expectancy_r: Optional[float]
    edge_pts: Optional[float]
    z: Optional[float]
    p_value: Optional[float]
    verdict: str


def _pick_resistance(df: pd.DataFrame, as_of: pd.Timestamp) -> Optional[float]:
    """Resistance level for a control stock, found with the same detector.

    The control is not "buy a random stock and see if it goes up" — that would
    compare two different games. It is "apply the same resistance-breakout trade
    to a random stock", so strategy and control differ only in stock selection,
    which is the thing being tested.
    """
    past = df[df.index <= as_of]
    if len(past) < MIN_HISTORY_DAYS:
        return None
    try:
        res = sc.detect_resistance(past)
    except Exception:
        return None
    if not res:
        return None
    try:
        level = float(res["R"])
    except (TypeError, ValueError, KeyError):
        return None
    return level if level > 0 else None


def _control_resistance_fallback(df: pd.DataFrame, as_of: pd.Timestamp) -> Optional[float]:
    """Resistance for a control stock that has no qualifying pattern.

    ``detect_resistance`` enforces the strategy's own proximity and touch rules,
    so it returns None for most random stocks. Excluding those would quietly
    turn the control into "random stock that ALSO has a valid breakout setup",
    which is not a control at all — it would smuggle most of the strategy's
    selection logic into the baseline and make the measured edge look far
    smaller than it is. For those names the recent swing high is used instead,
    so the control stays a genuinely unselected sample.
    """
    past = df[df.index <= as_of]
    if len(past) < MIN_HISTORY_DAYS:
        return None
    try:
        level = float(past["High"].tail(60).max())
    except (ValueError, TypeError):
        return None
    return level if level > 0 else None


def point_in_time_scan(ohlcv: Dict[str, pd.DataFrame], as_of: pd.Timestamp,
                       bench_df: Optional[pd.DataFrame], symbols: List[str],
                       hc_only: bool = False,
                       min_score: float = sc.WATCHLIST_MIN_SCORE) -> List[dict]:
    """Run ``breakout_scanner_angel.scan`` as it would have run on ``as_of``.

    Every series is cut at ``as_of`` before scanning, so nothing after that date
    reaches the scanner. ``symbols`` is the liquidity-filtered pool shared with
    the control. ``use_llm=False`` because LLM calls are neither reproducible nor
    point-in-time: today's model reasoning about a 2024 market is leakage of a
    kind no backtest can undo. Returns ``{ticker, resistance, score,
    high_conviction}`` per pick; ``resistance`` is re-derived unrounded, because
    the scanner's row rounds it to 2dp, which moves the trigger on sub-Rs10 names.
    """
    if bench_df is None or bench_df.empty:
        return []
    ts = pd.Timestamp(as_of)
    bench = bench_df["Close"]
    bench = bench[bench.index <= ts]
    sliced = {}
    for tk in symbols:
        df = ohlcv.get(tk)
        if df is None:
            continue
        past = df[df.index <= ts]
        if len(past) >= MIN_HISTORY_DAYS:
            sliced[tk] = past
    if not sliced:
        return []

    with contextlib.redirect_stdout(io.StringIO()):
        rows, _ = sc.scan(list(sliced), sliced, bench, min_score=min_score,
                          strict=True, use_llm=False)

    picks = []
    for r in rows:
        if hc_only and not r.get("high_conviction"):
            continue
        tk = r["symbol"]
        try:
            R = float(sc.detect_resistance(sliced[tk])["R"])
        except Exception:
            R = float(r["resistance"])
        picks.append({"ticker": tk, "resistance": R, "score": r.get("score"),
                      "high_conviction": bool(r.get("high_conviction"))})
    return picks


def evaluate_window(ohlcv: Dict[str, pd.DataFrame], scan_dates: List[pd.Timestamp],
                    lp: LabelParams, rng: random.Random,
                    bench_df: Optional[pd.DataFrame] = None,
                    controls_per_pick: int = 1,
                    verbose: bool = False, hc_only: bool = False,
                    min_score: float = sc.WATCHLIST_MIN_SCORE
                    ) -> Tuple[List[dict], List[dict]]:
    """Run the scanner and the matched control over a set of scan dates.

    Returns ``(strategy_labels, control_labels)``. For each real pick on date D,
    ``controls_per_pick`` random eligible tickers are drawn on date D and put
    through the identical trade rules. Matching on date is what removes the
    market-regime confound: both cohorts experience the same days.
    """
    strat, ctrl = [], []

    for i, sd in enumerate(scan_dates):
        pool = eligible_universe(ohlcv, sd)
        try:
            picks = point_in_time_scan(ohlcv, sd, bench_df, pool,
                                       hc_only=hc_only, min_score=min_score)
        except Exception as e:
            if verbose:
                print(f"    scan failed {sd.date()}: {e}")
            continue

        if not picks:
            continue

        picked_today = {p["ticker"] for p in picks}
        pool = [t for t in pool if t not in picked_today]

        for p in picks:
            df = ohlcv.get(p["ticker"])
            if df is None:
                continue
            lab = label_outcome(df, sd, float(p["resistance"]), params=lp)
            if lab["outcome"] == OUTCOME_NO_DATA:
                continue
            lab.update({"scan_date": str(sd.date()), "ticker": p["ticker"],
                        "score": p.get("score"), "cohort": "strategy"})
            strat.append(lab)

            # Date-matched controls.
            for _ in range(controls_per_pick):
                if not pool:
                    break
                tk = rng.choice(pool)
                cdf = ohlcv.get(tk)
                if cdf is None:
                    continue
                R = (_pick_resistance(cdf, sd)
                     or _control_resistance_fallback(cdf, sd))
                if R is None:
                    continue
                clab = label_outcome(cdf, sd, R, params=lp)
                if clab["outcome"] == OUTCOME_NO_DATA:
                    continue
                clab.update({"scan_date": str(sd.date()), "ticker": tk,
                             "score": None, "cohort": "control"})
                ctrl.append(clab)

        if verbose and (i + 1) % 5 == 0:
            print(f"    [{i+1}/{len(scan_dates)}] {sd.date()}: "
                  f"{len(strat)} strategy / {len(ctrl)} control labels")

    return strat, ctrl


def _cohort_stats(labels: List[dict]) -> dict:
    """Headline stats plus the raw win/entered counts needed for the z-test."""
    s = summarise(labels) if labels else {"n": 0, "n_entered": 0}
    entered = [x for x in labels if x.get("entered")]
    wins = sum(1 for x in entered if x["outcome"] == OUTCOME_TARGET)
    s["_wins"] = wins
    s["_entered"] = len(entered)
    return s


def build_fold(idx: int, start: pd.Timestamp, end: pd.Timestamp,
               n_scans: int, strat: List[dict], ctrl: List[dict]) -> FoldResult:
    """Score one fold, including the significance test against the control."""
    ss = _cohort_stats(strat)
    cs = _cohort_stats(ctrl)
    z, p = two_proportion_z(ss["_wins"], ss["_entered"], cs["_wins"], cs["_entered"])

    edge = None
    if ss.get("win_rate") is not None and cs.get("win_rate") is not None:
        edge = round(ss["win_rate"] - cs["win_rate"], 1)

    if ss["_entered"] < 30 or cs["_entered"] < 30:
        verdict = "insufficient sample"
    elif edge is None:
        verdict = "no comparison"
    elif p is not None and p < 0.05 and edge > 0:
        verdict = "EDGE (significant)"
    elif p is not None and p < 0.05 and edge < 0:
        verdict = "WORSE THAN RANDOM (significant)"
    else:
        verdict = "no edge detected"

    return FoldResult(
        fold=idx, start=str(start.date()), end=str(end.date()), n_scans=n_scans,
        strat_n=ss.get("n", 0), strat_entered=ss["_entered"],
        strat_win_rate=ss.get("win_rate"),
        strat_expectancy_r=ss.get("expectancy_r"),
        strat_avg_net_pct=ss.get("avg_net_return_pct"),
        ctrl_n=cs.get("n", 0), ctrl_entered=cs["_entered"],
        ctrl_win_rate=cs.get("win_rate"),
        ctrl_expectancy_r=cs.get("expectancy_r"),
        edge_pts=edge, z=z, p_value=p, verdict=verdict)


# ═══════════════════════════════════════════════════════════════════════════════
# PSEUDO-REPLICATION
# ═══════════════════════════════════════════════════════════════════════════════

def collapse_episodes(labels: List[dict], gap_days: int = 10) -> List[dict]:
    """Collapse repeated picks of the same ticker into one episode.

    A stock sitting just under resistance gets picked every day until it breaks.
    Counting each of those as a separate observation inflates n without adding
    information, and makes confidence intervals far too narrow. Consecutive
    picks of the same ticker within ``gap_days`` are treated as one trade.
    """
    by_ticker: Dict[str, List[dict]] = {}
    for x in labels:
        by_ticker.setdefault(x["ticker"], []).append(x)

    out = []
    for tk, rows in by_ticker.items():
        rows.sort(key=lambda r: r["scan_date"])
        last = None
        for r in rows:
            d = pd.Timestamp(r["scan_date"])
            if last is not None and (d - last).days <= gap_days:
                continue
            out.append(r)
            last = d
    return out


# ═══════════════════════════════════════════════════════════════════════════════
# JOURNAL — every run is recorded, so cherry-picking is visible
# ═══════════════════════════════════════════════════════════════════════════════

def journal(entry: dict):
    """Append a run to the validation journal.

    Multiple-testing control. If twenty configurations are tried and the best is
    reported, the reported p-value is meaningless — but only if nobody can see
    that twenty were tried. This file makes that visible.
    """
    try:
        os.makedirs(OUTPUT_DIR, exist_ok=True)
        runs = []
        if os.path.exists(JOURNAL_PATH):
            with open(JOURNAL_PATH) as f:
                runs = json.load(f).get("runs", [])
        runs.append(entry)
        with open(JOURNAL_PATH, "w") as f:
            json.dump({"updated": datetime.date.today().isoformat(),
                       "n_runs": len(runs), "runs": runs[-500:]},
                      f, indent=2, default=str)
        if len(runs) > 5:
            print(f"\n  NOTE: this is run #{len(runs)} in the journal. "
                  f"With {len(runs)} configurations tried, a single p<0.05 "
                  f"result is expected by chance roughly "
                  f"{1 - 0.95 ** len(runs):.0%} of the time.")
    except Exception as e:
        print(f"  Journal write failed: {e}")


# ═══════════════════════════════════════════════════════════════════════════════
# MAIN
# ═══════════════════════════════════════════════════════════════════════════════

def run_validation(n_folds: int = 4, scan_every_days: int = 5,
                   controls_per_pick: int = 1, collapse: bool = False,
                   unlock_holdout: bool = False, verbose: bool = False,
                   hc_only: bool = False,
                   min_score: float = sc.WATCHLIST_MIN_SCORE) -> dict:
    """Walk-forward validation with a date-matched random control.

    The final ``HOLDOUT_MONTHS`` are excluded unless ``unlock_holdout`` is set.
    Folds are contiguous, non-overlapping time slices of everything before that.
    The strategy is ``breakout_scanner_angel.scan`` (``hc_only`` keeps only its
    high-conviction rows, ``min_score`` is its score floor), labelled with
    ``DEFAULT_LABEL_PARAMS``.
    """
    lp = DEFAULT_LABEL_PARAMS
    rng = random.Random(CONTROL_SEED)

    print("\n" + "=" * 70)
    print("  WALK-FORWARD VALIDATION — breakout_scanner_angel")
    print("=" * 70)
    print(f"  Label rules: {lp.fingerprint()}")
    print(f"  Scanner:     min_score={min_score}, hc_only={hc_only}, use_llm=False")

    ohlcv, bench_df = load_cached_ohlcv()
    if not ohlcv:
        print("  No cached OHLCV data.")
        return {}
    if bench_df is None or bench_df.empty:
        print(f"  Benchmark {BENCH_TICKER} is not cached; the scanner's RS gate "
              f"needs it. Aborting.")
        return {}
    print(f"  Universe: {len(ohlcv)} tickers")

    all_dates = sorted({d for df in ohlcv.values() for d in df.index})
    if len(all_dates) < 300:
        print("  Not enough history to validate.")
        return {}
    first, last = pd.Timestamp(all_dates[0]), pd.Timestamp(all_dates[-1])

    # Reserve the holdout and the label horizon at the tail.
    horizon_pad = datetime.timedelta(
        days=int((lp.ENTRY_WINDOW_DAYS + lp.HORIZON_DAYS) * 1.5) + 5)
    holdout_start = last - pd.DateOffset(months=HOLDOUT_MONTHS)
    testable_end = (last - horizon_pad) if unlock_holdout else holdout_start

    # Leave a year at the front so every scan has enough lookback.
    testable_start = max(first + pd.DateOffset(months=12),
                         testable_end - pd.DateOffset(months=n_folds * 4))
    if testable_start >= testable_end:
        print("  Not enough usable history after reserving holdout + lookback.")
        return {}

    print(f"  Data:    {first.date()} .. {last.date()}")
    print(f"  Folds:   {testable_start.date()} .. {testable_end.date()}")
    if unlock_holdout:
        print(f"  HOLDOUT UNLOCKED: {holdout_start.date()} .. "
              f"{(last - horizon_pad).date()}")
        print("  This is the final test. Any tuning after seeing it invalidates it.")
    else:
        print(f"  Holdout: {holdout_start.date()} .. {last.date()} [LOCKED]")

    bounds = pd.date_range(testable_start, testable_end, periods=n_folds + 1)
    trading_days = [pd.Timestamp(d) for d in all_dates]

    folds: List[FoldResult] = []
    all_strat, all_ctrl = [], []

    for i in range(n_folds):
        f_start, f_end = bounds[i], bounds[i + 1]
        dates = [d for d in trading_days if f_start <= d < f_end][::scan_every_days]
        if not dates:
            continue
        print(f"\n  Fold {i+1}/{n_folds}: {f_start.date()} .. {f_end.date()} "
              f"({len(dates)} scans)")
        s, c = evaluate_window(ohlcv, dates, lp, rng, bench_df,
                               controls_per_pick, verbose,
                               hc_only=hc_only, min_score=min_score)
        if collapse:
            s, c = collapse_episodes(s), collapse_episodes(c)
        all_strat.extend(s)
        all_ctrl.extend(c)
        fr = build_fold(i + 1, f_start, f_end, len(dates), s, c)
        folds.append(fr)
        print(f"    strategy: {fr.strat_entered} entered, "
              f"WR={fr.strat_win_rate}%, exp={fr.strat_expectancy_r}R")
        print(f"    control:  {fr.ctrl_entered} entered, WR={fr.ctrl_win_rate}%")
        print(f"    edge={fr.edge_pts} pts, p={fr.p_value} -> {fr.verdict}")

    overall = build_fold(0, testable_start, testable_end,
                         sum(f.n_scans for f in folds), all_strat, all_ctrl)

    signs = [f.edge_pts for f in folds if f.edge_pts is not None]
    consistent = bool(signs) and (all(s > 0 for s in signs) or all(s < 0 for s in signs))

    result = {
        "signal": "breakout_scanner_angel",
        "hc_only": hc_only,
        "min_score": min_score,
        "label_rules": lp.fingerprint(),
        "generated": datetime.datetime.now().isoformat(timespec="seconds"),
        "holdout_locked": not unlock_holdout,
        "collapsed_episodes": collapse,
        "n_folds": len(folds),
        "folds": [asdict(f) for f in folds],
        "overall": asdict(overall),
        "fold_sign_consistent": consistent,
        "strategy_ci": wilson_interval(_cohort_stats(all_strat)["_wins"],
                                       _cohort_stats(all_strat)["_entered"]),
        "control_ci": wilson_interval(_cohort_stats(all_ctrl)["_wins"],
                                      _cohort_stats(all_ctrl)["_entered"]),
    }

    print_verdict(result)
    write_report(result, all_strat, all_ctrl)
    journal({"generated": result["generated"], "label_rules": result["label_rules"],
             "signal": result["signal"], "hc_only": hc_only, "min_score": min_score,
             "holdout_locked": result["holdout_locked"], "collapse": collapse,
             "n_folds": len(folds), "overall": asdict(overall)})
    return result


def print_verdict(r: dict):
    """Print the pass/fail decision against the three stated conditions."""
    o = r["overall"]
    print("\n" + "=" * 70)
    print("  VERDICT")
    print("=" * 70)
    print(f"  Strategy: {o['strat_entered']} trades, WR={o['strat_win_rate']}% "
          f"(95% CI {r['strategy_ci']}), expectancy={o['strat_expectancy_r']}R")
    print(f"  Control:  {o['ctrl_entered']} trades, WR={o['ctrl_win_rate']}% "
          f"(95% CI {r['control_ci']}), expectancy={o['ctrl_expectancy_r']}R")
    print(f"  Edge:     {o['edge_pts']} pts  (z={o['z']}, p={o['p_value']})")
    print("  " + "-" * 66)

    exp = o.get("strat_expectancy_r")
    checks = [
        ("Positive expectancy after costs",
         exp is not None and exp > 0, f"{exp}R"),
        ("Beats random control",
         o.get("edge_pts") is not None and o["edge_pts"] > 0,
         f"{o.get('edge_pts')} pts"),
        ("Difference is significant (p<0.05)",
         o.get("p_value") is not None and o["p_value"] < 0.05,
         f"p={o.get('p_value')}"),
        ("Edge consistent across folds",
         r["fold_sign_consistent"], "yes" if r["fold_sign_consistent"] else "no"),
    ]
    for name, ok, detail in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name:38s} {detail}")

    if all(c[1] for c in checks):
        print("\n  RESULT: the strategy shows a real, consistent edge.")
    else:
        print("\n  RESULT: NOT VALIDATED. Do not trade this configuration.")
        print("  A high win rate alone is not evidence — the control shows what")
        print("  the market handed out for free over the same dates.")
    if r["holdout_locked"]:
        print(f"\n  Holdout still locked ({HOLDOUT_MONTHS} months untouched).")
    print("=" * 70)


def write_report(result: dict, strat: List[dict], ctrl: List[dict]):
    """Write folds, verdict and raw labels to Excel for inspection."""
    try:
        os.makedirs(OUTPUT_DIR, exist_ok=True)
        with pd.ExcelWriter(REPORT_PATH, engine="openpyxl") as w:
            pd.DataFrame([{k: v for k, v in result.items()
                           if not isinstance(v, (list, dict))}]).T.reset_index().to_excel(
                w, sheet_name="Verdict", index=False, header=["Metric", "Value"])
            pd.DataFrame(result["folds"]).to_excel(w, sheet_name="Folds", index=False)
            pd.DataFrame([result["overall"]]).to_excel(
                w, sheet_name="Overall", index=False)
            if strat:
                pd.DataFrame(strat).to_excel(w, sheet_name="Strategy Trades",
                                             index=False)
            if ctrl:
                pd.DataFrame(ctrl).to_excel(w, sheet_name="Control Trades",
                                            index=False)
        print(f"\n  Report: {REPORT_PATH}")
    except Exception as e:
        print(f"  Report write failed: {e}")


def main():
    """CLI entry point for walk-forward validation."""
    p = argparse.ArgumentParser(
        description="Walk-forward validation with random control baseline")
    p.add_argument("--folds", type=int, default=4)
    p.add_argument("--scan-every", type=int, default=5,
                   help="Scan every Nth trading day (default 5 = weekly)")
    p.add_argument("--controls", type=int, default=1,
                   help="Random control picks drawn per real pick")
    p.add_argument("--collapse", action="store_true",
                   help="Collapse repeat picks of the same ticker into episodes")
    p.add_argument("--unlock-holdout", action="store_true",
                   help="FINAL test on reserved data. Use once, after all tuning.")
    p.add_argument("--verbose", "-v", action="store_true")
    p.add_argument("--hc-only", action="store_true",
                   help="Test only the scanner's high_conviction picks")
    p.add_argument("--min-score", type=float, default=sc.WATCHLIST_MIN_SCORE,
                   help="Scanner score floor (default: the scanner's own)")
    a = p.parse_args()

    run_validation(n_folds=a.folds, scan_every_days=a.scan_every,
                   controls_per_pick=a.controls, collapse=a.collapse,
                   unlock_holdout=a.unlock_holdout, verbose=a.verbose,
                   hc_only=a.hc_only, min_score=a.min_score)


if __name__ == "__main__":
    main()
