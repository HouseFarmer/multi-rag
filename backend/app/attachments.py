"""对话附件：随问题一起上传的图片 / 表格 / 文档。

与知识库上传的区别：
- 默认只在本次请求内解析，不建索引、不落库，解析完立即删除临时文件
- 勾选"同时存入知识库"时才保留文件，并走异步入库流程（需要 doc:upload 权限）
- 附件块在 Prompt 里排在最前（[1]..[k]），来源标注为"附件"，
  这样引用能明确指向"你这轮上传的东西"，而不是被知识库结果淹没

失败策略：单个附件解析失败不拖垮整轮问答——记录到 metas 里由前端提示，
其余附件与知识库检索结果照常参与回答。
"""
from __future__ import annotations

import os
import uuid
from dataclasses import dataclass, field

from fastapi import HTTPException, UploadFile

from .config import settings
from .observability import logger
from .parser import chunk_texts, parse_document
from .reranker import lexical_score
from .storage import safe_filename

# 对话附件在引用里的块 id 前缀，和知识库 chunk id（uuid）区分开
CHUNK_PREFIX = "att:"

# 上下文预算的公平性：单个附件最多 6 块、所有附件合计最多 12 块，
# 否则一个 50 页的 PDF 会把知识库检索结果全部挤掉
_MAX_CHUNKS_PER_FILE = 6
_MAX_CHUNKS_TOTAL = 12

_READ_BLOCK = 1 << 20


@dataclass(frozen=True)
class SavedAttachment:
    """落盘的附件（仅在"同时存入知识库"时保留）"""

    filename: str
    path: str
    size: int
    mime_type: str | None


@dataclass
class PreparedAttachments:
    candidates: list[dict] = field(default_factory=list)
    metas: list[dict] = field(default_factory=list)
    saved: list[SavedAttachment] = field(default_factory=list)

    @property
    def usable(self) -> bool:
        return bool(self.candidates)


def _save_limited(file: UploadFile, dest: str, limit: int) -> int:
    """流式落盘并校验大小，超限/空文件立即清理半成品

    与文档上传同一个理由：不信任 UploadFile.size 与 Content-Length（客户端都能伪造），
    以实际写入字节数为准。
    """
    written = 0
    try:
        with open(dest, "wb") as out:
            while True:
                block = file.file.read(_READ_BLOCK)
                if not block:
                    break
                written += len(block)
                if written > limit:
                    raise HTTPException(
                        status_code=413,
                        detail=f"附件「{file.filename}」超过 {settings.chat_attach_max_mb}MB 上限",
                    )
                out.write(block)
    except Exception:
        if os.path.exists(dest):
            os.remove(dest)
        raise

    if written == 0:
        os.remove(dest)
        raise HTTPException(status_code=400, detail=f"附件「{file.filename}」是空文件")
    return written


def _discard(prepared: PreparedAttachments) -> None:
    """整批请求失败时无条件清理已落盘的附件（含"待入库"的那部分）"""
    for item in prepared.saved:
        try:
            os.remove(item.path)
        except OSError:
            pass
    prepared.saved.clear()


def prepare(files: list[UploadFile], question: str, *, keep_files: bool = False) -> PreparedAttachments:
    """解析本次请求的附件，产出可直接参与回答的候选块。

    keep_files=True 时保留落盘文件（供调用方入库），否则解析完就删。
    """
    received = [f for f in (files or []) if f and f.filename]
    if not received:
        raise HTTPException(status_code=400, detail="没有收到附件")

    if len(received) > settings.chat_attach_max_files:
        raise HTTPException(
            status_code=400,
            detail=f"一次最多上传 {settings.chat_attach_max_files} 个附件",
        )

    os.makedirs(settings.upload_dir, exist_ok=True)
    prepared = PreparedAttachments()
    total_chunks = 0

    for idx, file in enumerate(received, start=1):
        name = safe_filename(file.filename)
        ext = os.path.splitext(name)[1].lower()
        if ext not in settings.allowed_extension_set:
            _discard(prepared)
            raise HTTPException(
                status_code=400,
                detail=f"不支持的附件类型 {ext or '(无扩展名)'}，仅支持 {settings.allowed_extensions}",
            )

        # 落盘名与用户文件名解耦（uuid + 白名单后缀），避免路径穿越与奇怪字符
        dest = os.path.join(settings.upload_dir, f"{uuid.uuid4().hex}{ext}")
        size = _save_limited(file, dest, settings.chat_attach_max_bytes)
        saved = SavedAttachment(
            filename=name, path=dest, size=size, mime_type=file.content_type
        )

        try:
            parsed = parse_document(dest)
        except Exception as exc:  # noqa: BLE001 - 单个附件失败不影响其它附件与知识库
            os.remove(dest)
            prepared.metas.append(
                {"name": name, "ok": False, "error": str(exc)[:200]}
            )
            logger.warning(
                "chat_attachment_parse_failed",
                extra={"fields": {"filename": name, "error": str(exc)[:200]}},
            )
            continue

        chunks = chunk_texts(parsed, settings.chunk_size, settings.chunk_overlap)
        if not chunks:
            os.remove(dest)
            prepared.metas.append(
                {"name": name, "ok": False, "error": "未解析出可用文本（可能是空文件或纯图片且 OCR 不可用）"}
            )
            logger.warning(
                "chat_attachment_empty",
                extra={"fields": {"filename": name}},
            )
            continue

        # 按与问题的相关性挑选，再按原文顺序输出，保证引用读起来是连贯的
        scored = [(lexical_score(question, c.text), c) for c in chunks]
        scored.sort(key=lambda item: item[0], reverse=True)
        top = scored[:_MAX_CHUNKS_PER_FILE]
        top.sort(key=lambda item: item[1].page_no or 0)

        kept = 0
        for i, (score, pc) in enumerate(top):
            if total_chunks >= _MAX_CHUNKS_TOTAL:
                break
            total_chunks += 1
            kept += 1
            prepared.candidates.append(
                {
                    "chunk_id": f"{CHUNK_PREFIX}{idx}:{i}",
                    # doc_id 为 None：附件没有文档记录，前端据此不弹 PDF 预览
                    "doc_id": None,
                    "filename": f"附件 {name}",
                    "page_no": pc.page_no,
                    "bbox": pc.bbox,
                    "content": pc.text,
                    "kind": "attachment",
                    "attachment": name,
                    # 附件不进精排，这里记录词法分，供"整体置信度"与前端展示使用
                    "rerank_score": round(score, 4),
                }
            )

        prepared.metas.append(
            {
                "name": name,
                "ok": True,
                "chunks": kept,
                "total_chunks": len(chunks),
                "truncated": len(top) < len(chunks) or kept < len(top),
            }
        )

        if keep_files:
            prepared.saved.append(saved)
        else:
            os.remove(dest)

    logger.info(
        "chat_attachments_prepared",
        extra={
            "fields": {
                "files": [m["name"] for m in prepared.metas],
                "chunks": len(prepared.candidates),
                "keep_files": keep_files,
            }
        },
    )
    return prepared
