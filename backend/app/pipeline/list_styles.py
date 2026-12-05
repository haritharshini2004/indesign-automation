"""
Pick an existing template paragraph style for a detected list item (kind + nesting level).

The template is the source of truth: only styles that already exist in the catalog and that really are
list styles (``BulletsAndNumberingListType`` = BulletList / NumberedList) are considered. Nothing is
invented, and non-list styles are never returned for a list item.
"""
from __future__ import annotations

import re
from typing import Any, Optional

_LEVEL_RE = re.compile(r"\(?\s*(?:lvl|level|l)\s*([1-9])\b", re.I)
_PENALTY_RE = re.compile(r"table|small|lead[- ]?in|anno|column", re.I)


def _name_level(name: str) -> Optional[int]:
    m = _LEVEL_RE.search(name)
    return int(m.group(1)) - 1 if m else None


def style_is_list(entry: dict[str, Any]) -> bool:
    return str(entry.get("list_type", "NoList")) in ("BulletList", "NumberedList")


def style_list_family(name: str, entry: dict[str, Any]) -> Optional[str]:
    lt = str(entry.get("list_type", "NoList"))
    if lt == "NumberedList":
        return "number"
    if lt == "BulletList":
        return "checkbox" if re.search(r"check|box", name, re.I) else "bullet"
    return None


def _kind_family(kind: Optional[str]) -> str:
    if kind in ("number", "alpha", "roman"):
        return "number"
    if kind == "checkbox":
        return "checkbox"
    return "bullet"   # bullet / dash / unknown


def pick_list_style(
    catalog: dict[str, dict[str, Any]],
    kind: Optional[str],
    level: int = 0,
    forbidden: Optional[set[str]] = None,
) -> Optional[str]:
    """Return the catalog style name best matching (kind, level), or None when the template has no list style."""
    forbidden = forbidden or set()
    want = _kind_family(kind)
    cands: list[tuple[str, dict[str, Any], str]] = []
    for name, ent in catalog.items():
        if ent.get("kind") != "para" or name.lower() in forbidden or not style_is_list(ent):
            continue
        fam = style_list_family(name, ent)
        if fam is None:
            continue
        cands.append((name, ent, fam))
    if not cands:
        return None
    # family fallback order: exact family, then bullet<->checkbox, never number<->bullet
    order = {"number": ["number"], "checkbox": ["checkbox", "bullet"], "bullet": ["bullet", "checkbox"]}[want]
    for fam in order:
        pool = [c for c in cands if c[2] == fam]
        if not pool:
            continue
        # prefer plain styles over Table/Small/Lead-in/Anno variants
        plain = [c for c in pool if not _PENALTY_RE.search(c[0])]
        pool = plain or pool
        # level: explicit "(lvl N)" in the name, else rank by left indent
        explicit = [c for c in pool if _name_level(c[0]) == level]
        if explicit:
            explicit.sort(key=lambda c: (bool(re.search(r"last", c[0], re.I)), len(c[0])))
            return explicit[0][0]
        if any(_name_level(c[0]) is not None for c in pool):
            lvls = sorted({_name_level(c[0]) for c in pool if _name_level(c[0]) is not None})
            tgt = min(lvls, key=lambda l: abs(l - level))
            sel = [c for c in pool if _name_level(c[0]) == tgt]
            sel.sort(key=lambda c: (bool(re.search(r"last", c[0], re.I)), len(c[0])))
            return sel[0][0]
        pool.sort(key=lambda c: float(c[1].get("left_indent", 0.0) or 0.0))
        return pool[min(level, len(pool) - 1)][0]
    return None
