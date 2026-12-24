"""Settings from environment variables (and an optional git-ignored .env file).

Secrets are only ever read here. They are not part of repr(), not part of any API response, and `redact()` removes them
from any text before it is logged.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SECRET_NAMES = ("BINANCE_DEMO_API_KEY", "BINANCE_DEMO_API_SECRET")


def load_dotenv(path: Path | None = None) -> None:
    """Read KEY=VALUE lines from .env into os.environ (real environment variables win)."""
    p = path or ROOT / ".env"
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and v and k not in os.environ:
            os.environ[k] = v


def _secret_values() -> list[str]:
    return [v for n in SECRET_NAMES if (v := os.environ.get(n)) and len(v) >= 4]


def redact(text: str) -> str:
    """Replace any secret value found in `text` with ***."""
    for v in _secret_values():
        text = text.replace(v, "***")
    return text


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.msg = redact(record.getMessage())
            record.args = ()
        except Exception:  # noqa: BLE001
            pass
        return True


def setup_logging(level: int = logging.INFO) -> None:
    h = logging.StreamHandler()
    h.addFilter(RedactingFilter())
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S"))
    root = logging.getLogger()
    root.handlers[:] = [h]
    root.setLevel(level)
    for n in ("httpx", "httpcore"):          # their INFO lines contain full request URLs
        logging.getLogger(n).setLevel(logging.WARNING)


def _bool(v: str | None, default: bool) -> bool:
    return default if v is None or v == "" else v.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class LiveSettings:
    mode: str = "monitor"
    host: str = "127.0.0.1"
    port: int = 8765
    poll_seconds: float = 20.0
    reference_capital: float = 1000.0
    enter_existing_signals: bool = True
    execution_mode: str = "off"         # "off" (default) | "dryrun" (journals only) | "demo" (sends orders to the Binance DEMO account, only when also armed)
    dryrun_assumed_equity: float = 5000.0
    loss_limit: float = 0.02            # daily auto-halt: fraction of futures equity
    binance_trading_mode: str = ""      # must be exactly "demo" before any private Binance request is made
    demo_futures_url: str = ""          # optional override; validated against the demo-host allow-list (see demo.py)
    demo_spot_url: str = ""
    state_dir: Path = field(default_factory=lambda: Path(os.environ.get("STRAT_STATE_DIR", ROOT / "state")))
    # secrets are kept out of repr/eq so they can never leak through printing or comparison
    _key: str = field(default="", repr=False, compare=False)
    _secret: str = field(default="", repr=False, compare=False)

    @property
    def keys_configured(self) -> bool:
        return bool(self._key and self._secret)

    @property
    def endpoints_configured(self) -> bool:
        return True   # the official demo endpoints are built in; env overrides are optional and validated

    def credentials(self) -> tuple[str, str]:
        """Only for the demo client, which signs requests with them. Never put the result in a log, UI or response."""
        return self._key, self._secret

    @classmethod
    def from_env(cls) -> "LiveSettings":
        load_dotenv()
        e = os.environ.get
        mode = (e("TRADING_MODE") or "monitor").strip().lower()
        return cls(
            mode=mode if mode in ("monitor", "demo") else "monitor",
            host=e("LIVE_HOST") or "127.0.0.1",
            port=int(e("LIVE_PORT") or 8765),
            poll_seconds=float(e("LIVE_POLL_SECONDS") or 20),
            reference_capital=float(e("LIVE_REFERENCE_CAPITAL") or 1000),
            enter_existing_signals=_bool(e("LIVE_ENTER_EXISTING_SIGNALS"), True),
            execution_mode=(e("EXECUTION_MODE") or "off").strip().lower() if (e("EXECUTION_MODE") or "off").strip().lower() in ("off", "dryrun", "demo") else "off",
            dryrun_assumed_equity=float(e("DRYRUN_ASSUMED_EQUITY") or 5000),
            loss_limit=float(e("DAILY_LOSS_LIMIT") or 0.02),
            binance_trading_mode=(e("BINANCE_TRADING_MODE") or "").strip().lower(),
            demo_futures_url=e("BINANCE_DEMO_FUTURES_URL") or "",
            demo_spot_url=e("BINANCE_DEMO_SPOT_URL") or "",
            _key=e("BINANCE_DEMO_API_KEY") or "",
            _secret=e("BINANCE_DEMO_API_SECRET") or "",
        )

    def public_view(self) -> dict:
        """What the dashboard may show: yes/no flags only, never a value."""
        return {
            "mode": self.mode,
            "keys_configured": self.keys_configured,
            "endpoints_configured": self.endpoints_configured,
            "binance_trading_mode": self.binance_trading_mode or "not set",
            "execution_mode": self.execution_mode,
            "orders_enabled": False,   # this version never places orders
        }
