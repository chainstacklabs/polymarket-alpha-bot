"""
Calculate portfolio metrics and classify hedges.

This module takes validated market pairs and prices one share of each leg at
its ask (what buying actually pays), then derives cost, fees, expected profit,
net return and tier. Definitions live in core/portfolio_metrics.py, shared
with the live price path:

    total_cost      = target ask + cover ask
    expected_fees   = taker fee on 1 share of each leg at its ask
    coverage        = p_target + (1 - p_target) * cover_probability
                      (~0.98-1.0 for every pair; not a tier or sort key
                      itself, but it moves expected_profit and net_return)
    expected_profit = coverage - total_cost - expected_fees
    net_return      = expected_profit / total_cost

Example:
    Buy: "Region NOT captured" @ $0.80 ask (target)
    Buy: "City captured"       @ $0.15 ask (cover), fee-free markets
    total_cost = $0.95, coverage = 0.80 + 0.20 * 0.98 = 0.996
    expected_profit = 0.996 - 0.95 = +$0.046, net_return = 4.8%

Tiers (1 best): net return after fees plus a liquidity floor on the thinner
leg (see portfolio_metrics.TIER_THRESHOLDS). Sorted by tier, then net return.

A pair whose leg has no ask (empty book side) gets no portfolio.

Note:
    This step is pure calculation - no caching needed.
    Portfolios should be recalculated when prices change.
"""

from loguru import logger

from core.portfolio_metrics import compute_metrics, min_liquidity, portfolio_sort_key
from core.state import PipelineState
from core.steps.hedge_checks import numeric_both_lose

# =============================================================================
# CONFIGURATION
# =============================================================================

# Maximum portfolio cost to include (filter outliers)
MAX_COST = 10.00


def _pair_to_market_stub(pair: dict, side: str) -> dict:
    """Build a minimal market dict for fee computation from pair fee fields."""
    return {
        "id": pair.get(f"{side}_market_id", ""),
        "feesEnabled": pair.get(f"{side}_feesEnabled", False),
        "feeSchedule": pair.get(f"{side}_feeSchedule"),
    }


# =============================================================================
# PORTFOLIO BUILDING
# =============================================================================


def build_portfolios(
    validated_pairs: list[dict],
    max_cost: float = MAX_COST,
) -> tuple[list[dict], dict]:
    """
    Build portfolios from validated pairs with metrics.

    Args:
        validated_pairs: Pairs from validate step (with _validation metadata)
        max_cost: Maximum portfolio cost to include

    Returns:
        Tuple of (portfolios, summary_stats)
    """
    portfolios = []
    no_ask = 0

    for pair in validated_pairs:
        # Buy prices (asks) for the positions taken
        target_price = pair.get("target_price")
        if pair["cover_position"] == "YES":
            cover_price = pair.get("cover_price_yes")
        else:
            cover_price = pair.get("cover_price_no")

        target_market_stub = _pair_to_market_stub(pair, "target")
        cover_market_stub = _pair_to_market_stub(pair, "cover")
        target_liquidity = pair.get("target_liquidity")
        cover_liquidity = pair.get("cover_liquidity")
        liquidity = min_liquidity(target_liquidity, cover_liquidity)

        metrics = compute_metrics(
            target_price,
            cover_price,
            pair.get("cover_probability"),
            target_market_stub,
            cover_market_stub,
            liquidity,
        )
        if metrics is None:
            no_ask += 1  # a leg can't be bought right now (or fee not finite)
            continue
        if metrics["total_cost"] > max_cost:
            continue

        validation = pair.get("_validation", {})
        portfolio = {
            # Identity
            "pair_id": pair["pair_id"],
            # Target info
            "target_group_id": pair["target_group_id"],
            "target_group_title": pair.get("target_group_title", ""),
            "target_group_slug": pair.get("target_group_slug", ""),
            "target_market_id": pair["target_market_id"],
            "target_market_slug": pair.get("target_market_slug", ""),
            "target_question": pair.get("target_question", ""),
            "target_position": pair["target_position"],
            "target_price": metrics["target_price"],
            "target_bracket": pair.get("target_bracket"),
            "target_resolution": pair.get("target_resolution"),
            "target_liquidity": target_liquidity,
            # Cover info
            "cover_group_id": pair["cover_group_id"],
            "cover_group_title": pair.get("cover_group_title", ""),
            "cover_group_slug": pair.get("cover_group_slug", ""),
            "cover_market_id": pair["cover_market_id"],
            "cover_market_slug": pair.get("cover_market_slug", ""),
            "cover_question": pair.get("cover_question", ""),
            "cover_position": pair["cover_position"],
            "cover_price": metrics["cover_price"],
            "cover_bracket": pair.get("cover_bracket"),
            "cover_resolution": pair.get("cover_resolution"),
            "cover_liquidity": cover_liquidity,
            "cover_probability": pair.get("cover_probability"),
            # Relationship
            "relationship": pair.get("relationship", ""),
            "relationship_type": pair.get("relationship_type", ""),
            # Metrics (total_cost, expected_fees, coverage, expected_profit,
            # profit, net_return, tier, ...)
            **metrics,
            "min_liquidity": liquidity,
            # Validation metadata (cached verdicts carry validation_reason)
            "viability_score": validation.get("viability_score", 0),
            "validation_analysis": validation.get("brief_analysis")
            or validation.get("validation_reason")
            or "",
            # Internal: fee stubs for live price recalculation
            "_target_fee_market": target_market_stub,
            "_cover_fee_market": cover_market_stub,
        }

        portfolios.append(portfolio)

    portfolios.sort(key=portfolio_sort_key)

    # Compute summary stats
    summary = compute_summary(portfolios)

    logger.info(
        f"Built {len(portfolios)} portfolios from {len(validated_pairs)} pairs"
        + (f" ({no_ask} skipped: a leg has no ask)" if no_ask else "")
    )

    return portfolios, summary


def compute_summary(portfolios: list[dict]) -> dict:
    """Compute summary statistics for portfolios."""
    if not portfolios:
        return {
            "total_portfolios": 0,
            "by_tier": {},
            "by_position": {},
            "avg_net_return": 0,
            "avg_expected_profit": 0,
            "avg_cost": 0,
            "profitable_count": 0,
        }

    # Count by tier
    by_tier = {}
    for p in portfolios:
        tier = p["tier"]
        if tier not in by_tier:
            by_tier[tier] = {"count": 0, "returns": [], "profits": []}
        by_tier[tier]["count"] += 1
        by_tier[tier]["returns"].append(p.get("net_return", 0.0))
        by_tier[tier]["profits"].append(p["expected_profit"])

    # Aggregate tier stats
    tier_summary = {}
    for tier, data in sorted(by_tier.items()):
        tier_summary[f"tier_{tier}"] = {
            "count": data["count"],
            "avg_net_return": round(sum(data["returns"]) / len(data["returns"]), 4),
            "avg_profit": round(sum(data["profits"]) / len(data["profits"]), 4),
        }

    # Count by position type
    by_position = {}
    for p in portfolios:
        pos_type = f"target_{p['target_position']}"
        by_position[pos_type] = by_position.get(pos_type, 0) + 1

    # Aggregate stats
    n = len(portfolios)
    avg_return = sum(p.get("net_return", 0.0) for p in portfolios) / n
    avg_profit = sum(p["expected_profit"] for p in portfolios) / n
    avg_cost = sum(p["total_cost"] for p in portfolios) / n
    profitable_count = sum(1 for p in portfolios if p["expected_profit"] > 0.001)

    return {
        "total_portfolios": n,
        "by_tier": tier_summary,
        "by_position": by_position,
        "avg_net_return": round(avg_return, 4),
        "avg_expected_profit": round(avg_profit, 4),
        "avg_cost": round(avg_cost, 4),
        "profitable_count": profitable_count,
        # Rows sort by tier first, so the best return can be anywhere
        "best_net_return": max(p.get("net_return", 0.0) for p in portfolios),
    }


# =============================================================================
# STATE INTEGRATION
# =============================================================================


def passes_hedge_checks(portfolio: dict) -> bool:
    """Price-independent checks for a stored portfolio: no numeric outcome
    where both legs lose. (Cost isn't checked here: prices move, and the
    dashboard's "profitable only" filter hides unprofitable portfolios.)"""
    return numeric_both_lose(portfolio) is None


def build_and_save_portfolios(
    validated_pairs: list[dict],
    state: PipelineState,
    max_cost: float = MAX_COST,
) -> tuple[list[dict], dict]:
    """
    Build portfolios and save to state.

    Args:
        validated_pairs: Pairs from validate step
        state: Pipeline state for storage
        max_cost: Maximum portfolio cost

    Returns:
        Tuple of (portfolios, summary)
    """
    portfolios, summary = build_portfolios(validated_pairs, max_cost)

    # Save to state
    state.save_portfolios(portfolios)

    return portfolios, summary


def merge_and_save_portfolios(
    new_validated_pairs: list[dict],
    state: PipelineState,
    max_cost: float = MAX_COST,
    valid_pair_ids: set[str] | None = None,
    dropped_market_ids: set[str] | None = None,
) -> tuple[list[dict], dict]:
    """
    Add portfolios for newly validated pairs to the existing set and save.

    Used by the poller, which only expands pairs around one event: the rest
    of the portfolios come from the last pipeline run and are kept, except
    those superseded by a fresh pair, those that fail the price-independent
    checks, those whose verdict is no longer current (`valid_pair_ids`), and
    those using a market that left its event (`dropped_market_ids`), and
    those whose pair came back in `new_validated_pairs` but built no
    portfolio (a leg has no ask now): their saved prices are stale.

    Args:
        new_validated_pairs: Pairs validated in this run (with prices)
        state: Pipeline state holding the existing portfolios
        max_cost: Maximum portfolio cost
        valid_pair_ids: Pair IDs with a current-version valid verdict; when
            given, existing portfolios outside it are dropped (stale verdict)
        dropped_market_ids: Markets no longer listed in their event

    Returns:
        Tuple of (all portfolios, summary over all of them)
    """
    new_portfolios, _ = build_portfolios(new_validated_pairs, max_cost)
    # Repriced now: superseded by a new portfolio, or dropped with no ask
    repriced_ids = {p["pair_id"] for p in new_validated_pairs}
    dropped = dropped_market_ids or set()
    existing = [
        p
        for p in state.get_portfolios()
        if p.get("pair_id") not in repriced_ids
        and p.get("target_market_id") not in dropped
        and p.get("cover_market_id") not in dropped
        and (valid_pair_ids is None or p.get("pair_id") in valid_pair_ids)
    ]
    # Earlier runs' portfolios never pass through validation again, so apply
    # the price-independent checks to them here.
    kept = [p for p in existing if passes_hedge_checks(p)]
    if len(kept) < len(existing):
        logger.info(
            f"Portfolios: dropped {len(existing) - len(kept)} earlier portfolio(s) "
            "with an outcome where both legs lose"
        )

    portfolios = new_portfolios + kept
    portfolios.sort(key=portfolio_sort_key)
    state.save_portfolios(portfolios)

    logger.info(
        f"Portfolios: {len(new_portfolios)} new + {len(kept)} kept = {len(portfolios)}"
    )
    return portfolios, compute_summary(portfolios)
