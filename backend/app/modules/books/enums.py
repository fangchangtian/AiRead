"""书籍领域枚举。

落库仍是字符串（`String` 列），枚举只用于代码内约束，避免魔法字符串。
"""

from enum import StrEnum


class BookStatus(StrEnum):
    """书本状态机（§9.2）。"""

    DRAFT = "draft"
    UPLOADING = "uploading"
    UPLOADED = "uploaded"
    PARSING = "parsing"
    INDEXING = "indexing"
    READY = "ready"
    FAILED = "failed"
    DELETED = "deleted"
    PURGED = "purged"


# 解析进行中：不允许重复触发 ingest，也不允许创建会话。
ACTIVE_INGEST_STATUSES = frozenset({BookStatus.PARSING, BookStatus.INDEXING})

# 允许发起「上传完成回执 / 重新获取上传链接」的状态。
# failed 也放进来：解析失败不代表文件完整，允许用户重传同一本书。
UPLOADABLE_STATUSES = frozenset(
    {
        BookStatus.DRAFT,
        BookStatus.UPLOADING,
        BookStatus.UPLOADED,
        BookStatus.FAILED,
    }
)

# 允许触发 ingest 的状态。
INGESTABLE_STATUSES = frozenset(
    {
        BookStatus.UPLOADED,
        BookStatus.READY,
        BookStatus.FAILED,
    }
)


class JobType(StrEnum):
    INGEST = "ingest"
    REINGEST = "reingest"
    PURGE = "purge"


class JobStage(StrEnum):
    """解析阶段，顺序即推进顺序。"""

    PARSE = "parse"
    SLICE = "slice"
    EMBED = "embed"
    INDEX = "index"
    DONE = "done"


JOB_STAGE_ORDER: dict[str, int] = {
    JobStage.PARSE: 0,
    JobStage.SLICE: 1,
    JobStage.EMBED: 2,
    JobStage.INDEX: 3,
    JobStage.DONE: 4,
}


class IngestMode(StrEnum):
    RESUME = "resume"
    FULL = "full"
