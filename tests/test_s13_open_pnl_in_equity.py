"""The account value counts the open profit and loss of ISOLATED positions. Fake exchange, no network.

Found on 31 December 2026 on the demo server: closed trades -6.11 USDT, open trades +9.88 USDT, and the dashboard said "Total P&L -6.07".
Binance's balance answer states unrealized P&L for CROSSED positions only (crossUnPnl). V2 trades isolated, so its equity was the wallet
alone: open trades were missing from the account value and the total, and the 2% daily loss limit did not see an open loss.
Now the figure comes from the positions themselves (positionRisk, unRealizedProfit), which the bot reads anyway.
"""
import httpx
import pytest

from src.live import demo as dm
from src.live import safety as sf
from tests.test_live_safety import bal, handler_factory, rig, settings


def pos(symbol, side, qty, pnl=None, **more):
    return dict(symbol=symbol, positionSide=side, positionAmt=str(qty), **({} if pnl is None else {"unRealizedProfit": str(pnl)}), **more)


def test_the_positions_answer_gives_the_open_pnl_of_all_usdt_positions():
    rows = [pos("BTCUSDT", "LONG", 0.0121, 16.47), pos("BTCUSDT", "SHORT", -0.0058, -3.5), pos("ETHUSDT", "SHORT", -0.062, -3.39),
            pos("XRPUSDT", "LONG", 0, 99.0),                                           # no position: its figure does not count
            pos("BTCUSDC", "LONG", 0.01, 50.0, marginAsset="USDC")]                    # another settlement asset never counts
    out = sf.parse_exchange_state(rows, [], [])
    assert out["unrealized"] == pytest.approx(9.58) and len(out["positions"]) == 4
    assert sf.parse_exchange_state([], [], [])["unrealized"] == 0.0


def test_a_position_without_the_figure_means_not_known_never_zero():
    for rows in ([pos("BTCUSDT", "LONG", 0.01)], [pos("BTCUSDT", "LONG", 0.01, 5.0), pos("ETHUSDT", "LONG", 0.1, "n/a")]):
        assert sf.parse_exchange_state(rows, [], [])["unrealized"] is None


def test_equity_is_the_wallet_plus_the_open_pnl_of_isolated_positions(tmp_path):
    """The server's own figures: wallet 5043.44, nothing crossed, open trades +9.88."""
    m, g, acct = rig(tmp_path, bal(5043.44, avail=3980.68, upnl=0.0),
                     positions=[pos("BTCUSDT", "LONG", 0.0121, 16.47), pos("BTCUSDT", "SHORT", -0.0058, -3.5), pos("ETHUSDT", "LONG", 0.04, 0.3),
                                pos("ETHUSDT", "SHORT", -0.062, -3.39)])
    f = acct.state()["futures"]
    assert dm.usdt_numbers(f) == (pytest.approx(5053.32), pytest.approx(3980.68), pytest.approx(9.88))
    assert f["wallet"] == pytest.approx(5043.44) and f["equity"] == pytest.approx(5053.32)
    usdt = next(r for r in f["balances"] if r["asset"] == "USDT")
    assert usdt["unrealized"] == pytest.approx(9.88) and usdt["cross_unrealized"] == 0.0


def test_the_daily_loss_limit_sees_an_open_loss_on_isolated_positions(tmp_path):
    m, g, acct = rig(tmp_path, bal(5000.0), positions=[pos("BTCUSDT", "LONG", 0.01, 0.0)])
    m._safety_tick()
    assert not g.halted()
    acct._transport = httpx.MockTransport(handler_factory(bal(5000.0), positions=[pos("BTCUSDT", "LONG", 0.01, -101.0)]))   # wallet unchanged, 2.02% down
    acct._client = None
    acct.refresh()
    m._safety_tick()
    assert g.halted()["source"] == "loss-limit"


def test_without_the_figure_everything_is_as_before(tmp_path):
    m, g, acct = rig(tmp_path, bal(5000.0, upnl=12.5), positions=[pos("BTCUSDT", "LONG", 0.01)])          # Binance did not state it
    f = acct.state()["futures"]
    assert dm.usdt_numbers(f) == (5012.5, 5000.0, 12.5) and "cross_unrealized" not in f["balances"][0]
    plain = dm.DemoAccount(settings(), transport=httpx.MockTransport(handler_factory(bal(5000.0, upnl=12.5))))  # positions are not read at all
    plain.refresh()
    assert dm.usdt_numbers(plain.state()["futures"]) == (5012.5, 5000.0, 12.5)
    assert dm.with_position_pnl(dict(ok=False, error="x", balances=[]), 5.0) == dict(ok=False, error="x", balances=[])


def test_crossed_and_isolated_positions_are_not_counted_twice(tmp_path):
    """Binance says +12.5 for the crossed position in the balance; the positions say +12.5 (crossed) and -4 (isolated). Equity counts 8.5."""
    m, g, acct = rig(tmp_path, bal(5000.0, upnl=12.5), positions=[pos("BNBUSDT", "LONG", 1, 12.5), pos("BTCUSDT", "LONG", 0.01, -4.0)])
    assert dm.usdt_numbers(acct.state()["futures"]) == (pytest.approx(5008.5), 5000.0, pytest.approx(8.5))
