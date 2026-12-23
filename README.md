# Indian Market Analysis & Portfolio Toolkit

Automated daily market analysis pipeline for Indian equities. Covers bulk/block deals, FII flows, sector momentum, breakout scanning, forensic accounting, macro indicators, and full portfolio management — all orchestrated with a single command and delivered via email.

---

## Table of Contents

1. [Quick Start](#quick-start)
2. [Architecture](#architecture)
3. [Environment & Configuration](#environment--configuration)
   - [Replicating .venv / .vscode / .env](#replicating-venv--vscode--env)
4. [What Runs via run_all.py — and What Doesn't](#what-runs-via-run_allpy--and-what-doesnt)
5. [run_all.py — Main Orchestrator](#run_allpy--main-orchestrator)
6. [Standalone Analysis Scripts](#standalone-analysis-scripts)
7. [Portfolio System](#portfolio-system)
8. [Interactive Web Apps](#interactive-web-apps)
9. [Data Layer](#data-layer)
10. [Scheduling & Automation](#scheduling--automation)
11. [Output Files — Which Script Produces What](#output-files--which-script-produces-what)
12. [Inter-Module Dependencies](#inter-module-dependencies)
13. [Logging](#logging)
14. [Complete Command Reference](#complete-command-reference)

---

## Quick Start

```bash
cd /Users/ankit.srivastava/Documents/Analysis

# Create the venv (Python 3.11), upgrade the installer, and install EVERY
# requirements*.txt in the project (root + tradingcharts/ + any future ones)
# in a single pip resolver pass — avoids version conflicts from sequential
# installs:
python3.11 -m venv .venv && .venv/bin/python -m pip install -U pip setuptools wheel && \
  .venv/bin/python -m pip install $(find . -path ./.venv -prune -o -path ./venv -prune -o -name 'requirements*.txt' -print | sed 's/^/-r /')

source .venv/bin/activate

# Additional deps not in requirements.txt (install manually if missing):
pip install smartapi-python pyotp fpdf2 PyPDF2 httpx numpy

# Configure credentials — no .env.example is shipped; create .env yourself
# (see "Replicating .venv / .vscode / .env" below for a ready-to-paste template).

# Run everything (market closed, so no email):
python3 run_all.py --no-email

# Portfolio analysis:
python3 portfolio/portfolio_run_all.py --no-email
```

> **Virtualenv note:** the project's canonical environment is **`.venv`
> (Python 3.11)**. A legacy `venv/` (Python 3.9) may also be present as a
> fallback; prefer `.venv`. Both are gitignored.

---

## Architecture

```
┌─────────────────────────────────────────────────────────────────────────┐
│                         ORCHESTRATORS                                    │
│  run_all.py (9 market scenarios)   portfolio/portfolio_run_all.py (10)   │
└────────────┬───────────────────────────────────────┬────────────────────┘
             │                                       │
     ┌───────▼───────┐                     ┌────────▼────────┐
     │ Market Scripts │                     │ Portfolio Mods  │
     │  BulkBlock     │                     │ portfolio_tracker│
     │  custom_sector │                     │ position_health │
     │  fii_flows     │                     │ sl_target_tracker│
     │  fii_sector    │                     │ risk_metrics    │
     │  sector_mom    │                     │ corr_clusters   │
     │  nse_ready_sec │                     │ pledge_promoter │
     │  rrg_chart     │                     │ mf_overlap      │
     └───────┬───────┘                     │ events_calendar │
             │                              │ premarket_dash  │
             │                              └────────┬────────┘
             │                                       │
     ┌───────▼───────────────────────────────────────▼──────┐
     │                   DATA LAYER                          │
     │  data_provider.py (Angel One → jugaad-data → yfinance)│
     │  angel_client.py  (SmartAPI session + scrip master)   │
     │  ohlcv_cache.py   (daily bars on disk, in front of    │
     │                    Angel; newest closed sessions      │
     │                    topped up by bhavcopy_topup.py     │
     │                    from NSE's one-file bhavcopy)      │
     └──────────────────────────────────────────────────────┘
             │
     ┌───────▼───────┐
     │  email_sender  │  (SMTP delivery of reports)
     └───────────────┘
```

**Four independent subsystems** share the same data layer and email layer:

| Subsystem | Entry point | Cadence |
|---|---|---|
| **Daily market sweep** (9 scenarios) | `run_all.py` | Mon–Fri 18:00 IST (launchd) |
| **Breakout scanner** | `breakout_scanner_angel.py` | On demand |
| **Single-stock deep PDF** | `forensic_accounting.py` | On demand |
| **Portfolio analysis** (10 scenarios) | `portfolio/portfolio_run_all.py` | On demand |

---

## Repository Layout

```
Analysis/
├── run_all.py                    # Master orchestrator (9 scenarios)
├── scripts/
│   └── run_market_analysis.sh    # launchd wrapper: cd / venv / .env / log
│
├── BulkBlock.py                  # NSE+BSE bulk/block deals + insider trades (scenario 1)
├── custom_sector_index.py        # Equal-weighted sector indices (scenario 2)
├── fii_flows.py                  # FII daily equity cash flows (scenario 3)
├── fii_sector_flows.py           # FII fortnightly sector flows (scenario 4)
├── sector_momentum.py            # Comparative RS per sector (scenario 5)
├── nse_ready_sectors.py          # Comparative RS on official NSE sector indices, self-contained provider (scenario 6)
├── rrg_chart.py                  # Relative Rotation Graph (scenario 7)
├── sector_breadth.py             # Sector breadth + Valuation tab (scenario 8)
├── stage_analysis.py             # Weinstein stage analysis + Mansfield RS (scenario 9)
│
├── fii_stake_tracker.py          # FII quarterly stake streaks (standalone, run quarterly)
├── sector_rotation.py            # Sector rotation model → Output/sector_rotation.{html,xlsx} (standalone)
├── breakout_scanner_angel.py     # Pre-breakout scanner (standalone)
├── breakout_validation.py        # Walk-forward test of the scanner vs a random control (standalone)
├── fno_max_oi.py                 # F&O Max OI strike scanner (standalone)
├── india_macro.py                # India macro dashboard (standalone)
├── forensic_accounting.py        # Single-stock forensic PDF report (standalone)
├── ipo_listing_gainers.py        # IPO >=50% gainers + FULL anchor-investor lists (standalone)
├── valuation_screen.py           # Holdings-wide fair value (standalone + portfolio scenario 10; also feeds the Breadth tab)
├── backfill_history.py           # One-off: deepen the OHLCV cache to Angel's full history (standalone)
├── cache_cleanup.py              # One-off: clean legacy OHLCV cache files (standalone)
│
├── data_provider.py              # Unified OHLCV router (Angel→jugaad→yfinance)
├── angel_client.py               # Angel One SmartAPI session + scrip-master
├── screener_client.py            # Shared Screener.in client (one login, one cache, one rate limiter)
├── tickertape_client.py          # Tickertape API client
├── exchange_http.py              # Shared NSE/BSE HTTP sessions (BulkBlock, IPO, sector index)
├── investor_registry.py          # Tracked-investor registry (BulkBlock, fii_stake_tracker)
├── llm_client.py                 # LLM JSON helper used by the scanner, stage_analysis, etc.
├── valuation_models.py           # Valuation maths (DCF, P/B-ROE)
├── valuation_inputs.py           # Per-stock inputs for valuation_models
├── breakout_labels.py            # Outcome labelling used by breakout_validation
├── ohlcv_cache.py                # 2-tier incremental daily-bar cache in front of Angel
├── bhavcopy_topup.py             # Fills the cache's newest closed sessions from NSE's daily bhavcopy
├── email_sender.py               # SMTP helper (Gmail App Password)
│
├── portfolio/                    # Portfolio analysis subsystem
│   ├── portfolio_run_all.py      # Portfolio orchestrator (10 scenarios)
│   ├── portfolio_tracker.py      # P&L, sector exposure, concentration
│   ├── position_health.py        # DMA/RSI/drawdown technical scan
│   ├── sl_target_tracker.py      # SL/Target hit alerts
│   ├── risk_metrics.py           # Beta, VaR, Sharpe, MDD
│   ├── correlation_clusters.py   # Return-correlation pairs & clusters
│   ├── pledge_promoter.py        # Pledge % + promoter holding flags
│   ├── mf_overlap.py             # MF crowding overlap
│   ├── events_calendar.py        # Corp events for owned names
│   ├── premarket_dashboard.py    # Global cues, FX, breadth
│   ├── holdings_loader.py        # Parse broker holdings xlsx
│   ├── _prices.py                # Shared price-fetch helper
│   ├── holdings_meta.csv         # User SL/Target levels per position
│   └── mf_holdings.csv           # MF holdings context
│
├── tradingcharts/                # Browser charting dashboard (Flask, port 5050)
│   ├── app.py                    # REST API + live ticks (Angel WS) + state
│   ├── insider.py                # NSE + BSE insider-trade sync/lookup (Insider indicator)
│   ├── run.py / run.sh / run.bat # Cross-platform launchers
│   ├── requirements.txt          # flask, flask-cors, waitress, pandas
│   ├── RULES.md                  # Charting engineering rules (nine pillars)
│   ├── static/                   # Single-page frontend (index.html, drawing-tools.js)
│   ├── state/state.json          # Server-side persisted UI state
│   ├── logs/                     # Per-day app logs
│   └── multiscreen/              # Sidecar: 4 isolated workspaces (port 5051)
│       ├── server.py             # Reverse-proxy + per-workspace state
│       ├── run.py, shim.js       # Launcher + localStorage namespacing
│       └── state/<wsid>.json     # default / ws2 / ws3 / ws4
├── screener/                     # Screener.in-backed valuation/financials app (Flask, port 5052)
│   ├── app.py                    # Scrapes Screener.in → financial time-series API
│   ├── run.py                    # Launcher
│   ├── state/state.json          # Persisted UI state
│   └── static/                   # Frontend (reuses tradingcharts assets)
│
├── index_constituents.json       # Static sector → ticker mapping
├── fii_equity_cache.csv          # Cached FII daily flows (incremental)
├── fii_oi_cache.csv              # Cached FII derivatives OI (incremental)
├── .angel_scrip_master.json      # Cached Angel scrip master (~25 MB, weekly TTL)
│
├── requirements.txt              # Python dependencies
├── rules.md                      # Trading rules / methodology notes
├── TRADING_STRATEGY.md           # Strategy documentation
├── README.md                     # ← this file
│
├── data/                         # Data storage
│   ├── india_macro/              # 28 indicator CSVs (append-only)
│   ├── backtest/                 # Cached OHLCV parquets + backtest result JSONs
│   ├── ipo/                      # Append-only IPO feed ledgers (NSE + BSE) + run_timings / drift logs
│   ├── bhavcopy/                 # NSE equity bhavcopy, one CSV per session (kept permanently)
│   └── bulkblock/                # Cached bulk/block deal data
├── logs/                         # Per-run pipeline logs (auto-pruned 30d)
├── Output/                       # Breakout scanner outputs, review archives
│   └── WeekN/                    # Weekly breakout snapshots
├── .cache/                       # Misc fetch caches (NSE API, Screener.in, IPO pages / OCR)
├── .ohlcv_cache/                 # Daily-bar cache: one gzipped CSV per (symbol, interval)
├── .vscode/settings.json         # Editor: python.terminal.useEnvFile + envFile
├── .venv/                        # Canonical virtualenv — Python 3.11 (gitignored)
├── venv/                         # Legacy virtualenv — Python 3.9, optional fallback (gitignored)
│
├── .github/workflows/*.ymlaaa        # Cloud-schedule workflows, currently DISABLED (see GitHub Actions below)
└── .env                          # Secrets (gitignored): ANGEL_*, EMAIL_*
```

---

## Environment & Configuration

### `.env` File (Required)

| Variable | Purpose |
|----------|---------|
| `ANGEL_API_KEY` | Angel One SmartAPI key |
| `ANGEL_CLIENT_CODE` | Angel One client code |
| `ANGEL_PIN` | Angel One MPIN |
| `ANGEL_TOTP_SECRET` | Angel One TOTP secret (for pyotp) |
| `EMAIL_SMTP_SERVER` | SMTP server (default: `smtp.gmail.com`) |
| `EMAIL_SMTP_PORT` | SMTP port (default: `587`) |
| `EMAIL_USE_TLS` | `true` / `false` (default: `true`) |
| `EMAIL_FROM` | Sender email address |
| `EMAIL_SENDER_NAME` | Display name (default: `Market Analysis Bot`) |
| `EMAIL_TO` | Comma-separated recipient addresses |
| `EMAIL_USERNAME` | SMTP login (defaults to `EMAIL_FROM`) |
| `EMAIL_PASSWORD` | SMTP password / app-specific password |
| `EMAIL_SUBJECT_PREFIX` | Email subject prefix |
| `SCREENER_USER` | Screener.in login (for fii_stake_tracker fallback) |
| `SCREENER_PASS` | Screener.in password |
| `DATA_GOV_IN_API_KEY` | data.gov.in OGD API key (optional, for india_macro) |

### `requirements.txt`

```
requests, beautifulsoup4, pandas, openpyxl, nsepython, plotly,
jugaad-data, yfinance, xlrd>=2.0.1, pdfplumber, python-dotenv
```

Additional (install manually): `smartapi-python`, `pyotp`, `fpdf2`, `PyPDF2`, `httpx`, `numpy`

The web apps have their own deps in `tradingcharts/requirements.txt`
(`flask`, `flask-cors`, `waitress`, `pandas`). The Quick Start one-liner installs
every `requirements*.txt` in the project in a single resolver pass.

### `.env` Example

```ini
# Angel One (required for OHLCV via SmartAPI)
ANGEL_API_KEY=...
ANGEL_CLIENT_CODE=...
ANGEL_PIN=...
ANGEL_TOTP_SECRET=...

# Email (Gmail App Password — NOT your account password)
EMAIL_FROM=you@gmail.com
EMAIL_TO=recipient1@example.com,recipient2@example.com
EMAIL_USERNAME=you@gmail.com
EMAIL_PASSWORD=<16-char-app-password>
EMAIL_SMTP_SERVER=smtp.gmail.com
EMAIL_SMTP_PORT=587
EMAIL_USE_TLS=true
EMAIL_SUBJECT_PREFIX=Daily Market Analysis Report

# Screener.in (for FII stake tracker fallback + breakout scanner)
SCREENER_USER=...
SCREENER_PASS=...

# data.gov.in (optional — for india_macro OGD fetcher)
DATA_GOV_IN_API_KEY=...
```

Generate a Gmail App Password at <https://myaccount.google.com/apppasswords>
(requires 2-Step Verification). If `EMAIL_*` is not set, `run_all.py`
still completes and writes all files — it just skips the email step.

### VS Code — Terminal `.env` Injection

`.vscode/settings.json` enables the Python extension to load `.env` variables
into integrated terminals automatically:

```json
{
  "python.terminal.useEnvFile": true,
  "python.envFile": "${workspaceFolder}/.env"
}
```

With this, running scripts directly in the terminal (e.g. `.venv/bin/python
run_all.py`) sees `ANGEL_*` / `EMAIL_*` / `SCREENER_*` without manual `export`.
Injection applies only to terminals opened **after** the setting is enabled —
reopen existing terminals to pick it up.

---

## Replicating .venv / .vscode / .env

None of these three are committed (all gitignored). Recreate them exactly as
follows on a fresh checkout.

### 1. `.venv/` — Virtual Environment (Python 3.11)

The canonical interpreter is **Python 3.11** (currently 3.11.15). Create the
venv, upgrade the installer, then install every `requirements*.txt` in the repo
in **one** pip resolver pass (root + `tradingcharts/`), plus the manual extras:

```bash
cd /Users/ankit.srivastava/Documents/Analysis

python3.11 -m venv .venv
.venv/bin/python -m pip install -U pip setuptools wheel
.venv/bin/python -m pip install \
  $(find . -path ./.venv -prune -o -path ./venv -prune -o -name 'requirements*.txt' -print | sed 's/^/-r /')

# Extras not pinned in any requirements file:
.venv/bin/python -m pip install smartapi-python pyotp fpdf2 PyPDF2 httpx numpy

source .venv/bin/activate
```

Requirements files installed by the one-liner:
- `requirements.txt` (root — analysis pipeline)
- `tradingcharts/requirements.txt` (`flask`, `flask-cors`, `waitress`, `pandas`)

> If `python3.11` is not on PATH, install it (`brew install python@3.11`) or use
> your 3.11 binary's full path. A legacy `venv/` (Python 3.9) may coexist as a
> fallback, but `.venv` is authoritative.

### 2. `.vscode/settings.json` — Editor `.env` Injection

Create `.vscode/settings.json` with exactly these two keys so the Python
extension auto-loads `.env` into integrated terminals and the interpreter:

```json
{
  "python.terminal.useEnvFile": true,
  "python.envFile": "${workspaceFolder}/.env"
}
```

Then select the interpreter `./.venv/bin/python` via **Python: Select
Interpreter**. Only terminals opened **after** enabling this pick up the vars —
reopen existing ones.

### 3. `.env` — Secrets (no `.env.example` is shipped)

Create `.env` in the project root. The **required** keys (present in the working
setup) are Angel One + Screener.in; `DATA_GOV_IN_API_KEY` is optional (only for
`india_macro` OGD fetches). Paste and fill:

```ini
# ── Angel One SmartAPI (required — primary OHLCV) ──
ANGEL_API_KEY=
ANGEL_CLIENT_CODE=
ANGEL_PIN=
ANGEL_TOTP_SECRET=

# ── Screener.in (required — fii_stake fallback, breakout scanner, screener app) ──
SCREENER_USER=
SCREENER_PASS=

# ── data.gov.in OGD (optional — india_macro only) ──
DATA_GOV_IN_API_KEY=
```

**Email is optional.** The current `.env` contains **no `EMAIL_*` keys**, so the
pipeline runs and writes all files but **skips email delivery**. To enable
email, add the `EMAIL_*` block from the [`.env` Example](#env-example) above
(Gmail requires a 16-char App Password, not your account password).

Quick verification after creating all three:

```bash
source .venv/bin/activate
python -c "import pandas, openpyxl, flask; print('deps OK')"
python -c "import os,dotenv; dotenv.load_dotenv(); print('env keys:', sorted(k for k in os.environ if k.startswith(('ANGEL_','SCREENER_','EMAIL_','DATA_GOV'))))"
```

---

## What Runs via run_all.py — and What Doesn't

The single most common source of confusion in this repo. **Only 9 scenarios
(9 of the 33 root `.py` files) execute inside `run_all.py`.** Everything else must
be invoked explicitly — nothing schedules it for you.

### Runs INSIDE `run_all.py` (9 scenarios)

Invoked as imported functions, not subprocesses. Each is wrapped in try/except,
so one failure never aborts the pipeline. Their standalone Excel files are
deleted after capture — only the unified workbook survives. Every one of these
modules also has its own `__main__`, so it can be run alone too.

| # | Scenario name (`--skip`) | Module | Contributes to the unified workbook |
|---|---|---|---|
| 1 | `bulk_block` | `BulkBlock.py` | `BulkBlock`, `Watchlist`, `Insider Trades` |
| 2 | `sector_index` | `custom_sector_index.py` | `Sector Idx OHLC` + chart |
| 3 | `fii_flows` | `fii_flows.py` | chart only |
| 4 | `fii_sector_flows` | `fii_sector_flows.py` | chart only |
| 5 | `sector_momentum` | `sector_momentum.py` | feeds `Sector RS Ranking` + chart |
| 6 | `nse_sector_rs` | `nse_ready_sectors.py` | feeds `Sector RS Ranking` + chart |
| 7 | `rrg` | `rrg_chart.py` | chart only |
| 8 | `sector_breadth` | `sector_breadth.py` | chart only ("Breadth" tab, incl. the Valuation sub-tab) |
| 9 | `stage_analysis` | `stage_analysis.py` | `Stage Sectors`, `Stage Stocks`, `Stage Transitions`, `Stage Narrative` + chart |

Which sheets reach the workbook is controlled by `EXCLUDED_SHEETS` in
`run_all.py`; chart-only data is left out of the Excel on purpose.

### Runs INDIRECTLY (imported by the scenarios above, never scheduled alone)

| Module | Pulled in by | Note |
|---|---|---|
| `valuation_screen.py`, `valuation_models.py`, `valuation_inputs.py` | `sector_breadth.py` | Feed the Breadth tab's Valuation sub-tab. `valuation_screen.py` is also a standalone script and portfolio scenario 10. |
| `exchange_http.py` | `BulkBlock.py`, `custom_sector_index.py`, `ipo_listing_gainers.py` | Shared NSE/BSE sessions |
| `investor_registry.py` | `BulkBlock.py`, `fii_stake_tracker.py` | Tracked-investor lists |
| `llm_client.py`, `screener_client.py`, `tickertape_client.py` | `stage_analysis.py`, the scanner, forensic and others | API / LLM helpers |

### Does NOT run via `run_all.py` — manual invocation only

| Script | Why it is separate | Cadence |
|---|---|---|
| `fii_stake_tracker.py` | FII holdings are disclosed quarterly. **Not called by `BulkBlock.py` or `run_all.py`.** Its history file feeds `sector_rotation.py` | Quarterly (3–4 weeks after a quarter-end) |
| `sector_rotation.py` | Own model, own `Output/sector_rotation.{html,xlsx}` | On demand |
| `breakout_scanner_angel.py` | Heavy, long-running; its own pipeline | Weekly |
| `breakout_validation.py` | Walk-forward test of the scanner (uses `breakout_labels.py`) | On demand |
| `ipo_listing_gainers.py` | Needs you to supply anchor filings | On demand |
| `fno_max_oi.py` | Expiry-cycle specific | Weekly/monthly |
| `india_macro.py` | Monthly data cadence, not daily | Monthly |
| `forensic_accounting.py` | Single-stock, argument-driven | On demand |
| `valuation_screen.py` | Holdings-wide valuation sheet | On demand |
| `backfill_history.py`, `cache_cleanup.py` | One-off OHLCV cache maintenance | As needed |
| `portfolio/portfolio_run_all.py` | Separate 10-scenario orchestrator | On demand |
| `tradingcharts/`, `screener/` | Long-lived web servers | Always-on / on demand |

### Library modules (never run directly)

`data_provider.py`, `angel_client.py`, `ohlcv_cache.py`, `email_sender.py`,
`exchange_http.py`, `investor_registry.py`, `llm_client.py`, `tickertape_client.py`,
`breakout_labels.py`, `valuation_models.py`, `valuation_inputs.py`,
`portfolio/holdings_loader.py`, `portfolio/_prices.py`. Importing them is the
only intended use (some, such as `screener_client.py`, have a small `__main__` for self-tests).

> **`india_macro` naming trap:** older comments call it "Scenario 8". It is
> **not** in `run_all.py` and never has been — scenario 8 is `sector_breadth`.
> Run `india_macro.py` yourself.

---

## run_all.py — Main Orchestrator

The command-centre script that runs all market analysis scenarios in sequence.

### Usage

```bash
python3 run_all.py                           # run all 9 scenarios + send email
python3 run_all.py --no-email                # run all, skip email
python3 run_all.py --skip bulk_block rrg     # skip specific scenarios
```

### CLI Options

| Flag | Effect |
|------|--------|
| `--no-email` | Run analysis but do not send email |
| `--skip <names>` | Skip listed scenarios (space-separated) |

### Available Scenario Names (for `--skip`)

`bulk_block`, `sector_index`, `fii_flows`, `fii_sector_flows`, `sector_momentum`, `nse_sector_rs`, `rrg`, `sector_breadth`, `stage_analysis`

### Execution Order

Scenarios are listed below in **output order** (`ALL_SCENARIOS`: workbook sheet
order and chart tab order). They are *executed* in `EXECUTION_ORDER` (widest
download window first, as a cache optimisation), which never changes the output.

| # | Scenario | Module | What It Does |
|---|----------|--------|--------------|
| 1 | `bulk_block` | `BulkBlock.py` | NSE+BSE bulk/block deals (superstar-client and stock-watchlist filters) + insider trades |
| 2 | `sector_index` | `custom_sector_index.py` | Custom equal-weighted sector indices (chart + `Sector Idx OHLC`) |
| 3 | `fii_flows` | `fii_flows.py` | Daily FII equity cash flows (chart only) |
| 4 | `fii_sector_flows` | `fii_sector_flows.py` | Fortnightly FII sector-wise flows (chart only) |
| 5 | `sector_momentum` | `sector_momentum.py` | Comparative RS on custom baskets (chart; ranking merged into `Sector RS Ranking`) |
| 6 | `nse_sector_rs` | `nse_ready_sectors.py` | Comparative RS on official NSE sector indices (chart; ranking merged into `Sector RS Ranking`) |
| 7 | `rrg` | `rrg_chart.py` | Relative Rotation Graph (chart only) |
| 8 | `sector_breadth` | `sector_breadth.py` | Sector breadth + Valuation sub-tab (chart only; the Comparative RS table is injected after all scenarios finish) |
| 9 | `stage_analysis` | `stage_analysis.py` | Weinstein stage analysis (`Stage Sectors/Stocks/Transitions/Narrative` + chart) |

### Output

- **`market_analysis_report.xlsx`** — the unified workbook, written to the project
  root. Chart-only data is excluded (see `EXCLUDED_SHEETS` in `run_all.py`), so
  it is small: the latest run had 9 sheets — `BulkBlock`, `Watchlist`,
  `Sector RS Ranking`, `Insider Trades`, `Sector Idx OHLC`, `Stage Sectors`,
  `Stage Stocks`, `Stage Transitions`, `Stage Narrative`.
  - `Sector RS Ranking` merges the custom-sector and NSE-official rankings (a
    `Source` column tells them apart). Each carries RS vs Nifty 500 for the last
    5 weekly snapshots plus `RS Change 4w`, which is the sort key.
- 8 interactive HTML charts (`custom_sector_index`, `fii_flows`,
  `fii_sector_flows`, `sector_momentum`, `nse_sector_rs`, `rrg`, `sector_breadth`,
  `stage_analysis`) are built per scenario, embedded into `market_charts.html`,
  and the individual files are then **deleted**.
- `market_charts.html` — combined tabbed HTML embedding all 8 charts in iframes
- Email with the workbook + `market_charts.html` attached (unless `--no-email`)

> **`BULK_BLOCK_Deals_<timestamp>.xlsx` is NOT produced by `run_all.py`.** That
> file comes from running `BulkBlock.py` **standalone**. Inside the pipeline a
> `_CapturingScraper` subclass suppresses it and folds the data into
> `market_analysis_report.xlsx` instead. Every sub-module's standalone Excel is
> deleted after capture, so the unified workbook is the only one left on disk.

### Notes

- `breakout_scanner_angel.py` is **not** part of run_all.py — run independently.
- `india_macro.py`, `sector_rotation.py` and `fii_stake_tracker.py` also run independently.
- `forensic_accounting.py` is always standalone.
- Each scenario is wrapped in try/except — a single failure does not abort the pipeline.

---

## Standalone Analysis Scripts

### BulkBlock.py — Bulk & Block Deal Scraper

**Purpose:** Scrapes NSE and BSE for bulk and block deals, filters them by known superstar/HNI investor names and by a stock watchlist, and adds an `insider_trades` sheet. Two modes: **daily** (latest session; this is what `run_all.py` drives) and **range** (any historical window).

**Workflow (daily):**
1. Fetch NSE bulk + block deals (single-day snapshot endpoint) and BSE bulk + block deals
2. Normalise both feeds onto one schema per exchange
3. Filter the same four feeds two ways: by the superstar client names in `investor_registry.py` (who traded?) and by the hardcoded `STOCK_WATCHLIST` (what was traded?)
4. Add an `insider_trades` sheet: NSE insider (PIT Form C) and SAST Reg 29 filings of the last 30 days for tracked HNIs and owned companies, tagged `HNI` / `OWNED` / `HNI+OWNED` (see the INSIDER TRADES section in the `BulkBlock.py` docstring)
5. Save the Excel workbook, build an HTML email preview and send it (not under `run_all.py`)

> `fii_stake_tracker.py` is **not** called from here — it is a separate quarterly script.

**Output:**
- Daily: `BULK_BLOCK_Deals_<timestamp>.xlsx` — 9 sheets: `nse_bulk`, `nse_block`, `bse_bulk`, `bse_block` (investor filter), `watchlist_nse_bulk`, `watchlist_nse_block`, `watchlist_bse_bulk`, `watchlist_bse_block` (scrip filter), `insider_trades`
- Range: `BULK_BLOCK_Range_<from>_<to>.xlsx` — same 9 sheets, no email

**CLI Options:**

| Flag | Effect |
|------|--------|
| `--dry-run` | Daily mode: scrape and report without writing the Excel file or emailing |
| `--from DD-MM-YYYY` / `--to DD-MM-YYYY` | Range mode; both ends inclusive |
| `--out PATH` | Range mode: output filename |

**Usage:**
```bash
python3 BulkBlock.py                                      # daily, Excel + email
python3 BulkBlock.py --dry-run                            # scrape only, no file written
python3 BulkBlock.py --from 01-06-2026 --to 11-09-2026    # range dump
```

---

### breakout_scanner_angel.py — Pre-Breakout Screener

**Purpose:** Scanner that identifies stocks approaching fractal pivot resistance with volume compression (VCP/W-pattern/cup-handle), scored by Mansfield Relative Strength vs Nifty 500.

**Universe:** Screener.in — a saved Screener.in query URL (configurable via `--screener-url`).

**Key Features:**
- Fractal pivot resistance detection (5-bar pivots)
- Pattern recognition: VCP (Volatility Contraction Pattern), W-Pattern, Cup-and-Handle
- Mansfield Relative Strength scoring vs Nifty 500 (^CRSLDX)
- Hard gates: Stage 2 trend, not extended from entry, recent R-test, base width, RS rising over 50 days

**CLI Options:**

| Flag | Default | Effect |
|------|---------|--------|
| `--max` | `0` (no cap) | Max symbols in the universe |
| `--min-score` | `50` (`WATCHLIST_MIN_SCORE`) | Minimum breakout score to include |
| `--lookback` | `252` (`LOOKBACK_DAYS`) | Trading days of history considered (~1 year) |
| `--high-conviction` | off | Only show high-conviction setups |
| `--screener-url` | built-in | Custom Screener.in query URL |
| `--symbols-csv` | `""` | CSV file with symbols to scan (bypasses the screener universe) |
| `--out-tag` | `""` | Custom suffix for output files |
| `--minervini-universe` | `cache` | Universe for Sheet 4: `cache` (full NSE+BSE cache + index constituents) or `screener` (reuse the screener list) |
| `--skip-minervini` | off | Skip Sheet 4 entirely — keeps the run fast |
| `--no-strict` | off | Disable hard gate filtering |

**Output:**
- `breakout_watchlist.xlsx` (4 sheets: Screener Data, Screener Breakouts, Energy Expansion, MinerviniTrend)
- TradingView watchlist file: `tv_breakouts_combined.txt`

**Sheet 4 — MinerviniTrend (Trend Template):** an independent screen run over a
**wide NSE+BSE universe**, completely decoupled from the screener list. A stock
is listed only if it passes **all eight** criteria:

| # | Criterion |
|---|-----------|
| 1 | Price above the 150-day MA |
| 2 | Price above the 200-day MA |
| 3 | 150-day MA above the 200-day MA |
| 4 | 200-day MA higher than it was ~1 month (21 sessions) ago |
| 5 | Price above the 50-day MA |
| 6 | Price ≥ 25% above the 52-week low |
| 7 | Price within 25% of the 52-week high |
| 8 | RS rating ≥ 70 |

*Universe* (`--minervini-universe cache`, the default) is the union of every
ticker in the on-disk `.ohlcv_cache` (recovered from the cache filename and
verified against its embedded sha1) and every constituent in
`index_constituents.json` — ~3,400 names (~2,820 NSE + ~575 BSE). Bare symbols
are normalised to `.NS`; `^` index series are dropped. Bars are refreshed
incrementally through `ohlcv_cache`, so only missing tail bars hit the API.

Names whose newest bar lags the universe's latest session by more than
`MINERVINI_MAX_STALE_DAYS` (7) are dropped — the cache retains delisted and
suspended scrips whose MAs and 52-week range would otherwise be frozen at a
stale date. Names with under a year of history are skipped outright.

**Liquidity floor.** The Trend Template says nothing about tradability, so a
sub-rupee scrip with a rising 200-DMA would otherwise qualify as a "buy
candidate" you could never fill. Names are dropped unless they close at
≥ `MINERVINI_MIN_PRICE` (₹10) **and** their median `MINERVINI_TURNOVER_DAYS`
(20) day traded value is ≥ `MINERVINI_MIN_TURNOVER` (₹1 crore). This filter runs
*before* the RS percentile is computed, so erratic illiquid movers cannot
distort the ranking of the tradable names.

The `ideal` column flags names that also clear the stricter preferences
(RS ≥ 80, ≥ 100% above the 52-week low, within 15% of the 52-week high).
`ma200_rising_days` reports the 200-DMA's consecutive up-day streak.

> **Note:** `nse_ready_sectors.py` is **not** a universe source. It holds Nifty
> *sector index* closes only and carries no stock-level constituents, so it has
> no stocks to contribute to this screen.

Two caveats worth knowing:
- **RS rating is a percentile across the scanned universe.** It is the IBD
  weighting `2·(P/P₆₃) + P/P₁₂₆ + P/P₁₈₉ + P/P₂₅₂` ranked onto a 1–99 scale. With
  the default wide universe this is a genuine broad-market ranking; with
  `--minervini-universe screener` it is ranked against a pre-filtered strong
  list and is far less meaningful.
- A full run refreshes ~3,400 tickers against a 3 req/sec API cap, so expect
  roughly 20+ minutes. Use `--skip-minervini` for a fast breakout-only run.

**Usage:**
```bash
python3 breakout_scanner_angel.py
python3 breakout_scanner_angel.py --high-conviction --min-score 60
python3 breakout_scanner_angel.py --max 300 --lookback 252
python3 breakout_scanner_angel.py --symbols-csv my_list.csv --no-strict
```

---

### custom_sector_index.py — Equal-Weighted Sector Indices

**Purpose:** Builds custom equal-weighted sector indices from a JSON constituents file, fetches 1 year of prices, normalises to base 1000, and produces a time-series chart.

**Input:** `index_constituents.json` — Defines sector names and their constituent symbols.

**CLI Options:**

| Flag | Default | Effect |
|------|---------|--------|
| `-c` | `index_constituents.json` | Path to constituents file |
| `-o` | — | Output file prefix |

**Output:** `custom_sector_index_chart.html` (interactive Plotly chart) + `.xlsx` workbook

**Usage:**
```bash
python3 custom_sector_index.py
python3 custom_sector_index.py -c my_sectors.json -o custom
```

---

### fii_flows.py — FII Daily Cash Flows

**Purpose:** Fetches daily FII/FPI equity cash flow data from NSDL and NSE, caches historically, and produces a 3-panel time-series chart (gross buy, gross sell, net).

**Data Sources:** NSDL FPI daily data + NSE FII activity

**CLI Options:**

| Flag | Effect |
|------|--------|
| `--refresh` | Force re-fetch (ignore cache) |
| `-o` | Output file prefix |

**Output:** `fii_flows_chart.html` (3-panel Plotly chart) + `.xlsx`

**Cache:** `fii_equity_cache.csv` (append-only, deduped by date)

---

### fii_sector_flows.py — FII Sector-Wise Fortnightly Flows

**Purpose:** Fetches fortnightly sector-wise FII/FPI allocation data from NSDL and produces a horizontal bar chart showing net flows per sector.

**CLI Options:**

| Flag | Effect |
|------|--------|
| `-o` | Output file prefix |

**Output:** `fii_sector_flows_chart.html` + `.xlsx`

---

### sector_momentum.py — Sector Comparative RS Rankings

**Purpose:** Computes comparative Relative Strength for each custom sector index vs Nifty 50 (NIFTYBEES proxy). Ranks sectors by momentum and produces a multi-line RS time-series chart.

> **Not Mansfield RS.** Both series are rebased to 100 on the first bar of the loaded window, so RS is cumulative out/under-performance *since that date* and every level shifts if the window moves. Use it to rank sectors against each other over a chosen window. For a window-independent, zero-anchored entry gate (`ratio / 52-week SMA of ratio − 1`) use `stage_analysis.mansfield_rs`.

**Benchmark:** Nifty 50 (correct for sector-level comparison)

**CLI Options:**

| Flag | Effect |
|------|--------|
| `-o` | Output file prefix |

**Output:** `sector_momentum_chart.html` + `.xlsx` with RS Ranking sheet (appended to BulkBlock Excel by run_all.py). The HTML has one view, each sector's RS vs both Nifty 500 and Nifty MidSmall 400; the separate "RS vs Nifty 500" and "RS vs Nifty MidSmall 400" sub-tabs were removed (the same applies to `nse_sector_rs_chart.html`). If MidSmall 400 data is missing, the single "RS vs Nifty 500" chart is shown instead.

---

### rrg_chart.py — Relative Rotation Graph

**Purpose:** Multi-timeframe RRG plotting 36 custom sectors across 8 timeframes (3d, 7d, 2w, 12d, 3w, weekly, monthly, quarterly) against Nifty 50.

**Benchmark:** Nifty 50

**CLI Options:**

| Flag | Effect |
|------|--------|
| `-o` | Output file prefix |

**CLI Options:**

| Flag | Effect |
|------|--------|
| `-o`, `--output` | Output file prefix (default `rrg_chart`) |

**Output:** `rrg_chart.html` (interactive scatter plot with rotation tails) + `rrg_chart.xlsx` (8 timeframe sheets)

> The chart is built as `prefix + ".html"`, so the default is `rrg_chart.html`.
> A stale `rrg_chart_chart.html` in `Output/` is from an older prefix.

---

### sector_breadth.py — Sector Breadth & Valuation (scenario 8)

**Purpose:** Sector-level market breadth for the NIFTY 500 grouped by NSE Industry, plus the 32 official NSE sector indices (panels prefixed `I:`, members from `data/sector_rotation/nse_sector_members.json`, written by `sector_rotation.py`) and the curated `C:` sectors, as the "Breadth" tab of `market_charts.html` (six sub-tabs; the last is Valuation: sector P/E charts, the "All sectors — detail" table and the Comparative RS table). Chart-only; emits no Excel sheets. Runs inside `run_all.py`; the Comparative RS table is injected after all scenarios finish because it needs the merged `Sector RS Ranking`.

---

### stage_analysis.py — Weinstein Stage Analysis (scenario 9)

**Purpose:** Weinstein 30-week stage analysis of the NIFTY 500 and its NSE Industry composites, the 32 official NSE sector indices (`I:`, equal-weight composites of current members) and the curated `C:` sectors, plus the window-independent Mansfield RS. Produces `Stage Sectors`, `Stage Stocks`, `Stage Transitions` and `Stage Narrative` sheets and the "Stage Analysis" chart tab. Runs inside `run_all.py`.

```bash
python3 stage_analysis.py                 # build xlsx + html
python3 stage_analysis.py -o my_report    # custom output prefix
python3 stage_analysis.py --lookback N --no-llm
```

---

### ipo_listing_gainers.py — IPO ≥50% Gainers + Full Anchor Lists

**Purpose:** Screens every IPO listed since a chosen date (default 2025-01-01)
for a ≥50% gain, then extracts the **complete** anchor-investor list for each
winner from its official "Allocation to Anchor Investors" filing — and ranks the
investors that recur across deals. The recurrence ranking is the real output.

**Three return measures** (any one qualifies, all on CLOSE not intraday high):
1. Listing-day return vs issue price
2. Peak CLOSE within 30 days of listing vs issue price
3. Peak CLOSE within 60 days of listing vs issue price (`--long-window-days`)

An IPO whose best close in the 60 days was listing day itself is excluded (a pop,
not growth). The HTML `Anchor Investors` tab lists only the IPOs on the `Gainers`
tab; the workbook sheet keeps every anchor row because re-runs merge into it.

**CLI Options:**

| Flag | Default | Effect |
|------|---------|--------|
| `--start` | `2025-01-01` | Listing window start |
| `--end` | today | Listing window end |
| `--threshold` | `50.0` | Minimum qualifying gain % |
| `--window-days` | `30` | Peak lookback after listing |
| `--long-window-days` | `60` | Longer lookback for the third gain condition |
| `--workers` | `8` | Price-fetch threads |
| `--limit` | `0` (all) | Debug: first N IPOs only |
| `--bse-sme` / `--no-bse-sme` | on | BSE-SME back-history |
| `--bse-recent` / `--no-bse-recent` | on | BSE live public-issue window |
| `--anchor-dir` | `./anchor_pdfs` | Folder of anchor filings |
| `--freq-words` | `2` | Words used to key investor names |
| `--no-ocr` | off | Skip OCR; text-layer PDFs only |
| `--refresh-ipl` | off | Full IPO Platform index refresh (otherwise incremental; full weekly) |
| `--fast` | off | Opt-in quick run: no rotation re-read, no re-parse of unreconciled filings, no LLM |
| `--refresh-all` | off | Emergency: re-verify every held page, list, verdict and reading (~40 min) |
| `--strict-health` | off | Exit code 3 if any Data Health source is not OK |
| `--xlsx` | `./ipo_listing_gainers.xlsx` | Excel path |
| `--html` | `./ipo_listing_gainers.html` | HTML dashboard path |

**Output (project root):**
- `ipo_listing_gainers.xlsx` — `All IPOs`, `Gainers`, `Anchor Investors`,
  `Investor Frequency`, `Tracked Investors`, `Data Health` (hand-added sheets
  such as `Investor Profiles` are preserved)
- `ipo_listing_gainers.html` — the same as tabs, plus a per-investor profile tab
- `data/ipo/*.json` — append-only NSE/BSE/IPO Platform ledgers
- `data/ipo/run_timings.jsonl` (per-stage timings) and `data/ipo/ipl_drift_log.jsonl`
  (silent source changes found by the rotation; absent when there were none)

**Anchor extraction:** digital PDFs via pdfplumber; scanned PDFs/images via
pdftoppm + tesseract across 4 render passes (each read raw and cleaned). Each
pass is reconciled against the filing's own stated share total; if none
reconciles, the names are kept but flagged **OCR UNVERIFIED** (figures need
checking). Passes and pages run in parallel (`IPO_OCR_WORKERS`, default 6;
`1` = serial) — a new scanned filing takes about a minute, not ~5 min a page.

**Freshness (verify, don't assume):** nothing is trusted just for being recent.
IPO Platform anchor books are reused only while the index's `updated_at` is older
than our copy; investor deal lists only while a 1-row `recordsTotal` check
matches; anything skipped is re-read on a 7-day rotation, and a re-read that
disagrees is logged as drift and flagged on the `Data Health` sheet. Every run
prints **RUN TIMINGS** per stage. A warm run takes ~5–7 min; a new scanned filing
or a day when many investor lists changed adds a few minutes.

**Resilience:** both exchange feeds are folded into append-only ledgers under
`data/ipo/`, and the ledger (not the live payload) drives the screen. If NSE
blocks the API, historical IPOs and their issue prices still work.

**Usage:**
```bash
python3 ipo_listing_gainers.py                     # 2025-01-01..today, >=50%
python3 ipo_listing_gainers.py --threshold 100     # only >=100% movers
python3 ipo_listing_gainers.py --long-window-days 90   # wider third condition
python3 ipo_listing_gainers.py --limit 10          # quick smoke test
python3 ipo_listing_gainers.py --fast              # opt-in quick run
python3 ipo_listing_gainers.py --refresh-all       # emergency full re-verification
```

> **Close the workbook first.** If `ipo_listing_gainers.xlsx` is open in Excel
> the write is clobbered; a stale `~$ipo_listing_gainers.xlsx` is the tell.
> Sheet 2 is merged, never overwritten, so hand-added columns survive re-runs.

**Requires for scanned filings:** `brew install tesseract poppler`

**Note:** Not part of `run_all.py` — always run independently.

---

### fii_stake_tracker.py — FII New Entry & Increasing Stakes

**Purpose:** Identifies stocks across all Indian bourses where FII/FPI have newly entered or increased stake quarter-on-quarter.

**Data Sources:**
- **Primary:** Tickertape Screener API (covers ~3,400 stocks, all segments)
- **Fallback:** Screener.in saved screen (requires login credentials)

**Classification Categories:**
- `New Entry` — FII stake was ~0 last quarter
- `Multi-Quarter Increasing` — FII increasing for 2+ consecutive quarters
- `Increased Stake` — Single-quarter increase

**CLI Options:**

| Flag | Effect |
|------|--------|
| `-o`, `--output` | Output prefix (default `fii_stake_tracker`) |
| `--no-llm` | Skip the LLM conviction shortlist |

**Output:** `fii_stake_tracker.xlsx` (FII stake sheets, HNI holdings, LLM shortlist) and `.cache/fii_stake_history.csv` (streak history, also read by `sector_rotation.py`)

**Sector columns:** every stock sheet (including `HNIs` and `LLM Shortlist`) carries two separate columns right after `Ticker`: `Tickertape Sector` (Tickertape's broad groups, looked up by ticker from the full Tickertape universe, so every listing is covered) and `NSE Industry` (NSE's official Industry from the Nifty Total Market 750 + Nifty 500 lists, the same labels as the Breadth/Stage tabs). `NSE Industry` is blank for stocks outside those ~750; it is never guessed. BSE numeric scrip codes (how Screener.in links BSE-only stocks) are translated through BSE's scrip master first. Lookups are cached 7 days in `.cache/`.

**Usage:**
```bash
python3 fii_stake_tracker.py                  # default output
python3 fii_stake_tracker.py -o my_report     # custom output prefix
python3 fii_stake_tracker.py --no-llm
```

**Note:** Standalone, **not** part of `run_all.py` and not called by `BulkBlock.py`. FII holdings are disclosed quarterly, so run it once per quarter, 3–4 weeks after a quarter-end (a full run took about 4.5 minutes). Needs `SCREENER_USER` / `SCREENER_PASS` for the HNI sheet.

---

### fno_max_oi.py — F&O Max Open Interest Scanner

**Purpose:** Scans all F&O contracts to find the strike prices with maximum open interest (call + put), identifying key support/resistance levels implied by the options market.

**Data Sources:**
- **Primary:** Angel One live OI data (SmartAPI)
- **Fallback:** NSE BhavCopy (end-of-day)

**CLI Options:**

| Flag | Default | Effect |
|------|---------|--------|
| `--expiry` | `weekly` | `weekly` or `monthly` expiry contracts |
| `--live` | off | Force Angel One live mode (skip BhavCopy) |
| `--new` | off | Create a new Excel file (default: **append** to existing) |

**Output:** `fno_<month>.xlsx` — e.g. `fno_aug.xlsx` (sheets: Equity F&O, Index F&O)

> **Naming is month-based, not `fno_max_oi.xlsx`.** By default the script
> **appends** to the most recent existing `fno_*.xlsx` in the project root.
> `--new` forces a fresh file named after the current month
> (`date.today().strftime("%b").lower()`).

**Usage:**
```bash
python3 fno_max_oi.py                    # weekly expiry, auto source, append
python3 fno_max_oi.py --expiry monthly   # monthly expiry contracts
python3 fno_max_oi.py --live             # force live Angel OI, skip BhavCopy
python3 fno_max_oi.py --new              # start a fresh workbook
```

---

### india_macro.py — India Macro Dashboard (28 Indicators)

**Purpose:** End-to-end macro/fiscal/financial-markets dashboard tracking 28 monthly indicators across 6 categories. Fetches from 10+ government/regulator sources, computes MoM and YoY growth rates, and produces an interactive HTML dashboard.

**Indicators (28 total, 6 categories):**

| Category | Indicators |
|----------|------------|
| Industrial (5) | Cement Production, Steel Production, Electricity Generation, Steel Dispatches, Fertilizer Dispatches |
| External Sector (3) | Forex Reserves Total, Forex FCA, Forex Gold |
| Energy (6) | Petroleum Consumption, Crude Oil Production, LPG Connections, PNG Connections, Renewable Capacity, State Power Generation |
| Banking (2) | SCB Total Credit, SCB Total Deposits |
| Capital Markets (12) | FPI Equity/Debt, MF AUM (Total/Equity/Debt/Hybrid), SIP Inflow, Folios (Equity/Debt/Hybrid), NSDL/CDSL Demat Accounts |

**Data Fetchers (12 direct):**

| Source | Indicators Updated |
|--------|-------------------|
| RBI WSS (DBIE Excel) | forex_reserves, forex_fca, forex_gold, bank_credit, bank_deposit |
| AMFI Monthly Report | MF AUM (4), SIP inflow, Folios (3) |
| CEA Executive Summary PDF | electricity_generation |
| PPAC Oil & Gas PDF | petroleum_consumption, crude_oil_production |
| NSDL FPI Monthly | fpi_equity, fpi_debt |
| Ministry of Steel PDF | steel_production, steel_dispatch |
| Dept of Fertilizers PDF | fertilizer_dispatch |
| NSDL Demat HTML | depository_demat_nsdl |
| CDSL Periodic PDF | depository_demat_cdsl |
| PPAC LPG XLSX | lpg_connections |
| PPAC PNG XLSX | png_connections |
| OEA Core-8 XLSX | cement_production |

**CLI Options:**

| Flag | Effect |
|------|--------|
| (no args) | Build dashboard from current CSVs (no fetch) |
| `--list` | List all indicators and their populated/pending status |
| `--add <id> <period> <value>` | Manually add a data point |
| `--print <id>` | Print one indicator's data table with growth rates |
| `--fetch-direct` | Run all 12 direct fetchers then rebuild dashboard |
| `--fetch-browser` | Run browser-based fetchers |
| `--ogd-test <uuid>` | Inspect a data.gov.in dataset |
| `--ogd-find <query>` | Search data.gov.in for a dataset |
| `--fetch <id>` | Pull single indicator from OGD |
| `--fetch-all` | Pull all OGD + direct + browser fetchers |

**Output:**
- `india_macro_data.xlsx` (Overview sheet + one data sheet per indicator)
- `india_macro_dashboard.html` (multi-tab Plotly HTML page, one chart per indicator)
- Data stored in `data/india_macro/<indicator_id>.csv` (append-only)

**Usage:**
```bash
python3 india_macro.py --fetch-direct    # production run (used by automation)
python3 india_macro.py --list            # check what's populated
python3 india_macro.py --add cement_production 2025-05 38.5
python3 india_macro.py --print cement_production
```

---

### forensic_accounting.py — Forensic & Deep Fundamental Analysis

**Purpose:** Comprehensive single-stock forensic + deep fundamental analysis generating a 40+ page professional PDF report with investment recommendation (BUY / HOLD / SELL / AVOID).

**Analysis Modules:**
- **Forensic Scores:** Beneish M-Score, Altman Z-Score, Piotroski F-Score, DuPont decomposition, Springate S-Score, Ohlson O-Score, Montier C-Score, Benford's Law digit analysis
- **Deep Fundamentals:** Shareholding trend, insider trading, peer comparison, relative strength, technical structure, Graham/Magic Formula valuation, capex cycle, tax sustainability, institutional holdings, credit rating intelligence
- **Valuation (maths in `valuation_models.py`, inputs in `valuation_inputs.py`):**
  - DCF (3-stage FCF) for non-financials, with an intrinsic **range** (WACC +/-1%, terminal growth 3-5%), a HIGH/MEDIUM/LOW confidence grade and the FCF basis used. LOW (substituted FCF, or a model value more than 5x from the price) is shown but never scored.
  - **P/B-ROE** for banks, NBFCs and insurers: fair P/B = (ROE - g) / (CoE - g) x book value; CoE floored at 10%.
  - **Historical P/E band** from financial-year-end points (market cap / net income, split-safe); needs 3+ years, else N/A.
  - **Forward P/E** always labelled: consensus (3+ analysts) > thin consensus > model estimate (trailing EPS x (1+g), g in -20%..+25%; NOT a forecast).
  - Beta: Tickertape, else computed from the OHLCV cache (2y weekly vs Nifty 500); Yahoo's beta for Indian stocks is not used (INFY 0.02, RELIANCE 0.15).
  - Statements Yahoo reports in USD (e.g. INFY) skip the DCF rather than mixing currencies. For such companies the INR statements from Tickertape / Screener.in replace Yahoo's, so a column never mixes currencies (INFY's Beneish M-Score was 14.5 and its forensic score 27 before this; now -2.8 and 72).

**Peer comparison (`--compare`):**
- **Full analysis per stock (default):** every peer gets its own complete analysis and its own PDF, so scores are comparable. `--quick-peers` skips that (peer data only, no scores, no peer PDFs, much faster).
- **Score table:** the main report's *Comparative Analysis* section opens with a compact table per stock: forensic score and verdict, deep score and verdict, Beneish M, Altman Z, Piotroski F, red/green flag counts and the five deep components. The same table is printed to the console with each PDF path.
- **Metric tables** (valuation, profitability, growth, financial health, price): fed from Tickertape and Screener.in headline ratios (P/E, P/B, ROE, ROCE, EV/EBITDA, promoter %, pledged %, interest coverage, debt/equity) plus the merged Yahoo -> Tickertape -> Screener.in statements for margins, growth and CAGRs; Yahoo only fills what both leave blank. A *Data sources* row shows what fed each column (TT, SC, FIN). Zero shows as 0, missing as N/A.
- **Sector peer table** (automatic, no flag needed) uses the same feed and shows each peer's source.

**Data Sources:**
- yfinance (financials, prices, MF holders, corporate actions)
- Tickertape (snapshot ratios for peers, financials backfill — public JSON API, no login)
- Screener.in (universal financials backfill and the headline-ratio block used for peers — HTML scrape)
- NSE APIs (credit ratings, shareholding, SAST, delivery data, concalls, filings)
- Local PDF parsing (concall transcripts, investor presentations, annual reports)

**Resilience:**
- Ticker resolution: `.NS` → `.BO` → SME alias map → prefix-truncation → yf.Search
- Universal financials: Screener.in backfills when yfinance is sparse
- PDF-regex extraction as last-resort financial source
- Never refuses — always produces a report, even for data-poor stocks

**Output:** `forensic_report_<SYMBOL>_<timestamp>.pdf` (plus one per peer with `--compare`, unless `--quick-peers`)

**CLI Options:**

| Flag | Default | Effect |
|------|---------|--------|
| `<SYMBOL>` (positional) | built-in `COMPANY_SYMBOL` | Ticker to analyse |
| `--compare`, `-c` | `None` | Comma-separated peer tickers to compare against (each gets a full analysis and PDF) |
| `--quick-peers` | off | With `--compare`: peers' data only, no peer scores or PDFs |
| `--no-llm` | off | Skip the LLM executive summary |

**Usage:**
```bash
python3 forensic_accounting.py TCS
python3 forensic_accounting.py RELIANCE
python3 forensic_accounting.py TCS --compare INFY,WIPRO               # full report per stock + score comparison
python3 forensic_accounting.py TCS --compare INFY,WIPRO --quick-peers # peers: data only
python3 forensic_accounting.py              # uses default COMPANY_SYMBOL in file
python3 -c "from forensic_accounting import run; run('RELIANCE', compare=['INFY'])"
```

A full-peer run takes roughly a minute or two per stock (about 3.5 minutes for TCS vs INFY and WIPRO with the LLM on).

**Note:** Not part of `run_all.py` — always run independently. The holdings-wide valuation sheet is `valuation_screen.py` (below).

---

### valuation_screen.py — Fair Value, Intrinsic Value & Forward P/E for every holding

One row per held stock (Angel + Groww): method (DCF or P/B-ROE), fair/intrinsic value and range, margin of safety, upside to fair value, confidence, verdict, trailing and forward P/E with the forward source, beta and its source. Fast (Tickertape + Yahoo consensus, 4 threads); the per-stock PDF uses richer statements, so values can differ. Runs as scenario 10 of `portfolio_run_all.py` (sheets `Valuation`, `Valuation Notes`).

`valuation_screen.member_values()` is also what the Breadth tab's Valuation sub-tab uses: the "All sectors - detail" table has P/B, ROE, justified P/B, a bottom-up value-to-market-cap ratio with its coverage, and a model forward P/E (not consensus), built in `sector_breadth.py`. Per-stock results are cached 7 days in `.cache/sector_member_valuation.json`; the first run fetches ~880 stocks (about a minute).

```bash
python3 valuation_screen.py                         # all holdings -> valuation_screen.xlsx
python3 valuation_screen.py --only KEI,FEDERALBNK   # chosen symbols
```

---

### sector_rotation.py — Sector Rotation Detector

**Purpose:** Layered, probabilistic sector-rotation model (price, breadth, flows, context, intensity, states) with calibrated 4/13-week probabilities, a backtest and a forward test. One run writes one workbook and one HTML page covering both the NSE and custom sector universes, plus a third tab, **Other NSE indices**
(29 size/segment, thematic and SME indices such as Nifty 50, Midcap 150, Smallcap 250, Microcap 250, Infrastructure, PSE, MNC, IPO, SME Emerge). That tab has the same layers, composite, states, week-by-week rotation, layer agreement and transitions as the sector tabs, but is scored only among those indices against Nifty 500 total return, with no probabilities or backtests; it is kept out of the sector composite on purpose.
The NSE tab includes the Defence and Manufacturing indices, whose members come from NSE's index API.
The composite is **price-led** (`LAYER_W = {"price": 1.0}`: the price layer is the only weight, because breadth, flow and context did not add predictive power in the backtest). Breadth only *demotes* sectors whose breadth is negative; flow and context are display-only. Each tab carries an **edge-health banner** (recency guard) that shows whether the composite's rank IC is still working over the last 52 scored weeks.
Constituents are **re-downloaded on every online run** (sector lists from niftyindices, other-index lists from NSE's index API; a list under 2 hours old is reused, and the previous list is kept if a download fails). Any added or removed member is logged to `data/sector_rotation/constituent_changes.csv` and listed on the NSE tab. They are current members only: the NSE tab has a **Constituents** section and an Excel sheet `NSE Constituents`; the Excel sheet `OTH Constituents` has free-float weights for the other indices.
The run also keeps `data/sector_rotation/index_ohlc.csv.gz` (Open/High/Low/Close/Volume of every NSE index, from NSE's daily index files) current. It is backfilled newest-first, retried on later runs, and stops cleanly if NSE throttles (HTTP 403); `tradingcharts` reads it to chart indices that Angel and yfinance do not carry. Standalone — **not** part of `run_all.py`.

**Output:** `Output/sector_rotation.xlsx`, `Output/sector_rotation.html` (same font and colour theme as `market_charts.html`); writes only to `data/sector_rotation/` and `Output/`.

```bash
python3 sector_rotation.py                    # all three tabs: nse, custom, other
python3 sector_rotation.py --universe nse     # nse | custom | other | both (nse+custom) | all
python3 sector_rotation.py --offline          # caches only
python3 sector_rotation.py --no-llm           # fully deterministic
python3 sector_rotation.py --selftest
python3 sector_rotation.py --start 2018-01-01 --benchmark nifty500
```

It reads `.cache/fii_stake_history.csv`, so run `fii_stake_tracker.py` each quarter to keep its FII-stake layer fresh.

---

### breakout_validation.py — Scanner Walk-Forward Validation

**Purpose:** Tests `breakout_scanner_angel.scan()` point-in-time on the cached universe against a random control, with walk-forward folds, a locked holdout and cost-adjusted labels (from `breakout_labels.py`). Standalone.

```bash
python3 breakout_validation.py                    # walk-forward, holdout locked
python3 breakout_validation.py --folds 6
python3 breakout_validation.py --collapse         # per-episode view too
python3 breakout_validation.py --unlock-holdout   # FINAL test, once
```

---

### backfill_history.py — OHLCV History Backfill

**Purpose:** One-off job that deepens the daily OHLCV cache (`.ohlcv_cache/`) to Angel's full history for every cached ticker. Resumable; flags tickers with suspiciously sparse bars.

```bash
python3 backfill_history.py --dry-run          # show what would be fetched
python3 backfill_history.py --years 20         # full backfill
python3 backfill_history.py --limit 50 -v      # small trial first
```

---

### cache_cleanup.py — OHLCV Cache Cleanup

**Purpose:** One-time cleanup of `.ohlcv_cache/` (legacy `.pkl` files, duplicate bare-ticker files, rename to the `.NS` convention).

```bash
python3 cache_cleanup.py --dry-run    # preview only
python3 cache_cleanup.py              # execute cleanup
```

---

## Portfolio System

Located in `portfolio/`. A parallel analysis pipeline focused on **owned
positions** rather than the broader market. It is independent of `run_all.py`:
run it on demand, or run any single module.

**Inputs (you maintain these):**

| File | Purpose |
|---|---|
| `portfolio/holdings.xlsx` | Angel One holdings export (3 sheets: Equity / Mutual Funds / Combined) |
| `portfolio/Stocks_Holdings_Statement.xlsx` | Groww holdings export (single sheet, company-name based) |
| `portfolio/holdings_meta.csv` | Your SL / Target level per position (template auto-created if missing) |
| `portfolio/mf_holdings.csv` | Mutual-fund holdings used as extra context by `mf_overlap` |

**Outputs (all inside `portfolio/`, overwritten each run):** `portfolio_report.xlsx`
(orchestrator), `premarket_dashboard_chart.html`, and one `<module>.xlsx` per module
when that module is run alone. Caches live in `portfolio/.cache/` (e.g. the NIFTY 500
list, 7-day TTL).

**Files:**

| File | Role |
|---|---|
| `portfolio_run_all.py` | Orchestrator (10 scenarios, unified workbook, email) |
| `portfolio_tracker.py`, `position_health.py`, `sl_target_tracker.py`, `risk_metrics.py`, `correlation_clusters.py`, `pledge_promoter.py`, `mf_overlap.py`, `events_calendar.py`, `premarket_dashboard.py` | Scenarios 1–9, each runnable alone |
| `holdings_loader.py` | Parses and auto-discovers the broker holdings exports |
| `_prices.py` | Shared close-price fetch/cache for `risk_metrics` and `correlation_clusters` |
| scenario 10 | `valuation_screen.py` in the **repo root** (not in `portfolio/`) |

### portfolio_run_all.py — Portfolio Orchestrator

Runs all 10 portfolio scenarios in sequence, consolidates into a unified workbook, and optionally emails.

```bash
python3 portfolio/portfolio_run_all.py              # all + email
python3 portfolio/portfolio_run_all.py --no-email   # dry run
```

### Execution Order (10 Scenarios)

| # | Module | Purpose |
|---|--------|---------|
| 1 | `portfolio_tracker` | P&L, sector exposure, concentration (Top 5/10 weights) |
| 2 | `position_health` | DMA/RSI/drawdown technical scan, ACTION/WATCH/OK flags |
| 3 | `sl_target_tracker` | User-defined SL/Target hit alerts |
| 4 | `risk_metrics` | Portfolio beta, VaR (1d/5d 95%), Sharpe, max drawdown |
| 5 | `correlation_clusters` | Return-correlation pairs & greedy clusters (hidden concentration) |
| 6 | `pledge_promoter` | Pledge % + promoter holding red flags |
| 7 | `mf_overlap` | Mutual fund crowding analysis |
| 8 | `events_calendar` | Upcoming corporate events for owned names (30 days) |
| 9 | `premarket_dashboard` | Global cues, FX/commodities, NIFTY 500 breadth |
| 10 | `valuation_screen` (repo root) | Fair/intrinsic value (DCF or P/B-ROE) and forward P/E per holding |

### Output

- `portfolio/portfolio_report.xlsx` — Unified workbook (~16 sheets)
- `portfolio/premarket_dashboard_chart.html` — 4-panel breadth chart
- Email with both attached (unless `--no-email`)

### Running Portfolio Modules Individually

**Every** portfolio module is independently runnable and each accepts a single
`--out` flag. Useful when you only want one answer and not the full 10-scenario
sweep. Run them from the project root:

```bash
python3 portfolio/portfolio_tracker.py       --out portfolio/portfolio_tracker.xlsx
python3 portfolio/position_health.py         --out portfolio/position_health.xlsx
python3 portfolio/sl_target_tracker.py       --out portfolio/sl_target.xlsx
python3 portfolio/risk_metrics.py            --out portfolio/risk_metrics.xlsx
python3 portfolio/correlation_clusters.py    --out portfolio/correlation_clusters.xlsx
python3 portfolio/pledge_promoter.py         --out portfolio/pledge_promoter.xlsx
python3 portfolio/mf_overlap.py              --out portfolio/mf_overlap.xlsx
python3 portfolio/events_calendar.py         --out portfolio/events_calendar.xlsx
python3 portfolio/premarket_dashboard.py     --out portfolio/premarket_dashboard.xlsx
```

The `--out` default for each is exactly the path shown above, so the flag can be
omitted entirely:

```bash
python3 portfolio/position_health.py     # writes portfolio/position_health.xlsx
python3 portfolio/position_health.py --no-llm   # skip the LLM position briefs
```

**Orchestrator flags:**

| Flag | Effect |
|------|--------|
| `--no-email` | Run all 10 scenarios but skip email delivery |

> `portfolio_run_all.py` has **no** `--skip` flag — unlike `run_all.py`. To run a
> subset, invoke the individual modules above.

> **Prerequisite:** all modules need a broker holdings export discoverable by
> `holdings_loader.py` (searches `portfolio/` → project root → `~/Downloads`).
> Without it they exit early.

---

### Portfolio Modules — Detail

#### portfolio_tracker.py

P&L, sector exposure, and concentration metrics.

**Sheets:** Positions, Portfolio Summary, Sector Exposure, Concentration

**Data:** Broker holdings file only (no network calls).

---

#### position_health.py

Daily technical health check for every owned position.

**Signals Computed:**
- Last close vs 50/100/200-DMA (above/below + % distance)
- Distance from 52-week high (drawdown)
- 3-month and 6-month price return
- Relative Strength vs Nifty 500 (^CRSLDX) — 3 months (ratio now / ratio 3M ago × 100)
- Volume spike (today vol / 50-day avg)
- Down-day on volume flag

**Flag Rules:**
- `ACTION` — Close < 200-DMA, or drawdown > 25%, or (RS3M < 90 and close < 100-DMA)
- `WATCH` — Close < 50-DMA, or RS3M < 100, or volume spike on down day
- `OK` — None of the above

**Sheets:** Position Health, Action List, Health Notes. Flagged positions also get
an `LLM Brief` column (context-aware narrative); `--no-llm` skips it.

---

#### sl_target_tracker.py

Monitors user-defined stop-loss and target levels.

**Input:** `portfolio/holdings_meta.csv` (user-maintained; auto-generates template if missing)

**Status Values:** `STOP_HIT` | `NEAR_STOP` (<3%) | `TARGET_HIT` | `NEAR_TARGET` (<3%) | `OK` | `NO_LEVELS`

---

#### risk_metrics.py

Portfolio-level risk dashboard.

**Metrics:**
- Per-position beta vs Nifty 50, annualised volatility, max drawdown
- Portfolio-weighted beta
- 1-day and 5-day Value-at-Risk (95%, parametric)
- Sharpe ratio
- Portfolio NAV time series (synthetic, 1 year)
- Best / worst single day

**Sheets:** Risk (per position), Risk Summary, Risk Notes

---

#### correlation_clusters.py

Hidden concentration via return correlations.

**Method:**
- 1-year daily-return correlation matrix across all holdings
- Flags pairs with |corr| >= 0.70 that represent meaningful weight
- Greedy clustering (>= cluster threshold within cluster)
- Reports cluster weight as "true thematic exposure"

---

#### pledge_promoter.py

Promoter pledge and holding red-flag scanner.

**Flags:**
- `RED` — Pledged > 25% OR promoter holding < 30%
- `AMBER` — Pledged > 10% OR promoter holding < 40%
- `OK` — Pledged ≤ 10% AND promoter holding ≥ 40%

**Data Source:** Tickertape Screener API (same as fii_stake_tracker.py)

---

#### mf_overlap.py

Mutual fund crowding detector.

**Method:**
1. Pull ETMoney shareholding sitemap (~2,400 stocks)
2. Resolve NSE Symbol → ETMoney URL via fuzzy slug match
3. Fetch scheme list for each owned stock (cached 30 days)
4. Aggregate: FundCount, AvgWeight%, MaxWeight%, CrowdingScore

**Sheets:** MF Holders Per Stock, MF Crowding Summary

**Note:** Reads `portfolio/mf_holdings.csv` for additional context.

---

#### events_calendar.py

Upcoming corporate events for the next 30 days.

**Event Types:**
- Board meetings (results, dividends, fund-raising, buy-back)
- Corporate actions (ex-dividend, split, bonus, AGM, record dates)
- Recent announcements (last 7 days)

**Data Source:** NSE public APIs (board-meetings, corporate-actions, announcements)

**Sheets:** Owned-Board-Meetings, Owned-Corp-Actions, Owned-Announcements, Notes

---

#### premarket_dashboard.py

Pre-open snapshot delivered before 9:15 IST.

**Coverage:**
- Global indices: S&P 500, Nasdaq, Dow, Nikkei 225, Hang Seng, FTSE
- India: Nifty 50, Bank Nifty, India VIX
- GIFT Nifty (SGX-replacement futures)
- Currencies: USDINR, DXY
- Commodities: Brent, Gold, Copper
- Yields: US 10-year Treasury
- Breadth: % of Nifty 500 above 50-DMA/200-DMA, new 52W highs vs lows

**Output:** `premarket_dashboard_chart.html` (4-panel breadth chart)

---

#### holdings_loader.py

Unified parser for broker holdings exports.

**Supported Formats:**
- Angel One `holdings.xlsx` (3 sheets: Equity / Mutual Funds / Combined)
- Groww `Stocks_Holdings_Statement.xlsx` (single sheet, company-name based)

**Auto-discovery:** Searches `portfolio/` → project root → `~/Downloads`

**ISIN Resolution:** NSE `EQUITY_L.csv` + `SME_EQUITY_L.csv` (cached 7 days)

---

#### _prices.py

Shared helper that fetches & caches daily Close prices for all holdings. Used by `risk_metrics` and `correlation_clusters` to avoid duplicate data pulls within a single orchestrator run.

**Library module — not runnable.**

---

#### valuation_screen.py (repo root, scenario 10)

Fair value, intrinsic value and forward P/E for every holding (DCF, or P/B-ROE for
banks/NBFCs/insurers). Sheets `Valuation` and `Valuation Notes`. It also runs
standalone (`python3 valuation_screen.py [--only SYM1,SYM2]`, default output
`valuation_screen.xlsx` in the root); see its section under Standalone Analysis
Scripts.

---

## Interactive Web Apps

Three self-contained browser apps sit on top of the shared data layer. They are
**not** part of `run_all.py` — launch each independently. All run locally and
reuse the parent project's `.env` (Angel One) and `data_provider.py`.

| App | Port | Launch | Purpose |
|-----|------|--------|---------|
| **tradingcharts** | 5050 | `python3 tradingcharts/run.py` | Full charting dashboard |
| **multiscreen** (sidecar) | 5051 | `python3 tradingcharts/multiscreen/run.py` | 4 isolated workspace replicas of tradingcharts |
| **screener** | 5052 | `python3 screener/run.py` | Screener.in-backed valuation & financial charts |

### tradingcharts/ — Charting Dashboard (port 5050)

Flask + vanilla-JS single-page dashboard (lightweight-charts). Angel One
SmartAPI primary, jugaad-data / yfinance fallback — all via `../data_provider.py`.

**URL:** `http://localhost:5050/` (main dashboard). For four isolated workspace
replicas on a separate port see **multiscreen/** below.

**Launch:**
```bash
python3 tradingcharts/run.py     # cross-platform (recommended)
./tradingcharts/run.sh           # macOS/Linux
tradingcharts\run.bat            # Windows
PORT=5060 python3 tradingcharts/app.py   # custom port
```

**No CLI flags.** All three launchers do the same three things: activate the
parent venv, `pip install -q -r tradingcharts/requirements.txt`, then exec
`app.py`.

| Property | Value |
|---|---|
| Port | `FIXED_PORT = 5050`, overridable via `PORT` env var |
| Server | `waitress`, `host=127.0.0.1`, `threads=16` |
| Self-healing | None: if port 5050 is busy the app exits with a message and the kill command; it never kills anything itself |
| State | `tradingcharts/state/state.json` (atomic `os.replace`, thread-locked) |
| Logs | `tradingcharts/logs/` (per-day subdirectories) |
| Env | `PORT` (optional), `ANGEL_*` from parent `../.env` |
| Extra deps | `flask`, `flask-cors`, `waitress` (in `tradingcharts/requirements.txt`) |

**REST API (16 routes):**

| Route | Method | Purpose |
|---|---|---|
| `/` | GET | Serve `static/index.html` |
| `/static/<path>` | GET | Frontend assets |
| `/api/symbols` | GET | Popular symbols + custom indices (`CIDX:*`) |
| `/api/search?q=` | GET | Symbol prefix search (min 3 chars) |
| `/api/historical` | GET | OHLCV candles (`symbol`, `interval`, `days`); 1m–1mo |
| `/api/quote?symbol=` | GET | Latest LTP/OHLC for one symbol |
| `/api/quotes?symbols=` | GET | Batched quotes, comma-separated |
| `/api/ticks?symbols=` | GET | Batched live-tick read (browser polls this) |
| `/api/subscribe` | POST | Start streaming live ticks for symbols |
| `/api/unsubscribe` | POST | Stop streaming live ticks |
| `/api/bulkblock?symbol=` | GET | Bulk/block institutional deals for a symbol |
| `/api/insider?symbol=` | GET | Insider trades (NSE PIT Form C + BSE Reg 7(2)) for the Insider indicator |
| `/api/stage?symbol=` | GET | Weekly Weinstein stage series for an equity (indices rejected) |
| `/api/state` | GET | Read persisted UI state |
| `/api/state` | POST | Replace persisted UI state |
| `/api/health` | GET | Uptime, Angel session, WS connected, cache stats |

**Data sources:** Angel One SmartAPI (+ WebSocket for live ticks), jugaad-data,
yfinance, NSE `snapshot-capital-market-largedeal`, BSE bulk/block deal APIs, and
NSE/BSE insider filings (through `exchange_http.py` and `BulkBlock.InsiderTrades`).

**Features:** Candles/Bars/Heikin Ashi; Dark/Light; 1/2/4/6/8-pane layouts;
timeframes 30m, 1h, 1d, 1w, 1mo in the UI (`/api/historical` also accepts
1m/5m/10m/15m); view ranges 1M–10Y. Indicators: SmartVPSG (gap/volume
markers, 52w stats, R.Vol, optional Volume Profile), SupResEPS (MAs
10/20/50/200 + pivots), RSI, MACD, Relative Strength vs 9 benchmarks, and
InstiAccum (institutional-accumulation composite), and Insider (NSE + BSE insider
buys/sells/pledges). 14 TradingView-style drawing tools (trendline, ray,
horizontal, vertical, parallel channel, rectangle, price/date/date+price ranges,
text, comment, fib retracement, fib extension) with stable IDs that alerts can
reference. Alerts: Price / Volume crossings and Drawing-Cross (LTP crosses a
horizontal line, trendline or ray), with Once / Hourly / Daily triggers, browser
notification and an audio beep. Watchlists: up to 45 lists × 450 stocks, TV-style
CSV upload, per-row live quote. Theme choice is persisted (`chartTheme`).

**Source layout:**
```
tradingcharts/
├── app.py              Flask backend (REST API + static), served by waitress
├── insider.py          NSE + BSE insider-trade sync and lookup (Insider indicator)
├── run.py / run.sh     Cross-platform launchers
│   run.bat
├── requirements.txt    flask, flask-cors, waitress, pandas
├── RULES.md            Non-negotiable engineering rules
├── state/state.json    Server-side persisted UI state (atomic writes)
├── static/             index.html (single-page frontend) + drawing-tools.js
├── logs/               Per-day request/error logs
└── multiscreen/        Sidecar for 4 isolated workspaces (port 5051)
```

**Data sources:** (1) Angel One SmartAPI (primary): full NSE/BSE intraday and
historical, needs an Angel demat account and credentials in `../.env`, module
`../angel_client.py`. (2) jugaad-data (fallback): NSE scraper, no auth.
(3) yfinance (fallback): global, no auth. All three sit behind
`../data_provider.py`.

#### Index charts (CIDX, NSE, BSE)

**Custom indices (`CIDX:` prefix).** Equal-weight baskets built from the groups
in `../index_constituents.json`. Type `CIDX:` plus the group name (upper case)
in a pane's symbol box, e.g. `CIDX:IT`, `CIDX:PHARMA`, `CIDX:PRIVATEBANKS`,
`CIDX:PUMPS&ENGINES`. Typing `CIDX` in search lists all of them
(`GET /api/symbols` also returns them).

- Daily / weekly / monthly only; on 30m / 1h the pane shows a note instead of
  candles.
- The first load of a basket builds it from its constituents (a few seconds; a
  cold monthly build can take ~20 s). The result is cached for ~30 min and
  baskets are pre-warmed after boot.
- Add or edit a group in `index_constituents.json`, then restart the server to
  get a new `CIDX:` name.

**NSE / BSE indices.** Type the index name in a pane's symbol box (search lists
them first). Intraday candles were checked on `NIFTY 50` only.

- Broad: `NIFTY 50`, `NIFTY 100`, `NIFTY 200`, `NIFTY 500`, `NIFTY NEXT 50`,
  `NIFTY MIDCAP 50`, `NIFTY MIDCAP 100`, `NIFTY MIDCAP 150`, `NIFTY SMALLCAP 50`,
  `NIFTY SMALLCAP 100`, `NIFTY SMALLCAP 250`, `NIFTY MIDSMALL 400`, `SENSEX`,
  `BANKEX`
- Sectoral: `NIFTY BANK`, `FINNIFTY`, `NIFTY PVT BANK`, `NIFTY PSU BANK`,
  `NIFTY IT`, `NIFTY PHARMA`, `NIFTY FMCG`, `NIFTY AUTO`, `NIFTY METAL`,
  `NIFTY REALTY`, `NIFTY ENERGY`, `NIFTY INFRA`, `NIFTY MEDIA`, `NIFTY PSE`,
  `NIFTY CPSE`, `NIFTY MNC`, `NIFTY SERVICES SECTOR`, `NIFTY CONSUMPTION`,
  `NIFTY COMMODITIES`
- NSE sector and thematic indices from the local NSE index file (`NSEIDX:` entries
  in `_INDEX_YF_MAP`): `NIFTY PRIVATE BANK`, `NIFTY FINANCIAL SERVICES`, `NIFTY HEALTHCARE INDEX`, `NIFTY OIL & GAS`, `NIFTY CONSUMER DURABLES`, `NIFTY CAPITAL GOODS`, `NIFTY CAPITAL MARKETS`, `NIFTY CEMENT`, `NIFTY CHEMICALS`, `NIFTY CONSTRUCTION`, `NIFTY CONSUMER SERVICES`, `NIFTY COMMERCIAL & TRANSPORT SERVICES`, `NIFTY HOSPITALS`, `NIFTY HOUSING FINANCE`, `NIFTY INSURANCE`, `NIFTY NBFC`, `NIFTY POWER`, `NIFTY RETAIL`, `NIFTY TELECOMMUNICATIONS`, `NIFTY TRANSPORTATION & LOGISTICS`, `NIFTY INDIA DEFENCE`, `NIFTY INDIA MANUFACTURING`, `NIFTY SMALLCAP 500`, `NIFTY MIDSMALLCAP 400`, `NIFTY MICROCAP 250`, `NIFTY MIDSMALL HEALTHCARE`, `NIFTY MIDSMALL FINANCIAL SERVICES`, `NIFTY MIDSMALL IT & TELECOM`, `NIFTY MIDSMALL INDIA CONSUMPTION`, `NIFTY500 HEALTHCARE`, `NIFTY INDIA CONSUMPTION`, `NIFTY INFRASTRUCTURE`, `NIFTY INDIA DIGITAL`, `NIFTY INDIA TOURISM`, `NIFTY EV & NEW AGE AUTOMOTIVE`, `NIFTY MOBILITY`, `NIFTY HOUSING`, `NIFTY IPO`, `NIFTY INDIA INTERNET`, `NIFTY INDIA INFRASTRUCTURE & LOGISTICS`, `NIFTY SME EMERGE`.
  Angel and yfinance do not carry these, so they are charted from
  `../data/sector_rotation/index_ohlc.csv.gz`, which `../sector_rotation.py` keeps
  current (run it once to create the file). Daily / weekly / monthly only; on
  intraday intervals the pane shows a note. NSE publishes Open/High/Low as blank for
  some indices and periods (for example the sector indices launched in June 2026),
  so those bars are drawn close-only (flat). Volume is NSE's index volume.

To add another index with an Angel feed, add its token to `INDEX_OVERRIDES` in
`../angel_client.py` (tokens are the `AMXIDX` rows in the Angel scrip master) and
its name to `_INDEX_YF_MAP` in `app.py`. To add one that only NSE's daily index file
has, map its name to `"NSEIDX:<NSE index name>"`. Names not in that map, and `^`
tickers not in `INDEX_OVERRIDES`, return no data.

Legacy `^` tickers saved in old pane state (`^NSEI`, `^NSEMS400`, ...) are mapped
to their index name automatically. Indices have no live ticks or stage analysis.

If a chart stays empty, check the server log for Angel's `Access denied because
of exceeding access rate`; it is a temporary throttle and the chart loads once
it clears.

#### Insider indicator

Enable **Insider** in the indicator menu (right-click for settings). Arrows sit
on the **trade date**: green up = insider buy, red down = insider sell, amber
square = pledge / revoke / invoke. A number after `I` is how many trades fall on
that bar. Hover for person, category, mode, shares, rupee value, price and % of
prior holding. Works on daily, weekly and monthly charts.

Settings (saved as `insiderOpts`): buys / sells / pledges; trade type (market
only by default; ESOP / allotment and off-market / gift / inter-se are opt-in);
who (promoters and directors / KMP by default; designated persons, relatives and
trusts are opt-in); minimum value in rupees. Changing them re-filters locally and
never refetches.

Data (`insider.py`): NSE PIT Form C (via `BulkBlock.InsiderTrades`) plus BSE Reg
7(2) disclosures (through the shared `../exchange_http.py` BSE session), merged
into `.cache/insider/trades.csv`. A trade filed with both exchanges is stored
once (source `NSE+BSE`). BSE is the only source for BSE-only companies.

- Sync runs in a background thread 20 s after boot, then every 6 h. The first run
  backfills `INSIDER_NSE_BACKFILL_DAYS` (default 180) of NSE filings.
- A BSE-listed symbol's own history (`INSIDER_BSE_HISTORY_DAYS`, default 1825) is
  fetched in the background the first time you open it, so its first load can be
  incomplete for a few seconds; the chart asks again and fills in.
- BSE caps each query at 25 rows (long ranges are split) and "all companies for a
  date range" is unreliable, so history is pulled per company.
- Status and last errors are in `GET /api/health` under `insider`.
- Filings arrive up to 2 working days after the trade. NSE Reg 29 (SAST) rows are
  not included.

#### State, live ticks, port and footprint

- **State persistence:** UI state is mirrored to `state/state.json` via atomic
  `os.replace()` under a threading lock. The mirrored keys live client-side in
  `TRACKED_KEYS` inside `static/index.html`, so adding a key needs no backend
  change. It survives port flips and cross-day restarts.
- **Live ticks:** an Angel WebSocket thread runs server-side and writes the latest
  tick into an in-memory `_LAST_TICKS` dict; the browser polls `GET /api/ticks`
  once per second to pull LTPs for all visible panes in one round-trip. No
  socket.io, no long-poll, no FD leak — served by waitress (threaded pure-Python
  WSGI).
- **Port handling:** `_ensure_port_free()` probes `127.0.0.1:<port>` with a single
  bind and, if another process holds it, exits with a clear message plus the
  platform's kill command. It never kills anything itself (keeps the app portable
  to Linux and Windows). Override: `PORT=<n> python run.py`.
- **Hardware:** backend RSS ~120 MB and CPU ~0% idle (<1% with 4 panes, 5y daily,
  live ticks; network-bound); browser tab ~80 MB idle, ~250 MB active. Minimum
  2 cores, 4 GB RAM, 1 GB free disk, 2 Mbps; comfortable 4 cores, 8 GB RAM.
- **Independence:** separate from `run_all.py`; it does not write to `Output/` and
  is not part of any batch report.

**Rules:** see [tradingcharts/RULES.md](tradingcharts/RULES.md) for the nine
non-negotiable engineering pillars every change must satisfy.

### multiscreen/ — 4 Isolated Workspaces (port 5051)

Sidecar server hosting four independent dashboards without touching the main app.

**Launch:**
```bash
python3 tradingcharts/multiscreen/run.py
MULTISCREEN_PORT=5055 python3 tradingcharts/multiscreen/server.py   # custom port
```

**No CLI flags.** `run.py` installs `flask`, `requests`, `waitress` then execs
`server.py`.

| Property | Value |
|---|---|
| Port | `MULTISCREEN_PORT` env var, default `5051` |
| Upstream | `MULTISCREEN_UPSTREAM` env var, default `http://127.0.0.1:5050` |
| Server | `waitress` (`threads=24`), falls back to Flask dev server |
| State | `tradingcharts/multiscreen/state/<wsid>.json` — one per workspace |
| Workspaces | `default`, `ws2`, `ws3`, `ws4` |

**Routes (8):**

| Route | Method | Purpose |
|---|---|---|
| `/` | GET | Redirect to `/w/default` |
| `/w/<wsid>` | GET | Chart UI for a workspace; injects the localStorage shim |
| `/multiscreen/shim.js` | GET | Namespaces every `localStorage` key as `tc:<wsid>:` |
| `/static/<path>` | GET | Serves `../static/` (same assets as main app) |
| `/api/state?wsid=` | GET | Read workspace-local state |
| `/api/state?wsid=` | POST | Write workspace-local state |
| `/api/<path>` | GET/POST/PUT/DELETE/PATCH | Reverse-proxy to port 5050 |
| `/multiscreen/health` | GET | `{ok, port, upstream, workspaces}` |

**Key design point:** every `/api/*` call except `/api/state` is proxied
upstream, so there is exactly **one** Angel WebSocket and **one** candle cache
shared by all four workspaces. The main server's `state/state.json` is never
touched, and killing the sidecar leaves port 5050 running.

> **Requires the main app to be running first** — the sidecar proxies to 5050.

**URLs** (each is bookmarkable and refresh-safe, and keeps its own panes,
drawings, alerts, indicators, layout, theme, sync and watchlist):
`http://localhost:5051/w/default`, `/w/ws2`, `/w/ws3`, `/w/ws4`.

**How it works:** `/w/<wsid>` serves the original `../static/index.html` with a
small `shim.js` injected after `<head>`; the shim namespaces every `localStorage`
key with `tc:<wsid>:` so the four tabs cannot stomp on each other. Static assets
are served from `../static/` directly, so nothing is duplicated.

**Safety:** the main app at `http://localhost:5050/` is never modified or
restarted by multiscreen, and it keeps using its own `state/state.json`; the four
workspace state files in `multiscreen/state/` are entirely separate. Killing the
multiscreen process leaves the main server fully operational.

### screener/ — Valuation & Financials App (port 5052)

Flask app that scrapes **Screener.in** for company financials and falls back to
yfinance, exposing a financial time-series API rendered as charts.

**Launch:**
```bash
python3 screener/run.py
```

**No CLI flags.** `run.py` installs the **root** `requirements.txt` then execs
`app.py`.

| Property | Value |
|---|---|
| Port | Hardcoded `PORT = 5052` in `app.py` |
| Server | Flask dev server, `host=0.0.0.0` |
| State | `screener/state/state.json` (atomic `.tmp` → `replace()`) |
| Env | `SCREENER_USER`, `SCREENER_PASS` from root `.env` (optional) |
| Extra deps | **None** — no local `requirements.txt` |

**Routes (7):**

| Route | Method | Purpose |
|---|---|---|
| `/` | GET | Serve `static/index.html` |
| `/tc-static/<path>` | GET | Cross-link to `../tradingcharts/static/` assets |
| `/api/metrics` | GET | Metric catalog + metadata |
| `/api/search?q=` | GET | Company search → `{ticker, name, slug, url}` |
| `/api/stock` | GET | Financials for `symbol` + comma-separated `metrics` |
| `/api/state` | GET | Read persisted UI state |
| `/api/state` | POST | Persist UI state |
| `/api/health` | GET | `{ok, provider, auth_configured, auth_ok}` |

**Data:** Screener.in company pages (`/company/<TICKER>/consolidated/`, HTML
scrape, CSRF login) with yfinance fallback.

> Two caveats worth knowing. `run.py` sets `PORT=5052` in the environment but
> `app.py` **ignores it** and uses its hardcoded constant — changing the port
> means editing `app.py`. And unlike the other two apps, this one binds
> `0.0.0.0`, not `127.0.0.1`, so it is reachable from your local network.
> There is **no** `screener/README.md`.

---

## Data Layer

### data_provider.py — Unified OHLCV Provider

Drop-in replacement for `yfinance.download()` with a 3-tier fallback chain:

```
1. Angel One SmartAPI  (primary — free, complete NSE/BSE/SME coverage)
2. jugaad-data         (fallback — NSE only, scrapes nseindia.com)
3. yfinance            (last resort — broad coverage, sometimes flaky)
```

**API:**
```python
from data_provider import download

# Single ticker → flat DataFrame[Open,High,Low,Close,Volume]
df = download("RELIANCE.NS", period="1y")

# Multiple tickers → MultiIndex DataFrame
df = download(["RELIANCE.NS", "TCS.NS"], start="2024-01-01", end="2025-01-01")
```

All yfinance kwargs accepted and ignored for compatibility.

Daily bars from Angel go through `ohlcv_cache.py` (below), so most "Angel"
requests are answered from disk, and the newest closed sessions of NSE stocks
are usually filled from NSE's bhavcopy instead of one Angel call per stock.
A stock that Angel cannot serve quietly falls back to jugaad-data or yfinance;
yfinance lags a day, so a run can mix sources when Angel is throttled.

---

### angel_client.py — Angel One SmartAPI Adapter

Manages SmartAPI sessions, scrip master, and OHLCV fetching.

**Public API:**
- `angel_download(ticker, start, end, interval="1d")` → DataFrame
- `angel_download_many(tickers, start, end, max_workers=2)` → dict
- `get_angel_session()` → (api_key, jwt_token) — lazy, auto-relogin
- `refresh_token(force=False)` → bool

**Scrip Master:**
- ~25MB JSON file from Angel One, cached for 7 days at `.angel_scrip_master.json`
- Maps yfinance-style tickers (RELIANCE.NS) to Angel symboltoken + exchange

**Index Overrides:**
```python
INDEX_OVERRIDES = {
    "^NSEI":    ("NSE", "99926000", "Nifty 50"),
    "^CRSLDX":  ("NSE", "99926004", "Nifty 500"),
    "^NSEBANK": ("NSE", "99926009", "Nifty Bank"),
    "^BSESN":   ("BSE", "99919000", "Sensex"),
}
```

---

### email_sender.py — SMTP Email Utility

Shared module for sending consolidated reports with file attachments over SMTP/TLS.

**Usage (library only):**
```python
from email_sender import send_report
send_report(subject="...", body="...", attachments=["file1.xlsx", "chart.html"])
```

---

### ohlcv_cache.py — Incremental Daily-Bar Cache

Two-tier cache sitting in front of `angel_client`'s `getCandleData`, for **daily
bars only**. Intraday intervals (5m/15m/…) bypass it entirely, so live charting
behaviour is unchanged.

| Tier | Scope | Purpose |
|---|---|---|
| **L1** in-memory | Per-process dict, TTL-bounded (5 min) | Deduplicates repeat fetches within one run |
| **L2** on-disk | One gzipped CSV per `(symbol, interval)` in `.ohlcv_cache/` (schema-tagged header) | Cross-run incremental history — a re-run pulls only new bars |

**Correctness guards** (why it is safe to trust):
1. **Closed-sessions-only** — today's in-progress bar is served to the caller but
   never written to disk, so a partial bar can never be persisted. A run during
   market hours therefore *does* see today's half-formed bar; it is just not saved.
2. **Overlap-overwrite** — the last `OVERLAP_DAYS` (7) are re-fetched from Angel
   and merged with `keep="last"`, so provisional bars get finalised and
   split/adjustment restatements overwrite stale values. This sweep runs **once
   per symbol per day** (the `refreshed` date in the file header), not every run.
3. **Repair-or-rebuild** — individually bad rows (NaN OHLC, `High < Low`,
   negative volume, duplicate/unsorted dates) are dropped; only an unreadable
   file is discarded and re-fetched in full. Writes are atomic.
4. **Head watermark** — a stock listed after the requested start is not
   re-asked for history it cannot have (re-probed every 7 days).

**Bhavcopy top-up (Dec 2026).** When only the newest closed sessions of a cached
stock are missing, the cache asks `bhavcopy_topup.py` first (next section). It
adds those sessions without an Angel call, or declines, and the Angel path above
runs unchanged. It never replaces stored bars and never touches the `refreshed`
date, so the Angel sweep still runs on each stock's rotation day.

The cache is a performance layer, never a source of truth — deleting it costs
time, never correctness.

**Library module — not runnable.** Used by everything that fetches daily bars
through `angel_client` / `data_provider`: the `run_all.py` scenarios that need
stock prices (stage_analysis, custom_sector_index, sector_momentum, rrg_chart,
sector_breadth via premarket_dashboard), `ipo_listing_gainers.py` pricing,
`breakout_scanner_angel.py`, the portfolio modules and tradingcharts' daily charts.

---

### bhavcopy_topup.py — NSE Bhavcopy Top-up for the Daily-Bar Cache

**Why:** the first `run_all.py` of a day spent ~25 of ~27 minutes asking Angel
for each stock's newest bar, one call per stock (Angel allows 3/s and throttles
to 1/s). NSE publishes every stock's bar for a session in **one** file,
`sec_bhavdata_full_DDMMYYYY.csv` (~0.4 MB, ~3,500 rows).

**What it does:** supplies the newest *closed* sessions of an NSE stock the cache
already holds. The long history stays as Angel stored it (split/bonus-adjusted).
Measured on 939 stocks: open/high/low/volume identical to Angel's stored bars;
sampled closes identical to a direct Angel fetch (69/69).

**It is used only when ALL of these hold** — otherwise the Angel path runs:

| Rule | Why |
|---|---|
| `.NS` stock (not an index, not `.BO`) with a row in the file (series EQ/BE/BZ/SM/ST) | The file only covers NSE equities |
| Only newest sessions missing, at most 10 weekdays | Older gaps and new symbols need Angel's adjusted history |
| Not (end date = today **and** NSE open 09:00–15:45 IST) | Bhavcopy has no partial day; the live bar still comes from Angel |
| The file's `PREV_CLOSE` equals our stored last close (±0.15%) | Stored prices are adjusted, bhavcopy is raw — a split/bonus breaks this, sending the stock to Angel |
| Every session up to the newest is published | A missing weekday *before* a later file is a holiday (remembered in `holidays.json`); an unpublished newest day is never guessed |
| Not the stock's rotation day | Each stock still gets a real Angel sweep every `BHAVCOPY_REVERIFY_DAYS` (3) days, staggered, so any vendor restatement is picked up |

**Storage:** `data/bhavcopy/sec_bhavdata_full_YYYYMMDD.csv` (raw file, kept
permanently, ~100 MB/year — validated before saving), `holidays.json`, and
`topup_log.jsonl` (per-run counts: extended, and each fallback reason).

**Timing:** today's file appears some time after the 15:45 close; until then
every stock falls back to Angel exactly as before. The speed-up shows on morning,
weekend and after-publication runs (cold `run_all.py`: ~14–16 min instead of ~25).

**Config:** `BHAVCOPY_TOPUP=0` turns it off; `BHAVCOPY_REVERIFY_DAYS`,
`BHAVCOPY_MAX_GAP`, `BHAVCOPY_DIR`. Downloads retry, and three failed days pause
NSE requests for 5 minutes. Any error falls back to Angel — never fatal.

**Library module — not runnable.**

---

## Scheduling & Automation

### launchd (macOS)

The pipeline is scheduled via a launchd plist (`com.analysis.runall`) that triggers `scripts/run_market_analysis.sh` at **18:00 IST, Monday–Friday**.

### scripts/run_market_analysis.sh

Wrapper script responsibilities:
1. `cd` into project directory
2. Activate the venv — sources `venv/bin/activate` **if present** (currently the
   legacy Python 3.9 `venv/`), otherwise falls back to system `python3`. See note below.
3. Load `.env` (exports all EMAIL_*, ANGEL_* variables)
4. Run `python3 run_all.py` with output to timestamped log
5. Skip weekends defensively (re-checks day-of-week)
6. Prune logs older than 30 days

> **Venv mismatch note:** the wrapper activates `venv/` (3.9), while the
> canonical interactive environment is `.venv/` (3.11). If you consolidate on
> `.venv`, update line 39–41 of `scripts/run_market_analysis.sh` to source
> `.venv/bin/activate` so scheduled runs use the same interpreter and deps.

### launchd Setup & Operations

**Files:**
- `scripts/run_market_analysis.sh` — wrapper script
- `~/Library/LaunchAgents/com.analysis.runall.plist` — agent (5 calendar entries, one per weekday)

**Install (one-time):**

```bash
chmod +x scripts/run_market_analysis.sh

# Plist already lives in ~/Library/LaunchAgents
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.analysis.runall.plist
launchctl enable    gui/$(id -u)/com.analysis.runall
```

**TCC permission (one-time):** macOS blocks `/bin/bash` from accessing
`~/Documents` unless granted. Go to **System Settings → Privacy & Security
→ Full Disk Access → +**, type `/bin/bash` (⌘⇧G), enable the toggle.

**Daily ops:**

```bash
# Manual trigger
launchctl kickstart -k gui/$(id -u)/com.analysis.runall

# Tail today's log
tail -f logs/run_all_*.log

# Disable / uninstall
launchctl bootout gui/$(id -u)/com.analysis.runall
```

---

### GitHub Actions (Cloud Schedule)

`.github/workflows/scenarios.ymlaaa` and `portfolio.ymlaaa` hold an alternate
cloud schedule (cron `0 13 * * 1-5` ≈ 18:30 IST for the market sweep). **They are
currently disabled:** GitHub only reads `.yml` / `.yaml`, so the `.ymlaaa` suffix
makes it ignore them. Rename to `.yml` to re-enable. When active, the workflow
checks out the repo, installs deps,
runs `run_all.py` with secrets injected from GitHub Actions secrets, uploads
the Excel + charts as artifacts, and dispatches a follow-on `send-email` job.

---

## Output Files — Which Script Produces What

Complete producer → output map. **Lifecycle**: *Overwritten* = same path every
run; *Timestamped* = new file per run, old ones accumulate; *Append-only* =
history grows and is never pruned.

### Orchestrators

| Producer | Output | Location | Lifecycle |
|---|---|---|---|
| `run_all.py` | `market_analysis_report.xlsx` (9 sheets in the latest run) | root | Overwritten |
| `run_all.py` | `market_charts.html` (8 charts, tabbed) | root | Overwritten |
| `run_all.py` | 8 per-scenario chart HTML files | root | Built, embedded into `market_charts.html`, then **deleted** |
| `portfolio/portfolio_run_all.py` | `portfolio_report.xlsx` (~16 sheets) | `portfolio/` | Overwritten |
| `portfolio/portfolio_run_all.py` | `premarket_dashboard_chart.html` | `portfolio/` | Overwritten |

### Scenario modules (when run standalone)

Under `run_all.py` the `.xlsx` files below are **deleted after capture** — their
data goes into `market_analysis_report.xlsx`; the chart HTML is embedded into
`market_charts.html` and then deleted too. Both persist only on a standalone run.

| Producer | Excel | Chart HTML |
|---|---|---|
| `BulkBlock.py` | `BULK_BLOCK_Deals_<timestamp>.xlsx` / `BULK_BLOCK_Range_<from>_<to>.xlsx` | — |
| `custom_sector_index.py` | `custom_sector_index.xlsx` | `custom_sector_index_chart.html` |
| `fii_flows.py` | `fii_flows.xlsx` | `fii_flows_chart.html` |
| `fii_sector_flows.py` | `fii_sector_flows.xlsx` | `fii_sector_flows_chart.html` |
| `sector_momentum.py` | `sector_momentum.xlsx` | `sector_momentum_chart.html` |
| `nse_ready_sectors.py` | `nse_sector_rs.xlsx` | `nse_sector_rs_chart.html` |
| `rrg_chart.py` | `rrg_chart.xlsx` | `rrg_chart.html` |
| `sector_breadth.py` | — | `sector_breadth.html` |
| `stage_analysis.py` | `stage_analysis.xlsx` | `stage_analysis.html` |
| `fii_stake_tracker.py` (standalone only) | `fii_stake_tracker.xlsx` | — |
| `sector_rotation.py` (standalone only) | `Output/sector_rotation.xlsx` | `Output/sector_rotation.html` |

All of the above take `-o PREFIX` / `--output PREFIX`, which changes the stem of
both the `.xlsx` and the `_chart.html`.

> `rrg_chart.py` builds its chart as `prefix + ".html"`, so the file is
> **`rrg_chart.html`** — not `rrg_chart_chart.html`. A stale
> `Output/rrg_chart_chart.html` from an older prefix may still exist; ignore it.

### Breakout family

| Producer | Output | Location | Lifecycle |
|---|---|---|---|
| `breakout_scanner_angel.py` | `breakout_watchlist.xlsx` (4 sheets) | root | Overwritten |
| `breakout_scanner_angel.py` | `breakout_watchlist_<tag>.xlsx` (with `--out-tag`) | root | One per tag |
| `breakout_scanner_angel.py` | `screener_data.xlsx` | `Output/` | Overwritten |
| `breakout_scanner_angel.py` | `tv_breakouts_combined.txt` | root | Overwritten |
| `breakout_scanner_angel.py` | `logs_breakout_scanner_angel_v35_<timestamp>.txt` | root | Timestamped |

### Standalone analysis

| Producer | Output | Location | Lifecycle |
|---|---|---|---|
| `ipo_listing_gainers.py` | `ipo_listing_gainers.csv` | root | Overwritten |
| `ipo_listing_gainers.py` | `ipo_listing_gainers.xlsx` (3 sheets) | root | **Merged** — Sheet 2 keeps existing names |
| `ipo_listing_gainers.py` | `nse_past_issues.json`, `bse_public_issues.json` | `data/ipo/` | **Append-only** |
| `fno_max_oi.py` | `fno_<month>.xlsx` e.g. `fno_aug.xlsx` | root | Appends to latest; `--new` starts fresh |
| `india_macro.py` | `india_macro_data.xlsx` (Overview + 1 sheet/indicator) | root | Overwritten |
| `india_macro.py` | `india_macro_dashboard.html` | root | Overwritten |
| `india_macro.py` | `<indicator_id>.csv` (28 files) | `data/india_macro/` | **Append-only** |
| `forensic_accounting.py` | `forensic_report_<SYMBOL>_<timestamp>.pdf` | root | Timestamped |

### Portfolio modules (when run standalone)

Each writes into `portfolio/` and is overwritten every run. Under
`portfolio_run_all.py` these become sheets inside `portfolio_report.xlsx` instead.

| Producer | Output |
|---|---|
| `portfolio_tracker.py` | `portfolio_tracker.xlsx` |
| `position_health.py` | `position_health.xlsx` |
| `sl_target_tracker.py` | `sl_target.xlsx` (also generates a `holdings_meta.csv` template if missing) |
| `risk_metrics.py` | `risk_metrics.xlsx` |
| `correlation_clusters.py` | `correlation_clusters.xlsx` |
| `pledge_promoter.py` | `pledge_promoter.xlsx` |
| `mf_overlap.py` | `mf_overlap.xlsx` |
| `events_calendar.py` | `events_calendar.xlsx` |
| `premarket_dashboard.py` | `premarket_dashboard.xlsx` + `premarket_dashboard_chart.html` |

### Web apps (state, not reports)

| Producer | Output | Contents |
|---|---|---|
| `tradingcharts/app.py` | `tradingcharts/state/state.json` | Watchlists, drawings, alerts, pane layout, theme |
| `tradingcharts/multiscreen/server.py` | `tradingcharts/multiscreen/state/<wsid>.json` | One per workspace: `default`, `ws2`, `ws3`, `ws4` |
| `screener/app.py` | `screener/state/state.json` | UI selections and settings |
| `tradingcharts/app.py` | `tradingcharts/logs/` | Per-day subdirectories |

### Caches (safe to delete — costs time, never correctness)

| Producer | Path | Purpose |
|---|---|---|
| `angel_client.py` | `.angel_scrip_master.json` | ~25 MB scrip master, 7-day TTL |
| `screener_client.py` | `.cache/screener_client/` | Shared screener.in page cache, 7-day TTL |
| `ohlcv_cache.py` | `.ohlcv_cache/*.csv.gz` | One gzipped CSV per `(symbol, interval)`, daily bars only |
| `ipo_listing_gainers.py` | `.cache/ipo_gainers/` | IPO Platform pages and investor lists (served only while verified fresh), prices, anchor readings (`anchors/`, `attempts/`), OCR text and page renders (`ocr/`, `render/`), `anchor_probe.json` |
| `forensic_accounting.py` | `.cache/screener_<md5>.html` | Scraped Screener.in pages |
| `fii_flows.py` | `fii_equity_cache.csv` | **Append-only**, deduped by date |
| `fii_flows.py` | `fii_oi_cache.csv` | **Append-only** derivatives OI |
| `mf_overlap.py` | ETMoney scheme cache | 30-day TTL |
| `scripts/run_market_analysis.sh` | `logs/run_all_<timestamp>.log` | Auto-pruned after 30 days |

> `data/bhavcopy/` holds NSE's daily bhavcopy files. NSE's archive can usually
> re-serve them, so deleting them costs re-downloads, not data — but they are
> kept on purpose as a permanent local copy.
>
> **Do not delete `data/`.** `data/ipo/`, `data/india_macro/` and
> `data/scorecard_snapshots.csv` are append-only histories that **cannot be
> rebuilt** — the exchanges and regulators publish only current windows, so
> anything not banked at the time is gone permanently.

### Where everything lands

```
Analysis/
├── market_analysis_report.xlsx            ← run_all.py main report
├── market_charts.html                     ← 8 charts, tabbed (per-chart files are deleted)
├── breakout_watchlist.xlsx                ← scanner
├── tv_*.txt                               ← TradingView watchlists
├── ipo_listing_gainers.{csv,xlsx}         ← IPO gainers + anchor lists
├── india_macro_data.xlsx
├── india_macro_dashboard.html
├── fno_<month>.xlsx
├── BULK_BLOCK_Deals_<ts>.xlsx             ← only when BulkBlock.py is run alone
├── fii_stake_tracker.xlsx                 ← quarterly, standalone
├── forensic_report_<SYM>_<ts>.pdf
│
├── Output/
│   ├── sector_rotation.{html,xlsx}        ← sector_rotation.py
│   ├── screener_data.xlsx
│   └── review_<ts>.xlsx  /  review_cumulative.csv     ← archived review data
│
├── portfolio/
│   ├── portfolio_report.xlsx              ← unified portfolio report
│   ├── premarket_dashboard_chart.html
│   ├── <module>.xlsx                      ← per-module standalone outputs
│   ├── holdings_meta.csv                  ← user-maintained SL/Target levels
│   └── mf_holdings.csv
│
├── data/                                  ← APPEND-ONLY, never delete
│   ├── ipo/{nse_past_issues,bse_public_issues}.json
│   ├── india_macro/<indicator>.csv        (28 files)
│   ├── scorecard_snapshots.csv
│   └── scorecard_history.csv
│
├── logs/<YYYY-MM-DD>/                     ← pruned after 30 days
└── .cache/, .angel_scrip_master.json      ← disposable
```

---

## Inter-Module Dependencies

```
run_all.py
 ├── BulkBlock.py ──→ exchange_http, investor_registry
 ├── custom_sector_index.py ──→ data_provider → angel_client → ohlcv_cache → bhavcopy_topup, exchange_http
 ├── fii_flows.py
 ├── fii_sector_flows.py
 ├── sector_momentum.py ──→ data_provider → angel_client
 ├── nse_ready_sectors.py
 ├── rrg_chart.py ──→ data_provider → angel_client
 ├── sector_breadth.py ──→ valuation_screen → valuation_inputs → valuation_models
 └── stage_analysis.py ──→ data_provider, llm_client

Standalone (manual):
 fii_stake_tracker.py ──→ screener_client, investor_registry, llm_client
                          └─ writes .cache/fii_stake_history.csv ──→ read by sector_rotation.py
 sector_rotation.py
 breakout_scanner_angel.py ──→ data_provider → angel_client, screener_client, llm_client
 breakout_validation.py ──→ breakout_scanner_angel, breakout_labels
 valuation_screen.py ──→ valuation_inputs → valuation_models
 ipo_listing_gainers.py ──→ screener_client, exchange_http
 forensic_accounting.py ──→ tickertape_client, screener_client, valuation_models
 fno_max_oi.py, india_macro.py, backfill_history.py, cache_cleanup.py

portfolio/portfolio_run_all.py
 ├── holdings_loader.py (shared by all below)
 ├── portfolio_tracker.py
 ├── position_health.py ──→ data_provider → angel_client
 ├── sl_target_tracker.py
 ├── risk_metrics.py ──→ _prices.py → data_provider
 ├── correlation_clusters.py ──→ _prices.py → data_provider
 ├── pledge_promoter.py (Tickertape API)
 ├── mf_overlap.py (ETMoney API)
 ├── events_calendar.py (NSE API)
 └── premarket_dashboard.py ──→ data_provider

All network-data scripts → email_sender.py (when emailing)
```

---

## Logging

- **Location:** `logs/<YYYY-MM-DD>/` (date-stamped directories)
- **Source:** `scripts/run_market_analysis.sh` writes to `logs/run_all_<timestamp>.log`
- **Retention:** Logs older than 30 days are auto-pruned by the shell wrapper
- **Content:** Full stdout + stderr from the entire pipeline run

---

## Data Sources

All data flows through public/free sources. No paid market-data feeds.

| Source | Used by | Auth |
|---|---|---|
| **Angel One SmartAPI** | `data_provider.py` (primary OHLCV, through `ohlcv_cache.py`) | `.env`: `ANGEL_*` |
| **NSE equity bhavcopy** (`sec_bhavdata_full`) | `bhavcopy_topup.py` → `ohlcv_cache.py` (newest closed sessions of cached NSE stocks) | None |
| **Angel One WebSocket** | `tradingcharts/app.py` (live ticks) | `.env`: `ANGEL_*` |
| **jugaad-data** (NSE scrape) | `data_provider.py` (fallback) | None |
| **yfinance** | `data_provider.py` (final fallback), indices; called **directly** by `forensic_accounting.py`, `sector_rotation.py`, `ipo_listing_gainers.py` (price fallback), `sector_momentum.py` / `rrg_chart.py` (benchmark fallback) | None |
| **NSE archives CSV** | `breakout_scanner_angel.py` (F&O list) | None |
| **NSE API** (large-deal snapshot) | `BulkBlock.py` | Cookie-managed session |
| **BSE JSON API** | `BulkBlock.py` (primary BSE) | None |
| **BSE HTML scrape** | `BulkBlock.py` (fallback) | None |
| **NSDL FPI fortnightly** | `fii_sector_flows.py` | None |
| **NSDL FPI monthly** | `fii_flows.py` | None |
| **NSE BhavCopy (F&O)** | `fno_max_oi.py` (default EOD source) | None |
| **Tickertape Screener API** | `fii_stake_tracker.py`, `pledge_promoter.py` | None |
| **screener.in** | `fii_stake_tracker.py` (fallback), `breakout_scanner_angel.py`, `forensic_accounting.py`, `ipo_listing_gainers.py`, `screener/app.py` — all via `screener_client.py` | `.env`: `SCREENER_*` |
| **ETMoney** | `mf_overlap.py` (MF scheme lists) | None |
| **RBI / AMFI / CEA / PPAC / NSDL / CDSL** | `india_macro.py` (28 indicators) | None |
| **NSE corporate APIs** | `events_calendar.py`, `forensic_accounting.py` | None |
| **NSE index files** (niftyindices.com, `ind_close_all`) | `nse_ready_sectors.py`, `sector_rotation.py` | None |
| **NSE / BSE IPO feeds** (past issues, public issues, scrip master) | `ipo_listing_gainers.py` (append-only ledgers in `data/ipo/`) | None |
| **NSE / BSE anchor-allocation filings** (PDF) | `ipo_listing_gainers.py` (`anchor_pdfs/`, OCR when scanned) | None |
| **IPO Platform** (ipoplatform.com) | `ipo_listing_gainers.py` (IPO index, anchor books, investor deal lists) | None |
| **NSE insider (PIT) / SAST filings** | `BulkBlock.py` (insider_trades sheet) | Cookie-managed session |

### Where each script's data comes from

"Daily bars" means the cached path: Angel One → `ohlcv_cache.py` (+ bhavcopy for
the newest closed sessions) → jugaad-data → yfinance.

| Script | Prices | Other data |
|---|---|---|
| `run_all.py` → `stage_analysis.py` | Daily bars (~1,000 stocks; does the day's big download) | LLM notes |
| `run_all.py` → `custom_sector_index.py` | Daily bars | NSE/BSE corporate actions, jugaad-data |
| `run_all.py` → `sector_momentum.py`, `rrg_chart.py` | Daily bars; yfinance fallback for benchmarks | — |
| `run_all.py` → `sector_breadth.py` | Daily bars (via `premarket_dashboard`) | Tickertape, valuation models |
| `run_all.py` → `nse_ready_sectors.py` | NSE index files (niftyindices, `ind_close_all`) | — |
| `run_all.py` → `BulkBlock.py` | — | NSE/BSE bulk & block deals, NSE insider/SAST filings |
| `run_all.py` → `fii_flows.py`, `fii_sector_flows.py` | — | NSE, NSDL FPI |
| `ipo_listing_gainers.py` | Daily bars; yfinance fallback | NSE/BSE IPO feeds, IPO Platform, anchor PDFs (OCR), Screener.in, LLM |
| `breakout_scanner_angel.py` | Daily bars (Angel + `ohlcv_cache`) | NSE/BSE lists, Screener.in, LLM |
| `fii_stake_tracker.py` | Daily bars via `stage_analysis` | Screener.in, Tickertape, BSE, NSE |
| `sector_rotation.py` | NSE index files; yfinance | niftyindices / NSE constituents, FII-stake history |
| `forensic_accounting.py` | yfinance (direct) | Tickertape, Screener.in, NSE corporate filings, LLM |
| `india_macro.py` | — | RBI, AMFI, CEA, PPAC, NSDL, CDSL, data.gov.in, steel.gov.in |
| `fno_max_oi.py` | — | NSE F&O bhavcopy, Angel |
| Portfolio modules | Daily bars (`_prices.py` / `data_provider`) | Tickertape, ETMoney, NSE |
| `tradingcharts/app.py` | Daily: daily bars; intraday + live ticks: Angel directly (never cached); some indices: yfinance | NSE/BSE insider filings |

---

## Relative Strength Benchmarks

Different scripts use different benchmarks depending on the analysis level:

| Script | Benchmark | Rationale |
|--------|-----------|-----------|
| `sector_momentum.py` | Nifty 50 | Correct for sector-level RS |
| `rrg_chart.py` | Nifty 50 | Correct for sector rotation |
| `breakout_scanner_angel.py` | Nifty 500 (^CRSLDX) | Individual stock RS — broader universe |
| `position_health.py` | Nifty 500 (^CRSLDX) | Individual stock RS for owned names |

---

## Key Configuration Files

| File | Purpose |
|------|---------|
| `.env` | All credentials and SMTP config |
| `index_constituents.json` | Sector definitions for custom_sector_index, sector_momentum, rrg_chart |
| `portfolio/holdings_meta.csv` | User-maintained SL/Target levels per position |
| `portfolio/mf_holdings.csv` | MF holdings context for overlap analysis |
| `rules.md` | Trading rules reference |
| `TRADING_STRATEGY.md` | Trading strategy documentation |

---

## Troubleshooting

| Symptom | Where to look / Fix |
|---|---|
| Pipeline output / scenario errors | `logs/run_all_<timestamp>.log` |
| launchd refused to start | `logs/launchd.err.log` |
| "Operation not permitted" | TCC — grant Full Disk Access to `/bin/bash` |
| Email skipped | Check `EMAIL_PASSWORD` in `.env` |
| Angel rate-limit errors | Ensure single-threaded login (handled automatically) |
| BSE deals empty | BSE JSON API sometimes 0-rows pre-EOD; HTML fallback kicks in |
| Scrip master download hangs | Delete `.angel_scrip_master.json` and re-run |
| Delisted stock errors | Gracefully skipped — check logs for specific tickers |

---

## Complete Command Reference

Every runnable entry point in one place. All commands assume:

```bash
cd /Users/ankit.srivastava/Documents/Analysis && source .venv/bin/activate
```

### Orchestrators

```bash
python3 run_all.py                                  # 9 scenarios + email
python3 run_all.py --no-email                       # 9 scenarios, no email
python3 run_all.py --skip bulk_block rrg            # skip named scenarios
# scenario names: bulk_block sector_index fii_flows fii_sector_flows
#                 sector_momentum nse_sector_rs rrg sector_breadth stage_analysis

python3 portfolio/portfolio_run_all.py              # 10 scenarios + email
python3 portfolio/portfolio_run_all.py --no-email   # 10 scenarios, no email
```

### Scenario modules (also runnable standalone)

```bash
python3 BulkBlock.py [--dry-run] [--from DD-MM-YYYY --to DD-MM-YYYY] [--out FILE]
python3 custom_sector_index.py [-c FILE] [-o PREFIX]
python3 fii_flows.py            [-o PREFIX] [--refresh]
python3 fii_sector_flows.py     [-o PREFIX]
python3 sector_momentum.py      [-c FILE] [-o PREFIX]
python3 nse_ready_sectors.py    [-o PREFIX]
python3 rrg_chart.py            [-o PREFIX]
python3 sector_breadth.py
python3 stage_analysis.py       [-o PREFIX] [--lookback N] [--no-llm]
```

### Standalone only (not in `run_all.py`)

```bash
python3 fii_stake_tracker.py    [-o PREFIX] [--no-llm]   # quarterly; default prefix: fii_stake_tracker
python3 sector_rotation.py      [--universe nse|custom|other|both|all] [--offline] [--no-llm] [--selftest] [--start YYYY-MM-DD] [--benchmark exsector|nifty500]
python3 valuation_screen.py     [--only SYM1,SYM2]
python3 breakout_validation.py  [--folds N] [--collapse] [--unlock-holdout]
python3 backfill_history.py     [--dry-run] [--years 20] [--limit N] [-v]
python3 cache_cleanup.py        [--dry-run]
```

### Breakout family

```bash
python3 breakout_scanner_angel.py \
    [--max 0] [--min-score 50] [--lookback 252] [--no-strict] \
    [--high-conviction] [--symbols-csv FILE] [--screener-url URL] \
    [--out-tag TAG]
```

### Standalone analysis

```bash
python3 ipo_listing_gainers.py \
    [--start 2025-01-01] [--end TODAY] [--threshold 50] [--window-days 30] \
    [--workers 5] [--limit 0] [--bse-recent] [--anchor-dir ./anchor_pdfs] \
    [--freq-words 2] [--no-ocr] [--out CSV] [--xlsx XLSX]

python3 fno_max_oi.py       [--expiry weekly|monthly] [--live] [--new]

python3 forensic_accounting.py SYMBOL [--compare PEER1,PEER2] [--quick-peers] [--no-llm]

python3 india_macro.py                          # rebuild dashboard, no fetch
python3 india_macro.py --fetch-direct           # production run
python3 india_macro.py --fetch-all              # OGD + direct + browser
python3 india_macro.py --fetch-browser
python3 india_macro.py --list
python3 india_macro.py --print INDICATOR_ID
python3 india_macro.py --add INDICATOR_ID 2025-05 38.5
python3 india_macro.py --ogd-test UUID
python3 india_macro.py --ogd-find QUERY
```

### Portfolio modules (each takes `--out`, all defaults are correct)

```bash
python3 portfolio/portfolio_tracker.py
python3 portfolio/position_health.py
python3 portfolio/sl_target_tracker.py
python3 portfolio/risk_metrics.py
python3 portfolio/correlation_clusters.py
python3 portfolio/pledge_promoter.py
python3 portfolio/mf_overlap.py
python3 portfolio/events_calendar.py
python3 portfolio/premarket_dashboard.py
```

### Web apps (long-running servers, no flags)

```bash
python3 tradingcharts/run.py                    # port 5050
python3 tradingcharts/multiscreen/run.py        # port 5051 (needs 5050 up)
python3 screener/run.py                         # port 5052

PORT=5060 python3 tradingcharts/app.py                        # override port
MULTISCREEN_PORT=5055 python3 tradingcharts/multiscreen/server.py
```

### Scheduling

```bash
launchctl kickstart -k gui/$(id -u)/com.analysis.runall   # trigger now
launchctl bootout   gui/$(id -u)/com.analysis.runall      # disable
tail -f logs/run_all_*.log                                # watch
```

### Not runnable (library modules — import only)

`data_provider.py` · `angel_client.py` · `ohlcv_cache.py` · `email_sender.py` ·
`portfolio/holdings_loader.py` · `portfolio/_prices.py`

---

## License & Disclaimer

For personal research use only. All scraped data is sourced from public
exchange/regulator endpoints. No financial advice. Use at your own risk.
