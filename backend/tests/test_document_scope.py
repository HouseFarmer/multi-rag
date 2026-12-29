"""数据范围测试：权限点回答"能不能删/看"，部门范围回答"能对哪一篇做"。

两块是正交的：部门 editor 有 doc:delete 权限点，但只能删本部门的文档；
公开文档（dept_id 为空）只允许管理员删。
"""
import io
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, UploadFile

from app.api import documents
from app.models import DocStatus

EDITOR = {"user_id": "u1", "username": "hr", "role": "editor", "dept_id": "dept-hr"}
ADMIN = {"user_id": "u0", "username": "admin", "role": "admin", "dept_id": None}


class _FakeDB:
    def __init__(self, doc=None):
        self.doc = doc
        self.added = None
        self.deleted: list = []
        self.commits = 0
        self.executed = 0

    def get(self, _model, _pk):
        return self.doc

    def execute(self, _stmt):
        self.executed += 1

    def scalars(self, *_a, **_k):
        # 内容去重查询：用例传的都是新内容，等价于"没有命中重复文档"
        return _NoDuplicate()

    def delete(self, obj):
        self.deleted.append(obj)

    def commit(self):
        self.commits += 1

    def add(self, obj):
        self.added = obj

    def refresh(self, obj):
        obj.id = uuid.uuid4()


def _doc(dept_id: str | None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        filename="制度.pdf",
        file_path="/data/uploads/not-exists.pdf",
        mime_type="application/pdf",
        dept_id=dept_id,
        status=DocStatus.READY,
        chunk_count=3,
        error_message=None,
    )


@pytest.fixture
def stub_side_effects(monkeypatch, tmp_path):
    """向量索引删除与 Celery 入队都不真跑"""
    monkeypatch.setattr(documents, "delete_by_doc", lambda _doc_id: None)
    monkeypatch.setattr(documents.settings, "upload_dir", str(tmp_path))
    monkeypatch.setattr(documents.parse_document_task, "delay", lambda *a, **k: None)


# ---------- 删除：权限点 + 部门范围 ----------

def test_editor_deletes_document_of_own_dept(stub_side_effects):
    db = _FakeDB(_doc("dept-hr"))

    out = documents.delete_document(str(db.doc.id), db=db, user=EDITOR)

    assert out["filename"] == "制度.pdf"
    assert db.deleted == [db.doc]
    assert db.commits == 1


def test_editor_cannot_delete_other_dept_document(stub_side_effects):
    db = _FakeDB(_doc("dept-finance"))

    with pytest.raises(HTTPException) as exc:
        documents.delete_document(str(db.doc.id), db=db, user=EDITOR)

    assert exc.value.status_code == 403
    assert "本部门" in exc.value.detail
    # 越权时不能已经删掉索引
    assert db.executed == 0


def test_editor_cannot_delete_public_document(stub_side_effects):
    db = _FakeDB(_doc(None))

    with pytest.raises(HTTPException) as exc:
        documents.delete_document(str(db.doc.id), db=db, user=EDITOR)

    assert exc.value.status_code == 403
    assert "管理员" in exc.value.detail


def test_admin_deletes_public_document(stub_side_effects):
    db = _FakeDB(_doc(None))

    documents.delete_document(str(db.doc.id), db=db, user=ADMIN)

    assert db.deleted == [db.doc]


def test_delete_missing_document_returns_404(stub_side_effects):
    with pytest.raises(HTTPException) as exc:
        documents.delete_document("nope", db=_FakeDB(None), user=ADMIN)
    assert exc.value.status_code == 404


# ---------- 单个文档元信息：同样受部门范围约束 ----------

def test_editor_cannot_read_other_dept_document_status():
    db = _FakeDB(_doc("dept-finance"))

    with pytest.raises(HTTPException) as exc:
        documents.document_status(str(db.doc.id), db=db, user=EDITOR)

    assert exc.value.status_code == 403


def test_editor_can_read_public_document_status():
    db = _FakeDB(_doc(None))

    assert documents.document_status(str(db.doc.id), db=db, user=EDITOR)["chunk_count"] == 3


# ---------- 上传：dept:assign 决定能否指定归属部门 ----------

def test_upload_without_assign_permission_falls_back_to_own_dept(stub_side_effects):
    db = _FakeDB()
    file = UploadFile(filename="a.txt", file=io.BytesIO(b"hello"))

    out = documents.upload(file=file, dept_id="dept-finance", db=db, user=EDITOR)

    # 前端传了别的部门也会被忽略
    assert db.added.dept_id == "dept-hr"
    assert db.added.status == DocStatus.PENDING
    assert out["doc_id"]


def test_upload_with_assign_permission_keeps_requested_dept(stub_side_effects):
    db = _FakeDB()
    file = UploadFile(filename="a.txt", file=io.BytesIO(b"hello"))

    documents.upload(file=file, dept_id="dept-finance", db=db, user=ADMIN)

    assert db.added.dept_id == "dept-finance"


def test_admin_upload_without_dept_is_public(stub_side_effects):
    db = _FakeDB()
    file = UploadFile(filename="a.txt", file=io.BytesIO(b"hello"))

    documents.upload(file=file, dept_id=None, db=db, user=ADMIN)

    assert db.added.dept_id is None


class _NoDuplicate:
    def first(self):
        return None

