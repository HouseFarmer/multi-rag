"""Celery 任务：异步解析文档 -> 切块 -> 嵌入 -> 写入 Qdrant / ES / PG -> 抽三元组

可靠性约定（对应 celery_app.py 的 acks_late / reject_on_worker_lost / 超时配置）：
- 失败一律 **抛出** 异常，让 Celery 记为 FAILED。以前 ``return "error: ..."`` 会被当成成功，
  worker 日志和任务状态双双骗人，出了问题无从告警。
- 外部依赖抖动（嵌入接口超时、Qdrant 短暂不可用）走指数退避重试；重试前状态回到 PENDING。
- 业务性失败（空文件、纯扫描件解析不出文本）属于重试也没用的错误，立即标记 FAILED，
  并把原因写进 ``Document.error_message``，前端可以直接看到"为什么失败"。
"""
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

# 错误信息落库长度上限，避免把整段堆栈塞进列里
_ERROR_MAX_LEN = 500


class PermanentTaskError(RuntimeError):
    """重试也不会成功的错误（空文档、纯扫描件等），直接判失败"""


def _reset_document_index(db: Session, doc: Document) -> None:
    """重新解析前清掉旧的向量、BM25 索引与切块/三元组记录，避免留下孤儿数据"""
    vs.delete_by_doc(str(doc.id))
    db.query(Chunk).filter(Chunk.doc_id == doc.id).delete(synchronize_session=False)
    db.query(KGEdge).filter(KGEdge.doc_id == doc.id).delete(synchronize_session=False)
    db.flush()


def index_document(db: Session, doc: Document) -> int:
    """解析 + 切块 + 分批嵌入写入，返回切块数。

    分批（settings.embed_batch_size）处理，长文档不会因为一次性嵌入超限而整体失败；
    旧的索引与切块在写入前清理，重复解析（含重试）不会残留上一轮数据。
    """
    parsed = parse_document(doc.file_path)
    chunks = chunk_texts(parsed, settings.chunk_size, settings.chunk_overlap)
    if not chunks:
        raise PermanentTaskError("未解析出可用文本块，文档可能是空文件或纯图片扫描件")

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


def _set_doc_state(db: Session, doc_id: str, status: DocStatus, error: str | None = None) -> None:
    """把文档状态写回库（独立事务，主事务已 rollback 也能落状态）"""
    doc = db.get(Document, doc_id)
    if doc:
        doc.status = status
        doc.error_message = error
        db.commit()


@celery.task(
    bind=True,
    autoretry_for=(Exception,),
    # 业务性失败重试毫无意义，别把 worker 时间浪费在必然失败的任务上
    dont_autoretry_for=(PermanentTaskError,),
    retry_backoff=True,
    retry_backoff_max=120,
    retry_jitter=True,
    max_retries=settings.celery_max_retries,
)
def parse_document_task(self, doc_id: str, request_id: str | None = None):
    """异步解析文档。

    request_id 由上传接口透传进来，worker 日志与上传请求共用同一个 trace id，
    排查"上传后卡在 parsing"时直接按 id 串起前后端日志。
    """
    token = request_id_ctx.set(request_id) if request_id else None
    task_id = getattr(self.request, "id", None)
    retries = getattr(self.request, "retries", 0)
    fields = {"task_id": task_id, "doc_id": doc_id, "retry": retries}
    db: Session = SessionLocal()
    try:
        doc = db.get(Document, doc_id)
        if not doc:
            # 文档已被删除：重试也找不到，直接结束
            CELERY_TASKS.labels(task="parse_document", status="not_found").inc()
            logger.warning("parse_task_doc_missing", extra={"fields": fields})
            return "doc not found"

        doc.status = DocStatus.PARSING
        doc.error_message = None
        db.commit()
        logger.info("parse_task_started", extra={"fields": fields})

        chunk_count = index_document(db, doc)
        CELERY_TASKS.labels(task="parse_document", status="ok").inc()
        logger.info(
            "parse_task_finished",
            extra={"fields": {**fields, "chunk_count": chunk_count}},
        )
        return f"parsed {chunk_count} chunks"

    except Exception as exc:  # noqa: BLE001
        db.rollback()
        permanent = isinstance(exc, PermanentTaskError)
        last_attempt = retries >= settings.celery_max_retries or permanent
        error = f"{type(exc).__name__}: {exc}"[:_ERROR_MAX_LEN]

        if last_attempt:
            CELERY_TASKS.labels(task="parse_document", status="error").inc()
            _set_doc_state(db, doc_id, DocStatus.FAILED, error)
            logger.error(
                "parse_task_failed",
                exc_info=exc,
                extra={"fields": {**fields, "permanent": permanent}},
            )
        else:
            # 还要重试：状态回到"排队中"，错误先留档，避免前端一直显示"解析中"骗人
            CELERY_TASKS.labels(task="parse_document", status="retry").inc()
            _set_doc_state(db, doc_id, DocStatus.PENDING, error)
            logger.warning(
                "parse_task_retry",
                extra={"fields": {**fields, "error": error}},
            )
        # 抛出：Celery 才会记为 FAILED/重试，而不是"成功返回了 error 字符串"
        raise
    finally:
        db.close()
        if token is not None:
            request_id_ctx.reset(token)
