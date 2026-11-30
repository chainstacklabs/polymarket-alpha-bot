"""
06: Calculate Portfolio Metrics and Classify Hedges.

WHAT IT DOES
    Turns validated pairs into portfolios with trading numbers: total cost at
    the ask, taker fees, expected profit, net return and a quality tier.
    Mirrors backend/core/steps/portfolios.py (build_portfolios),
    core/portfolio_metrics.py and core/fees.py (logic copied, not imported).

WHY WE NEED THIS
    Step 05 found pairs that work logically. This step answers "is it worth
    buying at current prices?"

HOW A HEDGE WORKS
    Buy one share of each position at its best ask:
        TARGET "Region NOT captured" @ $0.80 ask
        COVER  "City captured"       @ $0.15 ask   (pays when the target loses)
        total_cost = $0.95. One of them pays $1 unless the cover fails.

    coverage        = p_target + (1 - p_target) x cover_probability
                    = 0.80 + 0.20 x 0.98 = 0.996  (p_target = target ask;
                      ~0.98-1.0 for every pair; not a tier or sort key itself,
                      but it moves expected_profit and net_return)
    expected_fees   = taker fee on 1 share per leg at its ask:
                      rate x price^e x (1 - price)^e per fee-bearing leg
                      (e = feeSchedule.exponent, 1 on every market seen), from
                      the feesEnabled/feeSchedule fields step 04 carries
    expected_profit = coverage - total_cost - expected_fees = +$0.046 (no fees)
    profit          = 1 - total_cost - expected_fees (if the hedge holds)
    net_return      = expected_profit / total_cost = 4.8%

HOW IT WORKS
    1. Prices are the asks from step 04 (target_price, cover_price_yes/no);
       a pair with a missing ask (empty book side) gets no portfolio
    2. Metrics above; skip if total_cost > MAX_COST
    3. tier from net return after fees + the thinner leg's Gamma liquidity:
       1 = net return >= 3% and liquidity >= $1,000, 2 = >= 1% and >= $250,
       3 = everything else; sort by tier, then net return
    4. Sanity check: passes_hedge_checks (no number where both legs lose).
       Production applies it to portfolios kept from earlier runs; here it
       only counts failures, which should be 0 after step 05's pre-filter.

INPUT
    data/05_validate_pairs/<run_timestamp>/validated_pairs.json (latest, or --run)

OUTPUT
    data/06_find_portfolios/<run_timestamp>/
        - portfolios.json : what production build_portfolios returns
        - summary.json    : production's summary (by tier, averages, ...)

USAGE
    uv run --frozen --project backend experiments/06_find_portfolios.py
    uv run --frozen --project backend experiments/06_find_portfolios.py --run 20260101_120000
"""

import argparse
import json
import logging
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

# =============================================================================
# CONFIGURATION
# =============================================================================

DATA_DIR = Path(__file__).parent.parent / "data"
INPUT_DIR = DATA_DIR / "05_validate_pairs"
OUTPUT_DIR = DATA_DIR / "06_find_portfolios"

MAX_COST = 10.00  # drop outliers

# Confidence attached to every "necessary" implication (step 03).
DEFAULT_COVER_PROBABILITY = 0.98

# (min net_return, min min_liquidity in $, tier, label), best first. A pair
# meeting neither row is tier 3.
TIER_THRESHOLDS = [
    (0.03, 1000.0, 1, "HIGH_RETURN"),
    (0.01, 250.0, 2, "GOOD_RETURN"),
]
LOWEST_TIER = (3, "LOW_RETURN")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

# =============================================================================
# FEES (copy of core/fees.py taker_fee)
# =============================================================================


def taker_fee(shares: float, price: float, market: dict[str, Any]) -> float:
    """Taker fee in pUSD on a fill of `shares` at `price` (size in shares)."""
    if not market.get("feesEnabled"):
        return 0.0
    schedule = market.get("feeSchedule") or {}
    rate = float(schedule.get("rate", 0.0))
    exponent = int(schedule.get("exponent", 1))
    if shares <= 0 or price <= 0.0 or price >= 1.0:
        return 0.0
    return shares * rate * (price**exponent) * ((1.0 - price) ** exponent)


def _pair_to_market_stub(pair: dict, side: str) -> dict:
    """Minimal market dict for taker_fee from the pair's fee fields."""
    return {
        "id": pair.get(f"{side}_market_id", ""),
        "feesEnabled": pair.get(f"{side}_feesEnabled", False),
        "feeSchedule": pair.get(f"{side}_feeSchedule"),
    }


# =============================================================================
# METRICS (copy of core/portfolio_metrics.py)
# =============================================================================


def tier_threshold_descriptions() -> dict[str, str]:
    """Human-readable tier rules."""
    rules = {
        f"tier_{tier}": f"net return >= {r:.0%} and liquidity >= ${liq:,.0f}"
        for r, liq, tier, _ in TIER_THRESHOLDS
    }
    rules[f"tier_{LOWEST_TIER[0]}"] = "everything else"
    return rules


def classify_tier(net_return: float, liquidity: float | None) -> tuple[int, str]:
    """Tier from net return after fees and the thinner leg's liquidity."""
    liq = liquidity or 0.0
    for min_return, min_liquidity, tier, label in TIER_THRESHOLDS:
        if net_return >= min_return and liq >= min_liquidity:
            return tier, label
    return LOWEST_TIER


def portfolio_sort_key(portfolio: dict) -> tuple:
    """Best first: lower tier, then higher net return."""
    return (portfolio.get("tier", LOWEST_TIER[0]), -portfolio.get("net_return", 0.0))


def valid_price(price: object) -> float | None:
    """A buy price strictly between 0 and 1, else None (no executable ask)."""
    try:
        value = float(price)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return value if 0.0 < value < 1.0 else None


def min_liquidity(target: float | None, cover: float | None) -> float | None:
    """The thinner leg's liquidity, or None if either leg is unknown (the
    pair then gets the lowest tier: no evidence the unknown leg can fill)."""
    if target is None or cover is None:
        return None
    return min(target, cover)


def compute_metrics(
    target_price: float | None,
    cover_price: float | None,
    cover_probability: float | None,
    target_fee_market: dict | None,
    cover_fee_market: dict | None,
    liquidity: float | None,
) -> dict | None:
    """All derived portfolio fields, or None if a leg has no valid ask or
    the fee isn't a finite number."""
    target = valid_price(target_price)
    cover = valid_price(cover_price)
    if target is None or cover is None:
        return None
    prob = DEFAULT_COVER_PROBABILITY if cover_probability is None else cover_probability

    total_cost = target + cover
    expected_fees = taker_fee(1, target, target_fee_market or {}) + taker_fee(
        1, cover, cover_fee_market or {}
    )
    if not math.isfinite(expected_fees):
        return None  # e.g. a "NaN" fee rate: NaN would reach the JSON output
    coverage = target + (1 - target) * prob
    expected_profit = coverage - total_cost - expected_fees
    profit = 1.0 - total_cost - expected_fees
    net_return = expected_profit / total_cost
    tier, tier_label = classify_tier(net_return, liquidity)

    return {
        "target_price": round(target, 4),
        "cover_price": round(cover, 4),
        "total_cost": round(total_cost, 4),
        "expected_fees": round(expected_fees, 4),
        "coverage": round(coverage, 4),
        "loss_probability": round((1 - target) * (1 - prob), 4),
        "expected_profit": round(expected_profit, 4),
        "profit": round(profit, 4),
        "profit_pct": round(profit / total_cost * 100, 2),
        "net_return": round(net_return, 4),
        "tier": tier,
        "tier_label": tier_label,
    }


# =============================================================================
# PORTFOLIO BUILDING (production build_portfolios)
# =============================================================================


def build_portfolios(
    validated_pairs: list[dict], max_cost: float = MAX_COST
) -> tuple[list[dict], dict]:
    portfolios = []
    no_ask = 0

    for pair in validated_pairs:
        # Buy prices (asks) for the positions taken
        target_price = pair.get("target_price")
        if pair["cover_position"] == "YES":
            cover_price = pair.get("cover_price_yes")
        else:
            cover_price = pair.get("cover_price_no")

        target_stub = _pair_to_market_stub(pair, "target")
        cover_stub = _pair_to_market_stub(pair, "cover")
        target_liquidity = pair.get("target_liquidity")
        cover_liquidity = pair.get("cover_liquidity")
        liquidity = min_liquidity(target_liquidity, cover_liquidity)

        metrics = compute_metrics(
            target_price,
            cover_price,
            pair.get("cover_probability"),
            target_stub,
            cover_stub,
            liquidity,
        )
        if metrics is None:
            no_ask += 1  # a leg can't be bought right now (or fee not finite)
            continue
        if metrics["total_cost"] > max_cost:
            continue

        validation = pair.get("_validation", {})
        portfolios.append(
            {
                "pair_id": pair["pair_id"],
                "target_group_id": pair["target_group_id"],
                "target_group_title": pair.get("target_group_title", ""),
                "target_group_slug": pair.get("target_group_slug", ""),
                "target_market_id": pair["target_market_id"],
                "target_market_slug": pair.get("target_market_slug", ""),
                "target_question": pair.get("target_question", ""),
                "target_position": pair["target_position"],
                "target_price": metrics["target_price"],
                "target_bracket": pair.get("target_bracket"),
                "target_resolution": pair.get("target_resolution"),
                "target_liquidity": target_liquidity,
                "cover_group_id": pair["cover_group_id"],
                "cover_group_title": pair.get("cover_group_title", ""),
                "cover_group_slug": pair.get("cover_group_slug", ""),
                "cover_market_id": pair["cover_market_id"],
                "cover_market_slug": pair.get("cover_market_slug", ""),
                "cover_question": pair.get("cover_question", ""),
                "cover_position": pair["cover_position"],
                "cover_price": metrics["cover_price"],
                "cover_bracket": pair.get("cover_bracket"),
                "cover_resolution": pair.get("cover_resolution"),
                "cover_liquidity": cover_liquidity,
                "cover_probability": pair.get("cover_probability"),
                "relationship": pair.get("relationship", ""),
                "relationship_type": pair.get("relationship_type", ""),
                **metrics,
                "min_liquidity": liquidity,
                "viability_score": validation.get("viability_score", 0),
                "validation_analysis": validation.get("brief_analysis")
                or validation.get("validation_reason")
                or "",
                # Production keeps these to recompute fees when prices move
                "_target_fee_market": target_stub,
                "_cover_fee_market": cover_stub,
            }
        )

    portfolios.sort(key=portfolio_sort_key)
    if no_ask:
        log.info(f"{no_ask} pair(s) skipped: a leg has no ask")
    return portfolios, compute_summary(portfolios)


def compute_summary(portfolios: list[dict]) -> dict:
    if not portfolios:
        return {
            "total_portfolios": 0,
            "by_tier": {},
            "by_position": {},
            "avg_net_return": 0,
            "avg_expected_profit": 0,
            "avg_cost": 0,
            "profitable_count": 0,
        }

    by_tier: dict[int, dict] = {}
    by_position: dict[str, int] = {}
    for p in portfolios:
        tier = by_tier.setdefault(p["tier"], {"count": 0, "returns": [], "profits": []})
        tier["count"] += 1
        tier["returns"].append(p.get("net_return", 0.0))
        tier["profits"].append(p["expected_profit"])
        pos_type = f"target_{p['target_position']}"
        by_position[pos_type] = by_position.get(pos_type, 0) + 1

    tier_summary = {
        f"tier_{t}": {
            "count": d["count"],
            "avg_net_return": round(sum(d["returns"]) / len(d["returns"]), 4),
            "avg_profit": round(sum(d["profits"]) / len(d["profits"]), 4),
        }
        for t, d in sorted(by_tier.items())
    }
    n = len(portfolios)
    return {
        "total_portfolios": n,
        "by_tier": tier_summary,
        "by_position": by_position,
        "avg_net_return": round(sum(p.get("net_return", 0.0) for p in portfolios) / n, 4),
        "avg_expected_profit": round(sum(p["expected_profit"] for p in portfolios) / n, 4),
        "avg_cost": round(sum(p["total_cost"] for p in portfolios) / n, 4),
        "profitable_count": sum(1 for p in portfolios if p["expected_profit"] > 0.001),
        # Rows sort by tier first, so the best return can be anywhere
        "best_net_return": max(p.get("net_return", 0.0) for p in portfolios),
    }


# =============================================================================
# HEDGE CHECK (copy of core/steps/hedge_checks.py numeric parsing)
# =============================================================================

_MULT = {"k": 1e3, "m": 1e6, "b": 1e9}
_NUM = r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*([kmb]\b|%)?"


# =============================================================================
# NUMERIC OUTCOME PARSING
# =============================================================================


@dataclass(frozen=True)
class Interval:
    lo: float
    hi: float
    lo_closed: bool = True
    hi_closed: bool = True

    def contains(self, x: float) -> bool:
        above = x > self.lo or (self.lo_closed and x == self.lo)
        below = x < self.hi or (self.hi_closed and x == self.hi)
        return above and below


@dataclass(frozen=True)
class NumericOutcome:
    """The YES outcome of a question about one number."""

    template: str  # question with the comparison replaced by "{x}"
    interval: Interval
    integer: bool  # counts: only whole values can happen
    percent: bool  # 0-100


def _value(num: str, unit: Optional[str]) -> float:
    value = float(num.replace(",", ""))
    if unit and unit.lower() in _MULT:
        value *= _MULT[unit.lower()]
    return value


# (regex, builder(values) -> Interval). Ranges first so "200-300k" isn't
# read as "300k". Each pattern must match the whole comparison.
_PATTERNS: list[tuple[re.Pattern, Callable[..., Interval]]] = [
    (
        re.compile(rf"between\s+{_NUM}\s*(?:and|-|–|to)\s*{_NUM}", re.I),
        lambda a, b: Interval(a, b),
    ),
    (
        re.compile(rf"(?<![\w.,]){_NUM}\s*(?:-|–)\s*{_NUM}", re.I),
        lambda a, b: Interval(a, b),
    ),
    (
        re.compile(rf"(?:less than|fewer than|lower than|below|under|<)\s*{_NUM}", re.I),
        lambda a: Interval(-math.inf, a, hi_closed=False),
    ),
    (
        re.compile(rf"(?:at most|no more than|≤|<=)\s*{_NUM}", re.I),
        lambda a: Interval(-math.inf, a),
    ),
    (
        re.compile(rf"{_NUM}\s*or\s+(?:fewer|less|lower|below)", re.I),
        lambda a: Interval(-math.inf, a),
    ),
    (
        re.compile(
            rf"(?:more than|greater than|higher than|above|over|exceeds?|>)\s*{_NUM}",
            re.I,
        ),
        lambda a: Interval(a, math.inf, lo_closed=False),
    ),
    (
        re.compile(rf"(?:at least|no less than|≥|>=)\s*{_NUM}", re.I),
        lambda a: Interval(a, math.inf),
    ),
    (
        re.compile(rf"{_NUM}\s*(?:or\s+(?:more|higher|above|greater)|\+)", re.I),
        lambda a: Interval(a, math.inf),
    ),
    (re.compile(rf"exactly\s+{_NUM}", re.I), lambda a: Interval(a, a)),
]


def _is_year(value: float, unit: Optional[str]) -> bool:
    return unit is None and value.is_integer() and 1900 <= value <= 2100


def parse_numeric_outcome(question: str) -> Optional[NumericOutcome]:
    """Parse a question about one number, or None if it isn't clearly one."""
    text = " ".join(question.strip().rstrip("?").split())
    matches = []
    for pattern, build in _PATTERNS:
        for m in pattern.finditer(text):
            groups = m.groups()
            pairs = [(groups[i], groups[i + 1]) for i in range(0, len(groups), 2)]
            # In "200-300k" the unit on the second number applies to the first
            # too, unless that would make the range run backwards ("101-1k").
            if len(pairs) == 2 and pairs[0][1] is None and pairs[1][1]:
                widened = _value(pairs[0][0], pairs[1][1])
                if widened <= _value(*pairs[1]):
                    pairs[0] = (pairs[0][0], pairs[1][1])
            values = [_value(n, u) for n, u in pairs]
            if all(_is_year(v, u) for v, (_, u) in zip(values, pairs)):
                continue  # "2025-2026", "before 2027"
            if any(m.start() < e and s < m.end() for s, e, *_ in matches):
                continue  # overlaps a comparison already found
            interval = build(*values)
            if interval.lo > interval.hi:
                continue  # not a range ("2025-26 season")
            percent = any(u == "%" for _, u in pairs)
            # Counts are whole numbers; "10.0+" or "5.5" (a decimal without a
            # k/m/b multiplier) is a measurement like a magnitude.
            integer = (
                not percent
                and all(v.is_integer() for v in values)
                and not any("." in n and u is None for n, u in pairs)
            )
            matches.append((m.start(), m.end(), interval, integer, percent))
    if len(matches) != 1:
        return None
    start, end, interval, integer, percent = matches[0]
    template = " ".join(f"{text[:start]} {{x}} {text[end:]}".lower().split())
    return NumericOutcome(template, interval, integer, percent)


# =============================================================================
# BOTH-LOSE CHECK
# =============================================================================


def _wins(outcome: NumericOutcome, position: str, x: float) -> bool:
    inside = outcome.interval.contains(x)
    return inside if position == "YES" else not inside


def _candidates(a: NumericOutcome, b: NumericOutcome) -> list[float]:
    """Values worth testing, most telling first: interval edges and just either
    side of them, then the gaps between edges, then the ends of the range."""
    edges = sorted(
        {v for iv in (a.interval, b.interval) for v in (iv.lo, iv.hi) if math.isfinite(v)}
    )
    lo = 0.0
    hi = 100.0 if (a.percent or b.percent) else (edges[-1] * 2 + 10 if edges else 10.0)
    whole = a.integer and b.integer
    step = 1.0 if whole else 1e-6
    ordered = [p for e in edges for p in (e, e - step, e + step)]
    ordered += [(left + right) / 2 for left, right in zip(edges, edges[1:])]
    ordered += [lo, hi]
    if whole:
        ordered = [float(f(p)) for p in ordered for f in (math.floor, math.ceil)]
    seen, out = set(), []
    for p in ordered:
        if lo <= p <= hi and p not in seen:
            seen.add(p)
            out.append(p)
    return out


def _fmt(x: float, percent: bool) -> str:
    text = f"{x:,.0f}" if x.is_integer() else f"{x:,.6g}"
    return text + ("%" if percent else "")


def numeric_both_lose(pair: dict) -> Optional[str]:
    """A value where both legs lose, for same-question numeric pairs; else None."""
    target = parse_numeric_outcome(pair.get("target_question", ""))
    cover = parse_numeric_outcome(pair.get("cover_question", ""))
    if not target or not cover or target.template != cover.template:
        return None
    t_pos, c_pos = pair.get("target_position"), pair.get("cover_position")
    if t_pos not in ("YES", "NO") or c_pos not in ("YES", "NO"):
        return None
    for x in _candidates(target, cover):
        if not _wins(target, t_pos, x) and not _wins(cover, c_pos, x):
            percent = target.percent or cover.percent
            return (
                f"at {_fmt(x, percent)} both lose: target {t_pos} on "
                f"{pair.get('target_question')!r} and cover {c_pos} on "
                f"{pair.get('cover_question')!r}"
            )
    return None


def passes_hedge_checks(portfolio: dict) -> bool:
    """No numeric outcome where both legs lose (cost isn't checked: prices move)."""
    return numeric_both_lose(portfolio) is None


# =============================================================================
# MAIN
# =============================================================================


def find_run(base_dir: Path, run: str | None) -> Path:
    """The requested run folder, or the latest one (timestamps sort by name)."""
    if run:
        folder = base_dir / run
        if not folder.is_dir():
            raise SystemExit(f"Run not found: {folder}")
        return folder
    runs = sorted(f for f in base_dir.glob("*") if f.is_dir()) if base_dir.exists() else []
    if not runs:
        raise SystemExit(f"No runs in {base_dir}; run 05_validate_pairs.py first")
    return runs[-1]


def save_json(data: object, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def main(run: str | None) -> None:
    input_dir = find_run(INPUT_DIR, run)
    pairs = json.loads((input_dir / "validated_pairs.json").read_text(encoding="utf-8"))
    log.info(f"Loaded {len(pairs)} validated pairs from {input_dir}")

    portfolios, summary = build_portfolios(pairs)
    failing = [p["pair_id"] for p in portfolios if not passes_hedge_checks(p)]
    if failing:
        log.warning(f"{len(failing)} portfolio(s) have a number where both legs lose")

    output_dir = OUTPUT_DIR / input_dir.name
    save_json(portfolios, output_dir / "portfolios.json")
    save_json(
        {
            "run_timestamp": input_dir.name,
            "input": str(input_dir / "validated_pairs.json"),
            "statistics": summary,
            "failing_hedge_checks": failing,
            "configuration": {
                "max_cost": MAX_COST,
                "tier_thresholds": tier_threshold_descriptions(),
            },
        },
        output_dir / "summary.json",
    )

    log.info(f"Built {len(portfolios)} portfolios from {len(pairs)} pairs")
    for name, data in summary["by_tier"].items():
        log.info(f"  {name}: {data['count']} (avg net return {data['avg_net_return']:.1%})")
    for i, p in enumerate(portfolios[:3], 1):
        log.info(
            f"  #{i} [{p['tier_label']}] net return {p['net_return']:.1%}, "
            f"cost ${p['total_cost']:.2f}, expected profit ${p['expected_profit']:.4f}\n"
            f"      target {p['target_position']}: {p['target_question'][:60]}\n"
            f"      cover  {p['cover_position']}: {p['cover_question'][:60]}"
        )
    log.info(f"Output: {output_dir}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Build portfolios from validated pairs")
    parser.add_argument("--run", help="Run timestamp to read (default: latest)")
    main(parser.parse_args().run)
