"""探活接口测试：liveness 不碰依赖，readiness 逐项检查依赖并给出明细。"""
import pytest
from fastapi.testclient import TestClient

from app.api import ops
from app.main import app


@pytest.fixture
def client():
    # 不用 with 上下文，避免触发 startup（startup 会建表并连 PG）
    return TestClient(app)


def test_health_routes_registered():
    paths = {route.path for route in app.routes}
    assert {"/health", "/health/live", "/health/ready", "/metrics"} <= paths


def test_app_metadata():
    assert app.title == "Multi-RAG"


def test_legacy_health_endpoint_returns_ok(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_live_does_not_touch_dependencies(client, monkeypatch):
    def boom():
        raise AssertionError("liveness 不应该检查外部依赖")

    for name in ("check_postgres", "check_redis", "check_qdrant", "check_elasticsearch"):
        monkeypatch.setattr(ops, name, boom)

    resp = client.get("/health/live")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "alive"
    assert body["service"]


def test_ready_returns_200_when_all_dependencies_ok(client, monkeypatch):
    for name in ("check_postgres", "check_redis", "check_qdrant", "check_elasticsearch"):
        monkeypatch.setattr(ops, name, lambda name=name: f"{name} ok")

    resp = client.get("/health/ready")
    assert resp.status_code == 200

    body = resp.json()
    assert body["status"] == "ready"
    assert [c["name"] for c in body["checks"]] == [
        "postgres",
        "redis",
        "qdrant",
        "elasticsearch",
    ]
    assert all(c["ok"] and c["latency_ms"] >= 0 for c in body["checks"])
    assert body["duration_ms"] >= 0


def test_ready_returns_503_with_detail_when_dependency_down(client, monkeypatch):
    monkeypatch.setattr(ops, "check_postgres", lambda: "select 1 ok")
    monkeypatch.setattr(ops, "check_redis", lambda: "ping ok")
    monkeypatch.setattr(ops, "check_qdrant", lambda: "readyz ok")

    def es_down():
        raise ConnectionError("connection refused")

    monkeypatch.setattr(ops, "check_elasticsearch", es_down)

    resp = client.get("/health/ready")
    assert resp.status_code == 503

    body = resp.json()
    assert body["status"] == "not_ready"
    es = next(c for c in body["checks"] if c["name"] == "elasticsearch")
    assert es["ok"] is False
    assert "connection refused" in es["error"]


# ---------- /metrics 访问控制 ----------

def test_metrics_open_when_no_token_configured(client):
    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert "http_requests_total" in resp.text


def test_missing_source_files_flags_orphan_records(tmp_path):
    """启动巡检：记录在库里但磁盘上没有源文件的文档要被识别出来"""
    from app.main import _missing_source_files

    present = tmp_path / "ok.csv"
    present.write_text("a,b\n1,2\n", encoding="utf-8")

    rows = [
        ("正常.csv", str(present)),
        ("丢失.pdf", str(tmp_path / "gone.pdf")),
        ("无路径.md", None),
    ]

    assert _missing_source_files(rows) == ["丢失.pdf", "无路径.md"]


def test_missing_source_files_empty_when_all_present(tmp_path):
    from app.main import _missing_source_files

    f = tmp_path / "a.md"
    f.write_text("x", encoding="utf-8")

    assert _missing_source_files([("a.md", str(f))]) == []


def test_metrics_requires_bearer_token_when_configured(client, monkeypatch):
    monkeypatch.setattr(ops.settings, "metrics_token", "s3cret-token")

    resp = client.get("/metrics")
    assert resp.status_code == 401
    assert resp.headers["WWW-Authenticate"] == "Bearer"

    assert (
        client.get("/metrics", headers={"Authorization": "Bearer wrong"}).status_code == 401
    )

    ok = client.get("/metrics", headers={"Authorization": "Bearer s3cret-token"})
    assert ok.status_code == 200
    assert "http_requests_total" in ok.text
