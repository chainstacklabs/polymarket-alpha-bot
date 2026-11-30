"""gamma_market_url only accepts numeric Gamma market ids (CodeQL py/partial-ssrf)."""

import pytest

from core.paths import GAMMA_API_BASE_URL, gamma_market_url


def test_numeric_id_builds_market_url():
    assert gamma_market_url("540816") == f"{GAMMA_API_BASE_URL}/markets/540816"


@pytest.mark.parametrize(
    "bad",
    ["", "m1", "../events", "1/../../x", "1?id=2", "1#x", " 1", "+1", "1_0", "²", "-1"],
)
def test_non_numeric_id_rejected(bad):
    with pytest.raises(ValueError):
        gamma_market_url(bad)
