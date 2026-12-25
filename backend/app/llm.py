"""LLM 调用：带引用溯源的 Prompt 模板，SSE 流式输出。

治理要点（企业环境里 LLM 是最贵也最不稳定的外部依赖）：
- 客户端带超时与自动重试，LLM 挂掉时快速失败，不把 SSE 连接挂死
- 参考资料按字符上限截断，避免长文档把单次 token 成本顶穿
- 用量与耗时都进指标，成本在监控层按单价换算，不在代码里写死价格
"""
import time

from openai import BadRequestError, OpenAI

from .config import settings
from .observability import LLM_CALLS, LLM_LATENCY, LLM_TOKENS, logger

_client = OpenAI(
    base_url=settings.llm_base_url,
    api_key=settings.llm_api_key or "not-used",
    timeout=settings.llm_timeout,
    max_retries=settings.llm_max_retries,
)

# 部分 OpenAI 兼容端点不支持 stream_options，探测到之后本进程内不再尝试
_usage_supported = True

SYSTEM_PROMPT = """你是企业知识库问答助手。请严格遵守以下规则：
1. 只根据【参考资料】回答问题，不要编造。
2. 回答中每一句话末尾用 [n] 标注引用来源，n 对应参考资料编号。
3. 如果参考资料不足以回答，直接说"知识库中没有相关信息"。
4. 用中文，简洁清晰。

【参考资料】
{context}
"""


def build_context(candidates: list[dict], max_chars: int | None = None) -> str:
    """拼接参考资料，超出字符上限就截断（按条截断，保留引用编号结构）"""
    limit = max_chars or settings.llm_max_context_chars
    lines = []
    used = 0
    for i, c in enumerate(candidates, start=1):
        page = c.get("page_no")
        loc = f"，第{page}页" if page else ""
        block = f"[{i}] 来源: {c.get('filename')}{loc}\n{c.get('content', '')}"
        if used + len(block) > limit and lines:
            break
        lines.append(block[: max(limit - used, 0)])
        used += len(block)
    return "\n\n".join(lines)


def _is_usage_unsupported(exc: Exception) -> bool:
    return isinstance(exc, BadRequestError)


def _open_stream(messages: list[dict]):
    """建立流式请求；不支持 stream_options 的端点自动回退一次"""
    global _usage_supported
    kwargs = dict(
        model=settings.llm_model,
        messages=messages,
        stream=True,
        temperature=0.2,
    )
    if _usage_supported:
        try:
            return _client.chat.completions.create(
                **kwargs, stream_options={"include_usage": True}
            )
        except Exception as exc:  # noqa: BLE001
            if not _is_usage_unsupported(exc):
                raise
            _usage_supported = False
            logger.warning(
                "llm_usage_option_unsupported",
                extra={"fields": {"model": settings.llm_model, "error": str(exc)[:200]}},
            )
    return _client.chat.completions.create(**kwargs)


def answer_stream(question: str, candidates: list[dict]):
    """返回生成器，逐 token yield 文本。

    生成器是"用到时候才会跑"的：调用次数、token 用量与耗时都在这里记，
    否则上游只看得到 HTTP 200，看不出 LLM 其实已经挂了或者烧了多少钱。
    """
    started = time.perf_counter()
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT.format(context=build_context(candidates))},
        {"role": "user", "content": question},
    ]
    try:
        stream = _open_stream(messages)
        for chunk in stream:
            usage = getattr(chunk, "usage", None)
            if usage:
                LLM_TOKENS.labels(kind="prompt").inc(getattr(usage, "prompt_tokens", 0) or 0)
                LLM_TOKENS.labels(kind="completion").inc(
                    getattr(usage, "completion_tokens", 0) or 0
                )
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta.content
            if delta:
                yield delta
    except Exception as exc:
        LLM_CALLS.labels(status="error").inc()
        logger.error(
            "llm_call_failed",
            exc_info=exc,
            extra={"fields": {"model": settings.llm_model, "error": str(exc)[:200]}},
        )
        raise
    LLM_CALLS.labels(status="ok").inc()
    LLM_LATENCY.observe(time.perf_counter() - started)
