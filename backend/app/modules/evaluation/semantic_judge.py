"""Calibrated LLM semantic judge for pending_semantic_judge evaluation cases (P0).

A semantic judge never replaces deterministic hard gates (numeric consistency,
citation scope, security boundaries). Its verdicts may count toward scoreboard
pass rates only after human calibration reaches at least ``0.85`` agreement.
"""

from __future__ import annotations

import json
from typing import Literal

from app.core.gateway.base import ModelGateway
from pydantic import BaseModel, ConfigDict, Field

CALIBRATION_MIN_AGREEMENT = 0.85

_JUDGE_SYSTEM_PROMPT = (
    "你是企业经营分析评测裁判。仅依据提供的题目、系统回答、必须覆盖的要点和"
    "禁止出现的错误断言，判断系统回答是否合格。"
    "不要自行补充外部知识；只输出 JSON："
    '{"passed": true/false, "confidence": "high"|"medium"|"low", "reason": "..."}'
)


class SemanticJudgeVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    passed: bool
    confidence: Literal["high", "medium", "low"]
    reason: str = Field(min_length=1, max_length=500)


class CalibrationItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(min_length=1)
    human_passed: bool
    judge_passed: bool


class CalibrationReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    total: int = Field(ge=0)
    agreed: int = Field(ge=0)
    agreement_rate: float = Field(ge=0.0, le=1.0)
    min_required_rate: float = Field(default=CALIBRATION_MIN_AGREEMENT, ge=0.0, le=1.0)
    calibrated: bool


def evaluate_judge_calibration(
    items: list[CalibrationItem],
    *,
    min_agreement: float = CALIBRATION_MIN_AGREEMENT,
) -> CalibrationReport:
    """Require >=85% agreement with human labels before semantic verdicts count."""
    total = len(items)
    if total == 0:
        return CalibrationReport(
            total=0,
            agreed=0,
            agreement_rate=0.0,
            min_required_rate=min_agreement,
            calibrated=False,
        )
    agreed = sum(item.human_passed == item.judge_passed for item in items)
    rate = round(agreed / total, 4)
    return CalibrationReport(
        total=total,
        agreed=agreed,
        agreement_rate=rate,
        min_required_rate=min_agreement,
        calibrated=rate >= min_agreement,
    )


def can_count_semantic_judge_scores(report: CalibrationReport | None) -> bool:
    return bool(report is not None and report.calibrated)


def judge_pending_case(
    gateway: ModelGateway,
    *,
    question: str,
    answer_text: str,
    reference_criteria: list[str],
    forbidden_claims: list[str] | None = None,
) -> SemanticJudgeVerdict:
    payload = {
        "question": question,
        "answer_text": answer_text,
        "reference_criteria": reference_criteria,
        "forbidden_claims": forbidden_claims or [],
    }
    raw = gateway.chat(
        json.dumps(payload, ensure_ascii=False),
        system_prompt=_JUDGE_SYSTEM_PROMPT,
        json_mode=True,
    )
    return SemanticJudgeVerdict.model_validate_json(raw)
