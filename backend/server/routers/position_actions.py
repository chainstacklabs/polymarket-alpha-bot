"""Position action endpoints - sell, merge, retry, exit, redeem operations.

One action at a time per position: a second one while the first runs gets
409. Actions on different positions queue for the wallet lock, so two
relayer batches of one deposit wallet never overlap.
"""

import asyncio
from contextlib import asynccontextmanager
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from loguru import logger

from server.routers.wallet import get_wallet_manager
from server.routers.positions import get_storage, get_service
from core.positions.manager import PositionManager
from core.trading.locks import position_lock, wallet_lock


router = APIRouter()

# Singleton
_manager: Optional[PositionManager] = None


def get_manager() -> PositionManager:
    """Get position manager instance (lazy init)."""
    global _manager
    if _manager is None:
        wallet = get_wallet_manager()
        storage = get_storage()
        service = get_service()
        _manager = PositionManager(wallet, storage, service)
    return _manager


@asynccontextmanager
async def _exclusive(position_id: str):
    """Run an action alone on its position (409 if one is running), after
    the wallet's other on-chain writes."""
    lock = position_lock(position_id)
    if lock.locked():
        raise HTTPException(
            status_code=409,
            detail="Another action is running on this position; try again when it finishes",
        )
    async with lock, wallet_lock():
        # Sells that settled after they were reported pending: book them
        # first, so the action sees this position's real shares.
        await asyncio.to_thread(get_manager().reconcile_pending_sells, position_id)
        yield


# =============================================================================
# REQUEST/RESPONSE MODELS
# =============================================================================


class SellTokenRequest(BaseModel):
    """Request to sell tokens for a position side."""

    side: Literal["target", "cover"]
    token_type: Literal["wanted", "unwanted"]
    slippage: float = Field(default=10, ge=10, le=50)


class SellTokenResponse(BaseModel):
    """Response from sell operation."""

    success: bool
    token_id: str
    amount: float
    order_id: Optional[str]
    filled: bool
    recovered_value: float
    error: Optional[str] = None
    # Accepted by the exchange but the fill isn't known yet (a "delayed"
    # order): not the same as unfilled.
    pending: bool = False
    order_status: Optional[str] = None


class MergeTokensRequest(BaseModel):
    """Request to merge YES+NO pairs."""

    side: Literal["target", "cover"]


class MergeTokensResponse(BaseModel):
    """Response from merge operation."""

    success: bool
    market_id: str
    merged_amount: float
    tx_hash: Optional[str]
    error: Optional[str] = None


class RetryPendingRequest(BaseModel):
    """Request for retry pending sells."""

    slippage: float = Field(default=10, ge=10, le=50)


class RetryPendingResponse(BaseModel):
    """Response from retry pending sells operation."""

    success: bool
    target_result: Optional[SellTokenResponse] = None
    cover_result: Optional[SellTokenResponse] = None
    message: str


class ExitRequest(BaseModel):
    """Request to exit an entire position."""

    slippage: float = Field(default=10, ge=10, le=50)


class SideExitResponse(BaseModel):
    """Result of exiting one side."""

    merged: float = 0.0
    merge_tx: Optional[str] = None
    sold_wanted: float = 0.0
    sold_unwanted: float = 0.0
    recovered: float = 0.0
    error: Optional[str] = None
    pending: bool = False  # a sell is still open on the exchange


class ExitResponse(BaseModel):
    """Response from exit operation."""

    success: bool
    target: SideExitResponse
    cover: SideExitResponse
    total_recovered: float
    message: str


# =============================================================================
# ENDPOINTS
# =============================================================================


@router.post("/{position_id}/sell", response_model=SellTokenResponse)
async def sell_position_tokens(position_id: str, req: SellTokenRequest):
    """
    Sell tokens from a position via CLOB.

    - side: "target" or "cover" market
    - token_type: "wanted" (your position) or "unwanted" (to be recovered)

    Uses FAK (Fill-Available, Kill-rest) market order at aggressive price for instant execution.
    """
    manager = get_manager()
    storage = get_storage()

    if not manager.wallet.is_unlocked:
        raise HTTPException(status_code=401, detail="Unlock wallet first")

    async with _exclusive(position_id):
        return await _sell(manager, storage, position_id, req)


async def _sell(manager, storage, position_id: str, req: SellTokenRequest):
    # Mark as selling (persists across page refresh)
    storage.update_selling_status(position_id, req.side, True)

    try:
        result = await manager.sell_position_tokens(
            position_id=position_id,
            side=req.side,
            token_type=req.token_type,
            slippage=req.slippage,
        )

        if not result.success and result.error == "Position not found":
            raise HTTPException(status_code=404, detail="Position not found")

        return SellTokenResponse(
            success=result.success,
            token_id=result.token_id,
            amount=result.amount,
            order_id=result.order_id,
            filled=result.filled,
            recovered_value=result.recovered_value,
            error=result.error,
            pending=result.pending,
            order_status=result.order_status,
        )
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.exception("Sell tokens failed")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        # Clear selling status when done (success or failure)
        storage.update_selling_status(position_id, req.side, False)
        # Invalidate cache so next request gets fresh data
        get_service().invalidate_cache()


@router.post("/{position_id}/merge", response_model=MergeTokensResponse)
async def merge_position_tokens(position_id: str, req: MergeTokensRequest):
    """
    Merge YES+NO tokens back to pUSD for a position side.

    Requires holding both YES and NO tokens. The mergeable amount is
    the minimum of the two balances. This is an on-chain operation
    (gasless relayer batch) that burns outcome tokens and returns pUSD.
    """
    manager = get_manager()

    if not manager.wallet.is_unlocked:
        raise HTTPException(status_code=401, detail="Unlock wallet first")

    try:
        async with _exclusive(position_id):
            result = await manager.merge_position_tokens(
                position_id=position_id,
                side=req.side,
            )

        if not result.success and result.error == "Position not found":
            raise HTTPException(status_code=404, detail="Position not found")

        return MergeTokensResponse(
            success=result.success,
            market_id=result.market_id,
            merged_amount=result.merged_amount,
            tx_hash=result.tx_hash,
            error=result.error,
        )
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.exception("Merge tokens failed")
        raise HTTPException(status_code=500, detail=str(e))


class RedeemResponse(BaseModel):
    """Response from redeeming a position's resolved legs."""

    success: bool
    payout: float
    tx_hashes: list[str]
    error: Optional[str] = None


@router.post("/{position_id}/redeem", response_model=RedeemResponse)
async def redeem_position(position_id: str):
    """
    Redeem the resolved legs of a position for pUSD (gasless).

    Unresolved legs are skipped; a leg that resolved against the position
    pays nothing and sends no transaction. Other positions on the same
    market are credited their own part of the payout.
    """
    manager = get_manager()

    if not manager.wallet.is_unlocked:
        raise HTTPException(status_code=401, detail="Unlock wallet first")

    try:
        async with _exclusive(position_id):
            result = await manager.redeem_position(position_id)
        if not result.success and result.error == "Position not found":
            raise HTTPException(status_code=404, detail="Position not found")
        return RedeemResponse(
            success=result.success,
            payout=result.payout,
            tx_hashes=result.tx_hashes,
            error=result.error,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Redeem failed")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        get_service().invalidate_cache()


@router.post("/{position_id}/retry", response_model=RetryPendingResponse)
async def retry_pending_sells(
    position_id: str, req: RetryPendingRequest = RetryPendingRequest()
):
    """
    Retry selling unwanted tokens for positions in pending state.

    Checks both target and cover sides for unwanted token balances
    and attempts to sell them via CLOB orders.
    """
    manager = get_manager()

    if not manager.wallet.is_unlocked:
        raise HTTPException(status_code=401, detail="Unlock wallet first")

    try:
        async with _exclusive(position_id):
            result = await manager.retry_pending_sells(
                position_id, slippage=req.slippage
            )

        if result.get("message") == "Position not found":
            raise HTTPException(status_code=404, detail="Position not found")

        # Convert dict results to response models
        target_result = None
        cover_result = None

        if result.get("target_result"):
            tr = result["target_result"]
            target_result = SellTokenResponse(
                success=tr["success"],
                token_id=tr["token_id"],
                amount=tr["amount"],
                order_id=tr["order_id"],
                filled=tr["filled"],
                recovered_value=tr["recovered_value"],
                error=tr["error"],
                pending=tr.get("pending", False),
                order_status=tr.get("order_status"),
            )

        if result.get("cover_result"):
            cr = result["cover_result"]
            cover_result = SellTokenResponse(
                success=cr["success"],
                token_id=cr["token_id"],
                amount=cr["amount"],
                order_id=cr["order_id"],
                filled=cr["filled"],
                recovered_value=cr["recovered_value"],
                error=cr["error"],
                pending=cr.get("pending", False),
                order_status=cr.get("order_status"),
            )

        return RetryPendingResponse(
            success=result["success"],
            target_result=target_result,
            cover_result=cover_result,
            message=result["message"],
        )
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.exception("Retry pending sells failed")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{position_id}/exit", response_model=ExitResponse)
async def exit_position(position_id: str, req: ExitRequest = ExitRequest()):
    """
    Exit entire position: merge YES+NO tokens back to pUSD where possible,
    sell excess via CLOB as fallback.

    Per side: merge min(wanted, unwanted) on-chain, then sell any remaining
    tokens via CLOB. Merge is guaranteed (on-chain), CLOB sell may fail
    if IP-restricted.
    """
    manager = get_manager()

    if not manager.wallet.is_unlocked:
        raise HTTPException(status_code=401, detail="Unlock wallet first")

    try:
        async with _exclusive(position_id):
            result = await manager.exit_position(position_id, slippage=req.slippage)

        if result.message == "Position not found":
            raise HTTPException(status_code=404, detail="Position not found")

        get_service().invalidate_cache()

        return ExitResponse(
            success=result.success,
            target=SideExitResponse(
                merged=result.target.merged,
                merge_tx=result.target.merge_tx,
                sold_wanted=result.target.sold_wanted,
                sold_unwanted=result.target.sold_unwanted,
                recovered=result.target.recovered,
                error=result.target.error,
                pending=result.target.pending,
            ),
            cover=SideExitResponse(
                merged=result.cover.merged,
                merge_tx=result.cover.merge_tx,
                sold_wanted=result.cover.sold_wanted,
                sold_unwanted=result.cover.sold_unwanted,
                recovered=result.cover.recovered,
                error=result.cover.error,
                pending=result.cover.pending,
            ),
            total_recovered=result.total_recovered,
            message=result.message,
        )
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.exception("Exit position failed")
        raise HTTPException(status_code=500, detail=str(e))
