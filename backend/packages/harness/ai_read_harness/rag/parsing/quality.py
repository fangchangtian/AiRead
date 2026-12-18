"""解析质量门：判断“抽出来的文字到底能不能用”。

为什么需要它？
解析器返回成功，不代表文字可用：扫描件会抽出空白页，坏字体会抽出乱码。
质量门把“没抛异常但结果是垃圾”的情况量化成指标，让“要不要走 MinerU
兜底”由数据决定，而不是凭感觉。

第一版只做“硬失败”（整本无字、空页太多、乱码太多），其余指标先记录、
不拦截，等用真实书跑过一批再收紧阈值，避免误伤好书。
"""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class QualityReport:
    """一次质量检查的结果。"""

    passed: bool
    reasons: tuple[str, ...] = ()
    metrics: dict[str, float | int] = field(default_factory=dict)


def evaluate_pages(
    pages: Sequence[str],
    *,
    min_chars_per_page: int = 20,
    max_empty_page_ratio: float = 0.5,
    max_garbled_ratio: float = 0.05,
) -> QualityReport:
    """按页检查文本质量。

    参数：
    pages：每页“清洗后”的正文（已去掉页眉页脚）；
    min_chars_per_page：少于这么多字符的页算空页；
    max_empty_page_ratio：空页占比超过它就判定不可用；
    max_garbled_ratio：乱码字符占比超过它就判定不可用。

    返回 QualityReport，`passed=False` 时 `reasons` 说明原因。
    """
    page_list = [page or "" for page in pages]
    total_pages = len(page_list)
    total_chars = sum(len(page.strip()) for page in page_list)

    metrics: dict[str, float | int] = {
        "pages": total_pages,
        "chars": total_chars,
        "chars_per_page": round(total_chars / total_pages, 2)
        if total_pages
        else 0.0,
    }

    if total_chars == 0:
        return QualityReport(
            passed=False,
            reasons=("no_text",),
            metrics=metrics,
        )

    empty_pages = sum(
        1
        for page in page_list
        if len(page.strip()) < min_chars_per_page
    )
    garbled = sum(_count_garbled(page) for page in page_list)

    empty_ratio = round(empty_pages / total_pages, 4) if total_pages else 1.0
    garbled_ratio = round(garbled / total_chars, 4)

    metrics.update(
        {
            "empty_pages": empty_pages,
            "empty_page_ratio": empty_ratio,
            "garbled_ratio": garbled_ratio,
        }
    )

    reasons: list[str] = []
    if empty_ratio > max_empty_page_ratio:
        reasons.append("too_many_empty_pages")
    if garbled_ratio > max_garbled_ratio:
        reasons.append("garbled_text")

    return QualityReport(
        passed=not reasons,
        reasons=tuple(reasons),
        metrics=metrics,
    )


def _count_garbled(text: str) -> int:
    """统计乱码字符：替换符 U+FFFD、NUL、以及除换行/制表外的控制字符。"""
    count = 0
    for char in text:
        if char == "\ufffd" or char == "\x00":
            count += 1
        elif char not in "\n\r\t" and unicodedata.category(char) == "Cc":
            # 其它控制字符通常说明解码错了，或 PDF 里的伪字符混进来了。
            count += 1
    return count
