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


class Unauthorized(ApplicationError):
    """没有身份信息 / Token 失效 → 401（§5）。"""

    status_code = 401
    code = "UNAUTHORIZED"
    message = "未认证或登录已过期"


class DependencyUnavailable(ApplicationError):
    """必需的基础设施还没接上（如对象存储、队列）→ 503。

    这是“部署/装配问题”，不是用户输入问题，所以用 503 而不是 4xx，
    并给出明确的排查提示。
    """

    status_code = 503
    code = "DEPENDENCY_UNAVAILABLE"
    message = "依赖服务未就绪"
