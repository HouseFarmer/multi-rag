"""登录认证：Redis 会话存储（重启不掉登录）+ RBAC 鉴权依赖。

鉴权分两层：
- ``current_user``：只回答"是谁"，并把该角色的权限点算好挂到会话上（``perms``）
- ``require_permission(Permission.X)``：回答"能不能做这件事"
数据范围（部门隔离）见 ``app/access.py``，与权限点正交。
"""
import json
import secrets
import time
from typing import Callable

import redis
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import audit
from ..config import settings
from ..db import get_db
from ..models import Dept, User
from ..observability import logger
from ..permissions import Permission, has_permission, permission_values
from ..ratelimit import (
    check_login_allowed,
    client_ip,
    record_login_failure,
    reset_login_failures,
)
from ..security import hash_password, needs_rehash, verify_password

router = APIRouter(prefix="/api/auth", tags=["auth"])

# Redis 会话（复用 Celery 的 Redis）
_r = redis.Redis.from_url(settings.redis_url, decode_responses=True)
_TTL = 86400                    # 闲置 24h 过期（每次请求续期）
_ABSOLUTE_TTL = 7 * 86400       # 绝对有效期 7 天，续期也不能超过


class LoginReq(BaseModel):
    username: str
    password: str


@router.post("/login")
def login(req: LoginReq, request: Request = None, db: Session = Depends(get_db)):
    ip = client_ip(request)
    wait_seconds = check_login_allowed(_r, req.username, ip)
    if wait_seconds:
        logger.warning(
            "login_blocked",
            extra={"fields": {"username": req.username, "ip": ip, "retry_after": wait_seconds}},
        )
        audit.record(
            "login_blocked",
            actor_username=req.username,
            result="denied",
            request=request,
            retry_after=wait_seconds,
        )
        raise HTTPException(
            status_code=429,
            detail=f"登录尝试过于频繁，请 {wait_seconds} 秒后再试",
            headers={"Retry-After": str(wait_seconds)},
        )

    user = db.scalars(select(User).where(User.username == req.username)).first()
    if not user or not verify_password(req.password, user.password_hash):
        record_login_failure(_r, req.username, ip)
        logger.warning("login_failed", extra={"fields": {"username": req.username, "ip": ip}})
        audit.record(
            "login_failed",
            actor_username=req.username,
            result="denied",
            request=request,
            reason="bad_credentials",
        )
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    reset_login_failures(_r, req.username)

    # 历史遗留的无盐 SHA-256 哈希，在登录成功后透明升级为新格式
    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(req.password)
        db.commit()

    token = secrets.token_hex(16)
    sess = {
        "user_id": str(user.id),
        "username": user.username,
        "dept_id": str(user.dept_id) if user.dept_id else None,
        "role": user.role,
        "issued_at": int(time.time()),  # 绝对有效期起点
    }
    _r.setex(f"sess:{token}", _TTL, json.dumps(sess))

    dept_name = None
    if user.dept_id:
        dept = db.get(Dept, user.dept_id)
        dept_name = dept.name if dept else None

    audit.record(
        "login_success",
        user={"user_id": user.id, "username": user.username},
        request=request,
        role=user.role,
    )

    return {
        "token": token,
        "username": user.username,
        "dept_id": str(user.dept_id) if user.dept_id else None,
        "dept_name": dept_name,
        "role": user.role,
        # 前端按权限点决定显示哪些入口，不再自己判断 role === "admin"
        "perms": permission_values(user.role),
    }


@router.post("/logout")
def logout(authorization: str = Header(""), request: Request = None):
    token = authorization.replace("Bearer ", "")
    key = f"sess:{token}"
    username = None
    raw = _r.get(key)
    if raw:
        try:
            username = json.loads(raw).get("username")
        except ValueError:
            username = None
    _r.delete(key)
    if username:
        audit.record("logout", actor_username=username, request=request)
    return {"ok": True}


def current_user(authorization: str = Header(""), db: Session = Depends(get_db)) -> dict:
    """依赖：从 header 解析当前登录用户（Redis 查会话）"""
    token = authorization.replace("Bearer ", "")
    key = f"sess:{token}"
    raw = _r.get(key)
    if not raw:
        raise HTTPException(status_code=401, detail="未登录或登录已过期")

    sess = json.loads(raw)
    # 绝对有效期：闲置续期不能把会话无限延长
    issued_at = int(sess.get("issued_at") or 0)
    if time.time() - issued_at > _ABSOLUTE_TTL:
        _r.delete(key)
        raise HTTPException(status_code=401, detail="登录已过期，请重新登录")

    _r.expire(key, _TTL)  # 闲置续期
    sess.pop("issued_at", None)
    # 权限点按角色现算：调整角色后不必等用户重新登录，也不会用到会话里的过期授权
    sess["perms"] = permission_values(sess.get("role"))
    return sess


@router.get("/me")
def me(user: dict = Depends(current_user)):
    """当前登录用户（含权限点）。前端刷新页面时拉一次，避免沿用旧的权限快照"""
    return user


def require_permission(permission: Permission) -> Callable[..., dict]:
    """依赖工厂：接口声明自己需要哪个权限点，角色只负责打包权限点。

    依赖函数自带可读名字（``require_doc_delete``），便于测试断言路由守卫。
    """

    def dependency(user: dict = Depends(current_user)) -> dict:
        if not has_permission(user, permission):
            raise HTTPException(status_code=403, detail=f"缺少权限：{permission.value}")
        return user

    dependency.__name__ = "require_" + permission.value.replace(":", "_")
    return dependency
