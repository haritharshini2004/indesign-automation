from pathlib import Path

from app.pipeline.cli import main as cli_main
from app.pipeline.orchestrator import run_reconstruction_pipeline


LEMONADE_PDF = Path(r"c:\Users\TTS\Documents\Id\backend\storage\uploads\49f524b5-12c9-4c5a-82c2-58bcecf344ca\1.2 Lemonade Sales and Heights.pdf")
SE_TEMPLATE = Path(r"c:\Users\TTS\Documents\Id\backend\storage\uploads\dc6b336a-1265-443a-8892-5c223b37af42\SE_Template_Grade_6-8_Template.indd")
TG_TEMPLATE = Path(r"C:\Users\TTS\Downloads\KDM_GA_IM_TG_EN_G6_U1\KDM_GA_IM_TG_EN_G6_U1\KDM_GA_IM_TG_EN_G6_U1.idml")


def test_lemonade_sales_acceptance(tmp_path: Path):
    if not LEMONADE_PDF.exists() or not SE_TEMPLATE.exists():
        return

    out_dir = tmp_path / "lemonade_out"
    res = run_reconstruction_pipeline(LEMONADE_PDF, SE_TEMPLATE, out_dir, document_mode="se")
    report = res["report"]
    qc = report["quality_checks"]

    # Section 6: Acceptance criteria
    assert qc["local_overrides_count"] == 0
    assert qc["created_styles_count"] == 0
    assert qc["duplicate_styles_count"] == 0
    assert qc["overlapping_frames_count"] == 0
    assert qc["off_page_frames_count"] == 0
    assert qc["hairline_rectangles_count"] == 0
    assert qc["normal_style_uses_count"] == 0
    assert qc["text_word_recall"] >= 0.999
    assert (out_dir / "validation_report.csv").exists()
    assert (out_dir / "validation_report.html").exists()
    assert (out_dir / "review_queue.json").exists()

    # Check tables (2 tables: 2x4 and 3x4) without character-slicing corruption
    tables = [b for p in res["ir"]["pages"] for b in p["blocks"] if b["role"] == "table"]
    assert len(tables) == 2

    t1_row0 = [c["text"] for c in tables[0]["table"]["cells"] if c["row"] == 0]
    assert t1_row0[0] == "lemonade sold (number of cups)"
    assert t1_row0[1] == "12"
    assert t1_row0[2] == "183"
    assert t1_row0[3] == "c"

    t2_row1 = [c["text"] for c in tables[1]["table"]["cells"] if c["row"] == 1]
    assert "6 1/2" in t2_row1[2]

    # Check math mixed number 64 3/4 preserved intact and browser print artifacts removed
    all_text = " ".join(b["text"] for p in res["ir"]["pages"] for b in p["blocks"] if b["text"])
    assert "64 3/4" in all_text
    assert "01/11/2025, 12:43" not in all_text
    assert "https://app.kiddom.co" not in all_text


def test_cli_runner(tmp_path: Path):
    if not LEMONADE_PDF.exists() or not TG_TEMPLATE.exists():
        return
    out_dir = tmp_path / "cli_tg"
    rc = cli_main([
        "--type", "TG",
        "--pdf", str(LEMONADE_PDF),
        "--template", str(TG_TEMPLATE),
        "--out", str(out_dir),
    ])
    assert rc == 0
    assert (out_dir / "catalog_TG.json").exists()
    assert (out_dir / "final_document.idml").exists()
