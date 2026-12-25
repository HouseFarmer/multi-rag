"""操作审计：谁在什么时候对什么做了什么。

两个企业场景的硬要求：
1. **失败/被拒绝的操作也要留痕**（谁试图删除别人的文档，必须查得到）
   → 审计用独立 session 写入，业务事务回滚不会把审计一起回滚
2. **审计失败不能反过来搞崩业务**
   → 写审计抛异常只记日志，接口照常返回
"""
from __future__ import annotations

import json

from .db import SessionLocal
from .models import AuditLog
from .observability import current_request_id, logger
from .ratelimit import client_ip

# 测试可替换成内存 session
_session_factory = SessionLocal


def record(
    action: str,
    *,
    user: dict | None = None,
    actor_username: str | None = None,
    result: str = "success",
    target_type: str | None = None,
    target_id: str | None = None,
    request=None,
    **detail,
) -> None:
    """写一条审计记录。``user`` 传登录会话里的 dict（含 user_id / username）。"""
    user = user or {}
    actor = actor_username or user.get("username")
    target = None if target_id is None else str(target_id)
    entry = AuditLog(
        actor_id=str(user.get("user_id")) if user.get("user_id") else None,
        actor_username=actor,
        action=action,
        target_type=target_type,
        target_id=target,
        result=result,
        client_ip=client_ip(request),
        request_id=current_request_id(),
        detail=json.dumps(detail, ensure_ascii=False, default=str) if detail else None,
    )
    try:
        session = _session_factory()
        try:
            session.add(entry)
            session.commit()
        finally:
            session.close()
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "audit_write_failed",
            exc_info=exc,
            extra={"fields": {"action": action, "target_id": target}},
        )
    else:
        # 注意：session 已关闭，ORM 对象处于 detached 状态，只能读先存下来的局部变量
        logger.info(
            "audit_recorded",
            extra={
                "fields": {
                    "action": action,
                    "result": result,
                    "actor": actor,
                    "target_type": target_type,
                    "target_id": target,
                }
            },
        )
