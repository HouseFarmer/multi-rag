"""种子账号测试：仓库不保留默认口令，口令完全由 .env 的 SEED_*_PASSWORD 决定。"""
import uuid
from types import SimpleNamespace

import pytest

from app import main
from app.models import User
from app.security import hash_password, verify_password

DEPTS = {name: SimpleNamespace(id=uuid.uuid4()) for name in ("all", "hr", "finance", "rd")}


class _Query:
    def __init__(self, users):
        self._users = users
        self._name = None

    def filter(self, expr, *_args, **_kwargs):
        # User.username == 'admin' 这类表达式，取右值即用户名
        self._name = expr.right.value
        return self

    def first(self):
        return self._users.get(self._name)


class _FakeSession:
    def __init__(self, users=()):
        self.users = {u.username: u for u in users}
        self.added = []

    def query(self, _model):
        return _Query(self.users)

    def add(self, obj):
        self.added.append(obj)


@pytest.fixture(autouse=True)
def no_seed_passwords(monkeypatch):
    """默认四个种子口令都为空，用例里按需覆盖"""
    for field in (
        "seed_admin_password",
        "seed_hr_password",
        "seed_finance_password",
        "seed_rd_password",
    ):
        monkeypatch.setattr(main.settings, field, "")


def _existing(username, password, role="editor", dept_id=None):
    return SimpleNamespace(
        username=username,
        password_hash=hash_password(password),
        role=role,
        dept_id=dept_id,
    )


def test_no_password_means_no_account_created():
    db = _FakeSession()

    main._seed_users(db, DEPTS)

    assert db.added == []


def test_configured_password_creates_admin():
    main.settings.seed_admin_password = "Str0ng-Admin-Pass"

    db = _FakeSession()
    main._seed_users(db, DEPTS)

    assert len(db.added) == 1
    created = db.added[0]
    assert isinstance(created, User)
    assert created.username == "admin"
    assert created.role == "admin"
    assert created.dept_id == DEPTS["all"].id
    assert verify_password("Str0ng-Admin-Pass", created.password_hash)
    assert not verify_password("admin123", created.password_hash)


def test_configured_password_resets_existing_account():
    """回归：以前只补空口令，已存在的账号改不了密码"""
    main.settings.seed_hr_password = "Str0ng-Hr-Pass"

    user = _existing("hr", "hr123")
    db = _FakeSession([user])
    main._seed_users(db, DEPTS)

    assert verify_password("Str0ng-Hr-Pass", user.password_hash)
    assert not verify_password("hr123", user.password_hash)


def test_existing_account_keeps_password_when_env_missing():
    user = _existing("finance", "finance123")
    db = _FakeSession([user])
    before = user.password_hash

    main._seed_users(db, DEPTS)

    assert user.password_hash == before
    assert verify_password("finance123", user.password_hash)


def test_existing_account_gets_role_and_dept_backfilled():
    user = _existing("rd", "rd123", role="viewer", dept_id=None)
    db = _FakeSession([user])

    main._seed_users(db, DEPTS)

    assert user.role == "editor"
    assert user.dept_id == DEPTS["rd"].id


def test_only_configured_accounts_are_created():
    main.settings.seed_admin_password = "Str0ng-Admin-Pass"

    db = _FakeSession()
    main._seed_users(db, DEPTS)

    assert [u.username for u in db.added] == ["admin"]
