"""
Bulk & Block Deals Scraper (NSE + BSE)
=======================================


SUMMARY
-------
Two modes over the same four feeds (NSE bulk, NSE block, BSE bulk, BSE block):

* DAILY (default) — latest trading session only. Applies two independent
  filters, writes eight Excel sheets, emails the report. This is what
  ``run_all.py`` drives and its behaviour is unchanged.
* RANGE (``--from``/``--to``) — arbitrary historical window. Applies the
  same superstar-name and stock-watchlist filters as the daily run. No email.

Both modes also add one ``insider_trades`` sheet (see INSIDER TRADES below).

Each mode uses a different set of exchange endpoints, and both sets are kept
deliberately: if one is deprecated or blocked, the other still works.

WORKFLOW (daily)
----------------
1. Fetch NSE bulk + block deals from the single-day snapshot endpoint.
   Verified complete — a row-for-row compare against NSE's own CSV archive
   for the same session matched 123/123 with zero rows missing either way.
2. Fetch BSE bulk + block deals.
   Primary: the legacy per-deal-type JSON APIs (BulkDeal_Beta/BlockDeal_Beta).
   Fallback: the range API pinned to a single day. Both are live; the two
   were verified to return identical rows for the same session (87 = 87).
3. Normalise both feeds onto one column schema per exchange.
4. Filter the same four feeds two ways:
   a. by the superstar client names from investor_registry.py (who traded?)
   b. by the hardcoded STOCK_WATCHLIST of scrips (what was traded?)
   Either filter matching nothing yields a one-row "Status" sheet, so "no
   deals today" is never confused with "the fetch failed".
5. Save all deals to Excel with separate sheets:
   nse_bulk, nse_block, bse_bulk, bse_block and the four watchlist_* views.
6. Generate styled HTML email preview table.
7. Send email with Excel attachment via SMTP.

WORKFLOW (range)
----------------
1. BSE — one call per deal type against the range API. No row cap: a
   101-day window returned 5,009 bulk rows across all 73 trading days, and
   per-day counts reconciled exactly against single-day queries.
2. NSE — the CSV form of the historical endpoint. The JSON form of the same
   endpoint is NEVER used: it silently caps at 70 rows and returns only the
   first day of any range.
3. The NSE archive is published with a delay, so on a trading day the
   snapshot can hold deals the archive does not carry yet. When the window
   includes today the snapshot rows are merged in and de-duplicated. The two
   sources were verified to agree exactly wherever they overlap.
4. Every fetch is checked for short coverage — if the newest row returned is
   older than the date requested, a warning is printed rather than the gap
   passing unnoticed.

HOW TO RUN A MULTI-DAY PULL
---------------------------
Step 1. Pick the window. Dates are DD-MM-YYYY and both ends are inclusive.
Step 2. Run, from the project root:

            .venv/bin/python BulkBlock.py --from 01-06-2026 --to 11-09-2026

        Add ``--out <path.xlsx>`` to control the filename, otherwise it
        defaults to ``BULK_BLOCK_Range_<from>_<to>.xlsx`` in the cwd.
Step 3. Watch the console. Each feed prints its row count, its date span and
        its distinct-day count. A ``WARNING: coverage ends <date>`` line
        means the exchange has not published the tail of your window yet.
        Re-run later to fill it.
Step 4. Open the workbook. Four sheets — nse_bulk, nse_block, bse_bulk,
        bse_block — filtered by superstar client names (same as daily mode);
        then four ``watchlist_*`` sheets carrying only STOCK_WATCHLIST scrips
        over that same window.

Notes:
  * No email is sent in range mode, and the daily workbook is never touched.
  * Long windows are one HTTP call per feed; be considerate re-running them.
  * Omitting both ``--from`` and ``--to`` runs the normal daily job.

INSIDER TRADES (separate section, ``insider_trades`` sheet)
-----------------------------------------------------------
One sheet, ``Insider Trades`` in run_all, holding insider/large-holder trades
filed with NSE that concern (a) an HNI in investor_registry.py or (b) a company
you own (portfolio holdings, matched on ISIN then NSE symbol). A ``Tag`` column
reads HNI, OWNED or HNI+OWNED and ``Match`` says why. Window: filings broadcast
in the last 30 days (daily) or the --from/--to range. Sources, all free NSE
endpoints reached through exchange_http:

* PIT Form C (Reg 7(2)/7(3)) — /api/corporates-pit-gg lists filings; each
  filing's XBRL carries the trades (person, category, buy/sell, mode, qty,
  value, holdings before/after). The older /api/corporates-pit froze on
  02-May-2026. Parsed filings are cached in .cache/insider/pit_rows.json (first
  30-day run downloads ~800 files in about a minute; later runs only new ones).
* SAST Reg 29 — /api/corporate-sast-reg29, flat rows. This is where tracked
  HNIs holding 5%+ show up; most are NOT insiders, so Form C rarely names them.

Rules worth knowing:
* HNI match is a canonical-name match (case, spacing, punctuation and
  LTD/LIMITED, PVT/PRIVATE suffix spelling ignored; see _canonical_name) — the
  same rule as the bulk/block superstar filter. A 1-2 word personal name is
  flagged "common name - verify identity": the exchange cannot tell two people
  of the same name apart.
* Re-filed trades (same person, qty and rupee value in two filings, or the same
  trade under Reg 7(2) and 7(3)) are kept once. A revision replaces the earlier
  row only when exactly one row matches on ISIN, person and quantity; otherwise
  both stay and the revision shows its Revision Note.
* ``Held After %`` is filled for Reg 29 only. Form C percentages are not used
  because filers mix fractions and percentages; ``% of Prior Holding`` is
  computed from share counts instead.
* "Buy" includes ESOP, gifts and inter-se transfers; read ``Mode``. Pledge,
  Pledge Revoke and Pledge Invoke are separate Actions.
* Holdings with no NSE symbol match Form C by ISIN only and cannot match Reg 29
  rows; they, and BSE-only names NSE never sees, are listed in a NOTE row.
* The fetch never raises: a failure gives a one-row Status sheet and leaves the
  bulk/block sheets untouched.

DATA SOURCES
------------
Daily:
- NSE snapshot   — /api/snapshot-capital-market-largedeal
- BSE bulk       — https://api.bseindia.com/BseIndiaAPI/api/BulkDeal_Beta/w
- BSE block      — https://api.bseindia.com/BseIndiaAPI/api/BlockDeal_Beta/w
Range:
- NSE historical — /api/historicalOR/bulk-block-short-deals?...&csv=true
- BSE range      — https://api.bseindia.com/BseIndiaAPI/api/BulkblockDeal/w
                   (?fromdt=&todt=&type=1|2&scripcode=, dates DD/MM/YYYY)
Insider (both modes):
- NSE PIT list   — /api/corporates-pit-gg?index=equities|sme&from_date=&to_date=
                   (DD-MM-YYYY) + one XBRL file per filing (xmlFileName)
- NSE SAST 29    — /api/corporate-sast-reg29?index=equities|sme&from_date=&to_date=

OUTPUT
------
- Daily: BULK_BLOCK_Deals_<timestamp>.xlsx — 9 sheets: nse_bulk, nse_block,
  bse_bulk, bse_block (investor filter) + watchlist_nse_bulk,
  watchlist_nse_block, watchlist_bse_bulk, watchlist_bse_block (scrip filter)
  + insider_trades, plus an HTML email with styled deal tables.
- Range: BULK_BLOCK_Range_<from>_<to>.xlsx — 9 sheets: nse_bulk, nse_block,
  bse_bulk, bse_block (raw, unfiltered) + the four watchlist_* scrip views
  + insider_trades for the same window.

USAGE
-----
Individual run:
    python3 BulkBlock.py                               # daily, Excel + email
    python3 BulkBlock.py --dry-run                     # daily, preview only
    python3 BulkBlock.py --from 01-06-2026 --to 11-09-2026   # range dump

Group run (via run_all.py):
    Scenario 1 (bulk_block) — deal scraping only; no email.
    Skip with: python3 run_all.py --skip bulk_block

EXCHANGE SESSIONS (shared module, Dec 2026)
-------------------------------------------
BSE's api.bseindia.com sits behind Akamai bot protection that refuses cold
requests with an "Access Denied" 403. All BSE and NSE session handling now
lives in exchange_http.py, shared with ipo_listing_gainers.py and
custom_sector_index.py so one fix covers every caller:

* BSE: BSEScraper._bse_get() delegates to exchange_http.get_bse_client(), which
  warms a session on the BSE deals page, sends browser-accurate Sec-Fetch-*
  CORS headers, and on any failure (non-200, HTML body, timeout) discards the
  session and retries on a fresh one, raising ExchangeFetchError with the HTTP
  status and body start if every retry fails.
* NSE: BSEScraper._nse_session() builds its cookie-warmed session with
  exchange_http.new_nse_session() against the report page below. The NSE
  behaviour (warm-up URL, cookie reset on 401/403, 429 back-off) is unchanged.
* NSE FALLBACK (3 Dec 2026): when the NSE website firewall refuses the API
  route (nseindia.com answered 301 -> nseindia.in -> 403 "Access Denied"),
  nse_deals_window() also reads NSE's published daily files
  (nsearchives.nseindia.com/content/equities/bulk.csv and block.csv: plain
  files, no cookies, latest trading day only). Used only when the archive or the
  live snapshot returned nothing; overlaps are removed by de-duplication. It
  cannot backfill older days — a wider window still reports its coverage gap.

DEPENDENCIES
------------
requests, pandas, openpyxl, smtplib, exchange_http (this repo); the insider
sheet also reads investor_registry and portfolio.holdings_loader (this repo)
"""

import os
import io
import re
import sys
import json
import time
import argparse
import traceback
import smtplib
import xml.etree.ElementTree as ET
from email.mime.multipart import MIMEMultipart
from email.mime.base import MIMEBase
from email.mime.text import MIMEText
from email import encoders
import requests
import pandas as pd
from datetime import datetime, timedelta

from exchange_http import CURRENT_UA, get_bse_client, new_nse_session


# ─── Endpoints ─────────────────────────────────────────────────────────────
# Two independent sets per exchange, kept on purpose: the single-day pair and
# the range pair are separate services, so a deprecation on one side leaves a
# working path on the other.
BSE_DAY_API = {
    "bulk": "https://api.bseindia.com/BseIndiaAPI/api/BulkDeal_Beta/w",
    "block": "https://api.bseindia.com/BseIndiaAPI/api/BlockDeal_Beta/w",
}
BSE_RANGE_API = "https://api.bseindia.com/BseIndiaAPI/api/BulkblockDeal/w"
BSE_RANGE_TYPE = {"bulk": "1", "block": "2"}

NSE_SNAPSHOT_API = "https://www.nseindia.com/api/snapshot-capital-market-largedeal"
NSE_RANGE_API = "https://www.nseindia.com/api/historicalOR/bulk-block-short-deals"
# The root of nseindia.com answers 403 to a cold client; this report page does
# not, and hands back the cookies the API calls need.
NSE_WARMUP_URL = "https://www.nseindia.com/report-detail/display-bulk-and-block-deals"


# ─── Column schemas ────────────────────────────────────────────────────────
# Both BSE endpoints are folded onto one schema. They differ in exactly one
# header — the day API spells it "ScripName", the range API "scripname" — and
# that difference alone is enough to break the downstream filters.
BSE_COL_MAP = {
    "DEAL_DATE": "Deal Date",
    "SCRIP_CODE": "Scrip Code",
    "ScripName": "Scrip Name",
    "scripname": "Scrip Name",
    "CLIENT_NAME": "Client Name",
    "TRANSACTION_TYPE": "Buy/Sell",
    "QUANTITY": "Quantity",
    "PRICE": "Price",
}

# NSE's CSV export is folded onto the snapshot's field names so the two can be
# concatenated and filtered by the same code.
NSE_CSV_COL_MAP = {
    "Date": "date",
    "Symbol": "symbol",
    "Security Name": "name",
    "Client Name": "clientName",
    "Buy / Sell": "buySell",
    "Buy/Sell": "buySell",      # the daily bulk.csv/block.csv spell it without spaces
    "Quantity Traded": "qty",
    "Trade Price / Wght. Avg. Price": "watp",
    "Remarks": "remarks",
}

# NSE also publishes the LATEST session's deals as plain files on its archive
# server. They need no cookies and are not behind the website firewall that
# started answering 403 "Access Denied" (after a 301 to nseindia.in) on 3 Dec
# 2026, so they are the fallback when the API route above is refused.
NSE_DAILY_FILES = {
    "bulk_deals": "https://nsearchives.nseindia.com/content/equities/bulk.csv",
    "block_deals": "https://nsearchives.nseindia.com/content/equities/block.csv",
}


def _bse_normalise(df):
    """Put either BSE endpoint's frame onto the shared column schema."""
    df = df.rename(columns=BSE_COL_MAP)
    return df.drop(columns=["SENDTOWEBSITE"], errors="ignore")


def _parse_deal_dates(series):
    """Parse a deal-date column without knowing which endpoint produced it.

    The four feeds use four different formats: '04 Sep 2026' (BSE range),
    '10/09/2026' (BSE day), '10-Sep-2026' (NSE snapshot) and '03-AUG-2026'
    (NSE CSV).
    """
    s = series.astype(str).str.strip()
    for fmt in ("%d %b %Y", "%d/%m/%Y", "%d-%b-%Y", "%d-%m-%Y"):
        out = pd.to_datetime(s, format=fmt, errors="coerce")
        if out.notna().any():
            return out
    return pd.to_datetime(s, errors="coerce", dayfirst=True)


def _report_coverage(df, date_col, label, to_date=None):
    """Print what a fetch actually covered, and shout if it falls short.

    Silent short coverage is the specific failure mode these feeds exhibit —
    NSE's block archive trails live by several sessions — so the gap is
    surfaced rather than left for the reader to notice.
    """
    if df is None or df.empty:
        print(f"  {label}: no rows")
        return
    dates = _parse_deal_dates(df[date_col]).dropna()
    if dates.empty:
        print(f"  {label}: {len(df)} rows (dates unparseable)")
        return
    print(f"  {label}: {len(df)} rows, {dates.dt.date.nunique()} day(s), "
          f"{dates.min().date()} .. {dates.max().date()}")
    if to_date is not None and dates.max().date() < to_date.date():
        print(f"  WARNING: coverage ends {dates.max().date()}, requested "
              f"through {to_date.date()} — the exchange has not published "
              f"the tail of this window yet.")


def _dedupe_deals(df):
    """Drop rows duplicated across the NSE archive and snapshot feeds."""
    key = pd.DataFrame({
        "d": _parse_deal_dates(df["date"]).dt.date.astype(str),
        "s": df["symbol"].map(_normalise_name),
        "c": df["clientName"].map(_normalise_name),
        "b": df["buySell"].map(_normalise_name),
        "q": pd.to_numeric(df["qty"], errors="coerce"),
        "p": pd.to_numeric(df["watp"], errors="coerce").round(2),
    })
    return df[~key.duplicated()].reset_index(drop=True)


def _date_range(df):
    """Span of deal dates in `df`, rendered for a status message."""
    if df is None or df.empty:
        return None
    for c in df.columns:
        if 'date' in str(c).lower():
            try:
                vals = {str(v).strip() for v in df[c].dropna() if str(v).strip()}
            except Exception:
                return None
            if not vals:
                return None
            ordered = sorted(vals, key=lambda v: (
                _parse_deal_dates(pd.Series([v])).iloc[0], v))
            return ordered[0] if len(ordered) == 1 else f"{ordered[0]} to {ordered[-1]}"
    return None


# ─── Name matching ─────────────────────────────────────────────────────────
def _normalise_name(value):
    """Collapse a client name to a comparable form: upper case, single spaces.

    Both exchanges emit names with inconsistent internal whitespace — BSE
    returned 'SANDEEP  SINGH' where the watchlist carries 'SANDEEP SINGH', and
    62 distinct NSE names have doubled spaces. An exact compare drops those
    deals silently, which is the failure this function exists to prevent.
    """
    return re.sub(r"\s+", " ", str(value)).strip().upper()


_CANON_WORDS = {"LIMITED": "LTD", "PRIVATE": "PVT", "COMPANY": "CO",
                "CORPORATION": "CORP"}


def _canonical_name(value):
    """Collapse a client name to its FORMAT-INDEPENDENT identity.

    Upper-case, '&' read as AND, every run of punctuation/space as one space,
    and the corporate suffixes LIMITED/PRIVATE/COMPANY/CORPORATION shortened to
    LTD/PVT/CO/CORP. So 'KEDIA SECURITIES PRIVATE LTD' equals 'Kedia Securities
    Private Limited', and the exchange's 'GOLDMAN SACHS (SINGAPORE) PTE - ODI'
    equals the registry's 'GOLDMAN SACHS (SINGAPORE) PTE.- ODI'. An exact
    compare silently dropped those deals — 219 over Jan 2025 - Dec 2026.

    Deliberately NOT collapsed: PRIVATE vs LIMITED-only names stay apart
    ('XYZ PVT LTD' != 'XYZ LTD'), word order, and every other word, so two
    genuinely different entities are never merged.
    """
    text = re.sub(r"[^A-Z0-9]+", " ", str(value).upper().replace("&", " AND "))
    return " ".join(_CANON_WORDS.get(t, t) for t in text.split())


def _match_clients(df, column, names):
    """Rows of `df` whose `column` names one of `names`, ignoring case, spacing,
    punctuation and LTD/LIMITED-style suffix spelling (see _canonical_name).

    Shared by both exchanges and both run modes so the matching rule can never
    drift between them.
    """
    if df is None or df.empty or column not in df.columns:
        return pd.DataFrame()
    wanted = {_canonical_name(n) for n in names}
    return df[df[column].map(_canonical_name).isin(wanted)]


# ─── Stock watchlist ───────────────────────────────────────────────────────
# Mirror image of the superstar-investor filter in BSEScraper.run(): that one
# asks "did these people trade anything?", this one asks "did anyone trade
# these scrips?". Every NSE/BSE bulk and block deal is checked against the
# list below and reported regardless of who the counterparty was.
#
# Tuple layout: (NSE symbol, BSE scrip code, BSE scrip id, company name)
#   - NSE symbol  is None for scrips listed only on BSE.
#   - BSE code/id are None for scrips listed only on NSE (mostly SME) and for
#     BSE Ltd itself, which is not traded on its own exchange.
#   - BSE deals are matched on the numeric scrip CODE, because the BSE feed's
#     "Scrip Name" column carries a short scrip id ("GLAND", "TATATECH"), not
#     the company name. The scrip id is kept as a secondary key for the HTML
#     fallback path, whose columns differ from the JSON API's.
#
# Resolved against the NSE EQUITY_L + SME_EQUITY_L and the BSE ListofScripData
# masters via ISIN, so the symbols/codes are exchange-authoritative rather than
# hand-typed. Re-verify against those masters if you edit this list: a wrong
# symbol fails silently as "no deals".
STOCK_WATCHLIST = [
    ('ADANIPOWER', 533096,  'ADANIPOWER', 'Adani Power Limited'),
    ('ABSLAMC',    543374,  'ABSLAMC',    'Aditya Birla Sun Life AMC Limited'),
    ('AEROFLEX',   543972,  'AEROFLEX',   'Aeroflex Industries Limited'),
    ('AERON',      None,    None,         'Aeron Composite Limited'),
    ('AIMTRON',    None,    None,         'Aimtron Electronics Limited'),
    ('ALLETEC',    None,    None,         'All E Technologies Limited'),
    ('ANAWIL',     None,    None,         'Anawil Wire and Engineering Limited'),
    ('ARDEE',      544860,  'ARDEE',      'Ardee Industries Limited'),
    ('AUGMONT',    544888,  'AUGMONT',    'Augmont Enterprises Limited'),
    ('AURIONPRO',  532668,  'AURIONPRO',  'Aurionpro Solutions Limited'),
    ('AWFIS',      544181,  'AWFIS',      'Awfis Space Solutions Limited'),
    ('BAJEL',      544042,  'BAJEL',      'Bajel Projects Limited'),
    ('BLEL',       544870,  'BLEL',       'Behari Lal Engineering Limited'),
    ('BHADORA',    None,    None,         'Bhadora Industries Limited'),
    ('BDL',        541143,  'BDL',        'Bharat Dynamics Limited'),
    ('BLS',        540073,  'BLS',        'BLS International Services Limited'),
    ('BSE',        None,    None,         'BSE Limited'),
    (None,         544343,  'CNINFOTECH', 'Capitalnumbers Infotech Ltd'),
    ('CHANDAN',    None,    None,         'Chandan Healthcare Limited'),
    ('CMRGREEN',   544777,  'CMRGREEN',   'CMR Green Technologies Limited'),
    ('CREDITACC',  541770,  'CREDITACC',  'CreditAccess Grameen Limited'),
    ('DANISH',     None,    None,         'Danish Power Limited'),
    ('DEEPINDS',   543288,  'DEEPINDS',   'Deep Industries Limited'),
    ('EIMCOELECO', 523708,  'EIMCOELECO', 'Eimco Elecon (India) Limited'),
    ('EMMIL',      None,    None,         'Energy Mission Machineries (India) Limited'),
    ('EXCELSOFT',  544617,  'EXCELSOFT',  'Excelsoft Technologies Limited'),
    ('EXICOM',     544133,  'EXICOM',     'Exicom Tele-Systems Limited'),
    ('FINBUD',     None,    None,         'Finbud Financial Services Limited'),
    ('FUSION',     543652,  'FUSION',     'Fusion Finance Limited'),
    ('GAUDIUMIVF', 544709,  'GAUDIUMIVF', 'Gaudium IVF and Women Health Limited'),
    ('GLASSWLSYS', None,    None,         'Glass Wall System (I) Limited'),
    ('GSFC',       500690,  'GSFC',       'Gujarat State Fertilizers & Chemicals Limited'),
    ('HARIOMPIPE', 543517,  'HARIOMPIPE', 'Hariom Pipe Industries Limited'),
    ('HAVELLS',    517354,  'HAVELLS',    'Havells India Limited'),
    ('HITECH',     543411,  'HITECH',     'Hi-Tech Pipes Limited'),
    ('HINDCOPPER', 513599,  'HINDCOPPER', 'Hindustan Copper Limited'),
    ('HPL',        540136,  'HPL',        'HPL Electric & Power Limited'),
    ('IOC',        530965,  'IOC',        'Indian Oil Corporation Limited'),
    ('INA',        543620,  'INA',        'Insolation Energy Limited'),
    ('ITCHOTELS',  544325,  'ITCHOTELS',  'ITC Hotels Limited'),
    ('ITC',        500875,  'ITC',        'ITC Limited'),
    ('JSFB',       544118,  'JSFB',       'Jana Small Finance Bank Limited'),
    ('JASH',       544402,  'JASH',       'Jash Engineering Limited'),
    ('JAYBEE',     None,    None,         'Jay Bee Laminations Limited'),
    ('JLHL',       543980,  'JLHL',       'Jupiter Life Line Hospitals Limited'),
    ('KARURVYSYA', 590003,  'KARURVYSYA', 'Karur Vysya Bank Limited'),
    ('KEI',        517569,  'KEI',        'KEI Industries Limited'),
    ('KPIGREEN',   542323,  'KPIGREEN',   'KPI Green Energy Limited'),
    (None,         544554,  'KVSCASTING', 'KVS Castings Ltd'),
    ('LALITHAA',   544879,  'LALITHAA',   'Lalithaa Jewellery Mart Limited'),
    ('LAXMIDENTL', 544339,  'LAXMIDENTL', 'Laxmi Dental Limited'),
    ('LAXMIINDIA', 544465,  'LAXMIINDIA', 'Laxmi India Finance Limited'),
    ('LCCPROJECT', None,    None,         'LCC Projects Limited'),
    ('M&M',        500520,  'M&M',        'Mahindra & Mahindra Limited'),
    ('MOLDTKPAC',  533080,  'MOLDTKPAC',  'Mold-Tek Packaging Limited'),
    ('MPIMANIPAL', None,    None,         'Manipal Technologies Limited'),
    ('MSPL',       532650,  'MSPL',       'MSP Steel & Power Limited'),
    ('NEWJAISA',   None,    None,         'Newjaisa Technologies Limited'),
    ('NORTHARC',   544260,  'NORTHARC',   'Northern Arc Capital Limited'),
    ('OMAXE',      532880,  'OMAXE',      'Omaxe Limited'),
    ('PSFL',       None,    None,         'Paramount Speciality Forgings Limited'),
    ('PGEL',       533581,  'PGEL',       'PG Electroplast Limited'),
    ('PHYCHEM',    None,    None,         'Phychem Technologies Limited'),
    ('PRAJIND',    522205,  'PRAJIND',    'Praj Industries Limited'),
    ('PPL',        542684,  'PPL',        'Prakash Pipes Limited'),
    ('PRAMODINI',  None,    None,         'Pramodini Medicare Limited'),
    ('QLINE',      None,    None,         'Q-Line Biotech Limited'),
    (None,         544091,  'QLL',        'Qualitek Labs Ltd'),
    ('RACE',       537785,  'RACE',       'Race Eco Chain Limited'),
    ('RAKSAN',     None,    None,         'Raksan Transformers Limited'),
    ('RPOWER',     532939,  'RPOWER',     'Reliance Power Limited'),
    ('RMC',        540358,  'RMC',        'RMC Switchgears Limited'),
    ('SAHASRA',    None,    None,         'Sahasra Electronic Solutions Limited'),
    ('SANSERA',    543358,  'SANSERA',    'Sansera Engineering Limited'),
    ('SENORES',    544319,  'SENORES',    'Senores Pharmaceuticals Limited'),
    ('SGFIN',      539199,  'SGFIN',      'SG Finserve Limited'),
    ('SGMART',     512329,  'SGMART',     'SG Mart Limited'),
    ('SHALBY',     540797,  'SHALBY',     'Shalby Limited'),
    ('SBCL',       513097,  'SBCL',       'Shivalik Bimetal Controls Limited'),
    ('SKYWAYS',    544890,  'SKYWAYS',    'Skyways Air Services Limited'),
    ('SPIC',       590030,  'SPIC',       'Southern Petrochemicals Industries Corporation Limited'),
    ('STEAMHOUSE', None,    None,         'Steamhouse India Limited'),
    ('SUDEEPPHRM', 544619,  'SUDEEPPHRM', 'Sudeep Pharma Limited'),
    ('SULA',       543711,  'SULA',       'Sula Vineyards Limited'),
    ('SUNPHARMA',  524715,  'SUNPHARMA',  'Sun Pharmaceutical Industries Limited'),
    ('TAC',        None,    None,         'TAC Infosec Limited'),
    ('TATAELXSI',  500408,  'TATAELXSI',  'Tata Elxsi Limited'),
    ('TDPOWERSYS', 533553,  'TDPOWERSYS', 'TD Power Systems Limited'),
    ('TECHERA',    None,    None,         'TechEra Engineering (India) Limited'),
    ('TECHNOCRAF', 544864,  'TECHNOCRAF', 'Technocraft Ventures Limited'),
    ('TGL',        None,    None,         'Teerth Gopicon Limited'),
    ('FEDERALBNK', 500469,  'FEDERALBNK', 'The Federal Bank Limited'),
    ('TITAGARH',   532966,  'TITAGARH',   'Titagarh Rail Systems Limited'),
    ('TRANSRAILL', 544317,  'TRANSRAILL', 'Transrail Lighting Limited'),
    (None,         544531,  'TRUECOLORS', 'True Colors Ltd'),
    ('UFO',        539141,  'UFO',        'UFO Moviez India Limited'),
    ('UNIECOM',    544227,  'UNIECOM',    'Unicommerce Esolutions Limited'),
    ('VIKRAN',     544496,  'VIKRAN',     'Vikran Engineering Limited'),
    ('VPRPL',      543974,  'VPRPL',      'Vishnu Prakash R Punglia Limited'),
    (None,         544219,  'VVIPIL',     'VVIP Infratech Ltd'),
    (None,         539337,  'WAAREE',     'Waaree Technologies Ltd'),
    ('YESBANK',    532648,  'YESBANK',    'Yes Bank Limited'),
]

# Sheet key -> (source DataFrame exchange, human label) for the watchlist views.
WATCHLIST_SHEETS = {
    "watchlist_nse_bulk": ("nse", "NSE bulk"),
    "watchlist_nse_block": ("nse", "NSE block"),
    "watchlist_bse_bulk": ("bse", "BSE bulk"),
    "watchlist_bse_block": ("bse", "BSE block"),
}


def _watchlist_lookups():
    """Return (nse_symbols, bse_codes, bse_scrip_ids) as upper-cased sets.

    Derived from STOCK_WATCHLIST on every call so edits to the list take
    effect without any cache invalidation; the list is ~100 rows, so the cost
    is irrelevant next to the network fetches.
    """
    symbols = {s.strip().upper() for s, _c, _i, _n in STOCK_WATCHLIST if s}
    codes = {int(c) for _s, c, _i, _n in STOCK_WATCHLIST if c}
    scrip_ids = {i.strip().upper() for _s, _c, i, _n in STOCK_WATCHLIST if i}
    return symbols, codes, scrip_ids


def _match_watchlist(df, exchange):
    """Rows of `df` whose scrip is on STOCK_WATCHLIST.

    Parameters
    ----------
    df : pandas.DataFrame
        A raw (unfiltered) deals frame from either exchange.
    exchange : {'nse', 'bse'}
        Selects the matching keys. NSE deals carry a clean `symbol` column.
        BSE deals are matched on the numeric scrip code first — the only key
        the feed exposes that is stable — with the short scrip id as a
        fallback for the HTML-scrape path, whose headers vary.

    Returns
    -------
    pandas.DataFrame
        The matching rows, empty if none. Column names are left untouched.
    """
    if df is None or df.empty:
        return pd.DataFrame()

    symbols, codes, scrip_ids = _watchlist_lookups()
    cols = {str(c).strip().lower(): c for c in df.columns}

    if exchange == "nse":
        col = cols.get("symbol")
        if col is None:
            return df.iloc[0:0]
        return df[df[col].astype(str).str.strip().str.upper().isin(symbols)]

    code_col = next((cols[k] for k in cols if "code" in k), None)
    name_col = next((cols[k] for k in cols
                     if "name" in k and "client" not in k), None)
    mask = pd.Series(False, index=df.index)
    if code_col is not None:
        mask |= pd.to_numeric(df[code_col], errors="coerce").isin(codes)
    if name_col is not None:
        mask |= df[name_col].astype(str).str.strip().str.upper().isin(scrip_ids)
    return df[mask]


def _watchlist_sheet(df, exchange, label, pulled_str, date_range):
    """Build one watchlist sheet, mirroring the investor sheets' conventions.

    Returns either the matching deals or a single-row "Status" frame so the
    sheet is never silently absent: the user must be able to tell "no deals in
    my stocks today" apart from "the feed failed".
    """
    if df is None or df.empty:
        return pd.DataFrame({"Status": [
            f"ERROR: {label} deals fetch failed or returned empty. {pulled_str}."]})

    hits = _match_watchlist(df, exchange)
    if not hits.empty:
        return hits

    dr = date_range(df)
    msg = (f"No deals in watchlist stocks. Total {label} deals fetched: "
           f"{len(df)}. Watchlist size: {len(STOCK_WATCHLIST)} stocks.")
    if dr:
        msg += f" Data date: {dr}."
    msg += f" {pulled_str}."
    return pd.DataFrame({"Status": [msg]})


# ─── Insider trades (NSE PIT Form C + SAST Reg 29) ─────────────────────────
# Separate section: nothing above or below depends on it, and BSEScraper only
# reaches it through insider_trades_sheet(), which never raises.
#
# WHY TWO NSE FEEDS. NSE's old flat feed (/api/corporates-pit) stopped on
# 02-May-2026. Its replacement, /api/corporates-pit-gg, lists only filing
# metadata (company, regulation, time, link); the trades themselves sit in a
# per-filing XBRL file, one <DisclosureN> context per person. Reg 29 (SAST)
# is a separate, still-flat feed and is where HNIs holding 5%+ actually appear.
#
# WHAT IS KEPT. Only rows tied to someone you care about:
#   HNI    — person/acquirer name equals a name in investor_registry.py
#   OWNED  — company is one of your holdings (ISIN first, NSE symbol second)
#   HNI+OWNED when both hold.
# Filing-date window, because a Form C arrives up to 2 working days after the
# trade. A revision has no usable pointer to its original (prevAppId is mostly
# null and, when set, is in a different id space), so a revised row replaces the
# earlier row only when person, ISIN and quantity match exactly one of them.
NSE_PIT_PAGE = ("https://www.nseindia.com/companies-listing/"
                "corporate-filings-insider-trading")
NSE_PIT_API = "https://www.nseindia.com/api/corporates-pit-gg"
NSE_SAST29_API = "https://www.nseindia.com/api/corporate-sast-reg29"
INSIDER_BOARDS = ("equities", "sme")
INSIDER_WINDOW_DAYS = 30
_ROOT = os.path.dirname(os.path.abspath(__file__))
INSIDER_CACHE_FILE = os.path.join(_ROOT, ".cache", "insider", "pit_rows.json")
INSIDER_CACHE_KEEP_DAYS = 120
# Fresher than .cache/portfolio/, whose SME master was once saved truncated.
INSIDER_MASTER_FILES = tuple(
    os.path.join(_ROOT, "data", "index_engine", f)
    for f in ("EQUITY_L.csv", "SME_EQUITY_L.csv")
) + tuple(
    os.path.join(_ROOT, ".cache", "portfolio", f)
    for f in ("EQUITY_L.csv", "SME_EQUITY_L.csv")
)
INSIDER_COLUMNS = [
    "Tag", "Match", "Filed", "Company", "Symbol", "ISIN", "Person", "Category",
    "Instrument", "Action", "Mode", "Qty", "Value (Rs)", "Avg Price",
    "Held Before", "Held After", "% of Prior Holding", "Held After %",
    "Trade From", "Trade To", "Exchange", "Regulation", "Source",
    "Revision Note", "Link",
]
# Words that mark a legal entity; a 1-2 word name without one is a person and
# could be a different person with the same name.
_ENTITY_WORDS = {
    "LTD", "LIMITED", "PVT", "PRIVATE", "LLP", "FUND", "TRUST", "CAPITAL",
    "SECURITIES", "INVESTMENT", "INVESTMENTS", "FINANCE", "HOLDING",
    "HOLDINGS", "COMPANY", "CO", "INC", "LP", "AIF", "SCHEME", "PARTNERS",
    "VENTURES", "ENTERPRISES", "GROWTH", "OPPORTUNITIES", "MANAGERS",
}


def _name_key(value):
    """Insider-trade name key. Same rule as the bulk/block filter
    (`_canonical_name`): 'Pvt. Ltd' == 'PVT LTD', 'Private Limited' == 'PVT LTD',
    '&' == 'AND' — so both paths treat a name identically."""
    return _canonical_name(value)


def _num(value):
    """Float from an exchange string ('1,200', 'Nil', None -> None)."""
    try:
        v = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def _fmt_ts(value):
    """Parse an NSE timestamp ('14-Dec-2026 10:57:28' or without seconds)."""
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M", "%d-%b-%Y"):
        try:
            return datetime.strptime(str(value).strip().title(), fmt)
        except ValueError:
            continue
    return pd.NaT


def _clean_symbol(value):
    """NSE symbol without a series suffix ('AERON-SM' -> 'AERON')."""
    sym = str(value or "").strip().upper()
    return re.sub(r"-(SM|ST|BE|BZ|SZ|N\d)$", "", sym)


def _isin_symbol_master():
    """ISIN -> NSE symbol from every local EQUITY_L / SME_EQUITY_L file."""
    out = {}
    for path in INSIDER_MASTER_FILES:
        try:
            df = pd.read_csv(path)
        except Exception:
            continue
        df.columns = [str(c).strip().upper() for c in df.columns]
        sym_col = next((c for c in df.columns if c == "SYMBOL"), None)
        isin_col = next((c for c in df.columns if "ISIN" in c), None)
        if not (sym_col and isin_col):
            continue
        for sym, isin in zip(df[sym_col], df[isin_col]):
            isin, sym = str(isin).strip().upper(), _clean_symbol(sym)
            if isin and sym and isin not in out:
                out[isin] = sym
    return out


def _load_owned_holdings():
    """(isins, symbols, symbol-less company names, error) for current holdings.

    A holding with no resolvable NSE symbol can still match a Form C through
    its ISIN, but never a Reg 29 row (that feed carries no ISIN)."""
    try:
        from portfolio.holdings_loader import load_holdings
        holdings = load_holdings()
    except Exception as e:
        return set(), set(), [], f"holdings unavailable ({e})"
    master = _isin_symbol_master()
    isins, symbols, symbol_less = set(), set(), []
    for _, row in holdings.iterrows():
        isin = str(row.get("ISIN", "") or "").strip().upper()
        sym = _clean_symbol(row.get("Symbol", "")) or master.get(isin, "")
        if isin:
            isins.add(isin)
        if sym:
            symbols.add(sym)
        else:
            symbol_less.append(str(row.get("Company", "") or isin).strip())
    return isins, symbols, symbol_less, None


def _hni_lookup():
    """Normalised name -> investor display name, from investor_registry."""
    from investor_registry import INVESTOR_REGISTRY
    out = {}
    for inv in INVESTOR_REGISTRY:
        for name in inv.get("bulk_deal_names", []):
            out.setdefault(_name_key(name), inv["display_name"])
    return out


def _looks_like_common_name(key):
    """True for a 1-2 word personal name, which the exchange cannot tell apart
    from another person of the same name."""
    tokens = key.split()
    return len(tokens) <= 2 and not any(t in _ENTITY_WORDS for t in tokens)


class InsiderTrades:
    """Fetches PIT Form C and SAST Reg 29 filings and keeps the rows that
    concern a tracked HNI or an owned company. See the section comment above."""

    def __init__(self):
        self._sess = None

    # ── transport ───────────────────────────────────────────────────────────
    def _session(self):
        if self._sess is None:
            self._sess = new_nse_session(
                (NSE_PIT_PAGE, NSE_WARMUP_URL), referer=NSE_PIT_PAGE,
                accept="application/json, text/plain, */*")
        return self._sess

    def _get(self, url, params=None, accept=lambda r: True, tries=3):
        """GET with a fresh cookie session on any block or malformed answer."""
        last = "no attempt"
        for attempt in range(tries):
            try:
                r = self._session().get(url, params=params, timeout=40)
                if r.status_code == 200 and accept(r):
                    return r
                last = f"HTTP {r.status_code}"
            except (requests.RequestException, ValueError) as e:
                last = str(e)
            self._sess = None
            time.sleep(2 * (attempt + 1))
        raise RuntimeError(f"{url} failed after {tries} tries: {last}")

    @staticmethod
    def _is_json(r):
        try:
            r.json()
            return True
        except ValueError:
            return False

    def _json_rows(self, url, board, from_date, to_date):
        params = {"index": board, "from_date": f"{from_date:%d-%m-%Y}",
                  "to_date": f"{to_date:%d-%m-%Y}"}
        payload = self._get(url, params, accept=self._is_json).json()
        rows = payload.get("data", []) if isinstance(payload, dict) else payload
        return rows or []

    # ── PIT Form C (filing list + per-filing XBRL) ──────────────────────────
    def fetch_pit_filings(self, from_date, to_date):
        """Form C filings broadcast in the window.

        Both boards are queried but they overlap (an SME filing comes back from
        each with the same appId), so filings are keyed by appId alone.
        """
        filings, seen = [], set()
        for board in INSIDER_BOARDS:
            for f in self._json_rows(NSE_PIT_API, board, from_date, to_date):
                key = str(f.get("appId"))
                if key in seen:
                    continue
                seen.add(key)
                f["_key"] = key
                filings.append(f)
        return filings

    @staticmethod
    def parse_pit_xbrl(xml_bytes):
        """Rows from one Form C XBRL: company-level tags live in context
        'MainI', each person in its own 'DisclosureN' context."""
        root = ET.fromstring(xml_bytes)
        main, per = {}, {}
        for el in root:
            tag = el.tag.rsplit("}", 1)[-1]
            if tag in ("context", "unit", "schemaRef"):
                continue
            ctx, text = el.attrib.get("contextRef", ""), (el.text or "").strip()
            if ctx.startswith("Disclosure"):
                per.setdefault(ctx, {})[tag] = text
            else:
                main[tag] = text
        rows = []
        for ctx in sorted(per, key=lambda c: int(re.sub(r"\D", "", c) or 0)):
            d = per[ctx]
            qty = _num(d.get("SecuritiesAcquiredOrDisposedNumberOfSecurity"))
            value = _num(d.get("SecuritiesAcquiredOrDisposedValueOfSecurity"))
            before = _num(d.get("SecuritiesHeldPriorToAcquisitionOrDisposalNumberOfSecurity"))
            after = _num(d.get("SecuritiesHeldPostAcquistionOrDisposalNumberOfSecurity"))
            rows.append({
                "Company": main.get("NameOfTheCompany", ""),
                "Symbol": _clean_symbol(main.get("Symbol", "")),
                "ISIN": main.get("ISINCode", "").upper(),
                "Person": d.get("NameOfThePerson", ""),
                "Category": d.get("CategoryOfPerson", ""),
                "Instrument": d.get("TypeOfInstrument", ""),
                "Action": d.get("SecuritiesAcquiredOrDisposedTransactionType", ""),
                "Mode": d.get("ModeOfAcquisitionOrDisposal", ""),
                "Qty": qty,
                "Value (Rs)": value,
                "Avg Price": round(value / qty, 2) if qty and value else None,
                "Held Before": before,
                "Held After": after,
                "% of Prior Holding": round(qty / before * 100, 2) if qty and before else None,
                "Held After %": None,
                "Trade From": d.get("DateOfAllotmentAdviceOrAcquisitionOfSharesOrSaleOfSharesSpecifyFromDate", ""),
                "Trade To": d.get("DateOfAllotmentAdviceOrAcquisitionOfSharesOrSaleOfSharesSpecifyToDate", ""),
                "Exchange": d.get("ExchangeOnWhichTheTradeWasExecuted", ""),
            })
        return rows

    def _load_cache(self):
        try:
            with open(INSIDER_CACHE_FILE) as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {}

    def _save_cache(self, cache):
        try:
            os.makedirs(os.path.dirname(INSIDER_CACHE_FILE), exist_ok=True)
            cutoff = (datetime.now() - timedelta(days=INSIDER_CACHE_KEEP_DAYS)).isoformat()
            kept = {k: v for k, v in cache.items() if v.get("seen", "") >= cutoff}
            tmp = INSIDER_CACHE_FILE + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(kept, fh)
            os.replace(tmp, INSIDER_CACHE_FILE)
        except OSError as e:
            print(f"  ⚠️ insider cache not saved: {e}")

    def fetch_pit_rows(self, filings):
        """Parsed rows for every filing (cached by filing id) plus the failures.

        A filing is immutable once published, so a cached parse is never stale.
        """
        cache = self._load_cache()
        now, rows, failed = datetime.now().isoformat(), [], []
        fresh = 0
        for f in filings:
            key = f["_key"]
            if key not in cache:
                try:
                    r = self._get(f["xmlFileName"],
                                  accept=lambda r: b"xbrli" in r.content[:4000])
                    cache[key] = {"rows": self.parse_pit_xbrl(r.content), "seen": now}
                    fresh += 1
                    time.sleep(0.05)
                except Exception as e:
                    failed.append(f"{f.get('symbol')} ({f.get('appId')}): {e}")
                    continue
            cache[key]["seen"] = now
            if not cache[key]["rows"]:
                failed.append(f"{f.get('symbol')} ({f.get('appId')}): no person rows in filing")
            for row in cache[key]["rows"]:
                rows.append({**row,
                             "_filing": key,
                             "_revised": f.get("typeOfSubmission") not in (None, "Original"),
                             "Revision Note": (f.get("revisionRemark") or "").strip()
                             if f.get("typeOfSubmission") not in (None, "Original") else "",
                             "Filed": _fmt_ts(f.get("broadcastDateTime")),
                             "Regulation": f.get("regulation", ""),
                             "Source": "PIT Form C",
                             "Link": f.get("ixbrl") or f.get("xmlFileName", "")})
        if fresh:
            print(f"  ✓ Insider PIT: parsed {fresh} new filing(s), "
                  f"{len(filings) - fresh - len(failed)} from cache")
        self._save_cache(cache)
        return rows, failed

    # ── SAST Reg 29 (flat feed) ─────────────────────────────────────────────
    def fetch_sast_rows(self, from_date, to_date):
        rows, seen = [], set()
        for board in INSIDER_BOARDS:
            for r in self._json_rows(NSE_SAST29_API, board, from_date, to_date):
                ident = (r.get("application_no"), r.get("acquirerName"), r.get("symbol"),
                         r.get("noOfShareAcq"), r.get("noOfShareSale"))
                if ident in seen:
                    continue
                seen.add(ident)
                sale, acq = _num(r.get("noOfShareSale")), _num(r.get("noOfShareAcq"))
                kind = str(r.get("acqSaleType") or "").strip()
                dates = re.findall(r"\d{2}-[A-Za-z]{3}-\d{4}", str(r.get("acquirerDate") or ""))
                iso = []
                for d in dates:
                    try:
                        iso.append(datetime.strptime(d.title(), "%d-%b-%Y").strftime("%Y-%m-%d"))
                    except ValueError:
                        pass
                rows.append({
                    "Company": r.get("company", ""),
                    "Symbol": _clean_symbol(r.get("symbol", "")),
                    "ISIN": "",
                    "Person": r.get("acquirerName", ""),
                    "Category": "Promoter" if r.get("promoterType") == "Y" else "Acquirer / holder",
                    "Instrument": r.get("acqType", ""),
                    "Action": {"Acquisition": "Buy", "Sale": "Sell"}.get(kind, kind),
                    "Mode": r.get("acquisitionMode", ""),
                    "Qty": sale if kind == "Sale" else acq,
                    "Value (Rs)": None,
                    "Avg Price": None,
                    "Held Before": None,
                    "Held After": _num(r.get("noOfShareAft")),
                    "% of Prior Holding": None,
                    "Held After %": _num(r.get("totAftShare")),
                    "Trade From": iso[0] if iso else "",
                    "Trade To": iso[-1] if iso else "",
                    "Exchange": "",
                    "Filed": _fmt_ts(r.get("timestamp") or r.get("sysTime")),
                    "Regulation": r.get("regType", ""),
                    "Source": "SAST Reg 29",
                    "Revision Note": "",
                    "Link": r.get("attachement", ""),
                })
        return rows

    # ── filter + sheet ──────────────────────────────────────────────────────
    @staticmethod
    def _drop_refiled_duplicates(df):
        """Drop Form C rows that repeat, field for field, a row from an earlier
        filing. Companies sometimes file the same trade twice without marking
        the second a revision; identical person, quantity and rupee value in
        two filings is the same trade. Rows within ONE filing are never merged.
        """
        sig_cols = ["ISIN", "Person", "Instrument", "Action", "Mode", "Qty",
                    "Value (Rs)", "Trade From", "Trade To"]
        first_filing, keep = {}, []
        for _, r in df.sort_values("Filed", kind="stable").iterrows():
            filing = r.get("_filing")
            if not isinstance(filing, str):
                keep.append(True)
                continue
            sig = tuple(None if pd.isna(r[c]) else r[c] for c in sig_cols)
            keep.append(first_filing.setdefault(sig, filing) == filing)
        ordered = df.sort_values("Filed", kind="stable")
        dropped = keep.count(False)
        if dropped:
            print(f"  ✓ Insider PIT: dropped {dropped} row(s) re-filed in a later filing")
        return ordered[keep].reset_index(drop=True)

    @staticmethod
    def _apply_revisions(df):
        """Drop the earlier row that each revised Form C row corrects.

        Revisions are processed oldest first so a revision of a revision
        replaces the previous revision. A row is dropped only when exactly one
        earlier row from another filing has the same ISIN, person and quantity;
        anything ambiguous is left in place and the revision row carries its
        Revision Note for you to judge.
        """
        if "_revised" not in df.columns:
            return df
        df = df.reset_index(drop=True)
        pit = df[df["Source"] == "PIT Form C"].copy()
        pit["_pname"] = pit["Person"].map(_name_key)
        dropped = set()
        for idx, r in pit[pit["_revised"] == True].sort_values("Filed").iterrows():  # noqa: E712
            earlier = pit[(pit["_filing"] != r["_filing"]) & (pit["Filed"] < r["Filed"])
                          & (pit["ISIN"] == r["ISIN"]) & (pit["_pname"] == r["_pname"])
                          & (pit["Qty"] == r["Qty"]) & (~pit.index.isin(dropped))]
            if len(earlier) == 1:
                dropped.add(earlier.index[0])
        if dropped:
            print(f"  ✓ Insider PIT: replaced {len(dropped)} row(s) by their revision")
        return df.drop(index=list(dropped)).reset_index(drop=True)

    def build(self, from_date, to_date):
        """The ``Insider Trades`` sheet for filings broadcast in the window.

        Always returns a frame: matched rows (plus NOTE rows for partial
        failures and holdings that cannot be fully checked), or a one-row
        Status frame, so "nothing happened" never looks like "fetch failed".
        """
        if isinstance(from_date, datetime):
            from_date = from_date.date()
        if isinstance(to_date, datetime):
            to_date = to_date.date()
        pulled = f"Data pulled on {datetime.now().strftime('%d-%b-%Y %H:%M')}"
        window = f"{from_date:%d-%b-%Y} to {to_date:%d-%b-%Y}"

        errors, rows, failed, n_filings = [], [], [], 0
        try:
            filings = self.fetch_pit_filings(from_date, to_date)
            n_filings = len(filings)
            pit_rows, failed = self.fetch_pit_rows(filings)
            rows += pit_rows
        except Exception as e:
            errors.append(f"PIT Form C: {e}")
        n_sast = 0
        try:
            sast_rows = self.fetch_sast_rows(from_date, to_date)
            n_sast = len(sast_rows)
            rows += sast_rows
        except Exception as e:
            errors.append(f"SAST Reg 29: {e}")

        if errors and not rows:
            return pd.DataFrame({"Status": [
                f"ERROR: insider trade fetch failed ({'; '.join(errors)}). {pulled}."]})
        if not rows:
            return pd.DataFrame({"Status": [
                f"No insider filings returned for {window}. {pulled}."]})

        hni = _hni_lookup()
        isins, symbols, symbol_less, holdings_err = _load_owned_holdings()
        df = self._apply_revisions(
            self._drop_refiled_duplicates(pd.DataFrame(rows)))
        tags, matches = [], []
        for _, r in df.iterrows():
            key = _name_key(r["Person"])
            inv = hni.get(key)
            owned = (r["ISIN"] and r["ISIN"] in isins) or (r["Symbol"] and r["Symbol"] in symbols)
            parts = []
            if inv:
                parts.append(f"HNI: {inv}" + (" (common name - verify identity)"
                                              if _looks_like_common_name(key) else ""))
            if owned:
                parts.append(f"Owned: {r['Symbol'] or r['ISIN']}")
            tags.append("HNI+OWNED" if inv and owned else "HNI" if inv else "OWNED" if owned else "")
            matches.append("; ".join(parts))
        df["Tag"], df["Match"] = tags, matches
        hits = df[df["Tag"] != ""].copy()
        hits = hits.sort_values(["Filed", "Company"], ascending=[False, True],
                                na_position="last")
        n_hni = int(hits["Tag"].str.contains("HNI").sum())
        n_own = int(hits["Tag"].str.contains("OWNED").sum())
        print(f"✓ Insider trades {window}: {n_filings} Form C filing(s), {n_sast} Reg 29 "
              f"row(s) -> {len(hits)} kept ({n_hni} HNI, {n_own} owned)")

        notes = []
        if errors:
            notes.append("PARTIAL FETCH: " + "; ".join(errors))
        if failed:
            notes.append(f"{len(failed)} Form C filing(s) could not be read: "
                         + "; ".join(failed[:5]) + (" ..." if len(failed) > 5 else ""))
        if holdings_err:
            notes.append(f"OWNED not checked: {holdings_err}")
        elif symbol_less:
            notes.append("Holdings with no NSE symbol (Form C matched by ISIN only, "
                         "Reg 29 cannot be matched): " + ", ".join(symbol_less))

        if hits.empty:
            msg = (f"No insider trades by tracked HNIs or in owned companies. {window}. "
                   f"Checked {n_filings} Form C filings and {n_sast} Reg 29 rows.")
            if notes:
                msg += " " + " | ".join(notes)
            return pd.DataFrame({"Status": [f"{msg} {pulled}."]})

        out = hits[INSIDER_COLUMNS]
        if notes:
            note_rows = pd.DataFrame(
                [{"Tag": "NOTE", "Match": n} for n in notes], columns=INSIDER_COLUMNS)
            out = pd.concat([out, note_rows], ignore_index=True)
        return out


class BSEScraper:
    """Fetches, filters and reports NSE + BSE bulk/block deals.

    Network sessions are not owned here any more: BSE calls go through the
    process-wide client in exchange_http, and the NSE cookie session is built
    by exchange_http.new_nse_session()."""

    def __init__(self):
        self._bse = get_bse_client()

    def _nse_session(self):
        """Return the cached NSE session, building a cookie-warmed one on first
        use (or after a caller resets ``self._nse_sess`` to None on 401/403).

        The session is returned even if the warm-up never succeeded, so the
        caller's own request reports the real error."""
        if not hasattr(self, '_nse_sess') or self._nse_sess is None:
            self._nse_sess = new_nse_session(
                NSE_WARMUP_URL, referer=NSE_WARMUP_URL,
                accept='application/json, text/csv, */*; q=0.01')
        return self._nse_sess

    def nse_largedeals(self, mode="bulk_deals"):
        """Fetch the latest session's bulk/block deals from the NSE snapshot.

        Verified complete against NSE's own CSV archive for the same session:
        123 rows on both sides, matching row for row, nothing dropped.
        """
        key = 'BULK_DEALS_DATA' if mode == 'bulk_deals' else 'BLOCK_DEALS_DATA'
        for attempt in range(3):
            try:
                sess = self._nse_session()
                r = sess.get(NSE_SNAPSHOT_API, timeout=15)
                if r.status_code == 401:
                    # Cookie expired — refresh
                    self._nse_sess = None
                    time.sleep(1)
                    continue
                if r.status_code == 429:
                    time.sleep(3 * (attempt + 1))
                    continue
                r.raise_for_status()
                payload = r.json()
                data = payload.get(key, [])
                if data:
                    print(f"  ✓ NSE {mode}: {len(data)} deals fetched")
                    return pd.DataFrame(data)
                return None
            except Exception as e:
                if attempt < 2:
                    time.sleep(2 * (attempt + 1))
                else:
                    print(f"  ⚠️ NSE {mode} fetch failed after 3 attempts: {e}")
        return None

    def fetch_bse_deals_api(self, deal_type="bulk"):
        """Latest BSE session's bulk/block deals.

        Primary: the legacy per-deal-type JSON API, which always returns the
        most recent session and ignores any date parameters.
        Fallback: the range API over the trailing week, reduced to its newest
        date. The week window rather than today's date is deliberate — it has
        to behave like "latest session" on holidays and before the day's file
        is published.
        """
        label = f"BSE {deal_type.title()} Deals"
        url = BSE_DAY_API.get(deal_type)
        try:
            print(f"\n{'='*100}")
            print(f"Fetching: {label} (day API)")
            print(f"URL: {url}")
            print(f"{'='*100}\n")

            rows = self._bse_get(url)
            if not rows:
                raise ValueError("day API returned no rows")
            df = _bse_normalise(pd.DataFrame(rows))
            print(f"\u2713 Fetched {len(df)} {deal_type} deals from BSE day API")
            print(f"\u2713 Columns: {list(df.columns)}")
            return df
        except Exception as e:
            print(f"\u274c BSE day API failed for {label}: {e}")

        try:
            print(f"  Falling back to the BSE range API for {label} ...")
            today = datetime.now()
            df = self.fetch_bse_deals_range(
                deal_type, today - pd.Timedelta(days=7), today, quiet=True)
            if df is not None and not df.empty:
                latest = _parse_deal_dates(df["Deal Date"]).max()
                df = df[_parse_deal_dates(df["Deal Date"]) == latest]
                print(f"  \u2713 BSE {deal_type} deals: {len(df)} fetched "
                      f"(range API, {latest.date()})")
                return df
        except Exception as e2:
            print(f"  \u26a0\ufe0f BSE range fallback also failed: {e2}")

        print(f"  \u26a0\ufe0f BSE {deal_type} deals: no data available")
        return None

    def _bse_get(self, url, params=None, timeout=60):
        """GET a BSE API and return its ``Table`` rows.

        Delegates to the shared exchange_http BSE client, which warms its
        session, sends browser-accurate CORS headers and retries on a fresh
        session when BSE answers with an HTML error/"Access Denied" page. A
        failure after every retry raises ExchangeFetchError (a RuntimeError),
        which callers treat as a hard failure rather than an empty result.
        """
        return self._bse.get_table(url, params=params, timeout=timeout)

    def fetch_bse_deals_range(self, deal_type, from_date, to_date, quiet=False):
        """BSE bulk/block deals across an inclusive date window.

        One call covers the whole window: a 101-day request returned 5,009
        bulk rows spanning every trading day in it, and the per-day counts
        reconciled exactly against single-day queries, so there is no cap to
        page around.
        """
        label = f"BSE {deal_type} {from_date:%d-%m-%Y}..{to_date:%d-%m-%Y}"
        params = {
            "fromdt": from_date.strftime("%d/%m/%Y"),
            "todt": to_date.strftime("%d/%m/%Y"),
            "type": BSE_RANGE_TYPE[deal_type],
            "scripcode": "",
        }
        try:
            rows = self._bse_get(BSE_RANGE_API, params=params)
        except Exception as e:
            print(f"  \u274c {label}: {e}")
            return None
        if not rows:
            if not quiet:
                print(f"  {label}: no rows")
            return None

        df = _bse_normalise(pd.DataFrame(rows))
        if not quiet:
            _report_coverage(df, "Deal Date", label, to_date)
        return df

    def nse_deals_range(self, mode, from_date, to_date):
        """NSE bulk/block deals across an inclusive date window.

        Always requests the CSV form. The JSON form of this same endpoint
        silently caps at 70 rows and returns only the first day of whatever
        window it is given, which would look like success.
        """
        opt = "bulk_deals" if mode == "bulk_deals" else "block_deals"
        label = f"NSE {opt} {from_date:%d-%m-%Y}..{to_date:%d-%m-%Y}"
        params = {
            "optionType": opt,
            "from": from_date.strftime("%d-%m-%Y"),
            "to": to_date.strftime("%d-%m-%Y"),
            "csv": "true",
        }
        for attempt in range(3):
            try:
                sess = self._nse_session()
                r = sess.get(NSE_RANGE_API, params=params, timeout=90)
                if r.status_code in (401, 403):
                    self._nse_sess = None
                    time.sleep(1 + attempt)
                    continue
                if r.status_code == 429:
                    time.sleep(3 * (attempt + 1))
                    continue
                r.raise_for_status()
                # NSE ships these exports with a BOM and padded headers.
                r.encoding = "utf-8-sig"
                df = pd.read_csv(io.StringIO(r.text))
                df.columns = [str(c).replace("\ufeff", "").strip()
                              for c in df.columns]
                df = df.rename(columns=NSE_CSV_COL_MAP)
                if "date" not in df.columns or df.empty:
                    print(f"  {label}: no rows")
                    return None
                # Warning is deferred to nse_deals_window, which can still
                # close a tail gap from the snapshot.
                _report_coverage(df, "date", label)
                return df
            except pd.errors.EmptyDataError:
                print(f"  {label}: no rows")
                return None
            except Exception as e:
                if attempt == 2:
                    print(f"  \u274c {label}: {e}")
        return None

    def nse_deals_daily_file(self, mode, from_date, to_date):
        """Latest session's deals from NSE's own published CSV file.

        ``bulk.csv`` / ``block.csv`` on nsearchives.nseindia.com hold only the
        most recent trading day, need no cookies and sit outside the website
        firewall, so they still answer when the API route is refused. Rows are
        folded onto the same column names as the other NSE feeds and cut to the
        requested window; returns None if the file is unreachable or holds
        nothing inside the window.
        """
        opt = "bulk_deals" if mode == "bulk_deals" else "block_deals"
        label = f"NSE {opt} daily file"
        try:
            r = requests.get(NSE_DAILY_FILES[opt],
                             headers={"User-Agent": CURRENT_UA}, timeout=30)
            r.raise_for_status()
            r.encoding = "utf-8-sig"
            df = pd.read_csv(io.StringIO(r.text))
        except Exception as e:
            print(f"  ⚠️ {label}: {e}")
            return None
        df.columns = [str(c).replace("﻿", "").strip() for c in df.columns]
        df = df.rename(columns=NSE_CSV_COL_MAP)
        if "date" not in df.columns or df.empty:
            return None
        when = _parse_deal_dates(df["date"])
        df = df[(when >= pd.Timestamp(from_date.date()))
                & (when <= pd.Timestamp(to_date.date()))]
        if df.empty:
            print(f"  {label}: holds no rows inside the window")
            return None
        print(f"  ✓ {label}: {len(df)} rows "
              f"({df['date'].iloc[0]}, from NSE's published file)")
        return df.reset_index(drop=True)

    def nse_deals_window(self, mode, from_date, to_date):
        """Archive rows for the window, topped up from the live snapshot.

        The archive is published with a delay, so a window ending today can
        be missing deals the snapshot already shows. The two feeds were
        verified to agree exactly where they overlap, so concatenating and
        de-duplicating is safe — identical deals collapse to one row.

        A THIRD source, NSE's published daily file (latest session only), is
        consulted whenever the archive returned nothing or the live snapshot
        was wanted but returned nothing — i.e. whenever the API route is being
        refused. It overlaps the other two exactly, so de-duplication makes it
        safe to add; it cannot backfill older days, which the coverage warning
        will then report.

        Rows are finally cut to [from_date, to_date]. The snapshot and the daily
        file hold the latest session whatever dates were asked for, so a window
        that NSE has not published yet returns no NSE rows (with a warning)
        instead of the previous session's deals filed under the wrong date.
        """
        frames = []
        arch = self.nse_deals_range(mode, from_date, to_date)
        arch_ok = arch is not None and not arch.empty
        if arch_ok:
            frames.append(arch)

        want_snapshot = to_date.date() >= datetime.now().date()
        snap_ok = False
        if want_snapshot:
            snap = self.nse_largedeals(mode=mode)
            if snap is not None and not snap.empty:
                snap = snap.copy()
                snap.columns = snap.columns.str.strip()
                frames.append(snap)
                snap_ok = True

        if not arch_ok or (want_snapshot and not snap_ok):
            daily = self.nse_deals_daily_file(mode, from_date, to_date)
            if daily is not None and not daily.empty:
                frames.append(daily)

        if not frames:
            return None
        merged = pd.concat(frames, ignore_index=True, sort=False)
        # Both feeds ship Indian-format quantity strings ("3,81,000").
        for col in ("qty", "watp"):
            if col in merged.columns:
                merged[col] = pd.to_numeric(
                    merged[col].astype(str).str.replace(",", "", regex=False),
                    errors="coerce")
        before = len(merged)
        merged = _dedupe_deals(merged)
        if len(frames) > 1:
            print(f"  merged {len(frames)} NSE sources: {before} -> {len(merged)} "
                  f"rows after de-duplication")
        # The live snapshot and the daily file always hold the LATEST session, not
        # the requested one: asking for a day NSE has not published yet used to
        # bring the previous day's deals into the file under the wrong date.
        # Keep only rows inside [from_date, to_date].
        when = _parse_deal_dates(merged["date"])
        inside = ((when >= pd.Timestamp(from_date.date()))
                  & (when <= pd.Timestamp(to_date.date())))
        if not inside.all():
            stray = sorted({str(d.date()) for d in when[~inside].dropna()})
            print(f"  ⚠️ NSE {mode}: dropped {int((~inside).sum())} row(s) dated "
                  f"outside the window {from_date:%d-%m-%Y}..{to_date:%d-%m-%Y} "
                  f"({', '.join(stray) or 'undated'}) — the exchange has not "
                  f"published the requested day(s) yet.")
            merged = merged[inside].reset_index(drop=True)
        if merged.empty:
            return None
        _report_coverage(merged, "date", f"NSE {mode} window", to_date)
        return merged

    def save_to_excel(self, dataframes_dict, filename):
        """Save all dataframes to Excel with multiple sheets"""
        try:
            print(f"\n{'='*100}")
            print(f"Saving data to Excel file: {filename}")
            print(f"{'='*100}\n")

            with pd.ExcelWriter(filename, engine='openpyxl') as writer:
                for sheet_name, df in dataframes_dict.items():
                    clean_sheet_name = sheet_name[:31]
                    df.to_excel(writer, sheet_name=clean_sheet_name, index=False)
                    print(f"✓ Sheet '{clean_sheet_name}': {len(df)} rows saved")

            print(f"\n{'='*100}")
            print(f"✓ Excel file saved successfully: {filename}")
            print(f"{'='*100}\n")

        except Exception as e:
            print(f"❌ Error saving to Excel: {e}")
            traceback.print_exc()

    def insider_trades_sheet(self, from_date=None, to_date=None):
        """The ``insider_trades`` sheet; defaults to the last INSIDER_WINDOW_DAYS.

        Never raises: any failure comes back as a one-row Status frame so the
        bulk/block sheets are unaffected.
        """
        to_date = to_date or datetime.now()
        from_date = from_date or (to_date - timedelta(days=INSIDER_WINDOW_DAYS))
        try:
            print(f"\nInsider trades (NSE PIT + SAST Reg 29), "
                  f"{from_date:%d-%b-%Y} .. {to_date:%d-%b-%Y}:")
            return InsiderTrades().build(from_date, to_date)
        except Exception as e:
            traceback.print_exc()
            return pd.DataFrame({"Status": [
                f"ERROR: insider trades failed: {e}. "
                f"Data pulled on {datetime.now().strftime('%d-%b-%Y %H:%M')}."]})

    def run(self):
        """Fetch every NSE/BSE bulk and block deal and emit nine Excel sheets.

        Two independent filters are applied to the same four raw feeds:
          * client name in `client_names_to_filter` -> nse_bulk / nse_block /
            bse_bulk / bse_block
          * scrip in the module-level STOCK_WATCHLIST -> the four
            `watchlist_*` sheets
        A ninth sheet, `insider_trades`, holds NSE insider (PIT) and SAST
        Reg 29 rows for tracked HNIs and owned companies over the last 30 days.
        A filter that matches nothing still produces a one-row "Status" sheet
        so an empty result is distinguishable from a failed fetch.
        """
        # Download NSE bulk deals data for the latest day
        nse_bulk_deals_df = self.nse_largedeals(mode="bulk_deals")

        # Download NSE block deals data
        nse_block_deals_df = self.nse_largedeals(mode="block_deals")

        from investor_registry import all_bulk_deal_names
        client_names_to_filter = all_bulk_deal_names()

        # Guard against empty NSE DataFrames (e.g. the fetch failed)
        pulled_str = f"Data pulled on {datetime.now().strftime('%d-%b-%Y %H:%M')}"

        if nse_bulk_deals_df is not None and not nse_bulk_deals_df.empty:
            nse_bulk_deals_df.columns = nse_bulk_deals_df.columns.str.strip()
            filtered_nse_bulk_df = _match_clients(
                nse_bulk_deals_df, 'clientName', client_names_to_filter)
            if filtered_nse_bulk_df.empty:
                dr = _date_range(nse_bulk_deals_df)
                msg = f"No deals matched filter. Total deals fetched: {len(nse_bulk_deals_df)}."
                if dr:
                    msg += f" Data date: {dr}."
                msg += f" {pulled_str}."
                filtered_nse_bulk_df = pd.DataFrame({"Status": [msg]})
        else:
            filtered_nse_bulk_df = pd.DataFrame({"Status": [f"ERROR: NSE Bulk deals fetch failed or returned empty. {pulled_str}."]})

        if nse_block_deals_df is not None and not nse_block_deals_df.empty:
            nse_block_deals_df.columns = nse_block_deals_df.columns.str.strip()
            filtered_nse_block_df = _match_clients(
                nse_block_deals_df, 'clientName', client_names_to_filter)
            if filtered_nse_block_df.empty:
                dr = _date_range(nse_block_deals_df)
                msg = f"No deals matched filter. Total deals fetched: {len(nse_block_deals_df)}."
                if dr:
                    msg += f" Data date: {dr}."
                msg += f" {pulled_str}."
                filtered_nse_block_df = pd.DataFrame({"Status": [msg]})
        else:
            filtered_nse_block_df = pd.DataFrame({"Status": [f"ERROR: NSE Block deals fetch failed or returned empty. {pulled_str}."]})

        dataframes = {"nse_bulk": filtered_nse_bulk_df,
                      "nse_block": filtered_nse_block_df}

        # Same feeds, filtered by scrip instead of by client name.
        watchlist = {
            "watchlist_nse_bulk": _watchlist_sheet(
                nse_bulk_deals_df, "nse", "NSE bulk", pulled_str, _date_range),
            "watchlist_nse_block": _watchlist_sheet(
                nse_block_deals_df, "nse", "NSE block", pulled_str, _date_range),
        }

        # Fetch BSE BULK DEALS via API
        bulk_name = 'bse_bulk'
        try:
            bulk_df = self.fetch_bse_deals_api("bulk")
        except Exception as e:
            bulk_df = None
            print(f"⚠️  BSE Bulk fetch exception: {e}")

        if bulk_df is not None and not bulk_df.empty:
            bulk_df.columns = bulk_df.columns.str.strip()
            filtered_bulk_df = _match_clients(
                bulk_df, 'Client Name', client_names_to_filter)
            if filtered_bulk_df.empty:
                dr = _date_range(bulk_df)
                msg = f"No deals matched filter. Total BSE bulk deals fetched: {len(bulk_df)}."
                if dr:
                    msg += f" Data date: {dr}."
                msg += f" {pulled_str}."
                dataframes[bulk_name] = pd.DataFrame({"Status": [msg]})
            else:
                dataframes[bulk_name] = filtered_bulk_df
        else:
            dataframes[bulk_name] = pd.DataFrame({"Status": [f"ERROR: BSE Bulk deals API failed or returned no data. {pulled_str}."]})
            print(f"⚠️  No data fetched for {bulk_name}")

        watchlist["watchlist_bse_bulk"] = _watchlist_sheet(
            bulk_df, "bse", "BSE bulk", pulled_str, _date_range)

        time.sleep(1)

        # Fetch BSE BLOCK DEALS via API
        block_name = 'bse_block'
        try:
            block_df = self.fetch_bse_deals_api("block")
        except Exception as e:
            block_df = None
            print(f"⚠️  BSE Block fetch exception: {e}")

        if block_df is not None and not block_df.empty:
            block_df.columns = block_df.columns.str.strip()
            filtered_block_df = _match_clients(
                block_df, 'Client Name', client_names_to_filter)
            if filtered_block_df.empty:
                dr = _date_range(block_df)
                msg = f"No deals matched filter. Total BSE block deals fetched: {len(block_df)}."
                if dr:
                    msg += f" Data date: {dr}."
                msg += f" {pulled_str}."
                dataframes[block_name] = pd.DataFrame({"Status": [msg]})
            else:
                dataframes[block_name] = filtered_block_df
        else:
            dataframes[block_name] = pd.DataFrame({"Status": [f"ERROR: BSE Block deals API failed or returned no data. {pulled_str}."]})
            print(f"⚠️  No data fetched for {block_name}")

        watchlist["watchlist_bse_block"] = _watchlist_sheet(
            block_df, "bse", "BSE block", pulled_str, _date_range)

        # Watchlist sheets go last so the investor sheets stay where they are.
        dataframes.update(watchlist)
        hits = sum(len(v) for k, v in watchlist.items()
                   if "Status" not in v.columns)
        print(f"\n✓ Watchlist ({len(STOCK_WATCHLIST)} stocks): {hits} deal(s) matched")

        dataframes["insider_trades"] = self.insider_trades_sheet()

        # Save to Excel
        if dataframes:
            timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
            filename = f"BULK_BLOCK_Deals_{timestamp}.xlsx"
            self.save_to_excel(dataframes, filename)
        else:
            print("\n❌ No data was scraped from any endpoint.")
            print("="*100 + "\n")

    def run_range(self, from_date, to_date, out_path=None):
        """Fetch deals in an inclusive window, filtered by superstar names and
        stock watchlist — identical filtering to the daily ``run()`` mode.

        Always writes an Excel file — unmatched filters produce one-row
        Status sheets (consistent with daily mode). Returns the sheet dict.
        """
        print(f"\n{'='*100}")
        print(f"RANGE MODE  {from_date:%d-%b-%Y} .. {to_date:%d-%b-%Y}")
        print(f"{'='*100}\n")

        pulled_str = f"Data pulled on {datetime.now().strftime('%d-%b-%Y %H:%M')}"
        range_str = f"{from_date:%d-%b-%Y} to {to_date:%d-%b-%Y}"

        from investor_registry import all_bulk_deal_names
        client_names_to_filter = all_bulk_deal_names()

        feeds = {}

        print("NSE (historical CSV archive + live snapshot):")
        feeds["nse_bulk"] = ("nse", "NSE bulk", "clientName",
                             self.nse_deals_window("bulk_deals", from_date, to_date))
        feeds["nse_block"] = ("nse", "NSE block", "clientName",
                              self.nse_deals_window("block_deals", from_date, to_date))

        print("\nBSE (range API):")
        feeds["bse_bulk"] = ("bse", "BSE bulk", "Client Name",
                             self.fetch_bse_deals_range("bulk", from_date, to_date))
        time.sleep(1)
        feeds["bse_block"] = ("bse", "BSE block", "Client Name",
                              self.fetch_bse_deals_range("block", from_date, to_date))

        sheets = {}
        for key, (_exch, label, name_col, df) in feeds.items():
            if df is not None and not df.empty:
                df.columns = df.columns.str.strip()
                filtered = _match_clients(df, name_col, client_names_to_filter)
                if filtered.empty:
                    dr = _date_range(df)
                    msg = (f"No deals matched filter. Total {label} deals "
                           f"fetched: {len(df)}.")
                    if dr:
                        msg += f" Data date: {dr}."
                    msg += f" {pulled_str}."
                    sheets[key] = pd.DataFrame({"Status": [msg]})
                else:
                    sheets[key] = filtered
            else:
                sheets[key] = pd.DataFrame({"Status": [
                    f"No {label} deals returned for {range_str}. {pulled_str}."]})

        for key, (exch, label, _name_col, df) in feeds.items():
            sheets[f"watchlist_{key}"] = _watchlist_sheet(
                df, exch, label, pulled_str, _date_range)

        sheets["insider_trades"] = self.insider_trades_sheet(from_date, to_date)

        name_hits = sum(len(v) for k, v in sheets.items()
                        if not k.startswith("watchlist_")
                        and k != "insider_trades"
                        and "Status" not in v.columns)
        wl_hits = sum(len(v) for k, v in sheets.items()
                      if k.startswith("watchlist_")
                      and "Status" not in v.columns)
        print(f"\n✓ Superstar filter ({len(client_names_to_filter)} names): "
              f"{name_hits} deal(s) matched")
        print(f"✓ Watchlist ({len(STOCK_WATCHLIST)} stocks): "
              f"{wl_hits} deal(s) matched")

        has_real = any("Status" not in v.columns for v in sheets.values())
        if not has_real:
            print("\n⚠  No deals matched any filter — writing Status-only sheets.")

        filename = out_path or (f"BULK_BLOCK_Range_{from_date:%d%m%Y}_"
                                f"{to_date:%d%m%Y}.xlsx")
        self.save_to_excel(sheets, filename)
        return sheets


class BSEScraperWithEmail(BSEScraper):
    """Extends BSEScraper to add email reporting after scraping."""

    def __init__(self, email_config=None):
        super().__init__()
        self._email_config = email_config or self._load_config_from_env()
        self._saved_dataframes = {}
        self._saved_filename = None
        self._dry_run = '--dry-run' in sys.argv

    @staticmethod
    def _load_config_from_env():
        to_addrs = [a.strip() for a in os.environ.get('EMAIL_TO', '').split(',') if a.strip()]
        # Prefer a daily-specific secret name if provided, otherwise fall back
        subject_prefix = os.environ.get('EMAIL_SUBJECT_PREFIX_DAILY') or os.environ.get('EMAIL_SUBJECT_PREFIX', 'Bulk & Block Deals Report')
        return {
            'smtp_server': os.environ.get('EMAIL_SMTP_SERVER', 'smtp.gmail.com'),
            'smtp_port': int(os.environ.get('EMAIL_SMTP_PORT', '587')),
            'from_addr': os.environ.get('EMAIL_FROM', ''),
            'to_addrs': to_addrs,
            'username': os.environ.get('EMAIL_USERNAME', ''),
            'password': os.environ.get('EMAIL_PASSWORD', ''),
            'use_tls': os.environ.get('EMAIL_USE_TLS', 'true').lower() != 'false',
            'subject_prefix': subject_prefix,
        }

    def save_to_excel(self, dataframes_dict, filename):
        self._saved_dataframes = dict(dataframes_dict)
        self._saved_filename = filename
        super().save_to_excel(dataframes_dict, filename)

    def run(self):
        super().run()
        if not self._saved_dataframes:
            print("\nNo data available for email report.")
            return
        if self._dry_run:
            self._generate_preview()
            return
        self.send_email()

    def _build_html_body(self):
        date_str = datetime.now().strftime('%d-%b-%Y %H:%M')
        total_deals = sum(len(df) for df in self._saved_dataframes.values() if df is not None and not df.empty)

        parts = [f"""
<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
body {{ font-family: Calibri, Arial, sans-serif; margin: 20px; color: #333; }}
h1 {{ color: #1F4E79; font-size: 22px; border-bottom: 2px solid #1F4E79; padding-bottom: 8px; }}
h2 {{ color: #2E75B6; font-size: 16px; margin-top: 25px; }}
.summary {{ background: #F2F7FB; padding: 12px 16px; border-left: 4px solid #2E75B6; margin-bottom: 20px; font-size: 13px; }}
table {{ border-collapse: collapse; width: 100%; margin-bottom: 20px; font-size: 12px; }}
th {{ background-color: #2E75B6; color: #FFFFFF; padding: 8px 10px; text-align: left; font-weight: 600; border: 1px solid #2068A0; }}
td {{ padding: 6px 10px; border: 1px solid #D6D6D6; }}
tr:nth-child(even) {{ background-color: #F2F2F2; }}
tr:hover {{ background-color: #E8F0FE; }}
.no-data {{ color: #999; font-style: italic; padding: 10px 0; }}
.badge {{ display: inline-block; background: #2E75B6; color: white; padding: 2px 8px; border-radius: 3px; font-size: 11px; margin-left: 8px; }}
.footer {{ margin-top: 30px; font-size: 11px; color: #888; border-top: 1px solid #ddd; padding-top: 10px; }}
</style>
</head>
<body>
<h1>Bulk &amp; Block Deals Report</h1>
<div class="summary">
<strong>Report Date:</strong> {date_str}<br>
<strong>Total Filtered Deals:</strong> {total_deals}
</div>
"""]

        for sheet_name, df in self._saved_dataframes.items():
            row_count = len(df) if df is not None and not df.empty else 0
            parts.append(f"<h2>{sheet_name} <span class=\"badge\">{row_count} deal(s)</span></h2>")
            if df is not None and not df.empty:
                parts.append(df.to_html(index=False, border=0, na_rep='-'))
            else:
                parts.append('<p class="no-data">No matching deals found for this category.</p>')

        parts.append(f"""
<div class="footer">
<p>This is an automated report. The Excel file is attached for reference.</p>
<p>Attachment: {os.path.basename(self._saved_filename) if self._saved_filename else 'N/A'}</p>
</div>
</body>
</html>
""")

        return '\n'.join(parts)

    def send_email(self):
        config = self._email_config
        required_keys = ['from_addr', 'to_addrs', 'username', 'password']
        missing = [k for k in required_keys if not config.get(k)]
        if missing:
            print(f"\nX Email not sent. Missing configuration: {', '.join(missing)}")
            print("Set environment variables: EMAIL_FROM, EMAIL_TO, EMAIL_USERNAME, EMAIL_PASSWORD")
            return False

        try:
            print(f"\n{'='*100}")
            print("Sending email report ...")
            print(f"{'='*100}\n")

            msg = MIMEMultipart('mixed')
            msg['From'] = config['from_addr']
            to_list = config['to_addrs']
            msg['To'] = ', '.join(to_list)
            msg['Subject'] = f"{config.get('subject_prefix', 'Bulk & Block Deals Report')} - {datetime.now().strftime('%d-%b-%Y')}"

            html_body = self._build_html_body()
            msg.attach(MIMEText(html_body, 'html', 'utf-8'))

            if self._saved_filename and os.path.exists(self._saved_filename):
                with open(self._saved_filename, 'rb') as fh:
                    part = MIMEBase('application', 'vnd.openxmlformats-officedocument.spreadsheetml.sheet')
                    part.set_payload(fh.read())
                    encoders.encode_base64(part)
                    part.add_header('Content-Disposition', f'attachment; filename="{os.path.basename(self._saved_filename)}"')
                    msg.attach(part)
                    print(f"i Attached: {self._saved_filename}")

            with smtplib.SMTP(config['smtp_server'], config['smtp_port']) as server:
                server.ehlo()
                if config.get('use_tls', True):
                    server.starttls()
                    server.ehlo()
                server.login(config['username'], config['password'])
                server.send_message(msg)

            print(f"i Email sent to: {', '.join(to_list)}")
            print('='*100)
            return True

        except smtplib.SMTPAuthenticationError:
            print("Email authentication failed. Check username/password.")
            print("For Gmail: use an App Password (not your regular password).")
            return False
        except smtplib.SMTPException as exc:
            print(f"SMTP error: {exc}")
            return False
        except Exception as exc:
            print(f"Error sending email: {exc}")
            traceback.print_exc()
            return False

    def _generate_preview(self):
        html = self._build_html_body()
        preview_file = 'email_preview.html'
        with open(preview_file, 'w', encoding='utf-8') as fh:
            fh.write(html)

        print('\n' + '='*80)
        print('DRY RUN - Email preview generated (not sent)')
        print('='*80)
        print(f" Subject    : {self._email_config.get('subject_prefix', 'Report')} - {datetime.now().strftime('%d-%b-%Y')}")
        print(f" Attachment : {self._saved_filename}")
        print(f" HTML preview : {os.path.abspath(preview_file)}")
        print(f" Body length : {len(html)} chars")
        for name, df in self._saved_dataframes.items():
            rows = len(df) if df is not None and not df.empty else 0
            print(f" • {name}: {rows} row(s)")
        print('='*80 + '\n')


def _parse_cli_date(value):
    """Parse a DD-MM-YYYY command-line date."""
    try:
        return datetime.strptime(value.strip(), "%d-%m-%Y")
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected DD-MM-YYYY, got {value!r}")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="NSE + BSE bulk and block deals. Daily by default; pass "
                    "--from/--to for a historical range dump.")
    parser.add_argument("--from", dest="from_date", type=_parse_cli_date,
                        help="range start, DD-MM-YYYY (inclusive)")
    parser.add_argument("--to", dest="to_date", type=_parse_cli_date,
                        help="range end, DD-MM-YYYY (inclusive)")
    parser.add_argument("--out", dest="out_path",
                        help="output .xlsx path for range mode")
    parser.add_argument("--dry-run", action="store_true",
                        help="daily mode: write an email preview, send nothing")
    args = parser.parse_args(argv)

    if bool(args.from_date) != bool(args.to_date):
        parser.error("--from and --to must be given together")

    if args.from_date:
        if args.from_date > args.to_date:
            parser.error("--from is later than --to")
        if args.out_path and not args.out_path.lower().endswith(".xlsx"):
            parser.error("--out must end in .xlsx")
        # Range mode deliberately skips the email subclass: a backfill is an
        # ad-hoc pull, not a daily alert.
        BSEScraper().run_range(args.from_date, args.to_date, args.out_path)
        return

    BSEScraperWithEmail().run()


if __name__ == '__main__':
    main()
