"""gamma_market_url only accepts numeric Gamma market ids (CodeQL py/partial-ssrf)."""

import pytest

from core.paths import GAMMA_API_BASE_URL, InvalidMarketIdError, gamma_market_url


def test_numeric_id_builds_market_url():
    assert gamma_market_url("540816") == f"{GAMMA_API_BASE_URL}/markets/540816"


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "m1",
        "../events",
        "1/../../x",
        "1?id=2",
        "1#x",
        " 1",
        "1\n",
        "+1",
        "1_0",
        "²",
        "-1",
        "0",
        "000540816",
    ],
)
def test_non_numeric_id_rejected(bad):
    with pytest.raises(InvalidMarketIdError):
        gamma_market_url(bad)


def _estimate(monkeypatch, target_id: str, fetched: object):
    from unittest.mock import AsyncMock, MagicMock

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from server.routers import trading

    monkeypatch.setattr(trading, "get_wallet_manager", lambda: MagicMock())
    monkeypatch.setattr(
        "core.trading.executor.fetch_json_with_retry", AsyncMock(return_value=fetched)
    )
    app = FastAPI()
    app.include_router(trading.router)
    body = {
        "pair_id": "p",
        "target_market_id": target_id,
        "target_position": "YES",
        "cover_market_id": "2",
        "cover_position": "NO",
        "amount_per_position": 1,
    }
    return TestClient(app).post("/buy-pair/estimate", json=body)


def test_estimate_rejects_bad_market_id_with_400(monkeypatch):
    resp = _estimate(monkeypatch, "../events", {})
    assert resp.status_code == 400
    assert "Invalid market id" in resp.json()["detail"]


def test_estimate_keeps_upstream_errors_as_500(monkeypatch):
    # Malformed Gamma JSON raises JSONDecodeError (a ValueError): not the caller's fault.
    resp = _estimate(monkeypatch, "1", {"version": "v1", "outcomePrices": "{"})
    assert resp.status_code == 500
