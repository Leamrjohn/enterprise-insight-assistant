"""D7：用冒烟测试的容器内执行代码逐题跑一个业务题集（每题独立临时公司，失败不中断其他题）。
用法（仓库根目录）：python d7_business_run.py <题集文件名> <输出 jsonl>。只读仓库，事件逐行写入输出文件。"""
import hashlib
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

root = Path(__file__).resolve().parents[4]
fixture = root / "backend/tests/fixtures/evaluation" / sys.argv[1]
out = Path(sys.argv[2])
raw = fixture.read_bytes()
corpus = root / "data/business_knowledge_base"
code = (root / "backend/scripts/evaluation/run_smoke_tests.py").read_text(encoding="utf-8")
git = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
WORKER = "agent-worker-1"
done = set()
if out.exists():
    done = {json.loads(l).get("case_id") for l in out.read_text(encoding="utf-8").splitlines() if '"result"' in l}
for case in json.loads(raw)["cases"]:
    if case["case_id"] in done:
        continue
    payload = {"selected": [{"case": case, "purpose": "audit-d7", "sha256": hashlib.sha256(raw).hexdigest()}],
               "documents": {s: (corpus / s).read_text(encoding="utf-8") for s in case.get("document_scope") or []},
               "date": datetime.now().date().isoformat(), "git": git}
    p = subprocess.Popen(["docker", "exec", "-i", "-e", "PYTHONDONTWRITEBYTECODE=1", WORKER, "python", "-u", "-c", code, "--container"],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8")
    p.stdin.write(json.dumps(payload))
    p.stdin.close()
    got_result = False
    with out.open("a", encoding="utf-8") as f:
        for line in p.stdout:
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(e, dict) and e.get("event") in {"submitted", "result", "stop", "round"}:
                e.setdefault("case_id", case["case_id"])
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
                got_result |= e.get("event") == "result"
        if not got_result:
            f.write(json.dumps({"event": "result", "case_id": case["case_id"], "status": "harness_no_result", "rc": p.wait()}) + "\n")
    p.wait()
    print(case["case_id"], "done", flush=True)
