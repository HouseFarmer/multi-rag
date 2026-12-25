"""RBAC：权限点模型（Permission）与角色映射（ROLE_PERMISSIONS）。

企业里"角色"只是权限点的套餐。把判定写成 ``if role == "admin"``，随着业务会长出几十处
分支：想加一个"只读审计员"或"部门管理员"就得改一堆接口。这里把接口需要的能力显式声明成
权限点（``doc:delete``、``audit:read`` ……），角色只负责打包这些点，接口用
``require_permission(Permission.XXX)`` 声明自己需要什么。

数据范围（部门隔离）与权限点是正交的两件事，仍由 ``app/access.py`` 的 ``scope_for()`` 负责：
权限点回答"能不能做这种操作"，scope 回答"能对哪些数据做"。

鉴权依赖 ``require_permission`` 放在 ``api/auth.py``，与 ``current_user`` 同处，避免循环导入。
"""
from __future__ import annotations

import enum


class Permission(str, enum.Enum):
    """权限点。字符串值即为对外可见的标识（前端也用同一套值）"""

    DOC_READ = "doc:read"
    DOC_UPLOAD = "doc:upload"
    DOC_DELETE = "doc:delete"
    DOC_DOWNLOAD = "doc:download"
    # 可以把文档挂到任意部门（不设则只能落在自己部门）
    DEPT_ASSIGN = "dept:assign"
    # 部门列表（上传时选归属部门）
    DEPT_READ = "dept:read"

    QA_ASK = "qa:ask"
    QA_FEEDBACK = "qa:feedback"
    QA_HISTORY = "qa:history"

    GRAPH_READ = "graph:read"
    # 管理后台：问答审计 + 知识库健康度
    AUDIT_READ = "audit:read"


_ADMIN = frozenset(Permission)
_EDITOR = frozenset(
    {
        Permission.DOC_READ,
        Permission.DOC_UPLOAD,
        Permission.DOC_DELETE,
        Permission.DOC_DOWNLOAD,
        Permission.QA_ASK,
        Permission.QA_FEEDBACK,
        Permission.QA_HISTORY,
        Permission.GRAPH_READ,
    }
)
_VIEWER = frozenset(
    {
        Permission.DOC_READ,
        Permission.DOC_DOWNLOAD,
        Permission.QA_ASK,
        Permission.QA_FEEDBACK,
        Permission.QA_HISTORY,
        Permission.GRAPH_READ,
    }
)

# 未列出的角色一律没有权限（fail-closed）
ROLE_PERMISSIONS: dict[str, frozenset[Permission]] = {
    "admin": _ADMIN,
    "editor": _EDITOR,
    "viewer": _VIEWER,
}


def permissions_for_role(role: str | None) -> frozenset[Permission]:
    return ROLE_PERMISSIONS.get(role or "", frozenset())


def permission_values(role: str | None) -> list[str]:
    """给前端/登录响应用的字符串列表，顺序稳定便于断言"""
    return sorted(p.value for p in permissions_for_role(role))


def has_permission(user: dict | None, permission: Permission) -> bool:
    """判定单个权限点。

    优先看会话里下发的 ``perms``（支持按人临时授权、也方便测试直接注入），
    没有该字段才回落到角色映射。
    """
    user = user or {}
    granted = user.get("perms")
    if granted is not None:
        return permission.value in set(granted)
    return permission in permissions_for_role(user.get("role"))
