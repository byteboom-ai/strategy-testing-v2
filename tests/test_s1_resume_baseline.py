"""A resume clears the halt and keeps the day's loss baseline; dropping the baseline is a separate, recorded step. No network."""
import json

import httpx
import pytest

from src.live import safety as sf
from tests.test_live_safety import Clock, bal, cli, guard, handler_factory, rig


def state(tmp_path):
    return json.loads((tmp_path / sf.STATE_FILE).read_text())


def kinds(tmp_path):
    return [e["kind"] for e in json.loads((tmp_path / sf.EVENT_FILE).read_text())]


def test_a_second_loss_cannot_slip_through_after_a_resume(tmp_path):
    """Before: resume restarted the baseline, so 2% could be lost again and again on one day (3.96% after one resume)."""
    g = guard(tmp_path)
    g.check_equity(5000.0)
    g.check_equity(4900.0)
    assert g.halted()["source"] == "loss-limit"
    g.resume()
    assert g.halted() is None and state(tmp_path)["start_equity"] == 5000.0
    g.check_equity(4899.0)                                             # still down 2% on the day: halted again at once
    assert g.halted()["source"] == "loss-limit" and "5,000.00 at start of day" in g.halted()["reason"]


def test_after_a_recovery_trading_goes_on_and_the_limit_still_counts_from_the_start_of_the_day(tmp_path):
    g = guard(tmp_path)
    for eq in (5000.0, 4900.0):
        g.check_equity(eq)
    g.resume()
    g.check_equity(4960.0)                                             # recovered to -0.8%: no halt
    assert g.halted() is None and g.loss_today == pytest.approx(0.008)
    g.check_equity(4901.0)
    assert g.halted() is None
    g.check_equity(4900.0)                                             # -2% of the day's start, not -2% of 4960
    assert g.halted()["source"] == "loss-limit"


@pytest.mark.parametrize("source", ["manual", "reconcile", "connection", "order-errors"])
def test_a_resume_after_any_other_halt_keeps_the_baseline_too(tmp_path, source):
    g = guard(tmp_path)
    g.check_equity(5000.0)
    g.check_equity(4950.0)                                             # -1% so far
    g.halt("something else", source)
    g.resume()
    g.check_equity(4905.0)                                             # before: measured from a new baseline, -0.9%, no halt up to 4851
    assert g.halted() is None
    g.check_equity(4900.0)
    assert g.halted()["source"] == "loss-limit"


def test_the_reset_is_a_separate_step_and_is_recorded(tmp_path):
    c = Clock()
    g = guard(tmp_path, clock=c)
    for eq in (5000.0, 4900.0):
        g.check_equity(eq)
    g.resume("manual", reset_loss_baseline=True)
    assert kinds(tmp_path) == ["halt", "resume", "loss-baseline-reset"]
    ev = json.loads((tmp_path / sf.EVENT_FILE).read_text())[-1]
    assert "5,000.00" in ev["text"] and "manual" in ev["text"]
    g.check_equity(4900.0)                                             # the new baseline
    st = state(tmp_path)
    assert g.halted() is None and g.loss_today == 0 and (st["start_equity"], st["first_equity"]) == (4900.0, 5000.0)
    assert st["resets"] == [dict(time=c().isoformat(), by="manual", old_start_equity=5000.0)]
    v = g.view()
    assert (v["baseline_resets_today"], v["first_equity_today"], v["start_equity"]) == (1, 5000.0, 4900.0)
    g.check_equity(4802.0)                                             # the limit works from the new baseline
    assert g.halted()["source"] == "loss-limit"
    g.resume(reset_loss_baseline=True)
    c.add(days=1)
    g.check_equity(4800.0)                                             # a new day: yesterday's resets are not carried along
    assert "resets" not in state(tmp_path) and g.view()["baseline_resets_today"] == 0


def test_a_reset_without_a_halt_or_a_baseline_does_no_harm(tmp_path):
    g = guard(tmp_path)
    assert g.resume(reset_loss_baseline=True) is False
    g.check_equity(5000.0)
    assert g.loss_today == 0 and state(tmp_path)["first_equity"] == 5000.0


def test_a_restarted_bot_keeps_the_baseline_after_a_resume(tmp_path):
    c = Clock()
    g = guard(tmp_path, clock=c)
    for eq in (5000.0, 4900.0):
        g.check_equity(eq)
    g.resume()
    g2 = guard(tmp_path, clock=c)                                      # a new process
    g2.check_equity(4890.0)
    assert g2.halted()["source"] == "loss-limit"


def test_the_running_bot_halts_again_at_the_next_reading(tmp_path):
    m, g, acct = rig(tmp_path, bal(5000))
    m._safety_tick()
    acct._client._http = httpx.Client(transport=httpx.MockTransport(handler_factory(bal(4890))))
    acct.refresh()
    m._safety_tick()
    assert g.halted()["source"] == "loss-limit"
    g.resume()
    m._safety_tick()
    assert g.halted()["source"] == "loss-limit"
    g.resume(reset_loss_baseline=True)
    m._safety_tick()
    assert g.halted() is None and m.build_snapshot()["safety"]["baseline_resets_today"] == 1


def test_the_command_line_says_what_a_resume_does_and_needs_yes_for_both_forms(tmp_path):
    cli(tmp_path, "status")                                            # (marks the folder as Version 2's)
    g = guard(tmp_path, clock=Clock("now"))
    for eq in (5000.0, 4900.0):
        g.check_equity(eq)
    r = cli(tmp_path, "resume", "--reset-loss-baseline")
    assert r.returncode == 1 and g.halted() and "start_equity" in state(tmp_path)
    r = cli(tmp_path, "resume", "--yes")
    assert r.returncode == 0 and g.halted() is None and "halts again" in r.stdout and "--reset-loss-baseline" in r.stdout
    assert state(tmp_path)["start_equity"] == 5000.0
    g.check_equity(4900.0)
    r = cli(tmp_path, "resume", "--yes", "--reset-loss-baseline")
    assert r.returncode == 0 and "start_equity" not in state(tmp_path) and "recorded" in r.stdout
    out = cli(tmp_path, "status").stdout
    assert "baseline resets today: 1" in out and "loss-baseline-reset" in out
