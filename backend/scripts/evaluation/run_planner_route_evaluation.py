"""Component evaluation of Planner routing with a hard spend guard and replay.

record: real gateway behind BudgetGuardGateway, every response saved as a cassette.
replay: cassettes only; a missing recording fails instead of calling a model.
local:  the free simulator, for checking the harness itself.

Model governance does not meter calls outside a task scope, so this script
enforces its own call and estimated-cost ceilings before each call.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from decimal import Decimal
from pathlib import Path

from app.core.gateway.base import ModelGateway
from app.core.gateway.replay import RecordReplayGateway

BACKEND_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_ROOT = BACKEND_ROOT / "tests" / "fixtures" / "evaluation"
# deepseek-v4.1-flash-peak-2026-10-10 cache-miss prices, per 1k tokens.
PROMPT_PRICE_PER_1K = Decimal("0.0003")
COMPLETION_PRICE_PER_1K = Decimal("0.0012")
RESERVED_COMPLETION_TOKENS = 512


class BudgetGuardExceeded(RuntimeError):
    pass


class BudgetGuardGateway(ModelGateway):
    """Refuse a call whose worst-case estimate would cross the call or cost ceiling."""

    def __init__(self, inner: ModelGateway, *, max_calls: int, max_cost: Decimal):
        self._inner = inner
        self.max_calls = max_calls
        self.max_cost = max_cost
        self.calls = 0
        self.estimated_cost = Decimal(0)

    def _cost(self, prompt_tokens: int, completion_tokens: int) -> Decimal:
        return (
            Decimal(prompt_tokens) * PROMPT_PRICE_PER_1K
            + Decimal(completion_tokens) * COMPLETION_PRICE_PER_1K
        ) / 1000

    def chat(self, prompt, system_prompt=None, *, json_mode=False) -> str:
        prompt_tokens = self._inner.count_tokens((system_prompt or "") + prompt)
        worst_case = self._cost(prompt_tokens, RESERVED_COMPLETION_TOKENS)
        if self.calls >= self.max_calls:
            raise BudgetGuardExceeded(f"call ceiling {self.max_calls} reached")
        if self.estimated_cost + worst_case > self.max_cost:
            raise BudgetGuardExceeded(
                f"next call could exceed ${self.max_cost} "
                f"(spent ~${self.estimated_cost:.6f})"
            )
        self.calls += 1
        response = self._inner.chat(prompt, system_prompt, json_mode=json_mode)
        self.estimated_cost += self._cost(
            prompt_tokens, self._inner.count_tokens(response)
        )
        return response

    def chat_with_tools(self, messages, tools, *, tool_choice="auto"):
        request = json.dumps([messages, tools], ensure_ascii=False)
        prompt_tokens = self._inner.count_tokens(request)
        worst_case = self._cost(prompt_tokens, RESERVED_COMPLETION_TOKENS)
        if self.calls >= self.max_calls:
            raise BudgetGuardExceeded(f"call ceiling {self.max_calls} reached")
        if self.estimated_cost + worst_case > self.max_cost:
            raise BudgetGuardExceeded(
                f"next call could exceed ${self.max_cost} "
                f"(spent ~${self.estimated_cost:.6f})"
            )
        self.calls += 1
        response = self._inner.chat_with_tools(messages, tools, tool_choice=tool_choice)
        written = (response.text or "") + "".join(
            call.arguments for call in response.tool_calls
        )
        self.estimated_cost += self._cost(
            prompt_tokens, self._inner.count_tokens(written)
        )
        return response

    def count_tokens(self, text: str) -> int:
        return self._inner.count_tokens(text)


def load_route_cases(fixture_root: Path = FIXTURE_ROOT) -> list[dict]:
    """Unique questions whose fixture states the expected planner decision."""
    cases: dict[str, dict] = {}
    for path in sorted(fixture_root.glob("*.json")):
        for case in json.loads(path.read_text(encoding="utf-8")).get("cases", []):
            if case.get("expected_route"):
                expected = ("analyze", case["expected_route"])
            elif case.get("expected_outcome") == "needs_clarification":
                expected = ("needs_clarification", None)
            else:
                continue
            previous = cases.get(case["question"])
            if previous is not None and previous["expected"] != expected:
                raise ValueError(f"conflicting labels for {case['case_id']}")
            if previous is None or case["split"] == "heldout":
                cases[case["question"]] = {
                    "case_id": case["case_id"],
                    "split": case["split"],
                    "question": case["question"],
                    "expected": expected,
                }
    return list(cases.values())


def load_label_cases(label_doc: dict) -> list[dict]:
    """Questions from a routing label set, e.g. the held-out set for B2i comparisons."""
    cases = []
    for case in label_doc["cases"]:
        if not case.get("included", True):
            continue
        action, route = case["acceptable"][0].split("/")
        cases.append(
            {
                "case_id": case["case_id"],
                "split": case.get("split", "heldout"),
                "question": case["question"],
                "expected": (action, None if route == "None" else route),
                **(
                    {"planner_memory": case["planner_memory"]}
                    if "planner_memory" in case
                    else {}
                ),
            }
        )
    return cases


def score(results: list[dict]) -> dict:
    def accuracy(rows: list[dict]) -> float | None:
        return sum(r["correct"] for r in rows) / len(rows) if rows else None

    return {
        "cases": len(results),
        "accuracy": accuracy(results),
        "by_split": {
            split: accuracy([r for r in results if r["split"] == split])
            for split in sorted({r["split"] for r in results})
        },
        "confusion": dict(
            Counter(
                f"{r['expected']} -> {r['actual']}" for r in results if not r["correct"]
            )
        ),
        "errors": sum(r["actual"] == "error" for r in results),
    }


def _acceptable(label: dict, with_memory: bool) -> list[str]:
    if with_memory and "acceptable_with_memory" in label:
        return label["acceptable_with_memory"]
    return label["acceptable"]


def score_with_routing_labels(
    results: list[dict], label_doc: dict, with_memory: bool = False
) -> dict:
    """Score against a routing-specific label set; excluded cases are not counted.

    A case may accept other routes once its memories are shown (R4 helpfulness).
    """
    labels = {case["case_id"]: case for case in label_doc["cases"]}
    missing = [r["case_id"] for r in results if r["case_id"] not in labels]
    if missing:
        raise ValueError(f"routing labels missing for {missing}")
    included = [r for r in results if labels[r["case_id"]]["included"]]
    rows = [
        {
            **r,
            "correct": r["actual"] in _acceptable(labels[r["case_id"]], with_memory),
        }
        for r in included
    ]
    return {
        "label_version": label_doc["version"],
        "label_status": label_doc["status"],
        "excluded": len(results) - len(included),
        **score(rows),
        "still_wrong": [r["case_id"] for r in rows if not r["correct"]],
    }


def _empty_lookups():
    """T11e: the planner's lookups, each finding nothing, so no database is needed."""
    from app.modules.analysis.tool_protocol import Tool, ToolOutput, Toolset
    from app.modules.workflow.orchestration.toolsets import NODE_TOOLSETS

    found = {"memory_search": {"memories": []}, "report_search": {"reports": []}}

    class EmptyLookup(Tool):
        def __init__(self, name: str) -> None:
            self._name = name

        @property
        def name(self) -> str:
            return self._name

        @property
        def description(self) -> str:
            return self._name

        def execute(self, input) -> ToolOutput:
            if self._name in found:
                return ToolOutput(success=True, data=found[self._name])
            return ToolOutput(
                success=False,
                error="没有这份可读报告。",
                error_code="tool_arguments_invalid",
                repairable=True,
            )

    return Toolset.of(*(EmptyLookup(name) for name in NODE_TOOLSETS["planner"]))


def _plan_with_tool_loop(
    gateway: ModelGateway, question: str, memory: list[dict] | None = None
) -> tuple[dict, dict]:
    from app.modules.analysis.agent_protocol import AgentInput
    from app.modules.analysis.planner.planning import PlanningService
    from app.modules.analysis.planner.tool_agent import ToolCallingPlannerAgent

    agent = ToolCallingPlannerAgent(
        tools=_empty_lookups(),
        planning_service=PlanningService(gateway=gateway, sleeper=lambda _s: None),
    )
    context = {"planner_memory": memory} if memory else {}
    output = agent.run(AgentInput(question=question, user_id=0, context=context))
    if not output.success or output.plan is None:
        raise RuntimeError(output.error_code or "planner_failed")
    return output.plan, output.attempts or {}


def evaluate(
    gateway: ModelGateway,
    cases: list[dict],
    planner: str = "fixed",
    default_memory: list[dict] | None = None,
) -> list[dict]:
    """default_memory: shown to every case without memories of its own; None
    shows no memory at all (the baseline the recorded cassettes hold)."""
    from app.modules.analysis.planner.planning import PlanningService

    results = []
    for case in cases:
        service = PlanningService(gateway=gateway, sleeper=lambda _seconds: None)
        resolved = None
        loop: dict = {}
        memory = (
            None
            if default_memory is None
            else case.get("planner_memory") or default_memory
        )
        try:
            if planner == "tool_loop":
                plan, attempts = _plan_with_tool_loop(gateway, case["question"], memory)
                actual = f"{plan['action']}/{plan['route']}"
                resolved = plan["resolved_question"]
                loop = attempts.get("tool_loop") or {}
                service.model_attempts = attempts.get("model_attempts", 0)
            else:
                # Without memories the call is the one the cassettes recorded.
                decision = service.decide(
                    case["question"], **({"planner_memory": memory} if memory else {})
                )
                actual = f"{decision.action}/{decision.route}"
                # The plan rules read this question online (B2j), so keep it for them.
                resolved = decision.resolved_question
        except BudgetGuardExceeded:
            raise
        except Exception as exc:  # noqa: BLE001 - one bad case must not hide the rest
            actual = "error"
            print(f"{case['case_id']}: {type(exc).__name__}", file=sys.stderr)
        expected = f"{case['expected'][0]}/{case['expected'][1]}"
        results.append(
            {
                "case_id": case["case_id"],
                "split": case["split"],
                "expected": expected,
                "actual": actual,
                "correct": actual == expected,
                "model_attempts": service.model_attempts,
                "resolved_question": resolved,
                **(
                    {"tool_trace": [step["tool"] for step in loop.get("trace", [])]}
                    if planner == "tool_loop"
                    else {}
                ),
            }
        )
    return results


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("record", "replay", "local"), required=True)
    parser.add_argument("--cassette-dir", type=Path, required=True)
    parser.add_argument("--max-calls", type=int, default=80)
    parser.add_argument("--max-cost", type=Decimal, default=Decimal("0.08"))
    parser.add_argument(
        "--labels", type=Path, help="optional routing-specific label set"
    )
    parser.add_argument(
        "--cases", type=Path, help="take questions from this label set instead"
    )
    parser.add_argument(
        "--planner",
        choices=("fixed", "tool_loop"),
        default="fixed",
        help="tool_loop: the T11e planner, with lookups that find nothing",
    )
    parser.add_argument(
        "--memory",
        type=Path,
        help="show memories: each case its own, the rest this file's list",
    )
    args = parser.parse_args()

    guard: BudgetGuardGateway | None = None
    if args.mode == "replay":
        gateway: ModelGateway = RecordReplayGateway(args.cassette_dir, mode="replay")
    else:
        if args.mode == "local":
            from app.core.gateway.local import LocalModelGateway

            inner: ModelGateway = LocalModelGateway()
        else:
            from app.core.gateway.factory import get_model_gateway

            inner = get_model_gateway()
        guard = BudgetGuardGateway(
            inner, max_calls=args.max_calls, max_cost=args.max_cost
        )
        gateway = RecordReplayGateway(args.cassette_dir, mode="record", inner=guard)

    if args.cases is not None:
        cases = load_label_cases(json.loads(args.cases.read_text(encoding="utf-8")))
    else:
        cases = load_route_cases()
    stopped = None
    try:
        default_memory = (
            json.loads(args.memory.read_text(encoding="utf-8"))["planner_memory"]
            if args.memory is not None
            else None
        )
        results = evaluate(gateway, cases, args.planner, default_memory)
    except BudgetGuardExceeded as exc:
        stopped, results = str(exc), []
    report = {
        "mode": args.mode,
        "stopped_by_budget_guard": stopped,
        "calls": guard.calls if guard else 0,
        "estimated_cost_usd": str(guard.estimated_cost) if guard else "0",
        **score(results),
        "results": results,
    }
    if args.labels is not None and results:
        label_doc = json.loads(args.labels.read_text(encoding="utf-8"))
        report["routing_labels"] = score_with_routing_labels(
            results, label_doc, with_memory=args.memory is not None
        )
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
