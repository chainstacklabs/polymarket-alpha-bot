"""Shared path constants and URLs for the backend."""

import re
from pathlib import Path

# Backend root (where pyproject.toml lives)
BACKEND_ROOT = Path(__file__).parent.parent

# Project root (parent of backend/)
PROJECT_ROOT = BACKEND_ROOT.parent

# Data directory (at project root, shared)
DATA_DIR = PROJECT_ROOT / "data"
LIVE_DIR = DATA_DIR / "_live"
SEED_DIR = DATA_DIR / "_seed"

# =============================================================================
# External API URLs
# =============================================================================

# Polymarket Gamma API (REST)
GAMMA_API_BASE_URL = "https://gamma-api.polymarket.com"


class InvalidMarketIdError(ValueError):
    """A market id that isn't a canonical Gamma id (digits, no leading zero)."""


def gamma_market_url(market_id: str) -> str:
    """Gamma URL for one market. Gamma market ids are numeric; anything else
    (e.g. "../x" or "1?y=") could steer the request to another path, and a
    padded id ("007") would be stored under a key price and fee lookups never
    match, so both raise InvalidMarketIdError."""
    if not isinstance(market_id, str) or not re.fullmatch(r"[1-9][0-9]*", market_id):
        raise InvalidMarketIdError(f"Invalid market id: {market_id!r}")
    return f"{GAMMA_API_BASE_URL}/markets/{int(market_id)}"


# Polymarket CLOB API (WebSocket)
CLOB_WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
