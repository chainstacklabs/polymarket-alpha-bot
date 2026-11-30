"""Base-unit conversions: never more than the user meant or the chain holds."""

from core.trading.units import floor_shares, floor_units, from_base_units, to_base_units


def test_float_noise_does_not_drop_a_unit():
    # int(8.2 * 1e6) is 8199999: the split minted less than the 8.20 shares
    # the sell then asked for.
    assert int(8.2 * 1e6) == 8199999
    assert to_base_units(8.2) == 8_200_000
    assert to_base_units(0.29) == 290_000


def test_base_units_are_floored():
    assert to_base_units(1.2345678) == 1_234_567
    assert from_base_units(4_999_951) == 4.999951


def test_balances_floor_instead_of_rounding_up():
    # round(4.999951, 4) is 5.0: more than a full-balance sell can spend.
    assert floor_units(4.999951) == 4.999951
    assert floor_units(2.4999755000000003) == 2.499975


def test_shares_floor_to_order_precision():
    assert floor_shares(8.199999) == 8.19
    assert floor_shares(8.2) == 8.2
    assert floor_shares(4.999951) == 4.99
