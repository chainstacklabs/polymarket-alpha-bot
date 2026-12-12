"""Position manager - mutate positions via sell/merge operations."""

import asyncio
from dataclasses import dataclass
from typing import Optional

import httpx
from loguru import logger

from core.http_retry import fetch_json_with_retry
from core.paths import gamma_market_url
from core.positions.service import (
    LEG_ROLES,
    PositionService,
    legacy_sale_estimate,
    share_claim,
)
from core.positions.storage import PositionStorage
from core.trading.units import from_base_units, to_base_units
from core.wallet.manager import WalletManager

# What the SDK raises when Gamma doesn't list the market as closed yet: its
# redeem looks the market up with closed=True (polymarket-client 0.20.1).
_GAMMA_NOT_CLOSED = "no market found"
REDEEM_NOT_READY = (
    "Polymarket hasn't marked this market closed yet; auto-redeem usually "
    "pays within a minute — retry shortly"
)


@dataclass
class SellResult:
    """Result of selling tokens via CLOB."""

    success: bool
    token_id: str
    amount: float
    order_id: Optional[str]
    filled: bool
    recovered_value: float  # pUSD received, as reported by the exchange
    error: Optional[str] = None
    # Accepted by the exchange but the fill isn't known yet ("delayed").
    pending: bool = False
    order_status: Optional[str] = None


@dataclass
class MergeResult:
    """Result of merging YES+NO tokens back to pUSD."""

    success: bool
    market_id: str
    merged_amount: float
    tx_hash: Optional[str]
    error: Optional[str] = None


@dataclass
class SideExitResult:
    """Result of exiting one side of a position."""

    merged: float = 0.0  # Tokens merged back to pUSD
    merge_tx: Optional[str] = None
    sold_wanted: float = 0.0  # Wanted tokens sold via CLOB
    sold_unwanted: float = 0.0  # Unwanted tokens sold via CLOB
    recovered: float = 0.0  # pUSD recovered: merged pairs + sale proceeds
    error: Optional[str] = None
    # A sell was accepted but its fill isn't known yet (booked when it settles)
    pending: bool = False


@dataclass
class RedeemResult:
    """Result of redeeming a position's resolved legs."""

    success: bool
    payout: float  # pUSD credited to this position
    tx_hashes: list[str]
    error: Optional[str] = None


@dataclass
class ExitResult:
    """Result of exiting an entire position."""

    success: bool
    target: SideExitResult
    cover: SideExitResult
    total_recovered: float
    message: str


class PositionManager:
    """Manages position mutation operations (sell, merge)."""

    def __init__(
        self,
        wallet: WalletManager,
        storage: PositionStorage,
        service: PositionService,
    ):
        self.wallet = wallet
        self.storage = storage
        self.service = service

    async def _get_market_info(self, market_id: str) -> dict:
        """Fetch market info from Polymarket API."""
        async with httpx.AsyncClient(timeout=30.0) as http:
            return await fetch_json_with_retry(http, gamma_market_url(market_id))

    def _merge_tokens(
        self,
        condition_id: str,
        amount: float,
    ) -> tuple[Optional[str], Optional[str]]:
        """Merge YES+NO tokens back to pUSD via a gasless relayer batch.

        Returns (tx_hash, error). The SDK resolves NegRisk routing internally.
        Blocking (relayer confirmation): run it in a worker thread.
        """
        from core.trading.secure_client import close_client, get_secure_client

        client = get_secure_client(self.wallet)
        if client is None:
            return None, "Trading client init failed (unlock + relayer key required)"

        try:
            handle = client.merge_positions(
                condition_id=condition_id,
                amount=to_base_units(amount),  # base units (6 decimals)
            )
            outcome = handle.wait()
            tx_hash = outcome.transaction_hash
            logger.info(f"Merge via deposit wallet: {tx_hash}")
            return tx_hash, None
        except Exception as e:
            error_msg = str(e)
            logger.error(f"Merge error: {error_msg}")
            return None, error_msg
        finally:
            close_client(client)

    def reconcile_pending_sells(self, position_id: Optional[str] = None) -> int:
        """Book sells that settled after they were reported pending.

        Looks each stored pending order up once; unresolved ones stay
        pending. Storage books each order once even if two calls overlap.
        Returns how many were settled. Blocking (CLOB HTTP): run it in a
        worker thread. Never raises.
        """
        pending = list(self.storage.pending_sells(position_id))
        if not pending or not self.wallet.is_unlocked:
            return 0
        from core.trading.clob import resolve_order
        from core.trading.secure_client import close_client, get_secure_client

        client = get_secure_client(self.wallet)
        if client is None:
            return 0
        settled = 0
        try:
            for pid, item in pending:
                try:
                    entry = self.storage.get(pid) or {}
                    market_id = entry.get(f"{item['side']}_market_id") or ""
                    sale = resolve_order(
                        client, item["order_id"], self.service.fee_stub(market_id)
                    )
                    if sale is not None and self.storage.settle_pending_sell(
                        pid, item["order_id"], sale.filled, sale.proceeds
                    ):
                        settled += 1
                except Exception as e:
                    logger.warning(f"Pending sell {item['order_id']} check failed: {e}")
        finally:
            close_client(client)
        if settled:
            self.service.invalidate_cache()
        return settled

    def _start_tracking(self, position_id: str) -> Optional[str]:
        """Older positions: seed share counts and sale proceeds from balances.

        Positions recorded before tracking have estimated cost and share
        counts. Seeding them before the first sell/merge (from this
        position's part of the wallet balances) keeps today's P&L and lets
        each later sale be recorded exactly. Balances are read strictly: a
        failed read must not pass for "all sold", so it returns an error and
        the caller changes nothing.
        """
        entry = self.storage.get(position_id)
        if not entry:
            return None
        fields = [f"{side}_{role}" for side, role in LEG_ROLES]
        needs_shares = any(entry.get(f"{f}_shares") is None for f in fields)
        needs_proceeds = any(
            entry.get(f"{side}_sell_proceeds") is None for side in ("target", "cover")
        )
        if not (needs_shares or needs_proceeds):
            return None

        try:
            held = dict(self.service.allocated_balances(entry))
            # A resolved leg keeps its recorded claim: auto-redeem may have
            # emptied the wallet, which doesn't mean the shares were sold.
            for side in ("target", "cover"):
                if self.service.leg_payout_rates(entry, side) is not None:
                    for role in ("wanted", "unwanted"):
                        held[f"{side}_{role}"] = share_claim(entry, side, role)[0]
        except Exception as e:
            return (
                f"Couldn't read this position's balances to set it up ({e}). "
                "Nothing was changed; try again."
            )
        if needs_proceeds:
            self.storage.start_tracking_proceeds(
                position_id,
                legacy_sale_estimate(entry, "target", held["target_unwanted"]),
                legacy_sale_estimate(entry, "cover", held["cover_unwanted"]),
            )
        if needs_shares:
            self.storage.seed_shares(position_id, held)
        return None

    async def sell_position_tokens(
        self,
        position_id: str,
        side: str,  # "target" or "cover"
        token_type: str,  # "wanted" or "unwanted"
        slippage: float = 10,
    ) -> SellResult:
        """Sell tokens from a position via CLOB."""
        # Get position with live data
        position = self.service.get_position(position_id)
        if not position:
            return SellResult(
                success=False,
                token_id="",
                amount=0,
                order_id=None,
                filled=False,
                recovered_value=0,
                error="Position not found",
            )

        if getattr(position, f"{side}_resolved", False):
            return SellResult(
                success=False,
                token_id="",
                amount=0,
                order_id=None,
                filled=False,
                recovered_value=0,
                error=f"{side.capitalize()} market has resolved; redeem resolved tokens instead of selling on CLOB",
            )

        tracking_error = self._start_tracking(position_id)
        if tracking_error:
            return SellResult(
                success=False,
                token_id="",
                amount=0,
                order_id=None,
                filled=False,
                recovered_value=0,
                error=tracking_error,
            )

        # Determine which tokens to sell. The unwanted token is the one the
        # balance was read for (stored on-chain IDs first), not a fresh lookup.
        entry = self.storage.get(position_id) or {}
        if side == "target":
            market_id = position.target_market_id
            if token_type == "wanted":
                balance = position.target_balance
                token_id = position.target_token_id
                price = position.target_current_price
            else:  # unwanted
                balance = position.target_unwanted_balance
                token_id = self.service.unwanted_token_id(entry, side)
                price = 1 - position.target_current_price
        else:  # cover
            market_id = position.cover_market_id
            if token_type == "wanted":
                balance = position.cover_balance
                token_id = position.cover_token_id
                price = position.cover_current_price
            else:  # unwanted
                balance = position.cover_unwanted_balance
                token_id = self.service.unwanted_token_id(entry, side)
                price = 1 - position.cover_current_price

        if balance < 0.01:
            return SellResult(
                success=False,
                token_id=token_id,
                amount=0,
                order_id=None,
                filled=False,
                recovered_value=0,
                error=f"Insufficient balance: {balance:.4f}",
            )

        # Execute sell via deposit-wallet (sigtype-3) client. Balances are
        # floored to the chain's 6 decimals; orders carry 2-decimal sizes.
        from core.trading.clob import sell_via_clob
        from core.trading.secure_client import close_client, get_secure_client
        from core.trading.units import floor_shares

        shares = floor_shares(balance)

        def sell():
            fee_market = self.service.fee_stub(market_id)  # Gamma read
            client = get_secure_client(self.wallet)
            if not client:
                return None
            try:
                return sell_via_clob(
                    client,
                    token_id,
                    shares,
                    price,
                    slippage=slippage,
                    fee_market=fee_market,
                )
            finally:
                close_client(client)

        sale = await asyncio.to_thread(sell)
        if sale is None:
            return SellResult(
                success=False,
                token_id=token_id,
                amount=balance,
                order_id=None,
                filled=False,
                recovered_value=0,
                error="Trading client init failed (unlock + relayer key required)",
            )
        filled = sale.filled > 0

        # Record what the exchange paid, so P&L sees the cash that replaced
        # the tokens. Wanted tokens -> realized; unwanted -> the leg's sale
        # proceeds (lowers its cost), as at buy time.
        if filled and token_type == "unwanted":
            self.storage.update_clob_status(position_id, side, sale.order_id, True)
            self.storage.add_sell_proceeds(position_id, side, sale.proceeds)
        elif filled:
            self.storage.add_realized_proceeds(position_id, sale.proceeds)
        if filled:
            self.storage.adjust_shares(position_id, side, token_type, -sale.filled)
        elif sale.pending and sale.order_id:
            # Booked by reconcile_pending_sells once it settles.
            self.storage.add_pending_sell(position_id, side, token_type, sale.order_id)

        return SellResult(
            success=filled,
            token_id=token_id,
            amount=sale.filled,
            order_id=sale.order_id,
            filled=filled,
            recovered_value=round(sale.proceeds, 4),
            error=sale.error,
            pending=sale.pending,
            order_status=sale.status,
        )

    async def merge_position_tokens(
        self,
        position_id: str,
        side: str,  # "target" or "cover"
    ) -> MergeResult:
        """Merge YES+NO tokens back to pUSD for a position side."""
        # Get position with live data
        position = self.service.get_position(position_id)
        if not position:
            return MergeResult(
                success=False,
                market_id="",
                merged_amount=0,
                tx_hash=None,
                error="Position not found",
            )

        if getattr(position, f"{side}_resolved", False):
            return MergeResult(
                success=False,
                market_id=getattr(position, f"{side}_market_id", ""),
                merged_amount=0,
                tx_hash=None,
                error=f"{side.capitalize()} market has resolved; redeem resolved tokens instead of merging",
            )

        tracking_error = self._start_tracking(position_id)
        if tracking_error:
            return MergeResult(
                success=False,
                market_id="",
                merged_amount=0,
                tx_hash=None,
                error=tracking_error,
            )

        # Get balances for merge
        if side == "target":
            market_id = position.target_market_id
            wanted_balance = position.target_balance
            unwanted_balance = position.target_unwanted_balance
        else:  # cover
            market_id = position.cover_market_id
            wanted_balance = position.cover_balance
            unwanted_balance = position.cover_unwanted_balance

        # Mergeable amount is min of YES and NO balances
        mergeable = min(wanted_balance, unwanted_balance)

        if mergeable < 0.01:
            return MergeResult(
                success=False,
                market_id=market_id,
                merged_amount=0,
                tx_hash=None,
                error=f"Insufficient tokens for merge: wanted={wanted_balance:.4f}, unwanted={unwanted_balance:.4f}",
            )

        # Get condition_id from market
        try:
            market_data = await self._get_market_info(market_id)
            condition_id = market_data.get("conditionId") or ""
            if not condition_id:
                return MergeResult(
                    success=False,
                    market_id=market_id,
                    merged_amount=0,
                    tx_hash=None,
                    error="Could not fetch market condition ID",
                )
        except Exception as e:
            return MergeResult(
                success=False,
                market_id=market_id,
                merged_amount=0,
                tx_hash=None,
                error=f"Failed to fetch market info: {e}",
            )

        tx_hash, error = await asyncio.to_thread(
            self._merge_tokens, condition_id, mergeable
        )

        if error:
            return MergeResult(
                success=False,
                market_id=market_id,
                merged_amount=0,
                tx_hash=None,
                error=error,
            )

        # Each merged YES+NO pair returns exactly 1 pUSD.
        merged = from_base_units(to_base_units(mergeable))
        self.storage.add_realized_proceeds(position_id, merged)
        self.storage.adjust_shares(position_id, side, "wanted", -merged)
        self.storage.adjust_shares(position_id, side, "unwanted", -merged)

        return MergeResult(
            success=True,
            market_id=market_id,
            merged_amount=merged,
            tx_hash=tx_hash,
            error=None,
        )

    async def _exit_side(
        self,
        position_id: str,
        side: str,
        wanted_balance: float,
        unwanted_balance: float,
        slippage: float,
    ) -> SideExitResult:
        """Exit one side: merge if possible, then sell excess via CLOB."""
        result = SideExitResult()
        THRESHOLD = 0.01
        mergeable = min(wanted_balance, unwanted_balance)

        # Step 1: Merge YES+NO → pUSD (gasless via the SDK, no CLOB needed)
        if mergeable >= THRESHOLD:
            merge = await self.merge_position_tokens(position_id, side)
            if merge.success:
                result.merged = merge.merged_amount
                result.merge_tx = merge.tx_hash
                result.recovered = merge.merged_amount
                logger.info(f"Exit {side}: merged {merge.merged_amount:.2f} → pUSD")
                # Invalidate cache so sell steps see post-merge balances
                self.service.invalidate_cache()
            else:
                result.error = f"Merge failed: {merge.error}"
                return result

        # Step 2: Sell excess wanted tokens via CLOB
        excess_wanted = wanted_balance - mergeable
        if excess_wanted >= THRESHOLD:
            sell = await self.sell_position_tokens(
                position_id, side, "wanted", slippage=slippage
            )
            if sell.success:
                result.sold_wanted = sell.amount
                result.recovered += sell.recovered_value
            else:
                result.pending = result.pending or sell.pending
                # Non-fatal: merge already recovered what it could
                if result.error:
                    result.error += f"; Sell wanted failed: {sell.error}"
                else:
                    result.error = f"Sell wanted failed: {sell.error}"

        # Step 3: Sell excess unwanted tokens via CLOB
        excess_unwanted = unwanted_balance - mergeable
        if excess_unwanted >= THRESHOLD:
            sell = await self.sell_position_tokens(
                position_id, side, "unwanted", slippage=slippage
            )
            if sell.success:
                result.sold_unwanted = sell.amount
                result.recovered += sell.recovered_value
            else:
                result.pending = result.pending or sell.pending
                if result.error:
                    result.error += f"; Sell unwanted failed: {sell.error}"
                else:
                    result.error = f"Sell unwanted failed: {sell.error}"

        return result

    async def exit_position(self, position_id: str, slippage: float = 10) -> ExitResult:
        """Exit entire position: merge where possible, sell excess via CLOB."""
        position = self.service.get_position(position_id)
        if not position:
            return ExitResult(
                success=False,
                target=SideExitResult(),
                cover=SideExitResult(),
                total_recovered=0,
                message="Position not found",
            )

        target_resolved = bool(getattr(position, "target_resolved", False))
        cover_resolved = bool(getattr(position, "cover_resolved", False))

        target_result = (
            SideExitResult()
            if target_resolved
            else await self._exit_side(
                position_id,
                "target",
                position.target_balance,
                position.target_unwanted_balance,
                slippage,
            )
        )

        # Invalidate cache between sides so cover gets fresh balances
        if not target_resolved and not cover_resolved:
            self.service.invalidate_cache()

        cover_result = (
            SideExitResult()
            if cover_resolved
            else await self._exit_side(
                position_id,
                "cover",
                position.cover_balance,
                position.cover_unwanted_balance,
                slippage,
            )
        )

        # Each merge and sale already recorded its own proceeds.
        total = round(target_result.recovered + cover_result.recovered, 4)
        any_success = target_result.recovered > 0 or cover_result.recovered > 0

        messages = []
        for label, side in (("Target", target_result), ("Cover", cover_result)):
            if side.merged > 0:
                messages.append(f"{label}: merged ${side.merged:.2f}")
            if side.sold_wanted > 0:
                messages.append(f"{label}: sold {side.sold_wanted:.1f} tokens")
            if side.sold_unwanted > 0:
                messages.append(
                    f"{label}: sold {side.sold_unwanted:.1f} unwanted tokens"
                )

        errors = []
        if target_result.error:
            errors.append(f"Target: {target_result.error}")
        if cover_result.error:
            errors.append(f"Cover: {cover_result.error}")

        skipped_resolved = []
        if target_resolved and (
            position.target_balance >= 0.01 or position.target_unwanted_balance >= 0.01
        ):
            skipped_resolved.append("Target")
        if cover_resolved and (
            position.cover_balance >= 0.01 or position.cover_unwanted_balance >= 0.01
        ):
            skipped_resolved.append("Cover")
        if skipped_resolved:
            messages.append(f"{', '.join(skipped_resolved)}: already resolved (use redeem)")

        if not messages and not errors:
            msg = "Nothing to exit (no token balances)"
        elif errors:
            msg = "; ".join(messages + errors)
        else:
            msg = "; ".join(messages)

        self.service.invalidate_cache()

        return ExitResult(
            success=any_success,
            target=target_result,
            cover=cover_result,
            total_recovered=total,
            message=msg,
        )

    async def retry_pending_sells(self, position_id: str, slippage: float = 10) -> dict:
        """Retry selling unwanted tokens for pending positions."""
        position = self.service.get_position(position_id)
        if not position:
            return {"success": False, "message": "Position not found"}

        results = {
            "success": True,
            "target_result": None,
            "cover_result": None,
            "message": "",
        }
        messages = []

        # Retry target unwanted if unresolved and balance > 0
        if not getattr(position, "target_resolved", False) and position.target_unwanted_balance > 0.01:
            result = await self.sell_position_tokens(
                position_id,
                "target",
                "unwanted",
                slippage=slippage,
            )
            results["target_result"] = {
                "success": result.success,
                "token_id": result.token_id,
                "amount": result.amount,
                "order_id": result.order_id,
                "filled": result.filled,
                "recovered_value": result.recovered_value,
                "error": result.error,
                "pending": result.pending,
                "order_status": result.order_status,
            }
            if result.success:
                messages.append(f"Target: sold {result.amount:.2f} tokens")
            else:
                messages.append(f"Target: {result.error}")
                results["success"] = False

        # Retry cover unwanted if unresolved and balance > 0
        if not getattr(position, "cover_resolved", False) and position.cover_unwanted_balance > 0.01:
            result = await self.sell_position_tokens(
                position_id,
                "cover",
                "unwanted",
                slippage=slippage,
            )
            results["cover_result"] = {
                "success": result.success,
                "token_id": result.token_id,
                "amount": result.amount,
                "order_id": result.order_id,
                "filled": result.filled,
                "recovered_value": result.recovered_value,
                "error": result.error,
                "pending": result.pending,
                "order_status": result.order_status,
            }
            if result.success:
                messages.append(f"Cover: sold {result.amount:.2f} tokens")
            else:
                messages.append(f"Cover: {result.error}")
                results["success"] = False

        if not messages:
            results["message"] = "No pending tokens to sell"
        else:
            results["message"] = "; ".join(messages)

        return results

    # ── redeem ───────────────────────────────────────────────────────────

    def _client(self):
        from core.trading.secure_client import get_secure_client

        client = get_secure_client(self.wallet)
        if client is None:
            raise ValueError(
                "Trading client init failed (unlock + relayer key required)"
            )
        return client

    def _redeem(
        self, condition_id: str, protocol: str, token_ids: list[str]
    ) -> list[str]:
        """Redeem a resolved market's whole wallet balance. Returns tx hashes.

        Blocking (relayer confirmation): run it in a worker thread. The SDK's
        condition redeem finds the market on Gamma with closed=True, which
        lags on-chain resolution. Protocol V2 positions can be redeemed by
        position ID from on-chain balances instead; CTF markets can't, and
        raise RuntimeError(REDEEM_NOT_READY).
        """
        from core.trading.secure_client import close_client

        client = self._client()
        try:
            try:
                handle = client.redeem_positions(condition_id=condition_id)
                return [handle.wait().transaction_hash]
            except Exception as e:
                if _GAMMA_NOT_CLOSED not in str(e).lower():
                    raise
                if protocol != "v2":
                    raise RuntimeError(REDEEM_NOT_READY) from e
                logger.info(f"Gamma lags for {condition_id}; redeeming by position ID")
            hashes = []
            for token_id in token_ids:
                try:
                    handle = client.redeem_positions(position_id=token_id)
                except Exception as e:
                    if "no balance" in str(e).lower():
                        continue  # this outcome isn't held
                    raise
                hashes.append(handle.wait().transaction_hash)
            if not hashes:
                raise RuntimeError(
                    "No balance left to redeem (auto-redeem may have paid it)"
                )
            return hashes
        finally:
            close_client(client)

    def _market_credits(
        self, market_id: str, own: dict, own_balances: dict
    ) -> list[tuple[str, str, float]]:
        """Every listed leg on this market: (position_id, side, payout).

        One redeem pays out the wallet's whole balance of the market, so each
        position sharing it is credited its own allocated part.
        """
        credits = []
        for entry, side in self.service.leg_holders(market_id):
            if entry["position_id"] == own["position_id"]:
                balances = own_balances
            else:
                try:
                    balances = self.service.allocated_balances(entry)
                except Exception as e:
                    logger.warning(f"Redeem skips {entry['position_id']}: {e}")
                    continue
            wanted = balances[f"{side}_wanted"]
            unwanted = balances[f"{side}_unwanted"]
            if wanted + unwanted < 0.01:
                continue
            rates = self.service.leg_payout_rates(entry, side)
            if rates is None:
                continue
            payout = wanted * rates[0] + unwanted * rates[1]
            credits.append((entry["position_id"], side, payout))
        return credits

    async def redeem_position(self, position_id: str) -> RedeemResult:
        """Redeem every resolved leg of a position (gasless, via the SDK).

        Unresolved legs are left alone; a leg that lost pays nothing and
        sends no transaction.
        """
        entry = self.storage.get(position_id)
        if not entry or not self.service.is_mine(entry):
            return RedeemResult(False, 0.0, [], "Position not found")

        balances = self.service.allocated_balances(entry)
        payout = 0.0
        tx_hashes: list[str] = []
        notes: list[str] = []
        settled = False
        # Legs paid by a redeem in this call: both legs can be on one market.
        done: set[tuple[str, str]] = set()

        for side in ("target", "cover"):
            if (position_id, side) in done:
                continue
            if balances[f"{side}_wanted"] + balances[f"{side}_unwanted"] < 0.01:
                continue
            market_id = entry[f"{side}_market_id"]
            try:
                condition_id = self.service.condition_id(market_id)
            except Exception as e:
                notes.append(f"{side}: failed to fetch market info: {e}")
                continue
            if not condition_id:
                notes.append(f"{side}: could not fetch market condition ID")
                continue
            if self.service.leg_payout_rates(entry, side) is None:
                notes.append(f"{side}: market not resolved yet")
                continue

            credits = [
                c
                for c in self._market_credits(market_id, entry, balances)
                if (c[0], c[1]) not in done
            ]
            if sum(c[2] for c in credits) > 0:
                token_ids = [
                    self.service.leg_token_id(entry, side, role)
                    for role in ("wanted", "unwanted")
                ]
                try:
                    # The relayer takes seconds to confirm: wait in a thread
                    # so the server keeps answering other requests.
                    tx_hashes += await asyncio.to_thread(
                        self._redeem,
                        condition_id,
                        entry.get(f"{side}_protocol") or "v1",
                        token_ids,
                    )
                except Exception as e:
                    logger.error(f"Redeem error: {e}")
                    notes.append(f"{side}: redeem failed: {e}")
                    continue
                for pid, leg, paid in credits:
                    stored = self.storage.get(pid) or {}
                    estimate = 0.0
                    if stored.get(f"{leg}_sell_proceeds") is None:
                        # Older position: the cost estimate shown until now.
                        kept = share_claim(stored, leg, "unwanted")[0]
                        estimate = legacy_sale_estimate(stored, leg, kept)
                    self.storage.settle_redeemed_leg(pid, leg, paid, estimate)
                    done.add((pid, leg))
                    if pid == position_id:
                        payout += paid
            else:
                notes.append(
                    f"{side}: resolved against this position, nothing to redeem"
                )
            settled = True

        if not settled and not notes:
            notes.append("Nothing to redeem: no tokens held")
        return RedeemResult(
            success=settled,
            payout=round(payout, 6),
            tx_hashes=tx_hashes,
            error="; ".join(notes) or None,
        )
