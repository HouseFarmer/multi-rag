"""可观测性测试：JSON 日志、request_id 透传、指标计数、未捕获异常统一 500。"""
import json
import logging
import sys

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from prometheus_client import generate_latest

from app import observability
from app.main import app as real_app
from app.observability import (
    JsonFormatter,
    RequestContextMiddleware,
    register_exception_handlers,
    request_id_ctx,
)


def _metric_value(text: str, name: str, **labels) -> float:
    """从 /metrics 文本里取出某条带 label 的样本值，找不到就是 0"""
    for line in text.splitlines():
        if not line.startswith(name + "{"):
            continue
        if all(f'{key}="{value}"' in line for key, value in labels.items()):
            return float(line.rsplit(" ", 1)[1])
    return 0.0


# ------------------------------------------------------------------ 日志格式


def test_json_formatter_outputs_single_line_json():
    record = logging.LogRecord(
        "app", logging.INFO, __file__, 10, "解析完成 %s", ("doc-1",), None
    )
    record.fields = {"doc_id": "doc-1", "chunk_count": 12}

    token = request_id_ctx.set("rid-123")
    try:
        line = JsonFormatter().format(record)
    finally:
        request_id_ctx.reset(token)

    assert "\n" not in line
    payload = json.loads(line)
    assert payload["message"] == "解析完成 doc-1"
    assert payload["level"] == "INFO"
    assert payload["logger"] == "app"
    assert payload["request_id"] == "rid-123"
    assert payload["doc_id"] == "doc-1"
    assert payload["chunk_count"] == 12
    assert payload["service"]


def test_formatter_puts_traceback_into_log_field_only():
    try:
        raise ValueError("boom")
    except ValueError:
        record = logging.LogRecord(
            "app", logging.ERROR, __file__, 1, "任务失败", None, sys.exc_info()
        )

    payload = json.loads(JsonFormatter().format(record))
    assert "ValueError: boom" in payload["exception"]
    assert payload["request_id"] is None


# --------------------------------------------------------------- 中间件行为


@pytest.fixture
def tiny_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(RequestContextMiddleware)
    register_exception_handlers(app)

    @app.get("/items/{item_id}")
    def read_item(item_id: str):
        return {"item_id": item_id, "request_id": observability.current_request_id()}

    @app.get("/boom")
    def boom():
        raise RuntimeError("内部细节不应泄漏 secret-token")

    return app


def test_middleware_generates_request_id(tiny_app):
    resp = TestClient(tiny_app).get("/items/42")

    assert resp.status_code == 200
    request_id = resp.headers["X-Request-ID"]
    assert request_id
    # 端点里通过 contextvar 能拿到同一个 id
    assert resp.json()["request_id"] == request_id


def test_middleware_reuses_incoming_request_id(tiny_app):
    resp = TestClient(tiny_app).get(
        "/items/42", headers={"X-Request-ID": "trace-abc"}
    )

    assert resp.headers["X-Request-ID"] == "trace-abc"
    assert resp.json()["request_id"] == "trace-abc"


def test_middleware_emits_structured_access_log(tiny_app, caplog):
    with caplog.at_level(logging.INFO, logger="app"):
        TestClient(tiny_app).get("/items/7", headers={"X-Request-ID": "trace-log"})

    records = [r for r in caplog.records if r.getMessage() == "http_request"]
    assert records, "缺少访问日志"
    fields = records[-1].fields
    assert fields["method"] == "GET"
    assert fields["path"] == "/items/7"
    assert fields["status"] == 200
    assert fields["duration_ms"] >= 0


def test_metrics_use_route_template_to_avoid_high_cardinality(tiny_app):
    client = TestClient(tiny_app)
    client.get("/items/1")
    client.get("/items/2")

    text = generate_latest().decode()
    assert (
        _metric_value(
            text,
            "http_requests_total",
            method="GET",
            path="/items/{item_id}",
            status="200",
        )
        >= 2
    )
    assert 'path="/items/1"' not in text
    assert 'path="/items/2"' not in text


def test_unhandled_exception_returns_json_without_stacktrace(tiny_app):
    client = TestClient(tiny_app, raise_server_exceptions=False)
    resp = client.get("/boom", headers={"X-Request-ID": "trace-boom"})

    assert resp.status_code == 500
    assert resp.json() == {"detail": "服务器内部错误", "request_id": "trace-boom"}
    assert resp.headers["X-Request-ID"] == "trace-boom"
    assert "secret-token" not in resp.text
    assert "Traceback" not in resp.text


# ------------------------------------------------------------- /metrics 接口


def test_metrics_endpoint_exposed_and_not_self_counted():
    client = TestClient(real_app)
    resp = client.get("/metrics")

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")
    assert "http_requests_total" in resp.text
    # 抓取本身不计入业务指标，避免自增噪声
    assert 'path="/metrics"' not in resp.text


def test_celery_and_llm_metrics_have_failure_branches():
    """指标口径：成功/失败都能区分，否则线上只能看到"总数"看不出异常"""
    from app.observability import CELERY_TASKS, LLM_CALLS

    LLM_CALLS.labels(status="error").inc()
    CELERY_TASKS.labels(task="parse_document", status="error").inc()

    text = generate_latest().decode()
    assert _metric_value(text, "llm_calls_total", status="error") >= 1
    assert (
        _metric_value(
            text, "celery_tasks_total", task="parse_document", status="error"
        )
        >= 1
    )
