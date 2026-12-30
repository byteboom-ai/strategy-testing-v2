"""scripts/arm_execution.py --capital-per-strategy (the account is stubbed: nothing is armed, nothing is written)."""
import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "arm_execution.py"


def load(monkeypatch, written):
    spec = importlib.util.spec_from_file_location("arm_script", SCRIPT)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)

    class FakeClient:
        def __init__(self, s):
            pass

        def _signed(self, kind, path, params=None):
            return {"assets": [{"asset": "USDT", "walletBalance": "9999.6", "unrealizedProfit": "0"},
                               {"asset": "USDC", "walletBalance": "10000", "unrealizedProfit": "0"}]}

    monkeypatch.setattr(m, "DemoClient", FakeClient)
    monkeypatch.setattr(m, "write_arm", lambda d, a: written.append(a))
    monkeypatch.setattr(m, "initialized", lambda d: True)
    monkeypatch.setattr(m, "not_ready", lambda client, capital, symbols: [])      # the readiness check has its own tests (test_s3_ten_coins)
    return m


def run(m, *args):
    return m.main(["arm", "--symbols", "BTCUSDT,ETHUSDT", *args, "--yes"])


def test_default_is_still_equity_divided_by_nine(monkeypatch):
    w = []
    assert run(load(monkeypatch, w)) == 0
    assert w[0].capital_per_strategy == pytest.approx(1111.07, abs=0.01) and w[0].baseline_equity == 9999.6


def test_explicit_capital_per_strategy_with_caps(monkeypatch):
    w = []
    assert run(load(monkeypatch, w), "--capital-per-strategy", "250", "--max-order-notional", "275", "--max-total-notional", "2800") == 0
    a = w[0]
    assert (a.capital_per_strategy, a.max_order_notional, a.max_total_notional, a.baseline_equity) == (250.0, 275.0, 2800.0, 9999.6)


@pytest.mark.parametrize("bad", ["abc", "0", "5", "1200", "-250"])
def test_bad_capital_values_are_refused_and_nothing_is_armed(monkeypatch, bad):
    w = []
    assert run(load(monkeypatch, w), "--capital-per-strategy", bad) == 2 and w == []


def test_without_yes_nothing_happens_even_with_the_option(monkeypatch):
    w = []
    m = load(monkeypatch, w)
    assert m.main(["arm", "--symbols", "BTCUSDT", "--capital-per-strategy", "250"]) == 1 and w == []


def test_arming_is_refused_until_the_first_start_check_has_passed(monkeypatch, capsys):
    w = []
    m = load(monkeypatch, w)
    monkeypatch.setattr(m, "initialized", lambda d: False)
    assert run(m) == 1 and not w and "first-start check" in capsys.readouterr().out
