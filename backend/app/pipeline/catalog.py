import json
import re
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Any

import yaml
from lxml import etree

from app.pipeline.ir import TemplateSpec
from app.pipeline.list_utils import has_explicit_bullet_marker, numbered_list_marker


CONFIGS_DIR = Path(__file__).resolve().parent / "configs"


def load_global_config() -> dict[str, Any]:
    g_file = CONFIGS_DIR / "global_config.json"
    if g_file.exists():
        return json.loads(g_file.read_text(encoding="utf-8"))
    return {}


def load_tg_config() -> dict[str, Any]:
    tg_file = CONFIGS_DIR / "global_tg_config.json"
    if tg_file.exists():
        return json.loads(tg_file.read_text(encoding="utf-8"))
    return {}


def load_validation_tg_config() -> dict[str, Any]:
    v_file = CONFIGS_DIR / "validation_tg.json"
    if v_file.exists():
        return json.loads(v_file.read_text(encoding="utf-8"))
    return {}


def load_style_map(mode: str) -> dict[str, Any]:
    s_file = CONFIGS_DIR / ("style_map_tg.json" if mode.lower() == "tg" else "style_map_se.json")
    if s_file.exists():
        return json.loads(s_file.read_text(encoding="utf-8"))
    return {}


def load_mode_config(mode: str) -> dict[str, Any]:
    cfg_file = CONFIGS_DIR / ("tg.yaml" if mode.lower() == "tg" else "se.yaml")
    if cfg_file.exists():
        return yaml.safe_load(cfg_file.read_text(encoding="utf-8")) or {}
    return {}


def load_fonts_config() -> dict[str, str]:
    f_file = CONFIGS_DIR / "fonts.yaml"
    if f_file.exists():
        data = yaml.safe_load(f_file.read_text(encoding="utf-8")) or {}
        return data.get("font_aliases", {})
    return {}


def _infer_usage_rules(style_name: str, role: str | None) -> list[str]:
    low = style_name.lower()
    rules: list[str] = []
    if role in ("title", "heading_1") or "unit" in low or "lesson" in low or "h1" in low:
        rules.append("follows_page_break")
    if "subhead" in low or "h2" in low or "h3" in low or "activity" in low:
        rules.append("after_heading")
    if "answer" in low:
        rules.append("after_question")
    if "caption" in low:
        rules.append("after_image_or_table")
    if "body" in low:
        rules.append("after_heading")
    return rules


def build_template_catalog(template: TemplateSpec) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """
    R-T1..R-T4: Build closed style catalog, detect duplicate/conflicting styles, and fingerprint template page layouts.
    Returns (catalog, duplicate_conflicts, page_layouts).
    """
    catalog: dict[str, dict[str, Any]] = {}
    seen_defs: dict[str, list[dict[str, Any]]] = defaultdict(list)
    page_layouts: list[dict[str, Any]] = []

    if template.raw_idml_path and Path(template.raw_idml_path).exists() and zipfile.is_zipfile(template.raw_idml_path):
        with zipfile.ZipFile(template.raw_idml_path, "r") as zf:
            names = set(zf.namelist())
            swatches: dict[str, str] = {}
            if "Resources/Graphic.xml" in names:
                g_root = etree.fromstring(zf.read("Resources/Graphic.xml"))
                for col in g_root.xpath(".//*[local-name()='Color']"):
                    sid = col.get("Self", "")
                    if sid:
                        swatches[sid] = col.get("Name", sid)
                for st_el in g_root.xpath(".//*[local-name()='StrokeStyle']"):
                    sid = st_el.get("Self", "")
                    sname = st_el.get("Name", sid)
                    if sname and "[None]" not in sname:
                        catalog[f"Stroke/{sname}"] = {"kind": "stroke", "self_id": sid, "name": sname}

            if "Resources/Styles.xml" in names:
                s_root = etree.fromstring(zf.read("Resources/Styles.xml"))
                for ps in s_root.xpath(".//*[local-name()='ParagraphStyle']"):
                    sid = ps.get("Self", "")
                    name = ps.get("Name", sid)
                    if not name or "[No paragraph style]" in name:
                        continue
                    font_el = ps.xpath("./*[local-name()='Properties']/*[local-name()='AppliedFont']")
                    font_fam = (font_el[0].text or "").strip() if font_el and font_el[0].text else "Times New Roman"
                    based_el = ps.xpath("./*[local-name()='Properties']/*[local-name()='BasedOn']")
                    based_on = (based_el[0].text or "").strip() if based_el and based_el[0].text else None
                    fstyle = ps.get("FontStyle", "Regular")
                    weight = "Bold" if "bold" in fstyle.lower() else "Regular"
                    italic = "italic" in fstyle.lower() or "oblique" in fstyle.lower()
                    fill_ref = ps.get("FillColor", "Color/Black")
                    pt_size = float(ps.get("PointSize", 11.0))
                    spec_match = next((s for s in template.paragraph_styles if s.self_id == sid or s.name == name), None)
                    role = spec_match.inferred_role if spec_match else None

                    entry = {
                        "kind": "para",
                        "self_id": sid,
                        "font": font_fam,
                        "weight": weight,
                        "italic": italic,
                        "size": pt_size,
                        "color": swatches.get(fill_ref, fill_ref),
                        "fill_color_ref": fill_ref,
                        "align": ps.get("Justification", "LeftAlign"),
                        "space_before": float(ps.get("SpaceBefore", 0.0)),
                        "space_after": float(ps.get("SpaceAfter", 6.0)),
                        "left_indent": float(ps.get("LeftIndent", 0.0)),
                        "first_indent": float(ps.get("FirstLineIndent", 0.0)),
                        "based_on": based_on,
                        "inferred_role": role,
                        "list_type": ps.get("BulletsAndNumberingListType", "NoList"),
                        "usage_rules": _infer_usage_rules(name, role),
                    }
                    seen_defs[f"para:{name}"].append(entry)
                    if name not in catalog:
                        catalog[name] = entry

                for cs in s_root.xpath(".//*[local-name()='CharacterStyle']"):
                    sid = cs.get("Self", "")
                    name = cs.get("Name", sid)
                    if not name or "[No character style]" in name:
                        continue
                    fstyle = cs.get("FontStyle", "")
                    entry = {
                        "kind": "char",
                        "self_id": sid,
                        "weight": "Bold" if "bold" in fstyle.lower() else "Regular",
                        "italic": "italic" in fstyle.lower(),
                        "size": float(cs.get("PointSize")) if cs.get("PointSize") else None,
                        "color": swatches.get(cs.get("FillColor", ""), cs.get("FillColor")),
                    }
                    seen_defs[f"char:{name}"].append(entry)
                    if name not in catalog:
                        catalog[name] = entry

                for os_el in s_root.xpath(".//*[local-name()='ObjectStyle']"):
                    sid = os_el.get("Self", "")
                    name = os_el.get("Name", sid)
                    if not name or "[None]" in name:
                        continue
                    entry = {
                        "kind": "object",
                        "self_id": sid,
                        "stroke": float(os_el.get("StrokeWeight", 0.0)),
                        "stroke_color": swatches.get(os_el.get("StrokeColor", ""), os_el.get("StrokeColor")),
                        "fill_color": swatches.get(os_el.get("FillColor", ""), os_el.get("FillColor")),
                    }
                    seen_defs[f"object:{name}"].append(entry)
                    if name not in catalog:
                        catalog[name] = entry

                for ts in s_root.xpath(".//*[local-name()='TableStyle']"):
                    sid = ts.get("Self", "")
                    name = ts.get("Name", sid)
                    if not name or "[No table style]" in name:
                        continue
                    entry = {
                        "kind": "table",
                        "self_id": sid,
                        "header_cell_style": ts.get("HeaderRegionCellStyle"),
                        "body_cell_style": ts.get("BodyRegionCellStyle"),
                    }
                    seen_defs[f"table:{name}"].append(entry)
                    if name not in catalog:
                        catalog[name] = entry

                for cell_el in s_root.xpath(".//*[local-name()='CellStyle']"):
                    sid = cell_el.get("Self", "")
                    name = cell_el.get("Name", sid)
                    if not name or "[None]" in name:
                        continue
                    entry = {"kind": "cell", "self_id": sid}
                    seen_defs[f"cell:{name}"].append(entry)
                    if name not in catalog:
                        catalog[name] = entry

            # R-T4: Fingerprint template spreads / master spreads as layouts
            for sp_path in sorted(n for n in names if (n.startswith("Spreads/") or n.startswith("MasterSpreads/")) and n.endswith(".xml")):
                sp_root = etree.fromstring(zf.read(sp_path))
                for pg in sp_root.xpath(".//*[local-name()='Page']"):
                    mp = pg.xpath("./*[local-name()='MarginPreference']")
                    cols = int(float(mp[0].get("ColumnCount", "1"))) if mp else template.margins.column_count
                    tfs = sp_root.xpath(".//*[local-name()='TextFrame']")
                    rects = sp_root.xpath(".//*[local-name()='Rectangle']")
                    page_layouts.append({
                        "layout_id": pg.get("Name", sp_path),
                        "master": pg.get("AppliedMaster", sp_path),
                        "width_pt": template.page_width_pt,
                        "height_pt": template.page_height_pt,
                        "column_count": cols,
                        "text_frame_count": len(tfs),
                        "graphic_frame_count": len(rects),
                        "block_sequence": ["heading_1", "paragraph"] if tfs else ["paragraph"],
                    })

    # Supplement from TemplateSpec (for binary .indd/.indt or ExtendScript)
    for st in template.paragraph_styles:
        if st.name not in catalog:
            entry = {
                "kind": "para",
                "self_id": st.self_id,
                "font": st.font_family,
                "weight": "Bold" if "bold" in st.font_style.lower() else "Regular",
                "italic": "italic" in st.font_style.lower(),
                "size": st.point_size,
                "color": st.fill_color,
                "fill_color_ref": st.fill_color,
                "align": st.justification,
                "space_before": st.space_before,
                "space_after": st.space_after,
                "left_indent": 0.0,
                "first_indent": 0.0,
                "based_on": st.based_on,
                "inferred_role": st.inferred_role,
                "list_type": "NoList",
                "usage_rules": _infer_usage_rules(st.name, st.inferred_role),
            }
            seen_defs[f"para:{st.name}"].append(entry)
            catalog[st.name] = entry

    for cs in template.character_styles:
        if cs.name not in catalog:
            catalog[cs.name] = {
                "kind": "char",
                "self_id": cs.self_id,
                "weight": "Bold" if cs.font_style and "bold" in cs.font_style.lower() else "Regular",
                "italic": bool(cs.font_style and "italic" in cs.font_style.lower()),
                "size": cs.point_size,
                "color": cs.fill_color,
            }

    for os_spec in template.object_styles:
        if os_spec.name not in catalog:
            catalog[os_spec.name] = {
                "kind": "object",
                "self_id": os_spec.self_id,
                "stroke": os_spec.stroke_weight,
                "stroke_color": os_spec.stroke_color,
                "fill_color": os_spec.fill_color,
            }

    for ts in template.table_styles:
        if ts.name not in catalog:
            catalog[ts.name] = {
                "kind": "table",
                "self_id": ts.self_id,
                "header_cell_style": ts.header_cell_style,
                "body_cell_style": ts.body_cell_style,
            }

    if not page_layouts:
        for ms in template.master_spreads or []:
            page_layouts.append({
                "layout_id": ms.name,
                "master": ms.self_id,
                "width_pt": template.page_width_pt,
                "height_pt": template.page_height_pt,
                "column_count": template.margins.column_count,
                "text_frame_count": max(1, len(ms.elements)),
                "graphic_frame_count": 0,
                "block_sequence": ["title", "heading_1", "paragraph", "table"],
            })
    if not page_layouts:
        page_layouts.append({
            "layout_id": "A-Master",
            "master": "ub0",
            "width_pt": template.page_width_pt,
            "height_pt": template.page_height_pt,
            "column_count": template.margins.column_count,
            "text_frame_count": 1,
            "graphic_frame_count": 0,
            "block_sequence": ["title", "heading_1", "paragraph", "table"],
        })

    # R-T3: Detect duplicate or conflicting style definitions
    duplicates: list[dict[str, Any]] = []
    for key, defs in seen_defs.items():
        if len(defs) > 1:
            sigs = {(d.get("font"), d.get("size"), d.get("weight")) for d in defs}
            if len(sigs) > 1 or len(defs) > 1:
                duplicates.append({"style_key": key, "count": len(defs), "definitions": defs})

    # Preserve every template style ID for QA even when two style kinds share one display
    # name (for example a paragraph style and character style both named "Kiddom_Minutes").
    # The human-readable catalog remains name-keyed, so collisions otherwise hide one ID.
    catalog["__meta_template_style_ids__"] = {
        "kind": "meta",
        "self_ids": sorted({
            entry["self_id"]
            for definitions in seen_defs.values()
            for entry in definitions
            if entry.get("self_id")
        }),
    }

    return catalog, duplicates, page_layouts


def save_catalog_json(catalog: dict[str, dict[str, Any]], output_dir: Path, mode: str) -> Path:
    fname = "catalog_TG.json" if mode.lower() == "tg" else "catalog_SE.json"
    out_path = output_dir / fname
    out_path.write_text(json.dumps(catalog, indent=2), encoding="utf-8")
    return out_path


def _bbox_size_from_el(el: etree._Element) -> tuple[float, float]:
    pts = [p.get("Anchor", "").split() for p in el.xpath(".//*[local-name()='PathPointType']")]
    xs = [float(p[0]) for p in pts if len(p) == 2]
    ys = [float(p[1]) for p in pts if len(p) == 2]
    if xs and ys:
        return round(max(xs) - min(xs), 2), round(max(ys) - min(ys), 2)
    return 0.0, 0.0


def _infer_sample_role(style_name: str, style_entry: dict[str, Any], sample_text: str, is_table: bool) -> str:
    if is_table:
        return "table"
    low = style_name.lower()
    txt = sample_text.strip()
    if style_entry.get("inferred_role"):
        return str(style_entry["inferred_role"])
    if "title" in low:
        return "title"
    if "lesson head" in low or "h1" in low or "heading 1" in low or "heading1" in low:
        return "heading_1"
    if "activity" in low or "h2" in low or "heading 2" in low or "heading2" in low or re.match(r"^QUESTION\s+\d+\b", txt, re.I):
        return "heading_2"
    if "head" in low or "h3" in low or "heading 3" in low or "heading3" in low or re.match(r"^PART\s+[A-Z0-9]+\b", txt, re.I):
        return "heading_3"
    if "list" in low or "bullet" in low or has_explicit_bullet_marker(txt) or numbered_list_marker(txt):
        return "list_item"
    if "caption" in low or "header" in low or "name" in low or re.match(r"^(Name|Date|Figure|Fig\.?|Table)\b", txt, re.I):
        return "caption"
    if "footnote" in low:
        return "footnote"
    if "answer" in low or re.match(r"^_{3,}$", txt):
        return "answer_space"
    if "callout" in low or "note" in low or "box" in low:
        return "callout"
    if "math" in low or "equation" in low:
        return "equation"
    return "paragraph"


def extract_template_samples(template: TemplateSpec, catalog: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Search the entire template IDML (every Spread, MasterSpread, and Story) and index
    all sample items by role, look, and exact IDML formatting attributes.
    """
    samples: list[dict[str, Any]] = []
    if not template.raw_idml_path or not Path(template.raw_idml_path).exists() or not zipfile.is_zipfile(template.raw_idml_path):
        return samples

    para_by_sid = {v["self_id"]: (k, v) for k, v in catalog.items() if v.get("kind") == "para" and v.get("self_id")}
    table_by_sid = {v["self_id"]: (k, v) for k, v in catalog.items() if v.get("kind") == "table" and v.get("self_id")}
    obj_by_sid = {v["self_id"]: (k, v) for k, v in catalog.items() if v.get("kind") == "object" and v.get("self_id")}

    with zipfile.ZipFile(template.raw_idml_path, "r") as zf:
        stories_by_id: dict[str, etree._Element] = {}
        for name in zf.namelist():
            if name.startswith("Stories/") and name.endswith(".xml"):
                try:
                    s_root = etree.fromstring(zf.read(name))
                    for st_el in s_root.xpath(".//*[local-name()='Story']"):
                        sid = st_el.get("Self")
                        if sid:
                            stories_by_id[sid] = st_el
                except etree.XMLSyntaxError:
                    continue

        spread_files = sorted(
            n for n in zf.namelist()
            if (n.startswith("Spreads/") or n.startswith("MasterSpreads/")) and n.endswith(".xml")
        )
        for sp_path in spread_files:
            is_master = sp_path.startswith("MasterSpreads/")
            try:
                sp_root = etree.fromstring(zf.read(sp_path))
            except etree.XMLSyntaxError:
                continue
            pages = sp_root.xpath(".//*[local-name()='Page']")
            page_label = pages[0].get("Name", sp_path) if pages else sp_path

            for tf in sp_root.xpath(".//*[local-name()='TextFrame']"):
                tf_self = tf.get("Self", "")
                parent_story = tf.get("ParentStory", "")
                obj_sid = tf.get("AppliedObjectStyle", "ObjectStyle/$ID/[Normal Text Frame]")
                obj_name = obj_by_sid.get(obj_sid, (obj_sid.split("/")[-1], {}))[0]
                fw, fh = _bbox_size_from_el(tf)
                tfp_els = tf.xpath("./*[local-name()='TextFramePreference']")
                tfp_attrs = dict(tfp_els[0].attrib) if tfp_els else {}
                anchored = any(anc.tag.split("}")[-1] == "CharacterStyleRange" for anc in tf.iterancestors() if isinstance(anc.tag, str))

                st_el = stories_by_id.get(parent_story)
                if st_el is None:
                    continue

                # Check if this TextFrame hosts a Table sample
                tbl_els = st_el.xpath(".//*[local-name()='Table']")
                if tbl_els:
                    tbl = tbl_els[0]
                    t_sid = tbl.get("AppliedTableStyle", "TableStyle/$ID/[Basic Table]")
                    t_name, t_entry = table_by_sid.get(t_sid, (t_sid.split("/")[-1], {}))
                    cells = tbl.xpath("./*[local-name()='Cell']")
                    header_cs = next((c.get("AppliedCellStyle") for c in cells if c.get("AppliedCellStyle") and "header" in (c.get("AppliedCellStyle") or "").lower()), t_entry.get("header_cell_style") or "CellStyle/$ID/[None]")
                    body_cs = next((c.get("AppliedCellStyle") for c in cells if c.get("AppliedCellStyle") and "body" in (c.get("AppliedCellStyle") or "").lower()), t_entry.get("body_cell_style") or "CellStyle/$ID/[None]")
                    answer_cs = next((c.get("AppliedCellStyle") for c in cells if c.get("AppliedCellStyle") and "answer" in (c.get("AppliedCellStyle") or "").lower()), body_cs)
                    first_psr = tbl.xpath(".//*[local-name()='ParagraphStyleRange']")
                    p_sid = first_psr[0].get("AppliedParagraphStyle", "") if first_psr else ""
                    p_name, p_entry = para_by_sid.get(p_sid, (p_sid.split("/")[-1], {}))
                    samples.append({
                        "sample_id": f"{sp_path}#{tf_self}",
                        "spread_path": sp_path,
                        "element_self": tf_self,
                        "story_id": parent_story,
                        "source": f"{sp_path} (page {page_label})",
                        "is_master": is_master,
                        "role": "table",
                        "applied_paragraph_style_id": p_sid,
                        "applied_paragraph_style_name": p_name,
                        "applied_table_style_id": t_sid,
                        "applied_table_style_name": t_name,
                        "applied_object_style_id": obj_sid,
                        "applied_object_style_name": obj_name,
                        "header_cell_style": header_cs,
                        "body_cell_style": body_cs,
                        "answer_cell_style": answer_cs,
                        "text_frame_preference": tfp_attrs,
                        "frame_width": fw,
                        "frame_height": fh,
                        "anchored": anchored,
                        "look": {"size": p_entry.get("size", 10.0), "bold": p_entry.get("weight") == "Bold", "italic": bool(p_entry.get("italic", False))},
                    })
                    continue

                # Index each distinct ParagraphStyleRange role inside the TextFrame's story
                for story_order, psr in enumerate(st_el.xpath(".//*[local-name()='ParagraphStyleRange']")):
                    p_sid = psr.get("AppliedParagraphStyle", "")
                    if not p_sid or "NormalParagraphStyle" in p_sid or "[No paragraph style]" in p_sid:
                        continue
                    p_name, p_entry = para_by_sid.get(p_sid, (p_sid.split("/")[-1], {}))
                    txt = "".join(c.text or "" for c in psr.xpath(".//*[local-name()='Content']")).strip()
                    role = _infer_sample_role(p_name, p_entry, txt, is_table=False)
                    csr_els = psr.xpath("./*[local-name()='CharacterStyleRange']")
                    c_sid = csr_els[0].get("AppliedCharacterStyle", "CharacterStyle/$ID/[No character style]") if csr_els else "CharacterStyle/$ID/[No character style]"
                    samples.append({
                        "sample_id": f"{sp_path}#{tf_self}",
                        "spread_path": sp_path,
                        "element_self": tf_self,
                        "story_id": parent_story,
                        "story_order": str(story_order),
                        "source": f"{sp_path} (page {page_label})",
                        "is_master": is_master,
                        "role": role,
                        "text": txt,
                        "applied_paragraph_style_id": p_sid,
                        "applied_paragraph_style_name": p_name,
                        "list_type": p_entry.get("list_type", "NoList"),
                        "applied_character_style_id": c_sid,
                        "applied_object_style_id": obj_sid,
                        "applied_object_style_name": obj_name,
                        "text_frame_preference": tfp_attrs,
                        "frame_width": fw,
                        "frame_height": fh,
                        "stroke_weight": tf.get("StrokeWeight"),
                        "stroke_color": tf.get("StrokeColor"),
                        "fill_color": tf.get("FillColor"),
                        "anchored": anchored,
                        "look": {
                            "size": float(p_entry.get("size", 11.0)),
                            "bold": p_entry.get("weight", "Regular") == "Bold",
                            "italic": bool(p_entry.get("italic", False)),
                            "font": p_entry.get("font", ""),
                            "color": p_entry.get("fill_color_ref", "Color/Black"),
                            "align": p_entry.get("align", "LeftAlign"),
                        },
                    })

            for rect in sp_root.xpath(".//*[local-name()='Rectangle']"):
                r_self = rect.get("Self", "")
                has_img = bool(rect.xpath(".//*[local-name()='Image']"))
                obj_sid = rect.get("AppliedObjectStyle", "ObjectStyle/$ID/[Normal Graphics Frame]")
                obj_name = obj_by_sid.get(obj_sid, (obj_sid.split("/")[-1], {}))[0]
                fw, fh = _bbox_size_from_el(rect)
                role = "image" if has_img else "callout"
                samples.append({
                    "sample_id": f"{sp_path}#{r_self}",
                    "spread_path": sp_path,
                    "element_self": r_self,
                    "source": f"{sp_path} (page {page_label})",
                    "is_master": is_master,
                    "role": role,
                    "applied_object_style_id": obj_sid,
                    "applied_object_style_name": obj_name,
                    "frame_width": fw,
                    "frame_height": fh,
                    "stroke_weight": rect.get("StrokeWeight"),
                    "stroke_color": rect.get("StrokeColor"),
                    "fill_color": rect.get("FillColor"),
                    "anchored": False,
                    "look": {"size": 0.0, "bold": False, "italic": False},
                })

            for gl in sp_root.xpath(".//*[local-name()='GraphicLine']"):
                g_self = gl.get("Self", "")
                obj_sid = gl.get("AppliedObjectStyle", "ObjectStyle/$ID/[Normal Graphics Frame]")
                gw, gh = _bbox_size_from_el(gl)
                samples.append({
                    "sample_id": f"{sp_path}#{g_self}",
                    "spread_path": sp_path,
                    "element_self": g_self,
                    "source": f"{sp_path} (page {page_label})",
                    "is_master": is_master,
                    "role": "answer_space" if (gh <= 3.0 and gw >= 20.0) else "rule",
                    "applied_object_style_id": obj_sid,
                    "stroke_weight": gl.get("StrokeWeight"),
                    "stroke_color": gl.get("StrokeColor"),
                    "frame_width": gw,
                    "frame_height": gh,
                    "anchored": False,
                    "look": {"size": 0.0, "bold": False, "italic": False},
                })

    return samples
