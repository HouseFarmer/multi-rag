"""问答：SSE 流式输出 + 引用溯源 + 审计落库 + 部门权限过滤"""
import json

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..access import scope_for
from ..db import get_db
from ..embedding import embed_query
from ..llm import answer_stream
from ..models import Chunk, Document, QAEvent
from ..permissions import Permission
from ..retrieval import hybrid_retrieve
from .auth import require_permission

router = APIRouter(prefix="/api/qa", tags=["qa"])


class AskReq(BaseModel):
    question: str
    dept_id: str | None = None  # 仅记录用途；实际可见范围一律以登录用户为准


@router.post("/ask")
def ask(
    req: AskReq,
    user: dict = Depends(require_permission(Permission.QA_ASK)),
    db: Session = Depends(get_db),
):
    # 权限隔离：可见范围只由登录用户决定；拿不到部门时只检索公开文档（fail-closed）
    scope = scope_for(user)

    # 1. 向量化问题
    qvec = embed_query(req.question)

    # 2. 混合检索（带部门权限过滤）
    candidates = hybrid_retrieve(req.question, qvec, scope)
    # 整体置信度：取第一条候选的置信度
    overall_conf = candidates[0].get("confidence", 0.0) if candidates else 0.0

    # 从 PG 补 doc_id / bbox（用于 PDF 高亮预览）
    chunk_ids = [c["chunk_id"] for c in candidates]
    chunk_rows = db.scalars(select(Chunk).where(Chunk.id.in_(chunk_ids))).all() if chunk_ids else []
    chunk_map = {str(ch.id): ch for ch in chunk_rows}

    sources = [
        {
            "chunk_id": c["chunk_id"],
            "doc_id": c.get("doc_id"),
            "filename": c.get("filename"),
            "page_no": c.get("page_no"),
            "bbox": getattr(chunk_map.get(c["chunk_id"]), "bbox", None),
            "content": c.get("content", "")[:200],
            "score": c.get("rrf_score"),
            "confidence": c.get("confidence"),
        }
        for c in candidates
    ]

    # 3. 命中文档 hit_count +1（用于盲区报告）
    hit_doc_ids = set(s["doc_id"] for s in sources if s.get("doc_id"))
    if hit_doc_ids:
        db.execute(
            Document.__table__.update()
            .where(Document.id.in_(hit_doc_ids))
            .values(hit_count=Document.hit_count + 1)
        )

    # 4. 审计记录（先生成占位，答案流式回填）
    event = QAEvent(
        user_id=user["user_id"],
        question=req.question,
        sources=json.dumps(sources, ensure_ascii=False),
    )
    db.add(event)
    db.commit()
    db.refresh(event)

    # 4. SSE 流式生成
    def gen():
        # 先下发 sources 事件，前端立刻展示引用卡片
        yield f"event: sources\ndata: {json.dumps(sources, ensure_ascii=False)}\n\n"

        answer_parts = []
        for token in answer_stream(req.question, candidates):
            answer_parts.append(token)
            yield f"data: {json.dumps({'token': token}, ensure_ascii=False)}\n\n"

        # 结束事件：回填答案 + 审计 id
        full = "".join(answer_parts)
        event.answer = full
        db.add(event)
        db.commit()
        yield f"event: done\ndata: {json.dumps({'event_id': str(event.id), 'confidence': overall_conf}, ensure_ascii=False)}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")


class FeedbackReq(BaseModel):
    event_id: str
    feedback: int  # 1 / -1


@router.post("/feedback")
def feedback(
    req: FeedbackReq,
    db: Session = Depends(get_db),
    user: dict = Depends(require_permission(Permission.QA_FEEDBACK)),
):
    event = db.get(QAEvent, req.event_id)
    if not event:
        return {"error": "not found"}
    if str(event.user_id) != user["user_id"]:
        raise HTTPException(status_code=403, detail="无权修改他人的问答记录")
    event.feedback = req.feedback
    db.commit()
    return {"ok": True}


@router.get("/history")
def history(
    limit: int = 50,
    db: Session = Depends(get_db),
    user: dict = Depends(require_permission(Permission.QA_HISTORY)),
):
    """返回当前用户最近的问答记录（含答案与引用），用于刷新后恢复对话"""
    rows = db.scalars(
        select(QAEvent)
        .where(QAEvent.user_id == user["user_id"])
        .order_by(QAEvent.created_at.desc())
        .limit(limit)
    ).all()
    out = []
    for e in reversed(rows):  # 按时间正序返回
        if not e.answer:
            continue  # 跳过未完成的
        out.append({
            "event_id": str(e.id),
            "question": e.question,
            "answer": e.answer,
            "sources": json.loads(e.sources) if e.sources else [],
            "created_at": e.created_at,
        })
    return out
