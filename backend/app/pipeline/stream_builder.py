import re
from collections import Counter
from typing import Any

from pydantic import BaseModel, Field

from app.pipeline.ir import DocumentBlock, DocumentIR, TableCellIR, TableIR


HYPHEN_BREAK_RE = re.compile(r"([A-Za-z]{2,})-\s*$")
FIGURE_NUM_RE = re.compile(r"\b(?:Figure|Fig\.?|Table|Chart|Exhibit)\s+(\d+(?:\.\d+)?)", re.IGNORECASE)
CROSS_REF_RE = re.compile(r"\b(?:see\s+page\s+\d+|as\s+in\s+Section\s+\d+(?:\.\d+)?|Section\s+\d+(?:\.\d+)?)", re.IGNORECASE)
class ContentStreamResult(BaseModel):
    blocks: list[DocumentBlock] = Field(default_factory=list)
    removed_furniture: list[dict[str, Any]] = Field(default_factory=list)
    continuations: dict[str, Any] = Field(default_factory=dict)
    cross_references: list[dict[str, Any]] = Field(default_factory=list)


def _is_furniture_candidate(blk: DocumentBlock, page_h: float) -> bool:
    if blk.role in ("table", "image", "equation"):
        return False
    y0, y1 = blk.bbox.y0, blk.bbox.y1
    in_edge_band = y0 < 30.0 or y1 > (page_h - 30.0)
    if not in_edge_band:
        return False
    txt = blk.text.strip()
    if re.fullmatch(r"\d{1,4}(?:\s*/\s*\d{1,4})?", txt):
        return True
    if "http://" in txt.lower() or "https://" in txt.lower() or "app." in txt.lower():
        return True
    return len(txt) < 120


def build_unified_content_stream(doc_ir: DocumentIR) -> ContentStreamResult:
    """Build one ordered content stream across all pages, removing furniture and merging continuations."""
    removed_furniture: list[dict[str, Any]] = []
    cross_references: list[dict[str, Any]] = []

    # 1. Detect repeated running headers/footers across pages
    edge_text_counts: Counter[str] = Counter()
    if doc_ir.page_count >= 2:
        for page in doc_ir.pages:
            seen_on_page: set[str] = set()
            for blk in page.blocks:
                if _is_furniture_candidate(blk, page.height_pt):
                    norm = re.sub(r"\d+", "#", blk.text.strip().lower())
                    if norm not in seen_on_page:
                        edge_text_counts[norm] += 1
                        seen_on_page.add(norm)

    repeated_norms = {
        norm for norm, cnt in edge_text_counts.items()
        if cnt >= max(2, int(doc_ir.page_count * 0.5))
    }

    raw_stream: list[DocumentBlock] = []
    for p_idx, page in enumerate(doc_ir.pages):
        first_on_page = True
        for blk in page.blocks:
            if _is_furniture_candidate(blk, page.height_pt):
                norm = re.sub(r"\d+", "#", blk.text.strip().lower())
                if norm in repeated_norms or (
                    doc_ir.page_count == 1
                    and (re.fullmatch(r"\d{1,4}(?:\s*/\s*\d{1,4})?", blk.text.strip()) or "http" in blk.text.lower())
                ):
                    removed_furniture.append({
                        "page": page.page_number,
                        "block_id": blk.block_id,
                        "text": blk.text.strip(),
                        "reason": "page_furniture",
                    })
                    continue

            blk_copy = blk.model_copy(deep=True)
            if p_idx > 0 and first_on_page:
                blk_copy.after_page_break = True
            first_on_page = False
            raw_stream.append(blk_copy)

    # 2. Merge continuations across page boundaries
    merged: list[DocumentBlock] = []
    paragraphs_merged = 0
    hyphens_rejoined = 0
    tables_merged = 0
    repeated_headers_removed = 0
    list_group_counter = 0
    active_list_group: str | None = None

    for blk in raw_stream:
        # Record cross-references
        if blk.text:
            for m in CROSS_REF_RE.finditer(blk.text):
                cross_references.append({
                    "page": blk.page_number,
                    "block_id": blk.block_id,
                    "reference": m.group(0),
                })

        # Track list groups across pages
        if blk.role == "list_item":
            if active_list_group is None:
                list_group_counter += 1
                active_list_group = f"list_{list_group_counter}"
            blk.list_group_id = active_list_group
        elif blk.role not in ("image", "table"):
            active_list_group = None

        if merged and blk.after_page_break:
            prev = merged[-1]

            # A. Hyphenated word or split paragraph across page break
            if prev.role == "paragraph" and blk.role == "paragraph":
                prev_txt = prev.text.rstrip()
                next_txt = blk.text.lstrip()
                same_style = abs(prev.measured_size - blk.measured_size) <= 1.0
                no_terminal = bool(prev_txt) and prev_txt[-1] not in ".?!:"
                starts_lower = bool(next_txt) and next_txt[0].islower()

                hyph_m = HYPHEN_BREAK_RE.search(prev_txt)
                if hyph_m and next_txt and next_txt[0].isalpha():
                    prev.text = prev_txt[:-1] + next_txt
                    prev.spans.extend(blk.spans)
                    hyphens_rejoined += 1
                    paragraphs_merged += 1
                    continue
                if same_style and (no_terminal or starts_lower):
                    prev.text = prev_txt + " " + next_txt
                    prev.spans.extend(blk.spans)
                    paragraphs_merged += 1
                    continue

            # B. Table split across pages
            if prev.role == "table" and blk.role == "table" and prev.table and blk.table:
                if prev.table.cols == blk.table.cols:
                    # Check if first row of next table repeats header row of prev table
                    prev_hdr = [c.text.strip().lower() for c in prev.table.cells if c.row == 0]
                    next_hdr = [c.text.strip().lower() for c in blk.table.cells if c.row == 0]
                    skip_first = (prev_hdr == next_hdr and any(prev_hdr))
                    if skip_first:
                        repeated_headers_removed += 1

                    row_offset = prev.table.rows - (1 if skip_first else 0)
                    new_cells: list[TableCellIR] = list(prev.table.cells)
                    for c in blk.table.cells:
                        if skip_first and c.row == 0:
                            continue
                        new_cells.append(
                            TableCellIR(
                                row=c.row + row_offset,
                                col=c.col,
                                text=c.text,
                                is_header=False,
                                bbox=c.bbox,
                                spans=c.spans,
                                is_list_item=c.is_list_item,
                            )
                        )
                    prev.table = TableIR(
                        rows=prev.table.rows + blk.table.rows - (1 if skip_first else 0),
                        cols=prev.table.cols,
                        cells=new_cells,
                    )
                    tables_merged += 1
                    continue

        merged.append(blk)

    # 3. Link figures/tables with captions across pages by number
    captions_by_key: dict[str, str] = {}
    for blk in merged:
        if blk.role == "caption" and blk.text:
            m = FIGURE_NUM_RE.search(blk.text)
            if m:
                captions_by_key[m.group(1)] = blk.block_id

    linked_figures = 0
    for idx, blk in enumerate(merged):
        if blk.role in ("image", "table"):
            # Check immediate neighbor caption or numbered match
            if idx + 1 < len(merged) and merged[idx + 1].role == "caption":
                blk.linked_caption_id = merged[idx + 1].block_id
                linked_figures += 1
            elif captions_by_key:
                # Assign first unlinked caption on same/next page if single figure
                for cap_id in captions_by_key.values():
                    blk.linked_caption_id = cap_id
                    linked_figures += 1
                    break

    return ContentStreamResult(
        blocks=merged,
        removed_furniture=removed_furniture,
        continuations={
            "paragraphs_merged": paragraphs_merged,
            "hyphens_rejoined": hyphens_rejoined,
            "tables_merged": tables_merged,
            "repeated_headers_removed": repeated_headers_removed,
            "linked_figures": linked_figures,
        },
        cross_references=cross_references,
    )
