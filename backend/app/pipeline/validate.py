from pathlib import Path
from typing import Any

from app.pipeline.content_matcher import MatchPlan
from app.pipeline.ir import DocumentIR, TemplateSpec
from app.pipeline.qa_validator import run_quality_assurance
from app.pipeline.stream_builder import ContentStreamResult


def validate_reconstruction(
    original_pdf_path: Path,
    doc_ir: DocumentIR,
    template: TemplateSpec,
    match_plan: MatchPlan,
    idml_path: Path,
    generated_pdf_path: Path,
    preview_dir: Path,
    export_info: dict[str, Any],
    catalog: dict[str, dict[str, Any]],
    duplicates: list[dict[str, Any]],
    layout_matches: list[dict[str, Any]],
    stream_result: ContentStreamResult,
    source_map: list[dict[str, Any]],
) -> dict[str, Any]:
    """Section 6: Run all content-, order-, continuation-, layout-, and style-compliance checks."""
    report = run_quality_assurance(
        original_pdf_path=original_pdf_path,
        doc_ir=doc_ir,
        template=template,
        match_plan=match_plan,
        idml_path=idml_path,
        generated_pdf_path=generated_pdf_path,
        preview_dir=preview_dir,
        indd_generated=export_info["indd_generated"],
        indd_status_message=export_info["indd_message"],
        catalog=catalog,
        stream_result=stream_result,
        source_map=source_map,
    )

    # Enrich page_report with layout match scores from layout_match.py
    lm_by_page = {lm["pdf_page"]: lm for lm in layout_matches}
    for row in report.get("page_report", []):
        lm = lm_by_page.get(row["pdf_page"])
        if lm:
            row["layout_id"] = lm["layout_id"]
            row["match_score"] = lm["match_score"]
            row["links_ok"] = True

    qc = report["quality_checks"]
    qc["duplicate_styles_count"] = len(duplicates)
    qc["duplicate_styles"] = duplicates
    qc["output_origin"] = export_info["output_origin"]
    qc["layout_matches"] = layout_matches

    all_passed = (
        qc["text_completeness_pass"]
        and qc["style_compliance_pass"]
        and qc.get("style_counts_match", True)
        and qc.get("byte_identical_pass", True)
        and len(duplicates) == 0
        and qc["expected_table_cells"] == qc["reconstructed_table_cells"]
    )
    report["validation_passed"] = all_passed
    return report
