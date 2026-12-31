"""First-class reply & inline annotation helpers for user messages.

Allows users to quote excerpts or attach multiple anchored inline comments to prior
assistant responses without polluting raw prompt text, while giving models crisp
structured context for each referenced excerpt and instruction.
"""
from uuid import UUID

MAX_ANNOTATIONS_PER_MESSAGE = 20
MAX_QUOTE_CHARS = 4000
MAX_COMMENT_CHARS = 4000
MAX_ANCHOR_CONTEXT_CHARS = 120


def _valid_uuid(value):
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        return None


def validate_annotations(raw, error_cls=ValueError):
    """Validate and normalize a message's annotations list."""
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_ANNOTATIONS_PER_MESSAGE:
        raise error_cls(f"답글·주석은 메시주당 최대 {MAX_ANNOTATIONS_PER_MESSAGE}개까지 추가할 수 있습니다.")
    cleaned = []
    seen_ids = set()
    for item in raw:
        if not isinstance(item, dict):
            raise error_cls("답글·주석 형식이 올바르지 않습니다.")
        ann_id = _valid_uuid(item.get("id"))
        msg_id = _valid_uuid(item.get("message_id"))
        kind = item.get("kind", "comment")
        quote = item.get("quote")
        comment = item.get("comment", "")
        prefix = item.get("prefix", "")
        suffix = item.get("suffix", "")
        if (not ann_id or ann_id in seen_ids or not msg_id
                or kind not in ("reply", "comment")
                or not isinstance(quote, str) or not 1 <= len(quote.strip()) <= MAX_QUOTE_CHARS
                or not isinstance(comment, str) or len(comment) > MAX_COMMENT_CHARS
                or not isinstance(prefix, str) or len(prefix) > MAX_ANCHOR_CONTEXT_CHARS
                or not isinstance(suffix, str) or len(suffix) > MAX_ANCHOR_CONTEXT_CHARS):
            raise error_cls("답글·주석 메타데이터가 올바르지 않습니다.")
        seen_ids.add(ann_id)
        entry = {
            "id": ann_id,
            "kind": kind,
            "message_id": msg_id,
            "quote": quote.strip(),
            "comment": comment.strip(),
        }
        if prefix:
            entry["prefix"] = prefix
        if suffix:
            entry["suffix"] = suffix
        cleaned.append(entry)
    return cleaned


def _blockquote(text):
    lines = (text or "").replace("\r\n", "\n").split("\n")
    return "\n".join("> " + line for line in lines)


def format_annotations_for_model(content, annotations):
    """Combine structured reply/comment annotations with user message text for model input."""
    base = (content or "").strip()
    if not annotations:
        return content or ""

    # Single plain quote reply (no separate inline comment text): concise reply format
    if len(annotations) == 1 and annotations[0].get("kind") == "reply" and not (annotations[0].get("comment") or "").strip():
        ann = annotations[0]
        header = "[Replying to Quoted Excerpt from Previous Assistant Response]"
        quote_block = _blockquote(ann.get("quote", ""))
        parts = [header, quote_block]
        if base:
            parts.append("")
            parts.append(base)
        return "\n".join(parts)

    lines = ["[User Reply & Inline Annotations on Previous Assistant Response]"]
    for idx, ann in enumerate(annotations, 1):
        kind_label = "Inline Comment" if ann.get("kind") == "comment" else "Quoted Reply"
        lines.append(f"{idx}. [{kind_label}]")
        quote = (ann.get("quote") or "").strip()
        if quote:
            lines.append("   Quoted excerpt:")
            for qline in quote.replace("\r\n", "\n").split("\n"):
                lines.append("   > " + qline)
        comment = (ann.get("comment") or "").strip()
        if comment:
            lines.append(f"   Instruction: {comment}")
        lines.append("")

    if base:
        lines.append("[User Message]")
        lines.append(base)
    else:
        lines.append("Please address the inline annotation instruction(s) above directly.")
    return "\n".join(lines).strip()


def summarize_annotations_prompt(annotations):
    """Produce a concise plain-text prompt summary when user sent comments without main text."""
    if not annotations:
        return ""
    snippets = []
    for ann in annotations[:5]:
        comment = (ann.get("comment") or "").strip()
        quote = (ann.get("quote") or "").strip()
        if comment:
            snippets.append(comment[:240])
        elif quote:
            snippets.append(quote[:180])
    return " / ".join(snippets)
