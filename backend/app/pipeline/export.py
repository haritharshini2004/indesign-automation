import json
from pathlib import Path
from typing import Any

import fitz

from app.config import settings
from app.pipeline.content_matcher import MatchPlan
from app.pipeline.indesign_bridge import idml_to_indd_with_indesign, reconstruct_indd_with_indesign
from app.pipeline.ir import DocumentBlock, DocumentIR, TemplateSpec
from app.pipeline.pdf_renderer import render_reconstructed_pdf


def export_indd_and_pdf(
    doc_ir: DocumentIR,
    template_spec: TemplateSpec,
    match_plan: MatchPlan,
    template_path: Path,
    output_dir: Path,
    idml_path: Path,
    pdf_out_path: Path,
    indd_out_path: Path,
    stream_blocks: list[DocumentBlock],
    mode: str = "se",
) -> dict[str, Any]:
    """
    R-B2 / R-FN1..R-FN3: Drive Adobe InDesign to save .indd and export .pdf when available;
    otherwise render preview PDF from the template-styled stream (or SE exact positions) and report output_origin.
    """
    render_reconstructed_pdf(
        doc_ir=doc_ir,
        template=template_spec,
        match_plan=match_plan,
        output_pdf_path=pdf_out_path,
        mode=mode,
        stream_blocks=None if mode == "se" else stream_blocks,
    )

    payload_data = doc_ir.model_dump()
    payload_data["style_map"] = {
        m.block_id: m.applied_paragraph_style_name for m in match_plan.matched_blocks
    }
    payload_json_path = output_dir / "_bridge_payload.json"
    payload_json_path.write_text(json.dumps(payload_data), encoding="utf-8")

    if (output_dir / "template_fill_report.json").exists():
        # Template-preserving path: the IDML IS the document. Open it and save as .indd - no PDF-coordinate rebuild.
        indd_ok, indd_msg = idml_to_indd_with_indesign(
            idml_path=idml_path,
            output_indd_path=indd_out_path,
            output_pdf_path=pdf_out_path,
            configured_exe=settings.indesign_executable,
        )
    else:
        indd_ok, indd_msg = reconstruct_indd_with_indesign(
            template_path=template_path,
            payload_json_path=payload_json_path,
            output_indd_path=indd_out_path,
            output_idml_path=idml_path,
            output_pdf_path=pdf_out_path,
            configured_exe=settings.indesign_executable,
        )
    payload_json_path.unlink(missing_ok=True)

    output_origin = "indesign" if indd_ok else "idml_fallback"

    if indd_ok and pdf_out_path.exists():
        d = fitz.open(str(pdf_out_path))
        d.set_metadata({})
        try:
            d.del_xml_metadata()
        except Exception:
            pass
        d.save(str(pdf_out_path), incremental=False, garbage=4, deflate=True, clean=True)
        d.close()

    return {
        "indd_generated": indd_ok,
        "indd_message": indd_msg,
        "output_origin": output_origin,
    }
