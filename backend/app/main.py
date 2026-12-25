from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text

from .api import admin, auth, conversations, documents, graph, qa
from .config import settings
from .db import Base, engine, SessionLocal
from . import vectorstore as vs

app = FastAPI(title="Multi-RAG", version="0.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _ensure_columns_and_seed():
    """补全新增列（旧表）+ 种子部门/用户"""
    from .models import Dept, User
    import hashlib

    with engine.begin() as conn:
        # 补 User 新列（若不存在）
        cols = {r[0] for r in conn.execute(text("SELECT column_name FROM information_schema.columns WHERE table_name='users'"))}
        if "password_hash" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN password_hash VARCHAR(128) NOT NULL DEFAULT ''"))
        if "role" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN role VARCHAR(16) NOT NULL DEFAULT 'viewer'"))

        # 补 documents.hit_count（若不存在）
        dcols = {r[0] for r in conn.execute(text("SELECT column_name FROM information_schema.columns WHERE table_name='documents'"))}
        if "hit_count" not in dcols:
            conn.execute(text("ALTER TABLE documents ADD COLUMN hit_count INTEGER NOT NULL DEFAULT 0"))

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

        def hpw(p: str) -> str:
            return hashlib.sha256(p.encode()).hexdigest()

        # 种子用户
        seed_users = [
            ("admin", "admin123", "admin", "all"),
            ("hr", "hr123", "editor", "hr"),
            ("finance", "finance123", "editor", "finance"),
            ("rd", "rd123", "editor", "rd"),
        ]
        for username, pw, role, dept in seed_users:
            u = db.query(User).filter(User.username == username).first()
            if not u:
                u = User(username=username, password_hash=hpw(pw), role=role, dept_id=depts[dept].id)
                db.add(u)
            else:
                # 已存在则补齐密码/角色/部门
                if not u.password_hash:
                    u.password_hash = hpw(pw)
                if u.role == "viewer":
                    u.role = role
                if not u.dept_id:
                    u.dept_id = depts[dept].id
        db.commit()
    finally:
        db.close()


@app.on_event("startup")
def on_startup():
    Base.metadata.create_all(bind=engine)
    _ensure_columns_and_seed()
    try:
        vs.ensure_collections()
    except Exception as e:  # noqa: BLE001
        print(f"[startup] vector store not ready yet: {e}")


app.include_router(auth.router)
app.include_router(conversations.router)
app.include_router(documents.router)
app.include_router(qa.router)
app.include_router(admin.router)
app.include_router(graph.router)


@app.get("/health")
def health():
    return {"status": "ok"}
