"""图谱接口测试：可见范围过滤 + 唯一的组装实现（无 N+1）。"""
import uuid
from types import SimpleNamespace

from app.api import graph as graph_api
from app.graph import build_graph
from app.models import KGEdge


class _Rows:
    def __init__(self, rows=()):
        self._rows = list(rows)

    def all(self):
        return self._rows


class _Session:
    """按调用顺序依次返回预设结果，并记录调用次数"""

    def __init__(self, *responses):
        self._responses = list(responses)
        self.calls = []

    def scalars(self, stmt):
        self.calls.append(stmt)
        rows = self._responses.pop(0) if self._responses else []
        return _Rows(rows)

    def get(self, *_args):
        raise AssertionError("不应逐条查询文档（N+1）")


def _edge(doc_id, subject="A", relation="属于", obj="B"):
    return KGEdge(doc_id=doc_id, subject=subject, relation=relation, obj=obj)


# ---------- build_graph ----------

def test_build_graph_aggregates_duplicate_triples():
    doc_id = uuid.uuid4()
    db = _Session([_edge(doc_id), _edge(doc_id)], [SimpleNamespace(id=doc_id, filename="制度.pdf")])

    resp = build_graph(db)

    assert len(resp["edges"]) == 1
    assert resp["edges"][0] == {"source": "A", "target": "B", "relation": "属于", "weight": 2}
    assert {n["id"] for n in resp["nodes"]} == {"A", "B"}
    assert all(n["degree"] == 1 for n in resp["nodes"])
    assert resp["doc_titles"] == {str(doc_id): "制度.pdf"}


def test_build_graph_batches_document_titles_without_n_plus_1():
    """回归：旧实现每条边 db.get(Document)，边数越多查询越多"""
    d1, d2 = uuid.uuid4(), uuid.uuid4()
    edges = [_edge(d1), _edge(d2), _edge(d1, subject="C", obj="D")]
    db = _Session(
        edges,
        [SimpleNamespace(id=d1, filename="a.pdf"), SimpleNamespace(id=d2, filename="b.pdf")],
    )

    resp = build_graph(db)

    # 只有两次查询：一次取边，一次批量取文档（任何 db.get 调用都会被 _Session 断言失败）
    assert len(db.calls) == 2
    assert resp["doc_titles"] == {str(d1): "a.pdf", str(d2): "b.pdf"}


def test_build_graph_returns_empty_without_edges():
    db = _Session([])

    assert build_graph(db) == {"nodes": [], "edges": [], "doc_titles": {}}
    assert len(db.calls) == 1


def test_build_graph_with_empty_doc_ids_skips_query():
    db = _Session()

    resp = build_graph(db, doc_ids=[])

    assert resp == {"nodes": [], "edges": [], "doc_titles": {}}
    assert db.calls == []


# ---------- /api/graph ----------

def test_graph_filters_by_visible_documents_for_restricted_user():
    doc_id = uuid.uuid4()
    db = _Session([doc_id], [_edge(doc_id)], [SimpleNamespace(id=doc_id, filename="制度.pdf")])

    resp = graph_api.graph(
        doc_id=None, db=db, user={"user_id": "u1", "role": "editor", "dept_id": "dept-hr"}
    )

    # 先查可见文档，再查边，再批量查文档标题
    assert len(db.calls) == 3
    assert resp["edges"][0]["weight"] == 1


def test_graph_returns_empty_when_user_has_no_visible_document():
    db = _Session([])

    resp = graph_api.graph(
        doc_id=None, db=db, user={"user_id": "u1", "role": "editor", "dept_id": None}
    )

    assert resp == {"nodes": [], "edges": [], "doc_titles": {}}
    # 只查了一次可见文档，没有去查边
    assert len(db.calls) == 1


def test_graph_does_not_restrict_admin():
    doc_id = uuid.uuid4()
    db = _Session([_edge(doc_id)], [SimpleNamespace(id=doc_id, filename="制度.pdf")])

    resp = graph_api.graph(
        doc_id=None, db=db, user={"user_id": "u1", "role": "admin", "dept_id": None}
    )

    assert len(db.calls) == 2
    assert resp["edges"]
