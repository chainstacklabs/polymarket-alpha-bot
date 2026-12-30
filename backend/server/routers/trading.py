"""Trading API endpoints."""

import asyncio
import json
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, field_validator
from loguru import logger

from server.routers.wallet import get_wallet_manager
from core.paths import InvalidMarketIdError
from core.trading.executor import TradingExecutor, fee_stub
from core.trading.locks import buy_lock, wallet_lock


router = APIRouter()


# =============================================================================
# REQUEST/RESPONSE MODELS
# =============================================================================


class BuyPairRequest(BaseModel):
    pair_id: str
    target_market_id: str
    target_position: Literal["YES", "NO"]
    target_group_slug: str = ""
    cover_market_id: str
    cover_position: Literal["YES", "NO"]
    cover_group_slug: str = ""
    amount_per_position: float = Field(gt=0)
    skip_clob_sell: bool = False
    slippage: float = Field(default=10, ge=10, le=50)

    @field_validator("target_position", "cover_position", mode="before")
    @classmethod
    def _upper(cls, value):
        # "yes" used to buy YES but record the NO token as wanted.
        return value.upper() if isinstance(value, str) else value


class TradeResultModel(BaseModel):
    success: bool
    market_id: str
    position: str
    amount: float
    split_tx: Optional[str]
    clob_order_id: Optional[str]
    clob_filled: bool
    error: Optional[str] = None
    # The unwanted side's sell was accepted but its fill isn't known yet
    # (a "delayed" order): not the same as unfilled.
    pending: bool = False
    order_status: Optional[str] = None
    # Relayer transaction of a split not confirmed in time (may still land).
    split_unconfirmed: Optional[str] = None


class BuyPairResponse(BaseModel):
    success: bool
    pair_id: str
    target: TradeResultModel
    cover: TradeResultModel
    total_spent: float
    final_balances: dict
    warnings: list[str] = []  # CLOB failures, partial execution, etc.


class EstimateResponse(BaseModel):
    pair_id: str
    total_cost: float
    expected_fees: float
    net_cost: float
    target_market: dict
    cover_market: dict
    wallet_balance: float
    sufficient_balance: bool


# =============================================================================
# ENDPOINTS
# =============================================================================


def _leg_shares(side: str, leg) -> dict[str, float]:
    """Shares a leg holds after the buy: the split mints `amount` of each side,
    then the unwanted side's sale removes what filled. No split, no shares."""
    if not leg.split_tx:
        return {f"{side}_wanted_shares": 0.0, f"{side}_unwanted_shares": 0.0}
    return {
        f"{side}_wanted_shares": leg.amount,
        f"{side}_unwanted_shares": max(leg.amount - leg.clob_filled_size, 0.0),
    }


def _leg_warning(side: str, leg) -> Optional[str]:
    if not leg.error:
        return None
    if leg.split_unconfirmed:
        return f"{side} split unconfirmed: {leg.error}"
    if not leg.split_tx:
        return f"{side} split failed: {leg.error}"
    if leg.clob_pending:
        return f"{side} CLOB sell pending: {leg.error}"
    return f"{side} CLOB sell failed: {leg.error}"


def _pending_sells(result) -> list[dict]:
    """Unwanted-side sells accepted but not settled yet, to book later."""
    return [
        {"order_id": leg.clob_order_id, "side": side, "role": "unwanted"}
        for side, leg in (("target", result.target), ("cover", result.cover))
        if leg.split_tx and leg.clob_pending and leg.clob_order_id
    ]


def _record_position(req: BuyPairRequest, result) -> None:
    """Record the position for every leg whose split went through."""
    from datetime import datetime
    from uuid import uuid4
    from core.positions.storage import PositionStorage, PositionEntry

    target, cover = result.target, result.cover
    entry = PositionEntry(
        position_id=str(uuid4()),
        pair_id=req.pair_id,
        entry_time=datetime.utcnow().isoformat() + "Z",
        entry_amount_per_side=target.amount,
        # Only legs whose split went through cost anything.
        entry_total_cost=result.total_spent,
        target_market_id=req.target_market_id,
        target_position=req.target_position,
        target_token_id=target.wanted_token_id,
        target_question=target.question,
        target_entry_price=target.entry_price,
        target_split_tx=target.split_tx or "",
        cover_market_id=req.cover_market_id,
        cover_position=req.cover_position,
        cover_token_id=cover.wanted_token_id,
        cover_question=cover.question,
        cover_entry_price=cover.entry_price,
        cover_split_tx=cover.split_tx or "",
        target_unwanted_token_id=target.unwanted_token_id,
        cover_unwanted_token_id=cover.unwanted_token_id,
        target_ctf_token_ids=json.dumps(target.ctf_token_ids or []),
        cover_ctf_token_ids=json.dumps(cover.ctf_token_ids or []),
        target_group_slug=req.target_group_slug,
        cover_group_slug=req.cover_group_slug,
        target_clob_order_id=target.clob_order_id,
        target_clob_filled=target.clob_filled,
        cover_clob_order_id=cover.clob_order_id,
        cover_clob_filled=cover.clob_filled,
        target_protocol=target.protocol,
        cover_protocol=cover.protocol,
        target_sell_proceeds=target.clob_proceeds,
        cover_sell_proceeds=cover.clob_proceeds,
        **_leg_shares("target", target),
        **_leg_shares("cover", cover),
        pending_sells=_pending_sells(result),
    )
    PositionStorage().add(entry)
    logger.info(f"Recorded position: {entry.position_id} for pair {req.pair_id}")


def _trade_model(leg) -> TradeResultModel:
    return TradeResultModel(
        success=leg.success,
        market_id=leg.market_id,
        position=leg.position,
        amount=leg.amount,
        split_tx=leg.split_tx,
        clob_order_id=leg.clob_order_id,
        clob_filled=leg.clob_filled,
        error=leg.error,
        pending=leg.clob_pending,
        order_status=leg.clob_status,
        split_unconfirmed=leg.split_unconfirmed,
    )


@router.post("/buy-pair", response_model=BuyPairResponse)
async def buy_pair(req: BuyPairRequest):
    """Execute a pair purchase (target + cover positions).

    400: a check failed before anything was spent (untradable market, amount
    under the market's share minimum, thin order book, low pUSD).
    409: another buy is still running.
    """
    wallet_manager = get_wallet_manager()

    if not wallet_manager.is_unlocked:
        raise HTTPException(status_code=401, detail="Unlock wallet first")

    if buy_lock().locked():
        raise HTTPException(status_code=409, detail="Another buy is in progress")

    executor = TradingExecutor(wallet_manager)

    async with buy_lock(), wallet_lock():
        try:
            result = await executor.buy_pair(
                pair_id=req.pair_id,
                target_market_id=req.target_market_id,
                target_position=req.target_position,
                cover_market_id=req.cover_market_id,
                cover_position=req.cover_position,
                amount_per_position=req.amount_per_position,
                skip_clob_sell=req.skip_clob_sell,
                slippage=req.slippage,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:
            # Raised before any split (buy_pair never raises after one).
            logger.exception("Buy pair failed")
            raise HTTPException(status_code=500, detail=str(e))

    # Collect warnings — split failures, pending and failed CLOB sells
    warnings = [
        w
        for w in (
            _leg_warning("Target", result.target),
            _leg_warning("Cover", result.cover),
        )
        if w
    ]
    if warnings:
        is_geoblock = any("restricted" in (w or "").lower() for w in warnings)
        if is_geoblock:
            warnings.append(
                "CLOB sells blocked by region restriction. The backend must run from a supported region; then go to Positions to sell unwanted tokens."
            )
        elif any(
            leg.split_tx and leg.error and not leg.clob_pending
            for leg in (result.target, result.cover)
        ):
            warnings.append(
                "You hold both YES and NO tokens. Go to Positions to sell unwanted sides."
            )

    # Record if ANY split succeeded — partial trades still have on-chain tokens
    logger.info(
        f"Trade result.success={result.success}, splits={bool(result.target.split_tx)}/{bool(result.cover.split_tx)}, attempting position recording"
    )
    if result.target.split_tx or result.cover.split_tx:
        try:
            _record_position(req, result)
        except Exception as e:
            # Don't fail the trade: the tokens are in the wallet either way.
            logger.exception(f"Failed to record position: {e}")
            warnings.append(
                f"The trade went through but the position couldn't be recorded ({e}). "
                "Its tokens are in the deposit wallet."
            )

    return BuyPairResponse(
        success=result.success,
        pair_id=result.pair_id,
        target=_trade_model(result.target),
        cover=_trade_model(result.cover),
        total_spent=result.total_spent,
        final_balances=result.final_balances,
        warnings=warnings,
    )


@router.post("/buy-pair/estimate", response_model=EstimateResponse)
async def estimate_buy_pair(req: BuyPairRequest):
    """Estimate costs for a pair purchase without executing."""
    from core.fees import taker_fee

    wallet_manager = get_wallet_manager()
    if not wallet_manager.address:
        raise HTTPException(status_code=400, detail="No wallet configured")
    executor = TradingExecutor(wallet_manager)

    try:
        target_market = await executor.get_market_info(req.target_market_id)
        cover_market = await executor.get_market_info(req.cover_market_id)

        target_price = (
            target_market.yes_price
            if req.target_position == "YES"
            else target_market.no_price
        )
        cover_price = (
            cover_market.yes_price
            if req.cover_position == "YES"
            else cover_market.no_price
        )

        total_cost = req.amount_per_position * 2
        balances = await asyncio.to_thread(wallet_manager.get_balances)

        # Taker fee on selling each leg's unwanted side (`amount` shares at
        # 1 - price). It comes out of the sale proceeds, not extra pUSD. A
        # split-only buy sells nothing, so it pays none.
        expected_fees = 0.0
        if not req.skip_clob_sell:
            expected_fees = taker_fee(
                req.amount_per_position, 1 - target_price, fee_stub(target_market)
            ) + taker_fee(
                req.amount_per_position, 1 - cover_price, fee_stub(cover_market)
            )
        net_cost = total_cost + expected_fees

        return EstimateResponse(
            pair_id=req.pair_id,
            total_cost=total_cost,
            expected_fees=round(expected_fees, 4),
            net_cost=round(net_cost, 4),
            target_market={
                "question": target_market.question[:60],
                "position": req.target_position,
                "price": target_price,
            },
            cover_market={
                "question": cover_market.question[:60],
                "position": req.cover_position,
                "price": cover_price,
            },
            wallet_balance=balances.pusd,
            # Only the splits are paid up front.
            sufficient_balance=balances.pusd >= total_cost,
        )
    except InvalidMarketIdError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
