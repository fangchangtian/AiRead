from .search import fields


def markdown(content):
    parts = ["# " + content["title"], content["description"]]
    for chapter in content["chapters"]:
        parts.append("## " + chapter["title"])
        for block in chapter["blocks"]:
            if block["kind"] == "text":
                parts.append(block["text"])
                continue
            note = block["snapshot"]
            values = fields(note)
            parts.extend(
                [
                    "### " + (note["title"] or "笔记"),
                    values["question"],
                    values["answer"],
                    values["excerpt"],
                    values["body"],
                ]
            )
            for c in note.get("source", {}).get("citations", []):
                parts.append(f"> [{c['number']}] {c['text']}")
            if anchor := note.get("anchor"):
                parts.append(
                    f"原文位置 [{anchor['start']}, {anchor['end']}) · 版本 {anchor['version_id']}"
                )
            if note["comment"]:
                parts.append("**我的批注**\n\n" + note["comment"])
    return "\n\n".join(p for p in parts if p) + "\n"
