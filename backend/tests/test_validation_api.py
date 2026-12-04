from pathlib import Path

from fastapi.testclient import TestClient

from app.main import app
from app.pipeline.indd_preparer import prepare_indesign_document
from app.pipeline.indd_validator import validate_indesign_output
from tests.test_pipeline import _create_sample_idml_template, _create_sample_pdf


client = TestClient(app)


def test_validate_endpoint_with_idml_and_visual_pdf(tmp_path: Path):
    pdf_path = tmp_path / "source.pdf"
    tpl_path = tmp_path / "template.idml"
    _create_sample_pdf(pdf_path)
    _create_sample_idml_template(tpl_path)

    with pdf_path.open("rb") as pf, tpl_path.open("rb") as tf, tpl_path.open("rb") as of, pdf_path.open("rb") as opdf:
        res = client.post(
            "/api/validate",
            files={
                "pdf_file": ("source.pdf", pf, "application/pdf"),
                "template_file": ("template.idml", tf, "application/octet-stream"),
                "output_file": ("output.idml", of, "application/octet-stream"),
                "output_pdf_file": ("exported.pdf", opdf, "application/pdf"),
            },
        )
    assert res.status_code == 200
    body = res.json()
    assert body["overall_status"] in ("PASS", "WARNING", "FAIL")
    assert len(body["modules"]) == 10
    assert len(body["page_report"]) >= 1
    assert all("page_label" in r for r in body["rules"])
    assert body["engines"]["visual_comparison"]["available"] is True
    assert body["engines"]["visual_comparison"]["avg_structural_similarity"] >= 0.99
    assert body["engines"]["template_comparison"]["paragraph_styles"]["parity_ratio"] == 1.0


def test_prepare_endpoint_with_idml(tmp_path: Path):
    pdf_path = tmp_path / "source.pdf"
    tpl_path = tmp_path / "template.idml"
    _create_sample_pdf(pdf_path)
    _create_sample_idml_template(tpl_path)

    with pdf_path.open("rb") as pf, tpl_path.open("rb") as tf, tpl_path.open("rb") as of:
        res = client.post(
            "/api/validate/prepare",
            files={
                "pdf_file": ("source.pdf", pf, "application/pdf"),
                "template_file": ("template.idml", tf, "application/octet-stream"),
                "output_file": ("output.idml", of, "application/octet-stream"),
            },
        )
    assert res.status_code == 200
    body = res.json()
    assert body["prepared_filename"].endswith(".idml")
    assert len(body["actions_taken"]) >= 1
    dl = client.get(body["download_url"])
    assert dl.status_code == 200
    assert len(dl.content) > 0


def test_validate_endpoint_rejects_bad_extensions(tmp_path: Path):
    bad = tmp_path / "bad.txt"
    bad.write_text("hello", encoding="utf-8")

    with bad.open("rb") as f1, bad.open("rb") as f2, bad.open("rb") as f3:
        res = client.post(
            "/api/validate",
            files={
                "pdf_file": ("bad.txt", f1, "text/plain"),
                "template_file": ("tpl.indd", f2, "application/octet-stream"),
                "output_file": ("out.indd", f3, "application/octet-stream"),
            },
        )
    assert res.status_code == 400


def test_validate_workspace_indd_files():
    root = Path(__file__).resolve().parents[2]
    pdf_path = root / "KDM_GA_IM_IM360_SW_EN_G7_B1_v2027_U1_979889097456390_TXT_WithAnno.pdf"
    tpl_path = root / "KDM_GA_IM_TG_EN_G6_U1.indd"
    out_path = root / "KDM_GA_IM_TG_EN_G6_U1_L1_nomath_img_742304.indd"
    if not (pdf_path.exists() and tpl_path.exists() and out_path.exists()):
        return

    report = validate_indesign_output(pdf_path=pdf_path, template_path=tpl_path, output_path=out_path)
    assert report["files"]["output"]["container_valid"] is True
    assert report["files"]["output"]["format"] == "indd"
    assert len(report["modules"]) == 10
    assert "content_comparison" in report["engines"]
    assert "template_comparison" in report["engines"]
    assert "visual_comparison" in report["engines"]


def test_prepare_idml_from_indd_template_copy(tmp_path: Path):
    root = Path(__file__).resolve().parents[2]
    pdf_path = root / "KDM_GA_IM_IM360_SW_EN_G7_B1_v2027_U1_979889097456390_TXT_WithAnno.pdf"
    tpl_path = root / "KDM_GA_IM_TG_EN_G6_U1.indd"
    out_path = root / "KDM_GA_IM_TG_EN_G6_U1_L1_nomath_img_742304.indd"
    if not (pdf_path.exists() and tpl_path.exists() and out_path.exists()):
        return

    res = prepare_indesign_document(
        pdf_path=pdf_path,
        template_path=tpl_path,
        output_path=out_path,
        prepared_dir=tmp_path / "prep",
        use_indesign_host=False,
    )
    assert res["prepared_filename"].endswith(".idml")
    assert Path(res["prepared_path"]).exists()
    assert res["after_report"]["files"]["output"]["container_valid"] is True
    assert res["after_report"]["engines"]["content_comparison"]["word_recall"] >= 0.90
