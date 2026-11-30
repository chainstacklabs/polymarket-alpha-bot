"""
CLOB WebSocket client for real-time price streaming from Polymarket.

Connects to the Polymarket CLOB WebSocket API and pushes price events
to an async queue for processing by the aggregation service.
"""

import asyncio
import json
import time
from datetime import datetime, timezone

import websockets
from loguru import logger

from core.paths import CLOB_WS_URL

# =============================================================================
# CONFIGURATION
# =============================================================================
# The market channel answers a "PING" text frame with "PONG" (checked live
# 2026-11-29). No message (PONG or data) for PONG_TIMEOUT_SECONDS means the
# connection is dead even if TCP hasn't noticed: close it and reconnect.
PING_INTERVAL_SECONDS = 10
PONG_TIMEOUT_SECONDS = 30
RECONNECT_BASE_SECONDS = 2
RECONNECT_MAX_SECONDS = 60
# Backoff only resets after a connection stayed up this long, so a server
# that accepts and immediately drops us doesn't get hammered every 2 s.
STABLE_CONNECTION_SECONDS = 60
# Tokens per connection; more tokens are spread over several connections.
MAX_TOKENS_PER_CONNECTION = 500


def chunk_tokens(token_ids: list[str], size: int = MAX_TOKENS_PER_CONNECTION):
    """Split token IDs into per-connection subscription lists."""
    return [token_ids[i : i + size] for i in range(0, len(token_ids), size)]


def backoff_seconds(attempt: int) -> float:
    """Exponential reconnect delay for the given consecutive failure count."""
    return min(RECONNECT_BASE_SECONDS * (2**attempt), RECONNECT_MAX_SECONDS)


# =============================================================================
# BOOK PARSING
# =============================================================================


def _level_price(level: object) -> float | None:
    """Price of one book level: {"price": "0.45", ...}, [price, size] or a bare price."""
    try:
        if isinstance(level, dict):
            return float(level["price"])
        if isinstance(level, (list, tuple)):
            return float(level[0])
        return float(level)  # type: ignore[arg-type]
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def best_book_price(levels: list | None, side: str) -> float | None:
    """Best price on one side of a book snapshot: highest bid or lowest ask.

    Polymarket sends levels worst-to-best (bids ascending, asks descending),
    so the first entry is the WORST price. Take max/min instead of relying on
    any ordering.
    """
    prices = [p for p in map(_level_price, levels or []) if p is not None]
    if not prices:
        return None
    return max(prices) if side == "bid" else min(prices)


# =============================================================================
# CLOB WEBSOCKET CLIENT
# =============================================================================


class ClobWebSocketClient:
    """
    WebSocket client for Polymarket CLOB price streaming.

    Handles:
    - One connection per MAX_TOKENS_PER_CONNECTION tokens
    - Auto-reconnection with exponential backoff (reset after a stable
      connection, not on every connect)
    - PING/PONG heartbeat with a timeout that forces a reconnect
    - Event parsing and queue dispatch; on disconnect a
      {"type": "disconnected", "token_ids": [...]} event marks those tokens'
      prices stale until the reconnect's book snapshots refresh them
    """

    def __init__(self, price_queue: asyncio.Queue, connect=None) -> None:
        """
        Initialize the WebSocket client.

        Args:
            price_queue: Queue to push price events to.
            connect: websockets.connect-compatible factory (tests inject one).
        """
        self._price_queue = price_queue
        self._connect = connect or websockets.connect
        self._token_ids: list[str] = []
        self._running = False
        self._tasks: list[asyncio.Task] = []
        self._sockets: dict[int, object] = {}

    @property
    def connection_count(self) -> int:
        """Connections currently open."""
        return len(self._sockets)

    async def start(self, token_ids: list[str]) -> None:
        """
        Start the WebSocket connections.

        Args:
            token_ids: List of CLOB token IDs to subscribe to.
        """
        if self._running:
            return
        self._running = True
        self._spawn(token_ids)

    def _spawn(self, token_ids: list[str]) -> None:
        self._token_ids = list(token_ids)
        chunks = chunk_tokens(self._token_ids)
        if len(chunks) > 1:
            logger.info(
                f"{len(self._token_ids)} tokens: using {len(chunks)} connections "
                f"of up to {MAX_TOKENS_PER_CONNECTION}"
            )
        logger.info(f"Starting ClobWebSocketClient with {len(self._token_ids)} tokens")
        self._tasks = [
            asyncio.create_task(self._connection_loop(i, chunk))
            for i, chunk in enumerate(chunks)
        ]

    async def _cancel_all(self) -> None:
        for task in self._tasks:
            if not task.done():
                task.cancel()
        for task in self._tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._tasks = []
        for ws in list(self._sockets.values()):
            try:
                await ws.close()
            except Exception:
                pass
        self._sockets = {}

    async def stop(self) -> None:
        """Stop all WebSocket connections."""
        logger.info("Stopping ClobWebSocketClient")
        self._running = False
        await self._cancel_all()
        logger.info("ClobWebSocketClient stopped")

    async def resubscribe(self, token_ids: list[str]) -> None:
        """
        Update subscription with new token IDs.

        Closes the current connections and opens new ones for the new tokens.
        The closed connections' tokens are marked stale (a cancelled loop
        sends no disconnect notice) until the new snapshots arrive.
        """
        if list(token_ids) == self._token_ids and self._tasks:
            return
        logger.info(f"Resubscribing to {len(token_ids)} tokens")
        await self._cancel_all()
        if self._token_ids:
            await self._notify_disconnected(self._token_ids)
        if self._running:
            self._spawn(token_ids)

    async def _connection_loop(self, index: int, token_ids: list[str]) -> None:
        """One connection's loop with auto-reconnection."""
        failures = 0
        while self._running:
            connected_at: float | None = None
            try:
                logger.info(f"Connecting to {CLOB_WS_URL} [{index}]")
                async with self._connect(
                    CLOB_WS_URL,
                    ping_interval=None,  # Polymarket wants text PINGs (below)
                    ping_timeout=None,
                ) as ws:
                    self._sockets[index] = ws
                    connected_at = time.monotonic()
                    subscription = {"assets_ids": token_ids, "type": "market"}
                    await ws.send(json.dumps(subscription))
                    logger.info(
                        f"WebSocket [{index}] connected, subscribed to "
                        f"{len(token_ids)} tokens"
                    )
                    await self._run_connection(ws)

            except asyncio.CancelledError:
                raise
            except websockets.exceptions.ConnectionClosed as e:
                logger.warning(f"WebSocket [{index}] connection closed: {e}")
            except Exception as e:
                logger.error(f"WebSocket [{index}] error: {e}")
            finally:
                self._sockets.pop(index, None)

            if not self._running:
                break
            await self._notify_disconnected(token_ids)

            # Reset the backoff only after a connection that stayed up
            if (
                connected_at is not None
                and time.monotonic() - connected_at >= STABLE_CONNECTION_SECONDS
            ):
                failures = 0
            delay = backoff_seconds(failures)
            failures += 1
            logger.info(
                f"WebSocket [{index}] reconnecting in {delay}s (attempt {failures})..."
            )
            await asyncio.sleep(delay)

        logger.info(f"WebSocket [{index}] connect loop stopped")

    async def _run_connection(self, ws) -> None:
        """Read messages and heartbeat until either ends the connection."""
        last_seen = [time.monotonic()]
        heartbeat = asyncio.create_task(self._heartbeat(ws, last_seen))
        try:
            await self._message_loop(ws, last_seen)
        finally:
            heartbeat.cancel()
            try:
                await heartbeat
            except (asyncio.CancelledError, Exception):
                pass

    async def _heartbeat(self, ws, last_seen: list[float]) -> None:
        """Send PING; close the socket if nothing came back in time."""
        while True:
            await asyncio.sleep(PING_INTERVAL_SECONDS)
            if time.monotonic() - last_seen[0] > PONG_TIMEOUT_SECONDS:
                logger.warning(
                    f"No PONG or data for {PONG_TIMEOUT_SECONDS}s, reconnecting"
                )
                await ws.close()
                return
            try:
                await ws.send("PING")
            except Exception as e:
                logger.warning(f"Ping failed: {e}")
                await ws.close()
                return

    async def _notify_disconnected(self, token_ids: list[str]) -> None:
        """Queue a disconnect notice, waiting for room if the queue is full:
        dropping it would leave the tokens' last prices looking fresh."""
        await self._price_queue.put(
            {"type": "disconnected", "token_ids": list(token_ids)}
        )

    async def _message_loop(self, ws, last_seen: list[float]) -> None:
        """Process incoming WebSocket messages."""
        async for message in ws:
            last_seen[0] = time.monotonic()
            if message == "PONG":
                logger.debug("PONG received")
                continue

            try:
                data = json.loads(message)

                # Handle array of events (initial book snapshots)
                if isinstance(data, list):
                    for item in data:
                        await self._process_event(item)
                else:
                    await self._process_event(data)

            except json.JSONDecodeError:
                logger.warning(f"Invalid JSON message: {message[:100]}")
            except Exception as e:
                logger.error(f"Error processing message: {e}")

    async def _process_event(self, data: dict) -> None:
        """Dispatch event to specific handler based on event_type."""
        event_type = data.get("event_type")

        if event_type == "price_change":
            await self._handle_price_change(data)
        elif event_type == "book":
            # Initial book snapshot - extract prices
            await self._handle_book(data)
        elif event_type == "last_trade_price":
            # Trade events - skip per user preference
            pass
        elif event_type == "tick_size_change":
            logger.debug(f"Tick size change: {data}")
        else:
            logger.debug(f"Unknown event type: {event_type}")

    async def _handle_price_change(self, data: dict) -> None:
        """
        Handle price_change events and push to queue.

        Event format:
        {
            "event_type": "price_change",
            "timestamp": 1234567890,
            "price_changes": [
                {"asset_id": "token_id", "best_bid": "0.52", "best_ask": "0.53"}
            ]
        }
        """
        receive_time = datetime.now(timezone.utc)

        for change in data.get("price_changes", []):
            token_id = change.get("asset_id")
            if not token_id:
                continue

            best_bid = change.get("best_bid")
            best_ask = change.get("best_ask")

            if not best_bid and not best_ask:
                continue

            try:
                self._price_queue.put_nowait(
                    {
                        "type": "price_change",
                        "token_id": token_id,
                        "bid": float(best_bid) if best_bid else None,
                        "ask": float(best_ask) if best_ask else None,
                        "timestamp": receive_time,
                    }
                )
            except asyncio.QueueFull:
                logger.warning(
                    f"Price queue full, dropping price_change for {token_id}"
                )

    async def _handle_book(self, data: dict) -> None:
        """
        Handle order book snapshots and extract best bid/ask.

        Event format:
        {
            "event_type": "book",
            "asset_id": "token_id",
            "bids": [[price, size], ...],
            "asks": [[price, size], ...]
        }
        """
        receive_time = datetime.now(timezone.utc)
        token_id = data.get("asset_id")
        if not token_id:
            return

        bids = data.get("bids", [])
        asks = data.get("asks", [])

        best_bid = best_book_price(bids, "bid")
        best_ask = best_book_price(asks, "ask")

        if best_bid is not None or best_ask is not None:
            try:
                self._price_queue.put_nowait(
                    {
                        "type": "book",
                        "token_id": token_id,
                        "bid": best_bid,
                        "ask": best_ask,
                        "timestamp": receive_time,
                    }
                )
            except asyncio.QueueFull:
                logger.warning(
                    f"Price queue full, dropping book snapshot for {token_id}"
                )
