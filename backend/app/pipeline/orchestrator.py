import json
import re
from pathlib import Path
from typing import Callable, Optional

from app.config import settings
from app.pipeline.build import build_package
from app.pipeline.catalog import build_template_catalog, save_catalog_json
from app.pipeline.clean import clean_document
from app.pipeline.export import export_indd_and_pdf
from app.pipeline.extract import extract_pdf
from app.pipeline.indesign_bridge import export_indd_to_idml, find_indesign_executable, inspect_template_with_indesign
from app.pipeline.layout_match import match_page_layouts
from app.pipeline.map_styles import map_blocks_to_catalog
from app.pipeline.report import write_validation_reports
from app.pipeline.stream import build_unified_content_stream
from app.pipeline.template_analyzer import analyze_template
from app.pipeline.tg_automation import detect_tg_profile, normalize_tg_ir
from app.pipeline.tg_parser import parse_tg_curriculum
from app.pipeline.tg_validator import validate_tg_rules
from app.pipeline.validate import validate_reconstruction


ProgressCallback = Optional[Callable[[str, int], None]]


def detect_document_mode(pdf_path: Path, template_path: Path, requested_mode: str = "auto") -> str:
    req = (requested_mode or "auto").lower().strip()
    if req in ("se", "tg"):
        return req
    # Whole-token match only: "KDM_GA_IM_TG_EN_G6_U1" -> tg, but "settings_tgt" / "mytg1" must NOT flip the mode.
    combined = f"{pdf_path.stem} {template_path.stem}".lower()
    tokens = set(re.split(r"[^a-z0-9]+", combined))
    if tokens & {"tg", "teacher", "teachers"}:
        return "tg"
    return "se"


def run_reconstruction_pipeline(
    pdf_path: Path,
    template_path: Path,
    output_dir: Path,
    on_progress: ProgressCallback = None,
    document_mode: str = "auto",
    tg_profile: str = "auto",
    apply_tg_rules: bool = True,
    tg_inputs_manifest: Optional[list[dict]] = None,
) -> dict:
    output_dir.mkdir(parents=True, exist_ok=True)
    assets_dir = output_dir / "assets"
    preview_dir = output_dir / "conversion_preview"
    resolved_mode = detect_document_mode(pdf_path, template_path, document_mode)

    def _notify(stage: str, pct: int):
        if on_progress:
            on_progress(stage, pct)

    # Stage 1: Extract -> Clean -> Unified Content Stream
    _notify("stage_1_analyze_pdf", 15)
    raw_ir = extract_pdf(
        pdf_path=pdf_path,
        assets_dir=assets_dir,
        tesseract_cmd=settings.tesseract_cmd or None,
    )
    cleaned_ir, removed_log = clean_document(raw_ir, mode=resolved_mode)
    tg_norm_changes: list[dict] = []
    if resolved_mode == "tg" and apply_tg_rules:
        cleaned_ir, tg_norm_changes = normalize_tg_ir(cleaned_ir, apply_rules=True)
    stream_result = build_unified_content_stream(cleaned_ir)
    if removed_log:
        stream_result.removed_furniture.extend(removed_log)

    (output_dir / "stage1_extract.json").write_text(cleaned_ir.model_dump_json(indent=2), encoding="utf-8")

    # Stage 2: Template Catalog + Duplicate Style Check + Layout Fingerprints
    _notify("stage_2_analyze_template", 35)
    effective_tpl_path = template_path
    tpl_export_warning: Optional[str] = None
    if template_path.suffix.lower() in (".indd", ".indt"):
        tpl_copy_idml = output_dir / "_template_copy.idml"
        exported_ok, export_msg = export_indd_to_idml(template_path, tpl_copy_idml, settings.indesign_executable)
        if exported_ok and tpl_copy_idml.exists():
            effective_tpl_path = tpl_copy_idml
        else:
            if find_indesign_executable(settings.indesign_executable) is not None:
                # InDesign IS installed, so a failed export is a real error. Falling back would silently
                # rebuild styles/masters from scratch (Times New Roman + NormalParagraphStyle) instead of the template.
                raise RuntimeError(
                    f"Template .indd -> .idml export failed, refusing to fall back to a synthetic template: {export_msg}"
                )
            tpl_export_warning = (
                f"Could not convert .indd template to .idml copy via InDesign COM ({export_msg}). "
                "Output IDML fell back to binary container metadata instead of full template XML cloning."
            )

    template_spec = analyze_template(
        template_path=effective_tpl_path,
        indesign_inspector=lambda p: inspect_template_with_indesign(p, settings.indesign_executable),
    )
    if tpl_export_warning:
        template_spec.warnings.append(tpl_export_warning)
    catalog, duplicates, template_layouts = build_template_catalog(template_spec)
    save_catalog_json(catalog, output_dir, resolved_mode)
    if template_spec.metadata:
        (output_dir / "template_catalog_ref.json").write_text(
            json.dumps(template_spec.metadata, indent=2),
            encoding="utf-8",
        )

    # Stage 3: Page Layout Matching + Style Mapping Ladder
    _notify("stage_3_match_content", 55)
    layout_matches = match_page_layouts(
        doc_ir=cleaned_ir,
        stream_blocks=stream_result.blocks,
        template_layouts=template_layouts,
        mode=resolved_mode,
    )
    match_plan = map_blocks_to_catalog(
        doc_ir=cleaned_ir,
        template=template_spec,
        catalog=catalog,
        blocks=stream_result.blocks,
        mode=resolved_mode,
    )
    (output_dir / "stage3_match_plan.json").write_text(match_plan.model_dump_json(indent=2), encoding="utf-8")

    # Stage 4: Build IDML (threaded template frames, zero overrides) & Export INDD/PDF
    _notify("stage_4_generate_document", 75)
    idml_path = output_dir / "final_document.idml"
    pdf_out_path = output_dir / "final_document.pdf"
    indd_out_path = output_dir / "final_document.indd"

    _, source_map = build_package(
        doc_ir=cleaned_ir,
        template=template_spec,
        match_plan=match_plan,
        output_idml_path=idml_path,
        stream_blocks=stream_result.blocks,
        mode=resolved_mode,
    )
    export_info = export_indd_and_pdf(
        doc_ir=cleaned_ir,
        template_spec=template_spec,
        match_plan=match_plan,
        template_path=template_path,
        output_dir=output_dir,
        idml_path=idml_path,
        pdf_out_path=pdf_out_path,
        indd_out_path=indd_out_path,
        stream_blocks=stream_result.blocks,
        mode=resolved_mode,
    )

    # Stage 5: Validate & Write Reports (JSON, CSV, HTML, Review Queue)
    _notify("stage_5_quality_assurance", 92)
    report = validate_reconstruction(
        original_pdf_path=pdf_path,
        doc_ir=cleaned_ir,
        template=template_spec,
        match_plan=match_plan,
        idml_path=idml_path,
        generated_pdf_path=pdf_out_path,
        preview_dir=preview_dir,
        export_info=export_info,
        catalog=catalog,
        duplicates=duplicates,
        layout_matches=layout_matches,
        stream_result=stream_result,
        source_map=source_map,
    )
    report["document_mode"] = resolved_mode
    report["template_cloned_from_idml"] = bool(template_spec.raw_idml_path)
    if resolved_mode == "tg":
        tg_profile_info = detect_tg_profile(template_spec, requested_profile=tg_profile)
        tg_model = parse_tg_curriculum(cleaned_ir)
        tg_val = validate_tg_rules(
            unit_model=tg_model,
            doc_ir=cleaned_ir,
            template=template_spec,
            match_plan=match_plan,
            quality_checks=report.get("quality_checks", {}),
            catalog=catalog,
        )
        report["tg_profile"] = tg_profile_info
        report["tg_inputs"] = tg_inputs_manifest or []
        report["tg_normalizations"] = {
            "applied": apply_tg_rules,
            "count": len(tg_norm_changes),
            "changes": tg_norm_changes[:100],
        }
        report["tg_unit_summary"] = {
            "sections": len(tg_model.sections),
            "lessons": sum(len(s.lessons) for s in tg_model.sections),
            "materials_rows": len(tg_model.materials_table),
            "digital_only_removed": tg_model.digital_only_removed,
            "ocr_low_confidence_pages": tg_model.ocr_low_confidence_pages,
            "assumptions": tg_model.assumptions,
        }
        report["tg_validation"] = tg_val
    write_validation_reports(report, output_dir)

    _notify("completed", 100)
    return {
        "ir": cleaned_ir.model_dump(),
        "template_spec": template_spec.model_dump(),
        "match_plan": match_plan.model_dump(),
        "report": report,
    }
