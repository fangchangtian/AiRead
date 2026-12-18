from types import SimpleNamespace

from app.infra.parsing import build_mineru_client, build_parse_options


def test_parse_options_from_settings():
    rag = SimpleNamespace(
        parse_max_pages=1234,
        parse_min_chars_per_page=30,
        parse_max_empty_page_ratio=0.4,
        parse_max_garbled_ratio=0.02,
        mineru_token="token",
        mineru_base_url="https://example.test",
        mineru_timeout_seconds=10.0,
        mineru_poll_interval_seconds=1.0,
        mineru_poll_timeout_seconds=60.0,
        mineru_language="ch",
    )

    options = build_parse_options(rag)

    assert options.max_pages == 1234
    assert options.min_chars_per_page == 30
    assert build_mineru_client(rag)._base_url == "https://example.test"
