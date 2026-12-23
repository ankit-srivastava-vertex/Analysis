"""
bhavcopy_topup.py — fill the newest closed sessions of a cached daily series
from NSE's bhavcopy instead of one Angel call per stock
===========================================================================

SUMMARY
-------
`ohlcv_cache` keeps one daily-bar file per symbol. Each day, to learn the one
or two sessions it is missing, it used to ask Angel One about EVERY symbol (one
call each, ~0.6/s under Angel's rate limit: ~25 min for ~1,000 symbols). NSE
publishes every stock's bar for a session in a single file, the "bhavcopy"
(`sec_bhavdata_full_DDMMYYYY.csv`, ~0.4 MB, ~3,500 rows). This module reads
that file and hands `ohlcv_cache.get()` the missing rows, so Angel is only
asked about the symbols that genuinely need it.

It ADDS closed sessions that are not stored yet. It never replaces a stored bar.
The long history already stored (adjusted for splits/bonuses by Angel) is left
exactly as it is.

WHERE IT IS USED
----------------
One hook in `ohlcv_cache.get()`, in the "trailing overlap" case (the cache holds
the symbol and only its newest days are missing). Nothing else changes: not
angel_client, not data_provider, not any script. Everything that downloads
daily bars through the cache gets the speed-up automatically.

THE RULES (every one falls back to the unchanged Angel path)
------------------------------------------------------------
`extend()` returns new rows only when ALL of these hold; otherwise it returns
None and the cache does exactly what it did before this module existed:

  1. Enabled (BHAVCOPY_TOPUP not 0/false/no/off — ON by default).
  2. The ticker is an NSE stock (`XXX.NS`, not an index, not `.BO`) with a row
     in the bhavcopy (series EQ, BE, BZ, SM or ST).
  3. No live bar is wanted: not (requested end >= today AND NSE is open now,
     Mon-Fri 09:00-15:45 IST). Bhavcopy has no partial days; a caller that wants
     the running session still gets it from Angel.
  4. The symbol is not due its Angel re-check (ROTATION, below).
  5. At most MAX_GAP_SESSIONS weekday sessions are missing.
  6. Every missing session up to the newest one has a published file. A weekday
     with no file BEFORE a later file is a holiday (remembered in holidays.json);
     a missing file AFTER the newest published one means "not published yet" and
     is never guessed.
  7. The symbol has a row on every session it is asked to fill.
  8. CONTINUITY: the file's own PREV_CLOSE for the first new session equals the
     last close we store (within 0.15% or half a rupee-tick), and each later
     session's PREV_CLOSE equals the previous session's close. Bhavcopy prices are
     RAW while the stored history is split/bonus-adjusted; a split, bonus or any
     restatement breaks this equality, so the symbol is sent to Angel, whose
     overlap sweep restates the history. This check needs no corporate-action
     feed: the file carries the evidence.

ROTATION (BHAVCOPY_REVERIFY_DAYS, default 3)
--------------------------------------------
Bhavcopy rows are official, but a vendor can restate recent bars. So each symbol
is still swept by Angel on its own rotation day (a stable hash puts ~1/N of all
symbols on each day) and whenever its last Angel sweep (`refreshed`, already
stored in the cache file header) is N days old. A restatement is therefore picked
up within N days. Setting it larger saves Angel calls; smaller is stricter.

STORAGE
-------
`data/bhavcopy/sec_bhavdata_full_YYYYMMDD.csv` — each day's raw file, kept
permanently (~0.4 MB/day), written atomically only after validation (required
columns, >=1000 rows, DATE1 equals the requested day). `holidays.json` records
confirmed non-trading weekdays so they are not requested again. Per-process
counters are appended to `topup_log.jsonl` on exit (no console output).

FAILURE BEHAVIOUR
-----------------
Never fatal. A blocked or failing download (403/429/5xx/timeout) falls back to
Angel; three consecutive failures pause downloads for 5 minutes so NSE is not
hammered. Any exception inside `extend()` is caught by the hook.

CONFIG (environment)
--------------------
  BHAVCOPY_TOPUP=0            kill switch (everything reverts to Angel)
  BHAVCOPY_REVERIFY_DAYS=3    Angel re-check cycle per symbol
  BHAVCOPY_MAX_GAP=10         most weekday sessions this will fill at once
  BHAVCOPY_DIR=...            override the storage folder
"""
from __future__ import annotations

import atexit
import datetime
import hashlib
import io
import json
import os
import threading
import time
from collections import Counter

import pandas as pd

try:
    import requests
except Exception:                                   # pragma: no cover
    requests = None

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BHAV_DIR = os.environ.get("BHAVCOPY_DIR", os.path.join(SCRIPT_DIR, "data", "bhavcopy"))
BHAV_URL = "https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_%s.csv"
_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

REVERIFY_DAYS = max(1, int(os.environ.get("BHAVCOPY_REVERIFY_DAYS", "3")))
MAX_GAP_SESSIONS = int(os.environ.get("BHAVCOPY_MAX_GAP", "10"))
CONTINUITY_REL = 0.0015            # 0.15% — NSE prints closes to 2 decimals
CONTINUITY_ABS = 0.011             # ...so one paisa of rounding always passes
MIN_RAW_ROWS = 1000                # a real file has ~3,500
_SERIES_ORDER = ("EQ", "BE", "BZ", "SM", "ST")
_REQUIRED = ("SYMBOL", "SERIES", "DATE1", "PREV_CLOSE", "OPEN_PRICE",
             "HIGH_PRICE", "LOW_PRICE", "CLOSE_PRICE", "TTL_TRD_QNTY")
_IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
_OHLCV = ["Open", "High", "Low", "Close", "Volume"]
_RETRY_MISSING_SEC = 600           # re-ask for an unpublished day after 10 min
_BREAKER_FAILS = 3
_BREAKER_PAUSE_SEC = 300

STATS: Counter = Counter()
_lock = threading.RLock()            # re-entrant: _download() counts while holding it
_day_locks: dict = {}
_days: dict = {}                   # date -> (DataFrame | None, checked_epoch)
_fail_streak = 0
_paused_until = 0.0
_holidays: "set[str] | None" = None


# ───────────────────────────── configuration ──────────────────────────────
def enabled() -> bool:
    """ON unless BHAVCOPY_TOPUP is explicitly falsey."""
    return os.environ.get("BHAVCOPY_TOPUP", "1").strip().lower() \
        not in ("0", "false", "no", "off", "")


def _count(key: str) -> None:
    with _lock:
        STATS[key] += 1


# ───────────────────────────── holidays ───────────────────────────────────
def _holiday_path() -> str:
    return os.path.join(BHAV_DIR, "holidays.json")


def _load_holidays() -> "set[str]":
    global _holidays
    with _lock:
        if _holidays is None:
            try:
                with open(_holiday_path(), encoding="utf-8") as fh:
                    _holidays = set(json.load(fh))
            except (OSError, ValueError):
                _holidays = set()
        return _holidays


def _add_holidays(days: "list[datetime.date]") -> None:
    hol = _load_holidays()
    new = {d.isoformat() for d in days} - hol
    if not new:
        return
    with _lock:
        hol |= new
        try:
            os.makedirs(BHAV_DIR, exist_ok=True)
            tmp = _holiday_path() + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(sorted(hol), fh)
            os.replace(tmp, _holiday_path())
        except OSError:
            pass


# ───────────────────────── one day's file ─────────────────────────────────
def _day_path(d: datetime.date) -> str:
    return os.path.join(BHAV_DIR, "sec_bhavdata_full_%s.csv" % d.strftime("%Y%m%d"))


def _parse(text: str, d: datetime.date) -> "pd.DataFrame | None":
    """Validate and reshape one raw bhavcopy into a SYMBOL-indexed frame.

    None if it is not a genuine file for `d` (wrong columns, too few rows, or a
    DATE1 that is not `d` — NSE has served another day's file before)."""
    try:
        raw = pd.read_csv(io.StringIO(text), skipinitialspace=True)
    except Exception:
        return None
    raw.columns = [str(c).strip() for c in raw.columns]
    if any(c not in raw.columns for c in _REQUIRED) or len(raw) < MIN_RAW_ROWS:
        return None
    try:
        dates = pd.to_datetime(raw["DATE1"].astype(str).str.strip(),
                               format="%d-%b-%Y", errors="coerce")
    except Exception:
        return None
    if dates.dropna().empty or dates.dropna().mode().iloc[0].date() != d:
        return None
    raw["SYMBOL"] = raw["SYMBOL"].astype(str).str.strip()
    raw["SERIES"] = raw["SERIES"].astype(str).str.strip()
    raw = raw[raw["SERIES"].isin(_SERIES_ORDER)].copy()
    raw["_o"] = raw["SERIES"].map({s: i for i, s in enumerate(_SERIES_ORDER)})
    raw = raw.sort_values("_o").drop_duplicates("SYMBOL").set_index("SYMBOL")
    out = pd.DataFrame({
        "Open": pd.to_numeric(raw["OPEN_PRICE"], errors="coerce"),
        "High": pd.to_numeric(raw["HIGH_PRICE"], errors="coerce"),
        "Low": pd.to_numeric(raw["LOW_PRICE"], errors="coerce"),
        "Close": pd.to_numeric(raw["CLOSE_PRICE"], errors="coerce"),
        "Volume": pd.to_numeric(raw["TTL_TRD_QNTY"], errors="coerce"),
        "PrevClose": pd.to_numeric(raw["PREV_CLOSE"], errors="coerce"),
    })
    out = out.dropna(subset=["Open", "High", "Low", "Close", "PrevClose"])
    out = out[(out["Close"] > 0) & (out["PrevClose"] > 0) & (out["High"] >= out["Low"])]
    out["Volume"] = out["Volume"].fillna(0.0)
    return out


def _download(d: datetime.date) -> "str | None":
    """One day's raw text, or None (missing, blocked or failing). Never raises."""
    global _fail_streak, _paused_until
    if requests is None or time.time() < _paused_until:
        return None
    url = BHAV_URL % d.strftime("%d%m%Y")
    for attempt in range(3):
        try:
            r = requests.get(url, timeout=30, headers={
                "User-Agent": _UA, "Referer": "https://www.nseindia.com/",
                "Accept": "text/csv,*/*"})
        except Exception:
            r = None
        if r is not None and r.status_code == 200 and len(r.content) > 2000:
            with _lock:
                _fail_streak = 0
            return r.text
        if r is not None and r.status_code == 404:
            with _lock:
                _fail_streak = 0                      # a clean "not there"
            return None
        time.sleep(1.0 + 2.0 * attempt)               # 403 / 429 / 5xx / timeout
    with _lock:
        _fail_streak += 1
        if _fail_streak >= _BREAKER_FAILS:
            _paused_until = time.time() + _BREAKER_PAUSE_SEC
            _fail_streak = 0
            _count("download_paused")
    _count("download_failed")
    return None


def get_day(d: datetime.date) -> "pd.DataFrame | None":
    """The validated bhavcopy frame for session `d`, or None if unavailable.

    Disk first (permanent store), then NSE. One request per missing day per
    process, however many threads ask; an unavailable day is re-asked after 10
    minutes so a long-running process notices when it is published."""
    with _lock:
        lk = _day_locks.setdefault(d, threading.Lock())
    with lk:
        hit = _days.get(d)
        if hit is not None:
            df, at = hit
            if df is not None or time.time() - at < _RETRY_MISSING_SEC:
                return df
        df = None
        path = _day_path(d)
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    df = _parse(fh.read(), d)
            except OSError:
                df = None
            if df is None:                            # corrupt on disk: re-fetch
                try:
                    os.remove(path)
                except OSError:
                    pass
        if df is None:
            text = _download(d)
            if text is not None:
                df = _parse(text, d)
                if df is not None:
                    try:
                        os.makedirs(BHAV_DIR, exist_ok=True)
                        tmp = path + ".tmp.%d" % os.getpid()
                        with open(tmp, "w", encoding="utf-8") as fh:
                            fh.write(text)
                        os.replace(tmp, path)
                        _count("day_downloaded")
                    except OSError:
                        pass
                else:
                    _count("download_invalid")
        with _lock:
            _days[d] = (df, time.time())
            if len(_days) > 40:                       # bound memory in servers
                for k in sorted(_days)[:10]:
                    _days.pop(k, None)
        return df


# ─────────────────────────── decisions ────────────────────────────────────
def live_bar_possible(end_d: datetime.date, now: "datetime.datetime | None" = None) -> bool:
    """Might the caller want the RUNNING session? True when the requested end
    is today and NSE is open now (Mon-Fri 09:00-15:45 IST). Bhavcopy has no
    partial days, so the caller then keeps the Angel path."""
    now = now or datetime.datetime.now(_IST)
    if end_d < now.date() or now.weekday() >= 5:
        return False
    return (9, 0) <= (now.hour, now.minute) < (15, 45)


def rotation_due(ticker: str, refreshed, today: datetime.date) -> bool:
    """Is it this symbol's turn for a real Angel sweep?

    `refreshed` is the date of its last Angel overlap sweep (stored in the cache
    file). Due when never swept, when that was REVERIFY_DAYS or more ago, or on
    the symbol's own slot day (a stable hash of the ticker), which spreads the
    load evenly instead of everything falling due together."""
    if refreshed is None:
        return True
    if (today - refreshed).days >= REVERIFY_DAYS:
        return True
    slot = int(hashlib.sha1(ticker.encode("utf-8")).hexdigest()[:8], 16) % REVERIFY_DAYS
    return today.toordinal() % REVERIFY_DAYS == slot and refreshed < today


def _close_enough(stored: float, prev_close: float) -> bool:
    return abs(stored - prev_close) <= max(CONTINUITY_REL * abs(prev_close),
                                           CONTINUITY_ABS)


def _fallback(reason: str):
    _count("angel:" + reason)
    return None


def extend(ticker: str, interval: str, cached: pd.DataFrame, upto: datetime.date,
           refreshed, today: datetime.date, end_d: datetime.date,
           now: "datetime.datetime | None" = None):
    """New bars for `ticker` from the bhavcopy, an empty frame if nothing is
    missing, or None meaning "use the Angel path" (see the module rules).

    `cached` is the stored frame (non-empty), `upto` the newest session to fill
    (min of the request end and the last closed session), `refreshed` the date of
    the symbol's last Angel sweep, `end_d` the caller's requested end."""
    if not enabled() or interval != "1d" or cached is None or cached.empty:
        return None
    t = str(ticker)
    if t.startswith("^") or not t.endswith(".NS"):
        return _fallback("not an NSE stock")
    if live_bar_possible(end_d, now):
        return _fallback("live bar wanted")
    if rotation_due(t, refreshed, today):
        return _fallback("rotation due")
    symbol = t[:-3]
    cmax = cached.index.max().date()
    holidays = _load_holidays()
    days = []
    d = cmax + datetime.timedelta(days=1)
    while d <= upto:
        if d.weekday() < 5 and d.isoformat() not in holidays:
            days.append(d)
        d += datetime.timedelta(days=1)
    if not days:
        _count("covered")
        return pd.DataFrame(columns=_OHLCV)
    if len(days) > MAX_GAP_SESSIONS:
        return _fallback("gap too large")

    frames = {d: get_day(d) for d in days}
    have = [d for d in days if frames[d] is not None]
    if not have:
        return _fallback("not published")
    if any(d > have[-1] for d in days):
        return _fallback("newest session not published")
    gone = [d for d in days if frames[d] is None]     # all before a later file
    if gone:
        _add_holidays(gone)

    prev = float(cached["Close"].iloc[-1])
    rows = []
    for d in have:
        fr = frames[d]
        if symbol not in fr.index:
            return _fallback("symbol absent that day")
        r = fr.loc[symbol]
        if not _close_enough(prev, float(r["PrevClose"])):
            return _fallback("continuity broken (split/bonus/restatement)")
        rows.append((pd.Timestamp(d), float(r["Open"]), float(r["High"]),
                     float(r["Low"]), float(r["Close"]), float(r["Volume"])))
        prev = float(r["Close"])
    out = pd.DataFrame(rows, columns=["Date"] + _OHLCV).set_index("Date")
    _count("extended")
    STATS["rows_added"] += len(out)
    return out


# ───────────────────────────── exit log ───────────────────────────────────
@atexit.register
def _write_log() -> None:
    if not STATS:
        return
    try:
        os.makedirs(BHAV_DIR, exist_ok=True)
        with open(os.path.join(BHAV_DIR, "topup_log.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "when": datetime.datetime.now().isoformat(timespec="seconds"),
                "reverify_days": REVERIFY_DAYS, "stats": dict(STATS)}) + "\n")
    except OSError:
        pass
