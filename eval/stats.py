"""
eval/stats.py
-------------
Confidence intervals for evaluation metrics (docs/EVALUATION_PLAN.md EV-03, D-069).

Why case-level: pages and transactions inside one application are not independent (same
layout, same borrower, same scan quality). Treating 4,800 pages as 4,800 independent trials
would make intervals far too narrow. So we resample whole cases (cluster bootstrap) and
recompute the pooled ratio each time.

Exact arithmetic: ratios are `Fraction`s and results are `Decimal`s; lower bounds round down
and upper bounds round up, so an interval is never reported narrower than computed.
"""

import random
from collections.abc import Sequence
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from fractions import Fraction

Interval = tuple[Decimal, Decimal]

Z_95 = Decimal("1.959963984540054")
DEFAULT_RESAMPLES = 2000
DEFAULT_SEED = 20261207
_Q = Decimal("0.0001")


def _to_dec(value: Fraction, rounding: str) -> Decimal:
    return (Decimal(value.numerator) / Decimal(value.denominator)).quantize(_Q, rounding=rounding)


def wilson_interval(successes: int, n: int, z: Decimal = Z_95) -> Interval | None:
    """Wilson score interval for k successes in n independent trials (well-behaved at 0% and
    100%, unlike the normal approximation)."""
    if n <= 0:
        return None
    if not 0 <= successes <= n:
        raise ValueError("successes must be within [0, n]")
    n_d = Decimal(n)
    p = Decimal(successes) / n_d
    z2 = z * z
    denom = Decimal(1) + z2 / n_d
    centre = p + z2 / (2 * n_d)
    margin = z * ((p * (Decimal(1) - p) / n_d) + z2 / (4 * n_d * n_d)).sqrt()
    low = max(Decimal(0), (centre - margin) / denom)
    high = min(Decimal(1), (centre + margin) / denom)
    return low.quantize(_Q, rounding=ROUND_FLOOR), high.quantize(_Q, rounding=ROUND_CEILING)


def bootstrap_ratio_interval(
    per_case: Sequence[tuple[int, int]],
    *,
    resamples: int = DEFAULT_RESAMPLES,
    seed: int = DEFAULT_SEED,
) -> Interval | None:
    """
    95% percentile interval for a pooled ratio sum(num)/sum(den), resampling cases.

    `per_case` holds one (numerator, denominator) pair per case; cases with denominator 0 stay
    in the pool (they are part of the sampled population) but contribute nothing.

    If every resample gives the same ratio (typically 0% or 100%), a percentile interval has
    zero width, which overstates certainty. We then fall back to a Wilson interval that counts
    each contributing case as a single trial, a deliberately conservative choice.
    """
    cases = list(per_case)
    total_den = sum(d for _, d in cases)
    if total_den <= 0:
        return None
    n = len(cases)
    rng = random.Random(seed)
    stats: list[Fraction] = []
    for _ in range(resamples):
        num = den = 0
        for _ in range(n):
            a, b = cases[rng.randrange(n)]
            num += a
            den += b
        if den > 0:
            stats.append(Fraction(num, den))
    if not stats:
        return None
    stats.sort()
    lo_idx = len(stats) * 25 // 1000
    hi_idx = max(lo_idx, min(len(stats) - 1, len(stats) * 975 // 1000 - 1))
    low, high = stats[lo_idx], stats[hi_idx]
    if low == high:
        contributing = [(a, d) for a, d in cases if d > 0]
        point = Fraction(sum(a for a, _ in cases), total_den)
        k = round(point * len(contributing))
        return wilson_interval(int(k), len(contributing))
    return _to_dec(low, ROUND_FLOOR), _to_dec(high, ROUND_CEILING)
