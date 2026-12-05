"""V01-B 只读探针：打印 model_route 两道 wrong_values 题的参考 SQL 结果行（零模型调用）。

在 evaluation 容器内运行（需 demo 业务库只读凭据），挂载当前 backend/app 与 scripts。
"""
import json
import runpy
import sys

mod = runpy.run_path("/app/scripts/evaluation/run_sql_result_evaluation.py", run_name="probe")
cases = json.load(open("/app/tests/fixtures/evaluation_sql/sql_results_layers_v1.json", encoding="utf-8"))
cases = cases["cases"] if isinstance(cases, dict) else cases
source = mod["demo_source"]()
catalog = mod["load_catalog"](source)
for case in cases:
    if case["case_id"] in sys.argv[1:]:
        rows = mod["reference_rows"](case, source=source, catalog=catalog)
        print(case["case_id"], json.dumps([list(map(str, r)) for r in rows], ensure_ascii=False))
