import re
from collections import Counter
from typing import Any

from app.pipeline.catalog import load_global_config, load_mode_config
from app.pipeline.ir import DocumentBlock, DocumentIR, VectorRectIR


QUESTION_RE = re.compile(r"^QUESTION\s+\d+\b", re.IGNORECASE)
PART_RE = re.compile(r"^PART\s+[A-Z0-9]+\b", re.IGNORECASE)
LABEL_RE = re.compile(r"^(Name|Date|Class|Period|Kiddom\s+Texas\s+Math)\b", re.IGNORECASE)
SHOW_ANSWER_BUTTON_RE = re.compile(
    r"^\s*(?:Show|Hide)\s+Answer(?:\s*[:\-–—]?\s*\(?\d+(?:\.\d+)?\s*(?:points?|pts?)\)?)?\s*$",
    re.IGNORECASE,
)
WEB_QUESTION_BADGE_INLINE_RE = re.compile(
    r"(?:\b\d+(?:\.\d+)?\s*(?:points?|pts?)\s+)?"
    r"\b(?:(?:Show|Hide)\s+Answer|Short\s+Answer|Pre-?Filled\s+Answer|Written\s+Response|"
    r"Fill\s+in\s+the\s+Blank|Multiple\s+Choice|True\s*/\s*False|Matching|Essay|Hot\s+Spot|"
    r"Drag\s+and\s+Drop|Drawing)\b"
    r"(?:\s*[:\-–—]?\s*\(?\d+(?:\.\d+)?\s*(?:points?|pts?)\)?)?",
    re.IGNORECASE,
)
WEB_TEXT_FIELD_BOILERPLATE_RE = re.compile(
    r"Students\s+will\s+have\s+a\s+text\s+field\s+to\s+enter\s+their\s+response\.?"
    r"(?:\s*If\s+you\s+do\s+not\s+want\s+the\s+question\s+to\s+be\s+auto-?scored,\s*leave\s+this\s+section\s+blank\.?)?",
    re.IGNORECASE,
)
AUTO_SCORED_TAIL_RE = re.compile(
    r"If\s+you\s+do\s+not\s+want\s+the\s+question\s+to\s+be\s+auto-?scored,\s*leave\s+this\s+section\s+blank\.?",
    re.IGNORECASE,
)
ANSWER_SLOT_LABEL_RE = re.compile(r"^\s*Answer\s*:?\s*$", re.IGNORECASE)
ANSWER_SLOT_INLINE_RE = re.compile(r"^\s*Answer\s*:\s*\S+", re.IGNORECASE)
ANSWER_BOUNDARY_RE = re.compile(
    r"^\s*(?:Note\s+for\s+Evaluating\s+Responses|Part\s+[A-Z0-9]+|Question\s*\d*|Questions|"
    r"The\s+content\s+in\s+this\s+problem|Warm-?Up|Activity|Lesson|Section|Cool-?Down|"
    r"Practice\s+Problems|Teacher\s+Instructions|Launch|Instructional\s+Routines|Student[\s-]+Facing)\b",
    re.IGNORECASE,
)
POINTS_LABEL_RE = re.compile(r"^\s*\(?\d+(?:\.\d+)?\s*(?:points?|pts?)\)?\s*$", re.IGNORECASE)


def _matches_artifact(text: str, patterns: list[re.Pattern[str]]) -> bool:
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if any(p.search(s) for p in patterns):
            return True
    return False


def _filter_non_table_lines(page_vectors: list[VectorRectIR], page_blocks: list[DocumentBlock]) -> list[VectorRectIR]:
    """
    R-O1 / R-TB4: Keep only real standalone lines (Name/Date underlines, answer lines),
    discarding table border rectangles and answer-box rectangles inside tables.
    """
    table_boxes = [b.bbox for b in page_blocks if b.role == "table"]
    kept: list[VectorRectIR] = []
    for vec in page_vectors:
        vb = vec.bbox
        # Discard anything inside or overlapping a table
        in_table = any(
            vb.x0 >= tb.x0 - 4 and vb.x1 <= tb.x1 + 4 and vb.y0 >= tb.y0 - 4 and vb.y1 <= tb.y1 + 4
            for tb in table_boxes
        )
        if in_table:
            continue
        # Keep horizontal rules / answer lines (height <= 3pt, width >= 24pt)
        if vb.height <= 3.0 and vb.width >= 24.0:
            kept.append(vec)
    return kept


def clean_document(doc_ir: DocumentIR, mode: str = "se") -> tuple[DocumentIR, list[dict[str, Any]]]:
    """
    R-C1..R-C4: Remove browser print artifacts, refine heading hierarchy (QUESTION > PART),
    normalise whitespace/Unicode, and filter non-table standalone lines.
    """
    g_cfg = load_global_config()
    cfg = load_mode_config(mode)
    art_cfg = g_cfg.get("artifacts", {})
    margin_zones = art_cfg.get("margin_zones", {})
    top_zone = float(margin_zones.get("top_pt", 32.0))
    bot_zone = float(margin_zones.get("bottom_pt", 32.0))
    repeat_ratio = float(art_cfg.get("repeat_threshold", 0.5))

    raw_patterns = cfg.get("artifact_patterns") or art_cfg.get("regex") or []
    compiled_patterns = [re.compile(p, re.IGNORECASE) for p in raw_patterns]

    # Classify rules from config
    classify_cfg = g_cfg.get("classify", {})
    heading_max_words = int(classify_cfg.get("heading_max_words", 18))
    classify_rules = classify_cfg.get("rules", [])
    compiled_rules = [
        (r.get("role", "paragraph"), re.compile(r["regex"], re.IGNORECASE), float(r.get("min_size", 0.0)))
        for r in classify_rules if r.get("regex")
    ]

    # Detect repeated edge text across pages
    edge_counts: Counter[str] = Counter()
    if doc_ir.page_count >= 2:
        for page in doc_ir.pages:
            seen: set[str] = set()
            for blk in page.blocks:
                if blk.bbox.y0 < top_zone or blk.bbox.y1 > page.height_pt - bot_zone:
                    norm = re.sub(r"\d+", "#", blk.text.strip().lower())
                    if norm and norm not in seen:
                        edge_counts[norm] += 1
                        seen.add(norm)
    repeated_edges = {n for n, c in edge_counts.items() if c >= max(2, int(doc_ir.page_count * repeat_ratio))}

    removed_log: list[dict[str, Any]] = []
    cleaned_ir = doc_ir.model_copy(deep=True)

    for page in cleaned_ir.pages:
        kept_blocks: list[DocumentBlock] = []
        # PDF exports may expose interactive answer controls as ordinary text
        # (either standalone button blocks or inline inside a text block).
        # Only match the button/badge label itself and a nearby point-count component;
        # keep normal lesson sentences that mention answers or points.
        answer_button_ids: set[str] = set()
        answer_buttons = [
            b for b in page.blocks
            if SHOW_ANSWER_BUTTON_RE.fullmatch((b.text or "").strip())
            or WEB_QUESTION_BADGE_INLINE_RE.search(b.text or "")
        ]
        for b in answer_buttons:
            if SHOW_ANSWER_BUTTON_RE.fullmatch((b.text or "").strip()):
                answer_button_ids.add(b.block_id)
        for candidate in page.blocks:
            if not POINTS_LABEL_RE.fullmatch((candidate.text or "").strip()):
                continue
            cb = candidate.bbox
            cx = (cb.x0 + cb.x1) / 2
            cy = (cb.y0 + cb.y1) / 2
            if any(
                abs(cy - (button.bbox.y0 + button.bbox.y1) / 2) <= 24.0
                and abs(cx - (button.bbox.x0 + button.bbox.x1) / 2) <= 300.0
                for button in answer_buttons
            ):
                answer_button_ids.add(candidate.block_id)

        in_removed_answer_slot = False
        for blk in page.blocks:
            blk_txt_stripped = (blk.text or "").strip()
            if blk.block_id in answer_button_ids:
                removed_log.append({
                    "page": page.page_number,
                    "block_id": blk.block_id,
                    "text": blk_txt_stripped,
                    "reason": "answer_button_artifact",
                })
                continue

            if mode == "tg":
                if in_removed_answer_slot:
                    if (
                        blk.role in ("title", "heading_1", "heading_2", "heading_3")
                        or ANSWER_BOUNDARY_RE.match(blk_txt_stripped)
                    ):
                        in_removed_answer_slot = False
                    else:
                        removed_log.append({
                            "page": page.page_number,
                            "block_id": blk.block_id,
                            "text": blk_txt_stripped,
                            "reason": "answer_slot_content_removed",
                        })
                        continue
                if ANSWER_SLOT_LABEL_RE.fullmatch(blk_txt_stripped):
                    in_removed_answer_slot = True
                    removed_log.append({
                        "page": page.page_number,
                        "block_id": blk.block_id,
                        "text": blk_txt_stripped,
                        "reason": "answer_slot_removed",
                    })
                    continue
                if ANSWER_SLOT_INLINE_RE.match(blk_txt_stripped):
                    removed_log.append({
                        "page": page.page_number,
                        "block_id": blk.block_id,
                        "text": blk_txt_stripped,
                        "reason": "answer_slot_removed",
                    })
                    continue

            if blk.role in ("image", "table", "equation"):
                kept_blocks.append(blk)
                continue

            if (
                WEB_QUESTION_BADGE_INLINE_RE.search(blk.text or "")
                or WEB_TEXT_FIELD_BOILERPLATE_RE.search(blk.text or "")
                or AUTO_SCORED_TAIL_RE.search(blk.text or "")
            ):
                orig_inline = blk.text or ""
                stripped_inline = WEB_TEXT_FIELD_BOILERPLATE_RE.sub(" ", orig_inline)
                stripped_inline = AUTO_SCORED_TAIL_RE.sub(" ", stripped_inline)
                stripped_inline = WEB_QUESTION_BADGE_INLINE_RE.sub(" ", stripped_inline)
                stripped_inline = "\n".join(
                    re.sub(r"[ \t]{2,}", " ", ln).strip()
                    for ln in stripped_inline.splitlines()
                ).strip()
                if not stripped_inline:
                    removed_log.append({
                        "page": page.page_number,
                        "block_id": blk.block_id,
                        "text": orig_inline.strip(),
                        "reason": "answer_button_artifact",
                    })
                    continue
                blk.text = stripped_inline
                if blk.spans:
                    cleaned_spans = []
                    for sp in blk.spans:
                        sp_txt = WEB_TEXT_FIELD_BOILERPLATE_RE.sub(" ", sp.text or "")
                        sp_txt = AUTO_SCORED_TAIL_RE.sub(" ", sp_txt)
                        sp_txt = WEB_QUESTION_BADGE_INLINE_RE.sub(" ", sp_txt)
                        sp_txt = re.sub(r"[ \t]{2,}", " ", sp_txt).strip()
                        if sp_txt and not POINTS_LABEL_RE.fullmatch(sp_txt):
                            sp.text = sp_txt
                            cleaned_spans.append(sp)
                    blk.spans = cleaned_spans
                removed_log.append({
                    "page": page.page_number,
                    "block_id": blk.block_id,
                    "text": orig_inline.strip(),
                    "reason": "answer_button_inline_removed",
                })

            txt = blk.text.replace("\xa0", " ").strip()
            in_edge = blk.bbox.y0 < top_zone or blk.bbox.y1 > page.height_pt - bot_zone
            norm = re.sub(r"\d+", "#", txt.lower())

            if in_edge and (_matches_artifact(txt, compiled_patterns) or norm in repeated_edges):
                removed_log.append({
                    "page": page.page_number,
                    "block_id": blk.block_id,
                    "text": txt,
                    "reason": "print_artifact",
                })
                continue

            # Normalise minus/dash/whitespace without changing meaning (R-C3)
            blk.text = txt.replace("\u2212", "-")

            # Apply config classification rules first
            matched_rule = False
            for r_role, r_pat, min_sz in compiled_rules:
                # PDF list structure is decided by explicit glyphs, sequence, and layout.
                # A broad marker regex here would incorrectly turn prose into list items.
                if r_role == "list_item":
                    continue
                if r_pat.match(txt) and blk.measured_size >= min_sz:
                    blk.role = r_role
                    matched_rule = True
                    break
            if not matched_rule and LABEL_RE.match(txt) and len(txt) < 80:
                blk.role = "caption"

            # Enforce heading_max_words: a heading-style paragraph may contain only heading text
            if blk.role in ("title", "heading_1", "heading_2", "heading_3") and len(txt.split()) > heading_max_words:
                blk.role = "paragraph"

            kept_blocks.append(blk)

        # Re-number reading order cleanly
        kept_blocks.sort(key=lambda b: (round(b.bbox.y0, 1), round(b.bbox.x0, 1)))
        for idx, blk in enumerate(kept_blocks, start=1):
            blk.reading_order = idx

        page.blocks = kept_blocks
        # In SE mode keep vector fills/strokes for PDF preview; IDML builder filters table borders & emits real GraphicLines
        if mode != "se":
            page.vectors = _filter_non_table_lines(page.vectors, kept_blocks)

    return cleaned_ir, removed_log
