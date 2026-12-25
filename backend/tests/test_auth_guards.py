"""权限回归测试：确认容易漏掉鉴权的接口都挂上了对应依赖。

不连接 Redis 与数据库，只检查路由声明的依赖函数（依赖名由 require_permission 生成，
形如 require_doc_delete），防止鉴权再次被遗漏。
"""
import pytest
from fastapi.routing import APIRoute

from app.api import admin, auth, conversations, documents, graph, qa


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
        # 文档：每种能力一个权限点
        (documents.router, "/api/documents", "GET", "require_doc_read"),
        (documents.router, "/api/documents/{doc_id}", "GET", "require_doc_read"),
        (documents.router, "/api/documents/upload", "POST", "require_doc_upload"),
        (documents.router, "/api/documents/depts", "GET", "require_dept_read"),
        (documents.router, "/api/documents/{doc_id}", "DELETE", "require_doc_delete"),
        (documents.router, "/api/documents/{doc_id}/file", "GET", "require_doc_download"),
        # 问答
        (qa.router, "/api/qa/ask", "POST", "require_qa_ask"),
        (qa.router, "/api/qa/feedback", "POST", "require_qa_feedback"),
        (qa.router, "/api/qa/history", "GET", "require_qa_history"),
        # 图谱 / 管理后台
        (graph.router, "/api/graph", "GET", "require_graph_read"),
        (admin.router, "/api/admin/audit", "GET", "require_audit_read"),
        (admin.router, "/api/admin/audit-logs", "GET", "require_audit_read"),
        (admin.router, "/api/admin/health", "GET", "require_audit_read"),
        # 会话只按登录用户隔离自己的数据，用登录态即可，不设权限点
        (conversations.router, "/api/conversations", "GET", "current_user"),
        (auth.router, "/api/auth/me", "GET", "current_user"),
    ],
)
def test_route_declares_permission_dependency(router, path, method, expected):
    route = _find_route(router, path, method)
    assert expected in _dependency_names(route)


def test_public_routes_stay_public():
    """/health*、/metrics、登录接口不能被塞进权限点（探针与 Prometheus 都要能访问）"""
    from app.main import app

    public = {"/health", "/health/live", "/health/ready", "/metrics", "/api/auth/login"}
    for route in app.routes:
        if isinstance(route, APIRoute) and route.path in public:
            guards = {n for n in _dependency_names(route) if n.startswith("require_")}
            assert guards == set(), f"{route.path} 不应挂权限点：{guards}"
