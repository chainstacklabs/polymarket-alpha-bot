"""
Expand group implications to market-level pairs.

This module explodes group-level relationships into ALL possible market
combinations. Each group has multiple markets (different deadlines), so
one group relationship becomes N × M market pairs.

Key features:
- Pure cartesian product expansion over the groups passed in (the active
  ones), returning every pair whether or not it was validated before: the
  validate step decides from its cache (and prompt version) what needs the LLM
- Optional restriction to pairs touching given groups (the poller's
  incremental path for a new event or a changed market set)
- Attaches buy prices (asks), liquidity, fees, deadlines, confidence scores

Example:
    Groups "Election called by...?" and "Election held by...?"
    Each has 4 markets (March, June, Sept, Dec). One implication becomes
    4 × 4 = 16 candidate pairs to evaluate.

Note:
    This step generates ALL combinations. The validate.py step will filter
    invalid ones based on timing and logic.
"""

import hashlib
import re
import unicodedata
from typing import Literal

from loguru import logger

# =============================================================================
# CONFIGURATION
# =============================================================================

# Minimum probability threshold for covers to include
# 0.88 keeps only "necessary" (0.98), filters out lower confidence relationships
MIN_COVER_PROBABILITY = 0.88

# A "candidate" group is true negRisk (exactly ONE outcome resolves YES) only if
# its YES prices sum to ~1. Multi-select candidate groups (e.g. "Which cities
# will Russia enter?" — several can be YES) sum far from 1. We use this to tell
# the two apart, because a single outcome of a negRisk group cannot form a sound
# cross-group hedge: the partner can lose via a *sibling* outcome, leaving the
# position uncovered (e.g. "they meet, but not in Australia").
NEGRISK_PRICE_SUM_MIN = 0.85
NEGRISK_PRICE_SUM_MAX = 1.15


# =============================================================================
# MUTUALLY EXCLUSIVE GROUP DETECTION
# =============================================================================


def is_negrisk_exclusive(group: dict) -> bool:
    """
    Detect a true negRisk group: multiple mutually-exclusive outcomes where
    EXACTLY ONE resolves YES (meeting locations, election winners, rate decisions).

    Signal: partition_type == "candidate" AND the outcome YES prices sum to ~1.
    This distinguishes negRisk events from multi-select "candidate" groups
    (e.g. "Which cities will Russia enter?") whose prices sum far from 1 because
    several outcomes can be YES simultaneously.

    A single outcome of such a group is NOT a valid cross-group cover/target:
    when the partner leg loses, coverage can leak to a sibling outcome.
    """
    if group.get("partition_type") != "candidate":
        return False

    markets = group.get("markets", [])
    if len(markets) <= 1:
        return False

    price_sum = sum(m.get("price_yes", 0.0) for m in markets)
    return NEGRISK_PRICE_SUM_MIN <= price_sum <= NEGRISK_PRICE_SUM_MAX


def is_mutually_exclusive_group(group: dict) -> bool:
    """
    Detect if a group has mutually exclusive outcomes (vs temporal progression).

    Mutually exclusive groups have multiple markets with the SAME resolution date
    but different brackets (e.g., "Presidential Election Winner" with 30 candidates).

    For these groups, betting NO on one bracket (Dimon loses) does NOT mean
    betting NO on the group outcome (no winner exists). Someone else wins.

    Temporal groups have different resolution dates (e.g., "Captured by March/June/Sept").
    For these, NO on a later date CAN validly relate to group-level implications.

    Returns:
        True if group has mutually exclusive outcomes (skip NO expansion)
        False if temporal or single-market group (NO expansion may be valid)
    """
    markets = group.get("markets", [])

    if len(markets) <= 1:
        return False  # Single market - NO on market = NO on group

    # Count markets per resolution date
    resolution_dates = {}
    for m in markets:
        res_date = m.get("resolution_date", "unknown")
        resolution_dates[res_date] = resolution_dates.get(res_date, 0) + 1

    # If multiple markets share any resolution date, they're mutually exclusive
    # (e.g., 30 candidates all resolving on election day)
    max_same_date = max(resolution_dates.values()) if resolution_dates else 0

    return max_same_date > 1


# =============================================================================
# BRACKET ALIGNMENT
# =============================================================================


def normalize_bracket(bracket: str | None) -> str:
    """Normalize bracket label for matching: strip accents, parentheticals, lowercase."""
    if not bracket:
        return ""
    # Strip accents
    nfkd = unicodedata.normalize("NFKD", bracket)
    text = "".join(c for c in nfkd if not unicodedata.combining(c))
    # Strip parenthetical suffixes: (DC), (IND), (HC), etc.
    text = re.sub(r"\s*\([^)]*\)\s*$", "", text)
    return text.lower().strip()


def brackets_match(a: str | None, b: str | None) -> bool:
    """Check if two bracket labels refer to the same entity."""
    na, nb = normalize_bracket(a), normalize_bracket(b)
    if not na or not nb:
        return False
    return na == nb or na in nb or nb in na


# =============================================================================
# PAIR ID GENERATION
# =============================================================================


def generate_pair_id(
    target_market_id: str,
    target_position: Literal["YES", "NO"],
    cover_market_id: str,
    cover_position: Literal["YES", "NO"],
) -> str:
    """
    Generate unique pair ID for caching.

    Uses hash of components to ensure uniqueness.
    """
    components = (
        f"{target_market_id}:{target_position}:{cover_market_id}:{cover_position}"
    )
    return hashlib.md5(components.encode()).hexdigest()[:16]


# =============================================================================
# EXPANSION HELPERS
# =============================================================================


def get_cover_markets(
    cover_info: dict,
    groups_by_id: dict[str, dict],
    target_group_id: str,
) -> list[dict]:
    """
    Get all markets from a covering group.

    Returns list of cover market dicts with attached metadata.
    """
    if cover_info["group_id"] == target_group_id:
        return []  # Skip self-references

    cover_group = groups_by_id.get(cover_info["group_id"])
    if not cover_group:
        return []

    # A single outcome of a negRisk group can't reliably cover a cross-group
    # target: the target can lose via a sibling outcome (the "meet elsewhere"
    # hole), so the cover fires with P(outcome | partner lost), not ~0.98.
    if is_negrisk_exclusive(cover_group):
        return []

    probability = cover_info.get("probability", 0.0)
    if probability < MIN_COVER_PROBABILITY:
        return []

    cover_position = cover_info.get("cover_position", "YES")
    relationship = cover_info.get("relationship", "")
    relationship_type = cover_info.get("relationship_type", "causal")

    markets = []
    for m in cover_group.get("markets", []):
        cm = {
            "market_id": m["id"],
            "market_slug": m.get("slug", ""),
            "question": m.get("question", ""),
            "resolution_date": m.get("resolution_date"),
            # Buy prices (asks); None when that side has no ask
            "ask_yes": m.get("ask_yes"),
            "ask_no": m.get("ask_no"),
            "liquidity": m.get("liquidity"),
            "bracket_label": m.get("bracket_label"),
            "source_group_id": cover_info["group_id"],
            "source_group_title": cover_info.get("title", ""),
            "source_group_slug": cover_group.get("slug", ""),
            "cover_position": cover_position,
            "relationship": relationship,
            "relationship_type": relationship_type,
            "probability": probability,
        }
        # Thread fee data for downstream cost estimates
        if m.get("feesEnabled"):
            cm["feesEnabled"] = True
            if "feeSchedule" in m:
                cm["feeSchedule"] = m["feeSchedule"]
        markets.append(cm)
    return markets


def _build_pair(
    target_group_id: str,
    target_title: str,
    target_group_slug: str,
    target_market: dict,
    target_position: Literal["YES", "NO"],
    cm: dict,
) -> dict:
    """One candidate pair. Prices are buy prices (asks), None if no ask."""
    target_price = target_market.get(
        "ask_yes" if target_position == "YES" else "ask_no"
    )
    return {
        "pair_id": generate_pair_id(
            target_market["id"], target_position, cm["market_id"], cm["cover_position"]
        ),
        "target_group_id": target_group_id,
        "target_group_title": target_title,
        "target_group_slug": target_group_slug,
        "target_market_id": target_market["id"],
        "target_market_slug": target_market.get("slug", ""),
        "target_question": target_market.get("question", ""),
        "target_position": target_position,
        "target_resolution": target_market.get("resolution_date"),
        "target_price": target_price,
        "target_bracket": target_market.get("bracket_label"),
        "target_liquidity": target_market.get("liquidity"),
        "cover_group_id": cm["source_group_id"],
        "cover_group_title": cm["source_group_title"],
        "cover_group_slug": cm["source_group_slug"],
        "cover_market_id": cm["market_id"],
        "cover_market_slug": cm["market_slug"],
        "cover_question": cm["question"],
        "cover_position": cm["cover_position"],
        "cover_resolution": cm["resolution_date"],
        "cover_price_yes": cm["ask_yes"],
        "cover_price_no": cm["ask_no"],
        "cover_bracket": cm["bracket_label"],
        "cover_liquidity": cm["liquidity"],
        "cover_probability": cm["probability"],
        "relationship": cm["relationship"],
        "relationship_type": cm["relationship_type"],
        # Fee data for cost estimates
        "target_feesEnabled": target_market.get("feesEnabled", False),
        "target_feeSchedule": target_market.get("feeSchedule"),
        "cover_feesEnabled": cm.get("feesEnabled", False),
        "cover_feeSchedule": cm.get("feeSchedule"),
    }


def expand_implication_to_pairs(
    impl: dict,
    groups_by_id: dict[str, dict],
) -> list[dict]:
    """
    Expand a single group implication to market-level candidate pairs.

    Returns list of expanded pairs ready for validation.
    """
    target_group_id = impl["group_id"]
    target_group = groups_by_id.get(target_group_id)

    if not target_group:
        return []

    # A single outcome of a negRisk group can't be soundly hedged cross-group
    # either (symmetric to the cover-side guard): its only valid partners are
    # its own siblings, which are dropped by the same-group pre-filter anyway.
    if is_negrisk_exclusive(target_group):
        logger.debug(
            f"Skipping negRisk-exclusive target group: {target_group.get('title', '')[:60]}"
        )
        return []

    target_title = impl.get("title", target_group.get("title", ""))

    # Collect all covering markets
    yes_covering_groups = impl.get("yes_covered_by", [])
    no_covering_groups = impl.get("no_covered_by", [])

    # Check if this is a mutually exclusive group (skip NO expansion if so)
    skip_no_expansion = is_mutually_exclusive_group(target_group)
    if skip_no_expansion and no_covering_groups:
        logger.debug(
            f"Skipping NO expansion for mutually exclusive group: {target_title}"
        )

    pairs = []
    bracket_filtered = 0

    target_group_slug = target_group.get("slug", "")

    # (target position, covering groups): YES targets are covered by
    # yes_covered_by, NO targets by no_covered_by. NO expansion is skipped for
    # mutually exclusive groups, where NO on one bracket doesn't mean NO on
    # the group outcome (e.g. candidates).
    sides = [("YES", yes_covering_groups)]
    if not skip_no_expansion:
        sides.append(("NO", no_covering_groups))

    for target_market in target_group.get("markets", []):
        target_bracket = target_market.get("bracket_label")

        for target_position, covering_groups in sides:
            for cover_info in covering_groups:
                cover_markets = get_cover_markets(
                    cover_info, groups_by_id, target_group_id
                )

                # Filter by bracket alignment
                if cover_info.get("bracket_alignment") == "match":
                    pre_filter = len(cover_markets)
                    cover_markets = [
                        cm
                        for cm in cover_markets
                        if brackets_match(target_bracket, cm["bracket_label"])
                    ]
                    bracket_filtered += pre_filter - len(cover_markets)

                for cm in cover_markets:
                    pairs.append(
                        _build_pair(
                            target_group_id,
                            target_title,
                            target_group_slug,
                            target_market,
                            target_position,
                            cm,
                        )
                    )

    if bracket_filtered:
        logger.info(
            f"  Bracket alignment filtered {bracket_filtered} cross-entity pairs "
            f"for {target_title[:60]}"
        )

    return pairs


# =============================================================================
# MAIN EXPANSION
# =============================================================================


def _summarize(pairs: list[dict]) -> dict:
    yes_pairs = sum(1 for p in pairs if p["target_position"] == "YES")
    num_groups = len({p["target_group_id"] for p in pairs})
    return {
        "total_pairs": len(pairs),
        "yes_position_pairs": yes_pairs,
        "no_position_pairs": len(pairs) - yes_pairs,
        "groups_with_pairs": num_groups,
        "avg_pairs_per_group": round(len(pairs) / num_groups, 2)
        if num_groups > 0
        else 0,
    }


def expand_to_pairs(
    implications: list[dict],
    groups: list[dict],
    touched_group_ids: set[str],
) -> tuple[list[dict], dict]:
    """
    Expand only the pairs that involve `touched_group_ids` as target or cover.

    Used by the poller for a new event or an event whose market set changed:
    the group's own implication gives pairs where it's the target, and other
    groups' implications that name it as a cover give pairs where it's the
    cover (that's how new markets in an existing group are reached).

    Pairs come back whether or not they were validated before; the validate
    step uses its cache.

    Args:
        implications: List of implications with covers
        groups: Active groups with markets
        touched_group_ids: Groups that are new or whose markets changed

    Returns:
        Tuple of (candidate_pairs, summary_stats)
    """
    groups_by_id = {g["group_id"]: g for g in groups}

    pairs = []
    for impl in implications:
        covers = impl.get("yes_covered_by", []) + impl.get("no_covered_by", [])
        if impl["group_id"] not in touched_group_ids and not any(
            c.get("group_id") in touched_group_ids for c in covers
        ):
            continue
        for p in expand_implication_to_pairs(impl, groups_by_id):
            if (
                p["target_group_id"] in touched_group_ids
                or p["cover_group_id"] in touched_group_ids
            ):
                pairs.append(p)

    summary = _summarize(pairs)
    logger.info(
        f"Expanded to {len(pairs)} pairs touching {len(touched_group_ids)} group(s)"
    )
    return pairs, summary


def expand_all_to_pairs(
    implications: list[dict],
    groups: list[dict],
) -> tuple[list[dict], dict]:
    """
    Expand every implication over `groups` (pass the active groups only).

    Every pipeline run uses this, full or incremental: expansion is cheap, and
    returning every pair lets validation re-check stale verdicts, retry pairs
    whose validation failed, and reach new markets in existing groups.
    Implications whose target or cover group isn't in `groups` (closed
    events) produce nothing.

    Args:
        implications: List of implications with covers
        groups: Active groups with markets

    Returns:
        Tuple of (candidate_pairs, summary_stats)
    """
    groups_by_id = {g["group_id"]: g for g in groups}

    all_pairs = []

    for impl in implications:
        pairs = expand_implication_to_pairs(impl, groups_by_id)
        all_pairs.extend(pairs)

    summary = _summarize(all_pairs)
    logger.info(f"Expanded to {len(all_pairs)} pairs")

    return all_pairs, summary
