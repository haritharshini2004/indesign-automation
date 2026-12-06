from pathlib import Path

import fitz

from app.pipeline.content_matcher import MatchPlan
from app.pipeline.ir import DocumentIR, ParagraphStyleSpec, TemplateSpec


def _hex_to_rgb_float(hex_str: str) -> tuple[float, float, float]:
    h = hex_str.lstrip("#")
    if len(h) != 6:
        return (0.0, 0.0, 0.0)
    return (int(h[0:2], 16) / 255.0, int(h[2:4], 16) / 255.0, int(h[4:6], 16) / 255.0)


def _pick_builtin_font(font_family: str, is_bold: bool, is_italic: bool) -> str:
    low = font_family.lower()
    is_sans = any(
        k in low
        for k in (
            "helvetica",
            "arial",
            "myriad",
            "inter",
            "roboto",
            "sans",
            "calibri",
            "lato",
            "open sans",
            "avant garde",
            "proxima",
            "lexend",
        )
    )
    if is_sans:
        if is_bold and is_italic:
            return "hebi"
        if is_bold:
            return "hebo"
        if is_italic:
            return "heit"
        return "helv"
    if is_bold and is_italic:
        return "tibi"
    if is_bold:
        return "tibo"
    if is_italic:
        return "tiit"
    return "tiro"


def _sanitize_builtin_text(text: str) -> str:
    return (
        text.replace("\u2212", "-")
        .replace("\u2013", "-")
        .replace("\u2014", "--")
        .replace("\u00a0", " ")
        .replace("\u00b7", "-")
    )


def _resolve_template_color(
    fill_color_ref: str,
    colors: list,
    fallback_hex: str = "#000000",
) -> tuple[float, float, float]:
    if fill_color_ref and fill_color_ref != "Color/Black":
        for sw in colors:
            if sw.self_id == fill_color_ref or sw.name == fill_color_ref:
                if sw.space == "RGB" and len(sw.values) >= 3:
                    vals = [v / 255.0 if max(sw.values) > 1.0 else v for v in sw.values[:3]]
                    return (vals[0], vals[1], vals[2])
    return _hex_to_rgb_float(fallback_hex)


def _draw_text_guaranteed(
    page: fitz.Page,
    x0: float,
    y0: float,
    width: float,
    max_bottom: float,
    text: str,
    fontsize: float,
    fontname: str,
    color: tuple[float, float, float],
    align: int,
    leading: float,
) -> float:
    text = _sanitize_builtin_text(text)
    chars_per_line = max(14, int(width / max(4.2, fontsize * 0.50)))
    est_lines = sum(max(1, (len(ln) + chars_per_line - 1) // chars_per_line) for ln in text.splitlines())
    box_h = max(leading * 1.4, est_lines * leading + 8.0)

    for _ in range(3):
        rect = fitz.Rect(x0, y0, x0 + width, min(max_bottom, y0 + box_h))
        rc = page.insert_textbox(
            rect,
            text,
            fontsize=fontsize,
            fontname=fontname,
            color=color,
            align=align,
        )
        if rc >= 0:
            return max(leading * 1.1, rect.height - rc)
        box_h *= 1.45

    cur_y = y0 + fontsize
    for ln in text.splitlines():
        if cur_y <= max_bottom:
            page.insert_text((x0, cur_y), ln, fontsize=fontsize, fontname=fontname, color=color)
        cur_y += leading
    return max(leading, cur_y - y0)


def render_reconstructed_pdf(
    doc_ir: DocumentIR,
    template: TemplateSpec,
    match_plan: MatchPlan,
    output_pdf_path: Path,
    mode: str = "se",
    stream_blocks: list | None = None,
) -> Path:
    style_by_id: dict[str, ParagraphStyleSpec] = {s.self_id: s for s in template.paragraph_styles}
    match_by_block = {m.block_id: m for m in match_plan.matched_blocks}

    w = template.page_width_pt
    h = template.page_height_pt
    m = template.margins

    out_doc = fitz.open()

    if mode == "se":
        for page_ir in doc_ir.pages:
            page = out_doc.new_page(width=w, height=h)
            sx = w / max(1.0, page_ir.width_pt)
            sy = h / max(1.0, page_ir.height_pt)
            scale_avg = (sx + sy) / 2.0

            for vec in page_ir.vectors:
                rect = fitz.Rect(vec.bbox.x0 * sx, vec.bbox.y0 * sy, vec.bbox.x1 * sx, vec.bbox.y1 * sy)
                fill = tuple(vec.fill_rgb[:3]) if vec.fill_rgb else None
                stroke = tuple(vec.stroke_rgb[:3]) if vec.stroke_rgb else None
                page.draw_rect(rect, color=stroke, fill=fill, width=max(0.3, vec.stroke_width * scale_avg))

            for blk in page_ir.blocks:
                if blk.role == "image" and blk.image:
                    img_path = Path(blk.image.file_path)
                    if img_path.exists():
                        rect = fitz.Rect(blk.bbox.x0 * sx, blk.bbox.y0 * sy, blk.bbox.x1 * sx, blk.bbox.y1 * sy)
                        page.insert_image(rect, filename=str(img_path))
                    continue

                mb = match_by_block.get(blk.block_id)
                st = style_by_id.get(mb.applied_paragraph_style_id) if mb else None
                tpl_font_family = st.font_family if st else (template.fonts[0] if template.fonts else "Helvetica")

                if blk.role == "table" and blk.table:
                    tbl = blk.table
                    bx0, by0 = blk.bbox.x0 * sx, blk.bbox.y0 * sy
                    bx1, by1 = blk.bbox.x1 * sx, blk.bbox.y1 * sy
                    cell_w = max(12.0, (bx1 - bx0) / max(1, tbl.cols))
                    row_h = max(16.0, (by1 - by0) / max(1, tbl.rows))
                    draw_grid = len(page_ir.vectors) == 0

                    for cell in tbl.cells:
                        if cell.bbox is not None:
                            cx0, cy0 = cell.bbox.x0 * sx, cell.bbox.y0 * sy
                            cx1, cy1 = cell.bbox.x1 * sx, cell.bbox.y1 * sy
                        else:
                            cx0, cy0 = bx0 + cell.col * cell_w, by0 + cell.row * row_h
                            cx1, cy1 = cx0 + cell_w, cy0 + row_h
                        ch = max(12.0, cy1 - cy0)
                        if draw_grid:
                            crect = fitz.Rect(cx0, cy0, cx1, cy1)
                            fill = (0.86, 0.91, 0.96) if cell.is_header else None
                            page.draw_rect(crect, color=(0.55, 0.60, 0.66), fill=fill, width=0.6)
                        if cell.spans:
                            for sp in cell.spans:
                                txt = _sanitize_builtin_text(sp.text)
                                if not txt.strip():
                                    continue
                                fz = max(4.0, sp.font_size * scale_avg)
                                fontname = _pick_builtin_font(tpl_font_family, sp.bold or cell.is_header, sp.italic)
                                color = _hex_to_rgb_float(sp.color_hex)
                                x = (sp.bbox.x0 * sx) if sp.bbox is not None else (cx0 + 5)
                                y = (sp.origin_y * sy) if sp.origin_y is not None else ((sp.bbox.y1 * sy - fz * 0.18) if sp.bbox is not None else (cy0 + ch * 0.65))
                                page.insert_text((x, y), txt, fontsize=fz, fontname=fontname, color=color)
                        elif cell.text:
                            txt = _sanitize_builtin_text(cell.text)
                            fontname = _pick_builtin_font(tpl_font_family, cell.is_header, False)
                            fz = 10.0 * scale_avg
                            if cell.is_header and cell.col > 0:
                                page.insert_textbox(fitz.Rect(cx0 + 3, cy0 + (ch - fz) * 0.35, cx1 - 3, cy1), txt, fontsize=fz, fontname=fontname, color=(0.15, 0.20, 0.25), align=1)
                            else:
                                page.insert_text((cx0 + 5, cy0 + ch * 0.65), txt, fontsize=fz, fontname=fontname, color=(0.08, 0.08, 0.08))
                    continue

                if blk.spans and any(sp.bbox is not None for sp in blk.spans):
                    raw_items: list[tuple[float, float, str, str, float, tuple[float, float, float]]] = []
                    for sp in blk.spans:
                        fz = max(4.0, sp.font_size * scale_avg)
                        fontname = _pick_builtin_font(tpl_font_family, sp.bold, sp.italic)
                        color = _hex_to_rgb_float(sp.color_hex)
                        x = (sp.bbox.x0 * sx) if sp.bbox is not None else (blk.bbox.x0 * sx)
                        y = (sp.origin_y * sy) if sp.origin_y is not None else ((sp.bbox.y1 * sy - fz * 0.18) if sp.bbox is not None else (blk.bbox.y0 * sy + fz))
                        if "\xa0" in sp.text and sp.bbox is not None:
                            parts = sp.text.split("\xa0", 1)
                            lt, rt = _sanitize_builtin_text(parts[0]), _sanitize_builtin_text(parts[1])
                            if lt.strip():
                                raw_items.append((x, y, lt, fontname, fz, color))
                            if rt.strip():
                                lw = fitz.get_text_length(lt, fontname=fontname, fontsize=fz)
                                raw_items.append((x + lw + fz * 0.95, y, rt, fontname, fz, color))
                        else:
                            txt = _sanitize_builtin_text(sp.text)
                            if txt.strip():
                                raw_items.append((x, y, txt, fontname, fz, color))

                    raw_items.sort(key=lambda it: (round(it[1] / 12.0), it[0]))
                    placed_lines: list[tuple[float, float, float]] = []
                    for x, y, txt, fontname, fz, color in raw_items:
                        txt_w = fitz.get_text_length(txt, fontname=fontname, fontsize=fz)
                        for py, plx, prx in placed_lines:
                            if abs(y - py) < fz * 0.55 and x < prx + 1.0 and (x + txt_w) > plx - 1.0:
                                x = prx + 2.0
                        page.insert_text((x, y), txt, fontsize=fz, fontname=fontname, color=color)
                        placed_lines.append((y, x, x + txt_w))
                elif blk.text.strip():
                    txt = _sanitize_builtin_text(blk.text)
                    fz = (st.point_size if st else 10.5) * scale_avg
                    fontname = _pick_builtin_font(tpl_font_family, blk.role in ("title", "heading_1", "heading_2", "heading_3"), False)
                    color = _hex_to_rgb_float(blk.color_hex)
                    page.insert_textbox(fitz.Rect(blk.bbox.x0 * sx, blk.bbox.y0 * sy, blk.bbox.x1 * sx, max(blk.bbox.y1 * sy, blk.bbox.y0 * sy + fz * 1.6)), txt, fontsize=fz, fontname=fontname, color=color)

        out_doc.set_metadata({})
        try:
            out_doc.del_xml_metadata()
        except Exception:
            pass
        out_doc.save(str(output_pdf_path), garbage=4, deflate=True, clean=True)
        out_doc.close()
        return output_pdf_path

    active_blocks = stream_blocks if stream_blocks is not None else [b for p in doc_ir.pages for b in p.blocks]

    # Group by source page or pour continuously into template frames
    pages_nums = sorted({b.page_number for b in active_blocks}) or [1]
    for p_num in pages_nums:
        page_blocks = [b for b in active_blocks if b.page_number == p_num]
        page = out_doc.new_page(width=w, height=h)
        col_count = max(1, m.column_count)
        usable_w = max(72.0, w - m.left - m.right)
        col_w = (usable_w - m.column_gutter * (col_count - 1)) / col_count

        current_col = 0
        cursor_y = m.top

        def _advance_page_or_col(needed_h: float):
            nonlocal page, current_col, cursor_y
            if cursor_y + needed_h <= h - m.bottom:
                return
            if current_col + 1 < col_count:
                current_col += 1
                cursor_y = m.top
            else:
                page = out_doc.new_page(width=w, height=h)
                current_col = 0
                cursor_y = m.top

        for blk in page_blocks:
            col_x0 = m.left + current_col * (col_w + m.column_gutter)

            if blk.role == "image" and blk.image:
                img_path = Path(blk.image.file_path)
                if img_path.exists():
                    aspect = blk.bbox.height / max(1.0, blk.bbox.width)
                    draw_w = min(col_w, max(48.0, blk.bbox.width))
                    draw_h = min(h - m.top - m.bottom, draw_w * aspect)
                    _advance_page_or_col(draw_h + 8.0)
                    col_x0 = m.left + current_col * (col_w + m.column_gutter)
                    rect = fitz.Rect(col_x0, cursor_y, col_x0 + draw_w, cursor_y + draw_h)
                    page.insert_image(rect, filename=str(img_path))
                    cursor_y += draw_h + 10.0
                continue

            if blk.role == "equation" and blk.equation_crop_path and Path(blk.equation_crop_path).exists():
                draw_w = min(col_w, max(48.0, blk.bbox.width))
                draw_h = min(120.0, max(18.0, blk.bbox.height))
                _advance_page_or_col(draw_h + 8.0)
                col_x0 = m.left + current_col * (col_w + m.column_gutter)
                rect = fitz.Rect(col_x0, cursor_y, col_x0 + draw_w, cursor_y + draw_h)
                page.insert_image(rect, filename=blk.equation_crop_path)
                cursor_y += draw_h + 8.0
                continue

            mb = match_by_block.get(blk.block_id)
            st = style_by_id.get(mb.applied_paragraph_style_id) if mb else None
            tpl_font_family = st.font_family if st else (template.fonts[0] if template.fonts else "Helvetica")

            if blk.role == "table" and blk.table:
                tbl = blk.table
                cell_map = {(c.row, c.col): c for c in tbl.cells}
                col_widths = [col_w / max(1, tbl.cols)] * tbl.cols
                if any(c.bbox is not None for c in tbl.cells):
                    raw_col_w = [0.0] * tbl.cols
                    for c in tbl.cells:
                        if c.bbox is not None and 0 <= c.col < tbl.cols:
                            raw_col_w[c.col] = max(raw_col_w[c.col], c.bbox.width)
                    total_raw = sum(raw_col_w)
                    if total_raw > 0:
                        col_widths = [(rw / total_raw) * col_w for rw in raw_col_w]

                row_heights: list[float] = []
                for r in range(tbl.rows):
                    max_lines = 1
                    for c in range(tbl.cols):
                        cell = cell_map.get((r, c))
                        if cell and cell.text:
                            cw = max(24.0, col_widths[c])
                            cpl = max(6, int((cw - 10) / 5.2))
                            lines = sum(max(1, (len(ln) + cpl - 1) // cpl) for ln in cell.text.splitlines())
                            max_lines = max(max_lines, lines)
                    row_heights.append(max(24.0, max_lines * 13.0 + 10.0))

                _advance_page_or_col(min(sum(row_heights) + 8.0, h - m.top - m.bottom))
                col_x0 = m.left + current_col * (col_w + m.column_gutter)

                cur_row_y = cursor_y
                for r in range(tbl.rows):
                    rh = row_heights[r]
                    if cur_row_y + rh > h - m.bottom:
                        page = out_doc.new_page(width=w, height=h)
                        cur_row_y = m.top
                    cur_x = col_x0
                    for c in range(tbl.cols):
                        cw = col_widths[c]
                        crect = fitz.Rect(cur_x, cur_row_y, cur_x + cw, cur_row_y + rh)
                        fill = (0.86, 0.91, 0.96) if r == 0 else None
                        page.draw_rect(crect, color=(0.55, 0.60, 0.66), fill=fill, width=0.6)
                        cell = cell_map.get((r, c))
                        if cell and cell.text:
                            fontname = _pick_builtin_font(tpl_font_family, r == 0, False)
                            _draw_text_guaranteed(
                                page=page,
                                x0=cur_x + 5,
                                y0=cur_row_y + 4,
                                width=max(12.0, cw - 10),
                                max_bottom=cur_row_y + rh - 2,
                                text=cell.text,
                                fontsize=9.5,
                                fontname=fontname,
                                color=(0.1, 0.1, 0.1),
                                align=1 if r == 0 else 0,
                                leading=12.0,
                            )
                        cur_x += cw
                    cur_row_y += rh
                cursor_y = cur_row_y + 10.0
                continue

            text = " ".join(blk.text.replace("\xa0", " ").split()) if "\n" not in blk.text else blk.text.replace("\xa0", " ").strip()
            if not text:
                continue

            pt_size = st.point_size if st else 10.5
            is_bold = bool(st and "bold" in st.font_style.lower())
            is_italic = bool(st and "italic" in st.font_style.lower())
            fontname = _pick_builtin_font(tpl_font_family, is_bold, is_italic)
            leading = st.leading if (st and st.leading) else pt_size * 1.32
            space_before = st.space_before if st else 2.0
            space_after = st.space_after if st else 6.0
            align = 1 if (st and "center" in st.justification.lower()) else 0
            text_color = _resolve_template_color(st.fill_color if st else "Color/Black", template.colors, "#111111")

            _advance_page_or_col(space_before + leading * 1.5 + space_after)
            col_x0 = m.left + current_col * (col_w + m.column_gutter)
            source_indent = max(0.0, min(48.0, blk.source_indent_delta_pt))
            col_x0 += source_indent
            paragraph_w = max(24.0, col_w - source_indent)
            cursor_y += space_before
            used_h = _draw_text_guaranteed(
                page=page,
                x0=col_x0,
                y0=cursor_y,
                width=paragraph_w,
                max_bottom=h - m.bottom,
                text=text,
                fontsize=pt_size,
                fontname=fontname,
                color=text_color,
                align=align,
                leading=leading,
            )
            cursor_y += used_h + space_after

    for idx, p in enumerate(out_doc, start=1):
        pn_rect = fitz.Rect(m.left, h - max(22.0, m.bottom * 0.55), w - m.right, h - 8.0)
        p.insert_textbox(pn_rect, str(idx), fontsize=9.0, fontname="helv", align=1, color=(0.3, 0.3, 0.3))

    out_doc.set_metadata({})
    try:
        out_doc.del_xml_metadata()
    except Exception:
        pass

    out_doc.save(str(output_pdf_path), garbage=4, deflate=True, clean=True)
    out_doc.close()
    return output_pdf_path
