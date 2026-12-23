from app.reading.agent.progress import ReadingProgress


def keys(tool, output):
    return ReadingProgress().evidence_keys(
        tool=tool, arguments={}, payload={"output": output}
    )


def test_book_ranges_use_coverage_buckets():
    first = keys(
        "book__read",
        {"citation_id": "a", "start": 1303, "end": 3803, "text": "x"},
    )
    overlap = keys(
        "book__read",
        {"citation_id": "b", "start": 1269, "end": 3769, "text": "y"},
    )
    assert first and overlap <= first
    later = keys(
        "book__read",
        {"citation_id": "c", "start": 9000, "end": 11000, "text": "z"},
    )
    assert later and not later & first


def test_empty_and_error_results_make_no_progress():
    assert keys("book__search", {"hits": []}) == frozenset()
    assert keys("book__search", {"error": "outside_readable_range"}) == frozenset()
    assert keys("web__search", {"web_results": None}) == frozenset()
    assert keys("web__search", {"web_results": []}) == frozenset()
    assert (
        ReadingProgress().evidence_keys(
            tool="book__read",
            arguments={},
            payload={"error_code": "TOOL_EXECUTION_ERROR"},
        )
        == frozenset()
    )


def test_web_results_are_novel_by_url():
    first = keys(
        "web__search",
        {"web_results": [{"url": "https://a", "title": "A"}]},
    )
    repeat = keys(
        "web__search",
        {"web_results": [{"url": "https://a", "title": "A"}]},
    )
    other = keys(
        "web__search",
        {"web_results": [{"url": "https://b", "title": "B"}]},
    )
    assert first == repeat and not first & other
