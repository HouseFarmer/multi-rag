"""登录认证：Redis 会话存储（重启不掉登录）"""
import hashlib
import json
import secrets

import redis
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..db import get_db
from ..models import Dept, User

router = APIRouter(prefix="/api/auth", tags=["auth"])

# Redis 会话（复用 Celery 的 Redis）
_r = redis.Redis.from_url(settings.redis_url, decode_responses=True)
_TTL = 86400  # 24h


def _hash_pw(pw: str) -> str:
    return hashlib.sha256(pw.encode()).hexdigest()


class LoginReq(BaseModel):
    username: str
    password: str


@router.post("/login")
def login(req: LoginReq, db: Session = Depends(get_db)):
    user = db.scalars(select(User).where(User.username == req.username)).first()
    if not user or user.password_hash != _hash_pw(req.password):
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    token = secrets.token_hex(16)
    sess = {
        "user_id": str(user.id),
        "username": user.username,
        "dept_id": str(user.dept_id) if user.dept_id else None,
        "role": user.role,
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
    raw = _r.get(f"sess:{token}")
    if not raw:
        raise HTTPException(status_code=401, detail="未登录或登录已过期")
    # 续期
    _r.expire(f"sess:{token}", _TTL)
    return json.loads(raw)


def require_admin(user: dict = Depends(current_user)) -> dict:
    """依赖：在已登录基础上要求 admin 角色，非管理员返回 403"""
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user
