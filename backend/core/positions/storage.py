"""Position storage - JSON file with atomic writes and thread safety."""

import json
import shutil
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional
from loguru import logger

from core.paths import LIVE_DIR

POSITIONS_FILE = LIVE_DIR / "positions.json"

# Global lock for thread-safe file operations
_storage_lock = threading.Lock()


class PositionsFileError(RuntimeError):
    """positions.json can't be read; nothing is written to it until it's fixed."""


@dataclass
class PositionEntry:
    """Position entry stored in JSON file."""

    position_id: str
    pair_id: str

    # Entry metadata
    entry_time: str  # ISO timestamp
    entry_amount_per_side: float
    entry_total_cost: float

    # Target market snapshot
    target_market_id: str
    target_position: str  # YES or NO
    target_token_id: str
    target_question: str
    target_entry_price: float

    # Cover market snapshot
    cover_market_id: str
    cover_position: str  # YES or NO
    cover_token_id: str
    cover_question: str
    cover_entry_price: float

    # Transaction records
    target_split_tx: str
    cover_split_tx: str

    # Optional fields with defaults
    target_group_slug: str = ""
    cover_group_slug: str = ""
    target_unwanted_token_id: str = ""
    cover_unwanted_token_id: str = ""
    target_ctf_token_ids: str = ""  # JSON array of actual on-chain CTF token IDs
    cover_ctf_token_ids: str = ""  # JSON array of actual on-chain CTF token IDs
    target_clob_order_id: Optional[str] = None
    cover_clob_order_id: Optional[str] = None
    target_clob_filled: bool = False
    cover_clob_filled: bool = False
    notes: Optional[str] = None
    selling_target: bool = False
    selling_cover: bool = False
    # pUSD back from selling wanted tokens and merging pairs after entry.
    realized_proceeds: float = 0.0
    # pUSD each leg's unwanted side sold for (at buy time, plus later
    # retries/exits). None = recorded before these were tracked: cost is
    # then estimated from entry prices.
    target_sell_proceeds: Optional[float] = None
    cover_sell_proceeds: Optional[float] = None
    # True when the sale proceeds above started from an estimate (see
    # PositionManager._start_tracking).
    cost_estimated: bool = False
    # Shares this position holds per leg. Positions on the same market share
    # one wallet balance, which is split by these. None = recorded before they
    # were tracked (estimated until the first sell/merge seeds them).
    target_wanted_shares: Optional[float] = None
    target_unwanted_shares: Optional[float] = None
    cover_wanted_shares: Optional[float] = None
    cover_unwanted_shares: Optional[float] = None
    # Market protocol per leg: "v1" (CTF balances) or "v2" (PositionManager).
    # Positions recorded before V2 support are all v1.
    target_protocol: str = "v1"
    cover_protocol: str = "v1"
    # Deposit wallet that received this position's split tokens (lowercase).
    # None = not known yet (shown everywhere; decided again on each listing,
    # from receipts read once per server run).
    wallet: Optional[str] = None
    # Sells the exchange accepted whose fill wasn't known yet ("delayed"):
    # {"order_id", "side", "role"}. Booked once by `settle_pending_sell`.
    pending_sells: list[dict] = field(default_factory=list)


class PositionStorage:
    """Manage positions.json file with atomic writes."""

    def __init__(self, path: Path = POSITIONS_FILE):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def load_all(self) -> list[dict]:
        """Load all positions from JSON file."""
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text())
        except json.JSONDecodeError as e:
            data, reason = None, f"not valid JSON ({e})"
        else:
            reason = "not a list of positions"
        if not isinstance(data, list):
            # Reading it as empty would let the next write wipe every recorded
            # position: refuse instead (the last good copy is in .bak).
            msg = (
                f"{self.path} is {reason}. Fix it or restore "
                f"{self.path.name}.bak; nothing is written to it until then."
            )
            logger.error(msg)
            raise PositionsFileError(msg)
        return data

    def save_all(self, positions: list[dict]) -> None:
        """Atomic write all positions to file."""
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(positions, indent=2))
        if self.path.exists():  # writers load (and so validate) it first
            shutil.copy2(self.path, self.path.with_name(self.path.name + ".bak"))
        temp.replace(self.path)
        logger.debug(f"Saved {len(positions)} positions")

    def add(self, entry: PositionEntry) -> None:
        """Add new position entry (thread-safe)."""
        with _storage_lock:
            positions = self.load_all()
            positions.append(asdict(entry))
            self.save_all(positions)
            logger.info(f"Added position: {entry.position_id}")

    def get(self, position_id: str) -> Optional[dict]:
        """Get position by ID."""
        positions = self.load_all()
        for p in positions:
            if p.get("position_id") == position_id:
                return p
        return None

    def update_notes(self, position_id: str, notes: str) -> bool:
        """Update position notes (thread-safe). Returns True if found."""
        with _storage_lock:
            positions = self.load_all()
            for p in positions:
                if p.get("position_id") == position_id:
                    p["notes"] = notes
                    self.save_all(positions)
                    logger.info(f"Updated notes for position: {position_id}")
                    return True
            return False

    def update_clob_status(
        self,
        position_id: str,
        side: str,
        order_id: Optional[str],
        filled: bool,
    ) -> bool:
        """Update CLOB order status (thread-safe). Side is 'target' or 'cover'."""
        with _storage_lock:
            positions = self.load_all()
            for p in positions:
                if p.get("position_id") == position_id:
                    p[f"{side}_clob_order_id"] = order_id
                    p[f"{side}_clob_filled"] = filled
                    self.save_all(positions)
                    logger.info(f"Updated CLOB status for {position_id} ({side})")
                    return True
            return False

    def update_selling_status(
        self,
        position_id: str,
        side: str,
        selling: bool,
    ) -> bool:
        """Update selling status (thread-safe). Side is 'target' or 'cover'."""
        with _storage_lock:
            positions = self.load_all()
            for p in positions:
                if p.get("position_id") == position_id:
                    p[f"selling_{side}"] = selling
                    self.save_all(positions)
                    logger.debug(f"Selling {side}={selling} for {position_id}")
                    return True
            return False

    def add_realized_proceeds(
        self,
        position_id: str,
        amount: float,
    ) -> bool:
        """Add to realized proceeds (thread-safe). Returns True if found."""
        with _storage_lock:
            positions = self.load_all()
            for p in positions:
                if p.get("position_id") == position_id:
                    p["realized_proceeds"] = round(
                        p.get("realized_proceeds", 0.0) + amount, 4
                    )
                    self.save_all(positions)
                    logger.info(
                        f"Added ${amount:.4f} realized proceeds for {position_id} "
                        f"(total: ${p['realized_proceeds']:.4f})"
                    )
                    return True
            return False

    def start_tracking_proceeds(
        self, position_id: str, target_estimate: float, cover_estimate: float
    ) -> bool:
        """Seed untracked legs' sale proceeds with an estimate (older positions).

        Called before the first sell/merge on such a position, so every later
        sale can be recorded exactly. Marks the cost as estimated.
        """
        with _storage_lock:
            positions = self.load_all()
            for p in positions:
                if p.get("position_id") == position_id:
                    for side, est in (
                        ("target", target_estimate),
                        ("cover", cover_estimate),
                    ):
                        if p.get(f"{side}_sell_proceeds") is None:
                            p[f"{side}_sell_proceeds"] = est
                            p["cost_estimated"] = True
                    self.save_all(positions)
                    return True
            return False

    def adjust_shares(
        self, position_id: str, side: str, role: str, delta: float
    ) -> bool:
        """Change a tracked share count (after a sell or merge). No-op if untracked."""
        key = f"{side}_{role}_shares"
        with _storage_lock:
            positions = self.load_all()
            for p in positions:
                if p.get("position_id") == position_id:
                    if p.get(key) is None:
                        return False
                    p[key] = round(max(p[key] + delta, 0.0), 6)
                    self.save_all(positions)
                    return True
            return False

    def settle_redeemed_leg(
        self, position_id: str, side: str, payout: float, sale_estimate: float
    ) -> bool:
        """Book a redeemed leg in one write: add its payout to realized
        proceeds and set its share counts to 0.

        Older positions without tracked sale proceeds get `sale_estimate`
        frozen first: with the shares cleared, their cost estimate would
        otherwise read the redeemed tokens as sold.
        """
        with _storage_lock:
            positions = self.load_all()
            for p in positions:
                if p.get("position_id") == position_id:
                    if p.get(f"{side}_sell_proceeds") is None:
                        p[f"{side}_sell_proceeds"] = sale_estimate
                        p["cost_estimated"] = True
                    p["realized_proceeds"] = round(
                        p.get("realized_proceeds", 0.0) + payout, 4
                    )
                    p[f"{side}_wanted_shares"] = 0.0
                    p[f"{side}_unwanted_shares"] = 0.0
                    self.save_all(positions)
                    return True
            return False

    def seed_shares(self, position_id: str, shares: dict[str, float]) -> bool:
        """Set untracked share counts ({"target_wanted": 5.0, ...}); keep tracked ones."""
        with _storage_lock:
            positions = self.load_all()
            for p in positions:
                if p.get("position_id") == position_id:
                    for field, value in shares.items():
                        if p.get(f"{field}_shares") is None:
                            p[f"{field}_shares"] = round(value, 6)
                    self.save_all(positions)
                    return True
            return False

    def add_sell_proceeds(self, position_id: str, side: str, amount: float) -> bool:
        """Add unwanted-side sale proceeds to a leg tracked since entry.

        Returns False (and records nothing) for positions recorded before
        sale proceeds were tracked: their cost estimate already assumes the
        unwanted side was sold.
        """
        key = f"{side}_sell_proceeds"
        with _storage_lock:
            positions = self.load_all()
            for p in positions:
                if p.get("position_id") == position_id:
                    if p.get(key) is None:
                        return False
                    p[key] = round(p[key] + amount, 6)
                    self.save_all(positions)
                    return True
            return False

    def add_pending_sell(
        self, position_id: str, side: str, role: str, order_id: str
    ) -> bool:
        """Remember a sell whose fill isn't known yet, to book it later."""
        with _storage_lock:
            positions = self.load_all()
            for p in positions:
                if p.get("position_id") == position_id:
                    pending = p.setdefault("pending_sells", [])
                    if all(x["order_id"] != order_id for x in pending):
                        pending.append(
                            {"order_id": order_id, "side": side, "role": role}
                        )
                        self.save_all(positions)
                    return True
            return False

    def pending_sells(
        self, position_id: Optional[str] = None
    ) -> list[tuple[str, dict]]:
        """(position_id, pending sell) for one position, or all of them."""
        return [
            (p["position_id"], dict(x))
            for p in self.load_all()
            if position_id in (None, p.get("position_id"))
            for x in p.get("pending_sells") or []
        ]

    def settle_pending_sell(
        self, position_id: str, order_id: str, filled: float, proceeds: float
    ) -> bool:
        """Book a pending sell's outcome and forget it, in one write.

        A fill lowers the leg's share count and adds its proceeds (unwanted
        side: sale proceeds, as at buy time; wanted: realized). An order that
        ended unfilled changes nothing else. False if it was already booked,
        so each fill counts once.
        """
        with _storage_lock:
            positions = self.load_all()
            for p in positions:
                if p.get("position_id") != position_id:
                    continue
                pending = p.get("pending_sells") or []
                item = next((x for x in pending if x["order_id"] == order_id), None)
                if item is None:
                    return False
                pending.remove(item)
                side, role = item["side"], item["role"]
                if filled > 0:
                    if role == "unwanted":
                        p[f"{side}_clob_order_id"] = order_id
                        p[f"{side}_clob_filled"] = True
                        if p.get(f"{side}_sell_proceeds") is not None:
                            p[f"{side}_sell_proceeds"] = round(
                                p[f"{side}_sell_proceeds"] + proceeds, 6
                            )
                    else:
                        p["realized_proceeds"] = round(
                            p.get("realized_proceeds", 0.0) + proceeds, 4
                        )
                    key = f"{side}_{role}_shares"
                    if p.get(key) is not None:
                        p[key] = round(max(p[key] - filled, 0.0), 6)
                self.save_all(positions)
                logger.info(
                    f"Settled pending sell {order_id} for {position_id} "
                    f"({side} {role}): {filled} shares, ${proceeds:.4f}"
                )
                return True
            return False

    def delete(self, position_id: str) -> bool:
        """Delete position by ID (thread-safe). Returns True if found and deleted."""
        with _storage_lock:
            positions = self.load_all()
            filtered = [p for p in positions if p.get("position_id") != position_id]
            if len(filtered) < len(positions):
                self.save_all(filtered)
                logger.info(f"Deleted position: {position_id}")
                return True
            return False

    def count(self) -> int:
        """Get total position count."""
        return len(self.load_all())

    def set_wallets(self, wallets: dict[str, str]) -> None:
        """Store the holder wallet of several positions ({position_id: wallet})."""
        with _storage_lock:
            positions = self.load_all()
            for p in positions:
                if p.get("position_id") in wallets:
                    p["wallet"] = wallets[p["position_id"]]
            self.save_all(positions)
