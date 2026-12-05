"""D4 只读探针（S06-M03）：服务端 read 工具抛异常 → 客户端错误码 → 共享熔断。不连库、不调模型。"""
import time
from contextlib import contextmanager
from dataclasses import replace

import app.tool_service.server as srv
from app.modules.analysis.tool_protocol import ToolOutput
from app.modules.runtime.tool_guard import CircuitBreaker, record_outcome
from app.modules.runtime.tools.context import issue
from app.modules.runtime.tools.mcp_client import call_tool

KEY = b"probe-only-key"


class FakeStore:
    def __init__(self):
        self.d, self.exp = {}, {}
    def _alive(self, k):
        e = self.exp.get(k)
        if e is not None and e < time.time():
            self.d.pop(k, None); self.exp.pop(k, None)
        return k in self.d
    def incr(self, k):
        self._alive(k); self.d[k] = int(self.d.get(k, 0)) + 1; return self.d[k]
    def expire(self, k, s): self.exp[k] = time.time() + s
    def set(self, k, v, *, nx=False, ex=None):
        if nx and self._alive(k): return None
        self.d[k] = v
        if ex: self.exp[k] = time.time() + ex
        return True
    def exists(self, k): return 1 if self._alive(k) else 0
    def delete(self, *ks):
        for k in ks: self.d.pop(k, None); self.exp.pop(k, None)


def ctx(company):
    return issue(task_id=1, execution_id="e", logical_call_id="l", actor_id=7, authorized_role="admin",
                 company_id=company, document_scope_sha256="x", now=int(time.time()), ttl_seconds=60)


@contextmanager
def no_db():
    yield None

srv.authorize = lambda db, raw, sig, *, key, now, tool_name: srv._parse_context(raw)  # 跳过回库复核，只测传输与错误映射

def boom_read(db, context, arguments):
    raise KeyError("document metadata missing")  # 模拟某公司一篇文档元数据异常

def ok_read(db, context, arguments):
    return {"documents": []}

server = srv.create_tool_server(signing_key=KEY, session_factory=no_db,
                                tools={"doc_read": srv.ServiceTool(read=boom_read),
                                       "doc_list": srv.ServiceTool(read=ok_read),
                                       "echo": srv._echo})

reply = call_tool(server, "doc_read", {"document_id": 1}, ctx(1), key=KEY, timeout_seconds=5)
print("A 公司 doc_read 抛 KeyError → 客户端错误码:", reply.error_code)

store = FakeStore()
service = CircuitBreaker("tool-service", store)  # 与 tool_runtime.py 一致：全局键
a_dep = CircuitBreaker("doc_read:1", store)
for i in range(3):  # 3 次逻辑调用，每次 tool_runtime 重试 1 次 → 6 次执行
    for attempt in range(2):
        r = call_tool(server, "doc_read", {"document_id": 1}, ctx(1), key=KEY, timeout_seconds=5)
        record_outcome(service, a_dep, ToolOutput(success=False, error_code=r.error_code))
print("A 公司 6 次失败后：服务级熔断 open =", service.is_open(), "| A 公司 doc_read 依赖熔断 open =", a_dep.is_open())
b_dep = CircuitBreaker("doc_list:2", store)
print("B 公司调用 doc_list 前检查：服务级 before_call =", service.before_call(), "→ B 公司被拦 =", service.is_open())

# 传输耗时（进程内内存传输，代表握手+调用的下限；不含网络）
durs = []
for _ in range(50):
    t = time.perf_counter(); call_tool(server, "echo", {"text": "x"}, ctx(2), key=KEY, timeout_seconds=5); durs.append((time.perf_counter() - t) * 1000)
durs.sort()
print(f"进程内 MCP echo 50 次：p50={durs[24]:.1f}ms p95={durs[47]:.1f}ms max={durs[-1]:.1f}ms")
