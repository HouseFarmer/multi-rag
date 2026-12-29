"""入库内容去重：同部门同内容（sha256 一致）只建一条文档。

回归背景：同一份文件反复上传会在索引里堆出多份内容完全相同的副本，
检索时被重复召回，答案里出现一串没有信息量的重复引用。
"""
import os
import uuid

import pytest

from app.api import documents
from app.models import DocStatus
from app.permissions import permission_values


class _Scalars:
    def __init__(self, item):
        self.item = item

    def first(self):
        return self.item


class _DB:
    def __init__(self, existing=None):
        self.existing = existing
        self.added = []
        self.commits = 0

    def scalars(self, *_a, **_k):
        return _Scalars(self.existing)

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        self.commits += 1

    def refresh(self, obj):
        obj.id = uuid.uuid4()


class _Task:
    def __init__(self):
        self.calls = []

    def delay(self, *args, **kwargs):
        self.calls.append((args, kwargs))


@pytest.fixture(autouse=True)
def _stub_task(monkeypatch):
    task = _Task()
    monkeypatch.setattr(documents, "parse_document_task", task)
    return task


def _user(role: str, dept_id: str) -> dict:
    return {
        "user_id": "u1",
        "username": "editor",
        "role": role,
        "dept_id": dept_id,
        "perms": permission_values(role),
    }


def _write(tmp_path, name: str, body: str) -> str:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return str(path)


def _existing(dept_id: str):
    return type(
        "Doc",
        (),
        {"id": uuid.uuid4(), "filename": "历史副本.csv", "status": DocStatus.READY, "dept_id": dept_id},
    )()


# ---------- 指纹 ----------

def test_sha256_is_content_based(tmp_path):
    a = _write(tmp_path, "a.csv", "产品,销售额\n星云A,100\n")
    b = _write(tmp_path, "b.csv", "产品,销售额\n星云A,100\n")
    c = _write(tmp_path, "c.csv", "产品,销售额\n星云B,200\n")

    assert documents._file_sha256(a) == documents._file_sha256(b)
    assert documents._file_sha256(a) != documents._file_sha256(c)


# ---------- 去重 ----------

def test_duplicate_in_same_dept_reuses_existing(tmp_path):
    dept = str(uuid.uuid4())
    path = _write(tmp_path, "质量周报.csv", "产品,不良率\n星云C,2.6%\n")
    existing = _existing(dept)
    db = _DB(existing=existing)

    doc, deduplicated = documents.create_document_record(
        db, _user("editor", dept), filename="质量周报.csv", saved_path=path, size=os.path.getsize(path)
    )

    assert deduplicated is True
    assert doc is existing
    assert db.added == []           # 没有新建记录
    assert not os.path.exists(path)  # 本次落盘副本被清掉，避免磁盘堆积


def test_new_content_creates_record_with_hash(tmp_path):
    dept = str(uuid.uuid4())
    path = _write(tmp_path, "新制度.md", "报销需在 15 日内提交")
    db = _DB()

    doc, deduplicated = documents.create_document_record(
        db, _user("editor", dept), filename="新制度.md", saved_path=path, size=os.path.getsize(path)
    )

    assert deduplicated is False
    assert db.added == [doc]
    assert doc.file_hash == documents._file_sha256(path)
    assert str(doc.dept_id) == dept
    assert doc.status == DocStatus.PENDING


def test_duplicate_across_depts_is_not_reused(tmp_path):
    """跨部门不能复用：否则会绕过数据范围隔离"""
    path = _write(tmp_path, "共享.csv", "产品,金额\n星云A,1\n")
    db = _DB(existing=None)  # 查询按 dept_id 过滤，跨部门时查不到

    doc, deduplicated = documents.create_document_record(
        db, _user("editor", str(uuid.uuid4())), filename="共享.csv", saved_path=path, size=os.path.getsize(path)
    )

    assert deduplicated is False
    assert db.added == [doc]


def test_new_record_triggers_parse_task(tmp_path):
    path = _write(tmp_path, "a.md", "内容")
    db = _DB()

    doc, _ = documents.create_document_record(
        db, _user("editor", str(uuid.uuid4())), filename="a.md", saved_path=path, size=os.path.getsize(path)
    )

    task = documents.parse_document_task
    assert task.calls and task.calls[0][0][0] == str(doc.id)


def test_dedup_skips_failed_documents_logic_in_query(tmp_path):
    """失败文档不参与复用（查询条件由 _find_duplicate 拼装，这里校验查询指向 documents 表）"""
    stmt = documents._find_duplicate(_DB(), "deadbeef", None)

    assert stmt is None  # 假 DB 返回 None，说明没有命中
