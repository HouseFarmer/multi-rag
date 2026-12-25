"""冒烟测试：不依赖数据库与中间件，只验证应用可导入、健康检查可用。

集成测试（需要 PostgreSQL / Qdrant / ES / Redis）后续单独放 tests/integration/，
通过 `docker compose up -d` 起依赖后再跑。
"""
from app.main import app, health


def test_health_endpoint_returns_ok():
    assert health() == {"status": "ok"}


def test_health_route_registered():
    paths = {route.path for route in app.routes}
    assert "/health" in paths


def test_app_metadata():
    assert app.title == "Multi-RAG"
