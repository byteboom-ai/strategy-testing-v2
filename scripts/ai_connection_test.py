"""ONE question to real Claude, without any trading. For a person, before the stage "real, records only" (docs/V2_DESIGN.md, section 14).

    python scripts/ai_connection_test.py            show what would be sent and the most it can cost. NOTHING is sent
    python scripts/ai_connection_test.py --send     ask you to type ASK CLAUDE, then send exactly ONE question
                                                    (without a keyboard: --send --confirm "ASK CLAUDE")

What it tells you: whether the credential in .env.v2 is accepted, whether the service accepts the question the way this bot builds it,
how many tokens it used, how long the answer took, what it cost, and whether the answer passes the same checks as every answer in the bot.

What it is not: it has no connection to Binance, no executor and no trade records. The trade in the question is an invented example, so
the answer says nothing about a real trade and nothing can be done with it. A real question from the running bot can be longer
(more candles, earlier decisions), so its tokens and cost can be higher than what is shown here.

It writes no file and changes no setting: `[ai] mode` in config/v2.toml stays as it is, the daily AI budget is not charged and
the bot's record of decisions is not written. The one question is paid for by the owner of the credential.
"""
import dataclasses
import json
import sys
import time
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.live import claude_advisor as ca  # noqa: E402
from src.live import decisions as dc  # noqa: E402
from src.live.settings import LiveSettings  # noqa: E402

PHRASE = "ASK CLAUDE"
TRIGGER = "EXAMPLE-1:T1"
ENTRY, PRICE, STOP, TICK, BREAKEVEN, HOURS = 45000.0, 45920.0, 44250.0, "0.1", 45054.1, 6.5


def example(cfg) -> dict:
    """An INVENTED trade, in the shape of a real question: a BTC long that is about 2% in profit after six and a half hours."""
    closes = [45010, 45080, 45150, 45120, 45260, 45390, 45350, 45480, 45610, 45720, 45850, 45900]
    candles = [dict(open_time=f"2026-12-22T{4 + i:02d}:00:00+00:00", open=c - 60, high=c + 45, low=c - 95, close=c, volume=round(310 + 17.5 * i, 1))
               for i, c in enumerate(closes)]
    return dict(
        trigger=TRIGGER, sent_at="2026-12-22T16:30:20+00:00",
        reasons=[dict(id="EXAMPLE-1:M2", type="milestone", level=0.02, text="profit reached +2% of the fill price")],
        picture=dict(
            position=dict(id="EXAMPLE-1", strategy="Trend following", coin="BTC", side="long", entry_price=ENTRY, quantity="0.0044", confirmed_stop=STOP,
                          entry_time="2026-12-22T10:00:05+00:00", hours_held=HOURS),
            observed=dict(price=PRICE, best_price=45960.0, largest_profit=0.0213, profit_now=0.0204, pullback_from_best=0.0009, distance_to_stop=0.0364),
            possible=dict(note="highs and lows of completed 1-minute candles; not fills", high=45975.0, low=44890.0),
            milestones=dict(reached=[0.01, 0.02], next=0.03),
            indicators=dict(ready=True, rsi=64.2, macd=118.4, macd_signal=96.7, adx=27.9, atr=512.3, atr_average=498.0, ema20=45410.0, ema50=45105.0,
                            roc=1.71, relative_volume=1.18),
            recent_candles=candles, label="INVENTED EXAMPLE for a connection test. This is not a real trade", rebuilt=False),
        estimate=dict(profit_before_costs_usd=4.05, estimated_costs_usd=0.24, profit_after_costs_usd=3.81, ai_cost_so_far_usd=0.0),
        rules=dict(min_hold_hours=4.0, exit_allowed_now=True, current_confirmed_stop=STOP, price_step=TICK, min_gap_from_price=cfg.min_stop_gap,
                   stop_must_clear_breakeven=bool(cfg.stop_must_clear_breakeven), breakeven_with_costs=BREAKEVEN, breakeven_unknown_because=None,
                   max_reason_chars=cfg.max_reason_chars, python_acts_on_accepted_decisions=False),
        hold=None, history=[])


def advisor_for(s, cfg):
    """The real advisor, built by the one function that may read the credential. ValueError (names only) when it cannot be built."""
    return ca.build(s, cfg)


def plan(s, cfg, request, say) -> None:
    kind = "NONE" if s.ai_problem() else "set"                             # (the value is read in one place only, when the advisor is built)
    say(f"Model: {cfg.model}   effort: {cfg.effort}   answer limit: {cfg.max_output_tokens} tokens   time limit: {cfg.timeout_seconds:g} seconds")
    if cfg.provider == "claude_code":
        say(f"Through: the Claude Code program, with a Claude subscription token   token: {kind}   answer held to the JSON format: {'yes' if cfg.structured_output else 'no'}")
    else:
        say(f"Address: {s.ai_base_url or cfg.base_url or ca.DEFAULT_URL}   credential in .env.v2: {kind}   answer held to the JSON format: {'yes' if cfg.structured_output else 'no'}")
    say(f"The question: {len(ca.SYSTEM) + len(ca.question(request)):,} characters (instructions and one invented BTC trade).")
    say(f"The most this one question can cost: about {ca.worst_case(cfg, request):.4f} USD "
        f"(at {cfg.price_in_per_mtok:g} USD per million tokens in and {cfg.price_out_per_mtok:g} out, from config/v2.toml).")
    if cfg.provider == "claude_code":
        say("A subscription is not billed per question: that figure is what the question counts as against the bot's daily budget.")


def judge(cfg, text: str, took: float) -> dict:
    """The answer, put through the bot's own checks against the invented trade."""
    now = time.time()
    v = dc.check(text, trigger=TRIGGER, direction=1, sent_at=now - took, now=now, trade_open=True, stop_at_request=STOP, stop_now=STOP, price_now=PRICE,
                 hours_held=HOURS, tick=Decimal(TICK), min_hold_hours=4.0, max_age=float(cfg.max_answer_age_seconds), min_gap=float(cfg.min_stop_gap),
                 max_reason=int(cfg.max_reason_chars), elapsed=took)
    if v["decision"] == dc.UPDATE:                                     # as advisor.py does: Claude gives a signal, the bot calculates the prices
        v.update(accepted=False, code="names_a_price", why="Claude gives a signal only (HOLD or EXIT); the bot calculates the prices itself")
    return v


HINTS = {
    "auth": "The service did not accept the credential. Check V2_ANTHROPIC_AUTH_TOKEN or V2_ANTHROPIC_API_KEY in .env.v2 (exactly one of them).",
    "bad_request": "The service did not accept the question as built. Try once with `structured_output = false` in [ai], and report this message.",
    "rate_limit": "The account's rate limit was reached. Nothing was charged. Try again later.",
    "server": "The service had a problem of its own. Try again later.",
    "network": "The service could not be reached from this machine (network, firewall, or the address above).",
    "truncated": "The answer did not fit into the answer limit (thinking and answer together). It was paid for. This is one of the things to measure.",
    "schema": "The service could not hold the answer to the JSON format this time. It was paid for. Asking again can work.",
    "empty": "The service sent no answer text. It was paid for.",
}


SUBSCRIPTION_HINTS = {
    "auth": "The subscription token was not accepted. Make a new one with `claude setup-token` and put it in V2_CLAUDE_CODE_OAUTH_TOKEN.",
    "rate_limit": "The usage limit or rate limit of the Claude subscription was reached. Try again later.",
    "bad_request": "The question was not accepted as built (the model name in [ai] may not be available to this subscription). Report this message.",
    "provider": "The Claude Code program did not give an answer. See the message above.",
}


def main(argv: list[str], ask=input, say=print) -> int:
    s = LiveSettings.from_env()
    cfg = dataclasses.replace(s.ai, mode=ca.NAME, execute=False)           # a copy in memory, for this one question; the file is not touched
    request = example(cfg)
    plan(s, cfg, request, say)
    if "--send" not in argv:
        say("NOTHING WAS SENT. To send this one question: python scripts/ai_connection_test.py --send")
        if s.ai_problem():
            say(f"It cannot be sent yet: {s.ai_problem()}.")
        return 0
    try:
        advisor = advisor_for(s, cfg)
    except Exception as e:  # noqa: BLE001   (the text names variables, never a value)
        say(f"STOPPED: {e}. Nothing was sent.")
        return 2
    if "--confirm" in argv:
        typed = argv[argv.index("--confirm") + 1] if argv.index("--confirm") + 1 < len(argv) else ""
    else:
        try:
            typed = ask(f"This sends ONE {'question through your Claude subscription' if cfg.provider == 'claude_code' else 'paid question'} "
                        f"to {cfg.model}. Type {PHRASE} to go on: ")
        except (EOFError, KeyboardInterrupt):
            typed = ""
    if typed.strip() != PHRASE:
        say("Not confirmed. Nothing was sent.")
        return 1
    if advisor.ignored:
        say("Left out, because they belong to other programs: " + ", ".join(advisor.ignored))
    try:
        out = advisor.ask(request)
    except TimeoutError as e:
        say(f"NO ANSWER: {e}. Whether it was charged is not known here; the provider's usage page shows it.")
        return 1
    except ca.AdvisorFailure as e:
        paid = getattr(e, "paid", None)
        say(f"FAILED ({e.kind}): {e}")
        say((SUBSCRIPTION_HINTS if cfg.provider == "claude_code" else {}).get(e.kind) or HINTS.get(e.kind, "See the message above."))
        if paid:
            say(f"Charged: {paid['tokens_in']:,} tokens in, {paid['tokens_out']:,} out, about {paid['cost']:.4f} USD, after {paid['latency']:.1f} seconds.")
        return 1
    say(f"ANSWERED by {out['model']} in {out['latency']:.1f} seconds (limit {cfg.timeout_seconds:g}); stop reason: {out['stop_reason'] or 'none'}.")
    say(f"Tokens: {out['tokens_in']:,} in, {out['tokens_out']:,} out (answer limit {cfg.max_output_tokens:,}; {100 * out['tokens_out'] / cfg.max_output_tokens:.0f}% used).")
    say(f"Cost: about {out['cost']:.4f} USD. At this size the daily budget of {cfg.daily_budget_usd:g} USD pays for about "
        f"{int(cfg.daily_budget_usd / out['cost']) if out['cost'] > 0 else 0} such questions.")
    if out["status"] == "refusal":
        say("The model declined to answer. It was paid for. In the bot this is recorded and the stop-loss stays as it is.")
        return 1
    v = judge(cfg, out["text"], float(out["latency"]))
    try:
        shown = json.dumps(json.loads(out["text"]))[:400]
    except Exception:  # noqa: BLE001
        shown = out["text"][:400]
    say("The answer: " + shown)
    if v["accepted"]:
        say(f"The bot's checks ACCEPT it: {v['decision']}" + (f" at {v['stop_price']}" if v.get("stop_price") is not None else "") + ".")
    else:
        say(f"The bot's checks REJECT it ({v['code']}): {v['why']}. In the bot the stop-loss would stay as it is.")
    say("This was an invented trade. Nothing was traded, nothing was recorded, and no setting was changed.")
    return 0 if v["accepted"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
