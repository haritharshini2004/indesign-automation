from pathlib import Path

from app.database import SessionLocal
from app.models import ConversionJob, TemplateRecord
from app.pipeline.orchestrator import run_reconstruction_pipeline


def process_conversion_job(
    job_id: str,
    document_mode: str = "auto",
    tg_profile: str = "auto",
    apply_tg_rules: bool = True,
    tg_inputs_manifest: list[dict] | None = None,
) -> None:
    db = SessionLocal()
    try:
        job = db.query(ConversionJob).filter(ConversionJob.id == job_id).first()
        if job is None:
            return

        job.status = "processing"
        job.current_stage = "starting"
        job.progress = 5
        db.commit()

        def _on_progress(stage: str, pct: int):
            job.current_stage = stage
            job.progress = pct
            db.commit()

        result = run_reconstruction_pipeline(
            pdf_path=Path(job.pdf_path),
            template_path=Path(job.template_path),
            output_dir=Path(job.output_dir),
            on_progress=_on_progress,
            document_mode=document_mode,
            tg_profile=tg_profile,
            apply_tg_rules=apply_tg_rules,
            tg_inputs_manifest=tg_inputs_manifest,
        )

        # Update template record metadata if linked
        if job.template_id:
            tpl = db.query(TemplateRecord).filter(TemplateRecord.id == job.template_id).first()
            if tpl is not None:
                spec = result["template_spec"]
                tpl.page_width_pt = spec.get("page_width_pt")
                tpl.page_height_pt = spec.get("page_height_pt")
                tpl.paragraph_style_count = len(spec.get("paragraph_styles", []))
                tpl.character_style_count = len(spec.get("character_styles", []))
                tpl.table_style_count = len(spec.get("table_styles", []))
                tpl.spec_json = spec

        job.ir_json = result["ir"]
        job.match_plan_json = result["match_plan"]
        job.report_json = result["report"]
        job.status = "completed"
        job.current_stage = "completed"
        job.progress = 100
        db.commit()
    except Exception as exc:
        job = db.query(ConversionJob).filter(ConversionJob.id == job_id).first()
        if job is not None:
            job.status = "failed"
            job.current_stage = "failed"
            job.error_message = str(exc)
            db.commit()
    finally:
        db.close()
