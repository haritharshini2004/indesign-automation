import uuid
from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, Float, ForeignKey, Integer, JSON, String, Text
from sqlalchemy.orm import relationship

from app.database import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class TemplateRecord(Base):
    __tablename__ = "templates"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    filename = Column(String(255), nullable=False)
    file_format = Column(String(16), nullable=False)
    file_path = Column(Text, nullable=False)
    sha256 = Column(String(64), nullable=False, index=True)
    page_width_pt = Column(Float, nullable=True)
    page_height_pt = Column(Float, nullable=True)
    paragraph_style_count = Column(Integer, default=0)
    character_style_count = Column(Integer, default=0)
    table_style_count = Column(Integer, default=0)
    spec_json = Column(JSON, nullable=True)
    created_at = Column(DateTime(timezone=True), default=_utcnow)

    jobs = relationship("ConversionJob", back_populates="template")


class ConversionJob(Base):
    __tablename__ = "conversion_jobs"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    template_id = Column(String(36), ForeignKey("templates.id"), nullable=True)
    pdf_filename = Column(String(255), nullable=False)
    template_filename = Column(String(255), nullable=False)
    pdf_path = Column(Text, nullable=False)
    template_path = Column(Text, nullable=False)
    output_dir = Column(Text, nullable=False)

    status = Column(String(32), default="queued", index=True)
    current_stage = Column(String(64), default="queued")
    progress = Column(Integer, default=0)
    error_message = Column(Text, nullable=True)

    ir_json = Column(JSON, nullable=True)
    match_plan_json = Column(JSON, nullable=True)
    report_json = Column(JSON, nullable=True)

    created_at = Column(DateTime(timezone=True), default=_utcnow)
    updated_at = Column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)

    template = relationship("TemplateRecord", back_populates="jobs")
