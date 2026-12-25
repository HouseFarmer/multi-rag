"""部门可见范围回归测试：无部门的普通用户必须 fail-closed，不能看到全库。"""
import uuid

import pytest
from qdrant_client.models import IsEmptyCondition

from app.access import AccessScope, scope_for
from app.api import graph as graph_api
from app.api import qa
from app.models import KGEdge
from app.vectorstore import _bm25_dept_clause, _vector_filter


# ---------- scope_for ----------

def test_admin_is_unrestricted():
    scope = scope_for({"user_id": "u1", "role": "admin", "dept_id": None})
    assert scope.unrestricted is True
    assert scope.restricted is False


def test_user_with_dept_is_restricted_to_that_dept():
    scope = scope_for({"user_id": "u1", "role": "editor", "dept_id": "dept-hr"})
    assert scope.restricted is True
    assert scope.dept_id == "dept-hr"


def test_user_without_dept_is_restricted_not_unrestricted():
    """回归：以前 dept_id 为空会被当成"不过滤"，等于看全库"""
    for user in (
        {"user_id": "u1", "role": "editor", "dept_id": None},
        {"user_id": "u1", "role": "editor"},
        {},
        None,
    ):
        scope = scope_for(user)
        assert scope.restricted is True
        assert scope.dept_id is None


# ---------- Qdrant / ES 过滤条件 ----------

def test_vector_filter_is_none_only_for_unrestricted():
    assert _vector_filter(AccessScope(unrestricted=True)) is None


def test_vector_filter_restricted_with_dept_allows_own_dept_and_public():
    flt = _vector_filter(AccessScope(unrestricted=False, dept_id="dept-hr"))
    assert flt.must == [] or flt.must is None
    assert len(flt.should) == 2
    assert flt.should[0].key == "dept_id"
    assert flt.should[0].match.value == "dept-hr"
    assert isinstance(flt.should[1], IsEmptyCondition)


def test_vector_filter_restricted_without_dept_only_public():
    flt = _vector_filter(AccessScope(unrestricted=False, dept_id=None))
    assert flt is not None
    assert len(flt.must) == 1
    assert isinstance(flt.must[0], IsEmptyCondition)


def test_bm25_clause_matches_vector_semantics():
    assert _bm25_dept_clause(AccessScope(unrestricted=True)) is None

    with_dept = _bm25_dept_clause(AccessScope(unrestricted=False, dept_id="dept-hr"))
    assert with_dept["bool"]["should"][0] == {"term": {"dept_id": "dept-hr"}}
    assert with_dept["bool"]["minimum_should_match"] == 1

    public_only = _bm25_dept_clause(AccessScope(unrestricted=False, dept_id=None))
    assert public_only == {"bool": {"must_not": {"exists": {"field": "dept_id"}}}}


# ---------- /api/qa/ask 传给检索层的范围 ----------

class _Scalars:
    def __init__(self, rows=()):
        self._rows = list(rows)

    def all(self):
        return self._rows


class _FakeSession:
    def __init__(self):
        self.added = []

    def scalars(self, _stmt):
        return _Scalars()

    def execute(self, _stmt):
        return None

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        return None

    def refresh(self, obj):
        obj.id = uuid.uuid4()


@pytest.fixture
def captured_scope(monkeypatch):
    """拦截检索层，记录 qa.ask 实际传入的可见范围"""
    captured = {}

    def _fake_retrieve(question, qvec, scope):
        captured["scope"] = scope
        return []

    monkeypatch.setattr(qa, "embed_query", lambda _q: [0.0, 0.0])
    monkeypatch.setattr(qa, "hybrid_retrieve", _fake_retrieve)
    return captured


def test_ask_passes_restricted_scope_for_user_without_dept(captured_scope):
    qa.ask(
        qa.AskReq(question="年终奖怎么算"),
        user={"user_id": "u1", "role": "editor", "dept_id": None},
        db=_FakeSession(),
    )
    scope = captured_scope["scope"]
    assert scope.restricted is True
    assert scope.dept_id is None


def test_ask_passes_dept_scope_for_dept_user(captured_scope):
    qa.ask(
        qa.AskReq(question="年终奖怎么算"),
        user={"user_id": "u1", "role": "editor", "dept_id": "dept-hr"},
        db=_FakeSession(),
    )
    assert captured_scope["scope"] == AccessScope(unrestricted=False, dept_id="dept-hr")


def test_ask_passes_unrestricted_scope_for_admin(captured_scope):
    qa.ask(
        qa.AskReq(question="年终奖怎么算"),
        user={"user_id": "u1", "role": "admin", "dept_id": None},
        db=_FakeSession(),
    )
    assert captured_scope["scope"].unrestricted is True


# ---------- /api/graph 权限过滤 ----------

class _Query:
    def __init__(self, rows=()):
        self._rows = list(rows)
        self.filter_called = False

    def filter(self, *_args, **_kwargs):
        self.filter_called = True
        return self

    def limit(self, _n):
        return self

    def all(self):
        return self._rows


class _GraphSession(_FakeSession):
    def __init__(self, allowed_docs=()):
        super().__init__()
        self.allowed_docs = list(allowed_docs)
        self.query_obj = _Query()
        self.scalars_calls = 0

    def query(self, _model):
        return self.query_obj

    def scalars(self, _stmt):
        self.scalars_calls += 1
        return _Scalars(self.allowed_docs)


def test_graph_filters_edges_for_restricted_user():
    doc_id = uuid.uuid4()
    db = _GraphSession(allowed_docs=[doc_id])

    graph_api.graph(doc_id=None, db=db, user={"user_id": "u1", "role": "editor", "dept_id": "dept-hr"})

    assert db.scalars_calls == 1
    assert db.query_obj.filter_called is True


def test_graph_returns_empty_when_no_visible_document():
    db = _GraphSession(allowed_docs=[])

    resp = graph_api.graph(
        doc_id=None, db=db, user={"user_id": "u1", "role": "editor", "dept_id": None}
    )

    assert resp == {"nodes": [], "edges": []}
    # 无可见文档时直接返回，不查三元组
    assert db.query_obj.filter_called is False


def test_graph_does_not_filter_for_admin():
    db = _GraphSession(allowed_docs=[uuid.uuid4()])

    graph_api.graph(doc_id=None, db=db, user={"user_id": "u1", "role": "admin", "dept_id": None})

    assert db.scalars_calls == 0
    assert db.query_obj.filter_called is False


def test_graph_aggregates_edges_without_duplicates():
    edge = KGEdge(doc_id=uuid.uuid4(), subject="A", relation="属于", obj="B")
    db = _GraphSession(allowed_docs=[edge.doc_id])
    db.query_obj._rows = [edge, edge]

    resp = graph_api.graph(
        doc_id=None, db=db, user={"user_id": "u1", "role": "admin", "dept_id": None}
    )

    assert len(resp["edges"]) == 1
    assert resp["edges"][0]["weight"] == 2
    assert {n["id"] for n in resp["nodes"]} == {"A", "B"}
