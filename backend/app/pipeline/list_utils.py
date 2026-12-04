"""
Shared list-marker normalization utilities for SE and TG content matching and template preservation.
"""
from __future__ import annotations

import re
from typing import Any, Optional

# Leading bullet symbols or explicit numbered/lettered/roman list markers followed by whitespace.
# Requires delimiter (., ), or enclosing parens) for alphanumeric markers so prose ("I think", "a dog")
# and numbers/negatives ("-5", "1.5") are never stripped.
_LEADING_LIST_MARKER_RE = re.compile(
    r"^(?:"
    r"[•●○▪▫■□‣⁃–—\-\*★☆\u2022\u25cf\u25cb\u25aa\u2013\u2014]"
    r"|\(\s*(?:\d{1,3}|[ivxlcdmIVXLCDM]{1,6}|[a-zA-Z])\s*\)"
    r"|(?:\d{1,3}|[ivxlcdmIVXLCDM]{1,6}|[a-zA-Z])[.)]"
    r")\s+"
)
_TRAILING_BULLET_RE = re.compile(r"\s+[•●○▪▫■□‣⁃★☆\u2022\u25cf\u25cb\u25aa]\s*$")

_LIST_STYLE_HINT_RE = re.compile(
    r"(bullet|list|blfirst|bllast|blmid|nll|nlf|number\s*list|starred)",
    re.IGNORECASE,
)


def strip_list_markers(text: str) -> str:
    """
    Remove leading and trailing bullet/numbering list markers from each line while
    preserving meaningful symbols and numbers inside the actual content.
    """
    if not text:
        return ""
    out_lines: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        # Strip up to 2 nested leading markers (e.g., "• (a) Item")
        for _ in range(2):
            stripped = _LEADING_LIST_MARKER_RE.sub("", line, count=1)
            if stripped == line:
                break
            line = stripped.strip()
        line = _TRAILING_BULLET_RE.sub("", line).strip()
        if line:
            out_lines.append(line)
    return "\n".join(out_lines)


def has_list_marker(text: str) -> bool:
    """Return True if text begins with a recognized bullet or numbered list marker."""
    if not text:
        return False
    return bool(_LEADING_LIST_MARKER_RE.match(text.strip()))


def normalize_for_match(text: str) -> str:
    """Normalize text for content matching: strip list markers, collapse whitespace, lowercase."""
    cleaned = strip_list_markers(text)
    return re.sub(r"\s+", " ", cleaned).strip().lower()


def is_template_list_style(
    style_name: str = "",
    style_id: str = "",
    psr_el: Optional[Any] = None,
    list_style_ids: Optional[set[str]] = None,
) -> bool:
    """Return True when a template paragraph/slot uses a bulleted or numbered list style."""
    if list_style_ids and style_id in list_style_ids:
        return True
    combined = f"{style_name} {style_id}"
    if _LIST_STYLE_HINT_RE.search(combined):
        return True
    if psr_el is not None:
        btype = psr_el.get("BulletsAndNumberingListType", "")
        if btype and btype != "NoList":
            return True
    return False
