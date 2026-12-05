"""D3 包装：复用 run_long_conversation_evaluation 的函数跑 standing/none 两臂，逐题捕获 Planner 契约错误（原脚本遇到即整体崩溃）。
在 evaluation 容器内运行：python /harness/d3_standing_arms.py <cassette_dir> <report>；已录的请求直接复用。"""
import collections
import json
import sys
from decimal import Decimal
from pathlib import Path

from app.core.exceptions import StructuredOutputError
from app.core.gateway.factory import get_model_gateway
from app.modules.analysis.planner.planning import PlanningService
from scripts.evaluation import run_long_conversation_evaluation as m

cassettes, out = Path(sys.argv[1]), Path(sys.argv[2])
guard = m.BudgetGuardGateway(get_model_gateway(), max_calls=160, max_cost=Decimal("0.15"))
gateway = m.ResumingGateway(cassettes, mode="record", inner=guard)
fixture = json.loads(m.FIXTURE.read_text(encoding="utf-8"))
category = {c["case_id"]: c.get("category") or "uncategorized" for c in fixture["cases"]}
report = {}
for arm, with_constraints in (("standing", True), ("none", False)):
    rows = []
    for case in fixture["cases"]:
        service = PlanningService(gateway=gateway, sleeper=lambda _s: None)
        try:
            decision = service.decide(case["question"], conversation_context=m.context_for(
                case, fixture["filler_turns"], with_constraints=with_constraints,
                filler_answer=fixture.get("filler_answer", m.FILLER_ANSWER)))
            row = m.score_case(case, decision)
        except StructuredOutputError:
            row = {"case_id": case["case_id"], "passed": False, "error": "planner_structured_output"}
        rows.append(row)
    by_cat = collections.defaultdict(lambda: [0, 0])
    for r in rows:
        by_cat[category[r["case_id"]]][1] += 1
        by_cat[category[r["case_id"]]][0] += bool(r["passed"])
    report[arm] = {"passed": sum(bool(r["passed"]) for r in rows), "cases": len(rows),
                   "errors": [r["case_id"] for r in rows if r.get("error")],
                   "failed": [r["case_id"] for r in rows if not r["passed"]],
                   "by_category": {k: f"{a}/{n}" for k, (a, n) in sorted(by_cat.items())}}
report["new_model_calls"] = guard.calls
report["estimated_cost_usd_new_calls"] = str(guard.estimated_cost)
out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
print(json.dumps({k: (v if not isinstance(v, dict) else {x: v[x] for x in ("passed", "cases", "errors", "by_category")}) for k, v in report.items()}, ensure_ascii=False, indent=1))
