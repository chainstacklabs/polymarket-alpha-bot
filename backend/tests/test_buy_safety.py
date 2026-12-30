"""Buy-pair safety: checks before spending, never losing a done split.

- Every refusal (untradable market, share minimum, thin book, low pUSD)
  happens before the first split.
- Once a split went through, nothing raises: the leg's result carries the
  split tx and token IDs, and the router records the position.
"""

import asyncio
from decimal import Decimal
from unittest.mock import MagicMock, create_autospec, patch

import pytest
from polymarket import SecureClient

from core.trading.executor import MarketInfo, TradingExecutor
from core.wallet.manager import WalletBalances, WalletManager


def _market(market_id: str, **overrides) -> MarketInfo:
    base = dict(
        market_id=market_id,
        question=f"{market_id}?",
        condition_id=f"0xcond-{market_id}",
        yes_token_id=f"{market_id}-yes",
        no_token_id=f"{market_id}-no",
        yes_price=0.6,
        no_price=0.4,
        tick_size=0.01,
    )
    base.update(overrides)
    return MarketInfo(**base)


def _client() -> MagicMock:
    client = create_autospec(SecureClient, instance=True)
    client.split_position.return_value.wait.return_value.transaction_hash = "0xsplit"
    client.estimate_market_price.return_value = Decimal("0.4")
    resp = MagicMock(ok=True, order_id="0xo", making_amount=10.0, taking_amount=3.9)
    resp.status = "matched"
    client.place_market_order.return_value = resp
    return client


def _executor(markets: dict, pusd: float = 100.0):
    wallet = MagicMock(spec=WalletManager)
    wallet.is_unlocked = True
    wallet.get_balances.return_value = WalletBalances(pol=0.0, pusd=pusd)
    ex = TradingExecutor(wallet)
    fetched: list[str] = []

    async def info(market_id):
        fetched.append(market_id)
        return markets[market_id]

    ex.get_market_info = info
    return ex, fetched


def _buy(ex, client, amount=10.0, **kwargs):
    args = dict(
        pair_id="p",
        target_market_id="t",
        target_position="YES",
        cover_market_id="c",
        cover_position="NO",
        amount_per_position=amount,
    )
    args.update(kwargs)
    with patch("core.trading.secure_client.get_secure_client", return_value=client):
        return asyncio.run(ex.buy_pair(**args))


MARKETS = {"t": _market("t"), "c": _market("c")}


# ── refusals before any split ───────────────────────────────────────────


@pytest.mark.parametrize(
    "flags, reason",
    [
        ({"closed": True}, "closed"),
        ({"active": False}, "not active"),
        ({"accepting_orders": False}, "not accepting orders"),
    ],
)
def test_untradable_market_is_refused_before_splitting(flags, reason):
    ex, _ = _executor({"t": _market("t"), "c": _market("c", **flags)})
    client = _client()
    with pytest.raises(ValueError, match=reason):
        _buy(ex, client)
    client.split_position.assert_not_called()


def test_amount_under_the_share_minimum_is_refused():
    ex, _ = _executor(MARKETS)
    client = _client()
    with pytest.raises(ValueError, match="at least 5"):
        _buy(ex, client, amount=3.0)
    client.split_position.assert_not_called()


def test_thin_book_for_the_unwanted_side_is_refused_before_splitting():
    # Falling back to the Gamma mid put the floor above every bid: the split
    # went through and the unwanted side never sold.
    ex, _ = _executor(MARKETS)
    client = _client()
    client.estimate_market_price.side_effect = [Decimal("0.4"), RuntimeError("thin")]
    with pytest.raises(ValueError, match="Nothing was bought"):
        _buy(ex, client)
    client.split_position.assert_not_called()
    client.close.assert_called_once()


def test_taker_fee_is_not_charged_up_front():
    # The fee comes out of the sale proceeds: 2 x 10 pUSD is enough.
    fees = {"fees_enabled": True, "fee_schedule": {"rate": 0.05, "exponent": 1}}
    ex, _ = _executor({"t": _market("t", **fees), "c": _market("c", **fees)}, pusd=20.0)
    result = _buy(ex, _client())
    assert result.target.split_tx and result.cover.split_tx


def test_low_pusd_is_refused():
    ex, _ = _executor(MARKETS, pusd=19.99)
    client = _client()
    with pytest.raises(ValueError, match="need 20.00"):
        _buy(ex, client)
    client.split_position.assert_not_called()


def test_lowercase_position_buys_and_tracks_the_same_side():
    ex, _ = _executor(MARKETS)
    result = _buy(ex, _client(), target_position="yes")
    assert result.target.position == "YES"
    assert result.target.wanted_token_id == "t-yes"


# ── a done split is never lost ──────────────────────────────────────────


def test_split_amount_is_exact_and_the_sell_never_exceeds_it():
    ex, _ = _executor(MARKETS)
    client = _client()
    _buy(ex, client, amount=8.2)
    amounts = [c.kwargs["amount"] for c in client.split_position.call_args_list]
    assert amounts == [8_200_000, 8_200_000]  # int(8.2 * 1e6) was 8199999
    shares = [c.kwargs["shares"] for c in client.place_market_order.call_args_list]
    assert shares == [8.2, 8.2]


def test_cover_leg_reuses_market_info_and_survives_a_sell_crash():
    ex, fetched = _executor(MARKETS)
    client = _client()
    calls = {"n": 0}

    def sell(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("boom")
        from core.trading.clob import ClobSell

        return ClobSell(order_id="0xo", filled=10.0, proceeds=3.9)

    with patch("core.trading.clob.sell_via_clob", side_effect=sell):
        result = _buy(ex, client)

    assert fetched == ["t", "c"]  # no Gamma re-fetch per leg
    assert result.cover.split_tx == "0xsplit"
    assert result.cover.wanted_token_id == "c-no"
    assert result.cover.unwanted_token_id == "c-yes"
    assert "boom" in result.cover.error
    assert result.total_spent == 20.0


def test_failed_final_balance_read_does_not_hide_the_trade():
    ex, _ = _executor(MARKETS)
    ex.wallet.get_balances.side_effect = [
        WalletBalances(pol=0.0, pusd=100.0),
        RuntimeError("rpc down"),
    ]
    client = _client()
    result = _buy(ex, client)
    assert result.success
    assert result.final_balances == {}
    client.close.assert_called_once()


def test_failed_split_costs_nothing():
    ex, _ = _executor(MARKETS)
    client = _client()
    client.split_position.side_effect = [
        client.split_position.return_value,
        RuntimeError("relayer down"),
    ]
    result = _buy(ex, client)
    assert result.target.split_tx and not result.cover.split_tx
    assert result.total_spent == 10.0


def test_split_wait_timeout_is_unconfirmed_not_failed():
    """The SDK's TimeoutError means the relayer hasn't decided yet: the split
    may still go through. Keep its transaction ID and split nothing more."""
    from polymarket.errors import TimeoutError as SdkTimeout

    ex, _ = _executor(MARKETS)
    client = _client()
    handle = client.split_position.return_value
    handle.transaction_id = "rtx-1"
    handle.wait.side_effect = SdkTimeout("Timed out waiting for transaction rtx-1")
    result = _buy(ex, client)
    client.split_position.assert_called_once()  # the cover leg wasn't split
    assert result.target.split_unconfirmed == "rtx-1"
    assert "rtx-1" in result.target.error and "may still" in result.target.error
    assert not result.cover.split_tx and "target split" in result.cover.error
    assert result.success is False


def test_split_that_failed_on_chain_stays_a_zero_spend_failure():
    from polymarket.errors import TransactionFailedError

    ex, _ = _executor(MARKETS)
    client = _client()
    client.split_position.return_value.wait.side_effect = TransactionFailedError(
        "reverted"
    )
    result = _buy(ex, client)
    assert result.target.split_unconfirmed is None
    assert result.target.error == "Split failed: reverted"
    assert result.total_spent == 0.0


def test_sdk_calls_run_off_the_event_loop():
    import threading

    ex, _ = _executor(MARKETS)
    client = _client()
    threads = []

    def wait():
        threads.append(threading.current_thread())
        return MagicMock(transaction_hash="0xsplit")

    client.split_position.return_value.wait.side_effect = wait
    _buy(ex, client)
    assert threads and all(t is not threading.main_thread() for t in threads)


# ── router: validation, recording, busy ─────────────────────────────────


def _app(monkeypatch, tmp_path, ex):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from core.positions import storage as storage_mod
    from server.routers import trading

    monkeypatch.setattr(trading, "get_wallet_manager", lambda: ex.wallet)
    monkeypatch.setattr(trading, "TradingExecutor", lambda wallet: ex)
    store = storage_mod.PositionStorage(tmp_path / "positions.json")
    monkeypatch.setattr(storage_mod, "PositionStorage", lambda: store)
    app = FastAPI()
    app.include_router(trading.router, prefix="/trading")
    return TestClient(app), store


BODY = {
    "pair_id": "p",
    "target_market_id": "t",
    "target_position": "yes",
    "cover_market_id": "c",
    "cover_position": "NO",
    "amount_per_position": 10,
}


def test_request_validation(monkeypatch, tmp_path):
    ex, _ = _executor(MARKETS)
    http, _ = _app(monkeypatch, tmp_path, ex)
    for bad in ({"amount_per_position": 0}, {"target_position": "maybe"}):
        assert http.post("/trading/buy-pair", json={**BODY, **bad}).status_code == 422


def test_position_recorded_when_a_leg_breaks_after_its_split(monkeypatch, tmp_path):
    ex, _ = _executor(MARKETS)
    ex.wallet.get_balances.side_effect = [
        WalletBalances(pol=0.0, pusd=100.0),
        RuntimeError("rpc down"),
    ]
    http, store = _app(monkeypatch, tmp_path, ex)
    client = _client()
    client.place_market_order.side_effect = [
        client.place_market_order.return_value,
        RuntimeError("geo"),
    ]
    with patch("core.trading.secure_client.get_secure_client", return_value=client):
        r = http.post("/trading/buy-pair", json=BODY)
    assert r.status_code == 200
    body = r.json()
    assert body["target"]["position"] == "YES"
    assert body["cover"]["split_tx"] == "0xsplit"
    assert any("Cover CLOB sell failed" in w for w in body["warnings"])
    [entry] = store.load_all()
    assert entry["target_position"] == "YES"
    assert entry["target_token_id"] == "t-yes"  # lowercase used to track NO
    assert entry["cover_split_tx"] == "0xsplit"
    assert entry["cover_unwanted_shares"] == 10.0  # its sell failed
    assert entry["target_unwanted_shares"] == 0.0


def test_pending_sell_is_reported_as_pending(monkeypatch, tmp_path):
    from core.trading.clob import ClobSell

    ex, _ = _executor(MARKETS)
    http, store = _app(monkeypatch, tmp_path, ex)
    pending = ClobSell(
        order_id="0xd", pending=True, status="delayed", error="not known yet"
    )
    with (
        patch("core.trading.secure_client.get_secure_client", return_value=_client()),
        patch("core.trading.clob.sell_via_clob", return_value=pending),
    ):
        body = http.post("/trading/buy-pair", json=BODY).json()
    assert body["target"]["pending"] is True
    assert body["target"]["order_status"] == "delayed"
    assert body["target"]["clob_filled"] is False
    assert any("CLOB sell pending" in w for w in body["warnings"])
    assert not any("You hold both" in w for w in body["warnings"])
    # Kept so the fill is booked once it settles (reconcile_pending_sells).
    [entry] = store.load_all()
    assert entry["pending_sells"] == [
        {"order_id": "0xd", "side": "target", "role": "unwanted"},
        {"order_id": "0xd", "side": "cover", "role": "unwanted"},
    ]


def test_second_buy_while_one_runs_is_409(monkeypatch, tmp_path):
    from core.trading.locks import buy_lock

    ex, _ = _executor(MARKETS)
    http, _ = _app(monkeypatch, tmp_path, ex)
    lock = buy_lock()
    asyncio.run(lock.acquire())
    try:
        assert http.post("/trading/buy-pair", json=BODY).status_code == 409
    finally:
        lock.release()


def test_untradable_market_is_400(monkeypatch, tmp_path):
    ex, _ = _executor({"t": _market("t", closed=True), "c": _market("c")})
    http, store = _app(monkeypatch, tmp_path, ex)
    with patch("core.trading.secure_client.get_secure_client", return_value=_client()):
        r = http.post("/trading/buy-pair", json=BODY)
    assert r.status_code == 400
    assert "closed" in r.json()["detail"]
    assert store.load_all() == []


def test_estimate_does_not_require_fees_up_front(monkeypatch, tmp_path):
    fees = {"fees_enabled": True, "fee_schedule": {"rate": 0.05, "exponent": 1}}
    ex, _ = _executor({"t": _market("t", **fees), "c": _market("c", **fees)}, pusd=20.0)
    http, _ = _app(monkeypatch, tmp_path, ex)
    body = http.post("/trading/buy-pair/estimate", json=BODY).json()
    # Each unwanted side: 10 shares at 0.4 -> 10 x 0.05 x 0.4 x 0.6 = 0.12
    assert body["expected_fees"] == pytest.approx(0.24)
    assert body["sufficient_balance"] is True


def test_estimate_without_a_wallet_is_400(monkeypatch, tmp_path):
    ex, _ = _executor(MARKETS)
    ex.wallet.address = None
    ex.wallet.get_balances.side_effect = ValueError("No wallet configured")
    http, _ = _app(monkeypatch, tmp_path, ex)
    r = http.post("/trading/buy-pair/estimate", json=BODY)
    assert r.status_code == 400
    assert r.json()["detail"] == "No wallet configured"


def test_estimate_quotes_no_sale_fees_for_a_split_only_buy(monkeypatch, tmp_path):
    # skip_clob_sell places no sell, so no taker fee can be charged.
    fees = {"fees_enabled": True, "fee_schedule": {"rate": 0.05, "exponent": 1}}
    ex, _ = _executor({"t": _market("t", **fees), "c": _market("c", **fees)}, pusd=20.0)
    http, _ = _app(monkeypatch, tmp_path, ex)
    body = http.post(
        "/trading/buy-pair/estimate", json={**BODY, "skip_clob_sell": True}
    ).json()
    assert body["expected_fees"] == 0.0
    assert body["net_cost"] == pytest.approx(20.0)
