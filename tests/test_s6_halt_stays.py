"""A halt that needs a person is never cleared by the program. Fake exchange, no network.

Two halts clear themselves when their cause is gone: a reconciliation halt and a connection halt. Every other halt needs a person. The halt
file keeps the first reason, so a close-all, a stop-loss alarm or a manual halt that came DURING a self-clearing halt used to change
nothing in the file, and was cleared with it a few minutes later. Now such a halt replaces the self-clearing one and keeps the earlier
reason inside it.
"""
import pandas as pd
import pytest

from src.live import close_all as ca
from src.live.safety import SELF_CLEARING, Finding, Reconciliation, SafetyGuard
from tests.test_live_orders import T0
from tests.test_p1_shared_positions import M
from tests.test_p2_replace_stop import A, bad_position_read, q
from tests.test_s1_close_all import PX, Cmd, world
from tests.test_s1_stop_watch import since, stuck
from tests.test_v2_database_isolation import script
from tests.test_v2_separation import reading

NEEDS_A_PERSON = ("manual", "protection", "exit-failed", "loss-limit", "margin", "order-errors", "unknown-order", "startup", "system", "execution")
BAD = Finding("orphan_position", "halt", "BTCUSDT LONG: exchange holds 0.5 that this program did not open")


class Clock:
    def __init__(self):
        self.t = pd.Timestamp("2026-12-30 10:00", tz="UTC")

    def __call__(self):
        return self.t

    def later(self, seconds):
        self.t += pd.Timedelta(seconds=seconds)


def guard(tmp_path):
    c = Clock()
    return SafetyGuard(tmp_path / "state", clock=c), c


def account_is_fine_for_a_long_time(g, c, minutes=10):
    """Everything that can clear a halt by itself: clean comparisons with Binance and a reachable account, every 30 seconds."""
    for _ in range(minutes * 2):
        c.later(30)
        g.check_reconciliation(Reconciliation(checked_at=c().isoformat()))
        g.check_connection(c().timestamp() - 5)


# ====================================================================== the rule itself
def test_only_reconciliation_and_connection_halts_clear_themselves():
    assert SELF_CLEARING == ("reconcile", "connection")


@pytest.mark.parametrize("first", SELF_CLEARING)
def test_a_self_clearing_halt_alone_still_clears_itself(tmp_path, first):
    g, c = guard(tmp_path)
    assert g.halt("something did not match", first)
    account_is_fine_for_a_long_time(g, c)
    assert g.halted() is None and any(e["kind"] == "resume" and e["text"].startswith("auto") for e in g.events())


@pytest.mark.parametrize("first", SELF_CLEARING)
@pytest.mark.parametrize("second", NEEDS_A_PERSON)
def test_a_halt_that_needs_a_person_replaces_a_self_clearing_one_and_then_stays(tmp_path, first, second):
    g, c = guard(tmp_path)
    g.halt("something did not match", first)
    c.later(60)
    assert g.halt("a person must look", second) is True
    h = g.halted()
    assert (h["source"], h["reason"]) == (second, "a person must look") and h["earlier"]["source"] == first and h["earlier"]["reason"] == "something did not match"
    assert any(e["kind"] == "halt" and "needs a person" in e["text"] and first in e["text"] for e in g.events())
    account_is_fine_for_a_long_time(g, c)
    assert g.halted()["source"] == second                                                            # nothing but a person clears it
    assert g.resume("manual") is True and g.halted() is None


def test_the_first_reason_is_still_kept_in_every_other_case(tmp_path):
    g, c = guard(tmp_path)
    assert g.halt("a person asked", "manual") and not g.halt("daily loss", "loss-limit") and not g.halt("did not match", "reconcile")
    assert (g.halted()["source"], g.halted()["reason"]) == ("manual", "a person asked") and "earlier" not in g.halted()
    g.resume()
    assert g.halt("did not match", "reconcile") and not g.halt("not readable", "connection") and not g.halt("again", "reconcile")
    assert (g.halted()["source"], g.halted()["reason"]) == ("reconcile", "did not match") and "earlier" not in g.halted()


def test_a_replaced_halt_is_not_replaced_a_second_time(tmp_path):
    g, c = guard(tmp_path)
    g.halt("did not match", "reconcile")
    assert g.halt("stop-loss missing", "protection") and not g.halt("close-all", "manual") and not g.halt("did not match again", "reconcile")
    assert g.halted()["source"] == "protection" and g.halted()["earlier"]["source"] == "reconcile"


def test_a_critical_alert_during_a_self_clearing_halt_makes_it_a_halt_for_a_person(tmp_path):
    g, c = guard(tmp_path)
    g.halt("did not match", "reconcile")
    g.critical("1:BTC", "CRITICAL 1:BTC: exit not completed")
    g.clear_critical("1:BTC")                                                                         # the trade is fine again; the halt is not lifted by that
    account_is_fine_for_a_long_time(g, c)
    assert g.halted()["source"] == "exit-failed" and g.halted()["earlier"]["source"] == "reconcile"


def test_a_halt_file_that_cannot_be_read_is_never_replaced_and_counts_as_halted(tmp_path):
    g, c = guard(tmp_path)
    g.halt_path.parent.mkdir(parents=True, exist_ok=True)
    g.halt_path.write_text("{ not json", encoding="utf-8")
    assert g.halt("close-all", "manual") is False and g.halt_path.read_text(encoding="utf-8") == "{ not json" and g.halted()["source"] == "system"


# ====================================================================== close-all during a self-clearing halt
@pytest.mark.parametrize("first", SELF_CLEARING)
def test_after_a_close_all_during_a_self_clearing_halt_new_trades_stay_halted(tmp_path, first):
    ex, fx, g = world(tmp_path)
    c = Clock()
    g.clock = c
    g.check_reconciliation(Reconciliation(findings=[BAD], checked_at=c().isoformat())) if first == "reconcile" else g.halt("demo futures account not readable for 11 min", first)
    assert g.halted()["source"] == first
    ca.step(ex, g, T0 + M, PX)
    assert not ex.legs and ca.survey(ex, reading(fx))["status"] == "done"
    h = g.halted()
    assert h["source"] == "manual" and "close-all" in h["reason"] and h["earlier"]["source"] == first
    account_is_fine_for_a_long_time(g, c)
    assert g.halted()["source"] == "manual"                                                          # it used to be cleared here, by itself


def test_the_close_all_command_during_a_self_clearing_halt_leaves_a_halt_that_stays_and_status_shows_both_reasons(tmp_path, monkeypatch, capsys):
    ex, fx, g = world(tmp_path)
    c = Clock()
    g.clock = c
    g.halt("reconciliation: BTCUSDT LONG: expected 0.02, exchange has 0.03", "reconcile")
    cmd = Cmd(tmp_path, monkeypatch, ex, fx, g)
    assert cmd.run("--confirm", ca.PHRASE) == 0 and "DONE" in capsys.readouterr().out
    account_is_fine_for_a_long_time(g, c)
    assert g.halted()["source"] == "manual"
    m = script("emergency_stop", monkeypatch)
    monkeypatch.setattr(m.LiveSettings, "from_env", classmethod(lambda cls: cmd.s))
    assert m.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "HALTED - close-all" in out and "before that: reconcile - reconciliation: BTCUSDT LONG" in out


def test_a_manual_halt_during_a_self_clearing_halt_is_a_real_manual_halt(tmp_path, monkeypatch, capsys):
    ex, fx, g = world(tmp_path)
    g.halt("demo futures account not readable for 11 min", "connection")
    m = script("emergency_stop", monkeypatch)
    monkeypatch.setattr(m.LiveSettings, "from_env", classmethod(lambda cls: Cmd(tmp_path, monkeypatch, ex, fx, g).s))
    assert m.main(["halt", "I", "want", "it", "stopped"]) == 0 and "HALTED." in capsys.readouterr().out
    g2, c = SafetyGuard(tmp_path / "state"), Clock()
    g2.clock = c
    c.t = pd.Timestamp.now(tz="UTC")
    account_is_fine_for_a_long_time(g2, c)
    assert g2.halted()["source"] == "manual" and g2.halted()["reason"] == "I want it stopped"


# ====================================================================== a stop-loss alarm during a self-clearing halt
def test_a_stop_loss_alarm_during_a_reconciliation_halt_leaves_a_halt_that_stays_after_the_stop_is_back(tmp_path):
    ex, fx, g = stuck(tmp_path, bad_position_read)                                                   # (this alone already halts, as "protection")
    g.resume("test")
    c = Clock()
    g.clock = c
    g.halt("reconciliation: something did not match", "reconcile")
    since(ex, A, 15)
    ex.retry_pending(T0 + 2 * M)                                                                     # more than 10 seconds without a stop: the alarm
    assert g.halted()["source"] == "protection" and g.halted()["earlier"]["source"] == "reconcile" and A in g.alerts()
    fx.positions_error = False
    ex.retry_pending(T0 + 3 * M)                                                                     # the stop is back, the alert is gone
    assert A not in g.alerts() and ex.legs[A]["protect"]["S"] == "NEW" and float(ex.legs[A]["qty"]) == pytest.approx(q(ex, A))
    account_is_fine_for_a_long_time(g, c)
    assert g.halted()["source"] == "protection"
