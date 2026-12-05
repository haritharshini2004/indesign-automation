import re
import statistics
from pathlib import Path
from typing import Optional

import cv2
import fitz
import numpy as np

from app.pipeline.ir import (
    BBox,
    BlockRole,
    DocumentBlock,
    DocumentIR,
    ImageIR,
    PageIR,
    TableCellIR,
    TableIR,
    TextSpan,
    VectorRectIR,
)

try:
    import pytesseract
    from PIL import Image
except ImportError:
    pytesseract = None
    Image = None


CAPTION_RE = re.compile(r"^(Figure|Fig\.?|Table|Chart|Plate|Exhibit)\s+\d+[:.\-\s]", re.IGNORECASE)
LIST_RE = re.compile(r"^([•\-\*\u2022\u25cf]|\d+[.)]|[a-zA-Z][.)])\s+")
EQUATION_CHARS = set("=∑∫∏√±×÷≈≠≤≥∞∂∇αβγθλμπσΩ")


def _int_color_to_hex(color_int: int) -> str:
    r = (color_int >> 16) & 0xFF
    g = (color_int >> 8) & 0xFF
    b = color_int & 0xFF
    return f"#{r:02x}{g:02x}{b:02x}"


def _detect_columns_opencv(page: fitz.Page) -> int:
    """Use OpenCV vertical projection of rendered page ink to estimate column count."""
    pix = page.get_pixmap(dpi=72)
    img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
    if pix.n >= 3:
        gray = cv2.cvtColor(img[:, :, :3], cv2.COLOR_RGB2GRAY)
    else:
        gray = img[:, :, 0]

    # Binary inverse: text/ink = 1, background = 0
    _, thresh = cv2.threshold(gray, 235, 1, cv2.THRESH_BINARY_INV)
    h, w = thresh.shape
    # Ignore top/bottom 10% headers/footers
    body_band = thresh[int(h * 0.12) : int(h * 0.88), :]
    col_sums = body_band.sum(axis=0)

    # Check center gutter (45% to 55% of page width)
    left_ink = col_sums[int(w * 0.08) : int(w * 0.44)].sum()
    center_ink = col_sums[int(w * 0.46) : int(w * 0.54)].sum()
    right_ink = col_sums[int(w * 0.56) : int(w * 0.92)].sum()

    if left_ink > 200 and right_ink > 200 and center_ink < min(left_ink, right_ink) * 0.08:
        return 2
    return 1


def _classify_block_role(
    text: str,
    avg_size: float,
    is_bold: bool,
    bbox: BBox,
    page_height: float,
    page_number: int,
    median_body_size: float,
    max_font_size: float,
) -> BlockRole:
    stripped = text.strip()
    if CAPTION_RE.match(stripped):
        return "caption"
    if bbox.y0 > page_height * 0.85 and avg_size <= median_body_size * 0.9:
        return "footnote"
    # NOTE: list items are NOT classified here. A leading "1." / "A." / "-" is not evidence of a list;
    # list_structure.structure_lists() decides from marker glyphs, indents and numbering sequence.
    eq_hits = sum(1 for ch in stripped if ch in EQUATION_CHARS)
    if eq_hits >= 2 and len(stripped) < 120:
        return "equation"

    if page_number == 1 and avg_size >= max_font_size * 0.92 and avg_size > median_body_size * 1.45:
        return "title"
    if avg_size >= median_body_size * 1.45:
        return "heading_1"
    if avg_size >= median_body_size * 1.22 or (is_bold and avg_size >= median_body_size * 1.08 and len(stripped) < 120):
        return "heading_2"
    if is_bold and len(stripped) < 90 and not stripped.endswith("."):
        return "heading_3"
    return "paragraph"


def _bbox_overlaps(a: BBox, b: BBox, threshold: float = 0.45) -> bool:
    ix0 = max(a.x0, b.x0)
    iy0 = max(a.y0, b.y0)
    ix1 = min(a.x1, b.x1)
    iy1 = min(a.y1, b.y1)
    if ix1 <= ix0 or iy1 <= iy0:
        return False
    inter = (ix1 - ix0) * (iy1 - iy0)
    area_a = max(1.0, a.width * a.height)
    return (inter / area_a) >= threshold


def analyze_pdf(
    pdf_path: Path,
    assets_dir: Path,
    tesseract_cmd: Optional[str] = None,
) -> DocumentIR:
    assets_dir.mkdir(parents=True, exist_ok=True)
    doc = fitz.open(str(pdf_path))
    warnings: list[str] = []

    if tesseract_cmd and pytesseract is not None:
        pytesseract.pytesseract.tesseract_cmd = tesseract_cmd

    # First pass: collect font sizes across the whole document for accurate hierarchy classification
    all_font_sizes: list[float] = []
    fonts_used: set[str] = set()

    for page in doc:
        text_dict = page.get_text("dict")
        for block in text_dict.get("blocks", []):
            if block.get("type") != 0:
                continue
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    txt = span.get("text", "").strip()
                    if txt:
                        sz = float(span.get("size", 11.0))
                        all_font_sizes.extend([sz] * max(1, min(len(txt), 20)))
                        fonts_used.add(span.get("font", "Helvetica"))

    median_body_size = statistics.median(all_font_sizes) if all_font_sizes else 11.0
    max_font_size = max(all_font_sizes) if all_font_sizes else 18.0

    pages_ir: list[PageIR] = []
    global_block_idx = 0

    for page_idx, page in enumerate(doc):
        page_num = page_idx + 1
        rect = page.rect
        page_w = float(rect.width)
        page_h = float(rect.height)
        column_count = _detect_columns_opencv(page)

        raw_blocks: list[DocumentBlock] = []
        table_bboxes: list[BBox] = []

        # 1. Extract tables (trimming false-positive outer header/body rows)
        try:
            tables_finder = page.find_tables()
            for tbl in tables_finder.tables:
                extracted = tbl.extract()
                if not extracted or len(extracted) < 2:
                    continue

                # Trim leading/trailing rows that are spanned single-cell container blocks
                start_r = 0
                end_r = len(extracted) - 1
                while start_r <= end_r:
                    row_vals = extracted[start_r]
                    non_none = [v for v in row_vals if v is not None]
                    joined = " ".join(str(v) for v in non_none)
                    if len(non_none) <= 1 and (len(joined) > 65 or "\n" in joined):
                        start_r += 1
                    else:
                        break
                while end_r >= start_r:
                    row_vals = extracted[end_r]
                    non_none = [v for v in row_vals if v is not None]
                    if len(non_none) == 0 or (len(non_none) == 1 and not str(non_none[0]).strip()):
                        end_r -= 1
                    else:
                        break

                trimmed = extracted[start_r : end_r + 1]
                rows_count = len(trimmed)
                cols_count = max((len(r) for r in trimmed), default=0)
                if rows_count < 2 or cols_count < 2:
                    continue

                # Compute tight bbox from the actual trimmed table rows
                if hasattr(tbl, "rows") and len(tbl.rows) > end_r:
                    r0_box = tbl.rows[start_r].bbox
                    r1_box = tbl.rows[end_r].bbox
                    tb = BBox(
                        x0=float(min(r0_box[0], r1_box[0])),
                        y0=float(r0_box[1]),
                        x1=float(max(r0_box[2], r1_box[2])),
                        y1=float(r1_box[3]),
                    )
                else:
                    tb = BBox(x0=tbl.bbox[0], y0=tbl.bbox[1], x1=tbl.bbox[2], y1=tbl.bbox[3])

                # Collect all text spans on the page once if needed for exact math cell layout
                has_row_objs = hasattr(tbl, "rows") and len(tbl.rows) > end_r
                page_spans_cache: list[TextSpan] = []
                if has_row_objs:
                    t_dict = page.get_text("dict")
                    for blk_d in t_dict.get("blocks", []):
                        if blk_d.get("type") != 0:
                            continue
                        for ln_d in blk_d.get("lines", []):
                            for sp_d in ln_d.get("spans", []):
                                sb = sp_d.get("bbox")
                                if not sb or len(sb) != 4:
                                    continue
                                orig = sp_d.get("origin")
                                fn = sp_d.get("font", "Helvetica")
                                fn_l = fn.lower()
                                fl = int(sp_d.get("flags", 0))
                                t_str = sp_d.get("text", "")
                                if not t_str.strip():
                                    continue
                                page_spans_cache.append(
                                    TextSpan(
                                        text=t_str,
                                        font_name=fn,
                                        font_size=float(sp_d.get("size", 10.0)),
                                        bold=bool(fl & 16) or any(w in fn_l for w in ("bold", "semibold", "demi", "heavy", "black")),
                                        italic=bool(fl & 2) or any(w in fn_l for w in ("italic", "oblique")) or ("type3" in fn_l and len(t_str.strip()) == 1 and t_str.strip().isalpha()),
                                        color_hex=_int_color_to_hex(int(sp_d.get("color", 0))),
                                        bbox=BBox(x0=float(sb[0]), y0=float(sb[1]), x1=float(sb[2]), y1=float(sb[3])),
                                        origin_y=float(orig[1]) if orig and len(orig) == 2 else None,
                                    )
                                )

                cells: list[TableCellIR] = []
                for r_idx, row_vals in enumerate(trimmed):
                    orig_r = start_r + r_idx
                    row_cells = tbl.rows[orig_r].cells if has_row_objs else []
                    for c_idx in range(cols_count):
                        val = row_vals[c_idx] if c_idx < len(row_vals) and row_vals[c_idx] is not None else ""
                        clean_val = " ".join(str(val).replace("\xa0", " ").split())
                        cb = row_cells[c_idx] if c_idx < len(row_cells) and row_cells[c_idx] is not None else None
                        cell_bbox = (
                            BBox(x0=float(cb[0]), y0=float(cb[1]), x1=float(cb[2]), y1=float(cb[3]))
                            if cb and len(cb) == 4
                            else None
                        )
                        cell_spans: list[TextSpan] = []
                        if cell_bbox is not None and page_spans_cache:
                            for sp_c in page_spans_cache:
                                if sp_c.bbox is None:
                                    continue
                                cx = (sp_c.bbox.x0 + sp_c.bbox.x1) / 2.0
                                cy = (sp_c.bbox.y0 + sp_c.bbox.y1) / 2.0
                                if cell_bbox.x0 - 2 <= cx <= cell_bbox.x1 + 2 and cell_bbox.y0 - 2 <= cy <= cell_bbox.y1 + 2:
                                    cell_spans.append(sp_c)
                        cells.append(
                            TableCellIR(
                                row=r_idx,
                                col=c_idx,
                                text=clean_val,
                                is_header=(r_idx == 0),
                                bbox=cell_bbox,
                                spans=cell_spans,
                            )
                        )
                table_bboxes.append(tb)
                global_block_idx += 1
                raw_blocks.append(
                    DocumentBlock(
                        block_id=f"blk_{page_num}_{global_block_idx}",
                        page_number=page_num,
                        reading_order=0,
                        role="table",
                        bbox=tb,
                        table=TableIR(rows=rows_count, cols=cols_count, cells=cells),
                    )
                )
        except Exception as exc:
            warnings.append(f"Page {page_num} table detection skipped: {exc}")

        # 2. Extract embedded images
        seen_image_rects: list[BBox] = []
        for img_idx, img_info in enumerate(page.get_images(full=True)):
            xref = img_info[0]
            try:
                base_img = doc.extract_image(xref)
                img_bytes = base_img["image"]
                ext = base_img.get("ext", "png")
                pix_w = int(base_img.get("width", 0))
                pix_h = int(base_img.get("height", 0))
                rects = page.get_image_rects(xref)
                if not rects:
                    continue
                img_rect = rects[0]
                ibbox = BBox(x0=img_rect.x0, y0=img_rect.y0, x1=img_rect.x1, y1=img_rect.y1)
                # Skip tiny decorative 1px/line artifacts
                if ibbox.width < 12 or ibbox.height < 12:
                    continue
                asset_id = f"img_p{page_num}_{img_idx}_{xref}"
                asset_file = assets_dir / f"{asset_id}.{ext}"
                asset_file.write_bytes(img_bytes)
                seen_image_rects.append(ibbox)
                global_block_idx += 1
                raw_blocks.append(
                    DocumentBlock(
                        block_id=f"blk_{page_num}_{global_block_idx}",
                        page_number=page_num,
                        reading_order=0,
                        role="image",
                        bbox=ibbox,
                        image=ImageIR(
                            asset_id=asset_id,
                            file_path=str(asset_file),
                            ext=ext,
                            pixel_width=pix_w,
                            pixel_height=pix_h,
                        ),
                    )
                )
            except Exception as exc:
                warnings.append(f"Page {page_num} image xref {xref} extraction failed: {exc}")

        # 3. Extract text blocks
        text_dict = page.get_text("dict")
        extracted_char_count = 0

        for block in text_dict.get("blocks", []):
            if block.get("type") != 0:
                continue
            bb = BBox(
                x0=float(block["bbox"][0]),
                y0=float(block["bbox"][1]),
                x1=float(block["bbox"][2]),
                y1=float(block["bbox"][3]),
            )
            if any(_bbox_overlaps(bb, tb) for tb in table_bboxes):
                continue

            spans_ir: list[TextSpan] = []
            line_texts: list[str] = []
            weighted_sizes: list[float] = []
            bold_chars = 0
            total_chars = 0

            for line in block.get("lines", []):
                l_parts: list[str] = []
                for span in line.get("spans", []):
                    t = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", span.get("text", ""))
                    if not t:
                        continue
                    flags = int(span.get("flags", 0))
                    font_name = span.get("font", "Helvetica")
                    fn_low = font_name.lower()
                    is_bold = bool(flags & 16) or any(w in fn_low for w in ("bold", "semibold", "demi", "heavy", "black"))
                    is_italic = (
                        bool(flags & 2)
                        or any(w in fn_low for w in ("italic", "oblique", "slanted"))
                        or ("type3" in fn_low and len(t.strip()) == 1 and t.strip().isalpha())
                    )
                    sz = float(span.get("size", 11.0))
                    color_hex = _int_color_to_hex(int(span.get("color", 0)))
                    sb = span.get("bbox")
                    span_bbox = (
                        BBox(x0=float(sb[0]), y0=float(sb[1]), x1=float(sb[2]), y1=float(sb[3]))
                        if sb and len(sb) == 4
                        else None
                    )
                    orig = span.get("origin")
                    origin_y = float(orig[1]) if orig and len(orig) == 2 else None
                    spans_ir.append(
                        TextSpan(
                            text=t,
                            font_name=font_name,
                            font_size=sz,
                            bold=is_bold,
                            italic=is_italic,
                            color_hex=color_hex,
                            bbox=span_bbox,
                            origin_y=origin_y,
                        )
                    )
                    l_parts.append(t)
                    stripped_len = len(t.strip())
                    if stripped_len:
                        weighted_sizes.extend([sz] * min(stripped_len, 20))
                        total_chars += stripped_len
                        if is_bold:
                            bold_chars += stripped_len
                line_str = "".join(l_parts).strip()
                if line_str:
                    line_texts.append(line_str)

            full_text = "\n".join(line_texts).replace("\xa0", " ").strip()
            if not full_text:
                continue

            extracted_char_count += len(full_text)
            avg_size = statistics.mean(weighted_sizes) if weighted_sizes else median_body_size
            mostly_bold = total_chars > 0 and (bold_chars / total_chars) >= 0.65
            dominant_color = spans_ir[0].color_hex if spans_ir else "#000000"

            role = _classify_block_role(
                text=full_text,
                avg_size=avg_size,
                is_bold=mostly_bold,
                bbox=bb,
                page_height=page_h,
                page_number=page_num,
                median_body_size=median_body_size,
                max_font_size=max_font_size,
            )

            # Infer alignment
            center_x = (bb.x0 + bb.x1) / 2.0
            alignment = "left"
            if abs(center_x - page_w / 2.0) < 18.0 and bb.width < page_w * 0.72:
                alignment = "center"

            eq_crop_path: Optional[str] = None
            if role == "equation":
                try:
                    clip = fitz.Rect(max(0, bb.x0 - 4), max(0, bb.y0 - 4), min(page_w, bb.x1 + 4), min(page_h, bb.y1 + 4))
                    pix = page.get_pixmap(dpi=200, clip=clip)
                    eq_file = assets_dir / f"eq_p{page_num}_{global_block_idx + 1}.png"
                    pix.save(str(eq_file))
                    eq_crop_path = str(eq_file)
                except Exception:
                    eq_crop_path = None

            primary_span_font = spans_ir[0].font_name if spans_ir else "Helvetica"
            global_block_idx += 1
            raw_blocks.append(
                DocumentBlock(
                    block_id=f"blk_{page_num}_{global_block_idx}",
                    page_number=page_num,
                    reading_order=0,
                    role=role,
                    bbox=bb,
                    text=full_text,
                    spans=spans_ir,
                    alignment=alignment,
                    color_hex=dominant_color,
                    measured_font=primary_span_font,
                    measured_size=round(avg_size, 2),
                    measured_bold=mostly_bold,
                    measured_italic=(sum(1 for s in spans_ir if s.italic) > len(spans_ir) / 2) if spans_ir else False,
                    measured_indent=round(bb.x0, 2),
                    equation_crop_path=eq_crop_path,
                )
            )

        # 4. Scanned page detection & OCR fallback
        is_scanned = extracted_char_count < 25 and len(seen_image_rects) > 0
        ocr_applied = False
        if is_scanned:
            if pytesseract is not None and Image is not None:
                try:
                    pix = page.get_pixmap(dpi=200)
                    pil_img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                    ocr_text = pytesseract.image_to_string(pil_img).strip()
                    if ocr_text:
                        ocr_applied = True
                        for para in [p.strip() for p in ocr_text.split("\n\n") if p.strip()]:
                            global_block_idx += 1
                            raw_blocks.append(
                                DocumentBlock(
                                    block_id=f"blk_{page_num}_{global_block_idx}",
                                    page_number=page_num,
                                    reading_order=0,
                                    role="paragraph",
                                    bbox=BBox(x0=54.0, y0=54.0, x1=page_w - 54.0, y1=page_h - 54.0),
                                    text=para,
                                    spans=[TextSpan(text=para, font_size=median_body_size)],
                                )
                            )
                except Exception as exc:
                    warnings.append(f"Page {page_num} appears scanned; OCR failed: {exc}")
            else:
                warnings.append(f"Page {page_num} appears scanned; OCR engine unavailable.")

        # 5. Sort reading order (respecting 2-column layout if detected)
        if column_count == 2:
            mid_x = page_w / 2.0
            raw_blocks.sort(key=lambda b: (0 if b.bbox.x0 < mid_x - 10 else 1, round(b.bbox.y0, 1), round(b.bbox.x0, 1)))
        else:
            raw_blocks.sort(key=lambda b: (round(b.bbox.y0, 1), round(b.bbox.x0, 1)))

        for order_idx, blk in enumerate(raw_blocks, start=1):
            blk.reading_order = order_idx

        # 6. Extract vector rectangles, rules, and borders (excluding full-page white background)
        vectors_ir: list[VectorRectIR] = []
        try:
            for d in page.get_drawings():
                dr = d.get("rect")
                if dr is None:
                    continue
                vw = float(dr.x1 - dr.x0)
                vh = float(dr.y1 - dr.y0)
                fill = d.get("fill")
                stroke = d.get("color")
                # Skip large white background panels
                if fill is not None and all(c > 0.97 for c in fill[:3]) and vw > page_w * 0.7 and vh > page_h * 0.4:
                    continue
                if fill is None and stroke is None:
                    continue
                has_curves = any(it[0] == "c" for it in d.get("items", []))
                c_rad = round(min(10.0, min(vw, vh) * 0.25), 2) if has_curves else 0.0
                vectors_ir.append(
                    VectorRectIR(
                        bbox=BBox(x0=float(dr.x0), y0=float(dr.y0), x1=float(dr.x1), y1=float(dr.y1)),
                        fill_rgb=[float(c) for c in fill[:3]] if fill else None,
                        stroke_rgb=[float(c) for c in stroke[:3]] if stroke else None,
                        stroke_width=float(d.get("width") or 0.75),
                        has_curves=has_curves,
                        corner_radius=c_rad,
                    )
                )
        except Exception:
            pass

        pages_ir.append(
            PageIR(
                page_number=page_num,
                width_pt=page_w,
                height_pt=page_h,
                column_count=column_count,
                is_scanned=is_scanned,
                ocr_applied=ocr_applied,
                blocks=raw_blocks,
                vectors=vectors_ir,
            )
        )

    doc.close()
    return DocumentIR(
        source_filename=pdf_path.name,
        page_count=len(pages_ir),
        median_body_font_size=round(median_body_size, 2),
        fonts_used=sorted(fonts_used),
        pages=pages_ir,
        warnings=warnings,
    )
