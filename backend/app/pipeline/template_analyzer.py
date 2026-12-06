import hashlib
import re
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Optional

from app.pipeline.ir import (
    BBox,
    CharacterStyleSpec,
    ColorSwatchSpec,
    MarginSpec,
    MasterElementSpec,
    MasterSpreadSpec,
    ObjectStyleSpec,
    ParagraphStyleSpec,
    TableStyleSpec,
    TemplateSpec,
)


def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _safe_float(val: Optional[str], default: float) -> float:
    if val is None:
        return default
    try:
        return float(val)
    except ValueError:
        return default


def _infer_style_role(name: str, point_size: float) -> Optional[str]:
    low = name.lower()
    # Kiddom TX Teacher Edition roles are template-specific and intentionally
    # recognized by their exact family names.
    if low == "kiddom_lesson title".lower():
        return "title"
    if low == "kiddom_activity title".lower():
        return "heading_2"
    if low == "kiddom_header":
        return "heading_1"
    if low == "kiddom_header_2nd":
        return "heading_2"
    if low == "kiddom_minutes":
        return "caption"
    if low == "student_head":
        return "heading_3"
    if low.startswith("kiddom_") and any(token in low for token in ("_bl", "_nl", "_ul")):
        return "list_item"
    if low.startswith("kiddom_") and any(token in low for token in ("bodytext", "text indent", "ner_text", "txtanno")):
        return "paragraph"
    if "title" in low and "sub" not in low:
        return "title"
    if any(k in low for k in ("heading 1", "h1", "chapter", "section head")):
        return "heading_1"
    if any(k in low for k in ("heading 2", "h2", "subhead", "subtitle")):
        return "heading_2"
    if any(k in low for k in ("heading 3", "h3", "minor head")):
        return "heading_3"
    if "caption" in low or "figure" in low:
        return "caption"
    if "footnote" in low or "endnote" in low:
        return "footnote"
    if "bullet" in low or "list" in low or "numbered" in low:
        return "list_item"
    if "equation" in low or "formula" in low:
        return "equation"
    if any(k in low for k in ("body", "normal", "basic paragraph", "paragraph", "text")):
        return "paragraph"
    if point_size >= 20:
        return "title"
    if point_size >= 15:
        return "heading_1"
    if point_size >= 12.5:
        return "heading_2"
    return None


def _parse_idml_xml(zf: zipfile.ZipFile, inner_path: str) -> Optional[ET.Element]:
    try:
        data = zf.read(inner_path)
        return ET.fromstring(data)
    except (KeyError, ET.ParseError):
        return None


def _analyze_idml(template_path: Path) -> TemplateSpec:
    warnings: list[str] = []
    page_w = 612.0
    page_h = 792.0
    margins = MarginSpec()
    paragraph_styles: list[ParagraphStyleSpec] = []
    character_styles: list[CharacterStyleSpec] = []
    object_styles: list[ObjectStyleSpec] = []
    table_styles: list[TableStyleSpec] = []
    fonts: list[str] = []
    colors: list[ColorSwatchSpec] = []
    master_spreads: list[MasterSpreadSpec] = []
    sample_snippets: list[dict[str, str]] = []

    file_hashes: dict[str, str] = {}
    resources_manifest: dict[str, dict[str, Any]] = {}
    style_counts = {"paragraph": 0, "character": 0, "table": 0, "cell": 0, "object": 0}

    with zipfile.ZipFile(template_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            raw_entry = zf.read(info.filename)
            digest = hashlib.sha256(raw_entry).hexdigest()
            file_hashes[info.filename] = digest
            if info.filename.startswith("Resources/"):
                resources_manifest[info.filename] = {"size": info.file_size, "sha256": digest}
        names = set(zf.namelist())

        # Preferences (page dimensions & margins)
        prefs_root = _parse_idml_xml(zf, "Resources/Preferences.xml")
        if prefs_root is not None:
            for elem in prefs_root.iter():
                tag = _strip_ns(elem.tag)
                if tag == "DocumentPreference":
                    page_w = _safe_float(elem.attrib.get("PageWidth"), page_w)
                    page_h = _safe_float(elem.attrib.get("PageHeight"), page_h)
                elif tag == "MarginPreference":
                    margins = MarginSpec(
                        top=_safe_float(elem.attrib.get("Top"), margins.top),
                        bottom=_safe_float(elem.attrib.get("Bottom"), margins.bottom),
                        left=_safe_float(elem.attrib.get("Left"), margins.left),
                        right=_safe_float(elem.attrib.get("Right"), margins.right),
                        column_count=int(_safe_float(elem.attrib.get("ColumnCount"), 1)),
                        column_gutter=_safe_float(elem.attrib.get("ColumnGutter"), 12.0),
                    )

        # Fonts
        fonts_root = _parse_idml_xml(zf, "Resources/Fonts.xml")
        if fonts_root is not None:
            for elem in fonts_root.iter():
                if _strip_ns(elem.tag) == "FontFamily":
                    fname = elem.attrib.get("Name")
                    if fname and fname not in fonts:
                        fonts.append(fname)

        # Colors
        graphic_root = _parse_idml_xml(zf, "Resources/Graphic.xml")
        if graphic_root is not None:
            for elem in graphic_root.iter():
                if _strip_ns(elem.tag) == "Color":
                    self_id = elem.attrib.get("Self", "")
                    cname = elem.attrib.get("Name", self_id)
                    space = elem.attrib.get("Space", "RGB")
                    raw_vals = elem.attrib.get("ColorValue", "0 0 0").split()
                    vals = [_safe_float(v, 0.0) for v in raw_vals]
                    colors.append(ColorSwatchSpec(self_id=self_id, name=cname, space=space, values=vals))

        # Styles
        styles_root = _parse_idml_xml(zf, "Resources/Styles.xml")
        if styles_root is not None:
            for elem in styles_root.iter():
                tag = _strip_ns(elem.tag)
                if tag == "ParagraphStyle":
                    style_counts["paragraph"] += 1
                elif tag == "CharacterStyle":
                    style_counts["character"] += 1
                elif tag == "TableStyle":
                    style_counts["table"] += 1
                elif tag == "CellStyle":
                    style_counts["cell"] += 1
                elif tag == "ObjectStyle":
                    style_counts["object"] += 1
            for elem in styles_root.iter():
                tag = _strip_ns(elem.tag)
                if tag == "ParagraphStyle":
                    self_id = elem.attrib.get("Self", "")
                    sname = elem.attrib.get("Name", self_id)
                    if sname.startswith("$ID/[No paragraph style]"):
                        continue
                    pt_size = _safe_float(elem.attrib.get("PointSize"), 11.0)
                    font_family = "Times New Roman"
                    font_style = elem.attrib.get("FontStyle", "Regular")
                    based_on = None
                    leading = None
                    for child in elem:
                        if _strip_ns(child.tag) == "Properties":
                            for prop in child:
                                ptag = _strip_ns(prop.tag)
                                if ptag == "AppliedFont" and prop.text:
                                    font_family = prop.text.strip()
                                elif ptag == "BasedOn" and prop.text:
                                    based_on = prop.text.strip()
                                elif ptag == "Leading" and prop.text and prop.attrib.get("type") != "enumeration":
                                    leading = _safe_float(prop.text, pt_size * 1.2)
                    paragraph_styles.append(
                        ParagraphStyleSpec(
                            self_id=self_id,
                            name=sname,
                            font_family=font_family,
                            font_style=font_style,
                            point_size=pt_size,
                            leading=leading,
                            space_before=_safe_float(elem.attrib.get("SpaceBefore"), 0.0),
                            space_after=_safe_float(elem.attrib.get("SpaceAfter"), 6.0),
                            left_indent=_safe_float(elem.attrib.get("LeftIndent"), 0.0),
                            first_line_indent=_safe_float(elem.attrib.get("FirstLineIndent"), 0.0),
                            justification=elem.attrib.get("Justification", "LeftAlign"),
                            fill_color=elem.attrib.get("FillColor", "Color/Black"),
                            based_on=based_on,
                            inferred_role=_infer_style_role(sname, pt_size),
                        )
                    )
                elif tag == "CharacterStyle":
                    self_id = elem.attrib.get("Self", "")
                    sname = elem.attrib.get("Name", self_id)
                    if sname.startswith("$ID/[No character style]"):
                        continue
                    character_styles.append(
                        CharacterStyleSpec(
                            self_id=self_id,
                            name=sname,
                            font_style=elem.attrib.get("FontStyle"),
                            point_size=_safe_float(elem.attrib.get("PointSize"), 0.0) or None,
                            fill_color=elem.attrib.get("FillColor"),
                        )
                    )
                elif tag == "ObjectStyle":
                    self_id = elem.attrib.get("Self", "")
                    sname = elem.attrib.get("Name", self_id)
                    object_styles.append(
                        ObjectStyleSpec(
                            self_id=self_id,
                            name=sname,
                            stroke_color=elem.attrib.get("StrokeColor"),
                            stroke_weight=_safe_float(elem.attrib.get("StrokeWeight"), 0.0),
                            fill_color=elem.attrib.get("FillColor"),
                        )
                    )
                elif tag == "TableStyle":
                    self_id = elem.attrib.get("Self", "")
                    sname = elem.attrib.get("Name", self_id)
                    table_styles.append(
                        TableStyleSpec(
                            self_id=self_id,
                            name=sname,
                            header_cell_style=elem.attrib.get("HeaderRegionCellStyle"),
                            body_cell_style=elem.attrib.get("BodyRegionCellStyle"),
                        )
                    )

        # Master spreads (parent pages)
        for mpath in sorted(n for n in names if n.startswith("MasterSpreads/") and n.endswith(".xml")):
            mroot = _parse_idml_xml(zf, mpath)
            if mroot is None:
                continue
            for ms in mroot.iter():
                if _strip_ns(ms.tag) == "MasterSpread":
                    ms_id = ms.attrib.get("Self", mpath)
                    ms_name = ms.attrib.get("Name", "A-Master")
                    elements: list[MasterElementSpec] = []
                    for tf in ms.iter():
                        if _strip_ns(tf.tag) == "TextFrame":
                            gb = tf.attrib.get("GeometricBounds", "0 0 36 200").split()
                            if len(gb) == 4:
                                y0, x0, y1, x1 = [_safe_float(v, 0.0) for v in gb]
                            else:
                                y0, x0, y1, x1 = 0.0, 0.0, 36.0, 200.0
                            elements.append(
                                MasterElementSpec(
                                    kind="text",
                                    bbox=BBox(x0=x0, y0=y0, x1=x1, y1=y1),
                                )
                            )
                    master_spreads.append(MasterSpreadSpec(self_id=ms_id, name=ms_name, elements=elements))

        # Extract Story content-to-style pairs so matching PDF content inherits exact template style & font
        seen_snip: set[str] = set()
        for spath in sorted(n for n in names if n.startswith("Stories/") and n.endswith(".xml")):
            sroot = _parse_idml_xml(zf, spath)
            if sroot is None:
                continue
            for psr in sroot.iter():
                if _strip_ns(psr.tag) != "ParagraphStyleRange":
                    continue
                applied_ps = psr.attrib.get("AppliedParagraphStyle", "")
                if not applied_ps or "[No paragraph style]" in applied_ps:
                    continue
                txt_parts = [
                    el.text for el in psr.iter()
                    if _strip_ns(el.tag) == "Content" and el.text
                ]
                txt = " ".join(" ".join(txt_parts).split()).strip()
                if 4 <= len(txt) <= 140 and txt.lower() not in seen_snip:
                    seen_snip.add(txt.lower())
                    ps_name = applied_ps.split("/", 1)[-1]
                    sample_snippets.append({
                        "text": txt,
                        "role": _infer_style_role(ps_name, 11.0) or "paragraph",
                        "style_id": applied_ps,
                        "style_name": ps_name,
                    })
                    if len(sample_snippets) >= 120:
                        break
            if len(sample_snippets) >= 120:
                break

    if not paragraph_styles:
        warnings.append("No custom paragraph styles found in IDML; using default fallback styles.")

    return TemplateSpec(
        source_filename=template_path.name,
        source_format="idml",
        extraction_method="idml_xml",
        page_width_pt=page_w,
        page_height_pt=page_h,
        margins=margins,
        paragraph_styles=paragraph_styles,
        character_styles=character_styles,
        object_styles=object_styles,
        table_styles=table_styles,
        fonts=fonts,
        colors=colors,
        master_spreads=master_spreads,
        sample_snippets=sample_snippets,
        raw_idml_path=str(template_path),
        metadata={
            "file_hashes": file_hashes,
            "resources_manifest": resources_manifest,
            "style_counts": style_counts,
        },
        warnings=warnings,
    )


def _extract_binary_strings(data: bytes) -> tuple[list[str], list[str]]:
    """Extract ASCII and UTF-16LE candidate strings from an INDD/INDT binary stream."""
    ascii_hits = re.findall(rb"[A-Za-z][A-Za-z0-9 _\-/\.]{2,64}", data)
    utf16_hits = re.findall(rb"(?:[A-Za-z0-9 _\-/\.]\x00){3,64}", data)
    ascii_strs = [b.decode("ascii", errors="ignore").strip() for b in ascii_hits]
    utf16_strs = [b.decode("utf-16le", errors="ignore").strip() for b in utf16_hits]
    return ascii_strs, utf16_strs


def _analyze_binary_indesign(template_path: Path, ext: str) -> TemplateSpec:
    """Inspect binary .indt / .indd container structure without requiring InDesign."""
    data = template_path.read_bytes()
    warnings: list[str] = []

    # Check if the file is actually a ZIP-packaged IDML or contains embedded XML
    if data[:4] == b"PK\x03\x04":
        spec = _analyze_idml(template_path)
        spec.source_format = ext
        return spec

    # 1. Parse embedded InDesign XMP packet (fonts, swatches, page dimensions)
    page_w, page_h = 612.0, 792.0
    fonts: list[str] = []
    colors: list[ColorSwatchSpec] = []

    xmps = re.findall(rb"<x:xmpmeta.*?</x:xmpmeta>", data, re.S)
    indesign_xmp = ""
    for pkt in reversed(xmps):
        decoded = pkt.decode("utf-8", "ignore")
        if "application/x-indesign" in decoded or "xmpTPg:Fonts" in decoded:
            indesign_xmp = decoded
            break
    if not indesign_xmp and xmps:
        indesign_xmp = xmps[-1].decode("utf-8", "ignore")

    if indesign_xmp:
        dim_match = re.search(r"<stDim:w>([0-9.]+)</stDim:w>\s*<stDim:h>([0-9.]+)</stDim:h>", indesign_xmp)
        if dim_match:
            page_w = _safe_float(dim_match.group(1), 612.0)
            page_h = _safe_float(dim_match.group(2), 792.0)

        for fm in re.finditer(r"<stFnt:fontFamily>(.*?)</stFnt:fontFamily>", indesign_xmp):
            fam = fm.group(1).strip()
            if fam and fam not in fonts:
                fonts.append(fam)

        seen_swatches: set[str] = set()
        for sm in re.finditer(r"<xmpG:swatchName>(.*?)</xmpG:swatchName>(.*?)</rdf:li>", indesign_xmp, re.S):
            sname = sm.group(1).strip()
            if not sname or sname in seen_swatches or sname.startswith("Grid_"):
                continue
            seen_swatches.add(sname)
            sbody = sm.group(2)
            rgb = re.search(r"<xmpG:red>(\d+)</xmpG:red>.*?<xmpG:green>(\d+)</xmpG:green>.*?<xmpG:blue>(\d+)</xmpG:blue>", sbody, re.S)
            cmyk = re.search(r"<xmpG:cyan>([\d.]+)</xmpG:cyan>.*?<xmpG:magenta>([\d.]+)</xmpG:magenta>.*?<xmpG:yellow>([\d.]+)</xmpG:yellow>.*?<xmpG:black>([\d.]+)</xmpG:black>", sbody, re.S)
            if rgb:
                colors.append(ColorSwatchSpec(self_id=f"Color/{sname}", name=sname, space="RGB", values=[float(rgb.group(1)), float(rgb.group(2)), float(rgb.group(3))]))
            elif cmyk:
                colors.append(ColorSwatchSpec(self_id=f"Color/{sname}", name=sname, space="CMYK", values=[float(cmyk.group(1)), float(cmyk.group(2)), float(cmyk.group(3)), float(cmyk.group(4))]))

    if not fonts:
        ascii_strs, utf16_strs = _extract_binary_strings(data)
        known_font_hints = ("Minion", "Myriad", "Times", "Helvetica", "Arial", "Open Sans", "ITC Avant Garde", "Proxima Nova", "Georgia")
        for s in list(dict.fromkeys(utf16_strs + ascii_strs)):
            if any(h.lower() in s.lower() for h in known_font_hints) and "Version" not in s and len(s) < 48:
                if s not in fonts:
                    fonts.append(s)
    if not fonts:
        fonts = ["Minion Pro", "Myriad Pro"]
    if not colors:
        colors = [ColorSwatchSpec(self_id="Color/Black", name="Black", space="RGB", values=[0, 0, 0])]

    # 2. Extract InDesign @-prefixed length-prefixed style names and template content snippets
    at_strs = re.findall(rb"([\x03-\x7f])@([A-Za-z0-9][A-Za-z0-9 _\-\.\:\[\]/\(\)&,\'\?\!\r]{2,120})", data)
    style_keywords = ("title", "heading", "head", "body", "normal", "caption", "footnote", "bullet", "list", "running header")
    ignore_tokens = (
        "indesignplugin", "version ", "http", "adobe ", "portable ", "microsoft",
        "imported list style", "minion pro", "myriad pro", "cond ", "subhead", "display",
        ".pln", ".rpln", "nsmutable", "canon ", "brother ", "epson ", "hp ",
    )

    p_styles: list[ParagraphStyleSpec] = []
    table_styles: list[TableStyleSpec] = []
    sample_snippets: list[dict[str, str]] = []
    seen_styles: set[str] = set()
    seen_snippets: set[str] = set()

    primary_font = next((f for f in fonts if "Open Sans" in f or "Minion" in f or "Proxima" in f), fonts[0])
    heading_font = next((f for f in fonts if "Avant Garde" in f or "Proxima" in f or "Myriad" in f), primary_font)

    for ln_b, raw in at_strs:
        s = raw[: ln_b[0]].decode("latin-1", "ignore").replace("\r", " ").strip()
        low = s.lower()
        if not s or any(ig in low for ig in ignore_tokens):
            continue

        if "table" in low and low not in ("table", "tables") and "[" not in s and "]" not in s and len(s.split()) <= 5 and len(s) < 32 and s not in {ts.name for ts in table_styles}:
            table_styles.append(TableStyleSpec(self_id=f"TableStyle/{s}", name=s))

        if any(k in low for k in style_keywords) and 3 <= len(s) <= 44 and len(s.split()) <= 5 and "[" not in s and "]" not in s:
            clean_name = s.rstrip(":").strip()
            if clean_name.lower() in seen_styles:
                continue
            seen_styles.add(clean_name.lower())
            role = _infer_style_role(clean_name, 11.0)
            if "head" in clean_name.lower() and role is None:
                role = "heading_1" if "lesson" in clean_name.lower() or "activity" in clean_name.lower() else "heading_2"

            # Infer point size from style name (e.g., "Body Text-10pt") or role
            pt_match = re.search(r"(\d+(?:\.\d+)?)\s*pt", clean_name, re.I)
            if pt_match:
                pt = float(pt_match.group(1))
            else:
                pt = {"title": 18.0, "heading_1": 16.0, "heading_2": 14.0, "heading_3": 12.0, "caption": 9.5, "footnote": 8.5, "paragraph": 10.0}.get(role or "", 10.5)

            use_font = heading_font if role in ("title", "heading_1", "heading_2", "heading_3") else primary_font
            font_style = "Bold" if role in ("title", "heading_1", "heading_2", "heading_3") else "Regular"
            p_styles.append(
                ParagraphStyleSpec(
                    self_id=f"ParagraphStyle/{clean_name}",
                    name=clean_name,
                    font_family=use_font,
                    font_style=font_style,
                    point_size=pt,
                    inferred_role=role,
                )
            )
        elif 8 <= len(s) <= 100 and any(ch.isalpha() for ch in s) and " " in s:
            # Candidate template text snippet for content-similarity matching
            if low not in seen_snippets and not low.endswith(".otf") and not low.endswith(".ttf"):
                seen_snippets.add(low)
                inferred = "heading_1" if (re.match(r"^\d+\.\d+[:\s]", s) or "lesson " in low or "warm-up" in low or "part " in low) else "paragraph"
                sample_snippets.append({"text": s, "role": inferred})
                if len(sample_snippets) >= 60:
                    pass

    if not p_styles:
        p_styles = [
            ParagraphStyleSpec(self_id="ParagraphStyle/Title", name="Title", font_family=heading_font, font_style="Bold", point_size=18.0, inferred_role="title"),
            ParagraphStyleSpec(self_id="ParagraphStyle/Heading 1", name="Heading 1", font_family=heading_font, font_style="Bold", point_size=14.0, inferred_role="heading_1"),
            ParagraphStyleSpec(self_id="ParagraphStyle/Heading 2", name="Heading 2", font_family=heading_font, font_style="Bold", point_size=12.0, inferred_role="heading_2"),
            ParagraphStyleSpec(self_id="ParagraphStyle/Body", name="Body", font_family=primary_font, font_style="Regular", point_size=10.5, inferred_role="paragraph"),
            ParagraphStyleSpec(self_id="ParagraphStyle/Caption", name="Caption", font_family=primary_font, font_style="Italic", point_size=9.5, inferred_role="caption"),
        ]
        warnings.append("Binary template did not expose readable style names; synthesized standard template style hierarchy.")
    else:
        warnings.append("Template analyzed via binary container inspection; exact numeric indents/margins use defaults unless Adobe InDesign is available.")

    if not table_styles:
        table_styles = [TableStyleSpec(self_id="TableStyle/Basic Table", name="Basic Table")]

    return TemplateSpec(
        source_filename=template_path.name,
        source_format=ext,
        extraction_method="binary_container",
        page_width_pt=page_w,
        page_height_pt=page_h,
        margins=MarginSpec(top=48.0, bottom=48.0, left=54.0, right=54.0),
        paragraph_styles=p_styles,
        character_styles=[
            CharacterStyleSpec(self_id="CharacterStyle/Bold", name="Bold", font_style="Bold"),
            CharacterStyleSpec(self_id="CharacterStyle/Italic", name="Italic", font_style="Italic"),
        ],
        table_styles=table_styles,
        fonts=fonts,
        colors=colors,
        master_spreads=[MasterSpreadSpec(self_id="MasterSpread/A-Master", name="A-Master")],
        sample_snippets=sample_snippets[:60],
        warnings=warnings,
    )


def analyze_template(template_path: Path, indesign_inspector=None) -> TemplateSpec:
    ext = template_path.suffix.lower().lstrip(".")
    if ext == "idml":
        return _analyze_idml(template_path)

    if ext in ("indt", "indd"):
        if indesign_inspector is not None:
            native_spec = indesign_inspector(template_path)
            if native_spec is not None:
                return native_spec
        return _analyze_binary_indesign(template_path, ext)

    raise ValueError(f"Unsupported template format: .{ext}. Expected .idml, .indt, or .indd")
