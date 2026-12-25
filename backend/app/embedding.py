"""Embedding：分批调用 + 超时重试 + 用量指标。

嵌入是索引链路上最容易失败的一环（批量大、耗时长、按 token 计费），
所以超时、重试与用量都要显式管起来。
"""
from openai import OpenAI

from .config import settings
from .observability import EMBED_REQUESTS, EMBED_TOKENS, logger

_client = OpenAI(
    base_url=settings.embed_base_url,
    api_key=settings.embed_api_key or "not-used",
    timeout=settings.embed_timeout,
    max_retries=settings.embed_max_retries,
)


def embed_texts(texts: list[str], batch_size: int | None = None) -> list[list[float]]:
    """批量嵌入：内部按 batch_size 分批请求，避免长文档一次性超出接口限制"""
    if not texts:
        return []

    size = batch_size or settings.embed_batch_size
    if size <= 0:
        raise ValueError(f"batch_size 必须大于 0，当前为 {size}")

    vectors: list[list[float]] = []
    for start in range(0, len(texts), size):
        batch = texts[start:start + size]
        try:
            resp = _client.embeddings.create(model=settings.embed_model, input=batch)
        except Exception as exc:
            EMBED_REQUESTS.labels(status="error").inc()
            logger.error(
                "embedding_request_failed",
                exc_info=exc,
                extra={
                    "fields": {
                        "model": settings.embed_model,
                        "batch_size": len(batch),
                        "error": str(exc)[:200],
                    }
                },
            )
            raise

        EMBED_REQUESTS.labels(status="ok").inc()
        usage = getattr(resp, "usage", None)
        if usage:
            EMBED_TOKENS.inc(getattr(usage, "total_tokens", 0) or 0)

        # 兼容实现不保证返回顺序，按 index 排序后再拼接
        data = sorted(resp.data, key=lambda d: getattr(d, "index", 0))
        vectors.extend(d.embedding for d in data)
    return vectors


def embed_query(text: str) -> list[float]:
    return embed_texts([text])[0]
