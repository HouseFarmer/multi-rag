"""问答：SSE 流式输出 + 引用溯源 + 审计落库 + 部门权限过滤 + 多模态附件。

两种入口：
- ``POST /api/qa/ask``             纯文本提问，只检索知识库
- ``POST /api/qa/ask/with-files``  带附件提问（图片/表格/PDF/Word/PPT），
  附件当轮解析后排在引用最前，可选"同时存入知识库"复用

两条入口共用同一条 SSE 生成链路，前端只需处理一种流格式。
"""
import hashlib
import json
import re

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import attachments as chat_attachments
from .. import audit
from ..access import scope_for
from ..db import get_db
from ..embedding import embed_query
from ..llm import answer_stream
from ..models import Chunk, Document, QAEvent
from ..observability import logger
from ..permissions import Permission, has_permission
from ..retrieval import hybrid_retrieve
from .auth import require_permission
from .documents import create_document_record

router = APIRouter(prefix="/api/qa", tags=["qa"])

# 解析器自动生成的表格标题行（不含业务信息，去重时要忽略）
_TABLE_TITLE_LINE = re.compile(r"^\[(?:表格|Sheet):[^\]]*\]$", re.MULTILINE)


class AskReq(BaseModel):
    question: str
    dept_id: str | None = None  # 仅记录用途；实际可见范围一律以登录用户为准


# ---------------------------------------------------------------- 公共步骤

def _kb_candidates(question: str, user: dict) -> list[dict]:
    """向量化问题 + 混合检索（部门权限过滤在检索层完成）"""
    qvec = embed_query(question)
    return hybrid_retrieve(question, qvec, scope_for(user))


def _content_key(candidate: dict) -> str:
    """候选块的内容指纹：忽略空白差异与自动生成的表格标题后取哈希。

    解析器给表格加的 ``[表格: xxx]`` / ``[Sheet: xxx]`` 标题不含业务信息，
    且历史数据里可能带落盘文件名（uuid），不剔掉会让"同一份内容"哈希不同、去重失效。
    """
    raw = _TABLE_TITLE_LINE.sub("", candidate.get("content") or "")
    text = " ".join(raw.split())
    if not text:
        return str(candidate.get("chunk_id") or "")
    return hashlib.sha1(text.encode("utf-8", "ignore")).hexdigest()


def _merge_candidates(primary: list[dict], secondary: list[dict]) -> list[dict]:
    """合并两组候选并做内容去重，先出现者（附件）优先。

    同一份文件既随问题上传、又早已入库时，两路会召回内容完全相同的块，
    模型拿到重复上下文后会给出 [1][2][3][4][5] 这类没有信息量的重复引用。
    """
    seen: set[str] = set()
    merged: list[dict] = []
    for cand in list(primary) + list(secondary):
        key = _content_key(cand)
        if key in seen:
            continue
        seen.add(key)
        merged.append(cand)
    return merged


def _build_sources(db: Session, candidates: list[dict]) -> list[dict]:
    """组装引用列表。

    知识库块从 PG 补 bbox（用于 PDF 高亮定位）；附件块没有文档记录，
    直接用解析阶段自带的 bbox，``kind`` 让前端区分"知识库"与"本轮附件"。
    """
    kb_ids = [c["chunk_id"] for c in candidates if c.get("kind") != "attachment"]
    rows = db.scalars(select(Chunk).where(Chunk.id.in_(kb_ids))).all() if kb_ids else []
    chunk_map = {str(ch.id): ch for ch in rows}

    sources = []
    for c in candidates:
        row = chunk_map.get(c["chunk_id"])
        sources.append(
            {
                "chunk_id": c["chunk_id"],
                "doc_id": c.get("doc_id"),
                "filename": c.get("filename"),
                "page_no": c.get("page_no"),
                "bbox": getattr(row, "bbox", None) or c.get("bbox"),
                "content": c.get("content", "")[:200],
                "score": c.get("rrf_score"),
                "confidence": c.get("confidence"),
                "kind": c.get("kind", "kb"),
            }
        )
    return sources


def _overall_confidence(candidates: list[dict]) -> float:
    """整体置信度：取所有候选里最高的置信度/精排分。

    不能只看 Top1——去重会移除"检索阶段的 Top1 副本"，
    若只读 Top1 就会把置信度显示成 0%。
    """
    scores: list[float] = []
    for c in candidates:
        value = c.get("confidence")
        if value is None:
            value = c.get("rerank_score")
        if value is not None:
            scores.append(float(value))
    return max(scores) if scores else 0.0


def _respond(
    question: str,
    candidates: list[dict],
    sources: list[dict],
    user: dict,
    db: Session,
    extra_meta: dict | None = None,
) -> StreamingResponse:
    """命中计数 + 审计占位 + 返回 SSE 流"""
    hit_doc_ids = set(s["doc_id"] for s in sources if s.get("doc_id"))
    if hit_doc_ids:
        db.execute(
            Document.__table__.update()
            .where(Document.id.in_(hit_doc_ids))
            .values(hit_count=Document.hit_count + 1)
        )

    # 先生成占位记录，答案在流式过程中回填
    event = QAEvent(
        user_id=user["user_id"],
        question=question,
        sources=json.dumps(sources, ensure_ascii=False),
    )
    db.add(event)
    db.commit()
    db.refresh(event)

    return StreamingResponse(
        _sse_answer(
            question,
            candidates,
            sources,
            event,
            _overall_confidence(candidates),
            db,
            extra_meta=extra_meta,
        ),
        media_type="text/event-stream",
    )


# ---------------------------------------------------------------- 纯文本提问

@router.post("/ask")
def ask(
    req: AskReq,
    user: dict = Depends(require_permission(Permission.QA_ASK)),
    db: Session = Depends(get_db),
):
    question = (req.question or "").strip()
    if not question:
        raise HTTPException(status_code=400, detail="问题不能为空")

    candidates = _kb_candidates(question, user)
    return _respond(question, candidates, _build_sources(db, candidates), user, db)


# ---------------------------------------------------------------- 带附件提问

def _attachment_error_detail(prepared: chat_attachments.PreparedAttachments) -> str:
    reasons = [f"{m['name']}：{m.get('error', '解析失败')}" for m in prepared.metas]
    if not reasons:
        return "附件未解析出可用内容"
    return "附件均未解析出可用内容（" + "；".join(reasons) + "）"


@router.post("/ask/with-files")
def ask_with_files(
    question: str = Form(...),
    files: list[UploadFile] = File(default=[]),
    save_to_kb: bool = Form(False),
    user: dict = Depends(require_permission(Permission.QA_ASK)),
    db: Session = Depends(get_db),
    request: Request = None,
):
    """带附件提问：附件当轮解析后与知识库结果合并，附件引用排在最前。

    附件默认不留存；``save_to_kb=True`` 时额外走一遍文档入库（需要 doc:upload），
    归属部门规则与普通上传完全一致。
    """
    question = (question or "").strip()
    if not question:
        raise HTTPException(status_code=400, detail="问题不能为空")

    if save_to_kb and not has_permission(user, Permission.DOC_UPLOAD):
        raise HTTPException(status_code=403, detail="缺少 doc:upload 权限，无法将附件存入知识库")

    prepared = chat_attachments.prepare(files, question, keep_files=save_to_kb)
    if not prepared.usable:
        raise HTTPException(status_code=400, detail=_attachment_error_detail(prepared))

    saved_docs = []
    if save_to_kb:
        for item in prepared.saved:
            doc, deduplicated = create_document_record(
                db,
                user,
                filename=item.filename,
                saved_path=item.path,
                size=item.size,
                mime_type=item.mime_type,
            )
            saved_docs.append(
                {
                    "doc_id": str(doc.id),
                    "filename": doc.filename,
                    "status": doc.status,
                    # 同内容已入库时复用旧文档，不再重复解析、重复占索引
                    "deduplicated": deduplicated,
                }
            )

    # 知识库链路（embedding / 向量库）故障时，附件本身仍应能回答
    try:
        kb_candidates = _kb_candidates(question, user)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "kb_retrieve_failed_with_attachments",
            exc_info=exc,
            extra={"fields": {"question_len": len(question)}},
        )
        kb_candidates = []

    # 附件排前面：引用编号 [1]..[k] 优先指向"你这轮上传的东西"；
    # 与知识库内容重复的块只保留附件版本，避免重复引用
    candidates = _merge_candidates(prepared.candidates, kb_candidates)
    sources = _build_sources(db, candidates)

    audit.record(
        "qa_attach",
        user=user,
        target_type="qa",
        request=request,
        attachments=[m["name"] for m in prepared.metas],
        saved_doc_ids=[d["doc_id"] for d in saved_docs],
    )

    return _respond(
        question,
        candidates,
        sources,
        user,
        db,
        extra_meta={"attachments": prepared.metas, "saved_docs": saved_docs},
    )


# ---------------------------------------------------------------- SSE 生成

def _persist_answer(db: Session, event: QAEvent, text: str) -> None:
    """把答案回填到审计记录；失败只记日志，不影响已经流出去的响应"""
    try:
        event.answer = text or None
        db.add(event)
        db.commit()
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "qa_answer_persist_failed",
            exc_info=exc,
            extra={"fields": {"event_id": str(event.id)}},
        )


def _sse_answer(
    question: str,
    candidates: list[dict],
    sources: list[dict],
    event,
    overall_conf: float,
    db: Session,
    extra_meta: dict | None = None,
):
    """SSE 生成器：attachments（可选）-> sources -> 逐 token -> error/done。

    LLM 失败时不能直接断流（前端只会看到"连接断开"），要发一个 error 事件，
    并把已生成的部分回填，避免审计里留下空白问答。
    """
    if extra_meta:
        yield f"event: attachments\ndata: {json.dumps(extra_meta, ensure_ascii=False)}\n\n"
    yield f"event: sources\ndata: {json.dumps(sources, ensure_ascii=False)}\n\n"

    parts: list[str] = []
    failed = False
    try:
        for token in answer_stream(question, candidates):
            parts.append(token)
            yield f"data: {json.dumps({'token': token}, ensure_ascii=False)}\n\n"
    except Exception as exc:  # noqa: BLE001
        failed = True
        logger.error(
            "qa_stream_failed",
            exc_info=exc,
            extra={"fields": {"event_id": str(event.id)}},
        )
        payload = {"message": "生成回答时出错，请稍后重试", "event_id": str(event.id)}
        yield f"event: error\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
    finally:
        _persist_answer(db, event, "".join(parts))

    if not failed:
        payload = {"event_id": str(event.id), "confidence": overall_conf}
        yield f"event: done\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


# ---------------------------------------------------------------- 反馈 / 历史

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
