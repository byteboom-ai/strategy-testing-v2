"""Read-only connection to the Binance DEMO account (spot + USD-M futures).

Safety design (this phase can only READ balances):
  * Endpoints: only the official demo hosts are accepted (exact host match). Production hosts, testnets and anything else
    are rejected with an error and never contacted. There is no fallback of any kind.
  * Requests: only GET, only from a short allow-list of read-only paths (account/balance/time). Anything else
    (orders, cancels, transfers, position changes, POST/DELETE/PUT) raises ReadOnlyViolation before a request is built.
  * Mode: V2_BINANCE_TRADING_MODE must be exactly "demo"; any other value, or none, blocks every private request.
  * Secrets: signed with HMAC-SHA256 from environment variables; never logged, never returned (errors are reduced to a
    short category + safe text; request URLs, which carry the signature, are never printed).
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import threading
import time
from urllib.parse import urlencode, urlparse

import httpx

from .settings import LiveSettings, redact

log = logging.getLogger("live.demo")
# httpx logs every request URL at INFO; the URL of a signed request carries the signature, so keep these loggers quiet.
for _n in ("httpx", "httpcore"):
    logging.getLogger(_n).setLevel(logging.WARNING)

SPOT_DEMO_URL = "https://demo-api.binance.com/api"
FUTURES_DEMO_URL = "https://demo-fapi.binance.com"
FUTURES_WS_DEMO_URL = "wss://demo-fstream.binance.com"      # documented for later; no websocket is opened in this phase

_HOST = {"spot": "demo-api.binance.com", "futures": "demo-fapi.binance.com", "futures_ws": "demo-fstream.binance.com"}
_BASE_PATHS = {"spot": {"", "/", "/api", "/api/"}, "futures": {"", "/"}, "futures_ws": {"", "/"}}
_SCHEME = {"spot": "https", "futures": "https", "futures_ws": "wss"}

# Well-known production / non-demo Binance hosts: named only so the error message can say what was rejected.
PRODUCTION_HOSTS = {
    "api.binance.com", "api1.binance.com", "api2.binance.com", "api3.binance.com", "api4.binance.com",
    "api-gcp.binance.com", "api.binance.us", "fapi.binance.com", "dapi.binance.com", "papi.binance.com",
    "stream.binance.com", "fstream.binance.com", "testnet.binance.vision", "testnet.binancefuture.com",
}

# The ONLY requests this module can make: (venue, path). All are GET.
READ_ONLY_PATHS = {
    ("spot", "/api/v3/time"): False,          # value = needs signature
    ("spot", "/api/v3/account"): True,
    ("futures", "/fapi/v1/time"): False,
    ("futures", "/fapi/v3/balance"): True,
    ("futures", "/fapi/v2/account"): True,
    # Step 1 setup checks (all GET, all read-only; nothing here can change a setting)
    ("futures", "/fapi/v1/exchangeInfo"): False,
    ("futures", "/fapi/v1/premiumIndex"): False,          # mark price (public)
    ("futures", "/fapi/v1/markPriceKlines"): False,       # mark-price candles (public)
    ("futures", "/fapi/v1/positionSide/dual"): True,      # GET = read the position mode (POST would change it: not available)
    ("futures", "/fapi/v1/multiAssetsMargin"): True,        # GET = read
    ("futures", "/fapi/v1/symbolConfig"): True,           # leverage / margin type per symbol
    ("futures", "/fapi/v1/commissionRate"): True,
    ("futures", "/fapi/v1/openOrders"): True,             # GET = list
    ("futures", "/fapi/v1/openAlgoOrders"): True,         # GET = list conditional (stop-loss) orders: proves the algo service exists
    ("futures", "/fapi/v3/positionRisk"): True,
}


class EndpointRejected(ValueError):
    """A URL is not an official Binance demo endpoint (e.g. a production host)."""


class ReadOnlyViolation(RuntimeError):
    """Something other than an allow-listed read-only GET was requested."""


class ModeRejected(RuntimeError):
    """V2_BINANCE_TRADING_MODE is missing or not 'demo'."""


# Binance's own "I do not know whether this was carried out" answers. Its documentation says of them: execution status UNKNOWN. They
# must never be read as a refusal: an order may exist. (HTTP 408 is the same statement.)
UNKNOWN_OUTCOME_CODES = (-1000, -1001, -1006, -1007)
RATE_LIMIT_CODES = (-1003, -1015)           # too many requests / too many new orders: Binance took nothing


class DemoError(Exception):
    def __init__(self, kind: str, message: str, code: int | None = None):
        super().__init__(message)
        self.kind, self.message, self.code = kind, message, code


def check_endpoint(url: str, venue: str) -> str:
    """Return the validated origin (no path) for `venue` ('spot' | 'futures' | 'futures_ws'), or raise EndpointRejected."""
    if venue not in _HOST:
        raise EndpointRejected(f"unknown venue {venue!r}")
    try:
        u = urlparse(url.strip())
        host, port = (u.hostname or "").lower(), u.port
    except ValueError as e:
        raise EndpointRejected("malformed URL") from e
    if host in PRODUCTION_HOSTS or (host.endswith(".binance.com") and host != _HOST[venue]) or host.endswith(".binance.us"):
        raise EndpointRejected(f"production or non-demo Binance endpoint rejected: {host}")
    if host != _HOST[venue]:
        raise EndpointRejected(f"only {_HOST[venue]} is allowed for {venue}; got {host or 'no host'}")
    if u.scheme != _SCHEME[venue]:
        raise EndpointRejected(f"{venue} endpoint must use {_SCHEME[venue]}://")
    if port not in (None, 443) or u.username or u.password or u.query or u.fragment or u.params:
        raise EndpointRejected("endpoint must be a plain host (no port, credentials, query or fragment)")
    if u.path not in _BASE_PATHS[venue]:
        raise EndpointRejected(f"unexpected path {u.path!r} for the {venue} demo endpoint")
    return f"{u.scheme}://{host}"


def check_mode(mode: str) -> None:
    if mode != "demo":
        raise ModeRejected("V2_BINANCE_TRADING_MODE must be set to exactly 'demo' (got " + (repr(mode) if mode else "nothing") + ")")


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


SETTLE_ASSET = "USDT"   # settlement asset of every contract we trade (USDT-margined perpetuals)


def settle_view(rows: list[dict]) -> dict:
    """USDT-contract equity numbers from per-asset futures rows. Only the USDT row counts: other assets (USDC, BTC, ...) cannot
    margin USDT contracts (multi-assets margin is off) and must never be added to equity, margin or P&L; they are listed separately."""
    u = next((r for r in rows if r.get("asset") == SETTLE_ASSET), None)
    wallet = float(u["wallet"]) if u else 0.0
    unreal = float(u["unrealized"]) if u else 0.0
    return dict(settle_asset=SETTLE_ASSET, equity=wallet + unreal, wallet=wallet, available=float(u["available"]) if u else 0.0,
                unrealized_total=unreal, other_assets=[r for r in rows if r.get("asset") != SETTLE_ASSET])


def with_position_pnl(f: dict, unrealized) -> dict:
    """The futures balance with the open profit and loss of the positions themselves (see parse_exchange_state). Binance's balance answer
    counts only CROSSED positions in its unrealized figure, so with isolated positions the equity was the wallet alone: open trades were
    missing from the account value, the total P&L and the daily loss limit. unrealized None (not stated) leaves everything as it was."""
    if unrealized is None or not f or not f.get("ok"):
        return f
    rows = [dict(r, cross_unrealized=r.get("unrealized", 0.0), unrealized=float(unrealized)) if r.get("asset") == SETTLE_ASSET else r
            for r in f.get("balances") or []]
    out = dict(f, balances=rows)
    out.update(settle_view(rows))
    return out


def usdt_numbers(f: dict | None) -> tuple[float, float, float] | None:
    """(equity, available, unrealized) in USDT from a futures state dict, or None when the futures read failed."""
    if not f or not f.get("ok"):
        return None
    v = settle_view(f.get("balances") or [])
    return v["equity"], v["available"], v["unrealized_total"]


class DemoClient:
    """Signed, read-only GET client for the two Binance demo hosts."""

    GET_PATHS = READ_ONLY_PATHS                      # subclasses may widen the GET allow-list (never POST/DELETE here)

    def __init__(self, settings: LiveSettings, transport: httpx.BaseTransport | None = None, timeout: float = 8.0):
        check_mode(settings.binance_trading_mode)
        self._key, self._secret = settings.credentials()
        if not (self._key and self._secret):
            raise DemoError("no_keys", "API keys not set")
        self.origin = {"spot": check_endpoint(settings.demo_spot_url or SPOT_DEMO_URL, "spot"),
                       "futures": check_endpoint(settings.demo_futures_url or FUTURES_DEMO_URL, "futures")}
        self._offset_ms = {"spot": 0, "futures": 0}
        self.account: str | None = None              # fingerprint of the account behind the keys (set by futures())
        self._http = httpx.Client(timeout=timeout, follow_redirects=False, transport=transport,
                                  headers={"User-Agent": "strategy-lab-readonly"})

    def close(self) -> None:
        self._http.close()

    # ---------------------------------------------------------------- the single place a request is made
    def _get(self, venue: str, path: str, params: dict | None = None) -> dict | list:
        signed = self.GET_PATHS.get((venue, path))
        if signed is None:
            raise ReadOnlyViolation(f"{venue} {path} is not an allow-listed read-only request")
        origin = check_endpoint(self.origin[venue], venue)          # re-validated on every call
        q = dict(params or {})
        headers = {}
        if signed:
            q["timestamp"] = int(time.time() * 1000) + self._offset_ms[venue]
            q["recvWindow"] = 10000
            qs = urlencode(q)
            qs += "&signature=" + hmac.new(self._secret.encode(), qs.encode(), hashlib.sha256).hexdigest()
            headers["X-MBX-APIKEY"] = self._key
        else:
            qs = urlencode(q)
        url = origin + path + (("?" + qs) if qs else "")
        try:
            r = self._http.request("GET", url, headers=headers)
        except httpx.TimeoutException as e:
            raise DemoError("timeout", "request timed out") from e
        except httpx.HTTPError as e:                                  # connect/read errors: never include the URL
            raise DemoError("disconnected", f"network error ({type(e).__name__})") from e
        return self._parse(r)

    @staticmethod
    def _parse(r: httpx.Response):
        if 300 <= r.status_code < 400:
            raise DemoError("rejected_redirect", "server tried to redirect; refused")
        try:
            body = r.json()
        except ValueError:
            body = None
        if r.status_code == 200 and body is not None:
            return body
        code = body.get("code") if isinstance(body, dict) else None
        msg = redact(str(body.get("msg", "")) if isinstance(body, dict) else "")[:140]
        if r.status_code in (418, 429) or code in RATE_LIMIT_CODES:
            raise DemoError("rate_limit", "rate limit reached; backing off", code)
        if code == -1021:
            raise DemoError("timestamp", "clock out of sync with Binance", code)
        if code in (-2014, -2015, -2008) or r.status_code in (401, 403):
            raise DemoError("invalid_keys", "invalid API key/secret, IP restriction or missing permission" + (f" ({code})" if code else ""), code)
        if r.status_code == 408 or code in UNKNOWN_OUTCOME_CODES:      # the outcome is unknown: callers look the order up, never assume "refused"
            raise DemoError("timeout", "Binance did not confirm the request in time; whether it was carried out is unknown", code)
        if r.status_code >= 500:
            raise DemoError("server", f"Binance demo server error ({r.status_code})", code)
        raise DemoError("rejected", f"request refused ({r.status_code}{', ' + str(code) if code else ''}) {msg}".strip(), code)

    def _sync_time(self, venue: str) -> None:
        path = "/api/v3/time" if venue == "spot" else "/fapi/v1/time"
        t0 = int(time.time() * 1000)
        server = int(self._get(venue, path)["serverTime"])
        self._offset_ms[venue] = server - (t0 + int(time.time() * 1000)) // 2

    def _signed(self, venue: str, path: str, params: dict | None = None):
        try:
            return self._get(venue, path, params)
        except DemoError as e:
            if e.kind != "timestamp":
                raise
            self._sync_time(venue)
            return self._get(venue, path, params)

    def public(self, venue: str, path: str, params: dict | None = None):
        """Unsigned allow-listed GET (no credentials are sent)."""
        if self.GET_PATHS.get((venue, path)) is not False:
            raise ReadOnlyViolation(f"{venue} {path} is not an allow-listed public request")
        return self._get(venue, path, params)

    # ---------------------------------------------------------------- balances
    def spot(self) -> dict:
        d = self._signed("spot", "/api/v3/account")
        if not isinstance(d, dict) or "balances" not in d:
            raise DemoError("unexpected", "unexpected spot response")
        bals = [dict(asset=b["asset"], free=_num(b.get("free")), locked=_num(b.get("locked")))
                for b in d["balances"] if _num(b.get("free")) + _num(b.get("locked")) > 0]
        bals.sort(key=lambda b: b["asset"])
        return dict(ok=True, error="", account_type=str(d.get("accountType", "")), can_trade=bool(d.get("canTrade")),
                    balances=bals)

    def futures(self) -> dict:
        d = self._signed("futures", "/fapi/v3/balance")
        if not isinstance(d, list):
            raise DemoError("unexpected", "unexpected futures response")
        rows = [dict(asset=b["asset"], wallet=_num(b.get("balance")), available=_num(b.get("availableBalance")),
                     unrealized=_num(b.get("crossUnPnl"))) for b in d
                if abs(_num(b.get("balance"))) > 0 or abs(_num(b.get("crossUnPnl"))) > 0]
        rows.sort(key=lambda b: b["asset"])
        self.account = account_fingerprint(d)
        out = dict(ok=True, error="", balances=rows)
        out.update(settle_view(rows))
        return out


def _exchange_state(client: DemoClient) -> dict:
    """Read-only snapshot of futures positions and open orders, for restart recovery / safety checks."""
    from .safety import parse_exchange_state

    return parse_exchange_state(client._signed("futures", "/fapi/v3/positionRisk"), client._signed("futures", "/fapi/v1/openAlgoOrders"),
                                client._signed("futures", "/fapi/v1/openOrders"))


def account_fingerprint(balance_rows) -> str | None:
    """A short one-way fingerprint of Binance's account code (accountAlias in the balance answer), or None when it is not given.
    Lets V2 notice that its keys now belong to another account. The code itself is never stored or shown."""
    alias = next((str(r["accountAlias"]) for r in balance_rows or [] if isinstance(r, dict) and r.get("accountAlias")), None)
    return None if alias is None else hashlib.sha256(alias.encode()).hexdigest()[:16]


_LABEL = {"invalid_keys": "keys rejected", "timeout": "timed out", "disconnected": "disconnected", "rate_limit": "rate limited"}


class DemoAccount:
    """Keeps the latest read-only demo-account status for the dashboard. Failures never raise; they become a status."""

    def __init__(self, settings: LiveSettings, transport: httpx.BaseTransport | None = None, interval: float = 30.0,
                 read_exchange: bool = False):
        self.s, self.interval, self._transport = settings, interval, transport
        self.read_exchange = read_exchange            # also read positions / open orders (for safety checks)
        self._last_ok: float | None = None
        self._trading_ok: float | None = None         # the last time everything trading depends on was read in one check (see refresh)
        self._client: DemoClient | None = None
        self._lock = threading.Lock()
        self._state: dict = self._blank("not_checked", "waiting for first check")
        self._delay = interval
        if not settings.keys_configured:
            self._state = self._blank("not_configured", "API keys not set")

    @staticmethod
    def _blank(status: str, detail: str) -> dict:
        return dict(status=status, detail=detail, checked_at=None, demo_verified=False, spot=None, futures=None, last_ok_at=None, trading_ok_at=None, exchange=None)

    def state(self) -> dict:
        with self._lock:
            return dict(self._state)

    def _set(self, st: dict) -> None:
        with self._lock:
            self._state = st

    def refresh(self) -> None:
        """One read-only check of both venues. Never raises."""
        if not self.s.keys_configured:
            self._set(self._blank("not_configured", "API keys not set"))
            return
        try:
            if self._client is None:
                self._client = DemoClient(self.s, transport=self._transport)
        except (ModeRejected, EndpointRejected) as e:
            self._set(self._blank("blocked", redact(str(e))))
            self._delay = 300.0
            return
        except DemoError as e:
            self._set(self._blank("error", e.message))
            return
        res, errors = {}, {}
        for venue, fn in (("spot", self._client.spot), ("futures", self._client.futures)):
            try:
                res[venue] = fn()
            except DemoError as e:
                res[venue] = dict(ok=False, error=e.message, kind=e.kind, balances=[])
                errors[venue] = e
            except (EndpointRejected, ReadOnlyViolation) as e:
                res[venue] = dict(ok=False, error=redact(str(e)), kind="blocked", balances=[])
                errors[venue] = DemoError("blocked", str(e))
            except Exception as e:  # noqa: BLE001  (never crash the loop; never print a URL)
                res[venue] = dict(ok=False, error=f"unexpected error ({type(e).__name__})", kind="unexpected", balances=[])
                errors[venue] = DemoError("unexpected", type(e).__name__)
        ok = [v for v in res if res[v]["ok"]]
        names = {"spot": "Spot", "futures": "USD-M Futures"}
        if len(ok) == 2:
            status, detail = "connected", "Spot and USD-M Futures demo accounts read OK (read-only)"
        elif ok:
            bad = next(v for v in res if v not in ok)
            status, detail = "partial", f"{names[ok[0]]} OK; {names[bad]}: {res[bad]['error']}"
        else:
            kinds = {e.kind for e in errors.values()}
            kind = kinds.pop() if len(kinds) == 1 else "mixed"
            status = "error"
            detail = (_LABEL.get(kind, "failed") + ": " + res["spot"]["error"]) if kind != "mixed" else \
                f"Spot: {res['spot']['error']}; Futures: {res['futures']['error']}"
        # A signed request accepted by an allow-listed demo host is the demo check: demo keys do not work on production
        # hosts and production hosts are never contacted. Binance exposes no separate "is demo" flag on these endpoints.
        if ok:
            self._last_ok = time.time()
        exch = None
        if self.read_exchange and res["futures"]["ok"]:
            try:
                started, started_mono = time.time(), time.monotonic()
                exch = dict(ok=True, error="", read_started=started, read_started_mono=started_mono, account=self._client.account,
                            **_exchange_state(self._client))
            except DemoError as e:
                exch = dict(ok=False, error=e.message)
            except Exception as e:  # noqa: BLE001
                exch = dict(ok=False, error=f"unexpected error ({type(e).__name__})")
        # What the safety checks count as "reachable": the FUTURES balance and, where they are read, positions and orders. The spot account
        # alone says nothing about the account the trades are on.
        if exch and exch.get("ok"):
            res["futures"] = with_position_pnl(res["futures"], exch.get("unrealized"))      # equity = wallet + the open P&L of every position
        if res["futures"]["ok"] and (not self.read_exchange or exch["ok"]):
            self._trading_ok = time.time()
        elif res["futures"]["ok"]:
            status, detail = "partial", f"USD-M Futures balance OK; positions and orders: {exch['error']}"
        self._set(dict(status=status, detail=detail, checked_at=time.time(), demo_verified=bool(ok),
                       spot=res["spot"], futures=res["futures"], last_ok_at=self._last_ok, trading_ok_at=self._trading_ok, exchange=exch))
        kinds = {e.kind for e in errors.values()}
        self._delay = (300.0 if "rate_limit" in kinds else 120.0 if kinds & {"invalid_keys", "blocked"} else
                       60.0 if kinds else self.interval)

    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.refresh()
            except Exception:  # noqa: BLE001
                log.exception("demo refresh failed")
            stop.wait(self._delay)
