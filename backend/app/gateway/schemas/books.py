from typing import Any

from fastapi import UploadFile
from pydantic import BaseModel, Field, Json


class DirectUploadRequest(BaseModel):
    """小文件直接上传请求（multipart/form-data）。"""

    file: UploadFile = Field(json_schema_extra={"format": "binary"})
    title: str | None = None
    author: str | None = None
    skill_config: Json[dict[str, Any]] | None = None
    metadata: Json[dict[str, Any]] | None = None
