"""Celery 任务可靠性：失败必须抛出并落库，不能让"返回 error 字符串"被记成成功。"""
import uuid
from types import SimpleNamespace

import pytest

from app import tasks
from app.celery_app import celery
from app.models import DocStatus
from app.tasks import PermanentTaskError


class _FakeSession:
    def __init__(self, doc):
        self.doc = doc
        self.commits = 0
        self.rollbacks = 0
        self.closed = 0

    def get(self, _model, _pk):
        return self.doc

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed += 1


def _doc(status=DocStatus.PENDING, error=None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        filename="制度.pdf",
        file_path="/data/uploads/制度.pdf",
        dept_id=None,
        chunk_count=0,
        status=status,
        error_message=error,
    )


@pytest.fixture
def task_ctx(monkeypatch):
    """替换为内存 session，并让 index_document 的行为可注入"""
    state = {"doc": _doc(), "result": 5, "exc": None}

    def fake_index(_db, doc):
        if state["exc"] is not None:
            raise state["exc"]
        doc.status = DocStatus.READY
        return state["result"]

    session = _FakeSession(None)
    monkeypatch.setattr(tasks, "SessionLocal", lambda: session)
    monkeypatch.setattr(tasks, "index_document", fake_index)
    session.doc = state["doc"]
    state["session"] = session
    return state


def _call(doc_id="doc-1", **request_kwargs):
    """直接调用任务体；request 上下文用 push_request 模拟重试次数"""
    if request_kwargs:
        tasks.parse_document_task.push_request(**request_kwargs)
    try:
        return tasks.parse_document_task(doc_id)
    finally:
        if request_kwargs:
            tasks.parse_document_task.pop_request()


# ---------- 成功路径 ----------

def test_success_returns_chunk_count_and_clears_error(task_ctx):
    task_ctx["doc"].error_message = "上一轮失败"

    out = _call()

    assert out == "parsed 5 chunks"
    assert task_ctx["doc"].status == DocStatus.READY
    # 重试成功后不能留着上一轮的错误，否则前端一直显示失败原因
    assert task_ctx["doc"].error_message is None
    assert task_ctx["session"].closed == 1


# ---------- 失败路径 ----------

def test_failure_reraises_so_celery_marks_it_failed(task_ctx):
    """回归：以前 return f"error: {e}"，Celery 记成功，告警与重试全部失效"""
    task_ctx["exc"] = RuntimeError("embedding 接口超时")

    with pytest.raises(RuntimeError, match="embedding 接口超时"):
        _call()

    assert task_ctx["session"].rollbacks == 1


def test_first_failure_back_to_pending_for_retry(task_ctx):
    task_ctx["exc"] = RuntimeError("qdrant 连接失败")

    with pytest.raises(RuntimeError):
        _call(retries=0, id="task-1")

    doc = task_ctx["doc"]
    assert doc.status == DocStatus.PENDING  # 等待重试，不能显示"失败"
    assert "qdrant 连接失败" in doc.error_message


def test_last_attempt_marks_failed_with_reason(task_ctx):
    task_ctx["exc"] = RuntimeError("qdrant 连接失败")

    with pytest.raises(RuntimeError):
        _call(retries=tasks.settings.celery_max_retries, id="task-1")

    doc = task_ctx["doc"]
    assert doc.status == DocStatus.FAILED
    assert "RuntimeError" in doc.error_message


def test_permanent_error_fails_immediately(task_ctx):
    task_ctx["exc"] = PermanentTaskError("未解析出可用文本块")

    with pytest.raises(PermanentTaskError):
        _call(retries=0, id="task-1")

    assert task_ctx["doc"].status == DocStatus.FAILED
    assert "未解析出可用文本块" in task_ctx["doc"].error_message


def test_error_message_is_truncated(task_ctx):
    task_ctx["exc"] = RuntimeError("x" * 2000)

    with pytest.raises(RuntimeError):
        _call(retries=tasks.settings.celery_max_retries, id="task-1")

    assert len(task_ctx["doc"].error_message) <= 500


def test_missing_document_returns_quietly(task_ctx):
    task_ctx["session"].doc = None

    assert _call() == "doc not found"


# ---------- Celery 配置 ----------

def test_celery_is_configured_for_at_least_once_delivery():
    conf = celery.conf
    assert conf.task_acks_late is True
    assert conf.task_reject_on_worker_lost is True
    assert conf.worker_prefetch_multiplier == 1


def test_celery_has_time_limits_and_retries():
    conf = celery.conf
    assert conf.task_soft_time_limit == tasks.settings.celery_soft_time_limit
    assert conf.task_time_limit == tasks.settings.celery_time_limit
    assert tasks.parse_document_task.max_retries == tasks.settings.celery_max_retries
    assert conf.broker_connection_retry_on_startup is True
