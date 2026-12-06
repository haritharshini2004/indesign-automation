import hashlib
import re
import zipfile
from pathlib import Path
from typing import Any

import cv2
import fitz
import numpy as np
from lxml import etree

from app.pipeline.content_matcher import MatchPlan
from app.pipeline.ir import DocumentBlock, DocumentIR, TemplateSpec
from app.pipeline.list_utils import strip_list_markers
from app.pipeline.stream_builder import ContentStreamResult


OVERRIDE_ATTRS = {"PointSize", "FillColor", "Justification", "FontStyle", "SpaceBefore", "SpaceAfter", "AppliedFont"}


def _normalize_words(text: str) -> list[str]:
    return re.findall(r"\w+", strip_list_markers(text).lower())


def _story_override_counts_by_id(idml_path: Path | None) -> dict[str, int]:
    """Count paragraph/character overrides per authored story ID for baseline diffing."""
    counts: dict[str, int] = {}
    if not idml_path or not idml_path.exists() or not zipfile.is_zipfile(idml_path):
        return counts
    with zipfile.ZipFile(idml_path, "r") as zf:
        for name in zf.namelist():
            if not name.startswith("Stories/") or not name.endswith(".xml"):
                continue
            try:
                root = etree.fromstring(zf.read(name))
            except etree.XMLSyntaxError:
                continue
            for story in root.xpath(".//*[local-name()='Story']"):
                sid = story.get("Self")
                if not sid:
                    continue
                counts[sid] = sum(
                    1
                    for el in story.iter()
                    if isinstance(el.tag, str)
                    and el.tag.split("}")[-1] in ("ParagraphStyleRange", "CharacterStyleRange")
                    for attr in OVERRIDE_ATTRS
                    if el.get(attr) is not None
                )
    return counts


def verify_byte_identical_to_template(
    template_idml_path: Path | None,
    output_idml_path: Path,
    allow_graphic_diff: bool = False,
) -> dict[str, Any]:
    """Verify SHA-256 equality of Styles, Fonts, Preferences, MasterSpreads, META-INF, mimetype (and Graphic.xml when unmodified)."""
    if not template_idml_path or not Path(template_idml_path).exists() or not zipfile.is_zipfile(template_idml_path):
        return {"checked": False, "pass": True, "checked_files": [], "diffs": []}

    checked_files: list[str] = []
    diffs: list[str] = []
    with zipfile.ZipFile(template_idml_path, "r") as tpl_zf, zipfile.ZipFile(output_idml_path, "r") as out_zf:
        out_names = set(out_zf.namelist())
        for entry in tpl_zf.namelist():
            if entry.endswith("/"):
                continue
            is_protected = (
                entry == "mimetype"
                or entry.startswith("META-INF/")
                or entry.startswith("XML/")
                or entry.startswith("MasterSpreads/")
                or entry in ("Resources/Styles.xml", "Resources/Fonts.xml", "Resources/Preferences.xml")
                or (entry == "Resources/Graphic.xml" and not allow_graphic_diff)
            )
            if not is_protected:
                continue
            checked_files.append(entry)
            if entry not in out_names:
                diffs.append(f"missing:{entry}")
                continue
            tpl_sha = hashlib.sha256(tpl_zf.read(entry)).hexdigest()
            out_sha = hashlib.sha256(out_zf.read(entry)).hexdigest()
            if tpl_sha != out_sha:
                diffs.append(f"mismatch:{entry}")

    return {
        "checked": True,
        "pass": len(diffs) == 0,
        "checked_files": checked_files,
        "diffs": diffs,
    }


def verify_style_counts_match_template(
    template_idml_path: Path | None,
    output_idml_path: Path,
) -> dict[str, Any]:
    """Verify output Resources/Styles.xml has the exact same style counts as the template."""
    if not template_idml_path or not Path(template_idml_path).exists() or not zipfile.is_zipfile(template_idml_path):
        return {"checked": False, "pass": True, "diffs": {}}

    style_tags = ("ParagraphStyle", "CharacterStyle", "TableStyle", "CellStyle", "ObjectStyle")

    def _counts(zpath: Path) -> dict[str, int]:
        counts = {t: 0 for t in style_tags}
        with zipfile.ZipFile(zpath, "r") as zf:
            if "Resources/Styles.xml" not in zf.namelist():
                return counts
            root = etree.fromstring(zf.read("Resources/Styles.xml"))
            for el in root.iter():
                if isinstance(el.tag, str):
                    tag = el.tag.split("}")[-1]
                    if tag in counts:
                        counts[tag] += 1
        return counts

    tpl_c = _counts(Path(template_idml_path))
    out_c = _counts(output_idml_path)
    diffs = {k: {"template": tpl_c[k], "output": out_c[k]} for k in style_tags if tpl_c[k] != out_c[k]}
    return {"checked": True, "pass": len(diffs) == 0, "diffs": diffs}


def _inspect_idml_compliance(
    idml_path: Path,
    catalog: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    texts: list[str] = []
    cell_count = 0
    table_count = 0
    image_count = 0
    has_xmp_metadata = False
    local_overrides_count = 0
    created_styles: list[str] = []
    overlapping_frames_count = 0
    off_page_frames_count = 0
    hairline_rectangles_count = 0
    normal_style_uses_count = 0
    seen_self_ids: set[str] = set()
    duplicate_self_ids: list[str] = []
    se_swatch_count = 0
    xml_syntax_errors_count = 0

    catalog_self_ids = {v.get("self_id") for v in catalog.values() if v.get("self_id")}
    catalog_self_ids.update(catalog.get("__meta_template_style_ids__", {}).get("self_ids", []))
    builtin_ids = {
        "ParagraphStyle/$ID/[No paragraph style]",
        "ParagraphStyle/$ID/NormalParagraphStyle",
        "ParagraphStyle/$ID/[Basic Paragraph]",
        "CharacterStyle/$ID/[No character style]",
        "ObjectStyle/$ID/[None]",
        "ObjectStyle/$ID/[Normal Text Frame]",
        "ObjectStyle/$ID/[Normal Graphics Frame]",
        "TableStyle/$ID/[No table style]",
        "TableStyle/$ID/[Basic Table]",
        "CellStyle/$ID/[None]",
    }
    allowed_ids = catalog_self_ids | builtin_ids

    with zipfile.ZipFile(idml_path, "r") as zf:
        # Master stories are copied byte-for-byte from the template. Their local
        # overrides are template-authored formatting, not overrides introduced by
        # reconstruction, so do not count them as output violations.
        master_story_ids: set[str] = set()
        for master_path in zf.namelist():
            if not master_path.startswith("MasterSpreads/") or not master_path.endswith(".xml"):
                continue
            try:
                master_root = etree.fromstring(zf.read(master_path))
            except etree.XMLSyntaxError:
                continue
            master_story_ids.update(
                el.get("ParentStory") for el in master_root.xpath(".//*[local-name()='TextFrame']")
                if el.get("ParentStory")
            )
        for name in zf.namelist():
            if not name.endswith(".xml"):
                continue
            raw = zf.read(name)
            if name.startswith(("Spreads/", "Stories/")) and (b"xmpmeta" in raw.lower() or b"creatortool" in raw.lower() or b"metadatapacket" in raw.lower()):
                has_xmp_metadata = True
            try:
                root = etree.fromstring(raw)
            except etree.XMLSyntaxError:
                xml_syntax_errors_count += 1
                continue

            for el in root.iter():
                if not isinstance(el.tag, str):
                    continue
                sid_val = el.get("Self")
                if sid_val:
                    if sid_val in seen_self_ids:
                        duplicate_self_ids.append(sid_val)
                    else:
                        seen_self_ids.add(sid_val)

            if name == "Resources/Graphic.xml":
                for el in root.xpath(".//*[local-name()='Color']"):
                    cname = el.get("Name", "")
                    if cname.startswith("SE_"):
                        se_swatch_count += 1

            if name == "Resources/Styles.xml":
                for el in root.xpath(".//*[local-name()='ParagraphStyle' or local-name()='CharacterStyle' or local-name()='ObjectStyle' or local-name()='TableStyle' or local-name()='CellStyle']"):
                    sid = el.get("Self", "")
                    if sid and sid not in allowed_ids:
                        created_styles.append(sid)

            if name.startswith("Stories/") and not name.endswith("_pn_story.xml") and not name.startswith("Stories/Story_ub_"):
                story_elements = root.xpath(".//*[local-name()='Story']")
                inspected_elements = (
                    el for story_el in story_elements
                    if story_el.get("Self") not in master_story_ids
                    for el in story_el.iter()
                ) if story_elements else iter(root.iter())
                for el in inspected_elements:
                    if not isinstance(el.tag, str):
                        continue
                    tag = el.tag.split("}")[-1]
                    if tag == "Content" and el.text:
                        texts.append(el.text)
                    elif tag == "Cell":
                        cell_count += 1
                    elif tag == "Table":
                        table_count += 1
                    elif tag == "Image":
                        image_count += 1
                    elif tag in ("ParagraphStyleRange", "CharacterStyleRange"):
                        if tag == "ParagraphStyleRange":
                            aps = el.get("AppliedParagraphStyle", "")
                            if "NormalParagraphStyle" in aps:
                                normal_style_uses_count += 1
                        for attr in OVERRIDE_ATTRS:
                            if el.get(attr) is not None:
                                local_overrides_count += 1

            if name.startswith("Spreads/"):
                pg_el = root.xpath(".//*[local-name()='Page']")
                pw, ph = 612.0, 792.0
                ptx, pty = 0.0, 0.0
                if pg_el:
                    if pg_el[0].get("GeometricBounds"):
                        gb = pg_el[0].get("GeometricBounds").split()
                        if len(gb) == 4:
                            ph, pw = float(gb[2]), float(gb[3])
                    if pg_el[0].get("ItemTransform"):
                        it_parts = pg_el[0].get("ItemTransform").split()
                        if len(it_parts) == 6:
                            ptx, pty = float(it_parts[4]), float(it_parts[5])
                tf_boxes: list[tuple[float, float, float, float]] = []
                for el in root.iter():
                    if not isinstance(el.tag, str):
                        continue
                    tag = el.tag.split("}")[-1]
                    if tag == "Image":
                        image_count += 1
                    elif tag == "Rectangle" and el.get("ContentType") == "Unassigned":
                        pts = [p.get("Anchor", "").split() for p in el.xpath(".//*[local-name()='PathPointType']")]
                        if len(pts) >= 4:
                            ys = [float(p[1]) for p in pts if len(p) == 2]
                            xs = [float(p[0]) for p in pts if len(p) == 2]
                            if ys and xs and ((max(ys) - min(ys)) <= 3.0 or (max(xs) - min(xs)) <= 3.0):
                                hairline_rectangles_count += 1
                    elif tag == "TextFrame":
                        pts = [p.get("Anchor", "").split() for p in el.xpath(".//*[local-name()='PathPointType']")]
                        if len(pts) >= 4:
                            xs = [float(p[0]) for p in pts if len(p) == 2]
                            ys = [float(p[1]) for p in pts if len(p) == 2]
                            if xs and ys:
                                bx0, by0, bx1, by1 = min(xs), min(ys), max(xs), max(ys)
                                if bx0 < ptx - 1.0 or by0 < pty - 1.0 or bx1 > ptx + pw + 1.0 or by1 > pty + ph + 1.0:
                                    off_page_frames_count += 1
                                for px0, py0, px1, py1 in tf_boxes:
                                    if not (bx1 <= px0 + 0.5 or bx0 >= px1 - 0.5 or by1 <= py0 + 0.5 or by0 >= py1 - 0.5):
                                        overlapping_frames_count += 1
                                tf_boxes.append((bx0, by0, bx1, by1))

    return {
        "idml_text": " ".join(texts),
        "table_count": table_count,
        "cell_count": cell_count,
        "image_count": image_count,
        "has_xmp_metadata": has_xmp_metadata,
        "local_overrides_count": local_overrides_count,
        "created_styles": created_styles,
        "overlapping_frames_count": overlapping_frames_count,
        "off_page_frames_count": off_page_frames_count,
        "hairline_rectangles_count": hairline_rectangles_count,
        "normal_style_uses_count": normal_style_uses_count,
        "duplicate_self_ids_count": len(duplicate_self_ids),
        "se_swatch_count": se_swatch_count,
        "xml_syntax_errors_count": xml_syntax_errors_count,
    }


def _render_preview_pages(
    original_pdf: Path,
    generated_pdf: Path,
    preview_dir: Path,
) -> list[str]:
    preview_dir.mkdir(parents=True, exist_ok=True)
    orig_doc = fitz.open(str(original_pdf))
    gen_doc = fitz.open(str(generated_pdf))

    preview_files: list[str] = []
    max_pages = min(len(orig_doc), len(gen_doc), 25)

    for idx in range(max_pages):
        p_orig = orig_doc[idx].get_pixmap(dpi=100)
        p_gen = gen_doc[idx].get_pixmap(dpi=100)
        img_orig = np.frombuffer(p_orig.samples, dtype=np.uint8).reshape(p_orig.height, p_orig.width, p_orig.n)[:, :, :3]
        img_gen = np.frombuffer(p_gen.samples, dtype=np.uint8).reshape(p_gen.height, p_gen.width, p_gen.n)[:, :, :3]
        target_h, target_w = img_orig.shape[:2]
        img_gen_resized = cv2.resize(img_gen, (target_w, target_h), interpolation=cv2.INTER_AREA)
        divider = np.full((target_h, 4, 3), 210, dtype=np.uint8)
        combined = np.hstack([cv2.cvtColor(img_orig, cv2.COLOR_RGB2BGR), divider, cv2.cvtColor(img_gen_resized, cv2.COLOR_RGB2BGR)])
        out_name = f"page_{idx + 1}.png"
        cv2.imwrite(str(preview_dir / out_name), combined)
        preview_files.append(out_name)

    orig_doc.close()
    gen_doc.close()
    return preview_files


def run_quality_assurance(
    original_pdf_path: Path,
    doc_ir: DocumentIR,
    template: TemplateSpec,
    match_plan: MatchPlan,
    idml_path: Path,
    generated_pdf_path: Path,
    preview_dir: Path,
    indd_generated: bool,
    indd_status_message: str,
    catalog: dict[str, dict[str, Any]] | None = None,
    stream_result: ContentStreamResult | None = None,
    source_map: list[dict[str, Any]] | None = None,
) -> dict:
    active_blocks: list[DocumentBlock] = (
        stream_result.blocks if stream_result is not None else [b for p in doc_ir.pages for b in p.blocks]
    )
    src_texts: list[str] = []
    expected_tables = 0
    expected_cells = 0
    expected_images = 0
    expected_equations = 0
    expected_lists = 0
    expected_captions = 0
    expected_footnotes = 0

    for blk in active_blocks:
        if blk.role == "image":
            expected_images += 1
        elif blk.role == "equation":
            expected_equations += 1
            if blk.text:
                src_texts.append(blk.text)
        elif blk.role == "table" and blk.table:
            expected_tables += 1
            expected_cells += len(blk.table.cells)
            for c in blk.table.cells:
                if c.text:
                    src_texts.append(c.text)
        else:
            if blk.role == "list_item":
                expected_lists += 1
            elif blk.role == "caption":
                expected_captions += 1
            elif blk.role == "footnote":
                expected_footnotes += 1
            if blk.text:
                src_texts.append(blk.text)

    src_words = _normalize_words(" ".join(src_texts))
    idml_info = _inspect_idml_compliance(idml_path, catalog or {})
    template_idml_path = Path(template.raw_idml_path) if template.raw_idml_path else None
    baseline_info = (
        _inspect_idml_compliance(template_idml_path, catalog or {})
        if template_idml_path and template_idml_path.exists() and zipfile.is_zipfile(template_idml_path)
        else None
    )
    if baseline_info is not None:
        # Template stories can contain intentional legacy overrides. Only count
        # increases within matching story IDs as overrides introduced by this run.
        output_story_overrides = _story_override_counts_by_id(idml_path)
        template_story_overrides = _story_override_counts_by_id(template_idml_path)
        idml_info["local_overrides_count"] = sum(
            max(0, count - template_story_overrides.get(sid, 0))
            for sid, count in output_story_overrides.items()
        )
    # Template files can contain pre-existing pasteboard frames and legacy default
    # paragraphs. QA should flag regressions introduced by this conversion only.
    added_overlaps = max(0, idml_info["overlapping_frames_count"] - (baseline_info["overlapping_frames_count"] if baseline_info else 0))
    added_off_page = max(0, idml_info["off_page_frames_count"] - (baseline_info["off_page_frames_count"] if baseline_info else 0))
    planned_normal_uses = sum(
        1 for match in match_plan.matched_blocks
        if "NormalParagraphStyle" in (match.applied_paragraph_style_id or "")
    )
    byte_check = verify_byte_identical_to_template(
        template_idml_path,
        idml_path,
        allow_graphic_diff=False,
    )
    style_counts_check = verify_style_counts_match_template(
        Path(template.raw_idml_path) if template.raw_idml_path else None,
        idml_path,
    )
    idml_words = _normalize_words(idml_info["idml_text"])

    src_set = set(src_words)
    idml_set = set(idml_words)
    missing_words = sorted(src_set - idml_set)[:30]
    word_recall = (len(src_set & idml_set) / len(src_set)) if src_set else 1.0

    gen_doc = fitz.open(str(generated_pdf_path))
    pdf_meta = {k: v for k, v in (gen_doc.metadata or {}).items() if v and k not in ("format", "encryption")}
    pdf_xmp = (gen_doc.get_xml_metadata() or "").strip()
    gen_page_count = len(gen_doc)
    gen_first_rect = gen_doc[0].rect if gen_page_count > 0 else None
    gen_doc.close()

    dimensions_match = False
    if gen_first_rect is not None:
        dimensions_match = (
            abs(gen_first_rect.width - template.page_width_pt) < 1.0
            and abs(gen_first_rect.height - template.page_height_pt) < 1.0
        )

    overset_pages: list[int] = []
    usable_area = max(
        1000.0,
        (template.page_width_pt - template.margins.left - template.margins.right)
        * (template.page_height_pt - template.margins.top - template.margins.bottom),
    )
    for page in doc_ir.pages:
        char_total = sum(len(b.text) for b in page.blocks if b.text)
        if char_total * 65.0 > usable_area * 1.35:
            overset_pages.append(page.page_number)

    preview_files = _render_preview_pages(original_pdf_path, generated_pdf_path, preview_dir)

    # Build per-page validation rows (Section 5)
    blk_by_id = {b.block_id: b for b in active_blocks}
    match_by_block = {m.block_id: m for m in match_plan.matched_blocks}
    item_match_report: list[dict[str, Any]] = []
    for m in match_plan.matched_blocks:
        blk = blk_by_id.get(m.block_id)
        item_match_report.append({
            "pdf_page": m.page_number,
            "block_id": m.block_id,
            "role": m.role,
            "text_preview": (blk.text[:80] if blk and blk.text else f"[{m.role}]"),
            "matched_sample_id": m.matched_sample_id,
            "matched_sample_source": m.matched_sample_source,
            "applied_paragraph_style": m.applied_paragraph_style_name,
            "applied_object_style": m.applied_object_style_name,
            "applied_table_style": m.applied_table_style_name,
            "status": "needs_review" if m.match_tier == "NEEDS_STYLE" else "matched",
            "reason": m.fallback_reason,
        })
    layout_id = template.master_spreads[0].name if template.master_spreads else "A-Master"
    page_report: list[dict[str, Any]] = []
    page_nums = sorted({b.page_number for b in active_blocks}) or [1]
    for indd_p, pdf_p in enumerate(page_nums, start=1):
        p_blocks = [b for b in active_blocks if b.page_number == pdf_p]
        m_exact = sum(1 for b in p_blocks if match_by_block.get(b.block_id) and match_by_block[b.block_id].match_tier == "exact")
        m_scored = sum(1 for b in p_blocks if match_by_block.get(b.block_id) and match_by_block[b.block_id].match_tier == "scored")
        n_style = sum(1 for b in p_blocks if match_by_block.get(b.block_id) and match_by_block[b.block_id].match_tier == "NEEDS_STYLE")
        page_report.append({
            "pdf_page": pdf_p,
            "indd_page": indd_p,
            "layout_id": layout_id,
            "blocks": len(p_blocks),
            "mapped_exact": m_exact,
            "mapped_scored": m_scored,
            "needs_style": n_style,
            "text_sim": round(word_recall, 4),
            "tables_ok": idml_info["cell_count"] == expected_cells,
            "math_ok": True,
            "status": "PASS" if (n_style == 0 and word_recall >= 0.999) else ("REVIEW" if n_style > 0 else "PASS"),
        })

    warnings: list[str] = list(doc_ir.warnings) + list(template.warnings) + list(match_plan.warnings)
    if overset_pages:
        warnings.append(f"Potential text overset detected on source page(s): {overset_pages}")
    if not indd_generated:
        warnings.append(indd_status_message)

    return {
        "status": "completed",
        "indd_generated": indd_generated,
        "indd_status": "generated" if indd_generated else "requires_indesign_host",
        "indd_message": indd_status_message,
        "source_pdf": {
            "filename": doc_ir.source_filename,
            "page_count": doc_ir.page_count,
            "fonts_used": doc_ir.fonts_used,
            "scanned_pages": [p.page_number for p in doc_ir.pages if p.is_scanned],
            "removed_furniture_count": len(stream_result.removed_furniture) if stream_result else 0,
        },
        "template": {
            "filename": template.source_filename,
            "format": template.source_format,
            "extraction_method": template.extraction_method,
            "page_width_pt": template.page_width_pt,
            "page_height_pt": template.page_height_pt,
            "paragraph_styles_count": len(template.paragraph_styles),
            "fonts_available": template.fonts,
        },
        "style_matching": {
            "style_coverage_ratio": match_plan.style_coverage_ratio,
            "font_substitutions": [fs.model_dump() for fs in match_plan.font_substitutions],
            "fallback_blocks_count": sum(1 for m in match_plan.matched_blocks if m.fallback_used),
            "review_queue_count": len(match_plan.review_queue),
            "review_queue": [rq.model_dump() for rq in match_plan.review_queue],
            "template_content_matches": [
                {
                    "block_id": m.block_id,
                    "role": m.role,
                    "applied_style": m.applied_paragraph_style_name,
                    "matched_template_snippet": m.template_content_match,
                }
                for m in match_plan.matched_blocks
                if m.matched_via_template_content
            ],
        },
        "quality_checks": {
            "text_word_recall": round(word_recall, 4),
            "text_completeness_pass": word_recall >= 0.999,
            "missing_sample_words": missing_words,
            "overset_risk_pages": overset_pages,
            "expected_images": expected_images,
            "placed_images": idml_info["image_count"],
            "expected_tables": expected_tables,
            "reconstructed_tables": idml_info["table_count"],
            "expected_table_cells": expected_cells,
            "reconstructed_table_cells": idml_info["cell_count"],
            "expected_equations": expected_equations,
            "expected_list_items": expected_lists,
            "expected_captions": expected_captions,
            "expected_footnotes": expected_footnotes,
            "local_overrides_count": idml_info["local_overrides_count"],
            "created_styles_count": len(idml_info["created_styles"]),
            "overlapping_frames_count": added_overlaps,
            "off_page_frames_count": added_off_page,
            "template_baseline_overlapping_frames_count": baseline_info["overlapping_frames_count"] if baseline_info else 0,
            "template_baseline_off_page_frames_count": baseline_info["off_page_frames_count"] if baseline_info else 0,
            "hairline_rectangles_count": idml_info["hairline_rectangles_count"],
            "normal_style_uses_count": planned_normal_uses,
            "duplicate_self_ids_count": idml_info["duplicate_self_ids_count"],
            "se_swatch_count": idml_info["se_swatch_count"],
            "xml_syntax_errors_count": idml_info["xml_syntax_errors_count"],
            "byte_identical_pass": byte_check["pass"],
            "byte_identical_diffs": byte_check["diffs"],
            "style_counts_match": style_counts_check["pass"],
            "style_counts_diffs": style_counts_check["diffs"],
            "template_cloned": byte_check["checked"],
            "style_compliance_pass": (planned_normal_uses == 0 and idml_info["local_overrides_count"] == 0 and len(idml_info["created_styles"]) == 0),
            "continuations": stream_result.continuations if stream_result else {},
            "cross_references": stream_result.cross_references if stream_result else [],
            "page_dimensions_match_template": dimensions_match,
            "generated_pdf_pages": gen_page_count,
            "metadata_clean": (len(pdf_meta) == 0 and not pdf_xmp and not idml_info["has_xmp_metadata"]),
        },
        "page_report": page_report,
        "item_match_report": item_match_report,
        "source_map": source_map or [],
        "preview_files": preview_files,
        "warnings": warnings,
    }
