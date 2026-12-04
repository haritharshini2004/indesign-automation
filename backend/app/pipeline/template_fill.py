"""
Template-preserving IDML builder (used by BOTH SE and TG modes).

The original template IDML is the single source of truth.  Nothing is rebuilt from PDF coordinates.

  * Every package entry (Styles, Graphic/colours, Fonts, Preferences, MasterSpreads, layers, ...)
    is copied byte-for-byte.  Only Spreads/* and Stories/* that carry content are touched.
  * The PDF content stream is aligned (order-preserving DP) against the template's existing text
    slots (paragraphs, tables, image frames).  A match REPLACES the text inside the template's own
    paragraph / cell / frame, keeping its paragraph style, character style, object style and frame.
  * PDF content with no template counterpart ("additional content") is inserted right after the
    previous matched item, using the template style the matcher chose - never a new style.
  * Template items with no PDF counterpart are first MOVED TO THE END (of their story / page),
    then, only after every PDF word has been verified as placed, DELETED.
  * Allowed adjustments (config template_fill.adjust): frame size/position and frame padding (inset),
    only when needed so that no text is lost to overset.
"""
from __future__ import annotations

import copy
import io
import json
import math
import re
import shutil
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from lxml import etree as ET

from app.pipeline.catalog import load_global_config
from app.pipeline.content_matcher import ROLE_COMPAT, MatchPlan
from app.pipeline.ir import DocumentBlock, DocumentIR, TemplateSpec

NO_CHAR = "CharacterStyle/$ID/[No character style]"
_PAGE_NUM_RE = re.compile(r"^[\s\x18]*$")
_WORD_RE = re.compile(r"[A-Za-z0-9]+")
_BULLET_RE = re.compile(r"^([•\-\*\u2022]|\d+[.)]|[a-zA-Z][.)])\s+")


# --------------------------------------------------------------------------- geometry
def _tf(s: Optional[str]) -> tuple[float, float, float, float, float, float]:
    try:
        v = [float(x) for x in (s or "").split()]
        if len(v) == 6:
            return tuple(v)  # type: ignore[return-value]
    except ValueError:
        pass
    return (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def _apply(m, x: float, y: float) -> tuple[float, float]:
    a, b, c, d, tx, ty = m
    return a * x + c * y + tx, b * x + d * y + ty


def _anchors(el) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    for pp in el.iter("PathPointType"):
        raw = pp.get("Anchor", "")
        try:
            x, y = [float(t) for t in raw.split()]
            pts.append((x, y))
        except ValueError:
            continue
    return pts


def _spread_bbox(el) -> tuple[float, float, float, float]:
    """Frame bbox in spread coordinates (ItemTransform of the frame and of its group ancestors applied)."""
    pts = _anchors(el)
    if not pts:
        return (0.0, 0.0, 0.0, 0.0)
    chain = [el] + [a for a in el.iterancestors() if a.tag in ("Group", "Spread") or a.get("ItemTransform")]
    out = []
    for x, y in pts:
        for node in chain:
            x, y = _apply(_tf(node.get("ItemTransform")), x, y)
        out.append((x, y))
    xs, ys = [p[0] for p in out], [p[1] for p in out]
    return (min(xs), min(ys), max(xs), max(ys))


def _inner_bbox(el) -> tuple[float, float, float, float]:
    pts = _anchors(el)
    if not pts:
        return (0.0, 0.0, 0.0, 0.0)
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


# --------------------------------------------------------------------------- data classes
@dataclass
class Slot:
    kind: str                       # para | table | image
    story_id: str = ""
    el: Any = None                  # PSR (para) / Table (table) / Rectangle (image)
    frame: Any = None               # head TextFrame (para/table) or the Rectangle (image)
    spread_path: str = ""
    spread_idx: int = 0
    key: tuple = ()
    style_id: str = ""
    role: str = "paragraph"
    text: str = ""
    block: Optional[DocumentBlock] = None
    staged: bool = False


@dataclass
class FillReport:
    template_slots: int = 0
    matched: list[dict] = field(default_factory=list)
    inserted_extra: list[dict] = field(default_factory=list)
    template_removed: list[dict] = field(default_factory=list)
    template_kept_unverified: list[dict] = field(default_factory=list)
    unplaced: list[dict] = field(default_factory=list)
    frame_adjustments: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    word_recall: float = 1.0
    deleted_after_verification: bool = False

    def as_dict(self) -> dict:
        return self.__dict__.copy()


# --------------------------------------------------------------------------- helpers
def _words(text: str) -> list[str]:
    return [w.lower() for w in _WORD_RE.findall(text or "")]


def _para_text(psr) -> str:
    return "".join(c.text or "" for c in psr.iter("Content"))


def _is_page_number_para(psr) -> bool:
    if psr.find(".//TextVariableInstance") is not None:
        return True
    return bool(_PAGE_NUM_RE.match(_para_text(psr)))


def _xml_safe(text: str) -> str:
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text or "")


def _normalize_story_paragraphs(story_el) -> None:
    """Split any ParagraphStyleRange spanning several <Br/>-separated paragraphs into one PSR per paragraph."""
    for psr in list(story_el.findall("ParagraphStyleRange")):
        if psr.find(".//Table") is not None:
            continue
        groups: list[list] = [[]]
        for csr in psr.findall("CharacterStyleRange"):
            cur = None
            for child in list(csr):
                if cur is None:
                    cur = ET.Element("CharacterStyleRange", csr.attrib)
                    groups[-1].append(cur)
                cur.append(copy.deepcopy(child))
                if child.tag == "Br":
                    groups.append([])
                    cur = None
        if len([g for g in groups if g]) <= 1:
            continue
        parent = psr.getparent()
        anchor = psr
        for grp in groups:
            if not grp:
                continue
            new = ET.Element("ParagraphStyleRange", psr.attrib)
            for extra in psr:
                if extra.tag == "Properties":
                    new.append(copy.deepcopy(extra))
            for csr in grp:
                new.append(csr)
            anchor.addnext(new)
            anchor = new
        parent.remove(psr)


def _set_para_text(psr, text: str, blk: Optional[DocumentBlock], char_lookup: dict[str, str]) -> None:
    """Replace the visible text of a template paragraph while keeping its PSR / first-CSR attributes."""
    csrs = psr.findall("CharacterStyleRange")
    proto = csrs[0] if csrs else ET.SubElement(psr, "CharacterStyleRange", {"AppliedCharacterStyle": NO_CHAR})
    proto_attrs = dict(proto.attrib)
    for c in csrs:
        psr.remove(c)
    runs: list[tuple[str, dict]] = []
    if blk is not None and blk.spans and len(blk.spans) > 1 and char_lookup:
        for sp in blk.spans:
            attrs = dict(proto_attrs)
            if sp.bold and sp.italic and "bold_italic" in char_lookup:
                attrs["AppliedCharacterStyle"] = char_lookup["bold_italic"]
            elif sp.bold and "bold" in char_lookup:
                attrs["AppliedCharacterStyle"] = char_lookup["bold"]
            elif sp.italic and "italic" in char_lookup:
                attrs["AppliedCharacterStyle"] = char_lookup["italic"]
            runs.append((sp.text, attrs))
    if not runs:
        runs = [(text, proto_attrs)]
    for t, attrs in runs:
        csr = ET.SubElement(psr, "CharacterStyleRange", attrs)
        parts = _xml_safe(t).split("\n")
        for i, part in enumerate(parts):
            c = ET.SubElement(csr, "Content")
            c.text = part
            if i < len(parts) - 1:
                ET.SubElement(csr, "Content").text = "\u2028"
    last = psr.findall("CharacterStyleRange")[-1]
    ET.SubElement(last, "Br")


def _norm_text(blk: DocumentBlock) -> str:
    return (blk.text or "").strip()


class _Ids:
    def __init__(self, used: set[str]):
        self.used = set(used)
        self.n = 0

    def new(self, prefix: str) -> str:
        while True:
            self.n += 1
            cand = f"{prefix}_{self.n}"
            if cand not in self.used:
                self.used.add(cand)
                return cand


# --------------------------------------------------------------------------- core
def fill_template_idml(
    doc_ir: DocumentIR,
    template: TemplateSpec,
    match_plan: MatchPlan,
    stream_blocks: list[DocumentBlock],
    output_idml_path: Path,
    mode: str = "se",
) -> tuple[Optional[Path], list[dict], FillReport]:
    cfg = (load_global_config().get("template_fill") or {})
    min_score = float(cfg.get("min_match_score", 0.55))
    gap_slot = float(cfg.get("skip_template_item_penalty", -0.15))
    gap_block = float(cfg.get("extra_content_penalty", -0.40))
    adjust = cfg.get("adjust", {}) or {}
    slot_order = cfg.get("slot_order", "geometry")
    report = FillReport()

    tpl_path = Path(template.raw_idml_path or "")
    if not (tpl_path.exists() and zipfile.is_zipfile(tpl_path)):
        report.warnings.append("Template is not an IDML package; template fill skipped.")
        return None, [], report

    with zipfile.ZipFile(tpl_path, "r") as zin:
        names = zin.namelist()
        raw = {n: zin.read(n) for n in names if not n.endswith("/")}

    # ---- parse designmap (spread order) + all stories / spreads
    designmap = ET.parse(io.BytesIO(raw["designmap.xml"])) if "designmap.xml" in raw else None
    spread_paths: list[str] = []
    if designmap is not None:
        for el in designmap.getroot():
            if el.tag.endswith("}Spread") and el.get("src") in raw:
                spread_paths.append(el.get("src"))
    for n in sorted(raw):
        if n.startswith("Spreads/") and n.endswith(".xml") and n not in spread_paths:
            spread_paths.append(n)

    stories: dict[str, tuple[str, Any, Any]] = {}      # story self -> (path, tree, Story el)
    for n in raw:
        if n.startswith("Stories/") and n.endswith(".xml"):
            try:
                tree = ET.parse(io.BytesIO(raw[n]))
            except ET.XMLSyntaxError:
                continue
            for st in tree.getroot().iter("Story"):
                if st.get("Self"):
                    stories[st.get("Self")] = (n, tree, st)
    spreads: dict[str, Any] = {}
    for sp in spread_paths:
        try:
            spreads[sp] = ET.parse(io.BytesIO(raw[sp]))
        except ET.XMLSyntaxError:
            report.warnings.append(f"Could not parse {sp}")

    used_ids: set[str] = set()
    for data in raw.values():
        used_ids.update(m.decode("utf-8", "ignore") for m in re.findall(rb'Self="([^"]+)"', data))
    dirty_spreads: set[str] = set()
    ids = _Ids(used_ids)

    # ---- styles lookup (name/size/bold) from the template spec (closed set, never extended)
    styles_by_id = {s.self_id: s for s in template.paragraph_styles}
    plan_style = {m.block_id: m.applied_paragraph_style_id for m in match_plan.matched_blocks}
    plan_obj = {m.block_id: m.applied_object_style_id for m in match_plan.matched_blocks}
    char_lookup: dict[str, str] = {}
    for cs in template.character_styles:
        low = cs.name.lower()
        if "bold" in low and "italic" in low:
            char_lookup["bold_italic"] = cs.self_id
        elif "bold" in low:
            char_lookup["bold"] = cs.self_id
        elif "italic" in low:
            char_lookup["italic"] = cs.self_id

    def _slot_role(style_id: str) -> str:
        from app.pipeline.template_analyzer import _infer_style_role
        st = styles_by_id.get(style_id)
        if st is None:
            return "paragraph"
        return getattr(st, "inferred_role", None) or _infer_style_role(st.name, st.point_size) or "paragraph"

    # ---- collect slots (reading order of the template)
    slots: list[Slot] = []
    frames_by_story: dict[str, list] = {}
    for s_idx, sp_path in enumerate(spread_paths):
        tree = spreads.get(sp_path)
        if tree is None:
            continue
        root = tree.getroot()
        for tf in root.iter("TextFrame"):
            frames_by_story.setdefault(tf.get("ParentStory", ""), []).append((sp_path, tf))
        heads: list[tuple[str, Any]] = []
        for tf in root.iter("TextFrame"):
            if tf.get("PreviousTextFrame", "n") in ("n", "", None):
                heads.append((sp_path, tf))
        for pos, (_, tf) in enumerate(heads):
            sid = tf.get("ParentStory", "")
            if sid not in stories:
                continue
            x0, y0, _, _ = _spread_bbox(tf)
            key = (s_idx, pos) if slot_order == "document" else (s_idx, round(y0 / 12.0), x0)
            st_el = stories[sid][2]
            _normalize_story_paragraphs(st_el)
            for child in st_el:
                if child.tag != "ParagraphStyleRange":
                    continue
                tbl = child.find(".//Table")
                if tbl is not None:
                    slots.append(Slot("table", sid, tbl, tf, sp_path, s_idx, key + (len(slots),), role="table"))
                    continue
                txt = _para_text(child).strip()
                if not txt or _is_page_number_para(child):
                    continue
                sid_style = child.get("AppliedParagraphStyle", "")
                slots.append(Slot("para", sid, child, tf, sp_path, s_idx, key + (len(slots),),
                                  style_id=sid_style, role=_slot_role(sid_style), text=txt))
        for rect in root.iter("Rectangle"):
            if rect.find(".//Image") is not None:
                x0, y0, _, _ = _spread_bbox(rect)
                slots.append(Slot("image", "", rect, rect, sp_path, s_idx, (s_idx, round(y0 / 12.0), x0, len(slots)), role="image"))

    slots.sort(key=lambda s: s.key)
    report.template_slots = len(slots)
    if not any(s.kind in ("para", "table") for s in slots):
        report.warnings.append("Template has no text slots; falling back to the legacy builder.")
        return None, [], report

    # ---- order-preserving alignment (template slots <-> PDF blocks)
    blocks = [b for b in stream_blocks]

    def score(slot: Slot, blk: DocumentBlock) -> Optional[float]:
        if slot.kind == "table":
            return 1.0 if blk.role == "table" else None
        if slot.kind == "image":
            return 1.0 if blk.role == "image" else None
        if blk.role in ("table", "image"):
            return None
        planned = plan_style.get(blk.block_id, "")
        s = 0.0
        if planned and planned == slot.style_id:
            s += 0.6
        elif slot.role in ROLE_COMPAT.get(blk.role, {blk.role}) or blk.role == slot.role:
            s += 0.3
        st = styles_by_id.get(slot.style_id)
        if st is not None:
            size_sim = max(0.0, 1.0 - abs(blk.measured_size - st.point_size) / max(6.0, st.point_size))
            bold_ok = ("bold" in (st.font_style or "").lower()) == bool(blk.measured_bold)
            s += 0.25 * size_sim + (0.1 if bold_ok else 0.0)
        a, b = set(_words(slot.text)), set(_words(blk.text))
        if a and b:
            s += 0.05 * len(a & b) / len(a | b)
        return round(s, 4) if s >= min_score else None

    n, m = len(slots), len(blocks)
    NEG = -1e9
    dp = [[0.0] * (m + 1) for _ in range(n + 1)]
    bp = [[0] * (m + 1) for _ in range(n + 1)]   # 1 = match, 2 = skip slot, 3 = skip block
    for i in range(1, n + 1):
        dp[i][0], bp[i][0] = dp[i - 1][0] + gap_slot, 2
    for j in range(1, m + 1):
        dp[0][j], bp[0][j] = dp[0][j - 1] + gap_block, 3
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            best, how = dp[i - 1][j] + gap_slot, 2
            alt = dp[i][j - 1] + gap_block
            if alt > best:
                best, how = alt, 3
            sc = score(slots[i - 1], blocks[j - 1])
            if sc is not None and dp[i - 1][j - 1] + sc > best:
                best, how = dp[i - 1][j - 1] + sc, 1
            dp[i][j], bp[i][j] = best, how
    pairs: dict[int, int] = {}          # block idx -> slot idx
    i, j = n, m
    while i > 0 or j > 0:
        how = bp[i][j]
        if how == 1:
            pairs[j - 1] = i - 1
            i, j = i - 1, j - 1
        elif how == 2:
            i -= 1
        else:
            j -= 1

    # ---- apply: matched -> replace text; extra -> insert after cursor
    source_map: list[dict] = []
    touched_stories: set[str] = set()
    cursor = None                       # last placed PSR (text) element
    first_matched_para = None
    placed_texts: list[str] = []
    image_blocks_unplaced: list[DocumentBlock] = []
    any_table_proto = next((s.el for s in slots if s.kind == "table"), None)

    link_dir_files: dict[str, bytes] = {}

    def _record(blk, slot_or_none, frame_id, extra=False):
        sp_i = slot_or_none.spread_idx + 1 if slot_or_none is not None else 1
        source_map.append({"pdf_page": blk.page_number, "block_id": blk.block_id, "indd_page": sp_i, "frame_id": frame_id})

    def _proto_psr_for(blk: DocumentBlock):
        want = plan_style.get(blk.block_id, "")
        for s in slots:
            if s.kind == "para" and s.style_id == want:
                return s.el
        return None

    for j, blk in enumerate(blocks):
        slot = slots[pairs[j]] if j in pairs else None
        if blk.role == "table" and blk.table is not None:
            if slot is not None:
                slot.block = blk
                _fill_table(slot.el, blk.table, ids)
                touched_stories.add(slot.story_id)
                cursor = slot.el.getparent()
                while cursor is not None and cursor.tag != "ParagraphStyleRange":
                    cursor = cursor.getparent()
                report.matched.append({"block_id": blk.block_id, "role": "table", "story": slot.story_id})
                placed_texts.extend(c.text for c in blk.table.cells)
                _record(blk, slot, slot.frame.get("Self", ""))
            elif any_table_proto is not None and cursor is not None:
                proto_host = any_table_proto
                while proto_host is not None and proto_host.tag != "ParagraphStyleRange":
                    proto_host = proto_host.getparent()
                host = ET.Element("ParagraphStyleRange", dict(proto_host.attrib) if proto_host is not None else {})
                csr = ET.SubElement(host, "CharacterStyleRange", {"AppliedCharacterStyle": NO_CHAR})
                new_tbl = copy.deepcopy(any_table_proto)
                new_tbl.set("Self", ids.new("tbl"))
                csr.append(new_tbl)
                ET.SubElement(csr, "Br")
                cursor.addnext(host)
                _fill_table(new_tbl, blk.table, ids)
                cursor = host
                touched_stories.add(cursor_story(cursor))
                report.inserted_extra.append({"block_id": blk.block_id, "role": "table"})
                placed_texts.extend(c.text for c in blk.table.cells)
                _record(blk, None, "inserted_table")
            else:
                report.unplaced.append({"block_id": blk.block_id, "role": "table", "reason": "no template table to reuse"})
            continue

        if blk.role == "image" and blk.image is not None:
            if slot is not None:
                slot.block = blk
                data = Path(blk.image.file_path).read_bytes() if Path(blk.image.file_path).exists() else None
                if data is not None:
                    fname = Path(blk.image.file_path).name
                    link_dir_files[f"Links/{fname}"] = data
                    _swap_image(slot.el, f"Links/{fname}", blk.image.pixel_width, blk.image.pixel_height)
                    dirty_spreads.add(slot.spread_path)
                    report.matched.append({"block_id": blk.block_id, "role": "image", "frame": slot.frame.get("Self", "")})
                    _record(blk, slot, slot.frame.get("Self", ""))
                else:
                    report.unplaced.append({"block_id": blk.block_id, "role": "image", "reason": "image file missing"})
            else:
                report.unplaced.append({"block_id": blk.block_id, "role": "image",
                                        "reason": "no template image frame left for this image"})
            continue

        text = _norm_text(blk)
        if not text:
            continue
        if slot is not None and slot.kind == "para":
            slot.block = blk
            _set_para_text(slot.el, text, blk, char_lookup)
            cursor = slot.el
            first_matched_para = slot.el if first_matched_para is None else first_matched_para
            touched_stories.add(slot.story_id)
            placed_texts.append(text)
            report.matched.append({"block_id": blk.block_id, "role": blk.role, "style": slot.style_id, "story": slot.story_id})
            _record(blk, slot, slot.frame.get("Self", ""))
            continue

        # additional content: clone the template paragraph that carries the planned style
        proto = _proto_psr_for(blk)
        anchor_el = cursor if cursor is not None else first_matched_para
        if proto is None or anchor_el is None:
            report.unplaced.append({"block_id": blk.block_id, "role": blk.role, "reason": "no template paragraph with the planned style / no insertion point"})
            continue
        new = copy.deepcopy(proto)
        _set_para_text(new, text, blk, char_lookup)
        if cursor is not None:
            cursor.addnext(new)
        else:
            anchor_el.addprevious(new)
        cursor = new
        sid = cursor_story(new)
        touched_stories.add(sid)
        placed_texts.append(text)
        report.inserted_extra.append({"block_id": blk.block_id, "role": blk.role, "style": plan_style.get(blk.block_id, ""), "story": sid})
        _record(blk, None, f"story:{sid}")

    # ---- unmatched template items: STAGE (move to end) ...
    matched_slot_idx = set(pairs.values())
    staged: list[Slot] = []
    for idx, s in enumerate(slots):
        if idx in matched_slot_idx or s.kind == "image":
            continue                                    # template graphics are design - never removed
        s.staged = True
        staged.append(s)
    for s in staged:
        touched_stories.add(s.story_id)
        parent = s.el.getparent() if s.kind == "para" else None
        if s.kind == "para" and parent is not None:
            parent.remove(s.el)
            parent.append(s.el)                         # end of its story
            touched_stories.add(s.story_id)
        elif s.kind == "table":
            host = s.el
            while host is not None and host.tag != "ParagraphStyleRange":
                host = host.getparent()
            if host is not None and host.getparent() is not None:
                p = host.getparent()
                p.remove(host)
                p.append(host)

    # ---- ... VERIFY every PDF word is placed ...
    src_words: list[str] = []
    for b in blocks:
        if b.role == "table" and b.table is not None:
            for c in b.table.cells:
                src_words.extend(_words(c.text))
        elif b.role not in ("image",):
            src_words.extend(_words(b.text))
    placed_words: dict[str, int] = {}
    for t in placed_texts:
        for w in _words(t):
            placed_words[w] = placed_words.get(w, 0) + 1
    missing = 0
    for w in src_words:
        if placed_words.get(w, 0) > 0:
            placed_words[w] -= 1
        else:
            missing += 1
    report.word_recall = round(1.0 - (missing / max(1, len(src_words))), 4)
    unplaced_text = [u for u in report.unplaced if u["role"] not in ("image",)]
    can_delete = missing == 0 and not unplaced_text

    # ---- ... then DELETE the staged items
    removed_story_ids: set[str] = set()
    if can_delete:
        for s in staged:
            if s.kind == "para":
                if s.el.getparent() is not None:
                    s.el.getparent().remove(s.el)
            elif s.kind == "table":
                host = s.el
                while host is not None and host.tag != "ParagraphStyleRange":
                    host = host.getparent()
                if host is not None and host.getparent() is not None:
                    host.getparent().remove(host)
            report.template_removed.append({"kind": s.kind, "story": s.story_id, "style": s.style_id, "text": s.text[:60]})
        report.deleted_after_verification = True
        for sid in list(touched_stories) + list({s.story_id for s in staged}):
            st_el = stories[sid][2] if sid in stories else None
            if st_el is None:
                continue
            has_content = any(_para_text(p).strip() or p.find(".//Table") is not None
                              for p in st_el.findall("ParagraphStyleRange"))
            if not has_content and sid not in removed_story_ids:
                for sp_path, tf in frames_by_story.get(sid, []):
                    if tf.getparent() is not None:
                        tf.getparent().remove(tf)
                        dirty_spreads.add(sp_path)
                removed_story_ids.add(sid)
    else:
        for s in staged:
            report.template_kept_unverified.append({"kind": s.kind, "story": s.story_id, "text": s.text[:60]})
        report.warnings.append(
            f"Staged template items were NOT deleted: {missing} PDF word(s) / {len(unplaced_text)} block(s) could not be placed."
        )

    # ---- allowed adjustment: grow frame / reduce padding so no placed text is overset
    _fit_frames(touched_stories - removed_story_ids, stories, frames_by_story, spreads, styles_by_id, adjust, report, dirty_spreads)

    # ---- write package: every untouched entry byte-identical
    output_idml_path.parent.mkdir(parents=True, exist_ok=True)
    new_bytes: dict[str, bytes] = {}
    for sid in touched_stories - removed_story_ids:
        path, tree, _ = stories[sid]
        new_bytes[path] = _ser(tree)
    for sp_path in dirty_spreads:
        new_bytes[sp_path] = _ser(spreads[sp_path])
    removed_paths = {stories[s][0] for s in removed_story_ids}
    if removed_story_ids and designmap is not None:
        root = designmap.getroot()
        for el in list(root):
            if el.tag.endswith("}Story") and el.get("src") in removed_paths:
                root.remove(el)
        sl = root.get("StoryList")
        if sl:
            root.set("StoryList", " ".join(x for x in sl.split() if x not in removed_story_ids))
        new_bytes["designmap.xml"] = _ser(designmap)

    with zipfile.ZipFile(output_idml_path, "w") as zout:
        if "mimetype" in raw:
            zout.writestr("mimetype", raw["mimetype"], compress_type=zipfile.ZIP_STORED)
        for nme in names:
            if nme.endswith("/") or nme == "mimetype" or nme in removed_paths:
                continue
            data = new_bytes.get(nme, raw[nme])
            zout.writestr(nme, data, compress_type=zipfile.ZIP_DEFLATED)
        for lp, data in link_dir_files.items():
            if lp not in names:
                zout.writestr(lp, data, compress_type=zipfile.ZIP_DEFLATED)
    links_dir = output_idml_path.parent / "Links"
    links_dir.mkdir(parents=True, exist_ok=True)
    for lp, data in link_dir_files.items():
        (links_dir / Path(lp).name).write_bytes(data)

    (output_idml_path.parent / "template_fill_report.json").write_text(
        json.dumps(report.as_dict(), indent=2, default=str), encoding="utf-8")
    return output_idml_path, source_map, report


# --------------------------------------------------------------------------- pieces
def cursor_story(el) -> str:
    node = el
    while node is not None and node.tag != "Story":
        node = node.getparent()
    return node.get("Self", "") if node is not None else ""


def _ser(tree) -> bytes:
    return ET.tostring(tree, xml_declaration=True, encoding="UTF-8", standalone=True)


def _fill_table(table_el, tbl_ir, ids: _Ids) -> None:
    """Rebuild a template table with the PDF's rows/cols while cloning the TEMPLATE's own row/column/cell prototypes."""
    cols_t = table_el.findall("Column")
    rows_t = table_el.findall("Row")
    cells_t = table_el.findall("Cell")

    def _rc(cell):
        c, r = (cell.get("Name", "0:0").split(":") + ["0"])[:2]
        return int(c), int(r)

    proto: dict[tuple[int, int], Any] = {}
    for cell in cells_t:
        proto[_rc(cell)] = cell
    max_r = max((k[1] for k in proto), default=0)
    max_c = max((k[0] for k in proto), default=0)
    header_rows = int(table_el.get("HeaderRowCount", "0") or 0)

    def pick(r: int, c: int):
        pr = 0 if r < max(1, header_rows) else min(max_r, max(1, header_rows))
        if r >= max(1, header_rows) and max_r >= 1:
            pr = min(max_r, max(1, header_rows))
        pc = min(c, max_c)
        hit = proto.get((pc, pr))
        return hit if hit is not None else next(iter(proto.values()))

    first = None
    for ch in list(table_el):
        if ch.tag in ("Row", "Column", "Cell"):
            if first is None:
                first = table_el.index(ch)
            table_el.remove(ch)
    at = first if first is not None else len(table_el)
    total_w = sum(float(c.get("SingleColumnWidth", "0") or 0) for c in cols_t) or float(tbl_ir.cols * 80)
    new_children = []
    for r in range(tbl_ir.rows):
        src = rows_t[min(r if r < max(1, header_rows) else min(len(rows_t) - 1, max(1, header_rows)), len(rows_t) - 1)] if rows_t else None
        el = copy.deepcopy(src) if src is not None else ET.Element("Row")
        el.set("Self", ids.new("row"))
        el.set("Name", str(r))
        new_children.append(el)
    for c in range(tbl_ir.cols):
        src = cols_t[min(c, len(cols_t) - 1)] if cols_t else None
        el = copy.deepcopy(src) if src is not None else ET.Element("Column")
        el.set("Self", ids.new("col"))
        el.set("Name", str(c))
        if len(cols_t) != tbl_ir.cols:
            el.set("SingleColumnWidth", f"{total_w / tbl_ir.cols:.2f}")
        new_children.append(el)
    for cell in tbl_ir.cells:
        src = pick(cell.row, cell.col)
        el = copy.deepcopy(src)
        el.set("Self", ids.new("cell"))
        el.set("Name", f"{cell.col}:{cell.row}")
        el.set("RowSpan", "1")
        el.set("ColumnSpan", "1")
        psrs = el.findall("ParagraphStyleRange")
        if psrs:
            for extra in psrs[1:]:
                el.remove(extra)
            _set_para_text(psrs[0], cell.text or "", None, {})
        new_children.append(el)
    for k, ch in enumerate(new_children):
        table_el.insert(at + k, ch)
    table_el.set("ColumnCount", str(tbl_ir.cols))
    table_el.set("BodyRowCount", str(max(0, tbl_ir.rows - header_rows)))
    table_el.set("HeaderRowCount", str(min(header_rows, tbl_ir.rows)))


def _swap_image(rect, rel_path: str, px_w: int, px_h: int) -> None:
    img = rect.find(".//Image")
    if img is None:
        return
    link = img.find("Link")
    if link is not None:
        link.set("LinkResourceURI", f"file:{rel_path}")
        link.set("StoredState", "Normal")
    x0, y0, x1, y1 = _inner_bbox(rect)
    fw, fh = max(1.0, x1 - x0), max(1.0, y1 - y0)
    s = min(fw / max(1, px_w), fh / max(1, px_h))
    tx = x0 + (fw - px_w * s) / 2.0
    ty = y0 + (fh - px_h * s) / 2.0
    img.set("ItemTransform", f"{s:.6f} 0 0 {s:.6f} {tx:.4f} {ty:.4f}")
    gb = img.find(".//GraphicBounds")
    if gb is not None:
        gb.set("Left", "0"); gb.set("Top", "0"); gb.set("Right", str(px_w)); gb.set("Bottom", str(px_h))
    if img.get("ActualPpi") is not None:
        ppi = 72.0 / s if s else 72.0
        img.set("ActualPpi", f"{ppi:.0f} {ppi:.0f}")
        img.set("EffectivePpi", f"{ppi:.0f} {ppi:.0f}")


def _est_height(story_el, width: float, styles_by_id) -> float:
    total = 0.0
    for psr in story_el.findall("ParagraphStyleRange"):
        st = styles_by_id.get(psr.get("AppliedParagraphStyle", ""))
        size = float(getattr(st, "point_size", 10.5) or 10.5)
        after = float(getattr(st, "space_after", 0.0) or 0.0)
        before = float(getattr(st, "space_before", 0.0) or 0.0)
        if psr.find(".//Table") is not None:
            tbl = psr.find(".//Table")
            rows = len(tbl.findall("Row")) or 1
            total += rows * (size * 1.2 + 8)
            continue
        txt = _para_text(psr)
        cpl = max(8.0, width / max(1.0, size * 0.5))
        total += math.ceil(max(1, len(txt)) / cpl) * size * 1.2 + after + before
    return total


def _fit_frames(story_ids, stories, frames_by_story, spreads, styles_by_id, adjust, report: FillReport, dirty: set) -> None:
    allow_pos = bool(adjust.get("frame_position", True))
    allow_pad = bool(adjust.get("frame_padding", True))
    for sid in story_ids:
        if sid not in stories or not frames_by_story.get(sid):
            continue
        chain = frames_by_story[sid]
        total_h = 0.0
        width = 0.0
        for _, tf in chain:
            x0, y0, x1, y1 = _inner_bbox(tf)
            total_h += max(0.0, y1 - y0)
            width = max(width, x1 - x0)
        need = _est_height(stories[sid][2], max(24.0, width), styles_by_id)
        if need <= total_h * 1.02 or not allow_pos:
            continue
        sp_path, tf = chain[-1]
        pts = _anchors(tf)
        if not pts:
            continue
        max_y = max(p[1] for p in pts)
        grow = need - total_h
        # limit: do not leave the page (spread height from the first Page element)
        root = tf.getroottree().getroot()
        page = next(root.iter("Page"), None)
        limit_y = max_y + grow
        if page is not None and page.get("GeometricBounds"):
            try:
                ph = float(page.get("GeometricBounds").split()[2])
                ty = _tf(page.get("ItemTransform"))[5]
                frame_ty = _tf(tf.get("ItemTransform"))[5]
                mp = page.find("MarginPreference")
                bottom_m = float(mp.get("Bottom", "0")) if mp is not None else 0.0
                limit_y = min(limit_y, ph + ty - frame_ty - bottom_m)
            except (ValueError, IndexError):
                pass
        new_bottom = max(max_y, limit_y)
        for pp in tf.iter("PathPointType"):
            try:
                x, y = [float(t) for t in pp.get("Anchor", "").split()]
            except ValueError:
                continue
            if abs(y - max_y) < 1e-6:
                for attr in ("Anchor", "LeftDirection", "RightDirection"):
                    if pp.get(attr):
                        ax, ay = [float(t) for t in pp.get(attr).split()]
                        pp.set(attr, f"{ax:g} {new_bottom if abs(ay - max_y) < 1e-6 else ay:g}")
        dirty.add(sp_path)
        report.frame_adjustments.append({"story": sid, "frame": tf.get("Self", ""), "grew_by_pt": round(new_bottom - max_y, 1)})
        if new_bottom - max_y + 1e-6 < grow and allow_pad:
            tfp = tf.find("TextFramePreference")
            if tfp is not None and tfp.get("InsetSpacing"):
                tfp.set("InsetSpacing", "0 0 0 0")
                report.frame_adjustments.append({"story": sid, "frame": tf.get("Self", ""), "padding": "set to 0"})
        if new_bottom - max_y + 1e-6 < grow:
            report.warnings.append(f"Story {sid}: content may still be overset (needs ~{grow:.0f}pt more than the page allows).")
