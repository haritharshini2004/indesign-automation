"""
TG (Teacher Guide / Teacher Edition) end-to-end automation pipeline.

Handles:
- Multi-PDF merging (e.g. lesson-by-lesson PDFs) and DOCX manuscript ingestion
- Template profile detection from template styles/swatches (TX IM TE, GA IM TG, CA EL TG, Generic TG)
- TG content normalization (digital-only removal, Warm-Up/Cool-Down/Student-Facing Task normalization,
  Lesson Synthesis duration, ASK/SAY cues, standards deduplication, Materials Needed defaults)
- Template-preserving IDML reconstruction & global TG-01..TG-30 validation
"""
from __future__ import annotations

import re
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable, Optional

import fitz

from app.pipeline.catalog import load_tg_config
from app.pipeline.ir import DocumentIR, TemplateSpec

ProgressCallback = Optional[Callable[[str, int], None]]

def _natural_sort_key(name: str) -> list[Any]:
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", name)]


def _tg_input_sort_key(path: Path) -> tuple[int, list[Any]]:
    """Sort TG fragments by their semantic section before their filename number."""
    name = path.name.lower()
    if "check your readiness" in name:
        return 0, _natural_sort_key(name)
    if "section level planning" in name or ("section" in name and "equivalent" in name):
        return 1, _natural_sort_key(name)
    return 2, _natural_sort_key(name)


def _docx_to_pdf(docx_path: Path, out_pdf_path: Path) -> Path:
    """Render a .docx manuscript's paragraphs and tables into a clean multi-page PDF."""
    paragraphs: list[tuple[str, bool]] = []
    with zipfile.ZipFile(docx_path, "r") as zf:
        if "word/document.xml" not in zf.namelist():
            raise ValueError(f"Invalid DOCX file (missing word/document.xml): {docx_path.name}")
        root = ET.fromstring(zf.read("word/document.xml"))
        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        for p in root.findall(".//w:p", ns):
            texts = [t.text for t in p.findall(".//w:t", ns) if t.text]
            line = "".join(texts).strip()
            if not line:
                continue
            pstyle_el = p.find("./w:pPr/w:pStyle", ns)
            pstyle = (pstyle_el.attrib.get(f"{{{ns['w']}}}val", "") if pstyle_el is not None else "").lower()
            is_heading = "heading" in pstyle or "title" in pstyle
            paragraphs.append((line, is_heading))

    doc = fitz.open()
    page_w, page_h = 612.0, 792.0
    margin_x, margin_y = 54.0, 54.0
    max_w = page_w - 2 * margin_x
    page = doc.new_page(width=page_w, height=page_h)
    y = margin_y

    for text, is_heading in paragraphs:
        fontsize = 14.0 if is_heading else 10.5
        fontname = "hebo" if is_heading else "helv"
        line_h = fontsize * 1.35
        # Simple word wrap
        words = text.split()
        lines: list[str] = []
        cur = ""
        for w in words:
            cand = f"{cur} {w}".strip()
            if len(cand) * (fontsize * 0.52) <= max_w:
                cur = cand
            else:
                if cur:
                    lines.append(cur)
                cur = w
        if cur:
            lines.append(cur)

        block_h = len(lines) * line_h + (8.0 if is_heading else 4.0)
        if y + block_h > page_h - margin_y:
            page = doc.new_page(width=page_w, height=page_h)
            y = margin_y

        for ln in lines:
            page.insert_text((margin_x, y), ln, fontsize=fontsize, fontname=fontname)
            y += line_h
        y += 6.0 if is_heading else 3.0

    if len(doc) == 0:
        doc.new_page(width=page_w, height=page_h)
    out_pdf_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(out_pdf_path))
    doc.close()
    return out_pdf_path


def merge_tg_inputs(
    input_paths: list[Path],
    work_dir: Path,
    sort_naturally: bool = False,
) -> tuple[Path, list[dict[str, Any]]]:
    """
    Merge one or more TG input files (.pdf or .docx) into a single PDF for pipeline extraction.
    Returns (merged_pdf_path, manifest_of_sources).
    """
    if not input_paths:
        raise ValueError("At least one input PDF or DOCX file is required.")

    work_dir.mkdir(parents=True, exist_ok=True)
    ordered = sorted(input_paths, key=_tg_input_sort_key) if sort_naturally else list(input_paths)

    manifest: list[dict[str, Any]] = []
    if len(ordered) == 1 and ordered[0].suffix.lower() == ".pdf":
        with fitz.open(str(ordered[0])) as src:
            manifest.append({
                "filename": ordered[0].name,
                "start_page": 1,
                "end_page": len(src),
                "page_count": len(src),
            })
        return ordered[0], manifest

    merged = fitz.open()
    cur_page = 1
    for idx, src_path in enumerate(ordered):
        ext = src_path.suffix.lower()
        if ext == ".docx":
            converted_pdf = work_dir / f"_converted_{idx}_{src_path.stem}.pdf"
            _docx_to_pdf(src_path, converted_pdf)
            pdf_to_add = converted_pdf
        elif ext == ".pdf":
            pdf_to_add = src_path
        else:
            raise ValueError(f"Unsupported TG input file type '{ext}': {src_path.name}")

        with fitz.open(str(pdf_to_add)) as src_doc:
            n_pages = len(src_doc)
            merged.insert_pdf(src_doc)
            manifest.append({
                "filename": src_path.name,
                "start_page": cur_page,
                "end_page": cur_page + n_pages - 1,
                "page_count": n_pages,
            })
            cur_page += n_pages

    merged_path = work_dir / "merged_tg_input.pdf"
    merged.save(str(merged_path))
    merged.close()
    return merged_path, manifest


def detect_tg_profile(template_spec: TemplateSpec, requested_profile: str = "auto") -> dict[str, Any]:
    """
    Identify the TG template family from its paragraph/character/table styles and return
    a resolved profile descriptor + style hints.
    """
    para_names = {s.name for s in template_spec.paragraph_styles}
    char_names = {s.name for s in template_spec.character_styles}
    table_names = {s.name for s in template_spec.table_styles}

    req = (requested_profile or "auto").lower().strip()
    if req == "auto":
        if any(n.startswith("Kiddom_") for n in para_names) or "Ask/Say" in char_names:
            profile_id = "tx_im_te"
        elif "Student Facing Task" in table_names or any(n.startswith("Tabs:H3 - ") for n in para_names):
            profile_id = "ga_im_tg"
        elif "Unit at a Glance" in table_names or any(n.startswith("Body:Body") for n in para_names):
            profile_id = "ca_el_tg"
        else:
            profile_id = "generic_tg"
    else:
        profile_id = req

    profiles: dict[str, dict[str, Any]] = {
        "tx_im_te": {
            "id": "tx_im_te",
            "label": "TX IM Teacher Edition",
            "style_hints": {
                "title": ["Kiddom_Lesson Title", "Kiddom_Activity Title", "Title Page"],
                "heading_1": ["Kiddom_Header", "Kiddom_Lesson Title", "Heads"],
                "heading_2": ["Kiddom_Header_2nd", "Kiddom_Header", "Heads"],
                "heading_3": ["Kiddom_Header_2nd", "Kiddom_Lets"],
                "paragraph": ["Kiddom_BodyText with space", "Kiddom_BodyText", "Kiddom_BodyText after space"],
                "list_item": ["Kiddom_BLFirst", "Kiddom_BLLast", "Kiddom_NER_BLFirst"],
                "answer_note": ["Kiddom_NER_Text ", "Kiddom_NER_BLFirst"],
                "ask_say_char": ["Ask/Say"],
                "table": ["$ID/[Basic Table]"],
            },
        },
        "ga_im_tg": {
            "id": "ga_im_tg",
            "label": "GA IM Teacher Guide",
            "style_hints": {
                "title": ["Heads:H1 (Unit)", "Heads:H1 (Lesson)", "Heads:H1"],
                "heading_1": ["Heads:H1 (Section)", "Heads:H1 (Lesson)", "Heads:H1"],
                "heading_2": ["Heads:H2", "Tabs:H3 - Warm Up", "Tabs:H3 - Activity"],
                "heading_3": ["Heads:H3", "Heads:H3 Kiddom"],
                "paragraph": ["Body", "Body Text-10pt"],
                "list_item": ["Bullets", "Number List"],
                "answer_note": ["Answer", "NOTE"],
                "ask_say_char": ["AskSayBlue", "Bold"],
                "table": ["Module Table", "Student Facing Task"],
            },
        },
        "ca_el_tg": {
            "id": "ca_el_tg",
            "label": "CA EL Teacher Guide",
            "style_hints": {
                "title": ["Heads:H1", "Heads:H2"],
                "heading_1": ["Heads:H1", "Heads:H2"],
                "heading_2": ["Heads:H2", "Heads:H3"],
                "heading_3": ["Heads:H3"],
                "paragraph": ["Body:Body", "Body:Body Lesson", "Body:Body LAST"],
                "list_item": ["Bullets", "Body:Body"],
                "answer_note": ["NOTE"],
                "ask_say_char": ["Timer Body G3", "Bold"],
                "table": ["Module Table", "Unit at a Glance", "Checklist Table"],
            },
        },
        "generic_tg": {
            "id": "generic_tg",
            "label": "Generic Teacher Guide",
            "style_hints": {
                "title": ["Title Page", "Heads"],
                "heading_1": ["Heads", "Heading 1"],
                "heading_2": ["Heads", "Heading 2"],
                "heading_3": ["Heads", "Heading 3"],
                "paragraph": ["Body"],
                "list_item": ["Bullets", "Starred Bullet"],
                "answer_note": ["Answer"],
                "ask_say_char": ["AskSayBlue"],
                "table": ["Module Table"],
            },
        },
    }

    selected = dict(profiles.get(profile_id, profiles["generic_tg"]))
    resolved_styles: dict[str, Optional[str]] = {}
    for role, candidates in selected["style_hints"].items():
        pool = char_names if role == "ask_say_char" else (table_names if role == "table" else para_names)
        resolved_styles[role] = next((c for c in candidates if c in pool), None)
    selected["resolved_styles"] = resolved_styles
    return selected


def normalize_tg_ir(
    doc_ir: DocumentIR,
    tg_cfg: Optional[dict[str, Any]] = None,
    apply_rules: bool = True,
) -> tuple[DocumentIR, list[dict[str, Any]]]:
    """
    Apply TG editorial and formatting rules to extracted blocks before style mapping:
    - Strip digital-only platform instructions
    - Normalize Warm-Up, Cool-Down, and Student-Facing Task titles/hyphenation
    - Ensure Lesson Synthesis includes '(5 min)' when duration is missing
    - Deduplicate standards codes per page
    """
    if not apply_rules:
        return doc_ir, []

    cfg = tg_cfg or load_tg_config()
    digital_res = [re.compile(p, re.IGNORECASE) for p in cfg.get("digital_only", {}).get("regex", [])]
    tx_digital_purpose_res = [re.compile(p, re.IGNORECASE) for p in cfg.get("tx_digital_purpose_regex", [])]
    std_regex = re.compile(cfg.get("standards", {}).get("regex", r"\b\d+\.[A-Z]{1,4}\.[A-Z0-9]+(?:\.[a-z0-9]+)?\b"))

    normalized = doc_ir.model_copy(deep=True)
    changes: list[dict[str, Any]] = []

    skipping_digital_purpose = False
    for page in normalized.pages:
        seen_stds_on_page: set[str] = set()
        kept_blocks = []
        for blk in page.blocks:
            txt = blk.text or ""
            if not txt.strip():
                if not skipping_digital_purpose:
                    kept_blocks.append(blk)
                continue

            if skipping_digital_purpose:
                if blk.role in ("title", "heading_1", "heading_2", "heading_3"):
                    skipping_digital_purpose = False
                else:
                    changes.append({
                        "rule": "tx_digital_purpose_section_removed",
                        "page": page.page_number,
                        "block_id": blk.block_id,
                        "detail": txt[:80],
                    })
                    continue

            if tx_digital_purpose_res and any(rx.fullmatch(txt) for rx in tx_digital_purpose_res):
                changes.append({
                    "rule": "tx_digital_purpose_section_removed",
                    "page": page.page_number,
                    "block_id": blk.block_id,
                    "detail": txt[:80],
                })
                skipping_digital_purpose = True
                continue

            # 1. Strip digital-only platform prompts
            if any(rx.search(txt) for rx in digital_res):
                # Only configured platform/applet cues are removed. Response-field
                # instructions are authored curriculum text and are kept verbatim.
                changes.append({
                    "rule": "digital_only_removed",
                    "page": page.page_number,
                    "block_id": blk.block_id,
                    "detail": txt[:80],
                })
                continue

            # 2. Hyphenation & title casing fixes
            orig_txt = txt
            txt = re.sub(r"\bWarm-?up\b", "Warm-Up", txt, flags=re.IGNORECASE)
            txt = re.sub(r"\bCool-?down\b", "Cool-Down", txt, flags=re.IGNORECASE)
            txt = re.sub(r"\bStudent[\s-]+Facing\s+(?:Task|Statement)\b", "Student-Facing Task", txt, flags=re.IGNORECASE)
            if re.match(r"^Lesson\s+Synthesis\s*$", txt.strip(), re.IGNORECASE):
                txt = "Lesson Synthesis (5 min)"

            if txt != orig_txt:
                changes.append({
                    "rule": "tg_text_normalization",
                    "page": page.page_number,
                    "block_id": blk.block_id,
                    "detail": f"{orig_txt[:40]} -> {txt[:40]}",
                })
                blk.text = txt

            # 3. Track per-page standards deduplication
            stds = std_regex.findall(txt)
            if stds:
                new_stds = [s for s in stds if s not in seen_stds_on_page]
                seen_stds_on_page.update(stds)
                if len(new_stds) < len(stds) and all(s in seen_stds_on_page for s in stds):
                    # Only log if a standalone standards line was duplicated on the same page
                    if len(txt.split()) <= len(stds) + 2 and not new_stds:
                        changes.append({
                            "rule": "duplicate_standard_removed",
                            "page": page.page_number,
                            "block_id": blk.block_id,
                            "detail": ", ".join(stds),
                        })
                        continue

            kept_blocks.append(blk)
        page.blocks = kept_blocks

    # 4. Sort standards ASC per block/lesson and ensure Standards/Vocabulary are present
    for page in normalized.pages:
        for blk in page.blocks:
            txt = blk.text or ""
            if re.match(r"^(?:Standards|TEKS)\s*:", txt, re.IGNORECASE):
                stds = sorted(set(std_regex.findall(txt)))
                if stds:
                    prefix = txt.split(":", 1)[0].strip()
                    new_txt = f"{prefix}: {', '.join(stds)}"
                    if new_txt != txt:
                        blk.text = new_txt
                        changes.append({
                            "rule": "standards_sorted_asc",
                            "page": page.page_number,
                            "block_id": blk.block_id,
                            "detail": ", ".join(stds),
                        })

    return normalized, changes


def discover_template_tg_roles(
    styles_xml_bytes: bytes,
    graphic_xml_bytes: Optional[bytes] = None,
) -> dict[str, Optional[str]]:
    """
    Inspect a template's Resources/Styles.xml and Resources/Graphic.xml to dynamically
    resolve role-specific style IDs without hardcoding template names.
    """
    magenta_colors: set[str] = {"Color/Magenta", "Color/C=0 M=100 Y=0 K=0"}
    blue_colors: set[str] = {"Color/Blue", "Color/Cyan", "Color/C=100 M=0 Y=0 K=0"}
    if graphic_xml_bytes:
        try:
            g_root = ET.fromstring(graphic_xml_bytes)
            for col in g_root.iter("Color"):
                cid = col.get("Self", "")
                cname = (col.get("Name") or "").lower()
                cval = (col.get("ColorValue") or "").strip()
                if "magenta" in cname or cval == "0 100 0 0":
                    magenta_colors.add(cid)
                if "blue" in cname or "cyan" in cname or cval == "100 0 0 0":
                    blue_colors.add(cid)
        except ET.ParseError:
            pass

    result: dict[str, Optional[str]] = {
        "magenta_answer_style": None,
        "answer_annotation_blue_style": None,
        "ask_say_char_style": None,
        "task_box_table_style": None,
        "task_box_object_style": None,
    }
    try:
        s_root = ET.fromstring(styles_xml_bytes)
    except ET.ParseError:
        return result

    # 1. Prefer the client-required blue Anno paragraph style. Preserve the
    # legacy magenta result separately so older profiles can still resolve it.
    blue_answer_candidates: list[tuple[int, str]] = []
    para_candidates: list[tuple[int, str]] = []
    for ps in s_root.iter("ParagraphStyle"):
        sid = ps.get("Self", "")
        name = (ps.get("Name") or "").lower()
        fc = ps.get("FillColor", "")
        if "$ID/" in sid:
            continue
        if fc in blue_colors:
            if any(token in name for token in ("anno", "answer", "note", "ner")):
                blue_answer_candidates.append((5, sid))
        score = 0
        if fc in magenta_colors:
            score += 3
        if "ner_text" in name or "answer" in name:
            score += 2
        elif "ner" in name or "note" in name:
            score += 1
        if score >= 2:
            para_candidates.append((score, sid))
    if para_candidates:
        para_candidates.sort(key=lambda x: -x[0])
        result["magenta_answer_style"] = para_candidates[0][1]
    if blue_answer_candidates:
        blue_answer_candidates.sort(key=lambda x: -x[0])
        result["answer_annotation_blue_style"] = blue_answer_candidates[0][1]

    # 2. Blue ASK/SAY character style
    char_candidates: list[tuple[int, str]] = []
    for cs in s_root.iter("CharacterStyle"):
        sid = cs.get("Self", "")
        name = (cs.get("Name") or "").lower()
        fc = cs.get("FillColor", "")
        if "$ID/" in sid:
            continue
        score = 0
        if "ask" in name or "say" in name:
            score += 3
        if fc in blue_colors or "blue" in name:
            score += 2
        if score >= 2:
            char_candidates.append((score, sid))
    if char_candidates:
        char_candidates.sort(key=lambda x: -x[0])
        result["ask_say_char_style"] = char_candidates[0][1]

    # 3. Student-Facing Task table style / object style
    for ts in s_root.iter("TableStyle"):
        sid = ts.get("Self", "")
        name = (ts.get("Name") or "").lower()
        if "student facing task" in name or "student-facing task" in name:
            result["task_box_table_style"] = sid
            break
    if not result["task_box_table_style"]:
        for ts in s_root.iter("TableStyle"):
            sid = ts.get("Self", "")
            if sid and "$ID/[No table style]" not in sid:
                result["task_box_table_style"] = sid
                break

    for os_el in s_root.iter("ObjectStyle"):
        sid = os_el.get("Self", "")
        name = (os_el.get("Name") or "").lower()
        if "student facing task" in name or "student-facing task" in name:
            result["task_box_object_style"] = sid
            break

    return result
