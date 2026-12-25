"""会话同步：多设备同步对话记录。

这里只用 ``current_user``（登录即可），不设权限点：会话是"自己的数据"，
每个接口都按 ``user_id`` 过滤，不存在跨用户的操作用于授权。
权限点留给"能力类"接口（上传/删除/审计等）。
"""
import json
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import Conversation
from .auth import current_user

router = APIRouter(prefix="/api/conversations", tags=["conversations"])


class SyncReq(BaseModel):
    conv_id: str | None = None  # None 表示新建
    title: str
    messages: list  # 完整消息列表


@router.get("")
def list_conversations(user: dict = Depends(current_user), db: Session = Depends(get_db)):
    rows = db.scalars(
        select(Conversation)
        .where(Conversation.user_id == user["user_id"])
        .order_by(Conversation.updated_at.desc())
    ).all()
    return [
        {
            "id": str(r.id),
            "title": r.title,
            "messages": json.loads(r.messages or "[]"),
            "updated_at": r.updated_at,
        }
        for r in rows
    ]


@router.post("/sync")
def sync_conversation(req: SyncReq, user: dict = Depends(current_user), db: Session = Depends(get_db)):
    """upsert 一条会话"""
    if req.conv_id:
        conv = db.get(Conversation, req.conv_id)
        if conv and str(conv.user_id) == user["user_id"]:
            conv.title = req.title
            conv.messages = json.dumps(req.messages, ensure_ascii=False)
            db.commit()
            return {"id": str(conv.id)}
    # 新建
    conv = Conversation(
        user_id=user["user_id"],
        title=req.title,
        messages=json.dumps(req.messages, ensure_ascii=False),
    )
    db.add(conv)
    db.commit()
    db.refresh(conv)
    return {"id": str(conv.id)}


@router.delete("/{conv_id}")
def delete_conversation(conv_id: str, user: dict = Depends(current_user), db: Session = Depends(get_db)):
    try:
        conv_uuid = uuid.UUID(conv_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="会话不存在")
    conv = db.get(Conversation, conv_uuid)
    # 只删自己的会话；别人的会话按不存在处理，不泄露是否存在
    if conv and str(conv.user_id) == user["user_id"]:
        db.delete(conv)
        db.commit()
    return {"ok": True}
