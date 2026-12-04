from pathlib import Path
from typing import Any

from app.pipeline.content_matcher import MatchPlan
from app.pipeline.idml_builder import build_idml
from app.pipeline.ir import DocumentBlock, DocumentIR, TemplateSpec


def build_package(
    doc_ir: DocumentIR,
    template: TemplateSpec,
    match_plan: MatchPlan,
    output_idml_path: Path,
    stream_blocks: list[DocumentBlock],
    mode: str = "se",
) -> tuple[Path, list[dict[str, Any]]]:
    """
    R-B1 / R-B3 / R-B4: Build compliant IDML package with threaded template frames,
    closed style set, zero duplicate styles, and zero local overrides.
    """
    return build_idml(
        doc_ir=doc_ir,
        template=template,
        match_plan=match_plan,
        output_idml_path=output_idml_path,
        mode=mode,
        stream_blocks=None if mode == "se" else stream_blocks,
    )
