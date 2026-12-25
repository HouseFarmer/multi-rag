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
| 存活探针 | http://localhost:8000/health/live |
| 就绪探针（逐项检查 PG/Redis/Qdrant/ES） | http://localhost:8000/health/ready |
| Prometheus 指标 | http://localhost:8000/metrics |
| Elasticsearch | http://localhost:9201 |

种子账号：`admin`（管理员）、`hr`、`finance`、`rd`。
**仓库不提供任何默认口令**，口令由 `.env` 的 `SEED_<账号>_PASSWORD` 决定：
未设置的账号不会被创建，设置后每次重启 backend 都会把该账号口令重置为该值
（改口令 = 改 `.env` + `docker compose restart backend`）。

口令以 PBKDF2-HMAC-SHA256（随机盐，600k 次迭代）散列存储，实现见
`backend/app/security.py`。旧版本遗留的无盐 SHA-256 哈希仍可登录，并会在登录成功后
自动升级为新格式。

## 权限模型（RBAC）

接口声明自己需要的**权限点**，角色只负责打包权限点（`backend/app/permissions.py`），
不再散落 `if role == "admin"`。数据可见范围（部门隔离）与权限点是正交的两件事，
统一由 `backend/app/access.py` 的 `scope_for()` 判定。

| 权限点 | 含义 | admin | editor | viewer |
| --- | --- | :---: | :---: | :---: |
| `doc:read` | 文档列表 / 元信息 | ✓ | ✓ | ✓ |
| `doc:download` | 下载原文（引用高亮预览） | ✓ | ✓ | ✓ |
| `doc:upload` | 上传文档 | ✓ | ✓ | |
| `doc:delete` | 删除文档 | ✓ | ✓ | |
| `dept:read` | 部门列表 | ✓ | | |
| `dept:assign` | 把文档挂到任意部门 | ✓ | | |
| `qa:ask` | 提问 | ✓ | ✓ | ✓ |
| `qa:feedback` | 点赞 / 点踩 | ✓ | ✓ | ✓ |
| `qa:history` | 自己的问答历史 | ✓ | ✓ | ✓ |
| `graph:read` | 知识图谱 | ✓ | ✓ | ✓ |
| `audit:read` | 管理后台（审计 / 健康度） | ✓ | | |

数据范围规则：

- admin：不过滤，可对任意文档操作；上传时可指定归属部门或公开
- 其他角色：只看 / 只操作 **本部门 + 公开** 文档；上传强制归自己部门（前端传 `dept_id` 会被忽略）
- 公开文档（`dept_id` 为空）只有 admin 能删，避免部门管理员误删全员可见资料
- 会话与问答历史按 `user_id` 过滤，属于"自己的数据"，只要求登录（不设权限点）

登录响应与 `GET /api/auth/me` 都会下发 `perms` 字符串数组，前端据此显示入口
（有 `doc:upload` 才显示上传、有 `audit:read` 才显示管理后台、有 `doc:delete` 才显示删除按钮），
不再判断 `role === "admin"`。

## 安全与可靠性

| 能力 | 实现 | 位置 |
| --- | --- | --- |
| 登录限流 | 用户名 + IP 双维度计数（Redis），窗口内超限返回 429 + `Retry-After`；计数器故障时 fail-open | `app/ratelimit.py` |
| 安全响应头 | `nosniff` / `X-Frame-Options: DENY` / `Referrer-Policy`，`/api/*` 加 `no-store`，非文档页严格 CSP，https 下 HSTS | `app/http_security.py` |
| 操作审计 | `audit_logs` 表记录登录/上传/删除/下载/查看审计，**含被拒绝的越权尝试**；独立事务，业务回滚也留痕 | `app/audit.py` |
| 上传硬化 | 扩展名白名单、流式大小上限（默认 50MB）、文件名净化、失败清理半成品 | `app/api/documents.py` |
| 任务可靠性 | 失败抛异常（不再伪装成功）、指数退避重试、`acks_late` + `reject_on_worker_lost`、软/硬超时 | `app/tasks.py`、`app/celery_app.py` |
| 模型治理 | LLM/Embedding 超时与重试、上下文按字符上限截断、token 与耗时指标、LLM 失败降级为 SSE `error` 事件 | `app/llm.py`、`app/embedding.py` |
| 指标保护 | 设置 `METRICS_TOKEN` 后 `/metrics` 要求 `Authorization: Bearer <token>`（常量时间比较）；留空则内网直连 | `app/api/ops.py` |

相关环境变量：`MAX_UPLOAD_MB`、`ALLOWED_EXTENSIONS`、`LOGIN_MAX_ATTEMPTS`、`LOGIN_IP_MAX_ATTEMPTS`、
`LOGIN_WINDOW_SECONDS`、`CELERY_SOFT_TIME_LIMIT`、`CELERY_TIME_LIMIT`、`CELERY_MAX_RETRIES`、
`LLM_TIMEOUT`、`LLM_MAX_RETRIES`、`LLM_MAX_CONTEXT_CHARS`、`EMBED_TIMEOUT`、`EMBED_MAX_RETRIES`、
`METRICS_TOKEN`
（默认值见 `.env.example`）。

## 生产部署（单机 Docker Compose）

生产用 **`docker-compose.prod.yml`**，与本地开发的 `docker-compose.yml` 区别：

| 项 | 开发 compose | 生产 compose |
| --- | --- | --- |
| 后端 | `uvicorn --reload` + 源码挂载 | 无 reload、多阶段镜像、`--proxy-headers` |
| 前端 | `vite dev server`（5173） | 多阶段构建 + Nginx 托管，反代 `/api`，SSE 关闭缓冲 |
| 端口 | PG/Redis/Qdrant/ES 全映射到宿主 | 只暴露 80，中间件仅内网可达 |
| Redis | 无持久化 | AOF 持久化（重启不掉登录与限流计数） |
| 运维 | 无 restart / 无资源上限 / 无日志轮转 | 全部具备，json 日志 50m×3 轮转 |

前置：4C8G 以上（worker 限 4G、ES 限 2G）、Docker 24+ 与 compose v2；云安全组**只放 22 与 80**。

### 1. 配置环境变量

```bash
git clone <repo> && cd multi-rag
cp .env.production.example .env.production
# 逐项替换占位符；三个密钥建议用 openssl rand -hex 32 生成
# APP_SECRET / POSTGRES_PASSWORD / METRICS_TOKEN
# 必改：SEED_*_PASSWORD、LLM_API_KEY、EMBED_API_KEY、CORS_ORIGINS=http://<公网IP>
```

> 生产栈读取 `.env.production`（不读开发用的 `.env`），两者的口令与密钥互不影响；
> 想换文件名时用 `APP_ENV_FILE=xxx.env` 覆盖。

### 2. 构建并启动

```bash
docker compose --env-file .env.production -f docker-compose.prod.yml up -d --build
docker compose --env-file .env.production -f docker-compose.prod.yml ps   # 等 health 变 healthy
```

> worker 需要 docling 模型。生产 compose 把 HuggingFace 缓存挂到 `./data/hf-cache`
> （容器内 `HF_HOME=/data/hf-cache`），所以镜像重建不会丢模型；
> 若新机器该目录为空，把 `.env.production` 的 `HF_HUB_OFFLINE` / `TRANSFORMERS_OFFLINE`
> 改为 `0` 让 worker 启动时下载，或从已有环境 `docker save | docker load` 带模型镜像。

### 3. 冒烟检查

```bash
BASE_URL=http://<公网IP> ADMIN_PASSWORD=<SEED_ADMIN_PASSWORD> ./scripts/smoke.sh
```

### 4. 备份与恢复

```bash
# 手动备份一次
./scripts/backup.sh
# crontab：每天 03:30 备份，保留 14 天
30 3 * * * cd /opt/multi-rag && ./scripts/backup.sh >> /var/log/multirag-backup.log 2>&1
```

Windows 服务器用等价脚本（产物完全一致）：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\backup.ps1
# 每天 03:30 自动备份
schtasks /Create /TN "multirag-backup" /TR "powershell -ExecutionPolicy Bypass -File D:\path\to\multi-rag\scripts\backup.ps1" /SC DAILY /ST 03:30 /RU SYSTEM
```

> `backup.ps1` 必须保存为 **UTF-8 with BOM**：PowerShell 5.1 对无 BOM 的 UTF-8 会按 GBK 读取，
> 中文注释会乱码并导致解析失败（仓库内已是 BOM 版本，编辑时注意别被编辑器改回去）。

备份包含 PostgreSQL（`pg_dump -Fc`）、`data/uploads`、Qdrant 与 ES 数据卷。

恢复（Windows 示例，Linux 把反斜杠换成斜杠）：

```powershell
# 1) 先只起中间件
docker compose --env-file .env.production -f docker-compose.prod.yml up -d postgres redis qdrant elasticsearch
# 2) 恢复数据库
cmd /c "docker exec -i multirag-prod-postgres pg_restore -U multirag -d multirag --clean --if-exists --no-owner < backups\pg-<时间戳>.dump"
# 3) 恢复上传文件与向量/检索数据卷
tar -xzf backups\uploads-<时间戳>.tar.gz -C .\data
docker run --rm -v multirag_qdrantdata:/to -v "${PWD}\backups:/backup:ro" alpine sh -c "cd /to && tar xzf /backup/qdrant-<时间戳>.tar.gz"
docker run --rm -v multirag_esdata:/to -v "${PWD}\backups:/backup:ro" alpine sh -c "cd /to && tar xzf /backup/es-<时间戳>.tar.gz"
# 4) 起应用层并冒烟
docker compose --env-file .env.production -f docker-compose.prod.yml up -d backend worker frontend
powershell -ExecutionPolicy Bypass -File scripts\smoke.ps1
```
恢复顺序：先 `up -d` 起空栈 → 恢复 PG → 恢复 Qdrant/ES 卷 → 恢复 uploads → 重启 backend 与 worker。

### 5. 发版与回滚

```bash
# 发版
git pull && docker compose --env-file .env.production -f docker-compose.prod.yml up -d --build
# 回滚（数据卷不受影响）
git checkout <上一个提交> && docker compose --env-file .env.production -f docker-compose.prod.yml up -d --build
```

### 6. 监控（可选叠加，不影响主服务）

```bash
docker compose --env-file .env.production -f docker-compose.prod.yml -f docker-compose.monitoring.yml up -d
```

- 面板：**http://127.0.0.1:9090**（只绑本机，不对公网开口）
- 抓取两个维度：
  - `backend:8000/metrics` —— 容器内网直连，不经 Nginx，避免反向代理成为监控盲点
  - `blackbox-exporter` 探 `/health/ready` —— PG/Redis/Qdrant/ES 任一挂掉，`probe_success` 立刻变 0
- `METRICS_TOKEN` 由 compose 从 `.env.production` 注入容器环境，启动时写入容器内 `/tmp`，
  **宿主机不落任何明文凭据文件**
- 告警规则在 `monitoring/alerts.yml`，共 9 条：

| 告警 | 触发条件 | 级别 |
| --- | --- | --- |
| MultiRagInstanceDown | 指标端点抓取失败 1 分钟 | critical |
| MultiRagNotReady | `/health/ready` 非 2xx 持续 2 分钟 | critical |
| MultiRagHigh5xxRate | 5xx 占比 > 5%（5 分钟） | warning |
| MultiRagSlowRequests | HTTP P95 > 2s（10 分钟） | warning |
| MultiRagRetrievalSlow | 检索 P95 > 3s（10 分钟） | warning |
| MultiRagCeleryTaskFailed | 10 分钟内解析任务最终失败 | warning |
| MultiRagCeleryRetrying | 10 分钟内重试 > 3 次 | info |
| MultiRagEmbeddingErrors | 10 分钟内 Embedding 失败 | warning |
| MultiRagLlmErrors | 10 分钟内 LLM 失败 > 3 次 | warning |

**告警演练**：`docker stop multirag-prod-backend`，约 1 分钟后 `MultiRagInstanceDown` 与
`MultiRagNotReady` 进入 firing（`http://127.0.0.1:9090/alerts` 可见），`docker start` 后自动恢复。

**告警外发**：当前只落在 Prometheus 的 `/alerts` 页面。要推到企业微信/邮件，再起一个 Alertmanager
并把 webhook 指向群机器人即可，告警规则不用改。

### 内存不够时（2C2G 小机器）

全栈建议 8G（worker 解析 PDF 峰值 2G+，ES 单节点 1G+）。2C2G 必须先加 swap 并叠加瘦身配置：

```bash
# 1) 加 2G swap，否则解析大 PDF 会被内核 OOM kill
sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile
sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab

# 2) 用瘦身配置启动：ES heap 256m、Celery 单并发、各服务 mem_limit 下调
docker compose --env-file .env.production -f docker-compose.prod.yml -f docker-compose.small.yml up -d --build
```

代价：ES 检索变慢、同一时间只能解析一个文档、扫描件/大 PDF 仍可能失败
（`.env.production` 里应设 `PARSER_BACKEND=light`）。内存额度可用 `PG_MEM` / `ES_MEM` / `WORKER_MEM` 等变量微调。

### HTTPS

前端同时监听 80（HTTP）与 8443（HTTPS），两边共用同一套 location 配置。证书从 `./data/certs/`
只读挂载进容器，文件名为 `server.crt` / `server.key`。

**只有 IP、没有域名** → 用自签证书（浏览器会提示不受信任，属正常）：

```bash
HOST_IP=<服务器公网IP> ./scripts/gen-selfsigned-cert.sh
docker compose --env-file .env.production -f docker-compose.prod.yml up -d --build frontend
```

访问 `https://<IP>:8443`。证书 SAN 默认包含 `localhost`、`127.0.0.1` 与传入的 `HOST_IP`；
内网可把 `data/certs/server.crt` 导入客户端受信任根证书来消除警告。

**有域名后换正式证书**（不用改代码，只换两个文件）：

```bash
sudo certbot certonly --standalone -d rag.example.com     # 80 被占用时改用 DNS-01
cp /etc/letsencrypt/live/rag.example.com/fullchain.pem data/certs/server.crt
cp /etc/letsencrypt/live/rag.example.com/privkey.pem   data/certs/server.key
docker compose --env-file .env.production -f docker-compose.prod.yml restart frontend
```

然后：`.env.production` 的 `CORS_ORIGINS` 改成 `https://rag.example.com`；想让 HTTPS 走标准端口就设
`HTTPS_PORT=443`、`HTTP_PORT=80`（先确认这两个端口空闲）。Let's Encrypt 90 天有效，
续期钩子示例：`certbot renew --deploy-hook "docker compose --env-file .env.production -f docker-compose.prod.yml restart frontend"`。

**为什么现在不做 80→443 强跳**：HTTP 在 8080、HTTPS 在 8443，写死跳转会打到错误端口。
域名 + 443 就绪后，在 `frontend/nginx.conf` 的 80 server 里加一行 `return 301 https://$host$request_uri;` 即可。

### 上线前必须知道的限制

- **端口默认 8080 / 8443**：80 与 443 常被同机其他服务占用（例如已有 RAGFlow），可用 `HTTP_PORT` / `HTTPS_PORT` 覆盖
- **HTTPS 目前是自签证书**：链路已加密，但公网正式上线建议换成域名 + Let's Encrypt 证书（见上一节）
- **API 单 worker**（`WEB_CONCURRENCY=1`）：`prometheus_client` 默认 registry 是进程内的，多 worker 会让指标分散；要扩并发需先启用 multiprocess 模式
- **ES 关闭了鉴权**：只依赖「不映射端口」这一层隔离，不要把 9200 暴露到公网
- **没有监控抓取**：默认不启动监控栈；需要时用 `-f docker-compose.monitoring.yml` 叠加启动（见上节）。
  Prometheus 抓 `http://<IP>/metrics`；设了 `METRICS_TOKEN` 需带 `Authorization: Bearer`
- **没有 Alembic**：schema 变更靠启动期 `create_all` + 补列，动表结构前务必先备份
- 上传文件与 `data/` 同盘，容量与权限要提前规划（建议单独挂一块数据盘到 `./data`）

## 测试

测试不依赖数据库与中间件（审计写入在 `tests/conftest.py` 里重定向到内存），当前 **194 项**：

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
