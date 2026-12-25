"""安全响应头：nosniff / DENY / no-store / CSP / HSTS（仅 https）。"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.http_security import SecurityHeadersMiddleware


@pytest.fixture
def app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(SecurityHeadersMiddleware)

    @app.get("/api/documents")
    def docs():
        return []

    @app.get("/docs")
    def swagger():
        return {"ok": True}

    @app.get("/openapi.json")
    def openapi():
        return {}

    @app.get("/custom")
    def custom():
        from fastapi.responses import PlainTextResponse

        # 业务显式设置的 header 不能被中间件覆盖
        return PlainTextResponse("ok", headers={"X-Frame-Options": "SAMEORIGIN"})

    return app


def test_baseline_headers_on_api(app):
    resp = TestClient(app).get("/api/documents")

    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["X-Frame-Options"] == "DENY"
    assert resp.headers["Referrer-Policy"] == "no-referrer"


def test_api_responses_are_not_cached(app):
    resp = TestClient(app).get("/api/documents")
    assert resp.headers["Cache-Control"] == "no-store"


def test_api_gets_strict_csp(app):
    resp = TestClient(app).get("/api/documents")
    assert "default-src 'none'" in resp.headers["Content-Security-Policy"]
    assert "frame-ancestors 'none'" in resp.headers["Content-Security-Policy"]


@pytest.mark.parametrize("path", ["/docs", "/openapi.json"])
def test_docs_are_exempt_from_csp(app, path):
    """Swagger UI 依赖 CDN，套 strict CSP 会白屏"""
    resp = TestClient(app).get(path)
    assert "Content-Security-Policy" not in resp.headers


def test_hsts_only_over_https(app):
    assert "Strict-Transport-Security" not in TestClient(app).get("/api/documents").headers

    https_client = TestClient(app, base_url="https://testserver")
    assert "max-age" in https_client.get("/api/documents").headers["Strict-Transport-Security"]


def test_forwarded_proto_enables_hsts(app):
    """部署在 TLS 终止的反向代理后面时，按 X-Forwarded-Proto 判定"""
    resp = TestClient(app).get(
        "/api/documents", headers={"X-Forwarded-Proto": "https"}
    )
    assert "Strict-Transport-Security" in resp.headers


def test_endpoint_can_override_header(app):
    resp = TestClient(app).get("/custom")
    assert resp.headers["X-Frame-Options"] == "SAMEORIGIN"
    # 其它基线头仍然补齐
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
