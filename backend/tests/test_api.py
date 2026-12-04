from pathlib import Path

from fastapi.testclient import TestClient

from app.main import app
from tests.test_pipeline import _create_sample_idml_template, _create_sample_pdf


client = TestClient(app)


def test_health_endpoint():
    res = client.get("/api/health")
    assert res.status_code == 200
    assert res.json() == {"status": "ok"}


def test_create_and_fetch_job(tmp_path: Path):
    pdf_path = tmp_path / "api_input.pdf"
    tpl_path = tmp_path / "api_template.idml"
    _create_sample_pdf(pdf_path)
    _create_sample_idml_template(tpl_path)

    with pdf_path.open("rb") as pf, tpl_path.open("rb") as tf:
        res = client.post(
            "/api/jobs",
            files={
                "pdf_file": ("api_input.pdf", pf, "application/pdf"),
                "template_file": ("api_template.idml", tf, "application/octet-stream"),
            },
        )
    assert res.status_code == 200
    job_id = res.json()["id"]

    detail = client.get(f"/api/jobs/{job_id}")
    assert detail.status_code == 200
    body = detail.json()
    assert body["status"] == "completed"
    assert "final_document.idml" in body["available_files"]
    assert "final_document.pdf" in body["available_files"]
    assert "conversion_report.json" in body["available_files"]
