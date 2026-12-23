"""Offline controls for the opt-in synthetic Flash evaluation."""

import httpx
import pytest

from .live_flash import LAST, MODEL, Meter, assess


async def test_reserve_before_dispatch():
    with pytest.raises(ValueError):
        Meter(301)
    meter = Meter(300)
    for _ in range(25):
        await meter.reserve()
    with pytest.raises(ValueError):
        await meter.reserve()
    assert meter.calls == 25 and meter.remaining == 0


async def test_outbound_guards():
    meter = Meter(12)
    meter.case = "boundary"
    url = "https://api.deepseek.com/chat/completions"
    body = dict(model=MODEL, stream=True, max_tokens=4096)
    await meter.check(httpx.Request("POST", url, json=body))
    for change in [
        dict(messages=[LAST]),
        dict(messages=["x" * 32768]),
        dict(model="other"),
        dict(max_tokens=9999),
        dict(stream=False),
    ]:
        with pytest.raises(ValueError):
            await meter.check(httpx.Request("POST", url, json=body | change))
    with pytest.raises(ValueError):
        await meter.check(httpx.Request("POST", "https://example.org", json=body))


def test_quality_controls():
    def rendered(text):
        return dict(answer=text, citations=[dict(text=LAST)], citation_warnings=[])

    tools = ["book__read"]
    assert assess("lookup", rendered(LAST), tools)
    assert not assess("lookup", rendered(LAST), [])
    assert not assess("lookup", rendered(LAST) | dict(citations=[]), tools)
    assert not assess("lookup", rendered(LAST) | dict(citation_warnings=["bad"]), tools)
    assert not assess("boundary", rendered("苏禾，无法确认北堤。"), tools)
    assert not assess("selection", rendered("红鲸九号"), tools)
    assert assess("missing", rendered("无法确定。"), tools)
    for year in ("1990年", "一九九〇年"):
        assert not assess("missing", rendered(f"可能是{year}，无法确认。"), tools)
