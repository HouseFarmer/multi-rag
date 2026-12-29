from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # 应用
    app_secret: str = "dev-secret"
    cors_origins: str = "http://localhost:5173"
    upload_dir: str = "/data/uploads"

    # 上传限制：解析失败的最大来源是"用户传了不该传的东西"，在入口就拦住
    max_upload_mb: int = 50
    # 图片（png/jpg 等）走 OCR，csv 按表格还原，都属于"多模态文档"
    allowed_extensions: str = (
        ".pdf,.docx,.xlsx,.xls,.pptx,.txt,.md,.csv,"
        ".png,.jpg,.jpeg,.bmp,.tif,.tiff,.webp"
    )

    # 对话附件：随问题临时上传（不落库，除非显式选择"同时存入知识库"）
    chat_attach_max_files: int = 3
    chat_attach_max_mb: int = 10

    # 登录限流（防口令爆破）：窗口内失败次数超限即锁定该账号/IP
    login_max_attempts: int = 5
    login_ip_max_attempts: int = 20
    login_window_seconds: int = 900

    # 可观测性
    service_name: str = "multi-rag-api"   # 日志/探活里标识服务，便于多服务检索
    log_level: str = "INFO"
    # /metrics 访问令牌：留空表示不鉴权（内网直连 Prometheus 时方便）；
    # 生产上把它设成随机串，Prometheus 用 authorization.bearer_token 抓取
    metrics_token: str = ""

    # Celery 可靠性：长文档解析（docling）慢，给足时间但不允许无限挂死
    celery_soft_time_limit: int = 900     # 软超时 15min，任务可捕获做清理
    celery_time_limit: int = 1200         # 硬超时 20min，超时直接杀
    celery_max_retries: int = 3           # 外部服务抖动时的重试次数（指数退避）

    # 数据库 / 中间件
    database_url: str = "postgresql+psycopg://multirag:multirag@postgres:5432/multirag"
    redis_url: str = "redis://redis:6379/0"
    qdrant_url: str = "http://qdrant:6333"
    es_url: str = "http://elasticsearch:9200"

    # LLM
    llm_base_url: str = "https://api.deepseek.com/v1"
    llm_api_key: str = ""
    llm_model: str = "deepseek-chat"
    # 超时与重试：LLM 不可用时必须快速失败，不能把 SSE 连接挂死
    llm_timeout: float = 60.0
    llm_max_retries: int = 2
    # 单次请求的参考资料字符上限，避免长文档把 token 成本顶穿
    llm_max_context_chars: int = 12000

    # Embedding
    embed_base_url: str = "https://api.openai.com/v1"
    embed_api_key: str = ""
    embed_model: str = "text-embedding-3-small"
    embed_dim: int = 1536
    embed_batch_size: int = 64      # 每次 embedding 请求的最大文本数
    embed_timeout: float = 30.0
    embed_max_retries: int = 2

    # 检索
    chunk_size: int = 600
    chunk_overlap: int = 100
    top_k_vector: int = 20
    top_k_bm25: int = 20
    top_n_rerank: int = 8

    # 精排后端：auto / cross_encoder / lexical / off
    # auto：装了 sentence-transformers 就用 bge-reranker，否则退到本地词法打分（并在日志里说明）
    # cross_encoder：强制要求模型可用，缺依赖直接报错，避免"以为有精排其实是 RRF 顺序"
    # lexical：纯本地词法打分，零依赖，适合轻量部署
    rerank_backend: str = "auto"
    rerank_model: str = "BAAI/bge-reranker-base"

    # 解析后端：light / mineru / docling
    parser_backend: str = "light"

    # 多模态解析：图片 OCR / 扫描件 PDF 兜底 OCR / PDF 表格结构还原
    ocr_enabled: bool = True
    ocr_lang: str = "ch+eng"          # tesseract 语言包，逗号用 + 连接
    pdf_table_extraction: bool = True

    # 种子账号口令：仓库里不保留任何默认口令，只从 .env 读取
    # 未设置时不会创建对应账号；设置后每次启动会把该账号口令重置为该值
    seed_admin_password: str = ""
    seed_hr_password: str = ""
    seed_finance_password: str = ""
    seed_rd_password: str = ""

    @model_validator(mode="after")
    def _check_chunking(self) -> "Settings":
        """切块与嵌入参数在启动期就校验，避免 overlap >= chunk_size 导致切块死循环"""
        if self.chunk_size <= 0:
            raise ValueError(f"CHUNK_SIZE 必须大于 0，当前为 {self.chunk_size}")
        if not 0 <= self.chunk_overlap < self.chunk_size:
            raise ValueError(
                f"CHUNK_OVERLAP 必须满足 0 <= overlap < chunk_size，"
                f"当前 overlap={self.chunk_overlap}, chunk_size={self.chunk_size}"
            )
        if self.embed_batch_size <= 0:
            raise ValueError(f"EMBED_BATCH_SIZE 必须大于 0，当前为 {self.embed_batch_size}")
        if self.rerank_backend not in ("auto", "cross_encoder", "lexical", "off"):
            raise ValueError(
                "RERANK_BACKEND 只能是 auto / cross_encoder / lexical / off，"
                f"当前为 {self.rerank_backend}"
            )
        if self.chat_attach_max_files <= 0:
            raise ValueError(
                f"CHAT_ATTACH_MAX_FILES 必须大于 0，当前为 {self.chat_attach_max_files}"
            )
        return self

    @property
    def chat_attach_max_bytes(self) -> int:
        return self.chat_attach_max_mb * 1024 * 1024

    @property
    def cors_origins_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024

    @property
    def allowed_extension_set(self) -> set[str]:
        return {e.strip().lower() for e in self.allowed_extensions.split(",") if e.strip()}


settings = Settings()
