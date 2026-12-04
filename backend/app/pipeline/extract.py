from pathlib import Path
from typing import Optional

import fitz

from app.pipeline.ir import BBox, DocumentBlock, DocumentIR, TextSpan, VectorRectIR
from app.pipeline.pdf_analyzer import analyze_pdf


def _group_stacked_fractions(spans: list[TextSpan]) -> list[TextSpan]:
    """
    R-E5 / R-MA1: Group stacked numerator/denominator spans (e.g. 1/2, 3/4, 1/3)
    into a single atomic TextSpan so mixed numbers like '6 1/2' and '64 3/4' are never split.
    """
    if len(spans) < 2:
        return spans

    used: set[int] = set()
    grouped: list[TextSpan] = []

    for i, sp_a in enumerate(spans):
        if i in used or sp_a.bbox is None:
            continue
        t_a = sp_a.text.strip()
        if t_a.isdigit() and len(t_a) <= 3 and sp_a.font_size <= 11.5:
            cx_a = (sp_a.bbox.x0 + sp_a.bbox.x1) / 2.0
            # Look for denominator directly below sp_a
            best_j = None
            for j, sp_b in enumerate(spans):
                if j == i or j in used or sp_b.bbox is None:
                    continue
                t_b = sp_b.text.strip()
                if not (t_b.isdigit() and len(t_b) <= 3 and sp_b.font_size <= 11.5):
                    continue
                cx_b = (sp_b.bbox.x0 + sp_b.bbox.x1) / 2.0
                dy = sp_b.bbox.y0 - sp_a.bbox.y0
                if abs(cx_a - cx_b) <= 8.0 and 4.0 <= dy <= 18.0:
                    best_j = j
                    break
            if best_j is not None:
                sp_b = spans[best_j]
                used.add(i)
                used.add(best_j)
                merged_bbox = BBox(
                    x0=min(sp_a.bbox.x0, sp_b.bbox.x0),
                    y0=min(sp_a.bbox.y0, sp_b.bbox.y0),
                    x1=max(sp_a.bbox.x1, sp_b.bbox.x1),
                    y1=max(sp_a.bbox.y1, sp_b.bbox.y1),
                )
                grouped.append(
                    TextSpan(
                        text=f"{t_a}/{sp_b.text.strip()}",
                        font_name=sp_a.font_name,
                        font_size=max(sp_a.font_size, sp_b.font_size),
                        bold=sp_a.bold,
                        italic=sp_a.italic,
                        color_hex=sp_a.color_hex,
                        bbox=merged_bbox,
                        origin_y=sp_a.origin_y,
                    )
                )
                continue
        used.add(i)
        grouped.append(sp_a)

    # Sort left-to-right within visual lines (using 20pt line band so stacked fractions stay with their line)
    grouped.sort(key=lambda s: (round(((s.bbox.y0 + s.bbox.y1) * 0.5 if s.bbox else 0.0) / 20.0), s.bbox.x0 if s.bbox else 0.0))
    return grouped


def _rebuild_table_cells_by_whole_spans(page_ir_blocks: list[DocumentBlock]) -> None:
    """
    R-TB2: Rebuild each table cell's text strictly from whole TextSpans assigned by bbox centre,
    never character-slicing across cell borders.
    """
    for blk in page_ir_blocks:
        if blk.role != "table" or blk.table is None:
            continue
        for cell in blk.table.cells:
            if not cell.spans:
                continue
            orig_spans = list(cell.spans)
            grouped = _group_stacked_fractions(cell.spans)
            parts: list[str] = []
            for sp in grouped:
                t = sp.text.replace("\xa0", " ").strip()
                if t:
                    parts.append(t)
            cell.text = " ".join(parts).strip()
            # Keep original math spans untouched for faithful rendering
            cell.spans = orig_spans


def _merge_inline_math_blocks(blocks: list[DocumentBlock]) -> list[DocumentBlock]:
    """
    Merge standalone inline math / fraction-denominator blocks (e.g. '4' under '3' in '64 3/4')
    into their parent text block when their bounding boxes overlap or sit inline on the same line.
    """
    if len(blocks) < 2:
        return blocks

    merged: list[DocumentBlock] = []
    skip: set[int] = set()
    for i, blk_a in enumerate(blocks):
        if i in skip:
            continue
        if blk_a.role in ("table", "image", "equation"):
            merged.append(blk_a)
            continue

        cur = blk_a.model_copy(deep=True)
        for j in range(i + 1, len(blocks)):
            if j in skip:
                continue
            blk_b = blocks[j]
            if blk_b.role in ("table", "image", "equation"):
                continue
            b_txt = blk_b.text.strip()
            # Check if blk_b is a short math/fraction fragment overlapping or adjacent on the same line
            y_overlap = min(cur.bbox.y1, blk_b.bbox.y1) >= max(cur.bbox.y0, blk_b.bbox.y0) - 6.0
            x_near = blk_b.bbox.x0 >= cur.bbox.x0 - 4.0 and blk_b.bbox.x0 <= cur.bbox.x1 + 12.0
            if y_overlap and x_near and len(b_txt) <= 16 and not blk_b.role.startswith("heading"):
                cur.spans.extend(blk_b.spans)
                cur.bbox = BBox(
                    x0=min(cur.bbox.x0, blk_b.bbox.x0),
                    y0=min(cur.bbox.y0, blk_b.bbox.y0),
                    x1=max(cur.bbox.x1, blk_b.bbox.x1),
                    y1=max(cur.bbox.y1, blk_b.bbox.y1),
                )
                skip.add(j)
        merged.append(cur)
    return merged


def extract_pdf(
    pdf_path: Path,
    assets_dir: Path,
    tesseract_cmd: Optional[str] = None,
) -> DocumentIR:
    """R-E1..R-E6: Extract structured DocumentIR with whole-span table assignment and math fraction grouping."""
    doc_ir = analyze_pdf(pdf_path=pdf_path, assets_dir=assets_dir, tesseract_cmd=tesseract_cmd)

    for page in doc_ir.pages:
        page.blocks = _merge_inline_math_blocks(page.blocks)
        _rebuild_table_cells_by_whole_spans(page.blocks)
        for blk in page.blocks:
            if blk.role != "table" and blk.spans:
                # Split any span containing \xa0 placeholder so inline math (e.g. 64 3/4, x) slots in at its exact x0
                expanded_spans: list[TextSpan] = []
                for sp in blk.spans:
                    if "\xa0" in sp.text and sp.bbox is not None:
                        parts = sp.text.split("\xa0")
                        total_len = max(1, len(sp.text))
                        cur_x = sp.bbox.x0
                        span_w = sp.bbox.width
                        for p_txt in parts:
                            p_w = span_w * (len(p_txt) / total_len)
                            if p_txt.strip():
                                expanded_spans.append(
                                    TextSpan(
                                        text=p_txt.strip(),
                                        font_name=sp.font_name,
                                        font_size=sp.font_size,
                                        bold=sp.bold,
                                        italic=sp.italic,
                                        color_hex=sp.color_hex,
                                        bbox=BBox(x0=cur_x, y0=sp.bbox.y0, x1=cur_x + p_w, y1=sp.bbox.y1),
                                        origin_y=sp.origin_y,
                                    )
                                )
                            cur_x += p_w + (span_w / total_len)
                    else:
                        expanded_spans.append(sp)

                orig_blk_spans = list(blk.spans)
                grouped = _group_stacked_fractions(expanded_spans)
                if any("/" in s.text for s in grouped) or len(expanded_spans) != len(orig_blk_spans) or any("\xa0" in s.text for s in orig_blk_spans):
                    lines: list[list[TextSpan]] = []
                    for sp in grouped:
                        y_mid = ((sp.bbox.y0 + sp.bbox.y1) * 0.5) if sp.bbox else blk.bbox.y0
                        if not lines:
                            lines.append([sp])
                        else:
                            prev_mid = ((lines[-1][0].bbox.y0 + lines[-1][0].bbox.y1) * 0.5) if lines[-1][0].bbox else y_mid
                            if abs(y_mid - prev_mid) > 12.0:
                                lines.append([sp])
                            else:
                                lines[-1].append(sp)
                    rebuilt_lines = []
                    for ln in lines:
                        ln.sort(key=lambda s: s.bbox.x0 if s.bbox else 0.0)
                        rebuilt_lines.append(" ".join(s.text.replace("\xa0", " ").strip() for s in ln if s.text.strip()))
                    rebuilt = "\n".join(rebuilt_lines).strip()
                    if rebuilt:
                        blk.text = rebuilt
                # Keep original math spans untouched for faithful rendering
                blk.spans = orig_blk_spans

        # R-C4: Ensure strict top-to-bottom, left-to-right reading order
        page.blocks.sort(key=lambda b: (round(b.bbox.y0, 1), round(b.bbox.x0, 1)))
        for idx, blk in enumerate(page.blocks, start=1):
            blk.reading_order = idx

    return doc_ir
