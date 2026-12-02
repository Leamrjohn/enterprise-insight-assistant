"""T9b-2: does dispatch, fed the Planner's real plan, pick the labelled layer?

Every business case in layers_v1 goes through PlanningService.decide; an analyze
plan is dispatched exactly as the Data / Knowledge node would; any other action
(a clarifying question, say) counts as the fixed layer, as the label rules say.
Held-out cases are reported apart and never used to tune the rules.

record: real gateway behind BudgetGuardGateway, every response saved as a cassette.
replay: the saved cassettes only, no network.
"""

from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal
from pathlib import Path

from app.core.gateway.base import ModelGateway
from app.core.gateway.replay import RecordReplayGateway
from scripts.evaluation.run_planner_route_evaluation import (
    BudgetGuardExceeded,
    BudgetGuardGateway,
)

FIXTURES = Path(__file__).resolve().parents[2] / "tests" / "fixtures"
LAYERS = FIXTURES / "evaluation_layers" / "layers_v1.json"
# Its expected route is data, but the question is about invalidated report conclusions.
KNOWLEDGE_CASES = {"collaboration-heldout-dependency-invalidation"}


def load_cases(layers_path: Path = LAYERS) -> list[dict]:
    layers = json.loads(layers_path.read_text(encoding="utf-8"))
    sets: dict[str, dict[str, dict]] = {}
    cases = []
    for entry in layers["cases"]:
        if entry["layer"] == "system":
            continue
        rel = entry["set"]
        if rel not in sets:
            raw = json.loads((FIXTURES / rel).read_text(encoding="utf-8"))
            sets[rel] = {c["case_id"]: c for c in raw["cases"]}
        case = sets[rel][entry["case_id"]]
        route = case.get("expected_route") or "data_only"
        node = (
            "knowledge"
            if route == "knowledge_only" or entry["case_id"] in KNOWLEDGE_CASES
            else "data"
        )
        cases.append(
            {
                "case_id": entry["case_id"],
                "split": entry["split"],
                "expected": entry["layer"],
                "node": node,
                "question": case["question"],
            }
        )
    return cases


def evaluate(gateway: ModelGateway, cases: list[dict]) -> list[dict]:
    from app.modules.analysis.catalog.semantic_catalog import BUSINESS_TABLES
    from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
    from app.modules.analysis.planner.planning import PlanningService
    from app.modules.workflow.orchestration.dispatch import (
        DispatchContext,
        select_dispatch,
    )

    catalog = SnapshotCatalog(
        tables={name: list(t.columns) for name, t in BUSINESS_TABLES.items()},
        joins=[],
    )
    results = []
    for case in cases:
        service = PlanningService(gateway=gateway, sleeper=lambda _seconds: None)
        plan = None
        try:
            decision = service.decide(case["question"])
            if decision.action == "analyze":
                plan = decision.model_dump(mode="json")
                dispatched = select_dispatch(
                    DispatchContext.build(
                        case["node"],
                        question=decision.resolved_question or case["question"],
                        plan=plan,
                        catalog=catalog,
                    )
                )
                actual, rule = dispatched.layer, dispatched.rule
            else:
                actual, rule = "fixed", f"planner_{decision.action}"
        except BudgetGuardExceeded:
            raise
        except Exception as exc:  # noqa: BLE001 - one bad case must not hide the rest
            actual, rule = "error", type(exc).__name__
            print(f"{case['case_id']}: {rule}", file=sys.stderr)
        results.append(
            {
                **{k: case[k] for k in ("case_id", "split", "node", "expected")},
                "actual": actual,
                "rule": rule,
                "correct": actual == case["expected"],
                "plan": plan,
            }
        )
    return results


def score(results: list[dict]) -> dict:
    def rate(rows: list[dict]) -> str:
        return f"{sum(r['correct'] for r in rows)}/{len(rows)}"

    splits = sorted({r["split"] for r in results})
    layers = sorted({r["expected"] for r in results})
    return {
        "cases": len(results),
        "correct": sum(r["correct"] for r in results),
        "errors": sum(r["actual"] == "error" for r in results),
        "by_split": {s: rate([r for r in results if r["split"] == s]) for s in splits},
        "by_expected_layer": {
            layer: rate([r for r in results if r["expected"] == layer])
            for layer in layers
        },
        "wrong": [
            f"{r['case_id']} ({r['split']}): {r['expected']} -> {r['actual']} [{r['rule']}]"
            for r in results
            if not r["correct"]
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("record", "replay"), required=True)
    parser.add_argument("--cassette-dir", type=Path, required=True)
    parser.add_argument("--max-calls", type=int, default=90)
    parser.add_argument("--max-cost", type=Decimal, default=Decimal("0.08"))
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()

    guard: BudgetGuardGateway | None = None
    if args.mode == "replay":
        gateway: ModelGateway = RecordReplayGateway(args.cassette_dir, mode="replay")
    else:
        from app.core.gateway.factory import get_model_gateway

        guard = BudgetGuardGateway(
            get_model_gateway(), max_calls=args.max_calls, max_cost=args.max_cost
        )
        gateway = RecordReplayGateway(args.cassette_dir, mode="record", inner=guard)

    stopped = None
    try:
        results = evaluate(gateway, load_cases())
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
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.report is not None:
        args.report.write_text(text, encoding="utf-8")
    print(
        json.dumps(
            {k: v for k, v in report.items() if k != "results"},
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
