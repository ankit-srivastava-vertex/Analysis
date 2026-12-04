"""
Shared HTTP clients for BSE and NSE
===================================

WHY THIS MODULE EXISTS
----------------------
BulkBlock.py, ipo_listing_gainers.py and custom_sector_index.py each carried
their own copy of "how to talk to the exchanges", and the copies drifted apart:

* BSE's api.bseindia.com sits behind Akamai bot protection. A request that
  warms up on the BSE *homepage* and sends no ``Sec-Fetch-*`` headers is
  refused with an HTML "Access Denied" page (HTTP 403). Measured Dec 2026:
  the old style succeeded 1 time in ~21; the fixed style ~33 times in ~33.
  Either fix alone is enough (deals-page warm-up, OR Sec-Fetch headers); this
  module applies both. The Chrome version in the User-Agent does not matter.
* custom_sector_index.py called BSE with a bare ``requests.get`` and swallowed
  every error into ``[]``, so a block silently dropped corporate actions.
* Each script re-implemented the NSE cookie warm-up with different retries.

One copy fixed once now covers all three.

WHAT IT PROVIDES
----------------
``BSEClient`` / ``get_bse_client()``
    Process-wide BSE client. Lazily warms a session on the BSE deals page,
    sends browser-accurate CORS headers, and on ANY failure (HTTP != 200,
    HTML body, timeout) throws the session away, backs off and retries with a
    fresh one. ``get_json`` returns parsed JSON or raises ``ExchangeFetchError``
    carrying the HTTP status and the first bytes of the body, so a block is
    diagnosable instead of surfacing as ``Expecting value: line 1 column 1``.
    ``get_table`` returns the ``Table`` rows most BSE endpoints wrap their data
    in. ``stats`` counts requests, failures, session resets and circuit
    openings for health reporting. Requests are paced (``MIN_INTERVAL``) so a
    loop of per-symbol calls does not itself trip the WAF. A CIRCUIT BREAKER
    (``BREAKER_THRESHOLD`` / ``BREAKER_COOLDOWN``) stops it hammering a server
    that has started refusing this machine: after 3 consecutive calls that fail
    after every retry, further calls fail instantly for 3 minutes, then one
    probe is allowed through. Added after BSE answered 403 on EVERY endpoint
    (and stopped issuing cookies) mid-session on 3 Dec 2026, when each failing
    call was costing ~11s of retries.

``new_nse_session(warmup_urls, referer, accept)``
    A cookie-warmed ``requests.Session`` for NSE (the NSE site root answers 403
    to a cold client; any report page hands back the cookies the APIs need).
    Retries the warm-up; returns the session even when no warm-up succeeded so
    the caller's own request reports the real error.

``NSEClient`` / ``get_nse_client()``
    JSON helper on top of that session: on 401/403/429, an HTML body or a
    timeout it rebuilds the session, backs off and retries, then raises
    ``ExchangeFetchError`` with the evidence.

DESIGN NOTES
------------
* Singletons are per process, so ``run_all.py`` (which imports all three
  callers) warms BSE once, not once per module.
* Session creation and reset are serialised with a lock; ``reset`` only
  discards the session that actually failed, so one thread's retry cannot
  tear down a session another thread has just rebuilt.
* Nothing here caches to disk and nothing is exchange-specific beyond URLs and
  headers; callers keep their own caches and ledgers.
"""
from __future__ import annotations

import threading
import time

import requests

CURRENT_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
              "AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0.0.0 Safari/537.36")

BSE_WARMUP_URL = ("https://www.bseindia.com/markets/equity/EQReports/"
                  "BulknBlockDeals.aspx")
BSE_ORIGIN = "https://www.bseindia.com"

# The NSE site root answers 403 to a cold client; report pages do not.
NSE_REPORT_WARMUP = ("https://www.nseindia.com/report-detail/"
                     "display-bulk-and-block-deals")
NSE_IPO_WARMUP = ("https://www.nseindia.com/market-data/"
                  "all-upcoming-issues-ipo")

# Seconds between consecutive BSE requests from this process.
MIN_INTERVAL = 0.15

# BSE circuit breaker (see BSEClient.get_json): this many consecutive calls that
# failed after every retry open it; it then refuses calls for this many seconds.
BREAKER_THRESHOLD = 3
BREAKER_COOLDOWN = 180.0


class ExchangeFetchError(RuntimeError):
    """A BSE/NSE request failed after every retry.

    The message names the endpoint, the HTTP status and the first bytes of the
    body, which is what distinguishes a WAF block ("Access Denied" HTML) from
    an outage or a genuinely empty answer."""


def _diagnose(resp: "requests.Response") -> str:
    """One-line description of a bad response: status, type and body start."""
    ctype = resp.headers.get("content-type", "")[:40]
    head = resp.text[:70].replace("\n", " ").strip()
    return f"HTTP {resp.status_code} ({ctype or 'no content-type'}) {head!r}"


# ───────────────────────────────── BSE ─────────────────────────────────────
class BSEClient:
    """Hardened client for ``api.bseindia.com``. See the module docstring."""

    def __init__(self, retries: int = 3, timeout: float = 60.0):
        self.retries = retries
        self.timeout = timeout
        self._lock = threading.RLock()
        self._session: "requests.Session | None" = None
        self._last_call = 0.0
        # Circuit breaker: consecutive calls that failed after every retry, and
        # the monotonic time until which calls are refused outright.
        self._failed_calls = 0
        self._open_until = 0.0
        self.stats = {"requests": 0, "failures": 0, "session_resets": 0,
                      "circuit_opened": 0, "last_error": ""}

    def _new_session(self) -> requests.Session:
        """Build a session and warm it on the BSE deals page for Akamai cookies.

        Up to three warm-up attempts. A failed warm-up is not fatal: the API
        call that follows will report the real error."""
        s = requests.Session()
        s.headers.update({
            "User-Agent": CURRENT_UA,
            "Accept-Language": "en-US,en;q=0.9",
        })
        for attempt in range(3):
            try:
                if s.get(BSE_WARMUP_URL, timeout=20).status_code == 200:
                    break
            except requests.RequestException:
                pass
            time.sleep(1 + attempt)
        return s

    def _get_session(self) -> requests.Session:
        """The current warmed session, created on first use."""
        with self._lock:
            if self._session is None:
                self._session = self._new_session()
            return self._session

    def reset(self, failed: "requests.Session | None" = None) -> None:
        """Discard the session (only if it is still the one that failed)."""
        with self._lock:
            if failed is not None and self._session is not failed:
                return
            if self._session is not None:
                try:
                    self._session.close()
                except Exception:
                    pass
            self._session = None
            self.stats["session_resets"] += 1

    def _pace(self) -> None:
        """Keep at least MIN_INTERVAL between requests from this process."""
        with self._lock:
            wait = MIN_INTERVAL - (time.monotonic() - self._last_call)
            if wait > 0:
                time.sleep(wait)
            self._last_call = time.monotonic()

    def get_json(self, url: str, params: "dict | None" = None,
                 timeout: "float | None" = None):
        """GET ``url`` and return the parsed JSON body (dict or list).

        Any non-200 status, non-JSON body (BSE answers an unknown or blocked
        call with a 200/403 HTML page) or network error counts as a failure:
        the session is discarded, the call backs off 1.5s, 3s, ... and retries
        on a fresh warmed session. Raises ExchangeFetchError after the last
        retry.

        CIRCUIT BREAKER: when BSE blocks this machine (every endpoint answers
        403 "Access Denied"), each call would burn ~11s on retries and keep
        hammering a server that is refusing us — slowing every caller and
        likely prolonging the block. After BREAKER_THRESHOLD consecutive calls
        that failed after every retry, calls fail immediately for
        BREAKER_COOLDOWN seconds. Once the cooldown ends ONE probe attempt (no
        retries) is allowed through: success closes the breaker, failure
        re-opens it."""
        short = url.split("/api/")[-1]
        with self._lock:
            remaining = self._open_until - time.monotonic()
            probing = self._failed_calls >= BREAKER_THRESHOLD
        if remaining > 0:
            raise ExchangeFetchError(
                f"BSE {short}: circuit open — {self._failed_calls} consecutive "
                f"calls failed; not retrying for {remaining:.0f}s "
                f"(last error: {self.stats['last_error']})")
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Referer": BSE_WARMUP_URL,
            "Origin": BSE_ORIGIN,
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-site",
        }
        last = ""
        attempts = 1 if probing else self.retries
        for attempt in range(attempts):
            sess = self._get_session()
            self._pace()
            self.stats["requests"] += 1
            try:
                r = sess.get(url, params=params, headers=headers,
                             timeout=timeout or self.timeout)
            except requests.RequestException as exc:
                last = f"{type(exc).__name__}: {str(exc)[:90]}"
            else:
                if r.status_code == 200:
                    try:
                        data = r.json()
                    except ValueError:
                        last = "200 but not JSON — " + _diagnose(r)
                    else:
                        with self._lock:
                            self._failed_calls = 0
                        return data
                else:
                    last = _diagnose(r)
            self.stats["failures"] += 1
            self.reset(sess)
            if attempt < attempts - 1:
                time.sleep(1.5 * (attempt + 1))
        self.stats["last_error"] = last
        with self._lock:
            self._failed_calls += 1
            if self._failed_calls >= BREAKER_THRESHOLD:
                self._open_until = time.monotonic() + BREAKER_COOLDOWN
                self.stats["circuit_opened"] += 1
        raise ExchangeFetchError(f"BSE {short}: {last}")

    def get_table(self, url: str, params: "dict | None" = None,
                  timeout: "float | None" = None) -> list:
        """GET ``url`` and return its ``Table`` rows (``[]`` if there are none).

        Most BSE endpoints wrap their rows as ``{"Table": [...]}``; a few
        return the bare list, which is passed through unchanged."""
        data = self.get_json(url, params=params, timeout=timeout)
        if isinstance(data, dict):
            return data.get("Table") or []
        return data if isinstance(data, list) else []


_bse_client: "BSEClient | None" = None
_bse_client_lock = threading.Lock()


def get_bse_client() -> BSEClient:
    """The process-wide BSEClient, created on first use."""
    global _bse_client
    with _bse_client_lock:
        if _bse_client is None:
            _bse_client = BSEClient()
        return _bse_client


# ───────────────────────────────── NSE ─────────────────────────────────────
def new_nse_session(warmup_urls: "tuple[str, ...] | str" = NSE_REPORT_WARMUP,
                    referer: "str | None" = None,
                    accept: str = "application/json, text/plain, */*",
                    retries: int = 3) -> requests.Session:
    """A requests.Session carrying NSE cookies.

    Visits each warm-up URL in turn (a 403 from one, such as the site root, is
    tolerated as long as another returns 200) and repeats the whole round up to
    ``retries`` times if none succeeded. The session is returned even when
    nothing succeeded, so the caller's own request surfaces the real error."""
    urls = (warmup_urls,) if isinstance(warmup_urls, str) else tuple(warmup_urls)
    s = requests.Session()
    s.headers.update({
        "User-Agent": CURRENT_UA,
        "Accept": accept,
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": referer or urls[-1],
    })
    for attempt in range(retries):
        ok = False
        for u in urls:
            try:
                ok = (s.get(u, timeout=20).status_code == 200) or ok
            except requests.RequestException:
                pass
            time.sleep(0.4)
        if ok:
            break
        time.sleep(1 + attempt)
    return s


class NSEClient:
    """JSON helper over a cookie-warmed NSE session (see module docstring)."""

    def __init__(self, warmup_urls: "tuple[str, ...]" = (NSE_IPO_WARMUP,),
                 retries: int = 3, timeout: float = 30.0):
        self.warmup_urls = warmup_urls
        self.retries = retries
        self.timeout = timeout
        self._lock = threading.RLock()
        self._session: "requests.Session | None" = None
        self.stats = {"requests": 0, "failures": 0, "session_resets": 0,
                      "last_error": ""}

    def _get_session(self) -> requests.Session:
        """The current warmed session, created on first use."""
        with self._lock:
            if self._session is None:
                self._session = new_nse_session(self.warmup_urls,
                                                referer="https://www.nseindia.com/")
            return self._session

    def reset(self, failed: "requests.Session | None" = None) -> None:
        """Discard the session (only if it is still the one that failed)."""
        with self._lock:
            if failed is not None and self._session is not failed:
                return
            self._session = None
            self.stats["session_resets"] += 1

    def get_json(self, url: str, params: "dict | None" = None,
                 timeout: "float | None" = None):
        """GET ``url`` and return its parsed JSON.

        401/403/429, an HTML/non-JSON body or a network error rebuilds the
        session and retries with back-off; raises ExchangeFetchError after the
        last retry."""
        last = ""
        for attempt in range(self.retries):
            sess = self._get_session()
            self.stats["requests"] += 1
            try:
                r = sess.get(url, params=params, timeout=timeout or self.timeout)
            except requests.RequestException as exc:
                last = f"{type(exc).__name__}: {str(exc)[:90]}"
            else:
                if r.status_code == 200:
                    try:
                        return r.json()
                    except ValueError:
                        last = "200 but not JSON — " + _diagnose(r)
                else:
                    last = _diagnose(r)
            self.stats["failures"] += 1
            self.reset(sess)
            if attempt < self.retries - 1:
                time.sleep(1.5 * (attempt + 1))
        self.stats["last_error"] = last
        raise ExchangeFetchError(f"NSE {url.split('/api/')[-1][:60]}: {last}")


_nse_client: "NSEClient | None" = None
_nse_client_lock = threading.Lock()


def get_nse_client() -> NSEClient:
    """The process-wide NSEClient, created on first use."""
    global _nse_client
    with _nse_client_lock:
        if _nse_client is None:
            _nse_client = NSEClient()
        return _nse_client
