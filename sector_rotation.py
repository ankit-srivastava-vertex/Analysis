"""
Sector Rotation Detector — layered confirmation model
=====================================================

SUMMARY
-------
Standalone module (touches no other file in the workspace) that identifies
sector rotation by requiring several *independent* layers to agree, instead of
trusting a single indicator:

  Layer 1  PRICE      Normalised JdK-style RS-Ratio / RS-Momentum (z-scored, so
                      axes mean the same thing for every sector), multi-horizon
                      relative momentum (4/13/26 weeks), and beta-adjusted
                      residual ("alpha") momentum.          Benchmark: Nifty 500.
  Layer 2  BREADTH    Is the move broad or two heavyweights?  % of members above
                      50/200-EMA, % of members out-performing the benchmark,
                      new-52w-high share, equal-weight vs cap-weight index.
  Layer 3  FLOWS      Sector share of total traded value (trend), net up/down
                      traded value (money-flow proxy) and, if available, NSDL
                      fortnightly FPI sector flows as a time series.
  Layer 4  CONTEXT    Relative valuation (sector P/E) and a small macro tilt
                      (INR / Brent / copper).  Current-only: NOT used in the
                      backtest because no point-in-time history exists locally.
  Layer 5  INTENSITY  Market-wide "is rotation happening at all?": rank
                      correlation of sector leadership, leader turnover,
                      cross-sectional dispersion, PCA first-component share.
                      Plus per-sector change-point alarms (t-stat and CUSUM).
           LLM     Optional LLM assistance (see below) - never a data source.
  Layer 6  STATES     Composite score + state machine with hysteresis and a
                      2-week confirmation rule:
                        Early Improving | Improving (unconfirmed) |
                        Confirmed Leading | Leading (narrow) | Exhausting |
                        Weakening (pullback) | Lagging
  Backtest            Walk-forward (all features use data <= t only): rank IC,
                      per-state forward relative returns, event study, and a
                      top-N rotation strategy with costs vs. a 26-week
                      relative-momentum baseline.

DATA (all read-only; no existing file is modified)
--------------------------------------------------
  * data/nse_index_history/*.csv   official NSE index closes (existing cache)
  * .ohlcv_cache/*.csv.gz          per-stock daily OHLCV (existing cache)
  * portfolio/.cache/ind_nifty500list.csv   Nifty 500 industry map
  * index_constituents.json        curated custom sectors
  * .cache/tickertape_pe.csv       current P/E snapshot (optional)
  New files are written only under data/sector_rotation/ and Output/.

UNIVERSES
---------
  nse     30 official NSE sector indices.  Constituent baskets are derived from
          the Nifty 500 industry map (+ name rules / custom sectors for the
          financial sub-sectors).  Baskets are APPROXIMATE proxies of the real
          index membership; sectors with no usable basket (Retail,
          Transportation & Logistics) run on the price layer only.
  custom  The curated sectors in index_constituents.json, built as equal-weight
          indices of their constituents.

USAGE
-----
    python sector_rotation.py                       # nse universe
    python sector_rotation.py --universe custom
    python sector_rotation.py --universe both
    python sector_rotation.py --refresh --start 2015-01-01   # needs network
    python sector_rotation.py --no-backtest -o my_prefix
    python sector_rotation.py --no-llm              # fully deterministic run

OUTPUT
------
    Output/<prefix>_<universe>.xlsx    Summary, Layers, Transitions, Intensity,
                                       Backtest sheets, Methodology
    Output/<prefix>_<universe>.html    RRG, composite, intensity, backtest charts

LIMITATIONS (read before trusting any number)
---------------------------------------------
  * History is bounded by the local index cache (starts 2024-01-01).  Use
    --refresh --start YYYY-MM-DD on a networked machine for a longer sample.
  * Constituent baskets use CURRENT membership -> survivorship / look-ahead
    bias in the breadth and flow layers of the backtest.  The price layer on
    official indices is free of this bias.
  * Sector indices are not directly investable; strategy results ignore
    tracking error and use a flat cost assumption.
  * No signal is "highly accurate".  Expect rank-IC in the low single digits
    (0.03-0.08 in published studies); the model's value is in confirmation,
    not certainty.  This is analysis, not investment advice.
"""

from __future__ import annotations

import argparse
import datetime as dt
import glob
import gzip
import json
import os
import re
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

# ─── Paths ───────────────────────────────────────────────────────────────────

ROOT = Path(__file__).resolve().parent
NSE_CACHE_DIR = ROOT / "data" / "nse_index_history"      # read-only
OHLCV_DIR = ROOT / ".ohlcv_cache"                        # read-only
NIFTY500_CSV = ROOT / "portfolio" / ".cache" / "ind_nifty500list.csv"
CUSTOM_JSON = ROOT / "index_constituents.json"
PE_CSV = ROOT / ".cache" / "tickertape_pe.csv"
OWN_DIR = ROOT / "data" / "sector_rotation"              # written by this module
OUTPUT_DIR = ROOT / "Output"

# ─── Model parameters ────────────────────────────────────────────────────────

BENCH = ("Nifty 500", "NIFTY 500")
Z_WINDOW = 52          # weeks for rolling z-scores
Z_MIN = 26             # min weeks before a z-score is emitted
RRG_SCALE = 2.0        # RS axes = 100 + RRG_SCALE * z
MOM_SPAN = 3           # EMA smoothing of the 4-week RS change
HYST = 0.5             # hysteresis band around 100 (RRG units)
CONFIRM_WEEKS = 2      # weeks a new quadrant must persist
REL_HORIZONS = {4: 0.2, 13: 0.4, 26: 0.4}
BETA_SHRINK = 0.67     # Blume adjustment toward 1
SPLIT_RET = 0.30       # |daily return| above this is treated as a corporate action
TOP_N = 5
LAYER_W = {"price": 0.40, "breadth": 0.25, "flow": 0.20, "context": 0.15}
STATE_ACTION = {
    "Early Improving": "Accumulate - rotation-in forming, confirmed by breadth/flow",
    "Improving (unconfirmed)": "Watchlist - RS turning but breadth/flow not confirming",
    "Confirmed Leading": "Overweight / hold - leadership is broad",
    "Leading (narrow)": "Hold, tighten risk - leadership narrow or composite fading",
    "Exhausting": "Reduce / book profits - momentum and breadth rolling over",
    "Weakening (pullback)": "Hold light - momentum fading, breadth intact",
    "Lagging": "Avoid / underweight",
}

# ─── Sector definitions ──────────────────────────────────────────────────────

# display, niftyindices name
NSE_SECTORS = [
    ("Auto", "NIFTY AUTO"), ("Bank", "NIFTY BANK"),
    ("Private Bank", "NIFTY PVT BANK"), ("PSU Bank", "NIFTY PSU BANK"),
    ("Financial Services", "NIFTY FIN SERVICE"), ("IT", "NIFTY IT"),
    ("FMCG", "NIFTY FMCG"), ("Pharma", "NIFTY PHARMA"),
    ("Healthcare", "NIFTY HEALTHCARE"), ("Metal", "NIFTY METAL"),
    ("Media", "NIFTY MEDIA"), ("Realty", "NIFTY REALTY"),
    ("Energy", "NIFTY ENERGY"), ("Oil & Gas", "NIFTY OIL AND GAS"),
    ("Consumer Durables", "NIFTY CONSR DURBL"),
    ("Capital Goods", "NIFTY CAPITAL GOODS"),
    ("Capital Markets", "NIFTY CAPITAL MARKETS"), ("Cement", "NIFTY CEMENT"),
    ("Chemicals", "NIFTY CHEMICALS"), ("Construction", "NIFTY CONSTRUCTION"),
    ("Consumer Services", "NIFTY CONSUMER SERVICES"),
    ("Commercial & Transport Svcs", "NIFTY COMMERCIAL & TRANSPORT SERVICES"),
    ("Hospitals", "NIFTY HOSPITALS"), ("Housing Finance", "NIFTY HOUSING FINANCE"),
    ("Insurance", "NIFTY INSURANCE"), ("NBFC", "NIFTY NBFC"),
    ("Power", "NIFTY POWER"), ("Retail", "NIFTY RETAIL"),
    ("Telecommunications", "NIFTY TELECOMMUNICATIONS"),
    ("Transportation & Logistics", "NIFTY TRANSPORTATION & LOGISTICS"),
]

_PSU_BANK_RE = (r"state bank of india|bank of baroda|punjab national|canara bank|"
                r"union bank|bank of india|indian bank|indian overseas|uco bank|"
                r"central bank of india|bank of maharashtra|punjab & sind|"
                r"punjab and sind|jammu")
_HOSPITAL_RE = (r"hospital|health ?care|diagnostic|medical|medanta|apollo|fortis|"
                r"narayana|rainbow|aster dm|krishna institute|global health|"
                r"vijaya|thyrocare|metropolis|lal path|dr\.? ?lal")

# sector -> basket rule.  industries: Nifty-500 Industry names (whole bucket
# unless an include/exclude regex on the company name narrows it);
# custom: sectors from index_constituents.json to union in; fpi: True when the
# basket is a whole NSDL/SEBI industry so FPI industry flows are meaningful.
BASKETS = {
    "Auto": dict(ind=["Automobile and Auto Components"], fpi=True),
    "Bank": dict(ind=["Financial Services"], inc=r"\bbank\b", custom=["PrivateBanks"]),
    "Private Bank": dict(ind=["Financial Services"], inc=r"\bbank\b",
                         exc=_PSU_BANK_RE, custom=["PrivateBanks"]),
    "PSU Bank": dict(ind=["Financial Services"], inc=_PSU_BANK_RE),
    "Financial Services": dict(ind=["Financial Services"], fpi=True),
    "IT": dict(ind=["Information Technology"], fpi=True),
    "FMCG": dict(ind=["Fast Moving Consumer Goods"], fpi=True),
    "Pharma": dict(ind=["Healthcare"], exc=_HOSPITAL_RE),
    "Healthcare": dict(ind=["Healthcare"], fpi=True),
    "Metal": dict(ind=["Metals & Mining"], fpi=True),
    "Media": dict(ind=["Media Entertainment & Publication"], fpi=True),
    "Realty": dict(ind=["Realty"], fpi=True),
    "Energy": dict(ind=["Oil Gas & Consumable Fuels", "Power"]),
    "Oil & Gas": dict(ind=["Oil Gas & Consumable Fuels"], fpi=True),
    "Consumer Durables": dict(ind=["Consumer Durables"], fpi=True),
    "Capital Goods": dict(ind=["Capital Goods"], fpi=True),
    "Capital Markets": dict(custom=["Exchange&Brokers", "WealthManagement",
                                    "AssetManagement"]),
    "Cement": dict(ind=["Construction Materials"], fpi=True),
    "Chemicals": dict(ind=["Chemicals"], fpi=True),
    "Construction": dict(ind=["Construction"], fpi=True),
    "Consumer Services": dict(ind=["Consumer Services"], fpi=True),
    "Commercial & Transport Svcs": dict(ind=["Services"], fpi=True),
    "Hospitals": dict(ind=["Healthcare"], inc=_HOSPITAL_RE, custom=["Hospitals"]),
    "Housing Finance": dict(custom=["HousingFinance"]),
    "Insurance": dict(ind=["Financial Services"], inc=r"insurance|life ", custom=["Insurance"]),
    "NBFC": dict(custom=["NBFC"]),
    "Power": dict(ind=["Power"], fpi=True),
    "Telecommunications": dict(ind=["Telecommunication"], fpi=True),
}

# Macro tilt: sector -> {factor: sign}.  Factors are 13-week log changes.
MACRO_SENS = {
    "IT": {"usdinr": +1}, "Pharma": {"usdinr": +1}, "Healthcare": {"usdinr": +0.5},
    "Metal": {"copper": +1}, "Capital Goods": {"copper": +0.5},
    "Energy": {"brent": +1}, "Oil & Gas": {"brent": +1},
    "Auto": {"brent": -0.5}, "Chemicals": {"brent": -0.5},
    "Commercial & Transport Svcs": {"brent": -0.5},
    "Transportation & Logistics": {"brent": -0.5},
    "Consumer Services": {"brent": -0.25},
}

# ─── Generic helpers ─────────────────────────────────────────────────────────


def _slug(name: str) -> str:
    out = name.lower()
    for a, b in ((" ", "_"), ("&", "and"), ("/", "_"), (".", ""), ("-", "_")):
        out = out.replace(a, b)
    while "__" in out:
        out = out.replace("__", "_")
    return out.strip("_")


def cs_z(df: pd.DataFrame, clip: float = 3.0, min_n: int = 5) -> pd.DataFrame:
    """Cross-sectional (row-wise) z-score, clipped; rows with < min_n values -> NaN."""
    m = df.mean(axis=1)
    s = df.std(axis=1, ddof=0).replace(0, np.nan)
    z = df.sub(m, axis=0).div(s, axis=0).clip(-clip, clip)
    z.loc[df.notna().sum(axis=1) < min_n] = np.nan
    return z


def wmean(parts: dict, weights: dict) -> pd.DataFrame | None:
    """NaN-aware weighted mean of same-shaped frames (weights renormalised)."""
    num = den = None
    for key, w in weights.items():
        f = parts.get(key)
        if f is None or not f.notna().to_numpy().any():
            continue
        n = f.fillna(0) * w
        d = f.notna().astype(float) * w
        num = n if num is None else num + n
        den = d if den is None else den + d
    if num is None:
        return None
    return num / den.replace(0, np.nan)


def roll_z(df: pd.DataFrame, win: int = Z_WINDOW, minp: int = Z_MIN) -> pd.DataFrame:
    mu = df.rolling(win, min_periods=minp).mean()
    sd = df.rolling(win, min_periods=minp).std().replace(0, np.nan)
    return (df - mu) / sd


def to_weekly_last(daily: pd.DataFrame | pd.Series) -> pd.DataFrame | pd.Series:
    """Weekly (Fri) close; the final bucket is dated to the last real session."""
    w = daily.resample("W-FRI").last().dropna(how="all")
    last = daily.dropna(how="all").index.max()
    if len(w) and w.index[-1] > last:
        w.index = list(w.index[:-1]) + [last]
    return w


def _fmt_pct(x) -> str:
    return "n/a" if pd.isna(x) else "%+.1f%%" % (100 * x)


# ─── Data layer: index history ───────────────────────────────────────────────


def _read_close_csv(path: Path) -> pd.Series:
    try:
        df = pd.read_csv(path, parse_dates=["Date"])
        return pd.Series(df["Close"].values, index=pd.DatetimeIndex(df["Date"])).sort_index().dropna()
    except Exception:
        return pd.Series(dtype=float)


_NET = {"ok": True}


def _fetch_niftyindices(nifty_name: str, start: dt.date, end: dt.date) -> pd.Series:
    """Daily closes from niftyindices.com in <=1-year chunks.  Empty on failure."""
    if not _NET["ok"]:
        return pd.Series(dtype=float)
    try:
        import requests
    except ImportError:
        return pd.Series(dtype=float)
    url = "https://niftyindices.com/Backpage.aspx/getHistoricaldatatabletoString"
    ref = "https://niftyindices.com/reports/historical-data"
    sess = requests.Session()
    sess.headers.update({"User-Agent": "Mozilla/5.0"})
    try:
        sess.get(ref, timeout=10)
    except Exception:
        _NET["ok"] = False
        print("  [net] niftyindices unreachable - using local caches only")
        return pd.Series(dtype=float)
    out = {}
    cur = start
    while cur <= end:
        nxt = min(cur + dt.timedelta(days=364), end)
        payload = {"cinfo": json.dumps({
            "name": nifty_name, "indexName": nifty_name,
            "startDate": cur.strftime("%d-%b-%Y"), "endDate": nxt.strftime("%d-%b-%Y")})}
        try:
            r = sess.post(url, data=json.dumps(payload), timeout=15, headers={
                "Content-Type": "application/json; charset=UTF-8", "Referer": ref,
                "Origin": "https://niftyindices.com"})
            for row in json.loads(r.json().get("d", "[]")):
                try:
                    d = dt.datetime.strptime(str(row["HistoricalDate"]).strip(), "%d %b %Y")
                    out[pd.Timestamp(d)] = float(str(row["CLOSE"]).replace(",", ""))
                except Exception:
                    continue
        except Exception:
            pass
        cur = nxt + dt.timedelta(days=1)
    return pd.Series(out).sort_index() if out else pd.Series(dtype=float)


MIN_OFFICIAL_DAYS = 600   # official history shorter than this is back-filled with an EW proxy


def splice_proxy(official: pd.Series, proxy: pd.Series) -> pd.Series:
    """Chain-link an equal-weight constituent proxy in front of a short official series."""
    first = official.index[0]
    pre = proxy.loc[:first].dropna()
    if pre.empty or first not in proxy.index or pd.isna(proxy.get(first)):
        return official
    pre = pre * (official.iloc[0] / proxy.loc[first])
    return pd.concat([pre.iloc[:-1], official])


def load_index_close(nifty_name: str, start: dt.date, refresh: bool) -> pd.Series:
    """Merge the existing NSE cache (read-only) with this module's own cache."""
    slug = _slug(nifty_name)
    parts = [_read_close_csv(NSE_CACHE_DIR / (slug + ".csv")),
             _read_close_csv(OWN_DIR / "index" / (slug + ".csv"))]
    s = pd.concat([p for p in parts if not p.empty]) if any(not p.empty for p in parts) else pd.Series(dtype=float)
    if not s.empty:
        s = s[~s.index.duplicated(keep="last")].sort_index()
    if refresh:
        new = _fetch_niftyindices(nifty_name, start, dt.date.today())
        if not new.empty:
            s = pd.concat([s, new])
            s = s[~s.index.duplicated(keep="last")].sort_index()
            (OWN_DIR / "index").mkdir(parents=True, exist_ok=True)
            pd.DataFrame({"Date": s.index, "Close": s.values}).to_csv(
                OWN_DIR / "index" / (slug + ".csv"), index=False)
    return s.loc[pd.Timestamp(start):] if not s.empty else s


# ─── Data layer: constituents ────────────────────────────────────────────────


def _ohlcv_file_map() -> dict:
    out = {}
    for p in glob.glob(str(OHLCV_DIR / "*__1d.csv.gz")):
        base = os.path.basename(p)
        sym = base.split("_")[0] if ".NS_" not in base else base.split(".NS_")[0]
        if ".NS_" in base:
            out[sym.upper()] = p
    return out


def load_stock_panel(symbols, start: pd.Timestamp, dates: pd.DatetimeIndex):
    """Return (adjusted-close panel, traded-value panel, daily-return panel).

    Corporate actions are not adjusted in the cache, so any |1-day return| above
    SPLIT_RET is treated as a split/bonus and neutralised; prices are rebuilt
    from the cleaned returns so EMAs / highs stay continuous.
    """
    fmap = _ohlcv_file_map()
    closes, vals = {}, {}
    for sym in sorted(set(symbols)):
        p = fmap.get(sym.upper())
        if not p:
            continue
        try:
            with gzip.open(p, "rt", newline="") as gz:
                gz.readline()
                df = pd.read_csv(gz, index_col=0, parse_dates=[0], usecols=["Date", "Close", "Volume"])
        except Exception:
            continue
        df = df.loc[start:]
        df = df[~df.index.duplicated(keep="last")]
        if len(df) < 60:
            continue
        closes[sym] = df["Close"]
        vals[sym] = df["Close"] * df["Volume"]
    if not closes:
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()
    close = pd.DataFrame(closes).reindex(dates)
    value = pd.DataFrame(vals).reindex(dates)
    ret = close.ffill(limit=5).pct_change()
    ret = ret.where(ret.abs() <= SPLIT_RET)
    ret = ret.where(close.notna())
    adj = (1 + ret.fillna(0)).cumprod().where(close.notna())
    return adj, value, ret


def load_nifty500_frame() -> pd.DataFrame:
    if not NIFTY500_CSV.exists():
        return pd.DataFrame()
    df = pd.read_csv(NIFTY500_CSV)
    df.columns = [c.strip() for c in df.columns]
    df["Symbol"] = df["Symbol"].astype(str).str.strip().str.upper()
    return df


def load_custom_sectors() -> dict:
    try:
        raw = json.loads(CUSTOM_JSON.read_text())
    except Exception:
        return {}
    return {k: sorted({str(s).strip().upper() for s in (v or {}).get("constituents", []) if s})
            for k, v in raw.items()}


def build_nse_baskets(n500: pd.DataFrame, custom: dict) -> dict:
    """sector -> (symbols, whole_industry_industries or None)."""
    out = {}
    for sector, rule in BASKETS.items():
        syms = set()
        if rule.get("ind") and not n500.empty:
            sub = n500[n500["Industry"].isin(rule["ind"])]
            if rule.get("inc"):
                sub = sub[sub["Company Name"].str.contains(rule["inc"], case=False, regex=True, na=False)]
            if rule.get("exc"):
                sub = sub[~sub["Company Name"].str.contains(rule["exc"], case=False, regex=True, na=False)]
            syms |= set(sub["Symbol"])
        for c in rule.get("custom", []):
            syms |= set(custom.get(c, []))
        if sector == "Private Bank":
            syms -= set(n500[n500["Company Name"].str.contains(_PSU_BANK_RE, case=False, regex=True, na=False)]["Symbol"])
        out[sector] = dict(symbols=sorted(syms),
                           industries=rule.get("ind") if rule.get("fpi") else None)
    return out


# ─── Optional data: FPI sector flows, valuation, macro ───────────────────────


def _norm_ind(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s).lower())


def load_fpi_flows(refresh: bool) -> pd.DataFrame:
    """Fortnightly NSDL sector FPI net flows (Rs Cr).  Columns: Sector, Net_Cr, Report_Date."""
    path = OWN_DIR / "fpi_sector_flows.csv"
    if refresh:
        try:
            import fii_sector_flows as fsf   # read-only reuse of the scraper
            sess = fsf.create_session()
            reports = fsf.get_available_reports(sess)
            if reports:
                data = fsf.fetch_all_data(sess, reports)
                if data is not None and not data.empty:
                    OWN_DIR.mkdir(parents=True, exist_ok=True)
                    data.to_csv(path, index=False)
        except Exception as e:
            print("  [fpi] refresh failed (%s)" % type(e).__name__)
    if not path.exists():
        return pd.DataFrame()
    df = pd.read_csv(path)
    df["Report_Date"] = pd.to_datetime(df["Report_Date"], errors="coerce")
    df = df.dropna(subset=["Report_Date", "Net_Cr"])
    df["key"] = df["Sector"].map(_norm_ind)
    return df


def load_valuation(sector_symbols: dict) -> pd.DataFrame:
    """Median trailing P/E per sector today; appends to a local snapshot history."""
    if not PE_CSV.exists():
        return pd.DataFrame()
    pe = pd.read_csv(PE_CSV)
    pe["Ticker"] = pe["Ticker"].astype(str).str.upper()
    pe = pe[(pe["PE"] > 0) & (pe["PE"] < 200)]
    rows = []
    for sec, syms in sector_symbols.items():
        sub = pe[pe["Ticker"].isin(syms)]
        if len(sub) >= 3:
            rows.append(dict(Sector=sec, MedianPE=float(sub["PE"].median()), Names=len(sub)))
    snap = pd.DataFrame(rows)
    if snap.empty:
        return snap
    today = dt.date.today().isoformat()
    hist_path = OWN_DIR / "pe_history.csv"
    OWN_DIR.mkdir(parents=True, exist_ok=True)
    new = snap.assign(Date=today)[["Date", "Sector", "MedianPE"]]
    if hist_path.exists():
        old = pd.read_csv(hist_path)
        old = old[old["Date"] != today]
        new = pd.concat([old, new], ignore_index=True)
    new.to_csv(hist_path, index=False)
    return snap


def load_macro(refresh_ok: bool) -> pd.DataFrame:
    """Daily USDINR / Brent / copper closes (own cache; yfinance if reachable)."""
    path = OWN_DIR / "macro.csv"
    stale = (not path.exists()) or (dt.date.today() - dt.date.fromtimestamp(path.stat().st_mtime)).days > 3
    if refresh_ok and stale and _NET["ok"]:
        try:
            import yfinance as yf
            raw = yf.download(["INR=X", "BZ=F", "HG=F"], period="2y", progress=False, auto_adjust=True)["Close"]
            raw = raw.rename(columns={"INR=X": "usdinr", "BZ=F": "brent", "HG=F": "copper"}).dropna(how="all")
            if len(raw) > 100:
                OWN_DIR.mkdir(parents=True, exist_ok=True)
                raw.to_csv(path)
        except Exception:
            pass
    if not path.exists():
        return pd.DataFrame()
    return pd.read_csv(path, index_col=0, parse_dates=True)


# ─── Layer 1: price ──────────────────────────────────────────────────────────


def price_layer(px_w: pd.DataFrame, bench_w: pd.Series) -> dict:
    lnrs = np.log(px_w.div(bench_w, axis=0))
    z_level = roll_z(lnrs)
    d4 = lnrs.diff(4)
    z_mom = d4.ewm(span=MOM_SPAN, adjust=False).mean() / d4.rolling(Z_WINDOW, min_periods=Z_MIN).std().replace(0, np.nan)
    rs_ratio = 100 + RRG_SCALE * z_level.clip(-5, 5)
    rs_mom = 100 + RRG_SCALE * z_mom.clip(-5, 5)

    rel = {h: lnrs.diff(h) for h in REL_HORIZONS}
    relmom = sum(cs_z(rel[h]) * w for h, w in REL_HORIZONS.items())
    relmom = relmom.where(cs_z(rel[26]).notna())

    r_s = np.log(px_w).diff()
    r_b = np.log(bench_w).diff()
    cov = r_s.rolling(Z_WINDOW, min_periods=Z_MIN).cov(r_b)
    var = r_b.rolling(Z_WINDOW, min_periods=Z_MIN).var()
    beta = (BETA_SHRINK * cov.div(var, axis=0) + (1 - BETA_SHRINK)).shift(1)   # lagged: no look-ahead
    resid = r_s - beta.mul(r_b, axis=0)
    alpha13 = resid.rolling(13, min_periods=13).sum()

    parts = {"level": cs_z(z_level), "mom": cs_z(z_mom), "relmom": relmom, "alpha": cs_z(alpha13)}
    score = wmean(parts, {"level": 0.25, "mom": 0.25, "relmom": 0.30, "alpha": 0.20})
    return dict(lnrs=lnrs, z_level=z_level, z_mom=z_mom, rs_ratio=rs_ratio, rs_mom=rs_mom,
                relmom=relmom, alpha13=alpha13, beta=beta, score=score,
                rel4=rel[4], rel13=rel[13], rel26=rel[26], resid=resid)


# ─── Layer 2 & 3: breadth and flows (from constituents) ──────────────────────


def stock_layers(adj, value, ret, bench_d, bench_w, sector_members: dict, index_w: pd.DataFrame,
                 fpi: pd.DataFrame, sector_ind: dict, week_index: pd.DatetimeIndex, ewcw_valid_from: dict | None = None):
    """Breadth + flow raw features per sector, weekly on `week_index`.

    ewcw_valid_from masks the equal-weight-vs-cap-weight ratio for sectors whose
    early history is an equal-weight proxy (the ratio is meaningless there).
    """
    ema50 = adj.ewm(span=50, adjust=False, min_periods=50).mean()
    ema200 = adj.ewm(span=200, adjust=False, min_periods=200).mean()
    hi252 = adj.rolling(252, min_periods=200).max()
    ab50 = (adj > ema50).astype(float).where(ema50.notna() & adj.notna())
    ab200 = (adj > ema200).astype(float).where(ema200.notna() & adj.notna())
    newhi = (adj >= hi252).astype(float).where(hi252.notna() & adj.notna())

    adj_w = to_weekly_last(adj)
    lnrs_s = np.log(adj_w.div(bench_w.reindex(adj_w.index), axis=0))
    rs_pos = (roll_z(lnrs_s) > 0).astype(float).where(roll_z(lnrs_s).notna())

    total_val = value.sum(axis=1).replace(0, np.nan)
    sgn = np.sign(ret.fillna(0))
    signed_val = value * sgn

    tot_cols = list(adj.columns)
    cols_out = {k: {} for k in ("pct50", "pct200", "newhi", "rsbreadth", "turn", "udflow", "ewcw")}
    for sec, syms in sector_members.items():
        cols = [c for c in syms if c in adj.columns]
        if len(cols) < 5:
            continue
        d = lambda f: f[cols].mean(axis=1)           # noqa: E731
        cols_out["pct50"][sec] = to_weekly_last(d(ab50)) * 100
        cols_out["pct200"][sec] = to_weekly_last(d(ab200)) * 100
        cols_out["newhi"][sec] = d(newhi).resample("W-FRI").mean() * 100
        cols_out["rsbreadth"][sec] = rs_pos[[c for c in cols if c in rs_pos.columns]].mean(axis=1) * 100
        sv = value[cols].sum(axis=1)
        share = (sv / total_val).resample("W-FRI").mean()
        cols_out["turn"][sec] = np.log(share.rolling(4, min_periods=3).mean()
                                       / share.rolling(26, min_periods=13).mean())
        den = value[cols].rolling(20, min_periods=10).sum().sum(axis=1)
        num = signed_val[cols].rolling(20, min_periods=10).sum().sum(axis=1)
        cols_out["udflow"][sec] = to_weekly_last(num / den.replace(0, np.nan))
        # equal-weight vs official (cap-weight) participation
        if index_w is not None and sec in index_w.columns:
            ew = (1 + ret[cols].mean(axis=1).fillna(0)).cumprod()
            ew_w = to_weekly_last(ew)
            ratio = np.log(ew_w / index_w[sec].reindex(ew_w.index))
            ratio = ratio.diff(13)
            if ewcw_valid_from and sec in ewcw_valid_from:
                ratio = ratio.where(ratio.index >= ewcw_valid_from[sec])
            cols_out["ewcw"][sec] = ratio

    def frame(k):
        if not cols_out[k]:
            return pd.DataFrame(index=week_index)
        f = pd.DataFrame(cols_out[k])
        f.index = pd.DatetimeIndex(f.index)
        # weekly labels from different resample paths can differ by the final stub week
        return f.reindex(week_index, method="nearest", tolerance=pd.Timedelta(days=3))

    pct50, pct200, newhi_w = frame("pct50"), frame("pct200"), frame("newhi")
    rsb, turn, ud, ewcw = frame("rsbreadth"), frame("turn"), frame("udflow"), frame("ewcw")

    b_parts = {"pct50": cs_z(pct50), "d50": cs_z(pct50.diff(4)), "rsb": cs_z(rsb),
               "newhi": cs_z(newhi_w), "ewcw": cs_z(ewcw)}
    breadth = wmean(b_parts, {"pct50": 0.25, "d50": 0.20, "rsb": 0.30, "newhi": 0.10, "ewcw": 0.15})

    fpi_z = fpi_flow_z(fpi, sector_ind, week_index)
    f_parts = {"turn": cs_z(turn), "ud": cs_z(ud), "fpi": fpi_z}
    flow = wmean(f_parts, {"turn": 0.35, "ud": 0.40, "fpi": 0.25})
    return dict(pct50=pct50, pct200=pct200, newhi=newhi_w, rsbreadth=rsb, turn=turn, udflow=ud,
                ewcw=ewcw, breadth=breadth, flow=flow, fpi_z=fpi_z)


def fpi_flow_z(fpi: pd.DataFrame, sector_ind: dict, week_index: pd.DatetimeIndex) -> pd.DataFrame | None:
    """Point-in-time FPI flow z-score per sector (3-fortnight sum, 10-day publication lag)."""
    if fpi is None or fpi.empty:
        return None
    series = {}
    for sec, inds in sector_ind.items():
        if not inds:
            continue
        keys = {_norm_ind(i) for i in inds}
        sub = fpi[fpi["key"].isin(keys)]
        if sub["Report_Date"].nunique() < 6:
            continue
        s = sub.groupby("Report_Date")["Net_Cr"].sum().sort_index()
        s3 = s.rolling(3, min_periods=3).sum()
        z = (s3 - s3.expanding(min_periods=6).mean()) / s3.expanding(min_periods=6).std().replace(0, np.nan)
        z.index = z.index + pd.Timedelta(days=10)
        series[sec] = z.reindex(z.index.union(week_index)).ffill().reindex(week_index)
    if len(series) < 5:
        return None
    return cs_z(pd.DataFrame(series), min_n=5)


# ─── Layer 4: context (valuation + macro) — current snapshot only ────────────


def context_layer(val: pd.DataFrame, macro: pd.DataFrame, sectors: list, llm_prior: dict | None = None) -> dict:
    out = {"val_z": pd.Series(np.nan, index=sectors), "macro": pd.Series(np.nan, index=sectors),
           "val_mode": "unavailable", "macro_mode": "unavailable",
           "llm": pd.Series(np.nan, index=sectors), "llm_info": llm_prior}
    if llm_prior:
        out["llm"] = llm_prior["scores"].reindex(sectors) * (0.5 + 0.5 * llm_prior["confidence"])
    if val is not None and not val.empty:
        s = np.log(val.set_index("Sector")["MedianPE"]).reindex(sectors)
        hist_path = OWN_DIR / "pe_history.csv"
        mode = "cross-sectional (no own-history yet)"
        if hist_path.exists():
            h = pd.read_csv(hist_path)
            if h["Date"].nunique() >= 12:
                piv = np.log(h.pivot_table(index="Date", columns="Sector", values="MedianPE"))
                z = (piv.iloc[-1] - piv.mean()) / piv.std().replace(0, np.nan)
                s = z.reindex(sectors)
                mode = "own history (%d snapshots)" % h["Date"].nunique()
        if mode.startswith("cross"):
            s = (s - s.mean()) / (s.std() or np.nan)
        out["val_z"], out["val_mode"] = s.clip(-3, 3), mode
    if macro is not None and not macro.empty and len(macro) > 80:
        ch = np.log(macro).diff(63)
        zf = ((ch - ch.rolling(252, min_periods=120).mean()) / ch.rolling(252, min_periods=120).std()).iloc[-1]
        m = {}
        for sec in sectors:
            sens = MACRO_SENS.get(sec)
            if sens:
                m[sec] = float(np.clip(sum(sg * zf.get(f, 0) for f, sg in sens.items() if pd.notna(zf.get(f))), -3, 3))
            else:
                m[sec] = 0.0
        out["macro"], out["macro_mode"] = pd.Series(m).reindex(sectors), "13w factor z (as of %s)" % macro.index[-1].date()
    return out


# ─── LLM assistance ──────────────────────────────────────────────────────────
#
# The LLM (Azure OpenAI via llm_client, read-only import) has no web access, so
# it is NEVER used as a source of prices, flows, yields or any other number.
# It is used only for (a) classifying real Nifty-500 companies into sectors,
# (b) a qualitative macro/cycle prior built solely from facts we hand it, and
# (c) explaining already-computed results.  Every output is validated against
# known symbols / sector names, cached on disk, and degrades to "unavailable".

LLM_CACHE = OWN_DIR / "llm_cache.json"
SECTOR_HINTS = {
    "Retail": "retail chains, e-commerce / quick-commerce, apparel & jewellery retailers, food-service chains",
    "Media": "broadcasting, print, film/entertainment, digital media, advertising",
    "Transportation & Logistics": "logistics, shipping, ports, airlines, airports, railways services, road transport",
    "Hospitals": "hospital chains and diagnostics",
    "Capital Markets": "exchanges, brokers, depositories, AMCs, rating agencies, wealth managers",
}


def _llm_module(enabled: bool):
    if not enabled:
        return None
    try:
        import llm_client
        return llm_client if llm_client.is_available() else None
    except Exception:
        return None


def _cache_load() -> dict:
    try:
        return json.loads(LLM_CACHE.read_text())
    except Exception:
        return {}


def _cache_save(c: dict) -> None:
    OWN_DIR.mkdir(parents=True, exist_ok=True)
    LLM_CACHE.write_text(json.dumps(c, indent=1))


def _llm_cached_json(llm, key_parts: str, system: str, user: str, max_tokens: int = 3000):
    import hashlib
    key = hashlib.sha1((system + user + key_parts).encode()).hexdigest()
    cache = _cache_load()
    if key in cache:
        return cache[key]
    out = llm.llm_json(system, user, max_tokens=max_tokens, timeout=180)
    if out:
        cache[key] = out
        _cache_save(cache)
    return out


def llm_complete_baskets(llm, baskets: dict, n500: pd.DataFrame, min_members: int = 5, log=print) -> list:
    """Fill sectors that have too few mapped constituents by classifying Nifty-500 names.

    Only symbols that exist in the Nifty-500 file are accepted; anything else the
    model returns is discarded.
    """
    need = [s for s, _ in NSE_SECTORS if len(baskets.get(s, {}).get("symbols", [])) < min_members]
    if not need or llm is None or n500.empty:
        return []
    pool = set(n500["Symbol"])
    listing = "\n".join("%s|%s|%s" % (a, str(b)[:40], c) for a, b, c in zip(n500["Symbol"], n500["Company Name"], n500["Industry"]))
    want = "\n".join("- %s: %s" % (s, SECTOR_HINTS.get(s, "constituents of the NSE %s index" % s)) for s in need)
    system = ("You classify Indian listed companies into NSE sector indices. Use only the symbols in the provided list. "
              "Include a company only if its PRIMARY business clearly belongs to the sector. Return JSON.")
    user = ("Sectors to fill:\n%s\n\nUniverse (SYMBOL|Company|Industry):\n%s\n\n"
            'Return {"<sector name>": ["SYMBOL", ...]} with at most 25 symbols per sector; use [] if unsure.' % (want, listing))
    res = _llm_cached_json(llm, "baskets-v1", system, user, max_tokens=4000)
    filled = []
    if not isinstance(res, dict):
        return filled
    for sec in need:
        syms = sorted({str(x).strip().upper() for x in res.get(sec, []) if str(x).strip().upper() in pool})
        syms = sorted(set(syms) | set(baskets.get(sec, {}).get("symbols", [])))
        if len(syms) >= min_members:
            baskets.setdefault(sec, dict(industries=None))["symbols"] = syms
            baskets[sec]["llm"] = True
            filled.append(sec)
    if filled:
        log("      LLM-completed baskets: %s" % ", ".join(filled))
    return filled


def local_macro_facts(max_rows: int = 6) -> str:
    """Latest rows of the local data/india_macro CSVs, as plain text facts."""
    lines = []
    for p in sorted((ROOT / "data" / "india_macro").glob("*.csv")):
        if p.stem == "power_generation_state":
            continue
        try:
            df = pd.read_csv(p).tail(max_rows)
            if df.shape[1] < 2:
                continue
            lines.append("%s: %s" % (p.stem, "; ".join("%s=%s" % (a, b) for a, b in zip(df.iloc[:, 0], df.iloc[:, 1]))))
        except Exception:
            continue
    return "\n".join(lines)


def build_market_facts(bench_w: pd.Series, px_w: pd.DataFrame, intensity: pd.DataFrame, macro: pd.DataFrame, last) -> str:
    b = bench_w.dropna()
    f = ["Date: %s" % last.date()]
    for w in (4, 13, 26, 52):
        if len(b) > w:
            f.append("Nifty 500 %dw return: %s" % (w, _fmt_pct(b.iloc[-1] / b.iloc[-1 - w] - 1)))
    ri = intensity["RotationIndex"].dropna()
    if len(ri):
        f.append("Market rotation index (0-1): %.2f" % ri.iloc[-1])
    if macro is not None and not macro.empty:
        ch = np.log(macro).diff(63).iloc[-1]
        f.append("13-week log change: " + ", ".join("%s %+.1f%%" % (k, 100 * v) for k, v in ch.dropna().items()))
    f.append("Local India macro series (latest 6 observations each):")
    f.append(local_macro_facts())
    return "\n".join(f)


def llm_macro_prior(llm, sectors: list, facts: str, as_of) -> dict | None:
    """Qualitative cycle/macro tilt per sector in [-2, +2] from supplied facts only."""
    if llm is None:
        return None
    system = ("You are an Indian equity macro strategist. Use ONLY the facts provided plus well-established structural "
              "sector sensitivities (rate, FX, commodity, credit-cycle, consumption, capex). Your training data may be "
              "stale: do not assert any current-world event, price or number that is not in the facts. If the facts are "
              "insufficient for a sector, score it 0. Return JSON.")
    user = ("As-of date: %s\n\nFACTS:\n%s\n\nSectors: %s\n\nReturn JSON: {\"phase\": one of "
            "[\"early cycle\",\"mid cycle\",\"late cycle\",\"slowdown\",\"unclear\"], \"confidence\": 0-1, "
            "\"rationale\": \"<=60 words, cite only provided facts\", \"scores\": {\"<sector>\": integer -2..2}, "
            "\"reasons\": {\"<sector>\": \"<=15 words\"}}. Positive = macro backdrop favours relative outperformance "
            "over the next 1-3 months." % (as_of.date(), facts, ", ".join(sectors)))
    res = _llm_cached_json(llm, str(as_of.date()), system, user, max_tokens=3500)
    if not isinstance(res, dict) or not isinstance(res.get("scores"), dict):
        return None
    sc = {}
    for sec in sectors:
        try:
            sc[sec] = float(np.clip(float(res["scores"].get(sec, 0)), -2, 2))
        except (TypeError, ValueError):
            sc[sec] = 0.0
    conf = res.get("confidence")
    conf = float(np.clip(conf, 0, 1)) if isinstance(conf, (int, float)) else 0.5
    return dict(phase=str(res.get("phase", "unclear")), confidence=conf, rationale=str(res.get("rationale", "")),
                scores=pd.Series(sc), reasons={k: str(v) for k, v in (res.get("reasons") or {}).items()})


def llm_narrative(llm, summary: pd.DataFrame, regime: str, as_of) -> str | None:
    """Plain-English reading of the computed table; may use only numbers in the table."""
    if llm is None:
        return None
    cols = ["Sector", "State", "Conviction", "Composite(0-100)", "RS_Ratio", "RS_Momentum", "BreadthZ", "FlowZ",
            "RelRet_13w", "Pct>50EMA", "PctOutperf", "t_stat_8w"]
    tab = summary[[c for c in cols if c in summary.columns]].round(2).to_csv(index=False)
    system = ("You explain quantitative sector-rotation output to an Indian equity investor. Use ONLY the numbers in the "
              "table. Do not mention news, events or any figure not in the table. Be specific, concise and sceptical: "
              "flag where layers disagree or data is thin. Not investment advice.")
    user = ("As of %s. Market rotation regime: %s.\n\nTable (CSV):\n%s\n\nWrite: (1) a 3-4 sentence market-level read; "
            "(2) bullets for sectors being rotated INTO (Early Improving / Confirmed Leading with high conviction); "
            "(3) bullets for sectors being rotated OUT OF (Exhausting / Weakening); (4) one line on what would invalidate "
            "the read. Max 280 words." % (as_of.date(), regime, tab))
    key = "narr-%s" % as_of.date()
    import hashlib
    cache = _cache_load()
    k = hashlib.sha1((system + user + key).encode()).hexdigest()
    if k in cache:
        return cache[k]
    txt = llm.llm_call(system, user, max_tokens=1500, timeout=180)
    if txt:
        cache[k] = txt.strip()
        _cache_save(cache)
    return txt.strip() if txt else None


# ─── Conviction and statistical validation ───────────────────────────────────


def conviction_scores(sectors, last, P, S, C, comp_now, quads, tstat) -> pd.Series:
    """0-100 heuristic: layer agreement (50%), quadrant persistence (25%), statistical significance (25%)."""
    out = {}
    for sec in sectors:
        d = np.sign(comp_now.get(sec, np.nan))
        if not d:
            out[sec] = np.nan
            continue
        core = [P["score"].at[last, sec], S["breadth"].at[last, sec], S["flow"].at[last, sec]]
        ctx = [-C["val_z"].get(sec, np.nan), C["macro"].get(sec, np.nan) if sec in MACRO_SENS else np.nan,
               C.get("llm", pd.Series(dtype=float)).get(sec, np.nan)]
        vals = [v for v in core + ctx if pd.notna(v) and v != 0]
        if not vals:
            out[sec] = np.nan
            continue
        agree = np.mean([np.sign(v) == d for v in vals])
        q = quads[sec].dropna()
        run_len = int((q[::-1] != q.iloc[-1]).to_numpy().argmax()) if len(q) and (q != q.iloc[-1]).any() else len(q)
        persist = min(run_len / 8.0, 1.0)
        t = tstat.at[last, sec]
        sig = min(abs(t) / 2.0, 1.0) if pd.notna(t) and np.sign(t) == d else 0.0
        n_core = sum(pd.notna(v) for v in core)
        out[sec] = 100 * (0.5 * agree + 0.25 * persist + 0.25 * sig) * np.sqrt(max(n_core, 1) / 3.0)
    return pd.Series(out).clip(0, 100)


def permutation_test(score: pd.DataFrame, px_w: pd.DataFrame, top_n=TOP_N, rebal=4, cost_bps=15,
                     min_sectors=8, n_sims=500, seed=7):
    """Does top-N selection by `score` beat picking N random sectors at the same dates?"""
    rets = px_w.pct_change().fillna(0).to_numpy()
    sc = score.to_numpy(dtype=float)
    ok = (~np.isnan(sc)).sum(axis=1) >= min_sectors
    if not ok.any():
        return None
    i0, n, ns = int(np.argmax(ok)), len(sc), sc.shape[1]
    avail = {i: np.where(~np.isnan(sc[i]))[0] for i in range(i0, n - 1) if (i - i0) % rebal == 0 and ok[i]}

    def ann(picker):
        w, port = np.zeros(ns), []
        for i in range(i0, n - 1):
            cost = 0.0
            if i in avail:
                pick = picker(i)
                new = np.zeros(ns)
                new[pick] = 1.0 / len(pick)
                cost = np.abs(new - w).sum() * cost_bps / 1e4
                w = new
            port.append(w @ rets[i + 1] - cost)
        port = np.array(port)
        return (1 + port).prod() ** (52 / len(port)) - 1

    actual = ann(lambda i: avail[i][np.argsort(-sc[i][avail[i]])[:top_n]])
    rng = np.random.default_rng(seed)
    sims = np.array([ann(lambda i: rng.choice(avail[i], size=min(top_n, len(avail[i])), replace=False))
                     for _ in range(n_sims)])
    return dict(actual=actual, rand_mean=float(sims.mean()), pctile=float((sims < actual).mean()),
                p_value=float((sims >= actual).mean()))


def block_bootstrap_p(x: pd.Series, block: int = 8, n: int = 2000, seed: int = 7) -> float:
    """One-sided p-value that mean(x) > 0 under a moving-block bootstrap (preserves autocorrelation)."""
    x = x.dropna().to_numpy()
    if len(x) < block * 2:
        return np.nan
    obs, c = x.mean(), x - x.mean()
    nb = int(np.ceil(len(x) / block))
    rng = np.random.default_rng(seed)
    starts = rng.integers(0, len(x) - block + 1, size=(n, nb))
    means = np.array([np.concatenate([c[s:s + block] for s in row])[:len(x)].mean() for row in starts])
    return float((means >= obs).mean())


# ─── Layer 5: market intensity and change-points ─────────────────────────────


def row_spearman(a: pd.DataFrame, b: pd.DataFrame) -> pd.Series:
    out = {}
    for t in a.index:
        x, y = a.loc[t], b.loc[t] if t in b.index else None
        if y is None:
            continue
        m = x.notna() & y.notna()
        out[t] = x[m].corr(y[m], method="spearman") if m.sum() >= 8 else np.nan
    return pd.Series(out)


def rolling_pct(s: pd.Series, win: int = 52, minp: int = 20) -> pd.Series:
    return s.rolling(win, min_periods=minp).apply(lambda a: (a[:-1] < a[-1]).mean() if len(a) > 1 else np.nan, raw=True)


def rotation_intensity(px_w: pd.DataFrame, price_score: pd.DataFrame, rel4: pd.DataFrame) -> pd.DataFrame:
    r4 = np.log(px_w).diff(4)
    rank_corr = row_spearman(r4.rank(axis=1), r4.shift(4).rank(axis=1))
    top = price_score.rank(axis=1, ascending=False) <= TOP_N
    turnover = pd.Series(index=px_w.index, dtype=float)
    for i in range(4, len(px_w)):
        a, b = top.iloc[i], top.iloc[i - 4]
        if price_score.iloc[i].notna().sum() >= 8 and price_score.iloc[i - 4].notna().sum() >= 8:
            turnover.iloc[i] = 1 - (a & b).sum() / float(TOP_N)
    disp = r4.std(axis=1)
    r1 = np.log(px_w).diff()
    pc1 = pd.Series(index=px_w.index, dtype=float)
    for i in range(26, len(px_w)):
        w = r1.iloc[i - 25:i + 1].dropna(axis=1)
        if w.shape[1] >= 8:
            ev = np.linalg.eigvalsh(np.corrcoef(w.values.T))
            pc1.iloc[i] = ev[-1] / w.shape[1]
    out = pd.DataFrame({"RankCorr_4w": rank_corr, "LeaderTurnover": turnover,
                        "Dispersion_4w": disp, "PC1_Share": pc1})
    idx = pd.concat([rolling_pct(-out["RankCorr_4w"]), rolling_pct(out["LeaderTurnover"]),
                     rolling_pct(out["Dispersion_4w"]), rolling_pct(-out["PC1_Share"])], axis=1)
    out["RotationIndex"] = idx.mean(axis=1, skipna=True).where(idx.notna().sum(axis=1) >= 3)
    out["Regime"] = pd.cut(out["RotationIndex"], [-0.01, 0.33, 0.67, 1.01], labels=["Low", "Moderate", "High"]).astype(object)
    return out


def change_points(lnrs: pd.DataFrame, k: float = 0.5, h: float = 4.0) -> tuple:
    """8-week t-stat of relative return and tabular CUSUM alarms (up / down)."""
    e = lnrs.diff()
    sd = e.rolling(Z_WINDOW, min_periods=Z_MIN).std().shift(1)
    tstat = e.rolling(8, min_periods=8).mean() / (sd / np.sqrt(8))
    z = (e / sd)
    alarms = {}
    for sec in z.columns:
        sp = sn = 0.0
        last = None
        for t, v in z[sec].items():
            if pd.isna(v):
                continue
            sp = max(0.0, sp + v - k)
            sn = max(0.0, sn - v - k)
            if sp > h:
                last, sp = (t, "UP"), 0.0
            elif sn > h:
                last, sn = (t, "DOWN"), 0.0
        alarms[sec] = last
    return tstat, alarms


# ─── Layer 6: composite + state machine ──────────────────────────────────────


def quad_name(x_pos: bool, y_pos: bool) -> str:
    return {(True, True): "Leading", (True, False): "Weakening",
            (False, False): "Lagging", (False, True): "Improving"}[(x_pos, y_pos)]


def classify(rs_ratio, rs_mom, breadth, flow, comp, d_breadth):
    """Quadrant with hysteresis + confirmation, then an evidence overlay."""
    quads = pd.DataFrame(index=rs_ratio.index, columns=rs_ratio.columns, dtype=object)
    states = quads.copy()
    events = []
    for sec in rs_ratio.columns:
        sx = sy = None
        quad = pending = None
        npend = 0
        for t in rs_ratio.index:
            rr, rm = rs_ratio.at[t, sec], rs_mom.at[t, sec]
            if pd.isna(rr) or pd.isna(rm):
                continue
            if sx is None:
                sx, sy = rr >= 100, rm >= 100
            else:
                if sx and rr < 100 - HYST:
                    sx = False
                elif (not sx) and rr > 100 + HYST:
                    sx = True
                if sy and rm < 100 - HYST:
                    sy = False
                elif (not sy) and rm > 100 + HYST:
                    sy = True
            raw = quad_name(sx, sy)
            if quad is None:
                quad = raw
            elif raw != quad:
                npend = npend + 1 if raw == pending else 1
                pending = raw
                if npend >= CONFIRM_WEEKS:
                    events.append((t, sec, quad, raw))
                    quad, pending, npend = raw, None, 0
            else:
                pending, npend = None, 0
            quads.at[t, sec] = quad
            b, f, c, db = breadth.at[t, sec], flow.at[t, sec], comp.at[t, sec], d_breadth.at[t, sec]
            b = 0.0 if pd.isna(b) else b
            c = 0.0 if pd.isna(c) else c
            fl_ok = True if pd.isna(f) else f > 0
            if quad == "Improving":
                st = "Early Improving" if (b > 0 and fl_ok and c > -0.25) else "Improving (unconfirmed)"
            elif quad == "Leading":
                st = "Confirmed Leading" if (b >= -0.25 and c > 0) else "Leading (narrow)"
            elif quad == "Weakening":
                st = "Exhausting" if (not pd.isna(db) and db < 0) or b < 0 else "Weakening (pullback)"
            else:
                st = "Lagging"
            states.at[t, sec] = st
    ev = pd.DataFrame(events, columns=["Date", "Sector", "From", "To"])
    label = {("Improving", "Leading"): "ROTATION IN", ("Leading", "Weakening"): "ROTATION OUT",
             ("Lagging", "Improving"): "EARLY SIGN", ("Weakening", "Lagging"): "OUT COMPLETE"}
    ev["Event"] = [label.get((a, b), "%s->%s" % (a, b)) for a, b in zip(ev["From"], ev["To"])]
    return quads, states, ev


# ─── Backtest ────────────────────────────────────────────────────────────────


def _ann(r: pd.Series, per_year: int = 52) -> float:
    r = r.dropna()
    return (1 + r).prod() ** (per_year / len(r)) - 1 if len(r) else np.nan


def run_strategy(score, px_w, bench_w, top_n=TOP_N, rebal=4, cost_bps=15, min_sectors=8):
    rets, b = px_w.pct_change(), bench_w.pct_change()
    ok = score.notna().sum(axis=1) >= min_sectors
    if not ok.any():
        return None
    i0 = score.index.get_loc(ok[ok].index[0])
    w = pd.Series(0.0, index=px_w.columns)
    port, turns, dates = [], [], []
    for i in range(i0, len(score) - 1):
        cost = 0.0
        if (i - i0) % rebal == 0 and ok.iloc[i]:
            pick = score.iloc[i].dropna().nlargest(top_n).index
            new = pd.Series(0.0, index=px_w.columns)
            new[pick] = 1.0 / len(pick)
            t = (new - w).abs().sum()
            turns.append(t)
            cost = t * cost_bps / 1e4
            w = new
        port.append((w * rets.iloc[i + 1].fillna(0)).sum() - cost)
        dates.append(score.index[i + 1])
    p = pd.Series(port, index=dates)
    bm = b.reindex(p.index)
    eq = rets.reindex(p.index).mean(axis=1)
    blocks = ((1 + p).rolling(rebal).apply(np.prod, raw=True) - 1).iloc[rebal - 1::rebal]
    bblocks = ((1 + bm).rolling(rebal).apply(np.prod, raw=True) - 1).iloc[rebal - 1::rebal]
    eqc = (1 + p).cumprod()
    return dict(ret=p, bench=bm, eqw=eq, ann=_ann(p), ann_bench=_ann(bm), ann_eq=_ann(eq),
                vol=p.std() * np.sqrt(52), maxdd=(eqc / eqc.cummax() - 1).min(),
                hit=(blocks > bblocks).mean(), turnover=float(np.mean(turns)) if turns else np.nan,
                n_weeks=len(p))


def backtest(feat: dict, states: pd.DataFrame, events: pd.DataFrame, px_w, bench_w) -> dict:
    lnrs = feat["lnrs"]
    fwd = {h: np.exp(lnrs.shift(-h) - lnrs) - 1 for h in (4, 8, 13)}
    sigs = {"Composite (PIT)": feat["comp_pit"], "Price layer": feat["score"],
            "Breadth layer": feat["breadth"], "Flow layer": feat["flow"],
            "Baseline: 26w rel. momentum": feat["rel26"], "RS-Ratio level": feat["rs_ratio"],
            "RS-Momentum": feat["rs_mom"]}
    ic_rows = []
    for name, sig in sigs.items():
        if sig is None:
            continue
        for h, f in fwd.items():
            ic = row_spearman(sig, f).dropna()
            if len(ic) < 8:
                continue
            n_eff = max(len(ic) / h, 2)
            ic_rows.append(dict(Signal=name, Horizon="%dw" % h, MeanIC=ic.mean(), IC_Std=ic.std(),
                                t_stat=ic.mean() / (ic.std() / np.sqrt(n_eff)) if ic.std() else np.nan,
                                PctPositive=(ic > 0).mean(), Weeks=len(ic)))
    ic_df = pd.DataFrame(ic_rows)

    srows = []
    stack = {h: f.stack() for h, f in fwd.items()}
    st_stack = states.stack()
    allidx = st_stack.index
    base = {h: stack[h].reindex(allidx).dropna() for h in fwd}
    srows.append({"State": "ALL (unconditional)", **{"Fwd%dw" % h: base[h].mean() for h in fwd},
                  **{"Hit%dw" % h: (base[h] > 0).mean() for h in fwd}, "Obs": len(allidx)})
    for st in STATE_ACTION:
        idx = st_stack[st_stack == st].index
        if len(idx) == 0:
            continue
        row = {"State": st, "Obs": len(idx)}
        for h in fwd:
            v = stack[h].reindex(idx).dropna()
            row["Fwd%dw" % h] = v.mean()
            row["Hit%dw" % h] = (v > 0).mean() if len(v) else np.nan
        srows.append(row)
    state_df = pd.DataFrame(srows)

    ev = events.copy()
    if not ev.empty:
        for h in (4, 13):
            ev["Fwd%dw" % h] = [fwd[h].at[d, s] if d in fwd[h].index else np.nan for d, s in zip(ev["Date"], ev["Sector"])]
    ev_sum = (ev.groupby("Event").agg(Count=("Sector", "size"), Fwd4w=("Fwd4w", "mean"), Fwd13w=("Fwd13w", "mean"),
                                      Hit13w=("Fwd13w", lambda s: (s.dropna() > 0).mean() if s.notna().any() else np.nan))
              .reset_index() if not ev.empty else pd.DataFrame())

    strat = {"Composite top-%d" % TOP_N: run_strategy(feat["comp_pit"], px_w, bench_w),
             "Price-only top-%d" % TOP_N: run_strategy(feat["score"], px_w, bench_w),
             "Baseline 26w rel-mom top-%d" % TOP_N: run_strategy(feat["rel26"], px_w, bench_w)}
    strat = {k: v for k, v in strat.items() if v}
    srows2 = []
    sig_map = {"Composite top-%d" % TOP_N: feat["comp_pit"], "Price-only top-%d" % TOP_N: feat["score"],
               "Baseline 26w rel-mom top-%d" % TOP_N: feat["rel26"]}
    for k, v in strat.items():
        pt = permutation_test(sig_map[k], px_w) if k in sig_map else None
        srows2.append({"Strategy": k, "VsRandomPicks_pctile": pt["pctile"] if pt else np.nan,
                       "Perm_p": pt["p_value"] if pt else np.nan, "RandomPicks_Ann": pt["rand_mean"] if pt else np.nan,
                       "Bootstrap_p_excess": block_bootstrap_p((1 + v["ret"]) / (1 + v["bench"].fillna(0)) - 1), "AnnReturn": v["ann"], "Benchmark": v["ann_bench"],
                       "EqualWtSectors": v["ann_eq"], "Excess_vs_Bench": v["ann"] - v["ann_bench"],
                       "AnnVol": v["vol"], "MaxDD": v["maxdd"], "Beat4wBench%": v["hit"],
                       "AvgTurnover": v["turnover"], "Weeks": v["n_weeks"]})
    return dict(ic=ic_df, state=state_df, events=ev, event_summary=ev_sum,
                strategies=pd.DataFrame(srows2), curves=strat)


# ─── Orchestration ───────────────────────────────────────────────────────────


def build_universe(universe: str, start: dt.date, refresh: bool):
    """Returns (sector_index_daily df, benchmark daily series, baskets dict)."""
    bench = load_index_close(BENCH[1], start, refresh)
    if bench.empty:
        raise SystemExit("No Nifty 500 history found in data/nse_index_history (and no network).")
    custom = load_custom_sectors()
    n500 = load_nifty500_frame()
    if universe == "nse":
        idx = {}
        for disp, nname in NSE_SECTORS:
            s = load_index_close(nname, start, refresh)
            if len(s) >= 20:
                idx[disp] = s
        baskets = build_nse_baskets(n500, custom)
        return pd.DataFrame(idx).reindex(bench.index), bench, baskets, None
    baskets = {k: dict(symbols=v, industries=None) for k, v in custom.items() if len(v) >= 5}
    return None, bench, baskets, custom


def run(universe: str = "nse", refresh: bool = False, start: str | None = None,
        do_backtest: bool = True, prefix: str = "sector_rotation", verbose: bool = True, use_llm: bool = True) -> dict:
    log = print if verbose else (lambda *a, **k: None)
    llm = _llm_module(use_llm)
    log("LLM assistance: %s" % ("on" if llm else "off/unavailable"))
    start_d = dt.date.fromisoformat(start) if start else dt.date(2024, 1, 1)
    log("\n=== Sector Rotation [%s universe] ===" % universe)

    log("[1/7] Loading prices ...")
    idx_d, bench_d, baskets, custom = build_universe(universe, start_d, refresh)
    dates = bench_d.index
    llm_filled = []
    if universe == "nse":
        n500_ = load_nifty500_frame()
        llm_filled = llm_complete_baskets(llm, baskets, n500_, log=log)

    members_all = sorted({s for b in baskets.values() for s in b["symbols"]})
    n500 = load_nifty500_frame()
    if universe == "nse" and not n500.empty:
        members_all = sorted(set(members_all) | set(n500["Symbol"]))
    log("[2/7] Loading %d constituent price series (read-only cache) ..." % len(members_all))
    warm = pd.Timestamp(dates[0]) - pd.Timedelta(days=400)
    adj, value, ret = load_stock_panel(members_all, warm, dates)
    log("      loaded %d stocks" % (adj.shape[1] if not adj.empty else 0))

    sector_members = {}
    for sec, b in baskets.items():
        cols = [c for c in b["symbols"] if c in adj.columns]
        if len(cols) >= 5:
            sector_members[sec] = cols

    spliced = {}
    if universe == "custom":
        ew = {sec: (1 + ret[cols].mean(axis=1).fillna(0)).cumprod() for sec, cols in sector_members.items()}
        idx_d = pd.DataFrame(ew)
    else:
        for sec in list(idx_d.columns):
            off = idx_d[sec].dropna()
            if len(off) < MIN_OFFICIAL_DAYS and sec in sector_members:
                proxy = (1 + ret[sector_members[sec]].mean(axis=1).fillna(0)).cumprod()
                idx_d[sec] = splice_proxy(off, proxy)
                spliced[sec] = off.index[0]
    dropped = [c for c in idx_d.columns if idx_d[c].notna().sum() < 150]
    if dropped:
        log("      dropped (too little history, no basket): %s" % ", ".join(dropped))
    idx_d = idx_d.drop(columns=dropped)
    px_w = to_weekly_last(idx_d)
    bench_w = to_weekly_last(bench_d).reindex(px_w.index)
    sectors = list(px_w.columns)
    log("      %d sectors, %d weekly bars (%s -> %s)" % (len(sectors), len(px_w), px_w.index[0].date(), px_w.index[-1].date()))

    log("[3/7] Layer 1 - price ...")
    P = price_layer(px_w, bench_w)

    log("[4/7] Layers 2-3 - breadth & flows ...")
    fpi = load_fpi_flows(refresh)
    sector_ind = {s: baskets[s].get("industries") for s in sectors if s in baskets}
    index_for_ewcw = px_w if universe == "nse" else None
    members_used = {s: sector_members[s] for s in sectors if s in sector_members}
    S = stock_layers(adj, value, ret, bench_d, bench_w, members_used, index_for_ewcw, fpi, sector_ind, px_w.index,
                     ewcw_valid_from={k: v + pd.Timedelta(weeks=13) for k, v in spliced.items()})
    S = {k: (v.reindex(columns=sectors) if isinstance(v, pd.DataFrame) else v) for k, v in S.items()}

    log("[5/7] Layers 4-5 - context, intensity, change-points ...")
    val = load_valuation({s: members_used[s] for s in members_used}) if universe == "nse" else pd.DataFrame()
    macro = load_macro(refresh)
    intensity = rotation_intensity(px_w, P["score"], P["rel4"])
    tstat, alarms = change_points(P["lnrs"])
    last = px_w.index[-1]
    prior = None
    if llm and universe == "nse":
        log("      LLM macro/cycle prior ...")
        prior = llm_macro_prior(llm, sectors, build_market_facts(bench_w, px_w, intensity, macro, last), last)
    C = context_layer(val, macro if universe == "nse" else pd.DataFrame(), sectors, prior)

    log("[6/7] Layer 6 - composite and states ...")
    parts = {"price": P["score"], "breadth": S["breadth"], "flow": S["flow"]}
    comp_pit = wmean(parts, {k: LAYER_W[k] for k in parts})
    comp_pit = comp_pit.where(P["score"].notna())          # a score needs the price layer
    d_breadth = S["pct50"].diff(4)
    quads, states, events = classify(P["rs_ratio"], P["rs_mom"], S["breadth"], S["flow"], comp_pit, d_breadth)

    ctx = (C["val_z"].mul(-1).clip(-3, 3).to_frame("v").join(C["macro"].to_frame("m")).join(C["llm"].to_frame("l")))
    ctx_score = ctx.mean(axis=1, skipna=True).where(ctx.notna().any(axis=1))
    now = comp_pit.loc[last].copy()
    for sec in sectors:
        if pd.notna(ctx_score.get(sec)) and pd.notna(now.get(sec)):
            w_ctx = LAYER_W["context"]
            now[sec] = (now[sec] * (1 - w_ctx) + ctx_score[sec] * w_ctx)
    comp_now = now

    summary = build_summary(sectors, last, P, S, C, comp_pit, comp_now, quads, states, tstat, alarms, members_used, baskets, universe, spliced)
    conv = conviction_scores(sectors, last, P, S, C, comp_now, quads, tstat)
    summary.insert(3, "Conviction", summary["Sector"].map(conv).round(0))
    reg = intensity["Regime"].dropna()
    narrative = llm_narrative(llm, summary, reg.iloc[-1] if len(reg) else "n/a", last) if llm else None
    feat = dict(lnrs=P["lnrs"], comp_pit=comp_pit, score=P["score"], breadth=S["breadth"], flow=S["flow"],
                rel26=P["rel26"], rs_ratio=P["rs_ratio"], rs_mom=P["rs_mom"])
    bt = backtest(feat, states, events, px_w, bench_w) if do_backtest else None

    res = dict(universe=universe, summary=summary, P=P, S=S, C=C, comp_pit=comp_pit, quads=quads,
               states=states, events=events, intensity=intensity, backtest=bt, px_w=px_w, bench_w=bench_w,
               last=last, fpi_used=S["fpi_z"] is not None, narrative=narrative, llm_filled=llm_filled)
    log("[7/7] Writing outputs ...")
    paths = save_outputs(res, prefix)
    res["paths"] = paths
    print_report(res)
    return res


def build_summary(sectors, last, P, S, C, comp_pit, comp_now, quads, states, tstat, alarms, members, baskets, universe, spliced):
    rows = []
    rank_pct = comp_now.rank(pct=True) * 100
    for sec in sectors:
        al = alarms.get(sec)
        layers = "P" + ("B" if pd.notna(S["breadth"].at[last, sec]) else "-") \
                 + ("F" if pd.notna(S["flow"].at[last, sec]) else "-") \
                 + ("V" if pd.notna(C["val_z"].get(sec)) else "-") + ("M" if pd.notna(C["macro"].get(sec)) and sec in MACRO_SENS else "-") \
                 + ("L" if pd.notna(C["llm"].get(sec)) else "-")
        rows.append({
            "Sector": sec, "State": states.at[last, sec], "Quadrant": quads.at[last, sec],
            "Stance": STATE_ACTION.get(states.at[last, sec], ""),
            "Composite(0-100)": rank_pct.get(sec), "CompositeZ": comp_now.get(sec),
            "RS_Ratio": P["rs_ratio"].at[last, sec], "RS_Momentum": P["rs_mom"].at[last, sec],
            "PriceZ": P["score"].at[last, sec], "BreadthZ": S["breadth"].at[last, sec], "FlowZ": S["flow"].at[last, sec],
            "ValuationZ": C["val_z"].get(sec), "MacroZ": C["macro"].get(sec) if sec in MACRO_SENS else np.nan,
            "LLM_Prior": C["llm"].get(sec),
            "RelRet_4w": P["rel4"].at[last, sec], "RelRet_13w": P["rel13"].at[last, sec], "RelRet_26w": P["rel26"].at[last, sec],
            "Alpha_13w": P["alpha13"].at[last, sec], "Beta": P["beta"].at[last, sec],
            "Pct>50EMA": S["pct50"].at[last, sec], "Pct>200EMA": S["pct200"].at[last, sec],
            "PctOutperf": S["rsbreadth"].at[last, sec], "NewHigh%": S["newhi"].at[last, sec],
            "t_stat_8w": tstat.at[last, sec],
            "LastCUSUM": ("%s %s" % (al[1], al[0].date())) if al else "",
            "Members": len(members.get(sec, [])), "Layers": layers,
            "Basket": ("exact (EW of constituents)" if universe == "custom" else
                       (("LLM-classified basket" if baskets.get(sec, {}).get("llm") else "approx. proxy") if sec in members else "none - price only"))
                      + (("; EW proxy before %s" % spliced[sec].date()) if sec in spliced else ""),
        })
    df = pd.DataFrame(rows).sort_values("Composite(0-100)", ascending=False).reset_index(drop=True)
    return df


# ─── Outputs ─────────────────────────────────────────────────────────────────


METHODOLOGY = [
    ("Benchmark", "Nifty 500 (price index). Sector indices: official NSE (nse) or equal-weight constituents (custom)."),
    ("RS-Ratio", "100 + %.1f x z-score of ln(Sector/Benchmark) over a rolling %d-week window (min %d)." % (RRG_SCALE, Z_WINDOW, Z_MIN)),
    ("RS-Momentum", "100 + %.1f x (EMA%d of 4-week change in ln RS) / rolling std of that change." % (RRG_SCALE, MOM_SPAN)),
    ("Relative momentum", "Cross-sectional z of 4/13/26-week relative returns, weighted 20/40/40."),
    ("Alpha", "13-week sum of residual returns vs benchmark; beta rolling 52w, Blume-shrunk, lagged 1 week."),
    ("Breadth", "% members > 50/200-EMA, % members with RS z>0, new-52w-high share, equal-weight vs cap-weight (nse only)."),
    ("Flows", "Sector traded-value share trend (4w/26w), 20-day net up/down traded value, optional NSDL FPI 3-fortnight z (10-day lag)."),
    ("Context", "Sector median P/E (cheap = positive) and macro tilt (INR/Brent/copper). Current snapshot only; excluded from backtest."),
    ("Composite", "Weights price/breadth/flow/context = %s, renormalised over available layers." % LAYER_W),
    ("Hysteresis", "Quadrant switches only beyond +/-%.1f of 100 and after %d consecutive weeks." % (HYST, CONFIRM_WEEKS)),
    ("States", "Early Improving: Improving quadrant + breadth>0 + flow>0. Confirmed Leading: Leading + composite>0 + breadth not weak. "
               "Exhausting: Weakening quadrant with falling/weak breadth."),
    ("Rotation index", "Mean rolling-52w percentile of: low 4w rank-correlation of sector returns, leader turnover, "
                       "dispersion, low PCA first-component share. >0.67 High, <0.33 Low."),
    ("Change-points", "8-week t-stat of weekly relative return; tabular CUSUM (k=0.5, h=4) on standardised relative return."),
    ("Backtest", "Walk-forward, all features use data <= t. IC = cross-sectional Spearman vs forward relative return; "
                 "t-stat uses n/horizon effective observations. Strategy: top-%d equal weight, 4-week rebalance, 15 bps cost per unit turnover." % TOP_N),
    ("LLM use", "Never a source of numbers. Used to classify Nifty-500 companies into sectors that lack a basket (validated against real symbols), "
                "to give a qualitative macro/cycle prior from supplied facts (excluded from backtest), and to explain the computed table."),
    ("Conviction", "0-100 heuristic = 50% layer agreement + 25% quadrant persistence (8w cap) + 25% 8w t-stat significance, scaled by core-layer coverage."),
    ("Significance tests", "Permutation test: top-N by score vs 500 random N-sector selections at the same dates. Moving-block bootstrap (8w) p-value for mean excess return."),
    ("Custom universe", "Equal-weight sector baskets vs a cap-weighted benchmark embed a size/breadth tilt in RS; read RS there as 'vs the cap-weighted market'."),
    ("Caveats", "Short history; current-membership baskets (survivorship); indices not directly investable; not investment advice."),
]


def save_outputs(res: dict, prefix: str) -> dict:
    OUTPUT_DIR.mkdir(exist_ok=True)
    base = OUTPUT_DIR / ("%s_%s" % (prefix, res["universe"]))
    xlsx, html = base.with_suffix(".xlsx"), base.with_suffix(".html")
    last = res["last"]
    layers = pd.DataFrame({
        "RS_Ratio": res["P"]["rs_ratio"].loc[last], "RS_Mom": res["P"]["rs_mom"].loc[last],
        "Price": res["P"]["score"].loc[last], "Breadth": res["S"]["breadth"].loc[last],
        "Flow": res["S"]["flow"].loc[last], "Composite_PIT": res["comp_pit"].loc[last]}).round(3)
    bt = res["backtest"]
    with pd.ExcelWriter(xlsx, engine="openpyxl") as w:
        res["summary"].round(3).to_excel(w, sheet_name="Summary", index=False)
        layers.to_excel(w, sheet_name="Layers")
        res["events"].to_excel(w, sheet_name="Transitions", index=False)
        res["intensity"].round(4).to_excel(w, sheet_name="Intensity")
        res["states"].tail(26).T.to_excel(w, sheet_name="State History 26w")
        if bt:
            bt["ic"].round(4).to_excel(w, sheet_name="Backtest IC", index=False)
            bt["state"].round(4).to_excel(w, sheet_name="Backtest States", index=False)
            bt["strategies"].round(4).to_excel(w, sheet_name="Backtest Strategy", index=False)
            if not bt["event_summary"].empty:
                bt["event_summary"].round(4).to_excel(w, sheet_name="Backtest Events", index=False)
        info = res["C"].get("llm_info")
        if info:
            pd.DataFrame({"Sector": info["scores"].index, "Score(-2..2)": info["scores"].values,
                          "Reason": [info["reasons"].get(k, "") for k in info["scores"].index]}).to_excel(
                w, sheet_name="LLM Macro Prior", index=False,
                startrow=3)
            ws = w.sheets["LLM Macro Prior"]
            ws["A1"] = "Phase: %s (confidence %.2f). %s  [LLM judgement from supplied facts; unverified; excluded from backtest]" % (
                info["phase"], info["confidence"], info["rationale"])
        if res.get("narrative"):
            pd.DataFrame({"Narrative (LLM, uses only table numbers)": res["narrative"].split("\n")}).to_excel(
                w, sheet_name="Narrative", index=False)
        pd.DataFrame(METHODOLOGY, columns=["Item", "Description"]).to_excel(w, sheet_name="Methodology", index=False)
    save_html(res, html)
    return dict(xlsx=str(xlsx), html=str(html))


STATE_COLOR = {"Early Improving": "#00897B", "Improving (unconfirmed)": "#80CBC4", "Confirmed Leading": "#2E7D32",
               "Leading (narrow)": "#9CCC65", "Exhausting": "#E65100", "Weakening (pullback)": "#FFB74D",
               "Lagging": "#C62828"}


def save_html(res: dict, path: Path) -> None:
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots
    last, P, S = res["last"], res["P"], res["S"]
    summ = res["summary"]
    figs = []

    # RRG
    fig = go.Figure()
    tail = 10
    rr, rm = P["rs_ratio"].tail(tail), P["rs_mom"].tail(tail)
    allx = rr.stack().dropna()
    lim = max(4.0, float(max(abs(allx - 100).max(), abs(rm.stack().dropna() - 100).max())) * 1.1) if len(allx) else 6.0
    for x0, x1, y0, y1, col in ((100, 100 + lim, 100, 100 + lim, "rgba(76,175,80,.08)"),
                                (100, 100 + lim, 100 - lim, 100, "rgba(255,193,7,.10)"),
                                (100 - lim, 100, 100 - lim, 100, "rgba(244,67,54,.08)"),
                                (100 - lim, 100, 100, 100 + lim, "rgba(33,150,243,.08)")):
        fig.add_shape(type="rect", x0=x0, x1=x1, y0=y0, y1=y1, fillcolor=col, line_width=0, layer="below")
    for txt, x, y in (("LEADING", 100 + lim * .8, 100 + lim * .95), ("WEAKENING", 100 + lim * .8, 100 - lim * .95),
                      ("LAGGING", 100 - lim * .8, 100 - lim * .95), ("IMPROVING", 100 - lim * .8, 100 + lim * .95)):
        fig.add_annotation(x=x, y=y, text=txt, showarrow=False, font=dict(color="#777", size=12))
    for _, r in summ.iterrows():
        sec = r["Sector"]
        xs, ys = rr[sec].dropna(), rm[sec].reindex(rr[sec].dropna().index)
        if xs.empty:
            continue
        col = STATE_COLOR.get(r["State"], "#555")
        fig.add_trace(go.Scatter(x=xs, y=ys, mode="lines", line=dict(color=col, width=1.5), opacity=.55,
                                 showlegend=False, hoverinfo="skip"))
        fig.add_trace(go.Scatter(x=[xs.iloc[-1]], y=[ys.iloc[-1]], mode="markers+text", text=[sec], textposition="top center",
                                 marker=dict(size=11, color=col, line=dict(width=1, color="#333")), name=sec, showlegend=False,
                                 hovertemplate="%s<br>%s<br>RS-Ratio %%{x:.2f} | RS-Mom %%{y:.2f}<extra></extra>" % (sec, r["State"])))
    fig.update_layout(title="Relative Rotation Graph (weekly, last %d weeks) - colour = model state" % tail,
                      xaxis=dict(title="RS-Ratio", range=[100 - lim, 100 + lim]),
                      yaxis=dict(title="RS-Momentum", range=[100 - lim, 100 + lim]), height=720, template="plotly_white")
    figs.append(fig)

    # Composite bar
    s2 = summ.sort_values("CompositeZ")
    fig = go.Figure(go.Bar(x=s2["CompositeZ"], y=s2["Sector"], orientation="h",
                           marker_color=[STATE_COLOR.get(s, "#777") for s in s2["State"]],
                           text=s2["State"], hovertemplate="%{y}: %{x:.2f}<br>%{text}<extra></extra>"))
    fig.update_layout(title="Composite rotation score (z) - colour = state", height=max(450, 22 * len(s2)), template="plotly_white")
    figs.append(fig)

    # Layer heat
    heat = summ.set_index("Sector")[["PriceZ", "BreadthZ", "FlowZ", "ValuationZ", "MacroZ"]]
    fig = go.Figure(go.Heatmap(z=heat.values, x=["Price", "Breadth", "Flow", "Valuation(z)", "Macro"], y=heat.index,
                               colorscale="RdYlGn", zmid=0, zmin=-2.5, zmax=2.5,
                               hovertemplate="%{y} / %{x}: %{z:.2f}<extra></extra>"))
    fig.update_layout(title="Layer agreement (green = supportive of rotation-in; blank = layer unavailable)",
                      height=max(450, 22 * len(heat)), template="plotly_white")
    fig.update_yaxes(autorange="reversed")
    figs.append(fig)

    # Intensity
    it = res["intensity"].dropna(subset=["RotationIndex"])
    if not it.empty:
        fig = make_subplots(rows=2, cols=1, shared_xaxes=True, row_heights=[.6, .4], vertical_spacing=.08,
                            subplot_titles=("Market rotation index (0-1)", "Components"))
        fig.add_trace(go.Scatter(x=it.index, y=it["RotationIndex"], name="Rotation index", line=dict(color="#6A1B9A")), 1, 1)
        fig.add_hline(y=.67, line_dash="dot", line_color="#C62828", row=1, col=1)
        fig.add_hline(y=.33, line_dash="dot", line_color="#2E7D32", row=1, col=1)
        for c in ("RankCorr_4w", "LeaderTurnover", "PC1_Share"):
            fig.add_trace(go.Scatter(x=res["intensity"].index, y=res["intensity"][c], name=c), 2, 1)
        fig.update_layout(height=620, template="plotly_white", title="Is rotation happening at all?")
        figs.append(fig)

    # Backtest
    bt = res["backtest"]
    if bt and bt["curves"]:
        fig = go.Figure()
        for k, v in bt["curves"].items():
            fig.add_trace(go.Scatter(x=v["ret"].index, y=(1 + v["ret"]).cumprod(), name=k))
        first = next(iter(bt["curves"].values()))
        fig.add_trace(go.Scatter(x=first["bench"].index, y=(1 + first["bench"].fillna(0)).cumprod(), name="Nifty 500",
                                 line=dict(color="#000", dash="dot")))
        fig.add_trace(go.Scatter(x=first["eqw"].index, y=(1 + first["eqw"].fillna(0)).cumprod(), name="Equal-wt all sectors",
                                 line=dict(color="#888", dash="dash")))
        fig.update_layout(title="Backtest: top-%d sector rotation (4w rebalance, 15bps cost, index returns)" % TOP_N,
                          height=480, template="plotly_white")
        figs.append(fig)

    def tbl(df, fmt=None):
        return df.to_html(index=False, float_format=lambda x: "%.3f" % x, border=0, classes="t", na_rep="")

    body = []
    for i, f in enumerate(figs):
        body.append(f.to_html(full_html=False, include_plotlyjs=(True if i == 0 else False)))
    reg = res["intensity"]["Regime"].dropna()
    reg_now = reg.iloc[-1] if len(reg) else "n/a"
    ri = res["intensity"]["RotationIndex"].dropna()
    head = ("<h1>Sector Rotation - %s universe</h1><p>As of <b>%s</b>. Market rotation regime: <b>%s</b> (index %s).</p>"
            % (res["universe"], last.date(), reg_now, "%.2f" % ri.iloc[-1] if len(ri) else "n/a"))
    cols = ["Sector", "State", "Stance", "Conviction", "Composite(0-100)", "RS_Ratio", "RS_Momentum", "BreadthZ", "FlowZ",
            "RelRet_13w", "Pct>50EMA", "PctOutperf", "t_stat_8w", "LastCUSUM", "Layers", "Basket"]
    parts = [head]
    if res.get("narrative"):
        parts.append("<h2>Reading (LLM, from the table below only)</h2><div style='white-space:pre-wrap;background:#f7f9fc;padding:10px;border-left:4px solid #1976D2'>%s</div>"
                     % res["narrative"].replace("<", "&lt;"))
    info = res["C"].get("llm_info")
    if info:
        parts.append("<p><b>Macro/cycle prior (LLM, unverified):</b> %s (confidence %.2f). %s</p>" % (info["phase"], info["confidence"], info["rationale"]))
    parts += ["<h2>Current state</h2>", tbl(res["summary"][cols])]
    parts += body[:3]
    parts += ["<h2>Recent transitions</h2>", tbl(res["events"].sort_values("Date", ascending=False).head(25))]
    parts += body[3:]
    if bt:
        parts += ["<h2>Backtest - signal rank IC</h2>", tbl(bt["ic"]), "<h2>Forward relative return by state</h2>", tbl(bt["state"]),
                  "<h2>Strategy</h2>", tbl(bt["strategies"])]
    parts.append("<h2>Methodology & limitations</h2><ul>%s</ul>" % "".join("<li><b>%s</b>: %s</li>" % m for m in METHODOLOGY))
    css = ("body{font-family:-apple-system,Segoe UI,sans-serif;max-width:1250px;margin:20px auto;padding:0 12px}"
           "table.t{border-collapse:collapse;font-size:12px;margin:8px 0}table.t th{background:#e3f2fd;padding:4px 8px;text-align:left}"
           "table.t td{padding:3px 8px;border-bottom:1px solid #eee}")
    Path(path).write_text("<html><head><meta charset='utf-8'><title>Sector Rotation</title><style>%s</style></head><body>%s</body></html>"
                          % (css, "".join(parts)))


def evidence_verdict(bt: dict) -> str:
    """Plain statement of whether the backtest supports trusting the composite."""
    ic = bt["ic"]
    row = ic[(ic["Signal"] == "Composite (PIT)") & (ic["Horizon"] == "13w")]
    st = bt["strategies"]
    comp = st[st["Strategy"].str.startswith("Composite")]
    bits = []
    if len(row):
        t = float(row["t_stat"].iloc[0])
        bits.append("composite 13w rank-IC %+.3f (t=%+.2f, %s)" % (row["MeanIC"].iloc[0], t, "significant" if abs(t) >= 2 else "NOT significant"))
    if len(comp) and pd.notna(comp["Perm_p"].iloc[0]):
        p = float(comp["Perm_p"].iloc[0])
        bits.append("top-%d picks beat random sector picks with p=%.2f (%s)" % (TOP_N, p, "supported" if p < 0.05 else "NOT supported at 5%"))
    return "Evidence: " + "; ".join(bits) + "."


def print_report(res: dict) -> None:
    s = res["summary"]
    ri = res["intensity"]["RotationIndex"].dropna()
    reg = res["intensity"]["Regime"].dropna()
    print("\nAs of %s | rotation regime: %s (index %s)" % (res["last"].date(), reg.iloc[-1] if len(reg) else "n/a",
                                                         "%.2f" % ri.iloc[-1] if len(ri) else "n/a"))
    print("%-28s %-24s %5s %7s %8s %8s %7s %7s %7s" % ("Sector", "State", "Conv", "Comp", "RS-Rat", "RS-Mom", "Brdth", "Flow", "Lyrs"))
    for _, r in s.iterrows():
        f = lambda v: "   n/a" if pd.isna(v) else "%7.2f" % v   # noqa: E731
        print("%-28s %-24s %5s %7.0f %8.2f %8.2f %s %s %7s" % (r["Sector"][:28], r["State"],
              "n/a" if pd.isna(r["Conviction"]) else "%.0f" % r["Conviction"], r["Composite(0-100)"],
              r["RS_Ratio"], r["RS_Momentum"], f(r["BreadthZ"]), f(r["FlowZ"]), r["Layers"]))
    bt = res["backtest"]
    if bt and not bt["ic"].empty:
        print("\nRank IC (mean, t-stat) vs forward 13w relative return:")
        for _, r in bt["ic"][bt["ic"]["Horizon"] == "13w"].iterrows():
            print("  %-30s IC %+.3f  t %+.2f  (%d wks)" % (r["Signal"], r["MeanIC"], r["t_stat"], r["Weeks"]))
    if bt and not bt["strategies"].empty:
        print("\nStrategy (annualised):")
        print(bt["strategies"][["Strategy", "AnnReturn", "Benchmark", "Excess_vs_Bench", "VsRandomPicks_pctile", "Perm_p", "Bootstrap_p_excess"]].round(3).to_string(index=False))
        print(evidence_verdict(bt))
    if res.get("narrative"):
        print("\nReading (LLM):\n" + res["narrative"])
    print("\nFiles: %s\n       %s" % (res["paths"]["xlsx"], res["paths"]["html"]))


def main() -> None:
    ap = argparse.ArgumentParser(description="Layered sector-rotation detector (standalone).")
    ap.add_argument("--universe", choices=["nse", "custom", "both"], default="nse")
    ap.add_argument("--refresh", action="store_true", help="try to download longer index / FPI / macro history (needs network)")
    ap.add_argument("--start", help="history start date YYYY-MM-DD (default 2024-01-01; earlier needs --refresh)")
    ap.add_argument("--no-backtest", action="store_true")
    ap.add_argument("--no-llm", action="store_true", help="disable LLM-assisted baskets / macro prior / narrative")
    ap.add_argument("-o", "--output", default="sector_rotation", help="output file prefix inside Output/")
    a = ap.parse_args()
    for u in (["nse", "custom"] if a.universe == "both" else [a.universe]):
        run(u, refresh=a.refresh, start=a.start, do_backtest=not a.no_backtest, prefix=a.output, use_llm=not a.no_llm)


if __name__ == "__main__":
    main()
