"""混合检索：向量 + BM25 + Multi-Query 多路召回 -> RRF 融合 -> Cross-encoder Reranker 精排"""
import re
import time

from . import query_rewrite
from . import reranker
from . import vectorstore as vs
from .access import AccessScope
from .config import settings
from .observability import RETRIEVAL_LATENCY


def _rrf_fuse(*ranked_lists: list[dict], k: int = 60) -> list[dict]:
    """RRF: score = sum(1 / (k + rank_i))"""
    scores: dict[str, float] = {}
    best: dict[str, dict] = {}
    for lst in ranked_lists:
        for rank, item in enumerate(lst, start=1):
            key = item["chunk_id"]
            scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank)
            best.setdefault(key, item)
    merged = [best[k] for k in scores]
    for m in merged:
        m["rrf_score"] = scores[m["chunk_id"]]
    merged.sort(key=lambda x: x["rrf_score"], reverse=True)
    return merged


def compute_confidence(candidates: list[dict]) -> float:
    """置信度：基于 Top1 cross-encoder 精排分数（0~1）"""
    if not candidates:
        return 0.0
    top = candidates[0]
    return round(max(0.0, min(1.0, top.get("rerank_score", 0.0))), 2)


def hybrid_retrieve(question: str, query_vec: list[float], scope: AccessScope) -> list[dict]:
    """多路召回：原查询向量 + Multi-Query 改写向量 + BM25 -> RRF 融合 -> Cross-encoder 精排"""
    started = time.perf_counter()
    # 1. 原查询召回
    v_main = vs.search_vector(query_vec, scope, settings.top_k_vector)
    b_main = vs.search_bm25(question, scope, settings.top_k_bm25)

    # 2. Multi-Query 改写召回（扩大召回面）
    extra_vec_lists = []
    extra_bm25_lists = []
    try:
        from .embedding import embed_query
        queries = query_rewrite.multi_query(question, n=2)
        for q in queries[1:]:  # 跳过原问题
            try:
                vq = embed_query(q)
                extra_vec_lists.append(vs.search_vector(vq, scope, 5))
                extra_bm25_lists.append(vs.search_bm25(q, scope, 5))
            except Exception:
                pass
    except Exception:
        pass

    # 3. RRF 融合所有召回路
    all_lists = [v_main, b_main] + extra_vec_lists + extra_bm25_lists
    fused = _rrf_fuse(*all_lists)

    # 4. Cross-encoder 精排（bge-reranker-base）
    reranked = reranker.rerank(question, fused)
    top = reranked[: settings.top_n_rerank]
    for i, c in enumerate(top):
        c["confidence"] = compute_confidence([c]) if i == 0 else None
    RETRIEVAL_LATENCY.observe(time.perf_counter() - started)
    return top
