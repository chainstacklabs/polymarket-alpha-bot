"""
08: Detect New Polymarket Events (and New Markets in Known Events) by Polling.

WHAT IT DOES
    Polls the Gamma API for the newest events in a tag and logs the ones
    not seen before, plus known events whose market set changed. Mirrors
    backend/core/market_poller.py, minus the processing (production runs
    process_new_event() on each new or changed event, in a worker thread).

WHY WE NEED THIS
    The batch pipeline fetches once per run. Polling keeps portfolios fresh
    by picking up new events between runs. Gamma has no push feed for new
    markets (the CLOB WebSocket only covers known tokens), so we poll.

HOW IT WORKS
    1. Resolve the tag slug to an ID once (/tags/slug/{slug})
    2. Every --interval seconds (min 30, as in production) GET
       /events/keyset?tag_id=X&active=true&closed=false
       &order=startDate&ascending=false&limit=200 (newest first; oldest-first
       would almost never show new events)
    3. Keep active events with at least one active market on a supported
       protocol (version v1 or v2)
    4. Per event, the market IDs the pipeline would group (grouped_market_ids:
       placeholders, markets without outcomePrices and markets with an
       empty book on both sides dropped, as in build_group_from_event)
    5. New = event ID not seen; changed = its market IDs differ from what was
       seen. The first poll only fills the seen map (production loads it
       from the finished active groups in state). Production marks an event
       seen only after it was processed; this demo marks it right away. A
       seen event that can no longer form a group is reported with no
       markets (production retires its portfolios). Production also keeps
       an event whose processing failed (or never finished) as seen-None,
       a candidate on every poll until it succeeds

INPUT
    https://gamma-api.polymarket.com (public, no auth)

OUTPUT
    Logs; new events (if any) to data/08_new_market_polling/<timestamp>/new_events.json

USAGE
    uv run --frozen --project backend experiments/08_new_market_polling.py --duration 300
    uv run --frozen --project backend experiments/08_new_market_polling.py --tag crypto
"""

import argparse
import asyncio
import json
import logging
import re
import signal
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

# =============================================================================
# CONFIGURATION
# =============================================================================

GAMMA_API_BASE_URL = "https://gamma-api.polymarket.com"
DEFAULT_TAG = "politics"
DEFAULT_POLL_INTERVAL_SECONDS = 60
MIN_POLL_INTERVAL = 30  # never poll faster than this
PAGE_SIZE = 200
REQUEST_TIMEOUT = 30.0
SUPPORTED_MARKET_VERSIONS = ("v1", "v2")

# Grouping rules (copy of core/steps/groups.py)
PLACEHOLDER_PATTERN = re.compile(r"^Person [A-Z]$")
MIN_MARKETS_PER_GROUP = 1

OUTPUT_DIR = Path(__file__).parent.parent / "data" / "08_new_market_polling"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%H:%M:%S",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger(__name__)


# =============================================================================
# HELPERS
# =============================================================================


def parse_json_field(value: Any) -> Any:
    """Parse JSON string field if needed."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            pass
    return value


def is_active(item: dict[str, Any]) -> bool:
    """Check if event/market is active and not closed."""
    return item.get("active") is True and item.get("closed") is not True


def process_event_markets(event: dict[str, Any]) -> dict[str, Any]:
    """Keep active markets on a supported protocol; parse JSON fields."""
    json_fields = ["clobTokenIds", "outcomes", "outcomePrices"]
    markets = []
    for m in filter(is_active, event.get("markets", [])):
        if m.get("version") not in SUPPORTED_MARKET_VERSIONS:
            log.debug(f"Skipping market {m.get('id')}: protocol {m.get('version')!r}")
            continue
        markets.append({**m, **{f: parse_json_field(m[f]) for f in json_fields if f in m}})
    return {**event, "markets": markets}


async def fetch_newest_events(client: httpx.AsyncClient, tag_id: str | None) -> list[dict]:
    """One page of the newest active events (same params as production)."""
    params: dict[str, Any] = {
        "limit": PAGE_SIZE,
        "active": "true",
        "closed": "false",
        "order": "startDate",
        "ascending": "false",
    }
    if tag_id:
        params["tag_id"] = tag_id
    resp = await client.get("/events/keyset", params=params)
    resp.raise_for_status()
    data = resp.json()
    return data.get("events", []) if isinstance(data, dict) else data or []


def _open_price(value) -> float | None:
    """A book price strictly between 0 and 1, else None."""
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    return price if 0.0 < price < 1.0 else None


def is_tradeable_listing(m: dict) -> bool:
    """Has outcomePrices and at least one buyable side (groups.py's filter)."""
    prices = m.get("outcomePrices")
    if isinstance(prices, str):
        prices = parse_json_field(prices)
    if not isinstance(prices, list) or len(prices) < 2:
        return False
    try:
        float(prices[0]), float(prices[1])
    except (TypeError, ValueError):
        return False
    return _open_price(m.get("bestAsk")) is not None or _open_price(m.get("bestBid")) is not None


def grouped_market_ids(event: dict) -> set[str] | None:
    """Market IDs of the group build_group_from_event would make, or None."""
    markets = [
        m
        for m in event.get("markets", [])
        if not PLACEHOLDER_PATTERN.match(str(m.get("groupItemTitle") or ""))
        and is_tradeable_listing(m)
    ]
    if len(markets) < MIN_MARKETS_PER_GROUP:
        return None
    return {str(m.get("id", "")) for m in markets}


def find_candidate_events(
    events_raw: list[dict], seen: dict[str, set[str] | None]
) -> list[tuple[str, set[str], dict]]:
    """Active events that are new or whose grouped market IDs changed:
    (event_id, market IDs, processed event). A seen event that can no longer
    form a group comes back with no market IDs (production retires its
    portfolios); unseen and already retired (seen with no markets) ones are
    skipped. Seen-None (production: last processing failed) is always a
    candidate."""
    candidates = []
    for event in filter(is_active, events_raw):
        event_id = str(event.get("id", ""))
        if not event_id:
            continue
        processed = process_event_markets(event)
        signature = grouped_market_ids(processed)
        if signature is None:
            if seen.get(event_id, set()) != set():
                candidates.append((event_id, set(), processed))
            continue
        if seen.get(event_id) != signature:
            candidates.append((event_id, signature, processed))
    return candidates


# =============================================================================
# POLLING LOOP
# =============================================================================


async def poll(tag: str | None, interval: int, duration: int | None) -> list[dict]:
    """Poll until Ctrl+C or --duration; return the new events found."""
    interval = max(interval, MIN_POLL_INTERVAL)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    if duration:
        loop.call_later(duration, stop.set)

    seen: dict[str, set[str] | None] = {}
    discovered: list[dict] = []
    polls = 0
    log.info(
        f"Polling tag={tag or 'all'} every {interval}s "
        f"({f'{duration}s' if duration else 'until Ctrl+C'})"
    )

    async with httpx.AsyncClient(base_url=GAMMA_API_BASE_URL, timeout=REQUEST_TIMEOUT) as client:
        tag_id = None
        if tag:
            resp = await client.get(f"/tags/slug/{tag}")
            if resp.status_code == 200 and resp.json():
                tag_id = str(resp.json().get("id"))
                log.info(f"Resolved tag '{tag}' -> id={tag_id}")
            else:
                log.warning(f"Tag '{tag}' not found, polling all events")

        while not stop.is_set():
            try:
                candidates = find_candidate_events(
                    await fetch_newest_events(client, tag_id), seen
                )
                polls += 1
                if polls == 1:
                    seen.update({eid: sig for eid, sig, _ in candidates})
                    log.info(f"Baseline: {len(candidates)} events marked as seen")
                elif candidates:
                    log.info(f"Detected {len(candidates)} new or changed event(s)")
                    for event_id, signature, event in candidates[:5]:
                        before = seen.get(event_id)
                        what = (
                            "new"
                            if before is None
                            else f"+{len(signature - before)}/-{len(before - signature)} markets"
                        )
                        log.info(
                            f"  - [{event_id}] {event.get('title', '')[:60]} "
                            f"({what}, {len(signature)} markets, start {event.get('startDate')})"
                        )
                    for event_id, signature, event in candidates:
                        seen[event_id] = signature
                        discovered.append(event)
                else:
                    log.info(f"Poll {polls}: no new or changed events (seen {len(seen)})")
            except httpx.HTTPError as e:
                log.error(f"Polling error: {e}")

            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    log.info(f"Done: {polls} polls, {len(discovered)} new events, {len(seen)} seen")
    return discovered


def main() -> None:
    parser = argparse.ArgumentParser(description="Poll Gamma for new Polymarket events")
    parser.add_argument("--tag", default=DEFAULT_TAG, help="Tag slug, or 'none' for all")
    parser.add_argument("--interval", type=int, default=DEFAULT_POLL_INTERVAL_SECONDS)
    parser.add_argument("--duration", type=int, help="Stop after N seconds")
    args = parser.parse_args()

    tag = None if args.tag.lower() == "none" else args.tag
    discovered = asyncio.run(poll(tag, args.interval, args.duration))

    if discovered:
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        path = OUTPUT_DIR / timestamp / "new_events.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(discovered, indent=2, ensure_ascii=False))
        log.info(f"Saved {len(discovered)} new events to {path}")


if __name__ == "__main__":
    main()
