"""
Token ID resolution and caching for Polymarket CLOB API.

Handles the mapping between market IDs and CLOB token IDs.
Token IDs are required for subscribing to the CLOB WebSocket.

Markets are fetched in batches of 50 from /markets/keyset (bounded
concurrency), which also leaves closed markets out, so dead books are never
subscribed. A batch that fails keeps its markets' current subscriptions and
is retried soon; open markets not accepting orders are rechecked now and then.
"""

import asyncio
import json
import time

import httpx
from loguru import logger

from core.http_retry import PermanentError, TransientError, fetch_json_with_retry
from core.markets import outcome_token_ids
from core.paths import GAMMA_API_BASE_URL, LIVE_DIR

# =============================================================================
# CONFIGURATION
# =============================================================================
REQUEST_TIMEOUT = 10.0
TOP_PORTFOLIOS = 200  # Markets of the best-ranked portfolios get live prices
KEYSET_BATCH = 50  # /markets/keyset ids per request (keeps URLs short)
MAX_CONCURRENT_FETCHES = 8
FAILED_BATCH_RETRY_SECONDS = 30  # Refetch after a batch exhausted its retries
UNTRADEABLE_RECHECK_SECONDS = 300  # Recheck open markets not accepting orders


def _is_tradeable(market: dict) -> bool:
    """Open for trading: subscribing to a closed market's book is wasted."""
    return (
        market.get("active") is True
        and market.get("closed") is not True
        and market.get("acceptingOrders") is not False
    )


def _mtime(path) -> float | None:
    """A file's modification time, or None if it doesn't exist."""
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _event_id(market: dict, fallback: str | None) -> str:
    """The Gamma event a market belongs to (Gamma no longer sends groupItemId)."""
    events = market.get("events") or []
    if events and isinstance(events[0], dict) and events[0].get("id"):
        return str(events[0]["id"])
    return str(fallback or market.get("id", ""))


# =============================================================================
# TOKEN RESOLVER
# =============================================================================


class TokenResolver:
    """
    Resolves market IDs to CLOB token IDs.

    The Polymarket CLOB WebSocket requires token IDs (clobTokenIds) for
    subscription, not market IDs. This class maintains the bidirectional
    mapping and handles refresh when portfolios.json or positions.json
    changes. Markets come from the top portfolios plus every open position
    (so positions outside the top portfolios still get live prices).
    """

    def __init__(self) -> None:
        # Token ID → metadata
        self._token_map: dict[str, dict] = {}

        # Market ID → [yes_token_id, no_token_id]
        self._market_to_tokens: dict[str, list[str]] = {}

        # File modification times seen at the last load (None = absent)
        self._portfolios_mtime: float | None = None
        self._positions_mtime: float | None = None
        # Both files were read fine at the last refresh and named no market
        self._sources_empty = False

        # Set by the last fetch: refetch on a timer, not only on file changes
        self._fetched_at = 0.0
        self._has_failed_batches = False
        self._has_paused_markets = False

        self._running = False

    async def start(self) -> None:
        """Initialize token mapping on startup."""
        if self._running:
            return

        logger.info("Starting TokenResolver")
        self._running = True
        await self.refresh()

    async def stop(self) -> None:
        """Stop the resolver (no-op, stateless)."""
        logger.info("Stopping TokenResolver")
        self._running = False

    def get_token_ids(self) -> list[str]:
        """Get all known token IDs for WebSocket subscription."""
        return list(self._token_map.keys())

    def get_token_metadata(self, token_id: str) -> dict | None:
        """
        Get metadata for a token ID.

        Returns:
            {market_id, question, side, event_id} or None if unknown.
        """
        return self._token_map.get(token_id)

    def get_market_id(self, token_id: str) -> str | None:
        """Get market ID for a token (quick lookup)."""
        meta = self._token_map.get(token_id)
        return meta["market_id"] if meta else None

    def get_tokens_for_market(self, market_id: str) -> list[str]:
        """Get [yes_token, no_token] for a market."""
        return self._market_to_tokens.get(market_id, [])

    def get_all_market_tokens(self) -> dict[str, list[str]]:
        """Get all market_id → [yes_token, no_token] mappings (copy)."""
        return self._market_to_tokens.copy()

    def should_refresh(self) -> bool:
        """Check if token mapping needs refresh (portfolios/positions changed)."""
        # First load or no tokens (unless the sources really are empty)
        if not self._token_map and not self._sources_empty:
            return True

        age = time.monotonic() - self._fetched_at
        if self._has_failed_batches and age >= FAILED_BATCH_RETRY_SECONDS:
            return True
        if self._has_paused_markets and age >= UNTRADEABLE_RECHECK_SECONDS:
            return True

        # Created, modified or deleted since the last load
        for path, seen in (
            (LIVE_DIR / "portfolios.json", self._portfolios_mtime),
            (LIVE_DIR / "positions.json", self._positions_mtime),
        ):
            if _mtime(path) != seen:
                logger.debug(f"{path.name} changed, refresh needed")
                return True

        return False

    async def refresh(self) -> None:
        """Reload market IDs and refetch token mapping from Gamma API."""
        events, events_mtime = await self._load_market_ids_from_portfolios()
        position_ids, positions_mtime = self._load_market_ids_from_positions()
        # Both mtimes are recorded only when both reads succeed: a failed read
        # of an unchanged file must not hide a change to the other one, so
        # the next check retries both.
        if events is not None and position_ids is not None:
            self._portfolios_mtime = events_mtime
            self._positions_mtime = positions_mtime
        elif self._token_map:
            logger.warning("Keeping the current subscriptions: a source failed to load")
            return
        market_events = dict(events or {})
        for market_id in position_ids or set():
            market_events.setdefault(market_id, None)

        self._sources_empty = (
            not market_events and events is not None and position_ids is not None
        )
        if not market_events:
            logger.warning("No market IDs found in portfolios.json or positions")
            if self._sources_empty:
                # Nothing left to price: let the aggregator unsubscribe
                self._token_map = {}
                self._market_to_tokens = {}
            return

        await self._fetch_token_map(market_events)

    async def _load_market_ids_from_portfolios(
        self,
    ) -> tuple[dict[str, str | None] | None, float | None]:
        """Market IDs of the top portfolios -> their event (group) ID, and the
        file's mtime when read.

        None if the file exists but can't be read or isn't a portfolio list.
        """
        portfolios_path = LIVE_DIR / "portfolios.json"
        mtime = _mtime(portfolios_path)

        if not portfolios_path.exists():
            logger.warning(f"portfolios.json not found at {portfolios_path}")
            return {}, mtime

        try:
            data = json.loads(portfolios_path.read_text())
            portfolios = data.get("portfolios") if isinstance(data, dict) else data
            if not isinstance(portfolios, list):
                raise TypeError("not a list of portfolios")

            # group_id is the Gamma event ID (groups are built per event)
            market_events: dict[str, str | None] = {}
            for p in portfolios[:TOP_PORTFOLIOS]:
                for side in ("target", "cover"):
                    if market_id := p.get(f"{side}_market_id"):
                        market_events[str(market_id)] = p.get(f"{side}_group_id")

            logger.info(
                f"Loaded {len(market_events)} market IDs from portfolios.json"
            )
            return market_events, mtime

        except (json.JSONDecodeError, OSError, AttributeError, TypeError) as e:
            logger.error(f"Error loading portfolios.json: {e}")
            return None, mtime

    def _load_market_ids_from_positions(self) -> tuple[set[str] | None, float | None]:
        """Markets of recorded positions (read-only), so they stay priced, and
        the file's mtime when read.

        None if the file exists but can't be read or isn't a list of
        positions (PositionStorage refuses such a file; reading it as no
        positions would drop their subscriptions).
        """
        positions_path = LIVE_DIR / "positions.json"
        mtime = _mtime(positions_path)
        try:
            entries = (
                json.loads(positions_path.read_text()) if mtime is not None else []
            )
            if not isinstance(entries, list):
                raise TypeError("not a list of positions")
            ids = set()
            for entry in entries:
                for side in ("target", "cover"):
                    if market_id := entry.get(f"{side}_market_id"):
                        ids.add(str(market_id))
        except (json.JSONDecodeError, OSError, AttributeError, TypeError) as e:
            logger.warning(f"Could not read positions for price subscription: {e}")
            return None, mtime
        return ids, mtime

    async def _fetch_markets(
        self, client: httpx.AsyncClient, batch: list[str]
    ) -> list[dict] | None:
        """One /markets/keyset call for up to KEYSET_BATCH market IDs.

        Gamma's keyset endpoint leaves closed markets out by default. None
        if the call failed (unlike an empty answer).
        """
        try:
            payload = await fetch_json_with_retry(
                client,
                f"{GAMMA_API_BASE_URL}/markets/keyset",
                params=[("id", mid) for mid in batch] + [("limit", len(batch))],
            )
        except (
            httpx.RequestError,
            json.JSONDecodeError,
            TransientError,
            PermanentError,
        ) as e:
            logger.warning(f"Error fetching markets {batch[:3]}...: {e}")
            return None
        if isinstance(payload, dict):
            return payload.get("markets", []) or []
        return payload if isinstance(payload, list) else []

    async def _fetch_token_map(self, market_events: dict[str, str | None]) -> None:
        """Fetch token IDs from Gamma for all markets, batched and concurrent."""
        new_token_map: dict[str, dict] = {}
        new_market_to_tokens: dict[str, list[str]] = {}

        ids = list(market_events)
        batches = [ids[i : i + KEYSET_BATCH] for i in range(0, len(ids), KEYSET_BATCH)]
        semaphore = asyncio.Semaphore(MAX_CONCURRENT_FETCHES)

        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:

            async def fetch(batch: list[str]) -> list[dict] | None:
                async with semaphore:
                    return await self._fetch_markets(client, batch)

            results = await asyncio.gather(*(fetch(b) for b in batches))

        skipped_closed = 0
        paused = 0
        for market in (m for batch in results for m in batch or []):
            market_id = str(market.get("id", ""))
            if market_id not in market_events:
                continue
            if not _is_tradeable(market):
                skipped_closed += 1
                paused += market.get("closed") is not True
                continue

            # v1 clobTokenIds / v2 positionIds, chosen by version; the
            # market WebSocket takes the same IDs for both
            clob_token_ids = outcome_token_ids(market)
            if len(clob_token_ids) < 2:
                logger.warning(
                    f"Market {market_id} has no usable token IDs "
                    f"(version {market.get('version')!r})"
                )
                continue

            # Get outcomes (YES/NO sides)
            outcomes = market.get("outcomes", ["Yes", "No"])
            if isinstance(outcomes, str):
                try:
                    outcomes = json.loads(outcomes)
                except json.JSONDecodeError:
                    outcomes = ["Yes", "No"]

            question = market.get("question", "")
            event_id = _event_id(market, market_events.get(market_id))

            # Map tokens
            yes_token = clob_token_ids[0]
            no_token = clob_token_ids[1]

            new_token_map[yes_token] = {
                "market_id": market_id,
                "question": question,
                "side": outcomes[0] if outcomes else "Yes",
                "event_id": event_id,
            }
            new_token_map[no_token] = {
                "market_id": market_id,
                "question": question,
                "side": outcomes[1] if len(outcomes) > 1 else "No",
                "event_id": event_id,
            }

            new_market_to_tokens[market_id] = [yes_token, no_token]

        # A failed batch keeps its markets' current subscriptions until a
        # retry gets an answer
        failed_ids = [
            mid for batch, got in zip(batches, results) if got is None for mid in batch
        ]
        for market_id in failed_ids:
            tokens = self._market_to_tokens.get(market_id)
            if tokens and market_id not in new_market_to_tokens:
                new_market_to_tokens[market_id] = tokens
                for token in tokens:
                    if token in self._token_map:
                        new_token_map[token] = self._token_map[token]

        # Update maps
        self._token_map = new_token_map
        self._market_to_tokens = new_market_to_tokens
        self._fetched_at = time.monotonic()
        self._has_failed_batches = bool(failed_ids)
        self._has_paused_markets = paused > 0

        missing = len(market_events) - len(new_market_to_tokens) - skipped_closed
        logger.info(
            f"Token mapping updated: {len(new_token_map)} tokens "
            f"({len(new_market_to_tokens)} markets; {skipped_closed} closed, "
            f"{missing} not returned or unusable)"
        )


# =============================================================================
# SINGLETON
# =============================================================================

token_resolver = TokenResolver()
