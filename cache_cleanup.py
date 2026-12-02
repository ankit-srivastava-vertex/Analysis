"""
cache_cleanup.py — One-time OHLCV cache cleanup utility
========================================================

Cleans the .ohlcv_cache/ directory by:
  1. Deleting legacy .pkl files (from old cache format, never read by current code)
  2. Deleting duplicate bare-ticker .csv.gz files that already have a .NS/.BO version
  3. Renaming truly-lost bare-ticker files (no .NS/.BO counterpart) to .NS convention

Run with --dry-run first to preview changes without modifying anything.

Usage:
  python3 cache_cleanup.py --dry-run    # preview only
  python3 cache_cleanup.py              # execute cleanup
"""

import os
import sys
import gzip
import hashlib
import shutil
import argparse


SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.environ.get(
    "ANGEL_OHLCV_CACHE_DIR", os.path.join(SCRIPT_DIR, ".ohlcv_cache"))


def _safe_name(ticker: str) -> str:
    return "".join(c if (c.isalnum() or c in "._^-") else "_" for c in str(ticker))


def _cache_filename(ticker: str, interval: str) -> str:
    h = hashlib.sha1(str(ticker).encode("utf-8")).hexdigest()[:8]
    return "%s_%s__%s.csv.gz" % (_safe_name(ticker), h, interval)


def main():
    parser = argparse.ArgumentParser(description="Clean up OHLCV cache directory")
    parser.add_argument("--dry-run", action="store_true",
                        help="Preview changes without modifying anything")
    args = parser.parse_args()
    dry = args.dry_run

    if not os.path.isdir(CACHE_DIR):
        print(f"Cache directory not found: {CACHE_DIR}")
        sys.exit(1)

    all_files = os.listdir(CACHE_DIR)
    print(f"Cache directory: {CACHE_DIR}")
    print(f"Total files: {len(all_files)}")
    if dry:
        print("=== DRY RUN — no files will be modified ===\n")

    # ── Phase 1: Delete legacy .pkl files ────────────────────────────────────
    pkl_files = [f for f in all_files if f.endswith(".pkl") or f.endswith(".pkl.gz")]
    pkl_size = sum(os.path.getsize(os.path.join(CACHE_DIR, f)) for f in pkl_files)
    print(f"Phase 1: Legacy .pkl files — {len(pkl_files)} files, {pkl_size / 1024 / 1024:.1f} MB")

    deleted_pkl = 0
    for f in pkl_files:
        fp = os.path.join(CACHE_DIR, f)
        if dry:
            pass
        else:
            os.remove(fp)
        deleted_pkl += 1

    if deleted_pkl:
        action = "would delete" if dry else "deleted"
        print(f"  {action} {deleted_pkl} .pkl files ({pkl_size / 1024 / 1024:.1f} MB)")
    else:
        print("  No .pkl files found")

    # ── Phase 2: Identify bare vs suffixed .csv.gz files ─────────────────────
    csv_gz = [f for f in all_files if f.endswith("__1d.csv.gz")]
    ns_bo_files = {}
    bare_files = {}

    for f in csv_gz:
        stem = f.replace("__1d.csv.gz", "").rsplit("_", 1)
        if len(stem) != 2:
            continue
        ticker = stem[0]
        if ticker.endswith(".NS") or ticker.endswith(".BO"):
            base = ticker.rsplit(".", 1)[0]
            ns_bo_files[base] = ns_bo_files.get(base, [])
            ns_bo_files[base].append((ticker, f))
        elif not ticker.startswith("^"):
            bare_files[ticker] = f

    print(f"\nPhase 2: Bare-ticker analysis")
    print(f"  .NS/.BO files: {sum(len(v) for v in ns_bo_files.values())}")
    print(f"  Bare files: {len(bare_files)}")

    # ── Phase 3: Delete duplicates (bare tickers that have .NS/.BO version) ──
    duplicates = []
    truly_lost = []

    for bare_ticker, bare_fname in bare_files.items():
        if bare_ticker in ns_bo_files:
            duplicates.append((bare_ticker, bare_fname))
        else:
            truly_lost.append((bare_ticker, bare_fname))

    dup_size = sum(
        os.path.getsize(os.path.join(CACHE_DIR, f))
        for _, f in duplicates if os.path.exists(os.path.join(CACHE_DIR, f))
    )
    print(f"\nPhase 3: Duplicate bare files (have .NS/.BO counterpart)")
    print(f"  {len(duplicates)} duplicates, {dup_size / 1024 / 1024:.1f} MB")

    deleted_dup = 0
    for bare_ticker, bare_fname in duplicates:
        fp = os.path.join(CACHE_DIR, bare_fname)
        if dry:
            pass
        else:
            os.remove(fp)
        deleted_dup += 1

    if deleted_dup:
        action = "would delete" if dry else "deleted"
        print(f"  {action} {deleted_dup} duplicate bare files")

    # ── Phase 4: Rename truly lost bare tickers to .NS ───────────────────────
    print(f"\nPhase 4: Truly lost bare tickers (no .NS/.BO counterpart)")
    print(f"  {len(truly_lost)} tickers to rename")

    renamed = 0
    skipped = 0
    for bare_ticker, bare_fname in truly_lost:
        new_ticker = bare_ticker + ".NS"
        new_fname = _cache_filename(new_ticker, "1d")
        old_fp = os.path.join(CACHE_DIR, bare_fname)
        new_fp = os.path.join(CACHE_DIR, new_fname)

        if os.path.exists(new_fp):
            skipped += 1
            continue

        if dry:
            if renamed < 10:
                print(f"    {bare_ticker} → {new_ticker}")
        else:
            try:
                with gzip.open(old_fp, "rt") as f:
                    content = f.read()
                with gzip.open(new_fp, "wt") as f:
                    f.write(content)
                os.remove(old_fp)
            except Exception as e:
                print(f"    ERROR renaming {bare_ticker}: {e}")
                continue
        renamed += 1

    action = "would rename" if dry else "renamed"
    print(f"  {action} {renamed} files to .NS convention")
    if skipped:
        print(f"  skipped {skipped} (target .NS file already exists)")

    # ── Summary ──────────────────────────────────────────────────────────────
    total_freed = pkl_size + dup_size
    print(f"\n{'=== DRY RUN SUMMARY ===' if dry else '=== CLEANUP COMPLETE ==='}")
    print(f"  .pkl files removed:      {deleted_pkl} ({pkl_size / 1024 / 1024:.1f} MB)")
    print(f"  Duplicate bare removed:  {deleted_dup} ({dup_size / 1024 / 1024:.1f} MB)")
    print(f"  Lost bare renamed to NS: {renamed}")
    print(f"  Total space freed:       {total_freed / 1024 / 1024:.1f} MB")

    if dry:
        print(f"\nRun without --dry-run to execute these changes.")


if __name__ == "__main__":
    main()
