"""One-time DEMO account settings: hedge (dual-side) position mode and 1x leverage on the ten universe coins.

Deliberately separate from the read-only client in demo.py. It can send exactly two kinds of POST and nothing else:
  * POST /fapi/v1/positionSide/dual   with dualSidePosition=true
  * POST /fapi/v1/leverage            with symbol = <universe coin>USDT and leverage = 1
It cannot place or cancel orders, change positions, margin type, or move funds. Same demo-host allow-list and mode check as
the read-only client. Used only by scripts/apply_demo_settings.py, never by the live loop.
"""
from __future__ import annotations

import hashlib
import hmac
import time
from urllib.parse import urlencode

import httpx

from ..config import UNIVERSE
from .demo import DemoClient, DemoError, ReadOnlyViolation, check_endpoint

SYMBOLS = tuple(f"{b}USDT" for b in UNIVERSE)


def validate_setting(path: str, params: dict) -> None:
    """Raise ReadOnlyViolation unless this is one of the two approved settings changes, with approved values."""
    if path == "/fapi/v1/positionSide/dual" and set(params) == {"dualSidePosition"} \
            and str(params["dualSidePosition"]).lower() == "true":
        return
    if path == "/fapi/v1/leverage" and set(params) == {"symbol", "leverage"} and params["symbol"] in SYMBOLS \
            and str(params["leverage"]) == "1":
        return
    raise ReadOnlyViolation(f"POST {path} {sorted(params)} is not an approved settings change")


class SetupClient(DemoClient):
    def post_setting(self, path: str, params: dict):
        validate_setting(path, params)
        origin = check_endpoint(self.origin["futures"], "futures")
        q = dict(params, timestamp=int(time.time() * 1000) + self._offset_ms["futures"], recvWindow=10000)
        qs = urlencode(q)
        qs += "&signature=" + hmac.new(self._secret.encode(), qs.encode(), hashlib.sha256).hexdigest()
        try:
            r = self._http.request("POST", f"{origin}{path}?{qs}", headers={"X-MBX-APIKEY": self._key})
        except httpx.TimeoutException as e:
            raise DemoError("timeout", "request timed out") from e
        except httpx.HTTPError as e:
            raise DemoError("disconnected", f"network error ({type(e).__name__})") from e
        return self._parse(r)

    # ---- reads used to verify
    def position_mode_is_hedge(self) -> bool:
        return bool(self._signed("futures", "/fapi/v1/positionSide/dual").get("dualSidePosition"))

    def leverage_by_symbol(self) -> dict:
        return {r["symbol"]: (int(r["leverage"]), r.get("marginType")) for r in self._signed("futures", "/fapi/v1/symbolConfig")
                if r.get("symbol") in SYMBOLS}

    def blockers(self) -> list[str]:
        """Things that must be absent before settings are touched."""
        out = []
        n = sum(1 for p in self._signed("futures", "/fapi/v3/positionRisk") if float(p.get("positionAmt", 0)) != 0)
        if n:
            out.append(f"{n} open futures position(s)")
        n = len(self._signed("futures", "/fapi/v1/openOrders"))
        if n:
            out.append(f"{n} open order(s)")
        n = len(self._signed("futures", "/fapi/v1/openAlgoOrders"))
        if n:
            out.append(f"{n} open conditional order(s)")
        return out
