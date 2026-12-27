"""Planner Agent —— 调用 LLM 生成受校验的工作流决策。"""

import logging

from app.core.exceptions import (
    PermanentModelError,
    RetryableModelError,
    StructuredOutputError,
)
from app.db.errors import is_transient_database_error
from app.modules.analysis.agent_protocol import Agent, AgentInput, AgentOutput
from app.modules.analysis.planner.planner_decision import PartialDecision
from app.modules.analysis.planner.planning import PlanningService
from app.modules.analysis.tool_protocol import Tool
from app.modules.runtime.context.engine import ContextBudgetExceeded
from app.modules.runtime.model_governance import ModelBudgetExceeded
from celery.exceptions import SoftTimeLimitExceeded
from pydantic import ValidationError

logger = logging.getLogger(__name__)


def _invalid_fields(error: StructuredOutputError) -> list[str]:
    """Where and why the model's last output broke the contract, never its values."""
    cause = error.__cause__
    if not isinstance(cause, ValidationError):
        return []
    return [
        f"{'.'.join(map(str, item['loc'])) or 'decision'}: {item['msg']}"[:200]
        for item in cause.errors(include_input=False, include_context=False)[:10]
    ]


def planning_kwargs(input: AgentInput) -> dict:
    """What a planning call reads from the node's context, besides the question."""
    kwargs = {"conversation_context": input.context.get("conversation_context")}
    if input.context.get("feedback") is not None:
        kwargs["feedback"] = input.context["feedback"]
    if input.context.get("retry_context") is not None:
        kwargs["retry_context"] = input.context["retry_context"]
    if input.context.get("planner_memory"):
        kwargs["planner_memory"] = input.context["planner_memory"]
    if input.context.get("core_memory"):
        kwargs["core_memory"] = input.context["core_memory"]
    if input.context.get("attachment_context"):
        kwargs["attachment_context"] = input.context["attachment_context"]
    if input.context.get("history_summary"):
        kwargs["history_summary"] = input.context["history_summary"]
    if input.context.get("capabilities"):
        kwargs["capabilities"] = input.context["capabilities"]
    if input.context.get("entity_grounding") is not None:
        kwargs["entity_grounding"] = input.context["entity_grounding"]
    return kwargs


class PlannerAgent(Agent):
    """调用 LLM 生成工作流决策，但不生成最终业务结论。"""

    def __init__(self, planning_service: PlanningService | None = None) -> None:
        self._planning_service = planning_service

    @property
    def name(self) -> str:
        return "planner"

    @property
    def description(self) -> str:
        return "调用 LLM 分析用户问题并决定工作流动作和业务 Agent 路由"

    @property
    def allowed_tools(self) -> list[Tool]:
        return []  # Gateway 是模型适配层，不是业务 Tool

    def run(self, input: AgentInput) -> AgentOutput:
        if self._planning_service is None:
            self._planning_service = PlanningService()

        try:
            decision = self._planning_service.decide(
                input.question, **planning_kwargs(input)
            )
        except ModelBudgetExceeded:
            raise
        except ContextBudgetExceeded as error:
            # W1-1: the same input never fits, so a failure and not a question back.
            logger.warning(
                "Planner context does not fit",
                extra={
                    "context_policy": error.build.manifest.policy,
                    "context_tokens": error.build.tokens,
                },
            )
            return AgentOutput(
                success=False,
                attempts={"model_attempts": self._planning_service.model_attempts},
                error=f"无法生成 Planner 决策: {error}",
                error_code="planner_context_budget_exceeded",
            )
        except RetryableModelError as error:
            logger.warning("Planner model retryable failure exhausted")
            return AgentOutput(
                success=False,
                attempts={"model_attempts": self._planning_service.model_attempts},
                error=f"无法生成 Planner 决策: {error}",
                error_code="planner_model_retryable_error",
                retryable=True,
            )
        except PermanentModelError as error:
            logger.error("Planner model permanent failure")
            return AgentOutput(
                success=False,
                attempts={"model_attempts": self._planning_service.model_attempts},
                error=f"无法生成 Planner 决策: {error}",
                error_code="planner_model_permanent_error",
            )
        except StructuredOutputError as error:
            invalid_fields = _invalid_fields(error)
            logger.error(
                "Planner structured-output validation failure",
                extra={"invalid_fields": invalid_fields},
            )
            return AgentOutput(
                success=False,
                attempts={
                    "model_attempts": self._planning_service.model_attempts,
                    **({"invalid_fields": invalid_fields} if invalid_fields else {}),
                },
                error=f"无法生成 Planner 决策: {error}",
                error_code="planner_invalid_output",
            )
        except SoftTimeLimitExceeded:
            raise  # N-7: the task deadline ends the task; never a tool/plan failure
        except Exception as error:
            # A platform-database outage is infrastructure, not a planning result:
            # let the Worker roll back and apply its retry classification.
            if is_transient_database_error(error):
                raise
            logger.exception("Planner failed with an unexpected gateway error")
            return AgentOutput(
                success=False,
                attempts={"model_attempts": self._planning_service.model_attempts},
                error="Planner 服务发生未分类错误",
                error_code="planner_unexpected_error",
            )

        unclear = decision.unclear if isinstance(decision, PartialDecision) else None
        return AgentOutput(
            success=True,
            plan=decision.model_dump(),
            points=[point.model_dump() for point in decision.points],
            unclear=unclear.model_dump() if unclear else None,
            attempts={"model_attempts": self._planning_service.model_attempts},
        )
