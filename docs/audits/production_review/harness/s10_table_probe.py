"""S10 只读探针：列出 ORM 元数据全部表、是否有 company_id，以及迁移文本里出现 RLS/策略的位置。不连库。"""
import re
from pathlib import Path

backend = Path(__file__).resolve().parents[4] / "backend"
env_src = (backend / "migrations" / "env.py").read_text(encoding="utf-8")
imports = env_src.split("config = context.config")[0]
imports = "\n".join(l for l in imports.splitlines() if not l.startswith("from alembic"))
ns = {}
exec(imports, ns)
Base = ns["Base"]
versions = backend / "migrations" / "versions"
texts = {p.name: p.read_text(encoding="utf-8") for p in versions.glob("*.py")}
mig_tables = set()
for t in texts.values():
    mig_tables.update(re.findall(r"create_table\(\s*[\"']([a-z_]+)[\"']", t))
    mig_tables.update(re.findall(r"CREATE TABLE (?:IF NOT EXISTS )?([a-z_]+)", t))
    for m in re.findall(r"_(?:RESULT_)?TABLE\s*=\s*[\"']([a-z_]+)[\"']", t):
        mig_tables.add(m)
orm = {t.name: t for t in Base.metadata.sorted_tables}
for name in sorted(set(orm) | mig_tables):
    t = orm.get(name)
    cid = "?" if t is None else ("Y" if "company_id" in t.c else "N")
    nullable = "" if t is None or "company_id" not in t.c else ("null" if t.c.company_id.nullable else "notnull")
    hits = [f for f, s in texts.items() if re.search(rf"\b{name}\b", s) and "ROW LEVEL SECURITY" in s]
    print(f"{name:45s} orm={'Y' if t is not None else 'N'} company_id={cid}{('/'+nullable) if nullable else ''} rls_files={','.join(sorted(hits)) or '-'}")
