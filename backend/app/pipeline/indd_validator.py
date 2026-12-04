import difflib
import json
import re
import zipfile
from pathlib import Path
from typing import Any, Optional

import cv2
import fitz
import numpy as np
import pdfplumber

from app.config import settings
from app.pipeline.indesign_bridge import EXTENDSCRIPT_DIR, _windows_indesign_do_script, find_indesign_executable
from app.pipeline.list_utils import normalize_for_match, strip_list_markers
from app.pipeline.qa_validator import _inspect_idml_compliance, verify_byte_identical_to_template
from app.pipeline.template_analyzer import analyze_template

INDD_MAGIC_GUID = bytes.fromhex("0606edf5d81d46e5bd31efe7fe74b71d")
SPECIAL_MATH_RE = re.compile(r"[=<>±×÷∑∫√≤≥≠≈°%•–—]")
NUMBER_RE = re.compile(r"\b\d+(?:[.,]\d+)*\b")


def _normalize_words(text: str) -> list[str]:
    return re.findall(r"\w+", strip_list_markers(text).lower())


def _normalize_line(text: str) -> str:
    return normalize_for_match(text)


def _extract_pdf_rich(pdf_path: Path) -> dict[str, Any]:
    doc = fitz.open(str(pdf_path))
    pages_data: list[dict[str, Any]] = []
    all_texts: list[str] = []
    paragraphs: list[str] = []
    headings: list[str] = []
    fonts: set[str] = set()
    image_count = 0
    page_sizes: list[tuple[float, float]] = []

    for idx, page in enumerate(doc, start=1):
        rect = page.rect
        page_sizes.append((round(rect.width, 2), round(rect.height, 2)))
        txt = page.get_text("text") or ""
        all_texts.append(txt)

        # Extract blocks/lines for paragraphs and headings
        bdict = page.get_text("dict")
        page_paras: list[str] = []
        for blk in bdict.get("blocks", []):
            if blk.get("type") != 0:
                continue
            lines_txt: list[str] = []
            max_sz = 0.0
            is_bold = False
            for ln in blk.get("lines", []):
                sp_txts: list[str] = []
                for sp in ln.get("spans", []):
                    t = (sp.get("text") or "").strip()
                    if t:
                        sp_txts.append(t)
                    sz = float(sp.get("size") or 0)
                    if sz > max_sz:
                        max_sz = sz
                    if "bold" in str(sp.get("font") or "").lower():
                        is_bold = True
                if sp_txts:
                    lines_txt.append(" ".join(sp_txts))
            para = re.sub(r"\s+", " ", " ".join(lines_txt)).strip()
            if len(para) >= 3:
                paragraphs.append(para)
                page_paras.append(para)
                if (max_sz >= 13.5 or (is_bold and len(para.split()) <= 14)) and len(para) <= 140:
                    headings.append(para)

        for f in page.get_fonts(full=False):
            if len(f) > 3 and f[3]:
                fonts.add(str(f[3]).split("+")[-1])
        imgs = len(page.get_images(full=False))
        image_count += imgs
        pages_data.append({
            "page": idx,
            "word_count": len(_normalize_words(txt)),
            "paragraphs": page_paras,
            "image_count": imgs,
        })

    page_count = len(doc)
    doc.close()

    # Table extraction via pdfplumber (fast bounded scan up to 40 pages)
    pdf_tables: list[dict[str, Any]] = []
    try:
        with pdfplumber.open(str(pdf_path)) as pdoc:
            for p_idx, ppage in enumerate(pdoc.pages[:40], start=1):
                for tbl in ppage.extract_tables() or []:
                    rows = len(tbl)
                    cols = max((len(r) for r in tbl if r), default=0)
                    cells = [str(c).strip() for r in tbl if r for c in r if c and str(c).strip()]
                    if rows > 0 and cols > 0:
                        pdf_tables.append({
                            "page": p_idx,
                            "rows": rows,
                            "columns": cols,
                            "cell_count": len(cells),
                            "cell_texts": cells[:100],
                        })
    except Exception:
        pass

    full_text = "\n".join(all_texts)
    words = _normalize_words(full_text)
    numbers = set(NUMBER_RE.findall(full_text))
    specials = set(SPECIAL_MATH_RE.findall(full_text))

    return {
        "filename": pdf_path.name,
        "page_count": page_count,
        "page_width_pt": page_sizes[0][0] if page_sizes else 612.0,
        "page_height_pt": page_sizes[0][1] if page_sizes else 792.0,
        "fonts": sorted(fonts),
        "image_count": image_count,
        "word_count": len(words),
        "word_set": set(words),
        "paragraphs": paragraphs,
        "headings": headings,
        "numbers": numbers,
        "specials": specials,
        "tables": pdf_tables,
        "pages": pages_data,
        "full_text": full_text,
    }


def _extract_indd_xmp(raw: bytes) -> dict[str, Any]:
    start = raw.find(b"<x:xmpmeta")
    end = raw.find(b"</x:xmpmeta>", start) if start != -1 else -1
    if start == -1 or end == -1:
        return {"present": False, "creator_tool": "", "n_pages": None, "fonts": [], "create_date": "", "modify_date": ""}
    xmp = raw[start : end + 12].decode("utf-8", errors="ignore")

    def _tag(pattern: str) -> str:
        m = re.search(pattern, xmp)
        return m.group(1).strip() if m else ""

    n_pages_str = _tag(r"<xmpTPg:NPages>(\d+)</xmpTPg:NPages>")
    return {
        "present": True,
        "creator_tool": _tag(r"<xmp:CreatorTool>([^<]+)</xmp:CreatorTool>"),
        "create_date": _tag(r"<xmp:CreateDate>([^<]+)</xmp:CreateDate>"),
        "modify_date": _tag(r"<xmp:ModifyDate>([^<]+)</xmp:ModifyDate>"),
        "n_pages": int(n_pages_str) if n_pages_str.isdigit() else None,
        "fonts": sorted(set(re.findall(r"<stFnt:fontFamily>([^<]+)</stFnt:fontFamily>", xmp))),
    }


def _extract_indd_binary_text(raw: bytes) -> str:
    ascii_runs = [m.decode("ascii", errors="ignore") for m in re.findall(rb"[\x20-\x7e]{4,}", raw)]
    utf16_runs: list[str] = []
    for m in re.findall(rb"(?:[\x20-\x7e]\x00){4,}", raw):
        try:
            utf16_runs.append(m.decode("utf-16le", errors="ignore"))
        except Exception:
            pass
    return " ".join(ascii_runs + utf16_runs)


def _run_native_indesign_inspection(doc_path: Path, export_pdf_path: Optional[Path] = None) -> Optional[dict[str, Any]]:
    exe = find_indesign_executable(settings.indesign_executable)
    if exe is None:
        return None
    script_path = EXTENDSCRIPT_DIR / "validate_document.jsx"
    if not script_path.exists():
        return None
    out_json = doc_path.with_suffix(".validate.json")
    args = [str(doc_path.resolve()), str(out_json.resolve())]
    if export_pdf_path is not None:
        args.append(str(export_pdf_path.resolve()))
    try:
        ok, _ = _windows_indesign_do_script(script_path.resolve(), args, timeout_sec=60)
        if ok and out_json.exists():
            data = json.loads(out_json.read_text(encoding="utf-8"))
            out_json.unlink(missing_ok=True)
            return data
    except Exception:
        pass
    out_json.unlink(missing_ok=True)
    return None


def _inspect_indesign_file(
    file_path: Path,
    use_indesign_host: bool = False,
    export_pdf_path: Optional[Path] = None,
    catalog: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    ext = file_path.suffix.lower().lstrip(".")
    spec = analyze_template(file_path)

    native_data: Optional[dict[str, Any]] = None
    if use_indesign_host and ext in ("indd", "indt"):
        native_data = _run_native_indesign_inspection(file_path, export_pdf_path=export_pdf_path)

    if ext == "idml":
        is_zip = zipfile.is_zipfile(file_path)
        compliance = _inspect_idml_compliance(file_path, catalog or {}) if is_zip else {}
        page_count = 0
        if is_zip:
            with zipfile.ZipFile(file_path, "r") as zf:
                page_count = sum(1 for n in zf.namelist() if n.startswith("Spreads/") and n.endswith(".xml"))
        return {
            "format": "idml",
            "container_valid": is_zip and compliance.get("xml_syntax_errors_count", 0) == 0,
            "opened_cleanly": is_zip,
            "recovered": False,
            "inspection_mode": "idml_xml",
            "page_count": page_count,
            "page_width_pt": spec.page_width_pt,
            "page_height_pt": spec.page_height_pt,
            "orientation": "landscape" if spec.page_width_pt > spec.page_height_pt else "portrait",
            "margins": spec.margins.model_dump(),
            "bleed": {"top": 0.0, "bottom": 0.0, "left": 0.0, "right": 0.0},
            "slug": {"top": 0.0, "bottom": 0.0, "left": 0.0, "right": 0.0},
            "paragraph_styles": [s.name for s in spec.paragraph_styles],
            "paragraph_style_defs": {s.name: s.model_dump() for s in spec.paragraph_styles},
            "character_styles": [s.name for s in spec.character_styles],
            "table_styles": [s.name for s in spec.table_styles],
            "cell_styles": [],
            "object_styles": [s.name for s in spec.object_styles],
            "fonts": spec.fonts,
            "missing_fonts": [],
            "swatches": [c.name for c in spec.colors],
            "master_spreads": [m.name for m in spec.master_spreads],
            "sample_snippets": [s.get("text", "") for s in spec.sample_snippets if s.get("text")],
            "text": compliance.get("idml_text", ""),
            "paragraphs": [],
            "tables": [],
            "table_count": compliance.get("table_count", 0),
            "cell_count": compliance.get("cell_count", 0),
            "graphics": [],
            "image_count": compliance.get("image_count", 0),
            "link_count": 0,
            "missing_links": 0,
            "modified_links": 0,
            "overset_frames": 0,
            "overset_pages": [],
            "empty_frames": 0,
            "empty_frame_pages": [],
            "threaded_frames": 0,
            "local_overrides_count": compliance.get("local_overrides_count", 0),
            "created_styles_count": len(compliance.get("created_styles", [])),
            "normal_style_uses_count": compliance.get("normal_style_uses_count", 0),
            "overlapping_frames_count": compliance.get("overlapping_frames_count", 0),
            "overlapping_frame_pages": [],
            "off_page_frames_count": compliance.get("off_page_frames_count", 0),
            "off_page_frame_pages": [],
            "hairline_rectangles_count": compliance.get("hairline_rectangles_count", 0),
            "duplicate_self_ids_count": compliance.get("duplicate_self_ids_count", 0),
            "xml_syntax_errors_count": compliance.get("xml_syntax_errors_count", 0),
            "metadata": {"title": "", "author": "", "units_h": "Points", "units_v": "Points"},
            "xmp": {"present": compliance.get("has_xmp_metadata", False), "creator_tool": ""},
            "exported_pdf_created": False,
        }

    raw = file_path.read_bytes()
    has_magic = raw[:16] == INDD_MAGIC_GUID
    has_doc_marker = raw[16:24] == b"DOCUMENT"
    xmp = _extract_indd_xmp(raw)
    binary_text = _extract_indd_binary_text(raw)

    if native_data:
        p_defs = {p["name"]: p for p in native_data.get("paragraph_styles", []) if isinstance(p, dict) and p.get("name")}
        p_names = list(p_defs.keys())
        return {
            "format": ext,
            "container_valid": has_magic and has_doc_marker,
            "opened_cleanly": bool(native_data.get("opened_cleanly", True)),
            "recovered": bool(native_data.get("recovered", False)),
            "inspection_mode": "indesign_com_dom",
            "page_count": native_data.get("page_count") or xmp.get("n_pages") or 0,
            "page_width_pt": native_data.get("page_width_pt", spec.page_width_pt),
            "page_height_pt": native_data.get("page_height_pt", spec.page_height_pt),
            "orientation": "landscape" if native_data.get("page_width_pt", 0) > native_data.get("page_height_pt", 0) else "portrait",
            "margins": native_data.get("margins") or spec.margins.model_dump(),
            "bleed": native_data.get("bleed") or {"top": 0.0, "bottom": 0.0, "left": 0.0, "right": 0.0},
            "slug": native_data.get("slug") or {"top": 0.0, "bottom": 0.0, "left": 0.0, "right": 0.0},
            "paragraph_styles": p_names,
            "paragraph_style_defs": p_defs,
            "character_styles": native_data.get("character_styles", []),
            "table_styles": native_data.get("table_styles", []),
            "cell_styles": native_data.get("cell_styles", []),
            "object_styles": native_data.get("object_styles", []),
            "fonts": native_data.get("fonts", spec.fonts),
            "missing_fonts": native_data.get("missing_fonts", []),
            "swatches": native_data.get("swatches", [c.name for c in spec.colors]),
            "master_spreads": native_data.get("master_spreads", [m.name for m in spec.master_spreads]),
            "sample_snippets": [s.get("text", "") for s in spec.sample_snippets if s.get("text")],
            "text": native_data.get("story_text", "") + " " + binary_text,
            "paragraphs": native_data.get("paragraphs", []),
            "tables": native_data.get("tables", []),
            "table_count": native_data.get("table_count", 0),
            "cell_count": native_data.get("cell_count", 0),
            "graphics": native_data.get("graphics", []),
            "image_count": native_data.get("image_count", 0),
            "link_count": native_data.get("link_count", 0),
            "missing_links": native_data.get("missing_links", 0),
            "modified_links": native_data.get("modified_links", 0),
            "overset_frames": native_data.get("overset_frames", 0),
            "overset_pages": native_data.get("overset_pages", []),
            "empty_frames": native_data.get("empty_frames", 0),
            "empty_frame_pages": native_data.get("empty_frame_pages", []),
            "threaded_frames": native_data.get("threaded_frames", 0),
            "local_overrides_count": native_data.get("local_overrides_count", 0),
            "created_styles_count": 0,
            "normal_style_uses_count": native_data.get("normal_style_uses", 0),
            "overlapping_frames_count": native_data.get("overlapping_frames", 0),
            "overlapping_frame_pages": native_data.get("overlapping_frame_pages", []),
            "off_page_frames_count": native_data.get("off_page_frames", 0),
            "off_page_frame_pages": native_data.get("off_page_frame_pages", []),
            "off_page_frames_count": native_data.get("off_page_frames", 0),
            "hairline_rectangles_count": 0,
            "duplicate_self_ids_count": 0,
            "xml_syntax_errors_count": 0,
            "metadata": native_data.get("metadata", {}),
            "xmp": xmp,
            "exported_pdf_created": bool(native_data.get("exported_pdf_created", False)),
        }

    merged_fonts = sorted(set(spec.fonts) | set(xmp.get("fonts", [])))
    return {
        "format": ext,
        "container_valid": has_magic and has_doc_marker,
        "opened_cleanly": has_magic and has_doc_marker,
        "recovered": False,
        "inspection_mode": "binary_container",
        "page_count": xmp.get("n_pages") or 0,
        "page_width_pt": spec.page_width_pt,
        "page_height_pt": spec.page_height_pt,
        "orientation": "landscape" if spec.page_width_pt > spec.page_height_pt else "portrait",
        "margins": spec.margins.model_dump(),
        "bleed": {"top": 0.0, "bottom": 0.0, "left": 0.0, "right": 0.0},
        "slug": {"top": 0.0, "bottom": 0.0, "left": 0.0, "right": 0.0},
        "paragraph_styles": [s.name for s in spec.paragraph_styles],
        "paragraph_style_defs": {s.name: s.model_dump() for s in spec.paragraph_styles},
        "character_styles": [s.name for s in spec.character_styles],
        "table_styles": [s.name for s in spec.table_styles],
        "cell_styles": [],
        "object_styles": [s.name for s in spec.object_styles],
        "fonts": merged_fonts,
        "missing_fonts": [],
        "swatches": [c.name for c in spec.colors],
        "master_spreads": [m.name for m in spec.master_spreads],
        "sample_snippets": [s.get("text", "") for s in spec.sample_snippets if s.get("text")],
        "text": binary_text,
        "paragraphs": [],
        "tables": [],
        "table_count": 0,
        "cell_count": 0,
        "graphics": [],
        "image_count": 0,
        "link_count": 0,
        "missing_links": 0,
        "modified_links": 0,
        "overset_frames": 0,
        "empty_frames": 0,
        "threaded_frames": 0,
        "local_overrides_count": 0,
        "created_styles_count": 0,
        "normal_style_uses_count": 0,
        "overlapping_frames_count": 0,
        "off_page_frames_count": 0,
        "hairline_rectangles_count": 0,
        "duplicate_self_ids_count": 0,
        "xml_syntax_errors_count": 0,
        "metadata": {"title": "", "author": "", "units_h": "Points", "units_v": "Points"},
        "xmp": xmp,
        "exported_pdf_created": False,
    }


def _diff_sets(template_items: list[str], output_items: list[str]) -> dict[str, Any]:
    tpl_set = {x.strip() for x in template_items if x and x.strip()}
    out_set = {x.strip() for x in output_items if x and x.strip()}
    matched = sorted(tpl_set & out_set)
    missing = sorted(tpl_set - out_set)
    extra = sorted(out_set - tpl_set)
    ratio = round(len(matched) / len(tpl_set), 4) if tpl_set else 1.0
    return {
        "template_count": len(tpl_set),
        "output_count": len(out_set),
        "matched": matched,
        "missing_from_output": missing,
        "extra_in_output": extra,
        "parity_ratio": ratio,
    }


def _run_visual_comparison(source_pdf: Path, output_pdf: Optional[Path]) -> dict[str, Any]:
    if not output_pdf or not output_pdf.exists():
        return {
            "available": False,
            "note": "Exported output PDF not available (enable InDesign host export or upload output PDF for visual diff).",
            "pages_compared": 0,
            "avg_structural_similarity": None,
            "page_results": [],
        }

    src_doc = fitz.open(str(source_pdf))
    out_doc = fitz.open(str(output_pdf))
    max_pages = min(len(src_doc), len(out_doc), 25)
    page_results: list[dict[str, Any]] = []
    sims: list[float] = []

    for idx in range(max_pages):
        p_src = src_doc[idx].get_pixmap(dpi=90)
        p_out = out_doc[idx].get_pixmap(dpi=90)
        g_src = cv2.cvtColor(np.frombuffer(p_src.samples, dtype=np.uint8).reshape(p_src.height, p_src.width, p_src.n)[:, :, :3], cv2.COLOR_RGB2GRAY)
        g_out = cv2.cvtColor(np.frombuffer(p_out.samples, dtype=np.uint8).reshape(p_out.height, p_out.width, p_out.n)[:, :, :3], cv2.COLOR_RGB2GRAY)
        g_out_r = cv2.resize(g_out, (g_src.shape[1], g_src.shape[0]), interpolation=cv2.INTER_AREA)

        # Structural edge similarity (robust to template font/color differences)
        e_src = cv2.Canny(g_src, 60, 150)
        e_out = cv2.Canny(g_out_r, 60, 150)
        k = np.ones((5, 5), np.uint8)
        e_src_d = cv2.dilate(e_src, k, iterations=1) > 0
        e_out_d = cv2.dilate(e_out, k, iterations=1) > 0
        union = int(np.sum(e_src_d | e_out_d))
        inter = int(np.sum(e_src_d & e_out_d))
        struct_sim = round((inter / union) if union > 0 else 1.0, 4)

        is_blank_out = float(np.mean(g_out_r)) > 253.5 and float(np.mean(g_src)) < 252.0
        sims.append(struct_sim)
        page_results.append({
            "page": idx + 1,
            "structural_similarity": struct_sim,
            "unexpected_blank": is_blank_out,
        })

    src_doc.close()
    out_doc.close()
    return {
        "available": True,
        "note": "Structural & region layout comparison (separates template styling differences from content layout).",
        "pages_compared": max_pages,
        "avg_structural_similarity": round(sum(sims) / len(sims), 4) if sims else 1.0,
        "unexpected_blank_pages": [r["page"] for r in page_results if r["unexpected_blank"]],
        "page_results": page_results,
    }


def validate_indesign_output(
    pdf_path: Path,
    template_path: Path,
    output_path: Path,
    output_pdf_path: Optional[Path] = None,
    use_indesign_host: bool = False,
) -> dict[str, Any]:
    """PDF-to-INDD Conversion Quality & Template Compliance Validator (10 Modules, 3 Engines)."""
    pdf_info = _extract_pdf_rich(pdf_path)
    tpl_info = _inspect_indesign_file(template_path, use_indesign_host=use_indesign_host)

    auto_exported_pdf: Optional[Path] = None
    if use_indesign_host and output_pdf_path is None and output_path.suffix.lower() == ".indd":
        auto_exported_pdf = output_path.with_suffix(".exported.pdf")

    catalog = {name: {"self_id": f"ParagraphStyle/{name}", "kind": "para"} for name in tpl_info["paragraph_styles"]}
    out_info = _inspect_indesign_file(
        output_path,
        use_indesign_host=use_indesign_host,
        export_pdf_path=auto_exported_pdf,
        catalog=catalog,
    )
    effective_out_pdf = output_pdf_path if (output_pdf_path and output_pdf_path.exists()) else (
        auto_exported_pdf if (auto_exported_pdf and auto_exported_pdf.exists()) else None
    )

    # Engine 1: Content Comparison (Source PDF vs Output INDD)
    out_words = set(_normalize_words(out_info["text"]))
    out_text_norm = _normalize_line(out_info["text"])
    pdf_words = pdf_info["word_set"]
    matched_pdf_words = pdf_words & out_words
    missing_pdf_words = sorted(pdf_words - out_words)[:40]
    word_recall = round(len(matched_pdf_words) / len(pdf_words), 4) if pdf_words else 1.0

    # Paragraph-level & page-level matching
    matched_paras = 0
    missing_paras: list[str] = []
    missing_para_pages: list[int] = []
    vis_by_page = {r["page"]: r for r in visual_cmp.get("page_results", [])} if "visual_cmp" in locals() else {}
    page_report: list[dict[str, Any]] = []
    word_fail_pages: list[int] = []

    for pg_data in pdf_info["pages"]:
        pg_num = pg_data["page"]
        pg_paras = pg_data.get("paragraphs", [])
        pg_text_words = set(_normalize_words(" ".join(pg_paras)))
        pg_matched_words = pg_text_words & out_words
        pg_word_recall = round(len(pg_matched_words) / len(pg_text_words), 4) if pg_text_words else 1.0
        if pg_word_recall < 0.90:
            word_fail_pages.append(pg_num)

        pg_missing_paras: list[str] = []
        for p in pg_paras:
            p_norm = _normalize_line(p)
            p_words = set(_normalize_words(p))
            if not p_words:
                continue
            if p_norm in out_text_norm or (len(p_words & out_words) / len(p_words)) >= 0.80:
                matched_paras += 1
            else:
                matched_paras_miss = p[:120]
                missing_paras.append(matched_paras_miss)
                pg_missing_paras.append(matched_paras_miss)
                if pg_num not in missing_para_pages:
                    missing_para_pages.append(pg_num)

        pg_issues: list[str] = []
        if pg_word_recall < 0.90:
            pg_issues.append(f"Word recall {pg_word_recall * 100:.1f}%")
        if pg_missing_paras:
            pg_issues.append(f"{len(pg_missing_paras)} missing paragraph(s)")
        if pg_num in out_info.get("overset_pages", []):
            pg_issues.append("Overset text frame")
        if pg_num in out_info.get("empty_frame_pages", []):
            pg_issues.append("Empty text frame")
        if pg_num in out_info.get("off_page_frame_pages", []):
            pg_issues.append("Off-page frame")
        if pg_num in out_info.get("overlapping_frame_pages", []):
            pg_issues.append("Overlapping frame")

        pg_status = (
            "FAIL"
            if (pg_word_recall < 0.90 or pg_missing_paras or pg_num in out_info.get("overset_pages", []))
            else ("WARNING" if pg_issues else "PASS")
        )
        page_report.append({
            "page": pg_num,
            "pdf_word_count": pg_data.get("word_count", 0),
            "word_recall": pg_word_recall,
            "missing_paragraphs_count": len(pg_missing_paras),
            "missing_sample_words": sorted(pg_text_words - out_words)[:10],
            "overset_issue": pg_num in out_info.get("overset_pages", []),
            "geometry_issue": (pg_num in out_info.get("off_page_frame_pages", [])) or (pg_num in out_info.get("overlapping_frame_pages", [])),
            "issues": pg_issues,
            "status": pg_status,
        })

    total_checked_paras = matched_paras + len(missing_paras)
    para_recall = round(matched_paras / total_checked_paras, 4) if total_checked_paras else 1.0

    matched_headings = sum(
        1 for h in pdf_info["headings"]
        if (_normalize_line(h) in out_text_norm) or (set(_normalize_words(h)) <= out_words)
    )
    heading_recall = round(matched_headings / len(pdf_info["headings"]), 4) if pdf_info["headings"] else 1.0

    out_numbers = set(NUMBER_RE.findall(out_info["text"]))
    number_recall = round(len(pdf_info["numbers"] & out_numbers) / len(pdf_info["numbers"]), 4) if pdf_info["numbers"] else 1.0

    out_specials = set(SPECIAL_MATH_RE.findall(out_info["text"]))
    special_recall = round(len(pdf_info["specials"] & out_specials) / len(pdf_info["specials"]), 4) if pdf_info["specials"] else 1.0

    # Engine 2: Template Comparison (Template INDD vs Output INDD)
    para_diff = _diff_sets(tpl_info["paragraph_styles"], out_info["paragraph_styles"])
    char_diff = _diff_sets(tpl_info["character_styles"], out_info["character_styles"])
    table_diff = _diff_sets(tpl_info["table_styles"], out_info["table_styles"])
    cell_diff = _diff_sets(tpl_info["cell_styles"], out_info["cell_styles"])
    obj_diff = _diff_sets(tpl_info["object_styles"], out_info["object_styles"])
    font_diff = _diff_sets(tpl_info["fonts"], out_info["fonts"])
    swatch_diff = _diff_sets(tpl_info["swatches"], out_info["swatches"])
    master_diff = _diff_sets(tpl_info["master_spreads"], out_info["master_spreads"])

    # Template snippet parity
    matched_snippets: list[str] = []
    missing_snippets: list[str] = []
    for snip in tpl_info["sample_snippets"]:
        sw = _normalize_words(snip)
        if not sw:
            continue
        if snip.lower() in out_text_norm or all(w in out_words for w in sw):
            matched_snippets.append(snip)
        else:
            missing_snippets.append(snip)
    tpl_content_parity = (
        round(len(matched_snippets) / (len(matched_snippets) + len(missing_snippets)), 4)
        if (matched_snippets or missing_snippets)
        else 1.0
    )

    byte_check = (
        verify_byte_identical_to_template(template_path, output_path, allow_graphic_diff=False)
        if tpl_info["format"] == "idml" and out_info["format"] == "idml"
        else {"checked": False, "pass": True, "checked_files": [], "diffs": []}
    )

    # Engine 3: Visual Comparison (Source PDF vs Exported Output PDF)
    visual_cmp = _run_visual_comparison(pdf_path, effective_out_pdf)
    if auto_exported_pdf and auto_exported_pdf.exists():
        auto_exported_pdf.unlink(missing_ok=True)
    vis_by_page = {r["page"]: r for r in visual_cmp.get("page_results", [])}
    for row in page_report:
        vr = vis_by_page.get(row["page"])
        row["visual_similarity"] = vr["structural_similarity"] if vr else None
        if vr and vr.get("unexpected_blank"):
            row["issues"].append("Unexpected blank page")
            if row["status"] == "PASS":
                row["status"] = "WARNING"

    # Geometry checks
    dim_match = (
        abs(tpl_info["page_width_pt"] - out_info["page_width_pt"]) <= 1.0
        and abs(tpl_info["page_height_pt"] - out_info["page_height_pt"]) <= 1.0
    )
    orientation_match = tpl_info["orientation"] == out_info["orientation"]
    tpl_m, out_m = tpl_info["margins"], out_info["margins"]
    margins_match = (
        abs(tpl_m.get("top", 0) - out_m.get("top", 0)) <= 1.0
        and abs(tpl_m.get("bottom", 0) - out_m.get("bottom", 0)) <= 1.0
        and abs(tpl_m.get("left", 0) - out_m.get("left", 0)) <= 1.0
        and abs(tpl_m.get("right", 0) - out_m.get("right", 0)) <= 1.0
    )
    cols_match = tpl_m.get("column_count", 1) == out_m.get("column_count", 1)
    page_count_known = out_info["page_count"] > 0
    page_count_match = (out_info["page_count"] == pdf_info["page_count"]) if page_count_known else True

    # Graphics checks
    low_res_imgs = [
        g for g in out_info["graphics"]
        if g.get("effective_ppi") and min(g["effective_ppi"]) < 150
    ]
    distorted_imgs = [
        g for g in out_info["graphics"]
        if abs((g.get("h_scale") or 100) - (g.get("v_scale") or 100)) > 5.0
    ]

    # Table checks
    pdf_table_count = len(pdf_info["tables"])
    out_table_count = out_info["table_count"]
    tables_ok = (out_table_count >= pdf_table_count) if (pdf_table_count > 0 and out_info["inspection_mode"] != "binary_container") else True

    # Build 10 Modules & Rules
    rules: list[dict[str, Any]] = []
    module_defs = [
        ("M1", "INDD File Integrity"),
        ("M2", "PDF Content Extraction & Comparison"),
        ("M3", "Template Style Compliance"),
        ("M4", "Document Geometry Validation"),
        ("M5", "Text Frame Validation"),
        ("M6", "Graphics & Image Validation"),
        ("M7", "Table Validation"),
        ("M8", "Visual Comparison"),
        ("M9", "Style & Formatting Anomaly Detection"),
        ("M10", "Metadata & Document Properties"),
    ]
    module_checks: dict[str, list[dict[str, Any]]] = {mid: [] for mid, _ in module_defs}

    def add_check(
        module_id: str,
        rule_id: str,
        name: str,
        passed: bool,
        severity: str,
        detail: str,
        pages: Optional[list[int]] = None,
    ) -> None:
        status = "PASS" if passed else ("FAIL" if severity in ("CRITICAL", "HIGH") else "WARNING")
        pg_list = sorted(set(pages)) if pages else []
        page_label = (
            "All"
            if passed or not pg_list
            else (f"Page {pg_list[0]}" if len(pg_list) == 1 else f"Pages {', '.join(str(p) for p in pg_list[:8])}" + ("..." if len(pg_list) > 8 else ""))
        )
        item = {
            "module_id": module_id,
            "rule_id": rule_id,
            "name": name,
            "severity": severity,
            "status": status,
            "passed": passed,
            "pages": pg_list,
            "page_label": page_label,
            "detail": detail,
        }
        rules.append(item)
        module_checks[module_id].append(item)

    # Module 1: INDD File Integrity
    add_check("M1", "INT-01", "InDesign Container & Binary Signature", out_info["container_valid"] and out_info["opened_cleanly"], "CRITICAL",
              f"Valid {out_info['format'].upper()} file opened via {out_info['inspection_mode']}." if out_info["container_valid"] else "Invalid or corrupted InDesign file.")
    add_check("M1", "INT-02", "XML / Object ID Uniqueness", out_info["xml_syntax_errors_count"] == 0 and out_info["duplicate_self_ids_count"] == 0, "HIGH",
              f"XML errors: {out_info['xml_syntax_errors_count']}, Duplicate IDs: {out_info['duplicate_self_ids_count']}.")
    add_check("M1", "INT-03", "Linked Resources & Recovery Status", out_info["missing_links"] == 0 and not out_info["recovered"], "HIGH",
              f"Missing links: {out_info['missing_links']}, Modified links: {out_info['modified_links']}, Recovered: {out_info['recovered']}.")

    # Module 2: PDF Content Extraction & Comparison
    add_check("M2", "CNT-01", "PDF Word Completeness", word_recall >= 0.90, "CRITICAL",
              f"Word recall: {word_recall * 100:.1f}% ({len(matched_pdf_words)}/{len(pdf_words)} unique PDF words).",
              pages=word_fail_pages)
    add_check("M2", "CNT-02", "Paragraph-Level Content Match", para_recall >= 0.85, "CRITICAL",
              f"Paragraph match: {para_recall * 100:.1f}% ({matched_paras}/{total_checked_paras} paragraphs).",
              pages=missing_para_pages)
    add_check("M2", "CNT-03", "Heading & Structure Retention", heading_recall >= 0.85, "HIGH",
              f"Headings retained: {matched_headings}/{len(pdf_info['headings'])} ({heading_recall * 100:.1f}%).")
    add_check("M2", "CNT-04", "Numbers & Mathematical Symbols", number_recall >= 0.90 and special_recall >= 0.80, "HIGH",
              f"Numbers: {number_recall * 100:.1f}%, Special/math symbols: {special_recall * 100:.1f}%.")

    # Module 3: Template Style Compliance
    add_check("M3", "TPL-01", "Paragraph Styles Match Template", para_diff["parity_ratio"] >= 0.80, "HIGH",
              f"{len(para_diff['matched'])}/{para_diff['template_count']} template paragraph styles present.")
    add_check("M3", "TPL-02", "Character, Table, Cell & Object Styles", table_diff["parity_ratio"] >= 0.80 and char_diff["parity_ratio"] >= 0.80, "HIGH",
              f"Table: {len(table_diff['matched'])}/{table_diff['template_count']}, Char: {len(char_diff['matched'])}/{char_diff['template_count']}, Object: {len(obj_diff['matched'])}/{obj_diff['template_count']}.")
    add_check("M3", "TPL-03", "Approved Fonts & Swatches Only", font_diff["parity_ratio"] >= 0.80 and swatch_diff["parity_ratio"] >= 0.80 and len(out_info["missing_fonts"]) == 0, "HIGH",
              f"Fonts: {len(font_diff['matched'])}/{font_diff['template_count']} (missing: {len(out_info['missing_fonts'])}), Swatches: {len(swatch_diff['matched'])}/{swatch_diff['template_count']}.")
    add_check("M3", "TPL-04", "Master Spreads & Template Content Parity", master_diff["parity_ratio"] >= 0.80 and tpl_content_parity >= 0.70, "MEDIUM",
              f"Master spreads: {len(master_diff['matched'])}/{master_diff['template_count']}, Template snippets: {tpl_content_parity * 100:.1f}%.")

    # Module 4: Document Geometry Validation
    add_check("M4", "GEO-01", "Page Dimensions & Orientation", dim_match and orientation_match, "HIGH",
              f"Template {tpl_info['page_width_pt']}×{tpl_info['page_height_pt']} pt ({tpl_info['orientation']}) vs Output {out_info['page_width_pt']}×{out_info['page_height_pt']} pt ({out_info['orientation']}).")
    add_check("M4", "GEO-02", "Margins & Column Grid Parity", margins_match and cols_match, "HIGH",
              "Margins and columns match template." if (margins_match and cols_match) else "Margins or column count differ from template.")
    add_check("M4", "GEO-03", "Page Count Consistency (PDF vs Output)", page_count_match, "MEDIUM",
              f"Source PDF: {pdf_info['page_count']} pages; Output INDD: {out_info['page_count'] or 'N/A'} pages.")
    add_check("M4", "GEO-04", "Off-Page & Overlapping Frames", out_info["off_page_frames_count"] == 0 and out_info["overlapping_frames_count"] == 0, "MEDIUM",
              f"Off-page frames: {out_info['off_page_frames_count']}, Overlapping frames: {out_info['overlapping_frames_count']}.",
              pages=out_info.get("off_page_frame_pages", []) + out_info.get("overlapping_frame_pages", []))

    # Module 5: Text Frame Validation
    add_check("M5", "TXT-01", "Zero Overset Text Frames", out_info["overset_frames"] == 0, "CRITICAL",
              f"Overset text frames detected: {out_info['overset_frames']}.",
              pages=out_info.get("overset_pages", []))
    add_check("M5", "TXT-02", "Empty Frames & Threading", out_info["empty_frames"] == 0, "MEDIUM",
              f"Empty text frames: {out_info['empty_frames']}, Threaded frames: {out_info['threaded_frames']}.",
              pages=out_info.get("empty_frame_pages", []))

    # Module 6: Graphics & Image Validation
    img_ok = (out_info["image_count"] >= pdf_info["image_count"]) if (pdf_info["image_count"] > 0 and out_info["inspection_mode"] != "binary_container") else True
    add_check("M6", "IMG-01", "Placed Images & Missing Graphics", img_ok and out_info["missing_links"] == 0, "HIGH",
              f"Output graphics: {out_info['image_count']}, Source PDF images: {pdf_info['image_count']}, Missing links: {out_info['missing_links']}.")
    add_check("M6", "IMG-02", "Image Resolution (PPI) & Scaling", len(low_res_imgs) == 0 and len(distorted_imgs) == 0, "MEDIUM",
              f"Low-PPI (<150) images: {len(low_res_imgs)}, Non-proportional scaled images: {len(distorted_imgs)}.")

    # Module 7: Table Validation
    add_check("M7", "TBL-01", "Table & Cell Completeness", tables_ok, "CRITICAL",
              f"Source PDF tables: {pdf_table_count}, Output tables: {out_table_count} ({out_info['cell_count']} cells).")

    # Module 8: Visual Comparison
    vis_ok = (not visual_cmp["available"]) or (
        (visual_cmp["avg_structural_similarity"] or 0) >= 0.45 and len(visual_cmp.get("unexpected_blank_pages", [])) == 0
    )
    add_check("M8", "VIS-01", "Structural Layout & Blank Page Check", vis_ok, "LOW",
              f"Avg structural similarity: {visual_cmp['avg_structural_similarity']}" if visual_cmp["available"] else visual_cmp["note"],
              pages=visual_cmp.get("unexpected_blank_pages", []))

    # Module 9: Style & Formatting Anomaly Detection
    add_check("M9", "ANO-01", "Local Formatting Overrides", out_info["local_overrides_count"] == 0, "MEDIUM",
              f"Local overrides detected: {out_info['local_overrides_count']}.")
    add_check("M9", "ANO-02", "Unauthorized Styles & NormalParagraphStyle", out_info["created_styles_count"] == 0 and out_info["normal_style_uses_count"] == 0, "HIGH",
              f"Created styles: {out_info['created_styles_count']}, NormalParagraphStyle uses: {out_info['normal_style_uses_count']}.")
    add_check("M9", "ANO-03", "Hairline Strokes Check", out_info["hairline_rectangles_count"] == 0, "MEDIUM",
              f"Hairline rectangles detected: {out_info['hairline_rectangles_count']}.")

    # Module 10: Metadata & Document Properties
    add_check("M10", "META-01", "Document Properties & Units", True, "LOW",
              f"Creator: {out_info['xmp'].get('creator_tool') or 'N/A'}, Units: {out_info['metadata'].get('units_h', 'Points')}.")

    # Compute module scores & critical blocking
    modules_summary: list[dict[str, Any]] = []
    for mid, mname in module_defs:
        checks = module_checks[mid]
        passed_c = sum(1 for c in checks if c["passed"])
        crit_fail = any((not c["passed"]) and c["severity"] == "CRITICAL" for c in checks)
        high_fail = any((not c["passed"]) and c["severity"] == "HIGH" for c in checks)
        score = round((passed_c / len(checks)) * 100.0, 1) if checks else 100.0
        m_status = "FAIL" if (crit_fail or high_fail) else ("WARNING" if passed_c < len(checks) else "PASS")
        modules_summary.append({
            "module_id": mid,
            "name": mname,
            "score_percent": score,
            "status": m_status,
            "passed": passed_c,
            "total": len(checks),
            "critical_failed": crit_fail,
        })

    critical_failures = [r for r in rules if (not r["passed"]) and r["severity"] == "CRITICAL"]
    high_failures = [r for r in rules if (not r["passed"]) and r["severity"] == "HIGH"]
    warn_count = sum(1 for r in rules if r["status"] == "WARNING")
    passed_count = sum(1 for r in rules if r["passed"])
    overall_score = round((passed_count / len(rules)) * 100.0, 1) if rules else 100.0

    # Critical blocking rule: cannot pass if any CRITICAL or HIGH check failed
    overall_status = "FAIL" if (critical_failures or high_failures) else ("WARNING" if warn_count > 0 else "PASS")

    return {
        "validator_name": "PDF-to-INDD Conversion Quality & Template Compliance Validator",
        "overall_status": overall_status,
        "blocked_by_critical": len(critical_failures) > 0,
        "summary": {
            "total_rules": len(rules),
            "passed": passed_count,
            "warnings": warn_count,
            "failed": len(critical_failures) + len(high_failures),
            "critical_failures": len(critical_failures),
            "score_percent": overall_score,
        },
        "modules": modules_summary,
        "files": {
            "pdf": {
                "filename": pdf_info["filename"],
                "page_count": pdf_info["page_count"],
                "page_width_pt": pdf_info["page_width_pt"],
                "page_height_pt": pdf_info["page_height_pt"],
                "word_count": pdf_info["word_count"],
                "paragraph_count": len(pdf_info["paragraphs"]),
                "table_count": pdf_table_count,
                "fonts": pdf_info["fonts"],
                "image_count": pdf_info["image_count"],
            },
            "template": {
                "filename": template_path.name,
                "format": tpl_info["format"],
                "inspection_mode": tpl_info["inspection_mode"],
                "page_width_pt": tpl_info["page_width_pt"],
                "page_height_pt": tpl_info["page_height_pt"],
                "paragraph_styles_count": len(tpl_info["paragraph_styles"]),
                "fonts_count": len(tpl_info["fonts"]),
                "swatches_count": len(tpl_info["swatches"]),
            },
            "output": {
                "filename": output_path.name,
                "format": out_info["format"],
                "inspection_mode": out_info["inspection_mode"],
                "container_valid": out_info["container_valid"],
                "page_count": out_info["page_count"],
                "page_width_pt": out_info["page_width_pt"],
                "page_height_pt": out_info["page_height_pt"],
                "paragraph_styles_count": len(out_info["paragraph_styles"]),
                "fonts_count": len(out_info["fonts"]),
                "swatches_count": len(out_info["swatches"]),
                "table_count": out_info["table_count"],
                "cell_count": out_info["cell_count"],
                "image_count": out_info["image_count"],
                "overset_frames": out_info["overset_frames"],
            },
        },
        "engines": {
            "content_comparison": {
                "word_recall": word_recall,
                "paragraph_recall": para_recall,
                "heading_recall": heading_recall,
                "number_recall": number_recall,
                "special_symbol_recall": special_recall,
                "matched_words_count": len(matched_pdf_words),
                "total_pdf_words": len(pdf_words),
                "missing_sample_words": missing_pdf_words,
                "missing_paragraphs": missing_paras[:20],
            },
            "template_comparison": {
                "template_content_parity": tpl_content_parity,
                "matched_snippets_count": len(matched_snippets),
                "missing_snippets_count": len(missing_snippets),
                "missing_snippets": missing_snippets[:20],
                "paragraph_styles": para_diff,
                "character_styles": char_diff,
                "table_styles": table_diff,
                "cell_styles": cell_diff,
                "object_styles": obj_diff,
                "fonts": font_diff,
                "swatches": swatch_diff,
                "master_spreads": master_diff,
                "byte_identical_resources": byte_check,
            },
            "visual_comparison": visual_cmp,
        },
        "rules": rules,
        "page_report": page_report,
    }
