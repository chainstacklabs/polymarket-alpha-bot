"""Locks that keep wallet-writing actions from overlapping.

SDK calls run in worker threads so the server keeps answering while the
relayer confirms. That lets requests overlap, so:

- one action at a time per position (a second one gets 409 from the router),
- one buy at a time (a double-submitted buy gets 409),
- every on-chain write (split, merge, sell, redeem, approvals) waits for the
  wallet lock, so two relayer batches of one deposit wallet never race.

The server runs one event loop, so plain asyncio locks are enough.
"""

import asyncio

_position_locks: dict[str, asyncio.Lock] = {}
_buy_lock = asyncio.Lock()
_wallet_lock = asyncio.Lock()


def position_lock(position_id: str) -> asyncio.Lock:
    return _position_locks.setdefault(position_id, asyncio.Lock())


def buy_lock() -> asyncio.Lock:
    return _buy_lock


def wallet_lock() -> asyncio.Lock:
    return _wallet_lock
