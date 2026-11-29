"""Positions API endpoints - track and manage entered portfolio pairs."""

import asyncio
import time
from dataclasses import asdict
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from loguru import logger

from server.routers.wallet import get_wallet_manager
from core.positions.storage import PositionStorage
from core.positions.service import PositionService

router = APIRouter()

# Singletons
_storage = PositionStorage()
_service: Optional[PositionService] = None


def get_storage() -> PositionStorage:
    """Get position storage instance."""
    return _storage


def get_service() -> PositionService:
    """Get position service instance (lazy init)."""
    global _service
    if _service is None:
        wallet = get_wallet_manager()
        _service = PositionService(_storage, wallet)
    return _service


# =============================================================================
# REQUEST/RESPONSE MODELS
# =============================================================================


class UpdateNotesRequest(BaseModel):
    """Request to update position notes."""

    notes: str


class PositionResponse(BaseModel):
    """Single position with live data."""

    position_id: str
    pair_id: str
    entry_time: str
    entry_amount_per_side: float
    entry_total_cost: float

    target_market_id: str
    target_position: str
    target_token_id: str
    target_question: str
    target_entry_price: float
    target_group_slug: str
    target_split_tx: str
    target_clob_order_id: Optional[str]
    target_clob_filled: bool

    cover_market_id: str
    cover_position: str
    cover_token_id: str
    cover_question: str
    cover_entry_price: float
    cover_group_slug: str
    cover_split_tx: str
    cover_clob_order_id: Optional[str]
    cover_clob_filled: bool

    notes: Optional[str]

    # Live data - wanted tokens
    target_balance: float
    cover_balance: float
    target_current_price: float
    cover_current_price: float

    # Live data - unwanted tokens (for pending detection)
    target_unwanted_balance: float
    cover_unwanted_balance: float

    # Derived
    state: str
    entry_net_cost: float  # Cost after selling unwanted tokens
    realized_proceeds: float  # pUSD back from selling wanted tokens / merges
    current_value: float
    pnl: float
    pnl_pct: float

    # Selling in progress flags
    selling_target: bool
    selling_cover: bool

    # Cost estimated from entry prices (positions from before proceeds were tracked)
    cost_estimated: bool = False
    target_resolved: bool = False
    cover_resolved: bool = False


class PositionsListResponse(BaseModel):
    """List of positions with summary stats."""

    count: int
    active_count: int
    total_pnl: float
    positions: list[PositionResponse]


# =============================================================================
# ENDPOINTS
# =============================================================================


# The page polls every 5 s; each check builds an authenticated client.
RECONCILE_EVERY_S = 15.0
_last_reconcile = 0.0


async def _reconcile_pending_sells() -> None:
    """Book sells that settled after they were reported pending (needs the
    unlocked wallet to look orders up). A failure only delays it."""
    global _last_reconcile
    if not get_storage().pending_sells():
        return
    if time.monotonic() - _last_reconcile < RECONCILE_EVERY_S:
        return
    _last_reconcile = time.monotonic()
    from core.positions.manager import PositionManager

    manager = PositionManager(get_wallet_manager(), get_storage(), get_service())
    try:
        await asyncio.to_thread(manager.reconcile_pending_sells)
    except Exception as e:
        logger.warning(f"Pending sell reconcile failed: {e}")


@router.get("", response_model=PositionsListResponse)
async def list_positions(state: Optional[str] = None):
    """
    Get all positions with live balances and prices.

    Optional filter by state: active, pending, partial, complete
    """
    service = get_service()
    await _reconcile_pending_sells()

    try:
        positions = service.get_all_live()

        # Filter by state if specified
        if state:
            positions = [p for p in positions if p.state == state]

        # Calculate summary stats
        active_count = sum(
            1 for p in positions if p.state in ("active", "pending", "partial")
        )
        total_pnl = sum(p.pnl for p in positions)

        return PositionsListResponse(
            count=len(positions),
            active_count=active_count,
            total_pnl=round(total_pnl, 2),
            positions=[PositionResponse(**asdict(p)) for p in positions],
        )
    except Exception as e:
        logger.exception("Failed to fetch positions")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{position_id}", response_model=PositionResponse)
async def get_position(position_id: str):
    """Get single position with live data."""
    service = get_service()

    position = service.get_position(position_id)
    if not position:
        raise HTTPException(status_code=404, detail="Position not found")

    return PositionResponse(**asdict(position))


@router.patch("/{position_id}/notes")
async def update_notes(position_id: str, req: UpdateNotesRequest):
    """Update position notes."""
    if not _storage.update_notes(position_id, req.notes):
        raise HTTPException(status_code=404, detail="Position not found")

    return {"success": True}


@router.delete("/{position_id}")
async def delete_position(position_id: str):
    """
    Delete position record.

    Note: This only removes the tracking record - it does NOT affect on-chain tokens.
    """
    if not _storage.delete(position_id):
        raise HTTPException(status_code=404, detail="Position not found")

    return {"success": True}
