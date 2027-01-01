"""Model provider, per-task model budget and node retry counts."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from typing_extensions import Self

from app.core.config.base import ConfigDomain, require_non_negative, require_positive

EXECUTION_LEASE_SECONDS = 120
# A provider call must leave at least half the execution lease for failure and recovery.
MAX_LLM_TIMEOUT_SECONDS = EXECUTION_LEASE_SECONDS // 2

# Which model a call goes to (W3-2): main decides results, small does chores,
# check judges what the main model claimed.
ModelTier = Literal["main", "small", "check"]
TIER_PROVIDERS = ("deepseek", "minimax", "litellm")


def _is_price(value: object) -> bool:
    try:
        price = Decimal(str(value))
    except InvalidOperation:
        return False
    return price.is_finite() and price >= 0


class ModelConfig(ConfigDomain):
    llm_provider: Literal["local", "openai", "deepseek", "minimax", "litellm"] = (
        "deepseek"
    )
    llm_model: str = "deepseek-flash"
    llm_fallback_provider: Literal["none", "minimax", "deepseek", "openai"] = "minimax"
    # "provider:model" of the small and check tiers; empty: the main model.
    llm_small_model: str = ""
    llm_check_model: str = ""
    openai_api_key: SecretStr | None = None
    llm_timeout_seconds: int = 30
    llm_temperature: float = 0.2
    llm_max_output_tokens: int = 1024
    analysis_task_model_max_calls: int = 10
    analysis_task_model_max_calls_per_node: int = 4
    analysis_task_model_max_repairs: int = 2
    analysis_task_model_max_total_tokens: int = 20000
    analysis_task_model_max_cost: Decimal = Decimal("0.15")
    company_monthly_model_max_cost: Decimal = Decimal("50.00")
    # W4-3: off, only the two caps above apply; on, also the platform's, a
    # company's own and its members' (companies and company_members columns).
    model_spend_layers_enabled: bool = False
    platform_monthly_model_max_cost: Decimal = Decimal("200.00")
    # W4-3 (#341): on, a task that spent its budget may wait for its user to add
    # up to MAX_BUDGET_EXTENSIONS more of the same size.
    task_budget_extension_enabled: bool = False
    # W4-3 (#341): on, such a segment over the member's monthly cap asks an admin
    # or owner instead of being refused.
    task_budget_approval_enabled: bool = False
    analysis_task_max_wall_seconds: int = 300
    analysis_task_max_attempts: int = 4
    # Model attempts per node before the task fails (planning.py, data_agent.py).
    planner_max_attempts: int = 2
    data_max_attempts: int = 2
    deepseek_api_key: SecretStr | None = None
    deepseek_base_url: str = "https://api.deepseek.com"
    minimax_api_key: SecretStr | None = None
    minimax_base_url: str = "https://api.minimaxi.com/v1"
    minimax_model: str = "MiniMax-M3.1-Flash"
    minimax_reasoning_effort: Literal["low", "medium", "high", "xhigh", "max"] = "low"
    litellm_base_url: str = "http://litellm:4000/v1"
    litellm_api_key: SecretStr | None = None
    litellm_model_group: str = "analysis-default"
    model_price_table_version: str = "unconfigured"
    model_price_table: list[dict[str, Any]] = Field(default_factory=list)

    @field_validator(
        "llm_timeout_seconds",
        "analysis_task_model_max_calls",
        "analysis_task_model_max_calls_per_node",
        "analysis_task_model_max_total_tokens",
        "analysis_task_max_wall_seconds",
        "analysis_task_max_attempts",
        "planner_max_attempts",
        "data_max_attempts",
    )
    @classmethod
    def model_validate_positive_int(cls, value: int) -> int:
        return require_positive(value)

    @field_validator("analysis_task_model_max_repairs")
    @classmethod
    def model_validate_non_negative_model_repairs(cls, value: int) -> int:
        return require_non_negative(value)

    @field_validator(
        "analysis_task_model_max_cost",
        "company_monthly_model_max_cost",
        "platform_monthly_model_max_cost",
    )
    @classmethod
    def model_validate_positive_model_cost(cls, value: Decimal) -> Decimal:
        if not value.is_finite() or value <= 0:
            raise ValueError("model max cost must be finite and positive")
        return value

    @field_validator("llm_timeout_seconds")
    @classmethod
    def model_validate_llm_timeout_against_execution_lease(cls, value: int) -> int:
        if value > MAX_LLM_TIMEOUT_SECONDS:
            raise ValueError(
                f"LLM timeout must not exceed {MAX_LLM_TIMEOUT_SECONDS} seconds"
            )
        return value

    def tier_models(self) -> dict[str, str]:
        """The tiers with a model of their own, as frozen into each new task."""
        tiers = {"small": self.llm_small_model, "check": self.llm_check_model}
        return {tier: target for tier, target in tiers.items() if target}

    @model_validator(mode="after")
    def model_validate_tier_models(self) -> Self:
        for tier, target in self.tier_models().items():
            name = f"LLM_{tier.upper()}_MODEL"
            provider, _, model = target.partition(":")
            if provider not in TIER_PROVIDERS or not model or model != model.strip():
                raise ValueError(
                    f"{name} must be provider:model, provider one of "
                    + ", ".join(TIER_PROVIDERS)
                )
            # The proxy's groups are priced by the model that really answered.
            if provider != "litellm" and not self._has_plain_price(provider, model):
                raise ValueError(
                    f"{name} needs an entry without parameters in MODEL_PRICE_TABLE; "
                    "an unpriced call escapes the cost limits"
                )
            if (
                tier == "check"
                and provider == self.llm_provider
                and (provider != "litellm" or model == self.litellm_model_group)
            ):
                raise ValueError(f"{name} must not be the main model's own")
        return self

    def unpriced_models(self) -> list[str]:
        """The main and the MiniMax fallback model ("provider:model") that
        MODEL_PRICE_TABLE does not price.  Their calls reserve and settle at 0, so no
        cost limit stops them.  Only warned about for now (①-17); refusing to start
        would stop a running setup whose .env names such a model."""
        targets = []
        if self.llm_provider not in ("local", "litellm"):
            targets.append((self.llm_provider, self.llm_model))
        if self.llm_fallback_provider == "minimax":
            targets.append(("minimax", self.minimax_model))
        return [
            f"{provider}:{model}"
            for provider, model in targets
            if not self._has_plain_price(provider, model)
        ]

    def _has_plain_price(self, provider: str, model: str) -> bool:
        return bool(self.model_price_table_version) and any(
            entry.get("provider") == provider
            and entry.get("model_name") == model
            and not entry.get("parameters")
            and isinstance(entry.get("price_id"), str)
            and bool(entry["price_id"])
            and _is_price(entry.get("prompt_per_1k"))
            and _is_price(entry.get("completion_per_1k"))
            for entry in self.model_price_table
        )
