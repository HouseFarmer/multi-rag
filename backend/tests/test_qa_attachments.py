"""对话附件：类型/数量/大小限制、解析产物形状、失败不拖垮整轮问答、入库权限。

这一层是"多模态对话"的入口，权限与限额都必须和文档上传保持一致，
否则前端能绕过白名单或把接口当成免费的文件解析器。
"""
import io
import uuid

import pytest
from fastapi import HTTPException, UploadFile

from app import attachments
from app.api import qa
from app.config import settings
from app.permissions import Permission, permission_values


@pytest.fixture(autouse=True)
def _upload_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
    monkeypatch.setattr(settings, "chat_attach_max_files", 3)
    monkeypatch.setattr(settings, "chat_attach_max_mb", 1)
    return tmp_path


def _file(content: bytes, filename: str) -> UploadFile:
    return UploadFile(filename=filename, file=io.BytesIO(content))


def _csv(name: str = "销售.csv", body: str = "产品,季度,销售额\n星云A,2026Q1,1280000\n") -> UploadFile:
    return _file(body.encode("utf-8"), name)


def _stored(tmp_path):
    return [p.name for p in tmp_path.iterdir() if p.is_file()]


# ---------- 限额与白名单 ----------

def test_rejects_unsupported_extension(_upload_dir):
    with pytest.raises(HTTPException) as exc:
        attachments.prepare([_file(b"x", "evil.exe")], "问题")

    assert exc.value.status_code == 400
    assert _stored(_upload_dir) == []


def test_rejects_too_many_files(_upload_dir):
    files = [_csv(f"表{i}.csv") for i in range(4)]

    with pytest.raises(HTTPException) as exc:
        attachments.prepare(files, "问题")

    assert exc.value.status_code == 400
    assert "最多" in exc.value.detail


def test_rejects_oversized_attachment_and_cleans_up(_upload_dir):
    big = b"a" * (1024 * 1024 + 10)

    with pytest.raises(HTTPException) as exc:
        attachments.prepare([_file(big, "大文件.csv")], "问题")

    assert exc.value.status_code == 413
    assert _stored(_upload_dir) == []


def test_rejects_empty_attachment(_upload_dir):
    with pytest.raises(HTTPException) as exc:
        attachments.prepare([_file(b"", "空.csv")], "问题")

    assert exc.value.status_code == 400


def test_rejects_missing_files(_upload_dir):
    with pytest.raises(HTTPException) as exc:
        attachments.prepare([], "问题")

    assert exc.value.status_code == 400


# ---------- 解析产物 ----------

def test_csv_attachment_becomes_citable_candidate(_upload_dir):
    prepared = attachments.prepare([_csv()], "星云A 的销售额是多少？")

    cand = prepared.candidates[0]
    assert cand["chunk_id"].startswith(attachments.CHUNK_PREFIX)
    assert cand["kind"] == "attachment"
    assert cand["attachment"] == "销售.csv"
    assert cand["filename"].startswith("附件")
    assert cand["doc_id"] is None  # 附件没有文档记录，前端据此不弹 PDF 预览
    assert "1280000" in cand["content"]
    assert 0 <= cand["rerank_score"] <= 1  # 附件带词法分，供置信度与前端展示
    assert prepared.metas[0]["ok"] is True
    # 默认不入库：解析完临时文件要清掉
    assert _stored(_upload_dir) == []


def test_keep_files_preserves_upload_for_kb(_upload_dir):
    prepared = attachments.prepare([_csv()], "销售额", keep_files=True)

    assert len(prepared.saved) == 1
    assert len(_stored(_upload_dir)) == 1


def test_broken_attachment_does_not_block_others(_upload_dir):
    # 坏 xlsx（不是 zip 包）解析必然失败，但不能连累同批的 CSV
    prepared = attachments.prepare(
        [_file(b"not a zip", "坏的.xlsx"), _csv("好的.csv")], "销售额"
    )

    assert prepared.metas[0]["ok"] is False
    assert prepared.metas[0]["error"]
    assert prepared.metas[1]["ok"] is True
    assert prepared.candidates  # 好的附件照常参与回答
    assert _stored(_upload_dir) == []  # 失败与成功的临时文件都被清理


def test_attachment_chunks_are_ranked_by_question_relevance(_upload_dir):
    body = "产品,说明\n星云A,销售额 1280000\n星云B,库存 300\n"
    prepared = attachments.prepare([_file(body.encode(), "混合.csv")], "星云A 销售额")

    texts = [c["content"] for c in prepared.candidates]
    assert any("1280000" in t for t in texts)


# ---------- 接口层：入库权限 ----------

class _FakeScalars:
    def all(self):
        return []


class _FakeDB:
    def __init__(self):
        self.added = []
        self.commits = 0

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        self.commits += 1

    def refresh(self, obj):
        obj.id = uuid.uuid4()

    def execute(self, *_a, **_k):
        return None

    def scalars(self, *_a, **_k):
        return _FakeScalars()


def _user(role: str) -> dict:
    return {
        "user_id": "u1",
        "username": "hr",
        "role": role,
        "dept_id": str(uuid.uuid4()),
        "perms": permission_values(role),
    }


def test_save_to_kb_requires_upload_permission(monkeypatch):
    def _fail(*_a, **_k):
        raise AssertionError("没有权限时不应该开始解析附件")

    monkeypatch.setattr(attachments, "prepare", _fail)

    with pytest.raises(HTTPException) as exc:
        qa.ask_with_files(
            question="销售额",
            files=[_csv()],
            save_to_kb=True,
            user=_user("viewer"),  # viewer 没有 doc:upload
            db=_FakeDB(),
        )

    assert exc.value.status_code == 403
    assert Permission.DOC_UPLOAD.value in exc.value.detail


def test_attachments_are_cited_before_kb_results(monkeypatch):
    captured: dict = {}

    monkeypatch.setattr(
        qa, "_kb_candidates", lambda question, user: [{"chunk_id": "kb-1", "doc_id": "d1", "filename": "制度.pdf", "content": "知识库内容", "confidence": 0.8}]
    )
    monkeypatch.setattr(
        qa,
        "_respond",
        lambda question, candidates, sources, user, db, extra_meta=None: captured.update(
            {"candidates": candidates, "sources": sources, "meta": extra_meta}
        )
        or "ok",
    )

    out = qa.ask_with_files(
        question="星云A 的销售额是多少？",
        files=[_csv()],
        save_to_kb=False,
        user=_user("editor"),
        db=_FakeDB(),
    )

    assert out == "ok"
    assert captured["candidates"][0]["kind"] == "attachment"
    assert captured["candidates"][-1]["chunk_id"] == "kb-1"
    assert captured["sources"][0]["kind"] == "attachment"
    assert captured["meta"]["attachments"][0]["name"] == "销售.csv"


def test_kb_failure_still_answers_with_attachments(monkeypatch):
    captured: dict = {}

    def _broken(_q, _u):
        raise RuntimeError("向量库挂了")

    monkeypatch.setattr(qa, "_kb_candidates", _broken)
    monkeypatch.setattr(
        qa,
        "_respond",
        lambda question, candidates, sources, user, db, extra_meta=None: captured.update(
            {"candidates": candidates}
        )
        or "ok",
    )

    qa.ask_with_files(
        question="销售额",
        files=[_csv()],
        save_to_kb=False,
        user=_user("editor"),
        db=_FakeDB(),
    )

    assert captured["candidates"]  # 附件内容仍可回答
    assert all(c["kind"] == "attachment" for c in captured["candidates"])


def test_save_to_kb_creates_document_records(monkeypatch):
    created: list[dict] = []
    captured: dict = {}

    def _fake_create(db, user, *, filename, saved_path, size, mime_type=None, dept_id=None):
        item = type(
            "Doc",
            (),
            {"id": uuid.uuid4(), "filename": filename, "status": "pending"},
        )()
        created.append({"filename": filename, "path": saved_path, "size": size})
        return item, False

    monkeypatch.setattr(qa, "create_document_record", _fake_create)
    monkeypatch.setattr(qa, "_kb_candidates", lambda q, u: [])
    monkeypatch.setattr(
        qa,
        "_respond",
        lambda question, candidates, sources, user, db, extra_meta=None: captured.update(meta=extra_meta) or "ok",
    )

    qa.ask_with_files(
        question="销售额",
        files=[_csv()],
        save_to_kb=True,
        user=_user("editor"),  # editor 有 doc:upload
        db=_FakeDB(),
    )

    assert created[0]["filename"] == "销售.csv"
    assert captured["meta"]["saved_docs"][0]["status"] == "pending"


def test_overall_confidence_takes_best_score():
    # 去重会移除"检索 Top1 副本"，所以置信度必须取所有候选里的最高分，而不是只看 Top1
    assert qa._overall_confidence([{"rerank_score": 0.62}]) == 0.62
    assert qa._overall_confidence([{"confidence": 0.4}, {"rerank_score": 0.9}]) == 0.9
    assert qa._overall_confidence([{"confidence": 0.55}, {"content": "无分数"}]) == 0.55
    assert qa._overall_confidence([]) == 0.0


# ---------- 引用去重 ----------

def test_merge_drops_duplicate_content_keeps_attachment():
    attachment = {"chunk_id": "att:1:0", "kind": "attachment", "content": "| 产品 | 不良率 |\n| 星云C | 2.6% |"}
    # 同一份内容又被知识库召回（换行/多空格不同也应判为重复）
    kb_dup = {"chunk_id": "kb-9", "doc_id": "d9", "content": "| 产品 | 不良率 |  | 星云C | 2.6% |"}
    kb_other = {"chunk_id": "kb-10", "doc_id": "d10", "content": "完全不同的制度条文"}

    merged = qa._merge_candidates([attachment], [kb_dup, kb_other])

    assert [c["chunk_id"] for c in merged] == ["att:1:0", "kb-10"]


def test_merge_ignores_whitespace_differences():
    a = {"chunk_id": "att:1:0", "content": "主轴  转速\n6000 rpm"}
    b = {"chunk_id": "kb-1", "content": "主轴 转速 6000 rpm"}

    assert len(qa._merge_candidates([a], [b])) == 1


def test_merge_keeps_distinct_chunks_in_order():
    merged = qa._merge_candidates(
        [{"chunk_id": "att:1:0", "content": "甲"}], [{"chunk_id": "kb-1", "content": "乙"}]
    )

    assert [c["chunk_id"] for c in merged] == ["att:1:0", "kb-1"]


def test_merge_falls_back_to_chunk_id_for_empty_content():
    merged = qa._merge_candidates(
        [{"chunk_id": "a1", "content": ""}, {"chunk_id": "a2", "content": ""}], []
    )

    assert [c["chunk_id"] for c in merged] == ["a1", "a2"]


def test_merge_ignores_auto_table_titles():
    """历史数据里表格标题带落盘 uuid，同一份内容会因此哈希不同——必须忽略标题行"""
    attachment = {"chunk_id": "att:1:0", "kind": "attachment", "content": "[表格: CSV 表格]\n| 产品 | 不良率 |\n| 星云C | 2.6% |"}
    kb_copy = {"chunk_id": "kb-1", "doc_id": "d1", "content": "[表格: 9f2c1d.csv]\n| 产品 | 不良率 |\n| 星云C | 2.6% |"}

    merged = qa._merge_candidates([attachment], [kb_copy])

    assert [c["chunk_id"] for c in merged] == ["att:1:0"]
