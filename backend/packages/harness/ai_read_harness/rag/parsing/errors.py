"""解析阶段的错误类型。

为什么要把错误分成两类？
- 永久失败（加密 PDF、没有文字层、编码坏了）：重试一百次也没用，
  应该直接 fail_job，把明确的错误码交给前端；
- 可重试（MinerU 超时 / 5xx / 网络抖动）：留给队列重投即可。

上层只认 `ParseError`，用 `retryable` 和 `code` 决定后续动作，
不需要认识 httpx、pymupdf 或任何厂商的异常。
"""

from __future__ import annotations

from ai_read_harness.exceptions import HarnessError


class ParseError(HarnessError):
    """解析失败的基类。"""

    # 默认错误码；子类可以覆盖，实例化时也能显式传。
    default_code = "PARSE_FAILED"
    # 是否值得重试：False 表示重试没有意义。
    retryable = False

    def __init__(self, message: str = "", *, code: str | None = None) -> None:
        """参数：

        message：给人看的说明，会写进 job.error.message；
        code：给程序看的错误码，不传就用子类的 default_code。
        """
        self.code = code or self.default_code
        self.message = message or self.code
        super().__init__(self.message)


class PermanentParseError(ParseError):
    """永久失败：同样的输入重试也不会成功。"""

    retryable = False


class RetryableParseError(ParseError):
    """临时失败：等一会儿或换一次网络可能就成功了。"""

    default_code = "PARSE_UNAVAILABLE"
    retryable = True


class EncryptedPdfError(PermanentParseError):
    """PDF 有密码保护。"""

    default_code = "ENCRYPTED_PDF"

    def __init__(self, message: str = "PDF 有密码保护，无法解析") -> None:
        super().__init__(message)


class InvalidPdfError(PermanentParseError):
    """文件不是合法 PDF，或已经损坏。"""

    default_code = "INVALID_PDF"

    def __init__(self, message: str = "PDF 无法打开，文件可能已损坏") -> None:
        super().__init__(message)


class TooManyPagesError(PermanentParseError):
    """页数超过上限。"""

    default_code = "TOO_MANY_PAGES"

    def __init__(self, message: str = "PDF 页数超过上限") -> None:
        super().__init__(message)


class NoTextLayerError(PermanentParseError):
    """整份文档抽不出可用文字（通常是扫描件或图片版 PDF）。"""

    default_code = "NO_TEXT_LAYER"

    def __init__(self, message: str = "文档没有可提取的文字层") -> None:
        super().__init__(message)


class UnsupportedEncodingError(PermanentParseError):
    """文本编码无法识别 / 解码失败。"""

    default_code = "UNSUPPORTED_ENCODING"

    def __init__(self, message: str = "文本编码无法识别") -> None:
        super().__init__(message)


class EmptyDocumentError(PermanentParseError):
    """文件是空的，或只有空白字符。"""

    default_code = "EMPTY_DOCUMENT"

    def __init__(self, message: str = "文件内容为空") -> None:
        super().__init__(message)


class UnsupportedFormatError(PermanentParseError):
    """暂不支持的文件类型。"""

    default_code = "UNSUPPORTED_FORMAT"

    def __init__(self, message: str = "暂不支持该文件类型") -> None:
        super().__init__(message)
