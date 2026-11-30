"""LLM failures must not be cached as answers.

A timeout, HTTP error, empty or unparseable reply used to be stored as "no
relationships" (implications) or "invalid" (validation) forever. Now only a
parsed reply is cached; failures are retried on the next run.
"""

import asyncio
import json
import os

import httpx
import pytest

from core import models
from core.models import LLMClient, close_all_llm_clients, get_llm_client
from core.state import PipelineState
from core.steps import implications, validate
from core.utils import extract_json_from_response


@pytest.fixture(autouse=True)
def _no_seed(tmp_path, monkeypatch):
    monkeypatch.setattr("core.state.SEED_DATA_PATH", tmp_path / "no_seed.json")


@pytest.fixture
def state(tmp_path):
    s = PipelineState(db_path=tmp_path / "state.db")
    yield s
    s.close()


# ── JSON parsing ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "reply",
    [
        '```json\n{"a": 1}\n```',
        '```JSON\n{"a": 1}\n```',
        '```\n{"a": 1}\n```',
        'Here you go:\n```\n{"a": 1}\n```\nDone.',
        '```json\n{"a": 1}',  # cut off before the closing fence
        '{"a": 1}',
        'text {"a": 1} tail',
    ],
)
def test_any_code_fence_is_stripped(reply):
    assert extract_json_from_response(reply) == {"a": 1}


def test_non_object_json_is_not_an_answer():
    assert extract_json_from_response("[1, 2]") is None
    assert extract_json_from_response("no json here") is None


# ── HTTP retries and timeout ─────────────────────────────────────────────


@pytest.fixture
def no_sleep(monkeypatch):
    async def instant(_seconds):
        return None

    monkeypatch.setattr(asyncio, "sleep", instant)


def _llm(statuses: list[int]) -> tuple[LLMClient, list[int]]:
    seen: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        status = statuses.pop(0)
        seen.append(status)
        if status == 200:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"content": "ok"}, "finish_reason": "stop"}
                    ]
                },
            )
        return httpx.Response(status, json={"error": "x"})

    llm = LLMClient(model="m", api_key="k")
    llm._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return llm, seen


def test_gateway_errors_are_retried(no_sleep):
    llm, seen = _llm([502, 503, 200])
    assert asyncio.run(llm.complete([{"role": "user", "content": "x"}])) == "ok"
    assert seen == [502, 503, 200]


def test_gateway_error_on_every_attempt_raises(no_sleep):
    llm, _ = _llm([504] * models.LLM_MAX_RETRIES)
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(llm.complete([{"role": "user", "content": "x"}]))


def test_other_server_errors_are_not_retried(no_sleep):
    llm, seen = _llm([500, 200])
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(llm.complete([{"role": "user", "content": "x"}]))
    assert seen == [500]


def test_timeout_is_configurable_with_a_generous_default():
    expected = float(os.environ.get("LLM_TIMEOUT_SECONDS", "180"))
    assert models.LLM_TIMEOUT == expected


# ── clients per event loop (pipeline thread vs server loop) ──────────────


def test_each_event_loop_gets_its_own_client(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    models.clear_model_cache()

    async def grab():
        return get_llm_client("m")

    a = asyncio.run(grab())
    b = asyncio.run(grab())
    assert a is not b


def test_closing_one_loops_clients_leaves_others(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    models.clear_model_cache()
    other_loop = asyncio.new_event_loop()
    try:

        async def grab():
            return get_llm_client("m")

        other = other_loop.run_until_complete(grab())
        closed = []
        monkeypatch.setattr(
            LLMClient, "close", lambda self: _record_close(closed, self)
        )

        async def mine():
            c = get_llm_client("m")
            await close_all_llm_clients()
            return c

        own = asyncio.run(mine())
        assert closed == [own]
        assert other not in closed
    finally:
        other_loop.close()


async def _record_close(closed, client):
    closed.append(client)


# ── implications ─────────────────────────────────────────────────────────


GROUPS = [
    {"group_id": "g1", "title": "Election held", "markets": []},
    {"group_id": "g2", "title": "Election called", "markets": []},
]
GOOD = '```\n{"implied_by": [], "implies": [{"group_title": "Election called"}]}\n```'


class FakeLLM:
    model = "m"

    def __init__(self, replies):
        self.replies = replies  # title -> reply text or exception

    async def complete(self, messages, temperature=0.1):
        prompt = messages[0]["content"]
        target = prompt.rsplit('TARGET: "', 1)[1].split('"', 1)[0]
        reply = self.replies[target]
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ReadTimeout("slow"),
        models.LLMEmptyReply("LLM m returned no text"),
        "I could not decide.",  # unparseable
    ],
)
def test_failed_implication_is_not_cached(state, monkeypatch, failure):
    fake = FakeLLM({"Election held": failure, "Election called": GOOD})
    monkeypatch.setattr(implications, "get_llm_client", lambda model=None: fake)

    result = asyncio.run(
        implications.extract_implications_batch(GROUPS, GROUPS, state, "m")
    )

    assert [i["group_id"] for i in result] == ["g2"]
    assert state.get_implication("g1") is None  # retried next run
    assert state.get_group_ids_without_implications(["g1", "g2"]) == {"g1"}


@pytest.mark.parametrize(
    "reply",
    [
        '{"error": "temporarily unavailable"}',
        '{"implied_by": []}',
        '{"implied_by": [], "implies": "none"}',
        '{"implied_by": ["Election called"], "implies": []}',
        '{"implied_by": [{}], "implies": []}',  # would match any group
        '{"implied_by": [], "implies": [{"group_title": " "}]}',
    ],
)
@pytest.mark.parametrize("serial", [False, True])
def test_reply_without_both_relationship_lists_is_not_cached(
    state, monkeypatch, reply, serial
):
    fake = FakeLLM({"Election held": reply, "Election called": GOOD})
    monkeypatch.setattr(implications, "get_llm_client", lambda model=None: fake)
    extract = (
        implications.extract_implications
        if serial
        else implications.extract_implications_batch
    )
    asyncio.run(extract(GROUPS, GROUPS, state, "m"))
    assert state.get_implication("g1") is None
    assert state.get_implication("g2") is not None


def test_reply_with_no_relationships_is_cached(state, monkeypatch):
    none = '{"implied_by": [], "implies": []}'
    fake = FakeLLM({"Election held": none, "Election called": none})
    monkeypatch.setattr(implications, "get_llm_client", lambda model=None: fake)
    asyncio.run(implications.extract_implications_batch(GROUPS, GROUPS, state, "m"))
    assert state.get_implication("g1")["yes_covered_by"] == []


def test_parsed_implication_is_cached(state, monkeypatch):
    fake = FakeLLM({"Election held": GOOD, "Election called": GOOD})
    monkeypatch.setattr(implications, "get_llm_client", lambda model=None: fake)
    asyncio.run(implications.extract_implications_batch(GROUPS, GROUPS, state, "m"))
    cached = state.get_implication("g1")
    assert cached["no_covered_by"][0]["group_id"] == "g2"


def test_serial_extraction_skips_failures_too(state, monkeypatch):
    fake = FakeLLM({"Election held": "garbage", "Election called": GOOD})
    monkeypatch.setattr(implications, "get_llm_client", lambda model=None: fake)
    asyncio.run(implications.extract_implications(GROUPS, GROUPS, state, "m"))
    assert state.get_implication("g1") is None
    assert state.get_implication("g2") is not None


def test_implications_come_back_sorted_by_group_id(state):
    state.add_implications(
        [{"group_id": "b"}, {"group_id": "a"}, {"group_id": "c"}], "m"
    )
    assert [i["group_id"] for i in state.get_all_implications()] == ["a", "b", "c"]


# ── validation ───────────────────────────────────────────────────────────


def _pair(pair_id):
    return {
        "pair_id": pair_id,
        "target_group_id": f"tg_{pair_id}",
        "target_market_id": f"tm_{pair_id}",
        "target_position": "YES",
        "target_price": 0.4,
        "target_question": "Will X happen by June 30?",
        "cover_group_id": f"cg_{pair_id}",
        "cover_market_id": f"cm_{pair_id}",
        "cover_position": "NO",
        "cover_price_yes": 0.5,
        "cover_price_no": 0.5,
        "cover_question": "Will Y happen by June 30?",
        "cover_probability": 0.98,
        "relationship": "X implies Y",
    }


def test_failed_batch_caches_nothing(state, monkeypatch):
    class Broken:
        model = "m"

        async def complete(self, *args, **kwargs):
            raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(validate, "get_llm_client", lambda model=None: Broken())
    pairs = [_pair("a"), _pair("b")]

    validated, summary = asyncio.run(validate.validate_pairs(pairs, state, "m"))

    assert validated == []
    assert summary["rejection_reasons"]["llm_failed"] == 2
    assert state.get_validated_pair("a") is None
    assert state.get_validated_pair("b") is None


def test_unparseable_reply_caches_nothing(state, monkeypatch):
    class Chatty:
        model = "m"

        async def complete(self, *args, **kwargs):
            return "I think these are fine."

    monkeypatch.setattr(validate, "get_llm_client", lambda model=None: Chatty())
    asyncio.run(validate.validate_pairs([_pair("a")], state, "m"))
    assert state.get_validated_pair("a") is None


def test_invalid_verdicts_are_cached_and_missing_ones_retried(state, monkeypatch):
    sent = []

    async def fake_batch(batch, model, batch_num):
        sent.append(sorted(p["pair_id"] for p in batch))
        # "c" missing from the reply
        return {
            "a": {"is_valid": True, "viability_score": 0.95, "brief_analysis": "ok"},
            "b": {"is_valid": False, "viability_score": 0.2, "brief_analysis": "no"},
        }

    monkeypatch.setattr(validate, "validate_batch", fake_batch)
    pairs = [_pair("a"), _pair("b"), _pair("c")]

    validated, _ = asyncio.run(validate.validate_pairs(pairs, state, "m"))
    assert [p["pair_id"] for p in validated] == ["a"]
    assert state.get_validated_pair("b")["is_valid"] is False
    assert state.get_validated_pair("c") is None

    # Next run: only the pair without a verdict goes to the LLM again
    validated, _ = asyncio.run(validate.validate_pairs(pairs, state, "m"))
    assert sent == [["a", "b", "c"], ["c"]]
    assert [p["pair_id"] for p in validated] == ["a"]


def test_entries_without_an_explicit_verdict_are_retried(state, monkeypatch):
    class Partial:
        model = "m"

        async def complete(self, *args, **kwargs):
            return json.dumps(
                {
                    "validations": [
                        {"pair_id": "a"},  # no verdict
                        {"pair_id": "b", "is_valid": "yes"},  # not a boolean
                        {"pair_id": "c", "is_valid": True},  # positive, no score
                        {"pair_id": "d", "is_valid": False},  # explicit negative
                        {"pair_id": "e", "is_valid": True, "viability_score": 0.9},
                        {"pair_id": "f", "is_valid": True, "viability_score": "inf"},
                    ]
                }
            )

    monkeypatch.setattr(validate, "get_llm_client", lambda model=None: Partial())
    pairs = [_pair(p) for p in "abcdef"]
    validated, summary = asyncio.run(validate.validate_pairs(pairs, state, "m"))

    assert [p["pair_id"] for p in validated] == ["e"]
    assert summary["rejection_reasons"]["llm_failed"] == 4
    for pair_id in "abcf":
        assert state.get_validated_pair(pair_id) is None
    assert state.get_validated_pair("d")["is_valid"] is False
