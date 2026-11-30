"""Execute trades via the deposit-wallet (sigtype-3) SDK: split + CLOB sell.

Split/merge run as gasless relayer batches and orders are POLY_1271-signed by
the deposit wallet — all through the polymarket-client SecureClient. The EOA is
only the signing key; pUSD + CTF tokens live in the deposit wallet.
"""

import asyncio
import json
from dataclasses import dataclass
from typing import Optional

import httpx
from loguru import logger

from core.http_retry import fetch_json_with_retry
from core.markets import market_version, outcome_token_ids
from core.paths import GAMMA_API_BASE_URL
from core.trading.units import floor_shares, floor_units, from_base_units, to_base_units
from core.wallet.manager import WalletManager

# Per-market share minimum (Gamma `orderMinSize`); 5 on every live market
# checked 2026-11-22. Used when Gamma omits the field.
DEFAULT_MIN_ORDER_SHARES = 5.0


@dataclass
class MarketInfo:
    market_id: str
    question: str
    condition_id: str
    yes_token_id: str
    no_token_id: Optional[str]
    yes_price: float
    no_price: float
    neg_risk: bool = False
    fees_enabled: bool = False
    fee_schedule: Optional[dict] = None
    min_order_shares: float = DEFAULT_MIN_ORDER_SHARES
    protocol: str = "v1"
    active: bool = True
    closed: bool = False
    accepting_orders: bool = True
    tick_size: Optional[float] = None  # Gamma `orderPriceMinTickSize`


@dataclass
class TradeResult:
    success: bool
    market_id: str
    position: str
    amount: float
    split_tx: Optional[str]
    clob_order_id: Optional[str]
    clob_filled: bool
    error: Optional[str] = None
    # Market info captured during trade (for position recording)
    question: str = ""
    wanted_token_id: str = ""
    unwanted_token_id: str = ""
    ctf_token_ids: Optional[list[str]] = None
    entry_price: float = 0.0  # Gamma price at buy time (display only)
    protocol: str = "v1"
    # pUSD the unwanted side sold for at buy time (exchange-reported).
    clob_proceeds: float = 0.0
    # Unwanted shares sold at buy time.
    clob_filled_size: float = 0.0
    # Sell accepted but its fill not known yet (a "delayed" order).
    clob_pending: bool = False
    clob_status: Optional[str] = None
    # Relayer transaction ID of a split submitted but not confirmed or failed
    # when the SDK stopped waiting: it may still go through.
    split_unconfirmed: Optional[str] = None


@dataclass
class BuyPairResult:
    success: bool
    pair_id: str
    target: TradeResult
    cover: TradeResult
    total_spent: float
    final_balances: dict


class SplitUnconfirmed(Exception):
    """The relayer took the split but hadn't confirmed or failed it when the
    SDK stopped waiting (its TimeoutError). Not a failure: it may still land."""

    def __init__(self, transaction_id: str):
        super().__init__(transaction_id)
        self.transaction_id = transaction_id


def untradable_reason(info: MarketInfo) -> Optional[str]:
    """Why a split on this market must not start, or None if it can trade."""
    if info.closed:
        return f"Market {info.market_id} is closed"
    if not info.active:
        return f"Market {info.market_id} is not active"
    if not info.accepting_orders:
        return f"Market {info.market_id} is not accepting orders"
    if not (info.condition_id and info.yes_token_id and info.no_token_id):
        return f"Market {info.market_id} has no tradable outcome tokens"
    return None


def fee_stub(info: MarketInfo) -> dict:
    """The market's fee fields in Gamma's shape (see core/fees.py)."""
    stub: dict = {"id": info.market_id, "feesEnabled": info.fees_enabled}
    if info.fee_schedule:
        stub["feeSchedule"] = info.fee_schedule
    return stub


class TradingExecutor:
    """Executes trades via deposit-wallet split + sigtype-3 CLOB sell.

    SDK calls block on HTTP and relayer confirmations, so they run in worker
    threads (`asyncio.to_thread`) and the server keeps answering meanwhile.
    """

    def __init__(self, wallet_manager: WalletManager):
        self.wallet = wallet_manager

    async def get_market_info(self, market_id: str) -> MarketInfo:
        """Fetch market info from Polymarket API."""
        async with httpx.AsyncClient(timeout=30.0) as http:
            data = await fetch_json_with_retry(
                http, f"{GAMMA_API_BASE_URL}/markets/{market_id}"
            )

        version = market_version(data)
        if version is None:
            raise ValueError(
                f"Market {market_id} is on unsupported protocol "
                f"{data.get('version')!r}"
            )

        # v1: clobTokenIds (CTF), v2: positionIds (PositionManager). The SDK
        # routes split/merge and order signing for both.
        clob_tokens = outcome_token_ids(data)
        prices = json.loads(data.get("outcomePrices", "[0.5, 0.5]"))
        tick = data.get("orderPriceMinTickSize")

        return MarketInfo(
            market_id=market_id,
            question=data.get("question", ""),
            condition_id=data.get("conditionId", ""),
            yes_token_id=clob_tokens[0] if clob_tokens else "",
            no_token_id=clob_tokens[1] if len(clob_tokens) > 1 else None,
            yes_price=float(prices[0]) if prices else 0.5,
            no_price=float(prices[1]) if len(prices) > 1 else 0.5,
            neg_risk=bool(data.get("negRisk", False)),
            fees_enabled=bool(data.get("feesEnabled", False)),
            fee_schedule=data.get("feeSchedule"),
            min_order_shares=float(
                data.get("orderMinSize") or DEFAULT_MIN_ORDER_SHARES
            ),
            protocol=version,
            active=bool(data.get("active", True)),
            closed=bool(data.get("closed", False)),
            accepting_orders=bool(data.get("acceptingOrders", True)),
            tick_size=float(tick) if tick else None,
        )

    def _split_position(self, client, condition_id: str, amount_usd: float) -> str:
        """Split pUSD into YES + NO tokens via a gasless relayer batch.

        `client` is a SecureClient acting for the deposit wallet. Returns the
        on-chain tx hash. The SDK resolves NegRisk routing internally.
        Blocking: run it in a worker thread.
        """
        from polymarket.errors import TimeoutError as SdkTimeout

        handle = client.split_position(
            condition_id=condition_id,
            amount=to_base_units(amount_usd),  # pUSD base units (6 decimals)
        )
        try:
            outcome = handle.wait()
        except SdkTimeout as e:
            # A failed transaction raises TransactionFailedError instead.
            raise SplitUnconfirmed(str(handle.transaction_id)) from e
        tx_hash = outcome.transaction_hash
        logger.info(f"Split via deposit wallet: {tx_hash}")
        return tx_hash

    async def buy_single_position(
        self,
        market_id: str,
        position: str,  # "YES" or "NO"
        amount: float,
        skip_clob_sell: bool = False,
        slippage: float = 10,
        client=None,
        market: Optional[MarketInfo] = None,
        sell_price: Optional[float] = None,
    ) -> TradeResult:
        """Buy a single position: split, then sell the unwanted side via CLOB.

        `market` reuses market info already fetched; `sell_price` (the order
        book's price, read before the split) is the sell's fallback when the
        book can't be read again. Never raises once the split went through:
        the result then carries the split tx and token IDs, so the position
        can be recorded.
        """
        position = position.upper()

        def failed(error: str) -> TradeResult:
            return TradeResult(
                success=False,
                market_id=market_id,
                position=position,
                amount=amount,
                split_tx=None,
                clob_order_id=None,
                clob_filled=False,
                error=error,
            )

        if position not in ["YES", "NO"]:
            return failed("Position must be YES or NO")

        from core.trading.secure_client import close_client, get_secure_client

        own_client = client is None
        if own_client:
            client = await asyncio.to_thread(get_secure_client, self.wallet)
            if client is None:
                return failed(
                    "Trading client init failed (unlock + relayer key required)"
                )

        try:
            if market is None:
                try:
                    market = await self.get_market_info(market_id)
                except Exception as e:
                    return failed(f"Market info failed: {e}")
            reason = untradable_reason(market)
            if reason:
                return failed(reason)

            # Split position (gasless relayer batch)
            try:
                split_tx = await asyncio.to_thread(
                    self._split_position, client, market.condition_id, amount
                )
            except SplitUnconfirmed as e:
                result = failed(
                    f"Split submitted (relayer transaction {e.transaction_id}) "
                    "but not confirmed in time; it may still go through. Check "
                    "the deposit wallet's balances before buying again."
                )
                result.split_unconfirmed = e.transaction_id
                return result
            except Exception as e:
                return failed(f"Split failed: {e}")

            return await self._after_split(
                client,
                market,
                position,
                amount,
                split_tx,
                skip_clob_sell,
                slippage,
                sell_price,
            )
        finally:
            if own_client:
                close_client(client)

    async def _after_split(
        self,
        client,
        market: MarketInfo,
        position: str,
        amount: float,
        split_tx: str,
        skip_clob_sell: bool,
        slippage: float,
        sell_price: Optional[float],
    ) -> TradeResult:
        """Sell the unwanted side of a done split. Never raises."""
        wanted_token_id = (
            market.yes_token_id if position == "YES" else (market.no_token_id or "")
        )
        unwanted_token = (
            (market.no_token_id or "") if position == "YES" else market.yes_token_id
        )
        unwanted_price = market.no_price if position == "YES" else market.yes_price
        result = TradeResult(
            success=True,  # Split succeeded
            market_id=market.market_id,
            position=position,
            amount=amount,
            split_tx=split_tx,
            clob_order_id=None,
            clob_filled=False,
            question=market.question,
            wanted_token_id=wanted_token_id,
            unwanted_token_id=unwanted_token,
            ctf_token_ids=[t for t in (market.yes_token_id, market.no_token_id) if t],
            entry_price=market.yes_price if position == "YES" else market.no_price,
            protocol=market.protocol,
        )
        if skip_clob_sell or not unwanted_token:
            return result

        try:
            # A split of $N mints N shares of each side; an order carries
            # 2-decimal sizes, so sell what was minted, floored to that.
            shares = floor_shares(from_base_units(to_base_units(amount)))
            if shares < market.min_order_shares:
                result.error = (
                    f"Unwanted side {shares:.2f} shares below the market's "
                    f"{market.min_order_shares:g}-share minimum — skipping sell"
                )
                logger.warning(result.error)
                return result

            from core.trading.clob import sell_via_clob

            sale = await asyncio.to_thread(
                sell_via_clob,
                client,
                unwanted_token,
                shares,
                sell_price or unwanted_price,
                slippage=slippage,
                fee_market=fee_stub(market),
                tick_size=market.tick_size,
            )
            result.clob_order_id, result.error = sale.order_id, sale.error
            result.clob_filled = sale.filled > 0
            result.clob_proceeds = sale.proceeds
            result.clob_filled_size = sale.filled
            result.clob_pending = sale.pending
            result.clob_status = sale.status
        except Exception as e:
            logger.exception("Unwanted-side sell failed after split")
            result.error = f"Sell of the unwanted side failed: {e}"
        return result

    async def buy_pair(
        self,
        pair_id: str,
        target_market_id: str,
        target_position: str,
        cover_market_id: str,
        cover_position: str,
        amount_per_position: float,
        skip_clob_sell: bool = False,
        slippage: float = 10,
    ) -> BuyPairResult:
        """Buy both positions in a portfolio pair.

        Raises ValueError (nothing spent) when a check fails before the first
        split. Once a split went through it never raises: each leg's result
        says what happened, so the router can record the position.
        """
        if not self.wallet.is_unlocked:
            raise ValueError("Wallet not unlocked")

        from core.trading.clob import book_sell_price
        from core.trading.secure_client import close_client, get_secure_client

        target_position = target_position.upper()
        cover_position = cover_position.upper()
        if {target_position, cover_position} - {"YES", "NO"}:
            raise ValueError("Positions must be YES or NO")
        amount = floor_units(amount_per_position)
        if amount <= 0:
            raise ValueError("Amount per position must be positive")

        target_info = await self.get_market_info(target_market_id)
        cover_info = await self.get_market_info(cover_market_id)

        for info in (target_info, cover_info):
            reason = untradable_reason(info)
            if reason:
                raise ValueError(reason)
            if not skip_clob_sell and floor_shares(amount) < info.min_order_shares:
                raise ValueError(
                    f"Amount per position must be at least "
                    f"{info.min_order_shares:g} pUSD: market {info.market_id} "
                    f"sells at least {info.min_order_shares:g} shares"
                )

        # The taker fee comes out of the unwanted side's sale proceeds, so
        # only the splits need pUSD up front.
        balances = await asyncio.to_thread(self.wallet.get_balances)
        required = amount * 2
        if balances.pusd < required:
            raise ValueError(
                f"Insufficient deposit-wallet pUSD: need {required:.2f}, "
                f"have {balances.pusd:.2f}"
            )

        # One client for the whole pair. SecureClient.create() auto-deploys the
        # deposit wallet; split/sell recover allowances on demand, so no
        # explicit approvals step is needed here.
        client = await asyncio.to_thread(get_secure_client, self.wallet)
        if client is None:
            raise ValueError(
                "Trading client init failed (unlock + relayer key required)"
            )

        try:
            legs = [
                ("target", target_info, target_position),
                ("cover", cover_info, cover_position),
            ]
            # Refuse before spending if a book can't take the unwanted side:
            # splitting and then failing the sell leaves both sides held.
            sell_prices: dict[str, Optional[float]] = {}
            for leg, info, position in legs:
                sell_prices[leg] = None
                if skip_clob_sell:
                    continue
                unwanted = info.no_token_id if position == "YES" else info.yes_token_id
                shares = floor_shares(amount)
                price = await asyncio.to_thread(
                    book_sell_price, client, unwanted, shares
                )
                if price is None:
                    raise ValueError(
                        f"The {leg} market's order book can't take "
                        f"{shares:g} {'NO' if position == 'YES' else 'YES'} "
                        f"shares now, so the unwanted side couldn't be sold. "
                        f"Nothing was bought; try a smaller amount or later."
                    )
                sell_prices[leg] = price

            results: dict[str, TradeResult] = {}
            for leg, info, position in legs:
                pending = next(
                    (k for k, r in results.items() if r.split_unconfirmed), None
                )
                if pending:
                    # Don't spend more until that split's outcome is known.
                    results[leg] = TradeResult(
                        success=False,
                        market_id=info.market_id,
                        position=position,
                        amount=amount,
                        split_tx=None,
                        clob_order_id=None,
                        clob_filled=False,
                        error=f"Not bought: the {pending} split isn't confirmed yet",
                    )
                    continue
                logger.info(f"Buying {leg}: {position} on {info.market_id}")
                try:
                    results[leg] = await self.buy_single_position(
                        info.market_id,
                        position,
                        amount,
                        skip_clob_sell,
                        slippage=slippage,
                        client=client,
                        market=info,
                        sell_price=sell_prices[leg],
                    )
                except Exception as e:  # buy_single_position shouldn't raise
                    logger.exception(f"{leg} leg failed")
                    results[leg] = TradeResult(
                        success=False,
                        market_id=info.market_id,
                        position=position,
                        amount=amount,
                        split_tx=None,
                        clob_order_id=None,
                        clob_filled=False,
                        error=f"Leg failed: {e}",
                    )

            # Display only: a failed read must not hide the trades above.
            try:
                final = await asyncio.to_thread(self.wallet.get_balances)
                final_balances = {"pol": final.pol, "pusd": final.pusd}
            except Exception as e:
                logger.warning(f"Balance read after buy failed: {e}")
                final_balances = {}
        finally:
            close_client(client)

        target_result, cover_result = results["target"], results["cover"]
        splits = bool(target_result.split_tx) + bool(cover_result.split_tx)
        return BuyPairResult(
            success=target_result.success and cover_result.success,
            pair_id=pair_id,
            target=target_result,
            cover=cover_result,
            total_spent=amount * splits,
            final_balances=final_balances,
        )
