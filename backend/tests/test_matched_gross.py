"""Delayed fills are valued from the order's trades, not its floor price.

Only CONFIRMED trades count: a FAILED one moved nothing, and one still
settling keeps the fill unresolved."""

from types import SimpleNamespace as NS

import pytest

from core.trading.clob import _net_proceeds, matched_fills

TOKEN = "111"


def matched_gross(client, order):
    fills = matched_fills(client, order)
    if fills is None:
        return None
    return sum(a for a, _ in fills), sum(a * p for a, p in fills)


def _client(trades):
    return NS(list_account_trades=lambda id: [NS(items=[t for t in trades if t.id == id])])


def _order(trade_ids, matched=5.0):
    return NS(id="0xorder", asset_id=TOKEN, size_matched=matched, price=0.34, associate_trades=trade_ids)


def _maker(price, amount, asset=TOKEN):
    return NS(asset_id=asset, price=price, matched_amount=amount)


def test_single_maker_matches_live_trade():
    # Live 2026-11-29: floor 0.34, filled at 0.38 -> 1.90 gross (wallet got 1.90 - fee).
    trade = NS(id="t1", status="CONFIRMED", taker_order_id="0xorder", size=5, price=0.38, maker_orders=[_maker(0.38, 5)])
    assert matched_gross(_client([trade]), _order(("t1",))) == (5.0, pytest.approx(1.90))


def test_several_makers_and_other_token():
    trade = NS(id="t1", status="CONFIRMED", taker_order_id="0xorder", size=5, price=0.4, maker_orders=[
        _maker(0.40, 3),
        _maker(0.65, 2, asset="222"),  # resting NO sell at 0.65 -> YES at 0.35
    ])
    assert matched_gross(_client([trade]), _order(("t1",))) == (5.0, pytest.approx(1.2 + 0.7))


def test_none_when_trades_dont_add_up_or_fail():
    trade = NS(id="t1", status="CONFIRMED", taker_order_id="0xorder", size=3, price=0.4, maker_orders=[_maker(0.4, 3)])
    assert matched_gross(_client([trade]), _order(("t1",))) is None  # 3 of 5 shares
    broken = NS(list_account_trades=lambda id: (_ for _ in ()).throw(RuntimeError("down")))
    assert matched_gross(broken, _order(("t1",))) is None


def test_empty_associate_trades_searches_the_tokens_trades():
    # The SDK may return a matched order with associate_trades=(): find its
    # trades among the account's trades on that token, newest page first.
    mine = NS(id="t1", status="CONFIRMED", taker_order_id="0xorder", size=5, price=0.38, maker_orders=[_maker(0.38, 5)])
    other = NS(id="t0", status="CONFIRMED", taker_order_id="0xother", size=7, price=0.5, maker_orders=[_maker(0.5, 7)])
    queries = []

    def pages():
        yield NS(items=[other, mine])
        raise AssertionError("older pages read after all shares were found")

    def list_account_trades(**query):
        queries.append(query)
        return pages()

    gross = matched_gross(NS(list_account_trades=list_account_trades), _order(()))
    assert queries == [{"asset_id": TOKEN}]
    assert gross == (5.0, pytest.approx(1.90))  # not 5 x the 0.34 floor


def test_empty_associate_trades_without_a_match_is_none():
    other = NS(id="t0", status="CONFIRMED", taker_order_id="0xother", size=5, price=0.5, maker_orders=[_maker(0.5, 5)])
    client = NS(list_account_trades=lambda **q: [NS(items=[other])])
    assert matched_gross(client, _order(())) is None


def test_failed_trade_is_not_counted_as_sold():
    # 10 matched: 6 in a confirmed trade, 4 in one whose settlement failed.
    ok = NS(id="t1", status="CONFIRMED", taker_order_id="0xorder", size=6, price=0.4, maker_orders=[_maker(0.4, 6)])
    failed = NS(id="t2", status="FAILED", taker_order_id="0xorder", size=4, price=0.4, maker_orders=[_maker(0.4, 4)])
    order = _order(("t1", "t2"), matched=10.0)
    assert matched_gross(_client([ok, failed]), order) == (6.0, pytest.approx(2.4))
    # All of it failed: nothing sold, nothing received.
    assert matched_gross(_client([failed]), _order(("t2",), matched=4.0)) == (0.0, 0.0)


@pytest.mark.parametrize("status", ["MATCHED", "MINED", "RETRYING", "MATCHED_NOT_BROADCASTED"])
def test_trade_still_settling_keeps_the_fill_unresolved(status):
    trade = NS(id="t1", status=status, taker_order_id="0xorder", size=5, price=0.38, maker_orders=[_maker(0.38, 5)])
    assert matched_gross(_client([trade]), _order(("t1",))) is None


def test_fee_is_charged_per_fill():
    # 5 at 0.20 and 5 at 0.80, rate 0.05: fee 5*0.05*0.16 twice = 0.08, not
    # 10*0.05*0.25 = 0.125 at the 0.50 average price.
    market = {"feesEnabled": True, "feeSchedule": {"rate": 0.05, "exponent": 1}}
    assert _net_proceeds([(5, 0.2), (5, 0.8)], market) == pytest.approx(4.92)
    assert _net_proceeds([(10, 0.5)], market) == pytest.approx(4.875)
