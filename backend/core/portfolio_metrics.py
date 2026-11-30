"""Portfolio pricing, fees and tiers, shared by the pipeline and the live path.

One covered pair = 1 share of the target position + 1 share of the cover
position. If the validated implication holds, at least one leg pays $1.

Definitions (all in $ per share pair):
    target_price / cover_price  what one share costs to BUY: the best ask
                                (YES = Gamma `bestAsk` / book best ask;
                                NO = 1 - YES best bid / NO token best ask)
    total_cost                  target_price + cover_price
    expected_fees               taker fee on buying 1 share of each leg at its
                                ask: shares * rate * p^e * (1 - p)^e per leg
                                (e = feeSchedule.exponent, 1 on every market
                                seen). A non-finite fee (e.g. a "NaN" rate)
                                gives no metrics, so no NaN is exported.
    coverage                    P(payout >= $1) = p_target + (1 - p_target) *
                                cover_probability, with p_target taken as the
                                target ask. cover_probability is the
                                implication's confidence (0.98 for every
                                "necessary" implication), so coverage is
                                always ~0.98-1.0. It isn't a tier, filter or
                                sort key itself, but it enters
                                expected_profit, so it moves net_return (and
                                through it the tier and sort position).
    expected_profit             coverage * $1 - total_cost - expected_fees.
                                Conservative: a pair where both legs win pays
                                $2, which isn't counted.
    profit                      1 - total_cost - expected_fees: the profit if
                                the hedge holds
    net_return                  expected_profit / total_cost
    min_liquidity               lower of the two legs' Gamma `liquidity` ($ on
                                the book when the pipeline ran)

Tiers (1 best) come from what actually differs between pairs: net return
after fees, and enough liquidity to fill. Sorting is by tier, then net return.
"""

import math

from core.fees import taker_fee

# Confidence attached to every "necessary" implication (implications.py).
DEFAULT_COVER_PROBABILITY = 0.98

# (min net_return, min min_liquidity in $, tier, label), best first. A pair
# meeting neither row is tier 3. Liquidity under ~$250 can't fill even a
# small order without walking the book, so a high return there isn't
# actionable.
TIER_THRESHOLDS = [
    (0.03, 1000.0, 1, "HIGH_RETURN"),
    (0.01, 250.0, 2, "GOOD_RETURN"),
]
LOWEST_TIER = (3, "LOW_RETURN")


def tier_threshold_descriptions() -> dict[str, str]:
    """Human-readable tier rules for the portfolios.json metadata."""
    rules = {
        f"tier_{tier}": f"net return >= {r:.0%} and liquidity >= ${liq:,.0f}"
        for r, liq, tier, _ in TIER_THRESHOLDS
    }
    rules[f"tier_{LOWEST_TIER[0]}"] = "everything else"
    return rules


def classify_tier(net_return: float, liquidity: float | None) -> tuple[int, str]:
    """Tier from net return after fees and the thinner leg's liquidity."""
    liq = liquidity or 0.0
    for min_return, min_liquidity, tier, label in TIER_THRESHOLDS:
        if net_return >= min_return and liq >= min_liquidity:
            return tier, label
    return LOWEST_TIER


def portfolio_sort_key(portfolio: dict) -> tuple:
    """Best first: lower tier, then higher net return."""
    return (portfolio.get("tier", LOWEST_TIER[0]), -portfolio.get("net_return", 0.0))


def valid_price(price: object) -> float | None:
    """A buy price strictly between 0 and 1, else None (no executable ask)."""
    try:
        value = float(price)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return value if 0.0 < value < 1.0 else None


def min_liquidity(target: float | None, cover: float | None) -> float | None:
    """The thinner leg's liquidity, or None if either leg is unknown (the
    pair then gets the lowest tier: no evidence the unknown leg can fill)."""
    if target is None or cover is None:
        return None
    return min(target, cover)


def compute_metrics(
    target_price: float | None,
    cover_price: float | None,
    cover_probability: float | None,
    target_fee_market: dict | None,
    cover_fee_market: dict | None,
    liquidity: float | None,
) -> dict | None:
    """All derived portfolio fields, or None if a leg has no valid ask or
    the fee isn't a finite number."""
    target = valid_price(target_price)
    cover = valid_price(cover_price)
    if target is None or cover is None:
        return None
    prob = (
        DEFAULT_COVER_PROBABILITY if cover_probability is None else cover_probability
    )

    total_cost = target + cover
    expected_fees = taker_fee(1, target, target_fee_market or {}) + taker_fee(
        1, cover, cover_fee_market or {}
    )
    if not math.isfinite(expected_fees):
        return None  # e.g. a "NaN" fee rate: NaN would reach the JSON export
    coverage = target + (1 - target) * prob
    expected_profit = coverage - total_cost - expected_fees
    profit = 1.0 - total_cost - expected_fees
    net_return = expected_profit / total_cost
    tier, tier_label = classify_tier(net_return, liquidity)

    return {
        "target_price": round(target, 4),
        "cover_price": round(cover, 4),
        "total_cost": round(total_cost, 4),
        "expected_fees": round(expected_fees, 4),
        "coverage": round(coverage, 4),
        "loss_probability": round((1 - target) * (1 - prob), 4),
        "expected_profit": round(expected_profit, 4),
        "profit": round(profit, 4),
        "profit_pct": round(profit / total_cost * 100, 2),
        "net_return": round(net_return, 4),
        "tier": tier,
        "tier_label": tier_label,
    }
