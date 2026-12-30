"""What did the AI advisor really use? A READ-ONLY measurement from the decisions log (state_v2/decisions.jsonl).

It answers, with the numbers the bot recorded for every question it sent to the real advisor: how many tokens went in and out, how
long the answers took, what they cost, how close the daily budget and the per-trade question limits came, and what went wrong.
It is the step BEFORE any limit or the budget is raised: this module changes no setting, sends no question and writes no file.
It opens the log for reading only (a damaged line is counted and skipped, never moved or repaired here).

Real figures exist only after the bot has run with [ai] mode = "real" (execute = false is enough: "real, records only"). That stage
needs its own approval. With mode "off" or "mock" there is nothing real to measure, and the report says so instead of guessing.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

from .settings import AIConfig
from .tracking import DECISION_FILE

MIN_CALLS, MIN_DAYS, MIN_TRADES = 30, 2, 3        # fewer real answers, days or trades than this: "not enough to judge"
NEAR = 0.8                                        # "close to a limit" = at or above 80% of it


def read(path: Path) -> tuple[list[dict], int]:
    """(the decision records in the file, the number of lines that could not be read). Reading only; a missing file is ([], 0)."""
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return [], 0
    out, bad = [], 0
    for line in raw.split(b"\n"):
        if not line.strip():
            continue
        try:
            rec = json.loads(line.decode("utf-8"))
            if not isinstance(rec, dict):
                raise ValueError
        except (ValueError, UnicodeDecodeError):
            bad += 1
            continue
        if rec.get("kind") == "decision":
            out.append(rec)
    return out, bad


def _num(v) -> float:
    try:
        f = float(v)
        return f if math.isfinite(f) else 0.0
    except (TypeError, ValueError):
        return 0.0


def spread(values) -> dict:
    """Middle, 95th percentile (nearest rank) and largest of a list of numbers."""
    v = sorted(_num(x) for x in values)
    if not v:
        return dict(n=0, total=0.0, median=0.0, p95=0.0, max=0.0)
    mid = v[len(v) // 2] if len(v) % 2 else (v[len(v) // 2 - 1] + v[len(v) // 2]) / 2
    return dict(n=len(v), total=float(sum(v)), median=float(mid), p95=float(v[max(math.ceil(0.95 * len(v)) - 1, 0)]), max=float(v[-1]))


def answered(rec: dict) -> bool:
    """Did this question reach the provider and come back with a bill (tokens were used)?"""
    return _num(rec.get("tokens_in")) > 0 or _num(rec.get("tokens_out")) > 0


def sent(rec: dict) -> bool:
    """Was this question sent at all? (Not: held back beforehand for the budget or a question limit.) A question whose answer never came
    (time limit passed, or the program ended first) was sent too."""
    return answered(rec) or rec.get("latency") is not None or rec.get("status") not in (None, "") or rec.get("code") in ("timeout", "interrupted")


def measure(records: list[dict], cfg: AIConfig) -> dict:
    """Every figure of the report, from the records alone."""
    real = [r for r in records if r.get("mode") == "real"]
    asked = [r for r in real if sent(r)]
    paid = [r for r in asked if answered(r)]
    days: dict[str, dict] = {}
    for r in real:
        d = days.setdefault(str(r.get("time") or "")[:10], dict(questions=0, cost=0.0, refused_for_budget=0, tokens_in=0, tokens_out=0))
        d["cost"] += _num(r["charged"] if r.get("charged") is not None else r.get("cost"))       # what the budget counted, also for a lost answer
        if sent(r):
            d["questions"] += 1
            d["tokens_in"] += int(_num(r.get("tokens_in")))
            d["tokens_out"] += int(_num(r.get("tokens_out")))
        if r.get("code") == "budget":
            d["refused_for_budget"] += 1
    per_trade_day: dict[tuple, int] = {}
    for r in asked:
        k = (str(r.get("trade")), str(r.get("time") or "")[:10])
        per_trade_day[k] = per_trade_day.get(k, 0) + 1
    outcomes: dict[str, int] = {}
    for r in real:
        k = str(r.get("outcome") or "?") + (f" ({r['code']})" if r.get("code") else "")
        outcomes[k] = outcomes.get(k, 0) + 1
    status: dict[str, int] = {}
    for r in asked:
        status[str(r.get("status") or "?")] = status.get(str(r.get("status") or "?"), 0) + 1
    repriced = [(r, round((_num(r.get("tokens_in")) * cfg.price_in_per_mtok + _num(r.get("tokens_out")) * cfg.price_out_per_mtok) / 1e6, 6)) for r in paid]
    reserved = [(_num(r.get("reserved")), _num(r.get("cost"))) for r in paid if _num(r.get("reserved")) > 0 and _num(r.get("cost")) > 0]
    worst_day = max(days.values(), key=lambda d: d["cost"], default=None)
    return dict(
        records=len(records), mock=len([r for r in records if r.get("mode") == "mock"]), real=len(real), sent=len(asked), answered=len(paid),
        trades=len({str(r.get("trade")) for r in asked}), days=len([d for d in days.values() if d["questions"]]), by_day=dict(sorted(days.items())),
        first=min((str(r.get("time")) for r in asked), default=None), last=max((str(r.get("time")) for r in asked), default=None),
        models=sorted({str(r.get("model")) for r in paid if r.get("model")}),
        tokens_in=spread(r.get("tokens_in") for r in paid), tokens_out=spread(r.get("tokens_out") for r in paid),
        latency=spread(r.get("latency") for r in asked if r.get("latency") is not None), cost=spread(r.get("cost") for r in paid),
        timeouts=len([r for r in asked if r.get("code") == "timeout"]), truncated=status.get("truncated", 0),
        lost=len([r for r in asked if r.get("code") == "interrupted"]),
        slow=len([r for r in asked if _num(r.get("latency")) >= NEAR * cfg.timeout_seconds]),
        worst_day_cost=0.0 if worst_day is None else worst_day["cost"], days_near_budget=len([d for d in days.values() if d["cost"] >= NEAR * cfg.daily_budget_usd]),
        refused_for_budget=sum(d["refused_for_budget"] for d in days.values()),
        refused_for_question_limit=len([r for r in real if r.get("code") in ("call_cap", "call_target")]),
        most_questions_one_trade_one_day=max(per_trade_day.values(), default=0),
        trade_days_at_target=len([n for n in per_trade_day.values() if n >= cfg.target_calls_per_trade_per_day]),
        trade_days_at_cap=len([n for n in per_trade_day.values() if n >= cfg.max_calls_per_trade_per_day]),
        outcomes=dict(sorted(outcomes.items())), status=dict(sorted(status.items())),
        price_mismatch=len([1 for r, c in repriced if abs(c - _num(r.get("cost"))) > 1e-6]),
        reserve_ratio=None if not reserved else sum(a for a, _ in reserved) / sum(b for _, b in reserved),
        enough=len(paid) >= MIN_CALLS and len([d for d in days.values() if d["questions"]]) >= MIN_DAYS and len({str(r.get("trade")) for r in asked}) >= MIN_TRADES,
    )


def on_paper(cfg: AIConfig) -> dict:
    """What the settings allow before anything is measured: the worst case of one answer, and how many of those the daily budget covers."""
    worst_out = cfg.max_output_tokens * cfg.price_out_per_mtok / 1e6
    return dict(worst_answer_usd=worst_out, questions_per_day_at_worst=int(cfg.daily_budget_usd // worst_out) if worst_out > 0 else None,
                budget=cfg.daily_budget_usd, cap=cfg.max_calls_per_trade_per_day, target=cfg.target_calls_per_trade_per_day,
                timeout=cfg.timeout_seconds, max_output_tokens=cfg.max_output_tokens)


def lines(m: dict, cfg: AIConfig, unreadable: int = 0, found: bool = True) -> list[str]:
    """The report in plain words."""
    p = on_paper(cfg)
    out = ["AI ADVISOR USAGE (read-only: nothing is changed, no question is sent)",
           f"Settings now: mode \"{cfg.mode}\", execute {str(cfg.execute).lower()}, model {cfg.model}, daily budget {cfg.daily_budget_usd:g} USD, at most "
           f"{cfg.max_calls_per_trade_per_day} questions per trade per day (only important ones from {cfg.target_calls_per_trade_per_day}), "
           f"answer limit {cfg.max_output_tokens:,} tokens, time limit {cfg.timeout_seconds:g} s.",
           f"On paper: one answer of the full {p['max_output_tokens']:,} tokens costs {p['worst_answer_usd']:.3f} USD, so the daily budget covers about "
           f"{p['questions_per_day_at_worst']} such answers. Real answers are usually much smaller: that is what has to be measured."]
    if unreadable:
        out.append(f"NOTE: {unreadable} line(s) of the log could not be read and are not counted.")
    if not found:
        return out + ["", "NOTHING TO MEASURE: there is no decisions log. The advisor has never run in this folder.",
                      "Real figures need the stage \"real, records only\" ([ai] mode = \"real\", execute = false), which needs approval first.",
                      "Until then: keep the limits and the budget as they are."]
    out += ["", f"Recorded decisions: {m['records']:,} ({m['mock']:,} mock, {m['real']:,} real). Questions really sent to the provider: {m['sent']:,}; "
                f"answered and billed: {m['answered']:,}."]
    if not m["answered"]:
        return out + ["NOTHING TO MEASURE YET: no real answer is on record. Mock decisions use no tokens and cost nothing, so they say nothing about real usage.",
                      "Real figures need the stage \"real, records only\" ([ai] mode = \"real\", execute = false), which needs approval first.",
                      "Until then: keep the limits and the budget as they are."]
    ti, to, la, co = m["tokens_in"], m["tokens_out"], m["latency"], m["cost"]
    out += [f"Period: {str(m['first'])[:16].replace('T', ' ')} to {str(m['last'])[:16].replace('T', ' ')} UTC, {m['days']} day(s), {m['trades']} trade(s). "
            f"Model: {', '.join(m['models']) or '?'}.", "",
            f"Tokens in, per question:   middle {ti['median']:,.0f}   95% under {ti['p95']:,.0f}   largest {ti['max']:,.0f}   (total {ti['total']:,.0f})",
            f"Tokens out, per answer:    middle {to['median']:,.0f}   95% under {to['p95']:,.0f}   largest {to['max']:,.0f}   (total {to['total']:,.0f})"
            f"   limit {cfg.max_output_tokens:,}: the largest used {to['max'] / cfg.max_output_tokens:.0%} of it; cut off at the limit: {m['truncated']}",
            f"Time per answer (seconds): middle {la['median']:.1f}   95% under {la['p95']:.1f}   slowest {la['max']:.1f}"
            f"   limit {cfg.timeout_seconds:g}: {m['slow']} at 80% of it or more, {m['timeouts']} over it",
            f"Cost per question (USD):   middle {co['median']:.4f}   95% under {co['p95']:.4f}   largest {co['max']:.4f}   (total {co['total']:.4f})", "",
            "Per day (UTC):"]
    for day, d in m["by_day"].items():
        if d["questions"] or d["refused_for_budget"]:
            out.append(f"  {day}  {d['questions']:4d} questions  {d['tokens_in']:>9,} in  {d['tokens_out']:>8,} out  {d['cost']:.4f} USD = "
                       f"{d['cost'] / cfg.daily_budget_usd:.0%} of the budget" + (f"  ({d['refused_for_budget']} not asked: budget used up)" if d["refused_for_budget"] else ""))
    out += ["", f"Daily budget: the most expensive day cost {m['worst_day_cost']:.4f} USD ({m['worst_day_cost'] / cfg.daily_budget_usd:.0%} of {cfg.daily_budget_usd:g}). "
                f"Days at 80% or more: {m['days_near_budget']}. Questions not asked because the budget was used up: {m['refused_for_budget']}.",
            f"Questions per trade per day: the most was {m['most_questions_one_trade_one_day']} (limit {cfg.max_calls_per_trade_per_day}). "
            f"Trade-days at {cfg.target_calls_per_trade_per_day} or more: {m['trade_days_at_target']}; at the limit: {m['trade_days_at_cap']}. "
            f"Questions held back by these limits: {m['refused_for_question_limit']}.",
            "What became of the answers: " + ", ".join(f"{k} {v}" for k, v in m["outcomes"].items()) + ".",
            "How the provider answered: " + ", ".join(f"{k} {v}" for k, v in m["status"].items()) + "."]
    if m["reserve_ratio"] is not None:
        out.append(f"The amount set aside before each question was {m['reserve_ratio']:.1f} times what the answers really cost.")
    if m["price_mismatch"]:
        out.append(f"NOTE: {m['price_mismatch']} answer(s) were recorded at other prices than the settings have now (the model or its prices were changed).")
    out.append("")
    if not m["enough"]:
        out.append(f"NOT ENOUGH TO JUDGE YET: {m['answered']} answers over {m['days']} day(s) and {m['trades']} trade(s). Wait for at least {MIN_CALLS} answers, "
                   f"{MIN_DAYS} days and {MIN_TRADES} trades before changing a limit or the budget.")
    else:
        tight = []
        if m["refused_for_budget"] or m["days_near_budget"]:
            tight.append("the daily budget")
        if m["trade_days_at_cap"] or m["refused_for_question_limit"]:
            tight.append("the questions per trade per day")
        if m["truncated"] or to["max"] >= NEAR * cfg.max_output_tokens:
            tight.append("the answer length")
        if m["timeouts"] or la["p95"] >= NEAR * cfg.timeout_seconds:
            tight.append("the time limit")
        out.append("ENOUGH TO JUDGE. " + ("Limits that were reached or came close: " + ", ".join(tight) + "." if tight else
                                           "No limit was reached or came close: the measurement gives no reason to raise anything."))
    out.append("This report changes nothing. Raising a limit or the budget is a decision for a person, after reading it.")
    return out


def report(state_dir: Path, cfg: AIConfig) -> tuple[dict, list[str]]:
    path = Path(state_dir) / DECISION_FILE
    records, bad = read(path)
    m = measure(records, cfg)
    return m, lines(m, cfg, unreadable=bad, found=path.exists())
