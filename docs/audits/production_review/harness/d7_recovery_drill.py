"""D7 恢复演练（容器内运行，放在 report-worker 里，不随 worker 被杀）。
建临时公司 → 提交 N 个数据题 → 每 1 秒轮询状态，逐行打印 JSON 事件（含时间戳），直到全部终态或超时。
宿主机侧在看到 status=running 后杀掉并重启 worker，本脚本只观察，不做任何清理以外的写操作。
用法：python /tmp/d7_recovery_drill.py <题数> <超时秒>"""
import json
import secrets
import sys
import time

import httpx

from app.core.security import hash_password
from app.db.session import SessionLocal
from app.modules.identity.models import User
from scripts.evaluation.prepare_business_evaluation import _bootstrap_tenant, _create_source_snapshot, _request_json

QUESTION = "2025年8月华东区已交付订单的销售额是多少？"
TERMINAL = {"completed", "partial", "failed", "cancelled", "needs_clarification", "awaiting_review"}


def emit(**fields):
    print(json.dumps({"t": round(time.time(), 2), **fields}, ensure_ascii=False), flush=True)


count, limit = int(sys.argv[1]), float(sys.argv[2])
rid = "drill-" + secrets.token_hex(6)
resources, _ = _bootstrap_tenant(rid)
password = secrets.token_urlsafe(24)
with SessionLocal() as db:
    user = db.get(User, resources["user_id"])
    user.username, user.password_hash = rid, hash_password(password)
    db.commit()
resources.update(_create_source_snapshot(resources, rid))
emit(event="fixture", company_id=resources["company_id"])
with httpx.Client(base_url="http://api:8000/", timeout=10) as client:
    token = _request_json(client, "POST", "auth/login", expected_status=200, payload={"username": rid, "password": password})
    client.headers["Authorization"] = "Bearer " + token["access_token"]
    paths = {}
    for i in range(count):
        conv = _request_json(client, "POST", "conversations", expected_status=201,
                             payload={"title": f"{rid}-{i}", "data_source_id": resources["data_source_id"]})
        t0 = time.time()
        acc = _request_json(client, "POST", f"conversations/{conv['id']}/messages", expected_status=202,
                            payload={"content": QUESTION, "document_ids": []})
        emit(event="submitted", task_id=acc["task_id"], accept_ms=round((time.time() - t0) * 1000))
        paths[acc["task_id"]] = f"conversations/{conv['id']}/tasks/{acc['task_id']}"
    last, start = {}, time.time()
    while paths and time.time() - start < limit:
        for task_id, path in list(paths.items()):
            try:
                task = _request_json(client, "GET", path, expected_status=200)
            except Exception as error:  # noqa: BLE001 - API 抖动只记录类型
                emit(event="poll_error", task_id=task_id, error=type(error).__name__)
                continue
            state = (task.get("status"), task.get("stage"))
            if state != last.get(task_id):
                last[task_id] = state
                emit(event="status", task_id=task_id, status=state[0], stage=state[1])
            if state[0] in TERMINAL:
                paths.pop(task_id)
        time.sleep(1)
    for task_id in paths:
        emit(event="timeout", task_id=task_id)
emit(event="done")
