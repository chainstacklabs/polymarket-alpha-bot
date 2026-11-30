"""Shared path constants and URLs for the backend."""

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


def gamma_market_url(market_id: str) -> str:
    """Gamma URL for one market. Gamma market ids are numeric; anything else
    (e.g. "../x" or "1?y=") could steer the request to another path, so it
    raises ValueError instead."""
    if not str(market_id).isascii() or not str(market_id).isdigit():
        raise ValueError(f"Invalid market id: {market_id!r}")
    return f"{GAMMA_API_BASE_URL}/markets/{int(market_id)}"


# Polymarket CLOB API (WebSocket)
CLOB_WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
