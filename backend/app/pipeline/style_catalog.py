import json
import zipfile
from pathlib import Path
from typing import Any

import yaml
from lxml import etree

from app.pipeline.ir import TemplateSpec


CONFIGS_DIR = Path(__file__).resolve().parent / "configs"


def load_mode_config(mode: str) -> dict[str, Any]:
    cfg_file = CONFIGS_DIR / ("tg.yaml" if mode == "tg" else "se.yaml")
    if cfg_file.exists():
        return yaml.safe_load(cfg_file.read_text(encoding="utf-8")) or {}
    return {
        "mode": mode,
        "exact_size_tolerance_pt": 0.5,
        "review_threshold": 0.45,
        "weights": {
            "size": 0.30,
            "weight_italic": 0.25,
            "font_family": 0.15,
            "color": 0.10,
            "role_position": 0.10,
            "context": 0.10,
        },
    }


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
    if "body" in low or "normal" in low:
        rules.append("after_heading")
    return rules


def build_style_catalog(template: TemplateSpec) -> dict[str, dict[str, Any]]:
    """Build a closed style catalog from the template (via IDML lxml or extracted TemplateSpec)."""
    catalog: dict[str, dict[str, Any]] = {}

    if template.raw_idml_path and Path(template.raw_idml_path).exists() and zipfile.is_zipfile(template.raw_idml_path):
        with zipfile.ZipFile(template.raw_idml_path, "r") as zf:
            swatches: dict[str, str] = {}
            if "Resources/Graphic.xml" in zf.namelist():
                g_root = etree.fromstring(zf.read("Resources/Graphic.xml"))
                for col in g_root.xpath(".//*[local-name()='Color']"):
                    sid = col.get("Self", "")
                    cname = col.get("Name", sid)
                    if sid:
                        swatches[sid] = cname

            if "Resources/Styles.xml" in zf.namelist():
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
                    spec_match = next((s for s in template.paragraph_styles if s.self_id == sid or s.name == name), None)
                    role = spec_match.inferred_role if spec_match else None

                    catalog[name] = {
                        "kind": "para",
                        "self_id": sid,
                        "font": font_fam,
                        "weight": weight,
                        "italic": italic,
                        "size": float(ps.get("PointSize", 11.0)),
                        "color": swatches.get(fill_ref, fill_ref),
                        "fill_color_ref": fill_ref,
                        "align": ps.get("Justification", "LeftAlign"),
                        "space_before": float(ps.get("SpaceBefore", 0.0)),
                        "space_after": float(ps.get("SpaceAfter", 6.0)),
                        "left_indent": float(ps.get("LeftIndent", 0.0)),
                        "list_type": ps.get("BulletsAndNumberingListType", "NoList"),
                        "first_indent": float(ps.get("FirstLineIndent", 0.0)),
                        "based_on": based_on,
                        "inferred_role": role,
                        "usage_rules": _infer_usage_rules(name, role),
                    }

                for cs in s_root.xpath(".//*[local-name()='CharacterStyle']"):
                    sid = cs.get("Self", "")
                    name = cs.get("Name", sid)
                    if not name or "[No character style]" in name:
                        continue
                    fstyle = cs.get("FontStyle", "")
                    catalog[name] = {
                        "kind": "char",
                        "self_id": sid,
                        "weight": "Bold" if "bold" in fstyle.lower() else "Regular",
                        "italic": "italic" in fstyle.lower(),
                        "size": float(cs.get("PointSize")) if cs.get("PointSize") else None,
                        "color": swatches.get(cs.get("FillColor", ""), cs.get("FillColor")),
                    }

                for os_el in s_root.xpath(".//*[local-name()='ObjectStyle']"):
                    sid = os_el.get("Self", "")
                    name = os_el.get("Name", sid)
                    if not name or "[None]" in name:
                        continue
                    catalog[name] = {
                        "kind": "object",
                        "self_id": sid,
                        "stroke": float(os_el.get("StrokeWeight", 0.0)),
                        "stroke_color": swatches.get(os_el.get("StrokeColor", ""), os_el.get("StrokeColor")),
                        "fill_color": swatches.get(os_el.get("FillColor", ""), os_el.get("FillColor")),
                    }

                for ts in s_root.xpath(".//*[local-name()='TableStyle']"):
                    sid = ts.get("Self", "")
                    name = ts.get("Name", sid)
                    if not name or "[No table style]" in name:
                        continue
                    catalog[name] = {
                        "kind": "table",
                        "self_id": sid,
                        "header_cell_style": ts.get("HeaderRegionCellStyle"),
                        "body_cell_style": ts.get("BodyRegionCellStyle"),
                    }

                for cell_el in s_root.xpath(".//*[local-name()='CellStyle']"):
                    sid = cell_el.get("Self", "")
                    name = cell_el.get("Name", sid)
                    if not name or "[None]" in name:
                        continue
                    catalog[name] = {"kind": "cell", "self_id": sid}

    # Supplement from TemplateSpec for binary .indd/.indt or ExtendScript templates
    for st in template.paragraph_styles:
        if st.name not in catalog:
            catalog[st.name] = {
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
                "usage_rules": _infer_usage_rules(st.name, st.inferred_role),
            }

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

    return catalog


def save_style_catalog(catalog: dict[str, dict[str, Any]], output_dir: Path, mode: str) -> Path:
    fname = "catalog_TG.json" if mode == "tg" else "catalog_SE.json"
    out_path = output_dir / fname
    out_path.write_text(json.dumps(catalog, indent=2), encoding="utf-8")
    return out_path
