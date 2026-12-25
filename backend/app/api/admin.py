"""管理后台：问答审计 + 知识库健康度 + 操作审计查询"""
import datetime

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import audit
from ..db import get_db
from ..models import AuditLog, Document, DocStatus, QAEvent
from ..permissions import Permission
from .auth import require_permission

router = APIRouter(prefix="/api/admin", tags=["admin"])


@router.get("/audit")
def audit_logs(
    limit: int = 50,
    db: Session = Depends(get_db),
    user: dict = Depends(require_permission(Permission.AUDIT_READ)),
    request: Request = None,
):
    rows = db.scalars(
        select(QAEvent).order_by(QAEvent.created_at.desc()).limit(limit)
    ).all()
    # 谁看过审计留痕本身也要可查
    audit.record("audit_view", user=user, request=request, limit=limit)
    return [
        {
            "event_id": str(r.id),
            "question": r.question,
            "answer": (r.answer or "")[:300],
            "feedback": r.feedback,
            "created_at": r.created_at,
        }
        for r in rows
    ]


@router.get("/audit-logs")
def operation_logs(
    action: str | None = None,
    actor: str | None = None,
    limit: int = 100,
    db: Session = Depends(get_db),
    user: dict = Depends(require_permission(Permission.AUDIT_READ)),
):
    """操作审计：登录、上传、删除、下载等动作的留痕（含被拒绝的越权尝试）"""
    q = select(AuditLog).order_by(AuditLog.created_at.desc()).limit(min(max(limit, 1), 500))
    if action:
        q = q.where(AuditLog.action == action)
    if actor:
        q = q.where(AuditLog.actor_username == actor)
    rows = db.scalars(q).all()
    return [
        {
            "id": str(r.id),
            "created_at": r.created_at,
            "actor": r.actor_username,
            "action": r.action,
            "result": r.result,
            "target_type": r.target_type,
            "target_id": r.target_id,
            "client_ip": r.client_ip,
            "request_id": r.request_id,
            "detail": r.detail,
        }
        for r in rows
    ]


@router.get("/health")
def knowledge_health(
    db: Session = Depends(get_db),
    user: dict = Depends(require_permission(Permission.AUDIT_READ)),
):
    """知识库健康度：文档总量 / 就绪量 / 失败量 / 过期文档 / 低反馈 badcase"""
    total = db.scalar(select(func.count(Document.id))) or 0
    ready = db.scalar(select(func.count(Document.id)).where(Document.status == DocStatus.READY)) or 0
    failed = db.scalar(select(func.count(Document.id)).where(Document.status == DocStatus.FAILED)) or 0

    # 过期文档：doc_date 或 created_at 超过 365 天
    year_ago = datetime.datetime.utcnow() - datetime.timedelta(days=365)
    expired = db.scalar(
        select(func.count(Document.id)).where(
            func.coalesce(Document.doc_date, Document.created_at) < year_ago
        )
    ) or 0

    # 差评 bad case 数（反馈学习）
    bad_cases = db.scalar(
        select(func.count(QAEvent.id)).where(QAEvent.feedback == -1)
    ) or 0

    # 零命中盲区：就绪但从未被问答命中的文档
    blind = db.scalar(
        select(func.count(Document.id)).where(
            (Document.status == DocStatus.READY)
            & ((Document.hit_count == 0) | (Document.hit_count.is_(None)))
        )
    ) or 0

    return {
        "total_docs": total,
        "ready_docs": ready,
        "failed_docs": failed,
        "expired_docs": expired,
        "blind_docs": blind,
        "bad_cases": bad_cases,
        "coverage_rate": round(ready / total, 3) if total else 0,
    }
