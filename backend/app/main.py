from fastapi import FastAPI
import os

from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from .api import admin, auth, conversations, documents, ops, qa
from .config import settings
from .db import Base, engine, SessionLocal
from .http_security import SecurityHeadersMiddleware
from .observability import (
    RequestContextMiddleware,
    logger,
    register_exception_handlers,
    setup_logging,
)
from . import vectorstore as vs

setup_logging()

app = FastAPI(title="Multi-RAG", version="0.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# 放在 CORS 之后添加 => 位于最外层，连预检请求都有 request_id 与访问日志
app.add_middleware(RequestContextMiddleware)
# 安全响应头：对 API 响应补 nosniff / DENY / no-store / CSP
app.add_middleware(SecurityHeadersMiddleware)
register_exception_handlers(app)


def _ensure_columns_and_seed():
    """补全新增列（旧表）+ 种子部门/用户"""
    from .models import Dept

    with engine.begin() as conn:
        # 补 User 新列（若不存在）
        cols = {r[0] for r in conn.execute(text("SELECT column_name FROM information_schema.columns WHERE table_name='users'"))}
        if "password_hash" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN password_hash VARCHAR(128) NOT NULL DEFAULT ''"))
        if "role" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN role VARCHAR(16) NOT NULL DEFAULT 'viewer'"))

        # 补 documents.hit_count / error_message（若不存在）
        dcols = {r[0] for r in conn.execute(text("SELECT column_name FROM information_schema.columns WHERE table_name='documents'"))}
        if "hit_count" not in dcols:
            conn.execute(text("ALTER TABLE documents ADD COLUMN hit_count INTEGER NOT NULL DEFAULT 0"))
        if "error_message" not in dcols:
            conn.execute(text("ALTER TABLE documents ADD COLUMN error_message TEXT"))
        if "file_hash" not in dcols:
            conn.execute(text("ALTER TABLE documents ADD COLUMN file_hash VARCHAR(64)"))
            conn.execute(
                text("CREATE INDEX IF NOT EXISTS ix_documents_file_hash ON documents (file_hash)")
            )

    db = SessionLocal()
    try:
        # 种子部门
        dept_names = ["all", "hr", "finance", "rd"]
        depts: dict[str, Dept] = {}
        for name in dept_names:
            d = db.query(Dept).filter(Dept.name == name).first()
            if not d:
                d = Dept(name=name)
                db.add(d)
                db.flush()
            depts[name] = d

        _seed_users(db, depts)
        db.commit()
    finally:
        db.close()


def _seed_users(db: Session, depts: dict) -> None:
    """按 .env 的口令创建/重置种子账号。

    仓库里不保留任何默认口令：对应 SEED_*_PASSWORD 未设置时不会新建账号，
    也不会覆盖已有账号的口令（只补齐角色与部门）。
    """
    from .models import User
    from .security import hash_password

    seed_users = [
        ("admin", settings.seed_admin_password, "admin", "all"),
        ("hr", settings.seed_hr_password, "editor", "hr"),
        ("finance", settings.seed_finance_password, "editor", "finance"),
        ("rd", settings.seed_rd_password, "editor", "rd"),
    ]
    for username, password, role, dept in seed_users:
        user = db.query(User).filter(User.username == username).first()

        if password:
            if user is None:
                db.add(
                    User(
                        username=username,
                        password_hash=hash_password(password),
                        role=role,
                        dept_id=depts[dept].id,
                    )
                )
                continue
            # 配了口令就一直以 .env 为准：改 .env 后重启即可生效
            user.password_hash = hash_password(password)
        elif user is None:
            logger.warning(
                "seed_user_skipped",
                extra={"fields": {"username": username, "reason": "SEED_*_PASSWORD 未设置"}},
            )
            continue

        # 补齐角色与部门（不改已设置的口令）
        if user.role == "viewer":
            user.role = role
        if not user.dept_id:
            user.dept_id = depts[dept].id


def _missing_source_files(rows: list[tuple[str, str | None]]) -> list[str]:
    """巡检：找出"有记录但源文件不在磁盘"的文档。

    只告警不改状态——静默把状态改掉会让"能检索到、点开却 404"更难排查；
    运维据此决定重新上传还是清理索引。
    """
    return [name for name, path in rows if not path or not os.path.exists(path)]


def _warn_missing_source_files():
    from .models import Document

    db = SessionLocal()
    try:
        rows = db.execute(select(Document.filename, Document.file_path)).all()
    except Exception as e:  # noqa: BLE001 - 巡检失败不能挡住启动
        logger.warning("documents_integrity_check_failed", extra={"fields": {"error": str(e)}})
        return
    finally:
        db.close()

    missing = _missing_source_files(list(rows))
    if missing:
        logger.warning(
            "documents_missing_files",
            extra={"fields": {"count": len(missing), "documents": missing[:10]}},
        )


@app.on_event("startup")
def on_startup():
    Base.metadata.create_all(bind=engine)
    _ensure_columns_and_seed()
    _warn_missing_source_files()
    try:
        vs.ensure_collections()
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "vector_store_not_ready", extra={"fields": {"error": str(e)}}
        )


app.include_router(auth.router)
app.include_router(conversations.router)
app.include_router(documents.router)
app.include_router(qa.router)
app.include_router(admin.router)
app.include_router(ops.router)  # /health /health/live /health/ready /metrics
