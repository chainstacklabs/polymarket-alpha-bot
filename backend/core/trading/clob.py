"""Shared CLOB market sell — FAK sigtype-3 order via the polymarket-client SDK.

The deposit-wallet (sigtype-3) client posts orders signed with ERC-1271
(POLY_1271). Taker fees are computed server-side at match time. Polymarket's
sell minimum is in shares (Gamma `orderMinSize`, usually 5); there is no
dollar floor on sells.

Everything here is blocking (HTTP to the CLOB): call it from a worker thread
(`asyncio.to_thread`) inside async routes.
"""

import time
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from typing import Optional

from loguru import logger

from core.fees import taker_fee

# Tick sizes the exchange uses (polymarket-client 0.20.1 `_ROUNDING_BY_TICK`).
VALID_TICK_SIZES = (0.1, 0.01, 0.005, 0.0025, 0.001, 0.0001)
DEFAULT_TICK_SIZE = 0.01

# A "delayed" order (e.g. sports markets' matching delay) comes back without
# fill amounts. Poll it this long for the fill before reporting it pending.
DELAYED_FILL_TIMEOUT_S = 15.0
DELAYED_FILL_POLL_S = 1.5
_sleep = time.sleep  # patched in tests


def compute_sell_price(
    price: float, slippage: float, tick_size: float = DEFAULT_TICK_SIZE
) -> float:
    """Worst-case sell price: `slippage` % under `price`, floored to the
    market's tick grid so it never sits above the book price it came from,
    and kept within [tick, 1 - tick] (the prices the exchange accepts).
    """
    slippage_pct = max(10, min(50, slippage))
    tick = Decimal(str(tick_size))
    raw = Decimal(str(price)) * (1 - Decimal(str(slippage_pct)) / 100)
    ticks = int((raw / tick).to_integral_value(rounding=ROUND_DOWN))
    highest = int((1 - tick) / tick)
    return float(min(max(ticks, 1), highest) * tick)


def _valid_tick(value: object) -> Optional[float]:
    try:
        tick = float(Decimal(str(value)))
    except Exception:
        return None
    return tick if tick in VALID_TICK_SIZES else None


def market_tick_size(client, token_id: str, fallback: Optional[float] = None) -> float:
    """The market's tick size from its live order book.

    The exchange checks prices against this, and it changes as prices near
    0 or 1 while Gamma's copy can lag. `fallback` (Gamma's tick) is used
    only when the book can't be read, then 0.01.
    """
    try:
        book = client.get_order_book(asset_id=token_id)
        tick = _valid_tick(book.tick_size)
    except Exception as e:
        logger.warning(f"Tick size read failed for {token_id}: {e}")
        tick = None
    return tick or _valid_tick(fallback) or DEFAULT_TICK_SIZE


@dataclass
class ClobSell:
    """Outcome of a FAK sell. Amounts are what the exchange reported for the fill."""

    order_id: Optional[str] = None
    filled: float = 0.0  # shares sold (making_amount)
    proceeds: float = 0.0  # pUSD received (taking_amount)
    error: Optional[str] = None
    # The exchange accepted the order but its fill isn't known yet ("delayed"
    # and still unmatched after polling). Not the same as unfilled.
    pending: bool = False
    status: Optional[str] = None  # live / matched / delayed / canceled ...


def book_sell_price(client, token_id: str, amount: float) -> Optional[float]:
    """Worst price the order book pays for `amount` shares now, or None.

    The mid price can sit far above the best bid on wide books, which puts a
    FAK floor above every bid. Estimated as FOK: a book too thin for the
    whole amount raises (a FAK estimate would return its lowest bid and drop
    the floor to the bottom), and that gives None, as an unreadable book does.
    """
    try:
        book = float(
            client.estimate_market_price(
                asset_id=token_id, side="SELL", shares=amount, order_type="FOK"
            )
        )
    except Exception as e:
        logger.warning(f"Order-book estimate failed for {token_id}: {e}")
        return None
    return book if book > 0 else None


def _book_price(client, token_id: str, amount: float, fallback: float) -> float:
    """`book_sell_price`, or `fallback` when the book can't be read."""
    book = book_sell_price(client, token_id, amount)
    return fallback if book is None else book


def _order_status(raw: object) -> str:
    status = str(raw or "").upper()
    return status.removeprefix("ORDER_STATUS_")


def matched_gross(client, order) -> Optional[float]:
    """pUSD before fees a matched SELL order received, from its trade records.

    Each resting order it hit pays its own price; one on the other outcome
    token (matched by merging) pays 1 - its price. None when the trades can't
    be read or don't add up to the order's matched size.
    """
    total = shares = 0.0
    try:
        for trade_id in order.associate_trades:
            for page in client.list_account_trades(id=trade_id):
                for trade in page.items:
                    if trade.taker_order_id != order.id:
                        continue
                    if trade.maker_orders:
                        for maker in trade.maker_orders:
                            amount, price = float(maker.matched_amount), float(maker.price)
                            if str(maker.asset_id) != str(order.asset_id):
                                price = 1 - price
                            total += amount * price
                            shares += amount
                    else:
                        total += float(trade.size) * float(trade.price)
                        shares += float(trade.size)
    except Exception:
        return None
    if shares <= 0 or abs(shares - float(order.size_matched)) > 0.01:
        return None
    return total


def _await_delayed_fill(client, order_id: str) -> Optional[tuple[float, float, str, bool]]:
    """Poll a delayed order until it settles: (shares, gross pUSD, status, estimated).

    None if it is still unsettled (or not visible) after
    DELAYED_FILL_TIMEOUT_S. The gross comes from the order's trades; if they
    can't be read it is shares x the order's floor price, a lower bound
    (estimated=True).
    """
    deadline = time.monotonic() + DELAYED_FILL_TIMEOUT_S
    while True:
        try:
            order = client.get_order(order_id=order_id)
        except Exception as e:
            # 404: not visible yet (polymarket-client >= 0.20.1 raises it).
            if getattr(e, "status", None) != 404:
                logger.warning(f"Order {order_id} lookup failed: {e}")
        else:
            status = _order_status(order.status)
            if status not in ("LIVE", "DELAYED"):
                shares = float(order.size_matched)
                gross = matched_gross(client, order) if shares > 0 else 0.0
                if gross is None:
                    return shares, shares * float(order.price), status.lower(), True
                return shares, gross, status.lower(), False
        if time.monotonic() >= deadline:
            return None
        _sleep(DELAYED_FILL_POLL_S)


def sell_via_clob(
    client,
    token_id: str,
    amount: float,
    price: float,
    slippage: float = 10,
    fee_market: Optional[dict] = None,
    tick_size: Optional[float] = None,
) -> ClobSell:
    """Sell tokens via a sigtype-3 FAK market order.

    `client` is a polymarket SecureClient. `min_price` acts as the worst-price
    floor. Partial fills are acceptable when offloading the unwanted side.

    Args:
        client: Authenticated SecureClient (deposit wallet).
        token_id: Token to sell.
        amount: Number of shares to sell.
        price: Current market price; fallback when the order book can't
            be read.
        slippage: Slippage percentage (clamped to 10-50%), applied under
            the order book's price for `amount` shares.
        fee_market: Gamma market (or fee stub) with `feesEnabled` /
            `feeSchedule`; the taker fee is taken off the proceeds. The
            order response reports the amount before fees.
        tick_size: The market's tick size (Gamma `orderPriceMinTickSize`);
            used only if the live order book's tick can't be read.
    """
    if amount <= 0 or price <= 0:
        msg = f"Invalid sell params: amount={amount}, price={price}"
        logger.error(msg)
        return ClobSell(error=msg)

    try:
        tick = market_tick_size(client, token_id, fallback=tick_size)
        min_price = compute_sell_price(
            _book_price(client, token_id, amount, price), slippage, tick
        )
        resp = client.place_market_order(
            asset_id=token_id,
            side="SELL",
            shares=amount,
            min_price=min_price,
            order_type="FAK",
        )

        # RejectedOrder (ok=False) — soft rejection (e.g. fak_not_filled).
        if not getattr(resp, "ok", False):
            msg = getattr(resp, "message", None) or "Order rejected by CLOB"
            logger.error(f"CLOB sell rejected: {msg}")
            return ClobSell(error=msg)

        # AcceptedOrder — for a SELL, making_amount is the shares sold and
        # taking_amount the pUSD received.
        order_id = resp.order_id
        raw_status = getattr(resp, "status", None)
        status = raw_status.lower() if isinstance(raw_status, str) else None
        filled = float(resp.making_amount or 0)
        gross = float(resp.taking_amount or 0)
        if filled <= 0:
            # "delayed" orders come back with empty amounts: ask for the fill.
            fill = _await_delayed_fill(client, order_id)
            if fill is None:
                msg = (
                    f"Order {order_id} was accepted ({status or 'no status'}) "
                    "but its fill isn't known yet; balances will show it shortly"
                )
                logger.warning(f"CLOB sell pending: {msg}")
                return ClobSell(
                    order_id=order_id, error=msg, pending=True, status=status
                )
            filled, gross, status, estimated = fill
            logger.info(
                f"Delayed order {order_id} settled {status}: {filled} shares, "
                + (
                    f">= {gross:.4f} pUSD before fees (order floor)"
                    if estimated
                    else f"{gross:.4f} pUSD before fees (from its trades)"
                )
            )
            if filled <= 0:
                msg = f"Order {order_id} ended {status} without a fill"
                logger.error(f"CLOB sell unfilled: {msg}")
                return ClobSell(order_id=order_id, error=msg, status=status)
        fee = taker_fee(filled, gross / filled, fee_market or {})
        proceeds = round(gross - fee, 6)
        logger.info(
            f"CLOB sigtype-3 sell (min_price={min_price}): {order_id} "
            f"filled={filled} proceeds={proceeds} (fee {fee:.4f})"
        )
        if filled < amount:
            logger.warning(
                f"FAK partial fill: {filled:.4f}/{amount:.4f} for {order_id}"
            )
        return ClobSell(
            order_id=order_id, filled=filled, proceeds=proceeds, status=status
        )
    except Exception as e:
        msg = str(e)
        if "restricted" in msg.lower() or ("403" in msg and "blocked" in msg.lower()):
            msg = "Trading restricted in your region — backend must run from an allowed region"
        logger.error(f"CLOB sell error: {msg}")
        return ClobSell(error=msg)
