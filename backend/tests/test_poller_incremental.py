"""Poller: new markets inside known events are detected and processed, work
runs off the server's event loop, and failed extractions are retried."""

import asyncio
import json
import re
import threading

import pytest

from core import incremental, market_poller
from core.state import PipelineState
from core.steps import implications, validate


@pytest.fixture
def live(tmp_path, monkeypatch):
    monkeypatch.setattr("core.state.SEED_DATA_PATH", tmp_path / "no_seed.json")
    monkeypatch.setattr("core.state.GROUPS_PATH", tmp_path / "groups.json")
    monkeypatch.setattr("core.state.PORTFOLIOS_PATH", tmp_path / "portfolios.json")
    return tmp_path


def _market(mid, bid=0.4, ask=0.42):
    return {
        "id": mid,
        "question": f"{mid} by Dec 31?",
        "slug": mid,
        "active": True,
        "closed": False,
        "version": "v1",
        "outcomePrices": '["0.41", "0.59"]',
        "bestBid": bid,
        "bestAsk": ask,
        "liquidityNum": 5000,
        "endDate": "2026-12-31T00:00:00Z",
    }


def _event(eid, title, mids):
    # Held YES ask 0.32 + Called NO ask (1 - 0.40 bid) 0.60 = 0.92 < $1
    bid, ask = (0.3, 0.32) if title == "Held" else (0.4, 0.42)
    return {
        "id": eid,
        "title": title,
        "slug": eid,
        "active": True,
        "closed": False,
        "markets": [_market(m, bid, ask) for m in mids],
    }


# ── detection ────────────────────────────────────────────────────────────


def test_detects_new_events_and_new_markets_in_known_events():
    seen = {"E1": {"a"}, "E2": {"b"}}
    events = [
        _event("E1", "Known, unchanged", ["a"]),
        _event("E2", "Known, new market", ["b", "c"]),
        _event("E3", "New", ["d"]),
        {**_event("E4", "Closed", ["e"]), "closed": True},
    ]
    found = market_poller.find_candidate_events(events, seen)
    assert [(eid, sig) for eid, sig, _ in found] == [
        ("E2", {"b", "c"}),
        ("E3", {"d"}),
    ]


def test_processing_runs_in_a_worker_thread(monkeypatch):
    threads = []

    def fake_sync(event):
        threads.append(threading.current_thread())
        return {"case": "B", "validated_pairs": 0, "portfolios": 0}

    monkeypatch.setattr(market_poller, "process_new_event_sync", fake_sync)
    service = market_poller.MarketPollingService()
    assert asyncio.run(service._process_event({"id": "E", "title": "T"})) is True
    assert threads and threads[0] is not threading.main_thread()


def test_unchanged_result_is_remembered_but_failures_are_not(monkeypatch):
    results = iter(
        [{"skipped": True, "reason": "unchanged"}, {"skipped": True, "reason": "x"}]
    )
    monkeypatch.setattr(market_poller, "process_new_event_sync", lambda e: next(results))
    service = market_poller.MarketPollingService()
    assert asyncio.run(service._process_event({"id": "E"})) is True
    assert asyncio.run(service._process_event({"id": "E"})) is False


def test_sync_entry_point_closes_its_own_llm_clients(monkeypatch):
    closed_on = []

    async def fake_process(event, state=None):
        return {"ok": event["id"]}

    async def fake_close():
        closed_on.append(threading.current_thread())

    monkeypatch.setattr(incremental, "process_new_event", fake_process)
    monkeypatch.setattr(incremental, "close_all_llm_clients", fake_close)

    async def server_loop():
        return await asyncio.to_thread(incremental.process_new_event_sync, {"id": "E"})

    assert asyncio.run(server_loop()) == {"ok": "E"}
    assert closed_on and closed_on[0] is not threading.main_thread()


# ── incremental processing ───────────────────────────────────────────────


class Scripted:
    model = "m"

    def __init__(self, fail=False):
        self.fail = fail
        self.validated = 0

    async def complete(self, messages, temperature=0.1):
        prompt = messages[0]["content"]
        if prompt.startswith("Find ONLY logically necessary"):
            if self.fail:
                raise RuntimeError("provider down")
            title = prompt.rsplit('TARGET: "', 1)[1].split('"', 1)[0]
            if title == "Held":
                return json.dumps(
                    {"implied_by": [{"group_title": "Called"}], "implies": []}
                )
            return '{"implied_by": [], "implies": []}'
        ids = re.findall(r"^### ([0-9a-f]{16})$", prompt, re.MULTILINE)
        self.validated += len(ids)
        return json.dumps(
            {
                "validations": [
                    {"pair_id": i, "is_valid": True, "viability_score": 0.95}
                    for i in ids
                ]
            }
        )


def _process(live, monkeypatch, event, llm):
    monkeypatch.setattr(implications, "get_llm_client", lambda model=None: llm)
    monkeypatch.setattr(validate, "get_llm_client", lambda model=None: llm)
    state = PipelineState(db_path=live / "state.db")
    try:
        return asyncio.run(incremental.process_new_event(event, state))
    finally:
        state.close()


def _pairs(live):
    data = json.loads((live / "portfolios.json").read_text())
    return {(p["target_market_id"], p["cover_market_id"]) for p in data["portfolios"]}


def test_new_event_then_new_market_then_unchanged(live, monkeypatch):
    _process(live, monkeypatch, _event("C", "Called", ["c1"]), Scripted())
    first = _process(live, monkeypatch, _event("H", "Held", ["h1"]), Scripted())
    assert first["case"] == "B"
    assert _pairs(live) == {("h1", "c1")}

    llm = Scripted()
    changed = _process(live, monkeypatch, _event("C", "Called", ["c1", "c2"]), llm)
    assert changed["case"] == "A"
    assert llm.validated == 1  # only the new market's pair
    assert _pairs(live) == {("h1", "c1"), ("h1", "c2")}

    again = _process(live, monkeypatch, _event("C", "Called", ["c1", "c2"]), Scripted())
    assert again == {"skipped": True, "reason": "unchanged"}


def test_market_leaving_an_event_drops_its_portfolios(live, monkeypatch):
    _process(live, monkeypatch, _event("C", "Called", ["c1", "c2"]), Scripted())
    _process(live, monkeypatch, _event("H", "Held", ["h1"]), Scripted())
    assert _pairs(live) == {("h1", "c1"), ("h1", "c2")}

    _process(live, monkeypatch, _event("C", "Called", ["c1"]), Scripted())
    assert _pairs(live) == {("h1", "c1")}


def test_failed_extraction_is_retried_on_the_next_poll(live, monkeypatch):
    _process(live, monkeypatch, _event("C", "Called", ["c1"]), Scripted())
    failed = _process(live, monkeypatch, _event("H", "Held", ["h1"]), Scripted(True))
    assert failed == {"skipped": True, "reason": "implications_failed"}

    retried = _process(live, monkeypatch, _event("H", "Held", ["h1"]), Scripted())
    assert retried["case"] == "B"
    assert _pairs(live) == {("h1", "c1")}


def test_export_lists_only_active_groups(live, monkeypatch):
    state = PipelineState(db_path=live / "state.db")
    state.add_groups([{"group_id": "OLD", "title": "Old", "markets": []}])
    state.set_active_groups([])
    state.close()
    _process(live, monkeypatch, _event("C", "Called", ["c1"]), Scripted())
    groups = json.loads((live / "groups.json").read_text())["groups"]
    assert [g["group_id"] for g in groups] == ["C"]


def test_interrupted_processing_is_finished_on_retry(live, monkeypatch):
    _process(live, monkeypatch, _event("C", "Called", ["c1"]), Scripted())
    _process(live, monkeypatch, _event("H", "Held", ["h1"]), Scripted())

    async def crash(*args, **kwargs):
        raise RuntimeError("killed mid-merge")

    real = incremental._expand_validate_merge
    monkeypatch.setattr(incremental, "_expand_validate_merge", crash)
    with pytest.raises(RuntimeError):
        _process(live, monkeypatch, _event("C", "Called", ["c1", "c2"]), Scripted())
    monkeypatch.setattr(incremental, "_expand_validate_merge", real)

    # The group already lists c2, but its processing never finished
    retried = _process(
        live, monkeypatch, _event("C", "Called", ["c1", "c2"]), Scripted()
    )
    assert retried["case"] == "A"
    assert _pairs(live) == {("h1", "c1"), ("h1", "c2")}
    again = _process(live, monkeypatch, _event("C", "Called", ["c1", "c2"]), Scripted())
    assert again == {"skipped": True, "reason": "unchanged"}


def test_seen_events_mark_unfinished_groups_for_retry(live, monkeypatch):
    state = PipelineState(db_path=live / "state.db")
    state.add_groups(
        [
            {"group_id": g, "title": g, "markets": [{"id": f"{g}1"}]}
            for g in ("done", "no_impl", "pending", "retiring", "gone")
        ]
    )
    state.add_implications(
        [{"group_id": g} for g in ("done", "pending", "retiring", "gone")], "m"
    )
    state.set_metadata(incremental.pending_key("pending"), "1")
    state.set_metadata(incremental.pending_key("retiring"), "[]")
    state.set_active_groups(["done", "no_impl", "pending"])
    state.close()
    monkeypatch.setattr(
        market_poller, "load_state", lambda: PipelineState(db_path=live / "state.db")
    )
    assert market_poller._load_seen_events() == {
        "done": {"done1"},
        "no_impl": None,
        "pending": None,
        "retiring": None,  # inactive, but its retirement never finished
    }


def _empty_book(event):
    for m in event["markets"]:
        m["bestBid"] = m["bestAsk"] = None
    return event


def test_tracked_event_without_a_book_retires_its_portfolios(live, monkeypatch):
    _process(live, monkeypatch, _event("C", "Called", ["c1"]), Scripted())
    _process(live, monkeypatch, _event("H", "Held", ["h1"]), Scripted())
    assert _pairs(live) == {("h1", "c1")}

    emptied = _empty_book(_event("C", "Called", ["c1"]))
    found = market_poller.find_candidate_events([emptied], {"C": {"c1"}})
    assert [(eid, sig) for eid, sig, _ in found] == [("C", set())]
    assert market_poller.find_candidate_events([emptied], {"C": set()}) == []
    assert market_poller.find_candidate_events([emptied], {}) == []  # never tracked

    retired = _process(live, monkeypatch, emptied, Scripted())
    assert retired["case"] == "retired"
    assert _pairs(live) == set()
    groups = json.loads((live / "groups.json").read_text())["groups"]
    assert [g["group_id"] for g in groups] == ["H"]
    again = _process(live, monkeypatch, emptied, Scripted())
    assert again == {"skipped": True, "reason": "insufficient_markets"}

    # The book comes back: the group is active again with its portfolio
    back = _process(live, monkeypatch, _event("C", "Called", ["c1"]), Scripted())
    assert back["case"] == "A"
    assert _pairs(live) == {("h1", "c1")}


def test_interrupted_market_removal_still_drops_its_portfolios(live, monkeypatch):
    _process(live, monkeypatch, _event("C", "Called", ["c1", "c2"]), Scripted())
    _process(live, monkeypatch, _event("H", "Held", ["h1"]), Scripted())
    assert _pairs(live) == {("h1", "c1"), ("h1", "c2")}

    async def crash(*args, **kwargs):
        raise RuntimeError("killed mid-merge")

    real = incremental._expand_validate_merge
    monkeypatch.setattr(incremental, "_expand_validate_merge", crash)
    with pytest.raises(RuntimeError):
        _process(live, monkeypatch, _event("C", "Called", ["c1"]), Scripted())
    monkeypatch.setattr(incremental, "_expand_validate_merge", real)

    # The saved group already lacks c2; the marker still names it
    retried = _process(live, monkeypatch, _event("C", "Called", ["c1"]), Scripted())
    assert retried["case"] == "A"
    assert _pairs(live) == {("h1", "c1")}


def test_interrupted_retirement_is_finished(live, monkeypatch):
    _process(live, monkeypatch, _event("C", "Called", ["c1"]), Scripted())
    _process(live, monkeypatch, _event("H", "Held", ["h1"]), Scripted())

    def crash(*args, **kwargs):
        raise RuntimeError("killed after the inactive flag")

    real = incremental.merge_and_save_portfolios
    monkeypatch.setattr(incremental, "merge_and_save_portfolios", crash)
    emptied = _empty_book(_event("C", "Called", ["c1"]))
    with pytest.raises(RuntimeError):
        _process(live, monkeypatch, emptied, Scripted())
    monkeypatch.setattr(incremental, "merge_and_save_portfolios", real)
    assert _pairs(live) == {("h1", "c1")}  # group inactive, portfolio left

    retired = _process(live, monkeypatch, emptied, Scripted())
    assert retired["case"] == "retired"
    assert _pairs(live) == set()
    again = _process(live, monkeypatch, emptied, Scripted())
    assert again == {"skipped": True, "reason": "insufficient_markets"}


def test_interrupted_retirement_of_a_closed_event_is_finished(live, monkeypatch):
    # Discovery lists active events only: once C closes, its interrupted
    # retirement must be finished without it.
    _process(live, monkeypatch, _event("C", "Called", ["c1"]), Scripted())
    _process(live, monkeypatch, _event("H", "Held", ["h1"]), Scripted())

    def crash(*args, **kwargs):
        raise RuntimeError("killed after the inactive flag")

    real = incremental.merge_and_save_portfolios
    monkeypatch.setattr(incremental, "merge_and_save_portfolios", crash)
    with pytest.raises(RuntimeError):
        _process(live, monkeypatch, _empty_book(_event("C", "Called", ["c1"])), Scripted())
    monkeypatch.setattr(incremental, "merge_and_save_portfolios", real)
    assert _pairs(live) == {("h1", "c1")}

    monkeypatch.setattr(
        incremental, "load_state", lambda: PipelineState(db_path=live / "state.db")
    )
    done = incremental.resume_retirements_sync()
    assert [d["group_id"] for d in done] == ["C"]
    assert _pairs(live) == set()
    assert incremental.resume_retirements_sync() == []  # marker cleared


def test_failed_event_is_retried_even_if_its_markets_change_back(monkeypatch):
    results = iter(
        [{"case": "A", "validation_failed": 1}, {"case": "A", "portfolios": 0}]
    )
    calls = []

    def fake_sync(event):
        calls.append({m["id"] for m in event["markets"]})
        return next(results)

    async def fake_fetch(client, path, params=None):
        return [events.pop(0)]

    monkeypatch.setattr(market_poller, "process_new_event_sync", fake_sync)
    monkeypatch.setattr(market_poller, "fetch_json_with_retry", fake_fetch)
    service = market_poller.MarketPollingService()
    service._seen_events = {"E": {"a"}}
    events = [
        _event("E", "T", ["a", "b"]),  # changed, validation fails
        _event("E", "T", ["a"]),  # back to the last processed set
        _event("E", "T", ["a"]),
    ]
    for _ in range(3):
        asyncio.run(service._poll_once(None))
    assert calls == [{"a", "b"}, {"a"}]  # retried, then remembered
    assert service._seen_events == {"E": {"a"}}

    emptied = _empty_book(_event("E", "T", ["a"]))
    assert market_poller.find_candidate_events([emptied], {"E": None}) != []


def test_insufficient_markets_is_remembered(monkeypatch):
    monkeypatch.setattr(
        market_poller,
        "process_new_event_sync",
        lambda e: {"skipped": True, "reason": "insufficient_markets"},
    )
    service = market_poller.MarketPollingService()
    assert asyncio.run(service._process_event({"id": "E"})) is True


class ValidationDown(Scripted):
    async def complete(self, messages, temperature=0.1):
        if not messages[0]["content"].startswith("Find ONLY logically necessary"):
            raise RuntimeError("provider down")
        return await super().complete(messages, temperature)


def test_failed_validation_is_retried_on_the_next_poll(live, monkeypatch):
    _process(live, monkeypatch, _event("C", "Called", ["c1"]), Scripted())
    failed = _process(live, monkeypatch, _event("H", "Held", ["h1"]), ValidationDown())
    assert failed["validation_failed"] == 1
    assert not (live / "portfolios.json").exists() or _pairs(live) == set()

    llm = Scripted()
    retried = _process(live, monkeypatch, _event("H", "Held", ["h1"]), llm)
    assert retried["case"] == "A" and not retried.get("validation_failed")
    assert llm.validated == 1
    assert _pairs(live) == {("h1", "c1")}
    again = _process(live, monkeypatch, _event("H", "Held", ["h1"]), Scripted())
    assert again == {"skipped": True, "reason": "unchanged"}


def test_validation_failures_are_not_marked_seen(monkeypatch):
    monkeypatch.setattr(
        market_poller,
        "process_new_event_sync",
        lambda e: {"case": "B", "validation_failed": 2},
    )
    service = market_poller.MarketPollingService()
    assert asyncio.run(service._process_event({"id": "E"})) is False
