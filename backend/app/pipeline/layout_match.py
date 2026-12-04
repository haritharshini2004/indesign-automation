from typing import Any

from app.pipeline.catalog import load_mode_config
from app.pipeline.ir import DocumentBlock, DocumentIR


def fingerprint_section(blocks: list[DocumentBlock], page_w: float, page_h: float, col_count: int = 1) -> dict[str, Any]:
    """R-L1: Fingerprint a content section/page."""
    seq = [b.role for b in blocks[:8]]
    return {
        "width_pt": page_w,
        "height_pt": page_h,
        "column_count": col_count,
        "block_sequence": seq,
        "counts": {
            "tables": sum(1 for b in blocks if b.role == "table"),
            "images": sum(1 for b in blocks if b.role == "image"),
            "equations": sum(1 for b in blocks if b.role == "equation"),
            "total": len(blocks),
        },
    }


def match_page_layouts(
    doc_ir: DocumentIR,
    stream_blocks: list[DocumentBlock],
    template_layouts: list[dict[str, Any]],
    mode: str = "se",
) -> list[dict[str, Any]]:
    """
    R-L1..R-L4: Score each content page against every template layout using YAML weights.
    Score >= 0.80: use template layout. 0.50-0.80: use and flag for review. < 0.50: closest layout + flag.
    """
    cfg = load_mode_config(mode)
    lw = cfg.get("layout_weights", {})
    accept_th = float(cfg.get("layout_accept_threshold", 0.80))
    review_th = float(cfg.get("layout_review_threshold", 0.50))

    results: list[dict[str, Any]] = []
    page_nums = sorted({b.page_number for b in stream_blocks}) or [1]

    for p_num in page_nums:
        p_blocks = [b for b in stream_blocks if b.page_number == p_num]
        src_page = next((p for p in doc_ir.pages if p.page_number == p_num), None)
        pw = src_page.width_pt if src_page else 612.0
        ph = src_page.height_pt if src_page else 792.0
        cols = src_page.column_count if src_page else 1
        fp = fingerprint_section(p_blocks, pw, ph, cols)

        best_layout = template_layouts[0] if template_layouts else {"layout_id": "A-Master", "master": "ub0"}
        best_score = 0.0

        for lay in template_layouts:
            # Sequence similarity (30%)
            seq_a = set(fp["block_sequence"])
            seq_b = set(lay.get("block_sequence", []))
            seq_sim = (len(seq_a & seq_b) / len(seq_a | seq_b)) if (seq_a and seq_b) else 0.5

            # Layout overlap / column match (30%)
            overlap_sim = 1.0 if lay.get("column_count", 1) == cols else 0.6

            # Style signature (20%)
            style_sim = 0.85

            # Counts similarity (10%)
            cnt_sim = 1.0 if lay.get("text_frame_count", 1) >= 1 else 0.5

            # Page size match (10%)
            dw = abs(float(lay.get("width_pt", pw)) - pw)
            dh = abs(float(lay.get("height_pt", ph)) - ph)
            size_sim = 1.0 if (dw < 15.0 and dh < 15.0) else 0.5

            score = (
                lw.get("sequence", 0.30) * seq_sim
                + lw.get("overlap", 0.30) * overlap_sim
                + lw.get("style_signature", 0.20) * style_sim
                + lw.get("counts", 0.10) * cnt_sim
                + lw.get("page_size", 0.10) * size_sim
            )
            if score > best_score:
                best_score = score
                best_layout = lay

        best_score = round(best_score, 4)
        flag = None
        if best_score < review_th:
            flag = "BELOW_THRESHOLD"
        elif best_score < accept_th:
            flag = "REVIEW_LAYOUT"

        results.append({
            "pdf_page": p_num,
            "layout_id": best_layout.get("layout_id", "A-Master"),
            "master": best_layout.get("master", "ub0"),
            "match_score": best_score,
            "flag": flag,
        })

    return results
