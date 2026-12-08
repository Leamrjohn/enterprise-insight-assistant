"""Reciprocal Rank Fusion (RRF) shared by document RAG and archival memory search."""

from __future__ import annotations

from collections.abc import Callable, Hashable, Sequence
from dataclasses import dataclass
from typing import Generic, TypeVar

T = TypeVar("T")
K = TypeVar("K", bound=Hashable)


@dataclass(frozen=True)
class FusedItem(Generic[T]):
    """One deduplicated candidate fused across one or more ranked routes."""

    item: T
    rrf_score: float
    labels: tuple[str, ...]
    best_score: float


def fuse_rrf(
    routes: Sequence[tuple[str, Sequence[T]]],
    *,
    key_fn: Callable[[T], K],
    score_fn: Callable[[T], float] = lambda _item: 0.0,
    rrf_k: int = 60,
) -> list[FusedItem[T]]:
    """Combine ranked candidate lists by reciprocal rank position.

    Rank position decides, so routes on different score scales (e.g. pgvector
    cosine similarity and PostgreSQL ts_rank) can be fused without normalizing
    raw scores. Within a single route a duplicate key only counts at its best
    (earliest) rank.
    """
    if rrf_k <= 0:
        raise ValueError("rrf_k must be greater than 0")
    fused: dict[K, dict] = {}
    for label, rows in routes:
        seen_in_route: set[K] = set()
        for rank, row in enumerate(rows, start=1):
            key = key_fn(row)
            if key in seen_in_route:
                continue
            seen_in_route.add(key)
            score = float(score_fn(row))
            entry = fused.get(key)
            if entry is None:
                fused[key] = {
                    "item": row,
                    "labels": [label],
                    "rrf": 1.0 / (rrf_k + rank),
                    "best_score": score,
                }
            else:
                entry["rrf"] += 1.0 / (rrf_k + rank)
                entry["labels"].append(label)
                if score > entry["best_score"]:
                    entry["item"] = row
                    entry["best_score"] = score
    ranked = sorted(
        fused.values(),
        key=lambda entry: (entry["rrf"], entry["best_score"]),
        reverse=True,
    )
    return [
        FusedItem(
            item=entry["item"],
            rrf_score=entry["rrf"],
            labels=tuple(entry["labels"]),
            best_score=entry["best_score"],
        )
        for entry in ranked
    ]
