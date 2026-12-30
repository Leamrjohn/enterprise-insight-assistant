"""Model-chosen tools inside Data and Knowledge, and the tool loop limits."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, field_validator

from app.core.config.base import ConfigDomain, require_non_negative, require_positive


class ToolConfig(ConfigDomain):
    # T9: dispatch always picks a layer; this only lets the model_chosen layer run.
    # "off" records it and runs fixed; "allowlist" / "all" run it.
    model_tool_mode: Literal["off", "allowlist", "all"] = "off"
    model_tool_company_ids: list[int] = Field(default_factory=list)
    # P2a: unified cross-source action-observation loop replacing static 3-way routing.
    # "off" keeps the legacy planner->data/knowledge graph untouched; "allowlist"
    # matches only the server-authenticated company_id on the task.
    action_loop_mode: Literal["off", "allowlist", "all"] = "off"
    action_loop_company_ids: list[int] = Field(default_factory=list)
    action_loop_max_rounds: int = 6
    action_loop_max_tool_calls: int = 10
    action_loop_max_repairs: int = 3
    action_loop_max_total_tokens: int = 16000
    action_loop_max_seconds: float = 90.0
    # M2b: run tools registered with transport "mcp" on the agent-tools service.
    # Off runs them in the worker; on, an outage fails the call, never falls back.
    tool_service_enabled: bool = True
    # A4: differentiated per-category tool timeouts and shared breaker policy.
    # None inherits InfraConfig.tool_server_timeout_seconds as the default base timeout.
    tool_fast_timeout_seconds: float | None = None
    tool_slow_timeout_seconds: float = 12.0
    tool_write_timeout_seconds: float | None = None
    tool_breaker_failure_threshold: int = 5
    tool_breaker_window_seconds: int = 60
    tool_breaker_cooldown_seconds: int = 30
    # runtime/tool_loop.py LoopLimits; Knowledge uses its own rounds and calls.
    tool_loop_max_rounds: int = 6
    tool_loop_max_tool_calls: int = 8
    tool_loop_max_repairs: int = 2
    tool_loop_max_seconds: float = 90.0
    tool_loop_model_retries: int = 1
    tool_loop_backoff_seconds: float = 1.0
    knowledge_tool_loop_max_rounds: int = 4
    knowledge_tool_loop_max_tool_calls: int = 5
    # T8: a tool result over this many tokens reaches the model as a handle.
    tool_loop_result_max_tokens: int = 2000

    @field_validator(
        "action_loop_max_rounds",
        "action_loop_max_tool_calls",
        "action_loop_max_total_tokens",
        "tool_loop_max_rounds",
        "tool_loop_max_tool_calls",
        "tool_loop_result_max_tokens",
        "knowledge_tool_loop_max_rounds",
        "knowledge_tool_loop_max_tool_calls",
        "tool_breaker_failure_threshold",
        "tool_breaker_window_seconds",
        "tool_breaker_cooldown_seconds",
    )
    @classmethod
    def tool_validate_positive_int(cls, value: int) -> int:
        return require_positive(value)

    @field_validator(
        "action_loop_max_repairs",
        "tool_loop_max_repairs",
        "tool_loop_model_retries",
    )
    @classmethod
    def tool_validate_non_negative_int(cls, value: int) -> int:
        return require_non_negative(value)

    @field_validator(
        "action_loop_max_seconds",
        "tool_loop_max_seconds",
        "tool_loop_backoff_seconds",
    )
    @classmethod
    def tool_validate_seconds(cls, value: float) -> float:
        if value < 0:
            raise ValueError("Seconds must not be negative")
        return value

    @field_validator(
        "tool_fast_timeout_seconds",
        "tool_write_timeout_seconds",
        mode="before",
    )
    @classmethod
    def tool_empty_optional_timeout(cls, value: object) -> object:
        if value == "":
            return None
        return value

    @field_validator(
        "tool_fast_timeout_seconds",
        "tool_slow_timeout_seconds",
        "tool_write_timeout_seconds",
    )
    @classmethod
    def tool_validate_positive_timeout(cls, value: float | None) -> float | None:
        if value is not None and value <= 0:
            raise ValueError("Tool timeout seconds must be positive")
        return value
