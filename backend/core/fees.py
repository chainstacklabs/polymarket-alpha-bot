"""Taker fee math for Polymarket CLOB.

Fees are per-market: each market carries `feesEnabled` (bool) and, when enabled,
a `feeSchedule` dict {exponent, rate, takerOnly, rebateRate}.

Formula (Polymarket fee docs; verified on live markets 2026-04-15):
    fee = shares * rate * price^exponent * (1 - price)^exponent

All observed markets have exponent=1 and takerOnly=true. Code handles the
general case; logs a warning on unusual values.

V1 vs V2 (issue #36):
    - V1 sets `fee_rate_bps` on the signed order; the value is enforced at
      settlement against the per-market schedule.
    - V2 drops `fee_rate_bps` from the order struct entirely. Taker fees are
      computed server-side at match time via ``getClobMarketInfo()``. We never
      pass fees through `MarketOrderArgsV2` / `OrderArgsV2`.
    - Either way the numbers here are estimates for display and ranking:
      pre-trade cost projection, portfolio expected fees, unrealized-P&L exit
      fees. Realized sale proceeds are the order's taking_amount minus
      `taker_fee()`: the order response reports the amount before fees.

Size is in shares, not dollars: buying or selling `shares` at `price` costs
shares * rate * price^e * (1 - price)^e. Portfolio metrics price one share
per leg (`taker_fee(1, ask, market)`).
"""

from typing import Any

from loguru import logger

_WARNED_EXPONENTS: set[int] = set()


def is_fee_bearing(market: dict[str, Any]) -> bool:
    """True if this market charges taker fees."""
    return bool(market.get("feesEnabled"))


def compute_fee(notional: float, price: float, market: dict[str, Any]) -> float:
    """Taker fee using `notional` as the size multiplier.

    The live formula multiplies by the number of SHARES, so pass a share
    count here (or use `taker_fee`). Returns 0.0 if the market is fee-exempt
    or feeSchedule is missing (logged, since it means fees weren't fetched).
    """
    if not is_fee_bearing(market):
        return 0.0
    schedule = market.get("feeSchedule")
    if not schedule:
        # Fee-bearing market without schedule attached -- log once per market
        # and fall back to 0. Indicates enrich_fees was not run.
        mid = market.get("id", "?")
        logger.warning(f"Market {mid}: feesEnabled=True but feeSchedule missing; fee=0")
        return 0.0
    rate = float(schedule.get("rate", 0.0))
    exponent = int(schedule.get("exponent", 1))
    if exponent != 1 and exponent not in _WARNED_EXPONENTS:
        logger.warning(
            f"Unexpected feeSchedule.exponent={exponent}; formula still applied"
        )
        _WARNED_EXPONENTS.add(exponent)
    if price <= 0.0 or price >= 1.0:
        return 0.0
    return notional * rate * (price**exponent) * ((1.0 - price) ** exponent)


def fee_rate_display(market: dict[str, Any]) -> str | None:
    """Human-readable fee rate for UI, e.g. '7.2% taker'. None if fee-exempt."""
    if not is_fee_bearing(market):
        return None
    schedule = market.get("feeSchedule") or {}
    rate = schedule.get("rate")
    if rate is None:
        return None
    return f"{rate * 100:.1f}% taker"


def taker_fee(shares: float, price: float, market: dict[str, Any]) -> float:
    """Taker fee in pUSD on a fill of `shares` at `price`.

    fee = shares * rate * price^exponent * (1 - price)^exponent. Matches what
    reached the wallet on live sells (2026-11-23, sports rate 0.05 and crypto
    rate 0.01) to the 1e-5. The size is in shares, not dollars.
    """
    if not is_fee_bearing(market):
        return 0.0
    schedule = market.get("feeSchedule") or {}
    rate = float(schedule.get("rate", 0.0))
    exponent = int(schedule.get("exponent", 1))
    if shares <= 0 or price <= 0.0 or price >= 1.0:
        return 0.0
    return shares * rate * (price**exponent) * ((1.0 - price) ** exponent)
