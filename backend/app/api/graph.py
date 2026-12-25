"""知识图谱可视化接口"""
from fastapi import APIRouter, Depends, Query
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..access import scope_for
from ..db import get_db
from ..graph import build_graph
from ..models import Document
from ..permissions import Permission
from .auth import require_permission

router = APIRouter(prefix="/api/graph", tags=["graph"])


@router.get("")
def graph(
    doc_id: str | None = Query(None),
    db: Session = Depends(get_db),
    user: dict = Depends(require_permission(Permission.GRAPH_READ)),
):
    """返回知识图谱 nodes/edges（admin 看全部，普通用户只看自己部门+公开）"""
    scope = scope_for(user)
    if not scope.restricted:
        return build_graph(db)

    # 受限用户：先算出可见文档 id，剩下交给唯一的图谱组装实现
    cond = Document.dept_id.is_(None)
    if scope.dept_id:
        cond = or_(Document.dept_id == scope.dept_id, Document.dept_id.is_(None))
    allowed_ids = db.scalars(select(Document.id).where(cond)).all()
    return build_graph(db, doc_ids=allowed_ids)
