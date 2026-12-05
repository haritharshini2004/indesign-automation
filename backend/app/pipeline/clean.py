import re
from collections import Counter
from typing import Any

from app.pipeline.catalog import load_global_config, load_mode_config
from app.pipeline.ir import DocumentBlock, DocumentIR, VectorRectIR


QUESTION_RE = re.compile(r"^QUESTION\s+\d+\b", re.IGNORECASE)
PART_RE = re.compile(r"^PART\s+[A-Z0-9]+\b", re.IGNORECASE)
LABEL_RE = re.compile(r"^(Name|Date|Class|Period|Kiddom\s+Texas\s+Math)\b", re.IGNORECASE)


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
        for blk in page.blocks:
            if blk.role in ("image", "table", "equation"):
                kept_blocks.append(blk)
                continue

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
                # Lists: when structure analysis already decided (confirmed or rejected) the text regex must not
                # override it - that regex is exactly what turned prose into bullets and bullets into prose.
                if r_role == "list_item" and blk.list_detected is not None:
                    continue
                if r_pat.match(txt) and blk.measured_size >= min_sz:
                    blk.role = r_role
                    matched_rule = True
                    break
            if not matched_rule and blk.list_detected is not True and LABEL_RE.match(txt) and len(txt) < 80:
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
