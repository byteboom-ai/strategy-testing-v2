"""Version 2 settings: config/v2.toml (not secret), then the git-ignored .env.v2, then V2_... environment variables (these win).

Every name starts with V2_ and `.env` is never read, so Version 1's keys and settings cannot be picked up by accident.

Secrets are only ever read here. They are not part of repr(), not part of any API response, and `redact()` removes them
from any text before it is logged.
"""
from __future__ import annotations

import logging
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PREFIX = "V2_"
ENV_FILE, CONFIG_FILE = ".env.v2", "config/v2.toml"
SECRET_NAMES = ("V2_BINANCE_DEMO_API_KEY", "V2_BINANCE_DEMO_API_SECRET")
DEFAULT_PORT, V1_PORT = 8766, 8765
DEFAULT_STATE_DIR = "state_v2"

log = logging.getLogger("live.settings")


def load_dotenv(path: Path | None = None) -> None:
    """Read V2_NAME=VALUE lines from .env.v2 into os.environ (real environment variables win). Other names are ignored."""
    p = path or ROOT / ENV_FILE
    if not p.exists():
        return
    ignored = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if not k.startswith(PREFIX):
            ignored.append(k)
        elif v and k not in os.environ:
            os.environ[k] = v
    if ignored:                                            # names only, never a value
        log.warning("%s: ignored (Version 2 names start with %s): %s", p.name, PREFIX, ", ".join(ignored))


def load_config(path: Path | None = None) -> dict:
    """config/v2.toml as {section: {name: value}}. A missing file means the built-in defaults; a broken one is an error."""
    p = path or ROOT / CONFIG_FILE
    return tomllib.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def check_port(port: int) -> int:
    if port == V1_PORT:
        raise ValueError(f"port {V1_PORT} belongs to Version 1's dashboard; Version 2 uses {DEFAULT_PORT}")
    return port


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
class ManageConfig:
    """Phase 3 trade management: when Python would ask for an evaluation. LOG ONLY: nothing here can change a stop or send an order."""
    enabled: bool = True
    milestones: tuple = (0.01, 0.02, 0.03)   # price move in the trade's favour, from the real fill price
    cooldown_minutes: float = 15.0           # at most one combined trigger per trade in this time; what happens meanwhile is queued
    pullback_atr: float = 1.0                # sharp pullback: back from the best price by this many ATR ...
    pullback_min: float = 0.005              # ... and by at least this share of the price
    pullback_without_atr: float = 0.01       # the pullback that counts while the hourly indicators are not available
    adverse_atr: float = 1.0                 # sharp adverse move: one completed 1h candle against the trade by this many ATR
    stop_distance_left: float = 0.25         # ... or the distance to the stop shrinks to this share of what it was at entry
    atr_spike: float = 1.8                   # unusual volatility: ATR(14) this many times its average ...
    atr_average_candles: int = 50            # ... over this many earlier candles
    momentum_needed: int = 2                 # how many of the 4 directional conditions must turn against the trade on one candle
    minute_candles: bool = True              # read demo 1-minute mark-price candles to catch moves between two 20-second checks
    minute_timeout_seconds: float = 5.0
    recent_candles: int = 24                 # how many 1h candles go into the picture of a trigger

    @classmethod
    def from_config(cls, m: dict | None) -> "ManageConfig":
        """A wrong value stops the start with a clear message; it is never quietly replaced."""
        m, d = dict(m or {}), cls()
        unknown = sorted(set(m) - set(cls.__dataclass_fields__))
        if unknown:
            raise ValueError(f"config [manage]: unknown setting(s) {', '.join(unknown)}")

        def num(name, low, high, whole=False):
            v = m.get(name, getattr(d, name))
            if isinstance(v, bool) or not isinstance(v, (int, float)) or (whole and not isinstance(v, int)) or not low <= v <= high:
                raise ValueError(f"config [manage] {name} = {v!r}: must be a {'whole ' if whole else ''}number from {low} to {high}")
            return v if whole else float(v)

        def flag(name):
            v = m.get(name, getattr(d, name))
            if not isinstance(v, bool):
                raise ValueError(f"config [manage] {name} = {v!r}: must be true or false")
            return v

        ms = m.get("milestones", list(d.milestones))
        if (not isinstance(ms, (list, tuple)) or not ms or any(isinstance(x, bool) or not isinstance(x, (int, float)) or not 0 < x < 1 for x in ms)
                or list(ms) != sorted(set(ms))):
            raise ValueError(f"config [manage] milestones = {ms!r}: must be rising shares of the price, for example [0.01, 0.02, 0.03]")
        return cls(enabled=flag("enabled"), milestones=tuple(float(x) for x in ms), cooldown_minutes=num("cooldown_minutes", 0, 1440),
                   pullback_atr=num("pullback_atr", 0.1, 20), pullback_min=num("pullback_min", 0.0001, 0.5),
                   pullback_without_atr=num("pullback_without_atr", 0.0001, 0.5), adverse_atr=num("adverse_atr", 0.1, 20),
                   stop_distance_left=num("stop_distance_left", 0.01, 0.99), atr_spike=num("atr_spike", 1.01, 20),
                   atr_average_candles=num("atr_average_candles", 5, 500, whole=True), momentum_needed=num("momentum_needed", 1, 4, whole=True),
                   minute_candles=flag("minute_candles"), minute_timeout_seconds=num("minute_timeout_seconds", 0.5, 30),
                   recent_candles=num("recent_candles", 1, 200, whole=True))


AI_MODES = ("off", "mock")          # a real model is not part of this version: any other word stops the start


@dataclass(frozen=True)
class AIConfig:
    """Phase 4: a MOCK advisor answers each trigger and Python validates the answer. RECORDS ONLY: an accepted decision is written
    down as "would do" and goes nowhere else. No real AI call exists in this version.
    Phase 5 adds: a cost reservation per question, a side worker so the loop never waits, a fresh read of the stop from Binance before
    an accepted decision is marked "actionable", and a breakeven price with costs. Still records only."""
    mode: str = "off"
    daily_budget_usd: float = 2.0            # no call once today's recorded cost would pass this
    timeout_seconds: float = 20.0            # an answer that takes longer is thrown away (a technical failure)
    max_answer_age_seconds: float = 60.0     # an answer older than this is rejected as old
    min_stop_gap: float = 0.002              # a proposed stop must stay this share of the price away from the current demo price.
    #                                          A first value for testing. It is NOT a distance that is safe in every market.
    max_reason_chars: int = 300
    mock_cost_per_call: float = 0.0          # lets the budget be tested without a paid call
    mock_stop_m1: float = 0.0                # mock rule: at +1% propose the stop at entry + this share, at +2% and +3% likewise,
    mock_stop_m2: float = 0.01               #   but never on the losing side of the breakeven price WITH costs (breakeven.py).
    mock_stop_m3: float = 0.02               #   Without a breakeven price the mock proposes no stop at all.
    # ---- Phase 5: a decision that could be acted on, still without acting ----
    stop_fresh_seconds: float = 5.0          # the stop is read from Binance after an accepted answer; an older reading does not count. Never above 5
    actionable_seconds: float = 5.0          # an "actionable" mark ends this long after that read was started. Never above 5
    reserve_per_call_usd: float = 0.0        # charged to the daily budget BEFORE a question is sent; replaced by the real cost when the
    #                                          answer is recorded. A question whose answer is lost stays charged at this amount.
    inline_wait_seconds: float = 0.2         # the loop waits at most this long for an answer in the cycle that asked; later it only looks
    max_in_flight: int = 3                   # questions being answered at one time (one per trade at most)
    max_stuck_workers: int = 2               # timed-out questions whose worker never came back: at this many, no new question is sent
    pause_after_failures: int = 3            # this many technical failures in a row ...
    pause_minutes: float = 30.0              # ... and no question is sent for this long
    breakeven_slippage: float = 0.0005       # allowance for a stop filling worse than its price (a share of the price). An estimate
    funding_max_age_seconds: float = 900.0   # funding counts as known only if the bot read it from Binance within this time

    @classmethod
    def from_config(cls, m: dict | None) -> "AIConfig":
        m, d = dict(m or {}), cls()
        unknown = sorted(set(m) - set(cls.__dataclass_fields__))
        if unknown:
            raise ValueError(f"config [ai]: unknown setting(s) {', '.join(unknown)}")
        mode = m.get("mode", d.mode)
        if mode not in AI_MODES:
            raise ValueError(f"config [ai] mode = {mode!r}: only {' or '.join(repr(x) for x in AI_MODES)} exist in this version. Real AI calls are not enabled")

        def num(name, low, high, whole=False):
            v = m.get(name, getattr(d, name))
            if isinstance(v, bool) or not isinstance(v, (int, float)) or (whole and not isinstance(v, int)) or not low <= v <= high:
                raise ValueError(f"config [ai] {name} = {v!r}: must be a {'whole ' if whole else ''}number from {low} to {high}")
            return v if whole else float(v)

        out = cls(mode=mode, daily_budget_usd=num("daily_budget_usd", 0, 1000), timeout_seconds=num("timeout_seconds", 0.1, 300),
                  max_answer_age_seconds=num("max_answer_age_seconds", 1, 3600), min_stop_gap=num("min_stop_gap", 0.0001, 0.2),
                  max_reason_chars=num("max_reason_chars", 20, 5000, whole=True), mock_cost_per_call=num("mock_cost_per_call", 0, 100),
                  mock_stop_m1=num("mock_stop_m1", 0, 0.5), mock_stop_m2=num("mock_stop_m2", 0, 0.5), mock_stop_m3=num("mock_stop_m3", 0, 0.5),
                  stop_fresh_seconds=num("stop_fresh_seconds", 0.5, 5), actionable_seconds=num("actionable_seconds", 0.5, 5),
                  reserve_per_call_usd=num("reserve_per_call_usd", 0, 100), inline_wait_seconds=num("inline_wait_seconds", 0, 1),
                  max_in_flight=num("max_in_flight", 1, 20, whole=True), max_stuck_workers=num("max_stuck_workers", 1, 10, whole=True),
                  pause_after_failures=num("pause_after_failures", 1, 20, whole=True), pause_minutes=num("pause_minutes", 1, 1440),
                  breakeven_slippage=num("breakeven_slippage", 0, 0.05), funding_max_age_seconds=num("funding_max_age_seconds", 60, 86400))
        if not out.mock_stop_m1 <= out.mock_stop_m2 <= out.mock_stop_m3:
            raise ValueError("config [ai] mock_stop_m1, mock_stop_m2, mock_stop_m3 must not fall")
        return out


@dataclass(frozen=True)
class LiveSettings:
    mode: str = "monitor"
    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    poll_seconds: float = 20.0
    reference_capital: float = 1000.0
    enter_existing_signals: bool = True
    execution_mode: str = "off"         # "off" (default) | "dryrun" (journals only) | "demo" (sends orders to the Binance DEMO account, only when also armed)
    dryrun_assumed_equity: float = 5000.0
    loss_limit: float = 0.02            # daily auto-halt: fraction of futures equity
    binance_trading_mode: str = ""      # must be exactly "demo" before any private Binance request is made
    demo_futures_url: str = ""          # optional override; validated against the demo-host allow-list (see demo.py)
    demo_spot_url: str = ""
    state_dir: Path = field(default_factory=lambda: ROOT / (os.environ.get(PREFIX + "STATE_DIR") or DEFAULT_STATE_DIR))
    manage: ManageConfig = field(default_factory=ManageConfig)      # Phase 3: tracking and triggers (log only)
    ai: AIConfig = field(default_factory=AIConfig)                  # Phase 4: mock advisor + validation (records only)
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
        cfg = load_config()
        dash, bot, state = cfg.get("dashboard", {}), cfg.get("bot", {}), cfg.get("state", {})

        def e(name, default=""):
            return os.environ.get(PREFIX + name) or default

        mode = e("TRADING_MODE", "monitor").strip().lower()
        execution = e("EXECUTION_MODE", "off").strip().lower()
        return cls(
            mode=mode if mode in ("monitor", "demo") else "monitor",
            host=e("HOST", dash.get("host", "127.0.0.1")),
            port=check_port(int(e("PORT", dash.get("port", DEFAULT_PORT)))),
            poll_seconds=float(e("POLL_SECONDS", bot.get("poll_seconds", 20))),
            reference_capital=float(e("REFERENCE_CAPITAL", bot.get("reference_capital", 1000))),
            enter_existing_signals=_bool(e("ENTER_EXISTING_SIGNALS"), bot.get("enter_existing_signals", True)),
            execution_mode=execution if execution in ("off", "dryrun", "demo") else "off",
            dryrun_assumed_equity=float(e("DRYRUN_ASSUMED_EQUITY", bot.get("dryrun_assumed_equity", 5000))),
            loss_limit=float(e("DAILY_LOSS_LIMIT", bot.get("daily_loss_limit", 0.02))),
            binance_trading_mode=e("BINANCE_TRADING_MODE").strip().lower(),
            demo_futures_url=e("BINANCE_DEMO_FUTURES_URL"),
            demo_spot_url=e("BINANCE_DEMO_SPOT_URL"),
            state_dir=ROOT / e("STATE_DIR", state.get("dir", DEFAULT_STATE_DIR)),
            manage=ManageConfig.from_config(cfg.get("manage")),
            ai=AIConfig.from_config(cfg.get("ai")),
            _key=e("BINANCE_DEMO_API_KEY"),
            _secret=e("BINANCE_DEMO_API_SECRET"),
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
