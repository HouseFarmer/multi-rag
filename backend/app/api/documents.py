"""文档上传 / 列表 / 状态 / 删除（权限点 + 部门数据范围）"""
import os
import shutil
import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from sqlalchemy import delete as sa_delete
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..access import scope_for
from ..config import settings
from ..db import get_db
from ..models import Chunk, Dept, Document, DocStatus
from ..observability import current_request_id
from ..permissions import Permission, has_permission
from ..tasks import parse_document_task
from ..vectorstore import delete_by_doc
from .auth import require_permission

router = APIRouter(prefix="/api/documents", tags=["documents"])


def _ensure_document_visible(user: dict, doc: Document) -> None:
    """数据范围校验：受限用户只能操作本部门 + 公开文档"""
    scope = scope_for(user)
    if scope.restricted and doc.dept_id is not None and str(doc.dept_id) != scope.dept_id:
        raise HTTPException(status_code=403, detail="无权访问该文档")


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
):
    os.makedirs(settings.upload_dir, exist_ok=True)
    saved_name = f"{uuid.uuid4()}_{file.filename}"
    saved_path = os.path.join(settings.upload_dir, saved_name)

    with open(saved_path, "wb") as f:
        shutil.copyfileobj(file.file, f)

    # 权限规则：
    # - 有 dept:assign 的角色（admin）：可指定 dept_id（不填则归为公开 None）
    # - 其余角色：强制归到自己部门，忽略前端传的 dept_id
    if has_permission(user, Permission.DEPT_ASSIGN):
        final_dept = dept_id  # 可为 None（公开）
    else:
        final_dept = user.get("dept_id")

    doc = Document(
        filename=file.filename,
        file_path=saved_path,
        mime_type=file.content_type,
        size_bytes=os.path.getsize(saved_path),
        dept_id=final_dept,
        status=DocStatus.PENDING,
    )
    db.add(doc)
    db.commit()
    db.refresh(doc)

    # 触发异步解析，并把当前请求的 trace id 传给 worker
    parse_document_task.delay(str(doc.id), request_id=current_request_id())

    return {"doc_id": str(doc.id), "status": doc.status}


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
):
    """删除文档：清理上传文件 + chunks 表 + Qdrant/ES 向量

    权限点只回答"能删文档"，能删哪一篇由数据范围决定：
    admin 可删任意（含公开文档），部门 editor 只能删本部门文档，公开文档不允许部门管理员删。
    """
    r = db.get(Document, doc_id)
    if not r:
        raise HTTPException(status_code=404, detail="document not found")

    scope = scope_for(user)
    if scope.restricted:
        if r.dept_id is None:
            raise HTTPException(status_code=403, detail="公开文档仅管理员可删除")
        if str(r.dept_id) != scope.dept_id:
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

    return {"deleted": str(r.id), "filename": r.filename}


@router.get("/{doc_id}/file")
def download_document(
    doc_id: str,
    db: Session = Depends(get_db),
    user: dict = Depends(require_permission(Permission.DOC_DOWNLOAD)),
):
    """返回原始文件，供前端 pdf.js 渲染高亮预览"""
    from fastapi.responses import FileResponse

    r = db.get(Document, doc_id)
    if not r or not r.file_path or not os.path.exists(r.file_path):
        raise HTTPException(status_code=404, detail="file not found")

    _ensure_document_visible(user, r)

    media = r.mime_type or "application/octet-stream"
    return FileResponse(r.file_path, media_type=media, filename=r.filename)
