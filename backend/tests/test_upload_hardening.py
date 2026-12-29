"""上传硬化：类型白名单、流式大小上限、文件名净化、失败不留半成品。"""
import io
import os
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, UploadFile

from app.api import documents
from app.models import DocStatus

ADMIN = {"user_id": "u0", "username": "admin", "role": "admin", "dept_id": None}


class _FakeDB:
    def __init__(self):
        self.added = None
        self.commits = 0

    def add(self, obj):
        self.added = obj

    def commit(self):
        self.commits += 1

    def refresh(self, obj):
        obj.id = uuid.uuid4()

    def scalars(self, *_a, **_k):
        # 内容去重查询：这些用例都传新内容，等价于"没有命中重复文档"
        return _NoDuplicate()

    def execute(self, *_a, **_k):
        return None


class _NoDuplicate:
    def first(self):
        return None


@pytest.fixture
def upload_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(documents.settings, "upload_dir", str(tmp_path))
    monkeypatch.setattr(documents.parse_document_task, "delay", lambda *a, **k: None)
    return tmp_path


def _file(content: bytes = b"hello", filename: str = "制度.pdf") -> UploadFile:
    return UploadFile(filename=filename, file=io.BytesIO(content))


def _stored_files(tmp_path):
    return [p.name for p in tmp_path.iterdir() if p.is_file()]


# ---------- 类型白名单 ----------

@pytest.mark.parametrize("name", ["a.exe", "a.sh", "a.zip", "a"])
def test_rejects_unsupported_type(upload_dir, name):
    db = _FakeDB()

    with pytest.raises(HTTPException) as exc:
        documents.upload(file=_file(filename=name), dept_id=None, db=db, user=ADMIN)

    assert exc.value.status_code == 400
    assert _stored_files(upload_dir) == []
    assert db.added is None


def test_accepts_whitelisted_extension_case_insensitively(upload_dir):
    db = _FakeDB()

    documents.upload(file=_file(filename="报告.PDF"), dept_id=None, db=db, user=ADMIN)

    assert db.added.filename == "报告.PDF"
    assert db.added.status == DocStatus.PENDING


# ---------- 大小上限 ----------

def test_rejects_oversized_file_and_removes_partial(upload_dir, monkeypatch):
    monkeypatch.setattr(documents.settings, "max_upload_mb", 1)
    db = _FakeDB()
    big = b"x" * (1024 * 1024 + 10)

    with pytest.raises(HTTPException) as exc:
        documents.upload(file=_file(big), dept_id=None, db=db, user=ADMIN)

    assert exc.value.status_code == 413
    # 半成品必须清掉，否则磁盘会被恶意请求慢慢占满
    assert _stored_files(upload_dir) == []
    assert db.added is None


def test_rejects_empty_file(upload_dir):
    db = _FakeDB()

    with pytest.raises(HTTPException) as exc:
        documents.upload(file=_file(b""), dept_id=None, db=db, user=ADMIN)

    assert exc.value.status_code == 400
    assert _stored_files(upload_dir) == []


def test_records_actual_size(upload_dir):
    db = _FakeDB()
    content = b"a" * 4096

    documents.upload(file=_file(content), dept_id=None, db=db, user=ADMIN)

    assert db.added.size_bytes == len(content)


# ---------- 文件名净化 ----------

def test_strips_path_from_filename(upload_dir):
    db = _FakeDB()

    documents.upload(
        file=_file(filename="../../etc/passwd.pdf"), dept_id=None, db=db, user=ADMIN
    )

    assert db.added.filename == "passwd.pdf"
    # 落盘名与用户文件名解耦，且仍在 upload_dir 内
    saved = db.added.file_path
    assert os.path.dirname(saved) == str(upload_dir)
    assert os.path.basename(saved) != "passwd.pdf"


def test_windows_style_path_is_stripped(upload_dir):
    db = _FakeDB()

    documents.upload(
        file=_file(filename=r"C:\Users\x\制度.pdf"), dept_id=None, db=db, user=ADMIN
    )

    assert db.added.filename == "制度.pdf"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("a\nb.pdf", "ab.pdf"),
        ("  x.pdf  ", "x.pdf"),
        ("", "unnamed"),
        (None, "unnamed"),
        ("y" * 300 + ".pdf", ("y" * 300 + ".pdf")[:200]),
    ],
)
def test_safe_filename(raw, expected):
    assert documents._safe_filename(raw) == expected


def test_upload_logs_structured_event(upload_dir, caplog):
    import logging

    db = _FakeDB()
    with caplog.at_level(logging.INFO, logger="app"):
        documents.upload(file=_file(), dept_id=None, db=db, user=ADMIN)

    records = [r for r in caplog.records if r.getMessage() == "document_uploaded"]
    assert records
    assert records[-1].fields["filename"] == "制度.pdf"
    assert records[-1].fields["size_bytes"] == 5
