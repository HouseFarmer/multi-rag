"""测试全局夹具。"""
import pytest

from app import audit


class _MemoryAuditSession:
    """把审计写入重定向到内存列表，避免单测去连真实数据库"""

    def __init__(self, sink: list):
        self.sink = sink
        self.pending: list = []

    def add(self, obj):
        self.pending.append(obj)

    def commit(self):
        self.sink.extend(self.pending)
        self.pending.clear()

    def close(self):
        pass


@pytest.fixture(autouse=True)
def audit_sink(monkeypatch):
    """所有测试默认拦截审计写入；需要断言时把它当参数传进来"""
    sink: list = []
    monkeypatch.setattr(audit, "_session_factory", lambda: _MemoryAuditSession(sink))
    return sink
