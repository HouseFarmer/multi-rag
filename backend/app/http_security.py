"""安全响应头：防 MIME 嗅探、防点击劫持、限制内容加载来源。

纯 ASGI 中间件，避免给 SSE 响应多加一层缓冲；只在响应开始时补 header，
业务代码显式设置过的同名 header 不会被覆盖。
"""
from __future__ import annotations

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# 对 JSON API 都安全的基线头
_BASE_HEADERS = (
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    ("X-Permitted-Cross-Domain-Policies", "none"),
)

# Swagger UI / ReDoc 依赖 CDN 脚本，套上 default-src 'none' 会直接白屏，故排除
_DOC_PATHS = {"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"}
_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"


def _is_https(scope: Scope) -> bool:
    if scope.get("scheme") == "https":
        return True
    for key, value in scope.get("headers", []):
        if key.decode("latin-1").lower() == "x-forwarded-proto":
            return value.decode("latin-1").split(",")[0].strip().lower() == "https"
    return False


class SecurityHeadersMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for key, value in _BASE_HEADERS:
                    headers.setdefault(key, value)
                if path.startswith("/api/"):
                    # 问答、审计、文档元信息都不该被浏览器或中间代理缓存
                    headers.setdefault("Cache-Control", "no-store")
                if path not in _DOC_PATHS:
                    headers.setdefault("Content-Security-Policy", _CSP)
                if _is_https(scope):
                    headers.setdefault(
                        "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
                    )
            await send(message)

        await self.app(scope, receive, send_wrapper)
