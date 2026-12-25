"""数据可见范围（部门隔离）的唯一判定入口。

历史坑：检索与图谱接口用 ``dept_id is None`` 表示"不过滤"，调用方一旦漏传部门
（或账号本身没有部门）就退化成看全库，属于 fail-open 越权。现在把判定收敛到
``scope_for()``：只有 admin 得到 ``unrestricted``，其余用户一律受限；受限且没有
部门的用户只能看公开文档（``dept_id`` 为空），而不是全库。
"""
from dataclasses import dataclass

ADMIN_ROLE = "admin"


@dataclass(frozen=True)
class AccessScope:
    """可检索范围。unrestricted 仅 admin 可得，其余情况必须带过滤条件"""

    unrestricted: bool
    dept_id: str | None = None

    @property
    def restricted(self) -> bool:
        return not self.unrestricted


def scope_for(user: dict | None) -> AccessScope:
    """由登录会话推导可见范围（默认拒绝：拿不到用户信息就是受限）"""
    user = user or {}
    if user.get("role") == ADMIN_ROLE:
        return AccessScope(unrestricted=True)
    dept = user.get("dept_id") or None
    return AccessScope(unrestricted=False, dept_id=dept)
