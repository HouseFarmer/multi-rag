"""会话有效期测试：闲置续期不能无限延长，超过绝对有效期必须重新登录。"""
import json
import time
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api import auth
from app.security import hash_password


class _FakeRedis:
    """只实现会话相关的几个命令"""

    def __init__(self):
        self.store: dict[str, str] = {}
        self.expires: list[tuple[str, int]] = []
        self.deleted: list[str] = []

    def setex(self, key, ttl, value):
        self.store[key] = value
        self.expires.append((key, ttl))

    def get(self, key):
        return self.store.get(key)

    def expire(self, key, ttl):
        self.expires.append((key, ttl))
        return True

    def delete(self, key):
        self.deleted.append(key)
        self.store.pop(key, None)


class _Scalars:
    def __init__(self, user):
        self._user = user

    def first(self):
        return self._user


class _FakeDB:
    def __init__(self, user):
        self.user = user

    def scalars(self, _stmt):
        return _Scalars(self.user)

    def get(self, _model, _pk):
        return None

    def commit(self):
        return None


@pytest.fixture
def fake_redis(monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(auth, "_r", fake)
    return fake


def _put_session(fake_redis, token: str, session: dict) -> str:
    key = f"sess:{token}"
    fake_redis.store[key] = json.dumps(session)
    return key


def _session(issued_at: int | None = None) -> dict:
    sess = {
        "user_id": str(uuid.uuid4()),
        "username": "hr",
        "dept_id": "dept-hr",
        "role": "editor",
    }
    if issued_at is not None:
        sess["issued_at"] = issued_at
    return sess


# ---------- 登录写入 issued_at ----------

def test_login_records_issued_at(fake_redis):
    user = SimpleNamespace(
        id=uuid.uuid4(),
        username="hr",
        password_hash=hash_password("hr123"),
        role="editor",
        dept_id=None,
    )

    resp = auth.login(auth.LoginReq(username="hr", password="hr123"), db=_FakeDB(user))

    stored = json.loads(fake_redis.store[f"sess:{resp['token']}"])
    assert stored["username"] == "hr"
    assert abs(stored["issued_at"] - time.time()) < 5
    # 首次写入的 TTL 是闲置过期时间
    assert fake_redis.expires[0][1] == auth._TTL


# ---------- current_user ----------

def test_current_user_renews_idle_ttl(fake_redis):
    token = "tok-renew"
    _put_session(fake_redis, token, _session(issued_at=int(time.time())))

    user = auth.current_user(authorization=f"Bearer {token}")

    assert user["username"] == "hr"
    assert "issued_at" not in user  # 内部字段不对外暴露
    assert (f"sess:{token}", auth._TTL) in fake_redis.expires


def test_current_user_rejects_session_past_absolute_ttl(fake_redis):
    """回归：以前每次请求都续期，会话可以无限延长"""
    token = "tok-expired"
    key = _put_session(
        fake_redis, token, _session(issued_at=int(time.time()) - auth._ABSOLUTE_TTL - 1)
    )

    with pytest.raises(HTTPException) as exc:
        auth.current_user(authorization=f"Bearer {token}")

    assert exc.value.status_code == 401
    assert fake_redis.deleted == [key]
    assert token not in fake_redis.store


def test_current_user_rejects_session_without_issued_at(fake_redis):
    """旧版会话没有签发时间，无法证明年龄 → 要求重新登录"""
    token = "tok-legacy"
    _put_session(fake_redis, token, _session())

    with pytest.raises(HTTPException) as exc:
        auth.current_user(authorization=f"Bearer {token}")

    assert exc.value.status_code == 401
    assert fake_redis.deleted == [f"sess:{token}"]


def test_current_user_rejects_missing_session(fake_redis):
    with pytest.raises(HTTPException) as exc:
        auth.current_user(authorization="Bearer nope")

    assert exc.value.status_code == 401
    assert fake_redis.expires == []


def test_current_user_accepts_session_inside_window(fake_redis):
    token = "tok-ok"
    _put_session(
        fake_redis, token, _session(issued_at=int(time.time()) - auth._ABSOLUTE_TTL + 60)
    )

    assert auth.current_user(authorization=f"Bearer {token}")["role"] == "editor"


# ---------- 权限点随会话下发 ----------

def test_login_returns_perms_for_role(fake_redis):
    user = SimpleNamespace(
        id=uuid.uuid4(),
        username="hr",
        password_hash=hash_password("hr123"),
        role="editor",
        dept_id=None,
    )

    resp = auth.login(auth.LoginReq(username="hr", password="hr123"), db=_FakeDB(user))

    assert "doc:upload" in resp["perms"]
    # 编辑器没有审计权限，前端据此不显示管理后台
    assert "audit:read" not in resp["perms"]


def test_current_user_injects_perms_from_role(fake_redis):
    """老会话里没有 perms 字段，也要能拿到按角色算出来的权限点"""
    token = "tok-perms"
    _put_session(fake_redis, token, _session(issued_at=int(time.time())))

    user = auth.current_user(authorization=f"Bearer {token}")

    assert user["perms"] == auth.permission_values("editor")


def test_me_returns_current_user_with_perms(fake_redis):
    token = "tok-me"
    _put_session(fake_redis, token, _session(issued_at=int(time.time())))

    me = auth.me(user=auth.current_user(authorization=f"Bearer {token}"))

    assert me["username"] == "hr"
    assert "doc:read" in me["perms"]
