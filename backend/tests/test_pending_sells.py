"""Sells reported pending ("delayed", unsettled after polling) are booked
once they settle: the order ID is kept, and each fill counts once."""

from unittest.mock import MagicMock, patch

from core.positions.manager import PositionManager
from core.positions.service import allocate_shared, share_claim
from core.positions.storage import PositionEntry, PositionStorage
from core.trading.clob import ClobSell


def _entry(position_id: str = "pos1") -> PositionEntry:
    return PositionEntry(
        position_id=position_id,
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


def _manager(tmp_path, *entries):
    storage = PositionStorage(tmp_path / "positions.json")
    for entry in entries or (_entry(),):
        storage.add(entry)
    service = MagicMock()
    service.fee_stub.return_value = {}
    return PositionManager(MagicMock(), storage, service), storage


def _reconcile(pm, outcome, position_id=None):
    with (
        patch("core.trading.secure_client.get_secure_client", return_value=MagicMock()),
        patch("core.trading.clob.resolve_order", return_value=outcome) as resolve,
    ):
        settled = pm.reconcile_pending_sells(position_id)
    return settled, resolve


def test_late_fill_is_booked_once(tmp_path):
    pm, storage = _manager(tmp_path)
    storage.add_pending_sell("pos1", "target", "unwanted", "0xd")
    fill = ClobSell(order_id="0xd", filled=10.0, proceeds=3.9, status="matched")

    settled, resolve = _reconcile(pm, fill)
    assert settled == 1
    assert resolve.call_args.args[1] == "0xd"
    p = storage.get("pos1")
    assert p["target_unwanted_shares"] == 0.0
    assert p["target_sell_proceeds"] == 3.9
    assert p["target_clob_filled"] is True
    assert p["target_clob_order_id"] == "0xd"
    assert p["pending_sells"] == []

    # Again (a retry, or two refreshes at once): nothing is booked twice.
    assert _reconcile(pm, fill)[0] == 0
    assert not storage.settle_pending_sell("pos1", "0xd", 10.0, 3.9)
    assert storage.get("pos1") == p


def test_late_fill_of_a_wanted_sell_is_realized(tmp_path):
    pm, storage = _manager(tmp_path)
    storage.add_pending_sell("pos1", "cover", "wanted", "0xw")
    _reconcile(pm, ClobSell(order_id="0xw", filled=4.0, proceeds=2.0))
    p = storage.get("pos1")
    assert p["cover_wanted_shares"] == 6.0
    assert p["realized_proceeds"] == 2.0
    assert p["cover_sell_proceeds"] == 0.0


def test_order_that_ended_unfilled_clears_pending_only(tmp_path):
    pm, storage = _manager(tmp_path)
    storage.add_pending_sell("pos1", "target", "unwanted", "0xd")
    before = storage.get("pos1")
    _reconcile(pm, ClobSell(order_id="0xd", status="canceled", error="no fill"))
    after = storage.get("pos1")
    assert after.pop("pending_sells") == []
    before.pop("pending_sells")
    assert after == before


def test_unresolved_order_stays_pending(tmp_path):
    pm, storage = _manager(tmp_path)
    storage.add_pending_sell("pos1", "target", "unwanted", "0xd")
    assert _reconcile(pm, None)[0] == 0
    assert storage.pending_sells() == [
        ("pos1", {"order_id": "0xd", "side": "target", "role": "unwanted"})
    ]


def test_shared_balance_follows_the_booked_fill(tmp_path):
    # Two positions each claim 10 unwanted shares of one token; the first's
    # late fill leaves 10 in the wallet. Once booked, they get 0 and 10.
    pm, storage = _manager(tmp_path, _entry(position_id="a"), _entry(position_id="b"))
    storage.add_pending_sell("a", "target", "unwanted", "0xa")
    _reconcile(pm, ClobSell(order_id="0xa", filled=10.0, proceeds=3.9))
    claims = [share_claim(storage.get(pid), "target", "unwanted") for pid in "ab"]
    assert allocate_shared(10.0, claims) == [0.0, 10.0]


def test_locked_wallet_leaves_pending_sells_alone(tmp_path):
    pm, storage = _manager(tmp_path)
    pm.wallet.is_unlocked = False
    storage.add_pending_sell("pos1", "target", "unwanted", "0xd")
    settled, resolve = _reconcile(pm, ClobSell(order_id="0xd", filled=10.0))
    assert settled == 0
    resolve.assert_not_called()
