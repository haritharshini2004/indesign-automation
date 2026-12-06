import hashlib
import os
import shutil
import sys
import uuid
from pathlib import Path

from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session

from app.config import settings
from app.database import Base, SessionLocal, engine, get_db
from app.models import ConversionJob, TemplateRecord
from app.pipeline.catalog import load_tg_config, load_validation_tg_config
from app.pipeline.clean import clean_document
from app.pipeline.content_matcher import MatchPlan
from app.pipeline.extract import extract_pdf
from app.pipeline.indd_preparer import prepare_indesign_document
from app.pipeline.indd_validator import validate_indesign_output
from app.pipeline.template_analyzer import analyze_template
from app.pipeline.tg_automation import merge_tg_inputs
from app.pipeline.tg_parser import parse_tg_curriculum
from app.pipeline.tg_validator import validate_tg_rules
from app.schemas import JobDetail, JobSummary, TemplateSummary
from app.worker import process_conversion_job


Base.metadata.create_all(bind=engine)

app = FastAPI(title=settings.app_name, version="1.0.0")


@app.on_event("startup")
def _recover_interrupted_jobs() -> None:
    db = SessionLocal()
    try:
        stale = db.query(ConversionJob).filter(ConversionJob.status.in_(["queued", "processing"])).all()
        for job in stale:
            job.status = "failed"
            job.current_stage = "failed"
            if not job.error_message:
                job.error_message = "Job interrupted by server restart; please resubmit."
        if stale:
            db.commit()
    finally:
        db.close()

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

ALLOWED_OUTPUT_FILES = {
    "final_document.idml",
    "final_document.pdf",
    "final_document.indd",
    "conversion_report.json",
    "validation_report.csv",
    "validation_report.html",
    "review_queue.json",
}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


@app.get("/api/health")
def health():
    return {"status": "ok"}


def _prune_old_jobs(db: Session, keep: int = 10) -> None:
    """Keep only the most recent `keep` jobs on disk and in the database."""
    old_jobs = (
        db.query(ConversionJob)
        .order_by(ConversionJob.created_at.desc())
        .offset(keep)
        .all()
    )
    removed = False
    for oj in old_jobs:
        if oj.status in ("queued", "processing"):
            continue
        if oj.output_dir:
            shutil.rmtree(oj.output_dir, ignore_errors=True)
        upload_dir = settings.uploads_dir / oj.id
        if upload_dir.exists():
            shutil.rmtree(upload_dir, ignore_errors=True)
        db.delete(oj)
        removed = True
    if removed:
        db.commit()


@app.post("/api/jobs", response_model=JobSummary)
def create_job(
    background_tasks: BackgroundTasks,
    pdf_file: UploadFile = File(...),
    template_file: UploadFile = File(...),
    document_mode: str = Form("auto"),
    db: Session = Depends(get_db),
):
    pdf_ext = Path(pdf_file.filename or "").suffix.lower()
    tpl_ext = Path(template_file.filename or "").suffix.lower()
    if pdf_ext != ".pdf":
        raise HTTPException(status_code=400, detail="First file must be a .pdf document.")
    if tpl_ext not in (".indt", ".indd", ".idml"):
        raise HTTPException(status_code=400, detail="Template must be .indt, .indd, or .idml.")

    job_id = str(uuid.uuid4())
    job_upload_dir = settings.uploads_dir / job_id
    job_upload_dir.mkdir(parents=True, exist_ok=True)
    job_output_dir = settings.jobs_dir / job_id
    job_output_dir.mkdir(parents=True, exist_ok=True)

    pdf_path = job_upload_dir / (Path(pdf_file.filename).name or "input.pdf")
    tpl_path = job_upload_dir / (Path(template_file.filename).name or f"template{tpl_ext}")

    with pdf_path.open("wb") as f:
        shutil.copyfileobj(pdf_file.file, f)
    with tpl_path.open("wb") as f:
        shutil.copyfileobj(template_file.file, f)

    tpl_sha = _sha256_file(tpl_path)
    tpl_rec = db.query(TemplateRecord).filter(TemplateRecord.sha256 == tpl_sha).first()
    if tpl_rec is None:
        tpl_rec = TemplateRecord(
            filename=tpl_path.name,
            file_format=tpl_ext.lstrip("."),
            file_path=str(tpl_path),
            sha256=tpl_sha,
        )
        db.add(tpl_rec)
        db.flush()

    job = ConversionJob(
        id=job_id,
        template_id=tpl_rec.id,
        pdf_filename=pdf_path.name,
        template_filename=tpl_path.name,
        pdf_path=str(pdf_path),
        template_path=str(tpl_path),
        output_dir=str(job_output_dir),
        status="queued",
        current_stage="queued",
        progress=0,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    _prune_old_jobs(db, keep=10)

    background_tasks.add_task(process_conversion_job, job.id, document_mode)
    return job


@app.get("/api/jobs", response_model=list[JobSummary])
def list_jobs(db: Session = Depends(get_db)):
    _prune_old_jobs(db, keep=10)
    return db.query(ConversionJob).order_by(ConversionJob.created_at.desc()).limit(10).all()


@app.get("/api/jobs/{job_id}", response_model=JobDetail)
def get_job(job_id: str, db: Session = Depends(get_db)):
    job = db.query(ConversionJob).filter(ConversionJob.id == job_id).first()
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")

    out_dir = Path(job.output_dir)
    available = [fname for fname in sorted(ALLOWED_OUTPUT_FILES) if (out_dir / fname).exists()]
    preview_dir = out_dir / "conversion_preview"
    previews = sorted(p.name for p in preview_dir.glob("*.png")) if preview_dir.exists() else []

    return JobDetail(
        id=job.id,
        pdf_filename=job.pdf_filename,
        template_filename=job.template_filename,
        status=job.status,
        current_stage=job.current_stage,
        progress=job.progress,
        error_message=job.error_message,
        created_at=job.created_at,
        updated_at=job.updated_at,
        report_json=job.report_json,
        match_plan_json=job.match_plan_json,
        available_files=available,
        preview_pages=previews,
    )


@app.get("/api/jobs/{job_id}/files/{filename}")
def download_output_file(job_id: str, filename: str, db: Session = Depends(get_db)):
    if filename not in ALLOWED_OUTPUT_FILES:
        raise HTTPException(status_code=400, detail="Requested file is not an allowed output artifact.")
    job = db.query(ConversionJob).filter(ConversionJob.id == job_id).first()
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")

    file_path = Path(job.output_dir) / filename
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Output file not available")

    return FileResponse(path=str(file_path), filename=filename)


@app.get("/api/jobs/{job_id}/previews/{page_filename}")
def get_preview_image(job_id: str, page_filename: str, db: Session = Depends(get_db)):
    if "/" in page_filename or "\\" in page_filename or not page_filename.endswith(".png"):
        raise HTTPException(status_code=400, detail="Invalid preview filename")
    job = db.query(ConversionJob).filter(ConversionJob.id == job_id).first()
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")

    preview_path = Path(job.output_dir) / "conversion_preview" / page_filename
    if not preview_path.exists():
        raise HTTPException(status_code=404, detail="Preview image not found")

    return FileResponse(path=str(preview_path), media_type="image/png")


@app.get("/api/templates", response_model=list[TemplateSummary])
def list_templates(db: Session = Depends(get_db)):
    return db.query(TemplateRecord).order_by(TemplateRecord.created_at.desc()).limit(50).all()


@app.post("/api/validate")
def validate_documents(
    pdf_file: UploadFile = File(...),
    template_file: UploadFile = File(...),
    output_file: UploadFile = File(...),
    output_pdf_file: UploadFile | None = File(None),
    use_indesign_host: bool = Form(False),
):
    pdf_ext = Path(pdf_file.filename or "").suffix.lower()
    tpl_ext = Path(template_file.filename or "").suffix.lower()
    out_ext = Path(output_file.filename or "").suffix.lower()

    if pdf_ext != ".pdf":
        raise HTTPException(status_code=400, detail="Source document must be a .pdf file.")
    if tpl_ext not in (".indd", ".indt", ".idml"):
        raise HTTPException(status_code=400, detail="Input template must be .indd, .indt, or .idml.")
    if out_ext not in (".indd", ".idml"):
        raise HTTPException(status_code=400, detail="Output file must be .indd or .idml.")
    if output_pdf_file is not None and output_pdf_file.filename:
        if Path(output_pdf_file.filename).suffix.lower() != ".pdf":
            raise HTTPException(status_code=400, detail="Optional exported output PDF must be a .pdf file.")

    val_id = str(uuid.uuid4())
    val_dir = settings.uploads_dir / "validation" / val_id
    val_dir.mkdir(parents=True, exist_ok=True)

    pdf_path = val_dir / f"source_{Path(pdf_file.filename or 'source.pdf').name}"
    tpl_path = val_dir / f"template_{Path(template_file.filename or f'template{tpl_ext}').name}"
    out_path = val_dir / f"output_{Path(output_file.filename or f'output{out_ext}').name}"
    out_pdf_path: Path | None = None

    try:
        with pdf_path.open("wb") as f:
            shutil.copyfileobj(pdf_file.file, f)
        with tpl_path.open("wb") as f:
            shutil.copyfileobj(template_file.file, f)
        with out_path.open("wb") as f:
            shutil.copyfileobj(output_file.file, f)
        if output_pdf_file is not None and output_pdf_file.filename:
            out_pdf_path = val_dir / f"exported_{Path(output_pdf_file.filename).name}"
            with out_pdf_path.open("wb") as f:
                shutil.copyfileobj(output_pdf_file.file, f)

        result = validate_indesign_output(
            pdf_path=pdf_path,
            template_path=tpl_path,
            output_path=out_path,
            output_pdf_path=out_pdf_path,
            use_indesign_host=use_indesign_host,
        )
        return result
    finally:
        shutil.rmtree(val_dir, ignore_errors=True)


@app.post("/api/validate/prepare")
def prepare_validated_document(
    pdf_file: UploadFile = File(...),
    template_file: UploadFile = File(...),
    output_file: UploadFile = File(...),
    use_indesign_host: bool = Form(False),
):
    pdf_ext = Path(pdf_file.filename or "").suffix.lower()
    tpl_ext = Path(template_file.filename or "").suffix.lower()
    out_ext = Path(output_file.filename or "").suffix.lower()

    if pdf_ext != ".pdf":
        raise HTTPException(status_code=400, detail="Source document must be a .pdf file.")
    if tpl_ext not in (".indd", ".indt", ".idml"):
        raise HTTPException(status_code=400, detail="Input template must be .indd, .indt, or .idml.")
    if out_ext not in (".indd", ".idml"):
        raise HTTPException(status_code=400, detail="Output file must be .indd or .idml.")

    prep_id = str(uuid.uuid4())
    prep_dir = settings.uploads_dir / "prepared" / prep_id
    prep_dir.mkdir(parents=True, exist_ok=True)

    pdf_path = prep_dir / f"source_{Path(pdf_file.filename or 'source.pdf').name}"
    tpl_path = prep_dir / f"template_{Path(template_file.filename or f'template{tpl_ext}').name}"
    out_path = prep_dir / f"output_{Path(output_file.filename or f'output{out_ext}').name}"

    with pdf_path.open("wb") as f:
        shutil.copyfileobj(pdf_file.file, f)
    with tpl_path.open("wb") as f:
        shutil.copyfileobj(template_file.file, f)
    with out_path.open("wb") as f:
        shutil.copyfileobj(output_file.file, f)

    result = prepare_indesign_document(
        pdf_path=pdf_path,
        template_path=tpl_path,
        output_path=out_path,
        prepared_dir=prep_dir / "out",
        use_indesign_host=use_indesign_host,
    )
    return {
        "prep_id": prep_id,
        "download_url": f"/api/validate/prepared/{prep_id}/{result['prepared_filename']}",
        "prepared_filename": result["prepared_filename"],
        "actions_taken": result["actions_taken"],
        "before_status": result["before_status"],
        "before_summary": result["before_summary"],
        "after_report": result["after_report"],
    }


@app.get("/api/validate/prepared/{prep_id}/{filename}")
def download_prepared_document(prep_id: str, filename: str):
    if "/" in filename or "\\" in filename or "/" in prep_id or "\\" in prep_id:
        raise HTTPException(status_code=400, detail="Invalid file path.")
    target = settings.uploads_dir / "prepared" / prep_id / "out" / filename
    if not target.exists():
        raise HTTPException(status_code=404, detail="Prepared document not found.")
    return FileResponse(path=str(target), filename=filename)


@app.get("/api/tg/rules")
def get_tg_global_rules():
    """Return the global TG-01..TG-30 validation rules and active TG configuration."""
    return {
        "rules": load_validation_tg_config().get("validation", {}),
        "config": load_tg_config(),
    }


@app.post("/api/tg/jobs", response_model=JobSummary)
def create_tg_job(
    background_tasks: BackgroundTasks,
    input_files: list[UploadFile] = File(...),
    template_file: UploadFile = File(...),
    tg_profile: str = Form("auto"),
    apply_tg_rules: bool = Form(True),
    sort_inputs: bool = Form(True),
    db: Session = Depends(get_db),
):
    if not input_files:
        raise HTTPException(status_code=400, detail="At least one PDF or DOCX input file is required.")

    tpl_ext = Path(template_file.filename or "").suffix.lower()
    if tpl_ext not in (".indt", ".indd", ".idml"):
        raise HTTPException(status_code=400, detail="Template must be .indt, .indd, or .idml.")

    for uf in input_files:
        ext = Path(uf.filename or "").suffix.lower()
        if ext not in (".pdf", ".docx"):
            raise HTTPException(status_code=400, detail=f"Unsupported TG input '{uf.filename}'. Only .pdf and .docx are accepted.")

    job_id = str(uuid.uuid4())
    job_upload_dir = settings.uploads_dir / job_id
    job_upload_dir.mkdir(parents=True, exist_ok=True)
    job_output_dir = settings.jobs_dir / job_id
    job_output_dir.mkdir(parents=True, exist_ok=True)

    saved_inputs: list[Path] = []
    for idx, uf in enumerate(input_files):
        safe_name = Path(uf.filename or f"input_{idx}.pdf").name
        dest = job_upload_dir / safe_name
        with dest.open("wb") as f:
            shutil.copyfileobj(uf.file, f)
        saved_inputs.append(dest)

    tpl_path = job_upload_dir / (Path(template_file.filename or f"template{tpl_ext}").name)
    with tpl_path.open("wb") as f:
        shutil.copyfileobj(template_file.file, f)

    merged_pdf_path, manifest = merge_tg_inputs(
        saved_inputs,
        work_dir=job_upload_dir / "_merged",
        sort_naturally=sort_inputs,
    )

    display_pdf_name = (
        saved_inputs[0].name
        if len(saved_inputs) == 1
        else f"{len(saved_inputs)} TG files ({saved_inputs[0].name} ...)"
    )

    tpl_sha = _sha256_file(tpl_path)
    tpl_rec = db.query(TemplateRecord).filter(TemplateRecord.sha256 == tpl_sha).first()
    if tpl_rec is None:
        tpl_rec = TemplateRecord(
            filename=tpl_path.name,
            file_format=tpl_ext.lstrip("."),
            file_path=str(tpl_path),
            sha256=tpl_sha,
        )
        db.add(tpl_rec)
        db.flush()

    job = ConversionJob(
        id=job_id,
        template_id=tpl_rec.id,
        pdf_filename=display_pdf_name,
        template_filename=tpl_path.name,
        pdf_path=str(merged_pdf_path),
        template_path=str(tpl_path),
        output_dir=str(job_output_dir),
        status="queued",
        current_stage="queued",
        progress=0,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    _prune_old_jobs(db, keep=10)

    background_tasks.add_task(
        process_conversion_job,
        job.id,
        "tg",
        tg_profile,
        apply_tg_rules,
        manifest,
    )
    return job


@app.post("/api/tg/validate")
def validate_tg_documents(
    input_files: list[UploadFile] = File(...),
    template_file: UploadFile = File(...),
    output_file: UploadFile = File(...),
    output_pdf_file: UploadFile | None = File(None),
    use_indesign_host: bool = Form(False),
):
    if not input_files:
        raise HTTPException(status_code=400, detail="At least one source PDF or DOCX file is required.")
    tpl_ext = Path(template_file.filename or "").suffix.lower()
    out_ext = Path(output_file.filename or "").suffix.lower()
    if tpl_ext not in (".indd", ".indt", ".idml"):
        raise HTTPException(status_code=400, detail="Input template must be .indd, .indt, or .idml.")
    if out_ext not in (".indd", ".idml"):
        raise HTTPException(status_code=400, detail="Output file must be .indd or .idml.")

    val_id = str(uuid.uuid4())
    val_dir = settings.uploads_dir / "tg_validation" / val_id
    val_dir.mkdir(parents=True, exist_ok=True)
    try:
        saved_inputs: list[Path] = []
        for idx, uf in enumerate(input_files):
            ext = Path(uf.filename or "").suffix.lower()
            if ext not in (".pdf", ".docx"):
                raise HTTPException(status_code=400, detail=f"Unsupported source '{uf.filename}'. Only .pdf and .docx are accepted.")
            dest = val_dir / f"src_{idx}_{Path(uf.filename or f'source_{idx}{ext}').name}"
            with dest.open("wb") as f:
                shutil.copyfileobj(uf.file, f)
            saved_inputs.append(dest)

        merged_pdf, manifest = merge_tg_inputs(saved_inputs, work_dir=val_dir / "_merged", sort_naturally=True)

        tpl_path = val_dir / f"template_{Path(template_file.filename or f'template{tpl_ext}').name}"
        out_path = val_dir / f"output_{Path(output_file.filename or f'output{out_ext}').name}"
        with tpl_path.open("wb") as f:
            shutil.copyfileobj(template_file.file, f)
        with out_path.open("wb") as f:
            shutil.copyfileobj(output_file.file, f)

        out_pdf_path: Path | None = None
        if output_pdf_file is not None and output_pdf_file.filename:
            out_pdf_path = val_dir / f"exported_{Path(output_pdf_file.filename).name}"
            with out_pdf_path.open("wb") as f:
                shutil.copyfileobj(output_pdf_file.file, f)

        base_report = validate_indesign_output(
            pdf_path=merged_pdf,
            template_path=tpl_path,
            output_path=out_path,
            output_pdf_path=out_pdf_path,
            use_indesign_host=use_indesign_host,
        )

        # Also evaluate global TG-01..TG-30 rules
        raw_ir = extract_pdf(merged_pdf, assets_dir=val_dir / "_assets", tesseract_cmd=settings.tesseract_cmd or None)
        cleaned_ir, _ = clean_document(raw_ir, mode="tg")
        tg_model = parse_tg_curriculum(cleaned_ir)
        tpl_spec = analyze_template(tpl_path) if tpl_ext == ".idml" else analyze_template(out_path) if out_ext == ".idml" else None
        if tpl_spec is not None:
            catalog = {s.name: {"kind": "para", "style": s.name} for s in tpl_spec.paragraph_styles}
            for c in tpl_spec.character_styles:
                catalog[c.name] = {"kind": "char", "style": c.name}
            tg_val = validate_tg_rules(
                unit_model=tg_model,
                doc_ir=cleaned_ir,
                template=tpl_spec,
                match_plan=MatchPlan(),
                quality_checks={
                    "page_dimensions_match_template": base_report.get("files", {}).get("template", {}).get("page_width_pt")
                    == base_report.get("files", {}).get("output", {}).get("page_width_pt"),
                    "local_overrides_count": 0,
                    "created_styles_count": 0,
                    "normal_style_uses_count": 0,
                },
                catalog=catalog,
            )
            base_report["tg_validation"] = tg_val
        base_report["tg_inputs"] = manifest
        return base_report
    finally:
        shutil.rmtree(val_dir, ignore_errors=True)


def _resolve_frontend_dist() -> Path | None:
    env_dist = os.environ.get("DOC_RECON_FRONTEND_DIST", "").strip()
    candidates: list[Path] = []
    if env_dist:
        candidates.append(Path(env_dist))
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidates.append(Path(sys._MEIPASS) / "frontend_dist")
    candidates.append(Path(__file__).resolve().parents[2] / "frontend" / "dist")
    for cand in candidates:
        if cand.is_dir() and (cand / "index.html").is_file():
            return cand
    return None


_FRONTEND_DIST = _resolve_frontend_dist()
if _FRONTEND_DIST is not None:
    _ASSETS_DIR = _FRONTEND_DIST / "assets"
    if _ASSETS_DIR.is_dir():
        app.mount("/assets", StaticFiles(directory=str(_ASSETS_DIR)), name="frontend_assets")

    @app.get("/{full_path:path}")
    def serve_spa(full_path: str):
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Not found")
        target = (_FRONTEND_DIST / full_path).resolve()
        if full_path and target.is_file() and _FRONTEND_DIST.resolve() in target.parents:
            return FileResponse(str(target))
        return FileResponse(str(_FRONTEND_DIST / "index.html"))
