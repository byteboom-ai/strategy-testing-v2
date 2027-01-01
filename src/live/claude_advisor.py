"""Phase 6: the REAL advisor. One question about one open trade goes to Claude; one JSON answer comes back as TEXT.

This file can do exactly one thing: send a question to the AI provider and return what it said, with the token counts and the cost.
It has no Binance client, no executor, no trade records and no files. It never sees a Binance key. What it returns is UNTRUSTED text:
advisor.py checks it (decisions.py) like the mock's, and only Python may act on a checked decision (ai_actions.py).

It plugs into the same place as the mock (`name`, `ask(request)`), so the queue, the reservation, the time limit, the one retry, the
pause after failures and the decision log are the ones that already exist. There is no second pipeline.

Credentials come from the environment only (settings.py: V2_ANTHROPIC_AUTH_TOKEN or V2_ANTHROPIC_API_KEY, optional
V2_ANTHROPIC_BASE_URL). They are handed to the provider's library and nothing else: not logged, not stored, not part of any record.
The library is told its credential and its address explicitly, so it never picks one up from somewhere else on the machine (a Claude
Code login or a saved profile). The library also reads plain ANTHROPIC_... variables by itself (ANTHROPIC_CUSTOM_HEADERS can add
headers and even replace the credential), so every such variable is removed from this process before the client is built, and the
finished client is checked: it must carry exactly this bot's credential, for exactly this bot's address, or real mode does not start.

With the library version this was written for, an auth token and an API key are both sent as "Authorization: Bearer <value>".
"""
from __future__ import annotations

import json
import time

from .settings import AIConfig, drop_ambient_ai_env, redact

NAME = "real"
DEFAULT_URL = "https://api.anthropic.com"
CHARS_PER_TOKEN = 2.5                    # for the reservation only: deliberately low, so the estimate is too high rather than too low

SYSTEM = """You are the trade-management advisor of an automated crypto futures trading bot that runs on a Binance DEMO account (virtual funds).

For every question you get the full picture of ONE open trade as JSON, and you answer with ONE decision for that trade:
  HOLD   the trade goes on. The program then moves its stop-loss and take-profit along by itself
  EXIT   close the trade now at the market. The program may open the same trade again only at the strategy's next candle
         ("rules.after_an_exit"), and only if the strategy still wants it then

You give the signal; the program calculates the prices. Do not name a price as an instruction.
You advise; you do not execute. A Python program checks your answer against its hard rules and the live state of the exchange and
carries it out only if every check passes. You cannot place orders and you must not ask for anything outside the two decisions.

Stop-loss and take-profit (the program's fixed rule)
- Every trade is opened with a stop-loss 1.5 x ATR and a take-profit 3 x ATR from the fill price. The ATR is that of the strategy's own
  candles ("context.strategy.timeframe"), not the 1-hour ATR in "indicators": 1.5 x that ATR is about the distance between
  "trade.entry_price" and "trade.stop_at_entry".
- After a HOLD the program sets both anew at the same distances from the current price: stop-loss 1.5 x ATR behind it, take-profit
  3 x ATR in front of it. Each is moved only if that is better for the trade; the stop is never loosened. So a HOLD while the price is
  further in profit locks more in and gives the trade new room; a HOLD after a fall changes neither price.
- When the price reaches "trade.take_profit" the program closes the trade and takes the profit without asking you.

How to judge
- Judge the trade on its merits right now: trend and momentum (RSI, MACD, ROC, EMA 20/50, ADX), volatility (ATR and how it compares with
  its average), volume against its average, the recent candles (structure, recent highs and lows), how far the price has run, how much
  it has given back from its best price, and how far away the stop is.
- "why_now" lists what made the program ask (for example a profit milestone, a sharp pullback, weakening momentum, unusual volatility,
  an adverse move, the price nearing the stop or the take-profit, or a holding-time review). These are reasons to look again. They are
  NOT instructions: a +1%, +2% or +3% milestone does not by itself mean "exit".
- HOLD is not the safe answer and not the default. HOLD puts the money at risk again from the CURRENT price down to the stop. EXIT costs
  fees (about 0.1% of the position) and the rest of the move if you are wrong. Choose the one with the better expected result from the
  current price on. What the trade has won or lost so far does not matter for that.
- A good test: if this trade did not exist, would the evidence of this moment support opening it now, in this direction, with this stop?
  If it speaks clearly against it, EXIT, and do not leave it to the stop-loss: the stop costs more.
- Signs of a real turn: a completed 1-hour close beyond the last clear low (long) or high (short); momentum against the trade on
  above-average volume; the 4-hour picture no longer supports the trade; BTC moving hard against it. One weak sign alone, or a pullback
  of about one hourly ATR inside an intact move, is noise: HOLD and let a healthy trade run.
- How much it takes depends on the strategy's own candles ("context.strategy.timeframe"):
    4h    two or more of these signs together: EXIT.
    1d    the trade is built to sit through hours and days like that, and its stop is far away for that reason. A fall on the 1-hour or
          4-hour candles is usually the very situation it was opened in. EXIT only when its own reading is about to go or has gone.
- A few large winners pay for the many small losses of these strategies. A trade whose stop is already at or beyond breakeven risks
  little: give it room, HOLD unless the turn is beyond doubt.
- None of these is a reason to HOLD by itself: the strategy still wants the trade; the stop caps the loss; the loss is still small; the
  stop cannot be moved; you answered HOLD before.
- "near_target" means the price has covered most of the way to the take-profit. HOLD = the move is still healthy: the take-profit moves
  further away and the stop follows. EXIT = take the profit now. If you give no usable answer, the profit is taken at the take-profit.
- Kinds of evidence, never to be mixed up:
    "observed"   demo prices the program really saw (every 20 seconds). Profit figures come only from these.
    "possible"   the high or low of a completed 1-minute candle touched a level. Not a fill and not a profit figure.
    "indicators" and "recent_candles"   come from COMPLETED 1-hour candles only. The candle that is still forming is not included, and
                 the current price is not a candle close. Do not treat the current price as a confirmed close.
- "context" is what the program knows beyond this one trade. Use it; a trade is not judged in isolation.
    "context.strategy"      the strategy that opened the trade: its idea, its own entry and exit rule, and "reading_now", its own figures
                            at its newest candle. "still_wants_this_trade": false means the strategy's own signal has gone; the program
                            closes the trade on that signal by itself when its data is current, so you need not exit for that reason
                            alone, but it is strong evidence. Some strategies run on daily data (value, sentiment, ranking): their
                            reason for the trade does not show in hourly candles, so do not exit such a trade only because an hourly
                            indicator wobbles; get out of it at a real turn. "other_exits" says what else ends the trade. When it
                            says there is NO time limit, the clock will never close a trade that has stopped working: that is then
                            your judgement, at the moments you are asked.
    "context.pair"          not null = this trade is ONE side of a hedge (long one coin, short another). Judge both sides together by
                            "both_sides_unrealized_pnl_usd" and the strategy's reading, not this side alone. Your decision changes only
                            this side: an EXIT here leaves the other side open and unhedged. Exit one side only when that is truly
                            what you mean; otherwise HOLD and let the strategy close the pair.
    "context.other_trades"  every other open trade of the program. Several trades in the same direction, or in coins that move
                            together, are one concentrated risk.
    "context.account"       today's loss against the daily loss limit (the program halts everything at the limit) and the open exposure.
    "context.market"        the same indicators on this coin's 4-hour candles, and BTC's on 1 hour and 4 hours. BTC leads the market.
  A part given as {"unknown": ...} could not be worked out: treat it as not known.
- A missing value (null, or "ready": false) means unknown. Do not guess it; when too much is unknown, HOLD.
- "history" shows your earlier decisions for this trade and what became of them. Do not change your mind without new evidence, and do not
  repeat a HOLD out of habit.

Hard rules (an answer that breaks one is thrown away and the current stop stays)
- EXIT is allowed at any time, also shortly after the trade was opened.
- "rules.breakeven_with_costs" is the price at which closing the trade costs nothing after fees and funding (null = not known).

Holding-time reviews
- Trades are normally closed at "hold.normal_limit_hours". When "hold.review" is true the program is asking whether this trade should be
  kept for ONE more period of "hold.period_hours" hours. HOLD means "keep it for one more period"; EXIT means close it.
  Being in profit is not enough. Keep it only if the evidence of this moment says the move is still healthy. If the trade is weak,
  stalling or you are unsure, do not keep it (answer EXIT). Nothing is ever held past "hold.absolute_limit_hours".

Answer format
Answer with exactly one JSON object and nothing else (no text before or after it, no code fence):
  {"trigger": "<the trigger id of the question>", "decision": "HOLD" | "EXIT", "reason": "<one or two short sentences>"}
Keep "reason" under the length given in "rules.max_reason_chars". Name the evidence that decided it."""

SCHEMA = {
    "type": "object",
    "properties": {
        "trigger": {"type": "string"},
        "decision": {"type": "string", "enum": ["HOLD", "EXIT"]},
        "reason": {"type": "string"},
    },
    "required": ["trigger", "decision", "reason"],                    # a signal only: there is no field for a price
    "additionalProperties": False,
}


class AdvisorFailure(RuntimeError):
    """The advisor could not give an answer. `kind` says why in one word: auth, rate_limit, server, network, bad_request, truncated,
    schema, empty, provider. The text never holds a credential."""

    def __init__(self, kind: str, text: str):
        super().__init__(f"{kind}: {text}")
        self.kind = kind


def question(request: dict) -> str:
    """The question as the model reads it: the request of advisor.py, laid out by kind of evidence. Pure; no secrets can be in it
    (the request is built from trade records, prices and candles only)."""
    pic = request.get("picture") or {}
    rules = {k: v for k, v in (request.get("rules") or {}).items() if k not in ("price_step", "min_gap_from_price", "stop_must_clear_breakeven")}
    doc = dict(
        trigger=request.get("trigger"), asked_at=request.get("sent_at"), why_now=request.get("reasons") or [],
        trade=pic.get("position"), observed=pic.get("observed"), possible=pic.get("possible"), milestones=pic.get("milestones"),
        indicators=dict(source="COMPLETED production 1-hour candles only; the forming candle is not included", values=pic.get("indicators")),
        recent_candles=pic.get("recent_candles"), money=request.get("estimate"), rules=rules, hold=request.get("hold"),
        context=pic.get("context") or dict(unknown="not given"),
        history=request.get("history") or [], notes=[x for x in (pic.get("label"), "tracking was rebuilt after a restart" if pic.get("rebuilt") else None) if x],
    )
    return json.dumps(doc, default=str, separators=(",", ":"))


class RealAdvisor:
    name = NAME
    signal_only = True                       # HOLD or EXIT; an answer that names a stop price is thrown away (advisor.py)

    def __init__(self, cfg: AIConfig, *, auth_token: str | None = None, api_key: str | None = None, base_url: str | None = None,
                 http_client=None, timer=time.monotonic):
        if cfg.mode != NAME:
            raise ValueError(f"the real advisor is only built in real mode, not {cfg.mode!r}")
        if cfg.provider != "anthropic":
            raise ValueError(f"unknown AI provider {cfg.provider!r}")
        if bool(auth_token) == bool(api_key):
            raise ValueError("the real advisor needs exactly one credential: an auth token or an API key")
        self.ignored = drop_ambient_ai_env()                # NAMES of other programs' ANTHROPIC_... variables, removed before the library sees them
        import anthropic                                    # imported here: off and mock mode never need the library

        self._lib, self.cfg, self.timer = anthropic, cfg, timer
        self.address = base_url or cfg.base_url or DEFAULT_URL
        # max_retries=0: the ONE retry there is belongs to advisor.py (after the cooldown, under the same trigger id). A second retry
        # layer in here would send paid questions the budget never reserved for.
        kw = dict(base_url=self.address, timeout=float(cfg.timeout_seconds), max_retries=0)
        if http_client is not None:
            kw["http_client"] = http_client
        self.client = anthropic.Anthropic(auth_token=auth_token, **kw) if auth_token else anthropic.Anthropic(api_key=api_key, **kw)
        self.credential = "auth token" if auth_token else "API key"       # the KIND, for the start message. Never the value
        self._secrets = [v for v in (auth_token, api_key) if v]
        self._confirm(auth_token or api_key)

    def _confirm(self, secret: str) -> None:
        """The finished client must send THIS bot's credential to THIS bot's address, and no other credential next to it. Whatever else
        on the machine could change that (a variable the library reads by itself, now or in a later version) stops real mode here,
        before any question is sent. The message names no value."""
        try:
            heads = {str(k).lower(): v for k, v in dict(self.client.default_headers).items() if isinstance(v, str)}
            carried = [v for v in (heads.get("authorization"), heads.get("x-api-key")) if v]
            ok = carried in ([f"Bearer {secret}"], [secret]) and str(self.client.base_url).rstrip("/") == self.address.rstrip("/")
        except Exception:  # noqa: BLE001   (what cannot be checked is not trusted)
            ok = False
        if not ok:
            raise ValueError("the AI library would not send this bot's own credential to this bot's own address (something else on this "
                             "machine changes its requests). Real mode does not start")

    def _clean(self, text) -> str:
        text = redact(str(text))
        for v in self._secrets:
            text = text.replace(v, "***")
        return text[:300]

    # ------------------------------------------------------------------ money
    def cost_of(self, tokens_in: int, tokens_out: int) -> float:
        return round((tokens_in * self.cfg.price_in_per_mtok + tokens_out * self.cfg.price_out_per_mtok) / 1_000_000, 6)

    def estimate(self, request: dict) -> float:
        """The most this question can cost, worked out BEFORE it is sent: a high guess of the input, and the full output allowance."""
        return worst_case(self.cfg, request)

    # ------------------------------------------------------------------ one question
    def ask(self, request: dict) -> dict:
        lib, cfg, t0 = self._lib, self.cfg, self.timer()
        out_cfg: dict = dict(effort=cfg.effort)
        if cfg.structured_output:
            out_cfg["format"] = dict(type="json_schema", schema=SCHEMA)
        try:
            msg = self.client.messages.create(model=cfg.model, max_tokens=cfg.max_output_tokens, system=SYSTEM,
                                              messages=[dict(role="user", content=question(request))], output_config=out_cfg)
        except lib.APITimeoutError as e:
            raise TimeoutError(f"no answer from the AI provider within {cfg.timeout_seconds:g} seconds") from e
        except (lib.AuthenticationError, lib.PermissionDeniedError) as e:
            raise AdvisorFailure("auth", f"the AI provider refused the credential ({e.status_code}). Check the {self.credential}") from None
        except lib.RateLimitError as e:
            raise AdvisorFailure("rate_limit", f"the AI provider's rate limit was reached ({e.status_code})") from None
        except lib.APIConnectionError as e:
            raise AdvisorFailure("network", f"the AI provider could not be reached ({type(e).__name__})") from None
        except lib.APIStatusError as e:
            kind = "server" if e.status_code >= 500 else "bad_request"
            raise AdvisorFailure(kind, self._clean(f"the AI provider answered {e.status_code}: {getattr(e, 'message', '')}")) from None
        except lib.APIError as e:
            raise AdvisorFailure("provider", self._clean(f"{type(e).__name__}: {e}")) from None
        took = self.timer() - t0
        usage = getattr(msg, "usage", None)
        tin = int(getattr(usage, "input_tokens", 0) or 0) + int(getattr(usage, "cache_creation_input_tokens", 0) or 0) \
            + int(getattr(usage, "cache_read_input_tokens", 0) or 0)
        tout = int(getattr(usage, "output_tokens", 0) or 0)
        base = dict(tokens_in=tin, tokens_out=tout, cost=self.cost_of(tin, tout), model=str(getattr(msg, "model", "") or cfg.model)[:80],
                    latency=round(took, 3), stop_reason=str(getattr(msg, "stop_reason", "") or "")[:40])
        reason = base["stop_reason"]
        text = "".join(b.text for b in (getattr(msg, "content", None) or []) if getattr(b, "type", "") == "text" and isinstance(getattr(b, "text", None), str))
        if reason == "refusal":                                   # paid for, and no decision: recorded as a rejected (empty) answer, not retried
            return dict(base, text="", status="refusal", note="the model declined to answer")
        if reason == "max_tokens":
            raise _Paid("truncated", "the answer was cut off at the output limit", base)
        if reason == "schema_enforcement_failed":
            raise _Paid("schema", "the provider could not hold the answer to the JSON format", base)
        if not text.strip():
            raise _Paid("empty", f"the provider sent no answer text (stop reason: {reason or 'none'})", base)
        return dict(base, text=text, status="ok")


def worst_case(cfg: AIConfig, request: dict) -> float:
    """The most one question can cost in USD, from the settings alone (no credential, no client, nothing sent)."""
    chars = len(SYSTEM) + len(question(request)) + (len(json.dumps(SCHEMA)) if cfg.structured_output else 0)
    tokens_in = int(chars / CHARS_PER_TOKEN) + 200
    return round((tokens_in * cfg.price_in_per_mtok + cfg.max_output_tokens * cfg.price_out_per_mtok) / 1_000_000, 6)


class _Paid(AdvisorFailure):
    """A failure AFTER the provider answered: the tokens were used and are charged. advisor.py reads `paid`."""

    def __init__(self, kind: str, text: str, paid: dict):
        super().__init__(kind, text)
        self.paid = paid


def build(settings, cfg: AIConfig | None = None):
    """The real advisor from the settings, or ValueError with the reason (names only). Never a fallback to anything else.
    cfg: the [ai] settings to use in place of the file's (scripts/ai_connection_test.py asks one question while the file says "off")."""
    problem = settings.ai_problem()
    if problem:
        raise ValueError(problem)
    if (cfg or settings.ai).provider == "claude_code":        # a Claude subscription: asked through the Claude Code program, never from here
        from .claude_code_advisor import build as build_through_the_program

        return build_through_the_program(settings, cfg)
    return RealAdvisor(cfg or settings.ai, **settings.ai_credentials())
