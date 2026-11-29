"""Delayed fills are valued from the order's trades, not its floor price."""

from types import SimpleNamespace as NS

from core.trading.clob import matched_gross

TOKEN = "111"


def _client(trades):
    return NS(list_account_trades=lambda id: [NS(items=[t for t in trades if t.id == id])])


def _order(trade_ids, matched=5.0):
    return NS(id="0xorder", asset_id=TOKEN, size_matched=matched, price=0.34, associate_trades=trade_ids)


def _maker(price, amount, asset=TOKEN):
    return NS(asset_id=asset, price=price, matched_amount=amount)


def test_single_maker_matches_live_trade():
    # Live 2026-11-29: floor 0.34, filled at 0.38 -> 1.90 gross (wallet got 1.90 - fee).
    trade = NS(id="t1", taker_order_id="0xorder", size=5, price=0.38, maker_orders=[_maker(0.38, 5)])
    assert abs(matched_gross(_client([trade]), _order(("t1",))) - 1.90) < 1e-9


def test_several_makers_and_other_token():
    trade = NS(id="t1", taker_order_id="0xorder", size=5, price=0.4, maker_orders=[
        _maker(0.40, 3),
        _maker(0.65, 2, asset="222"),  # resting NO sell at 0.65 -> YES at 0.35
    ])
    assert abs(matched_gross(_client([trade]), _order(("t1",))) - (1.2 + 0.7)) < 1e-9


def test_none_when_trades_dont_add_up_or_fail():
    trade = NS(id="t1", taker_order_id="0xorder", size=3, price=0.4, maker_orders=[_maker(0.4, 3)])
    assert matched_gross(_client([trade]), _order(("t1",))) is None  # 3 of 5 shares
    broken = NS(list_account_trades=lambda id: (_ for _ in ()).throw(RuntimeError("down")))
    assert matched_gross(broken, _order(("t1",))) is None


def test_empty_associate_trades_searches_the_tokens_trades():
    # The SDK may return a matched order with associate_trades=(): find its
    # trades among the account's trades on that token, newest page first.
    mine = NS(id="t1", taker_order_id="0xorder", size=5, price=0.38, maker_orders=[_maker(0.38, 5)])
    other = NS(id="t0", taker_order_id="0xother", size=7, price=0.5, maker_orders=[_maker(0.5, 7)])
    queries = []

    def pages():
        yield NS(items=[other, mine])
        raise AssertionError("older pages read after all shares were found")

    def list_account_trades(**query):
        queries.append(query)
        return pages()

    gross = matched_gross(NS(list_account_trades=list_account_trades), _order(()))
    assert queries == [{"asset_id": TOKEN}]
    assert abs(gross - 1.90) < 1e-9  # not 5 x the 0.34 floor


def test_empty_associate_trades_without_a_match_is_none():
    other = NS(id="t0", taker_order_id="0xother", size=5, price=0.5, maker_orders=[_maker(0.5, 5)])
    client = NS(list_account_trades=lambda **q: [NS(items=[other])])
    assert matched_gross(client, _order(())) is None
