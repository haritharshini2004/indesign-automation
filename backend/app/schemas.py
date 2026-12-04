from datetime import datetime, timezone
from typing import Any, Optional
from pydantic import BaseModel, field_serializer


class JobSummary(BaseModel):
    id: str
    pdf_filename: str
    template_filename: str
    status: str
    current_stage: str
    progress: int
    error_message: Optional[str] = None
    created_at: datetime
    updated_at: datetime

    @field_serializer("created_at", "updated_at")
    def _serialize_utc(self, dt: datetime) -> str:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.isoformat()

    model_config = {"from_attributes": True}


class JobDetail(JobSummary):
    report_json: Optional[dict[str, Any]] = None
    match_plan_json: Optional[dict[str, Any]] = None
    available_files: list[str] = []
    preview_pages: list[str] = []


class TemplateSummary(BaseModel):
    id: str
    filename: str
    file_format: str
    sha256: str
    page_width_pt: Optional[float] = None
    page_height_pt: Optional[float] = None
    paragraph_style_count: int = 0
    character_style_count: int = 0
    table_style_count: int = 0
    created_at: datetime

    model_config = {"from_attributes": True}
