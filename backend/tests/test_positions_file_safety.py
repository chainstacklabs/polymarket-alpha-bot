"""A corrupt positions.json must never be read as empty and then overwritten."""

import json

import pytest

from core.positions.storage import PositionEntry, PositionsFileError, PositionStorage


def _entry(pid="p1"):
    return PositionEntry(
        position_id=pid, pair_id="pair", entry_time="t", target_market_id="1",
        target_position="YES", target_token_id="11", target_question="q",
        target_entry_price=0.5, target_split_tx="0x", cover_market_id="2",
        cover_position="NO", cover_token_id="22", cover_question="q2",
        cover_entry_price=0.5, cover_split_tx="0x", entry_amount_per_side=5,
        entry_total_cost=10,
    )


@pytest.mark.parametrize("content", ["[{", '{"not": "a list"}'])
def test_unreadable_file_refuses_reads_and_writes(tmp_path, content):
    path = tmp_path / "positions.json"
    path.write_text(content)
    storage = PositionStorage(path)
    with pytest.raises(PositionsFileError):
        storage.load_all()
    with pytest.raises(PositionsFileError):
        storage.add(_entry())
    assert path.read_text() == content  # untouched


def test_saves_keep_the_last_good_copy(tmp_path):
    path = tmp_path / "positions.json"
    storage = PositionStorage(path)
    storage.add(_entry("p1"))
    storage.add(_entry("p2"))
    backup = json.loads((tmp_path / "positions.json.bak").read_text())
    assert [p["position_id"] for p in backup] == ["p1"]
    assert [p["position_id"] for p in storage.load_all()] == ["p1", "p2"]
