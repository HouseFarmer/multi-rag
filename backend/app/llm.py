"""LLM 调用：带引用溯源的 Prompt 模板，SSE 流式输出"""
from openai import OpenAI

from .config import settings

_client = OpenAI(
    base_url=settings.llm_base_url,
    api_key=settings.llm_api_key or "not-used",
)

SYSTEM_PROMPT = """你是企业知识库问答助手。请严格遵守以下规则：
1. 只根据【参考资料】回答问题，不要编造。
2. 回答中每一句话末尾用 [n] 标注引用来源，n 对应参考资料编号。
3. 如果参考资料不足以回答，直接说"知识库中没有相关信息"。
4. 用中文，简洁清晰。

【参考资料】
{context}
"""


def build_context(candidates: list[dict]) -> str:
    lines = []
    for i, c in enumerate(candidates, start=1):
        page = c.get("page_no")
        loc = f"，第{page}页" if page else ""
        lines.append(f"[{i}] 来源: {c.get('filename')}{loc}\n{c.get('content', '')}")
    return "\n\n".join(lines)


def answer_stream(question: str, candidates: list[dict]):
    """返回生成器，逐 token yield 文本"""
    context = build_context(candidates)
    stream = _client.chat.completions.create(
        model=settings.llm_model,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT.format(context=context)},
            {"role": "user", "content": question},
        ],
        stream=True,
        temperature=0.2,
    )
    for chunk in stream:
        delta = chunk.choices[0].delta.content
        if delta:
            yield delta
