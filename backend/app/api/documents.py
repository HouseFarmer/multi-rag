"""文档上传 / 列表 / 状态 / 删除（权限点 + 部门数据范围）"""
import hashlib
import os
import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from sqlalchemy import delete as sa_delete
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .. import audit
from ..access import scope_for
from ..config import settings
from ..db import get_db
from ..models import Chunk, Dept, Document, DocStatus
from ..observability import current_request_id, logger
from ..permissions import Permission, has_permission
from ..storage import safe_filename as _safe_filename
from ..tasks import parse_document_task
from ..vectorstore import delete_by_doc
from .auth import require_permission

router = APIRouter(prefix="/api/documents", tags=["documents"])

# 边写边校验大小的分块大小
_WRITE_CHUNK = 1 << 20


def _save_upload(file: UploadFile, dest: str, limit: int) -> int:
    """流式落盘并累计校验大小，超限立即中止并删掉半成品。

    不信任 ``UploadFile.size`` 与 Content-Length（客户端都能伪造），
    以实际写入字节数为准。
    """
    written = 0
    try:
        with open(dest, "wb") as out:
            while True:
                block = file.file.read(_WRITE_CHUNK)
                if not block:
                    break
                written += len(block)
                if written > limit:
                    raise HTTPException(
                        status_code=413,
                        detail=f"文件超过 {settings.max_upload_mb}MB 上限",
                    )
                out.write(block)
    except Exception:
        if os.path.exists(dest):
            os.remove(dest)  # 半成品不留在磁盘上
        raise

    if written == 0:
        os.remove(dest)
        raise HTTPException(status_code=400, detail="文件为空")
    return written


def _ensure_document_visible(user: dict, doc: Document) -> None:
    """数据范围校验：受限用户只能操作本部门 + 公开文档"""
    scope = scope_for(user)
    if scope.restricted and doc.dept_id is not None and str(doc.dept_id) != scope.dept_id:
        raise HTTPException(status_code=403, detail="无权访问该文档")


def _file_sha256(path: str) -> str:
    """文件内容指纹：分块读，避免大文件占内存"""
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(_WRITE_CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def _find_duplicate(db: Session, digest: str, dept_id: str | None) -> Document | None:
    """同部门内内容相同的文档只保留一份。

    不跨部门复用：否则 A 部门上传同一份文件会拿到 B 部门私有文档的记录，
    等于绕过了数据范围隔离。
    """
    stmt = select(Document).where(
        Document.file_hash == digest, Document.status != DocStatus.FAILED
    )
    stmt = stmt.where(
        Document.dept_id.is_(None) if dept_id is None else Document.dept_id == dept_id
    )
    return db.scalars(stmt.order_by(Document.created_at.asc())).first()


def create_document_record(
    db: Session,
    user: dict,
    *,
    filename: str,
    saved_path: str,
    size: int,
    mime_type: str | None = None,
    dept_id: str | None = None,
) -> tuple[Document, bool]:
    """落一条文档记录并触发异步解析，返回 (文档, 是否命中重复)。

    上传接口与"对话附件同时存入知识库"共用这一处归属与去重规则：
    - 有 dept:assign（admin）：可指定部门，不填则公开
    - 其余角色：强制归到自己部门，忽略前端传值
    - 同部门同内容（sha256 一致）直接复用已有文档，并删除本次落盘副本
    """
    final_dept = dept_id if has_permission(user, Permission.DEPT_ASSIGN) else user.get("dept_id")
    digest = _file_sha256(saved_path)

    existing = _find_duplicate(db, digest, final_dept)
    if existing is not None:
        try:
            os.remove(saved_path)
        except OSError:
            pass
        logger.info(
            "document_deduplicated",
            extra={
                "fields": {
                    "doc_id": str(existing.id),
                    "filename": filename,
                    "existing_filename": existing.filename,
                }
            },
        )
        return existing, True

    doc = Document(
        filename=filename,
        file_path=saved_path,
        mime_type=mime_type,
        size_bytes=size,
        dept_id=final_dept,
        file_hash=digest,
        status=DocStatus.PENDING,
    )
    db.add(doc)
    db.commit()
    db.refresh(doc)

    # 触发异步解析，并把当前请求的 trace id 传给 worker
    parse_document_task.delay(str(doc.id), request_id=current_request_id())
    return doc, False



@router.get("/depts")
def list_depts(
    db: Session = Depends(get_db),
    user: dict = Depends(require_permission(Permission.DEPT_READ)),
):
    """部门列表（供 admin 上传时选择归属部门）"""
    rows = db.scalars(select(Dept).order_by(Dept.name)).all()
    return [{"dept_id": str(r.id), "name": r.name} for r in rows]


@router.post("/upload")
def upload(
    file: UploadFile = File(...),
    dept_id: str | None = Form(None),
    db: Session = Depends(get_db),
    user: dict = Depends(require_permission(Permission.DOC_UPLOAD)),
    request: Request = None,
):
    os.makedirs(settings.upload_dir, exist_ok=True)

    filename = _safe_filename(file.filename)
    ext = os.path.splitext(filename)[1].lower()
    if ext not in settings.allowed_extension_set:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的文件类型 {ext or '(无扩展名)'}，仅支持 {settings.allowed_extensions}",
        )

    # 落盘名与用户文件名解耦：只用 uuid + 白名单后缀，避免奇怪字符与路径穿越
    saved_path = os.path.join(settings.upload_dir, f"{uuid.uuid4().hex}{ext}")
    size = _save_upload(file, saved_path, settings.max_upload_bytes)

    # 归属规则（admin 可指定部门，其余角色强制本部门）与内容去重都收敛在 create_document_record 里
    doc, deduplicated = create_document_record(
        db,
        user,
        filename=filename,
        saved_path=saved_path,
        size=size,
        mime_type=file.content_type,
        dept_id=dept_id,
    )
    final_dept = str(doc.dept_id) if doc.dept_id else None

    logger.info(
        "document_uploaded",
        extra={
            "fields": {
                "doc_id": str(doc.id),
                "filename": filename,
                "size_bytes": size,
                "dept_id": final_dept,
                "deduplicated": deduplicated,
            }
        },
    )
    audit.record(
        "doc_upload",
        user=user,
        target_type="document",
        target_id=doc.id,
        request=request,
        filename=filename,
        size_bytes=size,
        dept_id=final_dept,
        deduplicated=deduplicated,
    )

    return {"doc_id": str(doc.id), "status": doc.status, "deduplicated": deduplicated}


@router.get("")
def list_documents(
    db: Session = Depends(get_db),
    user: dict = Depends(require_permission(Permission.DOC_READ)),
):
    q = select(Document).order_by(Document.created_at.desc())
    # 数据范围：不受限（admin）看全部；受限只看 自己部门 + 公开(dept_id=None)
    scope = scope_for(user)
    if scope.restricted:
        cond = Document.dept_id.is_(None)
        if scope.dept_id:
            cond = or_(Document.dept_id == scope.dept_id, Document.dept_id.is_(None))
        q = q.where(cond)
    rows = db.scalars(q).all()
    return [
        {
            "doc_id": str(r.id),
            "filename": r.filename,
            "status": r.status,
            "chunk_count": r.chunk_count,
            "created_at": r.created_at,
            "dept_id": str(r.dept_id) if r.dept_id else None,
            # 失败原因给前端展示，避免只看到一个 FAILED 状态无从下手
            "error": r.error_message,
        }
        for r in rows
    ]


@router.get("/{doc_id}")
def document_status(
    doc_id: str,
    db: Session = Depends(get_db),
    user: dict = Depends(require_permission(Permission.DOC_READ)),
):
    r = db.get(Document, doc_id)
    if not r:
        return {"error": "not found"}
    _ensure_document_visible(user, r)
    return {
        "doc_id": str(r.id),
        "filename": r.filename,
        "status": r.status,
        "chunk_count": r.chunk_count,
        "error": r.error_message,
    }


@router.delete("/{doc_id}")
def delete_document(
    doc_id: str,
    db: Session = Depends(get_db),
    user: dict = Depends(require_permission(Permission.DOC_DELETE)),
    request: Request = None,
):
    """删除文档：清理上传文件 + chunks 表 + Qdrant/ES 向量

    权限点只回答"能删文档"，能删哪一篇由数据范围决定：
    admin 可删任意（含公开文档），部门 editor 只能删本部门文档，公开文档不允许部门管理员删。
    越权尝试同样写审计（合规要求"被拒绝的操作也要留痕"）。
    """
    r = db.get(Document, doc_id)
    if not r:
        raise HTTPException(status_code=404, detail="document not found")

    scope = scope_for(user)
    if scope.restricted:
        if r.dept_id is None:
            audit.record(
                "doc_delete",
                user=user,
                result="denied",
                target_type="document",
                target_id=doc_id,
                request=request,
                reason="public_doc_admin_only",
            )
            raise HTTPException(status_code=403, detail="公开文档仅管理员可删除")
        if str(r.dept_id) != scope.dept_id:
            audit.record(
                "doc_delete",
                user=user,
                result="denied",
                target_type="document",
                target_id=doc_id,
                request=request,
                reason="other_dept",
            )
            raise HTTPException(status_code=403, detail="只能删除本部门的文档")

    # 1. 删向量库 / 索引
    delete_by_doc(doc_id)

    # 2. 删上传文件
    if r.file_path and os.path.exists(r.file_path):
        try:
            os.remove(r.file_path)
        except OSError:
            pass

    # 3. 删 DB 记录（chunks 由 FK CASCADE 连带删）
    db.execute(sa_delete(Chunk).where(Chunk.doc_id == r.id))
    db.delete(r)
    db.commit()

    audit.record(
        "doc_delete",
        user=user,
        target_type="document",
        target_id=doc_id,
        request=request,
        filename=r.filename,
    )

    return {"deleted": str(r.id), "filename": r.filename}


@router.get("/{doc_id}/file")
def download_document(
    doc_id: str,
    db: Session = Depends(get_db),
    user: dict = Depends(require_permission(Permission.DOC_DOWNLOAD)),
    request: Request = None,
):
    """返回原始文件，供前端 pdf.js 渲染高亮预览"""
    from fastapi.responses import FileResponse

    r = db.get(Document, doc_id)
    if not r or not r.file_path or not os.path.exists(r.file_path):
        raise HTTPException(status_code=404, detail="file not found")

    _ensure_document_visible(user, r)

    audit.record(
        "doc_download",
        user=user,
        target_type="document",
        target_id=doc_id,
        request=request,
        filename=r.filename,
    )

    media = r.mime_type or "application/octet-stream"
    return FileResponse(r.file_path, media_type=media, filename=r.filename)
