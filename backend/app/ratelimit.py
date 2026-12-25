"""登录限流：按用户名 + 客户端 IP 双维度计数，防口令爆破。

计数放 Redis 而不是进程内存：多副本部署要共享计数，重启也不该清零。

限流器自身故障时 **放行**（fail-open）并记 error 日志：认证本身已经依赖 Redis，
这里再让登录直接 500 只会扩大故障面；用户名维度才是主防线，IP 维度用于撞库。
"""
from __future__ import annotations

from fastapi import Request

from .config import settings
from .observability import logger

_USER_KEY = "login:fail:user:{username}"
_IP_KEY = "login:fail:ip:{ip}"


def client_ip(request: Request | None) -> str:
    """取客户端 IP：优先反向代理透传的 X-Forwarded-For 第一段，回退直连地址"""
    if request is None:
        return "unknown"
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip() or "unknown"
    client = getattr(request, "client", None)
    return getattr(client, "host", None) or "unknown"


def _bump(redis_client, key: str, window: int) -> int:
    count = redis_client.incr(key)
    if count == 1:
        # 只在计数器创建时设过期，避免每次失败都续期导致永不过期
        redis_client.expire(key, window)
    return int(count)


def check_login_allowed(redis_client, username: str, ip: str) -> int:
    """返回 0 表示放行；大于 0 表示还需等待的秒数（用于 Retry-After）"""
    try:
        limits = (
            (_USER_KEY.format(username=username), settings.login_max_attempts),
            (_IP_KEY.format(ip=ip), settings.login_ip_max_attempts),
        )
        for key, limit in limits:
            if limit <= 0:
                continue
            current = int(redis_client.get(key) or 0)
            if current >= limit:
                ttl = redis_client.ttl(key)
                return max(int(ttl or 0), 1)
        return 0
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "ratelimit_check_failed",
            exc_info=exc,
            extra={"fields": {"username": username, "ip": ip}},
        )
        return 0


def record_login_failure(redis_client, username: str, ip: str) -> None:
    try:
        _bump(redis_client, _USER_KEY.format(username=username), settings.login_window_seconds)
        _bump(redis_client, _IP_KEY.format(ip=ip), settings.login_window_seconds)
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "ratelimit_record_failed",
            exc_info=exc,
            extra={"fields": {"username": username, "ip": ip}},
        )


def reset_login_failures(redis_client, username: str) -> None:
    """登录成功后清掉该账号的失败计数（IP 计数保留，撞库场景仍要拦）"""
    try:
        redis_client.delete(_USER_KEY.format(username=username))
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "ratelimit_reset_failed",
            exc_info=exc,
            extra={"fields": {"username": username}},
        )
