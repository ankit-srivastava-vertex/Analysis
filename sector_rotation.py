"""
Sector Rotation Detector - layered, probabilistic, self-validating
==================================================================

SUMMARY
-------
Standalone module (it imports other project modules read-only and modifies no
other file) that identifies sector rotation in Indian equities by requiring
several *independent* layers to agree, then measuring how much to trust the
result.  Everything lives in this file; one run produces ONE Excel workbook and
ONE HTML page covering both sector universes.

LAYERS
------
  1 PRICE     JdK-style RS-Ratio / RS-Momentum (z-scored), 4/13/26-week relative
              momentum and beta-adjusted alpha.  Benchmark = the rest of the
              market (Nifty 500 *excluding* the sector, total-return based) so a
              sector is never compared with itself.
  2 BREADTH   % of members above 50/200-EMA, % outperforming, new 52w highs,
              equal- vs cap-weight participation.
  3 FLOWS     Sector share of traded value, up/down traded value, NSDL fortnightly
              FPI sector flows (cleaned; 10-day publication lag).
  4 CONTEXT   Point-in-time: index P/E history (own-history z), macro tilt with
              *estimated* factor sensitivities (INR, Brent, copper, DXY, US 10Y,
              India VIX, gold), global sector-peer momentum, FII stake changes.
  OVERLAYS    Not in the composite (no point-in-time history): quarterly
              earnings growth (Tickertape), Moneycontrol news scored by the LLM,
              an LLM macro/cycle prior.  They are logged so they can be
              validated going forward.
  5 INTENSITY "Is rotation happening at all?" - rank correlation, leader
              turnover, dispersion, PCA share; per-sector change-point alarms.
  6 STATES    Composite + state machine (hysteresis, 2-week confirmation).

ACCURACY MACHINERY
------------------
  * Calibrated probabilities: walk-forward logistic model giving P(sector beats
    the market over 4 weeks) and over 13 weeks, with embargoed retraining,
    reliability table, AUC, Brier skill.
  * Backtest: rank IC, forward return by state, state precision/recall against a
    volatility-scaled "true rotation" label, event study, by-year and by-regime
    breakdowns, top-N strategies on sector indices AND on tradable stock baskets
    (4- and 13-week rebalance, diversification cap per sector group), permutation
    and block-bootstrap tests, robustness grid with multiple-testing adjustment.
  * Forward test: every run appends its calls to a log; matured calls are scored
    later - the only evidence that is genuinely out-of-sample.
  * Self-tests (--selftest): point-in-time truncation test and unit checks.

DATA
----
  Network (default; --offline to disable, caches are used when unreachable):
    NSE daily index files (Close, P/E, P/B, Div Yield, 2016+), niftyindices
    constituent lists, NSDL FPI flows (existing project scraper), Moneycontrol
    news pages, Tickertape quarterly results, yfinance macro / global peers.
  Local read-only: .ohlcv_cache (split-adjusted stock bars),
    portfolio/.cache/ind_nifty500list.csv, index_constituents.json,
    .cache/tickertape_pe.csv, .cache/fii_stake_history.csv.
  NSE index API (equity-stock-Indices): current members of the Defence and Manufacturing sectors (no niftyindices
    file exists for them) and of every index on the Other-indices tab, cached 7 days in data/sector_rotation/.
  This module writes only to data/sector_rotation/ and Output/.

USAGE
-----
    python sector_rotation.py                    # all three tabs: nse, custom, other
    python sector_rotation.py --universe nse      # nse | custom | other | both (nse+custom) | all
    python sector_rotation.py --offline          # caches only
    python sector_rotation.py --no-llm           # fully deterministic
    python sector_rotation.py --selftest
    python sector_rotation.py --start 2018-01-01 --benchmark nifty500

OUTPUT
------
    Output/sector_rotation.xlsx   (sheets prefixed NSE / CUS / OTH + shared sheets; OTH = other NSE indices:
                                   summary, detail, layers, transitions, state history, constituents with
                                   free-float weights, RS history)
    Output/sector_rotation.html   (one page, plain-language guides; a third tab 'Other NSE indices' covers
                                   size/segment, thematic and SME indices: same layers, composite, states,
                                   week-by-week rotation, layer agreement and transitions as the sector tabs, but
                                   scored only among themselves against Nifty 500 total return, with no
                                   probabilities or backtests;
                                   the NSE and custom tabs each have a "Week-by-week rotation" section before the
                                   RRG: a 13-week sector-rank heatmap and a click-to-fade
                                   rank-path line chart with 4-week / 6-week / 13-week view buttons, built from the
                                   point-in-time composite;
                                   probability model, rotation intensity, forward test and all
                                   backtests sit in one collapsed "Model evidence & validation"
                                   block per tab; the tradable-baskets table is click-sortable)

LIMITATIONS (read before trusting any number)
---------------------------------------------
  * Constituent baskets use CURRENT membership: survivorship / look-ahead bias in
    breadth, flow and stock-basket results.  Official indices are free of it.
  * Several newer NSE sector indices have short official history; older periods
    are back-filled with an equal-weight proxy of constituents (price only).
  * Earnings, news and the LLM prior have no point-in-time history yet.
  * The 2024-26 window was seen during development, so it is not a clean
    hold-out; the forward test is the only fully clean evidence.
  * No signal is "highly accurate": published sector-rotation signals show rank
    IC of about 0.03-0.08.  This is analysis, not investment advice.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import glob
import gzip
import hashlib
import html as htmllib
import io
import json
import os
import re
import time
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

# ─── Paths ───────────────────────────────────────────────────────────────────

ROOT = Path(__file__).resolve().parent
NSE_CACHE_DIR = ROOT / "data" / "nse_index_history"      # read-only fallback
OHLCV_DIR = ROOT / ".ohlcv_cache"                        # read-only
NIFTY500_CSV = ROOT / "portfolio" / ".cache" / "ind_nifty500list.csv"
CUSTOM_JSON = ROOT / "index_constituents.json"
PE_CSV = ROOT / ".cache" / "tickertape_pe.csv"
FII_STAKE_CSV = ROOT / ".cache" / "fii_stake_history.csv"
OWN_DIR = ROOT / "data" / "sector_rotation"              # written by this module
OUTPUT_DIR = ROOT / "Output"

# ─── Model parameters ────────────────────────────────────────────────────────

DEFAULT_START = "2016-01-01"
Z_WINDOW = 52          # weeks for rolling z-scores
Z_MIN = 26             # min weeks before a z-score is emitted
RRG_SCALE = 2.0        # RS axes = 100 + RRG_SCALE * z
MOM_SPAN = 3           # EMA smoothing of the 4-week RS change
HYST = 0.5             # hysteresis band around 100 (RRG units)
CONFIRM_WEEKS = 2      # weeks a new quadrant must persist
REL_HORIZONS = {4: 0.2, 13: 0.4, 26: 0.4}
BETA_SHRINK = 0.67     # Blume adjustment toward 1
DATA_ERR_RET = 0.60    # |1-day return| above this is a data error (cache is split-adjusted)
TOP_N = 5
GROUP_CAP = 2          # max sectors per group in the diversified strategy
HORIZONS = (4, 13)
# Evidence-based weighting (see the Layer-by-layer IC table): price/relative strength is the only layer with a reliable
# signal, so it IS the composite.  Breadth is a confirmation filter (not a weight); flow and context are display-only.
LAYER_W = {"price": 1.0}
LEGACY_W = {"price": 0.40, "breadth": 0.25, "flow": 0.20, "context": 0.15}   # previous blend, kept for comparison only
BREADTH_PENALTY = 10.0   # unconfirmed sectors are pushed to the bottom of the ranking in the breadth-filtered strategy
EDGE_WINDOW = 52         # matured weeks used by the recency guard
PRICE_W = {"level": 0.25, "mom": 0.25, "relmom": 0.30, "alpha": 0.20}
FPI_LAG_DAYS = 10      # conservative publication lag assumption for NSDL fortnightly data
OWNERSHIP_LAG_DAYS = 45
INDEX_COST_BPS = 15
BASKET_COST_BPS = 30   # one-way, per unit of turnover, for stock baskets
BASKET_K = 10          # liquid constituents per sector basket
N_PERM = 500
STATE_ACTION = {
    "Early Improving": "Accumulate - rotation-in forming, confirmed by breadth",
    "Improving (unconfirmed)": "Watchlist - RS turning but breadth not confirming",
    "Confirmed Leading": "Overweight / hold - leadership is broad",
    "Leading (narrow)": "Hold, tighten risk - leadership narrow or composite fading",
    "Exhausting": "Reduce / book profits - momentum and breadth rolling over",
    "Weakening (pullback)": "Hold light - momentum fading, breadth intact",
    "Lagging": "Avoid / underweight",
}

# ─── Sector definitions ──────────────────────────────────────────────────────

# display, NSE daily-file index name, niftyindices name (local-cache fallback key)
NSE_SECTORS = [
    ("Auto", "Nifty Auto", "NIFTY AUTO"), ("Bank", "Nifty Bank", "NIFTY BANK"),
    ("Private Bank", "Nifty Private Bank", "NIFTY PVT BANK"), ("PSU Bank", "Nifty PSU Bank", "NIFTY PSU BANK"),
    ("Financial Services", "Nifty Financial Services", "NIFTY FIN SERVICE"), ("IT", "Nifty IT", "NIFTY IT"),
    ("FMCG", "Nifty FMCG", "NIFTY FMCG"), ("Pharma", "Nifty Pharma", "NIFTY PHARMA"),
    ("Healthcare", "Nifty Healthcare Index", "NIFTY HEALTHCARE"), ("Metal", "Nifty Metal", "NIFTY METAL"),
    ("Media", "Nifty Media", "NIFTY MEDIA"), ("Realty", "Nifty Realty", "NIFTY REALTY"),
    ("Energy", "Nifty Energy", "NIFTY ENERGY"), ("Oil & Gas", "Nifty Oil & Gas", "NIFTY OIL AND GAS"),
    ("Consumer Durables", "Nifty Consumer Durables", "NIFTY CONSR DURBL"),
    ("Capital Goods", "Nifty Capital Goods", "NIFTY CAPITAL GOODS"),
    ("Capital Markets", "Nifty Capital Markets", "NIFTY CAPITAL MARKETS"), ("Cement", "Nifty Cement", "NIFTY CEMENT"),
    ("Chemicals", "Nifty Chemicals", "NIFTY CHEMICALS"), ("Construction", "Nifty Construction", "NIFTY CONSTRUCTION"),
    ("Consumer Services", "Nifty Consumer Services", "NIFTY CONSUMER SERVICES"),
    ("Commercial & Transport Svcs", "Nifty Commercial & Transport Services", "NIFTY COMMERCIAL & TRANSPORT SERVICES"),
    ("Hospitals", "Nifty Hospitals", "NIFTY HOSPITALS"), ("Housing Finance", "Nifty Housing Finance", "NIFTY HOUSING FINANCE"),
    ("Insurance", "Nifty Insurance", "NIFTY INSURANCE"), ("NBFC", "Nifty NBFC", "NIFTY NBFC"),
    ("Power", "Nifty Power", "NIFTY POWER"), ("Retail", "Nifty Retail", "NIFTY RETAIL"),
    ("Telecommunications", "Nifty Telecommunications", "NIFTY TELECOMMUNICATIONS"),
    ("Transportation & Logistics", "Nifty Transportation & Logistics", "NIFTY TRANSPORTATION & LOGISTICS"),
    # No niftyindices constituent file is published for these two; their members come from the NSE index API (NSE_API_SYMBOL).
    ("Defence", "Nifty India Defence", "NIFTY IND DEFENCE"), ("Manufacturing", "Nifty India Manufacturing", "NIFTY INDIA MFG"),
]
NSE_API_SYMBOL = {"Defence": "NIFTY IND DEFENCE", "Manufacturing": "NIFTY INDIA MFG"}
BENCH_NAME = "Nifty 500"
NO_OFFICIAL = pd.Timestamp("2100-01-01")     # marker: sector has no official index series
SIZE_INDICES = ("Nifty Midcap 150", "Nifty 100")      # size factor = Midcap150 / Nifty100

# Other NSE indices shown on their own tab (scored among themselves); they never enter the sector composite.
# display, daily-file names (newest first; older spellings are chain-linked in), NSE API symbol, type
OTHER_INDICES = [
    ("Nifty 50", ("Nifty 50",), "NIFTY 50", "Size & segment"),
    ("Nifty Next 50", ("Nifty Next 50",), "NIFTY NEXT 50", "Size & segment"),
    ("Nifty 100", ("Nifty 100",), "NIFTY 100", "Size & segment"),
    ("Nifty Midcap 100", ("NIFTY Midcap 100", "Nifty Free Float Midcap 100", "Nifty Midcap 100"), "NIFTY MIDCAP 100", "Size & segment"),
    ("Nifty Midcap 150", ("Nifty Midcap 150",), "NIFTY MIDCAP 150", "Size & segment"),
    ("Nifty Smallcap 100", ("NIFTY Smallcap 100", "Nifty Free Float Smallcap 100", "Nifty Smallcap 100"), "NIFTY SMLCAP 100", "Size & segment"),
    ("Nifty Smallcap 250", ("Nifty Smallcap 250",), "NIFTY SMLCAP 250", "Size & segment"),
    ("Nifty Smallcap 500", ("Nifty Smallcap 500",), "NIFTY SMALLCAP 500", "Size & segment"),
    ("Nifty MidSmallcap 400", ("Nifty MidSmallcap 400",), "NIFTY MIDSML 400", "Size & segment"),
    ("Nifty Microcap 250", ("Nifty Microcap 250",), "NIFTY MICROCAP250", "Size & segment"),
    ("Nifty MidSmall Healthcare", ("Nifty MidSmall Healthcare",), "NIFTY MIDSML HLTH", "Thematic"),
    ("Nifty MidSmall Financial Services", ("Nifty MidSmall Financial Services",), "NIFTY MS FIN SERV", "Thematic"),
    ("Nifty MidSmall IT & Telecom", ("Nifty MidSmall IT & Telecom",), "NIFTY MS IT TELCM", "Thematic"),
    ("Nifty MidSmall India Consumption", ("Nifty MidSmall India Consumption",), "NIFTY MS IND CONS", "Thematic"),
    ("Nifty500 Healthcare", ("Nifty500 Healthcare",), "NIFTY500 HEALTH", "Thematic"),
    ("Nifty India Consumption", ("Nifty India Consumption",), "NIFTY CONSUMPTION", "Thematic"),
    ("Nifty Infrastructure", ("Nifty Infrastructure",), "NIFTY INFRA", "Thematic"),
    ("Nifty MNC", ("Nifty MNC",), "NIFTY MNC", "Thematic"),
    ("Nifty PSE", ("Nifty PSE",), "NIFTY PSE", "Thematic"),
    ("Nifty Services Sector", ("Nifty Services Sector",), "NIFTY SERV SECTOR", "Thematic"),
    ("Nifty India Digital", ("Nifty India Digital",), "NIFTY IND DIGITAL", "Thematic"),
    ("Nifty India Tourism", ("Nifty India Tourism",), "NIFTY IND TOURISM", "Thematic"),
    ("Nifty EV & New Age Automotive", ("Nifty EV & New Age Automotive",), "NIFTY EV", "Thematic"),
    ("Nifty Mobility", ("Nifty Mobility",), "NIFTY MOBILITY", "Thematic"),
    ("Nifty Housing", ("Nifty Housing",), "NIFTY HOUSING", "Thematic"),
    ("Nifty IPO", ("Nifty IPO",), "NIFTY IPO", "Thematic"),
    ("Nifty India Internet", ("Nifty India Internet",), "NIFTY INTERNET", "Thematic"),
    ("Nifty India Infrastructure & Logistics", ("Nifty India Infrastructure & Logistics",), "NIFTY INFRALOG", "Thematic"),
    ("Nifty SME Emerge", ("NIFTY SME EMERGE",), "NIFTY SME EMERGE", "SME"),
]
# The benchmark itself: shown for reference (returns, valuation, constituents) but has no relative strength.
OTHER_BENCH = ("Nifty 500 (benchmark)", ("Nifty 500",), "NIFTY 500", "Benchmark")
OTHER_GROUP = {d: k for d, _, _, k in OTHER_INDICES}      # comparison family inside the Other-indices universe

_PSU_BANK_RE = (r"state bank of india|bank of baroda|punjab national|canara bank|"
                r"union bank|bank of india|indian bank|indian overseas|uco bank|"
                r"central bank of india|bank of maharashtra|punjab & sind|"
                r"punjab and sind|jammu")
_HOSPITAL_RE = (r"hospital|health ?care|diagnostic|medical|medanta|apollo|fortis|"
                r"narayana|rainbow|aster dm|krishna institute|global health|"
                r"vijaya|thyrocare|metropolis|lal path|dr\.? ?lal")

# Approximate baskets, used only where no official constituent list can be downloaded.
BASKETS = {
    "Auto": dict(ind=["Automobile and Auto Components"]),
    "Bank": dict(ind=["Financial Services"], inc=r"\bbank\b", custom=["PrivateBanks"]),
    "Private Bank": dict(ind=["Financial Services"], inc=r"\bbank\b", exc=_PSU_BANK_RE, custom=["PrivateBanks"]),
    "PSU Bank": dict(ind=["Financial Services"], inc=_PSU_BANK_RE),
    "Financial Services": dict(ind=["Financial Services"]),
    "IT": dict(ind=["Information Technology"]),
    "FMCG": dict(ind=["Fast Moving Consumer Goods"]),
    "Pharma": dict(ind=["Healthcare"], exc=_HOSPITAL_RE),
    "Healthcare": dict(ind=["Healthcare"]),
    "Metal": dict(ind=["Metals & Mining"]),
    "Media": dict(ind=["Media Entertainment & Publication"]),
    "Realty": dict(ind=["Realty"]),
    "Energy": dict(ind=["Oil Gas & Consumable Fuels", "Power"]),
    "Oil & Gas": dict(ind=["Oil Gas & Consumable Fuels"]),
    "Consumer Durables": dict(ind=["Consumer Durables"]),
    "Capital Goods": dict(ind=["Capital Goods"]),
    "Capital Markets": dict(custom=["Exchange&Brokers", "WealthManagement", "AssetManagement"]),
    "Cement": dict(ind=["Construction Materials"]),
    "Chemicals": dict(ind=["Chemicals"]),
    "Construction": dict(ind=["Construction"]),
    "Consumer Services": dict(ind=["Consumer Services"]),
    "Commercial & Transport Svcs": dict(ind=["Services"]),
    "Hospitals": dict(ind=["Healthcare"], inc=_HOSPITAL_RE, custom=["Hospitals"]),
    "Housing Finance": dict(custom=["HousingFinance"]),
    "Insurance": dict(ind=["Financial Services"], inc=r"insurance|life ", custom=["Insurance"]),
    "NBFC": dict(custom=["NBFC"]),
    "Power": dict(ind=["Power"]),
    "Telecommunications": dict(ind=["Telecommunication"]),
}

# NSDL FPI categories (current classification, since 2022) per sector.  Where NSDL
# has no category as fine as the sector, the parent category is used and the flow
# is "group level" (identical for the sub-sectors that share it).
FPI_MAP = {
    "Auto": ["Automobile and Auto Components"], "Bank": ["Financial Services"], "Private Bank": ["Financial Services"],
    "PSU Bank": ["Financial Services"], "Financial Services": ["Financial Services"], "IT": ["Information Technology"],
    "FMCG": ["Fast Moving Consumer Goods"], "Pharma": ["Healthcare"], "Healthcare": ["Healthcare"],
    "Metal": ["Metals & Mining"], "Media": ["Media, Entertainment & Publication"], "Realty": ["Realty"],
    "Energy": ["Oil, Gas & Consumable Fuels", "Power"], "Oil & Gas": ["Oil, Gas & Consumable Fuels"],
    "Consumer Durables": ["Consumer Durables"], "Capital Goods": ["Capital Goods"],
    "Capital Markets": ["Financial Services"], "Cement": ["Construction Materials"], "Chemicals": ["Chemicals"],
    "Construction": ["Construction"], "Consumer Services": ["Consumer Services"],
    "Commercial & Transport Svcs": ["Services"], "Hospitals": ["Healthcare"], "Housing Finance": ["Financial Services"],
    "Insurance": ["Financial Services"], "NBFC": ["Financial Services"], "Power": ["Power"],
    "Retail": ["Consumer Services"], "Telecommunications": ["Telecommunication"], "Transportation & Logistics": ["Services"],
    "Defence": ["Capital Goods"],
    # custom universe
    "PrivateBanks": ["Financial Services"], "SmallFinanceBanks": ["Financial Services"], "Microfinance": ["Financial Services"],
    "Exchange&Brokers": ["Financial Services"], "WealthManagement": ["Financial Services"], "AssetManagement": ["Financial Services"],
    "FintechCompanies": ["Financial Services"], "HousingFinance": ["Financial Services"],
    "HealthcareServiceProvider": ["Healthcare"], "MedicalEquipment": ["Healthcare"],
    "Chemical": ["Chemicals"], "SpecialityChemicals": ["Chemicals"], "Infra": ["Construction"],
    "Electrical&Transmission": ["Capital Goods"], "Transformers": ["Capital Goods"], "Wires&Cables": ["Capital Goods"],
    "Pumps&Engines": ["Capital Goods"], "OtherIndustrial": ["Capital Goods"], "Forgings": ["Capital Goods"],
    "Aerospace&Defense": ["Capital Goods"], "Rail": ["Capital Goods"], "Ships": ["Capital Goods"],
    "Electronics": ["Consumer Durables"], "Renewable": ["Power"], "AutoComponents": ["Automobile and Auto Components"],
    "Tyres": ["Automobile and Auto Components"], "Jewellery": ["Consumer Durables"], "MetalPipes": ["Metals & Mining"],
    "Plastic": ["Chemicals"], "Explosives": ["Chemicals"], "IndustrialGases": ["Chemicals"],
}

# Mutually exclusive groups: the diversification cap and sub-sector drill-down use these.
NSE_GROUP = {
    "Bank": "Financials", "Private Bank": "Financials", "PSU Bank": "Financials", "Financial Services": "Financials",
    "Capital Markets": "Financials", "Housing Finance": "Financials", "Insurance": "Financials", "NBFC": "Financials",
    "IT": "IT", "Pharma": "Healthcare", "Healthcare": "Healthcare", "Hospitals": "Healthcare", "Auto": "Auto",
    "FMCG": "Consumer", "Consumer Durables": "Consumer", "Consumer Services": "Consumer", "Retail": "Consumer",
    "Metal": "Materials", "Cement": "Materials", "Chemicals": "Materials",
    "Energy": "Energy & Power", "Oil & Gas": "Energy & Power", "Power": "Energy & Power",
    "Capital Goods": "Industrials & Infra", "Construction": "Industrials & Infra",
    "Commercial & Transport Svcs": "Industrials & Infra", "Transportation & Logistics": "Industrials & Infra",
    "Defence": "Industrials & Infra", "Manufacturing": "Industrials & Infra",
    "Realty": "Realty", "Telecommunications": "Telecom & Media", "Media": "Telecom & Media",
}
CUSTOM_GROUP = {
    "IT": "IT", "NBFC": "Financials", "HousingFinance": "Financials", "Insurance": "Financials", "PrivateBanks": "Financials",
    "SmallFinanceBanks": "Financials", "Microfinance": "Financials", "Exchange&Brokers": "Financials",
    "WealthManagement": "Financials", "AssetManagement": "Financials", "FintechCompanies": "Financials",
    "Pharma": "Healthcare", "Hospitals": "Healthcare", "MedicalEquipment": "Healthcare", "HealthcareServiceProvider": "Healthcare",
    "Chemical": "Materials", "SpecialityChemicals": "Materials", "Plastic": "Materials", "MetalPipes": "Materials",
    "Explosives": "Materials", "IndustrialGases": "Materials",
    "Wires&Cables": "Industrials & Infra", "Electrical&Transmission": "Industrials & Infra", "Transformers": "Industrials & Infra",
    "Pumps&Engines": "Industrials & Infra", "OtherIndustrial": "Industrials & Infra", "Forgings": "Industrials & Infra",
    "Electronics": "Industrials & Infra", "Aerospace&Defense": "Industrials & Infra", "Ships": "Industrials & Infra",
    "Rail": "Industrials & Infra", "Infra": "Industrials & Infra",
    "Renewable": "Energy & Power", "AutoComponents": "Auto", "Tyres": "Auto", "Jewellery": "Consumer",
}

# Global peer ETF per sector (relative to SPY) - a context input, not a data source of truth.
GLOBAL_PEER = {
    "IT": "XLK", "Pharma": "XLV", "Healthcare": "XLV", "Hospitals": "XLV", "Bank": "XLF", "Private Bank": "XLF",
    "PSU Bank": "XLF", "Financial Services": "XLF", "NBFC": "XLF", "Capital Markets": "XLF", "Insurance": "XLF",
    "Housing Finance": "XLF", "Metal": "XME", "Energy": "XLE", "Oil & Gas": "XLE", "Auto": "CARZ",
    "Consumer Durables": "XLY", "Consumer Services": "XLY", "Retail": "XLY", "FMCG": "XLP", "Power": "XLU",
    "Realty": "XLRE", "Telecommunications": "XLC", "Capital Goods": "XLI", "Construction": "XLI",
    "Commercial & Transport Svcs": "XLI", "Transportation & Logistics": "XLI", "Chemicals": "XLB", "Cement": "XLB",
    "Defence": "XLI", "Manufacturing": "XLI",
    "Media": "XLC",
    "PrivateBanks": "XLF", "SmallFinanceBanks": "XLF", "Exchange&Brokers": "XLF", "WealthManagement": "XLF",
    "AssetManagement": "XLF", "HealthcareServiceProvider": "XLV", "MedicalEquipment": "XLV", "Chemical": "XLB",
    "SpecialityChemicals": "XLB", "AutoComponents": "CARZ", "Tyres": "CARZ", "Renewable": "XLU", "Jewellery": "XLY",
}
MACRO_TICKERS = {"usdinr": "INR=X", "brent": "BZ=F", "copper": "HG=F", "dxy": "DX-Y.NYB", "us10y": "^TNX",
                 "vix": "^INDIAVIX", "gold": "GC=F"}
GLOBAL_TICKERS = ["SPY", "XLK", "XLV", "XLF", "XLE", "XME", "CARZ", "XLY", "XLP", "XLU", "XLRE", "XLC", "XLI", "XLB"]
NEWS_SECTIONS = ["markets", "stocks", "economy", "earnings", "banks", "companies", "commodities", "auto", "infra",
                 "real-estate", "technology"]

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
    """NaN-aware weighted mean of frames that may have different columns/index.

    Missing cells (including columns a frame does not have) simply drop out and
    the remaining weights are renormalised.
    """
    frames = {k: f for k, f in parts.items() if f is not None and k in weights and f.notna().to_numpy().any()}
    if not frames:
        return None
    idx, cols = None, None
    for f in frames.values():
        idx = f.index if idx is None else idx.union(f.index)
        cols = f.columns if cols is None else cols.union(f.columns)
    num = pd.DataFrame(0.0, index=idx, columns=cols)
    den = pd.DataFrame(0.0, index=idx, columns=cols)
    for k, f in frames.items():
        f = f.reindex(index=idx, columns=cols)
        num = num + f.fillna(0) * weights[k]
        den = den + f.notna().astype(float) * weights[k]
    return num / den.replace(0, np.nan)


def roll_z(df: pd.DataFrame, win: int = Z_WINDOW, minp: int = Z_MIN) -> pd.DataFrame:
    mu = df.rolling(win, min_periods=minp).mean()
    sd = df.rolling(win, min_periods=minp).std().replace(0, np.nan)
    return (df - mu) / sd


def to_weekly_last(daily):
    """Weekly (Fri) close; the final bucket is dated to the last real session."""
    w = daily.resample("W-FRI").last().dropna(how="all")
    last = daily.dropna(how="all").index.max()
    if len(w) and w.index[-1] > last:
        w.index = list(w.index[:-1]) + [last]
    return w


def row_spearman(a: pd.DataFrame, b: pd.DataFrame, min_n: int = 8) -> pd.Series:
    """Row-wise Spearman rank correlation (vectorised); NaN when fewer than min_n pairs."""
    a, b = a.align(b, join="inner")
    m = a.notna() & b.notna()
    ra, rb = a.where(m).rank(axis=1), b.where(m).rank(axis=1)
    da, db = ra.sub(ra.mean(axis=1), axis=0), rb.sub(rb.mean(axis=1), axis=0)
    den = np.sqrt((da ** 2).sum(axis=1) * (db ** 2).sum(axis=1)).replace(0, np.nan)
    out = (da * db).sum(axis=1) / den
    out[m.sum(axis=1) < min_n] = np.nan
    return out


def _fmt_pct(x) -> str:
    return "n/a" if pd.isna(x) else "%+.1f%%" % (100 * x)


def _norm_ind(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s).lower())


def _http():
    import requests
    s = requests.Session()
    s.headers.update({"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                                    "(KHTML, like Gecko) Chrome/120 Safari/537.36", "Accept-Language": "en-US,en;q=0.9"})
    return s


# ─── Data: daily index panel (NSE daily index files) ─────────────────────────

INDEX_PANEL = OWN_DIR / "index_daily.csv.gz"
INDEX_MISSING = OWN_DIR / "index_daily_missing.json"
_BHAV_URL = "https://archives.nseindia.com/content/indices/ind_close_all_%s.csv"


def _parse_bhav(text: str, day: pd.Timestamp) -> pd.DataFrame:
    df = pd.read_csv(io.StringIO(text))
    df.columns = [c.strip() for c in df.columns]
    out = pd.DataFrame({"Date": day, "Index": df["Index Name"].astype(str).str.strip(),
                        "Close": pd.to_numeric(df["Closing Index Value"], errors="coerce"),
                        "PE": pd.to_numeric(df.get("P/E"), errors="coerce"),
                        "PB": pd.to_numeric(df.get("P/B"), errors="coerce"),
                        "DY": pd.to_numeric(df.get("Div Yield"), errors="coerce")})
    return out.dropna(subset=["Close"])


def _fetch_bhav_day(sess, day: pd.Timestamp):
    """DataFrame on success, 'missing' for a non-trading day, None on a transient error."""
    try:
        r = sess.get(_BHAV_URL % day.strftime("%d%m%Y"), timeout=15)
    except Exception:
        return None
    if r.status_code == 404:
        return "missing"
    if r.status_code != 200 or "Index Name" not in r.text[:300]:
        return None
    try:
        return _parse_bhav(r.text, day)
    except Exception:
        return None


def load_index_panel(start: dt.date, online: bool = True, log=print) -> pd.DataFrame:
    """Long panel (Date, Index, Close, PE, PB, DY) built incrementally from NSE daily index files."""
    OWN_DIR.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame(columns=["Date", "Index", "Close", "PE", "PB", "DY"])
    if INDEX_PANEL.exists():
        try:
            df = pd.read_csv(INDEX_PANEL, parse_dates=["Date"])
        except Exception:
            pass
    missing = set()
    if INDEX_MISSING.exists():
        try:
            missing = set(json.loads(INDEX_MISSING.read_text()))
        except Exception:
            pass
    if online:
        have = set(df["Date"].dt.strftime("%Y-%m-%d")) if len(df) else set()
        today = pd.Timestamp(dt.date.today())
        want = [d for d in pd.bdate_range(pd.Timestamp(start), today)
                if d.strftime("%Y-%m-%d") not in have and d.strftime("%Y-%m-%d") not in missing]
        if want:
            log("      NSE daily index files: fetching %d day(s) ..." % len(want))
            sess, new, fails = _http(), [], 0
            with cf.ThreadPoolExecutor(max_workers=6) as ex:
                for d, res in zip(want, ex.map(lambda x: _fetch_bhav_day(sess, x), want)):
                    if isinstance(res, pd.DataFrame):
                        new.append(res)
                    elif res == "missing":
                        if (today - d).days > 5:
                            missing.add(d.strftime("%Y-%m-%d"))
                    else:
                        fails += 1
            if new:
                df = pd.concat([df] + new, ignore_index=True)
                df = df.drop_duplicates(["Date", "Index"], keep="last").sort_values(["Index", "Date"])
                df.to_csv(INDEX_PANEL, index=False, compression="gzip")
            INDEX_MISSING.write_text(json.dumps(sorted(missing)))
            if fails:
                log("      (%d day(s) could not be fetched - they will be retried next run)" % fails)
    return df


INDEX_OHLC = OWN_DIR / "index_ohlc.csv.gz"


def _fetch_ohlc_day(sess, day: pd.Timestamp):
    """Open/High/Low/Close/Volume of every index for one session (None on a transient error, 'missing' on a holiday)."""
    r = None
    for attempt in range(3):
        try:
            r = sess.get(_BHAV_URL % day.strftime("%d%m%Y"), timeout=15)
            if r.status_code in (403, 429):
                return "blocked"
            if r.status_code == 404 or (r.status_code == 200 and "Index Name" in r.text[:300]):
                break
        except Exception:
            r = None
        time.sleep(1.0 * (attempt + 1))
    if r is None:
        return None
    if r.status_code == 404:
        return "missing"
    if r.status_code != 200 or "Index Name" not in r.text[:300]:
        return None
    try:
        df = pd.read_csv(io.StringIO(r.text))
        df.columns = [c.strip() for c in df.columns]
        num = lambda c: pd.to_numeric(df.get(c), errors="coerce")
        out = pd.DataFrame({"Date": day, "Index": df["Index Name"].astype(str).str.strip(), "Open": num("Open Index Value"),
                            "High": num("High Index Value"), "Low": num("Low Index Value"), "Close": num("Closing Index Value"),
                            "Volume": num("Volume")})
        return out.dropna(subset=["Close"])
    except Exception:
        return None


def update_index_ohlc(panel: pd.DataFrame, online: bool = True, log=print) -> None:
    """Keep data/sector_rotation/index_ohlc.csv.gz (Date, Index, Open, High, Low, Close, Volume for every NSE index) current.

    tradingcharts reads this file to chart NSE indices that Angel and yfinance do not carry. It is built
    incrementally from the same NSE daily index files as the price panel; only sessions not yet stored are fetched,
    and a failed day is retried on the next run. Nothing else reads or depends on it.
    """
    if not online or panel.empty:
        return
    store = pd.DataFrame(columns=["Date", "Index", "Open", "High", "Low", "Close", "Volume"])
    if INDEX_OHLC.exists():
        try:
            store = pd.read_csv(INDEX_OHLC, parse_dates=["Date"])
        except Exception:
            pass
    have = set(store["Date"].dt.strftime("%Y-%m-%d")) if len(store) else set()
    # newest first, so recent charts work before the long history is complete
    want = [d for d in sorted(panel["Date"].unique(), reverse=True) if pd.Timestamp(d).strftime("%Y-%m-%d") not in have]
    if not want:
        return
    log("      index OHLC file for tradingcharts: fetching %d session(s) ..." % len(want))
    sess, fails, blocked = _http(), 0, False
    for i in range(0, len(want), 60):
        chunk = [pd.Timestamp(d) for d in want[i:i + 60]]
        new = []
        with cf.ThreadPoolExecutor(max_workers=2) as ex:
            for res in ex.map(lambda x: _fetch_ohlc_day(sess, x), chunk):
                if isinstance(res, pd.DataFrame):
                    new.append(res)
                else:
                    fails += 1
                    blocked = blocked or res == "blocked"
        if new:
            store = pd.concat([store] + new, ignore_index=True).drop_duplicates(["Date", "Index"], keep="last").sort_values(["Index", "Date"])
            store.to_csv(INDEX_OHLC, index=False, compression="gzip")
        if blocked:
            log("      (NSE is throttling downloads - the remaining OHLC history will be fetched on a later run)")
            break
    if fails and not blocked:
        log("      (%d session(s) had no OHLC file - retried next run)" % fails)


def panel_series(panel: pd.DataFrame, name: str, field: str = "Close") -> pd.Series:
    if panel.empty:
        return pd.Series(dtype=float)
    s = panel.loc[panel["Index"] == name, ["Date", field]].dropna().drop_duplicates("Date", keep="last")
    return pd.Series(s[field].values, index=pd.DatetimeIndex(s["Date"])).sort_index()


def local_close(nifty_name: str) -> pd.Series:
    """Fallback: the project's existing niftyindices cache (read-only)."""
    p = NSE_CACHE_DIR / (_slug(nifty_name) + ".csv")
    try:
        df = pd.read_csv(p, parse_dates=["Date"])
        return pd.Series(df["Close"].values, index=pd.DatetimeIndex(df["Date"])).sort_index().dropna()
    except Exception:
        return pd.Series(dtype=float)


def total_return_level(close: pd.Series, dy: pd.Series | None) -> pd.Series:
    """Price index + dividend-yield accrual (yield is published per index per day)."""
    if close.empty:
        return close
    ret = close.pct_change()
    if dy is not None and dy.notna().any():
        gap = pd.Series(close.index, index=close.index).diff().dt.days.fillna(1).clip(upper=7)
        ret = ret + dy.reindex(close.index).ffill().shift(1).fillna(0) / 100.0 * gap / 365.0
    return (1 + ret.fillna(0)).cumprod() * float(close.iloc[0])


def splice_proxy(official: pd.Series, proxy: pd.Series) -> pd.Series:
    """Chain-link an equal-weight constituent proxy in front of a short official series."""
    first = official.index[0]
    pre = proxy.loc[:first].dropna()
    if pre.empty or first not in proxy.index or pd.isna(proxy.get(first)):
        return official
    pre = pre * (official.iloc[0] / proxy.loc[first])
    return pd.concat([pre.iloc[:-1], official])


# ─── Data: stocks, constituents ──────────────────────────────────────────────


def _ohlcv_file_map() -> dict:
    out = {}
    for p in glob.glob(str(OHLCV_DIR / "*__1d.csv.gz")):
        base = os.path.basename(p)
        if ".NS_" in base:
            out[base.split(".NS_")[0].upper()] = p
    return out


def load_stock_panel(symbols, start: pd.Timestamp, dates: pd.DatetimeIndex):
    """Return (clean-close panel, traded-value panel, daily-return panel).

    The OHLCV cache is already split/bonus adjusted (checked on RELIANCE 2024-10), so
    large moves are real.  Only |1-day return| > DATA_ERR_RET is treated as a bad
    print and neutralised; the count is stored in panel.attrs['data_errors'].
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
    bad = ret.abs() > DATA_ERR_RET
    n_bad = int(bad.sum().sum())
    ret = ret.where(~bad).where(close.notna())
    adj = (1 + ret.fillna(0)).cumprod().where(close.notna())
    adj.attrs["data_errors"] = n_bad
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
    """Approximate baskets (Nifty-500 industry map + name rules + curated sectors)."""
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
        if sector == "Private Bank" and not n500.empty:
            syms -= set(n500[n500["Company Name"].str.contains(_PSU_BANK_RE, case=False, regex=True, na=False)]["Symbol"])
        out[sector] = dict(symbols=sorted(syms), source="approx")
    return out


CONST_DIR = OWN_DIR / "constituents"
OTHER_CONST_JSON = OWN_DIR / "other_constituents.json"
NSE_MEMBERS_JSON = OWN_DIR / "nse_sector_members.json"
# Constituent lists are re-downloaded on every online run (a list younger than this is reused so back-to-back runs
# do not hammer NSE). If a download fails, the previous list is kept, so a run never loses members.
OTHER_CONST_TTL = 2 * 3600
CONST_MIN_AGE = OTHER_CONST_TTL
CONST_CHANGES_CSV = OWN_DIR / "constituent_changes.csv"


def _log_member_changes(index: str, old, new, log=print) -> None:
    """Record added / removed members when a refreshed list differs from the previous one."""
    old, new = {str(x).strip().upper() for x in (old or [])}, {str(x).strip().upper() for x in (new or [])}
    if not old or not new or old == new:
        return
    add, rem = sorted(new - old), sorted(old - new)
    log("      MEMBERSHIP CHANGE %s: +%s -%s" % (index, ",".join(add) or "none", ",".join(rem) or "none"))
    try:
        hdr = not CONST_CHANGES_CSV.exists()
        pd.DataFrame([dict(Date=str(dt.date.today()), Index=index, Added=",".join(add), Removed=",".join(rem))]).to_csv(
            CONST_CHANGES_CSV, mode="a", header=hdr, index=False)
    except Exception:
        pass
_EMERGE_URL = "https://nsearchives.nseindia.com/emerge/corporates/content/SME_EQUITY_L.csv"
_SLUG_KNOWN = {
    "Auto": ["ind_niftyautolist"], "Bank": ["ind_niftybanklist"], "Private Bank": ["ind_nifty_privatebanklist"],
    "PSU Bank": ["ind_niftypsubanklist"], "Financial Services": ["ind_niftyfinancelist"], "IT": ["ind_niftyitlist"],
    "FMCG": ["ind_niftyfmcglist"], "Pharma": ["ind_niftypharmalist"], "Healthcare": ["ind_niftyhealthcarelist"],
    "Metal": ["ind_niftymetallist"], "Media": ["ind_niftymedialist"], "Realty": ["ind_niftyrealtylist"],
    "Energy": ["ind_niftyenergylist"], "Oil & Gas": ["ind_niftyoilgaslist"],
    "Consumer Durables": ["ind_niftyconsumerdurableslist"], "Capital Goods": ["ind_niftyCapitalGoods_list"],
    "Insurance": ["ind_niftyinsurance_list"], "Retail": ["ind_niftyretail_list"], "Power": ["ind_niftypower_list"],
    "NBFC": ["ind_niftynbfc_list"],
}


def _slug_candidates(display: str, nifty_name: str) -> list:
    words = [w for w in re.findall(r"[A-Za-z0-9]+", nifty_name.lower()) if w != "nifty"]
    variants = {"".join(words), "".join(w for w in words if w != "and"),
                "".join(w.capitalize() for w in words), "".join(w.capitalize() for w in words if w != "and")}
    extra = set()
    for v in list(variants):
        extra.add(v.rstrip("s"))
    out = list(_SLUG_KNOWN.get(display, []))
    for v in sorted(variants | extra):
        for pat in ("ind_nifty%slist", "ind_nifty%s_list", "ind_nifty_%slist", "ind_nifty_%s_list"):
            out.append(pat % v)
    return list(dict.fromkeys(out))


def load_official_constituents(online: bool = True, log=print) -> dict:
    """display name -> list of symbols from niftyindices constituent CSVs (re-downloaded every online run)."""
    CONST_DIR.mkdir(parents=True, exist_ok=True)
    slug_file = CONST_DIR / "slugs.json"
    slugs = {}
    try:
        slugs = json.loads(slug_file.read_text())
    except Exception:
        pass
    sess = _http() if online else None
    out = {}
    for display, _, nifty_name in NSE_SECTORS:
        path = CONST_DIR / (_slug(display) + ".csv")
        fresh = path.exists() and (time.time() - path.stat().st_mtime) < CONST_MIN_AGE
        old_syms = None
        if path.exists() and not fresh and online:
            try:
                o = pd.read_csv(path)
                o.columns = [c.strip() for c in o.columns]
                old_syms = list(o["Symbol"].dropna())
            except Exception:
                old_syms = None
        text = None
        if not fresh and online:
            cands = [slugs[display]] if display in slugs else _slug_candidates(display, nifty_name)
            for c in cands:
                try:
                    r = sess.get("https://niftyindices.com/IndexConstituent/%s.csv" % c, timeout=12)
                except Exception:
                    break
                if r.status_code == 200 and b"Symbol" in r.content[:400]:
                    try:
                        if len(pd.read_csv(io.BytesIO(r.content))) >= 5:
                            text = r.content
                            slugs[display] = c
                            break
                    except Exception:
                        continue
            if text:
                path.write_bytes(text)
                try:
                    nd = pd.read_csv(io.BytesIO(text))
                    nd.columns = [c.strip() for c in nd.columns]
                    _log_member_changes(display, old_syms, list(nd["Symbol"].dropna()), log)
                except Exception:
                    pass
            elif display in slugs and not path.exists():
                slugs.pop(display, None)
        if path.exists():
            try:
                d = pd.read_csv(path)
                d.columns = [c.strip() for c in d.columns]
                syms = sorted({str(s).strip().upper() for s in d["Symbol"].dropna()})
                if len(syms) >= 5:
                    out[display] = syms
            except Exception:
                pass
    if online:
        slug_file.write_text(json.dumps(slugs, indent=1))
    if out:
        log("      official constituent lists: %d of %d sectors (rest use approximate baskets)" % (len(out), len(NSE_SECTORS)))
    return out


def _panel_series_multi(panel: pd.DataFrame, names: tuple, field: str = "Close") -> pd.Series:
    """Series for an index under its current name plus older spellings (NSE renamed some indices).

    Dates missing under the newer name are filled from the older ones.  Each older Close segment is rescaled
    so that its closest date to the newer series lines up with it (same day when they overlap), which makes
    the seam show no jump; segments more than 5 days from the newer series are not joined.
    """
    out = pd.Series(dtype=float)
    for nm in names:
        s = panel_series(panel, nm, field)
        if s.empty:
            continue
        if out.empty:
            out = s
            continue
        new = s[~s.index.isin(out.index)]
        if new.empty:
            continue
        if field == "Close":
            pos = out.index.get_indexer(s.index, method="nearest")
            gap = np.abs((out.index[pos] - s.index).days)
            k = int(np.argmin(gap))
            if gap[k] > 5:
                continue
            new = new * (out.iloc[pos[k]] / s.iloc[k])
        out = pd.concat([out, new]).sort_index()
    return out


def load_other_constituents(online: bool, names: dict, log=print) -> dict:
    """display -> DataFrame(Symbol, Company, FFMcap_Cr, FF_Weight_%, Source) for the other NSE indices.

    Current members only (NSE publishes no membership history). Re-downloaded on every online run (a list under
    2 hours old is reused); the previous list is used when offline or when NSE refuses. The SME index has no member list on the NSE API, so the Emerge master list is used.
    """
    OWN_DIR.mkdir(parents=True, exist_ok=True)
    cache = {}
    try:
        cache = json.loads(OTHER_CONST_JSON.read_text())
    except Exception:
        pass
    sess, changed, todo = None, False, OTHER_INDICES + [OTHER_BENCH] + [(d, (), s, "NSE sector") for d, s in NSE_API_SYMBOL.items()]
    for disp, _, sym, kind in todo:
        ent = cache.get(sym)
        if not online or (ent and time.time() - ent.get("t", 0) < OTHER_CONST_TTL):
            continue
        if sess is None:
            import nse_ready_sectors as _nrs
            sess = _nrs.create_session()
        rows, src = [], "NSE index API (current members)"
        try:
            r = sess.get("https://www.nseindia.com/api/equity-stock-Indices", params={"index": sym}, timeout=25)
            data = r.json().get("data", []) if r.status_code == 200 else []
            rows = [[x["symbol"], x.get("ffmc"), ""] for x in data if x.get("priority", 0) == 0 and x.get("symbol")]
        except Exception:
            rows = []
        if not rows and kind == "SME":
            try:
                r = sess.get(_EMERGE_URL, timeout=25)
                d = pd.read_csv(io.StringIO(r.text))
                d.columns = [c.strip() for c in d.columns]
                if r.status_code == 200 and len(d) > 200:
                    rows = [[str(a).strip(), None, str(b).strip()] for a, b in zip(d["SYMBOL"], d["NAME_OF_COMPANY"])]
                    src = "NSE Emerge master list (all listed Emerge companies; not necessarily the index's exact members)"
            except Exception:
                rows = []
        if rows:
            if ent:
                _log_member_changes(disp, [r[0] for r in ent.get("rows", [])], [r[0] for r in rows], log)
            cache[sym] = dict(t=time.time(), rows=rows, src=src)
            changed = True
        time.sleep(0.5)
    if changed:
        OTHER_CONST_JSON.write_text(json.dumps(cache))
    out = {}
    for disp, _, sym, kind in todo:
        ent = cache.get(sym)
        if not ent:
            continue
        d = pd.DataFrame(ent["rows"], columns=["Symbol", "ffmc", "Company"])
        d["Company"] = [c or names.get(s, "") for s, c in zip(d["Symbol"], d["Company"])]
        d["FFMcap_Cr"] = pd.to_numeric(d["ffmc"], errors="coerce") / 1e7
        tot = d["FFMcap_Cr"].sum()
        d["FF_Weight_%"] = 100 * d["FFMcap_Cr"] / tot if tot > 0 else np.nan
        d["Source"] = ent.get("src", "")
        out[disp] = d.drop(columns=["ffmc"]).sort_values(["FF_Weight_%", "Symbol"], ascending=[False, True]).reset_index(drop=True)
    if out:
        log("      other-index constituent lists: %d of %d indices" % (len(out), len(todo)))
    return out


def export_nse_sector_members(baskets: dict | None = None, online: bool = False, log=print) -> dict:
    """Write the member stocks of every NSE sector index to data/sector_rotation/nse_sector_members.json.

    Read by the Breadth and Stage Analysis scenarios (through premarket_dashboard) so every tab uses the same
    sector membership.  A full run passes its final baskets (official, approximate or LLM-classified); with no
    baskets the official lists are rebuilt from the caches, without LLM, so a sector that needs an LLM basket is
    simply left out.
    """
    if baskets is None:
        official = load_official_constituents(online, log)
        ocons = load_other_constituents(online, {}, log)
        for sec in NSE_API_SYMBOL:
            if sec in ocons:
                official[sec] = list(ocons[sec]["Symbol"])
        baskets = {s: dict(symbols=v, source="official") for s, v in official.items()}
    out = {}
    for disp, _, _ in NSE_SECTORS:
        b = baskets.get(disp) or {}
        syms = sorted({str(s).strip().upper() for s in b.get("symbols", []) if s})
        if len(syms) >= 5:
            out[disp] = dict(symbols=syms, source=b.get("source", ""))
    OWN_DIR.mkdir(parents=True, exist_ok=True)
    NSE_MEMBERS_JSON.write_text(json.dumps(dict(asof=str(dt.date.today()), generated=dt.datetime.now().isoformat(timespec="minutes"),
                                                sectors=out), indent=1))
    log("      NSE sector members exported: %d of %d sectors" % (len(out), len(NSE_SECTORS)))
    return out


def load_mcap() -> pd.Series:
    try:
        pe = pd.read_csv(PE_CSV)
        pe["Ticker"] = pe["Ticker"].astype(str).str.upper()
        return pe.drop_duplicates("Ticker").set_index("Ticker")["MCapCr"].dropna()
    except Exception:
        return pd.Series(dtype=float)


# ─── Data: FPI flows, ownership, earnings, macro, valuation snapshot ─────────

_FPI_JUNK = re.compile(r"sub-?category|auc of|as follows|classification|includes|^-|^\*|^#|^\d+\s", re.I)


def clean_fpi(df: pd.DataFrame) -> pd.DataFrame:
    """Drop footnote rows and retired categories; keep only sectors NSDL still reports."""
    if df is None or df.empty:
        return pd.DataFrame()
    d = df.copy()
    d["Report_Date"] = pd.to_datetime(d["Report_Date"], errors="coerce")
    d = d.dropna(subset=["Report_Date", "Net_Cr"])
    d["Sector"] = d["Sector"].astype(str).str.strip()
    d = d[~d["Sector"].str.contains(_FPI_JUNK) & (d["Sector"].str.len() <= 60)]
    d["Sector"] = d["Sector"].str.replace(r"\d+$", "", regex=True).str.strip()
    d = d.drop_duplicates(["Sector", "Report_Date"], keep="last")
    last = d["Report_Date"].max()
    g = d.groupby("Sector")["Report_Date"].agg(["nunique", "max"])
    keep = g[(g["nunique"] >= 24) & (g["max"] >= last - pd.Timedelta(days=60))].index
    d = d[d["Sector"].isin(keep)].copy()
    d["key"] = d["Sector"].map(_norm_ind)
    return d


def load_fpi_flows(online: bool, log=print) -> pd.DataFrame:
    path = OWN_DIR / "fpi_sector_flows.csv"
    stale = (not path.exists()) or (time.time() - path.stat().st_mtime) > 10 * 86400
    if online and stale:
        try:
            import fii_sector_flows as fsf            # existing project scraper, read-only
            sess = fsf.create_session()
            reports = fsf.get_available_reports(sess)
            if reports:
                data = fsf.fetch_all_data(sess, reports)
                if data is not None and not data.empty:
                    OWN_DIR.mkdir(parents=True, exist_ok=True)
                    data.to_csv(path, index=False)
        except Exception as e:
            log("      [fpi] refresh failed (%s); using cached file" % type(e).__name__)
    if not path.exists():
        return pd.DataFrame()
    return clean_fpi(pd.read_csv(path))


def load_ownership() -> pd.DataFrame:
    """Quarterly change in FII stake per stock, stamped with a publication lag."""
    try:
        d = pd.read_csv(FII_STAKE_CSV)
    except Exception:
        return pd.DataFrame()
    d["AsOf"] = pd.to_datetime(d["AsOf"], errors="coerce")
    d = d.dropna(subset=["AsOf", "FII_Pct"])
    d = d[d["AsOf"] > "2005-01-01"].sort_values(["Ticker", "AsOf"])
    d["delta"] = d.groupby("Ticker")["FII_Pct"].diff()
    d["pub"] = d["AsOf"] + pd.Timedelta(days=OWNERSHIP_LAG_DAYS)
    d["Ticker"] = d["Ticker"].astype(str).str.upper()
    return d.dropna(subset=["delta"])[["Ticker", "pub", "delta"]]


EARN_DIR = OWN_DIR / "earnings"


def _earn_one(sym: str, online: bool):
    path = EARN_DIR / (sym + ".json")
    if path.exists() and ((time.time() - path.stat().st_mtime) < 20 * 86400 or not online):
        try:
            return json.loads(path.read_text())
        except Exception:
            pass
    if not online:
        return None
    try:
        import tickertape_client as tt                 # existing project client, read-only
        sid = tt.resolve_sid(sym)
        if not sid:
            return None
        q = tt.fetch_statements(sid).get("income_quarterly", [])
        rec = [dict(date=x["date"], rev=x["values"].get("Total Revenue"), pat=x["values"].get("Net Income")) for x in q]
        if rec:
            EARN_DIR.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(rec))
        return rec
    except Exception:
        return None


def load_earnings(symbols, online: bool, log=print) -> pd.DataFrame:
    """Per-stock latest-quarter growth (YoY needs 5 quarters; QoQ needs 2)."""
    syms = sorted(set(symbols))
    if online:
        log("      earnings: %d stocks via Tickertape (cached 20 days) ..." % len(syms))
    with cf.ThreadPoolExecutor(max_workers=6) as ex:
        recs = list(ex.map(lambda s: _earn_one(s, online), syms))
    rows = []
    for s, q in zip(syms, recs):
        if not q or len(q) < 2:
            continue
        q = sorted(q, key=lambda x: x["date"])
        last = q[-1]
        if pd.Timestamp(last["date"]) < pd.Timestamp(dt.date.today()) - pd.Timedelta(days=200):
            continue
        yoy = q[-5] if len(q) >= 5 else None
        qoq = q[-2]
        rows.append(dict(Symbol=s, QDate=last["date"], Rev=last["rev"], Pat=last["pat"],
                         RevYoY=yoy["rev"] if yoy else np.nan, PatYoY=yoy["pat"] if yoy else np.nan,
                         RevQoQ=qoq["rev"], PatQoQ=qoq["pat"]))
    return pd.DataFrame(rows)


def earnings_by_sector(earn: pd.DataFrame, members: dict) -> pd.DataFrame:
    """Aggregate growth per sector (sums over members, so large companies dominate honestly)."""
    rows = []
    for sec, syms in members.items():
        e = earn[earn["Symbol"].isin(syms)] if not earn.empty else earn
        if len(e) < 3:
            continue

        def agg(cur, prev):
            m = e[[cur, prev]].apply(pd.to_numeric, errors="coerce").dropna()
            m = m[m[prev] > 0]
            return ((m[cur].sum() - m[prev].sum()) / m[prev].sum()) if len(m) >= 3 and m[prev].sum() > 0 else np.nan
        pat = e[["Pat", "PatYoY"]].apply(pd.to_numeric, errors="coerce").dropna()
        pat = pat[pat["PatYoY"] > 0]
        rows.append(dict(Sector=sec, EarnPatYoY=agg("Pat", "PatYoY"), EarnRevYoY=agg("Rev", "RevYoY"),
                         EarnPatQoQ=agg("Pat", "PatQoQ"),
                         EarnPctGrowing=float((pat["Pat"] > pat["PatYoY"]).mean()) if len(pat) >= 3 else np.nan,
                         EarnNames=len(e)))
    return pd.DataFrame(rows).set_index("Sector") if rows else pd.DataFrame()


def load_valuation_snapshot(sector_symbols: dict) -> pd.DataFrame:
    """Median trailing P/E per sector today (Tickertape snapshot) - used where no index P/E exists."""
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
    return pd.DataFrame(rows)


MACRO_FILE = OWN_DIR / "macro_global.csv.gz"


def load_macro_global(online: bool, start: dt.date, log=print) -> pd.DataFrame:
    """Daily closes of macro factors and global sector ETFs (yfinance), cached."""
    cols = list(MACRO_TICKERS) + GLOBAL_TICKERS
    df = pd.DataFrame()
    if MACRO_FILE.exists():
        try:
            df = pd.read_csv(MACRO_FILE, index_col=0, parse_dates=True)
        except Exception:
            pass
    stale = df.empty or (dt.date.today() - df.index.max().date()).days > 2 or df.index.min().date() > start + dt.timedelta(days=30)
    if online and stale:
        try:
            import yfinance as yf
            tk = list(MACRO_TICKERS.values()) + GLOBAL_TICKERS
            raw = yf.download(tk, start=str(start - dt.timedelta(days=400)), progress=False, auto_adjust=True)["Close"]
            inv = {v: k for k, v in MACRO_TICKERS.items()}
            raw = raw.rename(columns=lambda c: inv.get(c, c)).dropna(how="all")
            if len(raw) > 200:
                OWN_DIR.mkdir(parents=True, exist_ok=True)
                raw.to_csv(MACRO_FILE, compression="gzip")
                df = raw
        except Exception as e:
            log("      [macro] download failed (%s); using cache" % type(e).__name__)
    return df


# ─── Data: Moneycontrol news ─────────────────────────────────────────────────

NEWS_LOG = OWN_DIR / "news_log.csv"
_NEWS_COLS = ["link", "title", "section", "published", "fetched", "scores"]


def _parse_news_listing(text: str) -> list:
    out = []
    for it in re.findall(r'<li[^>]*class="clearfix"[^>]*>(.*?)</li>', text, re.S):
        m = re.search(r'<a href="(https://www\.moneycontrol\.com/news/[^"]+\.html)"[^>]*title="([^"]+)"', it)
        if m:
            out.append((m.group(1), htmllib.unescape(m.group(2)).strip()))
    return out


def _article_date(sess, url: str):
    try:
        r = sess.get(url, timeout=15)
        if r.status_code != 200:
            return None
        m = re.search(r'"datePublished"\s*:\s*"([^"]+)"', r.text)
        return pd.Timestamp(m.group(1)).tz_convert("Asia/Kolkata").tz_localize(None) if m else None
    except Exception:
        return None


def fetch_news(online: bool, log=print, max_new: int = 200) -> pd.DataFrame:
    """Append new Moneycontrol headlines (with publish time) to a persistent log."""
    OWN_DIR.mkdir(parents=True, exist_ok=True)
    log_df = pd.DataFrame(columns=_NEWS_COLS)
    if NEWS_LOG.exists():
        try:
            log_df = pd.read_csv(NEWS_LOG, dtype={"scores": object})
        except Exception:
            pass
    if online:
        sess = _http()
        seen = set(log_df["link"])
        found = []
        for sec in NEWS_SECTIONS:
            try:
                r = sess.get("https://www.moneycontrol.com/news/business/%s/" % sec, timeout=15)
                if r.status_code == 200:
                    for url, title in _parse_news_listing(r.text):
                        if url not in seen:
                            seen.add(url)
                            found.append((url, title, sec))
            except Exception:
                continue
        found = found[:max_new]
        if found:
            with cf.ThreadPoolExecutor(max_workers=6) as ex:
                dates = list(ex.map(lambda f: _article_date(sess, f[0]), found))
            now = dt.datetime.now().isoformat(timespec="seconds")
            rows = [dict(link=u, title=t, section=s, published=d.isoformat() if d is not None else None, fetched=now, scores=None)
                    for (u, t, s), d in zip(found, dates) if d is not None]
            if rows:
                log_df = pd.concat([log_df, pd.DataFrame(rows)], ignore_index=True)
                log_df.to_csv(NEWS_LOG, index=False)
                log("      news: +%d new headlines (log now %d)" % (len(rows), len(log_df)))
    if log_df.empty:
        return log_df
    log_df["published"] = pd.to_datetime(log_df["published"], errors="coerce")
    return log_df.dropna(subset=["published"])


def classify_news(llm, news: pd.DataFrame, sectors: list, log=print) -> pd.DataFrame:
    """LLM maps each unscored headline to sectors with direction (-1/0/+1) and impact (1-3).

    The model sees only the headline text.  Scores are stored in the news log so a
    headline is never classified twice.
    """
    if llm is None or news.empty:
        return news
    full = pd.read_csv(NEWS_LOG, dtype={"scores": object})
    full["published"] = pd.to_datetime(full["published"], errors="coerce")
    todo = full[full["scores"].isna() & (full["published"] >= pd.Timestamp.now() - pd.Timedelta(days=21))]
    if todo.empty:
        return full.dropna(subset=["published"])
    system = ("You map Indian business headlines to the NSE sectors they directly affect. Use ONLY the headline text; do not "
              "add outside knowledge or assume events. Direction: +1 if likely positive for the sector's stocks, -1 negative, "
              "0 unclear. Impact: 1 minor, 2 meaningful, 3 major sector-wide. Skip headlines with no clear sector effect. "
              "Return JSON.")
    n_done = 0
    for lo in range(0, len(todo), 40):
        chunk = todo.iloc[lo:lo + 40]
        listing = "\n".join("%d. %s" % (i + 1, t) for i, t in enumerate(chunk["title"]))
        user = ("Sectors: %s\n\nHeadlines:\n%s\n\nReturn {\"items\": [{\"i\": <number>, \"sectors\": [{\"sector\": <name from list>, "
                "\"dir\": -1|0|1, \"impact\": 1|2|3}]}]}" % (", ".join(sectors), listing))
        res = _llm_cached_json(llm, "news-v1", system, user, max_tokens=4000)
        if not isinstance(res, dict):
            continue
        by_i = {}
        for it in res.get("items", []):
            try:
                i = int(it["i"])
            except (KeyError, TypeError, ValueError):
                continue
            ok = []
            for s in it.get("sectors", []) or []:
                if s.get("sector") in sectors and s.get("dir") in (-1, 0, 1) and s.get("impact") in (1, 2, 3):
                    ok.append({"sector": s["sector"], "dir": int(s["dir"]), "impact": int(s["impact"])})
            by_i[i] = ok
        for j, idx in enumerate(chunk.index, start=1):
            full.at[idx, "scores"] = json.dumps(by_i.get(j, []))
            n_done += 1
    if n_done:
        full.to_csv(NEWS_LOG, index=False)
        log("      news: LLM classified %d headline(s)" % n_done)
    return full.dropna(subset=["published"])


def news_scores(news: pd.DataFrame, sectors: list, asof: pd.Timestamp, half_life_days: float = 5.0) -> pd.DataFrame:
    """Decayed sector news score from classified headlines (display / forward-testing only)."""
    rows = {s: dict(NewsScore=0.0, NewsItems=0, best=0.0, TopHeadline="") for s in sectors}
    if news is not None and not news.empty and "scores" in news.columns:
        for r in news.itertuples():
            age = (asof - r.published).total_seconds() / 86400.0
            if age < -1 or age > 21 or not isinstance(r.scores, str):
                continue
            w = 0.5 ** (max(age, 0) / half_life_days)
            try:
                items = json.loads(r.scores)
            except Exception:
                continue
            for it in items:
                d = rows.get(it["sector"])
                if d is None or it["dir"] == 0:
                    continue
                val = it["dir"] * it["impact"] * w
                d["NewsScore"] += val
                d["NewsItems"] += 1 if age <= 7 else 0
                if abs(val) > abs(d["best"]):
                    d["best"], d["TopHeadline"] = val, r.title
    out = pd.DataFrame(rows).T
    out["NewsScore"] = out["NewsScore"].astype(float)
    return out[["NewsScore", "NewsItems", "TopHeadline"]]


# ─── LLM assistance ──────────────────────────────────────────────────────────
#
# The LLM (Azure OpenAI via llm_client, read-only import) has no web access, so it is
# NEVER used as a source of prices, flows, yields or any other number.  It classifies
# real Nifty-500 companies and real headlines, gives a qualitative macro prior from
# facts we hand it, and explains already-computed results.  Every output is validated
# against known symbols / sector names, cached on disk, and degrades to "unavailable".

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
    """Fill sectors with too few mapped constituents by classifying Nifty-500 names.

    Only symbols that exist in the Nifty-500 file are accepted.
    """
    need = [s for s, _, _ in NSE_SECTORS if len(baskets.get(s, {}).get("symbols", [])) < min_members]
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
            baskets[sec] = dict(symbols=syms, source="llm")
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


def build_market_facts(bench_w: pd.Series, macro_w: pd.DataFrame, intensity: pd.DataFrame, news: pd.DataFrame, last) -> str:
    b = bench_w.dropna()
    f = ["Date: %s" % last.date()]
    for w in (4, 13, 26, 52):
        if len(b) > w:
            f.append("Nifty 500 %dw return: %s" % (w, _fmt_pct(b.iloc[-1] / b.iloc[-1 - w] - 1)))
    ri = intensity["RotationIndex"].dropna()
    if len(ri):
        f.append("Market rotation index (0-1): %.2f" % ri.iloc[-1])
    if macro_w is not None and not macro_w.empty:
        ch = np.log(macro_w[[c for c in MACRO_TICKERS if c in macro_w.columns]]).diff(13).iloc[-1] if len(macro_w) > 14 else None
        if ch is not None:
            f.append("13-week change (log %): " + ", ".join("%s %+.1f" % (k, 100 * v) for k, v in ch.dropna().items()))
    f.append("Local India macro series (latest 6 observations each):")
    f.append(local_macro_facts())
    if news is not None and not news.empty:
        recent = news.sort_values("published", ascending=False).head(30)
        f.append("Latest Moneycontrol headlines (date: title):")
        f += ["%s: %s" % (r.published.date(), r.title) for r in recent.itertuples()]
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


def llm_narrative(llm, summary: pd.DataFrame, regime: str, as_of, label: str, edge_text: str = "") -> str | None:
    """Plain-English reading of the computed table; may use only numbers in the table."""
    if llm is None:
        return None
    cols = ["Sector", "State", "Conviction", "BreadthConfirm", "P_Check", "P_4w", "P_13w", "Composite(0-100)", "RS_Ratio", "RS_Momentum", "BreadthZ", "FlowZ",
            "RelRet_13w", "Pct>50EMA", "PctOutperf", "t_stat_8w", "NewsScore", "Group"]
    tab = summary[[c for c in cols if c in summary.columns]].round(2).to_csv(index=False)
    system = ("You explain quantitative sector-rotation output to an Indian equity investor. Use ONLY the numbers in the "
              "table and the edge-health line. Do not mention news, events or any figure not in the table. P_4w / P_13w are model probabilities that "
              "the sector beats the rest of the market over 4 / 13 weeks (a cross-check, not the driver); BreadthConfirm says whether breadth agrees with the composite. "
              "Also use the model edge-health line you are given and say plainly if the model has recently been unreliable. Be specific, concise and sceptical: flag where "
              "layers disagree or data is thin. Not investment advice.")
    user = ("As of %s (%s). Market rotation regime: %s. Model edge health: %s\n\nTable (CSV):\n%s\n\nWrite: (1) a 3-4 sentence market-level read; "
            "(2) bullets for sectors being rotated INTO (Early Improving / Confirmed Leading with high conviction and P above 0.55); "
            "(3) bullets for sectors being rotated OUT OF (Exhausting / Weakening); (4) one line on what would invalidate "
            "the read. Max 280 words." % (as_of.date(), label, regime, edge_text or "n/a", tab))
    k = hashlib.sha1((system + user).encode()).hexdigest()
    cache = _cache_load()
    if k in cache:
        return cache[k]
    txt = llm.llm_call(system, user, max_tokens=1500, timeout=180)
    if txt:
        cache[k] = txt.strip()
        _cache_save(cache)
    return txt.strip() if txt else None


# ─── Weekly alignment helpers ────────────────────────────────────────────────


def _weekly(x, how: str = "last", daily_index: pd.DatetimeIndex | None = None):
    """Friday-labelled weekly series; the final stub week is dated to the last real session.

    Exact alignment with the master week index (no 'nearest' matching) so nothing from a
    later date can leak into an earlier week.
    """
    r = x.resample("W-FRI")
    w = r.last() if how == "last" else r.mean()
    w = w.dropna(how="all")
    last = (daily_index if daily_index is not None else x.dropna(how="all").index).max()
    if len(w) and w.index[-1] > last:
        w.index = list(w.index[:-1]) + [last]
    return w


# ─── Layer 1: price ──────────────────────────────────────────────────────────


def price_layer(px_w: pd.DataFrame, bench_w: pd.DataFrame, z_window: int = Z_WINDOW, price_w: dict | None = None) -> dict:
    """RS level/momentum, multi-horizon relative momentum and alpha vs a per-sector benchmark."""
    price_w = price_w or PRICE_W
    zmin = max(13, z_window // 2)
    lnrs = np.log(px_w) - np.log(bench_w)
    z_level = roll_z(lnrs, z_window, zmin)
    d4 = lnrs.diff(4)
    z_mom = d4.ewm(span=MOM_SPAN, adjust=False).mean() / d4.rolling(z_window, min_periods=zmin).std().replace(0, np.nan)
    rs_ratio = 100 + RRG_SCALE * z_level.clip(-5, 5)
    rs_mom = 100 + RRG_SCALE * z_mom.clip(-5, 5)

    rel = {h: lnrs.diff(h) for h in REL_HORIZONS}
    relmom = sum(cs_z(rel[h]) * w for h, w in REL_HORIZONS.items())
    relmom = relmom.where(cs_z(rel[26]).notna())

    r_s, r_b = np.log(px_w).diff(), np.log(bench_w).diff()
    cov = r_s.rolling(z_window, min_periods=zmin).cov(r_b)
    var = r_b.rolling(z_window, min_periods=zmin).var()
    beta = (BETA_SHRINK * cov / var + (1 - BETA_SHRINK)).shift(1)          # lagged: no look-ahead
    alpha13 = (r_s - beta * r_b).rolling(13, min_periods=13).sum()

    parts = {"level": cs_z(z_level), "mom": cs_z(z_mom), "relmom": relmom, "alpha": cs_z(alpha13)}
    score = wmean(parts, price_w)
    return dict(lnrs=lnrs, z_level=z_level, z_mom=z_mom, rs_ratio=rs_ratio, rs_mom=rs_mom, relmom=relmom,
                alpha13=alpha13, beta=beta, score=score, rel4=np.expm1(rel[4]), rel13=np.expm1(rel[13]),
                rel26=np.expm1(rel[26]), rel26_log=rel[26], parts=parts)


# ─── Layers 2 & 3: breadth and flows ─────────────────────────────────────────


def fpi_flow_z(fpi: pd.DataFrame, fpi_names: dict, week_index: pd.DatetimeIndex) -> pd.DataFrame | None:
    """Point-in-time FPI flow z-score per sector (3-fortnight sum, publication lag applied)."""
    if fpi is None or fpi.empty:
        return None
    series = {}
    for sec, names in fpi_names.items():
        keys = {_norm_ind(n) for n in names}
        sub = fpi[fpi["key"].isin(keys)]
        if sub["Report_Date"].nunique() < 8:
            continue
        s = sub.groupby("Report_Date")["Net_Cr"].sum().sort_index()
        s3 = s.rolling(3, min_periods=3).sum()
        z = (s3 - s3.expanding(min_periods=6).mean()) / s3.expanding(min_periods=6).std().replace(0, np.nan)
        z.index = z.index + pd.Timedelta(days=FPI_LAG_DAYS)
        z = z.dropna()
        if z.empty:
            continue
        series[sec] = z.reindex(z.index.union(week_index)).ffill().reindex(week_index)
    if len(series) < 5:
        return None
    return cs_z(pd.DataFrame(series), min_n=5)


def stock_layers(adj, value, ret, bench_w, members: dict, index_w, week_index, fpi_z, ewcw_valid_from=None) -> dict:
    """Breadth + flow features per sector on `week_index` (all causal)."""
    ema50 = adj.ewm(span=50, adjust=False, min_periods=50).mean()
    ema200 = adj.ewm(span=200, adjust=False, min_periods=200).mean()
    hi252 = adj.rolling(252, min_periods=200).max()
    ab50 = (adj > ema50).astype(float).where(ema50.notna() & adj.notna())
    ab200 = (adj > ema200).astype(float).where(ema200.notna() & adj.notna())
    newhi = (adj >= hi252).astype(float).where(hi252.notna() & adj.notna())

    adj_w = _weekly(adj, "last")
    lnrs_s = np.log(adj_w.div(bench_w.reindex(adj_w.index), axis=0))
    z_s = roll_z(lnrs_s)
    rs_pos = (z_s > 0).astype(float).where(z_s.notna())

    total_val = value.sum(axis=1).replace(0, np.nan)
    signed_val = value * np.sign(ret.fillna(0))
    out = {k: {} for k in ("pct50", "pct200", "newhi", "rsbreadth", "turn", "udflow", "ewcw")}
    for sec, syms in members.items():
        cols = [c for c in syms if c in adj.columns]
        if len(cols) < 5:
            continue
        out["pct50"][sec] = _weekly(ab50[cols].mean(axis=1), "last") * 100
        out["pct200"][sec] = _weekly(ab200[cols].mean(axis=1), "last") * 100
        out["newhi"][sec] = _weekly(newhi[cols].mean(axis=1), "mean") * 100
        out["rsbreadth"][sec] = rs_pos[[c for c in cols if c in rs_pos.columns]].mean(axis=1) * 100
        share = _weekly(value[cols].sum(axis=1) / total_val, "mean")
        out["turn"][sec] = np.log(share.rolling(4, min_periods=3).mean() / share.rolling(26, min_periods=13).mean())
        den = value[cols].rolling(20, min_periods=10).sum().sum(axis=1)
        num = signed_val[cols].rolling(20, min_periods=10).sum().sum(axis=1)
        out["udflow"][sec] = _weekly(num / den.replace(0, np.nan), "last")
        if index_w is not None and sec in index_w.columns:
            ew_w = _weekly((1 + ret[cols].mean(axis=1).fillna(0)).cumprod(), "last")
            ratio = np.log(ew_w / index_w[sec].reindex(ew_w.index)).diff(13)
            if ewcw_valid_from and sec in ewcw_valid_from:
                ratio = ratio.where(ratio.index >= ewcw_valid_from[sec])
            out["ewcw"][sec] = ratio

    def frame(k):
        if not out[k]:
            return pd.DataFrame(index=week_index)
        return pd.DataFrame(out[k]).reindex(week_index)

    pct50, pct200, newhi_w, rsb = frame("pct50"), frame("pct200"), frame("newhi"), frame("rsbreadth")
    turn, ud, ewcw = frame("turn"), frame("udflow"), frame("ewcw")
    breadth = wmean({"pct50": cs_z(pct50), "d50": cs_z(pct50.diff(4)), "rsb": cs_z(rsb), "newhi": cs_z(newhi_w), "ewcw": cs_z(ewcw)},
                    {"pct50": 0.25, "d50": 0.20, "rsb": 0.30, "newhi": 0.10, "ewcw": 0.15})
    flow = wmean({"turn": cs_z(turn), "ud": cs_z(ud), "fpi": fpi_z}, {"turn": 0.35, "ud": 0.40, "fpi": 0.25})
    return dict(pct50=pct50, pct200=pct200, newhi=newhi_w, rsbreadth=rsb, turn=turn, udflow=ud, ewcw=ewcw,
                breadth=breadth, flow=flow, fpi_z=fpi_z)


# ─── Layer 4: point-in-time context ──────────────────────────────────────────


def ownership_layer(own: pd.DataFrame, members: dict, week_index: pd.DatetimeIndex) -> pd.DataFrame | None:
    """Average quarterly change in FII stake of a sector's stocks, as known at each week."""
    if own is None or own.empty:
        return None
    res = {}
    for sec, syms in members.items():
        sub = own[own["Ticker"].isin(syms)]
        if sub["Ticker"].nunique() < 5:
            continue
        pub, delta = sub["pub"].to_numpy(), sub["delta"].to_numpy()
        vals = []
        for t in week_index:
            m = (pub <= np.datetime64(t)) & (pub > np.datetime64(t - pd.Timedelta(days=150)))
            vals.append(delta[m].mean() if m.sum() >= 5 else np.nan)
        res[sec] = pd.Series(vals, index=week_index)
    return cs_z(pd.DataFrame(res), min_n=5) if len(res) >= 5 else None


def global_layer(macro: pd.DataFrame, sectors: list, week_index: pd.DatetimeIndex) -> pd.DataFrame | None:
    """13-week momentum of each sector's global peer ETF relative to SPY (own-history z)."""
    if macro is None or macro.empty or "SPY" not in macro.columns:
        return None
    wk = macro.resample("W-FRI").last().reindex(week_index, method="ffill")
    cache, res = {}, {}
    for sec in sectors:
        etf = GLOBAL_PEER.get(sec)
        if etf and etf in wk.columns:
            if etf not in cache:
                cache[etf] = roll_z(np.log(wk[etf] / wk["SPY"]).diff(13).to_frame("x"), 52, 26)["x"]
            res[sec] = cache[etf]
    return pd.DataFrame(res).clip(-3, 3) if res else None


def macro_tilt(excess_w: pd.DataFrame, macro: pd.DataFrame, week_index: pd.DatetimeIndex, window: int = 104):
    """Sector response to macro factors, ESTIMATED by rolling ridge regression (not hand-set).

    beta_t is fitted on the `window` weeks before t.  tilt_t = beta . (last 4 weeks of factor
    moves, in weekly-sigma units): what the sector's own history says that factor backdrop is
    worth to its relative return.  Fully point-in-time.
    """
    if macro is None or macro.empty:
        return None
    cols = [c for c in MACRO_TICKERS if c in macro.columns]
    if len(cols) < 3:
        return None
    wk = macro[cols].resample("W-FRI").last().reindex(week_index, method="ffill")
    F = np.log(wk).diff()
    if "us10y" in wk.columns:
        F["us10y"] = wk["us10y"].diff()
    Fv = F.to_numpy(dtype=float)
    Y = excess_w.diff().reindex(week_index)
    Yv = Y.to_numpy(dtype=float)
    n, k = Fv.shape
    out = np.full(Yv.shape, np.nan)
    lam = 0.25 * window
    for t in range(window + 1, n):
        Xw = Fv[t - window:t]
        if np.isnan(Xw).mean() > 0.05 or np.isnan(Fv[t - 3:t + 1]).any():
            continue
        Xw = np.nan_to_num(Xw)
        mu, sd = Xw.mean(0), Xw.std(0)
        sd[sd == 0] = 1.0
        Z = (Xw - mu) / sd
        Yw = Yv[t - window:t]
        ok = (~np.isnan(Yw)).mean(0) >= 0.8
        Yc = np.nan_to_num(Yw - np.nanmean(Yw, axis=0))
        B = np.linalg.solve(Z.T @ Z + lam * np.eye(k), Z.T @ Yc)
        z4 = (Fv[t - 3:t + 1].sum(0) - 4 * mu) / (sd * 2.0)
        row = z4 @ B
        row[~ok] = np.nan
        out[t] = row
    return pd.DataFrame(out, index=week_index, columns=excess_w.columns)


def valuation_layer(panel: pd.DataFrame, official: dict, week_index: pd.DatetimeIndex, sectors: list) -> pd.DataFrame | None:
    """Own-history z of the official index P/E (expensive = positive); 5-year window, point-in-time."""
    res = {}
    for sec in sectors:
        name = official.get(sec)
        if not name:
            continue
        pe = panel_series(panel, name, "PE")
        pe = pe[pe > 0]
        if len(pe) < 400:
            continue
        w = _weekly(np.log(pe), "last").reindex(week_index)
        res[sec] = roll_z(w.to_frame("x"), 260, 104)["x"]
    return pd.DataFrame(res).clip(-3, 3) if res else None


def size_adjusted_rel13(lnrs: pd.DataFrame, size_w: pd.Series) -> pd.DataFrame:
    """13-week relative return after removing the part explained by the small/mid-vs-large factor."""
    ex = lnrs.diff()
    f = size_w.reindex(ex.index)
    cov = ex.rolling(104, min_periods=52).cov(f)
    var = f.rolling(104, min_periods=52).var()
    beta = cov.div(var, axis=0).shift(1)
    return np.expm1(lnrs.diff(13) - beta.mul(f.rolling(13).sum(), axis=0))


def regime_series(bench_d: pd.Series, week_index: pd.DatetimeIndex) -> pd.Series:
    """Market regime label per week: trend (price vs 40-week mean) x volatility (20-day vol percentile)."""
    wk = _weekly(bench_d, "last").reindex(week_index)
    trend = np.where(wk > wk.rolling(40, min_periods=20).mean(), "Uptrend", "Downtrend")
    vol = _weekly(bench_d.pct_change().rolling(20).std(), "last").reindex(week_index)
    pct = rolling_pct(vol, 156, 52)
    out = pd.Series(trend, index=week_index) + " / " + np.where(pct > 0.67, "Volatile", "Calm")
    return out.where(vol.notna() & wk.notna())


# ─── Layer 5: market intensity and change-points ─────────────────────────────


def rolling_pct(s: pd.Series, win: int = 52, minp: int = 20) -> pd.Series:
    return s.rolling(win, min_periods=minp).apply(lambda a: (a[:-1] < a[-1]).mean() if len(a) > 1 else np.nan, raw=True)


def rotation_intensity(px_w: pd.DataFrame, price_score: pd.DataFrame) -> pd.DataFrame:
    r4 = np.log(px_w).diff(4)
    rank_corr = row_spearman(r4, r4.shift(4))
    top = price_score.rank(axis=1, ascending=False) <= TOP_N
    enough = price_score.notna().sum(axis=1) >= 8
    turnover = pd.Series(index=px_w.index, dtype=float)
    for i in range(4, len(px_w)):
        if enough.iloc[i] and enough.iloc[i - 4]:
            turnover.iloc[i] = 1 - (top.iloc[i] & top.iloc[i - 4]).sum() / float(TOP_N)
    disp = r4.std(axis=1)
    r1 = np.log(px_w).diff()
    pc1 = pd.Series(index=px_w.index, dtype=float)
    for i in range(26, len(px_w)):
        w = r1.iloc[i - 25:i + 1].dropna(axis=1)
        w = w.loc[:, w.std() > 1e-9]
        if w.shape[1] >= 8:
            c = np.corrcoef(w.values.T)
            if np.isfinite(c).all():
                pc1.iloc[i] = np.linalg.eigvalsh(c)[-1] / w.shape[1]
    out = pd.DataFrame({"RankCorr_4w": rank_corr, "LeaderTurnover": turnover, "Dispersion_4w": disp, "PC1_Share": pc1})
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
    z = e / sd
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


def classify(rs_ratio, rs_mom, breadth, comp, d_breadth):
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
            b, c, db = breadth.at[t, sec], comp.at[t, sec], d_breadth.at[t, sec]
            b = 0.0 if pd.isna(b) else b
            c = 0.0 if pd.isna(c) else c
            if quad == "Improving":
                st = "Early Improving" if (b > 0 and c > -0.25) else "Improving (unconfirmed)"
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


# ─── Probability model (walk-forward, calibrated) ────────────────────────────


def logistic_fit(X: np.ndarray, y: np.ndarray, lam: float = 10.0, iters: int = 40) -> np.ndarray:
    """L2-regularised logistic regression by IRLS (intercept not penalised)."""
    A = np.c_[np.ones(len(X)), X]
    w = np.zeros(A.shape[1])
    R = lam * np.eye(A.shape[1])
    R[0, 0] = 0
    for _ in range(iters):
        p = 1 / (1 + np.exp(-np.clip(A @ w, -30, 30)))
        W = p * (1 - p) + 1e-6
        step = np.linalg.solve((A.T * W) @ A + R, A.T @ (y - p) - R @ w)
        w = w + step
        if np.abs(step).max() < 1e-7:
            break
    return w


def logistic_predict(X: np.ndarray, w: np.ndarray) -> np.ndarray:
    return 1 / (1 + np.exp(-np.clip(np.c_[np.ones(len(X)), X] @ w, -30, 30)))


def auc_score(y: np.ndarray, p: np.ndarray) -> float:
    y = np.asarray(y)
    n1, n0 = int(y.sum()), int(len(y) - y.sum())
    if n1 == 0 or n0 == 0:
        return np.nan
    r = pd.Series(p).rank().to_numpy()
    return float((r[y == 1].sum() - n1 * (n1 + 1) / 2) / (n1 * n0))


def fwd_rel(lnrs: pd.DataFrame, h: int) -> pd.DataFrame:
    """Relative return over the NEXT h weeks (a label - never used as a feature)."""
    return np.expm1(lnrs.shift(-h) - lnrs)


def prob_model(feats: dict, fwd: pd.DataFrame, h: int, min_train: int = 156, step: int = 13, lam: float = 10.0) -> dict:
    """P(sector beats the rest of the market over the next h weeks), estimated walk-forward.

    Each block of `step` weeks is predicted by a model fitted only on weeks whose label was fully
    known beforehand (an h-week embargo), so out-of-sample probabilities are genuinely out of sample.
    """
    names = list(feats)
    idx, cols = feats["price"].index, feats["price"].columns
    X = np.stack([feats[n].reindex(index=idx, columns=cols).to_numpy(float) for n in names], axis=2)
    valid_x = ~np.isnan(feats["price"].to_numpy(float))
    X = np.nan_to_num(X)
    yv = fwd.reindex(index=idx, columns=cols).to_numpy(float)
    y = (yv > 0).astype(float)
    ok_y = ~np.isnan(yv)
    T = len(idx)
    oos = np.full((T, len(cols)), np.nan)

    def rows(u_max):
        m = valid_x[:u_max + 1] & ok_y[:u_max + 1]
        return X[:u_max + 1][m], y[:u_max + 1][m]
    for b in range(min_train, T, step):
        Xt, yt = rows(b - h - 1)
        if len(yt) < 500 or yt.min() == yt.max():
            continue
        w = logistic_fit(Xt, yt, lam)
        e = min(b + step, T)
        for u in range(b, e):
            m = valid_x[u]
            if m.any():
                oos[u, m] = logistic_predict(X[u][m], w)
    Xt, yt = rows(T - 1 - h - 1)
    now = pd.Series(np.nan, index=cols)
    coef = {}
    if len(yt) >= 500 and yt.min() != yt.max():
        w = logistic_fit(Xt, yt, lam)
        m = valid_x[-1]
        now[m] = logistic_predict(X[-1][m], w)
        coef = dict(zip(["intercept"] + names, w))
    oos = pd.DataFrame(oos, index=idx, columns=cols)
    mask = oos.notna().to_numpy() & ok_y
    metrics, calib = {}, pd.DataFrame()
    if mask.sum() > 300:
        p, yy = oos.to_numpy()[mask], y[mask]
        base = yy.mean()
        brier, brier0 = float(np.mean((p - yy) ** 2)), float(np.mean((base - yy) ** 2))
        top = p >= np.quantile(p, 0.8)
        metrics = dict(Horizon="%dw" % h, N=int(mask.sum()), AUC=auc_score(yy, p), Brier=brier, BrierSkill=1 - brier / brier0,
                       BaseRate=float(base), TopQuintileHit=float(yy[top].mean()), BottomQuintileHit=float(yy[p <= np.quantile(p, 0.2)].mean()),
                       OOS_Start=str(oos.dropna(how="all").index[0].date()))
        q = pd.qcut(pd.Series(p), 10, duplicates="drop")
        calib = pd.DataFrame({"Bin": q.astype(str), "pred": p, "real": yy}).groupby("Bin", sort=False).agg(
            MeanPredicted=("pred", "mean"), RealizedFreq=("real", "mean"), N=("real", "size")).reset_index()
        calib["Horizon"] = "%dw" % h
    return dict(oos=oos, now=now, coef=coef, metrics=metrics, calib=calib, names=names)


# ─── Conviction ──────────────────────────────────────────────────────────────


def conviction_scores(sectors, last, P, S, ctx, comp_now, quads, tstat) -> pd.Series:
    """0-100 heuristic: price/breadth agreement (50%), quadrant persistence (25%), statistical significance (25%)."""
    out = {}
    for sec in sectors:
        d = np.sign(comp_now.get(sec, np.nan))
        if not d:
            out[sec] = np.nan
            continue
        core = [P["score"].at[last, sec], S["breadth"].at[last, sec]]
        vals = [v for v in core if pd.notna(v) and v != 0]
        if not vals:
            out[sec] = np.nan
            continue
        agree = np.mean([np.sign(v) == d for v in vals])
        q = quads[sec].dropna()
        run_len = int((q[::-1] != q.iloc[-1]).to_numpy().argmax()) if len(q) and (q != q.iloc[-1]).any() else len(q)
        t = tstat.at[last, sec]
        sig = min(abs(t) / 2.0, 1.0) if pd.notna(t) and np.sign(t) == d else 0.0
        n_core = sum(pd.notna(v) for v in core)
        out[sec] = 100 * (0.5 * agree + 0.25 * min(run_len / 8.0, 1.0) + 0.25 * sig) * np.sqrt(max(n_core, 1) / 2.0)
    return pd.Series(out).clip(0, 100)


# ─── Recency guard and breadth filter ────────────────────────────────────────


def edge_health(comp_pit: pd.DataFrame, fwds: dict, window: int = EDGE_WINDOW) -> dict:
    """Is the composite still ranking sectors usefully?  Mean rank IC over the last `window` MATURED weeks.

    Only weeks whose 4/13-week outcome is already known can be scored, so the newest signals are not included.
    """
    stats, series = {}, {}
    for h in HORIZONS:
        ic = row_spearman(comp_pit, fwds[h]).dropna()
        if len(ic) < window // 2:
            continue
        rec = ic.tail(window)
        n_eff = max(len(rec) / h, 2)
        stats[h] = dict(recent=float(rec.mean()), long=float(ic.mean()), weeks=len(rec), last_scored=rec.index[-1],
                        t=float(rec.mean() / (rec.std() / np.sqrt(n_eff))) if rec.std() else np.nan)
        series["IC_%dw (rolling %dw mean)" % (h, window)] = ic.rolling(window, min_periods=window // 2).mean()
    if not stats:
        return dict(status="Unknown", stats={}, series=pd.DataFrame(), text="Not enough matured history to judge.")
    m = float(np.mean([v["recent"] for v in stats.values()]))
    status = "Working" if m >= 0.04 else ("Weak" if m >= 0 else "Not working")
    bits = "; ".join("%d-week IC %+.3f over the last %d scored weeks (long-run %+.3f)" % (h, v["recent"], v["weeks"], v["long"]) for h, v in stats.items())
    msg = {"Working": "The composite's sector ranking has kept a useful link with what sectors did next.",
           "Weak": "The link between the composite's ranking and what sectors did next is weak: treat sector calls as low-confidence.",
           "Not working": "The composite's ranking has shown NO positive link (or a negative one) with what sectors did next recently: treat today's calls with strong caution until the forward record improves."}[status]
    return dict(status=status, stats=stats, series=pd.DataFrame(series), text="%s (%s)" % (msg, bits))


def breadth_filtered(score: pd.DataFrame, breadth: pd.DataFrame, pen: float = BREADTH_PENALTY) -> pd.DataFrame:
    """Rank unchanged, except sectors whose breadth is negative are pushed to the bottom (breadth as a confirmation filter)."""
    b = breadth.reindex_like(score)
    return score.where(b.ge(0) | b.isna(), score - pen)


def confirm_label(c, b) -> str:
    if pd.isna(c) or pd.isna(b):
        return "n/a"
    return "Confirmed" if ((c > 0 and b >= 0) or (c <= 0 and b <= 0)) else "Not confirmed"


# ─── Stock baskets (the tradable instrument) ─────────────────────────────────


def basket_returns(ret: pd.DataFrame, value: pd.DataFrame, members: dict, k: int = BASKET_K) -> pd.DataFrame:
    """Daily return of an equal-weight basket of the k most liquid members, re-ranked monthly.

    Liquidity = trailing 60-day average traded value, lagged one day (point-in-time).
    """
    liq = value.rolling(60, min_periods=30).mean().shift(1)
    month_start = pd.Series(ret.index.to_period("M"), index=ret.index).ne(pd.Series(ret.index.to_period("M"), index=ret.index).shift())
    out = {}
    for sec, syms in members.items():
        cols = [c for c in syms if c in ret.columns]
        if len(cols) < 5:
            continue
        lq = liq[cols].where(month_start, np.nan).ffill()
        lq = lq.where(ret[cols].notna() | lq.isna())
        pick = lq.rank(axis=1, ascending=False) <= k
        out[sec] = ret[cols].where(pick).mean(axis=1)
    return pd.DataFrame(out)


def current_baskets(adj, value, ret, members: dict, names: dict, k: int = BASKET_K) -> pd.DataFrame:
    """Today's tradable basket per sector: the k most liquid members with stock-level strength flags."""
    rows = []
    last = adj.index[-1]
    liq = value.rolling(60, min_periods=30).mean().iloc[-1]
    ema50 = adj.ewm(span=50, adjust=False, min_periods=50).mean().iloc[-1]
    hi252 = adj.rolling(252, min_periods=120).max().iloc[-1]
    r13 = adj.iloc[-1] / adj.iloc[-66] - 1 if len(adj) > 66 else pd.Series(np.nan, index=adj.columns)
    for sec, syms in members.items():
        cols = [c for c in syms if c in adj.columns and pd.notna(liq.get(c)) and pd.notna(adj[c].iloc[-1])]
        if len(cols) < 5:
            continue
        top = liq[cols].sort_values(ascending=False).head(k).index
        sec_r13 = r13[top].mean()
        for c in top:
            rows.append(dict(Sector=sec, Symbol=c, Company=names.get(c, ""), AvgTradedValueCr=liq[c] / 1e7,
                             Return13w=r13[c], vsBasket13w=r13[c] - sec_r13, Above50EMA=bool(adj[c].iloc[-1] > ema50[c]),
                             FromHigh52w=adj[c].iloc[-1] / hi252[c] - 1, Weight=1.0 / len(top)))
    return pd.DataFrame(rows)


# ─── Backtest ────────────────────────────────────────────────────────────────


def _ann(r: pd.Series, per_year: int = 52) -> float:
    r = r.dropna()
    return (1 + r).prod() ** (per_year / len(r)) - 1 if len(r) else np.nan


def _pick(order: np.ndarray, groups, n: int, cap: int) -> np.ndarray:
    """First n sectors of `order`, allowing at most `cap` per group (groups=None -> no cap)."""
    if groups is None:
        return order[:n]
    cnt, out = {}, []
    for j in order:
        g = groups[j]
        if cnt.get(g, 0) < cap:
            out.append(j)
            cnt[g] = cnt.get(g, 0) + 1
            if len(out) == n:
                break
    return np.array(out, dtype=int)


def _align_arrays(score, hold_ret, groups):
    cols = [c for c in score.columns if c in hold_ret.columns]
    idx = score.index.intersection(hold_ret.index)
    sc = score.loc[idx, cols].to_numpy(float)
    hr = hold_ret.loc[idx, cols].fillna(0).to_numpy(float)
    gr = np.array([groups.get(c, c) for c in cols], dtype=object) if groups else None
    return cols, idx, sc, hr, gr


def run_strategy(score, hold_ret, bench_ret, top_n=TOP_N, rebal=4, cost_bps=INDEX_COST_BPS, groups=None,
                 cap=GROUP_CAP, min_sectors=8):
    """Hold the top_n sectors (optionally capped per group), rebalanced every `rebal` weeks."""
    cols, idx, sc, hr, gr = _align_arrays(score, hold_ret, groups)
    ok = (~np.isnan(sc)).sum(axis=1) >= min_sectors
    if not ok.any():
        return None
    i0 = int(np.argmax(ok))
    w = np.zeros(len(cols))
    port, turns, dates = [], [], []
    for i in range(i0, len(idx) - 1):
        cost = 0.0
        if (i - i0) % rebal == 0 and ok[i]:
            av = np.where(~np.isnan(sc[i]))[0]
            pick = _pick_idx(av, sc[i], gr, top_n, cap)
            new = np.zeros(len(cols))
            new[pick] = 1.0 / len(pick)
            t = np.abs(new - w).sum()
            turns.append(t)
            cost = t * cost_bps / 1e4
            w = new
        port.append(w @ hr[i + 1] - cost)
        dates.append(idx[i + 1])
    p = pd.Series(port, index=dates)
    bm = bench_ret.reindex(p.index)
    blocks = ((1 + p).rolling(rebal).apply(np.prod, raw=True) - 1).iloc[rebal - 1::rebal]
    bblocks = ((1 + bm.fillna(0)).rolling(rebal).apply(np.prod, raw=True) - 1).iloc[rebal - 1::rebal]
    eqc = (1 + p).cumprod()
    return dict(ret=p, bench=bm, ann=_ann(p), ann_bench=_ann(bm), vol=p.std() * np.sqrt(52),
                maxdd=(eqc / eqc.cummax() - 1).min(), hit=(blocks > bblocks).mean(),
                turnover=float(np.mean(turns)) if turns else np.nan, n_weeks=len(p), start=str(p.index[0].date()))


def _pick_idx(av, row, gr, n, cap):
    order = av[np.argsort(-row[av])]
    return _pick(order, gr, n, cap)


def permutation_test(score, hold_ret, top_n=TOP_N, rebal=4, cost_bps=INDEX_COST_BPS, groups=None, cap=GROUP_CAP,
                     min_sectors=8, n_sims=N_PERM, seed=7):
    """Does selecting by `score` beat picking random sectors (same rules, same dates)?"""
    cols, idx, sc, hr, gr = _align_arrays(score, hold_ret, groups)
    ok = (~np.isnan(sc)).sum(axis=1) >= min_sectors
    if not ok.any():
        return None
    i0, n, ns = int(np.argmax(ok)), len(idx), len(cols)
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
            port.append(w @ hr[i + 1] - cost)
        port = np.array(port)
        return (1 + port).prod() ** (52 / len(port)) - 1

    actual = ann(lambda i: _pick_idx(avail[i], sc[i], gr, top_n, cap))
    rng = np.random.default_rng(seed)
    sims = np.array([ann(lambda i: _pick(rng.permutation(avail[i]), gr, top_n, cap)) for _ in range(n_sims)])
    return dict(actual=actual, rand_mean=float(sims.mean()), pctile=float((sims < actual).mean()), p_value=float((sims >= actual).mean()))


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


def ic_rows(signals: dict, fwds: dict, horizons=(4, 8, 13)) -> pd.DataFrame:
    rows = []
    for name, sig in signals.items():
        if sig is None:
            continue
        for h in horizons:
            ic = row_spearman(sig, fwds[h]).dropna()
            if len(ic) < 20:
                continue
            n_eff = max(len(ic) / h, 2)
            rows.append(dict(Signal=name, Horizon="%dw" % h, MeanIC=ic.mean(), IC_Std=ic.std(),
                             t_stat=ic.mean() / (ic.std() / np.sqrt(n_eff)) if ic.std() else np.nan,
                             PctPositive=(ic > 0).mean(), Weeks=len(ic)))
    return pd.DataFrame(rows)


def ic_breakdown(sig: pd.DataFrame, fwds: dict, by: pd.Series, label: str, horizons=(4, 13)) -> pd.DataFrame:
    rows = []
    for h in horizons:
        ic = row_spearman(sig, fwds[h]).dropna()
        key = by.reindex(ic.index)
        for g, v in ic.groupby(key):
            if len(v) >= 10:
                rows.append({label: g, "Horizon": "%dw" % h, "MeanIC": v.mean(), "PctPositive": (v > 0).mean(), "Weeks": len(v)})
    return pd.DataFrame(rows)


def state_tables(states, events, fwds, lnrs):
    """Forward returns by state, state precision/recall vs a vol-scaled 'true rotation' label, event study."""
    stack = {h: f.stack() for h, f in fwds.items()}
    st_stack = states.stack()
    allidx = st_stack.index
    rows = []
    base = {h: stack[h].reindex(allidx).dropna() for h in fwds}
    rows.append({"State": "ALL (unconditional)", "Obs": len(allidx), **{"Fwd%dw" % h: base[h].mean() for h in fwds},
                 **{"Hit%dw" % h: (base[h] > 0).mean() for h in fwds}})
    for st in STATE_ACTION:
        idx = st_stack[st_stack == st].index
        if len(idx) == 0:
            continue
        row = {"State": st, "Obs": len(idx)}
        for h in fwds:
            v = stack[h].reindex(idx).dropna()
            row["Fwd%dw" % h], row["Hit%dw" % h] = v.mean(), ((v > 0).mean() if len(v) else np.nan)
        rows.append(row)
    sigma = lnrs.diff().rolling(52, min_periods=26).std().shift(1)
    prec = []
    for h in (4, 13):
        true = (fwds[h] > 0.5 * sigma * np.sqrt(h)).where(fwds[h].notna() & sigma.notna()).stack().dropna().astype(bool)
        base_rate, n_true = true.mean(), int(true.sum())
        for st in STATE_ACTION:
            idx = st_stack[st_stack == st].index.intersection(true.index)
            if len(idx) < 20:
                continue
            hit = true.reindex(idx)
            prec.append(dict(State=st, Horizon="%dw" % h, N=len(idx), Precision=hit.mean(), BaseRate=base_rate,
                             Lift=hit.mean() / base_rate if base_rate else np.nan, Recall=hit.sum() / n_true if n_true else np.nan))
    ev = events.copy()
    if not ev.empty:
        for h in (4, 13):
            ev["Fwd%dw" % h] = [fwds[h].at[d, s] if d in fwds[h].index else np.nan for d, s in zip(ev["Date"], ev["Sector"])]
        ev_sum = (ev.groupby("Event").agg(Count=("Sector", "size"), Fwd4w=("Fwd4w", "mean"), Fwd13w=("Fwd13w", "mean"),
                                          Hit13w=("Fwd13w", lambda s: (s.dropna() > 0).mean() if s.notna().any() else np.nan))
                  .reset_index())
    else:
        ev_sum = pd.DataFrame()
    return pd.DataFrame(rows), pd.DataFrame(prec), ev, ev_sum


def strategy_suite(variants: list, bench_ret: pd.Series, n_sims: int = N_PERM) -> tuple:
    """variants: (name, score, hold_ret, rebal, cost_bps, groups, instrument). Returns (table, curves)."""
    rows, curves = [], {}
    for name, score, hold, rebal, cost, groups, inst in variants:
        if score is None or hold is None:
            continue
        s = run_strategy(score, hold, bench_ret, rebal=rebal, cost_bps=cost, groups=groups)
        if not s:
            continue
        pt = permutation_test(score, hold, rebal=rebal, cost_bps=cost, groups=groups, n_sims=n_sims)
        curves[name] = s
        rows.append({"Strategy": name, "Instrument": inst, "Rebalance": "%dw" % rebal, "From": s["start"],
                     "VsRandomPicks_pctile": pt["pctile"] if pt else np.nan, "Perm_p": pt["p_value"] if pt else np.nan,
                     "RandomPicks_Ann": pt["rand_mean"] if pt else np.nan,
                     "Bootstrap_p_excess": block_bootstrap_p((1 + s["ret"]) / (1 + s["bench"].fillna(0)) - 1),
                     "AnnReturn": s["ann"], "Benchmark": s["ann_bench"], "Excess_vs_Bench": s["ann"] - s["ann_bench"],
                     "AnnVol": s["vol"], "MaxDD": s["maxdd"], "Beat_Bench%": s["hit"], "AvgTurnover": s["turnover"],
                     "Weeks": s["n_weeks"]})
    return pd.DataFrame(rows), curves


def by_year_table(curve: dict, comp_pit: pd.DataFrame, fwds: dict) -> pd.DataFrame:
    p, b = curve["ret"], curve["bench"]
    rows = []
    ic4, ic13 = row_spearman(comp_pit, fwds[4]).dropna(), row_spearman(comp_pit, fwds[13]).dropna()
    for y in sorted(set(p.index.year)):
        pm = p[p.index.year == y]
        if len(pm) < 20:
            continue
        a, bb = _ann(pm), _ann(b.reindex(pm.index))
        rows.append(dict(Year=y, Weeks=len(pm), StrategyReturn=(1 + pm).prod() - 1, BenchmarkReturn=(1 + b.reindex(pm.index).fillna(0)).prod() - 1,
                         Excess=(1 + pm).prod() - (1 + b.reindex(pm.index).fillna(0)).prod(),
                         IC_4w=ic4[ic4.index.year == y].mean(), IC_13w=ic13[ic13.index.year == y].mean()))
    return pd.DataFrame(rows)


def robustness_grid(px_w, bench_w, hold_ret, fwds, bench_ret, n_sims: int = 200) -> pd.DataFrame:
    """Same price signal under different window/weight choices; no variant is 'selected'."""
    rows = []
    variants = {"default": PRICE_W, "level+momentum": {"level": 0.5, "mom": 0.5}, "relative-momentum only": {"relmom": 1.0}}
    for zw in (26, 39, 52, 78, 104):
        for wname, pw in variants.items():
            sc = price_layer(px_w, bench_w, zw, pw)["score"]
            s = run_strategy(sc, hold_ret, bench_ret)
            pt = permutation_test(sc, hold_ret, n_sims=n_sims)
            rows.append(dict(ZWindow=zw, Weights=wname, IC_4w=row_spearman(sc, fwds[4]).mean(), IC_13w=row_spearman(sc, fwds[13]).mean(),
                             AnnExcess=(s["ann"] - s["ann_bench"]) if s else np.nan, Perm_p=pt["p_value"] if pt else np.nan))
    return pd.DataFrame(rows)


# ─── Forward test log ────────────────────────────────────────────────────────

FWD_LOG = OWN_DIR / "forward_log.csv"
_FWD_COLS = ["Universe", "AsOf", "Sector", "State", "Composite", "Conviction", "P4", "P13", "NewsScore"]


def log_forward(universe: str, asof: pd.Timestamp, summary: pd.DataFrame) -> None:
    """Append today's calls (once per universe and as-of date) so they can be scored later."""
    OWN_DIR.mkdir(parents=True, exist_ok=True)
    old = pd.read_csv(FWD_LOG) if FWD_LOG.exists() else pd.DataFrame(columns=_FWD_COLS)
    if ((old["Universe"] == universe) & (old["AsOf"] == str(asof.date()))).any():
        return
    new = pd.DataFrame({"Universe": universe, "AsOf": str(asof.date()), "Sector": summary["Sector"], "State": summary["State"],
                        "Composite": summary["CompositeZ"].round(3), "Conviction": summary["Conviction"],
                        "P4": summary["P_4w"].round(4), "P13": summary["P_13w"].round(4), "NewsScore": summary.get("NewsScore", np.nan)})
    pd.concat([old, new], ignore_index=True).to_csv(FWD_LOG, index=False)


def evaluate_forward(universe: str, lnrs: pd.DataFrame) -> tuple:
    """Score logged calls whose 4/13-week window has completed. Returns (table, note)."""
    if not FWD_LOG.exists():
        return pd.DataFrame(), "No calls logged yet."
    log = pd.read_csv(FWD_LOG)
    log = log[log["Universe"] == universe]
    if log.empty:
        return pd.DataFrame(), "No calls logged yet."
    rows, first_mature = [], None
    for h in HORIZONS:
        recs = []
        for r in log.itertuples():
            t = pd.Timestamp(r.AsOf)
            pos = lnrs.index.searchsorted(t, side="right") - 1
            if pos < 0 or pos + h >= len(lnrs) or r.Sector not in lnrs.columns:
                if pos >= 0:
                    first_mature = t + pd.Timedelta(weeks=h) if first_mature is None else min(first_mature, t + pd.Timedelta(weeks=h))
                continue
            real = np.expm1(lnrs[r.Sector].iloc[pos + h] - lnrs[r.Sector].iloc[pos])
            if pd.notna(real):
                recs.append((r.State, real, getattr(r, "P4" if h == 4 else "P13")))
        if recs:
            d = pd.DataFrame(recs, columns=["State", "Real", "P"])
            rows.append(dict(Horizon="%dw" % h, Group="ALL calls", Calls=len(d), MeanRelReturn=d["Real"].mean(), HitRate=(d["Real"] > 0).mean(),
                             Brier=((d["P"] - (d["Real"] > 0)) ** 2).mean() if d["P"].notna().any() else np.nan))
            for st, g in d.groupby("State"):
                rows.append(dict(Horizon="%dw" % h, Group=st, Calls=len(g), MeanRelReturn=g["Real"].mean(), HitRate=(g["Real"] > 0).mean(), Brier=np.nan))
    if not rows:
        return pd.DataFrame(), "No calls have matured yet. First %s-week window completes around %s." % (
            HORIZONS[0], (first_mature.date() if first_mature is not None else "n/a"))
    return pd.DataFrame(rows), "%d logged call(s) scored." % len(log)


# ─── Orchestration ───────────────────────────────────────────────────────────


def sector_weights(members: dict, mcap: pd.Series, n500_syms) -> pd.Series:
    """Approximate share of each sector in Nifty 500 (current market-cap; held constant)."""
    tot = float(mcap.reindex(list(n500_syms)).sum())
    out = {}
    for sec, cols in members.items():
        s = float(mcap.reindex(cols).sum())
        out[sec] = float(np.clip(s / tot, 0.005, 0.40)) if tot > 0 and s > 0 else 0.03
    return pd.Series(out)


def exsector_bench(idx_df: pd.DataFrame, bench: pd.Series, w: pd.Series) -> pd.DataFrame:
    """Level of 'the market excluding the sector' per sector: (r_bench - w r_sector) / (1 - w)."""
    rs, rb = idx_df.pct_change(), bench.pct_change()
    ww = w.reindex(idx_df.columns).fillna(0.03).to_numpy()[None, :]
    rex = (rb.to_numpy()[:, None] - ww * rs.fillna(0).to_numpy()) / (1 - ww)
    rex = pd.DataFrame(rex, index=idx_df.index, columns=idx_df.columns)
    rex = rex.where(rs.notna(), pd.DataFrame({c: rb for c in idx_df.columns}))
    return (1 + rex.fillna(0)).cumprod() * float(bench.dropna().iloc[0])


def build_shared(args, log=print) -> dict:
    online = not args.offline
    start = dt.date.fromisoformat(args.start)
    llm = _llm_module(not args.no_llm)
    log("LLM assistance: %s | network: %s" % ("on" if llm else "off/unavailable", "on" if online else "off (caches only)"))

    log("[data] index history ...")
    panel = load_index_panel(start, online, log)
    try:
        update_index_ohlc(panel, online, log)
    except Exception as e:
        log("      (index OHLC file not updated: %s)" % e)
    bench_close = panel_series(panel, BENCH_NAME)
    if bench_close.empty:
        bench_close = local_close("NIFTY 500")
    if bench_close.empty:
        raise SystemExit("No Nifty 500 history available (run once with network access).")
    bench_close = bench_close.loc[pd.Timestamp(start):]
    bench_tr = total_return_level(bench_close, panel_series(panel, BENCH_NAME, "DY"))
    dates = bench_tr.index

    n500, custom = load_nifty500_frame(), load_custom_sectors()
    log("[data] constituents ...")
    official = load_official_constituents(online, log)
    ocons = load_other_constituents(online, dict(zip(n500["Symbol"], n500["Company Name"])) if not n500.empty else {}, log)
    for sec in NSE_API_SYMBOL:
        if sec in ocons:
            official[sec] = list(ocons[sec]["Symbol"])
    baskets = build_nse_baskets(n500, custom)
    for sec, syms in official.items():
        baskets[sec] = dict(symbols=syms, source="official")
    llm_filled = llm_complete_baskets(llm, baskets, n500, log=log)
    try:
        export_nse_sector_members(baskets, log=log)
    except Exception as e:
        log("      (could not export NSE sector members: %s)" % e)
    cbaskets = {k: dict(symbols=v, source="exact") for k, v in custom.items() if len(v) >= 5}
    symbols_all = sorted({s for b in list(baskets.values()) + list(cbaskets.values()) for s in b["symbols"]} | set(n500["Symbol"]))

    log("[data] %d stock price series (read-only cache) ..." % len(symbols_all))
    adj, value, ret = load_stock_panel(symbols_all, pd.Timestamp(dates[0]) - pd.Timedelta(days=400), dates)
    log("       loaded %d stocks; %d bad prints neutralised" % (adj.shape[1], adj.attrs.get("data_errors", 0)))
    # Other-indices universe: its own, wider stock panel, so traded-value shares in the NSE/custom tabs are unaffected.
    obaskets = {d: dict(symbols=list(ocons[d]["Symbol"]), source="official") for d, _, _, _ in OTHER_INDICES if d in ocons}
    other_syms = sorted({s for b in obaskets.values() for s in b["symbols"]} | set(symbols_all))
    log("[data] %d stock price series for the other-indices universe ..." % len(other_syms))
    oadj, ovalue, oret = load_stock_panel(other_syms, pd.Timestamp(dates[0]) - pd.Timedelta(days=400), dates)

    log("[data] flows, ownership, macro, news, earnings ...")
    fpi = load_fpi_flows(online, log)
    own = load_ownership()
    macro = load_macro_global(online, start, log)
    news = fetch_news(online, log)
    nse_names = [s for s, _, _ in NSE_SECTORS]
    news = classify_news(llm, news, nse_names, log) if llm else news
    earn = load_earnings([c for c in adj.columns], online and not args.no_earnings, log) if not args.no_earnings else pd.DataFrame()
    last_data = dates[-1]
    lag = int(np.busday_count(last_data.date(), dt.date.today()))
    return dict(online=online, start=start, llm=llm, panel=panel, bench_close=bench_close, bench_tr=bench_tr, dates=dates, n500=n500,
                custom=custom, official=official, baskets=baskets, cbaskets=cbaskets, llm_filled=llm_filled, adj=adj, value=value,
                ret=ret, mcap=load_mcap(), fpi=fpi, own=own, macro=macro, news=news, earn=earn, last_data=last_data,
                stale_days=lag, names=dict(zip(n500["Symbol"], n500["Company Name"])) if not n500.empty else {},
                ocons=ocons, obaskets=obaskets, oadj=oadj, ovalue=ovalue, oret=oret)


def _components_latest(*frames_names, last, sec) -> str:
    return "".join(ch for fr, ch in frames_names if fr is not None and sec in fr.columns and pd.notna(fr.at[last, sec]))


def run_universe(universe: str, S: dict, args, log=print, end: pd.Timestamp | None = None, light: bool = False) -> dict:
    llm = S["llm"]
    label = {"nse": "NSE sector indices", "custom": "Custom sector baskets", "other": "Other NSE indices"}[universe]
    log("\n=== %s ===" % label)
    dates = S["dates"] if end is None else S["dates"][S["dates"] <= end]
    panel = S["panel"] if end is None else S["panel"][S["panel"]["Date"] <= end]
    pa, pv, pr = (S["oadj"], S["ovalue"], S["oret"]) if universe == "other" else (S["adj"], S["value"], S["ret"])
    adj, value, ret = (pa, pv, pr) if end is None else (pa.loc[:end], pv.loc[:end], pr.loc[:end])
    macro = S["macro"] if end is None else S["macro"].loc[:end]
    bench_tr = S["bench_tr"].loc[dates]
    baskets = {"nse": S["baskets"], "custom": S["cbaskets"], "other": S["obaskets"]}[universe]
    members = {}
    for sec, b in baskets.items():
        cols = [c for c in b["symbols"] if c in adj.columns and pa[c].notna().sum() > 60]
        if len(cols) >= 5:
            members[sec] = cols

    spliced, idx = {}, {}
    if universe in ("nse", "other"):
        specs = [(d, (b,), n) for d, b, n in NSE_SECTORS] if universe == "nse" else [(d, names, None) for d, names, _, _ in OTHER_INDICES]
        for disp, names, nname in specs:
            close = _panel_series_multi(panel, names)
            dy = _panel_series_multi(panel, names, "DY") if not close.empty else None
            if close.empty and nname:
                close = local_close(nname)
                close = close[close.index <= dates[-1]]
            if len(close) < 5:
                if universe == "nse" and disp in members:       # no official series (yet): equal-weight proxy of the constituents
                    idx[disp] = (1 + ret[members[disp]].mean(axis=1).fillna(0)).cumprod()
                    spliced[disp] = NO_OFFICIAL
                continue
            level = total_return_level(close, dy).reindex(dates).ffill(limit=3)
            first = level.first_valid_index()
            if universe == "nse" and first is not None and first > dates[0] + pd.Timedelta(days=45) and disp in members:
                proxy = (1 + ret[members[disp]].mean(axis=1).fillna(0)).cumprod()
                level = splice_proxy(level.dropna(), proxy).reindex(dates)
                spliced[disp] = first
            idx[disp] = level
    else:
        for sec, cols in members.items():
            idx[sec] = (1 + ret[cols].mean(axis=1).fillna(0)).cumprod()
    idx_df = pd.DataFrame(idx).reindex(dates)
    short = [c for c in idx_df.columns if idx_df[c].notna().sum() < 150]
    if short:
        log("      dropped (too little history, no basket): %s" % ", ".join(short))
    idx_df = idx_df.drop(columns=short)
    sectors = list(idx_df.columns)

    w = sector_weights({s: members[s] for s in sectors if s in members}, S["mcap"], S["n500"]["Symbol"])
    bench_df = exsector_bench(idx_df, bench_tr, w) if (args.benchmark == "exsector" and universe != "other") else pd.DataFrame(
        {c: bench_tr for c in sectors}, index=dates)
    px_w = _weekly(idx_df, "last")
    bench_w = _weekly(bench_df, "last").reindex(px_w.index)
    n500_w = _weekly(bench_tr, "last").reindex(px_w.index)
    wk = px_w.index
    log("      %d sectors, %d weekly bars (%s -> %s); benchmark: %s" % (
        len(sectors), len(px_w), wk[0].date(), wk[-1].date(),
        "market excluding the sector (total return)" if (args.benchmark == "exsector" and universe != "other") else "Nifty 500 total return"))

    log("[1] price layer ...")
    P = price_layer(px_w, bench_w)
    log("[2-3] breadth & flows ...")
    fpi_names = {s: FPI_MAP[s] for s in sectors if s in FPI_MAP}
    fpi_z = fpi_flow_z(S["fpi"], fpi_names, wk)
    members_used = {s: members[s] for s in sectors if s in members}
    SL = stock_layers(adj, value, ret, n500_w, members_used, px_w if universe in ("nse", "other") else None, wk, fpi_z,
                      ewcw_valid_from={k: v + pd.Timedelta(weeks=13) for k, v in spliced.items()})
    SL = {k: (v.reindex(columns=sectors) if isinstance(v, pd.DataFrame) else v) for k, v in SL.items()}
    log("[4] point-in-time context (valuation history, estimated macro sensitivities, global peers, FII stake) ...")
    official_names = ({d: b for d, b, _ in NSE_SECTORS} if universe == "nse"
                      else {d: names[0] for d, names, _, _ in OTHER_INDICES} if universe == "other" else {})
    val_z = valuation_layer(panel, official_names, wk, sectors)
    macro_t = macro_tilt(P["lnrs"], macro, wk)
    glob_z = global_layer(macro, sectors, wk)
    own_z = ownership_layer(S["own"], members_used, wk)
    ctx = wmean({"val": -cs_z(val_z) if val_z is not None else None,
                 "macro": cs_z(macro_t) if macro_t is not None else None,
                 "own": own_z, "glob": cs_z(glob_z, min_n=3) if glob_z is not None else None},
                {"val": 0.35, "macro": 0.25, "own": 0.20, "glob": 0.20})
    ctx = ctx.reindex(columns=sectors) if ctx is not None else None
    log("[5-6] intensity, composite, states ...")
    intensity = rotation_intensity(px_w, P["score"])
    tstat, alarms = change_points(P["lnrs"])
    layer_frames = {"price": P["score"], "breadth": SL["breadth"], "flow": SL["flow"], "context": ctx}
    comp_pit = wmean(layer_frames, LAYER_W).reindex(columns=sectors).where(P["score"].notna())
    legacy_pit = wmean(layer_frames, LEGACY_W).reindex(columns=sectors).where(P["score"].notna())
    quads, states, events = classify(P["rs_ratio"], P["rs_mom"], SL["breadth"], comp_pit, SL["pct50"].diff(4))
    last = wk[-1]
    core = dict(universe=universe, label=label, P=P, S=SL, ctx=ctx, legacy_pit=legacy_pit, val_z=val_z, macro_t=macro_t, glob_z=glob_z, own_z=own_z,
                comp_pit=comp_pit, quads=quads, states=states, events=events, intensity=intensity, px_w=px_w, bench_w=bench_w,
                last=last, sectors=sectors)
    if universe == "other":
        # Scored on its own, with the same layers as the sector tabs, but without probabilities, backtests or forward log.
        ratio_d = idx_df / bench_df
        rel5 = ratio_d.iloc[-1] / ratio_d.iloc[-6] - 1
        rel20 = ratio_d.iloc[-1] / ratio_d.iloc[-21] - 1
        summary = build_summary(sectors, last, P, SL, ctx, val_z, macro_t, glob_z, own_z, comp_pit.loc[last], quads, states, tstat, alarms,
                                members_used, baskets, universe, spliced, OTHER_GROUP, {h: {"now": {}} for h in HORIZONS}, pd.DataFrame(),
                                pd.DataFrame(), None, None, rel5, rel20, panel, official_names, pd.DataFrame())
        core.update(summary=summary, members=members_used, tstat=tstat)
        return core
    if light:
        return core

    groups = NSE_GROUP if universe == "nse" else CUSTOM_GROUP
    comp_now = comp_pit.loc[last]

    log("[7] probability model (walk-forward, 4w and 13w) ...")
    feats = {"price": P["score"], "level": P["parts"]["level"], "mom": P["parts"]["mom"], "relmom": P["parts"]["relmom"],
             "alpha": P["parts"]["alpha"], "breadth": SL["breadth"], "flow": SL["flow"],
             "context": ctx if ctx is not None else pd.DataFrame(np.nan, index=wk, columns=sectors)}
    fwds = {h: fwd_rel(P["lnrs"], h) for h in (4, 8, 13)}
    pm = {h: prob_model(feats, fwds[h], h) for h in HORIZONS}
    edge = edge_health(comp_pit, fwds)

    log("[8] overlays: earnings, news, LLM prior ...")
    earn_df = earnings_by_sector(S["earn"], members_used) if len(S["earn"]) else pd.DataFrame()
    news_df = news_scores(S["news"], sectors, pd.Timestamp.now()) if universe == "nse" and len(S["news"]) else pd.DataFrame()
    val_snap = load_valuation_snapshot(members_used) if universe != "nse" else pd.DataFrame()
    prior = None
    if llm and universe == "nse":
        macro_w = macro.resample("W-FRI").last() if not macro.empty else macro
        prior = llm_macro_prior(llm, sectors, build_market_facts(n500_w, macro_w, intensity, S["news"], last), last)

    log("[9] backtests (IC, states, strategies on indices and stock baskets, robustness) ...")
    regime = regime_series(bench_tr, wk)
    bench_ret = n500_w.pct_change()
    hold_idx = px_w.pct_change()
    bret_d = basket_returns(ret, value, members_used)
    hold_bsk = _weekly((1 + bret_d.fillna(0)).cumprod(), "last").pct_change().reindex(index=wk, columns=sectors)
    signals = {"Composite (PIT)": comp_pit, "Legacy blend 40/25/20/15 (replaced)": legacy_pit, "Price layer": P["score"], "Breadth layer": SL["breadth"], "Flow layer": SL["flow"],
               "Context layer": ctx, "Probability model 4w (OOS)": pm[4]["oos"], "Probability model 13w (OOS)": pm[13]["oos"],
               "Baseline: 26w rel. momentum": P["rel26"], "RS-Ratio level": P["rs_ratio"], "RS-Momentum": P["rs_mom"]}
    ic_df = ic_rows(signals, fwds)
    state_df, prec_df, ev_df, ev_sum = state_tables(states, events, fwds, P["lnrs"])
    gmap = {s: groups.get(s, s) for s in sectors}
    cap_g = {s: gmap[s] for s in sectors}
    variants = [
        ("Composite top-5, 4w rebalance", comp_pit, hold_idx, 4, INDEX_COST_BPS, None, "sector index"),
        ("Composite top-5, 13w rebalance", comp_pit, hold_idx, 13, INDEX_COST_BPS, None, "sector index"),
        ("Composite top-5, max 2 per group, 4w", comp_pit, hold_idx, 4, INDEX_COST_BPS, cap_g, "sector index"),
        ("Composite + breadth filter top-5, 4w", breadth_filtered(comp_pit, SL["breadth"]), hold_idx, 4, INDEX_COST_BPS, None, "sector index"),
        ("Composite + breadth filter top-5, 13w", breadth_filtered(comp_pit, SL["breadth"]), hold_idx, 13, INDEX_COST_BPS, None, "sector index"),
        ("Legacy blend 40/25/20/15 top-5, 4w (replaced)", legacy_pit, hold_idx, 4, INDEX_COST_BPS, None, "sector index"),
        ("Legacy blend 40/25/20/15 top-5, 13w (replaced)", legacy_pit, hold_idx, 13, INDEX_COST_BPS, None, "sector index"),
        ("Probability model P(4w) top-5, 4w", pm[4]["oos"], hold_idx, 4, INDEX_COST_BPS, None, "sector index"),
        ("Probability model P(13w) top-5, 13w", pm[13]["oos"], hold_idx, 13, INDEX_COST_BPS, None, "sector index"),
        ("Baseline 26w rel-mom top-5, 4w", P["rel26"], hold_idx, 4, INDEX_COST_BPS, None, "sector index"),
        ("Baseline 26w rel-mom top-5, 13w", P["rel26"], hold_idx, 13, INDEX_COST_BPS, None, "sector index"),
        ("Composite top-5, 4w - STOCK BASKETS", comp_pit, hold_bsk, 4, BASKET_COST_BPS, None, "top-%d liquid stocks" % BASKET_K),
        ("Composite top-5, max 2 per group, 13w - STOCK BASKETS", comp_pit, hold_bsk, 13, BASKET_COST_BPS, cap_g, "top-%d liquid stocks" % BASKET_K),
    ]
    strat_df, curves = strategy_suite(variants + official_only_variants(comp_pit, P["rel26"], spliced, hold_idx), bench_ret)
    year_df = by_year_table(curves["Composite top-5, 4w rebalance"], comp_pit, fwds) if "Composite top-5, 4w rebalance" in curves else pd.DataFrame()
    regime_df = ic_breakdown(comp_pit, fwds, regime, "Regime")
    rob_df = robustness_grid(px_w, bench_w, hold_idx, fwds, bench_ret)
    n_tests = len(rob_df) * 2
    pmin = float(rob_df["Perm_p"].min()) if len(rob_df) else np.nan
    rob_note = ("%d of %d price-signal variants beat random picks at p<0.05; best p=%.3f; after adjusting for %d variants the best p is %.3f."
                % ((rob_df["Perm_p"] < 0.05).sum(), len(rob_df), pmin, len(rob_df), 1 - (1 - pmin) ** len(rob_df))) if len(rob_df) else ""

    # ---- current-state summary
    size_w = None
    if universe == "nse" or not S["panel"].empty:
        a, b = panel_series(panel, SIZE_INDICES[0]), panel_series(panel, SIZE_INDICES[1])
        if len(a) and len(b):
            size_w = np.log(_weekly(a, "last") / _weekly(b, "last")).diff().reindex(wk)
    size_adj = size_adjusted_rel13(P["lnrs"], size_w) if size_w is not None else None
    ratio_d = idx_df / bench_df
    rel5 = ratio_d.iloc[-1] / ratio_d.iloc[-6] - 1
    rel20 = ratio_d.iloc[-1] / ratio_d.iloc[-21] - 1
    summary = build_summary(sectors, last, P, SL, ctx, val_z, macro_t, glob_z, own_z, comp_now, quads, states, tstat, alarms, members_used,
                            baskets, universe, spliced, groups, pm, earn_df, news_df, prior, size_adj, rel5, rel20, panel, official_names, val_snap)
    reg_s = intensity["Regime"].dropna()
    narrative = llm_narrative(llm, summary, reg_s.iloc[-1] if len(reg_s) else "n/a", last, label, "%s: %s" % (edge["status"], edge["text"])) if llm else None
    bsk = current_baskets(adj, value, ret, members_used, S["names"])
    log_forward(universe, last, summary)
    fwd_df, fwd_note = evaluate_forward(universe, P["lnrs"])

    core.update(dict(summary=summary, pm=pm, edge=edge, prior=prior, narrative=narrative, news_df=news_df, earn_df=earn_df, baskets_now=bsk,
                     backtest=dict(ic=ic_df, state=state_df, precision=prec_df, events=ev_df, event_summary=ev_sum, strategies=strat_df,
                                   curves=curves, by_year=year_df, by_regime=regime_df, robustness=rob_df, rob_note=rob_note),
                     regime_now=regime.dropna().iloc[-1] if regime.notna().any() else "n/a", forward=fwd_df, forward_note=fwd_note,
                     spliced=spliced, members=members_used, baskets_src={s: baskets.get(s, {}).get("source", "") for s in sectors},
                     fpi_used=fpi_z is not None))
    return core


def run_other(S: dict, args, log=print) -> dict:
    """Other NSE indices (size/segment, thematic, SME) as a third, self-contained universe.

    Same layers as the sector tabs (price, breadth, flow, valuation/macro/FII-stake context), composite, states and
    transitions, but scored only against each other and against Nifty 500 total return (no ex-sector benchmark, which
    breaks for indices that are slices of the benchmark).  Kept out of the NSE tab's composite on purpose.  No
    probability model, backtests or forward log: overlapping size indices would make those misleading.
    """
    res = run_universe("other", S, args, log=log)
    panel, cons, px, last = S["panel"], S["ocons"], res["px_w"], res["last"]
    kind = {d: k for d, _, _, k in OTHER_INDICES}
    names = {d: n for d, n, _, _ in OTHER_INDICES}
    wk_ret = lambda s, n: 100 * (s.dropna().iloc[-1] / s.dropna().iloc[-1 - n] - 1) if s.notna().sum() > n else np.nan   # noqa: E731

    def valuation(nm):
        out = {}
        for fld, col in (("PE", "PE"), ("PB", "PB"), ("DY", "DivYield")):
            s = _panel_series_multi(panel, nm, fld)
            s = s[s > 0] if fld == "PE" else s
            out[col] = float(s.iloc[-1]) if len(s) and (S["dates"][-1] - s.index[-1]).days <= 10 else np.nan
            if fld == "PE":
                out["PE_pctile"] = float(100 * (s <= out["PE"]).mean()) if len(s) >= 250 and pd.notna(out["PE"]) else np.nan
        return out
    rows = []
    for _, r in res["summary"].iterrows():
        s = r["Sector"]
        v = valuation(names[s])
        rows.append(dict(Index=s, Type=kind[s], State=r["State"], Conviction=r["Conviction"], **{"Composite(0-100)": r["Composite(0-100)"]},
                         Quadrant=r["Quadrant"], RS_Ratio=r["RS_Ratio"], RS_Mom=r["RS_Momentum"], PriceZ=r["PriceZ"], BreadthZ=r["BreadthZ"],
                         FlowZ=r["FlowZ"], ContextZ=r["ContextZ"], **{"RelRet_4w_%": 100 * r["RelRet_4w"], "RelRet_13w_%": 100 * r["RelRet_13w"],
                                                                      "RelRet_26w_%": 100 * r["RelRet_26w"]},
                         **{"Ret_1m_%": wk_ret(px[s], 4), "Ret_3m_%": wk_ret(px[s], 13), "Ret_1y_%": wk_ret(px[s], 52)}, **v,
                         HistoryFrom=str(_panel_series_multi(panel, names[s]).index[0].date()), Stocks=len(cons[s]) if s in cons else np.nan))
    b_disp, b_names, _, b_kind = OTHER_BENCH
    bw = _weekly(S["bench_tr"], "last")
    rows.append(dict(Index=b_disp, Type=b_kind, State="Benchmark", **{"Ret_1m_%": wk_ret(bw, 4), "Ret_3m_%": wk_ret(bw, 13), "Ret_1y_%": wk_ret(bw, 52)},
                     **valuation(b_names), HistoryFrom=str(_panel_series_multi(panel, b_names).index[0].date()),
                     Stocks=len(cons[b_disp]) if b_disp in cons else np.nan))
    res.update(table=pd.DataFrame(rows), cons=cons)
    log("      %d indices scored against each other (benchmark Nifty 500 total return)" % len(res["sectors"]))
    return res


def official_only_variants(comp_pit, rel26, spliced: dict, hold_idx) -> list:
    """Same rules, but a sector is only eligible once its OFFICIAL index exists (no back-filled history)."""
    if not spliced:
        return []

    def mask(df):
        m = df.copy()
        for sec, first in spliced.items():
            if sec in m.columns:
                m.loc[m.index < first, sec] = np.nan
        return m
    return [("Composite top-5, 4w - OFFICIAL INDEX HISTORY ONLY", mask(comp_pit), hold_idx, 4, INDEX_COST_BPS, None, "sector index"),
            ("Baseline 26w rel-mom top-5, 4w - OFFICIAL INDEX HISTORY ONLY", mask(rel26), hold_idx, 4, INDEX_COST_BPS, None, "sector index")]


def build_summary(sectors, last, P, SL, ctx, val_z, macro_t, glob_z, own_z, comp_now, quads, states, tstat, alarms, members,
                  baskets, universe, spliced, groups, pm, earn_df, news_df, prior, size_adj, rel5, rel20, panel, official_names, val_snap):
    rank_pct = comp_now.rank(pct=True) * 100
    grp = {s: groups.get(s, "Other") for s in sectors}
    in_group = comp_now.groupby(pd.Series(grp)).rank(ascending=False)
    n_group = pd.Series(grp).map(pd.Series(grp).value_counts())
    rows = []
    for sec in sectors:
        al = alarms.get(sec)
        at = lambda fr: fr.at[last, sec] if fr is not None and sec in fr.columns else np.nan   # noqa: E731
        pe_now = np.nan
        if official_names.get(sec):
            s = panel_series(panel, official_names[sec], "PE")
            pe_now = s.iloc[-1] if len(s) else np.nan
        elif not val_snap.empty and sec in set(val_snap["Sector"]):
            pe_now = float(val_snap.set_index("Sector").at[sec, "MedianPE"])
        e = earn_df.loc[sec] if len(earn_df) and sec in earn_df.index else None
        n = news_df.loc[sec] if len(news_df) and sec in news_df.index else None
        d = np.sign(comp_now.get(sec, np.nan))
        agree = sum(int(c == (d > 0)) for c in ((rel20.get(sec, np.nan) > 0), (P["rs_mom"].at[last, sec] > 100), (P["rel13"].at[last, sec] > 0)))
        layers = "P" + _components_latest((SL["breadth"], "B"), (SL["flow"], "F"), (val_z, "V"), (macro_t, "M"), (own_z, "O"),
                                           (glob_z, "G"), last=last, sec=sec)
        layers += ("E" if e is not None and pd.notna(e["EarnPatYoY"]) else "") + ("N" if n is not None and n["NewsItems"] > 0 else "") \
            + ("L" if prior is not None else "")
        src = baskets.get(sec, {}).get("source", "none") if universe != "custom" else "exact"
        basket_txt = {"official": "official constituents", "approx": "approx. proxy", "llm": "LLM-classified basket",
                      "exact": "exact (equal-weight of constituents)"}.get(src, "price only") if sec in members else "none - price only"
        rows.append({
            "Sector": sec, "State": states.at[last, sec], "Group": grp[sec], "Quadrant": quads.at[last, sec],
            "Conviction": np.nan, "BreadthConfirm": confirm_label(comp_now.get(sec, np.nan), at(SL["breadth"])),
            "P_4w": pm[4]["now"].get(sec, np.nan), "P_13w": pm[13]["now"].get(sec, np.nan),
            "P_Check": ("n/a" if pd.isna(pm[13]["now"].get(sec, np.nan)) or pd.isna(comp_now.get(sec, np.nan)) else
                        ("Agrees" if (pm[13]["now"].get(sec) > 0.5) == (comp_now.get(sec) > 0) else "Disagrees")),
            "Stance": STATE_ACTION.get(states.at[last, sec], ""),
            "Composite(0-100)": rank_pct.get(sec), "CompositeZ": comp_now.get(sec),
            "WithinGroupRank": "%d of %d" % (in_group.get(sec, np.nan), n_group.get(sec, np.nan)) if pd.notna(in_group.get(sec, np.nan)) else "",
            "RS_Ratio": P["rs_ratio"].at[last, sec], "RS_Momentum": P["rs_mom"].at[last, sec],
            "PriceZ": P["score"].at[last, sec], "BreadthZ": at(SL["breadth"]), "FlowZ": at(SL["flow"]), "ContextZ": at(ctx),
            "ValuationZ": at(val_z), "PE": pe_now, "MacroTilt": at(macro_t), "OwnershipZ": at(own_z), "GlobalPeerZ": at(glob_z),
            "EarnPatYoY": e["EarnPatYoY"] if e is not None else np.nan, "EarnRevYoY": e["EarnRevYoY"] if e is not None else np.nan,
            "EarnPctGrowing": e["EarnPctGrowing"] if e is not None else np.nan,
            "NewsScore": n["NewsScore"] if n is not None else np.nan, "NewsItems": n["NewsItems"] if n is not None else np.nan,
            "NewsTop": n["TopHeadline"] if n is not None else "",
            "LLM_Prior": prior["scores"].get(sec, np.nan) if prior else np.nan,
            "RelRet_5d": rel5.get(sec, np.nan), "RelRet_20d": rel20.get(sec, np.nan),
            "RelRet_4w": P["rel4"].at[last, sec], "RelRet_13w": P["rel13"].at[last, sec], "RelRet_26w": P["rel26"].at[last, sec],
            "RelRet_13w_SizeAdj": at(size_adj), "TimeframeAgree": "%d/3" % agree,
            "Alpha_13w": P["alpha13"].at[last, sec], "Beta": P["beta"].at[last, sec],
            "Pct>50EMA": at(SL["pct50"]), "Pct>200EMA": at(SL["pct200"]), "PctOutperf": at(SL["rsbreadth"]), "NewHigh%": at(SL["newhi"]),
            "t_stat_8w": tstat.at[last, sec], "LastCUSUM": ("%s %s" % (al[1], al[0].date())) if al else "",
            "Members": len(members.get(sec, [])), "Layers": layers,
            "Basket": basket_txt + ((("; equal-weight proxy only (no official index)" if spliced[sec] >= NO_OFFICIAL
                                      else "; EW proxy before %s" % spliced[sec].date())) if sec in spliced else ""),
        })
    df = pd.DataFrame(rows)
    conv = conviction_scores(sectors, last, P, SL, ctx, comp_now, quads, tstat)
    df["Conviction"] = df["Sector"].map(conv).round(0)
    return df.sort_values("Composite(0-100)", ascending=False).reset_index(drop=True)


def data_status(S: dict, results: dict) -> pd.DataFrame:
    rows = [("Last market data date", str(S["last_data"].date()), "Stale by %d business day(s) vs today" % S["stale_days"] if S["stale_days"] > 1 else "Current"),
            ("NSE daily index files", "%d rows, %d indices" % (len(S["panel"]), S["panel"]["Index"].nunique()),
             "%s to %s" % (S["panel"]["Date"].min().date(), S["panel"]["Date"].max().date()) if len(S["panel"]) else ""),
            ("Official constituent lists", "%d of %d sectors" % (len(S["official"]), len(NSE_SECTORS)),
             "Others: " + ", ".join(sorted(set(s for s, _, _ in NSE_SECTORS) - set(S["official"])))),
            ("LLM-classified baskets", ", ".join(S["llm_filled"]) or "none", "validated against Nifty 500 symbols"),
            ("Stocks with price history", str(S["adj"].shape[1]), "bad prints neutralised: %d" % S["adj"].attrs.get("data_errors", 0)),
            ("FPI sector flows", "%d NSDL categories" % S["fpi"]["Sector"].nunique() if len(S["fpi"]) else "unavailable",
             ("%s to %s, %d fortnights" % (S["fpi"]["Report_Date"].min().date(), S["fpi"]["Report_Date"].max().date(), S["fpi"]["Report_Date"].nunique()))
             if len(S["fpi"]) else ""),
            ("FII stake changes", "%d stock-quarters" % len(S["own"]), "publication lag %d days" % OWNERSHIP_LAG_DAYS),
            ("Macro / global peers", "%d series" % S["macro"].shape[1] if len(S["macro"]) else "unavailable",
             "to %s" % S["macro"].index.max().date() if len(S["macro"]) else ""),
            ("Moneycontrol headlines", "%d in log" % len(S["news"]),
             "classified by LLM: %d" % (S["news"]["scores"].notna().sum() if len(S["news"]) and "scores" in S["news"] else 0)),
            ("Earnings (Tickertape)", "%d stocks with a recent quarter" % len(S["earn"]), "latest quarter only (history too short for point-in-time use)"),
            ("LLM", "on" if S["llm"] else "off", "")]
    if "other" in results:
        o = results["other"]
        rows.append(("Other-index constituents", "%d of %d indices" % (len(o["cons"]), len(OTHER_INDICES) + 1),
                     "NSE index API, current members only, refreshed on every online run"))
    return pd.DataFrame(rows, columns=["Item", "Value", "Note"])


# ─── Plain-language explanations (HTML page and Glossary sheet) ──────────────

# Same font and palette as market_charts.html (run_all.py), so the pages read as one family.
FONT_STACK = "-apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif"
TEXT_COLOR = "#1f2937"

STATE_COLOR = {"Early Improving": "#00897B", "Improving (unconfirmed)": "#80CBC4", "Confirmed Leading": "#2E7D32",
               "Leading (narrow)": "#9CCC65", "Exhausting": "#E65100", "Weakening (pullback)": "#FFB74D",
               "Lagging": "#C62828"}

STATE_GUIDE = {
    "Early Improving": "A sector that was weak is turning up, AND the stocks inside it agree (breadth is positive). The earliest and best-supported rotation-IN signal.",
    "Improving (unconfirmed)": "The relative strength is turning up, but breadth does not agree yet. Put it on a watch-list, do not act yet.",
    "Confirmed Leading": "The sector is beating the market, the move is broad (many stocks taking part) and the overall score is positive. Healthy leadership.",
    "Leading (narrow)": "The sector is beating the market, but only a few stocks (or heavyweights) are doing the work, or the overall score is fading. Leadership is fragile.",
    "Exhausting": "The sector has led, but its momentum is rolling over and breadth is weakening. Typical late-stage / rotation-OUT warning.",
    "Weakening (pullback)": "Momentum has slowed but the stocks inside are still mostly healthy. Often just a pause; watch whether it turns into 'Exhausting'.",
    "Lagging": "The sector is behind the market and not improving. Avoid or underweight until it turns.",
}

COL_GUIDE_SUMMARY = {
    "Sector": "The sector being tracked (an official NSE sector index, or an equal-weight basket of its stocks in the custom universe).",
    "State": "The model's final verdict for the sector today. It combines where the sector sits on the rotation graph with breadth and money-flow checks. See the state guide below.",
    "Group": "The broad family the sector belongs to (e.g. Financials). Used to avoid holding several near-identical sectors at once, and to compare a sector with its own family.",
    "Quadrant": "The sector's box on the rotation graph: Leading, Weakening, Lagging or Improving. Based only on price strength vs the rest of the market (State adds a breadth check on top).",
    "Conviction": "0-100: how sure the model is about the sector's direction. High when price and breadth agree, the sector has stayed in its box for several weeks, and the last 8 weeks are statistically strong. For a Lagging sector, high conviction means 'confidently weak'.",
    "BreadthConfirm": "Does breadth agree with the composite? 'Confirmed' = the composite and the share of stocks taking part point the same way (a strong sector with broad participation, or a weak one with weak participation). 'Not confirmed' = they disagree, e.g. a strong sector carried by only a few stocks: treat that call as fragile.",
    "P_Check": "Cross-check from the probability model: 'Agrees' if its chance of beating the market (13 weeks) is on the same side of 50% as the composite, 'Disagrees' otherwise. The probability model does NOT drive the ranking; it is an independent second opinion.",
    "P_4w": "The model's estimated chance (0 to 1) that the sector beats the rest of the market over the NEXT 4 weeks. 0.50 = coin flip; above 0.55 leans in favour, below 0.45 leans against. It comes from a statistical model retrained over time and has only a modest edge: treat it as a tilt, not a promise.",
    "P_13w": "Same, for the next 13 weeks (about a quarter).",
    "Stance": "A plain suggested posture for the State (e.g. accumulate, hold, avoid). A research label, not investment advice.",
    "Composite(0-100)": "Where the sector ranks today on the overall score among all sectors. 100 = strongest, 0 = weakest. It is built from price / relative strength only (that was the only layer that proved reliable in testing); breadth is used as a confirmation check, and flow and context are shown for information.",
    "CompositeZ": "The same overall score in 'standard deviations': 0 = an average sector, +1 = clearly above average, -1 = clearly below. This is what the bar chart plots.",
    "WithinGroupRank": "Rank of this sector inside its group by composite score (1 = strongest of its family). Shows which sub-sector is leading within, say, Financials.",
    "RS_Ratio": "Relative strength vs the rest of the market (Nifty 500 excluding this sector), compared with the sector's own last year. Above 100 = doing better than usual against the market; below 100 = worse than usual.",
    "RS_Momentum": "Is that relative strength speeding up or slowing down? Above 100 = gaining speed; below 100 = losing speed. It tends to turn before RS_Ratio does, so it gives early warnings.",
    "PriceZ": "Price-layer score vs other sectors today (blend of RS level, RS momentum, 4/13/26-week relative returns and market-adjusted return). Above 0 = better than the average sector.",
    "BreadthZ": "Breadth-layer score vs other sectors: are many stocks inside the sector participating (above their averages, outperforming, making new highs)? Above 0 = broader than average.",
    "FlowZ": "(Display only: not in the composite.) Money-flow-layer score vs other sectors: is the sector's share of market trading rising, is more traded value going into up-days than down-days, and are foreign investors (FPI) buying the sector? Above 0 = money is leaning in.",
    "ContextZ": "(Display only: not in the composite.) Background layer: average of valuation (cheap counts as positive), macro tilt, foreign-ownership change and global-peer momentum. 0 = neutral.",
    "ValuationZ": "How expensive the sector index is versus ITS OWN last 5 years (P/E z-score). Positive = expensive, negative = cheap. Expensive with fading momentum is a warning sign.",
    "PE": "Latest price-to-earnings ratio of the sector index (for custom sectors: the median P/E of its stocks).",
    "MacroTilt": "What the sector's own history says the recent currency / crude / copper / dollar / US-yield / volatility / gold moves are worth to its relative return. Positive = tailwind. The sensitivities are estimated from data, not assumed.",
    "OwnershipZ": "Change in foreign-investor (FII) shareholding across the sector's stocks in the latest reported quarter, versus other sectors. Positive = foreigners are adding.",
    "GlobalPeerZ": "How strong the matching global sector fund (e.g. US technology for IT) is versus the US market, relative to its own history. Positive = global peers are strong.",
    "EarnPatYoY": "Latest-quarter profit growth of the sector vs a year earlier (sum of members' profits; 0.12 = +12%). An overlay only: not in the composite because the data history is too short to test it yet.",
    "EarnRevYoY": "Same for revenue.",
    "EarnPctGrowing": "Share of the sector's profit-making stocks whose profit grew year on year. High = growth is broad.",
    "NewsScore": "Recent Moneycontrol headlines mapped to this sector by the AI (direction x importance, fading with a 5-day half-life). Positive = good news flow. An overlay only; it is logged so it can be tested going forward.",
    "NewsItems": "Number of relevant headlines in the last 7 days.", "NewsTop": "The most influential recent headline for the sector.",
    "LLM_Prior": "An AI's rough view (-2 to +2) of whether the economic backdrop favours the sector. Built only from supplied facts and headlines; unverified and not in the composite.",
    "RelRet_5d": "How much the sector beat (+) or trailed (-) the rest of the market over the last 5 trading days. Fast timing view.",
    "RelRet_20d": "Same, over the last 20 trading days.",
    "RelRet_4w": "Same, over 4 weeks (0.05 means 5 percentage points better).", "RelRet_13w": "Same, over 13 weeks.", "RelRet_26w": "Same, over 26 weeks.",
    "RelRet_13w_SizeAdj": "13-week relative return after removing the part explained by small/mid-cap vs large-cap swings. A big gap versus RelRet_13w means the move is partly a size trade, not a pure sector story.",
    "TimeframeAgree": "How many of three timeframes (20-day, weekly momentum, 13-week) point the same way as the composite. 3/3 = all agree.",
    "Alpha_13w": "Part of the last 13 weeks' return NOT explained by simply moving with the market. A high-beta sector that only rose because the market rose shows a low alpha.",
    "Beta": "How strongly the sector moves with the market. 1.2 = it typically moves 20% more than the market; 0.8 = 20% less.",
    "Pct>50EMA": "% of the sector's stocks trading above their 50-day average price. Above 60 = healthy and broad; below 40 = weak.",
    "Pct>200EMA": "% of the sector's stocks above their 200-day average price (long-term trend).",
    "PctOutperf": "% of the sector's stocks currently beating the market by more than their own usual margin. High = leadership is shared, not just a few stars.",
    "NewHigh%": "% of the sector's stocks sitting at a 52-week high. A rising number means leadership is expanding.",
    "t_stat_8w": "How statistically strong the last 8 weeks of out/under-performance is. Beyond +2 or -2 it is unlikely to be luck; near 0 it is just noise.",
    "LastCUSUM": "The most recent 'trend-change alarm': UP or DOWN and the date. It fires when relative performance has drifted one way persistently, not on one big week.",
    "Members": "Number of stocks in the sector basket used for breadth and flow numbers.",
    "Layers": "Evidence available for this sector. P price, B breadth, F money flow, V valuation history, M macro tilt, O foreign ownership, G global peers, E earnings, N news, L AI prior. More letters = better-supported reading.",
    "Basket": "How the sector's stock basket was built: 'official constituents' (niftyindices list), 'approx. proxy', 'LLM-classified basket', or 'exact' (custom sectors). 'EW proxy before DATE' means older history was back-filled from the stocks because the official index is new.",
}

COL_GUIDE_TRANSITIONS = {
    "Date": "The week the change became official (after the 2-week confirmation rule).",
    "Sector": "The sector that changed box.", "From": "The box it left.", "To": "The box it entered.",
    "Event": "ROTATION IN = Improving to Leading. ROTATION OUT = Leading to Weakening. EARLY SIGN = Lagging to Improving. OUT COMPLETE = Weakening to Lagging. Others are shown as 'From->To'.",
}

SIGNAL_GUIDE = {
    "Composite (PIT)": "The model's overall score. It is now price / relative strength only. (PIT = 'point in time': only information known on that date.)",
    "Legacy blend 40/25/20/15 (replaced)": "The previous composite (price 40%, breadth 25%, flow 20%, context 15%), kept only so you can compare it with the new one.",
    "Price layer": "Just the price/relative-strength score.", "Breadth layer": "Just the breadth score.", "Flow layer": "Just the money-flow score.",
    "Context layer": "Just the background score (valuation history, macro tilt, foreign ownership, global peers).",
    "Probability model 4w (OOS)": "The model's out-of-sample probability of beating the market over 4 weeks, used as a ranking score.",
    "Probability model 13w (OOS)": "Same for 13 weeks.",
    "Baseline: 26w rel. momentum": "The simple benchmark to beat: rank sectors by how much they beat the market over the last 26 weeks. If the model cannot beat this, the extra complexity is not worth it.",
    "RS-Ratio level": "Rank by RS_Ratio only.", "RS-Momentum": "Rank by RS_Momentum only.",
}

COL_GUIDE_IC = {
    "Signal": "Which score is being tested (see the signal list below).",
    "Horizon": "How far ahead the sector's performance vs the rest of the market is measured (4, 8 or 13 weeks).",
    "MeanIC": "Average 'rank correlation' (IC). Each week: do the sectors the signal ranked high actually do better afterwards? +1 = perfectly, 0 = no relationship, -1 = exactly backwards. Real-world good signals are only about +0.03 to +0.10.",
    "IC_Std": "How much the weekly IC bounces around. Large = unreliable week to week.",
    "t_stat": "Is MeanIC distinguishable from luck? Beyond +2 (or -2) is unlikely to be chance. Near 0 means no proven link. (Overlapping weeks are adjusted for.)",
    "PctPositive": "% of weeks in which the ranking pointed the right way. 50% = coin flip.",
    "Weeks": "Number of weekly observations used.",
}

COL_GUIDE_STATE = {
    "State": "The model state a sector was in at the time. 'ALL (unconditional)' is the average over every sector-week and is the yardstick.",
    "Obs": "How many sector-weeks were in that state. Small numbers (under ~100) mean the result is not trustworthy.",
    "Fwd4w": "Average performance vs the rest of the market over the next 4 weeks after being in the state (0.01 = 1 percentage point better).",
    "Fwd8w": "Same, next 8 weeks.", "Fwd13w": "Same, next 13 weeks.",
    "Hit4w": "% of times the sector beat the market over the next 4 weeks. 50% = coin flip.", "Hit8w": "Same, 8 weeks.", "Hit13w": "Same, 13 weeks.",
}

COL_GUIDE_PRECISION = {
    "State": "The model state.", "Horizon": "Look-ahead window (4 or 13 weeks).", "N": "Sector-weeks in this state with a known outcome.",
    "Precision": "When the model was in this state, the % of times a REAL rotation followed. 'Real rotation' = the sector beat the market by more than half of a typical move over that window (volatility-scaled).",
    "BaseRate": "How often a real rotation happens for any sector-week (the luck level).",
    "Lift": "Precision divided by BaseRate. Above 1 = the state finds real rotations more often than chance; below 1 = less often.",
    "Recall": "Of ALL real rotations, the share that happened while the sector was in this state (how much of the opportunity the state captures).",
}

COL_GUIDE_EVENTS = {
    "Event": "The type of box-to-box change (see the Recent transitions table).", "Count": "How many times it happened in the sample.",
    "Fwd4w": "Average performance vs the rest of the market in the 4 weeks after the event.", "Fwd13w": "Same, 13 weeks after.",
    "Hit13w": "% of events after which the sector beat the market over 13 weeks.",
}

COL_GUIDE_PROB = {
    "Horizon": "Look-ahead window the model predicts.", "N": "Out-of-sample sector-weeks scored.",
    "AUC": "How well the model ranks winners above losers. 0.50 = no skill, 1.00 = perfect. Honest models in this field reach about 0.52-0.56.",
    "Brier": "Average squared error of the probabilities (lower is better).",
    "BrierSkill": "Improvement versus always quoting the base rate. Above 0 = the probabilities are genuinely informative; at or below 0 = no better than a constant guess.",
    "BaseRate": "How often a sector beat the market in this window (the number a no-skill guess would use).",
    "TopQuintileHit": "When the model's probability was in its top 20%, the % of times the sector really beat the market.",
    "BottomQuintileHit": "Same for the bottom 20%. A useful model shows a clear gap between top and bottom.",
    "OOS_Start": "First date with an out-of-sample probability.",
}

COL_GUIDE_CALIB = {
    "Bin": "A group of predictions with similar probability (lowest to highest).",
    "MeanPredicted": "The average probability the model gave in that group.",
    "RealizedFreq": "How often the sector actually beat the market in that group. A trustworthy model has this close to MeanPredicted in every row.",
    "N": "Number of predictions in the group.", "Horizon": "4w or 13w.",
}

COL_GUIDE_STRAT = {
    "Strategy": "Which ranking was used to pick the top 5 sectors, how often it rebalanced, and any diversification cap. 'STOCK BASKETS' means the picks were held as baskets of liquid stocks instead of sector indices.",
    "Instrument": "What was held: the sector index, or an equal-weight basket of the 10 most liquid stocks of each chosen sector.",
    "Rebalance": "How often the picks were refreshed (4 or 13 weeks).", "From": "Start date of the strategy (when enough data existed).",
    "VsRandomPicks_pctile": "Out of 500 random selections made under the same rules and dates, the share this strategy beat. 0.99 = better than 99% of random picks; 0.50 = no better than luck.",
    "Perm_p": "The 'could this be luck?' number for the random-picks test. Below 0.05 = convincing; above 0.10 = cannot be told apart from random picking.",
    "RandomPicks_Ann": "Average yearly return of random picks (the luck baseline).",
    "Bootstrap_p_excess": "The 'could this be luck?' number for beating the market itself. Below 0.05 = convincing; larger = not proven.",
    "AnnReturn": "Yearly return after costs.", "Benchmark": "Yearly return of Nifty 500 (total return) over the same period.",
    "Excess_vs_Bench": "AnnReturn minus Benchmark: how much was added over simply holding the market.",
    "AnnVol": "How bumpy the strategy is (yearly standard deviation). Lower = smoother.", "MaxDD": "Worst peak-to-trough fall (-0.15 = a 15% drop).",
    "Beat_Bench%": "% of holding periods in which the strategy beat the market.",
    "AvgTurnover": "How much of the portfolio changes at each rebalance (1.0 = 100% replaced). Higher = more trading cost.", "Weeks": "Number of weeks in the backtest.",
}

COL_GUIDE_YEAR = {
    "Year": "Calendar year.", "Weeks": "Weeks in that year.", "StrategyReturn": "Return of the top-5 composite strategy in the year.",
    "BenchmarkReturn": "Nifty 500 total return in the year.", "Excess": "Strategy minus benchmark. Consistent positive years are far more convincing than one big year.",
    "IC_4w": "Average 4-week rank IC of the composite in that year.", "IC_13w": "Same for 13 weeks.",
}

COL_GUIDE_REGIME = {
    "Regime": "Market condition: trend (above/below its 40-week average) and volatility (calm/volatile versus the last 3 years).",
    "Horizon": "4w or 13w.", "MeanIC": "Average rank IC of the composite while the market was in that condition. Shows where the model works and where it does not.",
    "PctPositive": "% of weeks the ranking pointed the right way.", "Weeks": "Weeks in that condition.",
}

COL_GUIDE_ROB = {
    "ZWindow": "How many weeks of history define 'normal' for the relative-strength score (26 to 104).",
    "Weights": "Which pieces of the price score were used.", "IC_4w": "Average 4-week rank IC.", "IC_13w": "Average 13-week rank IC.",
    "AnnExcess": "Yearly return above the market of a top-5 rule using this variant.", "Perm_p": "Could the top-5 picks be luck? Below 0.05 = unlikely.",
}

COL_GUIDE_BASKET = {
    "Sector": "The sector.", "Symbol": "Stock ticker.", "Company": "Company name.", "AvgTradedValueCr": "Average daily traded value over 60 days, in Rs crore. Higher = easier to trade.",
    "Return13w": "The stock's 13-week return.", "vsBasket13w": "How much the stock beat (+) or trailed (-) the average of the basket over 13 weeks. Leaders inside the sector are positive.",
    "Above50EMA": "True if the stock is above its 50-day average price.", "FromHigh52w": "Distance below its 52-week high (0 = at the high).",
    "Weight": "Equal weight inside the basket.",
}

COL_GUIDE_EDGE = {
    "Horizon": "4w or 13w look-ahead.", "Recent IC": "Average rank IC over the last 52 scored weeks (the recent form of the method).",
    "Long-run IC": "Average rank IC over the whole history.", "t-stat (recent)": "Is the recent IC distinguishable from luck? Beyond +2 is convincing.",
    "Weeks scored": "How many recent weeks are in the average.", "Last scored week": "The newest signal date whose outcome is already known.",
}

COL_GUIDE_FWD = {
    "Horizon": "4w or 13w window.", "Group": "All logged calls, or the calls made in a particular State.", "Calls": "Number of matured calls.",
    "MeanRelReturn": "Average performance of those sectors versus the rest of the market AFTER the call date.", "HitRate": "% of calls where the sector beat the market.",
    "Brier": "Accuracy of the logged probabilities (lower is better; 0.25 = coin flip).",
}

RRG_HELP = """
<b>How to read it.</b> Each numbered dot is a sector. <b>Horizontal axis (RS-Ratio)</b>: right = stronger than the rest of the market compared with its own norm.
<b>Vertical axis (RS-Momentum)</b>: up = that strength is increasing. So the four boxes are:
<ul><li><b>Leading</b> (top-right): strong and getting stronger.</li><li><b>Weakening</b> (bottom-right): still strong but losing steam.</li>
<li><b>Lagging</b> (bottom-left): weak and getting weaker.</li><li><b>Improving</b> (top-left): still weak but turning up.</li></ul>
Sectors normally travel <b>clockwise</b>: Improving &rarr; Leading &rarr; Weakening &rarr; Lagging &rarr; Improving.
The thin line behind each dot is its path over the last 6 weeks, and the dot is where it is now. The ring colour is the model's overall State (key below).
<b>To tidy the view:</b> use the buttons to show one box at a time, click a name in the legend to hide/show that sector, or double-click a name to show only that sector.
Hover over a dot for its numbers. Position in the box is price-only; the final verdict (State) also uses a breadth check.
"""

EDGE_HELP = """
<b>What it is.</b> A recency guard. Every week the composite ranks the sectors; once 4 or 13 weeks have passed we can check whether the sectors it ranked high really did better than the rest of the market. The 'IC' is that check
(+1 = perfect, 0 = no link, negative = backwards). This section averages it over the <b>last 52 weeks that can already be scored</b>, so it tells you whether the method is working <i>lately</i>, not just on average over 10 years.
<b>Working</b> = recent IC of 0.04 or more; <b>Weak</b> = between 0 and 0.04; <b>Not working</b> = below 0. Because a 13-week outcome takes 13 weeks to arrive, the newest 13 weeks of calls are not included yet.
<b>Why it matters:</b> a method can look good over a decade and still be in a bad patch. When this says Weak or Not working, treat all sector calls with extra caution, whatever the State table says.
"""

WEEKLY_HELP = """
<b>What it shows.</b> Each week the model ranks the sectors by composite score (1 = strongest). Instead of only comparing 'now' with one earlier date, these charts show the rank <i>every week</i> for the last 13 weeks,
so you can see <i>how</i> a sector got where it is: a steady climb, a sudden jump, or a rise that has already faded.
<p><b>Chart 1: heatmap.</b> One row per sector (strongest today at the top), one column per week from <b>13 weeks ago</b> (left) to <b>NOW</b> (right). The number in each cell is that week's rank and the colour matches:
<span style='color:#1B7F3A'><b>dark green = top ranks</b></span>, cream = middle, <span style='color:#B71C1C'><b>red = bottom ranks</b></span>. Read a row left to right:
<b>red turning to green = rotating IN</b>; <b>green turning to red = rotating OUT</b>; the same colour all along = no rotation. A sudden colour jump is a sharp one-week shift; a gradual fade is a slow drift.
The bars on the right give the net change over the 13 weeks (green = gained 5+ ranks, red = lost 5+).</p>
<p><b>Chart 2: rank paths.</b> The same numbers as lines; higher on the page = stronger. Every sector has its own colour. Left numbers = rank at the start of the view, right numbers = rank now.
<b>The second row of buttons changes the time window:</b> <i>Last 4 weeks</i> and <i>Last 6 weeks</i> zoom to the most recent weeks, <i>All 13 weeks</i> goes back to the full view. Fading and zooming can be combined; the climber/faller buttons always use the full 13 weeks.
<b>Click any line, or a sector's name at either end, to fade that sector out; click it again to bring it back</b> (a faded sector stays on the chart so it can always be restored). The buttons above the chart jump straight to useful views (all sectors, top 5 / top 10 today, bottom 5 / bottom 10 today, 4 biggest climbers, 4 biggest fallers, fade all). Hover any line for the week and rank. A line that rises steadily is a persistent rotation in;
a line that spikes and comes back is a bounce; two lines crossing are two sectors swapping places.</p>
<p><b>What to look for.</b> (1) A <b>steady slope</b> over many weeks is a more trustworthy rotation than a one-week jump. (2) <b>Flattening after a long climb</b> may mean the rotation is maturing. (3) A <b>sharp last-week reversal</b> is an early warning, but one week can be noise.
<b>Limits.</b> Rank hides the size of a move and is relative to the other sectors, so a sector can slide in rank while still beating the market. Colours show what has happened, not what will happen next; combine with State, conviction and probabilities.</p>
"""

COMPOSITE_HELP = """
<b>What it is.</b> One number per sector built from <b>price / relative strength only</b> (rank history, momentum, 4/13/26-week relative returns and market-adjusted return). Testing over about 10 years showed this was the only layer with a reliable link to what sectors do next;
adding breadth, flow or context lowered accuracy, so they no longer carry weight: <b>breadth</b> is a confirmation check (see BreadthConfirm), and <b>flow and context</b> are shown for information. <b>How to read it.</b> The bar is in standard deviations: 0 = an average sector, a long bar to the right (+1 or more) = clearly stronger than the rest,
a long bar to the left = clearly weaker. Bar colour = the sector's State. Use it to rank sectors, then check Conviction, the probabilities (P_4w, P_13w) and the State before acting.
"""

LAYER_HELP = """
<b>What it is.</b> A scorecard showing, for each sector, whether each piece of evidence supports it. <b>Green = supports the sector doing well, red = argues against, white = no data.</b>
Valuation is flipped so that green means <i>cheap</i>. <b>How to read it.</b> The best rotation-in candidates are rows that are green across most columns (the evidence agrees).
A row green in Price but red in Breadth/Flow is a weaker, more fragile move &mdash; this is what 'Conviction' measures. Only Price drives the composite; Breadth is a confirmation check; the rest are information. Columns: Price = relative strength; Breadth = how many stocks take part; Flow = trading share, up/down money flow, foreign flows (display only);
Valuation = cheapness vs own history; Macro = tailwind from currency/commodity/rate moves; FII stake = foreigners adding or selling; Global peers = strength of the matching global sector;
Earnings growth, News and AI prior are <b>overlays</b>: shown for context, not part of the composite (their history is too short to test).
"""

INTENSITY_HELP = """
<b>The question.</b> Before judging individual sectors: is money actually moving <i>between</i> sectors right now, or is everything just moving together with the market?
<b>The Rotation index (top chart, 0 to 1)</b> answers it. It averages four checks, each compared with its own last 52 weeks:
<ul><li><b>RankCorr_4w</b>: do today's best/worst sectors match the ranking of 4 weeks ago? Low = the ranking has been reshuffled (more rotation).</li>
<li><b>LeaderTurnover</b>: how many of the top-5 sectors changed in the last 4 weeks (0 = none, 1 = all). High = more rotation.</li>
<li><b>Dispersion</b>: the gap between the best and worst sectors (see Excel). High = sectors are going their separate ways.</li>
<li><b>PC1_Share</b>: how much of all sector movement is just 'the whole market going up or down'. High = a market-wide move, little rotation.</li></ul>
<b>Reading the index.</b> Above <b>0.67 = High</b> (rotation is clearly happening: leadership is changing, sector picking matters). Between 0.33 and 0.67 = Moderate.
Below <b>0.33 = Low</b> (market moving as one block; sector calls matter less). The lower chart shows three of the components (all on a 0-1 scale).
"""

PROB_HELP = """
<b>What it is.</b> A statistical model (logistic regression) that turns the evidence into a <b>probability</b>: P_4w and P_13w = the chance a sector beats the rest of the market over the next 4 or 13 weeks.
<b>How it is kept honest.</b> It is retrained every 13 weeks using only information that was known then (and leaving a gap equal to the look-ahead window), and the table below scores its predictions on weeks it had never seen.
<b>How to read the tables.</b> <b>AUC</b> 0.50 means no skill; <b>BrierSkill</b> above 0 means the probabilities are informative; the <b>calibration</b> table checks that 'about 60%' really means about 60%.
Small edges (AUC 0.52-0.56) are normal and valuable only if they hold up; if BrierSkill is near zero, the probabilities add little beyond simple momentum.
"""

BASKET_HELP = """
<b>What it is.</b> Since you trade stocks, not indices: for every sector, the 10 most liquid stocks today (by 60-day traded value), equal-weighted. The backtest also holds these baskets (re-chosen monthly by liquidity).
<b>How to use it.</b> Pick sectors from the State table, then use their baskets as the shortlist. 'vsBasket13w' shows which stocks are leading inside the sector; 'Above50EMA' and 'FromHigh52w' show which are in a healthy trend.
<b>Caution.</b> Baskets use current index membership, which flatters history slightly (survivorship), and basket trading costs are higher than index costs (30 bps assumed per switch).
"""

NEWS_HELP = """
<b>What it is.</b> Headlines from Moneycontrol's business sections, read by the AI one at a time and tagged with the sector(s) they affect, direction (+/-) and importance. The AI sees only the headline text.
<b>How to use it.</b> It explains <i>why</i> a sector may be moving (rate decisions, results, regulation, orders). It is NOT part of the composite, because there is no history to test it on; every run saves its calls so it can be tested going forward.
"""

FORWARD_HELP = """
<b>What it is.</b> The model's own live record. Every run saves its calls (state, probabilities, conviction). Once 4 or 13 weeks have passed, those calls are scored against what actually happened.
<b>Why it matters.</b> A backtest can always be flattered by choices made after seeing the data; a forward record cannot. Judge the model mainly by this table as it fills up over the coming months.
"""

BACKTEST_HELP = """
<b>What this is.</b> A back-test of simple rotation rules, to check whether the model's rankings would have been useful. <b>The rule:</b> every 4 or 13 weeks, rank the sectors, buy the <b>top 5 in equal amounts</b>, hold, repeat
(some variants allow at most 2 sectors from the same family). Costs are deducted: 0.15% per unit traded for sector indices, 0.30% for stock baskets. It uses only information known at each date. It is run both on <b>sector indices</b> and on
<b>baskets of the 10 most liquid stocks</b> per sector (the tradable version). <b>Total-return</b> data (dividends included) is used.
<b>The lines:</b> several strategies, the Nifty 500 (black dotted) and the equal-weight mix of all sectors. A line ending above the dotted one added value; below means holding the market was better.
<b>Caveats:</b> history for newer sector indices is back-filled with today's constituents (flattering); one variant below uses official-index history only. Tax and market impact beyond the stated costs are ignored.
"""

IC_HELP = """
<b>What it is.</b> A test of the scores themselves, without any trading rule. Every week, rank all sectors by a signal; then see whether the sectors ranked high really did better than the rest of the market over the next 4, 8 or 13 weeks.
The 'IC' (information coefficient) is that ranking-vs-reality correlation. <b>Rule of thumb:</b> real signals have an IC of about +0.03 to +0.10, so what matters is whether the <b>t_stat</b> is beyond +2.
Compare every row with the <b>Baseline</b> row: a new signal should beat the simple baseline to justify its complexity.
"""

STATE_FWD_HELP = """
<b>What it is.</b> For each State, what <i>actually happened next</i>: average performance versus the rest of the market over the next 4, 8 and 13 weeks, and how often the sector beat it.
<b>How to read it.</b> Use the <b>ALL (unconditional)</b> row as the yardstick. A useful 'good' state (Early Improving, Confirmed Leading) should show clearly higher numbers than ALL; a useful 'bad' state (Exhausting, Lagging) lower ones.
If a state is not different from ALL, or has few observations (Obs), the label has not shown predictive value.
"""

PRECISION_HELP = """
<b>What it is.</b> A tougher check than averages: define a <b>real rotation</b> as 'the sector beat the market by more than half of a typical move over the window'. Then ask, for each State, how often a real rotation followed (Precision), how that compares with luck (Lift),
and how much of all real rotations the State caught (Recall). A good rotation-IN state has Lift clearly above 1; a good rotation-OUT state has Lift below 1.
"""

STRATEGY_HELP = """
<b>What it is.</b> The scorecard of the rotation rules (see the chart above). The first columns answer <b>'is it skill or luck?'</b>:
<b>VsRandomPicks_pctile</b> and <b>Perm_p</b> compare the strategy with 500 random selections made under the same rules and dates;
<b>Bootstrap_p_excess</b> asks whether the gain over Nifty 500 could be luck. Convincing = p below 0.05. The remaining columns are return, risk (AnnVol, MaxDD) and cost (AvgTurnover).
<b>How to read it.</b> Good = positive Excess_vs_Bench <i>and</i> small p-values <i>and</i> beating the Baseline rows. A strong return with large p-values means 'could easily be luck'.
"""

YEAR_HELP = """
<b>What it is.</b> The same top-5 composite strategy and its rank IC, year by year. <b>Why it matters:</b> a method that only worked in one or two years is far less trustworthy than one that is positive in most years.
"""

REGIME_HELP = """
<b>What it is.</b> How well the composite ranked sectors in different market conditions (up/down trend x calm/volatile). It shows where the model is reliable and where to discount it.
"""

ROBUST_HELP = """
<b>What it is.</b> The price signal re-run under 15 reasonable settings (how long 'normal' is, which pieces are used). Nothing is picked as 'best'. If most variants agree, the finding is not an accident of one setting.
The note below the table adjusts the best p-value for having tried 15 variants (a standard guard against fooling ourselves).
"""

OTHER_HELP = """
<b>What this tab is.</b> NSE indices that are <i>not</i> in the sector list: market-size slices (Nifty 50, Midcap, Smallcap, Microcap and so on), thematic indices (Infrastructure, PSE, MNC, Defence, IPO and so on) and the SME Emerge index.
They are kept out of the sector ranking on purpose: a size index is a slice of the benchmark itself, and thematic indices overlap several sectors, so mixing them in would double-count and blur the sector signals.
<p><b>What is measured.</b> Each index against <b>Nifty 500 total return</b> (Nifty 500 is the benchmark, so it has no relative strength and appears only as a reference row at the bottom).
The tab uses the same layers as the sector tabs: price (RS-Ratio / RS-Momentum and relative returns), breadth and money flow from the index's current stocks, and context (P/E against its own history, macro sensitivity, FII stake change).
They are combined into a composite, a box and a state, and a log of box changes, exactly as on the sector tabs. <b>The scores here are measured only against the other indices on this tab</b>, so they are not comparable with the sector tab's scores.
No FII-flow or global-peer data exists for these indices, so those inputs are left out. There are no probabilities, backtests or forward tests on this tab: overlapping size indices would make them misleading.</p>
<p><b>Limits.</b> History is short for several indices (see HistoryFrom; the relative-strength columns need about 26 weeks). Constituents are today's members only, so they say nothing about past membership.
Compare an index with others of the same Type: a Midcap index and a thematic index are different kinds of bet.</p>
"""

COL_GUIDE_OTHER = {
    "Index": "The NSE index.",
    "Type": "Size & segment (market-cap slices), Thematic, SME, or Benchmark (Nifty 500, the yardstick for everything else).",
    "State": "The model's verdict for the index today: the box on the rotation graph plus checks on breadth, money flow and the composite. See the state guide below.",
    "Conviction": "0-100: how sure the model is about the index's direction (layers agree, box held for weeks, recent weeks statistically strong).",
    "Composite(0-100)": "Where the index ranks today on the overall score among the indices on this tab (100 = strongest). Rows are sorted by it.",
    "Quadrant": "Box on the rotation graph: Leading, Weakening, Lagging or Improving (confirmed over 2 weeks, with a small buffer around 100).",
    "RS_Ratio": "Relative strength vs Nifty 500 compared with the index's own last year. Above 100 = stronger than usual against the market.",
    "RS_Mom": "Is that relative strength speeding up (above 100) or slowing down (below 100)?",
    "PriceZ": "Price score vs the other indices on this tab today (RS level, momentum, 4/13/26-week relative returns). Above 0 = better than average here.",
    "BreadthZ": "Breadth score vs the other indices: are many of the index's stocks above their averages, outperforming and making new highs? Above 0 = broader than average.",
    "FlowZ": "Money-flow score vs the other indices: is the index's share of market trading rising and is more value going into up-days than down-days? Above 0 = money leaning in.",
    "ContextZ": "Background score vs the other indices: P/E against its own history (cheaper is better), macro sensitivity and change in FII stake. Above 0 = supportive.",
    "RelRet_4w_%": "Return over the last 4 weeks relative to Nifty 500, in percent (positive = beat the benchmark).",
    "RelRet_13w_%": "Same over 13 weeks.",
    "RelRet_26w_%": "Same over 26 weeks.",
    "Ret_1m_%": "Plain total return over about 1 month (21 trading days), in percent.",
    "Ret_3m_%": "Plain total return over about 3 months (63 trading days).",
    "Ret_1y_%": "Plain total return over about 1 year (252 trading days).",
    "PE": "Latest published price-to-earnings of the index.",
    "PB": "Latest published price-to-book of the index.",
    "DivYield": "Latest published dividend yield of the index, in percent.",
    "PE_pctile": "Where today's P/E sits within the index's own history on file (0 = cheapest it has been, 100 = most expensive). Blank when under about a year of P/E history.",
    "HistoryFrom": "First date NSE's daily files carry this index. Earlier names of the same index are joined where NSE renamed it.",
    "Stocks": "Number of current constituents (see the Constituents section; SME Emerge uses the full Emerge listing).",
}

DATA_HELP = """
<b>What it is.</b> What data fed this run, how fresh it is, and what could not be used. Check the first row: if market data is stale, refresh before acting.
"""


def _verdict_items(res: dict) -> list:
    bt = res["backtest"]
    ic, st = bt["ic"], bt["strategies"]
    out = []
    if res["universe"] == "custom":
        out.append("<b>Read with care:</b> custom sectors are built from TODAY's constituents (equal-weighted, small/mid-cap heavy), so their backtests are inflated by survivorship and size effects. "
                   "Treat the numbers below as illustrative, not as evidence that the method works.")
    def row(sig, h):
        r = ic[(ic["Signal"] == sig) & (ic["Horizon"] == h)]
        return r.iloc[0] if len(r) else None
    c13, b13, c4, b4 = row("Composite (PIT)", "13w"), row("Baseline: 26w rel. momentum", "13w"), row("Composite (PIT)", "4w"), row("Baseline: 26w rel. momentum", "4w")
    if c13 is not None:
        out.append("<b>Ranking test:</b> the composite's sector ranking shows %s link with what sectors did over the next 13 weeks (average IC %+.2f, t-stat %+.2f); over 4 weeks IC %+.2f (t %+.2f)."
                   % ("a statistically meaningful" if abs(c13["t_stat"]) >= 2 else "no statistically reliable", c13["MeanIC"], c13["t_stat"],
                      c4["MeanIC"] if c4 is not None else np.nan, c4["t_stat"] if c4 is not None else np.nan))
    if c13 is not None and b13 is not None:
        d = c13["MeanIC"] - b13["MeanIC"]
        out.append("<b>Versus the simple baseline</b> (rank by 26-week relative strength): composite IC is %s the baseline at 13 weeks (%+.3f difference). %s"
                   % ("above" if d > 0.005 else ("below" if d < -0.005 else "about equal to"), d,
                      "The composite is price-only, so this is a small (within-noise) edge from how the price measures are combined." if d > 0.01 else "The composite is price-only and is no better than plain 26-week momentum: it adds structure and explanation, not extra accuracy."))
    leg = row("Legacy blend 40/25/20/15 (replaced)", "13w")
    if c13 is not None and leg is not None:
        out.append("<b>Re-weighting check:</b> the new price-led composite has a 13-week IC of %+.3f versus %+.3f for the old 40/25/20/15 blend (%+.3f difference). "
                   "The old blend was replaced because its extra layers lowered accuracy." % (c13["MeanIC"], leg["MeanIC"], c13["MeanIC"] - leg["MeanIC"]))
    e = res.get("edge")
    if e and e["stats"]:
        out.append("<b>Recency guard:</b> status <b>%s</b>. %s" % (e["status"], e["text"]))
    layer_bits = []
    for sig in ("Breadth layer", "Flow layer", "Context layer"):
        r = row(sig, "13w")
        if r is not None:
            layer_bits.append("%s IC %+.3f (t %+.1f)" % (sig.split()[0], r["MeanIC"], r["t_stat"]))
    if layer_bits:
        out.append("<b>Layer by layer (13 weeks):</b> " + "; ".join(layer_bits) + ". Layers with |t| below 2 have not shown value on their own, which is why flow and context are display-only and breadth is a confirmation filter, not a weight.")
    comp = st[st["Strategy"] == "Composite top-5, 4w rebalance"]
    if len(comp):
        p, b = comp["Perm_p"].iloc[0], comp["Bootstrap_p_excess"].iloc[0]
        out.append("<b>Random-picks test (4-week rule):</b> the top-5 rule %s random 5-sector picks (p = %.3f); the excess over Nifty 500 %s proven (p = %.3f)."
                   % ("convincingly beat" if p < 0.05 else "could not be told apart from", p, "is" if b < 0.05 else "is NOT", b))
    bsk = st[st["Strategy"].str.contains("STOCK BASKETS")]
    if len(bsk):
        r = bsk.iloc[0]
        out.append("<b>Tradable stock baskets:</b> '%s' returned %.1f%% a year vs %.1f%% for Nifty 500 after 0.30%% costs (random-picks p = %.3f). Baskets use today's index members, which flatters history."
                   % (r["Strategy"], 100 * r["AnnReturn"], 100 * r["Benchmark"], r["Perm_p"]))
    off = st[st["Strategy"].str.contains("OFFICIAL")]
    if len(off) and len(comp):
        out.append("<b>Backfill check:</b> using only official-index history, the 4-week composite rule earned %+.1f%% a year over the market (random-picks p = %.2f) versus %+.1f%% with back-filled history. "
                   "%s" % (100 * off.iloc[0]["Excess_vs_Bench"], off.iloc[0]["Perm_p"], 100 * comp["Excess_vs_Bench"].iloc[0],
                           "A big drop means back-filled (survivorship-flattered) history is doing much of the work." if off.iloc[0]["Excess_vs_Bench"] < comp["Excess_vs_Bench"].iloc[0] - 0.02 else "The result does not depend on back-filled history."))
    pr = bt["precision"]
    ei = pr[pr["State"] == "Early Improving"]
    if len(ei):
        r = ei[ei["Horizon"] == "13w"].iloc[0] if (ei["Horizon"] == "13w").any() else ei.iloc[0]
        out.append("<b>Rotation-in state check:</b> when the model said 'Early Improving', a real rotation followed %.0f%% of the time versus %.0f%% by chance (lift %.2f at %s). %s"
                   % (100 * r["Precision"], 100 * r["BaseRate"], r["Lift"], r["Horizon"],
                      "So this state has found real rotations more often than luck." if r["Lift"] > 1.1 else "So this state has NOT been better than chance at finding real rotations."))
    for h in HORIZONS:
        m = res["pm"][h]["metrics"]
        if m:
            out.append("<b>Probability model %dw:</b> out-of-sample AUC %.3f, Brier skill %+.4f - %s." % (h, m["AUC"], m["BrierSkill"],
                       "informative" if m["BrierSkill"] > 0.002 and m["AUC"] > 0.52 else "no meaningful improvement over quoting the base rate"))
    out.append("<b>Bottom line:</b> treat the model as a structured way to organise evidence, not a proven predictor. Judge it mainly by the forward record as it accumulates.")
    return out


def plain_verdict(res: dict) -> str:
    return "<ul>%s</ul>" % "".join("<li>%s</li>" % o for o in _verdict_items(res))


def _help(html: str, title: str = "How to read this") -> str:
    return ("<div style='background:#f7f9fc;border-left:4px solid #2E75B6;padding:8px 14px;margin:8px 0 14px 0;font-size:13px;line-height:1.5'>"
            "<b>%s</b><br>%s</div>" % (title, html))


def _guide(title: str, items: dict, cols=None) -> str:
    keys = [k for k in items if cols is None or k in cols]
    rows = "".join("<tr><td style='white-space:nowrap;vertical-align:top'><b>%s</b></td><td>%s</td></tr>" % (k, items[k]) for k in keys)
    return ("<details open style='margin:6px 0 16px 0'><summary style='cursor:pointer;font-weight:600;font-size:13px'>%s</summary>"
            "<table class='g'>%s</table></details>" % (title, rows))


def glossary_frame() -> pd.DataFrame:
    rows = []
    for sec, d in (("State", STATE_GUIDE), ("Current state table", COL_GUIDE_SUMMARY), ("Transitions table", COL_GUIDE_TRANSITIONS),
                   ("Signal names", SIGNAL_GUIDE), ("Signal rank IC table", COL_GUIDE_IC), ("Forward return by state", COL_GUIDE_STATE),
                   ("State precision / recall", COL_GUIDE_PRECISION), ("Event study", COL_GUIDE_EVENTS),
                   ("Probability model", COL_GUIDE_PROB), ("Calibration", COL_GUIDE_CALIB), ("Strategy table", COL_GUIDE_STRAT),
                   ("By year", COL_GUIDE_YEAR), ("By market regime", COL_GUIDE_REGIME), ("Robustness grid", COL_GUIDE_ROB),
                   ("Stock baskets", COL_GUIDE_BASKET), ("Forward test", COL_GUIDE_FWD), ("Edge health", COL_GUIDE_EDGE), ("Other indices table", COL_GUIDE_OTHER)):
        rows += [(sec, k, v) for k, v in d.items()]
    for sec, txt in (("Week-by-week rotation", WEEKLY_HELP), ("Rotation graph", RRG_HELP), ("Composite score", COMPOSITE_HELP), ("Layer agreement", LAYER_HELP),
                     ("Is rotation happening at all?", INTENSITY_HELP), ("Edge health (recency guard)", EDGE_HELP), ("Probability model", PROB_HELP), ("Stock baskets", BASKET_HELP),
                     ("News", NEWS_HELP), ("Forward test", FORWARD_HELP), ("Backtest: rotation rules", BACKTEST_HELP),
                     ("Backtest: signal rank IC", IC_HELP), ("Backtest: forward return by state", STATE_FWD_HELP),
                     ("Backtest: state precision", PRECISION_HELP), ("Backtest: strategy", STRATEGY_HELP), ("Backtest: by year", YEAR_HELP),
                     ("Backtest: by regime", REGIME_HELP), ("Backtest: robustness", ROBUST_HELP), ("Data status", DATA_HELP),
                     ("Other indices tab", OTHER_HELP)):
        rows.append((sec, "(overview)", re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", txt.replace("&rarr;", "->").replace("&mdash;", "-"))).strip()))
    return pd.DataFrame(rows, columns=["Section", "Item", "Meaning"])


METHODOLOGY = [
    ("Benchmark", "Default: the market excluding the sector (Nifty 500 total return, sector removed with its approximate market-cap weight) so a sector is never compared with itself. Option: --benchmark nifty500."),
    ("Sector series", "Official NSE sector indices from NSE daily index files, with dividend yield added (total-return approximation). Newer indices are back-filled with an equal-weight proxy of their constituents (price only). Custom sectors: equal-weight constituents."),
    ("RS-Ratio / RS-Momentum", "100 + 2 x z-score of ln(sector / benchmark) over 52 weeks; momentum = smoothed 4-week change of that, scaled by its volatility."),
    ("Breadth", "% of members above 50/200-EMA, % with RS z>0, new 52-week high share, equal-weight vs cap-weight participation."),
    ("Flows", "Sector share of traded value (4w vs 26w), 20-day up/down traded value, NSDL FPI sector flows (3-fortnight sum, z-scored with expanding history, 10-day publication lag; sub-sectors without an NSDL category share their parent's flow)."),
    ("Context (point-in-time)", "Index P/E own-history z (5y window); macro tilt from rolling 104-week ridge regressions of the sector's relative return on INR, Brent, copper, DXY, US 10Y, India VIX, gold; global peer ETF momentum vs SPY; change in FII stake (45-day lag)."),
    ("Overlays", "Earnings growth (Tickertape latest quarter), Moneycontrol news scored by the LLM, LLM macro prior. Not in the composite: no point-in-time history. Calls are logged for forward validation."),
    ("Composite", "Price / relative-strength score only (weights %s). Reason: in a 10-year test it was the only layer with a reliable link to forward sector returns (13-week IC about +0.10, t=2.7) and every blend that added breadth, flow or context scored lower. The previous 40/25/20/15 blend is kept as a comparison row in the backtest." % LAYER_W),
    ("Breadth", "Used as a confirmation filter, not a weight: BreadthConfirm column, the Early Improving / Confirmed Leading state rules, and a backtest variant that pushes breadth-negative sectors to the bottom of the ranking."),
    ("Flow and context", "Computed and displayed (FlowZ, ContextZ and the valuation / macro / FII-stake / global-peer columns) but not in the composite or the state rules, because they showed no reliable forward link (IC near zero). They still feed the probability model as features."),
    ("Recency guard", "Mean rank IC of the composite over the last 52 matured weeks at 4 and 13 weeks: Working (>= 0.04), Weak (0 to 0.04), Not working (< 0). Shown as a banner on each tab."),
    ("States", "Quadrant with +/-%.1f hysteresis and %d-week confirmation, then an evidence overlay (breadth, flow, composite)." % (HYST, CONFIRM_WEEKS)),
    ("Probability model", "A cross-check, not the driver of the ranking. Logistic regression (L2) on price, breadth, flow, context features; target = beats the benchmark over the next h weeks; retrained every 13 weeks with an h-week embargo; out-of-sample scored."),
    ("Rotation index", "Mean rolling-52w percentile of: low 4w rank-correlation, leader turnover, dispersion, low PCA first-component share. >0.67 High, <0.33 Low."),
    ("Change-points", "8-week t-stat of weekly relative return; tabular CUSUM (k=0.5, h=4)."),
    ("True-rotation label", "Sector beats the benchmark by more than 0.5 x its trailing weekly relative-return volatility x sqrt(h) over the next h weeks."),
    ("Backtest", "Features use data <= t only (see --selftest). Top-5 equal weight, 4- or 13-week rebalance; costs 15 bps (indices) / 30 bps (stock baskets) per unit turnover; stock baskets = 10 most liquid members (60-day traded value, lagged, re-ranked monthly)."),
    ("Significance", "Permutation test vs 500 random selections under identical rules; moving-block bootstrap (8w) for excess return; 15-variant robustness grid with Sidak adjustment."),
    ("LLM use", "Never a source of numbers. Classifies Nifty-500 companies (where no official list exists) and headlines, gives a qualitative macro prior from supplied facts, explains the computed table."),
    ("Conviction", "0-100 heuristic = 50% price/breadth agreement + 25% quadrant persistence (8w cap) + 25% 8-week t-stat significance, scaled by core-layer coverage."),
    ("Custom universe", "Equal-weight sector baskets vs a cap-weighted benchmark embed a size tilt; read RS there as 'vs the cap-weighted market'."),
    ("Other indices", "Size, thematic and SME indices form a separate universe with the same price, breadth, flow and context layers, composite, states and transitions as the sector tabs, but scored only against each other and against Nifty 500 total return (no ex-sector benchmark). Newer indices are not back-filled. No probability model, backtests or forward log. Constituents are current members from the NSE index API."),
    ("Caveats", "Current-membership baskets (survivorship); newer indices back-filled; indices not directly investable (use baskets); 2024-26 seen during development; not investment advice."),
]


# ─── Figures ─────────────────────────────────────────────────────────────────


def rrg_figure(res: dict, tail: int = 6):
    """Numbered, individually coloured RRG with a legend and quadrant filter buttons."""
    import plotly.graph_objects as go
    import plotly.colors as pc
    P, summ = res["P"], res["summary"]
    rr, rm = P["rs_ratio"].tail(tail), P["rs_mom"].tail(tail)
    allx = pd.concat([(rr - 100).abs().stack(), (rm - 100).abs().stack()]).dropna()
    lim = max(3.0, float(allx.max()) * 1.08) if len(allx) else 6.0
    palette = pc.qualitative.Dark24 + pc.qualitative.Alphabet
    fig = go.Figure()
    for x0, x1, y0, y1, col in ((100, 100 + lim, 100, 100 + lim, "rgba(76,175,80,.09)"), (100, 100 + lim, 100 - lim, 100, "rgba(255,193,7,.12)"),
                                (100 - lim, 100, 100 - lim, 100, "rgba(244,67,54,.09)"), (100 - lim, 100, 100, 100 + lim, "rgba(33,150,243,.09)")):
        fig.add_shape(type="rect", x0=x0, x1=x1, y0=y0, y1=y1, fillcolor=col, line_width=0, layer="below")
    for txt, x, y in (("LEADING", 100 + lim * .8, 100 + lim * .95), ("WEAKENING", 100 + lim * .8, 100 - lim * .95),
                      ("LAGGING", 100 - lim * .8, 100 - lim * .95), ("IMPROVING", 100 - lim * .8, 100 + lim * .95)):
        fig.add_annotation(x=x, y=y, text=txt, showarrow=False, font=dict(color="#666", size=13))
    quad_of = []
    for i, (_, r) in enumerate(summ.iterrows(), start=1):
        sec = r["Sector"]
        xs = rr[sec].dropna()
        if xs.empty:
            continue
        ys = rm[sec].reindex(xs.index)
        col, ring = palette[(i - 1) % len(palette)], STATE_COLOR.get(r["State"], "#555")
        fig.add_trace(go.Scatter(x=xs, y=ys, mode="lines+markers", line=dict(color=col, width=1.5), marker=dict(size=4, color=col),
                                 opacity=.6, legendgroup=sec, showlegend=False, hoverinfo="skip"))
        conv, p13 = r.get("Conviction"), r.get("P_13w")
        fig.add_trace(go.Scatter(
            x=[xs.iloc[-1]], y=[ys.iloc[-1]], mode="markers+text", text=[str(i)], textposition="middle center",
            textfont=dict(color="white", size=10), legendgroup=sec, name="%d  %s  (%s)" % (i, sec, r["State"]),
            marker=dict(size=22, color=col, line=dict(width=3, color=ring)),
            hovertemplate="<b>%d. %s</b><br>State: %s<br>RS-Ratio %%{x:.2f} | RS-Momentum %%{y:.2f}<br>Conviction: %s | P(13w): %s<extra></extra>"
                          % (i, sec, r["State"], "n/a" if pd.isna(conv) else "%.0f" % conv, "n/a" if pd.isna(p13) else "%.2f" % p13)))
        quad_of += [r["Quadrant"], r["Quadrant"]]
    buttons = [dict(label=lab, method="restyle", args=[{"visible": [(q is None or x == q) for x in quad_of]}])
               for lab, q in (("All", None), ("Leading", "Leading"), ("Weakening", "Weakening"), ("Lagging", "Lagging"), ("Improving", "Improving"))]
    fig.update_layout(
        title="Relative Rotation Graph - weekly, last %d weeks (number = sector, see legend; ring colour = State)" % tail,
        xaxis=dict(title="RS-Ratio  (right = stronger vs the rest of the market)", range=[100 - lim, 100 + lim], zeroline=False),
        yaxis=dict(title="RS-Momentum  (up = strength increasing)", range=[100 - lim, 100 + lim], zeroline=False),
        height=800, template="plotly_white", legend=dict(title="Sector (State)", x=1.01, y=1, font=dict(size=11), itemsizing="constant"),
        margin=dict(t=130, r=10),
        updatemenus=[dict(type="buttons", direction="right", x=0, xanchor="left", y=1.06, yanchor="bottom", buttons=buttons, showactive=True)])
    fig.add_annotation(x=0, xref="paper", y=1.06, yref="paper", xanchor="right", yanchor="bottom", showarrow=False, text="Show box:", font=dict(size=12))
    return fig


def state_key_html() -> str:
    chips = "".join("<span style='display:inline-block;margin:2px 10px 2px 0'><span style='display:inline-block;width:12px;height:12px;"
                    "border-radius:50%%;background:%s;vertical-align:middle;margin-right:4px'></span>%s</span>" % (c, s) for s, c in STATE_COLOR.items())
    return "<div style='font-size:12px;margin:4px 0'><b>Ring colour = State:</b> %s</div>" % chips


def weekly_rank_window(res: dict, weeks: int = 13):
    """Rank (1 = strongest composite) of every sector for each of the last weeks+1 weekly points."""
    rank = res["comp_pit"].rank(axis=1, ascending=False)
    W = rank.iloc[-(weeks + 1):].dropna(axis=1)
    return W if W.shape[1] >= 8 and len(W) == weeks + 1 else None


RANKPATH_JS = """
var gd = document.getElementById('{plot_id}');
function toggleSector(i){
  var mi = i - (i % 2);                               // helper trace (odd) -> its visible line (even)
  var cur = gd.data[mi].opacity;
  Plotly.restyle(gd, {opacity: (cur === undefined || cur > 0.5) ? 0.07 : 1}, [mi]);
}
gd.on('plotly_click', function(ev){ if(ev.points && ev.points.length){ toggleSector(ev.points[0].curveNumber); } });
gd.addEventListener('click', function(e){
  // Name labels sit in the chart margin and Plotly gives them pointer-events:none, so hit-test the click against each label's box.
  var s = gd._fullLayout._size, bb = gd.getBoundingClientRect(), x = e.clientX - bb.left, y = e.clientY - bb.top;
  if(x >= s.l && x <= s.l + s.w && y >= s.t && y <= s.t + s.h){ return; }      // inside the plot: plotly_click handles it
  var texts = gd.querySelectorAll('g.trace text');
  for(var k = 0; k < texts.length; k++){
    var r = texts[k].getBoundingClientRect();
    if(e.clientX >= r.left - 3 && e.clientX <= r.right + 3 && e.clientY >= r.top - 3 && e.clientY <= r.bottom + 3){
      var g = texts[k].closest('g.trace'); if(g && g.__data__){ toggleSector(g.__data__[0].trace.index); }
      break;
    }
  }
});
"""


def weekly_figures(res: dict) -> dict:
    """Week-by-week rank heatmap and rank-path (bump) chart for the last 13 weeks."""
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots
    W = weekly_rank_window(res)
    if W is None:
        return {}
    n, m = W.shape[1], len(W)
    labels = ["%dw ago" % k for k in range(m - 1, 0, -1)] + ["NOW"]
    dates = [d.strftime("%d %b") for d in W.index]
    order = W.iloc[-1].sort_values().index.tolist()
    d13 = (W.iloc[0] - W.iloc[-1])[order]
    GREEN, RED, GREY = "#2E7D32", "#C62828", "#AEB6BF"
    h = max(620, 25 * n + 150)
    Z = W[order].T.values
    f1 = make_subplots(rows=1, cols=2, column_widths=[0.80, 0.20], horizontal_spacing=0.02, shared_yaxes=True)
    f1.add_trace(go.Heatmap(z=Z, x=labels, y=order, text=Z.astype(int).astype(str), texttemplate="%{text}", textfont=dict(size=10),
        colorscale=[[0, "#1B7F3A"], [0.18, "#7CC47F"], [0.5, "#F4F1DE"], [0.82, "#F2A38C"], [1, "#B71C1C"]], zmin=1, zmax=n, xgap=1, ygap=1,
        colorbar=dict(title="Rank", tickvals=[1, n // 3, 2 * n // 3, n], ticktext=["1 strongest", str(n // 3), str(2 * n // 3), "%d weakest" % n], len=0.5, y=0.75),
        customdata=np.array([dates for _ in order]), hovertemplate="<b>%{y}</b><br>week ending %{customdata}<br>rank %{z:.0f}<extra></extra>"), 1, 1)
    f1.add_trace(go.Bar(y=order, x=d13.values, orientation="h", marker_color=[GREEN if v >= 5 else (RED if v <= -5 else GREY) for v in d13],
        text=["%+d" % v for v in d13], textposition="outside", cliponaxis=False, showlegend=False,
        hovertemplate="<b>%{y}</b><br>net change over 13 weeks: %{x:+d} ranks<extra></extra>"), 1, 2)
    f1.add_vline(x=0, line_color="#444", line_width=1, row=1, col=2)
    f1.update_xaxes(side="top", tickfont=dict(size=10.5), row=1, col=1)
    lim = max(30, float(d13.abs().max()) + 6)
    f1.update_xaxes(range=[-lim, lim], title="net ranks gained (+) / lost (-)", row=1, col=2)
    f1.update_yaxes(autorange="reversed", tickfont=dict(size=10.5), row=1, col=1)
    f1.update_layout(height=h, template="plotly_white", margin=dict(t=70, l=20, r=20, b=50),
                     title=dict(text="Week-by-week rank of every sector (13 weeks ago to now)", x=0.01))

    import colorsys
    k = min(4, n // 4)
    ups = list(d13.sort_values(ascending=False).index[:k])
    dns = list(d13.sort_values().index[:k])
    # evenly spread hues, alternating saturation/brightness so neighbours differ and no colour is pale
    palette = ["#%02x%02x%02x" % tuple(int(255 * c) for c in colorsys.hsv_to_rgb((i * 0.61803) % 1.0, (0.85, 0.65)[i % 2], (0.72, 0.85)[(i // 2) % 2]))
               for i in range(max(n, 40))]
    xs = list(range(m))
    xd = [i / 10.0 for i in range(0, (m - 1) * 10 + 1)]          # dense points so a click anywhere near a line registers
    f2 = go.Figure()
    for i, s in enumerate(order):                      # trace 2i = visible line, trace 2i+1 = invisible click-catcher
        col = palette[i % len(palette)]
        txt = [""] * m
        txt[0], txt[-1] = "<b>%d</b> %s" % (W[s].iloc[0], s), "%s <b>%d</b>" % (s, W[s].iloc[-1])
        pos = ["middle center"] * m
        pos[0], pos[-1] = "middle left", "middle right"
        f2.add_trace(go.Scatter(x=xs, y=W[s], mode="lines+markers+text", line=dict(color=col, width=2.4), marker=dict(size=6, color=col),
                                text=txt, textposition=pos, textfont=dict(size=10.5, color=col), cliponaxis=False, opacity=1,
                                name=s, showlegend=False, customdata=np.c_[dates, [d13[s]] * m],
                                hovertemplate="<b>%s</b> (net %%{customdata[1]:+d} ranks in view)<br>%%{customdata[0]}: rank %%{y:.0f}<br><i>click to fade / restore</i><extra></extra>" % s))
        f2.add_trace(go.Scatter(x=xd, y=np.interp(xd, xs, W[s].values), mode="markers", marker=dict(size=14, opacity=0, color=col),
                                hoverinfo="none", showlegend=False, name=s))
    names = list(order)
    mains = [2 * i for i in range(n)]
    FADE = 0.07

    def only(sel):
        return [1 if s in sel else FADE for s in names]
    buttons = [dict(label="Show all", method="restyle", args=[{"opacity": [1] * n}, mains]),
               dict(label="Top 5 today", method="restyle", args=[{"opacity": only(names[:5])}, mains]),
               dict(label="Top 10 today", method="restyle", args=[{"opacity": only(names[:10])}, mains]),
               dict(label="Bottom 5 today", method="restyle", args=[{"opacity": only(names[-5:])}, mains]),
               dict(label="Bottom 10 today", method="restyle", args=[{"opacity": only(names[-10:])}, mains]),
               dict(label="%d biggest climbers" % k, method="restyle", args=[{"opacity": only(ups)}, mains]),
               dict(label="%d biggest fallers" % k, method="restyle", args=[{"opacity": only(dns)}, mains]),
               dict(label="Fade all", method="restyle", args=[{"opacity": [FADE] * n}, mains])]
    title_fmt = "Rank path of every sector over %s (click a line or a sector name to fade / restore it)"

    def window_button(wk):
        """Re-draw every line using only the last wk weeks (fade state is untouched)."""
        st = m - 1 - wk
        xk = list(range(st, m))
        xdk = [x for x in xd if x >= st]
        dk = W.iloc[st] - W.iloc[-1]
        ax, ay, atxt, apos, acd = [], [], [], [], []
        for s in order:
            t, p_ = [""] * len(xk), ["middle center"] * len(xk)
            t[0], t[-1] = "<b>%d</b> %s" % (W[s].iloc[st], s), "%s <b>%d</b>" % (s, W[s].iloc[-1])
            p_[0], p_[-1] = "middle left", "middle right"
            ax += [xk, xdk]
            ay += [W[s].values[st:].tolist(), np.interp(xdk, xs, W[s].values).tolist()]
            atxt += [t, None]
            apos += [p_, None]
            acd += [[[d, int(dk[s])] for d in dates[st:]], None]
        full = wk == m - 1
        return dict(label="All %d weeks" % wk if full else "Last %d weeks" % wk, method="update",
                    args=[{"x": ax, "y": ay, "text": atxt, "textposition": apos, "customdata": acd},
                          {"xaxis.range": [st - 0.2, m - 0.8], "xaxis.tickvals": xk, "xaxis.ticktext": labels[st:],
                           "title.text": title_fmt % ("%d weeks" % wk if full else "the last %d weeks" % wk)}, list(range(2 * n))])
    win_buttons = [window_button(wk) for wk in (4, 6, m - 1)]
    f2.update_layout(height=max(760, 25 * n + 200) + 45, template="plotly_white", margin=dict(t=185, l=190, r=190, b=50), showlegend=False,
        hovermode="closest", hoverdistance=14,
        title=dict(text=title_fmt % ("%d weeks" % (m - 1)), x=0.01, y=0.985, yanchor="top"),
        updatemenus=[dict(type="buttons", direction="right", x=0.0, y=1.0, xanchor="left", yanchor="bottom", pad=dict(b=88), showactive=False, buttons=buttons),
                     dict(type="buttons", direction="right", x=0.0, y=1.0, xanchor="left", yanchor="bottom", pad=dict(b=40), showactive=False, buttons=win_buttons)],
        xaxis=dict(tickvals=xs, ticktext=labels, side="top", showgrid=True, gridcolor="#eee", range=[-0.2, m - 0.8]),
        yaxis=dict(autorange="reversed", range=[n + 1, 0], showticklabels=False, showgrid=False))
    return {"wheat": f1, "wbump": f2}


def weekly_examples_html(res: dict) -> str:
    """Rank paths of the biggest climbers/fallers, written out so the charts can be checked by eye."""
    W = weekly_rank_window(res)
    if W is None:
        return ""
    d = (W.iloc[0] - W.iloc[-1]).sort_values(ascending=False)
    k = min(3, len(d) // 4)
    rows = "".join("<li><b>%s</b> (%+d): %s</li>" % (s, d[s], " &rarr; ".join("%d" % v for v in W[s].values)) for s in list(d.index[:k]) + list(d.index[-k:][::-1]))
    return ("<p><b>Today's biggest movers</b> (rank each week, from 13 weeks ago to now):</p>"
            "<ul style='font-family:monospace;font-size:12px'>%s</ul>" % rows)


def _figures(res: dict) -> dict:
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots
    summ, figs = res["summary"], {**weekly_figures(res), "rrg": rrg_figure(res)}
    s2 = summ.sort_values("CompositeZ")
    fig = go.Figure(go.Bar(x=s2["CompositeZ"], y=s2["Sector"], orientation="h", marker_color=[STATE_COLOR.get(s, "#777") for s in s2["State"]],
                           text=s2["State"], hovertemplate="%{y}: %{x:.2f}<br>%{text}<extra></extra>"))
    fig.update_layout(title="Composite rotation score (z) - colour = state", height=max(450, 22 * len(s2)), template="plotly_white")
    figs["comp"] = fig
    heat = summ.set_index("Sector")[["PriceZ", "BreadthZ", "FlowZ", "ValuationZ", "MacroTilt", "OwnershipZ", "GlobalPeerZ", "NewsScore", "LLM_Prior"]].copy()
    heat["ValuationZ"] = -heat["ValuationZ"]
    heat.insert(7, "EarnZ", cs_z(summ.set_index("Sector")[["EarnPatYoY"]].T).T["EarnPatYoY"] if summ["EarnPatYoY"].notna().sum() >= 5 else np.nan)
    heat["MacroTilt"] = cs_z(heat[["MacroTilt"]].T, min_n=3).T["MacroTilt"]
    xs = ["Price", "Breadth", "Flow", "Valuation (cheap=green)", "Macro tilt", "FII stake", "Global peers", "Earnings growth*", "News*", "AI prior*"]
    fig = go.Figure(go.Heatmap(z=heat.values, x=xs, y=heat.index, colorscale="RdYlGn", zmid=0, zmin=-2.5, zmax=2.5,
                               hovertemplate="%{y} / %{x}: %{z:.2f}<extra></extra>"))
    fig.update_layout(title="Layer agreement (green = supportive, red = against, blank = unavailable; * = overlay, not in the composite)",
                      height=max(450, 22 * len(heat)), template="plotly_white")
    fig.update_yaxes(autorange="reversed")
    figs["heat"] = fig
    pm = res.get("pm") or {}
    cal = pd.concat([pm[h]["calib"] for h in HORIZONS if len(pm[h]["calib"])], ignore_index=True) if pm and any(len(pm[h]["calib"]) for h in HORIZONS) else pd.DataFrame()
    if not cal.empty:
        fig = go.Figure()
        fig.add_trace(go.Scatter(x=[0.3, 0.7], y=[0.3, 0.7], mode="lines", line=dict(dash="dot", color="#888"), name="perfect calibration"))
        for h, g in cal.groupby("Horizon"):
            fig.add_trace(go.Scatter(x=g["MeanPredicted"], y=g["RealizedFreq"], mode="lines+markers", name="%s model" % h,
                                     hovertemplate="predicted %{x:.2f} -> actual %{y:.2f}<extra></extra>"))
        fig.update_layout(title="Probability calibration (out-of-sample): predicted vs actual frequency", height=420, template="plotly_white",
                          xaxis_title="Average predicted probability", yaxis_title="How often the sector really beat the market")
        figs["calib"] = fig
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
        figs["intensity"] = fig
    es = (res.get("edge") or {}).get("series")
    if es is not None and len(es):
        fig = go.Figure()
        for c in es.columns:
            fig.add_trace(go.Scatter(x=es.index, y=es[c], mode="lines", name=c))
        fig.add_hline(y=0, line_color="#444", line_width=1)
        fig.add_hline(y=0.04, line_dash="dot", line_color="#2E7D32", annotation_text="Working (0.04)", annotation_position="top left")
        fig.update_layout(title="Recency guard: rolling 52-week average rank IC of the composite", height=380, template="plotly_white",
                          yaxis_title="rank IC", xaxis_title="date of the signal (outcome known 4 / 13 weeks later)")
        figs["edge"] = fig
    curves = (res.get("backtest") or {}).get("curves", {})
    show = [k for k in ("Composite top-5, 4w rebalance", "Composite top-5, 13w rebalance", "Baseline 26w rel-mom top-5, 4w",
                        "Probability model P(4w) top-5, 4w", "Composite top-5, 4w - STOCK BASKETS") if k in curves]
    if show:
        fig = go.Figure()
        for k in show:
            fig.add_trace(go.Scatter(x=curves[k]["ret"].index, y=(1 + curves[k]["ret"]).cumprod(), name=k))
        first = curves[show[0]]
        fig.add_trace(go.Scatter(x=first["bench"].index, y=(1 + first["bench"].fillna(0)).cumprod(), name="Nifty 500 (total return)", line=dict(color="#000", dash="dot")))
        fig.update_layout(title="Backtest: top-5 sector rotation (growth of 1 after costs)", height=520, template="plotly_white", yaxis_type="log")
        figs["bt"] = fig
    for fig in figs.values():
        fig.update_layout(font=dict(family=FONT_STACK, color=TEXT_COLOR))
    return figs


# ─── Excel ───────────────────────────────────────────────────────────────────


def sector_members_table(res: dict, names: dict) -> pd.DataFrame:
    """One row per (sector, stock): the member lists the NSE tab was computed on, with each basket's source."""
    rows = []
    for sec, syms in res["members"].items():
        for sym in sorted(syms):
            rows.append(dict(Sector=sec, Symbol=sym, Company=names.get(sym, ""), Source=res["baskets_src"].get(sec, "")))
    return pd.DataFrame(rows, columns=["Sector", "Symbol", "Company", "Source"])


def recent_member_changes(limit: int = 20) -> pd.DataFrame:
    try:
        return pd.read_csv(CONST_CHANGES_CSV).tail(limit).iloc[::-1].reset_index(drop=True)
    except Exception:
        return pd.DataFrame()


def _excel_other(w, r: dict) -> None:
    last = r["last"]
    r["table"].round(4).to_excel(w, sheet_name="OTH Summary", index=False)
    r["summary"].round(4).to_excel(w, sheet_name="OTH Detail", index=False)
    pd.DataFrame({"RS_Ratio": r["P"]["rs_ratio"].loc[last], "RS_Mom": r["P"]["rs_mom"].loc[last], "Price": r["P"]["score"].loc[last],
                  "Breadth": r["S"]["breadth"].loc[last], "Flow": r["S"]["flow"].loc[last],
                  "Context": r["ctx"].loc[last] if r["ctx"] is not None else np.nan, "Composite_PIT": r["comp_pit"].loc[last]}).round(3).to_excel(
        w, sheet_name="OTH Layers")
    r["events"].to_excel(w, sheet_name="OTH Transitions", index=False)
    r["states"].tail(26).T.to_excel(w, sheet_name="OTH State History")
    frames = [d.assign(Index=k) for k, d in r["cons"].items()]
    if frames:
        pd.concat(frames)[["Index", "Symbol", "Company", "FFMcap_Cr", "FF_Weight_%", "Source"]].round(3).to_excel(w, sheet_name="OTH Constituents", index=False)
    r["P"]["rs_ratio"].tail(52).round(2).to_excel(w, sheet_name="OTH RS History")


def save_excel(results: dict, S: dict, path: Path) -> None:
    with pd.ExcelWriter(path, engine="openpyxl") as w:
        data_status(S, results).to_excel(w, sheet_name="Data Status", index=False)
        for u, r in results.items():
            if u == "other":
                _excel_other(w, r)
                continue
            p = "NSE" if u == "nse" else "CUS"
            bt, last = r["backtest"], r["last"]
            r["summary"].round(4).to_excel(w, sheet_name="%s Summary" % p, index=False)
            pd.DataFrame({"RS_Ratio": r["P"]["rs_ratio"].loc[last], "RS_Mom": r["P"]["rs_mom"].loc[last], "Price": r["P"]["score"].loc[last],
                          "Breadth": r["S"]["breadth"].loc[last], "Flow": r["S"]["flow"].loc[last],
                          "Context": r["ctx"].loc[last] if r["ctx"] is not None else np.nan, "Composite_PIT": r["comp_pit"].loc[last]}).round(3).to_excel(
                w, sheet_name="%s Layers" % p)
            r["events"].to_excel(w, sheet_name="%s Transitions" % p, index=False)
            if u == "nse":
                sector_members_table(r, S["names"]).to_excel(w, sheet_name="NSE Constituents", index=False)
            r["intensity"].round(4).to_excel(w, sheet_name="%s Intensity" % p)
            r["states"].tail(26).T.to_excel(w, sheet_name="%s State History" % p)
            pm_rows = [dict(r["pm"][h]["metrics"]) for h in HORIZONS if r["pm"][h]["metrics"]]
            if pm_rows:
                pd.DataFrame(pm_rows).round(4).to_excel(w, sheet_name="%s Prob Model" % p, index=False)
                coef = pd.DataFrame({"%dw" % h: pd.Series(r["pm"][h]["coef"]) for h in HORIZONS})
                coef.round(4).to_excel(w, sheet_name="%s Prob Model" % p, startrow=len(pm_rows) + 3)
            cal = pd.concat([r["pm"][h]["calib"] for h in HORIZONS if len(r["pm"][h]["calib"])], ignore_index=True) if any(len(r["pm"][h]["calib"]) for h in HORIZONS) else pd.DataFrame()
            if not cal.empty:
                cal.round(4).to_excel(w, sheet_name="%s Calibration" % p, index=False)
            for key, name in (("ic", "Backtest IC"), ("state", "Backtest States"), ("precision", "State Precision"), ("event_summary", "Backtest Events"),
                              ("strategies", "Backtest Strategy"), ("by_year", "By Year"), ("by_regime", "By Regime"), ("robustness", "Robustness")):
                if len(bt[key]):
                    bt[key].round(4).to_excel(w, sheet_name="%s %s" % (p, name), index=False)
            if len(r["edge"]["series"]):
                es = r["edge"]["series"].round(4)
                es.to_excel(w, sheet_name="%s Edge Health" % p, startrow=3)
                w.sheets["%s Edge Health" % p]["A1"] = "Status: %s. %s" % (r["edge"]["status"], r["edge"]["text"])
            if len(r["baskets_now"]):
                r["baskets_now"].round(4).to_excel(w, sheet_name="%s Baskets" % p, index=False)
            if r["prior"]:
                info = r["prior"]
                pd.DataFrame({"Sector": info["scores"].index, "Score(-2..2)": info["scores"].values,
                              "Reason": [info["reasons"].get(k, "") for k in info["scores"].index]}).to_excel(w, sheet_name="%s LLM Prior" % p, index=False, startrow=3)
                w.sheets["%s LLM Prior" % p]["A1"] = "Phase: %s (confidence %.2f). %s [AI judgement; unverified; not in composite]" % (info["phase"], info["confidence"], info["rationale"])
            if r["narrative"]:
                pd.DataFrame({"Reading (AI, uses only table numbers)": r["narrative"].split("\n")}).to_excel(w, sheet_name="%s Narrative" % p, index=False)
            if len(r["forward"]):
                r["forward"].round(4).to_excel(w, sheet_name="%s Forward Test" % p, index=False)
        nt = news_table(S["news"])
        if len(nt):
            nt.to_excel(w, sheet_name="News", index=False)
        pd.DataFrame(METHODOLOGY, columns=["Item", "Description"]).to_excel(w, sheet_name="Methodology", index=False)
        glossary_frame().to_excel(w, sheet_name="Glossary", index=False)


def news_table(news: pd.DataFrame, days: int = 10) -> pd.DataFrame:
    if news is None or news.empty or "scores" not in news.columns:
        return pd.DataFrame()
    rows = []
    for r in news[news["published"] >= pd.Timestamp.now() - pd.Timedelta(days=days)].sort_values("published", ascending=False).itertuples():
        try:
            items = json.loads(r.scores) if isinstance(r.scores, str) else []
        except Exception:
            items = []
        if items:
            rows.append(dict(Published=r.published.strftime("%Y-%m-%d %H:%M"), Headline=r.title,
                             Sectors=", ".join("%s (%s%d)" % (i["sector"], "+" if i["dir"] > 0 else ("-" if i["dir"] < 0 else "~"), i["impact"]) for i in items), Link=r.link))
    return pd.DataFrame(rows)


# ─── HTML ────────────────────────────────────────────────────────────────────


def _tbl(df: pd.DataFrame, nd: int = 3, sortable: bool = False) -> str:
    df = df.copy()
    for c in ("Conviction", "Composite(0-100)"):
        if c in df.columns:
            df[c] = df[c].round(0).astype("Int64")
    return "<div style='overflow-x:auto'>%s</div>" % df.to_html(index=False, float_format=lambda x: "%.*f" % (nd, x), border=0, classes="t sortable" if sortable else "t", na_rep="", escape=True)


def universe_html(res: dict, S: dict, plotly_first: bool) -> tuple:
    figs = _figures(res)
    order = ["wheat", "wbump", "rrg", "comp", "heat", "calib", "intensity", "edge", "bt"]
    html = {}
    need_js = plotly_first
    for k in order:
        if k in figs:
            html[k] = figs[k].to_html(full_html=False, include_plotlyjs=bool(need_js), post_script=(RANKPATH_JS if k == "wbump" else None))
            need_js = False
    summ, bt, u = res["summary"], res["backtest"], res["universe"]
    reg = res["intensity"]["Regime"].dropna()
    ri = res["intensity"]["RotationIndex"].dropna()
    reg_now, ri_now = (reg.iloc[-1] if len(reg) else "n/a"), ("%.2f" % ri.iloc[-1] if len(ri) else "n/a")
    state_rows = "".join("<tr><td style='white-space:nowrap'><span style='display:inline-block;width:12px;height:12px;border-radius:50%%;background:%s;margin-right:6px'></span>"
                         "<b>%s</b></td><td>%s</td><td><i>%s</i></td></tr>" % (STATE_COLOR.get(s, "#777"), s, STATE_GUIDE[s], STATE_ACTION[s]) for s in STATE_GUIDE)
    toc = []

    def H(key, title, level=2, group=None):
        if group:
            toc.append((None, group, 0))
        toc.append((key, title, level))
        return "<h%d id='%s-%s'>%s</h%d>" % (level, u, key, title, level)
    p = ["<h1 id='%s-top'>%s</h1>" % (u, res["label"]),
         "<p>As of <b>%s</b>. Market regime: <b>%s</b>. Rotation regime: <b>%s</b> (index %s).</p>" % (res["last"].date(), res["regime_now"], reg_now, ri_now)]
    ec = {"Working": ("#E8F5E9", "#2E7D32"), "Weak": ("#FFF8E1", "#F9A825"), "Not working": ("#FDECEA", "#C62828"), "Unknown": ("#eee", "#777")}[res["edge"]["status"]]
    p.append("<div style='background:%s;border-left:5px solid %s;padding:8px 14px;margin:8px 0;font-size:13px'><b>Model edge health: %s.</b> %s "
             "<a href='#%s-edge'>Details</a></div>" % (ec[0], ec[1], res["edge"]["status"], res["edge"]["text"], u))
    first_group = True
    if res.get("narrative"):
        p.append(H("reading", "Reading (AI summary, built only from the table below)", group="Right now") +
                 "<div style='white-space:pre-wrap;background:#f7f9fc;padding:10px;border-left:4px solid #2E75B6'>%s</div>" % res["narrative"].replace("<", "&lt;"))
        first_group = False
    if res.get("prior"):
        i = res["prior"]
        p.append("<p><b>Macro/cycle prior (AI, unverified):</b> %s (confidence %.2f). %s</p>" % (i["phase"], i["confidence"], i["rationale"]))
    p += [H("state", "Current state - one row per sector", group="Right now" if first_group else None),
          _help("Each row is a sector, best overall score first. Read left to right: the <b>State</b> is the verdict, <b>Conviction</b> says how much to trust it, <b>P_4w / P_13w</b> are the model's probabilities of beating the market, "
                "and the next columns are the evidence. Positive 'Z' numbers are better than the average sector. The glossary below explains every column."),
          _tbl(summ, 2), _guide("Column glossary - what every column means", COL_GUIDE_SUMMARY, list(summ.columns)),
          "<details open><summary style='cursor:pointer;font-weight:600;font-size:13px'>The seven States</summary><table class='g'><tr><th>State</th><th>Meaning</th><th>Suggested posture</th></tr>%s</table></details>" % state_rows,
          *([H("weekly", "Week-by-week rotation"), _help(WEEKLY_HELP + weekly_examples_html(res)), "<h3>1. Heatmap of weekly ranks</h3>", html["wheat"],
             "<h3>2. Rank paths of every sector (click to fade / restore)</h3>", html["wbump"]] if "wheat" in html else []),
          H("rrg", "Rotation graph (RRG)"), state_key_html(), _help(RRG_HELP), html["rrg"],
          H("composite", "Composite rotation score"), _help(COMPOSITE_HELP), html["comp"],
          H("layers", "Layer agreement"), _help(LAYER_HELP), html["heat"]]
    if len(res["baskets_now"]):
        top = res["baskets_now"][res["baskets_now"]["Sector"].isin(summ.head(8)["Sector"])]
        p += [H("baskets", "Tradable stock baskets (top 8 sectors by composite)"), _help(BASKET_HELP), _tbl(top, 3, sortable=True), _guide("Column guide", COL_GUIDE_BASKET),
              "<p><i>The Excel sheet lists baskets for every sector.</i></p>"]
    p += [H("transitions", "Recent transitions"),
          _help("A log of the most recent times a sector moved from one box of the rotation graph to another. A move is only recorded after it held for 2 weeks (to avoid false alarms), so entries are slightly delayed on purpose."),
          _tbl(res["events"].sort_values("Date", ascending=False).head(25)), _guide("Column guide", COL_GUIDE_TRANSITIONS)]
    if u == "nse":
        nt = news_table(S["news"])
        if len(nt):
            nt2 = nt.head(25).drop(columns=["Link"])
            p += [H("news", "News (Moneycontrol, scored by the AI)"), _help(NEWS_HELP), _tbl(nt2)]
    if u == "nse" and res.get("members"):
        order_secs = [x for x in summ["Sector"] if x in res["members"]] + [x for x in res["members"] if x not in set(summ["Sector"])]
        cons_html = "".join(
            "<details style='margin:4px 0'><summary><b>%s</b> - %d stocks <span style='color:#777'>(%s)</span></summary>"
            "<p style='font-size:12px;line-height:1.6;margin:6px 0 10px 12px'>%s</p></details>"
            % (htmllib.escape(sec), len(res["members"][sec]), htmllib.escape(res["baskets_src"].get(sec, "")),
               ", ".join("<span title='%s'>%s</span>" % (htmllib.escape(S["names"].get(x, ""), quote=True), htmllib.escape(x)) for x in sorted(res["members"][sec])))
            for sec in order_secs)
        chg = recent_member_changes()
        chg_html = ("<p><b>Membership changes detected on recent runs</b> (a refresh that found members added or removed):</p>" + _tbl(chg)) if len(chg) else \
            "<p><i>No membership change has been detected since this log began.</i></p>"
        p += [H("cons", "Constituents (current members)", 2, "Members"),
              _help("The stocks inside each sector index, in the order of today's composite ranking (strongest first); hover a symbol for the company name. "
                    "The lists are re-downloaded from NSE on every run, so a reconstitution appears here automatically; if NSE cannot be reached the previous list is kept. "
                    "The bracket shows where each list came from: 'official' = NSE's own constituent file; anything else is an approximate or AI-completed basket. "
                    "These are today's members and say nothing about past membership. Company names and the full table are in the Excel sheet 'NSE Constituents'."),
              cons_html, chg_html]
    # model evidence & validation: clubbed into one collapsed block (calculations are unchanged)
    toc.append((None, "Model evidence", 0))
    toc.append(("evidence", "Model evidence & validation (hidden)", 1))
    ev = []
    if "edge" in html:
        est = pd.DataFrame([dict(Horizon="%dw" % h, **{"Recent IC": v["recent"], "Long-run IC": v["long"], "t-stat (recent)": v["t"], "Weeks scored": v["weeks"],
                                                       "Last scored week": str(v["last_scored"].date())}) for h, v in res["edge"]["stats"].items()])
        ev += [H("edge", "Edge health (recency guard)"), _help(EDGE_HELP + "<br><b>Status now: %s.</b> %s" % (res["edge"]["status"], res["edge"]["text"])),
               _tbl(est, 3), _guide("Column guide", COL_GUIDE_EDGE), html["edge"]]
    if any(len(res["pm"][h]["metrics"]) for h in HORIZONS):
        pmt = pd.DataFrame([res["pm"][h]["metrics"] for h in HORIZONS if res["pm"][h]["metrics"]])
        ev += [H("prob", "Probability model (4 and 13 weeks)"), _help(PROB_HELP), _tbl(pmt, 3), _guide("Column guide", COL_GUIDE_PROB)]
        if "calib" in html:
            ev += [html["calib"], _guide("Calibration table guide", COL_GUIDE_CALIB)]
    if "intensity" in html:
        ev += [H("intensity", "Is rotation happening at all?"), _help("<b>Right now:</b> rotation regime is <b>%s</b> (index %s on a 0-1 scale).<br>%s" % (reg_now, ri_now, INTENSITY_HELP)), html["intensity"]]
    ev += [H("forward", "Forward test (the model's live record)"), _help(FORWARD_HELP + "<br><b>Status:</b> %s" % res["forward_note"])]
    if len(res["forward"]):
        ev += [_tbl(res["forward"]), _guide("Column guide", COL_GUIDE_FWD)]
    ev += [H("backtest", "Backtest - rotation rules"), _help(BACKTEST_HELP)]
    if "bt" in html:
        ev.append(html["bt"])
    ev += [_help(plain_verdict(res), "What the tests say (plain English)"),
           H("scorecard", "Strategy scorecard"), _help(STRATEGY_HELP), _tbl(bt["strategies"]), _guide("Column guide", COL_GUIDE_STRAT),
           H("ic", "Backtest - signal rank IC"), _help(IC_HELP), _tbl(bt["ic"]), _guide("Column guide", COL_GUIDE_IC),
           _guide("What each signal is", SIGNAL_GUIDE, set(bt["ic"]["Signal"])),
           H("statefwd", "Forward relative return by state"), _help(STATE_FWD_HELP), _tbl(bt["state"]), _guide("Column guide", COL_GUIDE_STATE),
           H("precision", "State precision (did a real rotation follow?)"), _help(PRECISION_HELP), _tbl(bt["precision"]), _guide("Column guide", COL_GUIDE_PRECISION)]
    if len(bt["event_summary"]):
        ev += ["<h3>Same idea for the box-to-box changes (events)</h3>", _tbl(bt["event_summary"]), _guide("Column guide", COL_GUIDE_EVENTS)]
    ev += [H("year", "Year by year"), _help(YEAR_HELP), _tbl(bt["by_year"]), _guide("Column guide", COL_GUIDE_YEAR),
           H("regime", "By market regime"), _help(REGIME_HELP), _tbl(bt["by_regime"]), _guide("Column guide", COL_GUIDE_REGIME),
           H("robust", "Robustness (15 settings)"), _help(ROBUST_HELP), _tbl(bt["robustness"]), "<p><b>%s</b></p>" % bt["rob_note"], _guide("Column guide", COL_GUIDE_ROB)]
    ic_row = bt["ic"][(bt["ic"]["Signal"] == "Composite (PIT)") & (bt["ic"]["Horizon"] == "13w")]
    bits = ["edge health <b>%s</b>" % res["edge"]["status"], "rotation regime <b>%s</b> (%s)" % (reg_now, ri_now)]
    if len(ic_row):
        bits.append("composite 13-week rank IC <b>%+.2f</b> (t %+.1f)" % (ic_row["MeanIC"].iloc[0], ic_row["t_stat"].iloc[0]))
    m13 = res["pm"][13]["metrics"]
    if m13:
        bits.append("probability model AUC <b>%.2f</b>" % m13["AUC"])
    bits.append("forward test: %s" % res["forward_note"])
    p += ["<h2 id='%s-evidence'>Model evidence &amp; validation</h2>" % u,
          "<div class='evbar'><button class='evbtn' id='%s-evbtn' onclick=\"toggleEv('%s')\">&#9656; Show model evidence &amp; validation</button>"
          "<span class='evsum'>%s</span></div>" % (u, u, " &middot; ".join(bits)),
          "<div class='evnote'>Contains: Edge health &middot; Probability model &middot; Is rotation happening at all? &middot; Forward test &middot; Backtest &middot; Strategy scorecard &middot; Signal rank IC &middot; "
          "Forward return by state &middot; State precision &middot; Events &middot; Year by year &middot; By market regime &middot; Robustness. Hidden by default; the calculations always run.</div>",
          "<div class='evbody' id='%s-evbody' style='display:none'>%s</div>" % (u, "".join(ev))]
    EV_KEYS = {"edge", "prob", "intensity", "forward", "backtest", "scorecard", "ic", "statefwd", "precision", "year", "regime", "robust"}
    nav = ["<nav class='toc' id='%s-toc'><a class='top' href='#%s-top'>&#8593; Top of this tab</a>" % (u, u)]
    for key, title, level in toc:
        if level == 0:
            nav.append("<div class='grp'>%s</div>" % title)
        else:
            cls = " class='evlink'" if key in EV_KEYS else ""
            nav.append("<a%s href='#%s-%s'>%s</a>" % (cls, u, key, re.sub(r"\s*\(.*?\)", "", title)))
    nav.append("<div class='grp'>Elsewhere</div><a href='#data'>Data status &amp; methodology</a></nav>")
    return "".join(nav) + "<div class='main'>%s</div>" % "".join(p), True


def other_rel_figure(res: dict):
    import plotly.graph_objects as go
    t = res["table"]
    s = t[t["Type"] != "Benchmark"].dropna(subset=["RelRet_13w_%"]).sort_values("RelRet_13w_%")
    colors = {"Size & segment": "#1F4E79", "Thematic": "#2E75B6", "SME": "#E94560"}
    fig = go.Figure(go.Bar(x=s["RelRet_13w_%"], y=s["Index"], orientation="h", marker_color=[colors.get(t, "#777") for t in s["Type"]],
                           customdata=s["Type"], text=["%+.1f" % v for v in s["RelRet_13w_%"]], textposition="outside", cliponaxis=False,
                           hovertemplate="%{y} (%{customdata})<br>13-week return vs Nifty 500: %{x:+.1f}%<extra></extra>"))
    fig.update_layout(title="13-week return relative to Nifty 500 (percent; dark blue = size & segment, light blue = thematic, red = SME)",
                      height=max(450, 22 * len(s) + 100), template="plotly_white", margin=dict(l=260, r=40))
    return fig


def other_html(res: dict, S: dict, plotly_first: bool) -> tuple:
    """HTML tab for the other NSE indices: state table, rotation graph, week-by-week rotation, layer agreement,
    recent transitions, 13-week relative bars and constituent lists."""
    u, summ, tbl = "other", res["summary"], res["table"].copy()
    figs = _figures(res)
    figs["rel"] = other_rel_figure(res)
    html, need_js = {}, plotly_first
    for k in ("wheat", "wbump", "rrg", "heat", "rel"):
        if k in figs:
            figs[k].update_layout(font=dict(family=FONT_STACK, color=TEXT_COLOR))
            html[k] = figs[k].to_html(full_html=False, include_plotlyjs=bool(need_js), post_script=(RANKPATH_JS if k == "wbump" else None))
            need_js = False
    tbl["Stocks"] = tbl["Stocks"].astype("Int64")
    toc = []

    def H(key, title, group=None):
        if group:
            toc.append((None, group))
        toc.append((key, title))
        return "<h2 id='%s-%s'>%s</h2>" % (u, key, title)
    state_rows = "".join("<tr><td style='white-space:nowrap'><span style='display:inline-block;width:12px;height:12px;border-radius:50%%;background:%s;margin-right:6px'></span>"
                         "<b>%s</b></td><td>%s</td><td><i>%s</i></td></tr>" % (STATE_COLOR.get(s, "#777"), s, STATE_GUIDE[s], STATE_ACTION[s]) for s in STATE_GUIDE)
    cons_html = "".join(
        "<details style='margin:4px 0'><summary><b>%s</b> - %d stocks <span style='color:#777'>(%s)</span></summary>"
        "<p style='font-size:12px;line-height:1.6;margin:6px 0 10px 12px'>%s</p></details>"
        % (htmllib.escape(k), len(d), htmllib.escape(d["Source"].iloc[0]), htmllib.escape(", ".join(d["Symbol"]))) for k, d in res["cons"].items())
    p = ["<h1 id='%s-top'>%s</h1>" % (u, res["label"]),
         "<p>As of <b>%s</b>. Everything is measured against <b>Nifty 500 total return</b> and scored only against the other indices on this tab.</p>" % res["last"].date(),
         H("table", "Current state - one row per index", "Right now"), _help(OTHER_HELP), _tbl(tbl, 2, sortable=True),
         _guide("Column glossary - what every column means", COL_GUIDE_OTHER),
         "<details open><summary style='cursor:pointer;font-weight:600;font-size:13px'>The seven States</summary><table class='g'><tr><th>State</th><th>Meaning</th><th>Suggested posture</th></tr>%s</table></details>" % state_rows]
    if "wheat" in html:
        p += [H("weekly", "Week-by-week rotation", "Rotation"), _help(WEEKLY_HELP + weekly_examples_html(res)), "<h3>1. Heatmap of weekly ranks</h3>", html["wheat"],
              "<h3>2. Rank paths of every index (click to fade / restore)</h3>", html["wbump"]]
    p += [H("rrg", "Rotation graph (RRG)", None if "wheat" in html else "Rotation"), state_key_html(), _help(RRG_HELP), html["rrg"],
          H("layers", "Layer agreement"), _help(LAYER_HELP), html["heat"],
          H("transitions", "Recent transitions"),
          _help("A log of the most recent times an index moved from one box of the rotation graph to another. A move is only recorded after it held for 2 weeks (to avoid false alarms), so entries are slightly delayed on purpose."),
          _tbl(res["events"].sort_values("Date", ascending=False).head(25)), _guide("Column guide", COL_GUIDE_TRANSITIONS),
          H("rel", "13-week return vs Nifty 500"), _help("Each bar is how much the index beat (right) or lagged (left) Nifty 500 over the last 13 weeks."), html["rel"],
          H("cons", "Constituents (current members)", "Members"),
          _help("Current members from NSE's index API, symbols only here. Free-float weights and company names are in the Excel sheet 'OTH Constituents'. "
                "Members are today's list and say nothing about past membership. Nifty SME Emerge shows the full Emerge listing, which is not necessarily the index's exact member list."),
          cons_html]
    nav = ["<nav class='toc' id='%s-toc'><a class='top' href='#%s-top'>&#8593; Top of this tab</a>" % (u, u)]
    for item in toc:
        nav.append("<div class='grp'>%s</div>" % item[1] if item[0] is None else "<a href='#%s-%s'>%s</a>" % (u, item[0], re.sub(r"\s*\(.*?\)", "", item[1])))
    nav.append("<div class='grp'>Elsewhere</div><a href='#data'>Data status &amp; methodology</a></nav>")
    return "".join(nav) + "<div class='main'>%s</div>" % "".join(p), True


def save_html(results: dict, S: dict, path: Path) -> None:
    first, tabs, buttons = True, [], []
    for n, (u, r) in enumerate(results.items()):
        h, _ = (other_html if u == "other" else universe_html)(r, S, first)
        first = False
        tid = "tab-%s" % u
        tabs.append("<div id='%s' class='tab%s'>%s</div>" % (tid, " active" if n == 0 else "", h))
        buttons.append("<button class='tabbtn%s' data-tab='%s' onclick=\"showTab('%s')\">%s</button>" % (" active" if n == 0 else "", tid, tid, r["label"]))
    stale = ("<div style='background:#FFF3CD;border:1px solid #E0B000;padding:8px 12px;margin:8px 0'><b>Data note:</b> latest market data is %s "
             "(%d business day(s) old). Refresh before acting.</div>" % (S["last_data"].date(), S["stale_days"])) if S["stale_days"] > 1 else ""
    tabbar = "<div class='tabbar'>%s<a class='datalink' href='#data'>Data status &amp; methodology</a></div>" % "".join(buttons)
    intro = _help("This page answers three questions: <b>(1)</b> Is money rotating between sectors at all right now? <b>(2)</b> Which sectors are being rotated into or out of, and how likely are they to beat the market over the next 4 and 13 weeks? "
                  "<b>(3)</b> Can the model be trusted? (backtests, probabilities, the recency guard and a live forward record: these sit in a collapsed <b>Model evidence &amp; validation</b> block at the bottom of each tab; click its button to open it). Use the <b>tabs</b> above to switch between the official NSE sector indices, your custom sector baskets and the other NSE indices (size, thematic, SME; scored among themselves, outside the sector model, with no probabilities or backtests), "
                  "and the <b>index on the left</b> of each tab to jump to any section. Under every table and chart there is a short guide in plain language. Sectors are compared with the <b>rest of the market</b> "
                  "(Nifty 500 excluding the sector, total return). Nothing here is investment advice.", "Start here")
    tail = ["<h1 id='data' style='margin-top:40px'>Data status</h1>", _help(DATA_HELP), _tbl(data_status(S, results)),
            "<h2>Methodology &amp; limitations</h2><ul>%s</ul>" % "".join("<li><b>%s</b>: %s</li>" % m for m in METHODOLOGY)]
    css = ("*{box-sizing:border-box}body{margin:0;font-family:%s;background:#f5f5f5;color:%s}" % (FONT_STACK, TEXT_COLOR) +
           ".page{max-width:1500px;margin:0 auto;padding:0 16px 40px}"
           "table.t{border-collapse:collapse;font-size:12px;margin:8px 0;background:#fff;box-shadow:0 1px 4px rgba(0,0,0,.12)}"
           "table.t th{background:#1F4E79;color:#fff;font-weight:600;padding:5px 8px;text-align:left}"
           "table.t td{padding:3px 8px;border-bottom:1px solid #e6e9ee}table.t tbody tr:nth-child(even){background:#fafbfd}table.t tbody tr:hover{background:#eaf2fb}"
           "table.g{border-collapse:collapse;font-size:12.5px;margin:6px 0;max-width:1100px;background:#fff}table.g td,table.g th{padding:4px 10px;border-bottom:1px solid #e6e9ee;text-align:left}"
           "table.g th{background:#1F4E79;color:#fff;font-weight:600}"
           "h1,h2,h3{scroll-margin-top:80px;color:#1F4E79}h1{margin-top:14px}h2{margin-top:34px;border-bottom:2px solid #e94560;padding-bottom:4px}"
           ".tabbar{display:flex;gap:4px;align-items:flex-end;padding:12px 16px 0;background:linear-gradient(135deg,#1F4E79,#2E75B6);"
           "position:sticky;top:0;z-index:1000;box-shadow:0 2px 8px rgba(0,0,0,.3)}"
           ".tabbtn{padding:10px 22px;border:none;border-radius:6px 6px 0 0;cursor:pointer;font-size:14px;font-weight:600;color:#b0c4de;"
           "background:rgba(255,255,255,.1);transition:all .2s;font-family:inherit}"
           ".tabbtn:hover{color:#fff;background:rgba(255,255,255,.2)}"
           ".tabbtn.active{color:#fff;background:#e94560;box-shadow:0 -2px 6px rgba(233,69,96,.4)}"
           ".datalink{margin-left:auto;font-size:13px;font-weight:600;color:#fff;text-decoration:none;padding:0 6px 10px}.datalink:hover{text-decoration:underline}"
           ".tab{display:none;gap:20px;align-items:flex-start;margin-top:14px}.tab.active{display:flex}"
           ".toc{position:sticky;top:76px;width:210px;flex:none;max-height:calc(100vh - 90px);overflow-y:auto;font-size:12.5px;border-right:1px solid #d7dee8;padding-right:8px}"
           ".toc a{display:block;padding:4px 8px;color:#1F4E79;text-decoration:none;border-left:3px solid transparent;line-height:1.3}"
           ".toc a:hover{background:#eaf2fb}.toc a.on{background:#eaf2fb;border-left-color:#e94560;font-weight:600}"
           ".toc a.top{font-weight:600;margin-bottom:4px}"
           ".toc .grp{margin:12px 0 3px 8px;font-weight:700;color:#6b7280;text-transform:uppercase;font-size:10.5px;letter-spacing:.04em}"
           ".main{flex:1;min-width:0}"
           ".toc a.evlink{display:none;padding-left:18px;font-size:12px}.toc.evopen a.evlink{display:block}"
           ".evbar{display:flex;gap:14px;align-items:center;flex-wrap:wrap;margin:6px 0}"
           ".evbtn{padding:9px 18px;border:none;border-radius:6px;cursor:pointer;font-size:14px;font-weight:600;color:#fff;background:#1F4E79;font-family:inherit;box-shadow:0 1px 4px rgba(0,0,0,.25)}"
           ".evbtn:hover{background:#2E75B6}.evbtn.open{background:#e94560}"
           ".evsum{font-size:12.5px;color:#444}.evnote{font-size:12px;color:#777;margin:4px 0 10px}"
           ".evbody{border-left:4px solid #1F4E79;padding-left:16px;margin-top:10px}"
           "table.sortable th{cursor:pointer;user-select:none;white-space:nowrap}table.sortable th:hover{background:#2E75B6}"
           "table.sortable th[data-asc='1']::after{content:' \\25B2';font-size:9px}table.sortable th[data-asc='0']::after{content:' \\25BC';font-size:9px}")
    js = """
function fixPlot(el){
  // charts drawn while hidden need a resize AND a full redraw so labels are re-placed
  Plotly.Plots.resize(el);
  setTimeout(function(){Plotly.redraw(el);},120);
}
function showTab(id){
  document.querySelectorAll('.tab').forEach(function(t){t.classList.toggle('active',t.id===id);});
  document.querySelectorAll('.tabbtn').forEach(function(b){b.classList.toggle('active',b.dataset.tab===id);});
  setTimeout(function(){document.querySelectorAll('#'+id+' .js-plotly-plot').forEach(function(el){if(window.Plotly){fixPlot(el);}});},60);
}
function setEv(u,open){
  var b=document.getElementById(u+'-evbody'), btn=document.getElementById(u+'-evbtn'); if(!b){return;}
  b.style.display=open?'block':'none';
  btn.classList.toggle('open',open);
  var toc=document.getElementById(u+'-toc'); if(toc){toc.classList.toggle('evopen',open);
    var lk=toc.querySelector("a[href='#"+u+"-evidence']"); if(lk){lk.textContent=open?'Model evidence & validation (open)':'Model evidence & validation (hidden)';}}
  btn.innerHTML=open?'&#9662; Hide model evidence &amp; validation':'&#9656; Show model evidence &amp; validation';
  if(open&&window.Plotly){setTimeout(function(){b.querySelectorAll('.js-plotly-plot').forEach(function(el){fixPlot(el);});},60);}
}
function toggleEv(u){var b=document.getElementById(u+'-evbody'); setEv(u,b.style.display==='none');}
function openHash(){
  var h=location.hash.slice(1); if(!h){return;}
  var el=document.getElementById(h); if(!el){return;}
  var evb=el.closest('.evbody'); if(evb){setEv(evb.id.replace('-evbody',''),true);}
  if(h.slice(-9)==='-evidence'){setEv(h.slice(0,-9),true);}
  var tab=el.closest('.tab'); if(tab&&!tab.classList.contains('active')){showTab(tab.id);}
  setTimeout(function(){el.scrollIntoView();},120);
}
function sortTable(th){
  var t=th.closest('table'),i=th.cellIndex,asc=th.dataset.asc!=='1';
  Array.prototype.forEach.call(th.parentNode.cells,function(c){delete c.dataset.asc;});
  th.dataset.asc=asc?'1':'0';
  var tb=t.tBodies[0],rows=Array.prototype.slice.call(tb.rows);
  var num=function(s){var v=Number(s.replace(/[,%\\s]/g,''));return (s===''||isNaN(v))?null:v;};
  rows.sort(function(a,b){
    var x=a.cells[i].textContent.trim(),y=b.cells[i].textContent.trim();
    if(x===''&&y==='') return 0;
    if(x==='') return 1;
    if(y==='') return -1;
    var nx=num(x),ny=num(y);
    var r=(nx!==null&&ny!==null)?nx-ny:x.localeCompare(y);
    return asc?r:-r;
  });
  rows.forEach(function(r){tb.appendChild(r);});
}
function initInteractive(){
  document.querySelectorAll('table.sortable th').forEach(function(th){th.addEventListener('click',function(){sortTable(th);});});
}
window.addEventListener('hashchange',openHash);
window.addEventListener('load',function(){
  initInteractive();
  openHash();
  var obs=new IntersectionObserver(function(es){es.forEach(function(e){if(!e.isIntersecting){return;}
    var tab=e.target.closest('.tab'); if(!tab){return;}
    tab.querySelectorAll('.toc a').forEach(function(a){a.classList.toggle('on',a.getAttribute('href')==='#'+e.target.id);});});},
    {rootMargin:'-80px 0px -75% 0px'});
  document.querySelectorAll('.main h2[id]').forEach(function(h){obs.observe(h);});
});
"""
    Path(path).write_text("<html><head><meta charset='utf-8'><title>Sector Rotation</title><style>%s</style></head><body>"
                          "%s<div class='page'><h1>Sector Rotation</h1>%s%s%s%s</div><script>%s</script></body></html>"
                          % (css, tabbar, stale, intro, "".join(tabs), "".join(tail), js))


# ─── Console report ──────────────────────────────────────────────────────────


def _plain(txt: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", txt.replace("</li>", "\n"))).strip()


def print_report(res: dict) -> None:
    s = res["summary"]
    ri, reg = res["intensity"]["RotationIndex"].dropna(), res["intensity"]["Regime"].dropna()
    print("\n=== %s | as of %s | market: %s | rotation: %s (%.2f) ===" % (res["label"], res["last"].date(), res["regime_now"],
                                                                      reg.iloc[-1] if len(reg) else "n/a", ri.iloc[-1] if len(ri) else np.nan))
    print("%-28s %-24s %5s %5s %5s %7s %7s %7s %7s  %s" % ("Sector", "State", "Conv", "P4w", "P13w", "Comp", "Brdth", "Flow", "Ctx", "Layers"))
    f = lambda v: "    n/a" if pd.isna(v) else "%7.2f" % v   # noqa: E731
    for _, r in s.iterrows():
        print("%-28s %-24s %5s %5s %5s %7.0f %s %s %s  %s" % (
            r["Sector"][:28], r["State"], "n/a" if pd.isna(r["Conviction"]) else "%.0f" % r["Conviction"],
            "n/a" if pd.isna(r["P_4w"]) else "%.2f" % r["P_4w"], "n/a" if pd.isna(r["P_13w"]) else "%.2f" % r["P_13w"],
            r["Composite(0-100)"], f(r["BreadthZ"]), f(r["FlowZ"]), f(r["ContextZ"]), r["Layers"]))
    print("\nRecency guard: %s. %s" % (res["edge"]["status"], res["edge"]["text"]))
    print("\nWhat the tests say:")
    for item in _verdict_items(res):
        print("  - " + _plain(item))
    st = res["backtest"]["strategies"]
    print("\n" + st[["Strategy", "AnnReturn", "Benchmark", "Excess_vs_Bench", "Perm_p", "Bootstrap_p_excess"]].round(3).to_string(index=False))
    if res.get("narrative"):
        print("\nReading (AI):\n" + res["narrative"])


# ─── Self-tests ──────────────────────────────────────────────────────────────


def run_selftests(S: dict, args) -> bool:
    results = []

    def check(name, ok, detail=""):
        results.append(ok)
        print("  [%s] %s %s" % ("PASS" if ok else "FAIL", name, detail))
    print("\nSelf-tests")
    a = pd.DataFrame({"x": [1.0, 2.0], "y": [3.0, 4.0]})
    b = pd.DataFrame({"x": [3.0, 2.0]})
    m = wmean({"a": a, "b": b}, {"a": 0.5, "b": 0.5})
    check("wmean keeps columns missing from one layer", m is not None and m["y"].notna().all() and abs(m["y"].iloc[0] - 3.0) < 1e-9)
    dts = pd.date_range("2024-01-01", periods=30, freq="15D")
    rows = [(n, d) for n in ["Banks", "- 3M INDIA LTD", "Sub-category under Utilities", "Utilities3"] for d in dts] + \
           [("Retired", d) for d in pd.date_range("2010-01-01", periods=30, freq="15D")]
    junk = pd.DataFrame(rows, columns=["Sector", "Report_Date"])
    junk["Net_Cr"] = 1.0
    cl = clean_fpi(junk)
    check("FPI cleaning drops footnote rows and retired categories", set(cl["Sector"]) == {"Banks", "Utilities"}, str(sorted(set(cl["Sector"]))))
    check("group cap picks at most 2 per group", list(_pick(np.array([0, 1, 2, 3]), np.array(["a", "a", "a", "b"], dtype=object), 3, 2)) == [0, 1, 3])
    rng = np.random.default_rng(1)
    X = rng.normal(size=(2000, 3))
    y = (X[:, 0] + 0.5 * rng.normal(size=2000) > 0).astype(float)
    w = logistic_fit(X, y)
    check("logistic model recovers a planted signal", auc_score(y, logistic_predict(X, w)) > 0.85)
    full = run_universe("nse", S, args, log=lambda *a, **k: None, light=True)
    same = (full["comp_pit"] - full["P"]["score"]).abs().max().max()
    check("composite is the price-led score (LAYER_W)", set(LAYER_W) == {"price"} and (pd.isna(same) or same < 1e-9))
    idx_t = pd.date_range("2020-01-03", periods=120, freq="W-FRI")
    rr = np.random.default_rng(3).normal(size=(120, 12))
    good = pd.DataFrame(rr, index=idx_t)
    eh = edge_health(good, {4: good + 0.5 * np.random.default_rng(4).normal(size=(120, 12)), 13: good})
    bad = edge_health(good, {4: -good, 13: -good})
    check("recency guard separates a working signal from a broken one", eh["status"] == "Working" and bad["status"] == "Not working", "%s / %s" % (eh["status"], bad["status"]))
    fb = breadth_filtered(pd.DataFrame([[1.0, 2.0]]), pd.DataFrame([[-1.0, 1.0]]))
    check("breadth filter demotes only breadth-negative sectors", fb.iloc[0, 0] < -5 and fb.iloc[0, 1] == 2.0)
    import tempfile
    global CONST_CHANGES_CSV
    keep, CONST_CHANGES_CSV = CONST_CHANGES_CSV, Path(tempfile.mkdtemp()) / "chg.csv"
    try:
        _log_member_changes("TESTIDX", ["A", "B", "C"], ["A", "B", "D"], log=lambda *x, **k: None)
        _log_member_changes("SAMEIDX", ["A", "B"], ["B", "A"], log=lambda *x, **k: None)
        ch = recent_member_changes()
    finally:
        CONST_CHANGES_CSV = keep
    check("membership change is logged only when a refreshed list differs", len(ch) == 1 and ch["Added"].iloc[0] == "D" and ch["Removed"].iloc[0] == "C")
    fridays = [d for d in full["comp_pit"].index if d.weekday() == 4]
    T = fridays[-40]
    cut = run_universe("nse", S, args, log=lambda *a, **k: None, end=T, light=True)
    worst = {}
    for key, fa, fb in (("price", full["P"]["score"], cut["P"]["score"]), ("breadth", full["S"]["breadth"], cut["S"]["breadth"]),
                        ("flow", full["S"]["flow"], cut["S"]["flow"]), ("context", full["ctx"], cut["ctx"]), ("composite", full["comp_pit"], cut["comp_pit"])):
        if fa is None or fb is None:
            continue
        idx = fb.index[fb.index <= T][-30:]
        d = (fa.reindex(index=idx, columns=fb.columns) - fb.loc[idx]).abs()
        both_nan = fa.reindex(index=idx, columns=fb.columns).isna() == fb.loc[idx].isna()
        worst[key] = (float(np.nanmax(d.to_numpy())) if d.notna().any().any() else 0.0, bool(both_nan.all().all()))
    ok = all(v[0] < 1e-9 and v[1] for v in worst.values())
    check("point-in-time: features computed with data cut at %s match the full run" % T.date(), ok,
          "max diff %s" % {k: "%.1e" % v[0] for k, v in worst.items()})
    print("Self-tests: %s" % ("ALL PASSED" if all(results) else "SOME FAILED"))
    return all(results)


# ─── CLI ─────────────────────────────────────────────────────────────────────


def run_all(args) -> dict:
    S = build_shared(args)
    universes = {"both": ["nse", "custom"], "all": ["nse", "custom", "other"]}.get(args.universe, [args.universe])
    results = {u: (run_other(S, args) if u == "other" else run_universe(u, S, args)) for u in universes}
    OUTPUT_DIR.mkdir(exist_ok=True)
    xlsx, html = OUTPUT_DIR / (args.output + ".xlsx"), OUTPUT_DIR / (args.output + ".html")
    save_excel(results, S, xlsx)
    save_html(results, S, html)
    for r in results.values():
        if r["universe"] != "other":
            print_report(r)
    print("\nFiles:\n  %s\n  %s" % (xlsx, html))
    return results


def main() -> None:
    ap = argparse.ArgumentParser(description="Layered, probabilistic sector-rotation detector (standalone).")
    ap.add_argument("--universe", choices=["nse", "custom", "other", "both", "all"], default="all",
                    help="nse | custom | other (size/thematic/SME indices) | both = nse+custom | all = nse+custom+other (default)")
    ap.add_argument("--start", default=DEFAULT_START, help="history start YYYY-MM-DD (default %s)" % DEFAULT_START)
    ap.add_argument("--benchmark", choices=["exsector", "nifty500"], default="exsector",
                    help="exsector = rest of the market excluding the sector (default); nifty500 = whole index")
    ap.add_argument("--offline", action="store_true", help="use cached data only")
    ap.add_argument("--no-llm", action="store_true", help="disable LLM baskets / macro prior / news scoring / narrative")
    ap.add_argument("--no-earnings", action="store_true", help="skip the Tickertape earnings download")
    ap.add_argument("--selftest", action="store_true", help="run the point-in-time and unit self-tests, then exit")
    ap.add_argument("-o", "--output", default="sector_rotation", help="output file prefix inside Output/ (one xlsx + one html)")
    a = ap.parse_args()
    if a.selftest:
        S = build_shared(a)
        raise SystemExit(0 if run_selftests(S, a) else 1)
    run_all(a)


if __name__ == "__main__":
    main()
