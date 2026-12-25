"""知识图谱可视化接口"""
from fastapi import APIRouter, Depends, Query
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..access import scope_for
from ..db import get_db
from ..models import Document, KGEdge
from .auth import current_user

router = APIRouter(prefix="/api/graph", tags=["graph"])


@router.get("")
def graph(
    doc_id: str | None = Query(None),
    db: Session = Depends(get_db),
    user: dict = Depends(current_user),
):
    """返回知识图谱 nodes/edges（admin 看全部，普通用户只看自己部门+公开）"""
    q = db.query(KGEdge)
    scope = scope_for(user)
    if scope.restricted:
        # 受限用户：本部门 + 公开文档；没有部门时只看公开，不能退化成"不过滤"
        cond = Document.dept_id.is_(None)
        if scope.dept_id:
            cond = or_(Document.dept_id == scope.dept_id, Document.dept_id.is_(None))
        allowed_ids = db.scalars(select(Document.id).where(cond)).all()
        if not allowed_ids:
            return {"nodes": [], "edges": []}
        q = q.filter(KGEdge.doc_id.in_(allowed_ids))

    edges = q.limit(500).all()
    if not edges:
        return {"nodes": [], "edges": []}

    agg: dict[tuple, dict] = {}
    for e in edges:
        key = (e.subject, e.relation, e.obj)
        if key not in agg:
            agg[key] = {"weight": 1, "doc_id": str(e.doc_id)}
        else:
            agg[key]["weight"] += 1

    nodes: dict[str, dict] = {}
    out_edges = []
    for (s, r, o), meta in agg.items():
        for name in (s, o):
            if name not in nodes:
                nodes[name] = {"id": name, "label": name, "degree": 0}
        nodes[s]["degree"] += 1
        nodes[o]["degree"] += 1
        out_edges.append({"source": s, "target": o, "relation": r, "weight": meta["weight"]})

    return {"nodes": list(nodes.values()), "edges": out_edges}
