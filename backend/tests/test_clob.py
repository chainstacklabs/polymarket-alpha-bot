"""Tests for sell_via_clob — sigtype-3 (deposit-wallet) SDK sell path.

`sell_via_clob` now drives a polymarket SecureClient: `place_market_order`
returns an AcceptedOrder (ok=True, order_id, making_amount, taking_amount) or a
RejectedOrder (ok=False, message). For a SELL, making_amount is the shares
filled and taking_amount the pUSD received.
"""

from decimal import Decimal
from unittest.mock import MagicMock, create_autospec

import pytest
from polymarket import SecureClient
from polymarket._internal.validation import validate_builder_code

from core.trading.clob import (
    CHAINSTACK_LABS_BUILDER_CODE,
    builder_code,
    compute_sell_price,
    sell_via_clob,
)


def _client(book_price: str = "0.5") -> MagicMock:
    # Autospec against the real SDK: a renamed/removed kwarg fails the test.
    client = create_autospec(SecureClient, instance=True)
    client.estimate_market_price.return_value = Decimal(book_price)
    return client


def _accepted(
    order_id: str = "0xabc123", making: float = 5.0, taking: float = 2.4
) -> MagicMock:
    r = MagicMock()
    r.ok = True
    r.order_id = order_id
    r.making_amount = making
    r.taking_amount = taking
    return r


def _rejected(message: str = "Insufficient liquidity") -> MagicMock:
    r = MagicMock()
    r.ok = False
    r.message = message
    return r


class TestSellViaClob:
    # ---- input validation ----

    def test_zero_amount_returns_error(self):
        client = _client()
        r = sell_via_clob(client, "token123", 0, 0.5)
        assert r.order_id is None
        assert r.filled == 0.0
        assert "Invalid sell params" in r.error
        client.place_market_order.assert_not_called()

    def test_negative_amount_returns_error(self):
        client = _client()
        r = sell_via_clob(client, "token123", -1.0, 0.5)
        assert r.order_id is None
        assert "Invalid sell params" in r.error

    def test_zero_price_returns_error(self):
        client = _client()
        r = sell_via_clob(client, "token123", 5.0, 0)
        assert r.order_id is None
        assert "Invalid sell params" in r.error

    def test_negative_price_returns_error(self):
        client = _client()
        r = sell_via_clob(client, "token123", 5.0, -0.1)
        assert r.order_id is None
        assert "Invalid sell params" in r.error

    # ---- rejection (ok=False) ----

    def test_rejected_order(self):
        client = _client()
        client.place_market_order.return_value = _rejected("Insufficient liquidity")
        r = sell_via_clob(client, "token123", 5.0, 0.5)
        assert r.order_id is None
        assert r.filled == 0.0
        assert "Insufficient liquidity" in r.error

    def test_exception_returns_error(self):
        client = _client()
        client.place_market_order.side_effect = RuntimeError("boom")
        r = sell_via_clob(client, "token123", 5.0, 0.5)
        assert r.order_id is None
        assert r.filled == 0.0
        assert "boom" in r.error

    # ---- accepted fills ----

    def test_successful_full_fill(self):
        client = _client()
        client.place_market_order.return_value = _accepted("0xabc123", 5.0)
        r = sell_via_clob(client, "token123", 5.0, 0.5)
        assert r.order_id == "0xabc123"
        assert r.filled == 5.0
        assert r.error is None

    def test_reports_exchange_proceeds(self):
        # pUSD received comes from the fill, not shares x quoted price
        client = _client()
        client.place_market_order.return_value = _accepted("0xabc123", 5.0, 2.37)
        r = sell_via_clob(client, "token123", 5.0, 0.5)
        assert r.proceeds == 2.37

    def test_rejection_has_no_proceeds(self):
        client = _client()
        client.place_market_order.return_value = _rejected()
        assert sell_via_clob(client, "token123", 5.0, 0.5).proceeds == 0.0

    def test_partial_fill(self):
        client = _client()
        client.place_market_order.return_value = _accepted("0xabc123", 2.5)
        r = sell_via_clob(client, "token123", 5.0, 0.5)
        assert r.order_id == "0xabc123"
        assert r.filled == 2.5
        assert r.error is None

    # ---- routing: SELL / FAK / min_price ----

    def test_places_sell_fak_with_min_price(self):
        client = _client()
        client.place_market_order.return_value = _accepted()
        sell_via_clob(client, "tok", 5.0, 0.5, slippage=10)

        kwargs = client.place_market_order.call_args.kwargs
        assert kwargs["asset_id"] == "tok"
        assert kwargs["side"] == "SELL"
        assert kwargs["shares"] == 5.0
        assert kwargs["order_type"] == "FAK"
        assert kwargs["min_price"] == compute_sell_price(0.5, 10)

    # ---- floor from the order book ----

    def test_floor_sits_under_the_order_book_price(self):
        # Live 2026-11-23: mid 0.205, best bid 0.16. A floor 10% under the
        # mid (0.18) matched nothing; it has to sit under what the book pays.
        client = _client(book_price="0.16")
        client.place_market_order.return_value = _accepted()
        sell_via_clob(client, "tok", 7.0, 0.205, slippage=10)

        est = client.estimate_market_price.call_args.kwargs
        assert est["asset_id"] == "tok"
        assert est["side"] == "SELL"
        assert est["shares"] == 7.0
        # FOK: a book that can't take all 7 raises instead of quoting its
        # lowest bid (FAK would, which drops the floor to the bottom).
        assert est["order_type"] == "FOK"
        kwargs = client.place_market_order.call_args.kwargs
        assert kwargs["min_price"] == compute_sell_price(0.16, 10)

    def test_floor_falls_back_to_price_when_book_read_fails(self):
        client = _client()
        client.estimate_market_price.side_effect = RuntimeError("no book")
        client.place_market_order.return_value = _accepted()
        sell_via_clob(client, "tok", 5.0, 0.5, slippage=10)
        kwargs = client.place_market_order.call_args.kwargs
        assert kwargs["min_price"] == compute_sell_price(0.5, 10)


def test_sell_floor_never_above_the_book_price():
    # The floor comes from real bids now. Bids under a cent exist only on
    # 0.001-tick books, where a 0.01 floor would never fill.
    assert compute_sell_price(0.70, 10) == 0.63
    assert compute_sell_price(0.005, 10, tick_size=0.001) == 0.004
    assert compute_sell_price(0.0005, 10, tick_size=0.001) == 0.001  # lowest tick
    # Rounded down, not to the nearest cent: 0.029 * 0.9 = 0.0261 -> 0.02.
    assert compute_sell_price(0.029, 10) == 0.02
    assert compute_sell_price(0.029, 10, tick_size=0.001) == 0.026


def test_sell_floor_stays_on_the_markets_tick_grid():
    # A sub-cent fallback price on a 0.01-tick market used to land on the
    # 0.001 grid (0.004), which the SDK rejects. The lowest valid is 0.01.
    assert compute_sell_price(0.005, 10, tick_size=0.01) == 0.01
    assert compute_sell_price(0.55, 10, tick_size=0.1) == 0.4
    # Never above 1 - tick, never below tick
    assert compute_sell_price(0.9999, 10, tick_size=0.1) == 0.8
    assert compute_sell_price(0.01, 50, tick_size=0.1) == 0.1


# ── "delayed" orders: accepted without fill amounts ─────────────────────


def _delayed() -> MagicMock:
    r = _accepted("0xdelayed", 0, 0)
    r.status = "delayed"
    return r


def _order(status: str, matched: str, price: str = "0.45") -> MagicMock:
    o = MagicMock()
    o.status = status
    o.size_matched = Decimal(matched)
    o.price = Decimal(price)
    o.id = "0xdelayed"
    o.asset_id = "tok"
    o.associate_trades = ["t1"]
    return o


def _trades(client, shares: float, price: float, status: str = "CONFIRMED") -> None:
    """The delayed order's trade records: one maker filled at `price`."""
    maker = MagicMock(asset_id="tok", price=price, matched_amount=shares)
    trade = MagicMock(taker_order_id="0xdelayed", maker_orders=[maker], status=status)
    client.list_account_trades.return_value = [MagicMock(items=[trade])]


def _no_wait(monkeypatch, timeout: float = 15.0):
    import core.trading.clob as clob

    monkeypatch.setattr(clob, "_sleep", lambda s: None)
    monkeypatch.setattr(clob, "DELAYED_FILL_TIMEOUT_S", timeout)


def test_delayed_order_is_polled_for_its_fill(monkeypatch):
    from polymarket.errors import RequestRejectedError

    _no_wait(monkeypatch)
    client = _client()
    client.place_market_order.return_value = _delayed()
    client.get_order.side_effect = [
        RequestRejectedError("Order 0xdelayed not found", status=404),
        _order("DELAYED", "0"),
        _order("MATCHED", "5"),
    ]
    _trades(client, 5.0, 0.5)
    r = sell_via_clob(client, "tok", 5.0, 0.5, tick_size=0.01)
    assert client.get_order.call_args.kwargs == {"order_id": "0xdelayed"}
    assert r.filled == 5.0
    assert r.proceeds == 2.5  # 5 x the 0.50 it filled at, not the 0.45 floor
    assert r.pending is False and r.error is None
    assert r.status == "matched"


def test_matched_order_with_unreadable_trades_stays_pending(monkeypatch):
    # The 0.45 floor is only a lower bound on what it sold for: don't book it.
    _no_wait(monkeypatch, timeout=0.0)
    client = _client()
    client.place_market_order.return_value = _delayed()
    client.get_order.return_value = _order("MATCHED", "5")
    client.list_account_trades.side_effect = RuntimeError("data api down")
    r = sell_via_clob(client, "tok", 5.0, 0.5, tick_size=0.01)
    assert r.pending is True
    assert r.order_id == "0xdelayed"
    assert r.filled == 0.0 and r.proceeds == 0.0


def test_delayed_order_still_open_is_pending_not_unfilled(monkeypatch):
    _no_wait(monkeypatch, timeout=0.0)
    client = _client()
    client.place_market_order.return_value = _delayed()
    client.get_order.return_value = _order("DELAYED", "0")
    r = sell_via_clob(client, "tok", 5.0, 0.5, tick_size=0.01)
    assert r.pending is True
    assert r.order_id == "0xdelayed"
    assert r.filled == 0.0
    assert r.status == "delayed"
    assert "isn't known yet" in r.error


def test_delayed_order_that_ends_unmatched_is_unfilled(monkeypatch):
    _no_wait(monkeypatch)
    client = _client()
    client.place_market_order.return_value = _delayed()
    client.get_order.return_value = _order("ORDER_STATUS_CANCELED", "0")
    r = sell_via_clob(client, "tok", 5.0, 0.5, tick_size=0.01)
    assert r.pending is False
    assert r.filled == 0.0
    assert "without a fill" in r.error


def test_pending_sell_whose_trade_failed_books_no_fill():
    # Ten shares matched at 0.40, but the trade's settlement failed: the
    # shares never left the wallet and no pUSD came in.
    from core.trading.clob import resolve_order

    client = _client()
    client.get_order.return_value = _order("MATCHED", "10")
    _trades(client, 10.0, 0.4, status="FAILED")
    r = resolve_order(client, "0xdelayed")
    assert r is not None
    assert r.filled == 0.0 and r.proceeds == 0.0
    assert "without a fill" in r.error


def test_pending_sell_whose_trade_is_still_mining_stays_pending():
    from core.trading.clob import resolve_order

    client = _client()
    client.get_order.return_value = _order("MATCHED", "10")
    _trades(client, 10.0, 0.4, status="MINED")
    assert resolve_order(client, "0xdelayed") is None


# ── tick grid ──────────────────────────────────────────────────────────


def test_tick_size_read_from_the_order_book_when_not_given():
    client = _client(book_price="0.005")
    client.get_order_book.return_value.tick_size = Decimal("0.001")
    client.place_market_order.return_value = _accepted()
    sell_via_clob(client, "tok", 5.0, 0.005)
    assert client.place_market_order.call_args.kwargs["min_price"] == 0.004


def test_unreadable_book_tick_defaults_to_a_cent():
    client = _client(book_price="0.005")
    client.get_order_book.side_effect = RuntimeError("no book")
    client.place_market_order.return_value = _accepted()
    sell_via_clob(client, "tok", 5.0, 0.005)
    assert client.place_market_order.call_args.kwargs["min_price"] == 0.01


def test_live_book_tick_wins_over_a_stale_gamma_tick():
    # Gamma still says 0.01 after the book moved to 0.001: a 0.01 floor
    # would sit above the 0.008 bid and the sell would never fill.
    client = _client(book_price="0.008")
    client.get_order_book.return_value.tick_size = Decimal("0.001")
    client.place_market_order.return_value = _accepted()
    sell_via_clob(client, "tok", 5.0, 0.008, tick_size=0.01)
    assert client.place_market_order.call_args.kwargs["min_price"] == 0.007


def test_gamma_tick_used_when_the_book_tick_is_unreadable():
    client = _client(book_price="0.005")
    client.get_order_book.side_effect = RuntimeError("no book")
    client.place_market_order.return_value = _accepted()
    sell_via_clob(client, "tok", 5.0, 0.005, tick_size=0.001)
    assert client.place_market_order.call_args.kwargs["min_price"] == 0.004


class TestBuilderCode:
    """Chainstack Labs' builder code is on by default; POLY_BUILDER_CODE replaces or disables it."""

    def test_default_code_is_a_valid_bytes32(self):
        assert validate_builder_code(CHAINSTACK_LABS_BUILDER_CODE)

    def test_unset_uses_chainstack_labs_code(self, monkeypatch):
        monkeypatch.delenv("POLY_BUILDER_CODE", raising=False)
        assert builder_code() == CHAINSTACK_LABS_BUILDER_CODE

    @pytest.mark.parametrize("value", ["", "  ", "0x" + "0" * 64, "0X" + "0" * 64])
    def test_empty_or_zero_disables_it(self, monkeypatch, value):
        monkeypatch.setenv("POLY_BUILDER_CODE", value)
        assert builder_code() is None

    def test_own_code_replaces_it(self, monkeypatch):
        other = "0x" + "ab" * 32
        monkeypatch.setenv("POLY_BUILDER_CODE", f" {other} ")
        assert builder_code() == other

    def test_sell_order_carries_the_code(self, monkeypatch):
        monkeypatch.delenv("POLY_BUILDER_CODE", raising=False)
        client = _client()
        client.place_market_order.return_value = _accepted("0xabc123", 5.0)
        sell_via_clob(client, "token123", 5.0, 0.5)
        kwargs = client.place_market_order.call_args.kwargs
        assert kwargs["builder_code"] == CHAINSTACK_LABS_BUILDER_CODE

    def test_sell_order_without_code_when_disabled(self, monkeypatch):
        monkeypatch.setenv("POLY_BUILDER_CODE", "")
        client = _client()
        client.place_market_order.return_value = _accepted("0xabc123", 5.0)
        sell_via_clob(client, "token123", 5.0, 0.5)
        assert client.place_market_order.call_args.kwargs["builder_code"] is None
