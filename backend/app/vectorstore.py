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

def upsert_chunk(
    point_id: str,
    vector: list[float],
    content: str,
    doc_id: str,
    dept_id: str | None,
    filename: str,
    page_no: int | None,
):
    payload = {
        "doc_id": doc_id,
        "dept_id": dept_id,
        "chunk_id": point_id,
        "content": content,
        "filename": filename,
        "page_no": page_no,
    }
    qdrant.upsert(
        collection_name=COLLECTION,
        points=[PointStruct(id=point_id, vector=vector, payload=payload)],
    )
    es.index(index=COLLECTION, id=point_id, document=payload)


# ---------- 检索 ----------

def search_vector(query_vec: list[float], dept_id: str | None, top_k: int) -> list[dict]:
    # 权限：用户能看 = 自己部门的文档 + 公开(dept_id 为空)的文档
    if dept_id:
        flt = Filter(
            should=[
                {"key": "dept_id", "match": {"value": dept_id}},
                IsEmptyCondition(is_empty={"key": "dept_id"}),
            ]
        )
    else:
        flt = None
    hits = qdrant.query_points(COLLECTION, query=query_vec, query_filter=flt, limit=top_k).points
    return [
        {**h.payload, "score": h.score, "source": "vector"}
        for h in hits
    ]


def search_bm25(query_text: str, dept_id: str | None, top_k: int) -> list[dict]:
    must = [{"match": {"content": query_text}}]
    if dept_id:
        # should: 自己部门 OR 公开(dept_id 为空)
        must.append({
            "bool": {
                "should": [
                    {"term": {"dept_id": dept_id}},
                    {"bool": {"must_not": {"exists": {"field": "dept_id"}}}},
                ],
                "minimum_should_match": 1,
            }
        })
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
