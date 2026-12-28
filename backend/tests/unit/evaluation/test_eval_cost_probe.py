"""Offline unit tests for Batch A1c $1 cost probe & pre-case ledger fuse."""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[4]
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))

from scripts.evaluation.eval_cost_probe import (
    AnchorValidationError,
    PricingConfigurationError,
    check_pre_case_budget,
    load_anchor_manifest,
    query_company_ledger_summary,
    select_anchor_cases,
    summarize_ledger_records,
    validate_pricing_readiness,
)
from scripts.evaluation.run_scoreboard import group_of


@dataclass
class FakeCallRecord:
    id: int
    task_id: int
    company_id: int
    billing_status: str
    charge_kind: str = "provider_model"
    cost: Decimal | None = None
    reserved_cost: Decimal | None = None
    prompt_tokens: int = 100
    completion_tokens: int = 50
    provider: str = "deepseek"
    model_name: str = "deepseek-v4-flash"
    node_name: str = "action_loop"
    execution_attempt_id: int | None = 1
    duration_ms: int = 200
    resource_usage: dict[str, Any] = field(default_factory=dict)


class FakeQuery:
    def __init__(self, db: FakeLedgerDB, mode: str) -> None:
        self._db = db
        self._mode = mode

    def select_from(self, *args: Any) -> FakeQuery:
        return self

    def join(self, *args: Any, **kwargs: Any) -> FakeQuery:
        return self

    def filter(self, *args: Any, **kwargs: Any) -> FakeQuery:
        return self

    def order_by(self, *args: Any) -> FakeQuery:
        return self

    def scalar(self) -> Any:
        rows = self._db.current_records()
        if self._mode == "count_reserved":
            return sum(1 for r in rows if r.billing_status == "reserved")
        if self._mode == "effective_cost":
            total = Decimal(0)
            for r in rows:
                if r.billing_status == "settled":
                    total += r.cost or Decimal(0)
                elif r.billing_status in ("reserved", "unknown"):
                    total += r.reserved_cost or Decimal(0)
            return total
        raise AssertionError(f"unexpected scalar query mode: {self._mode}")

    def all(self) -> list[FakeCallRecord]:
        return list(self._db.current_records())


class FakeLedgerDB:
    """In-memory DB double supporting staged updates across polling ticks."""

    def __init__(
        self,
        *,
        company_id: int = 101,
        records: list[FakeCallRecord] | None = None,
        on_poll: Any = None,
    ) -> None:
        self.company_id = company_id
        self.records: list[FakeCallRecord] = list(records or [])
        self._on_poll = on_poll
        self.poll_count = 0

    def current_records(self) -> list[FakeCallRecord]:
        return [r for r in self.records if r.company_id == self.company_id]

    def query(self, *entities: Any) -> FakeQuery:
        self.poll_count += 1
        if self._on_poll is not None:
            self._on_poll(self)
        text_repr = " ".join(str(e) for e in entities)
        if "count(" in text_repr:
            return FakeQuery(self, "count_reserved")
        if "ModelCallRecord" in text_repr and "coalesce" not in text_repr:
            return FakeQuery(self, "records")
        return FakeQuery(self, "effective_cost")


class FakeSettings:
    def __init__(self, **overrides: Any) -> None:
        self.llm_provider = "deepseek"
        self.llm_model = "deepseek-v4-flash"
        self.minimax_model = "MiniMax-M3.1-Flash"
        self.litellm_model_group = "analysis-default"
        self.llm_fallback_provider = "none"
        self.openai_api_key = None
        self.deepseek_api_key = "test-key"
        self.minimax_api_key = None
        self.llm_small_model = ""
        self.llm_check_model = ""
        self.llm_max_output_tokens = 1024
        self.analysis_task_model_max_calls = 10
        self.analysis_task_model_max_calls_per_node = 4
        self.analysis_task_model_max_repairs = 2
        self.analysis_task_model_max_total_tokens = 20000
        self.analysis_task_model_max_cost = Decimal("0.15")
        self.model_price_table_version = "deepseek-minimax-2026-12-07"
        self.model_price_table = [
            {
                "price_id": "deepseek-v4-flash-std",
                "provider": "deepseek",
                "model_name": "deepseek-v4-flash",
                "parameters": {},
                "prompt_per_1k": "0.0003",
                "completion_per_1k": "0.0012",
            }
        ]
        for k, v in overrides.items():
            setattr(self, k, v)

    def tier_models(self) -> dict[str, str]:
        tiers = {"small": self.llm_small_model, "check": self.llm_check_model}
        return {k: v for k, v in tiers.items() if v}


def test_drift_anchor_v1_validates_against_business_gold_v15() -> None:
    fixtures = ROOT / "backend/tests/fixtures/evaluation_scoreboard"
    manifest = load_anchor_manifest(fixtures / "drift_anchor_v1.json")
    dataset = json.loads((fixtures / "business_gold_v15.json").read_bytes())
    selected = select_anchor_cases(dataset, manifest)

    assert len(selected) == 20
    assert len({c["case_id"] for c in selected}) == 20
    assert all(c["split"] == "development" for c in selected)
    groups = {group_of(c) for c in selected}
    assert groups == {
        "data_only",
        "knowledge_only",
        "pending_judge",
        "hybrid",
        "clarification",
        "out_of_scope",
        "unauthorized",
        "multi_turn",
    }


def test_select_anchor_cases_rejects_heldout_and_wrong_count() -> None:
    fixtures = ROOT / "backend/tests/fixtures/evaluation_scoreboard"
    manifest = load_anchor_manifest(fixtures / "drift_anchor_v1.json")
    dataset = json.loads((fixtures / "business_gold_v15.json").read_bytes())

    heldout_case = next(c for c in dataset["cases"] if c["split"] == "heldout")
    bad_manifest = dict(manifest)
    bad_manifest["case_ids"] = [*manifest["case_ids"][:-1], heldout_case["case_id"]]
    with pytest.raises(AnchorValidationError, match="development"):
        select_anchor_cases(dataset, bad_manifest)

    short_manifest = dict(manifest)
    short_manifest["case_ids"] = manifest["case_ids"][:19]
    with pytest.raises(AnchorValidationError):
        select_anchor_cases({"cases": []}, short_manifest)


def test_pre_case_budget_stops_when_0_86_spent() -> None:
    """Boundary 1: $0.86 spent + $0.15 per_task_cap = $1.01 > $1.00 -> refuse next case."""
    db = FakeLedgerDB(
        company_id=42,
        records=[
            FakeCallRecord(
                id=1,
                task_id=10,
                company_id=42,
                billing_status="settled",
                cost=Decimal("0.86"),
            ),
            # Other tenant spend must never pollute company 42's ledger.
            FakeCallRecord(
                id=2,
                task_id=11,
                company_id=999,
                billing_status="settled",
                cost=Decimal("5.00"),
            ),
        ],
    )
    decision = check_pre_case_budget(
        db,
        company_id=42,
        per_task_cap=Decimal("0.15"),
        total_budget_cap=Decimal("1.00"),
        settle_wait_seconds=1.0,
    )
    assert decision.allowed is False
    assert decision.reason == "budget_cap_reached"
    assert decision.effective_spent == Decimal("0.86")
    assert decision.projected_spent == Decimal("1.01")

    # Exactly $0.85 + $0.15 = $1.00 stays allowed.
    db.records[0].cost = Decimal("0.85")
    ok_decision = check_pre_case_budget(
        db,
        company_id=42,
        per_task_cap=Decimal("0.15"),
        total_budget_cap=Decimal("1.00"),
        settle_wait_seconds=1.0,
    )
    assert ok_decision.allowed is True
    assert ok_decision.reason is None


def test_pre_case_budget_timeout_with_reserved_stops_and_counts_reserved() -> None:
    """Boundary 2: timeout leaves reserved call -> wait expires, count reserved_cost, stop."""
    now = [0.0]

    def fake_clock() -> float:
        return now[0]

    def fake_sleep(seconds: float) -> None:
        now[0] += seconds

    db = FakeLedgerDB(
        company_id=42,
        records=[
            FakeCallRecord(
                id=1,
                task_id=10,
                company_id=42,
                billing_status="settled",
                cost=Decimal("0.20"),
            ),
            FakeCallRecord(
                id=2,
                task_id=10,
                company_id=42,
                billing_status="reserved",
                cost=None,
                reserved_cost=Decimal("0.04"),
            ),
        ],
    )
    decision = check_pre_case_budget(
        db,
        company_id=42,
        per_task_cap=Decimal("0.15"),
        total_budget_cap=Decimal("1.00"),
        settle_wait_seconds=3.0,
        poll_interval_seconds=1.0,
        sleeper=fake_sleep,
        clock=fake_clock,
    )
    assert decision.allowed is False
    assert decision.reason == "unsettled_reserved_calls_remain"
    assert decision.effective_spent == Decimal("0.24")
    assert decision.reserved_calls == 1
    assert now[0] >= 3.0


def test_post_publication_cost_captured_by_next_gate_and_wrapup() -> None:
    """Boundary 3: task published at $0.02, then async summary/check adds $0.86 -> blocked."""
    db = FakeLedgerDB(
        company_id=42,
        records=[
            FakeCallRecord(
                id=1,
                task_id=10,
                company_id=42,
                billing_status="settled",
                cost=Decimal("0.02"),
                prompt_tokens=200,
                completion_tokens=80,
                resource_usage={
                    "served_model": "deepseek-chat",
                    "prompt_cache_hit_tokens": 64,
                },
            )
        ],
    )
    # Gate before case 2 sees $0.02 initially, wait: simulate async post-publication call
    # inserted right after STOP_POLLING while reserved settles before case 2.
    db.records.append(
        FakeCallRecord(
            id=2,
            task_id=10,
            company_id=42,
            node_name="summary",
            billing_status="settled",
            cost=Decimal("0.86"),
            prompt_tokens=1000,
            completion_tokens=200,
            resource_usage={
                "served_model": "deepseek-chat",
                "prompt_cache_hit_tokens": 100,
            },
        )
    )
    gate = check_pre_case_budget(
        db,
        company_id=42,
        per_task_cap=Decimal("0.15"),
        total_budget_cap=Decimal("1.00"),
        settle_wait_seconds=1.0,
    )
    assert gate.allowed is False
    assert gate.reason == "budget_cap_reached"
    assert gate.effective_spent == Decimal("0.88")

    wrapup = query_company_ledger_summary(
        db, company_id=42, executed_cases=1, paid_cases=1
    )
    assert wrapup.effective_cost == Decimal("0.88")
    assert wrapup.settled_cost == Decimal("0.88")
    assert wrapup.total_prompt_tokens == 1200
    assert wrapup.total_completion_tokens == 280
    assert wrapup.prompt_cache_hit_status == "known"
    assert wrapup.total_prompt_cache_hit_tokens == 164


def test_validate_pricing_readiness_rejects_missing_price() -> None:
    """Boundary 4: unconfigured/missing/mismatched pricing refuses startup."""
    with pytest.raises(PricingConfigurationError, match="unconfigured"):
        validate_pricing_readiness(
            FakeSettings(model_price_table_version="unconfigured")
        )

    with pytest.raises(PricingConfigurationError, match="empty"):
        validate_pricing_readiness(FakeSettings(model_price_table=[]))

    with pytest.raises(PricingConfigurationError, match="minimax"):
        validate_pricing_readiness(
            FakeSettings(llm_provider="minimax", minimax_model="MiniMax-M3.1-Flash")
        )

    with pytest.raises(PricingConfigurationError, match="tier check"):
        validate_pricing_readiness(
            FakeSettings(llm_check_model="deepseek:deepseek-reasoner")
        )

    with pytest.raises(PricingConfigurationError, match="local"):
        validate_pricing_readiness(
            FakeSettings(llm_provider="local"), allow_local=False
        )

    ok_info = validate_pricing_readiness(FakeSettings())
    assert ok_info["provider"] == "deepseek"
    assert ok_info["per_task_cap"] == "0.15"


def test_ledger_summary_marks_missing_cache_hit_tokens_as_unknown() -> None:
    records = [
        FakeCallRecord(
            id=1,
            task_id=10,
            company_id=42,
            billing_status="settled",
            cost=Decimal("0.01"),
            prompt_tokens=300,
            completion_tokens=100,
            resource_usage={
                "served_model": "deepseek-chat",
                "prompt_cache_hit_tokens": 50,
            },
        ),
        FakeCallRecord(
            id=2,
            task_id=11,
            company_id=42,
            billing_status="settled",
            cost=Decimal("0.02"),
            prompt_tokens=500,
            completion_tokens=150,
            resource_usage={"served_model": "deepseek-chat"},
        ),
        FakeCallRecord(
            id=3,
            task_id=11,
            company_id=42,
            charge_kind="local_resource",
            billing_status="settled",
            cost=Decimal(0),
            prompt_tokens=0,
            completion_tokens=0,
            resource_usage={},
        ),
    ]
    summary = summarize_ledger_records(
        records, company_id=42, executed_cases=2, paid_cases=2
    )
    assert summary.paid_calls == 2
    assert summary.local_or_simulation_calls == 1
    assert summary.avg_prompt_tokens_per_case == 400.0
    assert summary.avg_completion_tokens_per_case == 125.0
    assert summary.prompt_cache_hit_status == "unknown"
    assert summary.total_prompt_cache_hit_tokens is None
    assert summary.avg_prompt_cache_hit_tokens_per_case is None
    assert summary.cache_hit_known_calls == 1
    assert summary.cache_hit_missing_calls == 1
    assert summary.known_calls_prompt_cache_hit_tokens == 50
