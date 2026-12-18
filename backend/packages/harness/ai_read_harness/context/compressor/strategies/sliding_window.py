from typing import TypeVar

T = TypeVar("T")


def split_recent(
    items: tuple[T, ...], *, keep: int
) -> tuple[tuple[T, ...], tuple[T, ...]]:
    """Return the older prefix and the recent window in their original order."""
    boundary = max(0, len(items) - keep)
    return items[:boundary], items[boundary:]
