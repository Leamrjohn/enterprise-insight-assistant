"""V01-C 只读探针：S10-F01 管理员自升 owner 是否被拦截。

不连数据库：用假 Session 直接调用路由函数 update_member，
调用者角色 admin、目标成员是调用者本人（role=admin），请求 role=owner。
"""
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi import HTTPException

from app.modules.organizations import api
from app.modules.organizations.schemas import CompanyMemberUpdate


def run(target_role: str, request: CompanyMemberUpdate, owner_count: int = 1) -> str:
    me = SimpleNamespace(id=7, user_id=70, company_id=1, role=target_role, status="approved")
    db = MagicMock()
    q = db.query.return_value
    q.filter.return_value.first.return_value = me
    q.filter_by.return_value.count.return_value = owner_count
    db.get.return_value = SimpleNamespace(id=70, name="lisi", username="lisi", is_active=True)
    ctx = SimpleNamespace(
        user=SimpleNamespace(id=70),
        company=SimpleNamespace(id=1),
        membership=SimpleNamespace(role="admin"),
        role="admin",
    )
    api._member_out = lambda _db, m: m  # 只看副作用，不构造响应模型
    try:
        out = api.update_member(member_id=7, request=request, context=ctx, db=db)
    except HTTPException as exc:
        return f"HTTP {exc.status_code} {exc.detail}"
    return f"OK role={out.role} status={out.status} commit_called={db.commit.called}"


if __name__ == "__main__":
    print("admin 自升 owner      :", run("admin", CompanyMemberUpdate(role="owner")))
    print("admin 禁用 owner(2个) :", run("owner", CompanyMemberUpdate(status="disabled"), owner_count=2))
    print("admin 禁用 owner(1个) :", run("owner", CompanyMemberUpdate(status="disabled"), owner_count=1))
