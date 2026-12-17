"""Ranking metrics for the evals."""
from __future__ import annotations

import random


def hit_at(ranked: list[str], truth: set[str], k: int) -> float:
    """1 if any true item is in the top k."""
    return float(any(x in truth for x in ranked[:k]))


def recall_at(ranked: list[str], truth: set[str], k: int) -> float:
    """Share of the true items that are in the top k."""
    return len(truth & set(ranked[:k])) / len(truth)


def reciprocal_rank(ranked: list[str], truth: set[str]) -> float:
    return next((1.0 / i for i, x in enumerate(ranked, 1) if x in truth), 0.0)


def mean(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def bootstrap_ci(xs: list[float], n: int = 2000, seed: int = 0) -> tuple[float, float]:
    """95% bootstrap interval of the mean."""
    if not xs:
        return 0.0, 0.0
    rng = random.Random(seed)
    means = sorted(mean(rng.choices(xs, k=len(xs))) for _ in range(n))
    return means[int(0.025 * n)], means[int(0.975 * n) - 1]


def rrf(*rankings: list[str], k: int = 60) -> list[str]:
    score: dict[str, float] = {}
    for ranking in rankings:
        for i, x in enumerate(ranking, 1):
            score[x] = score.get(x, 0.0) + 1.0 / (k + i)
    return sorted(score, key=lambda x: (-score[x], x))
