"""Data endpoints for serving pipeline outputs."""

import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from core.paths import LIVE_DIR
from core.portfolio_metrics import portfolio_sort_key
from server.portfolio_service import prices_live, reprice_portfolio
from server.price_aggregation import price_aggregation

router = APIRouter()


def load_json_file(path: Path) -> Any:
    """Load JSON file, raise 404 if not found."""
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"File not found: {path.name}")
    return json.loads(path.read_text())


# =============================================================================
# COVERING PORTFOLIOS ENDPOINTS
# =============================================================================


def recalculate_portfolios_with_live_prices(
    portfolios: list[dict],
    market_prices: dict[str, dict],
) -> list[dict]:
    """
    Recalculate portfolio metrics with live prices.

    Each leg is priced at its live best ask (keyed by market ID); a leg with
    no fresh ask keeps its pipeline price. Cost, fees, expected profit, net
    return and tier are recomputed with the same code as the pipeline;
    `prices_live` says whether both legs got a fresh live ask.

    Args:
        portfolios: Base portfolios from portfolios.json
        market_prices: price_aggregation.get_market_prices()

    Returns:
        Recalculated portfolios sorted by tier, then net return
    """
    recalculated = [
        {
            **(reprice_portfolio(portfolio, market_prices) or portfolio),
            "prices_live": prices_live(portfolio, market_prices),
        }
        for portfolio in portfolios
    ]
    recalculated.sort(key=portfolio_sort_key)
    return recalculated


@router.get("/portfolios")
async def get_portfolios(
    limit: int | None = Query(
        None, description="Max number of portfolios to return (default: no limit)"
    ),
    offset: int = Query(0, description="Number of portfolios to skip"),
    max_tier: int = Query(3, description="Maximum tier to include (1-3, 1=best)"),
    profitable_only: bool = Query(
        False, description="Only return profitable portfolios"
    ),
    live: bool = Query(True, description="Use live data with price recalculation"),
) -> dict[str, Any]:
    """
    Get covering portfolios with live price recalculation.

    Covering portfolios are hedging opportunities where buying two positions
    together provides coverage: if the target loses, the cover pays out.

    Prices are per share at the best ask. total_cost = both asks;
    expected_profit = coverage - total_cost - expected_fees (per share pair);
    net_return = expected_profit / total_cost.

    Tiers (see core/portfolio_metrics.py):
    - Tier 1: net return >= 3% and the thinner leg has >= $1,000 liquidity
    - Tier 2: net return >= 1% and >= $250 liquidity
    - Tier 3: everything else

    Use max_tier to filter quality (e.g., max_tier=2 for only Tier 1 and 2).
    Use profitable_only=true to get only portfolios with positive expected profit.
    """

    live_path = LIVE_DIR / "portfolios.json"

    # Return empty data if file doesn't exist (pipeline running after reset)
    if not live_path.exists():
        return {
            "source": "live",
            "count": 0,
            "total_count": 0,
            "by_tier": {},
            "profitable_count": 0,
            "data": {"portfolios": []},
            "meta": {"count": 0, "by_tier": {}, "profitable_count": 0},
        }

    data = load_json_file(live_path)

    # Handle nested format
    if isinstance(data, dict) and "portfolios" in data:
        portfolios = data["portfolios"]
        meta = data.get("_meta", {})
    elif isinstance(data, list):
        portfolios = data
        meta = {}
    else:
        portfolios = []
        meta = {}

    # Recalculate with live prices if requested
    price_metadata = None
    if live:
        market_prices = price_aggregation.get_market_prices()
        price_metadata = price_aggregation.get_metadata()

        if market_prices:
            portfolios = recalculate_portfolios_with_live_prices(
                portfolios, market_prices
            )

    # Apply tier filter
    portfolios = [p for p in portfolios if p.get("tier", 3) <= max_tier]

    # Apply profitable filter
    if profitable_only:
        portfolios = [p for p in portfolios if p.get("expected_profit", 0) > 0.001]

    # Get total before pagination
    total_count = len(portfolios)

    # Apply pagination
    if limit is not None:
        portfolios = portfolios[offset : offset + limit]
    elif offset > 0:
        portfolios = portfolios[offset:]

    # Count by tier
    tier_counts = {}
    profitable_count = 0
    for p in portfolios:
        tier = p.get("tier", 3)
        tier_counts[f"tier_{tier}"] = tier_counts.get(f"tier_{tier}", 0) + 1
        if p.get("expected_profit", 0) > 0:
            profitable_count += 1

    response = {
        "source": "live" if live else "static",
        "count": len(portfolios),
        "total_count": total_count,
        "by_tier": tier_counts,
        "profitable_count": profitable_count,
        "data": {"portfolios": portfolios},
        "meta": meta,
    }

    if price_metadata:
        response["prices"] = {
            "last_fetch": (
                price_metadata.last_fetch.isoformat()
                if price_metadata.last_fetch
                else None
            ),
            "is_stale": price_metadata.is_stale,
            "event_count": price_metadata.event_count,
        }

    return response
