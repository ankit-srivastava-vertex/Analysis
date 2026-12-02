"""
backfill_history — Deepen the daily OHLCV cache to Angel's full history.
========================================================================

WHY
---
The cache had a median of 286 bars per ticker (~14 months) while Angel serves
daily candles back to 2006-10-03 (~20 years). Every backtest was therefore
running on a fraction of the available history: the breakout backtest nominally
covered 2021-2026 but produced 0-2 picks per week before 2024 simply because
almost no ticker had bars that far back. The momentum study could only muster
20 non-overlapping rebalances, giving it a minimum detectable effect of ~2.4%
per month against a realistic premium of 0.5-1%.

Two causes, both now fixed:

1. Callers only ever requested ~366 days, so nothing older was ever fetched.
2. ``_angel_download_raw`` treated an empty window as "history ended". Empty is
   also what a rate-limit, timeout or auth failure returns, so one transient
   error permanently truncated a symbol — and ``ohlcv_cache`` then recorded a
   head watermark saying "the vendor has nothing older", making it stick.

WHAT THIS DOES
--------------
Requests ``--years`` of history for every ticker already in the cache. The
cache layer fetches only the missing head span, so the job is resumable: rerun
it after an interruption and finished tickers cost zero API calls.

ON GAPS
-------
The report flags any ticker whose bar density falls below ~150 bars/year. Some
are legitimate (suspensions, late listings, illiquid counters that genuinely do
not trade daily) and some indicate a partial fetch. They are surfaced rather
than silently accepted, because a ticker with holes produces wrong returns and
nothing downstream would notice.

Usage:
  python3 backfill_history.py --dry-run          # show what would be fetched
  python3 backfill_history.py --years 20         # full backfill
  python3 backfill_history.py --limit 50 -v      # small trial first
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime
import os
import threading
import time
from typing import Dict, List

import pandas as pd

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_DIR = os.path.join(SCRIPT_DIR, "Output")
REPORT_PATH = os.path.join(OUTPUT_DIR, "backfill_report.csv")

MIN_BARS_PER_YEAR = 150   # below this, flag the ticker as gappy


def current_depth() -> Dict[str, dict]:
    """Bar count and date range for every ticker currently cached."""
    import breakout_v5 as bv
    ohlcv = bv.load_all_cached_ohlcv()
    out = {}
    for t, df in ohlcv.items():
        if df is None or df.empty:
            continue
        out[t] = {"bars": len(df),
                  "first": df.index.min().date(),
                  "last": df.index.max().date()}
    return out


def backfill(tickers: List[str], start: datetime.date, end: datetime.date,
             workers: int, verbose: bool = False) -> Dict[str, dict]:
    """Fetch ``start..end`` for each ticker through the cache, in parallel.

    Concurrency only keeps the request pipe full; the adaptive limiter inside
    angel_client still enforces Angel's 3/sec and 180/min budget, so raising
    workers does not raise the request rate beyond what the vendor allows.
    """
    from angel_client import angel_download

    results: Dict[str, dict] = {}
    lock = threading.Lock()
    done = [0]
    t0 = time.time()

    def one(tk: str):
        try:
            df = angel_download(tk, start, end, interval="1d")
            rec = ({"bars": len(df), "first": df.index.min().date(),
                    "last": df.index.max().date(), "error": ""}
                   if df is not None and not df.empty
                   else {"bars": 0, "first": None, "last": None,
                         "error": "empty"})
        except Exception as e:
            rec = {"bars": 0, "first": None, "last": None,
                   "error": f"{type(e).__name__}: {str(e)[:60]}"}
        with lock:
            results[tk] = rec
            done[0] += 1
            n = done[0]
            if n % 50 == 0 or n == len(tickers):
                el = time.time() - t0
                rate = n / el if el else 0
                eta = (len(tickers) - n) / rate / 60 if rate else 0
                print(f"    [{n}/{len(tickers)}] {rate:.1f} tickers/s, "
                      f"ETA {eta:.0f} min")
        return rec

    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(one, tickers))
    return results


def main():
    """CLI entry point for the history backfill."""
    ap = argparse.ArgumentParser(description="Deepen the OHLCV cache")
    ap.add_argument("--years", type=float, default=20.0)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--limit", type=int, default=0,
                    help="Only process the N shallowest tickers (trial run)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()

    end = datetime.date.today()
    start = end - datetime.timedelta(days=int(365.25 * a.years))

    print("\n" + "=" * 70)
    print("  OHLCV HISTORY BACKFILL")
    print("=" * 70)
    print(f"  Target range: {start} .. {end}  ({a.years:g} years)")

    print("\n  Scanning current cache depth...")
    before = current_depth()
    if not before:
        print("  No cached tickers found. Nothing to deepen.")
        return

    bars = pd.Series({t: v["bars"] for t, v in before.items()})
    print(f"  Cached tickers: {len(before)}")
    print(f"  Bars — median {int(bars.median())}, "
          f"mean {int(bars.mean())}, max {int(bars.max())}")
    shallow = [t for t, v in before.items()
               if v["first"] > start + datetime.timedelta(days=30)]
    print(f"  Tickers missing history before {start}: {len(shallow)}")

    targets = sorted(shallow, key=lambda t: before[t]["bars"])
    if a.limit:
        targets = targets[:a.limit]
    print(f"  Will fetch: {len(targets)} tickers")

    if a.dry_run:
        print("\n  DRY RUN — no requests made.")
        est = len(targets) * max(1, int(a.years * 365.25 / 2000) + 1)
        print(f"  Estimated API calls: ~{est:,} "
              f"(~{est/3/60:.0f} min at 3 req/s)")
        print("=" * 70)
        return

    print(f"\n  Fetching with {a.workers} workers "
          f"(rate limiter still governs actual request rate)...")
    t0 = time.time()
    backfill(targets, start, end, a.workers, a.verbose)

    print("\n  Re-scanning cache depth...")
    after = current_depth()

    rows = []
    for t in targets:
        b, af = before.get(t, {}), after.get(t, {})
        nb, na = b.get("bars", 0), af.get("bars", 0)
        first = af.get("first")
        span_y = ((af["last"] - first).days / 365.25
                  if first and af.get("last") else 0)
        density = na / span_y if span_y > 0.5 else None
        rows.append({
            "ticker": t, "bars_before": nb, "bars_after": na,
            "added": na - nb, "first_after": first, "last_after": af.get("last"),
            "span_years": round(span_y, 1),
            "bars_per_year": round(density, 0) if density else None,
            "gappy": bool(density is not None and density < MIN_BARS_PER_YEAR),
        })

    rep = pd.DataFrame(rows).sort_values("added", ascending=False)
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    rep.to_csv(REPORT_PATH, index=False)

    total_added = int(rep["added"].sum())
    deepened = int((rep["added"] > 0).sum())
    failed = int((rep["bars_after"] == 0).sum())
    gappy = int(rep["gappy"].sum())
    nb2 = pd.Series({t: v["bars"] for t, v in after.items()})

    print("\n" + "=" * 70)
    print("  BACKFILL RESULT")
    print("=" * 70)
    print(f"  Tickers processed:   {len(rep)}")
    print(f"  Deepened:            {deepened}")
    print(f"  Bars added:          {total_added:,}")
    print(f"  Returned nothing:    {failed}")
    print(f"  Gappy (<{MIN_BARS_PER_YEAR}/yr):   {gappy}   <-- inspect before trusting")
    print(f"  Median bars: {int(bars.median())} -> {int(nb2.median())}")
    print(f"  Elapsed:             {(time.time()-t0)/60:.1f} min")
    print(f"\n  Report: {REPORT_PATH}")
    print("=" * 70)


if __name__ == "__main__":
    main()
