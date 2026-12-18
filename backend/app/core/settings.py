

import os
import socket
from pathlib import Path
from functools import lru_cache
from typing import ClassVar, Literal

import yaml
from pydantic import PostgresDsn, SecretStr, computed_field, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

APP_ROOT = Path(__file__).resolve().parents[2]


@lru_cache
def _config_file(filename: str) -> dict:
    path = APP_ROOT / "config" / filename
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a mapping")
    return data


def _default_consumer_name() -> str:
    """worker 默认消费者名：主机名 + 进程号。

    同一消费组里每个 worker 的 consumer 名必须不同，消息才会分摊；
    多进程部署时用默认值就能自动区分，不用手工配置。
    """
    return f"{socket.gethostname()}-{os.getpid()}"

class EnvSettings(BaseSettings):
    yaml_section: ClassVar[tuple[str, str] | None] = None
    model_config = SettingsConfigDict(
        env_file=(APP_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @classmethod
    def settings_customise_sources(
        cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings,
    ):
        sources = (init_settings, env_settings, dotenv_settings, file_secret_settings)
        if cls.yaml_section is None:
            return sources

        def yaml_defaults():
            filename, section = cls.yaml_section
            defaults = _config_file(filename).get(section)
            if not isinstance(defaults, dict):
                raise ValueError(f"{filename}: {section} must contain a mapping")
            unknown = defaults.keys() - settings_cls.model_fields.keys()
            if unknown:
                raise ValueError(f"{filename}: unknown {section} fields {sorted(unknown)}")
            return {
                settings_cls.model_fields[name].alias or name: value
                for name, value in defaults.items()
            }

        return (*sources, yaml_defaults)

class AppSettings(EnvSettings):
    name: str = Field(alias="APP_NAME")
    host: str = Field(alias="APP_HOST")
    port: int = Field(alias="APP_PORT")
    debug: bool = Field(alias="APP_DEBUG")
    run_sse_max_connections: int = Field(alias="RUN_SSE_MAX_CONNECTIONS", default=64, ge=1)

class DatabaseSettings(EnvSettings):
    """数据库相关设置"""
    host: str = Field(alias="DB_HOST", default="localhost")
    port: int = Field(alias="DB_PORT", default=5432)
    name: str = Field(alias="DB_NAME",)
    user: str = Field(alias="DB_USER")
    password: str = Field(alias="DB_PASSWORD")
    echo: bool = Field(alias="DB_ECHO", default=False)
    pool_size: int = Field(alias="DB_POOL_SIZE", default=5)
    max_overflow: int = Field(alias="DB_MAX_OVERFLOW", default=10)
    pool_timeout: int = Field(alias="DB_POOL_TIMEOUT", default=30)
    pool_recycle: int = Field(alias="DB_POOL_RECYCLE", default=1800)

    def build_url(self, scheme: str) -> str:
        # 自动拼接URL路径
        return str(
            PostgresDsn.build(
                scheme=scheme,
                host=self.host,
                port=self.port,
                username=self.user,
                password=self.password,
                path=self.name,  # pydantic v2 会自动补前导 "/"，不要自己加
            )
        )
    
    @computed_field
    @property
    def url(self) -> str:
        return self.build_url("postgresql+asyncpg")
    
    @computed_field
    @property
    def checkpoint_url(self) -> str:
        return self.build_url("postgresql")

class LLMSettings(EnvSettings):
    yaml_section = ("runtime.yaml", "llm")
    """模型相关配置"""
    api_key: str = Field(alias="DEEPSEEK_API_KEY", default="")
    chat_model: str = Field(alias="CHAT_MODEL", default="deepseek-v4-flash")
    reading_context_token_selection_enabled: bool = Field(alias="READING_CONTEXT_TOKEN_SELECTION_ENABLED", default=True)
    reading_memory_enabled: bool = Field(alias="READING_MEMORY_ENABLED", default=False)
    reading_agent_enabled: bool = Field(alias="READING_AGENT_ENABLED", default=False)
    reading_agent_backend: Literal["loop", "langgraph"] = Field(alias="READING_AGENT_BACKEND", default="langgraph")
    reading_context_window_tokens: int | None = Field(alias="READING_CONTEXT_WINDOW_TOKENS", default=None, gt=0)
    reading_turn_max_tokens: int | None = Field(alias="READING_TURN_MAX_TOKENS", default=None, gt=0)
    reading_context_shares: tuple[int, int, int] = Field(alias="READING_CONTEXT_SHARES", default=(60, 30, 10))
    # DeepSeek 的 OpenAI 兼容地址；写作、章节摘要、QA 抽取都用它。
    base_url: str = Field(
        alias="DEEPSEEK_BASE_URL",
        default="https://api.deepseek.com",
    )

    @field_validator("reading_context_shares")
    @classmethod
    def validate_reading_context_shares(cls, shares: tuple[int, int, int]) -> tuple[int, int, int]:
        if min(shares) < 0 or sum(shares) != 100:
            raise ValueError("Reading evidence, history and summary shares must be nonnegative and sum to 100")
        return shares

class LoggingSettings(EnvSettings):
    """日志相关配置"""
    level: str = Field(alias="LOGGING_LEVEL", default="INFO") # 可选值：DEBUG、INFO、WARNING、ERROR、CRITICAL
    format: Literal["console", "json"] = Field(alias="LOGGING_FORMAT", default="console")

class RAGSettings(EnvSettings):
    """RAG 相关配置（解析阶段用 app/rag/parsers）。

    MinerU 只在“轻量抽取 + 质量门”失败后兜底调用，所以这里的超时 / 轮询
    参数都按“整批、长任务”设置，而不是单次 HTTP 请求的尺度。
    """

    mineru_token: str = Field(alias="MINERU_TOKEN")
    mineru_base_url: str = Field(
        alias="MINERU_BASE_URL",
        default="https://mineru.net",
    )
    # 单次 HTTP 请求超时（秒）。
    mineru_timeout_seconds: float = Field(
        alias="MINERU_TIMEOUT_SECONDS",
        default=30.0,
        gt=0,
    )
    # 轮询间隔（秒）：太小会给 MinerU 压力，太大则结果出来得慢。
    mineru_poll_interval_seconds: float = Field(
        alias="MINERU_POLL_INTERVAL_SECONDS",
        default=3.0,
        ge=0,
    )
    # 从提交到拿到结果的总超时（秒）；一本几百页的书可能要好几分钟。
    mineru_poll_timeout_seconds: float = Field(
        alias="MINERU_POLL_TIMEOUT_SECONDS",
        default=900.0,
        gt=0,
    )
    mineru_language: str = Field(alias="MINERU_LANGUAGE", default="ch")

    # 解析质量门 / 页数上限（对应 app/rag/parsers/quality.py）。
    parse_max_pages: int = Field(alias="PARSE_MAX_PAGES", default=2000, ge=1)
    parse_min_chars_per_page: int = Field(
        alias="PARSE_MIN_CHARS_PER_PAGE",
        default=20,
        ge=0,
    )
    parse_max_empty_page_ratio: float = Field(
        alias="PARSE_MAX_EMPTY_PAGE_RATIO",
        default=0.5,
        ge=0,
        le=1,
    )
    parse_max_garbled_ratio: float = Field(
        alias="PARSE_MAX_GARBLED_RATIO",
        default=0.05,
        ge=0,
        le=1,
    )


class ChunkSettings(EnvSettings):
    """切分参数（对应 ai_read_harness.rag.chunking.options.ChunkingOptions）。

    尺寸都是“汉字数”而不是 token：
    - target_chars：合并句子时希望达到的长度；
    - min_chars / max_chars：兜底边界，块太小并入下一块，太大在句号处再切；
    - overlap_sentences：相邻块重叠几句，保证跨块的问题有上下文；
    - semantic_*：用相邻句向量相似度找断点；关掉就退回纯结构切分。
    """

    target_chars: int = Field(alias="CHUNK_TARGET_CHARS", default=500, ge=1)
    min_chars: int = Field(alias="CHUNK_MIN_CHARS", default=300, ge=0)
    max_chars: int = Field(alias="CHUNK_MAX_CHARS", default=800, ge=1)
    overlap_sentences: int = Field(
        alias="CHUNK_OVERLAP_SENTENCES",
        default=1,
        ge=0,
    )
    semantic_enabled: bool = Field(
        alias="CHUNK_SEMANTIC_ENABLED",
        default=True,
    )
    # 断点取相似度分布的这个分位点以下（0.2 = 最低 20%）。
    semantic_percentile: float = Field(
        alias="CHUNK_SEMANTIC_PERCENTILE",
        default=0.2,
        ge=0.01,
        le=0.9,
    )
    # 两个断点之间至少隔多少字，防止把一段话切成一地碎片。
    semantic_min_gap_chars: int = Field(
        alias="CHUNK_SEMANTIC_MIN_GAP_CHARS",
        default=200,
        ge=0,
    )
    strategy: Literal["legacy", "paragraph-v2"] = Field(
        alias="CHUNK_STRATEGY", default="legacy"
    )
    paragraph_min_chars: int = Field(alias="CHUNK_PARAGRAPH_MIN_CHARS", default=120, ge=1)
    paragraph_max_chars: int = Field(alias="CHUNK_PARAGRAPH_MAX_CHARS", default=500, ge=1)
    paragraph_similarity: float = Field(
        alias="CHUNK_PARAGRAPH_SIMILARITY", default=0.65, ge=0, le=1
    )

    @model_validator(mode="after")
    def _check_size_order(self) -> "ChunkSettings":
        """尺寸必须满足 0 < min <= target <= max，否则切分逻辑没有解。"""
        if not (0 < self.min_chars <= self.target_chars <= self.max_chars):
            raise ValueError(
                "CHUNK_* 必须满足 0 < min_chars <= target_chars <= max_chars"
            )
        if self.paragraph_min_chars > self.paragraph_max_chars:
            raise ValueError("CHUNK_PARAGRAPH_MIN_CHARS 不能超过 CHUNK_PARAGRAPH_MAX_CHARS")
        return self


class EmbeddingSettings(EnvSettings):
    """向量化服务设置（对应 app/infra/embedding）。

    默认按阿里云 DashScope 的 OpenAI 兼容接口写；换供应商只改这里的
    base_url / model / dimension，维度一旦上线就不能随便改——
    Milvus 的 collection 是按维度建表的，换维度必须全量重建。
    """

    provider: str = Field(alias="EMBEDDING_PROVIDER", default="dashscope")
    api_key: str = Field(alias="EMBEDDING_API_KEY", default="")
    base_url: str = Field(
        alias="EMBEDDING_BASE_URL",
        default="https://dashscope.aliyuncs.com/compatible-mode/v1",
    )
    model: str = Field(alias="EMBEDDING_MODEL", default="text-embedding-v3")
    dimension: int = Field(alias="EMBEDDING_DIMENSION", default=1024, ge=1)
    # 单次请求带多少条文本；按供应商上限设置，太大容易 400。
    batch_size: int = Field(alias="EMBEDDING_BATCH_SIZE", default=10, ge=1)
    timeout_seconds: float = Field(
        alias="EMBEDDING_TIMEOUT_SECONDS",
        default=30.0,
        gt=0,
    )
    max_retries: int = Field(alias="EMBEDDING_MAX_RETRIES", default=3, ge=0)


class VectorSettings(EnvSettings):
    """向量库设置（对应 app/infra/vector，Milvus）。"""

    uri: str = Field(alias="MILVUS_URI", default="http://127.0.0.1:19530")
    token: str = Field(alias="MILVUS_TOKEN", default="")
    db_name: str = Field(alias="MILVUS_DB", default="default")
    chunk_collection: str = Field(
        alias="MILVUS_CHUNK_COLLECTION",
        default="book_chunks",
    )
    qa_collection: str = Field(
        alias="MILVUS_QA_COLLECTION",
        default="book_qa_questions",
    )
    # COSINE 适合归一化后的文本向量；换 IP/L2 要同时改建表参数。
    metric_type: str = Field(alias="MILVUS_METRIC_TYPE", default="COSINE")
    index_type: str = Field(alias="MILVUS_INDEX_TYPE", default="FLAT")


class RetrievalSettings(EnvSettings):
    yaml_section = ("retrieval.yaml", "balanced")
    """检索参数（对应 app/rag/retrieval）。

    vector_k / keyword_k 是两路各自粗召回的条数，RRF 融合后
    再交给 rerank 截到 final_k。qa_enabled 是 QA 对索引的总开关。
    """

    vector_k: int = Field(alias="RETRIEVAL_VECTOR_K", default=20, ge=1)
    keyword_k: int = Field(alias="RETRIEVAL_KEYWORD_K", default=20, ge=1)
    rrf_k: int = Field(alias="RETRIEVAL_RRF_K", default=60, ge=1)
    rerank_candidates: int = Field(
        alias="RETRIEVAL_RERANK_CANDIDATES",
        default=20,
        ge=1,
    )
    final_k: int = Field(alias="RETRIEVAL_FINAL_K", default=5, ge=1)
    neighbor_expand: bool = Field(
        alias="RETRIEVAL_NEIGHBOR_EXPAND",
        default=True,
    )
    qa_enabled: bool = Field(alias="RETRIEVAL_QA_ENABLED", default=False)
    # pg_trgm：字面 LIKE + GIN；literal：仅按书做字面扫描。
    keyword_backend: str = Field(
        alias="RETRIEVAL_KEYWORD_BACKEND",
        default="pg_trgm",
    )
    keyword_timeout_seconds: float = Field(
        alias="RETRIEVAL_KEYWORD_TIMEOUT_SECONDS",
        default=2.0,
        gt=0,
        allow_inf_nan=False,
    )
    recall_timeout_seconds: float = Field(
        alias="RETRIEVAL_RECALL_TIMEOUT_SECONDS", default=3.0, gt=0, allow_inf_nan=False
    )
    rerank_budget_seconds: float = Field(
        alias="RETRIEVAL_RERANK_BUDGET_SECONDS", default=2.0, gt=0, allow_inf_nan=False
    )


class RerankSettings(EnvSettings):
    """重排设置（对应 app/infra/rerank）。

    provider 取值：
    - `none`：不重排，直接用 RRF 顺序（默认）；
    - `dashscope`：阿里云百炼 qwen3-rerank。

    超时 / 失败一律降级为原顺序，不能因为重排挂了就不回答。
    """

    provider: str = Field(alias="RERANK_PROVIDER", default="none")
    model: str = Field(alias="RERANK_MODEL", default="qwen3-rerank")
    api_key: str = Field(alias="RERANK_API_KEY", default="")
    # 只填域名；账号用业务空间域名（{WorkspaceId}.cn-beijing.maas.aliyuncs.com）时填它。
    base_url: str = Field(
        alias="RERANK_BASE_URL",
        default="https://dashscope.aliyuncs.com",
    )
    # 排序策略指令，必须用英文；留空表示用接口默认（问答检索）。
    instruct: str = Field(alias="RERANK_INSTRUCT", default="")
    # 429/5xx/网络错误的重试次数；4xx 不重试。
    max_retries: int = Field(alias="RERANK_MAX_RETRIES", default=1, ge=0)
    timeout_seconds: float = Field(
        alias="RERANK_TIMEOUT_SECONDS",
        default=5.0,
        gt=0,
    )


class StorageSettings(EnvSettings):
    """对象存储相关设置（对应 app/infra/storage）。

    backend 取值：
    - `memory`：内存实现，重启即丢，仅本地开发 / 测试；
    - `s3` / `minio` / `oss`：S3 兼容实现，需要先 `pip install aioboto3`。

    MinIO 本地开发示例：
        STORAGE_BACKEND=s3
        STORAGE_ENDPOINT=http://127.0.0.1:9000
        STORAGE_ACCESS_KEY=minioadmin
        STORAGE_SECRET_KEY=minioadmin
        STORAGE_SECURE=false
    """

    backend: str = Field(alias="STORAGE_BACKEND", default="memory")
    endpoint: str | None = Field(alias="STORAGE_ENDPOINT", default=None)
    access_key: str | None = Field(alias="STORAGE_ACCESS_KEY", default=None)
    secret_key: str | None = Field(alias="STORAGE_SECRET_KEY", default=None)
    bucket: str = Field(alias="STORAGE_BUCKET", default="ai-read-books")
    region: str = Field(alias="STORAGE_REGION", default="us-east-1")
    # 云上（AWS / OSS）保持 true；本地 MinIO 没有证书，用 false。
    secure: bool = Field(alias="STORAGE_SECURE", default=True)


class QueueSettings(EnvSettings):
    """任务队列相关设置（对应 app/infra/queue）。

    backend 取值：
    - `memory`：内存实现，消息只存在进程里，没有 worker 消费；
    - `redis`：Redis Stream，worker 用消费组读取。
    """

    backend: str = Field(alias="QUEUE_BACKEND", default="memory")
    redis_url: str = Field(
        alias="QUEUE_REDIS_URL",
        default="redis://127.0.0.1:6379/0",
    )
    stream: str = Field(alias="QUEUE_STREAM", default="books:ingest")
    # 消费组名：worker 用它建组，同组内的多个 consumer 分摊消息。
    group: str = Field(alias="QUEUE_GROUP", default="ingest-workers")
    # 近似裁剪到 1 万条，防止 stream 无限增长；数字远大于积压量时不用调。
    maxlen: int = Field(alias="QUEUE_MAXLEN", default=10000)


class WorkerSettings(EnvSettings):
    """后台 worker 相关设置（对应 app/worker）。

    注意：Redis 地址 / stream / 组的配置在 `QueueSettings` 里，
    worker 和生产者必须指向同一个 stream 和 group，所以不重复定义。
    """

    # 默认 <hostname>-<pid>；多进程部署时不要写死同一个值，否则消息不会分摊。
    consumer_name: str = Field(
        alias="WORKER_CONSUMER_NAME",
        default_factory=_default_consumer_name,
    )
    parsed_text_dir: Path = Field(alias="WORKER_PARSED_TEXT_DIR", default=Path("output/pdf"))
    # XREADGROUP 的阻塞毫秒数：越小退出越快，越大空转越少。
    block_ms: int = Field(alias="WORKER_BLOCK_MS", default=5000, ge=0)
    # 一次读几条；最小闭环用 1，后续要并发时再调大。
    batch_size: int = Field(alias="WORKER_BATCH_SIZE", default=1, ge=1)
    # 单进程内同时处理几条任务；靠多进程扩容时把它保持在 1–2。
    concurrency: int = Field(alias="WORKER_CONCURRENCY", default=1, ge=1)
    # 同一条消息最多投递几次；超过就调 fail_job 并 ack，避免毒消息死循环。
    max_attempts: int = Field(alias="WORKER_MAX_ATTEMPTS", default=3, ge=1)
    # pending 超过这么久没被处理，就认为原 worker 挂了，用 XAUTOCLAIM 收回。
    claim_idle_ms: int = Field(
        alias="WORKER_CLAIM_IDLE_MS",
        default=60_000,
        ge=0,
    )


class RuntimeSettings(EnvSettings):
    yaml_section = ("runtime.yaml", "runtime")
    turn_timeout_seconds: float = Field(
        alias="READING_TURN_TIMEOUT_SECONDS", default=45, gt=0, allow_inf_nan=False
    )
    middleware: tuple[Literal["telemetry"], ...] = ("telemetry",)

    @model_validator(mode="after")
    def _unique_middleware(self):
        if len(set(self.middleware)) != len(self.middleware):
            raise ValueError("runtime middleware must not contain duplicates")
        return self


class LangfuseSettings(EnvSettings):
    enabled: bool = Field(alias="LANGFUSE_TRACING_ENABLED", default=False)
    base_url: str = Field(alias="LANGFUSE_BASE_URL", default="https://cloud.langfuse.com")
    public_key: str = Field(alias="LANGFUSE_PUBLIC_KEY", default="")
    secret_key: SecretStr = Field(alias="LANGFUSE_SECRET_KEY", default=SecretStr(""))
    environment: str = Field(alias="LANGFUSE_TRACING_ENVIRONMENT", default="development")


class WebSearchSettings(EnvSettings):
    enabled: bool = Field(alias="READING_WEB_SEARCH_ENABLED", default=False)
    provider: Literal["tavily"] = Field(alias="READING_WEB_SEARCH_PROVIDER", default="tavily")
    api_key: SecretStr = Field(alias="TAVILY_API_KEY", default=SecretStr(""))
    timeout_seconds: float = Field(alias="READING_WEB_SEARCH_TIMEOUT_SECONDS", default=4, gt=0, le=10)
    max_results: int = Field(alias="READING_WEB_SEARCH_MAX_RESULTS", default=3, ge=1, le=5)

    @model_validator(mode="after")
    def _require_credentials(self):
        if self.enabled and not self.api_key.get_secret_value().strip():
            raise ValueError("READING_WEB_SEARCH_ENABLED requires TAVILY_API_KEY")
        return self


class RunDispatchSettings(EnvSettings):
    worker_mode: Literal["embedded", "external"] = Field(alias="RUN_WORKER_MODE", default="embedded")
    queue_backend: Literal["postgres", "redis"] = Field(alias="RUN_QUEUE_BACKEND", default="postgres")
    redis_url: str | None = Field(alias="RUN_QUEUE_REDIS_URL", default=None)
    stream: str = Field(alias="RUN_QUEUE_STREAM", default="agent:runs", min_length=1)
    group: str = Field(alias="RUN_QUEUE_GROUP", default="run-workers", min_length=1)
    shutdown_grace_seconds: float = Field(alias="RUN_WORKER_SHUTDOWN_GRACE_SECONDS", default=10, ge=0,
                                          allow_inf_nan=False)
    lease_seconds: float = Field(alias="RUN_WORKER_LEASE_SECONDS", default=15, gt=0, allow_inf_nan=False)
    heartbeat_seconds: float = Field(alias="RUN_WORKER_HEARTBEAT_SECONDS", default=5, gt=0, allow_inf_nan=False)
    max_attempts: int = Field(alias="RUN_WORKER_MAX_ATTEMPTS", default=3, ge=1)
    recovery_delay_seconds: float = Field(alias="RUN_WORKER_RECOVERY_DELAY_SECONDS", default=1, ge=0,
                                          allow_inf_nan=False)

    @model_validator(mode="after")
    def _heartbeat_before_expiry(self):
        if self.heartbeat_seconds >= self.lease_seconds:
            raise ValueError("RUN_WORKER_HEARTBEAT_SECONDS must be less than RUN_WORKER_LEASE_SECONDS")
        if self.queue_backend == "redis" and self.worker_mode != "external":
            raise ValueError("RUN_QUEUE_BACKEND=redis requires RUN_WORKER_MODE=external")
        return self


class Settings(BaseSettings):
    app: AppSettings = Field(default_factory=AppSettings)
    db: DatabaseSettings = Field(default_factory=DatabaseSettings)
    llm: LLMSettings = Field(default_factory=LLMSettings)
    logging: LoggingSettings = Field(default_factory=LoggingSettings)
    rag: RAGSettings = Field(default_factory=RAGSettings)
    chunk: ChunkSettings = Field(default_factory=ChunkSettings)
    embedding: EmbeddingSettings = Field(default_factory=EmbeddingSettings)
    vector: VectorSettings = Field(default_factory=VectorSettings)
    retrieval: RetrievalSettings = Field(default_factory=RetrievalSettings)
    rerank: RerankSettings = Field(default_factory=RerankSettings)
    storage: StorageSettings = Field(default_factory=StorageSettings)
    queue: QueueSettings = Field(default_factory=QueueSettings)
    worker: WorkerSettings = Field(default_factory=WorkerSettings)
    runtime: RuntimeSettings = Field(default_factory=RuntimeSettings)
    run_dispatch: RunDispatchSettings = Field(default_factory=RunDispatchSettings)
    langfuse: LangfuseSettings = Field(default_factory=LangfuseSettings)
    web_search: WebSearchSettings = Field(default_factory=WebSearchSettings)

    @model_validator(mode="after")
    def _separate_run_stream(self):
        if self.run_dispatch.queue_backend == "redis" and self.run_dispatch.stream == self.queue.stream:
            raise ValueError("RUN_QUEUE_STREAM must differ from the book ingestion QUEUE_STREAM")
        return self

# 项目启动直接初始化
settings = Settings()
