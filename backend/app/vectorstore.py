"""Qdrant 向量库 + Elasticsearch BM25 的统一封装"""
from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    Filter,
    IsEmptyCondition,
    PointStruct,
    VectorParams,
)
from elasticsearch import Elasticsearch
from elasticsearch.helpers import bulk as es_bulk

from .access import AccessScope
from .config import settings

COLLECTION = "chunks"

qdrant = QdrantClient(url=settings.qdrant_url)
es = Elasticsearch(settings.es_url)


# ---------- 初始化 ----------

def ensure_collections():
    if not qdrant.collection_exists(COLLECTION):
        qdrant.create_collection(
            COLLECTION,
            vectors_config=VectorParams(size=settings.embed_dim, distance=Distance.COSINE),
        )
    if not es.indices.exists(index=COLLECTION):
        es.indices.create(
            index=COLLECTION,
            mappings={
                "properties": {
                    "doc_id": {"type": "keyword"},
                    "dept_id": {"type": "keyword"},
                    "chunk_id": {"type": "keyword"},
                    "content": {"type": "text", "analyzer": "standard"},
                    "filename": {"type": "keyword"},
                    "page_no": {"type": "integer"},
                }
            },
        )


# ---------- 写入 ----------

def _chunk_payload(
    point_id: str,
    content: str,
    doc_id: str,
    dept_id: str | None,
    filename: str,
    page_no: int | None,
) -> dict:
    return {
        "doc_id": doc_id,
        "dept_id": dept_id,
        "chunk_id": point_id,
        "content": content,
        "filename": filename,
        "page_no": page_no,
    }


def upsert_chunks(records: list[dict]) -> None:
    """批量写入：一次 Qdrant upsert + 一次 ES bulk，避免逐块往返

    records 每项需含 point_id / vector / content / doc_id / dept_id / filename / page_no。
    """
    if not records:
        return

    points = []
    actions = []
    for r in records:
        payload = _chunk_payload(
            point_id=r["point_id"],
            content=r["content"],
            doc_id=r["doc_id"],
            dept_id=r.get("dept_id"),
            filename=r["filename"],
            page_no=r.get("page_no"),
        )
        points.append(PointStruct(id=r["point_id"], vector=r["vector"], payload=payload))
        actions.append({"_index": COLLECTION, "_id": r["point_id"], "_source": payload})

    qdrant.upsert(collection_name=COLLECTION, points=points)
    es_bulk(es, actions)


# ---------- 检索 ----------

def _vector_filter(scope: AccessScope) -> Filter | None:
    """Qdrant 过滤条件：只有 admin 才允许不加过滤（fail-closed）"""
    if scope.unrestricted:
        return None
    if scope.dept_id:
        # 自己部门 + 公开（dept_id 为空）
        return Filter(
            should=[
                {"key": "dept_id", "match": {"value": scope.dept_id}},
                IsEmptyCondition(is_empty={"key": "dept_id"}),
            ]
        )
    # 受限且没有部门：只能看公开文档，绝不能退化成"不过滤"
    return Filter(must=[IsEmptyCondition(is_empty={"key": "dept_id"})])


def _bm25_dept_clause(scope: AccessScope) -> dict | None:
    """ES 过滤子句：与 _vector_filter 语义保持一致"""
    if scope.unrestricted:
        return None
    if scope.dept_id:
        return {
            "bool": {
                "should": [
                    {"term": {"dept_id": scope.dept_id}},
                    {"bool": {"must_not": {"exists": {"field": "dept_id"}}}},
                ],
                "minimum_should_match": 1,
            }
        }
    return {"bool": {"must_not": {"exists": {"field": "dept_id"}}}}


def search_vector(query_vec: list[float], scope: AccessScope, top_k: int) -> list[dict]:
    hits = qdrant.query_points(
        COLLECTION, query=query_vec, query_filter=_vector_filter(scope), limit=top_k
    ).points
    return [
        {**h.payload, "score": h.score, "source": "vector"}
        for h in hits
    ]


def search_bm25(query_text: str, scope: AccessScope, top_k: int) -> list[dict]:
    must = [{"match": {"content": query_text}}]
    clause = _bm25_dept_clause(scope)
    if clause is not None:
        must.append(clause)
    resp = es.search(index=COLLECTION, query={"bool": {"must": must}}, size=top_k)
    return [
        {**h["_source"], "score": h["_score"], "source": "bm25"}
        for h in resp["hits"]["hits"]
    ]


# ---------- 删除 ----------

def delete_by_doc(doc_id: str):
    """删除某文档的全部向量 + BM25 索引"""
    flt = Filter(must=[{"key": "doc_id", "match": {"value": doc_id}}])
    try:
        qdrant.delete(collection_name=COLLECTION, points_selector=flt)
    except Exception as e:
        print(f"[vectorstore] qdrant delete warn: {e}")
    try:
        es.delete_by_query(
            index=COLLECTION,
            query={"term": {"doc_id": doc_id}},
            refresh=True,
        )
    except Exception as e:
        print(f"[vectorstore] es delete warn: {e}")
