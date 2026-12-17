"""
tradingcharts/insider.py — insider-trade data for the chart's Insider indicator.

Merges two exchange feeds into one de-duplicated store (.cache/insider/trades.csv):
  - NSE  PIT Form C filings, fetched and parsed by BulkBlock.InsiderTrades
         (/api/corporates-pit-gg + one XBRL file per filing).
  - BSE  Reg 7(2) disclosures, /api/getCorp_Regulation_ng/w. This is the only
         source for BSE-only companies. Dual-listed companies file with both
         exchanges, so the same trade arrives twice and is merged (source NSE+BSE).

Request path (lookup) only reads memory. All network I/O runs in daemon threads:
  run_forever()  boot + every 6h: NSE window (first run backfills
                 INSIDER_NSE_BACKFILL_DAYS, default 180) and BSE "latest" feed.
  per-scrip job  started by the first lookup of a BSE-listed symbol (then at most
                 once per 24h): that scrip's BSE history, INSIDER_BSE_HISTORY_DAYS
                 (default 1825) back.

BSE API quirks (measured Dec 2026): dates are YYYYMMDD with Isdefault=2; every call
returns at most 25 rows, so saturated windows are split; "all scrips + date range"
answers inconsistently, so history is pulled per scrip and the Isdefault=1 feed
(all scrips, ~6 months) is the daily top-up. Rows carry no ISIN, only a scrip code.

Public row keys (lookup): d trade date, a action (Buy/Sell/Pledge/Pledge Revoke/
Pledge Invoke), mc mode class (market/issue/other/pledge), m mode, g person group
(promoter/director/other), p person, c category, q shares, v value in rupees,
px average price, pph % of prior holding, s source, x venue the trade ran on.
"""
import csv
import datetime
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DIR = os.path.join(_ROOT, ".cache", "insider")
STORE_FILE = os.path.join(_DIR, "trades.csv")
META_FILE = os.path.join(_DIR, "trades_meta.json")

SYMBOL_RE = re.compile(r"^[A-Z0-9&._\-]{1,30}$")

NSE_BACKFILL_DAYS = int(os.environ.get("INSIDER_NSE_BACKFILL_DAYS", "180"))
BSE_HISTORY_DAYS = int(os.environ.get("INSIDER_BSE_HISTORY_DAYS", "1825"))
REFRESH_EVERY_SEC = 6 * 3600
BSE_SCRIP_TTL_SEC = 24 * 3600
BSE_EMPTY_TTL_SEC = 3600
BSE_SCRIP_RETRY_SEC = 600
BSE_URL = "https://api.bseindia.com/BseIndiaAPI/api/getCorp_Regulation_ng/w"
BSE_ROW_CAP = 25
BSE_MAX_CALLS = 16
BSE_TIMEOUT = 20
MAX_PENDING_SCRIPS = 50

COLS = ["date", "symbol", "isin", "company", "person", "category", "grp", "action",
        "mode", "mclass", "qty", "value", "price", "pph", "source", "venue"]
_NUM_COLS = ("qty", "value", "price", "pph")
_ACTIONS = ("Buy", "Sell", "Pledge", "Pledge Revoke", "Pledge Invoke")
_BSE_ACTION = {"Acquisition": "Buy", "Disposal": "Sell", "Pledge": "Pledge",
               "Revoke": "Pledge Revoke", "Invoke": "Pledge Invoke"}

_lock = threading.RLock()
_rows = None          # dedupe key -> row
_by_symbol = {}       # SYMBOL -> [row, ...] sorted by date
_meta = None
_inflight = set()     # BSE scrip codes being fetched
_bse_symbols = None   # BSE scrip code -> symbol
_refresh_lock = threading.Lock()
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="insider-bse")


# ─────────────────────────── normalisation ──────────────────────────────────

def _log(msg):
    print("[insider] " + msg, flush=True)


def _f(v):
    try:
        x = float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return x if x == x else None


def _iso(v):
    """YYYY-MM-DD from an ISO or 'dd-Mon-yyyy' string; '' if unusable."""
    s = str(v or "")
    m = re.search(r"\d{4}-\d{2}-\d{2}", s)
    if m:
        out = m.group(0)
    else:
        m = re.search(r"\d{2}-[A-Za-z]{3}-\d{4}", s)
        if not m:
            return ""
        try:
            out = datetime.datetime.strptime(m.group(0).title(), "%d-%b-%Y").strftime("%Y-%m-%d")
        except ValueError:
            return ""
    try:
        d = datetime.date.fromisoformat(out)
    except ValueError:
        return ""
    if d.year < 2000 or d > datetime.date.today() + datetime.timedelta(days=2):
        return ""
    return out


def _grp(category):
    c = str(category or "").lower()
    if "promoter" in c:
        return "promoter"
    if "director" in c or "kmp" in c or "key manag" in c:
        return "director"
    return "other"


def _mclass(action, mode):
    if action.startswith("Pledge"):
        return "pledge"
    m = str(mode or "").strip().lower()
    if m.startswith("market"):
        return "market"
    if m in ("esop", "allotment"):
        return "issue"
    return "other"


def _person_key(name):
    s = str(name or "").lower().replace("limited", "ltd").replace("private", "pvt")
    return re.sub(r"[^a-z0-9]", "", s)


def _key(r):
    return (_person_key(r["person"]), r["date"], round(r["qty"] or 0),
            round(r["value"] or 0), r["action"])


def _row(date, symbol, isin, company, person, category, action, mode, qty, value,
         price, pph, source, venue):
    mode = str(mode or "").strip()
    if mode.lower().replace(" ", "-") == "inter-se-transfer":
        mode = "Inter-se-Transfer"
    return {"date": date, "symbol": str(symbol or "").upper(), "isin": isin or "",
            "company": company or "", "person": str(person or "").strip(),
            "category": str(category or "").strip(), "grp": _grp(category),
            "action": action, "mode": mode, "mclass": _mclass(action, mode),
            "qty": qty, "value": value, "price": price, "pph": pph,
            "source": source, "venue": str(venue or "").strip()}


def _from_nse(r):
    action = str(r.get("Action") or "").strip()
    date = _iso(r.get("Trade From")) or _iso(r.get("Trade To")) or _iso(r.get("Filed"))
    symbol = r.get("Symbol")
    if action not in _ACTIONS or not date or not symbol:
        return None
    return _row(date, symbol, r.get("ISIN"), r.get("Company"), r.get("Person"),
                r.get("Category"), action, r.get("Mode"), _f(r.get("Qty")),
                _f(r.get("Value (Rs)")), _f(r.get("Avg Price")),
                _f(r.get("% of Prior Holding")), "NSE", r.get("Exchange"))


def _from_bse(r):
    action = _BSE_ACTION.get(str(r.get("Fld_TransactionType") or "").strip())
    date = _iso(r.get("Fld_FromDate")) or _iso(r.get("Fld_ToDate")) or _iso(r.get("Fld_DateIntimation"))
    symbol = _bse_symbol_map().get(str(r.get("Fld_ScripCode") or "").strip())
    if not action or not date or not symbol:
        return None
    qty, value = _f(r.get("Fld_SecurityNo")), _f(r.get("Fld_SecurityValue"))
    prior = _f(r.get("Fld_SecurityNoPrior"))
    return _row(date, symbol, "", r.get("Companyname"), r.get("Fld_PromoterName"),
                r.get("Fld_PersonCatgName"), action,
                r.get("ModeOfAquisation") or r.get("Fld_ModeofAcquisition"), qty, value,
                round(value / qty, 2) if qty and value else None,
                round(qty / prior * 100, 2) if qty and prior else None,
                "BSE", r.get("Fld_TradeExchange"))


def _bse_symbol_map():
    global _bse_symbols
    if _bse_symbols is None:
        out = {}
        try:
            from angel_client import _load_scrip_master
            df = _load_scrip_master()
            sub = df[df["exch_seg"] == "BSE"]
            for tok, sym in zip(sub["token"], sub["symbol"]):
                base = str(sym).strip().upper().split("-", 1)[0]
                if base:
                    out[str(tok).strip()] = base
        except Exception as e:
            _log("BSE scrip master unavailable: %s" % e)
            return {}
        _bse_symbols = out
    return _bse_symbols


# ─────────────────────────── store ──────────────────────────────────────────

def _merge(old, new):
    """Same trade seen twice: keep the NSE row (has ISIN) and fill gaps from BSE."""
    if old["source"] == new["source"]:
        return new
    nse, bse = (old, new) if old["source"].startswith("NSE") else (new, old)
    out = dict(nse)
    for k in ("price", "pph", "isin", "venue"):
        if not out.get(k):
            out[k] = bse.get(k)
    out["source"] = "NSE+BSE"
    return out


def _reindex():
    idx = {}
    for r in _rows.values():
        idx.setdefault(r["symbol"], []).append(r)
    for lst in idx.values():
        lst.sort(key=lambda r: r["date"])
    _by_symbol.clear()
    _by_symbol.update(idx)


def _ensure_loaded():
    global _rows, _meta
    if _rows is not None:
        return
    _rows, _meta = {}, {}
    try:
        with open(META_FILE) as fh:
            _meta = json.load(fh)
    except (OSError, ValueError):
        pass
    try:
        with open(STORE_FILE, newline="") as fh:
            for rec in csv.DictReader(fh):
                for c in _NUM_COLS:
                    rec[c] = _f(rec.get(c))
                _rows[_key(rec)] = rec
    except OSError:
        pass
    _reindex()


def _atomic_write(path, writer):
    os.makedirs(_DIR, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", newline="") as fh:
        writer(fh)
    os.replace(tmp, path)


def _write_store():
    def w(fh):
        out = csv.DictWriter(fh, fieldnames=COLS, extrasaction="ignore")
        out.writeheader()
        for r in _rows.values():
            out.writerow({c: ("" if r.get(c) is None else r[c]) for c in COLS})
    _atomic_write(STORE_FILE, w)


def _save_meta():
    _atomic_write(META_FILE, lambda fh: json.dump(_meta, fh))


def _commit(new_rows):
    if not new_rows:
        return 0
    with _lock:
        _ensure_loaded()
        added = 0
        for r in new_rows:
            k = _key(r)
            old = _rows.get(k)
            if old is None:
                _rows[k] = r
                added += 1
            else:
                _rows[k] = _merge(old, r)
        _reindex()
        _write_store()
    return added


def _note(source, error=None):
    """Record the outcome of one source for /api/health; success clears it."""
    with _lock:
        _ensure_loaded()
        errs = _meta.setdefault("errors", {})
        if error is None:
            errs.pop(source, None)
            _meta[source + "_ok"] = time.time()
        else:
            errs[source] = "%s %s" % (time.strftime("%Y-%m-%d %H:%M"), str(error)[:160])
            _log("%s sync failed: %s" % (source.upper(), error))
        _save_meta()


# ─────────────────────────── BSE ────────────────────────────────────────────

def _bse_call(params):
    from exchange_http import get_bse_client
    base = {"scripCode": "", "Regulation": "", "fromDT": "", "ToDate": "", "Isdefault": "1"}
    base.update(params)
    data = get_bse_client().get_json(BSE_URL, params=base, timeout=BSE_TIMEOUT)
    table = data.get("Table") if isinstance(data, dict) else None
    return [n for n in (_from_bse(r) for r in (table or [])) if n]


def _bse_history(code):
    """One scrip's insider trades; windows that hit the 25-row cap are halved."""
    today = datetime.date.today()
    start = today - datetime.timedelta(days=BSE_HISTORY_DAYS)
    out, calls = [], [0]
    one = datetime.timedelta(days=1)

    def window(a, b):
        if calls[0] >= BSE_MAX_CALLS:
            return
        calls[0] += 1
        rows = _bse_call({"scripCode": code, "Isdefault": "2",
                          "fromDT": a.strftime("%Y%m%d"), "ToDate": b.strftime("%Y%m%d")})
        out.extend(rows)
        if len(rows) >= BSE_ROW_CAP and (b - a).days > 30:
            mid = a + (b - a) // 2
            window(a, mid)
            window(mid + one, b)

    cursor = today
    while cursor > start:
        a = max(start, cursor - datetime.timedelta(days=364))
        window(a, cursor)
        cursor = a - one
    return out


def _bse_scrip_job(code):
    err, n = None, 0
    try:
        rows = _bse_history(code)
        if not rows:
            # BSE sometimes answers a valid scrip with an empty table; look twice.
            time.sleep(3)
            rows = _bse_history(code)
        n = len(rows)
        _commit(rows)
    except Exception as e:
        err = e
        _log("BSE scrip %s failed: %s" % (code, e))
    else:
        _log("BSE scrip %s: %d rows" % (code, n))
    with _lock:
        _meta.setdefault("bse_scrips", {})[code] = {"ts": time.time(), "ok": err is None, "n": n}
        _inflight.discard(code)
        _save_meta()


def _bse_code(symbol):
    try:
        from angel_client import _parse_ticker
        exch, tok = _parse_ticker("BSE:" + symbol)
        return str(tok) if exch and tok else None
    except Exception:
        return None


def _kick_bse(code):
    """Start a background history fetch for this scrip if stale. True if one is
    running or just started."""
    with _lock:
        _ensure_loaded()
        if code in _inflight:
            return True
        ent = _meta.get("bse_scrips", {}).get(code)
        if ent and ent.get("ok") and ent.get("n"):
            ttl = BSE_SCRIP_TTL_SEC
        elif ent and ent.get("ok") and "n" in ent:
            ttl = BSE_EMPTY_TTL_SEC       # confirmed empty twice; recheck hourly
        else:
            ttl = BSE_SCRIP_RETRY_SEC     # failed (or recorded before counts existed)
        if ent and time.time() - ent["ts"] < ttl:
            return False
        if len(_inflight) >= MAX_PENDING_SCRIPS:
            return False
        _inflight.add(code)
    _pool.submit(_bse_scrip_job, code)
    return True


# ─────────────────────────── NSE ────────────────────────────────────────────

def _chunks(a, b, days=30):
    step, one = datetime.timedelta(days=days - 1), datetime.timedelta(days=1)
    while a <= b:
        end = min(b, a + step)
        yield a, end
        a = end + one


def _nse_windows(today):
    start = today - datetime.timedelta(days=NSE_BACKFILL_DAYS)
    lo, hi = _meta.get("nse_from"), _meta.get("nse_to")
    if not lo or not hi:
        return list(_chunks(start, today))
    lo_d, hi_d = datetime.date.fromisoformat(lo), datetime.date.fromisoformat(hi)
    wins = []
    if start < lo_d:
        wins += list(_chunks(start, lo_d))
    wins += list(_chunks(max(hi_d - datetime.timedelta(days=3), start), today))
    return wins


def _sync_nse():
    import BulkBlock  # heavy import, background thread only
    it = BulkBlock.InsiderTrades()
    with _lock:
        _ensure_loaded()
        wins = _nse_windows(datetime.date.today())
    for a, b in wins:
        filings = it.fetch_pit_filings(a, b)
        rows, failed = it.fetch_pit_rows(filings)
        added = _commit([n for n in (_from_nse(r) for r in rows) if n])
        with _lock:
            lo, hi = _meta.get("nse_from"), _meta.get("nse_to")
            _meta["nse_from"] = min(a.isoformat(), lo) if lo else a.isoformat()
            _meta["nse_to"] = max(b.isoformat(), hi) if hi else b.isoformat()
            _save_meta()
        _log("NSE %s..%s: %d filings, +%d rows, %d unparsed"
              % (a, b, len(filings), added, len(failed)))
        time.sleep(1)


# ─────────────────────────── public API ─────────────────────────────────────

def refresh_once():
    """NSE window then BSE latest feed. Each source fails independently."""
    if not _refresh_lock.acquire(blocking=False):
        return
    try:
        try:
            _sync_nse()
            _note("nse")
        except Exception as e:
            _note("nse", e)
        try:
            n = _commit(_bse_call({"Isdefault": "1"}))
            _log("BSE latest feed: +%d rows" % n)
            _note("bse")
        except Exception as e:
            _note("bse", e)
    finally:
        _refresh_lock.release()


def run_forever():
    time.sleep(20)  # let boot, Angel session and first paint settle
    while True:
        try:
            refresh_once()
        except Exception as e:
            _log("refresh crashed: %s" % e)
        time.sleep(REFRESH_EVERY_SEC)


def _public(r):
    return {"d": r["date"], "a": r["action"], "mc": r["mclass"], "m": r["mode"],
            "g": r["grp"], "p": r["person"], "c": r["category"], "q": r["qty"],
            "v": r["value"], "px": r["price"], "pph": r["pph"], "s": r["source"],
            "x": r["venue"]}


def lookup(symbol):
    """Stored insider trades for one symbol (caller validates it against SYMBOL_RE).
    `refreshing` is true while a BSE history fetch for this scrip is running."""
    sym = symbol.upper()
    code = _bse_code(sym)
    refreshing = _kick_bse(code) if code else False
    with _lock:
        _ensure_loaded()
        rows = [_public(r) for r in _by_symbol.get(sym, ())]
        cov = {"nse_from": _meta.get("nse_from"), "nse_to": _meta.get("nse_to")}
    return {"symbol": sym, "rows": rows, "refreshing": refreshing,
            "bse_listed": bool(code), "coverage": cov}


def status():
    """Small dict for /api/health. Never raises, never blocks on I/O."""
    try:
        with _lock:
            _ensure_loaded()
            return {"rows": len(_rows), "symbols": len(_by_symbol),
                    "nse_from": _meta.get("nse_from"), "nse_to": _meta.get("nse_to"),
                    "pending_bse": len(_inflight),
                    "errors": dict(_meta.get("errors", {}))}
    except Exception as e:
        return {"error": str(e)[:120]}
