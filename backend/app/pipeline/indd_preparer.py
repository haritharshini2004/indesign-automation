import shutil
import zipfile
from pathlib import Path
from typing import Any

from lxml import etree

from app.config import settings
from app.pipeline.catalog import build_template_catalog
from app.pipeline.clean import clean_document
from app.pipeline.extract import extract_pdf
from app.pipeline.idml_builder import build_idml
from app.pipeline.indd_validator import validate_indesign_output
from app.pipeline.indesign_bridge import (
    EXTENDSCRIPT_DIR,
    _windows_indesign_do_script,
    export_indd_to_idml,
    find_indesign_executable,
)
from app.pipeline.map_styles import map_blocks_to_catalog
from app.pipeline.qa_validator import OVERRIDE_ATTRS
from app.pipeline.stream import build_unified_content_stream
from app.pipeline.template_analyzer import analyze_template


def _pick_body_style_self_id(template_path: Path) -> str:
    spec = analyze_template(template_path)
    for s in spec.paragraph_styles:
        if s.inferred_role == "paragraph" or "body" in s.name.lower():
            return s.self_id
    for s in spec.paragraph_styles:
        if "[" not in s.name and "NormalParagraphStyle" not in s.name:
            return s.self_id
    return "ParagraphStyle/$ID/NormalParagraphStyle"


def _remediate_idml(
    template_path: Path,
    output_path: Path,
    prepared_path: Path,
) -> list[str]:
    actions: list[str] = []
    body_style_id = _pick_body_style_self_id(template_path)
    is_tpl_idml = zipfile.is_zipfile(template_path)

    tpl_protected: dict[str, bytes] = {}
    if is_tpl_idml:
        with zipfile.ZipFile(template_path, "r") as tzf:
            for name in tzf.namelist():
                if (
                    name == "mimetype"
                    or name.startswith("META-INF/")
                    or name.startswith("MasterSpreads/")
                    or name in ("Resources/Styles.xml", "Resources/Fonts.xml", "Resources/Graphic.xml", "Resources/Preferences.xml")
                ):
                    tpl_protected[name] = tzf.read(name)

    overrides_removed = 0
    normal_remapped = 0
    hairlines_removed = 0
    metadata_stripped = 0

    with zipfile.ZipFile(output_path, "r") as ozf, zipfile.ZipFile(prepared_path, "w", zipfile.ZIP_DEFLATED) as pzf:
        written: set[str] = set()
        if "mimetype" in tpl_protected:
            pzf.writestr("mimetype", tpl_protected["mimetype"], compress_type=zipfile.ZIP_STORED)
            written.add("mimetype")
        elif "mimetype" in ozf.namelist():
            pzf.writestr("mimetype", ozf.read("mimetype"), compress_type=zipfile.ZIP_STORED)
            written.add("mimetype")

        for name in ozf.namelist():
            if name in written or name.endswith("/"):
                continue
            if name in tpl_protected:
                pzf.writestr(name, tpl_protected[name])
                written.add(name)
                continue

            raw = ozf.read(name)
            if name.endswith(".xml") and name.startswith(("Stories/", "Spreads/")):
                try:
                    root = etree.fromstring(raw)
                    for el in list(root.iter()):
                        if not isinstance(el.tag, str):
                            continue
                        tag = el.tag.split("}")[-1]
                        if tag in ("ParagraphStyleRange", "CharacterStyleRange"):
                            if tag == "ParagraphStyleRange":
                                aps = el.get("AppliedParagraphStyle", "")
                                if "NormalParagraphStyle" in aps and body_style_id != aps:
                                    el.set("AppliedParagraphStyle", body_style_id)
                                    normal_remapped += 1
                            for attr in list(OVERRIDE_ATTRS):
                                if el.get(attr) is not None:
                                    del el.attrib[attr]
                                    overrides_removed += 1
                        elif tag == "MetadataPacketPreference":
                            parent = el.getparent()
                            if parent is not None:
                                parent.remove(el)
                                metadata_stripped += 1
                        elif tag == "Rectangle" and el.get("ContentType") == "Unassigned":
                            pts = [p.get("Anchor", "").split() for p in el.xpath(".//*[local-name()='PathPointType']")]
                            if len(pts) >= 4:
                                xs = [float(p[0]) for p in pts if len(p) == 2]
                                ys = [float(p[1]) for p in pts if len(p) == 2]
                                if xs and ys and ((max(ys) - min(ys)) <= 3.0 or (max(xs) - min(xs)) <= 3.0):
                                    parent = el.getparent()
                                    if parent is not None:
                                        parent.remove(el)
                                        hairlines_removed += 1
                    raw = etree.tostring(root, xml_declaration=True, encoding="UTF-8")
                except etree.XMLSyntaxError:
                    pass

            pzf.writestr(name, raw)
            written.add(name)

        for name, data in tpl_protected.items():
            if name not in written:
                pzf.writestr(name, data)
                written.add(name)

    if tpl_protected:
        actions.append(f"Synced {len(tpl_protected)} template resource/master files.")
    if overrides_removed:
        actions.append(f"Cleared {overrides_removed} local formatting override(s).")
    if normal_remapped:
        actions.append(f"Remapped {normal_remapped} NormalParagraphStyle paragraph(s) to template body style.")
    if hairlines_removed:
        actions.append(f"Removed {hairlines_removed} hairline rectangle(s).")
    if metadata_stripped:
        actions.append(f"Stripped {metadata_stripped} embedded metadata packet(s).")
    if not actions:
        actions.append("Document already clean; verified template resources and style compliance.")
    return actions


def _build_idml_from_indd_template_copy(
    pdf_path: Path,
    template_path: Path,
    prepared_idml_path: Path,
    work_dir: Path,
    use_indesign_host: bool = False,
) -> list[str]:
    """Export an IDML copy from the .indd template, extract PDF content with exact PDF positions, and build IDML on the template copy."""
    actions: list[str] = []
    work_dir.mkdir(parents=True, exist_ok=True)
    tpl_copy_path = work_dir / f"{template_path.stem}_copy{template_path.suffix}"
    shutil.copy2(template_path, tpl_copy_path)

    effective_tpl = tpl_copy_path
    if tpl_copy_path.suffix.lower() in (".indd", ".indt"):
        tpl_idml_copy = work_dir / f"{template_path.stem}_template_copy.idml"
        ok, msg = export_indd_to_idml(tpl_copy_path, tpl_idml_copy, settings.indesign_executable)
        if ok and tpl_idml_copy.exists():
            effective_tpl = tpl_idml_copy
            actions.append("Converted .indd template into a clean IDML template copy without modifying original template properties or styles.")
        else:
            actions.append(f"Used binary .indd template copy fallback ({msg}).")

    template_spec = analyze_template(effective_tpl)
    catalog, _, _ = build_template_catalog(template_spec)

    assets_dir = work_dir / "assets"
    raw_ir = extract_pdf(pdf_path=pdf_path, assets_dir=assets_dir, tesseract_cmd=settings.tesseract_cmd or None)
    cleaned_ir, _ = clean_document(raw_ir, mode="se")
    stream_result = build_unified_content_stream(cleaned_ir)
    match_plan = map_blocks_to_catalog(
        doc_ir=cleaned_ir,
        template=template_spec,
        catalog=catalog,
        blocks=stream_result.blocks,
        mode="se",
    )

    build_idml(
        doc_ir=cleaned_ir,
        template=template_spec,
        match_plan=match_plan,
        output_idml_path=prepared_idml_path,
        mode="se",
        stream_blocks=None,
    )
    actions.append("Placed PDF content at exact PDF bbox positions onto template copy while preserving template styles, fonts, swatches, and masters.")
    return actions


def prepare_indesign_document(
    pdf_path: Path,
    template_path: Path,
    output_path: Path,
    prepared_dir: Path,
    use_indesign_host: bool = False,
) -> dict[str, Any]:
    """Prepare a clean IDML (from .indd template copy + PDF positions) or remediate an existing output document."""
    prepared_dir.mkdir(parents=True, exist_ok=True)
    before_report = validate_indesign_output(
        pdf_path=pdf_path,
        template_path=template_path,
        output_path=output_path,
        use_indesign_host=False,
    )

    actions: list[str] = []
    tpl_ext = template_path.suffix.lower()
    out_ext = output_path.suffix.lower()

    if tpl_ext in (".indd", ".indt"):
        # Build IDML directly from a copy of the .indd template with PDF content placed at PDF positions
        prepared_path = prepared_dir / f"prepared_{template_path.stem}.idml"
        actions = _build_idml_from_indd_template_copy(
            pdf_path=pdf_path,
            template_path=template_path,
            prepared_idml_path=prepared_path,
            work_dir=prepared_dir / "_work",
            use_indesign_host=use_indesign_host,
        )
    elif out_ext == ".idml":
        prepared_path = prepared_dir / f"prepared_{output_path.stem}.idml"
        actions = _remediate_idml(template_path, output_path, prepared_path)
    elif out_ext == ".indd":
        exe = find_indesign_executable(settings.indesign_executable) if use_indesign_host else None
        script_path = EXTENDSCRIPT_DIR / "prepare_document.jsx"
        prepared_path = prepared_dir / f"prepared_{output_path.stem}.indd"
        remediated_via_com = False
        if exe is not None and script_path.exists():
            ok, msg = _windows_indesign_do_script(
                script_path.resolve(),
                [str(template_path.resolve()), str(output_path.resolve()), str(prepared_path.resolve())],
                timeout_sec=60,
            )
            if ok and prepared_path.exists():
                remediated_via_com = True
                actions.append("Imported template styles/swatches, cleared local overrides, removed empty frames, and expanded overset frames via Adobe InDesign COM.")
            else:
                actions.append(f"Adobe InDesign COM remediation skipped: {msg}")
        if not remediated_via_com:
            prepared_path.write_bytes(output_path.read_bytes())
            actions.append("Copied .indd container (enable Adobe InDesign COM host inspection for live .indd DOM remediation).")
    else:
        raise ValueError(f"Unsupported output format for preparation: {out_ext}")

    after_report = validate_indesign_output(
        pdf_path=pdf_path,
        template_path=template_path,
        output_path=prepared_path,
        use_indesign_host=use_indesign_host,
    )

    return {
        "prepared_filename": prepared_path.name,
        "prepared_path": str(prepared_path),
        "actions_taken": actions,
        "before_summary": before_report["summary"],
        "before_status": before_report["overall_status"],
        "after_report": after_report,
    }
