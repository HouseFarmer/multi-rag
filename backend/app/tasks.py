"""Celery 任务：异步解析文档 -> 切块 -> 嵌入 -> 写入 Qdrant / ES / PG -> 抽三元组"""
import uuid

from sqlalchemy.orm import Session

from .celery_app import celery
from .config import settings
from .db import SessionLocal
from .embedding import embed_texts
from .graph import save_triples
from .models import Chunk, DocStatus, Document, KGEdge
from .observability import CELERY_TASKS, logger, request_id_ctx
from .parser import chunk_texts, parse_document
from . import vectorstore as vs

# 抽三元组的块数上限，控制 LLM 调用量
_GRAPH_CHUNK_LIMIT = 10


def _reset_document_index(db: Session, doc: Document) -> None:
    """重新解析前清掉旧的向量、BM25 索引与切块/三元组记录，避免留下孤儿数据"""
    vs.delete_by_doc(str(doc.id))
    db.query(Chunk).filter(Chunk.doc_id == doc.id).delete(synchronize_session=False)
    db.query(KGEdge).filter(KGEdge.doc_id == doc.id).delete(synchronize_session=False)
    db.flush()


def index_document(db: Session, doc: Document) -> int:
    """解析 + 切块 + 分批嵌入写入，返回切块数。

    分批（settings.embed_batch_size）处理，长文档不会因为一次性嵌入超限而整体失败；
    旧的索引与切块在写入前清理，重复解析不会残留上一轮数据。
    """
    parsed = parse_document(doc.file_path)
    chunks = chunk_texts(parsed, settings.chunk_size, settings.chunk_overlap)
    if not chunks:
        raise RuntimeError("未解析出可用文本块，文档可能是空文件或纯图片扫描件")

    _reset_document_index(db, doc)

    dept_id = str(doc.dept_id) if doc.dept_id else None
    batch_size = settings.embed_batch_size

    for start in range(0, len(chunks), batch_size):
        window = chunks[start:start + batch_size]
        vectors = embed_texts([c.text for c in window])
        if len(vectors) != len(window):
            # 旧实现用 zip 静默截断，会少写块却仍然报成功
            raise RuntimeError(
                f"嵌入结果数量不匹配：期望 {len(window)} 个，实际返回 {len(vectors)} 个"
            )

        records = []
        rows = []
        for offset, (pc, vec) in enumerate(zip(window, vectors)):
            point_id = str(uuid.uuid4())
            records.append(
                {
                    "point_id": point_id,
                    "vector": vec,
                    "content": pc.text,
                    "doc_id": str(doc.id),
                    "dept_id": dept_id,
                    "filename": doc.filename,
                    "page_no": pc.page_no,
                }
            )
            rows.append(
                Chunk(
                    doc_id=doc.id,
                    seq=start + offset,
                    content=pc.text,
                    page_no=pc.page_no,
                    bbox=pc.bbox,
                    qdrant_point_id=point_id,
                )
            )

        vs.upsert_chunks(records)
        db.add_all(rows)

    doc.chunk_count = len(chunks)

    # 知识图谱：对每块文本抽三元组（失败不影响主流程）
    try:
        for pc in chunks[:_GRAPH_CHUNK_LIMIT]:
            save_triples(db, str(doc.id), pc.text)
    except Exception as ge:  # noqa: BLE001
        logger.warning(
            "graph_extraction_failed",
            extra={"fields": {"doc_id": str(doc.id), "error": str(ge)[:200]}},
        )

    doc.status = DocStatus.READY
    db.commit()
    return len(chunks)


@celery.task
def parse_document_task(doc_id: str, request_id: str | None = None):
    """异步解析文档。

    request_id 由上传接口透传进来，worker 日志与上传请求共用同一个 trace id，
    排查"上传后卡在 parsing"时直接按 id 串起前后端日志。
    """
    token = request_id_ctx.set(request_id) if request_id else None
    task_id = getattr(parse_document_task.request, "id", None)
    fields = {"task_id": task_id, "doc_id": doc_id}
    db: Session = SessionLocal()
    try:
        doc = db.get(Document, doc_id)
        if not doc:
            CELERY_TASKS.labels(task="parse_document", status="not_found").inc()
            logger.warning("parse_task_doc_missing", extra={"fields": fields})
            return "doc not found"

        doc.status = DocStatus.PARSING
        db.commit()
        logger.info("parse_task_started", extra={"fields": fields})

        chunk_count = index_document(db, doc)
        CELERY_TASKS.labels(task="parse_document", status="ok").inc()
        logger.info(
            "parse_task_finished",
            extra={"fields": {**fields, "chunk_count": chunk_count}},
        )
        return f"parsed {chunk_count} chunks"

    except Exception as e:  # noqa: BLE001
        db.rollback()
        doc = db.get(Document, doc_id)
        if doc:
            doc.status = DocStatus.FAILED
            db.commit()
        CELERY_TASKS.labels(task="parse_document", status="error").inc()
        logger.error("parse_task_failed", exc_info=e, extra={"fields": fields})
        return f"error: {e}"
    finally:
        db.close()
        if token is not None:
            request_id_ctx.reset(token)
