"""Live price path: asks, fees, index after sort, reload signalling,
staleness, token resolution and websocket liveness."""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from server import clob_websocket, portfolio_service as ps_module
from server import price_aggregation as pa_module
from server import token_resolver as tr_module
from server.clob_websocket import ClobWebSocketClient, backoff_seconds, chunk_tokens
from server.portfolio_service import PortfolioService, reprice_portfolio
from server.price_aggregation import PriceAggregationService, market_quotes
from server.routers.data import recalculate_portfolios_with_live_prices

FEES = {"feesEnabled": True, "feeSchedule": {"exponent": 1, "rate": 0.05}}


def _portfolio(pid, target_id, cover_id, target=0.5, cover=0.45, **extra):
    p = {
        "pair_id": pid,
        "target_market_id": target_id,
        "target_position": "YES",
        "target_price": target,
        "cover_market_id": cover_id,
        "cover_position": "NO",
        "cover_price": cover,
        "cover_probability": 0.98,
        "min_liquidity": 5000,
        "tier": 3,
        "net_return": 0.0,
        "_target_fee_market": {},
        "_cover_fee_market": {},
    }
    p.update(extra)
    return p


def _quote(yes_ask=None, no_ask=None, stale=False):
    return {"yes_ask": yes_ask, "no_ask": no_ask, "stale": stale}


# ── repricing ────────────────────────────────────────────────────────────


def test_reprice_uses_asks_and_fees():
    p = _portfolio("a", "t", "c", _target_fee_market=FEES)
    out = reprice_portfolio(p, {"t": _quote(yes_ask=0.4), "c": _quote(no_ask=0.5)})
    assert (out["target_price"], out["cover_price"], out["total_cost"]) == (
        0.4,
        0.5,
        0.9,
    )
    assert out["expected_fees"] == pytest.approx(0.05 * 0.4 * 0.6, abs=1e-4)
    assert out["profit"] == pytest.approx(0.1 - out["expected_fees"], abs=1e-4)


def test_missing_or_stale_ask_keeps_the_last_price():
    p = _portfolio("a", "t", "c")
    assert reprice_portfolio(p, {"t": _quote(yes_ask=None)}) is None
    assert reprice_portfolio(p, {"t": _quote(yes_ask=0.3, stale=True)}) is None
    out = reprice_portfolio(p, {"t": _quote(yes_ask=0.3), "c": _quote(no_ask=None)})
    assert (out["target_price"], out["cover_price"]) == (0.3, 0.45)


def test_expired_cached_quote_is_not_replayed():
    old = datetime.now(timezone.utc) - timedelta(
        seconds=pa_module.PRICE_STALE_SECONDS + 5
    )
    fresh = datetime.now(timezone.utc)
    assert ps_module.live_ask({**_quote(yes_ask=0.2), "updated_at": old}, "YES") is None
    assert ps_module.live_ask({**_quote(yes_ask=0.2), "updated_at": fresh}, "YES") == 0.2


def test_rest_endpoint_reprices_by_market_id():
    ports = [_portfolio("a", "t1", "c1"), _portfolio("b", "t2", "c2")]
    out = recalculate_portfolios_with_live_prices(
        ports, {"t2": _quote(yes_ask=0.3), "c2": _quote(no_ask=0.3)}
    )
    assert [p["pair_id"] for p in out] == ["b", "a"]  # b now has the best return
    assert out[0]["total_cost"] == 0.6


# ── portfolio service ────────────────────────────────────────────────────


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setattr(ps_module, "LIVE_DIR", tmp_path)
    return PortfolioService()


def _write(tmp_path, portfolios):
    (tmp_path / "portfolios.json").write_text(json.dumps({"portfolios": portfolios}))


def test_index_is_rebuilt_after_resort(service, tmp_path):
    _write(tmp_path, [_portfolio("a", "ta", "ca"), _portfolio("b", "tb", "cb")])
    service.load_portfolios()
    service._sent_version = service._version

    # "b" becomes the best and moves to the front
    service.update_prices({"tb": _quote(yes_ask=0.3)})
    assert [p["pair_id"] for p in service._portfolios][0] == "b"

    # an update for "a"'s market must change "a", not whatever sits at its old slot
    delta = service.update_prices({"ta": _quote(yes_ask=0.35)})
    assert [p["pair_id"] for p in delta.changed] == ["a"]
    assert next(p for p in service._portfolios if p["pair_id"] == "b")[
        "target_price"
    ] == 0.3


def test_empty_book_does_not_break_the_batch(service, tmp_path):
    _write(tmp_path, [_portfolio("a", "ta", "ca"), _portfolio("b", "tb", "cb")])
    service.load_portfolios()
    service._sent_version = service._version
    delta = service.update_prices(
        {
            "ta": {"yes": None, "no": None, "yes_ask": None, "no_ask": None},
            "tb": _quote(yes_ask=0.3),
        }
    )
    assert [p["pair_id"] for p in delta.changed] == ["b"]


def test_full_reload_carries_the_incoming_quotes(service, tmp_path):
    _write(tmp_path, [_portfolio("a", "ta", "ca", target=0.5)])
    service.get_summary()  # another caller loads the file first
    delta = service.update_prices({"ta": _quote(yes_ask=0.3)})
    assert delta.full_reload
    assert delta.all_portfolios[0]["target_price"] == 0.3


def test_content_change_with_same_count_triggers_full_reload(service, tmp_path):
    _write(tmp_path, [_portfolio("a", "ta", "ca")])
    first = service.update_prices({})
    assert first.full_reload  # clients haven't seen this version

    _write(tmp_path, [_portfolio("z", "tz", "cz")])  # same count, new content
    service._file_mtime = 0  # make the mtime check fire regardless of fs speed
    service.get_summary()  # reloads first, without broadcasting
    delta = service.update_prices({})
    assert delta.full_reload
    assert [p["pair_id"] for p in delta.all_portfolios] == ["z"]
    assert not service.update_prices({}).full_reload


def test_periodic_reload_still_sends_the_incoming_changes(service, tmp_path):
    _write(tmp_path, [_portfolio("a", "ta", "ca"), _portfolio("b", "tb", "cb")])
    service.update_prices({})  # clients have this file
    live = {"ta": _quote(yes_ask=0.4), "ca": _quote(no_ask=0.45)}
    assert service.update_prices(live).changed

    # The 60 s reload is due when a disconnect notice comes in: the reload
    # applies it first, and clients must still hear of it
    service._last_load -= timedelta(hours=1)
    stale = {"ta": _quote(yes_ask=0.4, stale=True)}
    delta = service.update_prices(stale)
    assert not delta.full_reload
    assert [(p["pair_id"], p["prices_live"]) for p in delta.changed] == [("a", False)]

    # A reload that changes nothing sends nothing
    service._last_load -= timedelta(hours=1)
    assert service.update_prices({}).is_empty()


# ── price aggregation ────────────────────────────────────────────────────


def test_quotes_mirror_the_other_token():
    q = market_quotes({"bid": 0.40, "ask": 0.42}, {})
    assert q == {"yes_bid": 0.40, "yes_ask": 0.42, "no_bid": 0.58, "no_ask": 0.6}
    q = market_quotes({}, {"bid": 0.55, "ask": 0.57})
    assert (q["yes_ask"], q["no_ask"]) == (pytest.approx(0.45), 0.57)
    assert market_quotes({"ask": 1.0}, {})["yes_ask"] is None


@pytest.fixture
def aggregator(monkeypatch):
    class Resolver:
        def get_tokens_for_market(self, market_id):
            return ["y", "n"] if market_id == "m" else []

        def get_token_metadata(self, token_id):
            return {"market_id": "m", "event_id": "e", "question": "Q?"}

        def get_all_market_tokens(self):
            return {"m": ["y", "n"]}

    monkeypatch.setattr(pa_module, "token_resolver", Resolver())
    return PriceAggregationService()


def test_prices_go_stale_on_disconnect_and_with_age(aggregator):
    now = datetime.now(timezone.utc)
    asyncio.run(
        aggregator._process_price_event(
            {"token_id": "y", "bid": 0.4, "ask": 0.42, "timestamp": now}
        )
    )
    m = aggregator.get_market_prices()["m"]
    assert (m["yes_ask"], m["no_ask"], m["stale"]) == (0.42, 0.6, False)
    assert m["event_id"] == "e"

    asyncio.run(aggregator._process_price_event({"type": "disconnected", "token_ids": ["y"]}))
    assert aggregator.get_market_prices()["m"]["stale"] is True

    old = now - timedelta(seconds=pa_module.PRICE_STALE_SECONDS + 5)
    asyncio.run(
        aggregator._process_price_event(
            {"token_id": "y", "bid": 0.4, "ask": 0.42, "timestamp": old}
        )
    )
    assert aggregator.get_market_prices()["m"]["stale"] is True


def test_disconnect_staleness_reaches_portfolio_clients(aggregator):
    now = datetime.now(timezone.utc)
    event = {"token_id": "y", "bid": 0.4, "ask": 0.42, "timestamp": now}
    asyncio.run(aggregator._process_price_event(event))
    aggregator._changed_markets.clear()  # the batch loop sent it

    asyncio.run(aggregator._process_price_event({"type": "disconnected", "token_ids": ["y"]}))
    assert aggregator._changed_markets == {"m"}  # next batch sends stale=True


def test_portfolio_clients_see_prices_go_stale_and_recover(monkeypatch, tmp_path):
    from server.routers import portfolio_prices as pp

    class Resolver:
        tokens = {"t": ["ty", "tn"], "c": ["cy", "cn"]}

        def get_tokens_for_market(self, market_id):
            return self.tokens.get(market_id, [])

        def get_token_metadata(self, token_id):
            return {"market_id": token_id[0], "event_id": "e", "question": "Q?"}

        def get_all_market_tokens(self):
            return dict(self.tokens)

    class Client:
        def __init__(self):
            self.sent = []

        async def send_json(self, message):
            self.sent.append(message)

    monkeypatch.setattr(pa_module, "token_resolver", Resolver())
    monkeypatch.setattr(ps_module, "LIVE_DIR", tmp_path)
    _write(tmp_path, [_portfolio("a", "t", "c")])
    service = PortfolioService()
    service.update_prices({})  # clients already have this file
    monkeypatch.setattr(pp, "portfolio_service", service)
    client = Client()
    monkeypatch.setattr(pp.manager, "clients", {client: pp.ClientState(client)})
    agg = PriceAggregationService()

    async def batch(*events):
        # What the aggregator's batch loop hands its callbacks
        for event in events:
            await agg._process_price_event(event)
        changed, agg._changed_markets = agg._changed_markets, set()
        await pp.on_price_update(
            {m: agg._with_staleness(agg._market_prices[m]) for m in changed}
        )
        return [p["prices_live"] for msg in client.sent[-1:] for p in msg["changed"]]

    now = datetime.now(timezone.utc)
    books = [
        {"token_id": tok, "bid": 0.4, "ask": 0.42, "timestamp": now}
        for tok in ("ty", "cy")
    ]
    assert asyncio.run(batch(*books)) == [True]
    sent = len(client.sent)
    # A dropped connection changes no price, but clients must hear of it
    assert asyncio.run(batch({"type": "disconnected", "token_ids": ["ty"]})) == [False]
    assert len(client.sent) == sent + 1
    assert asyncio.run(batch(books[0])) == [True]  # fresh snapshot after reconnect


def test_rest_portfolios_say_whether_their_prices_are_live():
    ports = [_portfolio("a", "t1", "c1"), _portfolio("b", "t2", "c2")]
    out = recalculate_portfolios_with_live_prices(
        ports,
        {
            "t1": _quote(yes_ask=0.3),
            "c1": _quote(no_ask=0.3),
            "t2": _quote(yes_ask=0.3),
            "c2": _quote(no_ask=0.3, stale=True),
        },
    )
    assert {p["pair_id"]: p["prices_live"] for p in out} == {"a": True, "b": False}


def test_disconnected_token_book_is_not_used_for_quotes(aggregator):
    now = datetime.now(timezone.utc)
    asyncio.run(
        aggregator._process_price_event(
            {"token_id": "y", "bid": 0.4, "ask": 0.42, "timestamp": now}
        )
    )
    asyncio.run(aggregator._process_price_event({"type": "disconnected", "token_ids": ["y"]}))
    asyncio.run(
        aggregator._process_price_event(
            {"token_id": "n", "bid": 0.55, "ask": 0.57, "timestamp": now}
        )
    )
    m = aggregator.get_market_prices()["m"]
    # YES ask mirrored from the live NO bid, not YES's pre-disconnect 0.42
    assert (m["yes_ask"], m["no_ask"], m["stale"]) == (0.45, 0.57, False)


def test_unsubscribed_markets_are_forgotten(aggregator):
    aggregator._market_prices["gone"] = {"yes": 0.5}
    aggregator._token_prices["gone_token"] = {"bid": 0.5}
    aggregator._prune_unsubscribed()
    assert "gone" not in aggregator._market_prices
    assert "gone_token" not in aggregator._token_prices


def test_event_prices_skip_markets_without_a_price(aggregator):
    aggregator._market_prices = {
        "a": {"yes": None, "event_id": "e"},
        "b": {"yes": 0.3, "event_id": "e"},
    }
    assert aggregator.get_prices()["e"].market_id == "b"


# ── token resolver ───────────────────────────────────────────────────────


def _gamma_market(mid, closed=False, events=True):
    m = {
        "id": mid,
        "version": "v1",
        "clobTokenIds": json.dumps([f"{mid}1", f"{mid}2"]),
        "outcomes": '["Yes", "No"]',
        "question": f"{mid}?",
        "active": True,
        "closed": closed,
    }
    if events:
        m["events"] = [{"id": f"ev{mid}"}]
    return m


def test_resolver_batches_skips_closed_and_uses_event_ids(monkeypatch, tmp_path):
    monkeypatch.setattr(tr_module, "LIVE_DIR", tmp_path)
    batches = []

    async def fake_fetch(self, client, batch):
        batches.append(list(batch))
        return [
            _gamma_market(mid, closed=(mid == "2"), events=(mid != "3"))
            for mid in batch
        ]

    monkeypatch.setattr(tr_module.TokenResolver, "_fetch_markets", fake_fetch)
    resolver = tr_module.TokenResolver()
    market_events = {str(i): f"group{i}" for i in range(1, 121)}
    asyncio.run(resolver._fetch_token_map(market_events))

    assert sorted(len(b) for b in batches) == [20, 50, 50]  # 120 ids, 3 calls
    assert resolver.get_tokens_for_market("2") == []  # closed: not subscribed
    assert resolver.get_token_metadata("11")["event_id"] == "ev1"
    assert resolver.get_token_metadata("31")["event_id"] == "group3"  # fallback


def _gamma_keyset(monkeypatch, failing=(), paused=()):
    """Patch Gamma: batches containing a `failing` id exhaust their retries;
    `paused` markets are open but not accepting orders."""

    async def fake_fetch(client, url, params=None):
        ids = [v for k, v in params if k == "id"]
        if any(i in failing for i in ids):
            raise tr_module.TransientError("exhausted retries")
        markets = [_gamma_market(i) for i in ids]
        for m in markets:
            if m["id"] in paused:
                m["acceptingOrders"] = False
        return {"markets": markets}

    monkeypatch.setattr(tr_module, "fetch_json_with_retry", fake_fetch)


def test_failed_batch_keeps_its_subscriptions_and_is_retried(monkeypatch, tmp_path):
    monkeypatch.setattr(tr_module, "LIVE_DIR", tmp_path)
    monkeypatch.setattr(tr_module, "KEYSET_BATCH", 2)
    resolver = tr_module.TokenResolver()
    markets = {i: None for i in ("1", "2", "3", "4")}

    _gamma_keyset(monkeypatch)
    asyncio.run(resolver._fetch_token_map(markets))
    assert not resolver.should_refresh()

    _gamma_keyset(monkeypatch, failing={"1"})  # batch [1, 2] fails
    asyncio.run(resolver._fetch_token_map(markets))
    assert set(resolver.get_all_market_tokens()) == {"1", "2", "3", "4"}
    monkeypatch.setattr(tr_module, "FAILED_BATCH_RETRY_SECONDS", 0)
    assert resolver.should_refresh()  # retried without a file change

    _gamma_keyset(monkeypatch)
    asyncio.run(resolver._fetch_token_map(markets))
    assert not resolver.should_refresh()


def test_paused_markets_are_rechecked_until_they_trade(monkeypatch, tmp_path):
    monkeypatch.setattr(tr_module, "LIVE_DIR", tmp_path)
    resolver = tr_module.TokenResolver()
    markets = {"1": None, "2": None}

    _gamma_keyset(monkeypatch, paused={"2"})
    asyncio.run(resolver._fetch_token_map(markets))
    assert set(resolver.get_all_market_tokens()) == {"1"}  # 2 not subscribed
    assert not resolver.should_refresh()
    monkeypatch.setattr(tr_module, "UNTRADEABLE_RECHECK_SECONDS", 0)
    assert resolver.should_refresh()

    _gamma_keyset(monkeypatch)
    asyncio.run(resolver._fetch_token_map(markets))
    assert set(resolver.get_all_market_tokens()) == {"1", "2"}
    assert not resolver.should_refresh()


def _subscribed_resolver():
    resolver = tr_module.TokenResolver()
    resolver._token_map = {"t1": {"market_id": "m"}, "t2": {"market_id": "m"}}
    resolver._market_to_tokens = {"m": ["t1", "t2"]}
    return resolver


def test_empty_sources_clear_subscriptions(monkeypatch, tmp_path):
    monkeypatch.setattr(tr_module, "LIVE_DIR", tmp_path)
    _write(tmp_path, [])  # last portfolio gone, no positions file
    resolver = _subscribed_resolver()
    asyncio.run(resolver.refresh())
    assert resolver.get_all_market_tokens() == {}
    assert not resolver.should_refresh()  # quiet until a file changes


def test_unreadable_portfolios_keep_the_last_subscriptions(monkeypatch, tmp_path):
    monkeypatch.setattr(tr_module, "LIVE_DIR", tmp_path)
    (tmp_path / "portfolios.json").write_text("{not json")
    resolver = _subscribed_resolver()
    asyncio.run(resolver.refresh())
    assert resolver.get_all_market_tokens() == {"m": ["t1", "t2"]}
    assert resolver.should_refresh()  # the failed read is retried


def test_corrupt_positions_keep_the_last_subscriptions(monkeypatch, tmp_path):
    monkeypatch.setattr(tr_module, "LIVE_DIR", tmp_path)
    _write(tmp_path, [])
    (tmp_path / "positions.json").write_text('[{"target_market_id": "m"')
    resolver = _subscribed_resolver()
    asyncio.run(resolver.refresh())
    assert resolver.get_all_market_tokens() == {"m": ["t1", "t2"]}
    assert resolver.should_refresh()

    (tmp_path / "positions.json").write_text("[]")  # parsed and empty
    asyncio.run(resolver.refresh())
    assert resolver.get_all_market_tokens() == {}
    assert not resolver.should_refresh()


@pytest.mark.parametrize("doc", ["{}", '"x"', "3", '{"portfolios": {}}'])
def test_source_that_is_not_a_list_keeps_the_last_subscriptions(
    monkeypatch, tmp_path, doc
):
    monkeypatch.setattr(tr_module, "LIVE_DIR", tmp_path)
    _write(tmp_path, [])
    name = "portfolios.json" if "portfolios" in doc else "positions.json"
    (tmp_path / name).write_text(doc)
    resolver = _subscribed_resolver()
    asyncio.run(resolver.refresh())
    assert resolver.get_all_market_tokens() == {"m": ["t1", "t2"]}
    assert resolver.should_refresh()  # not recorded as an empty source


def test_failed_read_of_unchanged_file_retries_the_changed_one(monkeypatch, tmp_path):
    monkeypatch.setattr(tr_module, "LIVE_DIR", tmp_path)
    _write(tmp_path, [])
    (tmp_path / "positions.json").write_text("[]")
    resolver = _subscribed_resolver()  # subscribed from these two files
    resolver._portfolios_mtime = tr_module._mtime(tmp_path / "portfolios.json")
    resolver._positions_mtime = tr_module._mtime(tmp_path / "positions.json")
    assert not resolver.should_refresh()

    # portfolios.json changes; the read of the unchanged positions.json fails
    _write(tmp_path, [_portfolio("a", "ta", "ca")])
    resolver._portfolios_mtime = -1.0  # differs whatever the fs mtime resolution
    real = resolver._load_market_ids_from_positions
    resolver._load_market_ids_from_positions = lambda: (None, real()[1])
    asyncio.run(resolver.refresh())
    resolver._load_market_ids_from_positions = real
    assert resolver.get_all_market_tokens() == {"m": ["t1", "t2"]}  # kept
    assert resolver.should_refresh()  # the portfolio change is still pending


def test_deleting_a_source_file_triggers_one_refresh(monkeypatch, tmp_path):
    monkeypatch.setattr(tr_module, "LIVE_DIR", tmp_path)
    _write(tmp_path, [_portfolio("a", "t", "c")])
    (tmp_path / "positions.json").write_text(json.dumps([{"target_market_id": "p"}]))

    async def fake_map(self, market_events):
        self._token_map = {"x": {"market_id": "t"}}

    monkeypatch.setattr(tr_module.TokenResolver, "_fetch_token_map", fake_map)
    resolver = tr_module.TokenResolver()
    asyncio.run(resolver.refresh())
    assert not resolver.should_refresh()

    (tmp_path / "positions.json").unlink()
    assert resolver.should_refresh()
    asyncio.run(resolver.refresh())
    assert not resolver.should_refresh()  # absent and already seen absent


def test_resolver_includes_open_position_markets(monkeypatch, tmp_path):
    monkeypatch.setattr(tr_module, "LIVE_DIR", tmp_path)
    _write(tmp_path, [_portfolio("a", "t", "c", target_group_id="G")])
    (tmp_path / "positions.json").write_text(
        json.dumps([{"target_market_id": "pt", "cover_market_id": "pc"}])
    )
    seen = {}

    async def fake_map(self, market_events):
        seen.update(market_events)

    monkeypatch.setattr(tr_module.TokenResolver, "_fetch_token_map", fake_map)
    asyncio.run(tr_module.TokenResolver().refresh())
    assert seen == {"t": "G", "c": None, "pt": None, "pc": None}


# ── websocket ────────────────────────────────────────────────────────────


def test_tokens_are_spread_over_connections():
    chunks = chunk_tokens([str(i) for i in range(1201)])
    assert [len(c) for c in chunks] == [500, 500, 201]


def test_backoff_grows_and_caps():
    assert backoff_seconds(0) == clob_websocket.RECONNECT_BASE_SECONDS
    assert backoff_seconds(1) == 2 * clob_websocket.RECONNECT_BASE_SECONDS
    assert backoff_seconds(50) == clob_websocket.RECONNECT_MAX_SECONDS


class SilentSocket:
    """Accepts sends, never answers (a half-dead connection)."""

    def __init__(self):
        self.sent = []
        self.closed = asyncio.Event()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.closed.set()

    async def send(self, msg):
        self.sent.append(msg)

    async def close(self):
        self.closed.set()

    def __aiter__(self):
        return self

    async def __anext__(self):
        await self.closed.wait()
        raise StopAsyncIteration


def test_missing_pong_forces_a_reconnect(monkeypatch):
    monkeypatch.setattr(clob_websocket, "PING_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(clob_websocket, "PONG_TIMEOUT_SECONDS", 0.03)
    monkeypatch.setattr(clob_websocket, "RECONNECT_BASE_SECONDS", 0.01)
    sockets = []

    def connect(url, **kwargs):
        sockets.append(SilentSocket())
        return sockets[-1]

    async def scenario():
        queue = asyncio.Queue()
        client = ClobWebSocketClient(queue, connect=connect)
        await client.start(["a", "b"])
        for _ in range(200):
            await asyncio.sleep(0.01)
            if len(sockets) >= 2:
                break
        await client.stop()
        return queue

    queue = asyncio.run(scenario())
    assert len(sockets) >= 2  # the silent connection was dropped and redialled
    assert "PING" in sockets[0].sent
    assert json.loads(sockets[0].sent[0]) == {"assets_ids": ["a", "b"], "type": "market"}
    notice = queue.get_nowait()
    assert notice == {"type": "disconnected", "token_ids": ["a", "b"]}


def test_backoff_is_not_reset_by_a_short_lived_connection(monkeypatch):
    monkeypatch.setattr(clob_websocket, "PING_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(clob_websocket, "PONG_TIMEOUT_SECONDS", 0.02)
    delays = []
    real_sleep = asyncio.sleep

    async def record_sleep(seconds):
        if seconds >= clob_websocket.RECONNECT_BASE_SECONDS:
            delays.append(seconds)
        await real_sleep(0 if seconds >= 1 else seconds)

    monkeypatch.setattr(clob_websocket.asyncio, "sleep", record_sleep)

    async def scenario():
        client = ClobWebSocketClient(asyncio.Queue(), connect=lambda u, **k: SilentSocket())
        await client.start(["a"])
        try:
            deadline = asyncio.get_running_loop().time() + 5
            while len(delays) < 3:
                if asyncio.get_running_loop().time() > deadline:
                    pytest.fail(f"only {len(delays)} reconnects in 5 s: {delays}")
                await real_sleep(0.01)
        finally:
            await client.stop()

    asyncio.run(scenario())
    assert delays[:3] == [backoff_seconds(0), backoff_seconds(1), backoff_seconds(2)]


def test_resubscribe_marks_the_replaced_tokens_stale():
    opened = []

    def connect(url, **kwargs):
        opened.append(SilentSocket())
        return opened[-1]

    async def scenario():
        queue = asyncio.Queue()
        client = ClobWebSocketClient(queue, connect=connect)
        await client.start(["a", "b"])
        await asyncio.sleep(0.01)
        await client.resubscribe(["a", "b"])  # unchanged: nothing happens
        unchanged = queue.qsize()
        await client.resubscribe(["a", "b", "c"])
        await client.stop()
        return unchanged, queue

    unchanged, queue = asyncio.run(scenario())
    assert unchanged == 0
    assert queue.get_nowait() == {"type": "disconnected", "token_ids": ["a", "b"]}


def test_disconnect_notice_waits_for_room_in_a_full_queue(monkeypatch):
    monkeypatch.setattr(clob_websocket, "RECONNECT_BASE_SECONDS", 10)

    def refuse(url, **kwargs):
        raise OSError("connection refused")

    async def scenario():
        queue = asyncio.Queue(maxsize=1)
        queue.put_nowait({"type": "book"})  # consumer behind: queue full
        client = ClobWebSocketClient(queue, connect=refuse)
        await client.start(["a"])
        await asyncio.sleep(0.02)
        queue.get_nowait()  # consumer catches up
        try:
            return await asyncio.wait_for(queue.get(), 1)
        finally:
            await client.stop()

    notice = asyncio.run(scenario())
    assert notice == {"type": "disconnected", "token_ids": ["a"]}


def test_many_tokens_open_several_connections():
    opened = []

    def connect(url, **kwargs):
        opened.append(SilentSocket())
        return opened[-1]

    async def scenario():
        client = ClobWebSocketClient(asyncio.Queue(), connect=connect)
        await client.start([str(i) for i in range(1100)])
        for _ in range(50):
            await asyncio.sleep(0.01)
            if len(opened) >= 3:
                break
        await client.stop()

    asyncio.run(scenario())
    sizes = sorted(len(json.loads(s.sent[0])["assets_ids"]) for s in opened[:3])
    assert sizes == [100, 500, 500]
