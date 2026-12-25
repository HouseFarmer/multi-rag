from openai import OpenAI

from .config import settings

_client = OpenAI(
    base_url=settings.embed_base_url,
    api_key=settings.embed_api_key or "not-used",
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
        resp = _client.embeddings.create(
            model=settings.embed_model,
            input=texts[start:start + size],
        )
        # 兼容实现不保证返回顺序，按 index 排序后再拼接
        data = sorted(resp.data, key=lambda d: getattr(d, "index", 0))
        vectors.extend(d.embedding for d in data)
    return vectors


def embed_query(text: str) -> list[float]:
    return embed_texts([text])[0]
