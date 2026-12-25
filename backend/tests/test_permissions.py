"""RBAC 权限点测试：角色打包权限点、单点判定、鉴权依赖。

只做纯函数与依赖级断言，不连 Redis / PG。
"""
import pytest
from fastapi import HTTPException

from app.api.auth import require_permission
from app.permissions import (
    ROLE_PERMISSIONS,
    Permission,
    has_permission,
    permission_values,
    permissions_for_role,
)


# ---------- 角色映射 ----------

def test_roles_are_exactly_the_three_known_ones():
    assert set(ROLE_PERMISSIONS) == {"admin", "editor", "viewer"}


def test_every_granted_point_is_a_defined_permission():
    """防止映射表里写错字符串（引用到不存在的权限点）"""
    for role, perms in ROLE_PERMISSIONS.items():
        assert perms <= set(Permission), f"{role} 含未定义的权限点：{perms - set(Permission)}"


def test_admin_owns_every_permission():
    assert permissions_for_role("admin") == frozenset(Permission)


def test_editor_cannot_read_audit_or_assign_dept():
    editor = permissions_for_role("editor")
    assert Permission.DOC_UPLOAD in editor
    assert Permission.DOC_DELETE in editor
    assert Permission.AUDIT_READ not in editor
    assert Permission.DEPT_ASSIGN not in editor


def test_viewer_is_read_only():
    viewer = permissions_for_role("viewer")
    assert Permission.DOC_READ in viewer
    assert Permission.QA_ASK in viewer
    assert Permission.DOC_UPLOAD not in viewer
    assert Permission.DOC_DELETE not in viewer
    assert Permission.AUDIT_READ not in viewer


@pytest.mark.parametrize("role", [None, "", "unknown", "Admin"])
def test_unknown_role_has_no_permission(role):
    assert permissions_for_role(role) == frozenset()
    assert permission_values(role) == []


def test_permission_values_are_sorted_strings():
    values = permission_values("viewer")
    assert values == sorted(values)
    assert all(isinstance(v, str) for v in values)


# ---------- 单点判定 ----------

def test_has_permission_is_fail_closed_for_missing_user():
    assert has_permission(None, Permission.DOC_READ) is False
    assert has_permission({}, Permission.DOC_READ) is False


def test_has_permission_falls_back_to_role_when_no_perms_field():
    assert has_permission({"role": "admin"}, Permission.AUDIT_READ) is True
    assert has_permission({"role": "editor"}, Permission.AUDIT_READ) is False


def test_has_permission_prefers_session_perms():
    """会话里带的权限点优先：支持按人临时授权，也支持降权"""
    assert has_permission(
        {"role": "viewer", "perms": ["doc:upload"]}, Permission.DOC_UPLOAD
    ) is True
    assert has_permission(
        {"role": "admin", "perms": ["doc:read"]}, Permission.AUDIT_READ
    ) is False


def test_empty_perms_means_nothing_granted():
    assert has_permission({"role": "admin", "perms": []}, Permission.DOC_READ) is False


# ---------- 鉴权依赖 ----------

def test_require_permission_dependency_has_readable_name():
    assert require_permission(Permission.DOC_DELETE).__name__ == "require_doc_delete"


def test_require_permission_allows_granted_user():
    user = {"user_id": "u1", "role": "admin"}
    guard = require_permission(Permission.AUDIT_READ)
    assert guard(user) is user


def test_require_permission_rejects_user_without_point():
    guard = require_permission(Permission.AUDIT_READ)
    with pytest.raises(HTTPException) as exc:
        guard({"user_id": "u1", "role": "editor"})
    assert exc.value.status_code == 403
    assert "audit:read" in exc.value.detail


def test_require_permission_returns_403_not_401_for_anonymous_dict():
    """权限不足必须是 403（已认证但无权限），401 留给未登录"""
    guard = require_permission(Permission.DOC_READ)
    with pytest.raises(HTTPException) as exc:
        guard({})
    assert exc.value.status_code == 403
