"""Small statistics helpers: paired bootstrap and agreement between raters."""

from __future__ import annotations

import random
from collections.abc import Sequence


def paired_bootstrap(
    a: Sequence[float], b: Sequence[float], n: int = 5000, seed: int = 0
) -> tuple[float, float, float]:
    """(mean of b - a, 95% CI low, high) over paired per-question scores.

    With ~60 questions, differences of a few points are usually noise; a
    confidence interval that excludes 0 is the bar for calling a change real.
    """
    if len(a) != len(b) or not a:
        raise ValueError("need two non-empty sequences of equal length")
    diffs = [y - x for x, y in zip(a, b, strict=True)]
    observed = sum(diffs) / len(diffs)
    rng = random.Random(seed)
    means = sorted(sum(rng.choices(diffs, k=len(diffs))) / len(diffs) for _ in range(n))
    return observed, means[int(0.025 * n)], means[int(0.975 * n) - 1]


def accuracy(a: Sequence, b: Sequence) -> float:
    if len(a) != len(b) or not a:
        raise ValueError("need two non-empty sequences of equal length")
    return sum(x == y for x, y in zip(a, b, strict=True)) / len(a)


def cohens_kappa(a: Sequence, b: Sequence) -> float | None:
    """Chance-corrected agreement of two raters; None when it is undefined."""
    if len(a) != len(b) or not a:
        raise ValueError("need two non-empty sequences of equal length")
    observed = accuracy(a, b)
    labels = set(a) | set(b)
    expected = sum(
        (list(a).count(x) / len(a)) * (list(b).count(x) / len(b)) for x in labels
    )
    if expected == 1:
        return None
    return (observed - expected) / (1 - expected)
