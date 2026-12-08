"""Long-term memory: Planner budget, expiry and purge of deleted items."""

from __future__ import annotations

from typing import Literal

from pydantic import field_validator

from app.core.config.base import ConfigDomain, require_positive


class MemoryConfig(ConfigDomain):
    memory_planner_max_tokens: int = 1024
    # P3-3: off = unchanged prompts; shadow = select and log only; enforce = inject.
    memory_core_blocks_mode: Literal["off", "shadow", "enforce"] = "off"
    # Archival retrieval visibility window (days), decoupled from soft-delete purge.
    memory_retrieval_visible_days: int = 365
    # Soft-deleted memories are purged after this many days.
    memory_soft_delete_retention_days: int = 90

    @field_validator(
        "memory_planner_max_tokens",
        "memory_retrieval_visible_days",
        "memory_soft_delete_retention_days",
    )
    @classmethod
    def memory_validate_positive_int(cls, value: int) -> int:
        return require_positive(value)
