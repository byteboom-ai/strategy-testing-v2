"""Binance DEMO order client. The ONLY module that can send an order. Strictly validated, gated, demo-host only.

What it can send (nothing else exists):
  POST   /fapi/v1/order       MARKET entry or exit, hedge-mode positionSide, our client-id format
  POST   /fapi/v1/algoOrder   conditional STOP_MARKET protection for one trade (explicit quantity)
  DELETE /fapi/v1/algoOrder   cancel one of OUR stop-losses by its client id (S- prefix)
  GET    order / algoOrder / userTrades   look up our own orders and fills
  GET    income (funding payments only) / fundingRate   to share funding out over the trades
It cannot: send limit or take-profit orders, reduceOnly/closePosition, change leverage / margin / position mode, transfer funds, touch spot,
cancel other people's orders, or run unless execution is enabled AND armed (see executor.py). Same demo-host allow-list and
V2_BINANCE_TRADING_MODE=demo requirement as the read-only client.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import time
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

import httpx

from .demo import READ_ONLY_PATHS, DemoClient, DemoError, ReadOnlyViolation, check_endpoint
from ..config import UNIVERSE
from .settings import LiveSettings

SYMBOLS = tuple(f"{b}USDT" for b in UNIVERSE)
ORDER, ALGO, TRADES = "/fapi/v1/order", "/fapi/v1/algoOrder", "/fapi/v1/userTrades"
INCOME, FUNDING_RATE = "/fapi/v1/income", "/fapi/v1/fundingRate"
# client ids: E=entry S=stop X=exit, optional retry/restore counter (up to 3 digits), strategy id, coin, L/S, yymmddHH, V2
CID = re.compile(r"^([ESX])(\d{0,3})-(\d{1,2})-([A-Z0-9]{2,10})-([LS])-(\d{8})-V2$")
GET_PATHS = {**READ_ONLY_PATHS, ("futures", ORDER): True, ("futures", ALGO): True, ("futures", TRADES): True,
             ("futures", INCOME): True, ("futures", FUNDING_RATE): False}


class ExecutionDisabled(RuntimeError):
    """Execution is not enabled / not armed / halted for this kind of order."""


class InvalidOrder(ReadOnlyViolation):
    """The request is not one of the few shapes this program is allowed to send."""


def _pos(v, name):
    try:
        d = Decimal(str(v))
    except InvalidOperation as e:
        raise InvalidOrder(f"{name} is not a number") from e
    if not d.is_finite() or d <= 0:
        raise InvalidOrder(f"{name} must be positive")
    return d


def _cid(v, prefixes):
    m = CID.match(str(v))
    if not m or m.group(1) not in prefixes:
        raise InvalidOrder(f"client id {v!r} is not one of ours ({'/'.join(prefixes)})")
    return m


def validate_request(method: str, path: str, params: dict) -> str:
    """Return the request kind ('entry','exit','stop','cancel','query') or raise InvalidOrder."""
    keys = set(params)
    if method == "GET":
        if path == ORDER and keys == {"symbol", "origClientOrderId"} and params["symbol"] in SYMBOLS:
            _cid(params["origClientOrderId"], "EX")
            return "query"
        if path == ORDER and keys == {"symbol", "orderId"} and params["symbol"] in SYMBOLS:       # the real order behind a fired stop
            _pos(params["orderId"], "orderId")
            return "query"
        if path == ALGO and keys == {"clientAlgoId"}:
            _cid(params["clientAlgoId"], "S")
            return "query"
        if path == TRADES and params.get("symbol") in SYMBOLS and keys in ({"symbol", "orderId"}, {"symbol", "orderId", "limit"}):
            _pos(params["orderId"], "orderId")
            return "query"
        if path == INCOME and keys == {"incomeType", "startTime", "endTime", "limit"} and params["incomeType"] == "FUNDING_FEE":
            return "query"
        if path == FUNDING_RATE and keys == {"symbol", "startTime", "endTime"} and params["symbol"] in SYMBOLS:
            return "query"
        raise InvalidOrder(f"GET {path} {sorted(keys)} is not an approved lookup")
    if method == "POST" and path == ORDER:
        if keys != {"symbol", "side", "positionSide", "type", "quantity", "newOrderRespType", "newClientOrderId"}:
            raise InvalidOrder("order fields are not the approved set (no reduceOnly / price / closePosition)")
        if params["type"] != "MARKET" or params["newOrderRespType"] != "RESULT" or params["symbol"] not in SYMBOLS:
            raise InvalidOrder("only MARKET orders (RESULT response) on the ten approved symbols")
        side, ps = params["side"], params["positionSide"]
        if (side, ps) in (("BUY", "LONG"), ("SELL", "SHORT")):
            kind, want = "entry", "E"
        elif (side, ps) in (("SELL", "LONG"), ("BUY", "SHORT")):
            kind, want = "exit", "X"
        else:
            raise InvalidOrder("side / positionSide not valid for hedge mode")
        _cid(params["newClientOrderId"], want)
        _pos(params["quantity"], "quantity")
        return kind
    if method == "POST" and path == ALGO:
        if keys != {"algoType", "symbol", "side", "positionSide", "type", "quantity", "triggerPrice", "workingType", "clientAlgoId"}:
            raise InvalidOrder("conditional order fields are not the approved set")
        if params["algoType"] != "CONDITIONAL" or params["workingType"] != "MARK_PRICE" or params["symbol"] not in SYMBOLS:
            raise InvalidOrder("only CONDITIONAL / MARK_PRICE protection on the ten approved symbols")
        if (params["side"], params["positionSide"]) not in (("SELL", "LONG"), ("BUY", "SHORT")):
            raise InvalidOrder("protection must be on the closing side of its position")
        if params["type"] != "STOP_MARKET":
            raise InvalidOrder("protection type must be STOP_MARKET")
        _cid(params["clientAlgoId"], "S")
        _pos(params["quantity"], "quantity")
        _pos(params["triggerPrice"], "triggerPrice")
        return "stop"
    if method == "DELETE" and path == ALGO:
        if keys != {"symbol", "clientAlgoId"} or params["symbol"] not in SYMBOLS:
            raise InvalidOrder("cancel needs exactly symbol + clientAlgoId")
        _cid(params["clientAlgoId"], "S")                       # our own stop-losses only
        return "cancel"
    raise InvalidOrder(f"{method} {path} is not an approved request")


class OrderClient(DemoClient):
    GET_PATHS = GET_PATHS

    def __init__(self, settings: LiveSettings, gate, transport: httpx.BaseTransport | None = None, timeout: float = 8.0):
        if settings.execution_mode != "demo":
            raise ExecutionDisabled("V2_EXECUTION_MODE is not 'demo': order sending is disabled")
        super().__init__(settings, transport=transport, timeout=timeout)    # also enforces V2_BINANCE_TRADING_MODE=demo + demo hosts
        self.gate = gate                                                    # gate(kind, params) raises ExecutionDisabled to refuse

    def request(self, method: str, path: str, params: dict):
        kind = validate_request(method, path, params)
        if method != "GET":
            self.gate(kind, params)
            return self._write(method, path, params)
        return self._signed("futures", path, params)

    def _write(self, method: str, path: str, params: dict):
        try:
            return self._write_once(method, path, params)
        except DemoError as e:
            if e.kind != "timestamp":
                raise
            self._sync_time("futures")                      # clock skew is refused BEFORE processing, so one retry is safe
            return self._write_once(method, path, params)

    def _write_once(self, method: str, path: str, params: dict):
        origin = check_endpoint(self.origin["futures"], "futures")
        q = dict(params, timestamp=int(time.time() * 1000) + self._offset_ms["futures"], recvWindow=10000)
        qs = urlencode(q)
        qs += "&signature=" + hmac.new(self._secret.encode(), qs.encode(), hashlib.sha256).hexdigest()
        try:
            r = self._http.request(method, f"{origin}{path}?{qs}", headers={"X-MBX-APIKEY": self._key})
        except httpx.TimeoutException as e:
            raise DemoError("timeout", "request timed out") from e
        except httpx.HTTPError as e:
            raise DemoError("disconnected", f"network error ({type(e).__name__})") from e
        return self._parse(r)
