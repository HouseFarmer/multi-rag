"""登录认证：Redis 会话存储（重启不掉登录）"""
import json
import secrets
import time

import redis
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..db import get_db
from ..models import Dept, User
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
def login(req: LoginReq, db: Session = Depends(get_db)):
    user = db.scalars(select(User).where(User.username == req.username)).first()
    if not user or not verify_password(req.password, user.password_hash):
        raise HTTPException(status_code=401, detail="用户名或密码错误")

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
    return {
        "token": token,
        "username": user.username,
        "dept_id": str(user.dept_id) if user.dept_id else None,
        "dept_name": dept_name,
        "role": user.role,
    }


@router.post("/logout")
def logout(authorization: str = Header("")):
    token = authorization.replace("Bearer ", "")
    _r.delete(f"sess:{token}")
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
    return sess


def require_admin(user: dict = Depends(current_user)) -> dict:
    """依赖：在已登录基础上要求 admin 角色，非管理员返回 403"""
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user
