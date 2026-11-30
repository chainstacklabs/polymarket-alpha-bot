"""Exact conversions between pUSD / share amounts and on-chain base units.

pUSD and outcome tokens (CTF and PositionManager) all have 6 decimals. Float
math drops units (int(8.2 * 1e6) is 8199999), so amounts go through their
shortest decimal string and are floored: a split, merge or sell never asks
for more than the user meant or the wallet holds.
"""

from decimal import ROUND_DOWN, Decimal

BASE_UNITS = 1_000_000
# polymarket-client floors order sizes to 2 decimals on every tick grid
# (RoundingConfig.size, 0.20.1).
SHARE_DECIMALS = 2


def to_base_units(amount: float) -> int:
    """`amount` in 6-decimal base units, floored."""
    scaled = Decimal(str(amount)) * BASE_UNITS
    return int(scaled.to_integral_value(rounding=ROUND_DOWN))


def from_base_units(units: int) -> float:
    return float(Decimal(int(units)) / BASE_UNITS)


def floor_units(amount: float) -> float:
    """`amount` floored to the 6-decimal on-chain grid."""
    return from_base_units(to_base_units(amount))


def floor_shares(amount: float) -> float:
    """`amount` floored to the share precision an order can carry."""
    step = Decimal(1).scaleb(-SHARE_DECIMALS)
    return float(Decimal(str(amount)).quantize(step, rounding=ROUND_DOWN))
