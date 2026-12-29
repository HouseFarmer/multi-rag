"""可观测性基础设施：结构化 JSON 日志 + 请求级 trace + Prometheus 指标。

线上排查问题的第一手材料是日志和指标，所以这里统一出口：
- 所有日志一律单行 JSON，便于直接采集进 ELK / Loki，字段名保持稳定；
- 每条日志自动带 request_id，HTTP 入口生成并透传 X-Request-ID，Celery 任务沿用同一个 id；
- HTTP / 检索 / LLM / Celery 四条关键路径都有指标，供 Prometheus 抓取。
"""
from __future__ import annotations

import json
import logging
import re
import sys
import time
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from prometheus_client import Counter, Histogram
from starlette.datastructures import MutableHeaders
from starlette.routing import Match
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .config import settings

logger = logging.getLogger("app")

# ---------------------------------------------------------------- 请求上下文

REQUEST_ID_HEADER = "X-Request-ID"
# contextvar 让日志在被调用链任意深处打印时也能拿到当前请求的 id
request_id_ctx: ContextVar[str | None] = ContextVar("request_id", default=None)


def new_request_id() -> str:
    return uuid.uuid4().hex[:16]


def current_request_id() -> str | None:
    return request_id_ctx.get()


# ---------------------------------------------------------------- 结构化日志


class JsonFormatter(logging.Formatter):
    """把 LogRecord 渲染成单行 JSON。

    业务日志用 `logger.info("xxx", extra={"fields": {...}})` 追加结构化字段，
    这样不会覆盖 LogRecord 的内置属性，也不会破坏 JSON 结构。
    """

    def format(self, record: logging.LogRecord) -> str:
        payload: dict = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "service": settings.service_name,
            "request_id": getattr(record, "request_id", None) or request_id_ctx.get(),
        }
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            payload.update(fields)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def setup_logging(level: str | None = None, include_celery: bool = False) -> None:
    """安装全局 JSON 日志 handler。幂等，可被 API 与 Celery 各自调用。"""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())

    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel((level or settings.log_level).upper())

    # 访问日志由 RequestContextMiddleware 统一输出（带 request_id 与耗时），
    # 关掉 uvicorn 自带的那份避免同一请求两行日志、格式还不一致。
    logging.getLogger("uvicorn.access").disabled = True
    for name in ("uvicorn", "uvicorn.error"):
        lg = logging.getLogger(name)
        lg.handlers = []
        lg.propagate = True

    if include_celery:
        # Celery 启动时会给自己挂 handler，这里全部收敛到 root 的 JSON handler
        for name, lg in list(logging.Logger.manager.loggerDict.items()):
            if isinstance(lg, logging.Logger) and (
                name == "celery" or name.startswith("celery.")
            ):
                lg.handlers = []
                lg.propagate = True

    # 探活/嵌入/LLM 每次调用都会打一行 httpx INFO，压到 WARNING 免得淹没业务日志
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


# -------------------------------------------------------------------- 指标

HTTP_REQUESTS = Counter(
    "http_requests_total", "HTTP 请求数", ["method", "path", "status"]
)
HTTP_LATENCY = Histogram(
    "http_request_duration_seconds", "HTTP 请求耗时（秒）", ["method", "path"]
)
RETRIEVAL_LATENCY = Histogram(
    "retrieval_duration_seconds", "一次混合检索（多路召回+精排）耗时（秒）"
)
LLM_CALLS = Counter("llm_calls_total", "LLM 调用次数", ["status"])
CELERY_TASKS = Counter("celery_tasks_total", "Celery 任务执行次数", ["task", "status"])

# ---- 模型调用治理：token 用量与耗时（成本换算放监控层，避免在代码里写死单价）----
LLM_TOKENS = Counter("llm_tokens_total", "LLM token 用量", ["kind"])
LLM_LATENCY = Histogram(
    "llm_latency_seconds",
    "LLM 流式生成耗时（秒）",
    buckets=(0.5, 1, 2, 5, 10, 20, 30, 60, 120),
)
EMBED_REQUESTS = Counter(
    "embedding_requests_total", "Embedding 请求次数", ["status"]
)
EMBED_TOKENS = Counter("embedding_tokens_total", "Embedding token 用量")

# ---- 精排：backend 区分 cross_encoder / lexical，status 区分 ok / fallback / error ----
# 没有这条指标时，"跑的是真精排还是 RRF 顺序"在监控层完全看不出来
RERANK_CALLS = Counter(
    "rerank_calls_total", "精排调用次数", ["backend", "status"]
)


# ------------------------------------------------------ 请求 id / 访问日志

_ID_SEGMENT = re.compile(r"^[0-9a-fA-F-]{16,}$")


def _path_template(scope: Scope) -> str:
    """取路由模板（如 /api/documents/{doc_id}）作为指标 label。

    指标 label 必须低基数，否则一个文档 id 就能长出一条时间序列；
    中间件跑在路由匹配之前，scope 里还没有 route，所以这里自己匹配一次，
    匹配不到（比如 404）再把路径里的长 hex 段归一化成 {id}。
    """
    path = scope.get("path", "") or "/"
    routes = getattr(getattr(scope.get("app"), "router", None), "routes", None) or []
    for route in routes:
        try:
            match, _ = route.matches(scope)
        except Exception:  # noqa: BLE001 - 指标不能因为某个特殊路由报错就拖垮请求
            continue
        if match != Match.NONE:
            template = getattr(route, "path", None)
            if template:
                return template

    segments = ["{id}" if _ID_SEGMENT.match(s) else s for s in path.split("/")]
    return "/".join(segments) or "/"


class RequestContextMiddleware:
    """纯 ASGI 中间件：生成/透传 request_id、回写响应头、打访问日志、记指标。

    不用 BaseHTTPMiddleware 是因为它会为每个请求额外起一层任务，
    contextvars 与流式响应（SSE 问答）在这层都更省心。
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = ""
        for key, value in scope.get("headers", []):
            if key.decode("latin-1").lower() == REQUEST_ID_HEADER.lower():
                incoming = value.decode("latin-1")
                break
        request_id = incoming or new_request_id()

        scope.setdefault("state", {})["request_id"] = request_id
        token = request_id_ctx.set(request_id)

        started = time.perf_counter()
        status_code = 500

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            duration = time.perf_counter() - started
            method = scope.get("method", "")
            path = scope.get("path", "")
            template = _path_template(scope)

            if path != "/metrics":
                HTTP_REQUESTS.labels(
                    method=method, path=template, status=str(status_code)
                ).inc()
                HTTP_LATENCY.labels(method=method, path=template).observe(duration)

            logger.info(
                "http_request",
                extra={
                    "fields": {
                        "method": method,
                        "path": path,
                        "status": status_code,
                        "duration_ms": round(duration * 1000, 1),
                    }
                },
            )
            request_id_ctx.reset(token)


def register_exception_handlers(app: FastAPI) -> None:
    """未捕获异常统一返回 JSON（带 request_id），堆栈只进日志、不回给客户端。"""

    @app.exception_handler(Exception)
    async def _unhandled_exception(request: Request, exc: Exception) -> JSONResponse:
        # 500 响应由 Starlette 最外层的 ServerErrorMiddleware 直接发出，
        # 不经过本模块的中间件，所以 request_id 这里要显式带上
        request_id = (
            getattr(request.state, "request_id", None) or current_request_id()
        )
        logger.error(
            "unhandled_exception",
            exc_info=exc,
            extra={
                "request_id": request_id,
                "fields": {"method": request.method, "path": request.url.path},
            },
        )
        return JSONResponse(
            status_code=500,
            content={"detail": "服务器内部错误", "request_id": request_id},
            headers={REQUEST_ID_HEADER: request_id} if request_id else None,
        )
