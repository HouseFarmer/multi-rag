"""索引链路测试：分批嵌入、重新解析清理旧数据、向量数量不匹配不再静默截断。"""
import uuid
from types import SimpleNamespace

import pytest

from app import embedding, tasks
from app import vectorstore as vs
from app.models import Chunk, DocStatus, KGEdge
from app.parser import ParsedChunk


# ---------- 测试替身 ----------

class _DeleteQuery:
    def __init__(self):
        self.deleted = False

    def filter(self, *_args, **_kwargs):
        return self

    def delete(self, synchronize_session=False):
        self.deleted = True
        return 1


class _FakeSession:
    def __init__(self):
        self.queried = []
        self.added = []
        self.commits = 0
        self.flushes = 0

    def query(self, model):
        q = _DeleteQuery()
        self.queried.append((model, q))
        return q

    def add_all(self, rows):
        self.added.extend(rows)

    def flush(self):
        self.flushes += 1

    def commit(self):
        self.commits += 1


def _doc(**overrides):
    doc = SimpleNamespace(
        id=uuid.uuid4(),
        filename="制度.pdf",
        file_path="/data/uploads/制度.pdf",
        dept_id=None,
        chunk_count=0,
        status=None,
    )
    for key, value in overrides.items():
        setattr(doc, key, value)
    return doc


def _chunks(n: int) -> list[ParsedChunk]:
    return [ParsedChunk(text=f"第{i}块内容", page_no=i + 1) for i in range(n)]


@pytest.fixture
def pipeline(monkeypatch):
    """拦截解析、嵌入与写入，记录调用顺序与批次大小"""
    state = {
        "events": [],
        "embed_calls": [],
        "upserts": [],
        "deleted": [],
        "triples": [],
        "chunks": _chunks(5),
        "embed_delta": 0,  # 负值表示故意少返回向量，模拟服务异常
    }

    def fake_embed(texts):
        state["events"].append("embed")
        state["embed_calls"].append(len(texts))
        n = len(texts) + state["embed_delta"]
        return [[0.1, 0.2] for _ in range(max(n, 0))]

    def fake_upsert(records):
        state["events"].append("upsert")
        state["upserts"].extend(records)

    def fake_delete_by_doc(doc_id):
        state["events"].append("delete_index")
        state["deleted"].append(doc_id)

    fake_vs = SimpleNamespace(delete_by_doc=fake_delete_by_doc, upsert_chunks=fake_upsert)

    monkeypatch.setattr(tasks, "parse_document", lambda _path: list(state["chunks"]))
    monkeypatch.setattr(tasks, "chunk_texts", lambda parsed, _size, _overlap: list(parsed))
    monkeypatch.setattr(tasks, "embed_texts", fake_embed)
    monkeypatch.setattr(tasks, "vs", fake_vs)
    monkeypatch.setattr(tasks, "save_triples", lambda _db, _doc_id, text: state["triples"].append(text))
    monkeypatch.setattr(tasks.settings, "embed_batch_size", 2)
    return state


# ---------- index_document ----------

def test_index_document_embeds_and_writes_in_batches(pipeline):
    db = _FakeSession()
    doc = _doc()

    count = tasks.index_document(db, doc)

    assert count == 5
    assert pipeline["embed_calls"] == [2, 2, 1]
    assert len(pipeline["upserts"]) == 5
    assert [r["content"] for r in pipeline["upserts"]] == [c.text for c in pipeline["chunks"]]
    assert [row.seq for row in db.added] == [0, 1, 2, 3, 4]
    assert len({r["point_id"] for r in pipeline["upserts"]}) == 5
    assert doc.chunk_count == 5
    assert doc.status == DocStatus.READY
    assert db.commits == 1


def test_index_document_resets_old_index_before_writing(pipeline):
    """回归：重复解析以前不清理旧向量与切块，会残留孤儿数据"""
    db = _FakeSession()
    doc = _doc()

    tasks.index_document(db, doc)

    # 先清理，再写入
    assert pipeline["events"][0] == "delete_index"
    assert pipeline["deleted"] == [str(doc.id)]
    assert [model for model, _ in db.queried] == [Chunk, KGEdge]
    assert all(q.deleted for _, q in db.queried)
    assert db.flushes == 1


def test_index_document_raises_when_vector_count_mismatch(pipeline):
    """回归：旧实现 zip 静默截断，少写块也报成功"""
    pipeline["embed_delta"] = -2
    db = _FakeSession()
    doc = _doc()

    with pytest.raises(RuntimeError, match="嵌入结果数量不匹配"):
        tasks.index_document(db, doc)

    assert pipeline["upserts"] == []
    assert db.added == []
    assert doc.status is None  # 状态由任务层置为 FAILED


def test_index_document_rejects_empty_document(pipeline):
    pipeline["chunks"] = []
    db = _FakeSession()
    doc = _doc()

    with pytest.raises(RuntimeError, match="未解析出可用文本块"):
        tasks.index_document(db, doc)

    # 空文档不应该先把旧索引删掉
    assert pipeline["deleted"] == []


def test_index_document_caps_graph_extraction(pipeline):
    pipeline["chunks"] = _chunks(15)
    db = _FakeSession()

    tasks.index_document(db, _doc())

    assert len(pipeline["triples"]) == 10


# ---------- embedding.embed_texts ----------

def test_embed_texts_splits_batches_and_keeps_order(monkeypatch):
    calls = []

    class _Embeddings:
        def create(self, model, input):  # noqa: A002 - 与 SDK 参数名保持一致
            calls.append(list(input))
            # 故意逆序返回，验证按 index 排序
            data = [SimpleNamespace(index=i, embedding=[float(i)]) for i in range(len(input))]
            return SimpleNamespace(data=data[::-1])

    monkeypatch.setattr(embedding, "_client", SimpleNamespace(embeddings=_Embeddings()))

    vectors = embedding.embed_texts(["a", "b", "c", "d", "e"], batch_size=2)

    assert calls == [["a", "b"], ["c", "d"], ["e"]]
    assert [v[0] for v in vectors] == [0.0, 1.0, 0.0, 1.0, 0.0]


def test_embed_texts_handles_empty_input(monkeypatch):
    monkeypatch.setattr(embedding, "_client", SimpleNamespace(embeddings=None))
    assert embedding.embed_texts([]) == []


# ---------- vectorstore.upsert_chunks ----------

class _FakeQdrant:
    def __init__(self):
        self.calls = []

    def upsert(self, collection_name, points):
        self.calls.append((collection_name, points))


def test_upsert_chunks_uses_single_bulk_call(monkeypatch):
    fake_qdrant = _FakeQdrant()
    actions = []
    monkeypatch.setattr(vs, "qdrant", fake_qdrant)
    monkeypatch.setattr(vs, "es_bulk", lambda _es, acts: actions.extend(acts))

    records = [
        {
            "point_id": f"p{i}",
            "vector": [0.1, 0.2],
            "content": f"内容{i}",
            "doc_id": "doc-1",
            "dept_id": "dept-hr",
            "filename": "制度.pdf",
            "page_no": i + 1,
        }
        for i in range(3)
    ]

    vs.upsert_chunks(records)

    assert len(fake_qdrant.calls) == 1
    collection, points = fake_qdrant.calls[0]
    assert collection == vs.COLLECTION
    assert [p.id for p in points] == ["p0", "p1", "p2"]
    assert points[0].payload["dept_id"] == "dept-hr"
    assert len(actions) == 3
    assert actions[0]["_index"] == vs.COLLECTION
    assert actions[0]["_source"]["chunk_id"] == "p0"


def test_upsert_chunks_skips_empty_batch(monkeypatch):
    fake_qdrant = _FakeQdrant()
    actions = []
    monkeypatch.setattr(vs, "qdrant", fake_qdrant)
    monkeypatch.setattr(vs, "es_bulk", lambda _es, acts: actions.extend(acts))

    vs.upsert_chunks([])

    assert fake_qdrant.calls == []
    assert actions == []
