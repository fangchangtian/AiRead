"""books 领域异常。

HTTP 状态码与错误码与接口文档 §9.6 对齐；service 只抛这些异常，
API 层负责转成统一响应包络。
"""

from app.core.exceptions import ApplicationError


class BookError(ApplicationError):
    """book 领域内的错误。"""

    status_code = 400
    code = "BOOK_ERROR"
    message = "book 领域内的错误"


class InvalidArgument(BookError):
    """参数不合法 → 400。"""

    status_code = 400
    code = "INVALID_ARGUMENT"
    message = "参数不合法"


class BookNotFound(BookError):
    """书不存在或非本人 → 404（不泄露资源是否存在）。"""

    status_code = 404
    code = "BOOK_NOT_FOUND"
    message = "书本不存在或无权访问"


class BookIdTaken(BookError):
    """book_id 被占用且内容信号不一致 → 409。"""

    status_code = 409
    code = "BOOK_ID_TAKEN"
    message = "book_id 已被占用"


class ParsedTextNotFound(BookError):
    status_code = 404
    code = "PARSED_TEXT_NOT_FOUND"
    message = "该书还没有可查看的解析文本"


class InvalidState(BookError):
    """当前状态不允许该操作 → 409。"""

    status_code = 409
    code = "INVALID_STATE"
    message = "当前状态不允许该操作"


class BookNotReady(BookError):
    """解析未完成，不能创建会话 → 409。"""

    status_code = 409
    code = "BOOK_NOT_READY"
    message = "书本尚未解析完成"


class BookIngestInProgress(BookError):
    """解析进行中，不能重复触发 → 409。"""

    status_code = 409
    code = "BOOK_INGEST_IN_PROGRESS"
    message = "书本正在解析中"


class BookUploadRequired(BookError):
    """文件还没上传，不能触发解析 → 409。"""

    status_code = 409
    code = "BOOK_UPLOAD_REQUIRED"
    message = "请先完成文件上传"


class BookPurged(BookError):
    """书已物理删除，ID 不可复用 → 410。"""

    status_code = 410
    code = "BOOK_PURGED"
    message = "书本已被物理删除，ID 不可复用"


class FileTooLarge(BookError):
    """文件超过大小上限 → 413。"""

    status_code = 413
    code = "FILE_TOO_LARGE"
    message = "文件超过大小上限"


class InvalidFileType(BookError):
    """文件类型不支持 → 400。"""

    status_code = 400
    code = "INVALID_FILE_TYPE"
    message = "文件类型不支持"


class UploadIntegrityFailed(BookError):
    """服务端重算的 size / sha256 与声明不符 → 422。"""

    status_code = 422
    code = "UPLOAD_INTEGRITY_FAILED"
    message = "文件完整性校验失败，请重新上传"


class BookQuotaExceeded(BookError):
    """书架数量超限 → 422。"""

    status_code = 422
    code = "BOOK_QUOTA_EXCEEDED"
    message = "书架数量已达上限"


class JobNotFound(BookError):
    """任务不存在或非本人 → 404。"""

    status_code = 404
    code = "JOB_NOT_FOUND"
    message = "任务不存在"


class IngestEnqueueFailed(BookError):
    """job 已落库但投递队列失败 → 503。"""

    status_code = 503
    code = "INGEST_ENQUEUE_FAILED"
    message = "解析任务投递失败，请稍后重试"
