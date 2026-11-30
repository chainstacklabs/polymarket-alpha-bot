"""
Incremental processing for single events/groups.

Processes new events as they're detected by polling, without running
the full batch pipeline. Reuses existing step functions with minimal
new code.

Three cases handled:
    Case A: Existing group whose market set changed
        - Save the group's current markets
        - Expand pairs touching this group (its own implication as target,
          other groups' implications that name it as cover)
        - Validate uncached pairs
        - Merge into portfolios (dropping ones on markets that left the event)

    Case B: New event (no cached implications yet)
        - Build group from event
        - Extract implications (bidirectional - already in single LLM call!)
        - Expand pairs touching this group
        - Validate uncached pairs
        - Merge into portfolios

    Retired: A tracked event that can no longer form a group (every market
    gone or without a book)
        - Mark its group inactive and drop the portfolios on its markets
          (an interrupted retirement is finished on the next poll)

An event whose markets didn't change is skipped, unless its last processing
never finished: a pending marker is set before the group is saved and cleared
after the export, so an interrupted run is redone on the next poll. If
implication extraction fails nothing is cached, so the poller retries the
event on its next poll. The same goes for pairs whose validation call
failed: what did validate is merged, and the event is redone next poll.

`process_new_event_sync` runs one event in a worker thread with its own event
loop, so SQLite, JSON exports and expansion don't block price streaming on
the server's loop.
"""

import asyncio
import json
import os
from dataclasses import asdict
from datetime import datetime, timezone

from loguru import logger

from core.models import close_all_llm_clients
from core.state import PipelineState, export_live_data, load_state
from core.steps.expand import expand_to_pairs
from core.steps.groups import build_group_from_event, extract_markets_from_groups
from core.steps.implications import extract_implications
from core.steps.portfolios import merge_and_save_portfolios
from core.steps.validate import (
    MIN_VIABILITY_SCORE,
    VALIDATION_PROMPT_VERSION,
    validate_pairs,
)

# =============================================================================
# CONFIGURATION
# =============================================================================

# LLM models (same as main pipeline) - validated at module load
IMPLICATIONS_LLM_MODEL = os.getenv("IMPLICATIONS_MODEL")
if not IMPLICATIONS_LLM_MODEL:
    raise ValueError("IMPLICATIONS_MODEL environment variable not set")

VALIDATION_LLM_MODEL = os.getenv("VALIDATION_MODEL")
if not VALIDATION_LLM_MODEL:
    raise ValueError("VALIDATION_MODEL environment variable not set")


# =============================================================================
# MAIN ENTRY POINT
# =============================================================================


def market_ids(group: dict | None) -> set[str]:
    """Market IDs of a group dict (empty for None)."""
    return {str(m["id"]) for m in (group or {}).get("markets", [])}


PENDING_PREFIX = "incremental_pending:"


def pending_key(group_id: str) -> str:
    """Metadata key set while a group's incremental processing is unfinished.

    Its value lists the markets that left the group and whose portfolios
    still have to be dropped, so a retry after an interruption drops them too.
    """
    return f"{PENDING_PREFIX}{group_id}"


def pending_group_ids(state: PipelineState) -> list[str]:
    """Groups whose incremental processing is unfinished."""
    return [
        key.removeprefix(PENDING_PREFIX)
        for key in state.get_metadata_keys(PENDING_PREFIX)
    ]


def resume_retirements_sync() -> list[dict]:
    """Finish retirements an earlier run left unfinished (pending marker on an
    inactive group). Run every poll: once an event closes, discovery (active
    events only) never returns it, so nothing else would finish them.
    """
    state = load_state()
    done = []
    try:
        active = {g["group_id"] for g in state.get_active_groups()}
        for group_id in pending_group_ids(state):
            if group_id in active or state.get_group(group_id) is None:
                continue
            try:
                done.append(_retire_group(group_id, state))
            except Exception as e:  # retried next poll; discovery still runs
                logger.warning(f"Retiring group {group_id} failed again: {e}")
        return done
    finally:
        state.close()


def pending_dropped(state: PipelineState, group_id: str) -> set[str]:
    """Market IDs an unfinished run still has to drop (old "1" markers: none)."""
    try:
        ids = json.loads(state.get_metadata(pending_key(group_id)) or "[]")
    except json.JSONDecodeError:
        return set()
    return {str(i) for i in ids} if isinstance(ids, list) else set()


def set_pending(state: PipelineState, group_id: str, dropped: set[str]) -> None:
    """Mark a group's processing unfinished until its portfolios are exported."""
    state.set_metadata(pending_key(group_id), json.dumps(sorted(dropped)))


def process_new_event_sync(event: dict) -> dict:
    """Run `process_new_event` to completion on a fresh event loop.

    Meant for `asyncio.to_thread`: the state connection and LLM clients are
    created and closed inside this thread's loop.
    """

    async def _run() -> dict:
        try:
            return await process_new_event(event)
        finally:
            await close_all_llm_clients()

    return asyncio.run(_run())


async def process_new_event(
    event: dict,
    state: PipelineState | None = None,
) -> dict:
    """
    Process a single new or changed event incrementally.

    Args:
        event: Raw event from Polymarket API (with markets array)
        state: Optional pipeline state (will load if not provided)

    Returns:
        Dict with processing summary:
        - case: "A" (changed markets) or "B" (new group)
        - group_id: The group ID processed
        - new_pairs: Number of candidate pairs expanded
        - validated_pairs: Number of pairs that are valid
        - portfolios: Number of portfolios after the merge
        - elapsed_seconds: Processing time
        or {"skipped": True, "reason": ...}
    """
    start_time = datetime.now(timezone.utc)
    own_state = state is None

    if own_state:
        state = load_state()

    try:
        # Step 1: Build group from event
        group = build_group_from_event(event)
        if not group:
            return _retire_group(str(event.get("id", "")), state)

        group_dict = asdict(group)
        group_id = group_dict["group_id"]

        # Step 2: New (no implications yet) or existing with changed markets?
        stored = state.get_group(group_id)
        is_new_group = state.get_implication(group_id) is None
        is_active = any(g["group_id"] == group_id for g in state.get_active_groups())
        # Includes markets dropped by an earlier run that was interrupted
        # after saving the group (the stored group already lacks them)
        dropped_market_ids = (
            market_ids(stored) | pending_dropped(state, group_id)
        ) - market_ids(group_dict)
        if (
            not is_new_group
            and is_active
            and state.get_metadata(pending_key(group_id)) is None
            and market_ids(stored) == market_ids(group_dict)
        ):
            return {"skipped": True, "reason": "unchanged"}

        logger.info(
            f"Processing event {group_id}: "
            f"{'NEW GROUP (Case B)' if is_new_group else 'CHANGED MARKETS (Case A)'}"
        )

        # Step 3: Add/update group and markets in state (marked active). The
        # marker keeps the shortcut above off until the export below is done.
        set_pending(state, group_id, dropped_market_ids)
        state.add_groups([group_dict])
        markets = extract_markets_from_groups([group_dict])
        state.add_markets(markets)

        # Step 4: Implications for a new group (cached ones are reused)
        active_groups = state.get_active_groups()
        if is_new_group:
            logger.info(
                f"Extracting implications for new group: {group_dict['title'][:50]}..."
            )
            # The LLM prompt extracts BOTH directions in one call:
            # implied_by (other -> this) and implies (this -> other)
            await extract_implications(
                new_groups=[group_dict],
                all_groups=active_groups,
                state=state,
                llm_model=IMPLICATIONS_LLM_MODEL,
            )
            if state.get_implication(group_id) is None:
                # Nothing cached: not marked seen, retried on the next poll
                return {"skipped": True, "reason": "implications_failed"}

        result = await _expand_validate_merge(
            group_dict, active_groups, state, dropped_market_ids
        )
        # Pairs whose validation call failed stay uncached: keep the marker
        # so the next poll redoes the event instead of calling it unchanged
        if not result.get("validation_failed"):
            state.delete_metadata(pending_key(group_id))
        result["case"] = "B" if is_new_group else "A"

        # Add timing
        elapsed = (datetime.now(timezone.utc) - start_time).total_seconds()
        result["elapsed_seconds"] = round(elapsed, 2)
        result["group_id"] = group_id
        result["group_title"] = group_dict.get("title", "")[:60]

        logger.info(
            f"Incremental processing complete: "
            f"{result.get('validated_pairs', 0)} valid pairs, "
            f"{result.get('portfolios', 0)} portfolios "
            f"({elapsed:.1f}s)"
        )

        return result

    finally:
        if own_state:
            state.close()


def _retire_group(group_id: str, state: PipelineState) -> dict:
    """An event that can't form a group: drop its active group's portfolios.

    Never-tracked (or already inactive) events are just skipped, except an
    inactive group whose retirement was interrupted (its pending marker is
    still set): its cleanup is finished.
    """
    active_groups = state.get_active_groups()
    stored = next((g for g in active_groups if g["group_id"] == group_id), None)
    if stored is None and state.get_metadata(pending_key(group_id)) is not None:
        stored = state.get_group(group_id)
    if stored is None:
        logger.warning(f"Event {group_id} has insufficient markets, skipping")
        return {"skipped": True, "reason": "insufficient_markets"}

    logger.info(f"Event {group_id} can no longer form a group, retiring it")
    dropped = market_ids(stored) | pending_dropped(state, group_id)
    set_pending(state, group_id, dropped)
    active_groups = [g for g in active_groups if g["group_id"] != group_id]
    state.set_active_groups([g["group_id"] for g in active_groups])
    portfolios, summary = merge_and_save_portfolios(
        [], state, dropped_market_ids=dropped
    )
    export_live_data(state, active_groups, portfolios)
    state.delete_metadata(pending_key(group_id))
    return {
        "case": "retired",
        "group_id": group_id,
        "portfolios": summary.get("total_portfolios", len(portfolios)),
    }


async def _expand_validate_merge(
    group: dict,
    active_groups: list[dict],
    state: PipelineState,
    dropped_market_ids: set[str],
) -> dict:
    """Expand pairs touching `group`, validate uncached ones, merge, export."""
    implications = state.get_all_implications()
    candidate_pairs, _ = expand_to_pairs(
        implications=implications,
        groups=active_groups,
        touched_group_ids={group["group_id"]},
    )

    validated_pairs: list[dict] = []
    validation_failed = 0
    if candidate_pairs:
        logger.info(f"Generated {len(candidate_pairs)} candidate pairs")
        validated_pairs, validation_summary = await validate_pairs(
            candidate_pairs=candidate_pairs,
            state=state,
            llm_model=VALIDATION_LLM_MODEL,
        )
        validation_failed = validation_summary.get("rejection_reasons", {}).get(
            "llm_failed", 0
        )

    # Existing portfolios whose verdict isn't current and valid are dropped
    # (e.g. after a VALIDATION_PROMPT_VERSION bump, until re-validated).
    valid_pair_ids = {
        pair_id
        for pair_id, v in state.get_validation_verdicts(
            VALIDATION_PROMPT_VERSION
        ).items()
        if v["is_valid"] and (v["viability_score"] or 0) >= MIN_VIABILITY_SCORE
    }
    portfolios, portfolio_summary = merge_and_save_portfolios(
        validated_pairs,
        state,
        valid_pair_ids=valid_pair_ids,
        dropped_market_ids=dropped_market_ids,
    )

    # Export only active groups (not every group ever seen)
    export_live_data(state, active_groups, portfolios)

    return {
        "new_pairs": len(candidate_pairs),
        "validated_pairs": len(validated_pairs),
        "portfolios": portfolio_summary.get("total_portfolios", len(portfolios)),
        # Pairs sent to the LLM without a verdict back (retried next poll)
        "validation_failed": validation_failed,
    }


# =============================================================================
# BATCH PROCESSING (for multiple new events)
# =============================================================================


async def process_new_events_batch(
    events: list[dict],
    state: PipelineState | None = None,
) -> dict:
    """
    Process multiple new events as a batch.

    More efficient than processing one at a time because:
    - Single state connection
    - Batched exports
    - Shared LLM context

    Args:
        events: List of raw events from Polymarket API
        state: Optional pipeline state

    Returns:
        Summary dict with aggregated stats
    """
    if not events:
        return {"processed": 0, "skipped": 0}

    start_time = datetime.now(timezone.utc)
    own_state = state is None

    if own_state:
        state = load_state()

    try:
        results = []
        skipped = 0

        for event in events:
            try:
                result = await process_new_event(event, state)
                if result.get("skipped"):
                    skipped += 1
                else:
                    results.append(result)
            except Exception as e:
                logger.error(f"Error processing event {event.get('id')}: {e}")
                skipped += 1

        elapsed = (datetime.now(timezone.utc) - start_time).total_seconds()

        return {
            "processed": len(results),
            "skipped": skipped,
            "total_new_pairs": sum(r.get("new_pairs", 0) for r in results),
            "total_validated_pairs": sum(r.get("validated_pairs", 0) for r in results),
            "elapsed_seconds": round(elapsed, 2),
        }

    finally:
        if own_state:
            state.close()
