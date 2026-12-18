from ai_read_harness.context.selector.reading import ReadingSelection


def should_summarize_history(
    selection: ReadingSelection, *, history_size: int, recent_turns: int
) -> bool:
    """Use a summary when optional raw history was omitted and an older prefix exists."""
    return (
        selection.required_fits
        and selection.has_evidence
        and history_size > recent_turns
        and sum(item.kind == "reading_turn" for item in selection.selected)
        < history_size
    )
