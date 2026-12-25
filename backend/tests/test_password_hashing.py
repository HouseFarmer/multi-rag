"""口令哈希与登录升级流程的单元测试。

覆盖：PBKDF2 加盐哈希、常量时间校验、旧的无盐 SHA-256 哈希兼容、
登录成功后的透明升级，以及错误口令一律拒绝。
"""
import hashlib
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api import auth
from app.security import (
    ALGORITHM,
    ITERATIONS,
    hash_password,
    is_legacy_hash,
    needs_rehash,
    verify_password,
)


# ---------- security 模块 ----------

def test_hash_password_format_and_random_salt():
    h1 = hash_password("admin123")
    h2 = hash_password("admin123")

    algorithm, iterations, salt, digest = h1.split("$")
    assert algorithm == ALGORITHM
    assert int(iterations) == ITERATIONS
    assert len(salt) == 32
    assert len(digest) == 64
    # 同一口令两次哈希必须不同（随机盐）
    assert h1 != h2
    # 明文不能出现在哈希里
    assert "admin123" not in h1


def test_verify_password_accepts_correct_and_rejects_wrong():
    stored = hash_password("s3cret-pw")
    assert verify_password("s3cret-pw", stored) is True
    assert verify_password("s3cret-pW", stored) is False
    assert verify_password("", stored) is False


def test_verify_password_rejects_empty_and_malformed_hash():
    for stored in ("", "   ", "not-a-hash", "pbkdf2_sha256$abc$x$y", "md5$1000$aa$bb"):
        assert verify_password("any", stored) is False


def test_legacy_sha256_hash_is_still_accepted_and_flagged():
    legacy = hashlib.sha256("hr123".encode()).hexdigest()
    assert is_legacy_hash(legacy) is True
    assert verify_password("hr123", legacy) is True
    assert verify_password("hr124", legacy) is False
    # 旧格式必须标记为需要升级
    assert needs_rehash(legacy) is True


def test_new_hash_does_not_need_rehash():
    assert is_legacy_hash(hash_password("x")) is False
    assert needs_rehash(hash_password("x")) is False
    assert needs_rehash("") is True


def test_low_iteration_hash_needs_rehash():
    salt = "00" * 16
    digest = hashlib.pbkdf2_hmac("sha256", b"pw", salt.encode(), 1000).hex()
    stored = f"{ALGORITHM}$1000${salt}${digest}"
    assert verify_password("pw", stored) is True
    assert needs_rehash(stored) is True


# ---------- 登录接口：旧哈希透明升级 ----------

class _Scalars:
    def __init__(self, user):
        self._user = user

    def first(self):
        return self._user


class _FakeDB:
    """只实现登录路径用到的方法，避免依赖真实数据库"""

    def __init__(self, user):
        self.user = user
        self.committed = False

    def scalars(self, _stmt):
        return _Scalars(self.user)

    def get(self, _model, _pk):
        return None

    def commit(self):
        self.committed = True


@pytest.fixture
def fake_redis(monkeypatch):
    """拦截 Redis 写入，登录逻辑不需要真实 Redis"""
    written = {}

    def _setex(key, ttl, value):
        written[key] = (ttl, value)

    monkeypatch.setattr(auth._r, "setex", _setex)
    return written


def _make_user(password_hash: str):
    return SimpleNamespace(
        id=uuid.uuid4(),
        username="hr",
        password_hash=password_hash,
        role="editor",
        dept_id=None,
    )


def test_login_upgrades_legacy_hash(fake_redis):
    legacy = hashlib.sha256("hr123".encode()).hexdigest()
    db = _FakeDB(_make_user(legacy))

    resp = auth.login(auth.LoginReq(username="hr", password="hr123"), db=db)

    assert resp["username"] == "hr"
    assert resp["token"] in {k.replace("sess:", "") for k in fake_redis}
    assert db.committed is True
    upgraded = db.user.password_hash
    assert is_legacy_hash(upgraded) is False
    assert verify_password("hr123", upgraded) is True


def test_login_does_not_rehash_current_hash(fake_redis):
    current = hash_password("hr123")
    db = _FakeDB(_make_user(current))

    auth.login(auth.LoginReq(username="hr", password="hr123"), db=db)

    assert db.user.password_hash == current
    assert db.committed is False


def test_login_rejects_wrong_password_without_writing(fake_redis):
    legacy = hashlib.sha256("hr123".encode()).hexdigest()
    db = _FakeDB(_make_user(legacy))

    with pytest.raises(HTTPException) as exc:
        auth.login(auth.LoginReq(username="hr", password="wrong"), db=db)

    assert exc.value.status_code == 401
    assert db.committed is False
    assert db.user.password_hash == legacy
    assert fake_redis == {}


def test_login_rejects_unknown_user(fake_redis):
    db = _FakeDB(None)

    with pytest.raises(HTTPException) as exc:
        auth.login(auth.LoginReq(username="nobody", password="x"), db=db)

    assert exc.value.status_code == 401
    assert fake_redis == {}
