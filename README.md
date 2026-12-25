# Multi-RAG 企业知识库问答系统

面向企业内部文档的 RAG 问答平台：文档上传 → 解析切块 → 混合检索 → 精排 → 流式问答（带引用溯源），并按部门做权限隔离。

## 技术栈

| 层 | 选型 |
| --- | --- |
| 后端 | Python 3.11 / FastAPI 0.115 / SQLAlchemy 2.0 / Celery 5 |
| 前端 | React 19 / TypeScript 5 / Vite 6 |
| 数据 | PostgreSQL 16（业务数据）、Qdrant 1.12（向量）、Elasticsearch 8.11（BM25）、Redis 7（会话 + 队列） |
| 模型 | OpenAI 兼容的 LLM / Embedding 接口，`BAAI/bge-reranker-base` 精排 |
| 编排 | Docker Compose |

## 目录结构

```
multi-rag/
├── backend/
│   ├── app/
│   │   ├── main.py          # 应用入口、启动建表与种子数据、/health
│   │   ├── config.py        # 配置（读 .env）
│   │   ├── models.py        # ORM 模型
│   │   ├── parser.py        # 文档解析抽象层（light / docling / mineru 可切换）
│   │   ├── embedding.py     # 向量化
│   │   ├── vectorstore.py   # Qdrant + Elasticsearch 封装
│   │   ├── retrieval.py     # 混合检索
│   │   ├── reranker.py      # Cross-encoder 精排（懒加载）
│   │   ├── query_rewrite.py # 查询改写
│   │   ├── graph.py         # 知识图谱三元组抽取与检索
│   │   ├── llm.py           # LLM 调用与 Prompt 模板
│   │   ├── tasks.py         # Celery 异步解析任务
│   │   └── api/             # 路由：auth / documents / qa / conversations / admin / graph
│   ├── tests/               # pytest 冒烟测试
│   ├── eval.py              # RAG 效果评测脚本
│   ├── requirements.txt
│   └── requirements-dev.txt
├── frontend/
│   └── src/                 # React + TS
├── data/                    # 运行时数据与模型缓存（不入库）
├── docker-compose.yml
└── .env.example             # 环境变量模板
```

## 快速开始

1. 准备环境变量（`.env` 已被 git 忽略，不会入库）：

```bash
cp .env.example .env
# 必填：POSTGRES_PASSWORD（不填 docker compose 会直接报错，没有弱口令默认值）
# 必填：SEED_ADMIN_PASSWORD / SEED_HR_PASSWORD（不设则不创建对应账号）
# 另外填入 LLM_API_KEY / EMBED_API_KEY / APP_SECRET
# 生成口令示例：openssl rand -base64 24
```

> 改过 `POSTGRES_PASSWORD` 之后，旧的 `pgdata` 卷里还是旧口令。本地开发可以
> `docker compose down -v` 重建；已有数据则用
> `ALTER USER multirag WITH PASSWORD '<新口令>';` 改库里的口令。

2. 启动全部服务：

```bash
docker compose up -d --build
```

3. 访问：

| 服务 | 地址 |
| --- | --- |
| 前端 | http://localhost:5173 |
| 后端 API 文档 | http://localhost:8000/docs |
| 健康检查 | http://localhost:8000/health |
| Elasticsearch | http://localhost:9201 |

种子账号：`admin`（管理员）、`hr`、`finance`、`rd`。
**仓库不提供任何默认口令**，口令由 `.env` 的 `SEED_<账号>_PASSWORD` 决定：
未设置的账号不会被创建，设置后每次重启 backend 都会把该账号口令重置为该值
（改口令 = 改 `.env` + `docker compose restart backend`）。

口令以 PBKDF2-HMAC-SHA256（随机盐，600k 次迭代）散列存储，实现见
`backend/app/security.py`。旧版本遗留的无盐 SHA-256 哈希仍可登录，并会在登录成功后
自动升级为新格式。

## 测试

冒烟测试不依赖数据库与中间件，只校验应用可导入、`/health` 可用：

```bash
cd backend
pip install -r requirements.txt -r requirements-dev.txt
pytest -q
```

需要 PostgreSQL / Qdrant / Elasticsearch / Redis 的集成测试，先 `docker compose up -d` 起依赖，再单独放在 `backend/tests/integration/` 下执行。

## 开发流程

本项目按以下闭环推进，`main` 分支只接受通过 CI 与代码审查的合并：

1. **立项**：需求先进 Issue，写清背景、验收标准。
2. **开分支**：从 `main` 切出，命名遵循 `feat/xxx`、`fix/xxx`、`docs/xxx`、`chore/xxx`。
3. **提交**：提交信息用 Conventional Commits，如 `feat(qa): 支持按部门过滤引用来源`。
4. **提 PR**：描述里写变更点、影响面、验证方式；CI（`.github/workflows/ci.yml`）必须全绿。
5. **审查**：后端跑冒烟测试，前端跑类型检查与构建；变更涉及检索/解析链路的，用 `backend/eval.py` 对比效果。
6. **合并上线**：合并回 `main` 后重新构建镜像部署。

约束：

- `.env` 只存在于本地，新增环境变量必须同步补进 `.env.example`。
- `data/`（上传文件、向量/ES 落盘、模型缓存）与 `node_modules/` 一律不入库。
- 数据库结构变更走 Alembic 迁移，不在启动逻辑里临时改表。

## 已知待优化

- `backend/app/main.py` 的 `_ensure_columns_and_seed()` 在启动时用 `ALTER TABLE` 补列，应迁移到 Alembic。
- 前端缺少 ESLint 与单元测试。
