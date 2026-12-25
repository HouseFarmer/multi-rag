"""登录限流：用户名/IP 双维度计数、超限 429、成功清零、限流器故障时 fail-open。"""
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app import ratelimit
from app.api import auth
from app.security import hash_password


class _FakeRedis:
    def __init__(self):
        self.store: dict[str, str] = {}
        self.expires: list[tuple[str, int]] = []
        self.deleted: list[str] = []
        self.fail = False

    def _guard(self):
        if self.fail:
            raise ConnectionError("redis 挂了")

    def get(self, key):
        self._guard()
        return self.store.get(key)

    def incr(self, key):
        self._guard()
        self.store[key] = str(int(self.store.get(key) or 0) + 1)
        return int(self.store[key])

    def expire(self, key, ttl):
        self._guard()
        self.expires.append((key, ttl))
        return True

    def ttl(self, key):
        self._guard()
        return 321

    def setex(self, key, ttl, value):
        self.store[key] = value

    def delete(self, key):
        self.deleted.append(key)
        self.store.pop(key, None)


class _FakeDB:
    def __init__(self, user):
        self.user = user
        self.commits = 0

    def scalars(self, _stmt):
        return SimpleNamespace(first=lambda: self.user)

    def get(self, _model, _pk):
        return None

    def commit(self):
        self.commits += 1


def _user(password="hr123"):
    return SimpleNamespace(
        id=uuid.uuid4(),
        username="hr",
        password_hash=hash_password(password),
        role="editor",
        dept_id=None,
    )


@pytest.fixture
def fake_redis(monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(auth, "_r", fake)
    return fake


def _request(forwarded: str | None = None) -> Request:
    headers = [(b"x-forwarded-for", forwarded.encode())] if forwarded else []
    return Request({"type": "http", "headers": headers, "client": ("9.9.9.9", 1234)})


# ---------- 计数与阈值 ----------

def test_allows_until_threshold_then_blocks(fake_redis):
    limit = auth.settings.login_max_attempts
    for _ in range(limit):
        assert ratelimit.check_login_allowed(fake_redis, "hr", "1.1.1.1") == 0
        ratelimit.record_login_failure(fake_redis, "hr", "1.1.1.1")

    assert ratelimit.check_login_allowed(fake_redis, "hr", "1.1.1.1") > 0


def test_counter_expiry_is_set_only_once(fake_redis):
    """每次失败都 expire 会让计数器永不过期，等于永久封号"""
    ratelimit.record_login_failure(fake_redis, "hr", "1.1.1.1")
    ratelimit.record_login_failure(fake_redis, "hr", "1.1.1.1")

    user_expires = [k for k, _ in fake_redis.expires if "user:hr" in k]
    assert len(user_expires) == 1
    assert fake_redis.expires[0][1] == auth.settings.login_window_seconds


def test_ip_dimension_blocks_password_spraying(fake_redis):
    ip_limit = auth.settings.login_ip_max_attempts
    for i in range(ip_limit):
        ratelimit.record_login_failure(fake_redis, f"user{i}", "7.7.7.7")

    # 换用户名也拦得住撞库
    assert ratelimit.check_login_allowed(fake_redis, "another-user", "7.7.7.7") > 0


def test_success_resets_user_counter(fake_redis):
    ratelimit.record_login_failure(fake_redis, "hr", "1.1.1.1")

    ratelimit.reset_login_failures(fake_redis, "hr")

    assert "login:fail:user:hr" in fake_redis.deleted
    # IP 计数保留：同 IP 换账号照样要看频率
    assert fake_redis.store.get("login:fail:ip:1.1.1.1") == "1"


def test_zero_limit_disables_check(fake_redis, monkeypatch):
    monkeypatch.setattr(auth.settings, "login_max_attempts", 0)
    monkeypatch.setattr(auth.settings, "login_ip_max_attempts", 0)
    for _ in range(3):
        ratelimit.record_login_failure(fake_redis, "hr", "1.1.1.1")

    assert ratelimit.check_login_allowed(fake_redis, "hr", "1.1.1.1") == 0


def test_ratelimit_fails_open_when_redis_is_down(fake_redis):
    """Redis 抖动时不能让所有人登不进来"""
    fake_redis.fail = True

    assert ratelimit.check_login_allowed(fake_redis, "hr", "1.1.1.1") == 0
    # 记失败也不应该抛异常
    ratelimit.record_login_failure(fake_redis, "hr", "1.1.1.1")
    ratelimit.reset_login_failures(fake_redis, "hr")


def test_client_ip_prefers_forwarded_header():
    assert ratelimit.client_ip(_request("2.2.2.2, 10.0.0.1")) == "2.2.2.2"
    assert ratelimit.client_ip(_request()) == "9.9.9.9"
    assert ratelimit.client_ip(None) == "unknown"


# ---------- 登录接口集成 ----------

def test_login_returns_429_after_too_many_failures(fake_redis):
    db = _FakeDB(_user())
    limit = auth.settings.login_max_attempts

    for _ in range(limit):
        with pytest.raises(HTTPException) as exc:
            auth.login(auth.LoginReq(username="hr", password="wrong"), request=_request(), db=db)
        assert exc.value.status_code == 401

    with pytest.raises(HTTPException) as exc:
        auth.login(auth.LoginReq(username="hr", password="hr123"), request=_request(), db=db)

    assert exc.value.status_code == 429
    assert exc.value.headers["Retry-After"]
    # 锁定期间连正确口令也不放行，否则爆破者猜中即可直接进入
    assert "频繁" in exc.value.detail


def test_login_success_clears_failures(fake_redis):
    db = _FakeDB(_user())
    with pytest.raises(HTTPException):
        auth.login(auth.LoginReq(username="hr", password="wrong"), request=_request(), db=db)

    auth.login(auth.LoginReq(username="hr", password="hr123"), request=_request(), db=db)

    assert "login:fail:user:hr" in fake_redis.deleted


def test_login_without_request_object_still_works(fake_redis):
    """直接调用（脚本/测试）没有 Request 时不能崩"""
    resp = auth.login(auth.LoginReq(username="hr", password="hr123"), db=_FakeDB(_user()))
    assert resp["username"] == "hr"
