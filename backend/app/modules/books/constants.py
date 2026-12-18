"""书籍模块的硬约束。

只放业务常量，不放环境相关配置（对象存储、队列由 infra 注入）。
"""

MAX_FILE_SIZE = 100 * 1024 * 1024  # 100MB，预签名直传上限
MAX_DIRECT_UPLOAD_SIZE = 10 * 1024 * 1024  # 10MB，multipart 兜底上限
MAX_BOOKS_PER_USER = 200
CHUNKS_SAVED_PROGRESS = 55

UPLOAD_URL_TTL_SECONDS = 15 * 60  # 预签名 URL 默认 15 分钟

MAX_TITLE_LENGTH = 200
MAX_AUTHOR_LENGTH = 100
MAX_BOOK_ID_LENGTH = 32
MAX_FILE_NAME_LENGTH = 255

ALLOWED_MIME_TYPES = frozenset(
    {
        "application/pdf",
        "application/epub+zip",
        "text/plain",
        "text/markdown",
    }
)

# 客户端不带 Content-Type 或只给 octet-stream 时，按扩展名兜底。
MIME_BY_SUFFIX: dict[str, str] = {
    ".pdf": "application/pdf",
    ".epub": "application/epub+zip",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
}

# 解析失败原因（§9.2.5）。worker 也可上报其它大写 code，这里用于校验格式/文档。
INGEST_ERROR_CODES = frozenset(
    {
        "ENCRYPTED_PDF",
        "NO_TEXT_LAYER",
        "TOO_MANY_PAGES",
        "UNSUPPORTED_ENCODING",
    }
)
