"""
07: Stream Real-Time Prices from the Polymarket CLOB WebSocket.

WHAT IT DOES
    Subscribes to the market WebSocket for the tokens in our portfolios and
    logs book snapshots, best bid/ask changes and trades. Mirrors
    backend/server/token_resolver.py + clob_websocket.py.

WHY WE NEED THIS
    Polling REST prices is slow and heavy; one WebSocket pushes best
    bid/ask changes within ~100ms, which keeps portfolio prices live.

HOW IT WORKS
    1. Market IDs from data/_live/portfolios.json (top 200 portfolios) plus
       every recorded position in data/_live/positions.json (read-only); if
       none resolve, the top --sample markets by 24h volume
    2. Gamma /markets/keyset?id=...&limit=N in batches of 50 (8 at once) →
       token IDs by protocol version (v2 positionIds, v1 clobTokenIds, other
       versions skipped). Closed / inactive / not-accepting-orders markets
       are dropped: their books are dead
    3. One connection per 500 tokens. Each subscribes, sends "PING" every
       10 s and reconnects when nothing (PONG or data) arrived for 30 s;
       reconnect backoff doubles up to 60 s and only resets after a
       connection stayed up 60 s
    4. Best price from a book snapshot = max bid / min ask (levels arrive
       worst-to-best, so the first level is NOT the best); price_change
       entries with neither best_bid nor best_ask are skipped
    5. Per market, the buy prices: yes_ask = YES token's best ask, else
       1 - NO token's best bid; no_ask the other way round (market_quotes)

CLOB WEBSOCKET API
    Endpoint: wss://ws-subscriptions-clob.polymarket.com/ws/market
    Subscribe: {"assets_ids": [...], "type": "market"} (500 per connection here)
    Heartbeat: send "PING" text, server answers "PONG"
    Events: book, price_change, last_trade_price, tick_size_change

INPUT
    data/_live/portfolios.json (optional), Gamma API (public)

OUTPUT
    Logs only

USAGE
    uv run --frozen --project backend experiments/07_websocket_prices.py --duration 30
"""

import asyncio
import json
import logging
import argparse
import signal
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
import websockets

# =============================================================================
# CONFIGURATION
# =============================================================================

GAMMA_API_BASE_URL = "https://gamma-api.polymarket.com"
CLOB_WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"

# Paths
DATA_DIR = Path(__file__).parent.parent / "data"
LIVE_DIR = DATA_DIR / "_live"
PORTFOLIOS_PATH = LIVE_DIR / "portfolios.json"
POSITIONS_PATH = LIVE_DIR / "positions.json"

# WebSocket settings (same as production clob_websocket.py)
PING_INTERVAL_SECONDS = 10
PONG_TIMEOUT_SECONDS = 30
RECONNECT_BASE_SECONDS = 2
RECONNECT_MAX_SECONDS = 60
STABLE_CONNECTION_SECONDS = 60
MAX_TOKENS_PER_CONNECTION = 500  # more tokens → more connections
REQUEST_TIMEOUT = 10.0
KEYSET_BATCH = 50  # /markets/keyset ids per request
MAX_CONCURRENT_FETCHES = 8
MAX_PORTFOLIOS = 200  # same cap as production token_resolver
DEFAULT_SAMPLE_MARKETS = 5
SUPPORTED_MARKET_VERSIONS = ("v1", "v2")

# Logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%H:%M:%S",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger(__name__)


# =============================================================================
# DATA LOADING
# =============================================================================


def load_market_ids_from_portfolios() -> list[str]:
    """Unique target/cover market IDs from the top portfolios."""
    if not PORTFOLIOS_PATH.exists():
        log.warning(f"Portfolios file not found: {PORTFOLIOS_PATH}")
        return []

    data = json.loads(PORTFOLIOS_PATH.read_text())
    portfolios = data.get("portfolios", []) if isinstance(data, dict) else data

    market_ids = set()
    for p in portfolios[:MAX_PORTFOLIOS]:
        if target_id := p.get("target_market_id"):
            market_ids.add(str(target_id))
        if cover_id := p.get("cover_market_id"):
            market_ids.add(str(cover_id))

    log.info(f"Loaded {len(market_ids)} unique market IDs from portfolios")
    return list(market_ids)


def load_market_ids_from_positions() -> list[str]:
    """Markets of recorded positions, so they get live prices too (read-only)."""
    if not POSITIONS_PATH.exists():
        return []
    try:
        entries = json.loads(POSITIONS_PATH.read_text())
    except json.JSONDecodeError:
        return []
    ids = {
        str(e[f"{side}_market_id"])
        for e in entries
        for side in ("target", "cover")
        if e.get(f"{side}_market_id")
    }
    log.info(f"Loaded {len(ids)} market IDs from positions")
    return list(ids)


def is_tradeable(market: dict) -> bool:
    """Open for trading: a closed market's book is dead."""
    return (
        market.get("active") is True
        and market.get("closed") is not True
        and market.get("acceptingOrders") is not False
    )


def outcome_token_ids(market: dict) -> list[str]:
    """Trading IDs [YES, NO] chosen by the market's protocol version.

    v2 → positionIds, v1 → clobTokenIds (Gamma may send both; the version
    decides). Missing/unknown versions give []. Copy of core/markets.py.
    """
    version = market.get("version")
    if version not in SUPPORTED_MARKET_VERSIONS:
        return []
    if version == "v2":
        raw = market.get("positionIds") or []
    else:
        raw = market.get("clobTokenIds") or "[]"
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return []
    return [str(i) for i in raw if str(i).isdigit()]


def add_market_tokens(
    token_map: dict[str, dict], market: dict, market_tokens: dict[str, list[str]]
) -> bool:
    """Map a market's YES/NO token IDs to display metadata. False if unusable."""
    token_ids = outcome_token_ids(market)
    if len(token_ids) < 2:
        log.warning(
            f"Market {market.get('id')} has no usable token IDs (version {market.get('version')!r})"
        )
        return False

    outcomes = market.get("outcomes", ["Yes", "No"])
    if isinstance(outcomes, str):
        outcomes = json.loads(outcomes)
    question = market.get("question", "")
    for i, token_id in enumerate(token_ids[:2]):
        token_map[token_id] = {
            "market_id": str(market.get("id")),
            "question": question,
            "side": outcomes[i] if i < len(outcomes) else ("Yes", "No")[i],
        }
    market_tokens[str(market.get("id"))] = token_ids[:2]
    return True


async def fetch_token_map(
    market_ids: list[str],
) -> tuple[dict[str, dict], dict[str, list[str]]]:
    """Resolve market IDs to {token_id: {market_id, question, side}} and
    {market_id: [yes_token, no_token]}: keyset batches, bounded concurrency."""
    token_map: dict[str, dict] = {}
    market_tokens: dict[str, list[str]] = {}
    wanted = set(market_ids)
    batches = [
        market_ids[i : i + KEYSET_BATCH] for i in range(0, len(market_ids), KEYSET_BATCH)
    ]
    semaphore = asyncio.Semaphore(MAX_CONCURRENT_FETCHES)

    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:

        async def fetch(batch: list[str]) -> list[dict]:
            # Without an explicit limit keyset returns only 20 of the ids;
            # it leaves closed markets out by default.
            params = [("id", mid) for mid in batch] + [("limit", len(batch))]
            async with semaphore:
                try:
                    resp = await client.get(
                        f"{GAMMA_API_BASE_URL}/markets/keyset", params=params
                    )
                    resp.raise_for_status()
                    return resp.json().get("markets", [])
                except (httpx.HTTPError, json.JSONDecodeError) as e:
                    log.warning(f"Error fetching markets {batch[:3]}...: {e}")
                    return []

        results = await asyncio.gather(*(fetch(b) for b in batches))

    for market in (m for batch in results for m in batch):
        if str(market.get("id")) not in wanted or not is_tradeable(market):
            continue  # closed markets have no live book
        add_market_tokens(token_map, market, market_tokens)

    log.info(f"Resolved {len(token_map)} token IDs from {len(market_ids)} markets")
    return token_map, market_tokens


async def fetch_sample_token_map(count: int) -> tuple[dict[str, dict], dict[str, list[str]]]:
    """Fallback: tokens of the top active markets by 24h volume."""
    params = {
        "active": "true",
        "closed": "false",
        "order": "volume24hr",
        "ascending": "false",
        "limit": count,
    }
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
        resp = await client.get(f"{GAMMA_API_BASE_URL}/markets/keyset", params=params)
        resp.raise_for_status()
        markets = resp.json().get("markets", [])

    token_map: dict[str, dict] = {}
    market_tokens: dict[str, list[str]] = {}
    for market in filter(is_tradeable, markets):  # same rule as explicit IDs
        add_market_tokens(token_map, market, market_tokens)
    log.info(f"Sample: {len(token_map)} token IDs from {len(markets)} top-volume markets")
    return token_map, market_tokens


# =============================================================================
# PRICES (copy of production chunking, backoff and market_quotes)
# =============================================================================


def chunk_tokens(token_ids: list[str], size: int = MAX_TOKENS_PER_CONNECTION):
    """Split token IDs into per-connection subscription lists."""
    return [token_ids[i : i + size] for i in range(0, len(token_ids), size)]


def backoff_seconds(attempt: int) -> float:
    """Exponential reconnect delay for the given consecutive failure count."""
    return min(RECONNECT_BASE_SECONDS * (2**attempt), RECONNECT_MAX_SECONDS)


def _book_price(value: object) -> float | None:
    """A book price strictly between 0 and 1, else None."""
    if value is None:
        return None
    try:
        price = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return price if 0.0 < price < 1.0 else None


def _mirror(price: float | None) -> float | None:
    return round(1.0 - price, 4) if price is not None else None


def market_quotes(yes_data: dict, no_data: dict) -> dict:
    """Bid/ask per side from the two tokens' books: a side's ask is its own
    token's best ask, else 1 - the other token's best bid (same for bids)."""
    yes_bid = _book_price(yes_data.get("bid"))
    yes_ask = _book_price(yes_data.get("ask"))
    no_bid = _book_price(no_data.get("bid"))
    no_ask = _book_price(no_data.get("ask"))
    return {
        "yes_bid": yes_bid if yes_bid is not None else _mirror(no_ask),
        "yes_ask": yes_ask if yes_ask is not None else _mirror(no_bid),
        "no_bid": no_bid if no_bid is not None else _mirror(yes_ask),
        "no_ask": no_ask if no_ask is not None else _mirror(yes_bid),
    }


# =============================================================================
# WEBSOCKET CLIENT
# =============================================================================


class PolymarketPriceStream:
    """WebSocket client for streaming Polymarket CLOB prices."""

    def __init__(self, token_map: dict[str, dict], market_tokens: dict[str, list[str]]):
        self.token_map = token_map
        self.market_tokens = market_tokens
        self.token_ids = list(token_map.keys())
        self._running = False

        # Stats
        self.events_received = 0
        self.price_changes_received = 0
        self.reconnects = 0
        self.last_prices: dict[str, dict] = {}  # token_id -> {bid, ask, time}

    async def connect(self) -> None:
        """Open one connection per MAX_TOKENS_PER_CONNECTION tokens and stream."""
        chunks = chunk_tokens(self.token_ids)
        log.info(
            f"Subscribing to {len(self.token_ids)} token IDs over {len(chunks)} connection(s)"
        )
        self._running = True
        try:
            await asyncio.gather(
                *(self._connection_loop(i, chunk) for i, chunk in enumerate(chunks))
            )
        finally:
            self._running = False

    async def _connection_loop(self, index: int, token_ids: list[str]) -> None:
        """One connection with reconnects; backoff resets only after a stable one."""
        failures = 0
        while self._running:
            connected_at = None
            try:
                log.info(f"Connecting to {CLOB_WS_URL} [{index}]")
                async with websockets.connect(
                    CLOB_WS_URL,
                    ping_interval=None,  # Polymarket wants text PINGs
                    ping_timeout=None,
                ) as ws:
                    connected_at = time.monotonic()
                    await ws.send(json.dumps({"assets_ids": token_ids, "type": "market"}))
                    log.info(f"[{index}] Subscription sent ({len(token_ids)} tokens)")
                    last_seen = [time.monotonic()]
                    heartbeat = asyncio.create_task(self._heartbeat(ws, last_seen))
                    try:
                        await self._message_loop(ws, last_seen)
                    finally:
                        heartbeat.cancel()
            except websockets.exceptions.ConnectionClosed as e:
                log.warning(f"[{index}] WebSocket connection closed: {e}")
            except Exception as e:
                log.error(f"[{index}] WebSocket error: {e}")

            if not self._running:
                break
            # Production marks these books stale and stops quoting from them;
            # drop them so the asks shown come only from fresh snapshots
            for token_id in token_ids:
                self.last_prices.pop(token_id, None)
            if connected_at and time.monotonic() - connected_at >= STABLE_CONNECTION_SECONDS:
                failures = 0
            delay = backoff_seconds(failures)
            failures += 1
            self.reconnects += 1
            log.info(f"[{index}] Reconnecting in {delay}s (attempt {failures})")
            await asyncio.sleep(delay)

    async def _heartbeat(self, ws, last_seen: list[float]) -> None:
        """Send PING; close the socket if no PONG or data came back in time."""
        while True:
            await asyncio.sleep(PING_INTERVAL_SECONDS)
            if time.monotonic() - last_seen[0] > PONG_TIMEOUT_SECONDS:
                log.warning(f"No PONG or data for {PONG_TIMEOUT_SECONDS}s, reconnecting")
                await ws.close()
                return
            try:
                await ws.send("PING")
            except Exception as e:
                log.warning(f"Failed to send PING: {e}")
                await ws.close()
                return

    async def _message_loop(self, ws, last_seen: list[float]) -> None:
        """Process incoming WebSocket messages."""
        async for message in ws:
            last_seen[0] = time.monotonic()
            self.events_received += 1
            receive_time = datetime.now(timezone.utc)

            # Skip PONG responses
            if message == "PONG":
                continue

            try:
                data = json.loads(message)

                # Handle array of events (initial book snapshots come as array)
                if isinstance(data, list):
                    for item in data:
                        self._process_event(item, receive_time)
                else:
                    self._process_event(data, receive_time)

            except json.JSONDecodeError:
                log.warning(f"Failed to parse message: {message[:100]}")
            except Exception as e:
                log.error(f"Error processing message: {e}")
                log.debug(f"Message was: {message[:500]}")

    def _process_event(self, data: dict, receive_time: datetime) -> None:
        """Process a single event from the WebSocket."""
        event_type = data.get("event_type")

        if event_type == "book":
            self._handle_book(data, receive_time)
        elif event_type == "price_change":
            self._handle_price_change(data, receive_time)
        elif event_type == "last_trade_price":
            self._handle_last_trade(data, receive_time)
        elif event_type == "tick_size_change":
            log.debug(f"Tick size change: {data}")
        else:
            log.debug(f"Unknown event type: {event_type}")

    def _handle_book(self, data: dict, receive_time: datetime) -> None:
        """Handle full order book snapshot."""
        asset_id = data.get("asset_id", "unknown")
        meta = self.token_map.get(asset_id, {})

        bids = data.get("bids", [])
        asks = data.get("asks", [])

        # Handle different formats: [["price", "size"], ...] or [{"price": x}, ...]
        # Levels arrive worst-to-best, so take max bid / min ask, not orders[0].
        def level_prices(orders: list) -> list[float]:
            out = []
            for o in orders:
                if isinstance(o, dict):
                    out.append(float(o.get("price", 0)))
                elif isinstance(o, list) and o:
                    out.append(float(o[0]))
                elif o:
                    out.append(float(o))
            return out

        bid_prices, ask_prices = level_prices(bids), level_prices(asks)
        best_bid = max(bid_prices) if bid_prices else None
        best_ask = min(ask_prices) if ask_prices else None

        self.last_prices[asset_id] = {
            "bid": best_bid,
            "ask": best_ask,
            "time": receive_time,
        }

        question = meta.get("question", "?")[:40]
        side = meta.get("side", "?")
        log.info(
            f"📖 BOOK | {side:3} | bid={best_bid or 'N/A':>6} ask={best_ask or 'N/A':>6} "
            f"| {self._asks_text(asset_id)} | {question}"
        )

    def _asks_text(self, token_id: str) -> str:
        """The market's buy prices (yes_ask / no_ask) after this update."""
        market_id = self.token_map.get(token_id, {}).get("market_id")
        tokens = self.market_tokens.get(market_id or "", [])
        if len(tokens) < 2:
            return "asks N/A"
        q = market_quotes(self.last_prices.get(tokens[0], {}), self.last_prices.get(tokens[1], {}))
        return f"yes_ask={q['yes_ask'] or 'N/A'} no_ask={q['no_ask'] or 'N/A'}"

    def _handle_price_change(self, data: dict, receive_time: datetime) -> None:
        """Handle incremental price updates."""
        self.price_changes_received += 1

        # Estimate latency from timestamp if available
        ts = data.get("timestamp")
        latency_ms = None
        if ts:
            try:
                ts_int = int(ts) if isinstance(ts, str) else ts
                event_time = datetime.fromtimestamp(ts_int / 1000, tz=timezone.utc)
                latency_ms = (receive_time - event_time).total_seconds() * 1000
            except (ValueError, TypeError):
                pass

        for change in data.get("price_changes", []):
            asset_id = change.get("asset_id", "unknown")
            meta = self.token_map.get(asset_id, {})

            best_bid = change.get("best_bid")
            best_ask = change.get("best_ask")
            if not best_bid and not best_ask:
                continue  # nothing to show (production skips these too)

            # Update cache; a side missing from the update is cleared, as in
            # production, so the other token's mirrored price takes over
            self.last_prices[asset_id] = {
                "bid": float(best_bid) if best_bid else None,
                "ask": float(best_ask) if best_ask else None,
                "time": receive_time,
            }

            question = meta.get("question", "?")[:40]
            side = meta.get("side", "?")
            latency_str = f"{latency_ms:>5.0f}ms" if latency_ms else "  N/A"

            log.info(
                f"💱 PRICE | {side:3} | bid={best_bid or 'N/A':>6} ask={best_ask or 'N/A':>6} "
                f"| {self._asks_text(asset_id)} | lat={latency_str} | {question}"
            )

    def _handle_last_trade(self, data: dict, receive_time: datetime) -> None:
        """Handle trade execution events."""
        asset_id = data.get("asset_id", "unknown")
        meta = self.token_map.get(asset_id, {})

        price = data.get("price")
        size = data.get("size")
        side = data.get("side", "?")

        question = meta.get("question", "?")[:40]
        outcome = meta.get("side", "?")

        if price is None:
            log.debug(f"Trade event without price: {data}")
            return
        log.info(
            f"🔄 TRADE | {outcome:3} | price={price:>6} size={size or '?':>8} side={side:4} "
            f"| {question}"
        )

    def stop(self) -> None:
        """Signal the client to stop."""
        self._running = False

    def print_summary(self) -> None:
        """Print statistics summary."""
        log.info("=" * 60)
        log.info("WEBSOCKET SESSION SUMMARY")
        log.info(f"  Total events received: {self.events_received}")
        log.info(f"  Price changes: {self.price_changes_received}")
        log.info(f"  Reconnects: {self.reconnects}")
        log.info(f"  Tokens tracked: {len(self.last_prices)}")
        log.info("=" * 60)


# =============================================================================
# MAIN
# =============================================================================


async def main(duration: int | None, sample: int) -> None:
    """Resolve tokens, then stream until Ctrl+C or --duration seconds."""
    market_ids = load_market_ids_from_portfolios()
    market_ids += [m for m in load_market_ids_from_positions() if m not in market_ids]
    token_map, market_tokens = await fetch_token_map(market_ids)
    if not token_map:
        log.warning("No live portfolio tokens; using top-volume markets instead")
        token_map, market_tokens = await fetch_sample_token_map(sample)
    if not token_map:
        log.error("No token IDs resolved. Cannot proceed.")
        return

    client = PolymarketPriceStream(token_map, market_tokens)
    loop = asyncio.get_running_loop()
    main_task = asyncio.current_task()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, main_task.cancel)

    try:
        if duration:
            log.info(f"Running for {duration} seconds...")
            await asyncio.wait_for(client.connect(), timeout=duration)
        else:
            log.info("Running until interrupted (Ctrl+C to stop)...")
            await client.connect()
    except asyncio.TimeoutError:
        log.info(f"Duration limit ({duration}s) reached.")
        client.stop()
    except asyncio.CancelledError:
        log.info("Shutdown signal received.")
        client.stop()

    client.print_summary()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Stream CLOB prices over WebSocket")
    parser.add_argument("--duration", type=int, help="Stop after N seconds")
    parser.add_argument(
        "--sample",
        type=int,
        default=DEFAULT_SAMPLE_MARKETS,
        help="Top-volume markets to use when portfolios give no live tokens",
    )
    args = parser.parse_args()
    asyncio.run(main(args.duration, args.sample))
