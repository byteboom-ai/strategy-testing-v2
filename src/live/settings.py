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
AI_TOKEN_NAME, AI_KEY_NAME, AI_URL_NAME = "V2_ANTHROPIC_AUTH_TOKEN", "V2_ANTHROPIC_API_KEY", "V2_ANTHROPIC_BASE_URL"
DASH_PASSWORD_NAME = "V2_DASHBOARD_PASSWORD"               # set = the dashboard asks for a name and this password (needed on a server)
CC_TOKEN_NAME = "V2_CLAUDE_CODE_OAUTH_TOKEN"               # a Claude subscription token (`claude setup-token`), for [ai] provider = "claude_code"
AI_PROVIDER_NAME = "V2_AI_PROVIDER"                        # optional: which door real mode uses (not a secret); wins over the settings file
AI_MODE_NAME = "V2_AI_MODE"                                # optional: off, mock or real; wins over the settings file. A server is set this way.
AI_EXECUTE_NAME = "V2_AI_EXECUTE"                          # optional: exactly "true" or "false"; wins over [ai] execute. Its own switch, so that
#                                                            turning the advisor on never turns acting on with it.
HOLD_EXTENSION_NAME = "V2_HOLD_EXTENSION"                  # optional: exactly "true" or "false"; wins over [hold] extension_enabled. A third
#                                                            switch of its own: acting (stop, exit) never brings staying past 24 hours with
#                                                            it. The conditions of an extension ([hold] min_profit and the rest) are
#                                                            settings of the file only.
SHORTS_NAME = "V2_SHORTS"                                  # optional: "true", "false" or strategy numbers ("1,6,8"); wins over [strategies] shorts.
SHORTABLE = (1, 2, 6, 7, 8)                                # the strategies that have a short side (src/strategies/variants.py)
TIME_LIMIT_NAME = "V2_TIME_LIMIT"                          # optional: exactly "true" or "false"; wins over [hold] time_limit_enabled.
#                                                            false = DEMO trades are not closed at 24 hours at all: the stop-loss, the
#                                                            strategy's exit signal or a checked EXIT ends them. The paper record keeps
#                                                            the 24-hour close, so the two can be compared.
SECRET_NAMES = ("V2_BINANCE_DEMO_API_KEY", "V2_BINANCE_DEMO_API_SECRET", AI_TOKEN_NAME, AI_KEY_NAME, DASH_PASSWORD_NAME, CC_TOKEN_NAME)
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


def _true_or_false(setting: str, name: str, value: str) -> dict:
    """{setting: True/False} for the words "true" and "false", {} for nothing; any other word is an error (never a guess)."""
    word = (value or "").strip().lower()
    if not word:
        return {}
    if word not in ("true", "false"):
        raise ValueError(f"{name} must be true or false")
    return {setting: word == "true"}


def shorts_from(value, where: str) -> tuple:
    """The strategy numbers that may sell short. true = all of SHORTABLE, false = none, or a list of numbers (a file: [1, 6]; a server: "1,6").
    Anything else is an error, never a guess."""
    if isinstance(value, bool):
        return SHORTABLE if value else ()
    if isinstance(value, str):
        word = value.strip().lower()
        if word in ("true", "false"):
            return SHORTABLE if word == "true" else ()
        value = [p.strip() for p in word.split(",")] if word else None
    try:
        ids = tuple(sorted({int(str(v)) for v in value}))
        if not ids or any(i not in SHORTABLE for i in ids):
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError(f"{where} must be true, false, or strategy numbers out of {', '.join(map(str, SHORTABLE))} separated by commas") from None
    return ids


def check_port(port: int) -> int:
    if port == V1_PORT:
        raise ValueError(f"port {V1_PORT} belongs to Version 1's dashboard; Version 2 uses {DEFAULT_PORT}")
    return port


def drop_ambient_ai_env() -> list[str]:
    """Take every ANTHROPIC_... variable out of THIS process's environment and return their names (never a value).

    Version 2 reads only V2_... names. The AI provider's library, however, also reads plain ANTHROPIC_... names on its own, for example
    ANTHROPIC_CUSTOM_HEADERS, which can add headers to every request and even replace the credential. Such variables belong to other
    programs on the machine (the Claude Code terminal program sets some). The bot has no use for any of them, so they are removed for
    good before the library is loaded; the V2_... names are not touched."""
    names = sorted(n for n in os.environ if n.upper().startswith("ANTHROPIC_"))
    for n in names:
        os.environ.pop(n, None)
    return names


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
    for n in ("httpx", "httpcore", "httpx2", "anthropic"):          # their INFO lines contain full request URLs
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
    target_distance_left: float = 0.25       # near the take-profit: the distance to it shrinks to this share of what it was when it was set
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
                   stop_distance_left=num("stop_distance_left", 0.01, 0.99), target_distance_left=num("target_distance_left", 0.01, 0.99),
                   atr_spike=num("atr_spike", 1.01, 20),
                   atr_average_candles=num("atr_average_candles", 5, 500, whole=True), momentum_needed=num("momentum_needed", 1, 4, whole=True),
                   minute_candles=flag("minute_candles"), minute_timeout_seconds=num("minute_timeout_seconds", 0.5, 30),
                   recent_candles=num("recent_candles", 1, 200, whole=True))


AI_MODES = ("off", "mock", "real")  # any other word stops the start. "real" asks Claude; it is never replaced by the mock
# "anthropic"   = this bot asks the provider itself, with an API credential that is billed per question
# "claude_code" = this bot starts the Claude Code program for each question, with a Claude subscription token (claude_code_advisor.py)
AI_PROVIDERS = ("anthropic", "claude_code")
AI_EFFORTS = ("low", "medium", "high", "xhigh", "max")


def check_ai_url(url: str) -> str:
    """'' (the provider's own address) or an https address of an approved gateway. Never an address with a name and password in it."""
    from urllib.parse import urlsplit

    url = (url or "").strip()
    if not url:
        return ""
    u = urlsplit(url)
    if u.scheme != "https" or not u.hostname or u.username or u.password or u.query or u.fragment:
        raise ValueError("the AI address must be a plain https address (no name, password or query in it)")
    if "binance" in u.hostname.lower():
        raise ValueError("the AI address must not be a Binance address")
    return url.rstrip("/")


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
    # ---- Phase 6: real Claude, and acting on a checked decision ----
    provider: str = "anthropic"
    base_url: str = ""                       # '' = the provider's own address; or the https address of an approved gateway. Not a secret
    model: str = "claude-opus-5-6"
    effort: str = "medium"                   # how hard the model thinks: low, medium, high, xhigh, max. Higher costs more
    max_output_tokens: int = 3000            # thinking and answer together; also the worst case the budget reserves for
    structured_output: bool = True           # ask the provider to hold the answer to the JSON format (Python checks it again anyway)
    price_in_per_mtok: float = 4.0           # USD per million input tokens of `model`, for the cost record
    price_out_per_mtok: float = 20.0         # USD per million output tokens
    max_calls_per_trade_per_day: int = 10    # hard limit of questions about one trade in one UTC day. Never above 10
    target_calls_per_trade_per_day: int = 6  # from this many on, only the important triggers are still asked about
    max_answer_chars: int = 8000             # a longer answer is rejected unread
    history_decisions: int = 8               # how many earlier decisions about the trade go into a question
    execute: bool = False                    # False = decisions are only recorded. True = Python acts on a checked decision (real mode only)
    reconcile_max_age_seconds: float = 90.0  # acting needs a clean comparison with Binance not older than this
    max_clock_offset_seconds: float = 2.0    # acting needs this machine's clock within this of Binance's clock
    clock_max_age_seconds: float = 120.0     # ... measured not longer ago than this
    stop_must_clear_breakeven: bool = True   # a new stop on the losing side of breakeven WITH costs is refused, even if it is better than the old

    @property
    def acts(self) -> bool:
        """May a checked decision change anything on the exchange (a stop, an exit, a longer holding time)? Only when execute is on
        AND the advisor is the real one. The mock's fixed test rules are never carried out; with execute off nothing is, by anyone.
        This is the ONE place that says so: the decision layer, the actor, the hold policy and the start script all ask here."""
        return bool(self.execute) and self.mode == "real"

    @classmethod
    def from_config(cls, m: dict | None) -> "AIConfig":
        m, d = dict(m or {}), cls()
        unknown = sorted(set(m) - set(cls.__dataclass_fields__))
        if unknown:
            raise ValueError(f"config [ai]: unknown setting(s) {', '.join(unknown)}")
        mode = m.get("mode", d.mode)
        if not isinstance(mode, str) or mode not in AI_MODES:
            raise ValueError(f"config [ai] mode = {mode!r}: must be one of {', '.join(repr(x) for x in AI_MODES)}")

        def word(name, allowed=None):
            v = m.get(name, getattr(d, name))
            if not isinstance(v, str) or (allowed is not None and v not in allowed) or len(v) > 200:
                raise ValueError(f"config [ai] {name} = {v!r}: must be " + ("one of " + ", ".join(allowed) if allowed else "text"))
            return v

        def flag(name):
            v = m.get(name, getattr(d, name))
            if not isinstance(v, bool):
                raise ValueError(f"config [ai] {name} = {v!r}: must be true or false")
            return v

        model = word("model")
        if not model or not all(ch.isalnum() or ch in "-._:@/" for ch in model):
            raise ValueError(f"config [ai] model = {model!r}: not a model name")
        try:
            url = check_ai_url(word("base_url"))
        except ValueError as e:
            raise ValueError(f"config [ai] base_url: {e}") from e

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
                  breakeven_slippage=num("breakeven_slippage", 0, 0.05), funding_max_age_seconds=num("funding_max_age_seconds", 60, 86400),
                  provider=word("provider", AI_PROVIDERS), base_url=url, model=model, effort=word("effort", AI_EFFORTS),
                  max_output_tokens=num("max_output_tokens", 200, 32000, whole=True), structured_output=flag("structured_output"),
                  price_in_per_mtok=num("price_in_per_mtok", 0, 1000), price_out_per_mtok=num("price_out_per_mtok", 0, 1000),
                  max_calls_per_trade_per_day=num("max_calls_per_trade_per_day", 1, 10, whole=True),
                  target_calls_per_trade_per_day=num("target_calls_per_trade_per_day", 1, 10, whole=True),
                  max_answer_chars=num("max_answer_chars", 200, 100000, whole=True), history_decisions=num("history_decisions", 0, 50, whole=True),
                  execute=flag("execute"), reconcile_max_age_seconds=num("reconcile_max_age_seconds", 5, 600),
                  max_clock_offset_seconds=num("max_clock_offset_seconds", 0.1, 30), clock_max_age_seconds=num("clock_max_age_seconds", 10, 3600),
                  stop_must_clear_breakeven=flag("stop_must_clear_breakeven"))
        if not out.mock_stop_m1 <= out.mock_stop_m2 <= out.mock_stop_m3:
            raise ValueError("config [ai] mock_stop_m1, mock_stop_m2, mock_stop_m3 must not fall")
        if out.target_calls_per_trade_per_day > out.max_calls_per_trade_per_day:
            raise ValueError("config [ai] target_calls_per_trade_per_day must not be above max_calls_per_trade_per_day")
        return out


@dataclass(frozen=True)
class HoldConfig:
    """Staying in a trade past the normal 24-hour limit. Only ever with a fresh, checked decision of the real advisor for each period,
    and never past `absolute_max_hours`. Off = every trade is closed at the normal limit, as before."""
    extension_enabled: bool = False
    time_limit_enabled: bool = True          # False = demo trades have NO 24-hour close (rule B of the holding study). Nothing to extend then
    min_profit: float = 0.02                 # price return from the real fill price that an extended trade must have, and keep
    period_hours: float = 4.0                # one extension lasts this long; then a new decision is needed
    review_lead_minutes: float = 45.0        # the advisor is asked this long before a limit is reached
    decision_max_age_minutes: float = 60.0   # an extension needs a decision not older than this
    absolute_max_hours: float = 72.0         # no trade is held longer than this, whatever the advisor says

    @classmethod
    def from_config(cls, m: dict | None, normal_limit: float = 24.0) -> "HoldConfig":
        m, d = dict(m or {}), cls()
        unknown = sorted(set(m) - set(cls.__dataclass_fields__))
        if unknown:
            raise ValueError(f"config [hold]: unknown setting(s) {', '.join(unknown)}")

        def num(name, low, high):
            v = m.get(name, getattr(d, name))
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not low <= v <= high:
                raise ValueError(f"config [hold] {name} = {v!r}: must be a number from {low} to {high}")
            return float(v)

        on = m.get("extension_enabled", d.extension_enabled)
        if not isinstance(on, bool):
            raise ValueError(f"config [hold] extension_enabled = {on!r}: must be true or false")
        limit = m.get("time_limit_enabled", d.time_limit_enabled)
        if not isinstance(limit, bool):
            raise ValueError(f"config [hold] time_limit_enabled = {limit!r}: must be true or false")
        if on and not limit:
            raise ValueError("config [hold]: extension_enabled = true and time_limit_enabled = false cannot both be set. Without a time limit "
                             "there is nothing to extend: choose one (V2_HOLD_EXTENSION and V2_TIME_LIMIT on a server)")
        out = cls(extension_enabled=on, time_limit_enabled=limit, min_profit=num("min_profit", 0.0001, 0.5), period_hours=num("period_hours", 0.5, 24),
                  review_lead_minutes=num("review_lead_minutes", 5, 240), decision_max_age_minutes=num("decision_max_age_minutes", 1, 240),
                  absolute_max_hours=num("absolute_max_hours", 1, 720))
        if out.absolute_max_hours < normal_limit:
            raise ValueError(f"config [hold] absolute_max_hours = {out.absolute_max_hours:g}: must not be below the normal limit of {normal_limit:g} hours")
        if out.review_lead_minutes >= out.period_hours * 60:
            raise ValueError("config [hold] review_lead_minutes must be shorter than one period")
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
    ai: AIConfig = field(default_factory=AIConfig)                  # the advisor (off, mock or real Claude), its limits, and whether Python acts
    hold: HoldConfig = field(default_factory=HoldConfig)            # staying past 24 hours (only with real Claude's decision)
    shorts: tuple = ()                                              # strategy numbers that may also sell short. Empty = every strategy as it always was
    ai_base_url: str = ""                                           # the address the real advisor is reached at ('' = the provider's own)
    # secrets are kept out of repr/eq so they can never leak through printing or comparison
    _key: str = field(default="", repr=False, compare=False)
    _secret: str = field(default="", repr=False, compare=False)
    _ai_token: str = field(default="", repr=False, compare=False)
    _ai_key: str = field(default="", repr=False, compare=False)
    _cc_token: str = field(default="", repr=False, compare=False)
    dash_user: str = "admin"                                        # the name the dashboard asks for, when a password is set
    _dash_password: str = field(default="", repr=False, compare=False)

    def dashboard_login(self) -> tuple[str, str] | None:
        """(name, password) the dashboard asks for, or None = it asks for nothing (fine on your own computer, not on a server).
        Only for the dashboard server. Never put the result in a log, UI or response."""
        return (self.dash_user, self._dash_password) if self._dash_password else None

    @property
    def ai_configured(self) -> bool:
        """Is there exactly one credential for the real advisor? (Both at once is a mistake nobody should have to guess about.)"""
        return bool(self._ai_token) != bool(self._ai_key)

    def ai_problem(self) -> str:
        """Why real mode cannot start ('' = it can). Names only, never a value."""
        if self.ai.provider == "claude_code":
            return "" if self._cc_token else (f"{CC_TOKEN_NAME} is not set (in .env.v2 or the environment). "
                                              "Make a token with `claude setup-token` on a computer where you are logged in to Claude")
        if self._ai_token and self._ai_key:
            return f"both {AI_TOKEN_NAME} and {AI_KEY_NAME} are set; set exactly one"
        if not (self._ai_token or self._ai_key):
            return f"neither {AI_TOKEN_NAME} nor {AI_KEY_NAME} is set (in .env.v2 or the environment)"
        return ""

    def claude_code_token(self) -> str:
        """Only for the advisor that starts the Claude Code program. Never put the result in a log, UI, record or response."""
        return self._cc_token

    def ai_credentials(self) -> dict:
        """Only for the real advisor's client. Never put the result in a log, UI, record or response."""
        return dict(auth_token=self._ai_token or None, api_key=self._ai_key or None, base_url=self.ai_base_url or None)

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
            ai=(ai := AIConfig.from_config({**(cfg.get("ai") or {}),
                                            **{k: v for k, v in (("provider", e("AI_PROVIDER").strip().lower()), ("mode", e("AI_MODE").strip().lower())) if v},
                                            **_true_or_false("execute", AI_EXECUTE_NAME, e("AI_EXECUTE"))})),
            hold=HoldConfig.from_config({**(cfg.get("hold") or {}), **_true_or_false("extension_enabled", HOLD_EXTENSION_NAME, e("HOLD_EXTENSION")),
                                         **_true_or_false("time_limit_enabled", TIME_LIMIT_NAME, e("TIME_LIMIT"))}),
            shorts=(shorts_from(e("SHORTS"), SHORTS_NAME) if e("SHORTS").strip()
                    else shorts_from((cfg.get("strategies") or {}).get("shorts", False), "config [strategies] shorts")),
            ai_base_url=check_ai_url(e("ANTHROPIC_BASE_URL", ai.base_url)),
            _ai_token=e("ANTHROPIC_AUTH_TOKEN"),
            _ai_key=e("ANTHROPIC_API_KEY"),
            _cc_token=e("CLAUDE_CODE_OAUTH_TOKEN"),
            _key=e("BINANCE_DEMO_API_KEY"),
            _secret=e("BINANCE_DEMO_API_SECRET"),
            dash_user=e("DASHBOARD_USER", "admin"),
            _dash_password=e("DASHBOARD_PASSWORD"),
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
