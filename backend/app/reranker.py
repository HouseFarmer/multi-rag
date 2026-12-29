"""精排（Rerank）：cross-encoder 真打分 + 本地词法兜底。

背景：旧实现把"模型没装"这类异常 `except` 掉后直接沿用 RRF 顺序，接口照常返回、
置信度照常给出，但**实际上从来没有精排过**。这类静默降级比直接报错更危险：
监控看不出异常，验收结论也会失真（README 写着 bge-reranker-base 精排，跑起来却没有）。

因此把后端显式化（``RERANK_BACKEND``）：

- ``cross_encoder``：必须装 sentence-transformers，缺依赖直接抛错（生产推荐，宁可失败也不作假）
- ``lexical``     ：纯本地词法打分（中文 2-gram + 英文/数字词），零依赖，适合轻量部署
- ``auto``        ：有 cross-encoder 就用，没有就退到 lexical，并在日志与指标里标注实际后端
- ``off``         ：不精排，保持 RRF 顺序（离线评测做对照组用）

实际生效的后端会用 ``rerank_calls_total{backend,status}`` 指标暴露出来，
监控层一眼就能看出"跑的是真精排还是兜底"。
"""
from __future__ import annotations

import importlib.util
import math
import re
import threading

from .config import settings
from .observability import RERANK_CALLS, logger

_MODEL_NAME_DEFAULT = "BAAI/bge-reranker-base"
# 精排只看开头这段，和 cross-encoder 的 input 截断保持一致
_TEXT_LIMIT = 800

_model = None
_model_lock = threading.Lock()

# 解析结果缓存：避免每次检索都去 find_spec / 重复告警
_resolved: str | None = None
_resolved_for: str | None = None
_warned_fallback = False


# ---------------------------------------------------------------- 词法打分

_ASCII_WORD = re.compile(r"[a-z0-9]+")
_CJK_RUN = re.compile(r"[\u4e00-\u9fa5]+")


def _terms(text: str) -> set[str]:
    """切词：英文/数字按词，中文按 2-gram（中文没有空格，bigram 是最省事的近似）"""
    low = (text or "").lower()
    terms = set(_ASCII_WORD.findall(low))
    for run in _CJK_RUN.findall(low):
        if len(run) == 1:
            terms.add(run)
        else:
            terms.update(run[i : i + 2] for i in range(len(run) - 1))
    return terms


def lexical_score(question: str, content: str, question_terms: set[str] | None = None) -> float:
    """本地相关性打分（0~1）：问题词在文本中的覆盖率 + 整句命中加成。

    不是要替代 cross-encoder，而是在没有模型时给一个**真实且可解释**的分数，
    而不是拿 RRF 分数冒充精排分。
    """
    if not content:
        return 0.0
    q_terms = question_terms if question_terms is not None else _terms(question)
    if not q_terms:
        return 0.0
    text = content[:_TEXT_LIMIT * 2]
    hit = len(q_terms & _terms(text)) / len(q_terms)
    exact = 1.0 if question.strip() and question.strip().lower() in text.lower() else 0.0
    return round(min(1.0, 0.9 * hit + 0.1 * exact), 4)


# ---------------------------------------------------------------- 后端解析

def _has_cross_encoder() -> bool:
    """只探测模块可用性，不加载模型（加载要下载权重，很重）"""
    try:
        return importlib.util.find_spec("sentence_transformers") is not None
    except (ImportError, ValueError):
        return False


def resolve_backend() -> str:
    """当前实际生效的精排后端（``auto`` 会被解析成具体实现）"""
    global _resolved, _resolved_for, _warned_fallback

    configured = (settings.rerank_backend or "auto").strip().lower()
    if _resolved is not None and _resolved_for == configured:
        return _resolved

    if configured == "auto":
        active = "cross_encoder" if _has_cross_encoder() else "lexical"
        if active == "lexical" and not _warned_fallback:
            _warned_fallback = True
            logger.warning(
                "rerank_backend_fallback",
                extra={
                    "fields": {
                        "configured": "auto",
                        "active": "lexical",
                        "reason": "sentence-transformers 未安装，使用本地词法打分",
                        "hint": "需要真精排请 pip install -r requirements-ml.txt 或设 RERANK_BACKEND=cross_encoder",
                    }
                },
            )
    else:
        active = configured

    _resolved, _resolved_for = active, configured
    return active


def reset_cache() -> None:
    """清掉后端解析缓存（测试与运行时改配置后调用）"""
    global _resolved, _resolved_for, _warned_fallback
    _resolved, _resolved_for, _warned_fallback = None, None, False


def active_backend() -> str:
    return resolve_backend()


# ---------------------------------------------------------------- 两种实现

def _load_model():
    global _model
    if _model is not None:
        return _model
    with _model_lock:
        if _model is None:
            try:
                from sentence_transformers import CrossEncoder
            except ImportError as exc:
                raise RuntimeError(
                    "RERANK_BACKEND=cross_encoder 但 sentence-transformers 未安装。"
                    "请 `pip install -r requirements-ml.txt`，"
                    "或把 RERANK_BACKEND 改成 lexical / auto。"
                ) from exc
            name = settings.rerank_model or _MODEL_NAME_DEFAULT
            logger.info("rerank_model_loading", extra={"fields": {"model": name}})
            _model = CrossEncoder(name, max_length=512)
            logger.info("rerank_model_loaded", extra={"fields": {"model": name}})
    return _model


def _cross_encoder_rerank(question: str, candidates: list[dict]) -> None:
    model = _load_model()
    pairs = [(question, (c.get("content") or "")[:_TEXT_LIMIT]) for c in candidates]
    scores = model.predict(pairs)
    for c, s in zip(candidates, scores):
        # cross-encoder 输出 logits，sigmoid 归一化到 0~1
        c["rerank_score"] = round(1 / (1 + math.exp(-float(s))), 4)
    for c in candidates:
        c["rerank_backend"] = "cross_encoder"


def _lexical_rerank(question: str, candidates: list[dict]) -> None:
    q_terms = _terms(question)
    for c in candidates:
        c["rerank_score"] = lexical_score(question, c.get("content") or "", q_terms)
        c["rerank_backend"] = "lexical"


# ---------------------------------------------------------------- 对外入口

def rerank(question: str, candidates: list[dict]) -> list[dict]:
    """对候选块重排并写入 ``rerank_score``（0~1），返回按相关性降序的列表。"""
    if not candidates:
        return candidates

    backend = resolve_backend()
    if backend == "off":
        return candidates

    if backend == "cross_encoder":
        try:
            _cross_encoder_rerank(question, candidates)
            RERANK_CALLS.labels(backend="cross_encoder", status="ok").inc()
        except Exception as exc:  # noqa: BLE001
            RERANK_CALLS.labels(backend="cross_encoder", status="error").inc()
            # 显式要求 cross_encoder 时不做任何兜底：让问题暴露出来
            if (settings.rerank_backend or "").strip().lower() == "cross_encoder":
                raise
            logger.error(
                "rerank_cross_encoder_failed",
                exc_info=exc,
                extra={"fields": {"fallback": "lexical"}},
            )
            RERANK_CALLS.labels(backend="cross_encoder", status="fallback").inc()
            _lexical_rerank(question, candidates)
            RERANK_CALLS.labels(backend="lexical", status="ok").inc()
    else:
        _lexical_rerank(question, candidates)
        RERANK_CALLS.labels(backend="lexical", status="ok").inc()

    candidates.sort(key=lambda c: c.get("rerank_score", 0.0), reverse=True)
    return candidates
