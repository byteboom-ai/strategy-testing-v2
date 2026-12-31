"""Settings, from environment variables or from the git-ignored file trade_monitor/.env (a real environment variable wins).

  DISCORD_WEBHOOK_URL            the secret. Never in code, never in a log. Without it everything is collected and the reports wait
  TRADE_MONITOR_STATE_DIR        Version 2's state folder (default: V2_STATE_DIR, else state_v2). Only read
  TRADE_MONITOR_DATA_DIR         this monitor's own folder (default: trade_monitor/data)
  TRADE_MONITOR_REPORT           whose trades are reported: PAPER, DEMO, LIVE, separated by commas (default: DEMO,LIVE)
  TRADE_MONITOR_POLL_SECONDS     how often the records are looked at (default 10)
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
ENVIRONMENTS = ("PAPER", "DEMO", "LIVE")
LABEL = {"PAPER": "PAPER", "DEMO": "BINANCE DEMO", "LIVE": "LIVE"}
NAMES = ("DISCORD_WEBHOOK_URL", "TRADE_MONITOR_STATE_DIR", "TRADE_MONITOR_DATA_DIR", "TRADE_MONITOR_REPORT", "TRADE_MONITOR_POLL_SECONDS", "V2_STATE_DIR")
_WEBHOOK = re.compile(r"https://((?:ptb\.|canary\.)?discord(?:app)?\.com)(/api(?:/v\d{1,2})?/webhooks/\d{5,25}/[A-Za-z0-9_-]{20,200})/?")


class BadSetting(ValueError):
    """A setting that cannot be used. The text never contains the webhook."""


@dataclass(frozen=True)
class Webhook:
    host: str
    path: str = field(repr=False)                        # holds the secret token: never printed

    @classmethod
    def parse(cls, url: str) -> "Webhook":
        m = _WEBHOOK.fullmatch(url.strip())
        if m is None:
            raise BadSetting("DISCORD_WEBHOOK_URL is not a Discord webhook address (https://discord.com/api/webhooks/<number>/<token>)")
        return cls(m.group(1), m.group(2))


@dataclass(frozen=True)
class Config:
    state_dir: Path
    data_dir: Path
    report: frozenset = frozenset({"DEMO", "LIVE"})
    poll_seconds: float = 10.0
    webhook: Webhook | None = None
    webhook_problem: str = ""


def _from_file(path: Path) -> dict:
    out = {}
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return out
    for line in lines:
        name, sep, value = line.strip().partition("=")
        name = name.strip()
        if sep and name in NAMES and not line.lstrip().startswith("#"):
            value = value.strip()
            out[name] = value[1:-1] if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'" else value
    return out


def load(env=None, env_file: Path | None = None) -> Config:
    have = _from_file(HERE / ".env" if env_file is None else env_file)
    have.update({k: v for k in NAMES if (v := (os.environ if env is None else env).get(k, "").strip())})
    state = (ROOT / (have.get("TRADE_MONITOR_STATE_DIR") or have.get("V2_STATE_DIR") or "state_v2")).resolve()
    data = (ROOT / (have.get("TRADE_MONITOR_DATA_DIR") or HERE / "data")).resolve()
    if data.is_relative_to(state) or state.is_relative_to(data):
        raise BadSetting("TRADE_MONITOR_DATA_DIR must be a folder of its own, not inside Version 2's state folder and not around it")
    report = frozenset(x.strip().upper() for x in (have.get("TRADE_MONITOR_REPORT") or "DEMO,LIVE").split(",") if x.strip())
    if not report or not report <= set(ENVIRONMENTS):
        raise BadSetting(f"TRADE_MONITOR_REPORT may only name {', '.join(ENVIRONMENTS)}")
    try:
        poll = float(have.get("TRADE_MONITOR_POLL_SECONDS") or 10)
    except ValueError:
        poll = 0.0
    if not 2 <= poll <= 300:
        raise BadSetting("TRADE_MONITOR_POLL_SECONDS must be a number from 2 to 300")
    hook, problem = None, "DISCORD_WEBHOOK_URL is not set"
    if have.get("DISCORD_WEBHOOK_URL"):
        try:
            hook, problem = Webhook.parse(have["DISCORD_WEBHOOK_URL"]), ""
        except BadSetting as e:
            problem = str(e)
    return Config(state, data, report, poll, hook, problem)
