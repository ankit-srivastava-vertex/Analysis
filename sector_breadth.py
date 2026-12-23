"""
sector_breadth.py — sector-level market breadth for the "Breadth" tab
======================================================================

SUMMARY
-------
Renders a standalone HTML page with six sub-tabbed views. The first five are
small-multiples grids holding one separate line chart per NSE sector, plus a
NIFTY 500 benchmark panel; each carries its own explainer block describing what
the metric is and how to read it:

  1. % stocks above 200-EMA  — primary trend participation
  2. % stocks above 50-EMA   — intermediate participation
  3. % stocks above 20-EMA   — short-term stretch / timing
  4. New 52-week highs       — leadership expansion
  5. Advance-Decline line    — cumulative net participation
  6. Valuation               — median / weighted / mean trailing P/E per sector,
                               then the comparative RS of every sector in a table

The sixth tab is a valuation and relative-strength reference rather than a
breadth time series. Its P/E section (``_build_pe_panel``) comes from a single
Tickertape query and covers the same sector set as the other tabs; if no P/E
data can be fetched or cached the section shows a notice instead.

P/E: three averages are shown side by side because one is misleading.
  * Median P/E   — the typical stock; immune to outliers; the headline bar.
  * Weighted P/E — total market cap / total earnings of the profitable members;
                   what the sector as a whole costs, large caps dominate it.
  * Mean P/E     — the plain average, computed only over P/E <= PE_CAP because
                   one micro-cap at P/E 900 would drag a small sector's mean far
                   above anything its members trade at.
Loss-making members (P/E missing or <= 0) are excluded from every statistic and
counted per sector. Source: Tickertape's public screener endpoint (the one
``fii_stake_tracker`` uses): one paginated query returns ``ttmPe`` and market
cap for ~5,900 stocks in ~30 calls, matched on the NSE ticker and cached to
``.cache/tickertape_pe.csv`` for PE_CACHE_HOURS (stale cache is used if a
refresh fails). It is a snapshot with no history; ``ttmPe`` is trailing, so
cyclicals look cheapest at the earnings peak; and sectors are not comparable on
P/E alone (banks structurally trade on low multiples, software on high ones).

The "All sectors - detail" table also carries valuation columns (``_val_stats``):
  * Wtd / Median P/B, Median ROE, Justified P/B = (ROE - g)/(CoE - g) with the
    median ROE, g 5%, CoE 13% (sector beta 1), and P/B / justified. The level is
    inflated by the fixed rule, so read each sector against the NIFTY 500 row.
    (A justified P/E was dropped: ~9x for any ROE of 12-25%, it only rescales P/E.)
  * Value / mcap: market-cap-weighted fair value / price over members with a HIGH or
    MEDIUM confidence value (DCF; P/B-ROE for banks, NBFCs, insurers), built bottom-up
    by valuation_screen.member_values (Tickertape only, cached 7 days). Shown only
    with >= 3 stocks and >= MIN_VAL_COVER (30%) of the sector's market cap; the
    cover % is printed beside it.
  * Fwd P/E (model): market cap / sum of member earnings x (1 + own model growth).
    NOT consensus; same coverage rule.

Its RS section (comparative RS from Sector Momentum + NSE Sector RS) cannot be
built here: NSE Sector RS runs after this scenario. ``build_html`` therefore
writes a placeholder between ``RS_START``/``RS_END`` markers and ``run_all``
calls ``inject_rs_tables`` once every scenario has finished. Run standalone, the
placeholder stays and says so. The table is click-to-sort. Comparative RS levels
are anchored to an arbitrary window start, so only the change is comparable
across sectors: ``RS Week 4`` is four calendar weeks before ``RS Week 0`` (five
snapshots, four gaps), hence the 4-week delta, which is also the default sort.
The level-comparable Mansfield RS table lives in stage_analysis.html (sub-tab
"Stage Analysis"), built from the same Stage Sectors frame as the workbook.

The three EMA sub-tabs share a fixed 0-100 y-range so sectors stay comparable
at a glance. The new-highs and A-D sub-tabs autoscale per panel, because a
single runaway sector otherwise squashes every other panel into a flat line.

The moving averages are **exponential**, not simple. That is a deliberate
departure from the published convention: "% above 200-DMA" as quoted by market
data vendors is a simple average, so these readings turn earlier but are not
comparable with those figures. Labels say EMA everywhere so the chart cannot
misrepresent its own maths.

DATA SOURCE
-----------
All data comes from `portfolio.premarket_dashboard.compute_sector_breadth()`,
which covers three sector taxonomies in one download:

  * the 20 official NSE ``Industry`` buckets (ind_nifty500list.csv, cached
    weekly) — the macro view,
  * the 32 official NSE sector indices (Bank, IT, Defence, Manufacturing …),
    shown with an ``I:`` prefix after the Industry panels. Their member lists
    are written by sector_rotation.py (data/sector_rotation/nse_sector_members.json),
    so every tab uses the same sector membership, and
  * the 41 curated fine-grained sectors from ``index_constituents.json``
    (PSBs, Transformers, SpecialityChemicals …), shown with a ``C:`` prefix
    and grouped last.

The custom sectors pull in ~450 symbols from outside the NIFTY 500, so this
tab now drives a materially larger download than the NSE-only version did.
That is the price of segregation the 20-bucket taxonomy cannot express.

NORMALISATION (deliberate deviation from raw counts)
----------------------------------------------------
Sector member counts range from ~5 to ~101 stocks, so raw counts are not
comparable across sectors — Financial Services would dominate every chart
purely by size. Therefore:

  * New 52-week highs is plotted as % of the stocks *eligible* that day
    (``HiLoBase``: printed a bar and carry a full 52-week window); the
    stock count is shown in the hover tooltip.
  * The A-D line is plotted as cumulative net up-days *per stock*: each
    day's net advance is divided by that day's eligible count
    (``AdvDecBase``) before the cumulative sum, so a day when half the
    sector did not trade cannot masquerade as a weak day. It is rebased to
    0 at the left edge of the window, so read slope and sign, not level;
    the raw cumulative count is shown in the hover tooltip.

The percentage denominators are the per-metric eligible counts produced by
``_breadth_from_px``, never the sector roster — a member with no bar or too
short a history would otherwise silently deflate the reading.

The EMA charts are already percentages and need no adjustment.

OUTPUT
------
`<output_prefix>.html` — self-contained (Plotly via CDN), designed to be
iframe-embedded by run_all.build_combined_chart(). No Excel output.

READING THE CHARTS
------------------
Each sub-tab renders its own detailed explainer above the grid (see the
``PANELS`` table). In short:

  * >60% above 200-EMA  = healthy participation; <30% = washed out.
  * Index rising while % above 200-EMA falls = narrowing, late-stage rally.
  * 20-EMA washed out while 200-EMA stays healthy = strong sector on sale.
  * A rising A-D line confirms a rally; a flat/falling one warns it is
    carried by a handful of names.
"""

import os
import re
import sys
import math
import time
import datetime as dt
from html import escape as _escape

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import requests
from plotly.subplots import make_subplots

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from portfolio.premarket_dashboard import (  # noqa: E402
    compute_sector_breadth, _fetch_all_sectors, _fetch_nifty500,
)
import valuation_models as vm  # noqa: E402

# Delimit the part of the Valuation tab that run_all fills in after every
# scenario has finished (see inject_rs_tables).
RS_START = "<!--RS_START-->"
RS_END = "<!--RS_END-->"

# Display window (calendar days). Matches premarket_dashboard's own breadth
# lookback so both share the identical download window and cache entries.
LOOKBACK_DAYS = 180

# Sectors with fewer members than this are dropped: in a 4-stock bucket
# "% above 200-EMA" can only take the values 0/25/50/75/100, which makes any
# threshold rule a coin flip. Five is the floor the curated custom sectors
# need; read anything in the 5-8 range as a hint, not a signal.
MIN_SECTOR_STOCKS = 5

BENCHMARK = "NIFTY 500"

# Marks a panel as coming from index_constituents.json rather than the NSE
# Industry column; must match premarket_dashboard.CUSTOM_SECTOR_PREFIX.
CUSTOM_PREFIX = "C: "
# Official NSE sector indices (Bank, IT, Defence ...); must match premarket_dashboard.INDEX_SECTOR_PREFIX.
INDEX_PREFIX = "I: "


def _group_rank(sector: str) -> int:
    """Display order of the three taxonomies: NSE Industry, then I: indices, then C: custom."""
    return 2 if sector.startswith(CUSTOM_PREFIX) else 1 if sector.startswith(INDEX_PREFIX) else 0

# Small-multiples grid: each sector gets its own chart inside every sub-tab.
# All four are pixels; the figure height and the subplot spacing fraction are
# derived from them so the panels keep a constant size as sectors are added.
GRID_COLS = 3
PANEL_HEIGHT = 210   # plot height of one grid row
ROW_GAP = 54         # gap between rows; holds the next row's subplot title
MARGIN_T = 30
MARGIN_B = 30

# NSE industry names are too long for a narrow subplot title and overlap the
# neighbouring panel, so the worst offenders get a short display label.
SHORT_NAMES = {
    "Automobile and Auto Components": "Automobile",
    "Fast Moving Consumer Goods": "FMCG",
    "Information Technology": "IT",
    "Oil Gas & Consumable Fuels": "Oil & Gas",
    "Construction Materials": "Constr. Materials",
    "Media Entertainment & Publication": "Media",
    "Telecommunication": "Telecom",
    "C: HealthcareServiceProvider": "C: Healthcare Svc",
    "C: SpecialityChemicals": "C: Speciality Chem",
    "C: FinancialInstitution": "C: Fin. Institution",
    "C: InvestmentCompanies": "C: Investment Cos",
    "C: AssetManagement": "C: Asset Mgmt",
    "C: HeavyElectricals": "C: Heavy Electricals",
    "C: MedicalEquipment": "C: Medical Equip",
    "C: Aerospace&Defense": "C: Aero & Defence",
    "C: Exchange&Brokers": "C: Exch & Brokers",
    "C: WealthManagement": "C: Wealth Mgmt",
    "C: FintechCompanies": "C: Fintech",
    "C: HoldingCompanies": "C: Holding Cos",
    "C: AutoComponents": "C: Auto Components",
    "C: OtherIndustrial": "C: Other Industrial",
    "I: Commercial & Transport Svcs": "I: Comm & Transport",
    "I: Transportation & Logistics": "I: Transport & Logistics",
    "I: Telecommunications": "I: Telecom",
    "I: Financial Services": "I: Fin. Services",
    "I: Consumer Durables": "I: Cons. Durables",
    "I: Consumer Services": "I: Cons. Services",
}

# Sub-tab definitions: (label, value column, y-axis title, hover column,
# hover label, explainer HTML). The hover label names what the un-normalised
# number actually is — it differs per tab, so a generic "raw" was ambiguous.
# The explainer is rendered above each grid; every metric here is easy to
# misread, and the failure mode is silent.
PANELS = [
    ("% above 200-EMA", "Above200EMA%", "% of stocks above 200-EMA", None, None,
     """<b>What it is.</b> For each sector, the share of its stocks trading above
     their own 200-period exponential moving average, plotted daily.
     <b>What it does.</b> The 200-EMA is the slow trend line, so this counts how
     many members are in a primary uptrend. It measures <i>participation</i>, not
     price: a sector can rise while this falls, which means fewer and fewer names
     are carrying it.
     <b>How to read it.</b> Above 60% = broad, healthy trend. 30&ndash;60% = mixed,
     stock-picking matters more than the sector call. Below 30% = washed out;
     historically closer to a bottom than a top, but never a buy signal on its own.
     The single most useful pattern is <b>divergence</b> &mdash; sector index making
     new highs while this line rolls over is a narrowing, late-stage rally.
     Crossing back above 30&ndash;40% after a washout is an early repair signal.
     <b>Watch out.</b> It is slow by design and will not call a top on time."""),

    ("% above 50-EMA", "Above50EMA%", "% of stocks above 50-EMA", None, None,
     """<b>What it is.</b> Same idea over a 50-period EMA &mdash; roughly a
     two-and-a-half month trend.
     <b>What it does.</b> Tracks the intermediate swing rather than the primary
     trend, so it turns weeks before the 200-EMA version does.
     <b>How to read it.</b> Read it <i>against</i> the 200-EMA panel, not alone.
     50-EMA high while 200-EMA low = a young recovery, the sector is turning up
     from a damaged base. 50-EMA low while 200-EMA high = an ordinary pullback
     inside an intact uptrend, which is where continuation entries live. Both
     high = mature, extended trend. Both low = genuine downtrend, stand aside.
     <b>Watch out.</b> It whipsaws. Treat readings between 40% and 60% as noise
     and act only on sustained moves through the extremes."""),

    ("% above 20-EMA", "Above20EMA%", "% of stocks above 20-EMA", None, None,
     """<b>What it is.</b> The share of a sector's stocks above their 20-period
     EMA &mdash; about one month of trading.
     <b>What it does.</b> This is the fast, short-term thermometer. It is the
     first of the three to move and is best treated as a timing and
     stretch gauge rather than a trend measure.
     <b>How to read it.</b> Above 80% = short-term overbought; the sector is
     extended and chasing here usually gets a worse fill within days. Below 20%
     = short-term oversold, a bounce is likely if the 200-EMA panel is still
     healthy. The high-conviction setup is <b>20-EMA washed out while the
     200-EMA panel stays above 60%</b>: a strong sector on temporary sale.
     A surge from below 20% to above 60% within a week or two is a thrust and
     often marks the start of a new leg.
     <b>Watch out.</b> This is the noisiest of the three panels. On its own it
     generates far more signals than are worth trading."""),

    ("New 52-week highs", "NewHighs%", "% of stocks at 52w closing high",
     "New52wHighs", "stocks at high",
     """<b>What it is.</b> The percentage of a sector's eligible stocks whose
     close today is the highest close of the last 252 sessions. Strict &mdash;
     there is no tolerance band, and "near the high" does not count. Hover to see
     the raw stock count.
     <b>What it does.</b> Measures <i>leadership</i> rather than participation.
     A stock at a 52-week high has no overhead supply left: nobody who bought in
     the past year is sitting on a loss waiting to sell into strength.
     <b>How to read it.</b> Any sustained non-zero reading is meaningful; this
     metric spends most of its life near zero, so spikes matter more than levels.
     Expanding new highs alongside a rising sector confirms real strength.
     The warning sign is the sector index grinding higher while new highs
     <b>dry up</b> &mdash; the move has lost its leaders. A sector printing new
     highs while most others print none is exactly where rotation is heading.
     <b>Watch out.</b> This needs a full year of history, so recently listed
     stocks are excluded from the denominator until they qualify."""),

    ("Advance-Decline line", "ADLinePer", "Net up-days per stock (cumulative)",
     "ADLine", "sector total (up-days minus down-days)",
     """<b>What it is.</b> A running total of (stocks up today &minus; stocks down
     today), divided each day by the number that actually traded, then summed.
     It is rebased to zero at the left edge of the window, so only slope and sign
     carry meaning &mdash; the height is arbitrary. Hover for the raw count.
     <b>What it does.</b> Strips price out entirely and measures how many names
     are pulling their weight, treating every stock equally regardless of size.
     <b>How to read it.</b> <b>Slope is everything.</b> Rising = broad
     accumulation. Flat = the sector is going nowhere internally even if the
     index moves. Falling = distribution. The key use is confirmation: when the
     sector index rises and this line rises with it, the move is real. When the
     index rises and this line stalls or falls, a handful of heavyweights are
     carrying it and the rally is fragile. That divergence typically appears
     weeks before price turns.
     <b>Watch out.</b> It counts <i>direction</i>, not magnitude &mdash; twenty
     stocks up 0.1% outrank two stocks up 8%."""),
]

PALETTE = [
    "#1f77b4", "#ff7f0e", "#2ca02c", "#d62728", "#9467bd", "#8c564b",
    "#e377c2", "#7f7f7f", "#bcbd22", "#17becf", "#393b79", "#637939",
    "#8c6d31", "#843c39", "#7b4173", "#3182bd", "#e6550d", "#31a354",
    "#756bb1", "#636363", "#a1d99b",
]


def _prepare(df: pd.DataFrame) -> pd.DataFrame:
    """Add the size-normalised columns the charts plot.

    Both metrics divide by that day's *eligible* stock count, not by
    ``Members``: a member with no bar or too little history cannot make a new
    high or an advance, so counting it in the denominator would understate
    the sector. The A-D line normalises the daily net advance before the
    cumulative sum, so days with uneven participation carry equal weight.
    """
    nan = float("nan")
    out = df.sort_values(["Sector", "Date"]).copy()

    hilo_base = out["HiLoBase"].astype(float).replace(0, nan)
    out["NewHighs%"] = (out["New52wHighs"].astype(float) / hilo_base * 100).round(2)

    ad_base = out["AdvDecBase"].astype(float).replace(0, nan)
    net_per = (out["Advances"].astype(float) - out["Declines"].astype(float)) / ad_base
    out["ADLinePer"] = net_per.groupby(out["Sector"]).cumsum().round(3)
    return out


def _build_figure(df: pd.DataFrame, value_col: str, y_title: str,
                  hover_col: str | None, hover_label: str | None) -> go.Figure:
    """Small-multiples grid: one separate line chart per sector.

    Every sector gets its own axes so its level and slope can be read without
    untangling it from 57 other lines.

    Geometry is pixel-derived. Plotly treats ``vertical_spacing`` as a share of
    the *whole* plotting area, so any fixed fraction collapses once the grid
    grows: at 20 rows a 0.047 spacing spends 90% of the figure on gaps and
    leaves each panel ~20px tall. The gap is pinned at ``ROW_GAP`` and the
    figure height is grown to match instead.

    The EMA panels keep a fixed 0-100 axis because the metric is bounded and
    the level itself is the signal. The new-high and A-D panels autoscale per
    panel: one runaway sector otherwise flattens all 58 others into hairlines.
    """
    sectors = [s for s in df["Sector"].unique() if s != BENCHMARK]
    # NSE macro buckets first, then the official NSE sector indices (I:), then the
    # curated custom sectors, each alphabetical: reading the macro picture before
    # the fine cuts is the whole point of carrying all three taxonomies.
    order = ([BENCHMARK] if BENCHMARK in set(df["Sector"]) else []) + sorted(
        sectors, key=lambda s: (_group_rank(s), s))
    sizes = df.groupby("Sector")["Members"].last()

    rows = max(1, math.ceil(len(order) / GRID_COLS))
    titles = ["%s (%d)" % (SHORT_NAMES.get(s, s), int(sizes.get(s, 0)))
              for s in order]

    plot_h = rows * PANEL_HEIGHT + (rows - 1) * ROW_GAP
    fig = make_subplots(
        rows=rows, cols=GRID_COLS, subplot_titles=titles,
        shared_xaxes=False,
        vertical_spacing=(ROW_GAP / plot_h) if rows > 1 else 0.0,
        horizontal_spacing=0.055,
    )

    is_pct = value_col.startswith("Above")
    y_range = [0, 100] if is_pct else None

    for i, sector in enumerate(order):
        r, c = divmod(i, GRID_COLS)
        r, c = r + 1, c + 1
        sub = df[df["Sector"] == sector].sort_values("Date")
        if sub.empty:
            continue
        is_bm = sector == BENCHMARK
        if hover_col is not None:
            custom = sub[[hover_col]].to_numpy()
            hover = ("<b>" + sector + "</b><br>%{x}<br>" + y_title
                     + ": %{y:.2f}<br>" + hover_label
                     + ": %{customdata[0]:.0f}<extra></extra>")
        else:
            custom = None
            hover = ("<b>" + sector + "</b><br>%{x}<br>" + y_title
                     + ": %{y:.2f}<extra></extra>")
        fig.add_trace(go.Scatter(
            x=sub["Date"], y=sub[value_col], name=sector, mode="lines",
            customdata=custom, hovertemplate=hover, showlegend=False,
            line=dict(color="#000000" if is_bm else PALETTE[i % len(PALETTE)],
                      width=2.0 if is_bm else 1.6),
        ), row=r, col=c)

        if is_pct:
            for level, colour in ((60, "#2e7d32"), (50, "#9e9e9e"), (30, "#c62828")):
                fig.add_hline(y=level, line=dict(color=colour, width=1, dash="dot"),
                              row=r, col=c)
        elif value_col == "ADLinePer":
            fig.add_hline(y=0, line=dict(color="#9e9e9e", width=1, dash="dot"),
                          row=r, col=c)

        if y_range is not None:
            fig.update_yaxes(range=y_range, row=r, col=c)
        if c == 1:
            # Only the left column is labelled; repeating it on every panel
            # would eat the plot area without adding information.
            fig.update_yaxes(title_text=y_title, title_font=dict(size=9),
                             row=r, col=c)

    fig.update_annotations(font=dict(size=11))
    fig.update_xaxes(tickfont=dict(size=8), nticks=3, tickangle=0,
                     tickformat="%b %y", showgrid=True, gridcolor="#eeeeee")
    fig.update_yaxes(tickfont=dict(size=8), nticks=5,
                     showgrid=True, gridcolor="#eeeeee")
    fig.update_layout(
        template="plotly_white",
        height=plot_h + MARGIN_T + MARGIN_B,
        # No figure title: the active sub-tab button already names the metric,
        # and a centred title overlaps the first row of subplot titles.
        margin=dict(l=70, r=20, t=MARGIN_T, b=MARGIN_B),
        hovermode="x",
        showlegend=False,
    )
    return fig


_HTML = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Sector Market Breadth</title>
<style>
 body{margin:0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Arial,sans-serif;background:#fafafa;color:#212121}
 .hdr{padding:12px 18px 4px;font-size:19px;font-weight:700}
 .sub{padding:0 18px 10px;font-size:12px;color:#616161}
 .subtab-bar{display:flex;gap:6px;padding:0 18px;border-bottom:2px solid #e0e0e0;flex-wrap:wrap}
 .subtab-btn{padding:8px 16px;border:none;background:#eceff1;color:#37474f;font-size:13px;
   font-weight:600;cursor:pointer;border-radius:6px 6px 0 0}
 .subtab-btn.active{background:#1565c0;color:#fff}
 .subtab-panel{display:none;padding:10px 12px}
 .subtab-panel.active{display:block}
 .explain{margin:4px 6px 12px;padding:11px 14px;background:#fff;border:1px solid #e0e0e0;
   border-left:4px solid #1565c0;border-radius:5px;font-size:12.5px;line-height:1.65;color:#37474f}
 .explain b{color:#0d47a1}
 .note{padding:6px 18px 18px;font-size:11.5px;color:#616161;line-height:1.55}
 .note b{color:#212121}
</style></head><body>
<div class="hdr">Sector Market Breadth &mdash; NIFTY 500 by NSE Industry + NSE sector indices + curated sectors</div>
<div class="sub">__SUBTITLE__</div>
<div class="subtab-bar">__BUTTONS__</div>
__PANELS__
<div class="note">
 <b>Moving averages are exponential (EMA), not simple.</b> An EMA weights recent
 closes more heavily, so these readings turn a few sessions earlier than the
 conventional "% above 200-DMA" statistics published elsewhere &mdash; they are
 faster, but not directly comparable to those numbers.
 New 52-week highs and the Advance-Decline line use no moving average at all.<br>
 <b>Normalisation:</b> new-52w-highs and the A-D line are shown per stock
 (the underlying counts are in the tooltip) because sector sizes range from
 __MINSZ__ to __MAXSZ__ stocks and raw counts are not comparable.
 Both divide by the stocks actually eligible that day, not by the sector
 roster. A "new 52w high" is a strict new <i>closing</i> high over the last
 252 sessions &mdash; no tolerance band. The A-D value is cumulative net
 up-days per stock since the left edge, so read its slope and sign, not its
 height.
 Sectors with fewer than __MINSTOCKS__ members are excluded as too small to
 give a meaningful percentage. Each sector has its own panel; the dotted
 lines on the EMA grids mark the 60% / 50% / 30% levels. EMA panels share a
 fixed 0-100 axis; the new-high and A-D panels autoscale per panel, so read
 their shape, not their height, against a neighbour.<br>
 <b>Panels prefixed <code>I:</code></b> are the official NSE sector indices (Bank, IT, Defence &hellip;),
 built from each index&rsquo;s current constituents, so they overlap the Industry panels.
 <b>Panels prefixed <code>C:</code></b> come from the curated
 index_constituents.json cuts, not the NSE Industry column.
</div>
<script>
function _resizeBreadthPanel(p){
  if(!p || !window.Plotly) return;
  var d=p.querySelectorAll('.plotly-graph-div');
  for(var k=0;k<d.length;k++){ Plotly.Plots.resize(d[k]); }
}
function showBreadthTab(i){
  var b=document.querySelectorAll('.subtab-btn'),p=document.querySelectorAll('.subtab-panel');
  for(var k=0;k<b.length;k++){b[k].classList.toggle('active',k===i);}
  for(var k=0;k<p.length;k++){p[k].classList.toggle('active',k===i);}
  _resizeBreadthPanel(p[i]);
}
// This page is embedded in an iframe inside a hidden tab panel, so the charts
// are first laid out at zero width. Re-fit them the moment the body gains a
// real width (i.e. when the "Breadth" tab is opened).
(function(){
  if(!window.ResizeObserver) return;
  var last=0;
  new ResizeObserver(function(){
    var w=document.body.clientWidth;
    if(w>0 && w!==last){ last=w; _resizeBreadthPanel(document.querySelector('.subtab-panel.active')); }
  }).observe(document.body);
})();
</script>
</body></html>
"""


# ─── Valuation tab: P/E data ─────────────────────────────────────────────────

PE_CACHE_DIR = os.path.join(SCRIPT_DIR, ".cache")
PE_CACHE = os.path.join(PE_CACHE_DIR, "tickertape_pe.csv")
PE_CACHE_HOURS = 6

TT_API_URL = "https://api.tickertape.in/screener/query"
TT_PAGE_SIZE = 200
TT_DELAY = 0.3
TT_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/120.0.0.0 Safari/537.36"),
    "Accept": "application/json",
    "Content-Type": "application/json",
}
TT_FIELDS = ["sid", "name", "ticker", "mrktCapf", "ttmPe", "pbr", "roe"]

# The simple mean ignores multiples above this; median and weighted P/E do not
# need a cap (see module docstring).
PE_CAP = 200.0

# A median off two stocks is an anecdote. Sectors with fewer usable P/Es than
# this are listed in the table but not charted.
MIN_PE_STOCKS = 3

# Bottom-up value and model forward P/E are shown only when the stocks that have
# one hold at least this share of the sector's market cap.
MIN_VAL_COVER = 0.30

# A sector is the market in miniature, so its beta is 1 and CoE = risk-free + ERP.
SECTOR_BETA = 1.0

PE_COLOUR_NSE, PE_COLOUR_CUSTOM, PE_COLOUR_INDEX = "#1565c0", "#ef6c00", "#2e7d32"


def _pe_fetch_remote() -> pd.DataFrame:
    """Page through the whole Tickertape universe, largest market cap first."""
    sess = requests.Session()
    sess.headers.update(TT_HEADERS)
    match = {"mrktCapf": {"g": 0}}
    rows, offset, total = [], 0, None
    while True:
        payload = {"match": match, "sortBy": "mrktCapf", "sortOrder": -1,
                   "project": TT_FIELDS, "offset": offset, "count": TT_PAGE_SIZE}
        page = None
        for attempt in range(3):
            try:
                resp = sess.post(TT_API_URL, json=payload, timeout=30)
                resp.raise_for_status()
                body = resp.json()
                if not body.get("success"):
                    raise RuntimeError("success=false")
                page = body["data"]
                break
            except Exception:
                if attempt == 2:
                    raise
                time.sleep(1.5 * (attempt + 1))
        results = page.get("results", [])
        if total is None:
            total = page.get("stats", {}).get("count", 0)
        for item in results:
            stock = item.get("stock", {}) or {}
            ratios = stock.get("advancedRatios", {}) or {}
            info = stock.get("info", {}) or {}
            rows.append({
                "Ticker": str(info.get("ticker") or "").strip().upper(),
                "Name": info.get("name", ""),
                "MCapCr": ratios.get("mrktCapf"),
                "PE": ratios.get("ttmPe"),
                "PB": ratios.get("pbr"),
                "ROE": ratios.get("roe"),
            })
        if len(results) < TT_PAGE_SIZE or len(rows) >= total:
            break
        offset += TT_PAGE_SIZE
        time.sleep(TT_DELAY)

    df = pd.DataFrame(rows)
    df = df[df["Ticker"] != ""]
    # Sorted by market cap descending, so keeping the first duplicate keeps the
    # main listing when two records share a ticker.
    return df.drop_duplicates("Ticker", keep="first").reset_index(drop=True)


def load_pe_universe(verbose: bool = True) -> pd.DataFrame:
    """Return Ticker/Name/MCapCr/PE for the listed universe, cached on disk."""
    fresh = (os.path.exists(PE_CACHE) and
             (time.time() - os.path.getmtime(PE_CACHE)) < PE_CACHE_HOURS * 3600)
    if fresh:
        cached = pd.read_csv(PE_CACHE)
        if {"PB", "ROE"} <= set(cached.columns):   # an older cache has P/E only
            return cached
    try:
        if verbose:
            print("  [pe] Fetching P/E for the listed universe (Tickertape) ...")
        df = _pe_fetch_remote()
        if df.empty:
            raise RuntimeError("empty response")
        os.makedirs(PE_CACHE_DIR, exist_ok=True)
        df.to_csv(PE_CACHE, index=False)
        if verbose:
            print("  [pe] %d stocks fetched" % len(df))
        return df
    except Exception as e:
        if os.path.exists(PE_CACHE):
            print("  [pe] Refresh failed (%s); using stale cache" % e)
            return pd.read_csv(PE_CACHE)
        print("  [pe] Refresh failed (%s) and no cache; P/E section skipped" % e)
        return pd.DataFrame()


# ─── Valuation tab: P/E statistics ───────────────────────────────────────────

def _pe_stats(symbols, pe_by_sym: pd.DataFrame) -> dict:
    """P/E statistics for one set of symbols (see module docstring)."""
    syms = [s for s in symbols if s]
    matched = pe_by_sym.reindex(syms).dropna(how="all")
    pe = pd.to_numeric(matched["PE"], errors="coerce")
    mcap = pd.to_numeric(matched["MCapCr"], errors="coerce")
    ok = pe.notna() & mcap.notna() & (pe > 0) & (mcap > 0) & np.isfinite(pe)
    pe_v, mcap_v = pe[ok], mcap[ok]
    n_valid = int(ok.sum())

    out = {
        "Members": len(syms),
        "WithPE": n_valid,
        "LossMaking": int(len(matched) - n_valid),
        "NoData": int(len(syms) - len(matched)),
        "Median": np.nan, "Weighted": np.nan, "Mean": np.nan, "MeanN": 0,
        "Capped": 0,
    }
    if n_valid:
        out["Median"] = float(pe_v.median())
        out["Weighted"] = float(mcap_v.sum() / (mcap_v / pe_v).sum())
        capped = pe_v[pe_v <= PE_CAP]
        out["Mean"] = float(capped.mean()) if len(capped) else np.nan
        out["MeanN"] = int(len(capped))
        out["Capped"] = int(n_valid - len(capped))
    return out


def _val_stats(symbols, by_sym: pd.DataFrame, val_by_sym) -> dict:
    """P/B, ROE, justified multiples and the bottom-up value roll-up of one member set.

    ``by_sym`` has PE, MCapCr, PB, ROE per ticker; ``val_by_sym`` (or None) is
    valuation_screen.member_values indexed by symbol.
    """
    nan = float("nan")
    out = {"MedianPB": nan, "WeightedPB": nan, "MedianROE": nan, "JustPB": nan,
           "PBvsJust": nan, "IntrinsicRatio": nan, "ValCover": nan,
           "ValN": 0, "FwdPE": nan, "FwdCover": nan, "FwdN": 0}
    syms = [s for s in symbols if s]
    m = by_sym.reindex(syms)
    mcap, pe = (pd.to_numeric(m[c], errors="coerce") for c in ("MCapCr", "PE"))
    pb, roe = (pd.to_numeric(m[c], errors="coerce") for c in ("PB", "ROE"))

    ok_pb = pb.notna() & mcap.notna() & (pb > 0) & (mcap > 0) & np.isfinite(pb)
    if ok_pb.any():
        out["MedianPB"] = float(pb[ok_pb].median())
        out["WeightedPB"] = float(mcap[ok_pb].sum() / (mcap[ok_pb] / pb[ok_pb]).sum())
    ok_roe = roe.notna() & np.isfinite(roe)
    if ok_roe.sum() >= MIN_PE_STOCKS:
        out["MedianROE"] = float(roe[ok_roe].median())
        coe = vm.cost_of_equity(SECTOR_BETA)
        r = out["MedianROE"] / 100.0
        jpb = vm.justified_pb(r, coe, vm.TERMINAL_GROWTH)
        if jpb:
            out["JustPB"] = jpb
            if pd.notna(out["MedianPB"]):
                out["PBvsJust"] = out["MedianPB"] / jpb

    if val_by_sym is None or val_by_sym.empty:
        return out
    v = val_by_sym.reindex(syms)
    price, fair = (pd.to_numeric(v[c], errors="coerce") for c in ("Price", "Fair"))
    total = mcap[mcap > 0].sum()
    good = (fair.notna() & price.notna() & (price > 0) & mcap.notna() & (mcap > 0)
            & v["Confidence"].isin(["high", "medium"]))
    if total > 0:
        out["ValN"] = int(good.sum())
        out["ValCover"] = float(mcap[good].sum() / total * 100)
        if good.sum() >= MIN_PE_STOCKS and out["ValCover"] >= MIN_VAL_COVER * 100:
            out["IntrinsicRatio"] = float((mcap[good] * fair[good] / price[good]).sum()
                                          / mcap[good].sum())

    # Model forward P/E: each member's earnings x (1 + its model growth)
    growth = pd.to_numeric(v["Growth"], errors="coerce")
    pe_ok = pe.notna() & (pe > 0) & mcap.notna() & (mcap > 0)
    fwd = pe_ok & growth.notna()
    if pe_ok.any():
        out["FwdN"] = int(fwd.sum())
        out["FwdCover"] = float(mcap[fwd].sum() / mcap[pe_ok].sum() * 100)
        if fwd.sum() >= MIN_PE_STOCKS and out["FwdCover"] >= MIN_VAL_COVER * 100:
            earn = mcap[fwd] / pe[fwd]
            out["FwdPE"] = float(mcap[fwd].sum() / (earn * (1 + growth[fwd])).sum())
    return out


def sector_pe_table(sectors: dict, benchmark_syms, pe_df: pd.DataFrame,
                    val_df: pd.DataFrame | None = None) -> pd.DataFrame:
    """One row per sector (plus the NIFTY 500 benchmark): P/E stats, then valuation stats."""
    full = pe_df.set_index("Ticker").reindex(columns=["PE", "MCapCr", "PB", "ROE"])
    by_sym = full[["PE", "MCapCr"]]
    val_by_sym = val_df.set_index("Symbol") if val_df is not None and len(val_df) else None

    def stats(syms):
        return {**_pe_stats(syms, by_sym), **_val_stats(syms, full, val_by_sym)}

    rows = [dict(Sector=BENCHMARK, Group="Benchmark", **stats(benchmark_syms))]
    for name, syms in sectors.items():
        group = "Custom" if name.startswith(CUSTOM_PREFIX) else "Index" if name.startswith(INDEX_PREFIX) else "NSE"
        rows.append(dict(Sector=name, Group=group, **stats(syms)))
    df = pd.DataFrame(rows)

    bm = df.loc[df["Sector"] == BENCHMARK, "Median"]
    bm_med = float(bm.iloc[0]) if len(bm) and pd.notna(bm.iloc[0]) else np.nan
    df["VsBench%"] = (df["Median"] / bm_med - 1) * 100 if pd.notna(bm_med) else np.nan
    return df


# ─── Valuation tab: P/E rendering ────────────────────────────────────────────

_PE_EXPLAIN = """<b>What it is.</b> The current trailing-twelve-month P/E of each
sector &mdash; how many rupees the market pays today for one rupee of the
sector's last-four-quarter profit. Three averages are shown because no single
one is honest for P/E.
<b>The three markers.</b> The <b>bar is the median</b>: the typical stock, immune
to outliers, and the number to read first. The <b>diamond is the weighted P/E</b>:
total market cap divided by total earnings, so it is the multiple you pay for the
sector as a whole and large companies dominate it. The <b>cross is the simple
mean</b>, the plain average most people mean by &ldquo;average P/E&rdquo;, computed
only over members with P/E &le; __CAP__ because a single P/E of 900 drags a small
sector's mean far above anything its stocks actually trade at.
<b>How to read it.</b> Diamond well <i>above</i> the bar = the biggest companies are
the expensive ones. Diamond well <i>below</i> = the large caps are cheap and the tail
is where the froth is. Cross far above bar = a few extreme multiples are inflating
the average. The dashed line is the NIFTY 500 median; bars to its right are at a
premium to the market.
<b>Watch out.</b> (1) <b>Do not rank sectors on P/E alone.</b> Banks and NBFCs
structurally trade on low multiples and software or consumer names on high ones, so
the useful comparison is a sector against its own normal range &mdash; and our data
holds today's snapshot only, with no history. (2) P/E is trailing, so cyclicals look
cheapest at the earnings peak and dearest at the trough. (3) Loss-making members
have no P/E and are left out; the count is in the table. (4) A sector with few
usable P/Es is not charted."""


def _pe_label(sector: str, row, label_fn) -> str:
    return "%s (%d/%d)" % (label_fn(sector), row["WithPE"], row["Members"])


def _pe_bar_figure(df: pd.DataFrame, bench_median: float, colour: str, label_fn) -> go.Figure:
    """Horizontal bars (median) with weighted-P/E diamonds and mean-P/E crosses."""
    d = df[df["WithPE"] >= MIN_PE_STOCKS].sort_values("Median", ascending=True)
    labels = [_pe_label(r["Sector"], r, label_fn) for _, r in d.iterrows()]
    custom = d[["Median", "Weighted", "Mean", "WithPE", "Members", "LossMaking",
                "NoData", "Capped", "VsBench%"]].to_numpy()
    hover = ("<b>%{y}</b><br>Median P/E: %{customdata[0]:.1f}"
             "<br>Weighted P/E: %{customdata[1]:.1f}"
             "<br>Mean P/E (&le; " + str(int(PE_CAP)) + "): %{customdata[2]:.1f}"
             "<br>vs NIFTY 500 median: %{customdata[8]:+.0f}%"
             "<br>stocks with P/E: %{customdata[3]:.0f} of %{customdata[4]:.0f}"
             "<br>loss-making: %{customdata[5]:.0f} &middot; no data: %{customdata[6]:.0f}"
             " &middot; above cap: %{customdata[7]:.0f}<extra></extra>")

    fig = go.Figure()
    fig.add_trace(go.Bar(
        y=labels, x=d["Median"], orientation="h", name="Median P/E",
        marker=dict(color=colour), customdata=custom, hovertemplate=hover,
        text=["%.1f" % v for v in d["Median"]], textposition="inside",
        insidetextanchor="end", textfont=dict(color="#ffffff", size=11),
        cliponaxis=False,
    ))
    fig.add_trace(go.Scatter(
        y=labels, x=d["Weighted"], mode="markers", name="Weighted P/E",
        marker=dict(symbol="diamond", size=10, color="#212121",
                    line=dict(color="#fff", width=1)),
        customdata=custom, hovertemplate=hover,
    ))
    fig.add_trace(go.Scatter(
        y=labels, x=d["Mean"], mode="markers",
        name="Mean P/E (\u2264 %d)" % int(PE_CAP),
        marker=dict(symbol="x", size=9, color="#c62828", line=dict(width=2)),
        customdata=custom, hovertemplate=hover,
    ))
    if pd.notna(bench_median):
        line = dict(color="#757575", width=1.5, dash="dash")
        fig.add_vline(x=bench_median, line=line)
        # Legend-only entry: a vline annotation collides with the legend.
        fig.add_trace(go.Scatter(
            x=[None], y=[None], mode="lines", line=line,
            name="NIFTY 500 median %.1f" % bench_median))
    fig.update_layout(
        template="plotly_white", height=max(180, 26 * len(d) + 150),
        margin=dict(l=190, r=50, t=90, b=40), hovermode="closest",
        xaxis=dict(title="P/E (x)", rangemode="tozero"),
        # Fixed-width entries: this chart is first laid out inside a hidden tab, where
        # Plotly measures legend text as ~0px wide and then caches that, so auto-sized
        # entries overlap once the tab is shown.
        # The legend is pinned to the top of the figure (not to the plot area) inside the
        # 90px top margin and has no fill: the same hidden-tab measuring left a plot-anchored
        # legend sitting over the first (Healthcare) bar and its white box hid it.
        legend=dict(orientation="h", yref="container", y=1.0, yanchor="top", x=0,
                    font=dict(size=11), bgcolor="rgba(0,0,0,0)",
                    entrywidthmode="pixels", entrywidth=190),
        bargap=0.35,
    )
    return fig


def _pe_fmt(v, nd=1):
    return "&mdash;" if v is None or (isinstance(v, float) and math.isnan(v)) else ("%.*f" % (nd, v))


# (header, column, format, how to colour against the NIFTY 500 row, tooltip)
_VAL_COLS = [
    ("Wtd P/B", "WeightedPB", "%.1f", None,
     "Total market cap / total book value of members with a positive P/B."),
    ("Median P/B", "MedianPB", "%.1f", None, "Typical member's price-to-book."),
    ("Median ROE %", "MedianROE", "%.1f", None, "Median reported return on equity of the members."),
    ("Justified P/B", "JustPB", "%.2f", None,
     "(ROE - g) / (CoE - g) with the median ROE, g 5%, CoE 13% (beta 1). Blank if ROE <= g."),
    ("P/B \u00f7 justified", "PBvsJust", "%.1fx", "dear",
     "Median P/B over justified P/B. Above 1x = priced for more than its ROE earns. "
     "Read it against the NIFTY 500 row, not against 1x."),
    ("Fwd P/E (model)", "FwdPE", "%.1f", None,
     "MODEL, not consensus: market cap / sum of each member's earnings x (1 + its own profit growth, "
     "last year or 3-yr CAGR whichever is lower, clamped -20%..+25%)."),
    ("Value \u00f7 mcap", "IntrinsicRatio", "%.2fx", "cheap",
     "Market-cap-weighted fair value / price of members with a HIGH or MEDIUM confidence value: "
     "DCF, or P/B-ROE for banks, NBFCs and insurers. Above 1x = trades below model value."),
    ("Value cover %", "ValCover", "%.0f%%", None,
     "Share of the sector's market cap behind the Value \u00f7 mcap figure. Blank figures had under 30% cover or under 3 stocks."),
]

_VAL_EXPLAIN = """<b>The columns to the right of &ldquo;Median vs N500&rdquo;.</b>
<b>P/B and ROE</b> come from the same Tickertape query as the P/E. <b>Justified P/B</b>
asks what multiple the sector's median ROE earns under one fixed rule
(growth 5%, cost of equity 13%). With those inputs almost every sector scores above 1x,
because the market pays for growth above 5%; so the level is not the message &mdash;
the sector's <b>ratio against the NIFTY 500 row</b> is. Red = dearer than the market
relative to what its ROE supports, green = cheaper. (A justified <i>P/E</i> is not
shown: under the same rule it is about 9x for any ROE between 12% and 25%, so it would
only rescale the P/E column.)
<b>Value &divide; mcap</b> is built bottom-up: every member with a usable model value
(DCF on free cash flow; P/B-ROE for banks, NBFCs and insurers) contributes its fair value
over price, weighted by market cap. Members whose value is low confidence (substituted or
volatile cash flow, or a model value over 5x from the price) are left out, so read the
<b>Value cover %</b> beside it &mdash; a figure on 35% cover is a hint, not a verdict.
The DCF uses risk-free 7% and equity risk premium 6%, which is conservative, so read each
sector against the NIFTY 500 row, not against 1x. Single-stock models over 3x are fragile.
<b>Fwd P/E (model)</b> is <b>not</b> consensus and not a forecast: it extends each member's
own recent profit growth by one year. Treat it as &ldquo;P/E if the recent trend holds&rdquo;.
<b>Watch out.</b> None of this is a price target. Banks and NBFCs are valued on P/B-ROE and
everything else on a DCF, so the two kinds of sector are not on a common footing; a custom
sector mixing both is blended by market cap."""


def _val_cell(r, bench, col, fmt, kind) -> str:
    v = r[col]
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return '<td>&mdash;</td>'
    cls = ""
    b = bench[col]
    if kind and r["Group"] != "Benchmark" and pd.notna(b) and b:
        higher = v > b
        cls = ("up" if higher else "dn") if kind == "dear" else ("dn" if higher else "up")
    title = ' title="%d stocks"' % r["ValN"] if col == "IntrinsicRatio" else ""
    if col == "FwdPE":
        title = ' title="%d stocks, %.0f%% of market cap"' % (r["FwdN"], r["FwdCover"])
    return '<td class="%s"%s>%s</td>' % (cls, title, fmt % v)


def _pe_table_html(df: pd.DataFrame, label_fn) -> str:
    d = df.copy()
    d["_k"] = d["Median"].fillna(-1)
    d = d.sort_values(["Group", "_k"], ascending=[True, False])
    bench = df[df["Group"] == "Benchmark"].iloc[0]
    group_name = {"Benchmark": "Benchmark", "NSE": "NSE Industry", "Index": "NSE sector index (I:)", "Custom": "Curated (C:)"}
    head = ("<tr><th class=\"sn\">S.No</th><th>Sector</th><th>Group</th><th>Stocks</th><th>With P/E</th>"
            "<th>Loss-making</th><th>No data</th><th>Median P/E</th>"
            "<th>Weighted P/E</th><th>Mean P/E (&le; %d)</th><th>Median vs N500</th>"
            % int(PE_CAP))
    head += "".join('<th title="%s">%s</th>' % (_escape(tip, quote=True), _escape(h))
                    for h, _, _, _, tip in _VAL_COLS) + "</tr>"
    body = []
    for n, (_, r) in enumerate(d.iterrows(), 1):
        vs = r["VsBench%"]
        cls = "" if pd.isna(vs) or r["Group"] == "Benchmark" else (" up" if vs > 0 else " dn")
        thin = ' class="thin"' if r["WithPE"] < MIN_PE_STOCKS else ""
        extra = "".join(_val_cell(r, bench, c, f, k) for _, c, f, k, _ in _VAL_COLS)
        body.append(
            "<tr%s><td class=\"sn\">%d</td><td>%s</td><td>%s</td><td>%d</td><td>%d</td><td>%d</td><td>%d</td>"
            "<td><b>%s</b></td><td>%s</td><td>%s</td><td class=\"%s\">%s</td>%s</tr>"
            % (thin, n, label_fn(r["Sector"]), group_name[r["Group"]], r["Members"],
               r["WithPE"], r["LossMaking"], r["NoData"], _pe_fmt(r["Median"]),
               _pe_fmt(r["Weighted"]), _pe_fmt(r["Mean"]), cls.strip(),
               "&mdash;" if pd.isna(vs) or r["Group"] == "Benchmark" else "%+.0f%%" % vs, extra))
    return ('<div style="overflow-x:auto"><table class="pe-table">%s%s</table></div>'
            % (head, "".join(body)))


_PE_CSS = """<style>
 .pe-h{margin:14px 8px 2px;font-size:14px;font-weight:700;color:#0d47a1}
 .pe-table{border-collapse:collapse;margin:8px 8px 18px;font-size:12px;width:calc(100% - 16px)}
 .pe-table th{background:#e3f2fd;border:1px solid #ccc;padding:5px 8px;text-align:right}
 .pe-table th:nth-child(-n+3){text-align:left}
 .pe-table td{border:1px solid #e0e0e0;padding:4px 8px;text-align:right;background:#fff}
 .pe-table td:nth-child(-n+3){text-align:left}
 .pe-table th.sn,.pe-table td.sn{text-align:center;width:44px;color:#78909c}
 .pe-table tr.thin td{color:#9e9e9e}
 .pe-table td.up{color:#c62828}.pe-table td.dn{color:#2e7d32}
</style>"""


def _member_valuations(sectors: dict, benchmark_syms, verbose: bool):
    """Per-stock model values for every sector member, or None if they cannot be built.

    Never raises: the P/E table must still render without the value columns.
    """
    try:
        import valuation_screen
        syms = sorted({s for v in sectors.values() for s in v if s} |
                      {s for s in benchmark_syms if s})
        return valuation_screen.member_values(syms, verbose=verbose)
    except Exception as e:
        print("  [sector-val] value columns skipped (%s: %s)" % (type(e).__name__, e))
        return None


def _build_pe_panel(sectors: dict, benchmark_syms, label_fn=lambda s: s,
                    verbose: bool = True):
    """HTML body for the P/E section of the "Valuation" tab, or ``None`` if no P/E data.

    `sectors` maps sector name -> symbols and must already be restricted to the
    sectors the rest of the page shows, so every tab lists the same set.
    """
    pe_df = load_pe_universe(verbose=verbose)
    if pe_df.empty:
        return None

    table = sector_pe_table(sectors, benchmark_syms, pe_df, _member_valuations(
        sectors, benchmark_syms, verbose))
    bm = table[table["Sector"] == BENCHMARK].iloc[0]
    bench_median = bm["Median"]

    if verbose:
        n_with = int((table[table["Sector"] != BENCHMARK]["WithPE"] >= MIN_PE_STOCKS).sum())
        print("  [pe] %d of %d sectors have >= %d usable P/Es; NIFTY 500 median %.1f, "
              "weighted %.1f" % (n_with, len(table) - 1, MIN_PE_STOCKS,
                                 bench_median, bm["Weighted"]))

    parts = [_PE_CSS, '<div class="explain">%s</div>'
             % _PE_EXPLAIN.replace("__CAP__", str(int(PE_CAP)))]
    for group, title, colour in (("NSE", "NSE Industry buckets", PE_COLOUR_NSE),
                                 ("Index", "NSE sector indices (I:)", PE_COLOUR_INDEX),
                                 ("Custom", "Curated sectors (C:)", PE_COLOUR_CUSTOM)):
        sub = table[table["Group"] == group]
        if (sub["WithPE"] >= MIN_PE_STOCKS).sum() == 0:
            continue
        fig = _pe_bar_figure(sub, bench_median, colour, label_fn)
        parts.append('<div class="pe-h">%s &mdash; median P/E</div>' % title)
        parts.append(fig.to_html(full_html=False, include_plotlyjs=False,
                                 config={"displaylogo": False}))
    parts.append('<div class="pe-h">All sectors &mdash; detail</div>')
    parts.append('<div class="explain">%s</div>' % _VAL_EXPLAIN)
    parts.append(_pe_table_html(table, label_fn))
    return "".join(parts)


# ─── Valuation tab: RS table ─────────────────────────────────────────────────

# Sheet column -> header shown, oldest snapshot first so time reads left to right.
_WEEK_COLS = [("RS Week 4", "4w ago"), ("RS Week 3", "3w ago"),
              ("RS Week 2", "2w ago"), ("RS Week 1", "1w ago"),
              ("RS Week 0", "Now")]

_RS_CSS = """<style>
 .rs-h{margin:22px 8px 2px;font-size:14px;font-weight:700;color:#0d47a1}
 .rs-sub{margin:0 8px 6px;font-size:12px;line-height:1.55;color:#546e7a}
 .rs-table{border-collapse:collapse;margin:6px 8px 12px;font-size:12px;width:calc(100% - 16px)}
 .rs-table th{background:#e3f2fd;border:1px solid #ccc;padding:5px 8px;text-align:right;
   cursor:pointer;user-select:none;white-space:nowrap}
 .rs-table th.l,.rs-table td.l{text-align:left}
 .rs-table th:hover{background:#cfe6fb}
 .rs-table th.sn,.rs-table td.sn{text-align:center;width:44px;color:#78909c}
 .rs-table th.sn{cursor:default}
 .rs-table th.sn:hover{background:#e3f2fd}
 .rs-table th[data-asc="1"]::after{content:" \\25B2";font-size:9px}
 .rs-table th[data-asc="0"]::after{content:" \\25BC";font-size:9px}
 .rs-table td{border:1px solid #e0e0e0;padding:4px 8px;text-align:right;background:#fff}
 .rs-table td.l{white-space:normal}
 .rs-table td.pos{color:#2e7d32;font-weight:600}
 .rs-table td.neg{color:#c62828;font-weight:600}
 .rs-table td.mute{color:#9e9e9e}
</style>"""

_RS_JS = """<script>
function rsSort(th){
  var t=th.closest('table'),i=th.cellIndex,asc=th.dataset.asc!=='1';
  Array.prototype.forEach.call(t.tHead.rows[0].cells,function(c){delete c.dataset.asc;});
  th.dataset.asc=asc?'1':'0';
  var rows=Array.prototype.slice.call(t.tBodies[0].rows);
  rows.sort(function(a,b){
    var x=a.cells[i].dataset.v,y=b.cells[i].dataset.v;
    if(x===''&&y==='') return 0;
    if(x==='') return 1;
    if(y==='') return -1;
    var nx=Number(x),ny=Number(y);
    var r=(isNaN(nx)||isNaN(ny))?x.localeCompare(y):nx-ny;
    return asc?r:-r;
  });
  rows.forEach(function(r,n){t.tBodies[0].appendChild(r);r.cells[0].textContent=n+1;});
}
</script>"""


def _cell_esc(v) -> str:
    return "" if v is None or (isinstance(v, float) and pd.isna(v)) else _escape(str(v))


def _num_cell(v, nd=1, signed=True, colour=True) -> str:
    """Right-aligned numeric cell carrying its raw value for sorting."""
    if v is None or pd.isna(v):
        return '<td class="mute" data-v="">&mdash;</td>'
    v = float(v)
    txt = ("%+.*f" if signed else "%.*f") % (nd, v)
    cls = (" pos" if v > 0 else " neg" if v < 0 else "") if colour else ""
    return '<td class="%s" data-v="%s">%s</td>' % (cls.strip(), v, txt)


def _text_cell(v, left=True) -> str:
    txt = _cell_esc(v)
    return '<td class="%s" data-v="%s">%s</td>' % ("l" if left else "", txt, txt)


def _trend_cell(v) -> str:
    """Arrow-tagged trend text such as '↑ 8.7' or '↓ 10.8'."""
    s = _cell_esc(v)
    if not s:
        return '<td class="mute" data-v="">&mdash;</td>'
    num = "".join(ch for ch in s if ch.isdigit() or ch in ".-")
    try:
        val = float(num) * (1 if "\u2191" in s else -1)
    except ValueError:
        val = ""
    cls = "pos" if "\u2191" in s else "neg" if "\u2193" in s else ""
    return '<td class="%s" data-v="%s">%s</td>' % (cls, val, s)


def _rs_header(cols) -> str:
    cells = '<th class="sn">S.No</th>' + "".join(
        '<th class="%s" onclick="rsSort(this)">%s</th>' % ("l" if left else "", label)
        for label, left in cols)
    return "<thead><tr>%s</tr></thead>" % cells


def _comparative_table(rank_df) -> str:
    """Comparative RS per sector from the merged ``Sector RS Ranking`` sheet.

    The leading S.No column is not sortable; ``rsSort`` renumbers it after every re-sort."""
    if rank_df is None or len(rank_df) == 0:
        return ('<div class="rs-sub">Sector Momentum / NSE Sector RS did not run, so '
                'comparative RS is unavailable.</div>')

    df = rank_df.copy()
    for col, _ in _WEEK_COLS:
        df[col] = pd.to_numeric(df.get(col), errors="coerce")
    # Prefer the sheet's own change column (unrounded inputs); the subtraction is only a fallback.
    if "RS Change 4w" in df.columns:
        df["_d4"] = pd.to_numeric(df["RS Change 4w"], errors="coerce")
    else:
        df["_d4"] = df["RS Week 0"] - df["RS Week 4"]
    df["_src"] = df["Source"].map({"NSE Official": 0, "Custom Sector": 1}).fillna(2)
    df = df.sort_values(["_src", "_d4"], ascending=[True, False], na_position="last")

    cols = ([("Source", True), ("Sector", True)] + [(lab, False) for _, lab in _WEEK_COLS]
            + [("&Delta;4w", False), ("10D trend", True), ("20D trend", True),
               ("Status", True)])
    rows = []
    for n, (_, r) in enumerate(df.iterrows(), 1):
        weeks = "".join(_num_cell(r[c], 1) for c, _ in _WEEK_COLS)
        rows.append('<tr><td class="sn">%d</td>%s%s%s%s%s%s%s</tr>' % (
            n, _text_cell(r.get("Source")), _text_cell(r.get("Sector")), weeks,
            _num_cell(r["_d4"], 1), _trend_cell(r.get("10D Trend")),
            _trend_cell(r.get("20D Trend")), _text_cell(r.get("RS Status"))))
    return ('<table class="rs-table" id="rs-comparative">%s<tbody>%s</tbody></table>'
            % (_rs_header(cols), "".join(rows)))


def _build_rs_html(rank_df) -> str:
    """HTML for the comparative-RS section, including styles and the sort script."""
    n_rank = 0 if rank_df is None else len(rank_df)
    return "".join([
        _RS_CSS, _RS_JS,
        '<div class="rs-h" id="val-comparative">Comparative RS &mdash; Sector Momentum + NSE '
        'Sector RS (%d sectors)</div>' % n_rank,
        '<div class="rs-sub"><b>What it is.</b> Each sector&rsquo;s cumulative out- or '
        'under-performance against the NIFTY 500 since the chart window began, sampled '
        'weekly (0 = in line). <b>The level is anchored to an arbitrary start date, so do not '
        'compare it across sectors; compare the change.</b> &Delta;4w = Now &minus; 4w ago, '
        'where the baseline cancels. Sorted within each source by &Delta;4w, not by level. '
        'The 10D and 20D trends are the same change over 10 and 20 sessions; agreement '
        'between them is confirmation. For the level-comparable Mansfield RS of every '
        'sector, see the <b>Stage Analysis</b> tab &rarr; <b>Stage Analysis</b> sub-tab. '
        'Click any header to re-sort.</div>',
        _comparative_table(rank_df),
    ])


# ─── Valuation tab: assembly ─────────────────────────────────────────────────

_VAL_NAV = (
    '<div class="val-nav">Jump to: '
    '<button onclick="valJump(\'val-pe\')">P/E by sector</button>'
    '<button onclick="valJump(\'val-comparative\')">Comparative RS</button></div>'
    '<style>.val-nav{margin:6px 8px 2px;font-size:12px;color:#546e7a}'
    '.val-nav button{margin-left:6px;padding:3px 10px;border:1px solid #b0bec5;'
    'background:#fff;border-radius:12px;cursor:pointer;font-size:12px;color:#1565c0}'
    '.val-nav button:hover{background:#e3f2fd}</style>'
    '<script>function valJump(id){var e=document.getElementById(id);'
    'if(e){e.scrollIntoView({behavior:"smooth",block:"start"});}}</script>'
)


def _rs_placeholder() -> str:
    """Marker block standing in for the RS table until run_all injects it."""
    return (RS_START
            + '<div class="rs-pending explain" id="val-comparative"><b>RS table not built.</b> '
            'It needs the Sector Momentum and NSE Sector RS scenarios, so it is filled in '
            'by <code>run_all.py</code> after every scenario finishes. This page was '
            'generated on its own.</div>'
            + RS_END)


def inject_rs_tables(html_path: str, rank_df) -> bool:
    """Replace the RS placeholder in a finished breadth page with the comparative-RS table.

    `rank_df` is the merged ``Sector RS Ranking`` sheet; ``None`` (its scenarios
    were skipped or failed) renders a notice instead. Returns ``False`` and
    leaves the file untouched if the markers are missing.
    """
    with open(html_path, encoding="utf-8") as fh:
        doc = fh.read()
    pattern = re.compile(re.escape(RS_START) + r".*?" + re.escape(RS_END), re.DOTALL)
    if not pattern.search(doc):
        print("  [breadth] RS placeholder not found in %s; table not injected"
              % os.path.basename(html_path))
        return False
    block = RS_START + _build_rs_html(rank_df) + RS_END
    doc = pattern.sub(lambda _m: block, doc, count=1)
    with open(html_path, "w", encoding="utf-8") as fh:
        fh.write(doc)
    return True


def _pe_panel_body(df: pd.DataFrame) -> str | None:
    """HTML for the P/E section of the Valuation sub-tab, restricted to the sectors in `df`.

    Never raises: a P/E failure must not take the breadth charts down with it.
    """
    try:
        shown = set(df["Sector"].unique()) - {BENCHMARK}
        sectors = {k: v for k, v in
                   _fetch_all_sectors(min_stocks=MIN_SECTOR_STOCKS).items()
                   if k in shown}
        return _build_pe_panel(sectors, _fetch_nifty500(),
                               label_fn=lambda s: SHORT_NAMES.get(s, s))
    except Exception as e:
        print("  [pe] Valuation tab skipped (%s: %s)" % (type(e).__name__, e))
        return None


def build_html(df: pd.DataFrame, out_path: str) -> str:
    """Render the six sub-tabbed views to a standalone file.

    Tabs 1-5 are per-sector chart grids; each carries its own explainer block
    above the grid describing what the metric is, what it measures and how to
    read it, because every one of these metrics fails silently when misread.
    Tab 6 (Valuation) is always present: the sector P/E snapshot (see
    ``_build_pe_panel``) followed by an RS placeholder that ``inject_rs_tables``
    replaces once the Sector RS scenarios have run.
    """
    df = _prepare(df)
    buttons, panels = [], []
    for i, (label, col, y_title, hover_col, hover_label, explain) in enumerate(PANELS):
        fig = _build_figure(df, col, y_title, hover_col, hover_label)
        div = fig.to_html(full_html=False,
                          include_plotlyjs=("cdn" if i == 0 else False),
                          config={"displaylogo": False})
        active = " active" if i == 0 else ""
        buttons.append('<button class="subtab-btn%s" onclick="showBreadthTab(%d)">%s</button>'
                       % (active, i, label))
        panels.append('<div class="subtab-panel%s"><div class="explain">%s</div>%s</div>'
                      % (active, explain, div))

    pe_body = _pe_panel_body(df) or (
        '<div class="explain"><b>P/E unavailable.</b> The Tickertape query failed and no '
        'cached copy exists, so the valuation charts are skipped this run.</div>')
    i = len(PANELS)
    buttons.append('<button class="subtab-btn" onclick="showBreadthTab(%d)">'
                   'Valuation</button>' % i)
    panels.append('<div class="subtab-panel">%s<div id="val-pe">%s</div>%s</div>'
                  % (_VAL_NAV, pe_body, _rs_placeholder()))

    sizes = df.groupby("Sector")["Members"].last()
    sec_sizes = sizes.drop(labels=[BENCHMARK], errors="ignore")
    dates = df["Date"]
    subtitle = ("%d sectors + NIFTY 500 benchmark &middot; %s to %s &middot; generated %s"
                % (len(sec_sizes), dates.min(), dates.max(),
                   dt.datetime.now().strftime("%d-%b-%Y %H:%M")))

    html = (_HTML
            .replace("__SUBTITLE__", subtitle)
            .replace("__BUTTONS__", "\n".join(buttons))
            .replace("__PANELS__", "\n".join(panels))
            .replace("__MINSZ__", str(int(sec_sizes.min())) if len(sec_sizes) else "?")
            .replace("__MAXSZ__", str(int(sec_sizes.max())) if len(sec_sizes) else "?")
            .replace("__MINSTOCKS__", str(MIN_SECTOR_STOCKS)))

    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(html)
    return out_path


def run(output_prefix: str | None = None,
        lookback_days: int = LOOKBACK_DAYS,
        min_stocks: int = MIN_SECTOR_STOCKS,
        verbose: bool = True):
    """Compute sector breadth and write the chart. Returns (df, html_path).

    Returns ``(None, None)`` if no breadth data could be built, so callers
    can skip the tab without failing the pipeline.
    """
    df = compute_sector_breadth(lookback_days=lookback_days,
                                verbose=verbose,
                                min_stocks=min_stocks)
    if df is None or df.empty:
        print("  [breadth] No sector breadth data; chart skipped")
        return None, None

    prefix = output_prefix or os.path.join(SCRIPT_DIR, "sector_breadth")
    out_path = prefix + ".html" if not prefix.endswith(".html") else prefix
    build_html(df, out_path)
    n_sectors = df["Sector"].nunique() - (1 if BENCHMARK in set(df["Sector"]) else 0)
    if verbose:
        print("  [breadth] Chart written: %s (%d sectors, %d trading days)"
              % (os.path.basename(out_path), n_sectors, df["Date"].nunique()))
    return df, out_path


if __name__ == "__main__":
    run()
