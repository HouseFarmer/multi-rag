"""Cross-encoder Reranker：bge-reranker-base 真实精排（替换关键词打分）"""
import os
import threading

# 强制离线模式，避免联网校验
os.environ.setdefault("HF_HUB_OFFLINE", "0")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "0")
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

_model = None
_lock = threading.Lock()
_MODEL_NAME = "BAAI/bge-reranker-base"


def _load_model():
    global _model
    if _model is not None:
        return _model
    with _lock:
        if _model is None:
            from sentence_transformers import CrossEncoder
            print(f"[reranker] 加载 {_MODEL_NAME} ...")
            _model = CrossEncoder(_MODEL_NAME, max_length=512)
            print("[reranker] 加载完成")
    return _model


def rerank(question: str, candidates: list[dict]) -> list[dict]:
    """用 cross-encoder 对候选做精排，返回按相关性降序的列表。

    输出每条附带 rerank_score（0~1 之间的 sigmoid 相关性分数）。
    模型加载失败时，回退到原顺序（不影响主流程）。
    """
    if not candidates:
        return candidates
    try:
        model = _load_model()
        pairs = [(question, c.get("content", "")[:800]) for c in candidates]
        scores = model.predict(pairs)
        for c, s in zip(candidates, scores):
            # cross-encoder 输出 logits，sigmoid 归一化到 0~1
            import math
            c["rerank_score"] = round(1 / (1 + math.exp(-float(s))), 4)
        candidates.sort(key=lambda x: x["rerank_score"], reverse=True)
    except Exception as e:  # noqa: BLE001
        print(f"[reranker] 精排失败，回退 RRF 顺序: {e}")
        for c in candidates:
            c.setdefault("rerank_score", c.get("rrf_score", 0.0))
    return candidates
