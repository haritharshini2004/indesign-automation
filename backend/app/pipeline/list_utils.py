"""
Shared list-marker normalization utilities for SE and TG content matching and template preservation.
"""
from __future__ import annotations

import re
from typing import Any, Optional

# Dashes and asterisks are retained for marker normalization but do not classify a paragraph
# as a list by themselves. Structural detection lives in pdf_analyzer.
_LEADING_LIST_MARKER_RE = re.compile(
    r"^(?:"
    r"[•●○▪▫■□‣⁃–—\-\*★☆\u2022\u25cf\u25cb\u25aa\u2013\u2014\ufffd]"
    r"|\(\s*(?:\d{1,3}|[ivxlcdmIVXLCDM]{1,6}|[a-zA-Z])\s*\)"
    r"|\d{1,3}[.)]"
    r"|[a-zA-Z][)]"
    r")\s+"
)
_TRAILING_BULLET_RE = re.compile(r"\s+[•●○▪▫■□‣⁃★☆\u2022\u25cf\u25cb\u25aa\ufffd]\s*$")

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


def has_explicit_bullet_marker(text: str) -> bool:
    """Recognize graphic bullet glyphs without treating ordinary dashes as bullets."""
    return bool(text and re.match(r"^\s*[•●○▪▫■□‣⁃★☆\u2022\u25cf\u25cb\u25aa]\s+\S", text))


def has_ambiguous_bullet_prefix(text: str) -> bool:
    """Dash/star prefixes require neighboring structural evidence to count as a list."""
    return bool(text and re.match(r"^\s*[-*–—\ufffd]\s+\S", text))


def numbered_list_marker(text: str) -> Optional[tuple[str, int]]:
    """Return an explicit numeric/letter marker; caller verifies sequence and layout."""
    if not text:
        return None
    m = re.match(r"^\s*(\d{1,3})[.)]\s+\S", text)
    if m:
        return ("number", int(m.group(1)))
    m = re.match(r"^\s*\(\s*([ivxlcdmIVXLCDM]{1,6}|[a-zA-Z])\s*\)\s+\S", text)
    if m:
        token = m.group(1)
        if len(token) == 1 and token.isalpha():
            return ("letter", ord(token.lower()) - ord("a") + 1)
        values = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}
        roman = token.lower()
        value = sum(-values[c] if i + 1 < len(roman) and values[c] < values[roman[i + 1]] else values[c] for i, c in enumerate(roman))
        return ("roman", value)
    m = re.match(r"^\s*([a-zA-Z])[)]\s+\S", text)
    if m:
        return ("letter", ord(m.group(1).lower()) - ord("a") + 1)
    return None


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
