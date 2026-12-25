"""操作审计：字段完整、越权留痕、写失败不影响业务、查询接口。"""
import json
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app import audit
from app.api import admin, auth, documents
from app.models import DocStatus
from app.observability import request_id_ctx

ADMIN = {"user_id": "u0", "username": "admin", "role": "admin", "dept_id": None}
EDITOR = {"user_id": "u1", "username": "hr", "role": "editor", "dept_id": "dept-hr"}


def _request(forwarded: str = "5.5.5.5") -> Request:
    return Request(
        {
            "type": "http",
            "headers": [(b"x-forwarded-for", forwarded.encode())],
            "client": ("9.9.9.9", 1),
        }
    )


# ---------- 写入字段 ----------

def test_record_writes_actor_action_and_detail(audit_sink):
    audit.record(
        "doc_delete",
        user={"user_id": "u1", "username": "hr"},
        target_type="document",
        target_id="doc-1",
        request=_request(),
        reason="other_dept",
    )

    entry = audit_sink[-1]
    assert entry.action == "doc_delete"
    assert entry.actor_id == "u1"
    assert entry.actor_username == "hr"
    assert entry.result == "success"
    assert entry.target_type == "document"
    assert entry.target_id == "doc-1"
    assert entry.client_ip == "5.5.5.5"
    assert json.loads(entry.detail)["reason"] == "other_dept"


def test_record_carries_request_id_for_log_correlation(audit_sink):
    token = request_id_ctx.set("trace-xyz")
    try:
        audit.record("login_success", actor_username="hr")
    finally:
        request_id_ctx.reset(token)

    assert audit_sink[-1].request_id == "trace-xyz"


def test_record_failure_does_not_break_business(monkeypatch):
    def broken():
        raise RuntimeError("db down")

    monkeypatch.setattr(audit, "_session_factory", broken)

    # 审计写失败不能让接口挂掉
    audit.record("doc_upload", actor_username="hr")


def test_record_without_user_leaves_actor_empty(audit_sink):
    audit.record("system_job", result="failed")

    entry = audit_sink[-1]
    assert entry.actor_id is None
    assert entry.actor_username is None
    assert entry.result == "failed"


def test_record_never_reads_orm_object_after_session_closed(monkeypatch):
    """回归：session 关闭后读 ORM 属性会 DetachedInstanceError，直接把登录打成 500"""

    class _ExplodingEntry:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def __getattr__(self, name):
            raise AssertionError(f"审计写完后不能再读 ORM 属性：{name}")

    monkeypatch.setattr(audit, "AuditLog", _ExplodingEntry)

    audit.record("login_success", actor_username="hr", target_id="doc-1")


# ---------- 关键业务动作留痕 ----------

class _DocDB:
    def __init__(self, doc):
        self.doc = doc
        self.deleted = []

    def get(self, _model, _pk):
        return self.doc

    def execute(self, _stmt):
        return None

    def delete(self, obj):
        self.deleted.append(obj)

    def commit(self):
        return None


def _doc(dept_id):
    return SimpleNamespace(
        id=uuid.uuid4(),
        filename="制度.pdf",
        file_path="/data/uploads/none.pdf",
        mime_type="application/pdf",
        dept_id=dept_id,
        status=DocStatus.READY,
        chunk_count=1,
        error_message=None,
    )


@pytest.fixture
def stub_delete(monkeypatch):
    monkeypatch.setattr(documents, "delete_by_doc", lambda _doc_id: None)


def test_denied_delete_is_audited(stub_delete, audit_sink):
    """合规要求：谁试图删别人的文档，必须查得到"""
    db = _DocDB(_doc("dept-finance"))

    with pytest.raises(HTTPException):
        documents.delete_document(str(db.doc.id), db=db, user=EDITOR, request=_request())

    assert audit_sink[-1].action == "doc_delete"
    assert audit_sink[-1].result == "denied"
    assert json.loads(audit_sink[-1].detail)["reason"] == "other_dept"


def test_successful_delete_is_audited(stub_delete, audit_sink):
    db = _DocDB(_doc("dept-hr"))

    documents.delete_document(str(db.doc.id), db=db, user=EDITOR, request=_request())

    assert audit_sink[-1].action == "doc_delete"
    assert audit_sink[-1].result == "success"
    assert audit_sink[-1].target_id == str(db.doc.id)


class _FakeRedis:
    def __init__(self):
        self.store = {}

    def get(self, key):
        return self.store.get(key)

    def incr(self, key):
        self.store[key] = str(int(self.store.get(key) or 0) + 1)
        return int(self.store[key])

    def expire(self, key, ttl):
        return True

    def ttl(self, key):
        return 60

    def delete(self, key):
        self.store.pop(key, None)

    def setex(self, key, ttl, value):
        self.store[key] = value


class _EmptyDB:
    def scalars(self, _stmt):
        return SimpleNamespace(first=lambda: None)


def test_failed_login_is_audited(monkeypatch, audit_sink):
    monkeypatch.setattr(auth, "_r", _FakeRedis())

    with pytest.raises(HTTPException) as exc:
        auth.login(
            auth.LoginReq(username="ghost", password="x"),
            request=_request(),
            db=_EmptyDB(),
        )

    assert exc.value.status_code == 401
    assert audit_sink[-1].action == "login_failed"
    assert audit_sink[-1].result == "denied"
    assert audit_sink[-1].actor_username == "ghost"


# ---------- 查询接口 ----------

class _RowsDB:
    def __init__(self, rows):
        self.rows = rows

    def scalars(self, _stmt):
        return SimpleNamespace(all=lambda: self.rows)


def test_operation_logs_returns_entries():
    row = SimpleNamespace(
        id=uuid.uuid4(),
        created_at=None,
        actor_username="hr",
        action="doc_delete",
        result="denied",
        target_type="document",
        target_id="doc-1",
        client_ip="1.1.1.1",
        request_id="trace-1",
        detail='{"reason": "other_dept"}',
    )

    out = admin.operation_logs(db=_RowsDB([row]), user=ADMIN, limit=10)

    assert out[0]["actor"] == "hr"
    assert out[0]["action"] == "doc_delete"
    assert out[0]["result"] == "denied"
    assert out[0]["request_id"] == "trace-1"


def test_viewing_qa_audit_is_itself_audited(audit_sink):
    admin.audit_logs(limit=5, db=_RowsDB([]), user=ADMIN)

    assert audit_sink[-1].action == "audit_view"
