"""认证占位：从请求里解析当前用户。

接口文档 §2.1 的正式约定是：

    Authorization: Bearer {access_token}

但项目目前还没有用户 / Token 模块，所以这里先用一个**开发用**的请求头：

    X-User-Id: u_01HX...

等认证模块落地后，只需要把 `get_current_user_id` 的实现换成“解析 JWT →
取出 user_id”，所有 router 的签名都不用改。这就是依赖注入的价值。

安全提醒：千万不要把 X-User-Id 这种“信任客户端自报身份”的写法带到生产环境。
"""

from typing import Annotated

from fastapi import Header

from app.core.exceptions import Unauthorized


async def get_current_user_id(
    x_user_id: Annotated[str | None, Header(alias="X-User-Id")] = None,
) -> str:
    """返回当前请求的用户 ID；缺失则 401。"""
    user_id = (x_user_id or "").strip()
    if not user_id:
        raise Unauthorized(
            "缺少身份信息：认证模块上线前，请用请求头 X-User-Id 指定开发用户"
        )
    return user_id
