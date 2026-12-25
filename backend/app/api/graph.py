"""知识图谱可视化接口"""
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from ..db import get_db
from ..graph import get_graph
from .auth import current_user

router = APIRouter(prefix="/api/graph", tags=["graph"])


@router.get("")
def graph(
    doc_id: str | None = Query(None),
    db: Session = Depends(get_db),
    user: dict = Depends(current_user),
):
    """返回知识图谱 nodes/edges（admin 看全部，普通用户只看自己部门+公开）"""
    from ..models import Document, KGEdge

    q = db.query(KGEdge)
    # 权限过滤：普通用户只能看 自己部门 + 公开 文档的三元组
    if user.get("dept_id") and user.get("role") != "admin":
        allowed_ids = [str(d.id) for d in db.query(Document.id).filter(
            (Document.dept_id == user["dept_id"]) | (Document.dept_id.is_(None))
        ).all()]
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
