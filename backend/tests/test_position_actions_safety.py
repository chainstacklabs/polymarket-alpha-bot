"""Position actions: right token, exact amounts, off the event loop, one at a time.

Also the service's display numbers that feed them (floored balances, exit
fee on shares) and the wallet's relayer-key password check.
"""

import asyncio
import threading
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch

import pytest
from polymarket import SecureClient

from core.positions.manager import (
    REDEEM_NOT_READY,
    PositionManager,
    SellResult,
    SideExitResult,
)
from core.positions.service import PositionService
from core.positions.storage import PositionEntry, PositionStorage


def _entry(**overrides) -> PositionEntry:
    base = dict(
        position_id="pos1",
        pair_id="pair1",
        entry_time="2026-11-20T00:00:00Z",
        entry_amount_per_side=10.0,
        entry_total_cost=20.0,
        target_market_id="t",
        target_position="YES",
        target_token_id="111",
        target_unwanted_token_id="112",
        target_question="T?",
        target_entry_price=0.5,
        cover_market_id="c",
        cover_position="NO",
        cover_token_id="222",
        cover_unwanted_token_id="221",
        cover_question="C?",
        cover_entry_price=0.5,
        target_split_tx="0xs1",
        cover_split_tx="0xs2",
        target_sell_proceeds=0.0,
        cover_sell_proceeds=0.0,
        target_wanted_shares=10.0,
        target_unwanted_shares=10.0,
        cover_wanted_shares=10.0,
        cover_unwanted_shares=0.0,
    )
    base.update(overrides)
    return PositionEntry(**base)


def _live(**overrides):
    base = dict(
        target_market_id="t",
        target_position="YES",
        target_token_id="111",
        target_balance=10.0,
        target_unwanted_balance=10.0,
        target_current_price=0.5,
        cover_market_id="c",
        cover_position="NO",
        cover_token_id="222",
        cover_balance=10.0,
        cover_unwanted_balance=0.0,
        cover_current_price=0.4,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _client() -> MagicMock:
    client = create_autospec(SecureClient, instance=True)
    client.estimate_market_price.return_value = 0.5
    resp = MagicMock(ok=True, order_id="0xo", making_amount=4.99, taking_amount=2.0)
    resp.status = "matched"
    client.place_market_order.return_value = resp
    client.merge_positions.return_value.wait.return_value.transaction_hash = "0xm"
    return client


def _manager(tmp_path, live):
    storage = PositionStorage(tmp_path / "positions.json")
    storage.add(_entry())
    service = MagicMock()
    service.get_position.return_value = live
    # A fresh lookup would give another ID than the one the balance came from.
    service.get_market_token_ids.return_value = ("fresh-yes", "fresh-no")
    service.unwanted_token_id.side_effect = lambda e, side: e[
        f"{side}_unwanted_token_id"
    ]
    service.fee_stub.return_value = {}
    return PositionManager(MagicMock(), storage, service), storage


def _run(coro, client):
    with patch("core.trading.secure_client.get_secure_client", return_value=client):
        return asyncio.run(coro)


# ── sells ───────────────────────────────────────────────────────────────


def test_unwanted_sell_uses_the_token_the_balance_was_read_for(tmp_path):
    pm, _ = _manager(tmp_path, _live())
    client = _client()
    _run(pm.sell_position_tokens("pos1", "target", "unwanted"), client)
    assert client.place_market_order.call_args.kwargs["asset_id"] == "112"
    pm.service.get_market_token_ids.assert_not_called()


def test_full_balance_sell_never_asks_for_more_than_held(tmp_path):
    pm, _ = _manager(tmp_path, _live(target_balance=4.999951))
    client = _client()
    _run(pm.sell_position_tokens("pos1", "target", "wanted"), client)
    assert client.place_market_order.call_args.kwargs["shares"] == 4.99


def test_sell_runs_off_the_event_loop_and_closes_its_client(tmp_path):
    pm, _ = _manager(tmp_path, _live())
    client = _client()
    threads = []

    def place(**kwargs):
        threads.append(threading.current_thread())
        return client.place_market_order.return_value

    client.place_market_order.side_effect = place
    _run(pm.sell_position_tokens("pos1", "target", "wanted"), client)
    assert threads and threads[0] is not threading.main_thread()
    client.close.assert_called_once()


def test_pending_sell_changes_nothing_and_says_so(tmp_path):
    from core.trading.clob import ClobSell

    pm, storage = _manager(tmp_path, _live())
    before = storage.get("pos1")
    pending = ClobSell(order_id="0xd", pending=True, status="delayed", error="x")
    with patch("core.trading.clob.sell_via_clob", return_value=pending):
        result = _run(pm.sell_position_tokens("pos1", "target", "unwanted"), _client())
    assert result.pending is True and result.order_status == "delayed"
    assert result.success is False
    after = storage.get("pos1")
    # Nothing booked yet; the order is kept so its fill can be booked later.
    assert after.pop("pending_sells") == [
        {"order_id": "0xd", "side": "target", "role": "unwanted"}
    ]
    before.pop("pending_sells")
    assert after == before


# ── merge ───────────────────────────────────────────────────────────────


def test_merge_uses_exact_base_units_and_closes_its_client():
    pm = PositionManager(MagicMock(), MagicMock(), MagicMock())
    client = _client()
    with patch("core.trading.secure_client.get_secure_client", return_value=client):
        tx, error = pm._merge_tokens("0xcond", 8.2)
    assert (tx, error) == ("0xm", None)
    assert client.merge_positions.call_args.kwargs["amount"] == 8_200_000
    client.close.assert_called_once()


def test_merge_runs_off_the_event_loop(tmp_path):
    pm, storage = _manager(tmp_path, _live(target_unwanted_balance=4.999951))
    pm._get_market_info = AsyncMock(return_value={"conditionId": "0xc"})
    threads = []

    def merge(condition_id, amount):
        threads.append(threading.current_thread())
        return "0xm", None

    pm._merge_tokens = merge
    result = _run(pm.merge_position_tokens("pos1", "target"), _client())
    assert threads and threads[0] is not threading.main_thread()
    assert result.merged_amount == 4.999951
    assert storage.get("pos1")["realized_proceeds"] == pytest.approx(5.0, abs=1e-4)


# ── exit message ────────────────────────────────────────────────────────


def test_exit_message_counts_unwanted_tokens_sold(tmp_path):
    pm, _ = _manager(tmp_path, _live())
    pm._exit_side = AsyncMock(
        side_effect=[
            SideExitResult(merged=2.0, sold_unwanted=5.0, recovered=4.0),
            SideExitResult(sold_wanted=3.0, recovered=1.2),
        ]
    )
    result = asyncio.run(pm.exit_position("pos1"))
    assert result.message == (
        "Target: merged $2.00; Target: sold 5.0 unwanted tokens; Cover: sold 3.0 tokens"
    )


def test_exit_reports_a_delayed_sell_as_pending(tmp_path):
    pm, _ = _manager(tmp_path, _live())
    pm.sell_position_tokens = AsyncMock(
        return_value=SellResult(
            success=False,
            token_id="111",
            amount=0.0,
            order_id="0xd",
            filled=False,
            recovered_value=0.0,
            error="Order delayed: fill not known yet",
            pending=True,
            order_status="delayed",
        )
    )
    side = asyncio.run(pm._exit_side("pos1", "target", 10.0, 0.0, slippage=10))
    assert side.pending and side.sold_wanted == 0
    assert not asyncio.run(pm._exit_side("pos1", "cover", 0.0, 0.0, 10)).pending


# ── redeem right after resolution (Gamma not closed yet) ────────────────


def _redeem_manager(tmp_path, protocol: str):
    storage = PositionStorage(tmp_path / "positions.json")
    storage.add(_entry(target_protocol=protocol))
    service = MagicMock()
    service.is_mine.return_value = True
    service.allocated_balances.return_value = {
        "target_wanted": 10.0,
        "target_unwanted": 0.0,
        "cover_wanted": 0.0,
        "cover_unwanted": 0.0,
    }
    service.condition_id.return_value = "0xcond"
    service.leg_payout_rates.side_effect = lambda e, side: (
        (1.0, 0.0) if side == "target" else None
    )
    service.leg_holders.return_value = [(storage.get("pos1"), "target")]
    service.leg_token_id.side_effect = lambda e, side, role: (
        "111" if role == "wanted" else "112"
    )
    pm = PositionManager(MagicMock(), storage, service)
    client = _client()
    pm._client = lambda: client
    return pm, storage, client


def _gamma_lag(**kwargs):
    if "condition_id" in kwargs:
        from polymarket.errors import UserInputError

        raise UserInputError("No market found for condition 0xcond")
    if kwargs["position_id"] == "112":
        from polymarket.errors import UserInputError

        raise UserInputError("Position has no balance to redeem")
    handle = MagicMock()
    handle.wait.return_value.transaction_hash = f"0xr-{kwargs['position_id']}"
    return handle


def test_v1_redeem_before_gamma_closes_says_retry_shortly(tmp_path):
    pm, storage, client = _redeem_manager(tmp_path, "v1")
    client.redeem_positions.side_effect = _gamma_lag
    result = asyncio.run(pm.redeem_position("pos1"))
    assert result.success is False
    assert REDEEM_NOT_READY in result.error
    assert storage.get("pos1")["realized_proceeds"] == 0.0
    client.close.assert_called_once()


def test_v2_redeem_before_gamma_closes_goes_by_position_id(tmp_path):
    pm, storage, client = _redeem_manager(tmp_path, "v2")
    client.redeem_positions.side_effect = _gamma_lag
    result = asyncio.run(pm.redeem_position("pos1"))
    assert result.success is True
    assert result.tx_hashes == ["0xr-111"]  # the unheld outcome is skipped
    assert result.payout == pytest.approx(10.0)
    assert storage.get("pos1")["realized_proceeds"] == pytest.approx(10.0)


# ── service: what the actions read ──────────────────────────────────────


def _service(tmp_path, chain: dict, fee_stub: dict, **entry) -> PositionService:
    storage = PositionStorage(tmp_path / "svc.json")
    storage.add(_entry(**{"target_unwanted_shares": 0.0, **entry}))
    svc = PositionService(storage=storage, wallet=MagicMock())
    svc._bulk_fetch_fee_stubs = lambda ids: None
    svc._fee_cache = {"t": fee_stub, "c": fee_stub}
    svc._get_current_price = lambda market_id, position: 0.5
    svc.leg_payout_rates = lambda entry, side: None
    svc._get_balances_batch = lambda ids, protocols=None: [
        chain.get(t, 0.0) for t in ids
    ]
    return svc


def test_balances_are_floored_not_rounded_up(tmp_path):
    svc = _service(tmp_path, {"111": 4.999951, "222": 10.0}, {"feesEnabled": False})
    [p] = svc._enrich_positions(svc.storage.load_all())
    assert p.target_balance == 4.999951  # round(.., 4) gave 5.0


def test_exit_fee_estimate_is_charged_on_shares(tmp_path):
    chain = {"111": 10.0, "222": 10.0}
    free = _service(tmp_path / "a", chain, {"feesEnabled": False})
    fee = {"feesEnabled": True, "feeSchedule": {"rate": 0.05, "exponent": 1}}
    paid = _service(tmp_path / "b", chain, fee)
    [p_free] = free._enrich_positions(free.storage.load_all())
    [p_paid] = paid._enrich_positions(paid.storage.load_all())
    # 10 shares at 0.5 per leg: 10 x 0.05 x 0.5 x 0.5 = 0.125 (dollars as
    # the size gave 0.0625).
    assert p_free.current_value - p_paid.current_value == pytest.approx(0.25)


def test_exit_fee_estimate_skips_shares_that_merge(tmp_path):
    # Target holds 10 wanted + 10 unwanted: valued as 10 merged pairs, which
    # need no sale. Only the cover leg's 10 shares pay a fee (0.125).
    chain = {"111": 10.0, "112": 10.0, "222": 10.0}
    fee = {"feesEnabled": True, "feeSchedule": {"rate": 0.05, "exponent": 1}}
    free = _service(
        tmp_path / "a", chain, {"feesEnabled": False}, target_unwanted_shares=10.0
    )
    paid = _service(tmp_path / "b", chain, fee, target_unwanted_shares=10.0)
    [p_free] = free._enrich_positions(free.storage.load_all())
    [p_paid] = paid._enrich_positions(paid.storage.load_all())
    assert p_free.current_value - p_paid.current_value == pytest.approx(0.125)


def test_listing_reads_no_split_receipts(tmp_path):
    # The CTF-ID backfill called a removed method and re-read receipts on
    # every refresh.
    svc = _service(tmp_path, {}, {"feesEnabled": False})
    svc.storage.save_all([{**asdict(_entry()), "target_ctf_token_ids": ""}])
    svc._get_web3 = MagicMock(side_effect=AssertionError("no RPC for receipts"))
    svc._enrich_positions(svc.storage.load_all())


# ── routers ─────────────────────────────────────────────────────────────


def _actions_app(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from server.routers import position_actions, positions

    pm, _ = _manager(tmp_path, _live())
    pm.wallet.is_unlocked = True
    monkeypatch.setattr(position_actions, "get_manager", lambda: pm)
    monkeypatch.setattr(position_actions, "get_service", lambda: pm.service)
    app = FastAPI()
    app.include_router(positions.router, prefix="/positions")
    app.include_router(position_actions.router, prefix="/positions")
    return TestClient(app), pm


@pytest.mark.parametrize(
    "path, body",
    [
        ("exit", {}),
        ("redeem", None),
        ("merge", {"side": "target"}),
        ("retry", {}),
        ("sell", {"side": "target", "token_type": "wanted"}),
    ],
)
def test_second_action_on_a_busy_position_is_409(monkeypatch, tmp_path, path, body):
    from core.trading.locks import position_lock

    http, pm = _actions_app(monkeypatch, tmp_path)
    lock = position_lock("pos1")
    asyncio.run(lock.acquire())
    try:
        r = http.post(f"/positions/pos1/{path}", json=body)
    finally:
        lock.release()
    assert r.status_code == 409
    pm.service.get_position.assert_not_called()


def test_manual_position_create_route_is_gone(monkeypatch, tmp_path):
    http, _ = _actions_app(monkeypatch, tmp_path)
    assert http.post("/positions", json={"pair_id": "p"}).status_code == 405


def test_set_relayer_with_a_wrong_password_is_401_and_changes_nothing(
    monkeypatch, tmp_path
):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from core.wallet.manager import WalletManager
    from core.wallet.storage import WalletStorage
    from server.routers import wallet as wallet_router

    wm = WalletManager(WalletStorage(tmp_path / "wallet.enc"), "http://rpc")
    wm.generate("right-password", relayer_api_key="rk-old", relayer_address="0xR")
    before = wm.storage.load()
    monkeypatch.setattr(wallet_router, "get_wallet_manager", lambda: wm)
    app = FastAPI()
    app.include_router(wallet_router.router, prefix="/wallet")
    http = TestClient(app)

    body = {"relayer_api_key": "rk-new", "relayer_address": "0xR"}
    r = http.post("/wallet/set-relayer", json={**body, "password": "wrong"})
    assert r.status_code == 401
    assert wm.storage.load() == before
    assert wm.storage.decrypt_relayer_key("right-password") == "rk-old"

    r = http.post("/wallet/set-relayer", json={**body, "password": "right-password"})
    assert r.status_code == 200
    assert wm.storage.decrypt_relayer_key("right-password") == "rk-new"


# ── resolved legs: never sell on CLOB or merge ──────────────────────────


@pytest.mark.parametrize("side", ["target", "cover"])
@pytest.mark.parametrize("token_type", ["wanted", "unwanted"])
def test_resolved_leg_refuses_clob_sell(tmp_path, side, token_type):
    pm, storage = _manager(
        tmp_path,
        _live(
            target_resolved=(side == "target"),
            cover_resolved=(side == "cover"),
            cover_unwanted_balance=10.0,
        ),
    )
    before = storage.get("pos1")
    client = _client()
    result = _run(pm.sell_position_tokens("pos1", side, token_type), client)
    assert result.success is False
    assert "resolved" in (result.error or "").lower()
    client.place_market_order.assert_not_called()
    assert storage.get("pos1") == before


@pytest.mark.parametrize("side", ["target", "cover"])
def test_resolved_leg_refuses_merge(tmp_path, side):
    pm, storage = _manager(
        tmp_path,
        _live(
            target_resolved=(side == "target"),
            cover_resolved=(side == "cover"),
            cover_unwanted_balance=10.0,
        ),
    )
    before = storage.get("pos1")
    pm._get_market_info = AsyncMock(side_effect=AssertionError("must not query market info"))
    result = _run(pm.merge_position_tokens("pos1", side), _client())
    assert result.success is False
    assert "resolved" in (result.error or "").lower()
    assert storage.get("pos1") == before


def test_exit_position_skips_resolved_leg_and_exits_open_leg(tmp_path):
    pm, _ = _manager(
        tmp_path,
        _live(
            target_resolved=True,
            target_balance=10.0,
            target_unwanted_balance=0.0,
            target_current_price=0.0,
            cover_resolved=False,
            cover_balance=10.0,
            cover_unwanted_balance=0.0,
            cover_current_price=0.88,
        ),
    )
    client = _client()
    result = _run(pm.exit_position("pos1", slippage=10), client)
    assert result.success is True
    assert result.target.error is None
    assert result.target.sold_wanted == 0
    assert result.cover.sold_wanted == pytest.approx(4.99)
    assert client.place_market_order.call_count == 1
    assert client.place_market_order.call_args.kwargs["asset_id"] == "222"
    assert "Target: already resolved" in result.message


def test_retry_pending_sells_skips_resolved_leg(tmp_path):
    pm, _ = _manager(
        tmp_path,
        _live(
            target_resolved=True,
            target_unwanted_balance=10.0,
            target_current_price=0.0,
            cover_resolved=False,
            cover_unwanted_balance=10.0,
            cover_current_price=0.4,
        ),
    )
    client = _client()
    result = _run(pm.retry_pending_sells("pos1", slippage=10), client)
    assert result["success"] is True
    assert result["target_result"] is None
    assert result["cover_result"]["success"] is True
    assert client.place_market_order.call_count == 1
    assert client.place_market_order.call_args.kwargs["asset_id"] == "221"
