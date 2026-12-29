"""Read-only Binance DEMO connection: production endpoints rejected, no write requests possible, errors handled safely.
No test touches the network: every request goes through httpx.MockTransport."""
import hashlib
import hmac
import json
import logging
from urllib.parse import parse_qsl, urlparse

import httpx
import pytest

from src.live import demo as dm
from src.live.monitor import Monitor
from src.live.settings import LiveSettings

KEY, SECRET = "TESTKEY_abcdefghijklmnop", "TESTSECRET_qrstuvwxyz0123"


def settings(**kw) -> LiveSettings:
    base = dict(binance_trading_mode="demo", _key=KEY, _secret=SECRET)
    base.update(kw)
    return LiveSettings(**base)


SPOT_OK = {"accountType": "SPOT", "canTrade": True,
           "balances": [{"asset": "USDT", "free": "10000.5", "locked": "0"}, {"asset": "BTC", "free": "1.2", "locked": "0.1"},
                        {"asset": "ETH", "free": "0", "locked": "0"}]}
FUT_OK = [{"asset": "USDT", "balance": "5000", "availableBalance": "4800", "crossUnPnl": "12.5"},
          {"asset": "BNB", "balance": "0", "availableBalance": "0", "crossUnPnl": "0"}]


class Fake:
    """MockTransport handler that records every request and answers by host/path."""

    def __init__(self, spot=None, fut=None):
        self.calls: list[httpx.Request] = []
        self.spot = spot if spot is not None else (200, SPOT_OK)
        self.fut = fut if fut is not None else (200, FUT_OK)

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.calls.append(req)
        if req.url.path.endswith("/time"):
            return httpx.Response(200, json={"serverTime": 1_800_000_000_000})
        code, body = self.spot if req.url.host == "demo-api.binance.com" else self.fut
        if isinstance(code, Exception):
            raise code
        if callable(body):
            body = body(req)
        return httpx.Response(code, json=body)

    @property
    def transport(self):
        return httpx.MockTransport(self)


# ------------------------------------------------------------------ endpoints: production is rejected
@pytest.mark.parametrize("url,venue", [
    ("https://api.binance.com", "spot"), ("https://api.binance.com/api", "spot"), ("https://api1.binance.com/api", "spot"),
    ("https://api-gcp.binance.com/api", "spot"), ("https://api.binance.us", "spot"), ("https://fapi.binance.com", "futures"),
    ("https://dapi.binance.com", "futures"), ("https://papi.binance.com", "futures"), ("wss://fstream.binance.com", "futures_ws"),
    ("wss://stream.binance.com", "futures_ws"), ("https://testnet.binance.vision/api", "spot"),
    ("https://testnet.binancefuture.com", "futures"),
    ("https://demo-api.binance.com.evil.example/api", "spot"), ("https://evil.example/demo-api.binance.com/api", "spot"),
    ("https://demo-api.binance.com@evil.example/api", "spot"), ("https://user:pw@demo-api.binance.com/api", "spot"),
    ("http://demo-api.binance.com/api", "spot"), ("https://demo-api.binance.com:8443/api", "spot"),
    ("https://demo-api.binance.com/api/v3/order", "spot"), ("https://demo-api.binance.com/api?x=1", "spot"),
    ("https://demo-fapi.binance.com", "spot"), ("https://demo-api.binance.com/api", "futures"),   # venue mix-up
    ("", "spot"), ("not a url", "futures"), ("ws://demo-fstream.binance.com", "futures_ws"),
])
def test_production_and_unknown_endpoints_are_rejected(url, venue):
    with pytest.raises(dm.EndpointRejected):
        dm.check_endpoint(url, venue)


@pytest.mark.parametrize("url,venue", [
    (dm.SPOT_DEMO_URL, "spot"), ("https://demo-api.binance.com", "spot"), ("https://DEMO-API.binance.com/api/", "spot"),
    (dm.FUTURES_DEMO_URL, "futures"), (dm.FUTURES_WS_DEMO_URL, "futures_ws"),
])
def test_official_demo_endpoints_are_accepted(url, venue):
    assert dm.check_endpoint(url, venue).endswith(".binance.com")


def test_default_urls_are_the_demo_ones():
    assert dm.SPOT_DEMO_URL == "https://demo-api.binance.com/api"
    assert dm.FUTURES_DEMO_URL == "https://demo-fapi.binance.com"
    assert dm.FUTURES_WS_DEMO_URL == "wss://demo-fstream.binance.com"


@pytest.mark.parametrize("kw", [dict(demo_spot_url="https://api.binance.com/api"), dict(demo_futures_url="https://fapi.binance.com")])
def test_production_url_override_is_rejected_and_nothing_is_sent(kw):
    f = Fake()
    acct = dm.DemoAccount(settings(**kw), transport=f.transport)
    acct.refresh()
    st = acct.state()
    assert st["status"] == "blocked" and "rejected" in st["detail"] and not st["demo_verified"]
    assert f.calls == []                                         # no request at all, no fallback to anything


# ------------------------------------------------------------------ mode
@pytest.mark.parametrize("mode", ["", "live", "production", "prod", "testnet", "Demo ", "real"])
def test_trading_mode_other_than_demo_is_rejected(mode):
    f = Fake()
    s = settings(binance_trading_mode=mode)
    with pytest.raises(dm.ModeRejected):
        dm.DemoClient(s, transport=f.transport)
    acct = dm.DemoAccount(s, transport=f.transport)
    acct.refresh()
    assert acct.state()["status"] == "blocked" and f.calls == []


def test_mode_is_read_from_binance_trading_mode_env(monkeypatch):
    from src.live import settings as st
    monkeypatch.setattr(st, "load_dotenv", lambda *a, **k: None)
    monkeypatch.delenv("V2_BINANCE_TRADING_MODE", raising=False)
    assert st.LiveSettings.from_env().binance_trading_mode == ""
    monkeypatch.setenv("V2_BINANCE_TRADING_MODE", " DEMO ")
    assert st.LiveSettings.from_env().binance_trading_mode == "demo"
    monkeypatch.setenv("V2_BINANCE_TRADING_MODE", "live")
    assert st.LiveSettings.from_env().binance_trading_mode == "live"       # kept as given so it can be rejected


# ------------------------------------------------------------------ read-only by construction
def test_only_get_requests_to_demo_hosts_and_only_read_paths():
    f = Fake()
    acct = dm.DemoAccount(settings(), transport=f.transport)
    acct.refresh()
    assert f.calls
    for r in f.calls:
        assert r.method == "GET"
        assert r.url.host in ("demo-api.binance.com", "demo-fapi.binance.com")
        assert r.url.scheme == "https"
        assert (("spot" if r.url.host == "demo-api.binance.com" else "futures"), r.url.path) in dm.READ_ONLY_PATHS


@pytest.mark.parametrize("venue,path", [
    ("spot", "/api/v3/order"), ("spot", "/api/v3/order/test"), ("spot", "/api/v3/openOrders"), ("spot", "/sapi/v1/asset/transfer"),
    ("futures", "/fapi/v1/order"), ("futures", "/fapi/v1/allOpenOrders"), ("futures", "/fapi/v1/leverage"),
    ("futures", "/fapi/v1/marginType"), ("futures", "/fapi/v1/listenKey"), ("futures", "/fapi/v1/algoOrder"),
    ("spot", "/api/v3/account/../order"), ("futures", "/fapi/v3/balance/x"), ("spot", "/fapi/v3/balance"),
])
def test_order_cancel_transfer_and_position_requests_cannot_be_made(venue, path):
    f = Fake()
    c = dm.DemoClient(settings(), transport=f.transport)
    with pytest.raises(dm.ReadOnlyViolation):
        c._get(venue, path)
    assert f.calls == []


def test_allow_list_contains_no_known_write_endpoints():
    write = {"/api/v3/order", "/api/v3/order/test", "/fapi/v1/order", "/fapi/v1/algoOrder", "/fapi/v1/batchOrders",
             "/fapi/v1/allOpenOrders", "/fapi/v1/leverage", "/fapi/v1/marginType", "/fapi/v1/listenKey",
             "/fapi/v1/countdownCancelAll", "/fapi/v1/positionMargin"}
    for _, path in dm.READ_ONLY_PATHS:
        assert path not in write
        assert not any(w in path.lower() for w in ("cancel", "transfer", "withdraw", "sapi", "listenkey"))
    # the same paths exist as write endpoints under POST/DELETE; this module can only ever send GET (see next test)


def test_client_has_no_method_to_send_other_http_verbs():
    import inspect
    src = inspect.getsource(dm)
    for verb in ('"POST"', '"PUT"', '"DELETE"', ".post(", ".put(", ".delete(", "new_order", "create_order"):
        assert verb not in src


def test_redirects_are_not_followed():
    f = Fake(spot=(302, {}))
    acct = dm.DemoAccount(settings(), transport=f.transport)
    acct.refresh()
    assert "redirect" in acct.state()["spot"]["error"]
    assert all(r.url.host.startswith("demo-") for r in f.calls)


# ------------------------------------------------------------------ authentication and balances
def test_signed_request_is_valid_hmac_and_key_only_in_header():
    f = Fake()
    acct = dm.DemoAccount(settings(), transport=f.transport)
    acct.refresh()
    signed = [r for r in f.calls if "signature" in r.url.query.decode()]
    assert len(signed) == 2
    for r in signed:
        raw = r.url.query.decode()
        payload, sig = raw.rsplit("&signature=", 1)
        assert sig == hmac.new(SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
        assert r.headers["X-MBX-APIKEY"] == KEY
        assert KEY not in str(r.url) and SECRET not in str(r.url)
        assert dict(parse_qsl(payload))["timestamp"].isdigit()


def test_balances_are_read_for_spot_and_futures():
    acct = dm.DemoAccount(settings(), transport=Fake().transport)
    acct.refresh()
    st = acct.state()
    assert st["status"] == "connected" and st["demo_verified"]
    assert {b["asset"]: b["free"] for b in st["spot"]["balances"]} == {"BTC": 1.2, "USDT": 10000.5}    # zero balances hidden
    fut = st["futures"]
    assert fut["balances"] == [dict(asset="USDT", wallet=5000.0, available=4800.0, unrealized=12.5)]
    assert fut["unrealized_total"] == 12.5


def test_invalid_keys_are_reported_safely():
    body = {"code": -2015, "msg": f"Invalid API-key, IP, or permissions for action. key={KEY}"}
    acct = dm.DemoAccount(settings(), transport=Fake(spot=(401, body), fut=(401, body)).transport)
    acct.refresh()
    st = acct.state()
    assert st["status"] == "error" and not st["demo_verified"] and "keys rejected" in st["detail"]
    assert KEY not in json.dumps(st)


def test_permission_error_on_one_venue_is_partial_not_fatal():
    acct = dm.DemoAccount(settings(), transport=Fake(fut=(403, {"code": -2015, "msg": "permissions"})).transport)
    acct.refresh()
    st = acct.state()
    assert st["status"] == "partial" and st["spot"]["ok"] and not st["futures"]["ok"] and st["demo_verified"]
    assert "Futures" in st["detail"]


@pytest.mark.parametrize("exc,word", [(httpx.ReadTimeout("slow"), "timed out"), (httpx.ConnectError("down"), "disconnected")])
def test_timeouts_and_disconnections_become_a_status_not_a_crash(exc, word):
    acct = dm.DemoAccount(settings(), transport=Fake(spot=(exc, None), fut=(exc, None)).transport)
    acct.refresh()
    st = acct.state()
    assert st["status"] == "error" and word in st["detail"] and not st["demo_verified"]


def test_recovers_after_a_disconnection():
    f = Fake(spot=(httpx.ConnectError("down"), None), fut=(httpx.ConnectError("down"), None))
    acct = dm.DemoAccount(settings(), transport=f.transport)
    acct.refresh()
    assert acct.state()["status"] == "error"
    f.spot, f.fut = (200, SPOT_OK), (200, FUT_OK)
    acct.refresh()
    assert acct.state()["status"] == "connected"


def test_failure_never_falls_back_to_production():
    f = Fake(spot=(httpx.ConnectError("down"), None), fut=(500, {}))
    acct = dm.DemoAccount(settings(), transport=f.transport)
    for _ in range(3):
        acct.refresh()
    assert f.calls and all(r.url.host in ("demo-api.binance.com", "demo-fapi.binance.com") for r in f.calls)


def test_clock_skew_is_corrected_once_then_retried():
    n = {"i": 0}

    def handler(req):
        if req.url.path.endswith("/time"):
            return httpx.Response(200, json={"serverTime": 1_800_000_000_000})
        if req.url.host == "demo-api.binance.com":
            n["i"] += 1
            return httpx.Response(400, json={"code": -1021, "msg": "x"}) if n["i"] == 1 else httpx.Response(200, json=SPOT_OK)
        return httpx.Response(200, json=FUT_OK)

    acct = dm.DemoAccount(settings(), transport=httpx.MockTransport(handler))
    acct.refresh()
    assert acct.state()["status"] == "connected" and n["i"] == 2


def test_rate_limit_backs_off():
    acct = dm.DemoAccount(settings(), transport=Fake(spot=(429, {}), fut=(418, {})).transport)
    acct.refresh()
    assert acct.state()["status"] == "error" and acct._delay >= 300


def test_no_keys_means_not_configured_and_no_requests():
    f = Fake()
    acct = dm.DemoAccount(settings(_key="", _secret=""), transport=f.transport)
    acct.refresh()
    assert acct.state()["status"] == "not_configured" and f.calls == []


# ------------------------------------------------------------------ secrets never leak
def test_secrets_not_in_state_snapshot_or_logs(monkeypatch, caplog):
    monkeypatch.setenv("V2_BINANCE_DEMO_API_KEY", KEY)
    monkeypatch.setenv("V2_BINANCE_DEMO_API_SECRET", SECRET)
    echo = {"code": -1100, "msg": f"bad characters in {KEY} / {SECRET}"}
    with caplog.at_level(logging.DEBUG):
        for f in (Fake(), Fake(spot=(400, echo), fut=(400, echo))):
            acct = dm.DemoAccount(settings(), transport=f.transport)
            acct.refresh()
            mon = Monitor(settings(), feed=_NoFeed(), demo=acct)
            blob = json.dumps(acct.state()) + json.dumps(mon.build_snapshot(), default=str) + repr(settings()) + str(settings().public_view())
            assert KEY not in blob and SECRET not in blob
    assert KEY not in caplog.text and SECRET not in caplog.text


def test_dashboard_snapshot_shows_demo_balances_and_connection():
    acct = dm.DemoAccount(settings(), transport=Fake().transport)
    acct.refresh()
    snap = Monitor(settings(), feed=_NoFeed(), demo=acct).build_snapshot()
    row = next(c for c in snap["connections"] if c["name"] == "Binance demo account")
    assert row["status"] == "connected" and "demo verified" in row["detail"]
    assert snap["demo"]["spot"]["balances"] and snap["demo"]["futures"]["balances"] and snap["demo"]["verified"]
    assert "bitget" not in json.dumps(snap, default=str).lower()


def test_without_demo_object_snapshot_still_works_and_reports_not_connected():
    snap = Monitor(settings(), feed=_NoFeed()).build_snapshot()
    assert snap["demo"] is None
    assert next(c for c in snap["connections"] if c["name"] == "Binance demo account")["status"] == "not_connected"


class _NoFeed:
    """Minimal stand-in for LiveFeed: no network."""
    prices: dict = {}
    prices_at = None
    errors: dict = {}
    version = 0
    data = None

    def price_age_seconds(self):
        return None

    def prices_fresh(self):
        return False

    def candles_fresh(self, tf):
        return False


def test_setup_checks_are_get_only_and_settings_cannot_be_changed():
    seen = []

    def handler(req):
        seen.append((req.method, req.url.path))
        return httpx.Response(200, json={"dualSidePosition": False})

    c = dm.DemoClient(settings(), transport=httpx.MockTransport(handler))
    assert c._signed("futures", "/fapi/v1/positionSide/dual") == {"dualSidePosition": False}
    assert seen == [("GET", "/fapi/v1/positionSide/dual")]
    for bad in ("/fapi/v1/leverage", "/fapi/v1/marginType", "/fapi/v1/multiAssetsMargin/set"):
        with pytest.raises(dm.ReadOnlyViolation):
            c._get("futures", bad)
    with pytest.raises(dm.ReadOnlyViolation):
        c.public("futures", "/fapi/v3/balance")          # a signed path may not be called as "public"


# ------------------------------------------------------------------ one-time settings module (hedge mode + 1x leverage only)
from src.live import demo_setup as ds  # noqa: E402


@pytest.mark.parametrize("path,params", [
    ("/fapi/v1/positionSide/dual", {"dualSidePosition": "false"}), ("/fapi/v1/positionSide/dual", {}),
    ("/fapi/v1/leverage", {"symbol": "BTCUSDT", "leverage": 20}), ("/fapi/v1/leverage", {"symbol": "DOGEUSD_PERP", "leverage": 1}),
    ("/fapi/v1/leverage", {"symbol": "BTCUSDT"}), ("/fapi/v1/leverage", {"symbol": "BTCUSDT", "leverage": 1, "x": 1}),
    ("/fapi/v1/marginType", {"symbol": "BTCUSDT", "marginType": "ISOLATED"}), ("/fapi/v1/order", {"symbol": "BTCUSDT"}),
    ("/fapi/v1/algoOrder", {}), ("/fapi/v1/allOpenOrders", {"symbol": "BTCUSDT"}), ("/sapi/v1/asset/transfer", {}),
])
def test_setup_client_refuses_everything_but_the_two_approved_changes(path, params):
    seen = []
    c = ds.SetupClient(settings(), transport=httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200, json={})))
    with pytest.raises(dm.ReadOnlyViolation):
        c.post_setting(path, params)
    assert seen == []


def test_setup_client_sends_only_the_approved_posts_to_the_demo_host():
    seen = []
    c = ds.SetupClient(settings(), transport=httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200, json={"code": 200})))
    c.post_setting("/fapi/v1/positionSide/dual", {"dualSidePosition": "true"})
    c.post_setting("/fapi/v1/leverage", {"symbol": "ETHUSDT", "leverage": 1})
    assert [(r.method, r.url.host, r.url.path) for r in seen] == [("POST", "demo-fapi.binance.com", "/fapi/v1/positionSide/dual"),
                                                                 ("POST", "demo-fapi.binance.com", "/fapi/v1/leverage")]
    assert all("signature=" in r.url.query.decode() and KEY not in str(r.url) for r in seen)


def test_setup_client_still_enforces_demo_mode_and_host():
    with pytest.raises(dm.ModeRejected):
        ds.SetupClient(settings(binance_trading_mode="live"))
    with pytest.raises(dm.EndpointRejected):
        ds.SetupClient(settings(demo_futures_url="https://fapi.binance.com"))


def test_the_live_modules_never_import_the_settings_writer():
    from pathlib import Path
    for f in Path(dm.__file__).parent.glob("*.py"):
        if f.name not in ("demo_setup.py",):
            assert "demo_setup" not in f.read_text(encoding="utf-8")
