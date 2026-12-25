from openai import OpenAI

from .config import settings

_client = OpenAI(
    base_url=settings.embed_base_url,
    api_key=settings.embed_api_key or "not-used",
)


def embed_texts(texts: list[str]) -> list[list[float]]:
    """批量嵌入，返回向量列表"""
    if not texts:
        return []
    resp = _client.embeddings.create(model=settings.embed_model, input=texts)
    return [d.embedding for d in resp.data]


def embed_query(text: str) -> list[float]:
    return embed_texts([text])[0]
