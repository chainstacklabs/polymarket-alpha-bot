"""
Portfolio service for real-time price monitoring.

Manages portfolio state and calculates price-induced changes.
Used by the portfolio WebSocket to push updates to clients.
"""

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone

from loguru import logger

from core.paths import LIVE_DIR
from core.portfolio_metrics import compute_metrics, portfolio_sort_key, valid_price
from server.price_aggregation import PRICE_STALE_SECONDS

# =============================================================================
# CONFIGURATION
# =============================================================================
RELOAD_INTERVAL_SECONDS = 60  # Reload portfolios.json periodically


# =============================================================================
# REPRICING (shared with the REST endpoint)
# =============================================================================


def live_ask(market_data: dict | None, position: str) -> float | None:
    """Live buy price for one leg, or None if unknown, stale or no ask.

    A cached quote replayed after a reload is also stale once its
    `updated_at` is older than PRICE_STALE_SECONDS (its `stale` flag was
    computed when it arrived).
    """
    if not market_data or market_data.get("stale"):
        return None
    updated = market_data.get("updated_at")
    if (
        isinstance(updated, datetime)
        and (datetime.now(timezone.utc) - updated).total_seconds()
        > PRICE_STALE_SECONDS
    ):
        return None
    return valid_price(market_data.get("yes_ask" if position == "YES" else "no_ask"))


def prices_live(portfolio: dict, market_prices: dict[str, dict]) -> bool:
    """Both legs have a fresh live ask (False while a leg's feed is stale).

    Sent with each portfolio as `prices_live`, so clients don't present
    last-known prices as live while the price connection is down.
    """
    return all(
        live_ask(
            market_prices.get(portfolio.get(f"{side}_market_id")),
            portfolio.get(f"{side}_position", "YES"),
        )
        is not None
        for side in ("target", "cover")
    )


def reprice_portfolio(portfolio: dict, market_prices: dict[str, dict]) -> dict | None:
    """The portfolio re-priced at live asks, or None if nothing changed.

    A leg without a fresh live ask keeps its last price (pipeline or earlier
    live). Fees use the portfolio's fee stubs; the liquidity used for the tier
    is the pipeline's figure.
    """
    target_live = live_ask(
        market_prices.get(portfolio.get("target_market_id")),
        portfolio.get("target_position", "YES"),
    )
    cover_live = live_ask(
        market_prices.get(portfolio.get("cover_market_id")),
        portfolio.get("cover_position", "YES"),
    )
    if target_live is None and cover_live is None:
        return None

    old_target = portfolio.get("target_price")
    old_cover = portfolio.get("cover_price")
    new_target = target_live if target_live is not None else old_target
    new_cover = cover_live if cover_live is not None else old_cover

    metrics = compute_metrics(
        new_target,
        new_cover,
        portfolio.get("cover_probability"),
        portfolio.get("_target_fee_market"),
        portfolio.get("_cover_fee_market"),
        portfolio.get("min_liquidity"),
    )
    if metrics is None:
        return None
    if (
        metrics["target_price"] == old_target
        and metrics["cover_price"] == old_cover
        and "net_return" in portfolio
    ):
        return None  # same prices, nothing to push
    return {**portfolio, **metrics}


# =============================================================================
# DATA MODELS
# =============================================================================
@dataclass
class PortfolioDelta:
    """Changes to portfolios from a price update."""

    changed: list[dict] = field(default_factory=list)
    tier_changes: list[dict] = field(default_factory=list)
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    full_reload: bool = False  # True if clients should refetch all data
    all_portfolios: list[dict] | None = None  # All portfolios if full_reload

    def is_empty(self) -> bool:
        """Check if there are no changes."""
        return len(self.changed) == 0 and not self.full_reload


# =============================================================================
# PORTFOLIO SERVICE
# =============================================================================


class PortfolioService:
    """
    Service for managing portfolio state and calculating price-induced changes.

    Responsibilities:
    - Load and cache portfolios from portfolios.json
    - Build market_id → portfolio index mapping
    - Recalculate metrics when prices change
    - Detect tier changes and generate deltas
    """

    def __init__(self):
        self._portfolios: list[dict] = []
        self._market_to_portfolios: dict[str, list[int]] = {}
        self._last_load: datetime | None = None
        self._file_mtime: float | None = None  # Track file modification time
        self._loaded = False
        # Content hash of the loaded file, and the one clients were last sent
        # (a reload by get_summary/get_portfolios must still reach clients).
        self._version: str | None = None
        self._sent_version: str | None = None
        # Latest live quotes per market, re-applied after a reload so fresh
        # portfolios don't fall back to pipeline prices.
        self._latest_prices: dict[str, dict] = {}

    def load_portfolios(self) -> None:
        """Load portfolios from portfolios.json and build index."""
        portfolios_path = LIVE_DIR / "portfolios.json"

        if not portfolios_path.exists():
            logger.warning("portfolios.json not found, clearing cache")
            self._portfolios = []
            self._market_to_portfolios = {}
            self._file_mtime = None
            self._version = None
            self._loaded = True  # Mark as loaded (with empty data)
            self._last_load = datetime.now(timezone.utc)
            return

        try:
            # Track file modification time
            self._file_mtime = portfolios_path.stat().st_mtime

            raw = portfolios_path.read_bytes()
            data = json.loads(raw)

            if isinstance(data, dict) and "portfolios" in data:
                portfolios = data["portfolios"]
            elif isinstance(data, list):
                portfolios = data
            else:
                portfolios = []

            self._portfolios = portfolios
            self._version = hashlib.sha256(raw).hexdigest()
            self._apply_latest_prices()
            self._last_load = datetime.now(timezone.utc)
            self._loaded = True

            logger.info(
                f"PortfolioService loaded {len(portfolios)} portfolios, "
                f"tracking {len(self._market_to_portfolios)} markets"
            )

        except (json.JSONDecodeError, OSError) as e:
            logger.error(f"Error loading portfolios: {e}")

    def _apply_latest_prices(self) -> None:
        """Re-price loaded portfolios at the latest live quotes, sort, index."""
        for idx, portfolio in enumerate(self._portfolios):
            updated = reprice_portfolio(portfolio, self._latest_prices) or portfolio
            self._portfolios[idx] = {
                **updated,
                "prices_live": prices_live(portfolio, self._latest_prices),
            }
        self._portfolios.sort(key=portfolio_sort_key)
        self._build_market_index()
        # Keep quotes only for markets still in a portfolio
        self._latest_prices = {
            mid: q
            for mid, q in self._latest_prices.items()
            if mid in self._market_to_portfolios
        }

    def _build_market_index(self) -> None:
        """Build mapping from market_id to portfolio indices."""
        self._market_to_portfolios = {}

        for idx, portfolio in enumerate(self._portfolios):
            target_id = portfolio.get("target_market_id")
            cover_id = portfolio.get("cover_market_id")

            if target_id:
                if target_id not in self._market_to_portfolios:
                    self._market_to_portfolios[target_id] = []
                self._market_to_portfolios[target_id].append(idx)

            if cover_id:
                if cover_id not in self._market_to_portfolios:
                    self._market_to_portfolios[cover_id] = []
                self._market_to_portfolios[cover_id].append(idx)

    def should_reload(self) -> bool:
        """Check if portfolios should be reloaded from disk."""
        if not self._loaded:
            return True
        if self._last_load is None:
            return True

        portfolios_path = LIVE_DIR / "portfolios.json"

        # Check if file was deleted (and we have cached data)
        if not portfolios_path.exists():
            if self._portfolios:  # We have stale data
                return True
            return False  # Already empty, no need to reload

        # Check if file was modified since last load
        try:
            current_mtime = portfolios_path.stat().st_mtime
            if self._file_mtime is not None and current_mtime > self._file_mtime:
                logger.debug("portfolios.json modified, triggering reload")
                return True
        except OSError:
            pass

        # Fall back to time-based reload
        elapsed = (datetime.now(timezone.utc) - self._last_load).total_seconds()
        return elapsed > RELOAD_INTERVAL_SECONDS

    def update_prices(self, market_prices: dict[str, dict]) -> PortfolioDelta:
        """
        Update portfolio metrics with new prices and return changes.

        Args:
            market_prices: {market_id: {yes_ask, no_ask, stale, ...}}

        Returns:
            PortfolioDelta with changed portfolios and tier changes, or a full
            reload when the portfolio file changed since clients last got it
        """
        for market_id, data in market_prices.items():
            self._latest_prices[market_id] = data

        # Reload from disk periodically to pick up pipeline changes. The reload
        # already applies these quotes, so what clients have is kept to diff
        # against: the per-portfolio check below would find nothing new.
        before: dict | None = None
        if self.should_reload():
            last_load = self._last_load
            snapshot = {p.get("pair_id"): p for p in self._portfolios}
            self.load_portfolios()
            if self._last_load != last_load:
                before = snapshot

        # Any content change clients haven't seen yet -> full reload, even if
        # the count is unchanged or another caller did the reload.
        if self._loaded and self._version != self._sent_version:
            self._sent_version = self._version
            # The file may have been loaded by get_summary() before these
            # quotes came in: apply them so the reload isn't behind
            self._apply_latest_prices()
            logger.info("Portfolios changed on disk, triggering full reload")
            return PortfolioDelta(
                full_reload=True,
                all_portfolios=self._portfolios.copy(),
            )

        if not self._portfolios:
            return PortfolioDelta()

        if before is not None:
            return self._diff_against(before)

        delta = PortfolioDelta()
        affected_indices: set[int] = set()

        # Find portfolios affected by price changes
        for market_id in market_prices.keys():
            if market_id in self._market_to_portfolios:
                affected_indices.update(self._market_to_portfolios[market_id])

        # Recalculate affected portfolios. A leg going stale (or fresh again)
        # changes no price but still has to reach clients via `prices_live`.
        for idx in affected_indices:
            portfolio = self._portfolios[idx]
            updated, tier_change = self._recalculate_portfolio(portfolio, market_prices)
            live = prices_live(portfolio, self._latest_prices)
            if updated is None and portfolio.get("prices_live") != live:
                updated = dict(portfolio)
            if updated:
                updated["prices_live"] = live
                delta.changed.append(updated)
                self._portfolios[idx] = updated

                if tier_change:
                    delta.tier_changes.append(tier_change)

        # Re-sort (net return moves order within a tier too) and rebuild the
        # index, which holds positions in the list
        if delta.changed:
            self._portfolios.sort(key=portfolio_sort_key)
            self._build_market_index()
            logger.debug(
                f"Portfolio update: {len(delta.changed)} changed, "
                f"{len(delta.tier_changes)} tier changes"
            )

        return delta

    def _diff_against(self, before: dict) -> PortfolioDelta:
        """Portfolios that differ from what clients had (`before`, by pair ID)."""
        delta = PortfolioDelta()
        for portfolio in self._portfolios:
            old = before.get(portfolio.get("pair_id"))
            if old == portfolio:
                continue
            delta.changed.append(portfolio)
            old_tier = (old or {}).get("tier", 3)
            if portfolio.get("tier", 3) != old_tier:
                delta.tier_changes.append(
                    {
                        "pair_id": portfolio.get("pair_id"),
                        "old_tier": old_tier,
                        "new_tier": portfolio.get("tier", 3),
                        "net_return": portfolio.get("net_return"),
                    }
                )
        return delta

    def _recalculate_portfolio(
        self,
        portfolio: dict,
        market_prices: dict[str, dict],
    ) -> tuple[dict | None, dict | None]:
        """
        Recalculate a single portfolio with new prices.

        Returns:
            Tuple of (updated_portfolio, tier_change_info) or (None, None) if no change
        """
        updated = reprice_portfolio(portfolio, market_prices)
        if updated is None:
            return None, None

        old_tier = portfolio.get("tier", 3)
        tier_change = None
        if updated["tier"] != old_tier:
            tier_change = {
                "pair_id": portfolio.get("pair_id"),
                "old_tier": old_tier,
                "new_tier": updated["tier"],
                "net_return": updated["net_return"],
            }

        return updated, tier_change

    def get_portfolios(
        self,
        max_tier: int = 3,
        profitable_only: bool = False,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[dict]:
        """
        Get filtered portfolios.

        Args:
            max_tier: Maximum tier to include (1-3)
            profitable_only: Only return portfolios with positive expected profit
            limit: Maximum number to return
            offset: Number to skip

        Returns:
            List of filtered portfolios
        """
        if self.should_reload():
            self.load_portfolios()

        filtered = [p for p in self._portfolios if p.get("tier", 3) <= max_tier]

        # Apply profitable filter
        if profitable_only:
            filtered = [p for p in filtered if p.get("expected_profit", 0) > 0.001]

        # Apply pagination
        if offset:
            filtered = filtered[offset:]
        if limit:
            filtered = filtered[:limit]

        return filtered

    def get_summary(self) -> dict:
        """Get summary statistics about portfolios."""
        if self.should_reload():
            self.load_portfolios()

        if not self._portfolios:
            return {
                "total": 0,
                "by_tier": {},
                "profitable_count": 0,
            }

        by_tier = {}
        profitable_count = 0

        for p in self._portfolios:
            tier = p.get("tier", 3)
            tier_key = f"tier_{tier}"
            by_tier[tier_key] = by_tier.get(tier_key, 0) + 1

            if p.get("expected_profit", 0) > 0.001:
                profitable_count += 1

        return {
            "total": len(self._portfolios),
            "by_tier": by_tier,
            "profitable_count": profitable_count,
            "market_count": len(self._market_to_portfolios),
        }


# =============================================================================
# SINGLETON INSTANCE
# =============================================================================

portfolio_service = PortfolioService()
