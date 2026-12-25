"""Celery 任务：异步解析文档 -> 切块 -> 嵌入 -> 写入 Qdrant / ES / PG -> 抽三元组"""
import uuid

from sqlalchemy.orm import Session

from .celery_app import celery
from .config import settings
from .db import SessionLocal
from .embedding import embed_texts
from .graph import save_triples
from .models import Chunk, DocStatus, Document, KGEdge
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
        print(f"[graph] 三元组抽取失败（不影响主流程）: {ge}")

    doc.status = DocStatus.READY
    db.commit()
    return len(chunks)


@celery.task
def parse_document_task(doc_id: str):
    db: Session = SessionLocal()
    try:
        doc = db.get(Document, doc_id)
        if not doc:
            return "doc not found"

        doc.status = DocStatus.PARSING
        db.commit()

        return f"parsed {index_document(db, doc)} chunks"

    except Exception as e:  # noqa: BLE001
        db.rollback()
        doc = db.get(Document, doc_id)
        if doc:
            doc.status = DocStatus.FAILED
            db.commit()
        return f"error: {e}"
    finally:
        db.close()
