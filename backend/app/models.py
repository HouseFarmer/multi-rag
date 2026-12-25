import datetime
import enum
import uuid

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from .db import Base


def _uuid() -> uuid.UUID:
    return uuid.uuid4()


def _now() -> datetime.datetime:
    return datetime.datetime.utcnow()


class Dept(Base):
    """部门：用于部门级权限隔离"""

    __tablename__ = "depts"
    id = Column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    name = Column(String(64), unique=True, nullable=False, index=True)


class User(Base):
    __tablename__ = "users"
    id = Column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    username = Column(String(64), unique=True, nullable=False, index=True)
    password_hash = Column(String(128), nullable=False, default="")
    role = Column(String(16), nullable=False, default="viewer")  # admin / editor / viewer
    dept_id = Column(UUID(as_uuid=True), ForeignKey("depts.id"), nullable=True)

    dept = relationship("Dept")


class DocStatus(str, enum.Enum):
    PENDING = "pending"
    PARSING = "parsing"
    READY = "ready"
    FAILED = "failed"


class Document(Base):
    """知识库文档"""

    __tablename__ = "documents"
    id = Column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    filename = Column(String(512), nullable=False)
    file_path = Column(String(1024), nullable=False)
    mime_type = Column(String(128))
    size_bytes = Column(Integer)
    dept_id = Column(UUID(as_uuid=True), ForeignKey("depts.id"), index=True)
    status = Column(Enum(DocStatus), default=DocStatus.PENDING, index=True)
    chunk_count = Column(Integer, default=0)
    # 解析失败原因： worker 把异常摘要写这里，前端能直接看到"为什么失败"
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime, default=_now)
    # 用于"过期文档检测"
    doc_date = Column(DateTime, nullable=True)
    # 用于"盲区报告"：被问答命中的次数
    hit_count = Column(Integer, default=0)

    dept = relationship("Dept")


class Chunk(Base):
    """文档切块：保留 page_no / bbox 用于 PDF 高亮定位"""

    __tablename__ = "chunks"
    id = Column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    doc_id = Column(UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), index=True)
    seq = Column(Integer, nullable=False)          # 块在文档内的顺序
    content = Column(Text, nullable=False)
    page_no = Column(Integer, nullable=True)      # PDF 定位
    bbox = Column(String(64), nullable=True)     # "x1,y1,x2,y2"
    qdrant_point_id = Column(String(64), unique=True)
    created_at = Column(DateTime, default=_now)

    doc = relationship("Document")


class QAEvent(Base):
    """问答审计日志"""

    __tablename__ = "qa_events"
    id = Column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), index=True)
    question = Column(Text, nullable=False)
    answer = Column(Text)
    # 引用的 chunk ids，逗号分隔
    sources = Column(Text)
    confidence = Column(Float)
    feedback = Column(Integer, nullable=True)   # 1 赞 / -1 踩
    created_at = Column(DateTime, default=_now, index=True)


class KGEdge(Base):
    """知识图谱三元组：主体 - 关系 - 客体"""

    __tablename__ = "kg_edges"
    id = Column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    doc_id = Column(UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), index=True)
    subject = Column(String(256), nullable=False, index=True)
    relation = Column(String(128), nullable=False)
    obj = Column(String(256), nullable=False, index=True)
    created_at = Column(DateTime, default=_now)


class Conversation(Base):
    """前端会话：多设备同步"""

    __tablename__ = "conversations"
    id = Column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), index=True)
    title = Column(String(256), default="新对话")
    # 完整消息列表 JSON：[{role, text, sources, event_id, feedback, confidence}]
    messages = Column(Text, default="[]")
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)


class AuditLog(Base):
    """操作审计：谁在什么时候对什么做了什么。

    合规场景要求"失败/被拒绝的操作也要留痕"，因此写入走独立事务，
    不与业务事务一起回滚（见 app/audit.py）。
    """

    __tablename__ = "audit_logs"
    id = Column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    created_at = Column(DateTime, default=_now, index=True)
    # 用户被删除后审计仍要可读，故存字符串而不是外键
    actor_id = Column(String(64), nullable=True)
    actor_username = Column(String(64), nullable=True, index=True)
    action = Column(String(64), nullable=False, index=True)   # login_success / doc_delete ...
    target_type = Column(String(32), nullable=True)           # document / user / session
    target_id = Column(String(64), nullable=True)
    result = Column(String(16), nullable=False, default="success")  # success / denied / failed
    client_ip = Column(String(64), nullable=True)
    # 与结构化日志的 trace id 对齐，可按 id 串起日志与审计
    request_id = Column(String(32), nullable=True, index=True)
    detail = Column(Text, nullable=True)                      # JSON 字符串
