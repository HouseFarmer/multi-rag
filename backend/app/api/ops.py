"""运维接口：分层探活（liveness / readiness）+ Prometheus 指标。

探活语义按 K8s 的通用约定拆开：
- /health/live  ：进程还在跑就 200。用于重启判定，绝不检查外部依赖，
                  否则 PG 抖一下就会把整个后端容器重启掉。
- /health/ready ：逐项检查 PG / Redis / Qdrant / ES，任一失败返回 503 并给出明细。
                  用于摘流判定：依赖没好就不该接业务流量。
- /health       ：保留给旧的探针脚本，仅表示进程存活。
"""
from __future__ import annotations

import secrets
import time
from typing import Callable

import httpx
import redis
from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from ..config import settings

router = APIRouter(tags=["ops"])

# 探活专用连接：NullPool 不占连接池，connect_timeout 保证依赖挂死时能快速失败
_pg_probe = create_engine(
    settings.database_url, poolclass=NullPool, connect_args={"connect_timeout": 2}
)
_redis_probe = redis.Redis.from_url(
    settings.redis_url,
    socket_connect_timeout=1.0,
    socket_timeout=1.0,
    decode_responses=True,
)
_HTTP_TIMEOUT = 1.5


def check_postgres() -> str:
    with _pg_probe.connect() as conn:
        conn.execute(text("SELECT 1"))
    return "select 1 ok"


def check_redis() -> str:
    if not _redis_probe.ping():
        raise RuntimeError("ping 返回 False")
    return "ping ok"


def check_qdrant() -> str:
    resp = httpx.get(f"{settings.qdrant_url}/readyz", timeout=_HTTP_TIMEOUT)
    resp.raise_for_status()
    return resp.text.strip()[:64] or "readyz ok"


def check_elasticsearch() -> str:
    resp = httpx.get(
        f"{settings.es_url}/_cluster/health",
        params={"filter_path": "status"},
        timeout=_HTTP_TIMEOUT,
    )
    resp.raise_for_status()
    return f"cluster status={resp.json().get('status', 'unknown')}"


def _check_plan() -> list[tuple[str, Callable[[], str]]]:
    """每次调用都重新取模块属性，测试里可以直接 monkeypatch 单个探测函数"""
    return [
        ("postgres", check_postgres),
        ("redis", check_redis),
        ("qdrant", check_qdrant),
        ("elasticsearch", check_elasticsearch),
    ]


@router.get("/health")
def health() -> dict:
    return {"status": "ok"}


@router.get("/health/live")
def live() -> dict:
    return {"status": "alive", "service": settings.service_name}


@router.get("/health/ready")
def ready() -> JSONResponse:
    started = time.perf_counter()
    checks: list[dict] = []
    for name, probe in _check_plan():
        check_started = time.perf_counter()
        try:
            detail = probe()
            checks.append(
                {
                    "name": name,
                    "ok": True,
                    "latency_ms": round((time.perf_counter() - check_started) * 1000, 1),
                    "detail": detail,
                }
            )
        except Exception as exc:  # noqa: BLE001 - 探活要把任何异常都收敛成明细
            checks.append(
                {
                    "name": name,
                    "ok": False,
                    "latency_ms": round((time.perf_counter() - check_started) * 1000, 1),
                    "error": f"{type(exc).__name__}: {exc}"[:200],
                }
            )

    healthy = all(c["ok"] for c in checks)
    return JSONResponse(
        status_code=200 if healthy else 503,
        content={
            "status": "ready" if healthy else "not_ready",
            "service": settings.service_name,
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            "checks": checks,
        },
    )


@router.get("/metrics")
def metrics(authorization: str = Header("")):
    """Prometheus 抓取端点。

    设置 METRICS_TOKEN 后要求 `Authorization: Bearer <token>`（比较用
    ``secrets.compare_digest`` 防时序侧信道）；留空表示不鉴权，便于内网直连。
    """
    if settings.metrics_token:
        expected = f"Bearer {settings.metrics_token}"
        if not secrets.compare_digest(authorization, expected):
            raise HTTPException(
                status_code=401,
                detail="需要有效的 metrics token",
                headers={"WWW-Authenticate": "Bearer"},
            )
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
