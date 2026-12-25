"""查询改写：Multi-Query 多问题召回 + HyDE 假设性答案嵌入（Agent 岗高频考点）"""
import re

from .llm import _client
from .config import settings

_MULTI_QUERY_PROMPT = """你是检索增强系统的查询改写助手。请把下面用户问题改写成 3 个语义相近但表述不同的搜索查询，用于扩大召回范围。
要求：
1. 每个查询一行，不要编号，不要其他解释
2. 保持原意，换不同的关键词和句式
3. 不要输出原问题本身

原问题：{question}

改写后的查询（每行一个）："""

_HYDE_PROMPT = """你是知识库问答助手。请针对下面问题，写一段假设性的参考资料内容（不需要准确，目的是让嵌入向量更接近目标文档的风格）。要求 200 字以内，用书面语。

问题：{question}

假设性参考资料："""


def multi_query(question: str, n: int = 3) -> list[str]:
    """用 LLM 生成多个改写查询，扩大召回面。失败时只返回原问题。"""
    try:
        resp = _client.chat.completions.create(
            model=settings.llm_model,
            messages=[{"role": "user", "content": _MULTI_QUERY_PROMPT.format(question=question)}],
            temperature=0.3,
            max_tokens=200,
        )
        content = resp.choices[0].message.content.strip()
        lines = [l.strip(" -0123456789.") for l in content.split("\n") if l.strip()]
        # 去重 + 截断
        seen = {question}
        out = [question]
        for l in lines:
            if l not in seen and len(l) > 4:
                seen.add(l)
                out.append(l)
            if len(out) >= n + 1:
                break
        return out
    except Exception:
        return [question]


def hyde_document(question: str) -> str:
    """生成假设性答案用于嵌入（HyDE：Hypothetical Document Embeddings）。失败返回空串。"""
    try:
        resp = _client.chat.completions.create(
            model=settings.llm_model,
            messages=[{"role": "user", "content": _HYDE_PROMPT.format(question=question)}],
            temperature=0.5,
            max_tokens=300,
        )
        return resp.choices[0].message.content.strip()
    except Exception:
        return ""
