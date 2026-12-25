"""会话删除接口：只删自己的记录，非法 id 不触发数据库错误。"""
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api import conversations


class _FakeDB:
    def __init__(self, conv=None):
        self.conv = conv
        self.deleted = []
        self.commits = 0
        self.lookups = []

    def get(self, _model, key):
        self.lookups.append(key)
        return self.conv

    def delete(self, obj):
        self.deleted.append(obj)

    def commit(self):
        self.commits += 1


def test_delete_own_conversation_removes_row():
    conv_id = uuid.uuid4()
    conv = SimpleNamespace(id=conv_id, user_id="u1")
    db = _FakeDB(conv)

    resp = conversations.delete_conversation(str(conv_id), user={"user_id": "u1"}, db=db)

    assert resp == {"ok": True}
    assert db.deleted == [conv]
    assert db.commits == 1


def test_delete_other_users_conversation_is_ignored():
    conv_id = uuid.uuid4()
    conv = SimpleNamespace(id=conv_id, user_id="u2")
    db = _FakeDB(conv)

    resp = conversations.delete_conversation(str(conv_id), user={"user_id": "u1"}, db=db)

    assert resp == {"ok": True}
    assert db.deleted == []
    assert db.commits == 0


def test_delete_unknown_conversation_is_noop():
    db = _FakeDB(None)

    assert conversations.delete_conversation(str(uuid.uuid4()), user={"user_id": "u1"}, db=db) == {"ok": True}
    assert db.deleted == []


def test_delete_invalid_id_returns_404_without_touching_db():
    """非 UUID 直接落到 Postgres 会抛 DataError（500），这里提前挡住"""
    db = _FakeDB(None)

    with pytest.raises(HTTPException) as exc:
        conversations.delete_conversation("not-a-uuid", user={"user_id": "u1"}, db=db)

    assert exc.value.status_code == 404
    assert db.lookups == []
