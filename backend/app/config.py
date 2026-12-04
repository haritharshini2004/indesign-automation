import os
from pathlib import Path
from pydantic import BaseModel


class Settings(BaseModel):
    app_name: str = "Document Reconstruction Studio"
    database_url: str = os.environ.get("DOC_RECON_DATABASE_URL", "sqlite:///./storage/reconstruction.db")
    storage_dir: Path = Path(os.environ.get("DOC_RECON_STORAGE_DIR", "storage"))
    uploads_dir: Path = Path(os.environ.get("DOC_RECON_UPLOADS_DIR", "storage/uploads"))
    jobs_dir: Path = Path(os.environ.get("DOC_RECON_JOBS_DIR", "storage/jobs"))
    indesign_executable: str = os.environ.get("DOC_RECON_INDESIGN_EXECUTABLE", "")
    tesseract_cmd: str = os.environ.get("DOC_RECON_TESSERACT_CMD", "")
    redis_url: str = os.environ.get("DOC_RECON_REDIS_URL", "")
    cors_origins: list[str] = ["http://localhost:5173", "http://127.0.0.1:5173", "http://localhost:3000"]


settings = Settings()
settings.storage_dir.mkdir(parents=True, exist_ok=True)
settings.uploads_dir.mkdir(parents=True, exist_ok=True)
settings.jobs_dir.mkdir(parents=True, exist_ok=True)
