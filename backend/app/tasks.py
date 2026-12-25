"""Celery 任务：异步解析文档 -> 切块 -> 嵌入 -> 写入 Qdrant / ES / PG -> 抽三元组"""
import uuid

from sqlalchemy.orm import Session

from .celery_app import celery
from .config import settings
from .db import SessionLocal
from .embedding import embed_texts
from .graph import save_triples
from .models import Chunk, DocStatus, Document
from .parser import chunk_texts, parse_document
from . import vectorstore as vs


@celery.task
def parse_document_task(doc_id: str):
    db: Session = SessionLocal()
    try:
        doc = db.get(Document, doc_id)
        if not doc:
            return "doc not found"

        doc.status = DocStatus.PARSING
        db.commit()

        # 1. 解析 + 切块
        parsed = parse_document(doc.file_path)
        chunks = chunk_texts(parsed, settings.chunk_size, settings.chunk_overlap)

        # 2. 批量嵌入
        texts = [c.text for c in chunks]
        vectors = embed_texts(texts)

        # 3. 写入 Qdrant / ES / PG
        dept_id = str(doc.dept_id) if doc.dept_id else None
        for i, (pc, vec) in enumerate(zip(chunks, vectors)):
            point_id = str(uuid.uuid4())
            vs.upsert_chunk(
                point_id=point_id,
                vector=vec,
                content=pc.text,
                doc_id=str(doc.id),
                dept_id=dept_id,
                filename=doc.filename,
                page_no=pc.page_no,
            )
            db.add(
                Chunk(
                    doc_id=doc.id,
                    seq=i,
                    content=pc.text,
                    page_no=pc.page_no,
                    bbox=pc.bbox,
                    qdrant_point_id=point_id,
                )
            )

        doc.chunk_count = len(chunks)

        # 4. 知识图谱：对每块文本抽三元组（失败不影响主流程）
        try:
            for pc in chunks[:10]:  # 只抽前10块，控制 LLM 调用量
                save_triples(db, str(doc.id), pc.text)
        except Exception as ge:  # noqa: BLE001
            print(f"[graph] 三元组抽取失败（不影响主流程）: {ge}")

        doc.status = DocStatus.READY
        db.commit()
        return f"parsed {len(chunks)} chunks"

    except Exception as e:  # noqa: BLE001
        db.rollback()
        doc = db.get(Document, doc_id)
        if doc:
            doc.status = DocStatus.FAILED
            db.commit()
        return f"error: {e}"
    finally:
        db.close()
