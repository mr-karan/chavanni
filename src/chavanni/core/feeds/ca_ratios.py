"""Clean corporate-action ratio matchers shared by BSE price inference and Reconcile hints."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

ZERO = Decimal("0")
ONE = Decimal("1")

# Same-ISIN price ratios strictly outside NSE/BSE ±20% daily circuit limits so ordinary market
# moves never trigger an inferred split or bonus.
PRICE_INFERENCE_RATIOS: tuple[tuple[int, int], ...] = (
    # Forward splits / bonuses (multiplier >= 1.5x, i.e. >= 33.3% overnight price drop)
    (3, 2),
    (2, 1),
    (5, 2),
    (3, 1),
    (4, 1),
    (5, 1),
    (10, 1),
    (20, 1),
    # Reverse consolidations (multiplier <= 0.5x, i.e. >= 100% overnight price jump)
    (1, 2),
    (1, 5),
    (1, 10),
)

# Additional smaller ratios allowed ONLY when corroborated by a new ISIN on the same BSE scrip.
# Tighter tolerance (3%) keeps 5:4 (1.25x) and 4:3 (1.333x) strictly disjoint.
CORROBORATED_SMALL_RATIOS: tuple[tuple[int, int], ...] = (
    (5, 4),
    (4, 3),
)

PRICE_INFERENCE_TOLERANCE = Decimal("0.06")
CORROBORATED_SMALL_TOLERANCE = Decimal("0.03")
MIN_PREV_CLOSE = Decimal("1.00")
MIN_CLOSE_PRICE = Decimal("0.50")

# Reconcile unit-mismatch ratios (units have no market volatility, so 0.5% tolerance is tight).
UNIT_HINT_RATIOS: tuple[tuple[int, int], ...] = (
    (11, 10),
    (6, 5),
    (5, 4),
    (4, 3),
    (3, 2),
    (2, 1),
    (5, 2),
    (3, 1),
    (4, 1),
    (5, 1),
    (10, 1),
    (20, 1),
    # Reciprocals (consolidation or reverse mismatch)
    (1, 2),
    (1, 3),
    (1, 4),
    (1, 5),
    (1, 10),
    (2, 3),
    (2, 5),
    (3, 4),
    (4, 5),
)
UNIT_HINT_TOLERANCE = Decimal("0.005")


@dataclass(frozen=True, slots=True)
class CleanRatioMatch:
    num: int
    den: int
    multiplier: Decimal
    label: str
    relative_error: Decimal

    @property
    def is_forward(self) -> bool:
        return self.num > self.den

    @property
    def bonus_ratio(self) -> tuple[int, int] | None:
        """Equivalent bonus ratio (new:held) when multiplier > 1, else None."""
        if self.num <= self.den:
            return None
        return (self.num - self.den, self.den)


def _format_multiplier(num: int, den: int) -> str:
    if den == 1:
        return f"{num}×"
    if num == 1:
        return f"1/{den}×"
    return f"{num}/{den}×"


def match_price_ratio(
    prev_close: Decimal | None,
    close_price: Decimal | None,
    *,
    corroborated_new_isin: bool = False,
) -> CleanRatioMatch | None:
    """Match an overnight `prev_close / close_price` jump to a clean corporate-action ratio.

    Returns `None` if prices are below floor, outside tolerance, or ambiguous between two ratios.
    """
    if prev_close is None or close_price is None:
        return None
    if prev_close < MIN_PREV_CLOSE or close_price < MIN_CLOSE_PRICE:
        return None
    observed = prev_close / close_price
    if observed <= ZERO:
        return None

    candidates: list[tuple[int, int, Decimal]] = [
        (n, d, PRICE_INFERENCE_TOLERANCE) for n, d in PRICE_INFERENCE_RATIOS
    ]
    if corroborated_new_isin:
        candidates.extend(
            (n, d, CORROBORATED_SMALL_TOLERANCE) for n, d in CORROBORATED_SMALL_RATIOS
        )

    matches: list[CleanRatioMatch] = []
    for num, den, tol in candidates:
        mult = Decimal(num) / Decimal(den)
        rel_err = abs(observed - mult) / mult
        if rel_err <= tol:
            matches.append(
                CleanRatioMatch(
                    num=num,
                    den=den,
                    multiplier=mult,
                    label=f"{num}:{den}",
                    relative_error=rel_err,
                )
            )
    if len(matches) != 1:
        return None
    return matches[0]


def match_clean_unit_ratio(
    reported_units: Decimal,
    computed_units: Decimal,
) -> CleanRatioMatch | None:
    """Match `reported_units / computed_units` against clean corporate-action unit ratios (0.5%)."""
    if reported_units <= ZERO or computed_units <= ZERO:
        return None
    observed = reported_units / computed_units
    matches: list[CleanRatioMatch] = []
    for num, den in UNIT_HINT_RATIOS:
        mult = Decimal(num) / Decimal(den)
        rel_err = abs(observed - mult) / mult
        if rel_err <= UNIT_HINT_TOLERANCE:
            matches.append(
                CleanRatioMatch(
                    num=num,
                    den=den,
                    multiplier=mult,
                    label=f"{num}:{den}",
                    relative_error=rel_err,
                )
            )
    if not matches:
        return None
    matches.sort(key=lambda m: m.relative_error)
    return matches[0]


def _format_plain_decimal(val: Decimal) -> str:
    s = format(val, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def format_reconcile_ratio_hint(
    reported_units: Decimal,
    computed_units: Decimal,
    match: CleanRatioMatch,
) -> str:
    """Human-readable read-only Reconcile hint for a clean equity/ETF unit ratio mismatch."""
    rep_txt = _format_plain_decimal(reported_units)
    cmp_txt = _format_plain_decimal(computed_units)
    mult_txt = _format_multiplier(match.num, match.den)
    if match.is_forward:
        bonus = match.bonus_ratio
        if bonus is not None:
            b_num, b_den = bonus
            action_desc = f"a {match.num}:{match.den} split or {b_num}:{b_den} bonus"
        else:
            action_desc = f"a {match.num}:{match.den} split"
    else:
        action_desc = f"a {match.num}:{match.den} consolidation (reverse split)"
    return (
        f"Statement units are {mult_txt} ledger units ({rep_txt} vs {cmp_txt}) — "
        f"matches {action_desc}. Check Corporate Actions on this holding."
    )
