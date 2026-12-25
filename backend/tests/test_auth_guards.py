"""权限回归测试：确认容易漏掉鉴权的接口都挂上了对应依赖。

不连接 Redis 与数据库，只检查路由声明的依赖函数，防止鉴权再次被遗漏。
"""
import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute

from app.api import admin, documents, qa
from app.api.auth import require_admin


def _dependency_names(route: APIRoute) -> set[str]:
    return {d.call.__name__ for d in route.dependant.dependencies if d.call}


def _find_route(router, path: str, method: str) -> APIRoute:
    for route in router.routes:
        if isinstance(route, APIRoute) and route.path == path and method in route.methods:
            return route
    raise AssertionError(f"未找到路由：{method} {path}")


@pytest.mark.parametrize(
    "router,path,method,expected",
    [
        (documents.router, "/api/documents/{doc_id}", "DELETE", "require_admin"),
        (documents.router, "/api/documents/{doc_id}", "GET", "current_user"),
        (admin.router, "/api/admin/audit", "GET", "require_admin"),
        (admin.router, "/api/admin/health", "GET", "require_admin"),
        (qa.router, "/api/qa/feedback", "POST", "current_user"),
        (qa.router, "/api/qa/history", "GET", "current_user"),
    ],
)
def test_route_declares_auth_dependency(router, path, method, expected):
    route = _find_route(router, path, method)
    assert expected in _dependency_names(route)


def test_require_admin_rejects_non_admin():
    with pytest.raises(HTTPException) as exc:
        require_admin({"user_id": "u1", "role": "editor"})
    assert exc.value.status_code == 403


def test_require_admin_rejects_missing_role():
    with pytest.raises(HTTPException) as exc:
        require_admin({"user_id": "u1"})
    assert exc.value.status_code == 403


def test_require_admin_allows_admin():
    assert require_admin({"user_id": "u1", "role": "admin"})["role"] == "admin"
