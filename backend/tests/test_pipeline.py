import json
import zipfile
from pathlib import Path

import fitz
import numpy as np
from PIL import Image

from app.pipeline.orchestrator import run_reconstruction_pipeline


def _create_sample_pdf(path: Path) -> None:
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)

    page.insert_text((72, 90), "Quarterly Research Report", fontsize=24, fontname="helv")
    page.insert_text((72, 130), "1. Executive Summary", fontsize=16, fontname="hebo")
    page.insert_textbox(
        fitz.Rect(72, 150, 540, 230),
        "This report summarizes the primary findings from our quarterly analysis across all regions.",
        fontsize=11,
        fontname="helv",
    )

    # Draw a simple table with grid lines so PyMuPDF find_tables detects it
    x0, y0, col_w, row_h = 72, 250, 150, 24
    rows = [["Metric", "Q1", "Q2"], ["Revenue", "120", "145"], ["Users", "4500", "5200"]]
    for r_i, row in enumerate(rows):
        for c_i, val in enumerate(row):
            rx0 = x0 + c_i * col_w
            ry0 = y0 + r_i * row_h
            page.draw_rect(fitz.Rect(rx0, ry0, rx0 + col_w, ry0 + row_h), color=(0, 0, 0), width=0.8)
            page.insert_text((rx0 + 6, ry0 + 16), val, fontsize=10, fontname="helv")

    # Embed a small PNG image
    img_path = path.parent / "sample_chart.png"
    arr = np.zeros((60, 100, 3), dtype=np.uint8)
    arr[:, :, 0] = 200
    arr[:, :, 1] = 80
    arr[:, :, 2] = 60
    Image.fromarray(arr).save(img_path)
    page.insert_image(fitz.Rect(72, 350, 222, 440), filename=str(img_path))

    doc.save(str(path))
    doc.close()


def _create_sample_idml_template(path: Path) -> None:
    styles_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Styles xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <RootParagraphStyleGroup Self="u98">
    <ParagraphStyle Self="ParagraphStyle/Report Title" Name="Report Title" PointSize="26" SpaceAfter="12" Justification="LeftAlign">
      <Properties><AppliedFont type="string">Georgia</AppliedFont></Properties>
    </ParagraphStyle>
    <ParagraphStyle Self="ParagraphStyle/Section Heading 1" Name="Section Heading 1" PointSize="16" SpaceBefore="10" SpaceAfter="6">
      <Properties><AppliedFont type="string">Georgia</AppliedFont></Properties>
    </ParagraphStyle>
    <ParagraphStyle Self="ParagraphStyle/Body Copy" Name="Body Copy" PointSize="10.5" SpaceAfter="6">
      <Properties><AppliedFont type="string">Georgia</AppliedFont></Properties>
    </ParagraphStyle>
  </RootParagraphStyleGroup>
  <RootCharacterStyleGroup Self="u99"/>
  <RootTableStyleGroup Self="u9a">
    <TableStyle Self="TableStyle/CleanGrid" Name="CleanGrid"/>
  </RootTableStyleGroup>
</idPkg:Styles>"""

    prefs_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Preferences xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <DocumentPreference PageWidth="595" PageHeight="842"/>
  <MarginPreference Top="48" Bottom="48" Left="48" Right="48" ColumnCount="1" ColumnGutter="12"/>
</idPkg:Preferences>"""

    fonts_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Fonts xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <FontFamily Self="ff1" Name="Georgia"/>
</idPkg:Fonts>"""

    graphic_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Graphic xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <Color Self="Color/Black" Name="Black" Space="RGB" ColorValue="0 0 0"/>
</idPkg:Graphic>"""

    master_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:MasterSpread xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <MasterSpread Self="ub0" Name="A-Master" PageCount="1">
    <Page Self="ub1" Name="A" GeometricBounds="0 0 842 595"/>
    <MetadataPacketPreference><Contents>&lt;x:xmpmeta&gt;CreatorTool&lt;/x:xmpmeta&gt;</Contents></MetadataPacketPreference>
  </MasterSpread>
</idPkg:MasterSpread>"""

    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/vnd.adobe.indesign-idml-package", compress_type=zipfile.ZIP_STORED)
        zf.writestr("Resources/Styles.xml", styles_xml)
        zf.writestr("Resources/Preferences.xml", prefs_xml)
        zf.writestr("Resources/Fonts.xml", fonts_xml)
        zf.writestr("Resources/Graphic.xml", graphic_xml)
        zf.writestr("MasterSpreads/MasterSpread_ub0.xml", master_xml)


def test_end_to_end_idml_template_reconstruction(tmp_path: Path):
    pdf_path = tmp_path / "source.pdf"
    tpl_path = tmp_path / "template.idml"
    out_dir = tmp_path / "output"

    _create_sample_pdf(pdf_path)
    _create_sample_idml_template(tpl_path)

    result = run_reconstruction_pipeline(pdf_path, tpl_path, out_dir)
    report = result["report"]

    idml_out = out_dir / "final_document.idml"
    pdf_out = out_dir / "final_document.pdf"
    report_out = out_dir / "conversion_report.json"
    preview_out = out_dir / "conversion_preview" / "page_1.png"

    assert idml_out.exists()
    assert pdf_out.exists()
    assert report_out.exists()
    assert preview_out.exists()

    # Verify clean output metadata & Section 5 style compliance (0 overrides, 0 created styles)
    assert report["quality_checks"]["metadata_clean"] is True
    assert report["quality_checks"]["text_word_recall"] >= 0.9
    assert report["quality_checks"]["page_dimensions_match_template"] is True
    assert report["quality_checks"]["placed_images"] >= 1
    assert report["quality_checks"]["local_overrides_count"] == 0
    assert report["quality_checks"]["created_styles_count"] == 0
    assert report["quality_checks"]["style_compliance_pass"] is True
    assert (out_dir / "catalog_SE.json").exists()
    assert len(report["page_report"]) >= 1
    assert len(report["source_map"]) >= 1

    # Verify PDF metadata is completely stripped
    gen_pdf = fitz.open(str(pdf_out))
    non_structural = {k: v for k, v in (gen_pdf.metadata or {}).items() if v and k not in ("format", "encryption")}
    assert not non_structural
    assert not (gen_pdf.get_xml_metadata() or "").strip()
    gen_pdf.close()

    # Verify IDML structure & style application
    with zipfile.ZipFile(idml_out, "r") as zf:
        infos = zf.infolist()
        assert infos[0].filename == "mimetype"
        assert infos[0].compress_type == zipfile.ZIP_STORED
        story_xml = "\n".join(
            zf.read(n).decode("utf-8") for n in zf.namelist() if n.startswith("Stories/Story_")
        )
        assert "ParagraphStyle/Report Title" in story_xml
        assert "ParagraphStyle/Body Copy" in story_xml
        assert "<Table " in story_xml

    parsed_report = json.loads(report_out.read_text(encoding="utf-8"))
    assert parsed_report["status"] == "completed"


def test_binary_indt_template_extraction(tmp_path: Path):
    pdf_path = tmp_path / "source.pdf"
    indt_path = tmp_path / "corporate.indt"
    out_dir = tmp_path / "out_indt"

    _create_sample_pdf(pdf_path)
    # Simulated binary .indt container with UTF-16LE font and style names
    payload = (
        b"\x06\x06\xed\xf5\xd8\x1d\x46\x3c"
        + "Minion Pro".encode("utf-16le") + b"\x00\x00"
        + "Chapter Title".encode("utf-16le") + b"\x00\x00"
        + "Body Text".encode("utf-16le") + b"\x00\x00"
    )
    indt_path.write_bytes(payload)

    result = run_reconstruction_pipeline(pdf_path, indt_path, out_dir)
    spec = result["template_spec"]
    assert spec["extraction_method"] == "binary_container"
    assert "Minion Pro" in spec["fonts"]
    assert result["report"]["quality_checks"]["metadata_clean"] is True
