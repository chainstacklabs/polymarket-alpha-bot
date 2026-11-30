"""Pipeline data, pricing and run-to-run behaviour.

Covers: groups keep asks/fees and drop unpriced markets; portfolios are
priced at the ask, net of per-share fees, tiered by net return + liquidity;
"new" means "no implications yet"; closed events drop out; new markets in
known events are expanded; stale verdicts are re-checked; seed and live
exports.
"""

import asyncio
import json
import re

import pytest

from core import runner
from core.http_retry import PermanentError
from core.portfolio_metrics import classify_tier, compute_metrics, min_liquidity
from core.state import PipelineState, export_live_data
from core.steps import fetch, implications, validate
from core.steps.expand import expand_all_to_pairs, expand_to_pairs
from core.steps.groups import build_group_from_event
from core.steps.portfolios import (
    build_portfolios,
    compute_summary,
    merge_and_save_portfolios,
)

FEES = {"exponent": 1, "rate": 0.05, "takerOnly": True, "rebateRate": 0.25}


@pytest.fixture
def live(tmp_path, monkeypatch):
    """State and _live/ files in tmp_path; no seed import."""
    monkeypatch.setattr("core.state.SEED_DATA_PATH", tmp_path / "no_seed.json")
    monkeypatch.setattr("core.state.SEED_DIR", tmp_path / "seed")
    monkeypatch.setattr("core.state.GROUPS_PATH", tmp_path / "groups.json")
    monkeypatch.setattr("core.state.PORTFOLIOS_PATH", tmp_path / "portfolios.json")
    return tmp_path


def _market(mid, question, bid=0.39, ask=0.41, prices=("0.4", "0.6"), **extra):
    m = {
        "id": mid,
        "question": question,
        "slug": mid,
        "active": True,
        "closed": False,
        "version": "v1",
        "outcomePrices": json.dumps(list(prices)) if prices is not None else None,
        "bestBid": bid,
        "bestAsk": ask,
        "liquidityNum": 5000,
        "endDate": "2026-12-31T00:00:00Z",
    }
    m.update(extra)
    return m


def _event(eid, title, markets):
    return {"id": eid, "title": title, "slug": eid, "active": True, "markets": markets}


# ── groups ───────────────────────────────────────────────────────────────


def test_group_markets_carry_asks_fees_and_drop_unpriced():
    event = _event(
        "e1",
        "Event",
        [
            _market("m1", "A?", feesEnabled=True, feeSchedule=FEES),
            _market("m2", "B?", prices=None),  # v2 market with null outcomePrices
            _market("m3", "C?", bid=None, ask=1),  # empty book on both sides
            _market("m4", "D?", bid=None, ask=0.2),  # YES ask only
        ],
    )
    group = build_group_from_event(event)
    by_id = {m.id: m for m in group.markets}
    assert set(by_id) == {"m1", "m4"}
    assert (by_id["m1"].ask_yes, by_id["m1"].ask_no) == (0.41, pytest.approx(0.61))
    assert by_id["m1"].feesEnabled is True and by_id["m1"].feeSchedule == FEES
    assert (by_id["m4"].ask_yes, by_id["m4"].ask_no) == (0.2, None)
    assert by_id["m4"].feesEnabled is False and by_id["m4"].feeSchedule is None


def _tag_fetch(status):
    async def fake_fetch(client, endpoint, params=None):
        if endpoint == "/tags/slug/nope":
            raise PermanentError(f"HTTP {status}", status=status)
        return {"id": "2", "label": "Politics"}

    return fake_fetch


def test_unknown_tag_is_skipped_not_fatal(monkeypatch):
    fake_fetch = _tag_fetch(404)

    async def fake_pages(client, endpoint, base_params):
        return [_event("e1", "Event", [_market("m1", "A?")])]

    async def no_enrich(client, events):
        return events

    monkeypatch.setattr(fetch, "fetch_json_with_retry", fake_fetch)
    monkeypatch.setattr(fetch, "fetch_all_pages", fake_pages)
    monkeypatch.setattr(fetch, "enrich_fees", no_enrich)
    events = asyncio.run(fetch.fetch_events(tag_slugs="nope,politics"))
    assert [e["id"] for e in events] == ["e1"]


def test_other_tag_errors_abort_the_fetch(monkeypatch):
    async def no_pages(client, endpoint, base_params):
        return []

    monkeypatch.setattr(fetch, "fetch_json_with_retry", _tag_fetch(403))
    monkeypatch.setattr(fetch, "fetch_all_pages", no_pages)
    with pytest.raises(PermanentError):
        asyncio.run(fetch.fetch_events(tag_slugs="politics,nope"))


# ── metrics ──────────────────────────────────────────────────────────────


def test_metrics_definitions():
    fee_market = {"feesEnabled": True, "feeSchedule": FEES}
    m = compute_metrics(0.6, 0.35, 0.98, fee_market, {}, 5000)
    fee = 0.05 * 0.6 * 0.4  # one share, target leg only
    assert m["total_cost"] == 0.95
    assert m["expected_fees"] == pytest.approx(fee, abs=1e-4)
    assert m["coverage"] == pytest.approx(0.6 + 0.4 * 0.98)
    assert m["expected_profit"] == pytest.approx(0.992 - 0.95 - fee, abs=1e-4)
    assert m["profit"] == pytest.approx(1 - 0.95 - fee, abs=1e-4)
    assert m["net_return"] == pytest.approx(m["expected_profit"] / 0.95, abs=1e-4)
    assert m["tier"] == 1  # ~3.2% net of fees, $5,000 liquidity


@pytest.mark.parametrize("rate", ["NaN", "inf"])
def test_non_finite_fee_gives_no_metrics(rate):
    fee_market = {"feesEnabled": True, "feeSchedule": {"exponent": 1, "rate": rate}}
    assert compute_metrics(0.6, 0.35, 0.98, fee_market, {}, 5000) is None


def test_unknown_leg_liquidity_gives_the_lowest_tier():
    assert min_liquidity(5000, None) is None
    assert min_liquidity(None, None) is None
    assert min_liquidity(5000, 300) == 300
    assert compute_metrics(0.6, 0.35, 0.98, {}, {}, min_liquidity(5000, None))["tier"] == 3


def test_summary_reports_the_best_return_across_tiers():
    rows = [
        {"tier": 1, "net_return": 0.035, "expected_profit": 0.03, "total_cost": 0.9,
         "target_position": "YES"},
        {"tier": 3, "net_return": 0.10, "expected_profit": 0.05, "total_cost": 0.5,
         "target_position": "YES"},
    ]
    assert compute_summary(rows)["best_net_return"] == 0.10


def test_missing_or_invalid_ask_gives_no_metrics():
    assert compute_metrics(None, 0.3, 0.98, {}, {}, 1000) is None
    assert compute_metrics(0.5, 1.0, 0.98, {}, {}, 1000) is None


@pytest.mark.parametrize(
    "net_return, liquidity, tier",
    [
        (0.05, 5000, 1),
        (0.05, 500, 2),  # high return, thin book
        (0.05, 100, 3),
        (0.02, 5000, 2),
        (0.005, 5000, 3),
        (-0.1, 5000, 3),
        (0.05, None, 3),
    ],
)
def test_tiers_use_net_return_and_liquidity(net_return, liquidity, tier):
    assert classify_tier(net_return, liquidity)[0] == tier


def _priced_pair(pid, target, cover, liquidity=5000, **extra):
    pair = {
        "pair_id": pid,
        "target_group_id": "tg",
        "target_market_id": f"t_{pid}",
        "target_position": "YES",
        "target_price": target,
        "target_liquidity": liquidity,
        "cover_group_id": "cg",
        "cover_market_id": f"c_{pid}",
        "cover_position": "NO",
        "cover_price_yes": None,
        "cover_price_no": cover,
        "cover_liquidity": liquidity,
        "cover_probability": 0.98,
        "_validation": {"viability_score": 0.95, "validation_reason": "cached ok"},
    }
    pair.update(extra)
    return pair


def test_portfolios_priced_at_ask_and_sorted_by_net_return():
    pairs = [
        _priced_pair("low", 0.5, 0.48),
        _priced_pair("best", 0.5, 0.40),
        _priced_pair("thin", 0.5, 0.30, liquidity=10),  # best return, no depth
        _priced_pair("noask", 0.5, None),
        _priced_pair(
            "fees", 0.5, 0.40, target_feesEnabled=True, target_feeSchedule=FEES
        ),
    ]
    portfolios, summary = build_portfolios(pairs)
    assert [p["pair_id"] for p in portfolios] == ["best", "fees", "low", "thin"]
    best = portfolios[0]
    assert best["total_cost"] == 0.9 and best["cover_price"] == 0.4
    assert best["validation_analysis"] == "cached ok"
    assert portfolios[1]["expected_fees"] > 0
    assert portfolios[1]["expected_profit"] < best["expected_profit"]
    assert portfolios[-1]["tier"] == 3 and portfolios[-1]["min_liquidity"] == 10
    assert summary["total_portfolios"] == 4


def test_merge_drops_removed_markets_and_stale_verdicts(live):
    state = PipelineState(db_path=live / "state.db")
    build = [_priced_pair("a", 0.5, 0.4), _priced_pair("b", 0.5, 0.4)]
    from core.steps.portfolios import build_and_save_portfolios

    build_and_save_portfolios(build + [_priced_pair("c", 0.5, 0.4)], state)
    merge_and_save_portfolios(
        [], state, valid_pair_ids={"a", "c"}, dropped_market_ids={"c_c"}
    )
    assert {p["pair_id"] for p in state.get_portfolios()} == {"a"}
    state.close()


# ── expansion ────────────────────────────────────────────────────────────


def _group(gid, market_ids, partition="single"):
    return {
        "group_id": gid,
        "title": gid,
        "slug": gid,
        "partition_type": partition,
        "markets": [
            {
                "id": mid,
                "question": f"{mid}?",
                "price_yes": 0.4,
                "price_no": 0.6,
                "ask_yes": 0.41,
                "ask_no": 0.61,
                "liquidity": 2000.0,
                "resolution_date": "2026-12-31T00:00:00Z",
                "feesEnabled": True,
                "feeSchedule": FEES,
            }
            for mid in market_ids
        ],
    }


IMPL = {
    "group_id": "T",
    "yes_covered_by": [
        {"group_id": "C", "probability": 0.98, "cover_position": "NO"},
    ],
    "no_covered_by": [],
}


def test_pairs_carry_asks_liquidity_and_fees():
    pairs, _ = expand_all_to_pairs([IMPL], [_group("T", ["t1"]), _group("C", ["c1"])])
    (p,) = pairs
    assert p["target_price"] == 0.41  # YES ask, not the 0.4 midpoint
    assert p["cover_price_no"] == 0.61
    assert p["target_liquidity"] == 2000.0 and p["cover_liquidity"] == 2000.0
    assert p["target_feesEnabled"] and p["cover_feeSchedule"] == FEES


def test_touched_expansion_reaches_new_cover_markets():
    groups = [_group("T", ["t1"]), _group("C", ["c1", "c2"]), _group("X", ["x1"])]
    impl_x = {**IMPL, "group_id": "X"}
    pairs, _ = expand_to_pairs([IMPL, impl_x], groups, {"C"})
    assert {(p["target_market_id"], p["cover_market_id"]) for p in pairs} == {
        ("t1", "c1"),
        ("t1", "c2"),
        ("x1", "c1"),
        ("x1", "c2"),
    }
    assert expand_to_pairs([IMPL], groups, {"X"})[0] == []


def test_closed_groups_produce_no_pairs():
    pairs, _ = expand_all_to_pairs([IMPL], [_group("T", ["t1"])])  # C closed
    assert pairs == []


# ── state ────────────────────────────────────────────────────────────────


def test_active_groups(live):
    state = PipelineState(db_path=live / "state.db")
    state.add_groups([_group("A", ["a1"]), _group("B", ["b1"])])
    state.set_active_groups(["A"])
    assert [g["group_id"] for g in state.get_active_groups()] == ["A"]
    state.add_groups([_group("B", ["b1"])])  # seen again -> active
    assert {g["group_id"] for g in state.get_active_groups()} == {"A", "B"}
    state.close()


def test_seed_keeps_invalid_verdicts_and_prompt_versions(live, monkeypatch):
    monkeypatch.setattr("core.state.SEED_DATA_PATH", live / "seed" / "seed.json")
    state = PipelineState(db_path=live / "state.db")
    base = {
        "target_group_id": "tg",
        "target_market_id": "tm",
        "target_position": "YES",
        "cover_group_id": "cg",
        "cover_market_id": "cm",
        "cover_position": "NO",
        "viability_score": 0.95,
    }
    state.add_validated_pairs(
        [{**base, "pair_id": "ok", "is_valid": True}], "m1", prompt_version=2
    )
    state.add_validated_pairs(
        [{**base, "pair_id": "bad", "is_valid": False}], "m2", prompt_version=1
    )
    assert state.export_seed_data()["validated_pairs"] == 2
    state.close()

    fresh = PipelineState(db_path=live / "fresh.db")  # empty -> imports seed
    ok, bad = fresh.get_validated_pair("ok"), fresh.get_validated_pair("bad")
    assert (ok["is_valid"], ok["prompt_version"], ok["llm_model"]) == (True, 2, "m1")
    assert (bad["is_valid"], bad["prompt_version"], bad["llm_model"]) == (
        False,
        1,
        "m2",
    )
    fresh.close()


def test_live_export_is_atomic_and_complete(live):
    state = PipelineState(db_path=live / "state.db")
    export_live_data(state, [_group("A", ["a1"])], [{"pair_id": "p", "tier": 1}])
    assert json.loads((live / "groups.json").read_text())["_meta"]["count"] == 1
    data = json.loads((live / "portfolios.json").read_text())
    assert data["_meta"]["by_tier"] == {"tier_1": 1}
    assert not list(live.glob(".*.tmp"))
    state.close()


# ── full runner, LLM faked ───────────────────────────────────────────────


class Scripted:
    """Fake LLM client: implications by target title, validation for all."""

    model = "m"

    def __init__(self, fail_titles=()):
        self.fail_titles = set(fail_titles)
        self.validated: list[str] = []

    async def complete(self, messages, temperature=0.1):
        prompt = messages[0]["content"]
        if prompt.startswith("Find ONLY logically necessary"):
            title = prompt.rsplit('TARGET: "', 1)[1].split('"', 1)[0]
            if title in self.fail_titles:
                raise RuntimeError("provider down")
            if title == "Held":
                return json.dumps(
                    {"implied_by": [{"group_title": "Called"}], "implies": []}
                )
            return '{"implied_by": [], "implies": []}'
        ids = re.findall(r"^### ([0-9a-f]{16})$", prompt, re.MULTILINE)
        self.validated.extend(ids)
        return json.dumps(
            {
                "validations": [
                    {"pair_id": i, "is_valid": True, "viability_score": 0.95}
                    for i in ids
                ]
            }
        )


def _events(called_markets=("c1",), include_called=True):
    held = _event("H", "Held", [_market("h1", "Held by Dec 31?", bid=0.3, ask=0.32)])
    called = _event(
        "C",
        "Called",
        [
            _market(mid, f"Called by Dec 31 ({mid})?", bid=0.4, ask=0.42)
            for mid in called_markets
        ],
    )
    return [held, called] if include_called else [held]


def _run(live, monkeypatch, events, llm, full=False):
    async def fake_fetch(tag_slugs=None, max_events=None):
        return events

    monkeypatch.setattr(runner, "fetch_events", fake_fetch)
    monkeypatch.setattr(
        runner, "load_state", lambda: PipelineState(db_path=live / "state.db")
    )
    monkeypatch.setattr(implications, "get_llm_client", lambda model=None: llm)
    monkeypatch.setattr(validate, "get_llm_client", lambda model=None: llm)
    return asyncio.run(runner.run_async(full=full, quiet=True))


def _portfolio_ids(live):
    data = json.loads((live / "portfolios.json").read_text())
    return {(p["target_market_id"], p["cover_market_id"]) for p in data["portfolios"]}


def test_failed_implications_are_retried_next_run(live, monkeypatch):
    first = _run(live, monkeypatch, _events(), Scripted(fail_titles={"Held"}))
    assert first["portfolios"] == 0

    second = _run(live, monkeypatch, _events(), Scripted())
    assert second["new_groups"] == 1  # "Held" had no implications yet
    assert _portfolio_ids(live) == {("h1", "c1")}


def test_new_market_in_known_event_is_expanded(live, monkeypatch):
    _run(live, monkeypatch, _events(), Scripted())
    llm = Scripted()
    result = _run(live, monkeypatch, _events(called_markets=("c1", "c2")), llm)
    assert result["new_groups"] == 0 and result["changed_groups"] == 1
    assert len(llm.validated) == 1  # only the new market's pair hits the LLM
    assert _portfolio_ids(live) == {("h1", "c1"), ("h1", "c2")}


def test_closed_event_drops_its_portfolios_and_group(live, monkeypatch):
    _run(live, monkeypatch, _events(), Scripted())
    assert _portfolio_ids(live) == {("h1", "c1")}

    _run(live, monkeypatch, _events(include_called=False), Scripted())
    assert _portfolio_ids(live) == set()
    groups = json.loads((live / "groups.json").read_text())["groups"]
    assert [g["group_id"] for g in groups] == ["H"]


def test_prompt_version_bump_revalidates_cached_pairs(live, monkeypatch):
    _run(live, monkeypatch, _events(), Scripted())
    monkeypatch.setattr(
        validate, "VALIDATION_PROMPT_VERSION", validate.VALIDATION_PROMPT_VERSION + 1
    )
    llm = Scripted()
    _run(live, monkeypatch, _events(), llm)
    assert len(llm.validated) == 1  # the cached pair was re-checked

    llm = Scripted()
    _run(live, monkeypatch, _events(), llm)
    assert llm.validated == []  # and then reused


def test_failed_revalidation_drops_the_portfolio(live, monkeypatch):
    _run(live, monkeypatch, _events(), Scripted())
    monkeypatch.setattr(
        validate, "VALIDATION_PROMPT_VERSION", validate.VALIDATION_PROMPT_VERSION + 1
    )

    class DownForValidation(Scripted):
        async def complete(self, messages, temperature=0.1):
            if not messages[0]["content"].startswith("Find ONLY"):
                raise RuntimeError("provider down")
            return await super().complete(messages, temperature)

    _run(live, monkeypatch, _events(), DownForValidation())
    assert _portfolio_ids(live) == set()  # stale verdict, not re-validated
