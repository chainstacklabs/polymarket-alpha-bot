"""
Buy a Position via Deposit Wallet (sigtype 3)
=============================================

Standalone demo of the production buy flow (backend/core/trading/executor.py):
    1. Refuse before spending if the market is closed / inactive / not
       accepting orders, AMOUNT is under its share minimum, or the order book
       can't take AMOUNT unwanted shares
    2. Split pUSD into YES + NO (gasless relayer batch)
    3. Sell the unwanted side with a FAK order and a price floor on the
       market's tick grid (a "delayed" order is polled for its fill)
    4. Result: you hold the wanted side

The deposit wallet must already hold pUSD (>= AMOUNT). Polymarket's sell
minimum is the market's `orderMinSize` in shares (usually 5); there is no
dollar floor on sells. Without --yes it only prints the plan.

USAGE (from the repo root):
    POLY_PK=0x.. POLY_RELAYER_API_KEY=.. POLY_RELAYER_ADDRESS=0x.. \
    MARKET_ID=.. SIDE=YES AMOUNT=5 \
      uv run --frozen --project backend experiments/trading/03_buy_position.py [--yes]
"""

import json
import os
import sys
import time
from decimal import ROUND_DOWN, Decimal

import httpx
from polymarket import PublicClient, SecureClient
from polymarket.auth import RelayerApiKey

DEFAULT_MIN_SHARES = 5.0
SLIPPAGE = Decimal("0.10")  # sell no lower than 10% under what the order book pays
DELAYED_FILL_TIMEOUT_S = 15.0
# Chainstack Labs' builder code (0% fee), as in backend/core/trading/clob.py;
# POLY_BUILDER_CODE empty turns it off, another value replaces it.
CHAINSTACK_LABS_BUILDER_CODE = "0xdebe426d1ee66b893fe20634da822b8ac99f62e35d806a880a347669ecbd9680"


def builder_code() -> str | None:
    raw = os.environ.get("POLY_BUILDER_CODE")
    if raw is None:
        return CHAINSTACK_LABS_BUILDER_CODE
    code = raw.strip()
    return None if not code or code.lower() == "0x" + "0" * 64 else code


def base_units(amount: float) -> int:
    """6-decimal base units, floored via the decimal string: int(8.2 * 1e6)
    is 8199999, which mints less than the 8.20 shares the sell would ask."""
    return int((Decimal(str(amount)) * 1_000_000).to_integral_value(rounding=ROUND_DOWN))


def floor_shares(amount: float) -> float:
    """Orders carry 2-decimal sizes (the SDK floors to that)."""
    return float(Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_DOWN))


def sell_floor(price: float, tick_size: float) -> float:
    """Worst accepted price: SLIPPAGE under `price`, floored to the market's
    tick grid so it never sits above the book price, within [tick, 1 - tick]."""
    tick = Decimal(str(tick_size))
    ticks = int((Decimal(str(price)) * (1 - SLIPPAGE) / tick).to_integral_value(rounding=ROUND_DOWN))
    return float(min(max(ticks, 1), int((1 - tick) / tick)) * tick)


def book_price(token_id: str, shares: float) -> float | None:
    """Worst price the order book pays for `shares` now, or None.

    FOK: a book too thin for all `shares` raises. On wide books the mid sits
    far above the best bid, and a floor under the mid matches nothing, so a
    failed estimate stops the buy instead of falling back to the mid.
    """
    try:
        with PublicClient() as c:
            price = float(
                c.estimate_market_price(
                    asset_id=token_id, side="SELL", shares=shares, order_type="FOK"
                )
            )
    except Exception:
        return None
    return price if price > 0 else None


def await_delayed_fill(client, order_id: str) -> tuple[float, float, str] | None:
    """Poll a "delayed" order (no fill amounts yet) until it settles:
    (shares, pUSD at the order's floor price, status), or None if still open."""
    deadline = time.monotonic() + DELAYED_FILL_TIMEOUT_S
    while True:
        try:
            order = client.get_order(order_id=order_id)  # 404 until visible
        except Exception:
            order = None
        if order is not None:
            status = str(order.status).upper().removeprefix("ORDER_STATUS_")
            if status not in ("LIVE", "DELAYED"):
                shares = float(order.size_matched)
                return shares, shares * float(order.price), status.lower()
        if time.monotonic() >= deadline:
            return None
        time.sleep(1.5)


def main() -> None:
    market_id = os.environ["MARKET_ID"]
    side = os.environ.get("SIDE", "YES").upper()
    if side not in ("YES", "NO"):
        raise SystemExit("SIDE must be YES or NO")
    units = base_units(float(os.environ.get("AMOUNT", "5")))
    amount = units / 1_000_000
    execute = "--yes" in sys.argv

    m = httpx.get(f"https://gamma-api.polymarket.com/markets/{market_id}", timeout=30).json()
    # Trading IDs by protocol: v1 clobTokenIds (JSON string), v2 positionIds
    # (list). The SDK routes split + order signing for both.
    if m.get("version") == "v2":
        tokens = m["positionIds"]
    elif m.get("version") == "v1":
        tokens = json.loads(m["clobTokenIds"])
    else:
        raise SystemExit(f"Market {market_id}: unsupported protocol {m.get('version')!r}")
    if m.get("closed") or not m.get("active", True) or not m.get("acceptingOrders", True):
        raise SystemExit(f"Market {market_id} is closed, inactive or not accepting orders")
    prices = json.loads(m["outcomePrices"])
    yes, no = tokens[0], tokens[1]
    unwanted = no if side == "YES" else yes
    min_shares = float(m.get("orderMinSize") or DEFAULT_MIN_SHARES)
    tick = float(m.get("orderPriceMinTickSize") or 0.01)
    # A split of $N mints N shares of each side; sell the unwanted N.
    # Polymarket's minimum is in shares (no dollar floor on sells).
    shares = floor_shares(amount)
    if shares < min_shares:
        raise SystemExit(f"AMOUNT must be at least {min_shares:g}: the market sells at least {min_shares:g} shares")
    book = book_price(unwanted, shares)
    if book is None:
        raise SystemExit(f"The order book can't take {shares:g} unwanted shares now; nothing was bought")
    floor = sell_floor(book, tick)
    print(f"market:  {m.get('question')} ({m.get('version')})")
    print(f"split:   ${amount:g} pUSD -> {amount:g} YES + {amount:g} NO")
    print(f"sell:    {shares:g} {'NO' if side == 'YES' else 'YES'} at >= {floor} (book {book}, mid {prices[1] if side == 'YES' else prices[0]})")
    if not execute:
        print("\nPreview only. Re-run with --yes to spend.")
        return

    with SecureClient.create(
        private_key=os.environ["POLY_PK"],
        api_key=RelayerApiKey(
            key=os.environ["POLY_RELAYER_API_KEY"],
            address=os.environ["POLY_RELAYER_ADDRESS"],
        ),
    ) as client:
        print(f"\ndeposit wallet: {client.wallet}")

        handle = client.split_position(condition_id=m["conditionId"], amount=units)
        print(f"split tx: {handle.wait().transaction_hash}")

        resp = client.place_market_order(
            asset_id=unwanted,
            side="SELL",
            shares=shares,
            min_price=floor,
            order_type="FAK",
            builder_code=builder_code(),
        )
        if not getattr(resp, "ok", False):
            print(f"sell rejected: {getattr(resp, 'message', resp)} (you hold both sides)")
        else:
            # For a SELL: making_amount = shares sold, taking_amount = pUSD received
            sold, got = float(resp.making_amount), float(resp.taking_amount)
            if sold <= 0:
                fill = await_delayed_fill(client, resp.order_id)
                if fill is None:
                    print(f"sell {resp.order_id} accepted ({resp.status}), fill not known yet")
                    sold = -1.0
                else:
                    sold, got, status = fill
                    print(f"delayed order settled {status}; pUSD below is at the order's floor price")
            if sold >= 0:
                print(
                    f"sold {sold:g} of {shares:g} for "
                    f"${got:.2f} before taker fees (order {resp.order_id})"
                )

    print(f"done: holding {side}")


if __name__ == "__main__":
    main()
