"""books 模块：书本上传、解析任务与书架。

入口：`from app.modules.books import BookService`
"""

from app.modules.books.service import BookService, CommandResult

__all__ = ["BookService", "CommandResult"]
