"""The real advisor, reached through the Claude Code program ([ai] provider = "claude_code").

Why this exists: a Claude subscription can be used by a script only through the Claude Code program itself (`claude setup-token` makes
a token for exactly that use). The subscription token is never sent to the AI provider by this bot's own code. This file starts the
unmodified `claude` program for ONE question and reads the ONE answer it prints.

What the program is allowed to do: answer, and nothing else. It gets no tools at all (it cannot read a file, run a command or open an
address), nobody's settings, plugins or MCP servers, and no saved session. It runs in an empty folder of its own with a home folder of
its own, and it is given a short list of ordinary environment variables plus the subscription token: it never sees a Binance key, the
bot's folder or the bot's records. What it prints is UNTRUSTED text, checked by decisions.py like every other answer.

It plugs into the same place as the other advisors (`name`, `ask(request)`, `estimate(request)`), so the queue, the reservation, the
time limit, the one retry, the pause after failures and the decision log are the ones that already exist.

Money: a subscription is not billed per question. The program still reports what the question would have cost at API prices. That
figure is recorded as the cost, so the daily budget also limits how much of the subscription the bot uses.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time

from .claude_advisor import SCHEMA, SYSTEM, AdvisorFailure, _Paid, question, worst_case
from .settings import AIConfig, redact

NAME = "real"
PROVIDER = "claude_code"
PROGRAM = "claude"
TOKEN_VARIABLE = "CLAUDE_CODE_OAUTH_TOKEN"            # the one name the program reads a subscription token from
# Everything the program is told, apart from the instructions, the model and the answer format. "--tools" with an empty value = no tools.
FLAGS = ("-p", "--output-format", "json", "--tools", "", "--strict-mcp-config", "--setting-sources", "", "--no-session-persistence",
         "--disable-slash-commands", "--permission-mode", "dontAsk")
# What the program inherits from the bot's environment: what any program needs to start and reach the network. No V2_... name is here.
PASS_ON = ("PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL", "TZ",
           "SSL_CERT_FILE", "SSL_CERT_DIR", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY")
QUIET = dict(DISABLE_AUTOUPDATER="1", DISABLE_TELEMETRY="1", DISABLE_ERROR_REPORTING="1", CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
             CLAUDE_CODE_DISABLE_AUTO_MEMORY="1", CLAUDE_CODE_DISABLE_BACKGROUND_TASKS="1")


def environment(token: str, home: str, max_output_tokens: int, source=None) -> dict:
    """The whole environment of the program: the short list above, a home of its own, the quiet switches and the token."""
    source = os.environ if source is None else source
    env = {k: v for k in PASS_ON if (v := source.get(k))}
    env.update(QUIET)
    env.update(HOME=home, USERPROFILE=home, APPDATA=home, LOCALAPPDATA=home, XDG_CONFIG_HOME=home, CLAUDE_CONFIG_DIR=os.path.join(home, "config"),
               CLAUDE_CODE_MAX_OUTPUT_TOKENS=str(int(max_output_tokens)))
    env[TOKEN_VARIABLE] = token
    return env


def result_of(printed: str) -> dict | None:
    """The program's one result object, or None when it printed none."""
    for line in reversed((printed or "").strip().splitlines()):
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("type") == "result":
            return data
    return None


def kind_of(data: dict) -> str:
    """One word for why the program could not answer, from what it reported."""
    status, etype, low = data.get("api_error_status"), str(data.get("api_error_type") or ""), str(data.get("result") or "").lower()
    if status in (401, 403) or "authentication" in etype or "permission" in etype:
        return "auth"
    if status == 429 or "rate_limit" in etype or "usage limit" in low or "rate limit" in low:
        return "rate_limit"
    if (isinstance(status, int) and status >= 500) or "overloaded" in etype:
        return "server"
    if status == 400 or "invalid_request" in etype:
        return "bad_request"
    if any(w in low for w in ("connection", "network", "enotfound", "econnre", "timed out", "fetch failed")):
        return "network"
    return "provider"


class ClaudeCodeAdvisor:
    name = NAME
    signal_only = True                       # as RealAdvisor: HOLD or EXIT, never a price

    def __init__(self, cfg: AIConfig, *, token: str, program: str | None = None, run=subprocess.run, timer=time.monotonic, home: str | None = None):
        if cfg.mode != NAME:
            raise ValueError(f"the real advisor is only built in real mode, not {cfg.mode!r}")
        if cfg.provider != PROVIDER:
            raise ValueError(f"this advisor is for provider {PROVIDER!r}, not {cfg.provider!r}")
        if not token:
            raise ValueError("the Claude Code advisor needs the subscription token")
        self.program = program or shutil.which(PROGRAM)
        if not self.program:
            raise ValueError("the Claude Code program (`claude`) is not installed on this machine, or not on its PATH")
        self.cfg, self.timer, self._run, self._token = cfg, timer, run, token
        self._home = home or tempfile.mkdtemp(prefix="v2-claude-")          # its own home: nobody's settings, login or history
        self._work = os.path.join(self._home, "empty")                      # its own empty folder: nothing of the bot is in reach
        os.makedirs(self._work, exist_ok=True)
        self._env = environment(token, self._home, cfg.max_output_tokens)
        self.credential, self.address, self.ignored = "Claude subscription token", f"the Claude Code program ({self.program})", []

    def _clean(self, text) -> str:
        return redact(str(text)).replace(self._token, "***")[:300]

    def command(self) -> list[str]:
        cfg = self.cfg
        cmd = [self.program, *FLAGS, "--system-prompt", SYSTEM, "--model", cfg.model, "--effort", cfg.effort]
        if cfg.structured_output:
            cmd += ["--json-schema", json.dumps(SCHEMA, separators=(",", ":"))]
        return cmd

    # ------------------------------------------------------------------ money
    def cost_of(self, tokens_in: int, tokens_out: int) -> float:
        return round((tokens_in * self.cfg.price_in_per_mtok + tokens_out * self.cfg.price_out_per_mtok) / 1_000_000, 6)

    def estimate(self, request: dict) -> float:
        """The most this question is counted as, worked out BEFORE it is asked (API prices; see "Money" at the top)."""
        return worst_case(self.cfg, request)

    # ------------------------------------------------------------------ one question
    def ask(self, request: dict) -> dict:
        cfg, t0 = self.cfg, self.timer()
        try:
            done = self._run(self.command(), input=question(request), capture_output=True, text=True, encoding="utf-8", errors="replace",
                             env=self._env, cwd=self._work, timeout=float(cfg.timeout_seconds))
        except subprocess.TimeoutExpired:
            raise TimeoutError(f"no answer from the Claude Code program within {cfg.timeout_seconds:g} seconds") from None
        except OSError as e:
            raise AdvisorFailure("provider", f"the Claude Code program could not be started ({type(e).__name__})") from None
        took = self.timer() - t0
        data = result_of(done.stdout)
        if data is None:
            tail = (done.stderr or done.stdout or "").strip()[-200:]
            raise AdvisorFailure("provider", self._clean(f"the Claude Code program ended with code {done.returncode} and printed no result: {tail}"))
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}

        def count(name):
            v = usage.get(name)
            return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else 0

        tin, tout = count("input_tokens") + count("cache_creation_input_tokens") + count("cache_read_input_tokens"), count("output_tokens")
        said = data.get("total_cost_usd")
        cost = round(float(said), 6) if isinstance(said, (int, float)) and not isinstance(said, bool) and said > 0 else self.cost_of(tin, tout)
        models = data.get("modelUsage") if isinstance(data.get("modelUsage"), dict) else {}
        model = max(models, key=lambda m: (models[m] or {}).get("outputTokens", 0) if isinstance(models[m], dict) else 0) if models else cfg.model
        base = dict(tokens_in=tin, tokens_out=tout, cost=cost, model=str(model)[:80], latency=round(took, 3),
                    stop_reason=str(data.get("stop_reason") or "")[:40])
        if data.get("is_error"):
            kind = kind_of(data)
            text = self._clean(f"the Claude Code program reported: {data.get('result') or data.get('subtype') or 'an error'}")
            if kind == "auth":
                text = self._clean(f"the Claude subscription token was refused ({data.get('api_error_status') or 'no status'}). "
                                   "Make a new one with `claude setup-token`")
            if tin or tout:                                         # the question reached the model before it failed: it counts
                raise _Paid(kind, text, base)
            raise AdvisorFailure(kind, text)
        reason, structured, plain = base["stop_reason"], data.get("structured_output"), data.get("result")
        text = json.dumps(structured) if isinstance(structured, dict) else (plain if isinstance(plain, str) else "")
        if reason == "refusal":                                     # used, and no decision: recorded as a rejected (empty) answer, not retried
            return dict(base, text="", status="refusal", note="the model declined to answer")
        if reason == "max_tokens":
            raise _Paid("truncated", "the answer was cut off at the output limit", base)
        if not text.strip():
            raise _Paid("empty", f"the Claude Code program printed no answer text (stop reason: {reason or 'none'})", base)
        return dict(base, text=text, status="ok")


def build(settings, cfg: AIConfig | None = None) -> ClaudeCodeAdvisor:
    """The advisor from the settings, or ValueError with the reason (names only). Never a fallback to anything else."""
    problem = settings.ai_problem()
    if problem:
        raise ValueError(problem)
    return ClaudeCodeAdvisor(cfg or settings.ai, token=settings.claude_code_token())
