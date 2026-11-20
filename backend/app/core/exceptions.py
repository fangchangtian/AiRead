from typing import Any


class ApplicationError(Exception):
    """应用层异常基类。

    service 抛出、API 层统一转成响应包络。`message` 支持实例级覆盖，
    便于同一错误码下返回更具体的用户提示。
    """

    status_code: int = 500
    code: str = "APPLICATION_ERROR"
    message: str = "服务器内部错误"

    def __init__(
        self,
        message: str | None = None,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        if message is not None:
            self.message = message
        self.details = details
        super().__init__(self.message)
