from pathlib import Path
from typing import Any

from app.pipeline.catalog import load_global_config
from app.pipeline.content_matcher import MatchPlan
from app.pipeline.idml_builder import build_idml
from app.pipeline.ir import DocumentBlock, DocumentIR, TemplateSpec
from app.pipeline.template_fill import fill_template_idml


def build_package(
    doc_ir: DocumentIR,
    template: TemplateSpec,
    match_plan: MatchPlan,
    output_idml_path: Path,
    stream_blocks: list[DocumentBlock],
    mode: str = "se",
) -> tuple[Path, list[dict[str, Any]]]:
    """
    SE and TG share ONE template-preserving path: the template IDML is copied byte-for-byte and the PDF
    content is poured into the template's own frames/styles (template_fill.py).  The legacy PDF-coordinate
    builder is used only when template_fill is disabled or the template has no text frames at all.
    """
    cfg = load_global_config().get("template_fill", {}) or {}
    if cfg.get("enabled", True):
        path, source_map, report = fill_template_idml(
            doc_ir=doc_ir, template=template, match_plan=match_plan,
            stream_blocks=stream_blocks, output_idml_path=output_idml_path, mode=mode,
        )
        if path is not None:
            match_plan.warnings.extend(report.warnings)
            return path, source_map
        match_plan.warnings.extend(report.warnings)
    return build_idml(
        doc_ir=doc_ir,
        template=template,
        match_plan=match_plan,
        output_idml_path=output_idml_path,
        mode=mode,
        stream_blocks=None if mode == "se" else stream_blocks,
    )
