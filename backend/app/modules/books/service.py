"""books 业务服务（给初学者的详细讲解版）。

===========================================================================
一、先记住一句话：这个文件是“书本上传和解析”的总调度
===========================================================================

客户端想上传一本书，并不是把文件直接丢给这个服务就完事了。真实流程更像
去餐厅吃饭：

    客人（客户端）
       │  1. 我要上传一本书
       ▼
    前台经理（BookService，也就是本文件）
       │  2. 检查：文件多大？什么格式？书架满了吗？这本书是不是已经传过？
       │  3. 给客人一张“临时门禁卡”（预签名 URL）
       ▼
    客人自己把文件搬进仓库（对象存储，比如 OSS / S3 / MinIO）
       │  4. 搬完回来说：我放好了
       ▼
    经理去仓库核对（重新算文件大小和指纹 sha256）
       │  5. 核对通过，写一张“任务单”（book_jobs 表）
       │  6. 把任务单投进“后厨收件箱”（任务队列）
       ▼
    后厨（worker）慢慢解析：抽文字 → 切片 → 向量化 → 写索引
       │  7. 后厨不断在任务单上写进度
       ▼
    客人随时问：做到哪一步了？（轮询 job）

这样做的好处是：

- 上传失败和解析失败是两件事，客户端能分清“该重传文件”还是“该等解析”；
- 大文件不需要经过我们的接口服务器，节省带宽；
- 解析很慢，不会把 HTTP 请求卡住；
- 解析进度可以随时查询。

对应接口文档 §9.2：
- POST /v1/books（JSON：申请预签名直传）
- POST /v1/books/{id}/upload/complete（回执，服务端重算 sha256/size）
- POST /v1/books/{id}/upload-url（重新申请上传链接）
- GET  /v1/books/{id}/jobs/latest、GET /v1/jobs/{job_id}
- POST /v1/books（multipart：≤10MB 兜底，同步落盘但**不**同步解析）
- POST /v1/books/{id}/ingest（失败重试 / ready 重新切片）

===========================================================================
二、三个核心对象，先认识它们
===========================================================================

1. Book（书）= 数据库 books 表里的一行
   记录：书名、作者、文件名、大小、文件指纹、文件类型、存储位置、当前状态。
   它回答的是：“这本书现在能不能用？”

2. BookJob（任务单）= 数据库 book_jobs 表里的一行
   记录：这次解析是什么类型、做到哪个阶段、进度百分之几、失败原因、开始/结束时间。
   它回答的是：“这本书解析到哪了？为什么失败？重试过几次？”

3. UploadTicket（上传凭证）= 一个临时返回给客户端的“门禁卡”
   它不是数据库表，只是一段带签名的 URL。客户端拿着它直接上传到对象存储，
   我们的服务不碰文件内容，所以叫“预签名直传”。

书本状态机（status 字段）：

    draft ──► uploading ──► uploaded ──► parsing ──► indexing ──► ready
                 │              │           │           │
                 └──────────────┴───────────┴───────────┴──► failed
                                                              │
                                                        （重试）│
                                                              ▼
                                                           parsing

   任意状态 ──► deleted ──► purged（不可逆）

只要还没到 ready，就不允许创建会话（否则上下文是空的，模型只会胡说）。
本文件里的 require_ready() 就是做这个检查的。

===========================================================================
三、建议按这个顺序读文件
===========================================================================

    第 1 段：import（借工具）
    第 2 段：CommandResult / _FileDeclaration / _utc_now（三个小零件）
    第 3 段：BookService.__init__（把工具装进经理的口袋）
    第 4 段：写操作
             create_book               创建书目 + 申请上传链接
             create_book_from_upload   小文件直接上传（≤10MB 兜底）
             refresh_upload_url        上传链接过期了，换一张
             complete_upload           客户端说“传好了”，服务端核对
             start_ingest              开始解析 / 失败重试 / ready 后重解析
    第 5 段：查询
             get_book / require_ready / get_latest_job / get_job
    第 6 段：worker 回调
             begin_job / update_job_progress / finish_job / fail_job
    第 7 段：内部工具（事务、校验、存储路径等）

===========================================================================
四、Python 语法小课堂（本文件出现的“修饰符/写法”）
===========================================================================

这一节不是业务逻辑，而是帮你读懂代码的语法说明。已经会 Python 的读者
可以快速扫一眼，遇到不懂的再回来查。

---------------------------------------------------------------------------
1) from __future__ import annotations
---------------------------------------------------------------------------
写在文件最前面，作用是：类型注解先当成“文字”保存，不立刻计算。
这样即使某个类型名字后面才定义，或者类型写得很复杂，也不会报错。
你可以把它理解成“先把设计图收起来，等真正需要时再看”。

---------------------------------------------------------------------------
2) 类型注解：str、int、bytes、dict[str, Any]、str | None、Callable
---------------------------------------------------------------------------
Python 不会因为类型注解而强制检查，它主要写给“人”和编辑器看。

    user_id: str                 表示 user_id 应该是一个字符串
    size: int                    表示 size 应该是一个整数
    content: bytes               表示 content 是二进制内容（文件的原始字节）
    dict[str, Any]               表示“键是字符串、值是什么都行”的字典
    str | None                   表示“字符串，或者空值 None”，即可以不传
    Callable[[str], str]         表示“一个函数：吃一个字符串，吐一个字符串”
    -> CommandResult[...]        表示这个函数返回什么

本文件里大量出现 `xxx | None`，意思就是“这个参数可以不传 / 这个值可能没有”。

---------------------------------------------------------------------------
3) async def、await、async with
---------------------------------------------------------------------------
带 async 的函数叫“异步函数”。它遇到 await 时，会先把控制权让出去，
等网络或数据库操作完成后再回来继续，不会傻等。

    async def create_book(...):      定义一个异步函数
    await self._books.get(...)       等数据库查完
    async with self._transaction():  进入一个“异步上下文”

你可以把 await 理解成“我去泡茶，水开了再回来”，而不是站在饮水机前干等。

---------------------------------------------------------------------------
4) @dataclass(frozen=True, slots=True)
---------------------------------------------------------------------------
这是“装饰器”，写在类上面，用来给类自动加功能。

    @dataclass
    自动生成 __init__、__repr__、__eq__ 等方法，少写很多重复代码。

    frozen=True
    创建后不能修改，像一张开好的收据，防止中途被改。

    slots=True
    限制这个类只能有声明过的几个属性，省一点内存，也能防止手滑写错属性名。

本文件的 CommandResult 和 _FileDeclaration 都用了它。

---------------------------------------------------------------------------
5) Generic[T] 和 TypeVar
---------------------------------------------------------------------------
CommandResult 里装的数据可能是 CreateBookData，也可能是 DirectUploadData。
我们不想为每种数据都写一个结果类，于是用“类型变量” T 占个位：

    T = TypeVar("T")
    class CommandResult(Generic[T]):
        data: T

你可以把它理解成“一个贴了标签的盒子，标签上写 T，具体装什么由使用时决定”。

---------------------------------------------------------------------------
6) @asynccontextmanager
---------------------------------------------------------------------------
它把“一个异步函数”变成“可以用 async with 的上下文管理器”。

上下文管理器的好处是：无论中间成功还是报错，收尾代码一定会执行。
本文件用它统一处理数据库的“成功就提交，失败就撤销”：

    @asynccontextmanager
    async def _transaction(self):
        try:
            yield              # 把中间的业务代码放进来执行
            await commit()     # 一切顺利：提交
        except BaseException:
            await rollback()   # 出错：撤销
            raise              # 继续把错误抛出去

注意：yield 前面的代码是“进入时”，yield 后面的代码是“离开时”。

---------------------------------------------------------------------------
7) self 和以 _ 开头的方法
---------------------------------------------------------------------------
self 表示“当前这个对象自己”。调用 self._books 就是“用我自己口袋里的 books
仓库管理员”。

以单下划线开头的方法（如 _get_owned、_validate_declaration）是“内部工具”：
- 约定俗成，表示不希望外部直接调用；
- Python 不会真的阻止你调用，但这是一种礼貌和提示；
- 外部只需要用 create_book、complete_upload 这些公开方法。

以双下划线开头（本文件没用）才会触发名字改写，属于更强的“私有”。

---------------------------------------------------------------------------
8) 函数参数里的 *（星号）
---------------------------------------------------------------------------
例如：

    async def create_book(self, user_id, payload): ...
    async def create_book_from_upload(self, user_id, *, filename, content, ...): ...

星号后面的参数必须用“参数名=值”的方式传，不能按位置传。
这叫“关键字参数”，好处是调用时一眼能看出每个值是什么意思：

    await service.create_book_from_upload(
        user_id,
        filename="a.pdf",
        content=data,
    )

如果写成 create_book_from_upload(user_id, "a.pdf", data)，就会报错。
本文件在容易传错的参数上用了这个技巧。

---------------------------------------------------------------------------
9) raise、try、except、finally
---------------------------------------------------------------------------
raise 是“主动抛出错误”。本文件不返回 True/False 表示失败，而是抛出
带错误码的异常，让上层统一转成 HTTP 响应。

    raise BookNotFound()            书不存在 → 上层转成 404
    raise FileTooLarge("...")       文件太大 → 上层转成 413

try / except 是“尝试做，出错就接住”：

    try:
        await self._storage.put(...)     # 尝试上传
    except Exception:
        await self._delete_quietly(...)  # 出错就清理垃圾
        raise                            # 再把错误抛给上层

finally 是“不管成不成功，最后都执行”。本文件主要用 try/except 做
“失败后清理”，思路和 finally 一样：收尾动作不能漏。

---------------------------------------------------------------------------
10) logger = get_logger(__name__)
---------------------------------------------------------------------------
日志器。__name__ 是当前模块名。logger.info("book_created", book_id=...) 会
输出一条结构化日志：第一个参数是“事件名”，后面的 key=value 是附加字段，
方便以后排查“谁在什么时候创建了哪本书”。

---------------------------------------------------------------------------
11) re（正则表达式）
---------------------------------------------------------------------------
用来检查字符串格式。比如：

    _SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

意思是“从开头到结尾，正好 64 个 0-9 或 a-f 的字符”，用来判断 sha256 格式。

    re.sub(r"[^A-Za-z0-9._-]+", "_", user_id)

意思是“把不属于字母、数字、点、下划线、短横线的字符，统统换成下划线”，
用于生成安全的存储路径。

---------------------------------------------------------------------------
12) hashlib 和 sha256
---------------------------------------------------------------------------
sha256 是文件的“指纹”：同样的内容算出同样的值，内容变一点，值就完全不同。
本文件用它做两件事：
- 判断这本书以前是不是传过（秒传）；
- 上传完成后核对客户端传的文件和服务端收到的文件是不是同一份。

    hashlib.sha256(data).hexdigest()

把二进制内容算成一串 64 位的十六进制字符串。

---------------------------------------------------------------------------
13) Path
---------------------------------------------------------------------------
pathlib.Path 用来处理文件名和路径。例如：

    Path("zhuangzi.pdf").stem      → "zhuangzi"（去掉扩展名）
    Path("zhuangzi.pdf").suffix    → ".pdf"

本文件用它从文件名推默认书名、取扩展名。

---------------------------------------------------------------------------
14) datetime、UTC、timedelta
---------------------------------------------------------------------------
UTC 是世界统一时间，避免不同时区吵架。
timedelta 表示“一段时间”，例如 15 分钟：

    timedelta(seconds=15 * 60)

本文件用它计算上传链接什么时候过期。

---------------------------------------------------------------------------
15) @classmethod 和 from_entity（在 schemas.py 里定义，本文件会调用）
---------------------------------------------------------------------------
本文件经常出现：

    BookSchema.from_entity(created)

BookSchema 是 schemas.py 里的 Book 类，from_entity 上面有 @classmethod。

普通方法第一个参数是 self（具体对象），classmethod 第一个参数是 cls（类本身）。
它适合写“从另一种数据创建本类对象”的转换函数：

    @classmethod
    def from_entity(cls, book):
        return cls(id=book.id, title=book.title, ...)

这里的意思就是：把数据库里的 Book 对象，转换成给客户端看的 Book DTO。
调用时用“类名.方法名”，不需要先创建对象。

---------------------------------------------------------------------------
16) f-string、//、or 的小细节
---------------------------------------------------------------------------
f-string 是“把变量塞进字符串”的写法：

    f"文件不能超过 {limit_mb}MB"

花括号里的 limit_mb 会被替换成实际数字。

`//` 是“整除”，只保留整数部分：

    10 // 3   → 3

本文件用它把字节数换算成 MB：`MAX_FILE_SIZE // (1024 * 1024)`。

`or` 表示“前面是空值/假值，就用后面的”：

    target.method or "PUT"

如果对象存储没返回 method，就用默认的 "PUT"。

但 `or` 和 `is not None` 不一样：
- `or` 会把空字符串 ""、0、False 都当成“没有”；
- `is not None` 只判断“是不是真的没有”。
所以本文件在 book_id、repository 这些地方特意用 `is not None`，
避免空字符串或假值被悄悄替换掉。

===========================================================================
五、几个初学者最容易问的问题
===========================================================================

Q1：为什么不直接用一个 POST 把文件传上来？
A：大文件会超时、占带宽、还没法断点续传；而且“上传失败”和“解析失败”
   混在一起，客户端不知道该重传还是该等。所以拆成“先拿链接、自己上传、
   再回执、再异步解析”。

Q2：service 和 repository 有什么区别？
A：repository 像仓库管理员，只负责“查/增/改/删数据库”；
   service 像经理，负责“先检查什么、再做什么、失败了怎么办”。
   经理不直接写 SQL，仓库管理员也不决定业务规则。

Q3：为什么对象存储和队列不直接 import 云厂商 SDK？
A：为了让业务代码不绑死在某一家云上。本文件只认“端口”（Protocol），
   谁能提供上传、删除、投递任务的能力，谁就可以插进来。测试时用假的
   内存实现，上线时换成真的 OSS/队列即可。

Q4：为什么很多方法最后要 commit？
A：数据库的修改默认只在“事务”里生效。commit 是“确认保存”，rollback 是
   “全部撤销”。本文件用 _transaction() 统一保证：成功才保存，失败就撤销。

Q5：为什么要有行锁（get_for_update）？
A：两个人同时点“完成上传”，可能各自创建一条解析任务。行锁相当于在那一行
   上贴一张“正在处理，请排队”的纸条，同一时间只让一个人改。

Q6：`_` 开头的方法能被外面调用吗？
A：能，但约定上不要。它表示“内部实现细节”，以后可能改名字或改参数。

===========================================================================
六、快速术语表（看不懂时回来查）
===========================================================================

- 事务：一组数据库操作，要么全部成功，要么全部撤销。像转账。
- commit：确认保存。
- rollback：撤销这次事务里的所有修改。
- 行锁：锁住数据库里的某一行，别人要改就得等。
- 幂等：同一个请求重复做，结果一样。像反复按电梯按钮。
- 秒传：文件指纹已经存在，直接复用，不用再上传。
- 指纹（sha256）：文件内容的“身份证号”。
- MIME：文件类型标签，如 application/pdf、text/plain。
- JSONB：PostgreSQL 里可以存 JSON 的字段类型。
- ORM：用 Python 对象操作数据库表，不用手写 SQL。
- repository：仓库管理员，只做数据存取。
- service：业务经理，负责流程和规则。
- worker：后台真正干活的进程。
- 队列：任务收件箱，worker 从里面取任务。
- 对象存储：云端大仓库，放原始文件（OSS / S3 / MinIO）。
- 预签名 URL：带临时签名的上传地址，像一次性门禁卡。
- 配额：数量上限，本书架默认 200 本。
- ULID：一种按时间递增的 ID，适合做数据库主键。
- DTO：数据传输对象，只负责“长什么样”，不负责业务规则。
- 端口（Protocol）：插座标准。业务代码只认标准，不认具体品牌。
- 轮询：客户端每隔几秒来问一次“好了吗”。
- 长轮询：客户端问一次，服务端最多等 20 秒再回答，减少请求次数。

===========================================================================
七、最后提醒
===========================================================================

- 本文件负责“事务边界”：它自己 commit / rollback。路由层不要再套一层事务，
  否则会变成“事务里再开事务”，容易出错。
- 本文件不直接依赖任何云厂商 SDK；对象存储和队列由 ports.py 定义接口，
  infra 层注入具体实现。
- 测试时可以把 repository、storage、queue 换成内存假实现，所以本文件可以
  在没有数据库、没有云服务的机器上跑单元测试。
"""

# ===========================================================================
# 1. 借工具
# ===========================================================================
# 下面这些 import 不是业务逻辑，只是把“工具箱”搬进来。
# 读代码时不用背它们，知道大概干什么就行。

# 让类型注解“先存文字、后计算”，具体见上方语法小课堂第 1 条。
from __future__ import annotations

import asyncio

# ---- Python 标准库：语言自带的工具 ----
import hashlib          # 算 sha256 文件指纹
import re               # 正则表达式，检查/替换字符串
from base64 import urlsafe_b64encode
from collections.abc import AsyncIterator, Callable, Sequence
                        # AsyncIterator：异步迭代器，给 @asynccontextmanager 用
                        # Callable：表示“一个函数”
from contextlib import asynccontextmanager
                        # 把异步函数变成 async with 可用的上下文管理器
from dataclasses import dataclass
                        # 自动生成 __init__ / __repr__ 等方法的装饰器
from datetime import UTC, datetime, timedelta
                        # UTC：统一时间；datetime：时间点；timedelta：一段时间
from pathlib import Path
                        # 处理文件名、扩展名
from typing import Any, Generic, TypeVar
                        # Any：任意类型；Generic/TypeVar：让类可以装不同类型的数据

# ---- 第三方库：项目安装的包 ----
from sqlalchemy.ext.asyncio import AsyncSession
                        # AsyncSession：一次数据库会话，可以理解为“数据库连接的工作台”
from structlog import get_logger
                        # 结构化日志，输出带字段的日志

# ---- 本项目其他模块 ----
from app.core.ids import new_prefixed_id
                        # 生成 job_xxx 这种带前缀的 ID
from app.modules.books import constants
# 枚举和状态集合：把“draft / parsing / ready”这类字符串集中管理，
# 避免代码里到处散落魔法字符串。
# 枚举可以理解成“给一组固定值起名字”，比如颜色只能是红/绿/蓝，
# 写成枚举后，编辑器会提示你有哪些可选值，也不容易拼错。
from app.modules.books.enums import (
    ACTIVE_INGEST_STATUSES,     # 正在解析的状态集合：parsing / indexing
    INGESTABLE_STATUSES,        # 允许触发解析的状态：uploaded / ready / failed
    UPLOADABLE_STATUSES,        # 允许上传/回执的状态：draft / uploading / uploaded / failed
    BookStatus,                 # 书本状态枚举
    IngestMode,                 # 解析模式：resume（续跑）/ full（全量重建）
    JobStage,                   # 解析阶段：parse / slice / embed / index / done
    JobType,                    # 任务类型：ingest / reingest / purge
    JOB_STAGE_ORDER,            # 阶段先后顺序，用来禁止进度回退
)

# 业务异常：每个异常都带 HTTP 状态码和错误码，路由层可以统一转成响应。
from app.modules.books.exceptions import (
    BookIdTaken,
    BookIngestInProgress,
    BookNotFound,
    BookNotReady,
    BookPurged,
    BookQuotaExceeded,
    BookUploadRequired,
    FileTooLarge,
    IngestEnqueueFailed,
    InvalidArgument,
    InvalidFileType,
    InvalidState,
    JobNotFound,
    ParsedTextNotFound,
    UploadIntegrityFailed,
)

from app.infra.storage.local_text import write_text_atomically
# ORM 模型：一个 Python 类对应数据库里的一张表。
# Book 对应 books 表，BookJob 对应 book_jobs 表。
from app.modules.books.models import Book, BookJob

# 端口（Protocol）：只声明“需要什么能力”，不关心具体是哪家云。
# ObjectStorage 负责存文件，IngestQueue 负责把任务投递给后台 worker。
from app.modules.books.ports import (
    IngestQueue,
    ObjectInfo,      # 对象存储里文件的真实大小和 sha256
    ObjectStorage,
    UploadTarget,    # 预签名上传地址
)

# 仓库管理员：只负责数据库的增删改查，不负责业务规则。
from app.modules.books.repository import (
    BookChunkRepository,
    BookJobRepository,
    BookParsedTextRepository,
    BookRepository,
)
from ai_read_harness.rag.chunking.models import Chunk

# DTO（数据传输对象）：只负责“返回给客户端长什么样”。
# 注意：这里的 Book 和 models.Book 同名，所以 models 的 Book 在上面，
# 这里的 Book 下面用 as BookSchema 起个别名，避免打架。
from app.modules.books.schemas import (
    Book as BookSchema,
    BookDocumentPage,
    BookPage,
    BookStatusView,
    CreateBookBody,
    CreateBookData,
    CreateBookRequest,
    DirectUploadData,
    DocumentChunk,
    IngestData,
    IngestRequest,
    Job,
    JobData,
    RefreshUploadData,
    UploadCompleteData,
    UploadCompleteRequest,
    UploadTicket,
    document_revision,
)

# __name__ 是当前模块的名字（例如 app.modules.books.service）。
# 日志里带上模块名，排查问题时能知道是哪一层打印的。
logger = get_logger(__name__)

# T 是一个“类型占位符”。CommandResult 可以装 CreateBookData，也可以装
# DirectUploadData，具体装什么由使用时决定。详见上方语法小课堂第 5 条。
T = TypeVar("T")

# 三条正则表达式：提前把“格式规则”编译好，后面反复使用。
# 正则不用怕，这里只做三件事：
# 1) sha256：必须是 64 个 0-9 / a-f 的字符；
# 2) book_id：兼容旧 ID 和带用户前缀的编号；
# 3) error code：大写字母开头，后面允许大写字母、数字、下划线，总长 1~64。
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_BOOK_ID_RE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}|"
    r"(?:[A-Za-z0-9_.-]{1,64}|~[A-Za-z0-9_-]{1,342})_[0-9]{3,19}"
)
_ERROR_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")


@dataclass(frozen=True, slots=True)
class CommandResult(Generic[T]):
    """写操作的结果：数据 + 建议的 HTTP 状态码。

    为什么写操作不直接返回数据，而要包一层？
    因为“创建书目”可能返回 201（新建）或 200（命中已有），
    “上传完成”返回 202（已接受，后台处理中）。
    把状态码一起返回，路由层就不需要再猜。

    @dataclass      自动生成 __init__ / __repr__ / __eq__
    frozen=True     创建后不能修改（结果就是结果，不应该被改）
    slots=True      只能有 data / status_code 两个属性，省内存、防写错
    Generic[T]      盒子里的 data 可以是不同类型
    """

    data: T
    status_code: int


@dataclass(frozen=True, slots=True)
class JobContext:
    """worker 处理一个任务所需的只读上下文。

    为什么单独一个类？
    队列消息里只有 `job_id`，worker 需要拿它反查“原文件在哪、怎么解析、
    是续跑还是重建”。这些信息分散在 book_jobs 和 books 两张表里，
    让 worker 自己查库会把表结构耦合进 worker；统一由 service 提供。

    字段说明：
    - job_id / book_id：任务与书本主键；
    - user_id：日志与后续配额统计用；
    - job_type：ingest / reingest / purge，worker 用来分流；
    - mode：resume / full，决定是否清空旧切片；
    - storage_path：对象存储里的 key，worker 用它读原文件；
    - file_name / file_mime：交给解析器判断格式。
    """

    job_id: str
    book_id: str
    user_id: str
    job_type: str
    mode: str
    storage_path: str
    file_name: str
    file_mime: str
    skill_config: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class _FileDeclaration:
    """内部使用的“文件声明”。

    客户端在创建书目时会说：
    “我要传一个叫 zhuangzi.pdf 的文件，大小 12MB，sha256 是 xxx，类型是 PDF。”
    但这只是客户端的说法，不能直接信。

    这个类装的是“经过清洗和校验之后的文件信息”：
    - name：去掉路径、控制字符后的安全文件名；
    - size：确认是正整数，且不超过 100MB；
    - sha256：统一转成小写，且确认是 64 位十六进制；
    - mime：统一转成小写，且确认在允许的类型里。

    前面的下划线表示“内部小工具”，不对外暴露。
    """

    name: str
    size: int
    sha256: str
    mime: str


def _utc_now() -> datetime:
    """返回当前的 UTC 时间。

    为什么不用 datetime.now()？
    因为不同机器、不同时区的时间可能不一样。统一用 UTC，数据库里存的时间
    就不会因为服务器搬家而错乱。展示给用户时，路由层再转成 +08:00。
    """
    return datetime.now(UTC)


class BookService:
    """书籍业务服务：上传、解析任务、状态推进。

    它是“经理”，不是“仓库管理员”：
    - 仓库管理员（BookRepository / BookJobRepository）只负责读写数据库；
    - 经理（本类）负责判断“先做什么、后做什么、什么情况下拒绝”；
    - 真正搬文件的是对象存储（ObjectStorage）；
    - 真正解析的是后台 worker，本类只负责把任务投递到队列（IngestQueue）。

    一个重要约定：
    本类自己负责数据库事务的 commit / rollback。调用方（路由层）不要再写
    `async with session.begin()`，否则会变成“事务里再开事务”，容易出问题。
    """

    def __init__(
        self,
        session: AsyncSession,
        *,
        storage: ObjectStorage,
        queue: IngestQueue,
        books: BookRepository | None = None,
        jobs: BookJobRepository | None = None,
        chunks: BookChunkRepository | None = None,
        now: Callable[[], datetime] = _utc_now,
        new_id: Callable[[str], str] = new_prefixed_id,
    ) -> None:
        """把“经理”需要用的工具装进口袋。

        参数逐个解释：

        session：数据库会话。可以理解成“一张工作台”，所有数据库操作都在这上面做。
        storage：对象存储接口。负责生成上传链接、检查文件、删除文件。
        queue：任务队列接口。负责把解析任务投递给后台 worker。

        下面几个参数有默认值，所以正常使用时不用传：

        books / jobs：
            仓库管理员。默认用 session 创建；测试时可以传入内存假实现。
            为什么允许外面传进来？因为单元测试不想真的连数据库。

        now：
            一个“返回当前时间”的函数。默认是 _utc_now。
            测试时可以固定时间，这样结果可重复，不会因为运行时间不同而变。

        new_id：
            生成任务 ID 的函数，默认是 new_prefixed_id。
            测试时可以传顺序号，方便断言。

        星号 `*` 的作用：
        它后面的参数必须写成 `参数名=值`，不能按位置传。
        这样调用时一眼就能看出每个参数是什么意思，不容易传错。
        """
        # self.xxx 表示“把工具存到当前对象身上”，后面每个方法都能用。
        # 前面的下划线表示“这是内部工具，不鼓励外部直接访问”。
        self._session = session
        self._chunks = chunks if chunks is not None else BookChunkRepository(session)
        self._parsed_texts = BookParsedTextRepository(session)
        self._storage = storage
        self._queue = queue

        # 如果外面没有传仓库管理员，就自己用 session 创建一个。
        # 注意这里用 `is not None` 而不是 `or`：
        # 万一某个假实现被判断成“假值”，用 `or` 会被悄悄替换掉。
        self._books = books if books is not None else BookRepository(session)
        self._jobs = jobs if jobs is not None else BookJobRepository(session)

        # 把“时间函数”和“ID 函数”也存起来，方便测试时替换。
        self._now = now
        self._new_id = new_id

    # ------------------------------------------------------------------ #
    # 写操作
    # ------------------------------------------------------------------ #

    async def create_book(
        self,
        user_id: str,
        payload: CreateBookBody,
    ) -> CommandResult[CreateBookData]:
        """创建书目，并给客户端一张预签名上传链接。

        什么时候调用？
        客户端第一次上传一本书时调用（POST /v1/books，JSON 格式）。

        三种结果：
        1. 新书：数据库里插入一条 draft 记录，返回 201 + upload 链接。
        2. 秒传：同一个人以前传过一模一样的文件（sha256 相同），并且那本书
           已经 ready，就直接复用，返回 200 + reused=true + upload=null。
        3. 幂等重试：客户端自己指定了 book_id，且这个 id 已经存在、内容也
           一模一样，就返回 200，不再重复创建。

        如果 book_id 被占用，但内容不一样，就报 409 BOOK_ID_TAKEN。

        具体步骤：
        1. 检查 user_id 是否为空；
        2. 清洗并校验文件声明（文件名 / 大小 / sha256 / 类型）；
        3. 决定书名（没传就用文件名去扩展名）；
        4. 如果直接调用方指定了 book_id，先查找对应记录；
        5. 处理指定 ID 的幂等重试；
        6. 查同用户下有没有相同 sha256 的 ready 书，有就秒传；
        7. 检查书架配额（默认 200 本），需要时分配书籍编号；
        8. 生成对象存储路径，申请预签名上传链接；
        9. 数据库插入 draft 记录；
        10. 返回结果。
        """
        # 第 1 步：user_id 不能是空字符串，顺便去掉首尾空格。
        user_id = self._require_user(user_id)

        # 第 2 步：把客户端说的“文件信息”清洗成内部可信对象。
        # 注意：这里只校验“声明”，还没有真的收到文件。
        declaration = self._validate_declaration(payload.file)

        # 第 3 步：书名、作者、两个 JSON 字段的校验。
        title = self._resolve_title(payload.title, declaration.name)
        author = self._validate_author(payload.author)
        self._validate_mapping(payload.skill_config, "skill_config")
        self._validate_mapping(payload.metadata, "metadata")

        # 兼容直接调用 service 并指定 ID 的幂等重试。
        book_id = payload.book_id if isinstance(payload, CreateBookRequest) else None
        if book_id is not None:
            self._validate_book_id(book_id)
            existing = await self._books.get(book_id)
            if existing is not None:
                # 用事务包起来，是因为 _reuse_book_id 可能会补写 storage_path。
                async with self._transaction():
                    return await self._reuse_book_id(
                        existing=existing,
                        user_id=user_id,
                        declaration=declaration,
                    )

        # 第 6 步：秒传。
        # sha256 是文件指纹：同一个人、同样的指纹，说明文件内容一模一样。
        # 只有那本书已经 ready 才复用，因为没 ready 的书上下文还不完整。
        # 秒传放在配额检查之前：复用旧书不会新增书架条目，不应该被“书架满了”挡住。
        duplicate = await self._books.find_by_sha256(user_id, declaration.sha256)
        if duplicate is not None:
            logger.info(
                "book_reused_by_sha256",
                user_id=user_id,
                book_id=duplicate.id,
                sha256=declaration.sha256,
            )
            return CommandResult(
                data=CreateBookData(
                    book=BookSchema.from_entity(duplicate),
                    upload=None,
                    reused=True,
                ),
                status_code=200,
            )

        # 第 7 步：检查书架数量。默认每个用户最多 200 本。
        await self._ensure_quota(user_id)
        if book_id is None:
            book_id = await self._allocate_book_id(user_id)

        # 第 8 步：生成对象存储里的“文件路径”（key）。
        # 这个 key 不是本地路径，而是云仓库里的路径，例如：
        # books/user_1/book_xxx/<sha256>-zhuangzi.pdf
        key = self._storage_key(
            user_id=user_id,
            book_id=book_id,
            sha256=declaration.sha256,
            filename=declaration.name,
        )

        # 申请一张预签名上传链接。
        # 客户端拿到 URL 后，直接 PUT 到对象存储；文件不经过我们的服务器。
        ticket = await self._presign_upload(
            key=key,
            content_type=declaration.mime,
        )

        # 第 9 步：准备一条数据库记录，但先不保存。
        # 这里创建的 Book 是 ORM 对象，赋值就相当于给表的每一列填值。
        book = Book(
            id=book_id,
            user_id=user_id,
            title=title,
            author=author,
            file_name=declaration.name,
            file_size=declaration.size,
            file_sha256=declaration.sha256,
            file_mime=declaration.mime,
            storage_path=key,
            status=BookStatus.DRAFT.value,
            ingest_error=None,
            skill_config=payload.skill_config,
            extra=payload.metadata,
        )

        # 进入数据库事务：
        # - 里面的代码全部成功 → 自动 commit（保存）
        # - 里面任何一步报错 → 自动 rollback（撤销）
        # 这样不会出现“书建了一半”的脏数据。
        async with self._transaction():
            # create_if_absent 是“插入，但如果 id 已存在就什么都不做”。
            # 返回新书表示创建成功；返回 None 表示 id 已经被别人抢先创建。
            created = await self._books.create_if_absent(book)
            if created is None:
                # 指定同一个 ID 的并发创建请求按已有书本处理。
                existing = await self._books.get(book_id)
                if existing is None:
                    raise InvalidState("创建书本冲突，请重试")
                return await self._reuse_book_id(
                    existing=existing,
                    user_id=user_id,
                    declaration=declaration,
                )

        # 记录一条结构化日志：谁、什么时候、创建了哪本书、多大、什么类型。
        logger.info(
            "book_created",
            user_id=user_id,
            book_id=created.id,
            size=declaration.size,
            mime=declaration.mime,
        )

        # 把数据库对象转成“给客户端看的形状”（DTO），再包上状态码 201。
        # 为什么要转？数据库对象字段很多，客户端只需要一部分；
        # 而且 DTO 可以控制哪些字段能暴露出去，避免泄露内部信息。
        return CommandResult(
            data=CreateBookData(
                book=BookSchema.from_entity(created),
                upload=ticket,
                reused=False,
            ),
            status_code=201,
        )

    async def create_book_from_upload(
        self,
        user_id: str,
        *,
        filename: str,
        content: bytes,
        content_type: str | None = None,
        book_id: str | None = None,
        title: str | None = None,
        author: str | None = None,
        skill_config: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> CommandResult[DirectUploadData]:
        """小文件直接上传（multipart 兜底，最大 10MB）。

        multipart 是浏览器表单上传文件的一种格式，可以理解成
        “把文件放进表单里，和别的字段一起提交”。

        什么时候用？
        客户端不方便走“预签名直传”时，可以把小文件直接放在表单里发给服务端。
        这只是兜底方案：大文件请走 create_book() 拿上传链接。

        这个方法只做三件事：
        1. 把文件存进对象存储；
        2. 在数据库里建一条 status=uploaded 的记录；
        3. 立刻返回。

        它**不会**同步解析。因为解析可能要几十秒甚至几分钟，HTTP 请求等不起。
        客户端拿到结果后，还要再调 start_ingest() 才开始解析。

        参数里的 content 是 bytes（二进制内容），不是字符串。
        文件内容在 Python 里就是一堆字节，所以用 bytes 表示。
        """
        # user_id 仍然要先校验，防止空用户写入数据。
        user_id = self._require_user(user_id)

        # content 必须是 bytes 或 bytearray。
        # bytearray 是“可修改的字节数组”，这里统一转成不可变的 bytes。
        if not isinstance(content, (bytes, bytearray)):
            raise InvalidArgument("content 必须是 bytes")
        data = bytes(content)

        # 空文件没有意义，直接拒绝。
        if not data:
            raise InvalidArgument("文件内容为空")

        # 小文件兜底只允许 10MB；超过就提示走预签名直传。
        if len(data) > constants.MAX_DIRECT_UPLOAD_SIZE:
            limit_mb = constants.MAX_DIRECT_UPLOAD_SIZE // (1024 * 1024)
            raise FileTooLarge(
                f"直接上传仅支持 ≤ {limit_mb}MB，大文件请使用预签名直传"
            )

        # 清洗文件名、确定 MIME 类型、算文件指纹。
        # 这里没有“客户端声明”，所以 sha256 是服务端自己算出来的，更可信。
        name = self._clean_file_name(filename)
        mime = self._normalize_mime(content_type, name)
        sha256 = hashlib.sha256(data).hexdigest()

        # 书名、作者、JSON 字段的校验，和 create_book 一样。
        resolved_title = self._resolve_title(title, name)
        resolved_author = self._validate_author(author)
        self._validate_mapping(skill_config, "skill_config")
        self._validate_mapping(metadata, "metadata")

        # 兼容直接调用 service 时指定 book_id 的情况。
        # 注意：这里只检查“能不能复用”，真正的复用动作在文件上传之后。
        existing_for_id: Book | None = None
        if book_id is not None:
            self._validate_book_id(book_id)
            existing_for_id = await self._books.get(book_id)
            if existing_for_id is not None:
                self._assert_direct_reusable(
                    existing=existing_for_id,
                    user_id=user_id,
                    sha256=sha256,
                    size=len(data),
                )

        # 秒传：同一个人以前传过一模一样的内容，直接复用，不用再存一遍。
        duplicate = await self._books.find_by_sha256(user_id, sha256)
        if duplicate is not None:
            logger.info(
                "book_reused_by_sha256",
                user_id=user_id,
                book_id=duplicate.id,
                sha256=sha256,
            )
            return CommandResult(
                data=DirectUploadData(
                    book=BookSchema.from_entity(duplicate),
                    reused=True,
                ),
                status_code=200,
            )

        # 复用已存在的 book_id 不新增书架条目，不应被配额挡住。
        if existing_for_id is None:
            await self._ensure_quota(user_id)

        target_id = book_id if book_id is not None else await self._allocate_book_id(user_id)

        # 生成对象存储路径，并真正把文件存进对象存储。
        # 注意：这一步在数据库事务之外。因为上传可能慢，不应该一直占着数据库。
        key = self._storage_key(
            user_id=user_id,
            book_id=target_id,
            sha256=sha256,
            filename=name,
        )
        await self._storage.put(key=key, data=data, content_type=mime)

        # 准备数据库记录。注意状态是 uploaded，不是 parsing：
        # 文件已经存好，但还没开始解析，等客户端调 start_ingest()。
        book = Book(
            id=target_id,
            user_id=user_id,
            title=resolved_title,
            author=resolved_author,
            file_name=name,
            file_size=len(data),
            file_sha256=sha256,
            file_mime=mime,
            storage_path=key,
            status=BookStatus.UPLOADED.value,
            ingest_error=None,
            skill_config=skill_config,
            extra=metadata,
        )

        # 先文件、后数据库。万一数据库写入失败，要回头把刚存的文件删掉，
        # 否则对象存储里会留下一个没人引用的“孤儿文件”。
        # 这种“失败后做补偿”的写法，在跨系统操作里很常见。
        try:
            async with self._transaction():
                created = await self._books.create_if_absent(book)
        except Exception:
            await self._delete_quietly(key)
            raise

        # 数据库插入成功：返回 201，表示新建了一本书。
        if created is not None:
            logger.info(
                "book_uploaded_direct",
                user_id=user_id,
                book_id=created.id,
                size=len(data),
                mime=mime,
            )
            return CommandResult(
                data=DirectUploadData(
                    book=BookSchema.from_entity(created),
                    reused=False,
                ),
                status_code=201,
            )

        # 走到这里说明：插入时发现 book_id 已经被别人抢先创建了。
        # 并发场景下不能直接覆盖，要先看内容是否一致：
        # - 内容一致：复用已有的书，清理/忽略这次多传的文件；
        # - 内容不一致：删掉刚上传的文件，报 409 冲突。
        existing = await self._books.get(target_id)
        if existing is None:
            await self._delete_quietly(key)
            raise InvalidState("创建书本冲突，请重试")
        if (
            existing.user_id != user_id
            or existing.file_sha256 != sha256
            or existing.file_size != len(data)
        ):
            await self._delete_quietly(key)
            raise BookIdTaken()

        return await self._reuse_direct_content(existing=existing, key=key)

    async def refresh_upload_url(
        self,
        user_id: str,
        book_id: str,
    ) -> CommandResult[RefreshUploadData]:
        """预签名上传链接过期后，换一张新的。

        为什么需要这个方法？
        上传链接默认 15 分钟过期。客户端如果网络慢、传了一半、或者用户
        把页面放了一晚上，链接就会失效。这时不能重新建一本书，只需要
        重新申请一张链接，继续往同一个位置传。

        哪些状态可以换链接？
        - draft / uploading / uploaded / failed：可以；
        - parsing / indexing：正在解析，不要捣乱；
        - ready：已经好了，要重解析请调 start_ingest；
        - deleted：书已删除，返回 404。

        注意：换链接不会改变文件声明（大小、sha256、类型都不变）。
        如果用户想换一个文件，应该重新创建一本书。
        """
        user_id = self._require_user(user_id)

        # _get_owned 会同时检查：书存在、属于当前用户、没有被物理删除。
        book = await self._get_owned(book_id, user_id)
        if book.status == BookStatus.DELETED:
            raise BookNotFound("书本已删除")

        # 状态检查：不同状态给出不同错误，客户端才知道下一步该做什么。
        if book.status in ACTIVE_INGEST_STATUSES:
            raise BookIngestInProgress()
        if book.status == BookStatus.READY:
            raise InvalidState("书本已就绪，如需重新解析请调用 ingest")
        if book.status not in UPLOADABLE_STATUSES:
            raise InvalidState("当前状态不允许重新申请上传链接")

        # 正常情况下创建书目时已经算好 storage_path。
        # 这里做个兜底：万一旧数据没有，就现场算一个。
        key = book.storage_path
        if not key:
            key = self._storage_key(
                user_id=user_id,
                book_id=book.id,
                sha256=book.file_sha256,
                filename=book.file_name,
            )

        # 重新申请链接（同一个 key，同一个文件类型）。
        ticket = await self._presign_upload(
            key=key,
            content_type=book.file_mime,
        )

        # 如果刚才补算了 storage_path，要写回数据库；
        # 如果本来就有，就不需要再写。
        if not book.storage_path:
            async with self._transaction():
                book.storage_path = key
        return CommandResult(
            data=RefreshUploadData(
                book=BookSchema.from_entity(book),
                upload=ticket,
            ),
            status_code=200,
        )

    async def complete_upload(
        self,
        user_id: str,
        book_id: str,
        payload: UploadCompleteRequest,
    ) -> CommandResult[UploadCompleteData]:
        """客户端说“我传完了”，服务端进行核对。

        为什么不能直接相信客户端？
        客户端可能会传错文件、传了一半、或者声明的 sha256 是旧文件的。
        所以这里要重新去对象存储把文件读一遍，重新算大小和 sha256，和创建
        书目时的声明比对。只有一致才允许进入解析。

        这个方法分两个阶段：

        阶段一：读数据库 + 校验声明，然后结束事务。
        为什么先结束？因为接下来要读大文件、算 hash，可能花几秒到几十秒。
        如果一直占着数据库事务，会浪费连接和锁。

        阶段二：重新加行锁，再确认一次状态没变，然后：
        - 把 book 状态改成 parsing；
        - 创建一条 ingest job；
        - 提交事务。
        为什么要“再确认一次”？因为读文件期间，可能另一个请求已经完成了上传，
        或者用户把书删了。加行锁可以保证同一时间只有一个请求在推进状态。

        返回 202（Accepted，已接受）而不是 200，因为真正的解析还没完成，
        只是“任务已经收下了”。
        """
        # 先校验回执本身：sha256 格式、size 必须是正整数。
        user_id = self._require_user(user_id)
        receipt_sha = self._normalize_sha256(payload.sha256)
        if not isinstance(payload.size, int) or isinstance(payload.size, bool):
            raise InvalidArgument("size 必须是整数")
        if payload.size <= 0:
            raise InvalidArgument("size 必须大于 0")

        # 阶段一：只读校验并释放事务，避免重算大文件 hash 时占着连接/快照。
        # 这里会检查：
        # - 书存在且属于当前用户；
        # - 当前状态允许上传回执；
        # - 回执里的 sha256/size 和创建时声明的一致；
        # - storage_path 存在（知道去对象存储哪里找文件）。
        async with self._transaction():
            book = await self._get_owned(book_id, user_id)
            self._ensure_uploadable(book)
            self._check_receipt(book, receipt_sha, payload.size)
            key = book.storage_path
            if not key:
                raise UploadIntegrityFailed("上传目标未初始化")

        # 真正去对象存储检查：文件在不在？大小多少？sha256 是多少？
        # inspect() 由 infra 层实现，可能是下载文件流式计算 hash。
        info = await self._storage.inspect(key=key)
        if info is None:
            raise UploadIntegrityFailed("对象存储中未找到上传文件")
        self._verify_object(info, receipt_sha, payload.size)

        # 阶段二：行锁下重新校验状态，防止并发 complete 重复建 job。
        # get_for_update 会锁住这一行，别的请求想改同一本书必须排队。
        async with self._transaction():
            # 加行锁重新读取，拿到“最新版本”的书。
            locked = await self._books.get_for_update(book_id)
            if locked is None or locked.user_id != user_id:
                raise BookNotFound()

            # 再检查一次状态：可能在这几秒里，另一个请求已经把它推进到 parsing，
            # 或者用户已经删除了它。
            self._ensure_uploadable(locked)
            if (
                locked.file_sha256 != receipt_sha
                or locked.file_size != payload.size
            ):
                raise UploadIntegrityFailed("回执与创建时的文件声明不一致")

            # 如果已经有一个未完成的 job，说明解析还在进行，不能重复创建。
            if await self._jobs.get_active_for_book(book_id) is not None:
                raise BookIngestInProgress()

            # 创建任务单：类型 ingest（首次解析），模式 resume（续跑）。
            job = self._new_job(
                book_id=book_id,
                job_type=JobType.INGEST,
                mode=IngestMode.RESUME,
            )

            # 两件事必须在同一个事务里：
            # 1) 把书状态改成 parsing；
            # 2) 插入 job。
            # 如果只成功一半，就会出现“书在解析但没有任务单”或反过来的脏状态。
            await self._books.begin_ingest(book_id)
            created_job = await self._jobs.create(job)

        # 事务提交后再投递队列。
        # 顺序很重要：如果先投递再提交，worker 可能在数据库还没保存时就来取任务，
        # 结果查不到 job。先提交、后投递，worker 一定能查到。
        await self._enqueue_or_fail(created_job)

        logger.info(
            "book_upload_completed",
            user_id=user_id,
            book_id=book_id,
            job_id=created_job.id,
            size=payload.size,
        )

        # 注意：这里返回的 job 是“刚创建、还没开始跑”的状态，
        # stage=parse、progress=0、started_at=None。
        # 客户端要拿 job.id 去轮询进度。
        return CommandResult(
            data=UploadCompleteData(
                book=BookStatusView(
                    id=book_id,
                    status=BookStatus.PARSING.value,
                ),
                job=Job.from_entity(created_job),
            ),
            status_code=202,
        )

    async def start_ingest(
        self,
        user_id: str,
        book_id: str,
        payload: IngestRequest | None = None,
    ) -> CommandResult[IngestData]:
        """开始解析 / 失败后重试 / 已完成后重新解析。

        什么时候调用？
        1. 小文件直接上传（create_book_from_upload）之后，状态是 uploaded，
           需要调用这里才真正开始解析；
        2. 解析失败（failed）后，用户点“重新解析”；
        3. 已经 ready 的书，用户想换一种切片方式重新生成（reingest）。

        两种模式（mode）：
        - resume：从上次的进度继续（失败重试时常用）；
        - full：先把旧切片清空，再从头重建（ready 后重解析时常用）。
        注意：具体“清空旧切片”是 worker 根据 mode 做的，service 只负责把
        mode 记在任务单上。

        哪些状态不允许？
        - parsing / indexing：已经在解析了，返回 409；
        - draft / uploading：文件还没传完，返回 409 BOOK_UPLOAD_REQUIRED；
        - deleted / purged：书没了，返回 404 / 410。

        返回 202，因为任务只是“已接受”，还没跑完。
        """
        user_id = self._require_user(user_id)

        # payload 可以不传；不传时默认 mode=resume。
        # _coerce_mode 会把字符串 "resume"/"full" 转成枚举，并拒绝其它值。
        mode = self._coerce_mode(payload.mode if payload is not None else None)

        async with self._transaction():
            # 行锁：防止两个“重新解析”请求同时创建两条任务。
            book = await self._books.get_for_update(book_id)

            # 归属检查：不是自己的书，统一返回 404，避免泄露“这本书存在”。
            if book is None or book.user_id != user_id:
                raise BookNotFound()
            if book.status == BookStatus.PURGED:
                raise BookPurged()
            if book.status == BookStatus.DELETED:
                raise BookNotFound("书本已删除")

            # 状态检查：正在解析的，不允许重复触发。
            if book.status in ACTIVE_INGEST_STATUSES:
                raise BookIngestInProgress()
            if await self._jobs.get_active_for_book(book_id) is not None:
                raise BookIngestInProgress()

            # 只有 uploaded / ready / failed 三种状态可以触发解析。
            if book.status not in INGESTABLE_STATUSES:
                if book.status in {BookStatus.DRAFT, BookStatus.UPLOADING}:
                    raise BookUploadRequired()
                raise InvalidState("当前状态不允许触发解析")

            # 没有 storage_path 说明对象存储里没有文件，解析不了。
            if not book.storage_path:
                raise BookUploadRequired("文件尚未落对象存储")

            # 任务类型：
            # - 已经 ready 的书重新解析 → reingest（保留书，覆盖派生切片）
            # - 其它（首次解析 / 失败重试） → ingest
            job_type = (
                JobType.REINGEST
                if book.status == BookStatus.READY
                else JobType.INGEST
            )

            # 创建任务单，并把书状态推进到 parsing。
            # 和 complete_upload 一样，这两件事必须在同一个事务里。
            job = self._new_job(
                book_id=book_id,
                job_type=job_type,
                mode=mode,
            )
            await self._books.begin_ingest(book_id)
            created_job = await self._jobs.create(job)

        # 先提交事务，再把任务投递给 worker。
        await self._enqueue_or_fail(created_job)

        logger.info(
            "book_ingest_started",
            user_id=user_id,
            book_id=book_id,
            job_id=created_job.id,
            job_type=job_type.value,
            mode=mode.value,
        )
        return CommandResult(
            data=IngestData(
                book=BookStatusView(
                    id=book_id,
                    status=BookStatus.PARSING.value,
                ),
                job=Job.from_entity(created_job),
            ),
            status_code=202,
        )

    # ------------------------------------------------------------------ #
    # 查询
    # ------------------------------------------------------------------ #

    async def list_books(self, user_id: str, *, offset: int, limit: int) -> BookPage:
        rows = await self._books.list_page(
            self._require_user(user_id), offset=offset, limit=limit + 1, exclude_hidden=True,
        )
        return BookPage(
            items=[BookSchema.from_entity(book) for book in rows[:limit]],
            next_offset=offset + limit if len(rows) > limit else None,
        )

    async def read_document(
        self, user_id: str, book_id: str, *, start: int, limit: int
    ) -> BookDocumentPage:
        user_id = self._require_user(user_id)
        book = await self.require_ready(user_id, book_id)
        version = await self._books.get_ready_index_version(book.id, user_id)
        if version is None:
            raise BookNotReady()
        rows = await self._chunks.read_document_page(book.id, start=start, limit=limit + 1)
        if version != await self._books.get_ready_index_version(book.id, user_id):
            raise BookNotReady("原文索引正在更新，请重新打开")
        return BookDocumentPage(
            book_id=book.id,
            document_revision=document_revision(version),
            chunks=[DocumentChunk.model_validate(row, from_attributes=True) for row in rows[:limit]],
            next_start=rows[limit].ord if len(rows) > limit else None,
        )

    async def get_book(self, user_id: str, book_id: str) -> BookSchema:
        """查一本书的详情（GET /v1/books/{id}）。

        只返回属于当前用户的书；不是自己的，统一 404，避免别人探测
        “这个书 id 到底存不存在”。
        """
        user_id = self._require_user(user_id)
        book = await self._get_owned(book_id, user_id)

        # 已删除的书不展示（软删除后，普通查询看不到）。
        if book.status == BookStatus.DELETED:
            raise BookNotFound("书本已删除")

        # 数据库对象 → 给客户端看的 DTO。
        return BookSchema.from_entity(book)

    async def get_parsed_text(self, user_id: str, book_id: str) -> str:
        book = await self._get_owned(book_id, self._require_user(user_id))
        if book.status == BookStatus.DELETED:
            raise BookNotFound()
        parsed = await self._parsed_texts.get(book.id)
        if parsed is None:
            raise ParsedTextNotFound()
        return parsed.text

    async def require_ready(self, user_id: str, book_id: str) -> BookSchema:
        """创建 workspace / session 前的“门卫”。

        为什么需要它？
        书还没解析完时，上下文是空的。这时候如果放用户进去聊天，模型没有
        书本内容可参考，只会胡编。所以在创建会话之前，必须确认 status=ready。

        调用方（比如 workspace 服务）拿到这个异常后，直接返回 409，
        前端展示“正在解析，请稍候”。
        """
        user_id = self._require_user(user_id)
        book = await self._get_owned(book_id, user_id)

        if book.status == BookStatus.DELETED:
            raise BookNotFound("书本已删除")
        if book.status != BookStatus.READY:
            raise BookNotReady(
                f"书本当前状态为 {book.status}，请等待解析完成"
            )
        return BookSchema.from_entity(book)

    async def get_latest_job(self, user_id: str, book_id: str) -> JobData:
        """查这本书“最近一次”解析任务（GET /v1/books/{id}/jobs/latest）。

        为什么是“最近一次”？
        同一本书可能解析过很多次：首次、失败重试、ready 后重解析。
        前端只关心最新那次，所以按创建时间倒序取一条。

        返回里除了 job，还带 book_status，方便前端同时更新书本状态。
        """
        user_id = self._require_user(user_id)
        book = await self._get_owned(book_id, user_id)

        if book.status == BookStatus.DELETED:
            raise BookNotFound("书本已删除")

        job = await self._jobs.get_latest_for_book(book_id)
        if job is None:
            raise JobNotFound("该书还没有解析任务")

        return JobData(job=Job.from_entity(job), book_status=book.status)

    async def get_job(self, user_id: str, job_id: str) -> JobData:
        """按 job_id 查任务（GET /v1/jobs/{id}）。

        job 表本身没有 user_id，所以要先通过 job.book_id 找到书，
        再检查这本书是不是当前用户的。

        安全约定：不是自己的资源，不返回 403，而是统一返回 404。
        因为 403 等于告诉对方“这个 id 存在，只是你没权限”，会泄露信息。
        """
        user_id = self._require_user(user_id)
        job = await self._jobs.get(job_id)
        if job is None:
            raise JobNotFound()

        book = await self._books.get(job.book_id)
        if (
            book is None
            or book.user_id != user_id
            or book.status in {BookStatus.DELETED, BookStatus.PURGED}
        ):
            # 非本人资源统一 404，避免泄露存在性。
            raise JobNotFound()

        return JobData(job=Job.from_entity(job), book_status=book.status)

    async def get_job_context(self, job_id: str) -> JobContext:
        """worker 取到消息后调用：拿到解析任务和原文件信息。

        和 get_job() 的区别：
        - get_job() 面向 HTTP 客户端，必须校验 user_id 归属；
        - 本方法面向后台 worker：消息里只有 job_id，没有用户身份，
          所以不做归属校验（消息只可能由本服务写入队列）。

        只读：不加锁、不改任何状态。状态推进仍由 begin_job /
        update_job_progress / finish_job / fail_job 负责。

        异常约定：
        - 任务不存在 → JobNotFound（可能是被清理的旧消息）；
        - 书本不存在 / 已删除 / 已清空 → InvalidState，worker 应 ack 丢弃；
        - 没有 storage_path → InvalidState，说明上传流程没走完。
        """
        job = await self._jobs.get(job_id)
        if job is None:
            raise JobNotFound()

        book = await self._books.get(job.book_id)
        if book is None:
            raise BookNotFound("任务对应的书本不存在")
        if book.status in {BookStatus.DELETED, BookStatus.PURGED}:
            raise InvalidState("书本已删除，任务终止")
        if not book.storage_path:
            raise InvalidState("书本缺少对象存储路径，任务终止")

        return JobContext(
            job_id=job.id,
            book_id=job.book_id,
            user_id=book.user_id,
            job_type=job.type,
            mode=job.mode,
            storage_path=book.storage_path,
            file_name=book.file_name,
            file_mime=book.file_mime,
            skill_config=book.skill_config,
        )

    # ------------------------------------------------------------------ #
    # worker 回调：job 与 book 状态必须一起推进
    # ------------------------------------------------------------------ #

    async def begin_job(self, job_id: str) -> Job:
        """worker 真正开始干活时调用：记录开始时间，把书标成 parsing。

        谁调用？
        后台 worker。它不是 HTTP 接口，而是从队列里取到任务后调用的。

        为什么要单独一个方法？
        - 任务刚创建时只是“排队中”（started_at 为空）；
        - worker 取到任务、真正开始处理后，才记录 started_at；
        - 前端看到 started_at 有值，就知道“后厨已经开始做了”。

        幂等：如果同一个任务被重复投递，或者 worker 重启后又调了一次，
        这里也不会把进度/状态弄乱。
        """
        async with self._transaction():
            # 先锁 job，再锁 book。
            # 锁的顺序要统一，否则两个事务可能互相等对方，形成死锁。
            job = await self._jobs.get_for_update(job_id)
            if job is None:
                raise JobNotFound()

            # 已经结束的任务，直接返回现状，不要重新开始。
            if job.finished_at is not None:
                return Job.from_entity(job)

            book = await self._books.get_for_update(job.book_id)
            if book is None:
                raise BookNotFound("任务对应的书本不存在")
            if book.status in {BookStatus.DELETED, BookStatus.PURGED}:
                raise InvalidState("书本已删除，任务终止")

            # 第一次开始时记录 started_at；重复调用不覆盖第一次的时间。
            if job.started_at is None:
                started = await self._jobs.mark_started(job_id, at=self._now())
                if started is not None:
                    job = started

            # 如果书还没进入“解析中”，就推进到 parsing。
            # 如果已经是 parsing / indexing，就不要倒退回去。
            if book.status not in ACTIVE_INGEST_STATUSES:
                await self._books.begin_ingest(job.book_id)

        return Job.from_entity(job)

    async def update_job_progress(
        self,
        job_id: str,
        *,
        stage: JobStage | str,
        progress: int,
    ) -> Job:
        """worker 上报“做到哪个阶段、百分之几”。

        stage 是阶段，必须按顺序走：
        parse（抽文字）→ slice（切片）→ embed（向量化）→ index（写索引）→ done（完成）

        progress 是总进度 0–100。我们不要求每个阶段严格对应某个区间，
        但要求整体不能倒退：已经 60% 了，不能又报 40%。

        特殊之处：
        - stage=done 不只改 job，还要把 book.status 改成 ready；
        - stage=index 时，book.status 改成 indexing；
        - 其它阶段，book.status 保持 parsing。
        这样前端只查书，也能知道“大概在哪个大阶段”。
        """
        # 把字符串转成枚举，并校验进度范围。
        stage_enum = self._coerce_stage(stage)
        if not isinstance(progress, int) or isinstance(progress, bool):
            raise InvalidArgument("progress 必须是整数")
        if not 0 <= progress <= 100:
            raise InvalidArgument("progress 必须在 0–100 之间")

        async with self._transaction():
            # 锁住任务行，防止两个 worker 同时上报，把进度写乱。
            job = await self._jobs.get_for_update(job_id)
            if job is None:
                raise JobNotFound()

            # 已经结束的任务，忽略后续上报。
            if job.finished_at is not None:
                return Job.from_entity(job)

            # 检查阶段不能倒退、进度不能减少。
            self._validate_stage_progress(job, stage_enum, progress)

            # 有些 worker 可能没调 begin_job 就直接上报，这里补记开始时间。
            if job.started_at is None:
                started = await self._jobs.mark_started(job_id, at=self._now())
                if started is not None:
                    job = started

            if stage_enum == JobStage.DONE:
                # 完成：先锁书、确认书还在，再把 job 标记完成、书标记 ready。
                book = await self._books.get_for_update(job.book_id)
                if book is None:
                    raise BookNotFound("任务对应的书本不存在")
                if book.status in {BookStatus.DELETED, BookStatus.PURGED}:
                    raise InvalidState("书本已删除，任务终止")

                finished = await self._jobs.finish(job_id, at=self._now())
                if finished is not None:
                    job = finished
                await self._books.mark_ready(job.book_id)
            else:
                # 普通阶段：更新 job 的 stage/progress。
                updated = await self._jobs.update_progress(
                    job_id,
                    stage=stage_enum.value,
                    progress=progress,
                )
                if updated is not None:
                    job = updated

                # 同步书的“大状态”：写索引时是 indexing，其余是 parsing。
                book = await self._books.get_for_update(job.book_id)
                if book is None:
                    raise BookNotFound("任务对应的书本不存在")
                if book.status in {BookStatus.DELETED, BookStatus.PURGED}:
                    raise InvalidState("书本已删除，任务终止")

                target_status = (
                    BookStatus.INDEXING
                    if stage_enum == JobStage.INDEX
                    else BookStatus.PARSING
                )
                if book.status != target_status:
                    await self._books.update_status(
                        job.book_id,
                        target_status.value,
                    )

        # 返回最新任务状态，worker 可以选择忽略，也可以写日志。
        return Job.from_entity(job)

    async def save_job_parsed_text(
        self,
        job_id: str,
        *,
        parser: str,
        page_count: int | None,
        text: str,
        output_dir: Path,
    ) -> bool:
        async with self._transaction():
            job = await self._jobs.get_for_update(job_id)
            if job is None:
                raise JobNotFound()
            if job.finished_at is not None or job.progress >= constants.CHUNKS_SAVED_PROGRESS:
                return False
            book = await self._books.get_for_update(job.book_id)
            if book is None:
                raise BookNotFound()
            if book.status != BookStatus.PARSING:
                raise InvalidState("书本当前状态无法保存解析文本")
            await self._parsed_texts.save(book.id, job.id, parser, page_count, text)
            await asyncio.to_thread(write_text_atomically, output_dir / f"{job.id}.txt", text)
        return True

    async def save_job_chunks(self, job_id: str, chunks: Sequence[Chunk]) -> None:
        """Commit the new chunks and the slicing checkpoint together."""
        if not chunks:
            raise InvalidArgument("没有可保存的文本块")
        async with self._transaction():
            job = await self._jobs.get_for_update(job_id)
            if job is None:
                raise JobNotFound()
            if job.finished_at is not None or job.progress >= constants.CHUNKS_SAVED_PROGRESS:
                return
            book = await self._books.get_for_update(job.book_id)
            if book is None:
                raise BookNotFound()
            if book.status != BookStatus.PARSING:
                raise InvalidState("书本当前状态无法保存切片")
            await self._chunks.replace(job.book_id, chunks)
            await self._jobs.update_progress(
                job_id, stage=JobStage.SLICE.value, progress=constants.CHUNKS_SAVED_PROGRESS
            )

    async def finish_job(self, job_id: str) -> Job:
        """解析完成的快捷写法。

        它只是 update_job_progress(stage=done, progress=100) 的包装。
        单独留一个方法，是为了让 worker 代码更像人话：
        `await service.finish_job(job_id)` 比传两个参数更清楚。
        """
        return await self.update_job_progress(
            job_id,
            stage=JobStage.DONE,
            progress=100,
        )

    async def fail_job(
        self,
        job_id: str,
        *,
        code: str,
        message: str,
        before_progress: int | None = None,
    ) -> Job:
        """worker 解析失败时调用：记录失败原因，把书标成 failed。

        失败原因统一存成：
            {"code": "ENCRYPTED_PDF", "message": "PDF 有密码保护"}

        code 是给程序看的（前端可以据此显示不同的引导），
        message 是给人看的（可以直接展示给用户）。

        常见 code：
        - ENCRYPTED_PDF        PDF 有密码
        - NO_TEXT_LAYER        纯扫描件，没有文字层
        - TOO_MANY_PAGES       超过 2000 页
        - UNSUPPORTED_ENCODING txt 不是 UTF-8

        失败不是终点：前端可以提示用户处理后，再调 start_ingest 重试。
        """
        # code 只允许大写字母、数字、下划线，避免前端拿到乱七八糟的字符串。
        if not isinstance(code, str) or not _ERROR_CODE_RE.fullmatch(code.strip()):
            raise InvalidArgument("error code 必须是大写字母/数字/下划线")
        code = code.strip()

        # message 去掉首尾空格，最长 500 字；空消息给一个默认值。
        detail = (message or "").strip()[:500] or "解析失败"

        async with self._transaction():
            job = await self._jobs.get_for_update(job_id)
            if job is None:
                raise JobNotFound()

            if job.finished_at is not None or (
                before_progress is not None and job.progress >= before_progress
            ):
                return Job.from_entity(job)

            # 如果 worker 没调 begin_job 就直接失败了，这里补记开始时间。
            if job.started_at is None:
                started = await self._jobs.mark_started(job_id, at=self._now())
                if started is not None:
                    job = started

            # 先更新 job 的 error/finished_at，再更新 book 的 status/ingest_error。
            # 两件事在同一个事务里，保证不会只成功一半。
            error = {"code": code, "message": detail}
            failed = await self._jobs.fail(job_id, error=error, at=self._now())
            if failed is not None:
                job = failed

            book = await self._books.get_for_update(job.book_id)
            if book is not None and book.status not in {
                BookStatus.DELETED,
                BookStatus.PURGED,
            }:
                await self._books.mark_failed(job.book_id, error)

        # 失败用 warning 级别，方便在日志里快速筛出来。
        logger.warning(
            "book_ingest_failed",
            job_id=job_id,
            book_id=job.book_id,
            code=code,
        )
        return Job.from_entity(job)

    # ------------------------------------------------------------------ #
    # 内部：事务与外部调用
    # ------------------------------------------------------------------ #

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[None]:
        """数据库事务的“统一外壳”：成功就保存，失败就撤销。

        用法：

            async with self._transaction():
                # 这里写数据库操作
                ...

        进入时：什么都不做，先把控制权交给 with 里面的代码。
        离开时：
        - 如果没有报错 → commit（保存）
        - 如果报错了 → rollback（撤销），然后把错误继续抛出去

        为什么用 yield？
        因为 @asynccontextmanager 要求函数里正好有一个 yield。
        yield 之前是“进入时执行”，yield 之后是“离开时执行”。

        为什么捕获 BaseException 而不是 Exception？
        因为用户按 Ctrl+C、请求被取消（CancelledError）时，也要保证回滚，
        不能把数据库留在“改了一半”的状态。
        """
        try:
            # 把 with 里面的代码放进来执行。
            yield
            # 全部成功：确认保存。
            await self._session.commit()
        except BaseException:
            # 任何一步失败：撤销这次事务里的所有修改。
            await self._session.rollback()
            # 撤销完再把错误抛出去，让上层知道失败了。
            raise

    async def _enqueue_or_fail(self, job: BookJob) -> None:
        """把任务投递到队列；如果投递失败，就把 job 和 book 都标成失败。

        为什么投递失败要改数据库？
        因为 job 已经写进数据库了，书也变成 parsing 了。如果队列没收到，
        worker 永远不会来干活，前端会一直看到“解析中”，变成僵尸任务。
        所以这里主动把状态改成 failed，让用户可以重试。

        注意 `raise ... from exc`：
        它保留原始异常（比如 Redis 连接失败）作为“原因”，
        同时抛出一个业务异常（IngestEnqueueFailed），上层只需要认识业务异常。
        """
        try:
            await self._queue.enqueue(
                job_id=job.id,
                book_id=job.book_id,
                job_type=job.type,
                mode=job.mode,
            )
        except Exception as exc:
            # logger.exception 会带上完整堆栈，方便排查队列为什么挂了。
            logger.exception(
                "ingest_enqueue_failed",
                job_id=job.id,
                book_id=job.book_id,
            )
            await self._mark_enqueue_failed(job)
            raise IngestEnqueueFailed() from exc

    async def _mark_enqueue_failed(self, job: BookJob) -> None:
        """队列投递失败后的“补救”：把 job 和 book 一起标成 failed。

        为什么不直接抛异常就完了？
        因为 job 和 book 已经在数据库里变成“进行中”了。如果不管它们，
        前端会一直轮询一个永远不会动的任务。补救之后，用户至少能看到
        “任务投递失败，请重试”。

        这里先 rollback 一次，是为了清掉前面可能残留的事务状态，
        然后用一个新的、干净的事务写失败状态。
        """
        error = {
            "code": "INGEST_ENQUEUE_FAILED",
            "message": "解析任务投递失败，请稍后重试",
        }
        try:
            await self._session.rollback()
            async with self._transaction():
                # 先锁书，保证和其他状态变更串行。
                await self._books.get_for_update(job.book_id)
                await self._jobs.fail(job.id, error=error, at=self._now())
                await self._books.mark_failed(job.book_id, error)
        except Exception:
            # 连“补救”都失败了，只能记日志。
            # 不能让这里的异常盖住最初那个“队列投递失败”，否则排查会被误导。
            await self._session.rollback()
            logger.exception(
                "ingest_enqueue_failure_persist_failed",
                job_id=job.id,
                book_id=job.book_id,
            )

    async def _presign_upload(self, *, key: str, content_type: str) -> UploadTicket:
        """向对象存储申请一张预签名上传链接。

        参数：
        - key：文件在对象存储里的路径；
        - content_type：文件类型，上传时必须和链接里声明的一致。

        返回的 UploadTicket 会直接给客户端，包含 url、method、headers、
        过期时间、最大文件大小。

        这里对 infra 返回值做了兜底：
        - method 没给就默认 PUT；
        - expires_at 没给就按 15 分钟后算；
        - max_size 没给就用 100MB。
        这样即使某个存储实现少填了字段，业务层也不会拿到空值。
        """
        target: UploadTarget = await self._storage.presign_put(
            key=key,
            content_type=content_type,
            expires_in=constants.UPLOAD_URL_TTL_SECONDS,
            max_size=constants.MAX_FILE_SIZE,
        )

        expires_at = target.expires_at or (
            self._now() + timedelta(seconds=constants.UPLOAD_URL_TTL_SECONDS)
        )

        return UploadTicket(
            url=target.url,
            # method 没给就默认 PUT；dict(...) 复制一份 headers，
            # 避免外部之后修改原字典影响这里。
            method=target.method or "PUT",
            headers=dict(target.headers or {}),
            expires_at=expires_at,
            max_size=target.max_size or constants.MAX_FILE_SIZE,
        )

    async def _delete_quietly(self, key: str) -> None:
        """删除对象存储里的文件，但“删失败也不打断主流程”。

        为什么叫 quietly？
        因为这是补偿/清理动作：主流程已经失败了，清理再失败也不应该
        盖住真正的错误。这里只记录日志，不再往外抛异常。
        """
        try:
            await self._storage.delete(key=key)
        except Exception:
            logger.exception("object_cleanup_failed", key=key)

    # ------------------------------------------------------------------ #
    # 内部：校验与映射
    # ------------------------------------------------------------------ #

    async def _allocate_book_id(self, user_id: str) -> str:
        if len(user_id) > 64:
            raise InvalidArgument("user_id 不能超过 64 个字符")

        prefix = user_id
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", user_id):
            # 可逆编码保留用户区分度，并确保 ID 可用于 URL 和对象存储路径。
            prefix = "~" + urlsafe_b64encode(user_id.encode()).decode("ascii").rstrip("=")

        # 先提交编号，避免上传文件时持有用户计数器的行锁。
        async with self._transaction():
            while True:
                number = await self._books.next_book_number(user_id)
                book_id = f"{prefix}_{number:03d}"
                if not await self._books.exists(book_id):
                    return book_id

    def _require_user(self, user_id: str) -> str:
        """检查 user_id：必须是字符串，去掉首尾空格后不能为空。

        为什么返回去掉空格的值？
        因为数据库里如果存了 " user_1 " 和 "user_1"，会被当成两个不同用户。
        统一清洗，避免这种坑。

        isinstance(x, str) 是“判断 x 是不是字符串”。
        """
        if not isinstance(user_id, str):
            raise InvalidArgument("user_id 不合法")
        value = user_id.strip()
        if not value:
            raise InvalidArgument("user_id 不能为空")
        return value

    def _validate_book_id(self, book_id: str) -> None:
        """检查 book_id 的格式。

        book_id 会拼进对象存储路径，因此只接受安全路径片段。
        """
        if not isinstance(book_id, str) or not _BOOK_ID_RE.fullmatch(book_id):
            raise InvalidArgument("book_id 格式不合法")

    def _validate_declaration(self, declaration: Any) -> _FileDeclaration:
        """把客户端声明的文件信息，清洗成内部可信的 _FileDeclaration。

        declaration 是 schemas.FileDecl 对象，包含 name/size/sha256/mime。
        为什么参数类型写 Any？
        因为这是个内部校验函数，调用方可能传来各种形状的对象；这里用
        getattr 逐个取字段，取不到就给 None，再交给后面的校验报错。
        """
        # 文件名：去掉路径、控制字符，限制长度。
        name = self._clean_file_name(getattr(declaration, "name", None))
        if len(name) > constants.MAX_FILE_NAME_LENGTH:
            raise InvalidArgument("文件名过长")

        # 大小：必须是整数，不能是 bool（Python 里 True 也是 int，要排除），
        # 必须大于 0，不能超过 100MB。
        size = getattr(declaration, "size", None)
        if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
            raise InvalidArgument("文件大小必须大于 0")
        if size > constants.MAX_FILE_SIZE:
            limit_mb = constants.MAX_FILE_SIZE // (1024 * 1024)
            raise FileTooLarge(f"文件不能超过 {limit_mb}MB")

        # sha256 / mime：统一格式并校验。
        sha256 = self._normalize_sha256(getattr(declaration, "sha256", None))
        mime = self._normalize_mime(
            getattr(declaration, "mime", None),
            name,
        )

        return _FileDeclaration(name=name, size=size, sha256=sha256, mime=mime)

    def _normalize_sha256(self, raw: Any) -> str:
        """把 sha256 统一成“小写、64 位十六进制”。

        为什么统一小写？
        因为客户端可能传大写，数据库里如果大小写混着存，秒传查询会漏掉。
        strip() 去首尾空格，lower() 转小写。
        """
        if not isinstance(raw, str):
            raise InvalidArgument("sha256 必须是字符串")
        value = raw.strip().lower()
        if not _SHA256_RE.fullmatch(value):
            raise InvalidArgument("sha256 必须是 64 位十六进制字符串")
        return value

    def _normalize_mime(self, raw: str | None, filename: str) -> str:
        """把 MIME 类型统一成小写，并做“允许列表”检查。

        MIME 就是文件类型标签，例如：
        - application/pdf
        - application/epub+zip
        - text/plain
        - text/markdown

        客户端有时会传 "text/plain; charset=utf-8"，我们只取分号前的主类型。

        如果客户端没传类型，或者只传了 application/octet-stream（“二进制，
        具体是什么不知道”），就根据文件扩展名猜一个。
        """
        if raw is not None and not isinstance(raw, str):
            raise InvalidArgument("mime 必须是字符串")

        # "text/plain; charset=utf-8" → "text/plain"
        candidate = (raw or "").split(";", 1)[0].strip().lower()

        # 在允许列表里，直接通过。
        if candidate in constants.ALLOWED_MIME_TYPES:
            return candidate

        # 没传 / 不知道具体类型：按扩展名猜。
        if not candidate or candidate == "application/octet-stream":
            guessed = constants.MIME_BY_SUFFIX.get(
                Path(filename).suffix.lower()
            )
            if guessed:
                return guessed

        # 传了类型但不在允许列表：明确拒绝。
        if candidate:
            raise InvalidFileType(f"不支持的文件类型：{candidate}")
        raise InvalidFileType("缺少文件类型，且无法根据扩展名识别")

    def _clean_file_name(self, raw: Any) -> str:
        """清洗文件名：只保留最后一段，去掉控制字符，限制长度。

        为什么只保留最后一段？
        因为客户端可能传 "../../etc/passwd" 或 "C:\\\\temp\\\\a.pdf"。
        我们只取文件名本身，避免路径穿越。

        char >= " " 用来过滤换行、制表符等控制字符；
        char != "\\x7f" 过滤 DEL 字符。
        """
        if not isinstance(raw, str):
            raise InvalidArgument("文件名必须是字符串")

        # 统一斜杠，然后只取最后一段。
        base = raw.replace("\\", "/").rsplit("/", 1)[-1].strip()

        # 过滤控制字符。
        base = "".join(
            char for char in base if char >= " " and char != "\x7f"
        )

        # "." 和 ".." 是特殊目录名，不能当文件名。
        if not base or base in {".", ".."}:
            raise InvalidArgument("文件名不合法")
        if len(base) > constants.MAX_FILE_NAME_LENGTH:
            raise InvalidArgument("文件名过长")
        return base

    def _resolve_title(self, title: str | None, filename: str) -> str:
        """决定书名。

        规则：
        - 客户端传了非空 title → 用客户端的，并检查长度；
        - 没传 / 传了空字符串 → 用文件名去掉扩展名；
        - 文件名也没有名字 → “未命名书籍”。
        """
        if title is not None:
            if not isinstance(title, str):
                raise InvalidArgument("title 必须是字符串")
            value = title.strip()
            if value:
                if len(value) > constants.MAX_TITLE_LENGTH:
                    raise InvalidArgument(
                        f"title 不能超过 {constants.MAX_TITLE_LENGTH} 字符"
                    )
                return value

        # Path("a/b/zhuangzi.pdf").stem → "zhuangzi"
        stem = Path(filename).stem.strip()
        if not stem:
            stem = "未命名书籍"
        return stem[: constants.MAX_TITLE_LENGTH]

    def _validate_author(self, author: str | None) -> str | None:
        """校验作者名：可以不传；传了就去空格、限长；空字符串当作没传。"""
        if author is None:
            return None
        if not isinstance(author, str):
            raise InvalidArgument("author 必须是字符串")
        value = author.strip()
        if not value:
            return None
        if len(value) > constants.MAX_AUTHOR_LENGTH:
            raise InvalidArgument(
                f"author 不能超过 {constants.MAX_AUTHOR_LENGTH} 字符"
            )
        return value

    def _validate_mapping(
        self,
        value: dict[str, Any] | None,
        field_name: str,
    ) -> None:
        """检查一个字段是不是“字典/对象”，或者为空。

        skill_config 和 metadata 都要求是 JSON 对象。如果客户端传了数组、
        字符串，就拒绝。field_name 用来在报错里指出是哪个字段。
        """
        if value is not None and not isinstance(value, dict):
            raise InvalidArgument(f"{field_name} 必须是对象")

    async def _ensure_quota(self, user_id: str) -> None:
        """检查书架数量是否超限。

        注意：判断条件是 `>=` 而不是 `>`。
        因为“最多 200 本”表示第 201 本要被拒绝；当当前数量已经是 200 时，
        再加一本就会变成 201，所以这里直接拒绝。
        """
        count = await self._books.count_for_user(user_id)
        if count >= constants.MAX_BOOKS_PER_USER:
            raise BookQuotaExceeded(
                f"书架最多 {constants.MAX_BOOKS_PER_USER} 本，请先删除不需要的书"
            )

    async def _get_owned(self, book_id: str, user_id: str) -> Book:
        """取一本书，并检查“存在 + 属于当前用户 + 没有被物理删除”。

        为什么不存在和无权访问都返回 404？
        如果书存在但不属于你，返回 403 等于告诉你“这个 id 确实存在”。
        统一 404 可以避免别人用 id 探测数据。
        """
        book = await self._books.get(book_id)

        # 不存在，或者不是本人的书 → 404。
        if book is None or book.user_id != user_id:
            raise BookNotFound()

        # 已物理删除 → 410（Gone，表示“曾经存在，永远不会再回来”）。
        if book.status == BookStatus.PURGED:
            raise BookPurged()
        return book

    def _ensure_uploadable(self, book: Book) -> None:
        """检查这本书当前是否允许“上传完成回执”。

        允许：draft / uploading / uploaded / failed。
        不允许：parsing / indexing（正在解析）、ready（已完成）、deleted（已删除）。
        """
        if book.status == BookStatus.DELETED:
            raise BookNotFound("书本已删除")
        if book.status in ACTIVE_INGEST_STATUSES:
            raise BookIngestInProgress("书本正在解析，不能重复上传")
        if book.status == BookStatus.READY:
            raise InvalidState("书本已就绪，如需重新解析请调用 ingest")
        if book.status not in UPLOADABLE_STATUSES:
            raise InvalidState("当前状态不允许上传完成回执")

    def _check_receipt(self, book: Book, sha256: str, size: int) -> None:
        """比对“回执”和“创建时的声明”是否一致。

        这一步只比数据库里存的声明，不读文件。
        真正的文件核对在 _verify_object 里。
        """
        if book.file_sha256 != sha256 or book.file_size != size:
            raise UploadIntegrityFailed("回执与创建时的文件声明不一致")

    def _verify_object(
        self,
        info: ObjectInfo,
        sha256: str,
        size: int,
    ) -> None:
        """比对“对象存储里文件的真实信息”和“声明的信息”。

        info 是 ObjectStorage.inspect() 的返回：
        - info.size：真实大小；
        - info.sha256：真实指纹（存储实现重新算的，不是客户端说的）。

        只要有一个对不上，就拒绝。这是防止“客户端说传了 A，实际传了 B”
        的最后一道关。
        """
        try:
            actual_sha = self._normalize_sha256(info.sha256)
        except InvalidArgument as exc:
            # 存储实现返回了格式不对的 sha256，说明是服务端/配置问题，
            # 对客户端统一报“完整性校验失败”，不暴露内部细节。
            raise UploadIntegrityFailed(
                "对象存储返回的 sha256 不合法"
            ) from exc

        if info.size != size or actual_sha != sha256:
            # 记录日志时把“声明值”和“实际值”都打出来，方便排查。
            logger.warning(
                "upload_integrity_mismatch",
                declared_size=size,
                actual_size=info.size,
                declared_sha256=sha256,
                actual_sha256=actual_sha,
            )
            raise UploadIntegrityFailed(
                "服务端重算的 size/sha256 与声明不一致，请重新上传"
            )

    def _same_content(
        self,
        book: Book,
        declaration: _FileDeclaration,
    ) -> bool:
        """判断数据库里的书和这次声明的文件是不是“同一份内容”。

        只比 sha256 + size：
        - sha256 相同，基本可以确定内容相同；
        - size 再确认一次，顺便防 sha256 碰撞。
        文件名、MIME 可能不同，但不影响“内容是不是同一份”。
        """
        return (
            book.file_sha256 == declaration.sha256
            and book.file_size == declaration.size
        )

    async def _reuse_book_id(
        self,
        *,
        existing: Book,
        user_id: str,
        declaration: _FileDeclaration,
    ) -> CommandResult[CreateBookData]:
        """处理“客户端指定的 book_id 已经存在”的情况。

        这不是错误，可能是：
        - 客户端弱网重试，同一个请求发了两次；
        - 客户端上次没收到响应，这次又用同一个 id 创建。

        判断规则：
        - 不是同一个用户，或者内容不一致 → 409 冲突（不能覆盖别人的书）；
        - 已物理删除 → 410；
        - 已软删除 → 404；
        - 正在解析 → 409（不用重复上传）；
        - 已 ready → 200 + reused=true，不给上传链接；
        - 其它可上传状态 → 200 + 新上传链接，继续传。

        参数里的 `*` 表示后面的参数必须用“参数名=值”的方式传，
        这样调用时不会因为位置传错。
        """
        # 归属 + 内容一致性检查。
        if existing.user_id != user_id or not self._same_content(
            existing,
            declaration,
        ):
            raise BookIdTaken()

        if existing.status == BookStatus.PURGED:
            raise BookPurged()
        if existing.status == BookStatus.DELETED:
            raise BookNotFound("书本已删除")
        if existing.status in ACTIVE_INGEST_STATUSES:
            raise BookIngestInProgress("书本正在解析，无需重复上传")

        # 已经 ready：文件已经在了，直接复用，不需要再传。
        if existing.status == BookStatus.READY:
            return CommandResult(
                data=CreateBookData(
                    book=BookSchema.from_entity(existing),
                    upload=None,
                    reused=True,
                ),
                status_code=200,
            )

        # 其它状态必须允许上传，否则拒绝。
        if existing.status not in UPLOADABLE_STATUSES:
            raise InvalidState("当前状态不允许重新上传")

        # 旧数据可能没有 storage_path，这里补一个。
        key = existing.storage_path or self._storage_key(
            user_id=user_id,
            book_id=existing.id,
            sha256=existing.file_sha256,
            filename=existing.file_name,
        )
        if existing.storage_path is None:
            existing.storage_path = key

        # 重新申请一张上传链接（同一个 key）。
        ticket = await self._presign_upload(
            key=key,
            content_type=existing.file_mime,
        )
        return CommandResult(
            data=CreateBookData(
                book=BookSchema.from_entity(existing),
                upload=ticket,
                reused=False,
            ),
            status_code=200,
        )

    def _assert_direct_reusable(
        self,
        *,
        existing: Book,
        user_id: str,
        sha256: str,
        size: int,
    ) -> None:
        """直接上传场景下，检查已有的 book_id 能不能复用。

        和 _reuse_book_id 的区别：
        这里只做“检查”，不返回结果、不生成链接。检查通过后，调用方会
        继续上传文件，最后再决定复用。
        """
        if (
            existing.user_id != user_id
            or existing.file_sha256 != sha256
            or existing.file_size != size
        ):
            raise BookIdTaken()
        if existing.status == BookStatus.PURGED:
            raise BookPurged()
        if existing.status == BookStatus.DELETED:
            raise BookNotFound("书本已删除")
        if existing.status in ACTIVE_INGEST_STATUSES:
            raise BookIngestInProgress("书本正在解析，无需重复上传")

    async def _reuse_direct_content(
        self,
        *,
        existing: Book,
        key: str,
    ) -> CommandResult[DirectUploadData]:
        """直接上传发现 book_id 已存在且内容一致时，复用它。

        如果书已经 ready，直接返回 reused=true，不再改数据库。
        否则把刚上传的文件 key 写到书里，状态改成 uploaded，等待 ingest。
        """
        # 这里传 existing.user_id，是因为调用方已经确认过“是同一个用户”；
        # 这个检查主要是为了复用“状态检查”的逻辑。
        self._assert_direct_reusable(
            existing=existing,
            user_id=existing.user_id,
            sha256=existing.file_sha256,
            size=existing.file_size,
        )

        if existing.status == BookStatus.READY:
            return CommandResult(
                data=DirectUploadData(
                    book=BookSchema.from_entity(existing),
                    reused=True,
                ),
                status_code=200,
            )

        async with self._transaction():
            updated = await self._books.mark_uploaded(existing.id, key)
        if updated is None:
            raise InvalidState("书本状态已变化，请重试")

        return CommandResult(
            data=DirectUploadData(
                book=BookSchema.from_entity(updated),
                reused=True,
            ),
            status_code=200,
        )

    def _new_job(
        self,
        *,
        book_id: str,
        job_type: JobType,
        mode: IngestMode,
    ) -> BookJob:
        """创建一条“还没开始”的任务单对象（还没存数据库）。

        初始值：
        - stage=parse：从抽文字开始；
        - progress=0：还没进度；
        - started_at=None：还没开始；
        - finished_at=None：还没结束；
        - error=None：还没失败。

        `job_type.value` 和 `mode.value` 是取枚举的字符串值。
        数据库里存的是 "ingest" / "resume"，不是 Python 枚举对象。
        """
        return BookJob(
            id=self._new_id("job"),
            book_id=book_id,
            type=job_type.value,
            stage=JobStage.PARSE.value,
            progress=0,
            mode=mode.value,
            error=None,
            started_at=None,
            finished_at=None,
        )

    def _coerce_mode(self, mode: IngestMode | str | None) -> IngestMode:
        """把 mode 统一成枚举。

        允许传：
        - None → 默认 resume；
        - "resume" / "full" → 转成枚举；
        - 已经是枚举 → 原样返回。
        其它值 → 400 INVALID_ARGUMENT。

        为什么叫 coerce？
        coerce 的意思是“强制转换/统一成某种形式”。
        """
        if mode is None:
            return IngestMode.RESUME
        try:
            return IngestMode(mode)
        except ValueError as exc:
            raise InvalidArgument("mode 只能是 resume 或 full") from exc

    def _coerce_stage(self, stage: JobStage | str) -> JobStage:
        """把 stage 统一成枚举，未知阶段直接拒绝。"""
        try:
            return JobStage(stage)
        except ValueError as exc:
            raise InvalidArgument(f"未知解析阶段：{stage}") from exc

    def _validate_stage_progress(
        self,
        job: BookJob,
        stage: JobStage,
        progress: int,
    ) -> None:
        """防止 worker 把阶段或进度“往回写”。

        规则：
        - 新阶段的顺序不能小于当前阶段；
        - 非 done 阶段，进度不能小于当前进度。

        为什么允许 done 时进度跳变？
        因为 done 是终点，统一写成 100，不管之前报的是多少。
        """
        current_order = JOB_STAGE_ORDER.get(job.stage, 0)
        next_order = JOB_STAGE_ORDER[stage]
        if next_order < current_order:
            raise InvalidArgument("stage 不能回退")
        if stage != JobStage.DONE and progress < job.progress:
            raise InvalidArgument("progress 不能回退")

    def _storage_key(
        self,
        *,
        user_id: str,
        book_id: str,
        sha256: str,
        filename: str,
    ) -> str:
        """生成对象存储里的文件 key（路径）。

        格式：
            books/<清洗后的 user_id>/<book_id>/<sha256>-<安全文件名>

        为什么用 sha256 做文件名前缀？
        同一本书可能重传不同内容。用完整 hash 隔离，旧文件不会被新文件覆盖。
        """
        # 只保留安全字符，防止 user_id 里带 "/" 或 ".."。
        user_segment = re.sub(r"[^A-Za-z0-9._-]+", "_", user_id)[:64]
        user_segment = user_segment.strip("._") or "user"

        safe_name = self._storage_filename(filename)

        # 用完整 hash 隔离同一 book_id 下的不同内容，避免重传覆盖旧对象。
        return f"books/{user_segment}/{book_id}/{sha256}-{safe_name}"

    def _storage_filename(self, filename: str) -> str:
        """把原始文件名变成适合放进对象存储路径的安全文件名。

        例如：
            "《庄子》 内篇.pdf" → "《庄子》_内篇.pdf"（空格变下划线）
            超长文件名 → 截断，保留扩展名
        """
        base = self._clean_file_name(filename)

        # 扩展名只保留字母、数字、下划线、点，最长 20 字符。
        suffix = re.sub(r"[^\w.]", "", Path(base).suffix)[:20]

        # 主文件名只保留字母、数字、下划线、点、短横线；中文属于 \w，会保留。
        stem = Path(base).stem
        stem = re.sub(r"[^\w.-]+", "_", stem, flags=re.UNICODE).strip("._")
        if not stem:
            stem = "book"

        # 限制长度，避免 key 太长。
        return f"{stem[:100]}{suffix}"
