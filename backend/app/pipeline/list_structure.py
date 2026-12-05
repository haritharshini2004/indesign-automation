"""
Structure-based list detection for extracted PDF text blocks.

Why this exists
---------------
Lists used to be detected with a single text regex (``^([•-*]|\\d+[.)]|[a-z][.)])\\s+``). That is wrong in
both directions on real publisher PDFs:

* False negatives - bullets drawn with symbol fonts (Wingdings, Zapf Dingbats, private-use or control
  glyphs such as ``\\x84`` / ``\\x07``), en-dash sub-bullets, and bullets emitted as a *separate* text
  block/line next to the item text were never recognised, so real lists became plain paragraphs.
* False positives - sentences that merely start with ``"A. Smith"``, ``"2024. The ..."`` or a wrapped
  line beginning ``"2) listen ..."`` were turned into list items.
* Items were split/merged wrongly because wrapped continuation lines were treated as new paragraphs.

This module decides using *evidence from geometry and fonts* (marker glyph / font, marker-to-text gap,
hanging indent, numbering sequence, run of siblings) and annotates blocks with ``list_kind``,
``list_marker``, ``list_level`` and ``list_group_id``. Blocks that merely look like lists but fail the
evidence checks are explicitly stamped ``list_detected = False`` so later regex fallbacks cannot
promote them again.

Nothing here is specific to one document: thresholds are relative to font size.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from app.pipeline.ir import BBox, DocumentBlock, TextSpan

# --------------------------------------------------------------------------------------------------
# Marker vocabulary
# --------------------------------------------------------------------------------------------------
BULLET_CHARS = set("•●○◦▪▫■□‣⁃∙·◾◽▶►✓✔✗✘☐☑☒❍❏❑❖➢➤")
DASH_CHARS = set("–—-‒―")
SYMBOL_FONT_RE = re.compile(r"wingding|webding|zapf|dingbat|symbol|bullet|ornament|fontawesome", re.I)

# numbered / lettered / roman markers: "1." "2)" "(a)" "iv." "B."
_NUM_MARKER_RE = re.compile(
    r"^(?P<m>\(\s*(?:\d{1,3}|[a-zA-Z]|[ivxlcdmIVXLCDM]{1,6})\s*\)"
    r"|(?:\d{1,3}|[a-zA-Z]|[ivxlcdmIVXLCDM]{1,6})[.)])"
    r"(?P<gap>\t|\s+|$)"
)
_ROMAN_RE = re.compile(r"^[ivxlcdm]+$", re.I)

KIND_BULLET = "bullet"
KIND_DASH = "dash"
KIND_NUMBER = "number"
KIND_ALPHA = "alpha"
KIND_ROMAN = "roman"
KIND_CHECK = "checkbox"
CHECK_CHARS = set("☐❏❑□☑☒✓✔")


def _is_symbol_glyph(ch: str) -> bool:
    cp = ord(ch)
    return (
        ch in BULLET_CHARS
        or 0xE000 <= cp <= 0xF8FF            # private use (Wingdings/Symbol remaps)
        or (cp < 0x20 and ch not in "\t\n\r")  # control glyphs from symbol encodings (e.g. \x07)
        or 0x7F <= cp <= 0x9F                 # C1 controls (e.g. Wingdings 0x84 bullet)
    )


@dataclass
class _Line:
    text: str
    x0: float
    x1: float
    y0: float
    y1: float
    size: float
    spans: list[TextSpan]
    block_idx: int
    # marker information (filled by _detect_marker)
    marker: Optional[str] = None
    kind: Optional[str] = None
    strong: bool = False            # marker carries its own evidence (symbol glyph, tab/gap, ...)
    raw_strong: bool = False        # strength before heading-role demotion
    body: str = ""                  # text without the marker
    text_x0: float = 0.0            # x where the item body starts (hanging indent anchor)
    marker_only: bool = False
    seq_value: Optional[int] = None
    first_in_block: bool = False
    is_continuation_candidate: bool = False
    removed: bool = False


# --------------------------------------------------------------------------------------------------
# Line construction
# --------------------------------------------------------------------------------------------------
def _bbox_of(spans: list[TextSpan]) -> Optional[tuple[float, float, float, float]]:
    xs0, ys0, xs1, ys1 = [], [], [], []
    for s in spans:
        if s.bbox is None:
            continue
        xs0.append(s.bbox.x0); ys0.append(s.bbox.y0); xs1.append(s.bbox.x1); ys1.append(s.bbox.y1)
    if not xs0:
        return None
    return min(xs0), min(ys0), max(xs1), max(ys1)


def _spans_to_lines(spans: list[TextSpan], block_idx: int) -> list[_Line]:
    """Group spans into visual lines by vertical overlap, ordered left-to-right."""
    placed = [s for s in spans if s.bbox is not None and s.text != ""]
    placed.sort(key=lambda s: ((s.bbox.y0 + s.bbox.y1) / 2.0, s.bbox.x0))
    groups: list[list[TextSpan]] = []
    for s in placed:
        mid = (s.bbox.y0 + s.bbox.y1) / 2.0
        tol = max(2.0, 0.45 * (s.font_size or 10.0))
        if groups:
            last = groups[-1]
            lmid = sum((t.bbox.y0 + t.bbox.y1) / 2.0 for t in last) / len(last)
            if abs(mid - lmid) <= tol:
                last.append(s)
                continue
        groups.append([s])
    lines: list[_Line] = []
    for g in groups:
        g.sort(key=lambda s: s.bbox.x0)
        bb = _bbox_of(g)
        if bb is None:
            continue
        text = ""
        prev_x1: Optional[float] = None
        for s in g:
            if prev_x1 is not None and s.bbox.x0 - prev_x1 > 0.18 * (s.font_size or 10.0) and not text.endswith((" ", "\t")) and not s.text.startswith((" ", "\t")):
                text += " "
            text += s.text
            prev_x1 = s.bbox.x1
        size = max((s.font_size or 10.0) for s in g)
        lines.append(_Line(text=text.replace("\xa0", " "), x0=bb[0], x1=bb[2], y0=bb[1], y1=bb[3], size=size, spans=g, block_idx=block_idx))
    return lines


# --------------------------------------------------------------------------------------------------
# Marker detection
# --------------------------------------------------------------------------------------------------
def _classify_numbered(marker: str) -> tuple[str, Optional[int]]:
    core = marker.strip("().) ").strip()
    if core.isdigit():
        return KIND_NUMBER, int(core)
    if len(core) == 1 and core.isalpha():
        # a single "i"/"v"/"x" is ambiguous; sequence validation resolves it, default alpha
        return KIND_ALPHA, ord(core.lower()) - ord("a") + 1
    if _ROMAN_RE.match(core):
        val = 0
        prev = 0
        vals = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}
        for ch in reversed(core.lower()):
            v = vals[ch]
            val = val - v if v < prev else val + v
            prev = max(prev, v)
        return KIND_ROMAN, val
    return KIND_ALPHA, None


def _detect_marker(line: _Line) -> None:
    """Populate marker fields on ``line`` (only structural facts; validation happens later)."""
    raw = line.text
    stripped = raw.lstrip()
    if not stripped:
        return
    first_span = next((s for s in line.spans if s.text.strip()), None)
    if first_span is None:
        return
    ch = stripped[0]
    sym_font = bool(SYMBOL_FONT_RE.search(first_span.font_name or ""))
    size = line.size or 10.0

    def set_marker(marker: str, kind: str, strong: bool, rest: str) -> None:
        line.marker, line.kind, line.strong = marker, kind, strong
        line.body = rest.strip()
        line.marker_only = not line.body
        # x where body text starts: first span after marker that carries text
        body_x = line.x1
        seen_marker = False
        for s in line.spans:
            t = s.text
            if not seen_marker:
                mk = marker.strip() if marker else ""
                if mk and mk in t:
                    # marker lives in this span; body starts here if there is more text in it
                    after = t.split(mk, 1)[1]
                    if after.strip() and s.bbox is not None:
                        # estimate: proportional position of the first body char inside the span
                        frac = (len(t) - len(after.lstrip())) / max(1, len(t))
                        body_x = s.bbox.x0 + frac * s.bbox.width
                        break
                    seen_marker = True
                    continue
            else:
                if t.strip() and s.bbox is not None:
                    body_x = s.bbox.x0
                    break
        line.text_x0 = body_x if not line.marker_only else line.x1

    # 1) symbol-font / glyph bullets ---------------------------------------------------------------
    if _is_symbol_glyph(ch) and (sym_font or ch in BULLET_CHARS or ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F or ord(ch) >= 0xE000):
        rest = stripped[1:]
        # require that it is a *marker* and not a glyph embedded in text: a bullet glyph is its own token
        if rest == "" or rest[0] in " \t\xa0" or sym_font or ch in BULLET_CHARS:
            fname = (first_span.font_name or "").lower()
            is_check = ch in CHECK_CHARS or ("wingdings2" in fname.replace(" ", "").replace("-", "") and ord(ch) == 0xF097)
            set_marker(ch, KIND_CHECK if is_check else KIND_BULLET, True, rest)
            return

    # 2) dash markers ("– item", "- item") ---------------------------------------------------------
    if ch in DASH_CHARS:
        rest = stripped[1:]
        if rest[:1] in (" ", "\t", "\xa0") or rest == "":
            set_marker(ch, KIND_DASH, rest[:1] == "\t" or rest == "", rest)
            return

    # 3) numbered / lettered / roman ---------------------------------------------------------------
    m = _NUM_MARKER_RE.match(stripped)
    if m:
        marker = m.group("m")
        gap = m.group("gap")
        rest = stripped[m.end():]
        kind, val = _classify_numbered(marker)
        strong = ("\t" in gap) or (rest == "")
        # separate span for the marker (publisher hanging-indent construction) also counts as strong
        if not strong and len(line.spans) > 1:
            first = line.spans[0]
            if first.text.strip().rstrip(".)") == marker.rstrip(".)") and line.spans[1].bbox is not None and first.bbox is not None:
                if line.spans[1].bbox.x0 - first.bbox.x1 > 0.45 * size:
                    strong = True
        set_marker(marker, kind, strong, rest)
        line.seq_value = val


# --------------------------------------------------------------------------------------------------
# Validation helpers
# --------------------------------------------------------------------------------------------------
def _seq_ok(a: Optional[_Line], b: Optional[_Line]) -> bool:
    """True when two numbered markers are consecutive (1,2 / a,b / i,ii) and aligned."""
    if a is None or b is None or a.seq_value is None or b.seq_value is None:
        return False
    if a.kind != b.kind and not ({a.kind, b.kind} <= {KIND_ALPHA, KIND_ROMAN}):
        return False
    return b.seq_value == a.seq_value + 1 and abs(a.x0 - b.x0) <= 4.0


@dataclass
class _Item:
    marker_line: _Line
    lines: list[_Line] = field(default_factory=list)   # item lines incl. the marker line (merged)
    kind: str = KIND_BULLET
    marker: str = ""
    text_x0: float = 0.0


def _same_baseline(a: _Line, b: _Line) -> bool:
    ma, mb = (a.y0 + a.y1) / 2.0, (b.y0 + b.y1) / 2.0
    return abs(ma - mb) <= max(2.5, 0.5 * min(a.size, b.size))


# --------------------------------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------------------------------
# Size-based heading roles are eligible too: student-facing body text set at 14pt is classified heading_1 by
# font size alone, and bullet/number items must not be lost to that. Bullet glyphs are always conclusive; numbered
# and dash markers inside heading-classed blocks additionally need sibling/sequence evidence (see below), so a
# genuine numbered section heading ("1. Introduction") stays a heading.
_HEADING_ROLES = {"heading_1", "heading_2", "heading_3"}
_ELIGIBLE_ROLES = {"paragraph", "list_item", "footnote"} | _HEADING_ROLES


def structure_lists(blocks: list[DocumentBlock]) -> list[DocumentBlock]:
    """
    Detect lists in one page's blocks and return a new block list in which

    * confirmed list items are separate blocks with ``role='list_item'`` plus ``list_kind``,
      ``list_marker``, ``list_level`` and a shared ``list_group_id`` per list run;
    * wrapped continuation lines are merged into their item (also across PDF text blocks);
    * marker-only fragments ("•" in its own block) are re-joined with their item text;
    * blocks that looked like list items but fail evidence checks are reverted to ``paragraph``
      (or a heading role) and stamped ``list_detected=False``.
    """
    if not blocks:
        return blocks

    # ---- 1. visual lines per eligible block ---------------------------------------------------
    block_lines: dict[int, list[_Line]] = {}
    for bi, blk in enumerate(blocks):
        if blk.role not in _ELIGIBLE_ROLES or not blk.spans or blk.table is not None:
            continue
        lines = _spans_to_lines(blk.spans, bi)
        if not lines:
            continue
        for li, ln in enumerate(lines):
            ln.first_in_block = li == 0
            _detect_marker(ln)
            if blk.role in _HEADING_ROLES and ln.kind not in (KIND_BULLET, KIND_CHECK, None):
                ln.raw_strong = ln.strong
                ln.strong = False          # needs sequence / sibling evidence to beat "numbered heading"
        block_lines[bi] = lines

    if not any(ln.marker for lns in block_lines.values() for ln in lns) and not any(
        b.role == "list_item" for b in blocks
    ):
        _stamp_not_list(blocks)
        return blocks

    # ---- 2. re-join marker-only lines with the text line on the same baseline ------------------
    all_lines = [ln for bi in sorted(block_lines) for ln in block_lines[bi]]
    for ln in all_lines:
        if ln.marker and ln.marker_only and not ln.removed:
            cands = [
                o for o in all_lines
                if o is not ln and not o.removed and not o.marker_only and _same_baseline(ln, o)
                and o.x0 >= ln.x1 - 1.0 and (o.x0 - ln.x1) <= 6.0 * max(ln.size, 8.0)
            ]
            # a candidate that is itself a marker line (e.g. "1." next to a "2.") is not body text
            cands = [o for o in cands if not (o.marker and o.strong and o.block_idx != ln.block_idx and o.marker_only)]
            if cands:
                tgt = min(cands, key=lambda o: o.x0)
                if tgt.marker and tgt.kind in (KIND_DASH,) and not tgt.strong:
                    tgt.marker = None      # a dash that starts the body is just text
                if tgt.marker and tgt.strong:
                    continue                # already has its own marker; leave both alone
                tgt.marker, tgt.kind, tgt.strong = ln.marker, ln.kind, True if ln.kind == KIND_BULLET or "\t" in ln.text else ln.strong
                tgt.body = tgt.text.strip()
                tgt.text_x0 = tgt.x0
                tgt.x0_marker = ln.x0  # type: ignore[attr-defined]
                tgt.seq_value = ln.seq_value
                ln.removed = True
                tgt.marker_x0 = ln.x0  # type: ignore[attr-defined]

    # ---- 3. walk lines in reading order and build items / plain segments -----------------------
    # segments: ("item", _Item, orig_block_idx) | ("text", [lines], orig_block_idx)
    segments: list[tuple[str, object, int]] = []
    items: list[_Item] = []
    cur_item: Optional[_Item] = None
    cur_text: Optional[list[_Line]] = None

    def close_all() -> None:
        nonlocal cur_item, cur_text
        cur_item = None
        cur_text = None

    prev_line: Optional[_Line] = None
    prev_blk = -1
    for bi in range(len(blocks)):
        blk = blocks[bi]
        lines = [ln for ln in block_lines.get(bi, []) if not ln.removed]
        if bi not in block_lines:
            close_all()
            segments.append(("passthru", blk, bi))
            prev_line = None
            continue
        if not lines:
            close_all()
            prev_line = None
            continue
        for ln in lines:
            marker_x = getattr(ln, "marker_x0", ln.x0)
            if ln.marker:
                cur_text = None
                cur_item = _Item(
                    marker_line=ln, lines=[ln], kind=ln.kind or KIND_BULLET, marker=ln.marker, text_x0=ln.text_x0 or ln.x0
                )
                setattr(cur_item, "marker_x0", marker_x)
                items.append(cur_item)
                segments.append(("item", cur_item, bi))
            else:
                gap = (ln.y0 - prev_line.y1) if prev_line is not None else 999.0
                is_cont = (
                    cur_item is not None
                    and prev_line is not None
                    and gap <= max(0.9 * ln.size, 4.0)
                    and ln.x0 >= cur_item.text_x0 - 0.6 * ln.size   # hanging indent (or flush with text)
                    and ln.x0 < cur_item.text_x0 + 1.5 * ln.size + (cur_item.text_x0 - getattr(cur_item, "marker_x0", cur_item.text_x0))
                )
                if is_cont:
                    cur_item.lines.append(ln)
                else:
                    cur_item = None
                    if cur_text is None or (prev_line is not None and prev_blk != bi):
                        cur_text = []
                        segments.append(("text", cur_text, bi))
                    cur_text.append(ln)
            prev_line = ln
            prev_blk = bi

    # ---- 4. validate markers that carry no evidence of their own -------------------------------
    item_list: list[_Item] = [s_[1] for s_ in segments if s_[0] == "item"]  # type: ignore[misc]

    def _near(a: _Item, b: _Item) -> bool:
        """b starts right after a ends (same list, not a distant coincidence)."""
        gap = b.marker_line.y0 - a.lines[-1].y1
        return -2.0 <= gap <= 2.6 * max(a.marker_line.size, 8.0)

    def _adjacent(idx: int, step: int) -> bool:
        """The item immediately before/after (any level) is vertically adjacent: sub-items between two siblings
        do not make the siblings 'distant'."""
        k = idx + step
        if not (0 <= k < len(item_list)):
            return False
        a, b = (item_list[k], item_list[idx]) if step < 0 else (item_list[idx], item_list[k])
        return _near(a, b)

    def _sibling(idx: int, step: int) -> Optional[_Item]:
        """Nearest item at the SAME indent in direction ``step`` (deeper items are skipped, a shallower one ends the list)."""
        me = item_list[idx]
        x = getattr(me, "marker_x0", me.marker_line.x0)
        k = idx + step
        while 0 <= k < len(item_list):
            other = item_list[k]
            ox = getattr(other, "marker_x0", other.marker_line.x0)
            if other.marker_line.marker is None:
                k += step
                continue
            if abs(ox - x) <= 4.0:
                return other
            if ox < x - 4.0:
                return None
            k += step
        return None

    accepted: set[int] = set()
    for idx, it in enumerate(item_list):
        ml = it.marker_line
        if ml.marker is None:
            continue
        if ml.strong or it.kind in (KIND_BULLET, KIND_CHECK):
            accepted.add(idx)
            continue
        ok = False
        if it.kind in (KIND_NUMBER, KIND_ALPHA, KIND_ROMAN):
            prev_s, next_s = _sibling(idx, -1), _sibling(idx, +1)
            ok = bool(
                (prev_s is not None and _seq_ok(prev_s.marker_line, ml) and _adjacent(idx, -1))
                or (next_s is not None and _seq_ok(ml, next_s.marker_line) and _adjacent(idx, +1))
            )
            if not ok and len(it.lines) > 1 and it.text_x0 - ml.x0 >= 0.8 * ml.size:
                ok = True                    # hanging indent on the wrapped line
        elif it.kind == KIND_DASH:
            prev_s, next_s = _sibling(idx, -1), _sibling(idx, +1)
            same_kind_neighbor = any(n is not None and n.kind == KIND_DASH for n in (prev_s, next_s))
            hanging = len(it.lines) > 1 and it.text_x0 - ml.x0 >= 0.5 * ml.size
            ok = same_kind_neighbor or hanging or (ml.first_in_block and (ml.text_x0 - ml.x0) >= 0.5 * ml.size)
        if ok:
            accepted.add(idx)
    # a tab-separated marker that was only demoted because its block is heading-classed is accepted when
    # it is nested under an accepted parent item (e.g. "A.<tab>..." under "1.<tab>...")
    for idx, it in enumerate(item_list):
        ml = it.marker_line
        if idx in accepted or ml.marker is None or not getattr(ml, "raw_strong", False) or idx == 0:
            continue
        px = getattr(item_list[idx - 1], "marker_x0", item_list[idx - 1].marker_line.x0)
        mx = getattr(it, "marker_x0", ml.x0)
        if (idx - 1) in accepted and mx > px + 4.0 and _near(item_list[idx - 1], it):
            accepted.add(idx)
            continue
        # a numbered question / statement ("5.<tab>Which statement best ...?") is not a heading: headings are
        # short noun phrases, items read as sentences (end punctuation, fill-in blanks or long text)
        body_txt = (ml.body or "").strip()
        if it.kind in (KIND_NUMBER, KIND_ALPHA, KIND_ROMAN) and (
            re.search(r"[?.!:]\s*(\([^)]*\))?\s*$", body_txt) or "___" in body_txt or len(body_txt.split()) >= 9
        ):
            accepted.add(idx)
    for idx, it in enumerate(item_list):
        if idx not in accepted and it.marker_line.marker is not None:
            it.marker_line.marker = None
            it.marker_line.kind = None
            it.kind = ""
    # ---- 5. levels / groups --------------------------------------------------------------------
    out: list[DocumentBlock] = []
    used_ids: set[str] = set()
    run_items: list[tuple[_Item, DocumentBlock]] = []
    group_counter = 0

    def emit_block(src: DocumentBlock, role: str, lines: list[_Line], marker: Optional[str], kind: Optional[str], suffix: str) -> DocumentBlock:
        spans: list[TextSpan] = [s for ln in lines for s in ln.spans]
        bb = _bbox_of(spans) or (src.bbox.x0, src.bbox.y0, src.bbox.x1, src.bbox.y1)
        src_lines = src.text.split("\n")
        use_src_text = len(blocks_line_count.get(id(src), [])) == len(src_lines) and len(src_lines) > 0
        if use_src_text:
            # keep text exactly as extracted (fractions regrouped) when the line structure is unchanged
            idxs = [blocks_line_count[id(src)].index(id(ln)) for ln in lines if id(ln) in blocks_line_count[id(src)]]
            text_lines = [src_lines[i] for i in idxs] if len(idxs) == len(lines) else [ln.text for ln in lines]
        else:
            text_lines = [ln.text for ln in lines]
        parts = [t.strip() for t in text_lines if t.strip()]
        body = ""
        for part in parts:
            # a line ending "letter-" continues the word/compound on the next line: no space inserted
            body += part if (body and re.search(r"[A-Za-z]-$", body) and part[:1].isalpha()) else (" " + part if body else part)
        body = re.sub(r"\s+", " ", body).strip()
        if marker:
            # canonical marker + single space; body starts after the marker
            body = _strip_marker_prefix(body, marker)
            marker = canonical_marker(marker, kind)
            text = f"{marker} {body}".strip()
        else:
            text = "\n".join(t for t in text_lines)
        new_id = src.block_id if src.block_id not in used_ids else f"{src.block_id}_{suffix}"
        used_ids.add(new_id)
        nb = src.model_copy(deep=True)
        nb.block_id = new_id
        nb.role = role  # type: ignore[assignment]
        nb.text = text
        nb.spans = spans
        nb.bbox = BBox(x0=bb[0], y0=bb[1], x1=bb[2], y1=bb[3])
        nb.list_marker = marker
        nb.list_kind = kind
        nb.list_text_indent = round(text_x0_of(lines[0]), 2) if marker else None
        nb.list_detected = True if marker else False
        if marker:
            nb.measured_indent = round(getattr(lines[0], "marker_x0", lines[0].x0), 2)
        return nb

    # map original block -> its _Line ids (for text reuse)
    blocks_line_count: dict[int, list[int]] = {}
    for bi, lns in block_lines.items():
        blocks_line_count[id(blocks[bi])] = [id(ln) for ln in lns]
        # removed marker-only lines break the 1:1 line mapping; handled by the fallback in emit_block
        if any(ln.removed for ln in lns):
            blocks_line_count[id(blocks[bi])] = []
    # blocks that gained lines via re-join also break mapping
    for bi, blk in enumerate(blocks):
        if bi in block_lines and len(blocks[bi].text.split("\n")) != len(block_lines[bi]):
            blocks_line_count[id(blk)] = []

    flushed_blocks: set[int] = set()
    seg_iter_idx = 0
    pending_group_blocks: list[DocumentBlock] = []

    for kind_, payload, bi in segments:
        src = blocks[bi]
        if kind_ == "passthru":
            out.append(payload)  # type: ignore[arg-type]
            flushed_blocks.add(bi)
            continue
        seg_iter_idx += 1
        if kind_ == "item":
            it: _Item = payload  # type: ignore[assignment]
            if it.marker_line.marker:
                nb = emit_block(src, "list_item", it.lines, it.marker, it.kind, f"i{seg_iter_idx}")
            else:
                # reverted weak marker: back to plain text with the original (unmodified) lines
                nb = emit_block(src, "paragraph" if src.role == "list_item" else src.role, it.lines, None, None, f"p{seg_iter_idx}")
                nb.role = "paragraph" if src.role in ("list_item", "heading_3") and src.role == "list_item" else src.role
            out.append(nb)
        else:
            lines = payload  # type: ignore[assignment]
            nb = emit_block(src, "paragraph" if src.role == "list_item" else src.role, lines, None, None, f"t{seg_iter_idx}")
            out.append(nb)

    # merge adjacent plain segments that came from the SAME source block and were only split by reverts
    merged: list[DocumentBlock] = []
    for b in out:
        if (
            merged
            and b.list_marker is None
            and merged[-1].list_marker is None
            and b.list_detected is False
            and merged[-1].list_detected is False
            and merged[-1].block_id.split("_")[:3] == b.block_id.split("_")[:3]
            and merged[-1].role == b.role
            and b.role in ("paragraph", "footnote")
            and abs(merged[-1].bbox.x0 - b.bbox.x0) <= 4.0
            and 0.0 <= b.bbox.y0 - merged[-1].bbox.y1 <= max(6.0, 0.8 * b.measured_size)
        ):
            m = merged[-1]
            m.text = (m.text.rstrip() + "\n" + b.text.lstrip()) if "\n" in m.text or "\n" in b.text else (m.text.rstrip() + " " + b.text.lstrip())
            m.spans.extend(b.spans)
            m.bbox = BBox(x0=min(m.bbox.x0, b.bbox.x0), y0=min(m.bbox.y0, b.bbox.y0), x1=max(m.bbox.x1, b.bbox.x1), y1=max(m.bbox.y1, b.bbox.y1))
            continue
        merged.append(b)
    out = merged

    # ---- 6. cross-block continuation: wrapped item text emitted as a separate PDF block --------
    # The continuation need not be adjacent in reading order (margin call-outs may sit in between), so
    # look for the list item that ends directly above it in the same hanging-indent column.
    joined: list[DocumentBlock] = []
    for b in out:
        target: Optional[DocumentBlock] = None
        if b.role == "paragraph" and b.list_marker is None and b.spans:
            for prev in reversed(joined[-14:]):
                if prev.role != "list_item" or prev.page_number != b.page_number:
                    continue
                text_x0 = prev.list_text_indent if prev.list_text_indent is not None else _body_x0(prev)
                gap = b.bbox.y0 - prev.bbox.y1
                if (
                    text_x0 is not None
                    and abs(b.bbox.x0 - text_x0) <= 6.0
                    and -1.0 <= gap <= max(0.5 * prev.measured_size, 3.0)
                    and abs(b.measured_size - prev.measured_size) <= 0.8
                ):
                    target = prev
                    break
        if target is not None:
            target.text = (target.text.rstrip() + " " + re.sub(r"\s+", " ", b.text).strip()).strip()
            target.spans.extend(b.spans)
            target.bbox = BBox(
                x0=min(target.bbox.x0, b.bbox.x0), y0=min(target.bbox.y0, b.bbox.y0),
                x1=max(target.bbox.x1, b.bbox.x1), y1=max(target.bbox.y1, b.bbox.y1),
            )
            continue
        joined.append(b)
    out = joined

    # ---- 7. levels + list groups (column aware) -------------------------------------------------
    # A list run = consecutive items in the same column with no same-column non-list block between.
    # Items of other columns / margin call-outs interleaved in reading order must NOT split or merge runs.
    runs: list[list[DocumentBlock]] = []
    for idx, b in enumerate(out):
        if b.role != "list_item":
            continue
        placed = False
        for run in reversed(runs):
            last = run[-1]
            if last.page_number != b.page_number:
                continue
            base_x = min(x.measured_indent for x in run)
            if not (base_x - 4.0 <= b.measured_indent <= base_x + 45.0):
                continue
            gap = b.bbox.y0 - last.bbox.y1
            if gap < -2.0 or gap > max(3.5 * b.measured_size, 28.0):
                continue
            # same-column non-list block physically between them breaks the run
            blocked = any(
                c.role != "list_item" and c.page_number == b.page_number
                and c.bbox.y0 >= last.bbox.y1 - 1.0 and c.bbox.y1 <= b.bbox.y0 + 1.0
                and c.bbox.x0 < b.bbox.x1 and c.bbox.x1 > base_x - 4.0
                and abs(c.bbox.x0 - base_x) <= 45.0
                for c in out
            )
            if blocked:
                continue
            run.append(b)
            placed = True
            break
        if not placed:
            runs.append([b])
    for run in runs:
        xs = sorted({round(b.measured_indent, 0) for b in run})
        clusters: list[float] = []
        for x in xs:
            if not clusters or x - clusters[-1] > 4.0:
                clusters.append(x)
        gid = f"list_{run[0].page_number}_{run[0].block_id}"
        for b in run:
            b.list_level = max(i for i, c in enumerate(clusters) if round(b.measured_indent, 0) >= c - 4.0)
            b.list_group_id = gid

    # ---- 8. a block the caller already classified as list_item but we could not confirm ---------
    for b in out:
        if b.role == "list_item" and b.list_detected is None:
            b.role = "paragraph"  # type: ignore[assignment]
            b.list_detected = False
    _stamp_not_list(out)
    return out


def _stamp_not_list(blocks: list[DocumentBlock]) -> None:
    """Structure analysis ran: everything not confirmed as a list item is explicitly NOT a list.

    Later text-regex fallbacks (clean.py) check ``list_detected is not None`` and leave such blocks alone,
    so "2024. The program ..." or "A. Smith ..." can never be promoted to a bullet again.
    """
    for b in blocks:
        if b.list_detected is None and b.role != "list_item":
            b.list_detected = False


def canonical_marker(marker: str, kind: Optional[str]) -> str:
    """Symbol-font glyphs (control / private-use codes such as \\x84) are not portable text: emit a real bullet."""
    if kind == KIND_BULLET and len(marker) == 1 and (ord(marker) < 0x20 or 0x7F <= ord(marker) <= 0x9F or ord(marker) >= 0xE000):
        return "•"
    if kind == KIND_CHECK and len(marker) == 1 and (ord(marker) < 0x20 or 0x7F <= ord(marker) <= 0x9F or ord(marker) >= 0xE000):
        return "☐"
    return marker


def text_x0_of(line: '_Line') -> float:
    return line.text_x0 or line.x0


def _strip_marker_prefix(text: str, marker: str) -> str:
    t = text.lstrip()
    if t.startswith(marker):
        t = t[len(marker):]
    return t.lstrip(" \t")


def _body_x0(item_block: DocumentBlock) -> Optional[float]:
    """x coordinate where the item's body text starts (after the marker)."""
    spans = [s for s in item_block.spans if s.bbox is not None and s.text.strip()]
    if not spans:
        return None
    first_line_y = min((s.bbox.y0 + s.bbox.y1) / 2.0 for s in spans)
    row = sorted(
        [s for s in spans if abs((s.bbox.y0 + s.bbox.y1) / 2.0 - first_line_y) <= max(2.5, 0.5 * (s.font_size or 10.0))],
        key=lambda s: s.bbox.x0,
    )
    if len(row) >= 2:
        return row[1].bbox.x0 if len(row[0].text.strip()) <= 4 else None
    return None


def restore_marker_prefix(blk: DocumentBlock) -> None:
    """
    Re-assert the canonical marker prefix on a confirmed list item whose text was rebuilt from raw spans
    (e.g. after inline-math regrouping), so symbol-font glyphs such as ``\\x84`` never reach the output.
    """
    if not (blk.list_detected and blk.list_marker and blk.role == "list_item"):
        return
    marker = blk.list_marker
    # a list item is ONE paragraph: wrapped lines become spaces (never separate paragraphs)
    t = re.sub(r"[ \t]*\n[ \t]*", " ", blk.text).lstrip()
    if t.startswith(marker + " ") or t == marker:
        blk.text = t
        return
    body = t
    # drop whatever glyph / raw marker the rebuild left at the start
    if body and (_is_symbol_glyph(body[0]) or body[0] in DASH_CHARS):
        body = body[1:]
    elif body.startswith(marker):
        body = body[len(marker):]
    blk.text = f"{marker} {body.lstrip(' \t')}".strip()


def drop_marker_from_spans(spans: list[TextSpan], marker: str) -> list[TextSpan]:
    """Return ``spans`` without the leading list marker (glyph / number / dash) and the gap after it."""
    out: list[TextSpan] = []
    done = False
    for sp in spans:
        if done:
            if not out and sp.text != sp.text.lstrip(" \t\xa0"):
                sp = sp.model_copy(deep=True)
                sp.text = sp.text.lstrip(" \t\xa0")      # gap between marker and body
            out.append(sp)
            continue
        t = sp.text.lstrip(" \t\xa0")
        if t == "":
            continue                                    # whitespace before / after the marker
        stripped = None
        if t[0] == marker[:1] or _is_symbol_glyph(t[0]) or t[0] in DASH_CHARS or t[0] in BULLET_CHARS:
            m = _NUM_MARKER_RE.match(t)
            stripped = t[len(m.group("m")):] if (m and marker and marker[0].isalnum() or (m and marker.startswith("("))) else t[1:]
        if stripped is None:
            out.append(sp)
            done = True
            continue
        done = True
        rest = stripped.lstrip(" \t\xa0")
        if rest:
            ns = sp.model_copy(deep=True)
            ns.text = rest
            out.append(ns)
    return out or spans
