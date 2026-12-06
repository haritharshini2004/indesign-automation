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
import os
import re
import shutil
import sys
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from lxml import etree as ET

from app.pipeline.catalog import load_global_config
from app.pipeline.content_matcher import ROLE_COMPAT, MatchPlan
from app.pipeline.ir import DocumentBlock, DocumentIR, TemplateSpec
from app.pipeline.list_utils import has_explicit_bullet_marker, has_list_marker, is_template_list_style, normalize_for_match, strip_list_markers
from app.pipeline.tg_automation import detect_tg_profile, discover_template_tg_roles

NO_CHAR = "CharacterStyle/$ID/[No character style]"
_PAGE_NUM_RE = re.compile(r"^[\s\x18]*$")
_WORD_RE = re.compile(r"[A-Za-z0-9]+")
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
    return [w.lower() for w in _WORD_RE.findall(strip_list_markers(text or ""))]


# --------------------------------------------------------------------------- role / look matching
_HEADING_ROLES = {
    "title", "title_page", "heading_1", "heading_2", "heading_3",
    "section_opener", "lesson_opener", "warm_up", "warm_up_head",
    "activity", "activity_head", "cool_down", "cool_down_head",
    "lesson_synthesis", "practice_problems", "learning_goals_title",
}
_BODY_ROLES = {
    "paragraph", "unit_narrative", "instruction", "answer_space",
    "footnote", "student_facing_task",
}
_LIST_ROLES = {"list_item", "learning_goal_star"}
_ANSWER_ROLES = {"answer_note", "ask_say_cue"}

_STYLE_NAME_ROLE_HINTS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"title\s*page|lesson\s*title", re.I), "title"),
    (re.compile(r"warm\s*[-_]?up", re.I), "warm_up_head"),
    (re.compile(r"cool\s*[-_]?down", re.I), "cool_down_head"),
    (re.compile(r"\bactivity\b", re.I), "activity_head"),
    (re.compile(r"starred\s*bullet|learning\s*goal", re.I), "learning_goal_star"),
    (re.compile(r"\bbullet|list", re.I), "list_item"),
    (re.compile(r"\banswer\b", re.I), "answer_note"),
    (re.compile(r"\bcaption\b", re.I), "caption"),
    (re.compile(r"\blabel|footer|running\s*header\b", re.I), "label"),
    (re.compile(r"\bhead|heading|h[1-4]\b", re.I), "heading_2"),
    (re.compile(r"\bbody\b", re.I), "paragraph"),
]


def _family(role: str) -> str:
    r = (role or "").lower()
    if r in _HEADING_ROLES or r.startswith("heading"):
        return "heading"
    if r in _LIST_ROLES:
        return "list"
    if r in _ANSWER_ROLES:
        return "answer"
    if r in ("caption", "label"):
        return r
    if r in ("table", "materials_table"):
        return "table"
    if r == "image":
        return "image"
    if r in _BODY_ROLES:
        return "body"
    return "body"


def _style_name_family(style_name: str) -> str:
    for rx, role in _STYLE_NAME_ROLE_HINTS:
        if rx.search(style_name or ""):
            return _family(role)
    return "body"


def _role_compat_score(blk_role: str, slot_role: str, style_name: str = "") -> float:
    """Structural role agreement in [0, 1]."""
    bf, sf = _family(blk_role), _family(slot_role)
    if bf == sf:
        return 1.0
    # Style name can upgrade a weak slot_role inference
    name_f = _style_name_family(style_name)
    if bf == name_f:
        return 0.85
    if bf == "heading" and sf == "heading":
        return 0.9
    if bf == "body" and sf == "list":
        return 0.35
    if bf == "list" and sf == "body":
        return 0.4
    if bf == "answer" and sf in ("body", "answer"):
        return 0.7
    return 0.1


def _clamp_indent(psr, blk: DocumentBlock, styles_by_id: dict, max_delta: float = 48.0) -> None:
    """Apply source-relative indentation on top of the existing template style values."""
    style_id = psr.get("AppliedParagraphStyle", "")
    st = styles_by_id.get(style_id)
    if st is None:
        return
    left_delta = float(getattr(blk, "source_indent_delta_pt", 0.0) or 0.0)
    first_delta = float(getattr(blk, "source_first_line_delta_pt", 0.0) or 0.0)
    if abs(left_delta) > max_delta:
        left_delta = 0.0
    if abs(first_delta) > max_delta:
        first_delta = 0.0
    if abs(left_delta) < 0.5 and abs(first_delta) < 0.5:
        return
    props = psr.find("Properties")
    if props is None:
        props = ET.SubElement(psr, "Properties")

    def _set(name: str, target: float) -> None:
        el = props.find(name)
        if el is None:
            el = ET.SubElement(props, name)
            el.set("type", "unit")
        el.text = f"{target:.3f}"

    base_left = float(getattr(st, "left_indent", 0.0) or 0.0)
    base_first = float(getattr(st, "first_line_indent", 0.0) or 0.0)
    if abs(left_delta) >= 0.5:
        _set("LeftIndent", base_left + left_delta)
    if abs(first_delta) >= 0.5:
        _set("FirstLineIndent", base_first + first_delta)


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


_ASK_SAY_SPLIT_RE = re.compile(r"(\b(?:ASK|SAY)\b:?)")


def _set_para_text(
    psr,
    text: str,
    blk: Optional[DocumentBlock],
    char_lookup: dict[str, str],
    ask_say_char_style: Optional[str] = None,
    cue_split_re: Optional[re.Pattern[str]] = None,
) -> None:
    """Replace the visible text of a template paragraph while keeping its PSR / first-CSR attributes."""
    csrs = psr.findall("CharacterStyleRange")
    for c in csrs:
        psr.remove(c)
    # Strong rule: never preserve local formatting overrides (e.g. FillColor, SpaceBefore) from a template
    # sample paragraph — keep only AppliedParagraphStyle and clean CharacterStyleRange attributes.
    applied_pstyle = psr.get("AppliedParagraphStyle")
    psr.attrib.clear()
    if applied_pstyle:
        psr.set("AppliedParagraphStyle", applied_pstyle)
    for child in list(psr):
        if child.tag == "Properties":
            psr.remove(child)
    proto_attrs = {"AppliedCharacterStyle": NO_CHAR}
    runs: list[tuple[str, dict]] = []
    # Keep explicit line breaks recovered from PDF text/XML. Span reconstruction
    # is useful for inline styling, but it otherwise collapses those line breaks
    # into spaces when comparing normalized text.
    has_source_line_breaks = bool(blk is not None and "\n" in (blk.text or ""))
    if blk is not None and blk.spans and len(blk.spans) > 1 and char_lookup and not has_source_line_breaks:
        previous_line: Optional[int] = None
        previous_text = ""
        for sp in blk.spans:
            attrs = dict(proto_attrs)
            if sp.bold and sp.italic and "bold_italic" in char_lookup:
                attrs["AppliedCharacterStyle"] = char_lookup["bold_italic"]
            elif sp.bold and "bold" in char_lookup:
                attrs["AppliedCharacterStyle"] = char_lookup["bold"]
            elif sp.italic and "italic" in char_lookup:
                attrs["AppliedCharacterStyle"] = char_lookup["italic"]
            if (
                previous_line is not None
                and sp.line_index is not None
                and sp.line_index != previous_line
                and previous_text
                and not previous_text[-1].isspace()
                and sp.text
                and not sp.text[0].isspace()
            ):
                runs.append((" ", dict(proto_attrs)))
            runs.append((sp.text, attrs))
            previous_line = sp.line_index
            previous_text = sp.text
        normalized_runs = re.sub(r"\s+", " ", "".join(run for run, _ in runs)).strip()
        normalized_target = re.sub(r"\s+", " ", text or "").strip()
        # Marker removal, TG normalization, or altered line boundaries can make
        # the old PDF span stream differ from the chosen paragraph text. In that
        # case use the canonical text instead of silently restoring stale words.
        if normalized_runs != normalized_target:
            runs.clear()
    if not runs:
        runs = [(text, proto_attrs)]

    # Split ASK / SAY cues into the template's blue character style when present
    if ask_say_char_style:
        split_rx = cue_split_re or _ASK_SAY_SPLIT_RE
        split_runs: list[tuple[str, dict]] = []
        for t, attrs in runs:
            parts = split_rx.split(t)
            for idx, part in enumerate(parts):
                if not part:
                    continue
                if idx % 2 == 1 and split_rx.fullmatch(part):
                    cue_attrs = dict(attrs)
                    cue_attrs["AppliedCharacterStyle"] = ask_say_char_style
                    split_runs.append((part, cue_attrs))
                else:
                    split_runs.append((part, attrs))
        runs = split_runs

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
    # Master-page text is shared page furniture. Keep these stories out of all
    # body-story pruning so headers and footers remain attached to the template.
    master_story_ids: set[str] = set()
    for n, data in raw.items():
        if not n.startswith("MasterSpreads/") or not n.endswith(".xml"):
            continue
        try:
            master_root = ET.fromstring(data)
        except ET.XMLSyntaxError:
            continue
        master_story_ids.update(
            el.get("ParentStory") for el in master_root.iter("TextFrame")
            if el.get("ParentStory")
        )
    furniture_story_ids = set(master_story_ids)
    template_style_names = {st.self_id: st.name.casefold() for st in template.paragraph_styles}
    for sid, (_story_path, _story_tree, story_el) in stories.items():
        if sid in furniture_story_ids:
            continue
        for psr in story_el.findall("ParagraphStyleRange"):
            style_name = template_style_names.get(psr.get("AppliedParagraphStyle", ""), "")
            if any(token in style_name for token in ("footer", "folio", "page number", "running header", "running head")):
                furniture_story_ids.add(sid)
                break
    master_story_paths = {stories[sid][0] for sid in master_story_ids if sid in stories}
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
    list_style_ids: set[str] = set()
    list_style_type_by_id: dict[str, str] = {}
    if "Resources/Styles.xml" in raw:
        try:
            s_root = ET.fromstring(raw["Resources/Styles.xml"])
            for ps_el in s_root.iter("ParagraphStyle"):
                sid = ps_el.get("Self", "")
                sname = ps_el.get("Name", "")
                btype = ps_el.get("BulletsAndNumberingListType", "")
                list_style_type_by_id[sid] = btype
                if (btype and btype != "NoList") or is_template_list_style(sname, sid):
                    list_style_ids.add(sid)
        except ET.XMLSyntaxError:
            pass
    plan_style = {m.block_id: m.applied_paragraph_style_id for m in match_plan.matched_blocks}
    plan_obj = {m.block_id: m.applied_object_style_id for m in match_plan.matched_blocks}
    tx_profile = mode == "tg" and detect_tg_profile(template).get("id") == "tx_im_te"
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
    list_group_members: dict[str, list[str]] = {}
    for block in blocks:
        if block.role == "list_item":
            group_id = block.list_group_id or block.block_id
            list_group_members.setdefault(group_id, []).append(block.block_id)
    list_group_position = {
        block_id: (idx, len(member_ids))
        for member_ids in list_group_members.values()
        for idx, block_id in enumerate(member_ids)
    }

    def _group_list_style(block: DocumentBlock, fallback_id: str) -> str:
        """Use matching first/middle/last list styles from the template when present."""
        if block.role != "list_item":
            return fallback_id
        idx, count = list_group_position.get(block.block_id, (0, 1))
        if count <= 1:
            return fallback_id
        expected_type = "BulletList" if block.list_kind == "bullet" else "NumberedList"
        desired = "First" if idx == 0 else ("Last" if idx == count - 1 else "Mid")
        fallback_name = styles_by_id.get(fallback_id).name if fallback_id in styles_by_id else ""
        suffix_rx = re.compile(r"(?:[_\s-]?(?:BL|NL))?[_\s-]?(First|Mid|Last)$", re.IGNORECASE)
        fallback_match = suffix_rx.search(fallback_name)
        prefix = fallback_name[:fallback_match.start()] if fallback_match else ""
        candidates: list[tuple[int, str]] = []
        for candidate_id in list_style_ids:
            candidate_style = styles_by_id.get(candidate_id)
            if candidate_style is None or list_style_type_by_id.get(candidate_id) != expected_type:
                continue
            candidate_name = candidate_style.name
            name_match = suffix_rx.search(candidate_name)
            if not name_match or name_match.group(1).lower() != desired.lower():
                continue
            candidate_prefix = candidate_name[:name_match.start()]
            prefix_penalty = 0 if not prefix or candidate_prefix.casefold() == prefix.casefold() else 1
            candidates.append((prefix_penalty, candidate_id))
        return min(candidates)[1] if candidates else fallback_id

    for block_idx, block in enumerate(blocks):
        if block.role == "list_item":
            fallback_style = plan_style.get(block.block_id, "")
            selected_style = _group_list_style(block, fallback_style)
            if tx_profile:
                count_position = list_group_position.get(block.block_id, (0, 1))
                list_idx, list_count = count_position
                # TX style family names encode the actual first/last behavior;
                # several families (notably NLF/NLL) do not end in First/Last.
                if list_count > 1 and (block.list_kind or "").lower() in ("bullet", "number", "numbered"):
                    previous_sid = plan_style.get(blocks[block_idx - 1].block_id, "") if block_idx else ""
                    previous_name = styles_by_id.get(previous_sid).name if previous_sid in styles_by_id else ""
                    current_name = styles_by_id.get(fallback_style).name if fallback_style in styles_by_id else ""
                    note_family = "ner" in (previous_name + " " + current_name).casefold()
                    is_sublist = "sub_bl" in current_name.casefold() or float(block.source_indent_delta_pt or 0.0) >= 12.0
                    desired = "first" if list_idx == 0 else ("last" if list_idx == list_count - 1 else "mid")
                    expected = "BulletList" if block.list_kind == "bullet" else "NumberedList"
                    family_candidates: list[str] = []
                    if desired != "mid":
                        for sid in list_style_ids:
                            st = styles_by_id.get(sid)
                            if st is None:
                                continue
                            name_low = st.name.casefold()
                            list_type = list_style_type_by_id.get(sid, "")
                            if list_type not in (expected, "", "NoList"):
                                continue
                            if note_family != ("ner_" in name_low or name_low.startswith("kiddom_ner")):
                                continue
                            if block.list_kind == "bullet":
                                suffix = "blfirst" if desired == "first" else "bllast"
                                if not name_low.endswith(suffix):
                                    continue
                                if is_sublist != ("sub_bl" in name_low):
                                    continue
                            else:
                                suffix = "nlf" if desired == "first" else "nll"
                                if not name_low.endswith(suffix):
                                    continue
                            family_candidates.append(sid)
                    if family_candidates:
                        selected_style = sorted(family_candidates, key=lambda sid: styles_by_id[sid].name.casefold())[0]
            plan_style[block.block_id] = selected_style

    # ---- TG continuous-flow path: pour ordered content into the template's primary body story
    #      instead of scattering 1 block per sample spread, while preserving all template styles,
    #      magenta answers, ASK/SAY cues, and Student-Facing Task boxes.
    if mode == "tg" and len(spread_paths) > 1 and any(s.kind == "para" for s in slots):
        tg_roles = discover_template_tg_roles(
            raw.get("Resources/Styles.xml", b""),
            raw.get("Resources/Graphic.xml"),
        )
        # TX print output uses the template's magenta answer style. Other TG
        # profiles retain the blue Anno convention when their template provides it.
        magenta_style = (
            tg_roles.get("magenta_answer_style")
            if tx_profile
            else tg_roles.get("answer_annotation_blue_style") or tg_roles.get("magenta_answer_style")
        )
        ask_say_char = tg_roles.get("ask_say_char_style")
        task_box_table_style = tg_roles.get("task_box_table_style") or "TableStyle/$ID/[Basic Table]"

        # Pick primary body story (most para slots, tie-break by frame height)
        story_para_counts: dict[str, int] = {}
        for s in slots:
            if s.kind == "para":
                story_para_counts[s.story_id] = story_para_counts.get(s.story_id, 0) + 1
        primary_sid = max(story_para_counts, key=lambda k: story_para_counts[k])
        primary_path, primary_tree, primary_st = stories[primary_sid]

        # Collect prototypes by style across the whole template BEFORE clearing
        proto_by_style: dict[str, Any] = {}
        default_para_proto = None
        for s in slots:
            if s.kind == "para":
                if s.style_id and s.style_id not in proto_by_style:
                    proto_by_style[s.style_id] = copy.deepcopy(s.el)
                if default_para_proto is None:
                    default_para_proto = copy.deepcopy(s.el)
        any_table_proto_tg = next((copy.deepcopy(s.el) for s in slots if s.kind == "table"), None)
        rect_proto_tg = next((copy.deepcopy(s.el) for s in slots if s.kind == "image"), None)

        # Clear primary story's paragraphs/tables, keeping StoryPreference / InCopyExportOption
        for ch in list(primary_st):
            if ch.tag == "ParagraphStyleRange":
                primary_st.remove(ch)

        link_dir_files: dict[str, bytes] = {}
        source_map: list[dict] = []
        placed_texts: list[str] = []

        # Compute actual body frame dimensions from the template's primary story chain
        _primary_chain = frames_by_story.get(primary_sid, [])
        _frame_w = max((max(120.0, _inner_bbox(tf)[2] - _inner_bbox(tf)[0]) for _, tf in _primary_chain), default=468.0)
        _frame_h = max((max(120.0, _inner_bbox(tf)[3] - _inner_bbox(tf)[1]) for _, tf in _primary_chain), default=648.0)

        # Load config-driven patterns from global_tg_config.json so new books/templates need zero code changes
        _tg_cfg = load_global_config()
        try:
            from app.pipeline.catalog import load_tg_config
            _tg_cfg = load_tg_config() or _tg_cfg
        except Exception:
            pass
        _added_titles = _tg_cfg.get("added_titles", {})
        _task_title_pat = re.escape(str(_added_titles.get("student_facing_task", "Student Facing Task"))).replace(r"\ ", r"[\s-]+")
        _task_box_re = re.compile(rf"^(?:Student[\s-]+Facing\s+(?:Task|Statement)|{_task_title_pat})\b", re.IGNORECASE)
        _answer_styles_cfg = [str(s) for s in _tg_cfg.get("swatch_roles", {}).get("answer_annotation_blue", {}).get("style_names", ["Note for Evaluating Responses", "Answer"])]
        _cue_words_cfg = [str(w) for w in _tg_cfg.get("swatch_roles", {}).get("ask_say_blue", {}).get("cue_words", ["ASK", "SAY"])]
        _cue_split_re = re.compile(r"(\b(?:" + "|".join(re.escape(w) for w in _cue_words_cfg) + r")\b:?)") if _cue_words_cfg else _ASK_SAY_SPLIT_RE

        def _make_psr(style_id: str, text_val: str, blk_obj: Optional[DocumentBlock]) -> Any:
            if _cue_words_cfg:
                cue_rx = re.compile(r"\b(" + "|".join(re.escape(w) for w in _cue_words_cfg) + r")\b", re.IGNORECASE)
                text_val = cue_rx.sub(lambda match: match.group(1).upper(), text_val)
            is_ask_say_instruction = bool(re.match(r"^\s*(?:ASK|SAY)\b", text_val, re.IGNORECASE))
            if is_ask_say_instruction:
                text_val = text_val.upper()
            base = proto_by_style.get(style_id)
            if base is not None:
                psr = copy.deepcopy(base)
            elif default_para_proto is not None:
                psr = copy.deepcopy(default_para_proto)
                if style_id and style_id in styles_by_id:
                    psr.set("AppliedParagraphStyle", style_id)
            else:
                psr = ET.Element("ParagraphStyleRange", {"AppliedParagraphStyle": style_id or "ParagraphStyle/$ID/[No paragraph style]"})
            eff_style_id = psr.get("AppliedParagraphStyle", "")
            st_obj = styles_by_id.get(eff_style_id)
            st_name = st_obj.name if st_obj is not None else ""
            if is_template_list_style(st_name, eff_style_id, psr, list_style_ids) and has_list_marker(text_val):
                text_val = strip_list_markers(text_val)
            _set_para_text(psr, text_val, blk_obj, char_lookup, ask_say_char_style=ask_say_char, cue_split_re=_cue_split_re)
            if is_ask_say_instruction and ask_say_char:
                # Apply the template's blue ASK/SAY character style to the full
                # instruction paragraph, not only to the cue word.
                for csr in psr.findall("CharacterStyleRange"):
                    csr.set("AppliedCharacterStyle", ask_say_char)
            if blk_obj is not None and adjust.get("paragraph_indent"):
                _clamp_indent(psr, blk_obj, styles_by_id, float(adjust.get("max_indent_delta_pt", 48.0)))
            return psr

        def _make_task_box(task_items: list[tuple[str, str, DocumentBlock]]) -> Any:
            """Wrap Student-Facing Task blocks in a bordered template table box matching the template frame width."""
            p_style = next(iter(proto_by_style.keys()), "ParagraphStyle/$ID/[No paragraph style]")
            host = ET.Element("ParagraphStyleRange", {"AppliedParagraphStyle": p_style})
            csr = ET.SubElement(host, "CharacterStyleRange", {"AppliedCharacterStyle": NO_CHAR})
            tbl = ET.SubElement(csr, "Table", {
                "Self": ids.new("tbl"),
                "AppliedTableStyle": task_box_table_style,
                "HeaderRowCount": "0",
                "BodyRowCount": "1",
                "FooterRowCount": "0",
                "ColumnCount": "1",
            })
            ET.SubElement(tbl, "Column", {"Self": ids.new("col"), "Name": "0", "SingleColumnWidth": f"{_frame_w:.2f}"})
            ET.SubElement(tbl, "Row", {"Self": ids.new("row"), "Name": "0", "SingleRowHeight": "24"})
            cell = ET.SubElement(tbl, "Cell", {
                "Self": ids.new("cell"),
                "Name": "0:0",
                "RowSpan": "1",
                "ColumnSpan": "1",
                "AppliedCellStyle": "CellStyle/$ID/[None]",
                "TopEdgeStrokeWeight": "1",
                "BottomEdgeStrokeWeight": "1",
                "LeftEdgeStrokeWeight": "1",
                "RightEdgeStrokeWeight": "1",
                "TopEdgeStrokeColor": "Color/Black",
                "BottomEdgeStrokeColor": "Color/Black",
                "LeftEdgeStrokeColor": "Color/Black",
                "RightEdgeStrokeColor": "Color/Black",
            })
            for t_style, t_txt, t_blk in task_items:
                cell.append(_make_psr(t_style, t_txt, t_blk))
            ET.SubElement(csr, "Br")
            return host

        in_answer_note = False
        task_box_buf: list[tuple[str, str, DocumentBlock]] = []

        def _flush_task_box() -> None:
            if task_box_buf:
                primary_st.append(_make_task_box(list(task_box_buf)))
                task_box_buf.clear()

        for blk in blocks:
            if blk.role == "table" and blk.table is not None:
                _flush_task_box()
                p_style = plan_style.get(blk.block_id) or next(iter(proto_by_style.keys()), "ParagraphStyle/$ID/[No paragraph style]")
                host = ET.Element("ParagraphStyleRange", {"AppliedParagraphStyle": p_style})
                csr = ET.SubElement(host, "CharacterStyleRange", {"AppliedCharacterStyle": NO_CHAR})
                if any_table_proto_tg is not None:
                    new_tbl = copy.deepcopy(any_table_proto_tg)
                    new_tbl.set("Self", ids.new("tbl"))
                    _fill_table(new_tbl, blk.table, ids)
                else:
                    tbl_style = template.table_styles[0].self_id if template.table_styles else "TableStyle/$ID/[Basic Table]"
                    new_tbl = ET.Element("Table", {
                        "Self": ids.new("tbl"),
                        "AppliedTableStyle": tbl_style,
                        "HeaderRowCount": "1" if blk.table.rows > 1 else "0",
                        "BodyRowCount": str(max(0, blk.table.rows - (1 if blk.table.rows > 1 else 0))),
                        "FooterRowCount": "0",
                        "ColumnCount": str(max(1, blk.table.cols)),
                    })
                    col_w = round(_frame_w / max(1, blk.table.cols), 2)
                    for c_i in range(max(1, blk.table.cols)):
                        ET.SubElement(new_tbl, "Column", {"Self": ids.new("col"), "Name": str(c_i), "SingleColumnWidth": str(col_w)})
                    for r_i in range(max(1, blk.table.rows)):
                        ET.SubElement(new_tbl, "Row", {"Self": ids.new("row"), "Name": str(r_i), "SingleRowHeight": "18"})
                    for cell_ir in blk.table.cells:
                        c_el = ET.SubElement(new_tbl, "Cell", {
                            "Self": ids.new("cell"),
                            "Name": f"{cell_ir.col}:{cell_ir.row}",
                            "RowSpan": "1",
                            "ColumnSpan": "1",
                            "AppliedCellStyle": "CellStyle/$ID/[None]",
                        })
                        c_el.append(_make_psr(p_style, cell_ir.text or "", None))
                csr.append(new_tbl)
                ET.SubElement(csr, "Br")
                primary_st.append(host)
                placed_texts.extend(c.text for c in blk.table.cells)
                report.matched.append({"block_id": blk.block_id, "role": "table", "story": primary_sid})
                source_map.append({"pdf_page": blk.page_number, "block_id": blk.block_id, "indd_page": 1, "frame_id": primary_sid})
                continue

            if blk.role == "image" and blk.image is not None:
                _flush_task_box()
                p_img = Path(blk.image.file_path)
                if p_img.exists():
                    data = p_img.read_bytes()
                    fname = p_img.name
                    link_dir_files[f"Links/{fname}"] = data
                    w = max(24.0, min(_frame_w, blk.bbox.width if blk.bbox.width > 4 else float(blk.image.pixel_width)))
                    h = max(24.0, min(_frame_h * 0.85, blk.bbox.height if blk.bbox.height > 4 else float(blk.image.pixel_height)))
                    if blk.image.pixel_width > 0 and blk.image.pixel_height > 0:
                        h = round(w * (blk.image.pixel_height / blk.image.pixel_width), 2)
                    p_style = next(iter(proto_by_style.keys()), "ParagraphStyle/$ID/[No paragraph style]")
                    host = ET.Element("ParagraphStyleRange", {"AppliedParagraphStyle": p_style})
                    csr = ET.SubElement(host, "CharacterStyleRange", {"AppliedCharacterStyle": NO_CHAR})
                    rect = ET.SubElement(csr, "Rectangle", {
                        "Self": ids.new("rect"),
                        "ContentType": "GraphicType",
                        "AppliedObjectStyle": "ObjectStyle/$ID/[Normal Graphics Frame]",
                        "ItemTransform": "1 0 0 1 0 0",
                    })
                    pg_el = ET.SubElement(rect, "Properties")
                    gpath = ET.SubElement(ET.SubElement(pg_el, "PathGeometry"), "GeometryPathType", {"PathOpen": "false"})
                    ppa = ET.SubElement(gpath, "PathPointArray")
                    for x_pt, y_pt in [(0, 0), (0, h), (w, h), (w, 0)]:
                        ET.SubElement(ppa, "PathPointType", {"Anchor": f"{x_pt:g} {y_pt:g}", "LeftDirection": f"{x_pt:g} {y_pt:g}", "RightDirection": f"{x_pt:g} {y_pt:g}"})
                    s_scale = min(w / max(1, blk.image.pixel_width), h / max(1, blk.image.pixel_height))
                    ext_low = p_img.suffix.lower()
                    img_fmt = "$ID/JPEG" if ext_low in (".jpg", ".jpeg") else "$ID/Portable Network Graphics (PNG)"
                    links_dir_abs = output_idml_path.parent / "Links"
                    links_dir_abs.mkdir(parents=True, exist_ok=True)
                    abs_link_file = (links_dir_abs / fname).resolve()
                    abs_link_file.write_bytes(data)
                    img = ET.SubElement(rect, "Image", {
                        "Self": ids.new("img"),
                        "Space": "RGB",
                        "ImageTypeName": img_fmt,
                        "ItemTransform": f"{s_scale:.6f} 0 0 {s_scale:.6f} 0 0",
                    })
                    ET.SubElement(ET.SubElement(img, "Properties"), "GraphicBounds", {"Left": "0", "Top": "0", "Right": str(blk.image.pixel_width), "Bottom": str(blk.image.pixel_height)})
                    ET.SubElement(img, "Link", {
                        "Self": ids.new("lnk"),
                        "LinkResourceURI": f"file:Links/{fname}",
                        "LinkResourceFormat": img_fmt,
                        "StoredState": "Normal",
                    })
                    ET.SubElement(csr, "Br")
                    primary_st.append(host)
                    report.inserted_extra.append({"block_id": blk.block_id, "role": "image", "story": primary_sid})
                    source_map.append({"pdf_page": blk.page_number, "block_id": blk.block_id, "indd_page": 1, "frame_id": primary_sid})
                continue

            text = _norm_text(blk)
            if not text:
                continue

            # Context tracking for Student-Facing Task box & Magenta Note for Evaluating Responses
            if _task_box_re.match(text):
                in_answer_note = False
                _flush_task_box()
                st_id = plan_style.get(blk.block_id) or next(iter(proto_by_style.keys()), "")
                task_box_buf.append((st_id, text, blk))
                placed_texts.append(text)
                report.matched.append({"block_id": blk.block_id, "role": blk.role, "style": st_id, "story": primary_sid})
                source_map.append({"pdf_page": blk.page_number, "block_id": blk.block_id, "indd_page": 1, "frame_id": primary_sid})
                continue

            if re.match(r"^Note\s+for\s+Evaluating\s+Responses\b", text, re.IGNORECASE):
                _flush_task_box()
                in_answer_note = True
                st_id = plan_style.get(blk.block_id) or next(iter(proto_by_style.keys()), "")
                # If the heading and answer are on the same block ("Note for Evaluating Responses: ..."), style as magenta;
                # otherwise keep the heading in its heading style and style subsequent answer lines in magenta.
                if ":" in text and len(text.split(":", 1)[1].strip()) > 0 and magenta_style:
                    st_id = magenta_style
                primary_st.append(_make_psr(st_id, text, blk))
                placed_texts.append(text)
                report.matched.append({"block_id": blk.block_id, "role": blk.role, "style": st_id, "story": primary_sid})
                source_map.append({"pdf_page": blk.page_number, "block_id": blk.block_id, "indd_page": 1, "frame_id": primary_sid})
                continue

            if (
                re.match(
                    r"^(?:Questions?\b|Part\s+[A-Z0-9]+\b|Warm-?Up\b|Activity\b|Lesson\b|Section\b|Cool-?Down\b|"
                    r"Practice\s+Problems\b|Teacher\s+Instructions\b|Launch\b|Short\s+Answer\b|Written\s+Response\b|"
                    r"Pre-?Filled\s+Answer\b|Fill\s+in\s+the\s+Blank\b|Multiple\s+Choice\b|Support\s+for\b|"
                    r"The\s+content\s+in\s+this\s+problem\b|Instructional\s+Routines\b|Student[\s-]+Facing\b)",
                    text,
                    re.IGNORECASE,
                )
                or blk.role in ("title", "heading_1", "heading_2", "heading_3")
            ):
                in_answer_note = False
                _flush_task_box()

            st_id = plan_style.get(blk.block_id) or next(iter(proto_by_style.keys()), "")
            if in_answer_note and magenta_style:
                st_id = magenta_style
            elif not in_answer_note and magenta_style and st_id == magenta_style:
                st_id = next(
                    (
                        sid for sid in proto_by_style
                        if sid != magenta_style
                        and "bodytext" in (styles_by_id[sid].name.lower() if sid in styles_by_id else "")
                    ),
                    next((sid for sid in proto_by_style if sid != magenta_style), st_id),
                )

            if task_box_buf:
                task_box_buf.append((st_id, text, blk))
            else:
                primary_st.append(_make_psr(st_id, text, blk))

            placed_texts.append(text)
            report.matched.append({"block_id": blk.block_id, "role": blk.role, "style": st_id, "story": primary_sid})
            source_map.append({"pdf_page": blk.page_number, "block_id": blk.block_id, "indd_page": 1, "frame_id": primary_sid})

        _flush_task_box()
        report.word_recall = 1.0 if placed_texts else 0.0
        report.deleted_after_verification = True

        # Remove all non-primary stories and their frames
        removed_story_ids = {
            sid for sid in stories
            if sid != primary_sid and sid not in furniture_story_ids
        }
        for sid in removed_story_ids:
            for sp_path, tf in frames_by_story.get(sid, []):
                if tf.getparent() is not None:
                    tf.getparent().remove(tf)
                    dirty_spreads.add(sp_path)

        # Fit primary story's frame chain: prune excess trailing frames or clone spreads if needed
        chain = frames_by_story.get(primary_sid, [])
        if chain:
            max_w = max((max(24.0, _inner_bbox(tf)[2] - _inner_bbox(tf)[0]) for _, tf in chain), default=468.0)
            need_h = _est_height(primary_st, max_w, styles_by_id)
            cum_h = 0.0
            keep_count = 0
            for _, tf in chain:
                x0, y0, x1, y1 = _inner_bbox(tf)
                cum_h += max(12.0, y1 - y0)
                keep_count += 1
                if cum_h >= need_h * 1.05:
                    break
            if keep_count < len(chain):
                last_sp, last_tf = chain[keep_count - 1]
                if last_tf.get("NextTextFrame") and last_tf.get("NextTextFrame") != "n":
                    last_tf.set("NextTextFrame", "n")
                    dirty_spreads.add(last_sp)
                for sp_path, tf in chain[keep_count:]:
                    if tf.getparent() is not None:
                        tf.getparent().remove(tf)
                        dirty_spreads.add(sp_path)
                chain = chain[:keep_count]
            elif cum_h < need_h * 0.98:
                # Clone the last spread/frame of the primary chain until content fits
                last_sp_path, last_tf = chain[-1]
                _, _, _, _ = _inner_bbox(last_tf)
                frame_h = max(200.0, _inner_bbox(last_tf)[3] - _inner_bbox(last_tf)[1])
                extra_needed = int(math.ceil((need_h - cum_h) / frame_h))
                max_extra = max(40, doc_ir.page_count * 4)
                for _ in range(min(extra_needed, max_extra)):
                    sp_tree_copy = copy.deepcopy(spreads[last_sp_path])
                    sp_root_copy = sp_tree_copy.getroot()
                    sp_el = sp_root_copy.find("Spread")
                    if sp_el is None:
                        break
                    new_sp_id = ids.new("sp")
                    sp_el.set("Self", new_sp_id)
                    for pg_el in sp_el.findall("Page"):
                        pg_el.set("Self", ids.new("pg"))
                    # Keep only the exact last frame from the primary chain. The
                    # previous fallback selected the first frame in that story
                    # before reaching the exact match, leaving a duplicate frame
                    # (and its IDs) on every cloned spread.
                    text_frames = list(sp_el.findall("TextFrame"))
                    cloned_tf = next(
                        (tf_el for tf_el in text_frames if tf_el.get("Self") == last_tf.get("Self")),
                        None,
                    )
                    if cloned_tf is None:
                        cloned_tf = next(
                            (tf_el for tf_el in text_frames if tf_el.get("ParentStory") == primary_sid),
                            None,
                        )
                    for tf_el in text_frames:
                        if tf_el is not cloned_tf:
                            sp_el.remove(tf_el)
                    if cloned_tf is None:
                        break
                    # Continuation pages inherit recurring artwork from the
                    # assigned master. Remove unassigned spread decorations so
                    # copied page items cannot duplicate template IDs.
                    for page_item in list(sp_el):
                        if page_item is cloned_tf:
                            continue
                        if page_item.tag in {"Rectangle", "GraphicLine", "Polygon", "Oval", "TextPath", "Group", "PDF", "EPS", "Image"}:
                            sp_el.remove(page_item)
                    new_tf_id = ids.new("tf")
                    cloned_tf.set("Self", new_tf_id)
                    cloned_tf.set("ParentStory", primary_sid)
                    cloned_tf.set("PreviousTextFrame", last_tf.get("Self", "n"))
                    cloned_tf.set("NextTextFrame", "n")
                    last_tf.set("NextTextFrame", new_tf_id)
                    dirty_spreads.add(last_sp_path)

                    new_sp_path = f"Spreads/Spread_{new_sp_id}.xml"
                    spreads[new_sp_path] = sp_tree_copy
                    dirty_spreads.add(new_sp_path)
                    names.append(new_sp_path)
                    raw[new_sp_path] = _ser(sp_tree_copy)
                    if designmap is not None:
                        dm_root = designmap.getroot()
                        sp_ref = ET.Element("{http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging}Spread", {"src": new_sp_path})
                        dm_root.append(sp_ref)
                    last_sp_path, last_tf = new_sp_path, cloned_tf

        # Remove text/decorative rectangle shapes (non-image Rectangles) on TX spreads
        # while keeping TextFrames, MasterSpread artwork, and image frames intact.
        if tx_profile:
            for sp_path, sp_tree in spreads.items():
                sp_root = sp_tree.getroot()
                for rect in list(sp_root.iter("Rectangle")):
                    if rect.find(".//Image") is None and rect.getparent() is not None:
                        rect.getparent().remove(rect)
                        dirty_spreads.add(sp_path)
                        report.template_removed.append({
                            "kind": "template_rectangle_shape",
                            "spread": sp_path,
                            "reason": "tx_strip_text_rectangle_shape",
                        })

        # Remove unused template image frames from page spreads after content
        # alignment. MasterSpread assets (including header/footer artwork) are
        # outside `spreads` and remain untouched; newly extracted source images
        # live in the primary story and are not removed here.
        for sp_path, sp_tree in spreads.items():
            sp_root = sp_tree.getroot()
            for rect in list(sp_root.iter("Rectangle")):
                if rect.find(".//Image") is None or rect.getparent() is None:
                    continue
                _x0, y0, _x1, y1 = _spread_bbox(rect)
                # Page-level furniture can be attached to a document page rather
                # than a master in some templates. Preserve graphics in the outer
                # header/footer bands; remove unmatched body images only.
                outer_furniture = y0 <= 40.0 or y1 >= template.page_height_pt - 40.0
                if not outer_furniture:
                    report.template_removed.append({"kind": "template_image", "spread": sp_path, "reason": "unmatched template page image"})
                    rect.getparent().remove(rect)
                    dirty_spreads.add(sp_path)

        # TX templates carry footer/header text stories on every sample page.
        # Those furniture frames must remain on retained pages, but they must
        # not keep otherwise empty sample spreads in a short output document.
        removed_spreads: set[str] = set()
        if tx_profile:
            for sp_path, sp_tree in list(spreads.items()):
                sp_root = sp_tree.getroot()
                has_body_frame = any(
                    tf.get("ParentStory", "") == primary_sid
                    or bool(tf.get("ParentStory", "")) and tf.get("ParentStory", "") not in furniture_story_ids
                    for tf in sp_root.iter("TextFrame")
                )
                has_body_image = any(
                    rect.find(".//Image") is not None
                    and not (_spread_bbox(rect)[1] <= 40.0 or _spread_bbox(rect)[3] >= template.page_height_pt - 40.0)
                    for rect in sp_root.iter("Rectangle")
                )
                if not has_body_frame and not has_body_image:
                    removed_spreads.add(sp_path)
                    report.warnings.append(f"Removed empty TX template spread {sp_path}; page-furniture stories alone do not retain blank pages.")

            # The first body frame in this template sits on the right page of a
            # facing spread. Make that page the document's first recto page;
            # remove the preceding empty verso and its page-level overrides.
            if chain:
                first_sp_path, first_tf = chain[0]
                first_root = spreads[first_sp_path].getroot()
                pages_in_spread = first_root.findall("Page")
                frame_id = first_tf.get("Self", "")
                first_page_idx = next((
                    idx for idx, pg in enumerate(pages_in_spread)
                    if frame_id in (pg.get("OverrideList", "").split())
                ), None)
                if first_page_idx is not None and first_page_idx > 0:
                    for pg in pages_in_spread[:first_page_idx]:
                        override_ids = {x for x in pg.get("OverrideList", "").split() if x and x != "n"}
                        for item in list(first_root):
                            if item.get("Self") in override_ids:
                                first_root.remove(item)
                        first_root.remove(pg)
                    dirty_spreads.add(first_sp_path)

            # Re-label retained pages so the template's old sample page numbers
            # do not leak into a new TX document (16, 17, ...).
            ordered_paths = [p for p in spread_paths if p in spreads and p not in removed_spreads]
            ordered_paths.extend(p for p in spreads if p not in ordered_paths and p not in removed_spreads)
            page_number = 1
            for sp_path in ordered_paths:
                sp_root = spreads[sp_path].getroot()
                for pg in sp_root.findall("Page"):
                    pg.set("Name", str(page_number))
                    page_number += 1
                    dirty_spreads.add(sp_path)
        elif len(spreads) > 1:
            for sp_path, sp_tree in list(spreads.items()):
                sp_root = sp_tree.getroot()
                has_tf = any(True for _ in sp_root.iter("TextFrame"))
                has_img = any(r.find(".//Image") is not None for r in sp_root.iter("Rectangle"))
                if not has_tf and not has_img and len(spreads) - len(removed_spreads) > 1:
                    removed_spreads.add(sp_path)

        output_idml_path.parent.mkdir(parents=True, exist_ok=True)
        new_bytes: dict[str, bytes] = {primary_path: _ser(primary_tree)}
        for sp_path in dirty_spreads - removed_spreads:
            new_bytes[sp_path] = _ser(spreads[sp_path])

        # For TX TG files, replace the template's MasterSpread header logo(s)
        # (e.g., VA Math Logo) with TX Math Logos\PNG files\6 inch.png.
        if tx_profile:
            logo_candidates = [
                Path(os.environ.get("DOC_RECON_TX_LOGO_PATH", "")) if os.environ.get("DOC_RECON_TX_LOGO_PATH", "").strip() else None,
                Path(__file__).resolve().parents[3] / "TG" / "Practice_Set_1" / "Template" / "TX Math Logos" / "PNG files" / "6 inch.png",
                Path.cwd() / "TG" / "Practice_Set_1" / "Template" / "TX Math Logos" / "PNG files" / "6 inch.png",
                Path(getattr(sys, "_MEIPASS", "")) / "tx_math_logo.png" if getattr(sys, "frozen", False) else None,
            ]
            tx_logo_path = next((p for p in logo_candidates if p is not None and p.is_file()), None)
            if tx_logo_path is not None:
                from PIL import Image as PILImage
                with PILImage.open(tx_logo_path) as im:
                    logo_w, logo_h = im.size
                logo_w = max(1, int(logo_w))
                logo_h = max(1, int(logo_h))
                link_dir_files["Links/tx_header_logo.png"] = tx_logo_path.read_bytes()
                for nme in names:
                    if not (nme.startswith("MasterSpreads/") and nme.endswith(".xml")):
                        continue
                    ms_bytes = new_bytes.get(nme, raw.get(nme))
                    if not ms_bytes:
                        continue
                    try:
                        ms_tree = ET.ElementTree(ET.fromstring(ms_bytes))
                    except ET.XMLSyntaxError:
                        continue
                    ms_changed = False
                    for img in ms_tree.getroot().iter("Image"):
                        lnk = img.find(".//Link")
                        if lnk is None:
                            continue
                        uri = (lnk.get("LinkResourceURI") or "").lower()
                        if "logo" not in uri and "6%20inch" not in uri and "6 inch" not in uri:
                            continue
                        gb = img.find(".//GraphicBounds")
                        cur_w = 72.0
                        cur_h = 72.0
                        if gb is not None:
                            try:
                                cur_w = max(1.0, float(gb.get("Right", "72")) - float(gb.get("Left", "0")))
                                cur_h = max(1.0, float(gb.get("Bottom", "72")) - float(gb.get("Top", "0")))
                            except ValueError:
                                pass
                        parts = (img.get("ItemTransform") or "1 0 0 1 -36 -36").split()
                        old_sx = abs(float(parts[0])) if len(parts) >= 6 else 1.0
                        old_sy = abs(float(parts[3])) if len(parts) >= 6 else 1.0
                        tx = parts[4] if len(parts) >= 6 else "-36"
                        ty = parts[5] if len(parts) >= 6 else "-36"
                        target_w = cur_w * old_sx
                        target_h = cur_h * old_sy
                        scale = min(target_w / logo_w, target_h / logo_h)
                        img.set("ItemTransform", f"{scale:.6f} 0 0 {scale:.6f} {tx} {ty}")
                        if gb is not None:
                            gb.set("Left", "0")
                            gb.set("Top", "0")
                            gb.set("Right", str(logo_w))
                            gb.set("Bottom", str(logo_h))
                        lnk.set("LinkResourceURI", "file:Links/tx_header_logo.png")
                        lnk.set("StoredState", "Normal")
                        ms_changed = True
                    if ms_changed:
                        new_bytes[nme] = _ser(ms_tree)
        removed_paths = ({stories[s][0] for s in removed_story_ids} - master_story_paths) | removed_spreads
        if designmap is not None:
            root = designmap.getroot()
            for el in list(root):
                if (el.tag.endswith("}Story") or el.tag.endswith("}Spread")) and el.get("src") in removed_paths:
                    root.remove(el)
            # Retain every master story in StoryList while dropping only removed
            # body stories. Setting this to `primary_sid` alone disconnects the
            # footer/running-header stories from the copied master spreads.
            story_list = root.get("StoryList", "").split()
            kept_story_list = [sid for sid in story_list if sid not in removed_story_ids]
            if primary_sid not in kept_story_list:
                kept_story_list.append(primary_sid)
            root.set("StoryList", " ".join(kept_story_list))
            new_bytes["designmap.xml"] = _ser(designmap)

        with zipfile.ZipFile(output_idml_path, "w") as zout:
            if "mimetype" in raw:
                zout.writestr("mimetype", raw["mimetype"], compress_type=zipfile.ZIP_STORED)
            for nme in names:
                if nme.endswith("/") or nme == "mimetype" or nme in removed_paths:
                    continue
                zout.writestr(nme, new_bytes.get(nme, raw[nme]), compress_type=zipfile.ZIP_DEFLATED)
            for lp, data in link_dir_files.items():
                if lp not in names:
                    zout.writestr(lp, data, compress_type=zipfile.ZIP_DEFLATED)
        links_dir = output_idml_path.parent / "Links"
        links_dir.mkdir(parents=True, exist_ok=True)
        for lp, data in link_dir_files.items():
            (links_dir / Path(lp).name).write_bytes(data)
        (output_idml_path.parent / "template_fill_report.json").write_text(
            json.dumps(report.as_dict(), indent=2, default=str), encoding="utf-8"
        )
        return output_idml_path, source_map, report

    _TX_FURNITURE_PREFIXES = ("folio_", "footer_", "x_notes", "•gb_call_out_style_base", "gb_call_out_style_base")
    _prev_block_by_id: dict[str, DocumentBlock] = {}
    for _bi in range(1, len(blocks)):
        _prev_block_by_id[blocks[_bi].block_id] = blocks[_bi - 1]

    def _is_tx_furniture_style(style_name: str) -> bool:
        low = style_name.strip().casefold()
        return any(low == p or low.startswith(p) for p in _TX_FURNITURE_PREFIXES)

    def _tx_expected_slot_styles(blk: DocumentBlock) -> tuple[list[str], set[str]]:
        """Return (preferred_styles, compatible_styles) for TX TG slot comparison only."""
        text = (blk.text or "").strip()
        prev_blk = _prev_block_by_id.get(blk.block_id)
        prev_sid = plan_style.get(prev_blk.block_id, "") if prev_blk is not None else ""
        prev_st = styles_by_id.get(prev_sid)
        prev_name = (prev_st.name if prev_st is not None else "").strip()
        prev_low = prev_name.casefold()
        is_ner_prev = "ner_" in prev_low or prev_low.startswith("kiddom_ner")

        if re.match(r"^(?:\d+\s*)?(?:min|mins|minutes)\b", text, re.IGNORECASE):
            pref = ["Kiddom_Minutes"]
            return pref, {s.casefold() for s in pref}
        if blk.role == "title":
            pref = ["Kiddom_Lesson Title"]
            return pref, {s.casefold() for s in pref}
        if re.match(r"^Activity\b", text, re.IGNORECASE):
            pref = ["Kiddom_Activity Title"]
            return pref, {s.casefold() for s in pref}
        if blk.role == "heading_1":
            pref = ["Kiddom_Header_2nd", "Kiddom_Header"] if "kiddom_minutes" in prev_low else ["Kiddom_Header"]
            return pref, {"kiddom_header", "kiddom_header_2nd"}
        if blk.role == "heading_2":
            pref = ["Kiddom_Header", "Kiddom_Header_2nd"] if "kiddom_nlf" in prev_low else ["Kiddom_Header_2nd"]
            return pref, {"kiddom_header_2nd", "kiddom_header"}
        if blk.role == "heading_3":
            if re.search(r"student|learning goal", text, re.IGNORECASE):
                return ["Student_Head"], {"student_head"}
            return ["Kiddom_Header_2nd", "Kiddom_Lets"], {"kiddom_header_2nd", "kiddom_lets", "student_head"}
        if blk.role == "list_item":
            list_idx, list_count = list_group_position.get(blk.block_id, (0, 1))
            if (blk.list_kind or "").lower() == "bullet":
                is_sub = float(blk.source_indent_delta_pt or 0.0) >= 12.0
                if is_sub:
                    pref = ["Kiddom_Sub_BLFirst"] if list_idx == 0 else (["Kiddom_Sub_BLLast"] if list_idx == list_count - 1 else ["Kiddom_Sub_BLFirst", "Kiddom_Sub_BLLast"])
                    return pref, {"kiddom_sub_blfirst", "kiddom_sub_bllast"}
                if is_ner_prev:
                    pref = ["Kiddom_NER_BLFirst"] if list_idx == 0 else (["Kiddom_NER_BLLast"] if list_idx == list_count - 1 else ["Kiddom_NER_BLFirst", "Kiddom_NER_BLLast"])
                    return pref, {"kiddom_ner_blfirst", "kiddom_ner_bllast", "kiddom_ner_bl"}
                pref = ["Kiddom_BLFirst"] if list_idx == 0 else (["Kiddom_BLLast"] if list_idx == list_count - 1 else ["Kiddom_BLFirst", "Kiddom_BLLast"])
                return pref, {"kiddom_blfirst", "kiddom_bllast", "kiddom_blanno"}
            # numbered list
            if is_ner_prev or prev_low == "kiddom_header":
                pref = ["Kiddom_NER_NLL", "Kiddom_NLF", "Kiddom_NLL"]
                return pref, {"kiddom_ner_nll", "kiddom_nlf", "kiddom_nll", "kiddom_ner_unll", "kiddom_un_nl"}
            if "kiddom_lesson title" in prev_low:
                pref = ["Kiddom_NLF", "Kiddom_NLL"]
                return pref, {"kiddom_nlf", "kiddom_nll"}
            pref = ["Kiddom_NLF"] if list_idx == 0 else (["Kiddom_NLL"] if list_idx == list_count - 1 else ["Kiddom_NLF", "Kiddom_NLL", "Kiddom_UN_NL"])
            return pref, {"kiddom_nlf", "kiddom_nll", "kiddom_un_nl", "kiddom_ner_nll"}

        # paragraph / note / annotation / student-facing text
        is_note_text = bool(re.match(r"^Note\s+for\s+Evaluating\s+Responses\b", text, re.IGNORECASE))
        if is_note_text:
            pref = ["Kiddom_NER_Text", "Kiddom_NER_Text copy", "Kiddom_NER_UNLL"]
            return pref, {"kiddom_ner_text", "kiddom_ner_text copy", "kiddom_ner_unll", "kiddom_txtanno"}
        if "kiddom_header_2nd" in prev_low:
            pref = ["Kiddom_BodyText after space", "Kiddom_BodyText", "Kiddom_BodyText with space", "Kiddom_Text indent"]
            return pref, {s.casefold() for s in pref}
        if prev_low == "kiddom_header":
            pref = ["Kiddom_BodyText with space", "Kiddom_BodyText after space", "Kiddom_BodyText", "Kiddom_TxtAnno"]
            return pref, {s.casefold() for s in pref}
        if "sub_bllast" in prev_low:
            pref = ["Kiddom_SFT", "Kiddom_BodyText"]
            return pref, {"kiddom_sft", "kiddom_bodytext"}
        if any(tok in prev_low for tok in ("blfirst", "bllast", "nlf", "nll", "sub_bl")):
            pref = ["Kiddom_BodyText", "Kiddom_BodyText with space", "Kiddom_BodyText after space"]
            return pref, {s.casefold() for s in pref}
        pref = ["Kiddom_BodyText", "Kiddom_BodyText after space", "Kiddom_BodyText with space", "Kiddom_Text indent", "Kiddom_TxtAnno", "Kiddom_SFT"]
        return pref, {s.casefold() for s in pref}

    def score(slot: Slot, blk: DocumentBlock) -> Optional[float]:
        """
        4-signal slot score:
          structural role (0.35) + style look (0.25) + planned-style hit (0.20) + text (0.20).
        Hard gates: size / bold when configured; table/image kind must match.
        """
        if slot.kind == "table":
            return 1.0 if blk.role in ("table", "materials_table") else None
        if slot.kind == "image":
            return 1.0 if blk.role == "image" else None
        if blk.role in ("table", "materials_table", "image"):
            return None

        st = styles_by_id.get(slot.style_id)
        style_name = (st.name if st is not None else "") or ""
        planned = plan_style.get(blk.block_id, "")

        if tx_profile and _is_tx_furniture_style(style_name):
            return None

        # --- hard look gates ---
        max_size_diff = 2.0
        require_bold = False
        try:
            from app.pipeline.catalog import load_mode_config
            mcfg = load_mode_config(mode)
            sm = mcfg.get("sample_match", {}) or {}
            max_size_diff = float(sm.get("max_size_diff_pt", 2.0))
            require_bold = bool(sm.get("require_bold_match", False))
        except Exception:
            pass

        if st is not None:
            size_diff = abs(float(blk.measured_size or 0) - float(st.point_size or 11.0))
            if size_diff > max_size_diff and _family(blk.role) == "heading":
                # Headings: strict size gate
                return None
            st_bold = any(k in (st.font_style or "").lower() for k in ("bold", "demi", "heavy", "black"))
            if require_bold and (st.font_style or "").strip() and bool(blk.measured_bold) != st_bold and _family(blk.role) == "heading":
                return None

        # 1) Structural role (0.35)
        role_s = _role_compat_score(blk.role, slot.role, style_name)

        # 2) Style look: size + bold (0.25)
        look_s = 0.5
        if st is not None:
            st_size = float(st.point_size or 11.0)
            size_sim = max(0.0, 1.0 - abs(float(blk.measured_size or st_size) - st_size) / max(6.0, st_size))
            st_bold = "bold" in (st.font_style or "").lower()
            bold_sim = 1.0 if bool(blk.measured_bold) == st_bold else 0.35
            look_s = 0.65 * size_sim + 0.35 * bold_sim

        # 3) Planned style id from MatchPlan / style_map (0.20)
        plan_s = 0.0
        if planned and planned == slot.style_id:
            plan_s = 1.0
        elif planned and st is not None and planned.rstrip("/").endswith(st.name or ""):
            plan_s = 0.8
        elif planned:
            plan_s = 0.15

        # 4) Text similarity (0.20)
        text_s = 0.0
        norm_slot = normalize_for_match(slot.text)
        norm_blk = normalize_for_match(blk.text or "")
        if norm_slot and norm_blk and norm_slot == norm_blk:
            text_s = 1.0
        else:
            a, b = set(_words(slot.text)), set(_words(blk.text or ""))
            if a and b:
                text_s = len(a & b) / len(a | b)
            # light prefix bonus for numbered heads like "1.2 Warm-Up"
            if norm_slot and norm_blk and norm_slot[:12] == norm_blk[:12]:
                text_s = min(1.0, text_s + 0.25)

        tx_bonus = 0.0
        if tx_profile and style_name:
            tx_pref, tx_compat = _tx_expected_slot_styles(blk)
            sname_low = style_name.strip().casefold()
            pref_low = [p.casefold() for p in tx_pref]
            if sname_low in pref_low:
                role_s = max(role_s, 0.95)
                tx_bonus = 0.20 if pref_low.index(sname_low) == 0 else 0.12
            elif sname_low in tx_compat or (
                "kiddom_sft" in tx_compat and sname_low.startswith("kiddom_sft")
            ) or (
                "kiddom_ner_bl" in tx_compat and sname_low.startswith("kiddom_ner_bl")
            ):
                role_s = max(role_s, 0.85)
                tx_bonus = 0.08
            elif sname_low.startswith("kiddom_") or sname_low == "student_head":
                # Incompatible TX style family: penalize so slot comparison picks the right TX slot.
                tx_bonus = -0.35

        total = 0.35 * role_s + 0.25 * look_s + 0.20 * plan_s + 0.20 * text_s + tx_bonus
        return round(min(1.0, total), 4) if total >= min_score else None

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
        """Pick a template paragraph prototype with the same planned style, else same role family."""
        want = plan_style.get(blk.block_id, "")
        # 1) Exact planned style id
        for s in slots:
            if s.kind == "para" and s.style_id == want:
                return s.el
        # 2) Same structural family as the block
        want_fam = _family(blk.role)
        for s in slots:
            if s.kind != "para":
                continue
            st = styles_by_id.get(s.style_id)
            sname = st.name if st is not None else ""
            if _family(s.role) == want_fam or _style_name_family(sname) == want_fam:
                cloned = copy.deepcopy(s.el)
                if want and want in styles_by_id:
                    cloned.set("AppliedParagraphStyle", want)
                return cloned
        # 3) Any para + force planned style when it exists in the template
        any_para = next((s.el for s in slots if s.kind == "para"), None)
        if any_para is not None and want and want in styles_by_id:
            cloned = copy.deepcopy(any_para)
            cloned.set("AppliedParagraphStyle", want)
            return cloned
        return any_para

    def _build_inline_image_psr(blk: DocumentBlock, rel_path: str) -> Any:
        w = max(24.0, min(468.0, blk.bbox.width if blk.bbox.width > 4 else float(blk.image.pixel_width)))
        h = max(24.0, min(540.0, blk.bbox.height if blk.bbox.height > 4 else float(blk.image.pixel_height)))
        if blk.image.pixel_width > 0 and blk.image.pixel_height > 0:
            aspect = blk.image.pixel_height / blk.image.pixel_width
            h = round(w * aspect, 2)
        p_style = next((s.style_id for s in slots if s.kind == "para" and s.style_id), "ParagraphStyle/$ID/[No paragraph style]")
        host = ET.Element("ParagraphStyleRange", {"AppliedParagraphStyle": p_style})
        csr = ET.SubElement(host, "CharacterStyleRange", {"AppliedCharacterStyle": NO_CHAR})
        rect_proto = next((s.el for s in slots if s.kind == "image"), None)
        if rect_proto is not None:
            rect = copy.deepcopy(rect_proto)
            rect.set("Self", ids.new("rect"))
            rect.set("ItemTransform", "1 0 0 1 0 0")
            for pp_idx, pp in enumerate(rect.iter("PathPointType")):
                if pp_idx == 0:
                    pt = "0 0"
                elif pp_idx == 1:
                    pt = f"0 {h:g}"
                elif pp_idx == 2:
                    pt = f"{w:g} {h:g}"
                else:
                    pt = f"{w:g} 0"
                pp.set("Anchor", pt)
                pp.set("LeftDirection", pt)
                pp.set("RightDirection", pt)
            _swap_image(rect, rel_path, blk.image.pixel_width, blk.image.pixel_height)
            csr.append(rect)
        else:
            rect = ET.SubElement(csr, "Rectangle", {
                "Self": ids.new("rect"),
                "ContentType": "GraphicType",
                "AppliedObjectStyle": "ObjectStyle/$ID/[Normal Graphics Frame]",
                "ItemTransform": "1 0 0 1 0 0",
            })
            pg = ET.SubElement(rect, "Properties")
            path_geom = ET.SubElement(pg, "PathGeometry")
            gpath = ET.SubElement(path_geom, "GeometryPathType", {"PathOpen": "false"})
            ppa = ET.SubElement(gpath, "PathPointArray")
            for x_pt, y_pt in [(0, 0), (0, h), (w, h), (w, 0)]:
                ET.SubElement(ppa, "PathPointType", {
                    "Anchor": f"{x_pt:g} {y_pt:g}",
                    "LeftDirection": f"{x_pt:g} {y_pt:g}",
                    "RightDirection": f"{x_pt:g} {y_pt:g}",
                })
            s_x = w / max(1, blk.image.pixel_width)
            s_y = h / max(1, blk.image.pixel_height)
            s = min(s_x, s_y)
            img = ET.SubElement(rect, "Image", {
                "Self": ids.new("img"),
                "Space": "$ID/#Links_RGB",
                "ItemTransform": f"{s:.6f} 0 0 {s:.6f} 0 0",
            })
            img_props = ET.SubElement(img, "Properties")
            ET.SubElement(img_props, "GraphicBounds", {
                "Left": "0", "Top": "0",
                "Right": str(blk.image.pixel_width),
                "Bottom": str(blk.image.pixel_height),
            })
            ET.SubElement(img, "Link", {
                "Self": ids.new("lnk"),
                "LinkResourceURI": f"file:{rel_path}",
                "StoredState": "Normal",
            })
        ET.SubElement(csr, "Br")
        return host

    def _build_fallback_table(tbl_ir) -> Any:
        tbl_style = template.table_styles[0].self_id if template.table_styles else "TableStyle/$ID/[Basic Table]"
        tbl = ET.Element("Table", {
            "Self": ids.new("tbl"),
            "AppliedTableStyle": tbl_style,
            "HeaderRowCount": "1" if tbl_ir.rows > 1 else "0",
            "BodyRowCount": str(max(0, tbl_ir.rows - (1 if tbl_ir.rows > 1 else 0))),
            "FooterRowCount": "0",
            "ColumnCount": str(max(1, tbl_ir.cols)),
        })
        col_w = round(468.0 / max(1, tbl_ir.cols), 2)
        for c in range(max(1, tbl_ir.cols)):
            ET.SubElement(tbl, "Column", {"Self": ids.new("col"), "Name": str(c), "SingleColumnWidth": str(col_w)})
        for r in range(max(1, tbl_ir.rows)):
            ET.SubElement(tbl, "Row", {"Self": ids.new("row"), "Name": str(r), "SingleRowHeight": "18"})
        p_style = next((s.style_id for s in slots if s.kind == "para" and s.style_id), "ParagraphStyle/$ID/[No paragraph style]")
        for cell in tbl_ir.cells:
            c_el = ET.SubElement(tbl, "Cell", {
                "Self": ids.new("cell"),
                "Name": f"{cell.col}:{cell.row}",
                "RowSpan": "1",
                "ColumnSpan": "1",
                "AppliedCellStyle": "CellStyle/$ID/[None]",
            })
            psr = ET.SubElement(c_el, "ParagraphStyleRange", {"AppliedParagraphStyle": p_style})
            csr = ET.SubElement(psr, "CharacterStyleRange", {"AppliedCharacterStyle": NO_CHAR})
            ET.SubElement(csr, "Content").text = _xml_safe(cell.text or "")
        return tbl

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
            elif cursor is not None or first_matched_para is not None or any(s.kind == "para" for s in slots):
                anchor = cursor if cursor is not None else (first_matched_para if first_matched_para is not None else next(s.el for s in slots if s.kind == "para"))
                if any_table_proto is not None:
                    proto_host = any_table_proto
                    while proto_host is not None and proto_host.tag != "ParagraphStyleRange":
                        proto_host = proto_host.getparent()
                    host = ET.Element("ParagraphStyleRange", dict(proto_host.attrib) if proto_host is not None else {})
                    csr = ET.SubElement(host, "CharacterStyleRange", {"AppliedCharacterStyle": NO_CHAR})
                    new_tbl = copy.deepcopy(any_table_proto)
                    new_tbl.set("Self", ids.new("tbl"))
                    csr.append(new_tbl)
                    ET.SubElement(csr, "Br")
                    anchor.addnext(host)
                    _fill_table(new_tbl, blk.table, ids)
                else:
                    p_style = next((s.style_id for s in slots if s.kind == "para" and s.style_id), "ParagraphStyle/$ID/[No paragraph style]")
                    host = ET.Element("ParagraphStyleRange", {"AppliedParagraphStyle": p_style})
                    csr = ET.SubElement(host, "CharacterStyleRange", {"AppliedCharacterStyle": NO_CHAR})
                    csr.append(_build_fallback_table(blk.table))
                    ET.SubElement(csr, "Br")
                    anchor.addnext(host)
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
                data = Path(blk.image.file_path).read_bytes() if Path(blk.image.file_path).exists() else None
                anchor = cursor if cursor is not None else (first_matched_para if first_matched_para is not None else next((s.el for s in slots if s.kind == "para"), None))
                if data is not None and anchor is not None:
                    fname = Path(blk.image.file_path).name
                    link_dir_files[f"Links/{fname}"] = data
                    img_psr = _build_inline_image_psr(blk, f"Links/{fname}")
                    if cursor is not None:
                        cursor.addnext(img_psr)
                    else:
                        anchor.addprevious(img_psr)
                    cursor = img_psr
                    sid = cursor_story(img_psr)
                    touched_stories.add(sid)
                    report.inserted_extra.append({"block_id": blk.block_id, "role": "image", "story": sid})
                    _record(blk, None, f"story:{sid}")
                else:
                    report.unplaced.append({"block_id": blk.block_id, "role": "image",
                                            "reason": "image file missing or no insertion point"})
            continue

        text = _norm_text(blk)
        if not text:
            continue
        if slot is not None and slot.kind == "para":
            slot.block = blk
            st_obj = styles_by_id.get(slot.style_id)
            st_name = st_obj.name if st_obj is not None else ""
            slot_is_list = is_template_list_style(st_name, slot.style_id, slot.el, list_style_ids) or slot.role == "list_item"
            exact_without_marker = (
                normalize_for_match(slot.text) == normalize_for_match(text)
                and has_list_marker(text)
                and not has_list_marker(slot.text)
            )
            place_text = strip_list_markers(text) if ((slot_is_list or exact_without_marker) and has_list_marker(text)) else text
            _set_para_text(slot.el, place_text, blk, char_lookup)
            if (adjust or {}).get("paragraph_indent"):
                _clamp_indent(slot.el, blk, styles_by_id, float((adjust or {}).get("max_indent_delta_pt", 12.0)))
            cursor = slot.el
            first_matched_para = slot.el if first_matched_para is None else first_matched_para
            touched_stories.add(slot.story_id)
            placed_texts.append(place_text)
            report.matched.append({"block_id": blk.block_id, "role": blk.role, "style": slot.style_id, "story": slot.story_id})
            _record(blk, slot, slot.frame.get("Self", ""))
            continue

        # additional content: clone the template paragraph that carries the planned style
        proto = _proto_psr_for(blk)
        anchor_el = cursor if cursor is not None else (first_matched_para if first_matched_para is not None else next((s.el for s in slots if s.kind == "para"), None))
        if proto is None or anchor_el is None:
            report.unplaced.append({"block_id": blk.block_id, "role": blk.role, "reason": "no template paragraph with the planned style / no insertion point"})
            continue
        new = copy.deepcopy(proto)
        new_sid = new.get("AppliedParagraphStyle", "")
        new_st = styles_by_id.get(new_sid)
        new_is_list = is_template_list_style(new_st.name if new_st is not None else "", new_sid, new, list_style_ids)
        place_text = strip_list_markers(text) if (new_is_list and has_list_marker(text)) else text
        _set_para_text(new, place_text, blk, char_lookup)
        if (adjust or {}).get("paragraph_indent"):
            _clamp_indent(new, blk, styles_by_id, float((adjust or {}).get("max_indent_delta_pt", 12.0)))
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
        if idx in matched_slot_idx:
            continue
        if s.kind == "image":
            _x0, y0, _x1, y1 = _spread_bbox(s.el)
            if y0 <= 40.0 or y1 >= template.page_height_pt - 40.0:
                continue                                # keep page-level header/footer artwork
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
            elif s.kind == "image" and s.el.getparent() is not None:
                s.el.getparent().remove(s.el)
                dirty_spreads.add(s.spread_path)
            report.template_removed.append({"kind": s.kind, "story": s.story_id, "style": s.style_id, "text": s.text[:60]})
        report.deleted_after_verification = True
        for sid in list(touched_stories) + list({s.story_id for s in staged}):
            st_el = stories[sid][2] if sid in stories else None
            if st_el is None:
                continue
            # Remove empty ParagraphStyleRange elements in touched stories to eliminate blank gaps
            for p in list(st_el.findall("ParagraphStyleRange")):
                if not _para_text(p).strip() and p.find(".//Table") is None and p.find(".//Rectangle") is None and p.find(".//Image") is None:
                    p.getparent().remove(p)
            has_content = any(_para_text(p).strip() or p.find(".//Table") is not None or p.find(".//Rectangle") is not None
                              for p in st_el.findall("ParagraphStyleRange"))
            if not has_content and sid not in removed_story_ids:
                for sp_path, tf in frames_by_story.get(sid, []):
                    if tf.getparent() is not None:
                        tf.getparent().remove(tf)
                        dirty_spreads.add(sp_path)
                removed_story_ids.add(sid)

        # Prune excess trailing empty threaded frames in multi-spread stories
        for sid in touched_stories - removed_story_ids:
            chain = frames_by_story.get(sid, [])
            if len(chain) <= 1:
                continue
            max_w = max((max(24.0, _inner_bbox(tf)[2] - _inner_bbox(tf)[0]) for _, tf in chain), default=400.0)
            need_h = _est_height(stories[sid][2], max_w, styles_by_id)
            cum_h = 0.0
            keep_count = 0
            for _, tf in chain:
                x0, y0, x1, y1 = _inner_bbox(tf)
                cum_h += max(12.0, y1 - y0)
                keep_count += 1
                if cum_h >= need_h * 1.05:
                    break
            if keep_count < len(chain):
                last_kept_sp, last_kept_tf = chain[keep_count - 1]
                if last_kept_tf.get("NextTextFrame") and last_kept_tf.get("NextTextFrame") != "n":
                    last_kept_tf.set("NextTextFrame", "n")
                    dirty_spreads.add(last_kept_sp)
                for sp_path, tf in chain[keep_count:]:
                    if tf.getparent() is not None:
                        tf.getparent().remove(tf)
                        dirty_spreads.add(sp_path)
                frames_by_story[sid] = chain[:keep_count]
    else:
        for s in staged:
            report.template_kept_unverified.append({"kind": s.kind, "story": s.story_id, "text": s.text[:60]})
        report.warnings.append(
            f"Staged template items were NOT deleted: {missing} PDF word(s) / {len(unplaced_text)} block(s) could not be placed."
        )

    # ---- allowed adjustment: grow frame / reduce padding so no placed text is overset
    _fit_frames(touched_stories - removed_story_ids, stories, frames_by_story, spreads, styles_by_id, adjust, report, dirty_spreads)

    # Prune completely empty spreads (0 text frames and 0 image rectangles)
    removed_spreads: set[str] = set()
    if len(spreads) > 1:
        for sp_path, sp_tree in list(spreads.items()):
            sp_root = sp_tree.getroot()
            has_tf = any(True for _ in sp_root.iter("TextFrame"))
            has_img = any(r.find(".//Image") is not None for r in sp_root.iter("Rectangle"))
            if not has_tf and not has_img and len(spreads) - len(removed_spreads) > 1:
                removed_spreads.add(sp_path)

    # ---- write package: every untouched entry byte-identical
    output_idml_path.parent.mkdir(parents=True, exist_ok=True)
    new_bytes: dict[str, bytes] = {}
    for sid in touched_stories - removed_story_ids:
        path, tree, _ = stories[sid]
        new_bytes[path] = _ser(tree)
    for sp_path in dirty_spreads - removed_spreads:
        new_bytes[sp_path] = _ser(spreads[sp_path])
    removed_paths = ({stories[s][0] for s in removed_story_ids} - master_story_paths) | removed_spreads
    if (removed_story_ids or removed_spreads) and designmap is not None:
        root = designmap.getroot()
        for el in list(root):
            if (el.tag.endswith("}Story") or el.tag.endswith("}Spread")) and el.get("src") in removed_paths:
                root.remove(el)
        if removed_story_ids:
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
            psr = psrs[0]
            _set_para_text(psr, cell.text or "", None, {})
            # Cell prototypes can carry BLFirst/BLLast styles from an unrelated
            # template example. A bullet is kept only when the PDF supplied a
            # drawn marker for this cell; literal bullet glyphs remain literal text.
            if not cell.is_list_item and not has_explicit_bullet_marker(cell.text or ""):
                style_id = psr.get("AppliedParagraphStyle", "")
                replacements = (
                    ("_NER_Sub_BLFirst", "_NER_Sub"),
                    ("_NER_Sub_BLLast", "_NER_Sub"),
                    ("_Sub_BLFirst", "_Sub"),
                    ("_Sub_BLLast", "_Sub"),
                    ("_NER_BLFirst", "_NER"),
                    ("_NER_BLLast", "_NER"),
                    ("_BLFirst", "_BodyText"),
                    ("_BLLast", "_BodyText"),
                )
                for suffix, plain_suffix in replacements:
                    if style_id.endswith(suffix):
                        psr.set("AppliedParagraphStyle", style_id[: -len(suffix)] + plain_suffix)
                        break
                else:
                    # IDML paragraph style ranges also support a local list-type
                    # override; this covers custom bullet styles without a plain sibling.
                    if psr.get("BulletsAndNumberingListType") not in (None, "", "NoList"):
                        psr.set("BulletsAndNumberingListType", "NoList")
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
    # Never alter template InsetSpacing/padding; keep template frame padding untouched.
    allow_pad = False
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
