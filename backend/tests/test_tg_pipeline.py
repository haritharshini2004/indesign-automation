from pathlib import Path
import zipfile

import fitz
import numpy as np
from PIL import Image

from app.pipeline.catalog import build_template_catalog, load_tg_config, load_validation_tg_config
from app.pipeline.content_matcher import MatchPlan
from app.pipeline.ir import BBox, DocumentBlock, DocumentIR, PageIR
from app.pipeline.orchestrator import run_reconstruction_pipeline
from app.pipeline.template_analyzer import analyze_template
from app.pipeline.tg_parser import parse_tg_curriculum
from app.pipeline.tg_validator import validate_tg_rules


def _build_tg_template(path: Path) -> None:
    styles_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Styles xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <RootParagraphStyleGroup Self="u98">
    <ParagraphStyle Self="ParagraphStyle/$ID/[No paragraph style]" Name="$ID/[No paragraph style]"/>
    <ParagraphStyle Self="ParagraphStyle/$ID/NormalParagraphStyle" Name="$ID/NormalParagraphStyle" PointSize="11"/>
    <ParagraphStyle Self="ParagraphStyle/Title Page" Name="Title Page" PointSize="24" FontStyle="Bold"><Properties><AppliedFont type="string">Georgia</AppliedFont></Properties></ParagraphStyle>
    <ParagraphStyle Self="ParagraphStyle/Heads" Name="Heads" PointSize="15" FontStyle="Bold"><Properties><AppliedFont type="string">Georgia</AppliedFont></Properties></ParagraphStyle>
    <ParagraphStyle Self="ParagraphStyle/Body" Name="Body" PointSize="10.5"><Properties><AppliedFont type="string">Georgia</AppliedFont></Properties></ParagraphStyle>
    <ParagraphStyle Self="ParagraphStyle/Bullets" Name="Bullets" PointSize="10.5"><Properties><AppliedFont type="string">Georgia</AppliedFont></Properties></ParagraphStyle>
    <ParagraphStyle Self="ParagraphStyle/Starred Bullet" Name="Starred Bullet" PointSize="10.5"><Properties><AppliedFont type="string">Georgia</AppliedFont></Properties></ParagraphStyle>
    <ParagraphStyle Self="ParagraphStyle/Answer" Name="Answer" PointSize="10.5" FillColor="Color/Magenta"><Properties><AppliedFont type="string">Georgia</AppliedFont></Properties></ParagraphStyle>
    <ParagraphStyle Self="ParagraphStyle/Running Header" Name="Running Header" PointSize="9"><Properties><AppliedFont type="string">Georgia</AppliedFont></Properties></ParagraphStyle>
  </RootParagraphStyleGroup>
  <RootCharacterStyleGroup Self="u99">
    <CharacterStyle Self="CharacterStyle/$ID/[No character style]" Name="$ID/[No character style]"/>
    <CharacterStyle Self="CharacterStyle/AskSayBlue" Name="AskSayBlue" FontStyle="Bold" PointSize="11" FillColor="Color/Blue"/>
  </RootCharacterStyleGroup>
  <RootObjectStyleGroup Self="u9b">
    <ObjectStyle Self="ObjectStyle/$ID/[None]" Name="$ID/[None]"/>
    <ObjectStyle Self="ObjectStyle/$ID/[Normal Text Frame]" Name="$ID/[Normal Text Frame]"/>
    <ObjectStyle Self="ObjectStyle/$ID/[Normal Graphics Frame]" Name="$ID/[Normal Graphics Frame]"/>
    <ObjectStyle Self="ObjectStyle/Student Facing Task" Name="Student Facing Task" StrokeWeight="1" StrokeColor="Color/Black"/>
  </RootObjectStyleGroup>
  <RootTableStyleGroup Self="u9a">
    <TableStyle Self="TableStyle/$ID/[No table style]" Name="$ID/[No table style]"/>
    <TableStyle Self="TableStyle/Module Table" Name="Module Table"/>
  </RootTableStyleGroup>
  <RootCellStyleGroup Self="u9c">
    <CellStyle Self="CellStyle/$ID/[None]" Name="$ID/[None]"/>
  </RootCellStyleGroup>
</idPkg:Styles>"""
    prefs_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Preferences xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <DocumentPreference PageWidth="612" PageHeight="792"/>
  <MarginPreference Top="48" Bottom="48" Left="54" Right="54" ColumnCount="1" ColumnGutter="12"/>
</idPkg:Preferences>"""
    fonts_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Fonts xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <FontFamily Self="ff1" Name="Georgia"/>
</idPkg:Fonts>"""
    graphic_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Graphic xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <Color Self="Color/Black" Name="Black" Space="CMYK" ColorValue="0 0 0 100"/>
  <Color Self="Color/Magenta" Name="Magenta" Space="CMYK" ColorValue="0 100 0 0"/>
  <Color Self="Color/Blue" Name="Blue" Space="RGB" ColorValue="0 80 180"/>
</idPkg:Graphic>"""
    master_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:MasterSpread xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <MasterSpread Self="ub0" Name="A-Master" PageCount="1"><Page Self="ub1" Name="A" GeometricBounds="0 0 792 612"/></MasterSpread>
</idPkg:MasterSpread>"""
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/vnd.adobe.indesign-idml-package", compress_type=zipfile.ZIP_STORED)
        zf.writestr("Resources/Styles.xml", styles_xml)
        zf.writestr("Resources/Preferences.xml", prefs_xml)
        zf.writestr("Resources/Fonts.xml", fonts_xml)
        zf.writestr("Resources/Graphic.xml", graphic_xml)
        zf.writestr("MasterSpreads/MasterSpread_ub0.xml", master_xml)


def test_tg_unit1_checkbox_and_full_sequence(tmp_path: Path):
    tpl_path = tmp_path / "tg_tpl.idml"
    _build_tg_template(tpl_path)

    pdf_path = tmp_path / "unit1_tg.pdf"
    doc = fitz.open()
    p1 = doc.new_page(width=612, height=792)
    p1.insert_text((54, 80), "Grade 6 Unit 1: Ratios", fontsize=24, fontname="hebo")

    p2 = doc.new_page(width=612, height=792)
    p2.insert_text((54, 72), "- Understand equivalent ratios", fontsize=11, fontname="helv")
    p2.insert_text((54, 100), "Key Terms: ratio, equivalent ratio", fontsize=11, fontname="helv")
    p2.insert_text((54, 140), "Materials Needed", fontsize=14, fontname="hebo")
    x0, y0, cw, rh = 54, 160, 150, 22
    for r_i, row in enumerate([["Lesson", "Materials to Gather", "Materials to Copy"], ["Lesson 1", "Counters", ""]]):
        for c_i, val in enumerate(row):
            p2.draw_rect(fitz.Rect(x0 + c_i * cw, y0 + r_i * rh, x0 + (c_i + 1) * cw, y0 + (r_i + 1) * rh), color=(0.2, 0.2, 0.2), width=0.8)
            if val:
                p2.insert_text((x0 + c_i * cw + 4, y0 + r_i * rh + 15), val, fontsize=10, fontname="helv")

    p3 = doc.new_page(width=612, height=792)
    y = 60
    lines = [
        ("Section A: Introducing Ratios", 15, "hebo"),
        ("Lesson 1: What Are Ratios?", 15, "hebo"),
        ("Standards: 6.RP.A.1", 10.5, "helv"),
        ("Vocabulary: ratio", 10.5, "helv"),
        ("Student Facing Learning Goals", 13, "hebo"),
        ("- Let's compare quantities using ratios.", 10.5, "helv"),
        ("Warm-up: Number Talk (10 min)", 13, "hebo"),
        ("Instructional Routines: Notice and Wonder", 10.5, "helv"),
        ("Activity 1: Mixing Paint (15 min)", 13, "hebo"),
        ("Instructional Routines: Think Pair Share", 10.5, "helv"),
        ("ASK students how they know the ratios match.", 10.5, "helv"),
        ("Student Facing Task", 12, "hebo"),
        ("[x] Option A", 10.5, "helv"),
        ("[ ] Option B", 10.5, "helv"),
        ("Note for Evaluating Responses: Option A doubles both quantities.", 10.5, "helv"),
        ("Lesson Synthesis", 13, "hebo"),
        ("Cool-down", 13, "hebo"),
        ("Practice Problems", 13, "hebo"),
    ]
    for txt, sz, fn in lines:
        p3.insert_text((54, y), txt, fontsize=sz, fontname=fn)
        y += 28
    doc.save(str(pdf_path))
    doc.close()

    res = run_reconstruction_pipeline(pdf_path, tpl_path, tmp_path / "out_u1", document_mode="tg")
    rep = res["report"]
    tg_val = rep["tg_validation"]
    assert tg_val["passed"] is True, f"TG failures: {tg_val['failures']}"
    assert len(tg_val["rules"]) == 30
    assert rep["quality_checks"]["byte_identical_pass"] is True
    # TG-22 and TG-24 are pending_confirmation -> WARN severity per TG-30
    by_id = {r["rule_id"]: r for r in tg_val["rules"]}
    assert by_id["TG-22"]["severity"] == "WARN"
    assert by_id["TG-24"]["severity"] == "WARN"


def test_tg_unit2_merged_notes_and_unit3_no_vocab_duplicate_std(tmp_path: Path):
    tpl_path = tmp_path / "tg_tpl.idml"
    _build_tg_template(tpl_path)
    tpl_spec = analyze_template(tpl_path)
    catalog, _, _ = build_template_catalog(tpl_spec)
    cfg = load_tg_config()
    vcfg = load_validation_tg_config()

    # Unit 2: Two notes merged once with deduplicated sentence
    ir_u2 = DocumentIR(
        source_filename="unit2.pdf",
        page_count=2,
        pages=[
            PageIR(page_number=1, width_pt=612, height_pt=792, blocks=[
                DocumentBlock(block_id="b1", page_number=1, reading_order=1, role="title", bbox=BBox(x0=54, y0=60, x1=400, y1=90), text="Unit 2"),
            ]),
            PageIR(page_number=2, width_pt=612, height_pt=792, blocks=[
                DocumentBlock(block_id="b2", page_number=2, reading_order=1, role="list_item", bbox=BBox(x0=54, y0=60, x1=400, y1=80), text="- Explore rates."),
                DocumentBlock(block_id="b3", page_number=2, reading_order=2, role="heading_1", bbox=BBox(x0=54, y0=100, x1=400, y1=120), text="Lesson 1: Unit Rates"),
                DocumentBlock(block_id="b4", page_number=2, reading_order=3, role="paragraph", bbox=BBox(x0=54, y0=130, x1=400, y1=150), text="Vocabulary: rate"),
                DocumentBlock(block_id="b5", page_number=2, reading_order=4, role="heading_2", bbox=BBox(x0=54, y0=160, x1=400, y1=180), text="Activity 1: Comparing Speeds (15 min)"),
                DocumentBlock(block_id="b6", page_number=2, reading_order=5, role="paragraph", bbox=BBox(x0=54, y0=190, x1=400, y1=210), text="Instructional Routines: MLR1"),
                DocumentBlock(block_id="b7", page_number=2, reading_order=6, role="paragraph", bbox=BBox(x0=54, y0=220, x1=400, y1=240), text="Student Facing Task"),
                DocumentBlock(block_id="b8", page_number=2, reading_order=7, role="paragraph", bbox=BBox(x0=54, y0=250, x1=400, y1=270), text="Note for Evaluating Responses: Divide distance by time. Check units."),
                DocumentBlock(block_id="b9", page_number=2, reading_order=8, role="paragraph", bbox=BBox(x0=54, y0=280, x1=400, y1=300), text="Note for Evaluating Responses: Divide distance by time. Label the rate."),
            ]),
        ],
    )
    m2 = parse_tg_curriculum(ir_u2, cfg)
    notes = m2.sections[0].lessons[0].activities[0].tasks[0].notes
    assert len(notes) == 1
    assert notes[0].merged_text.count("Divide distance by time.") == 1
    v2 = validate_tg_rules(m2, ir_u2, tpl_spec, MatchPlan(), {"byte_identical_pass": True, "page_dimensions_match_template": True, "text_word_recall": 1.0}, catalog, cfg, vcfg)
    assert v2["passed"] is True

    # Unit 3: Duplicate standard across lessons (TG-20) + lesson with no vocabulary (TG-21 REVIEW)
    ir_u3 = DocumentIR(
        source_filename="unit3.pdf",
        page_count=2,
        pages=[
            PageIR(page_number=1, width_pt=612, height_pt=792, blocks=[
                DocumentBlock(block_id="u3_1", page_number=1, reading_order=1, role="title", bbox=BBox(x0=54, y0=60, x1=400, y1=90), text="Unit 3"),
            ]),
            PageIR(page_number=2, width_pt=612, height_pt=792, blocks=[
                DocumentBlock(block_id="u3_2", page_number=2, reading_order=1, role="list_item", bbox=BBox(x0=54, y0=60, x1=400, y1=80), text="- Compare decimals."),
                DocumentBlock(block_id="u3_3", page_number=2, reading_order=2, role="heading_1", bbox=BBox(x0=54, y0=100, x1=400, y1=120), text="Section A: Decimals"),
                DocumentBlock(block_id="u3_4", page_number=2, reading_order=3, role="heading_1", bbox=BBox(x0=54, y0=130, x1=400, y1=150), text="Lesson 1: Tenths"),
                DocumentBlock(block_id="u3_5", page_number=2, reading_order=4, role="paragraph", bbox=BBox(x0=54, y0=160, x1=400, y1=180), text="Standards: 6.NS.B.3, 6.NS.B.2"),
                DocumentBlock(block_id="u3_6", page_number=2, reading_order=5, role="heading_1", bbox=BBox(x0=54, y0=190, x1=400, y1=210), text="Lesson 2: Hundredths"),
                DocumentBlock(block_id="u3_7", page_number=2, reading_order=6, role="paragraph", bbox=BBox(x0=54, y0=220, x1=400, y1=240), text="Standards: 6.NS.B.3"),
            ]),
        ],
    )
    m3 = parse_tg_curriculum(ir_u3, cfg)
    assert m3.sections[0].standards == ["6.NS.B.2", "6.NS.B.3"]
    v3 = validate_tg_rules(m3, ir_u3, tpl_spec, MatchPlan(), {"byte_identical_pass": True, "page_dimensions_match_template": True, "text_word_recall": 1.0}, catalog, cfg, vcfg)
    assert any(r["rule_id"] == "TG-21" for r in v3["review_items"])


def test_tg_unit4_ocr_and_adversarial_cases(tmp_path: Path):
    tpl_path = tmp_path / "tg_tpl.idml"
    _build_tg_template(tpl_path)
    tpl_spec = analyze_template(tpl_path)
    catalog, _, _ = build_template_catalog(tpl_spec)
    cfg = load_tg_config()
    vcfg = load_validation_tg_config()

    # Unit 4: OCR scanned page + adversarial unchecked option in note + 0 learning goal items + scope mismatch
    ir_adv = DocumentIR(
        source_filename="unit4_ocr.pdf",
        page_count=2,
        pages=[
            PageIR(page_number=1, width_pt=612, height_pt=792, is_scanned=True, ocr_applied=True, blocks=[
                DocumentBlock(block_id="a1", page_number=1, reading_order=1, role="title", bbox=BBox(x0=54, y0=60, x1=400, y1=90), text="Unit 4"),
            ]),
            PageIR(page_number=2, width_pt=612, height_pt=792, blocks=[
                DocumentBlock(block_id="a2", page_number=2, reading_order=1, role="list_item", bbox=BBox(x0=54, y0=60, x1=400, y1=80), text="- OCR goal."),
                DocumentBlock(block_id="a3", page_number=2, reading_order=2, role="heading_1", bbox=BBox(x0=54, y0=100, x1=400, y1=120), text="Lesson 1: Percents"),
                DocumentBlock(block_id="a4", page_number=2, reading_order=3, role="heading_2", bbox=BBox(x0=54, y0=130, x1=400, y1=150), text="Student Facing Learning Goals"),
                DocumentBlock(block_id="a5", page_number=2, reading_order=4, role="heading_2", bbox=BBox(x0=54, y0=160, x1=400, y1=180), text="Activity 1: Grid (10 min)"),
                DocumentBlock(block_id="a6", page_number=2, reading_order=5, role="paragraph", bbox=BBox(x0=54, y0=190, x1=400, y1=210), text="Instructional Routines: MLR2"),
                DocumentBlock(block_id="a7", page_number=2, reading_order=6, role="paragraph", bbox=BBox(x0=54, y0=220, x1=400, y1=240), text="Student Facing Task"),
                DocumentBlock(block_id="a8", page_number=2, reading_order=7, role="paragraph", bbox=BBox(x0=54, y0=250, x1=400, y1=270), text="[x] ChoiceOne"),
                DocumentBlock(block_id="a9", page_number=2, reading_order=8, role="paragraph", bbox=BBox(x0=54, y0=280, x1=400, y1=300), text="[ ] ChoiceTwo"),
                DocumentBlock(block_id="a10", page_number=2, reading_order=9, role="paragraph", bbox=BBox(x0=54, y0=310, x1=400, y1=330), text="Note for Evaluating Responses: ChoiceTwo is tempting."),
            ]),
        ],
    )
    m_adv = parse_tg_curriculum(ir_adv, cfg, scope_and_sequence={"sections": 2, "lessons": 5})
    v_adv = validate_tg_rules(m_adv, ir_adv, tpl_spec, MatchPlan(), {"byte_identical_pass": True, "page_dimensions_match_template": True, "text_word_recall": 1.0}, catalog, cfg, vcfg)

    fail_ids = {f["rule_id"] for f in v_adv["failures"]}
    warn_ids = {w["rule_id"] for w in v_adv["warnings"]}
    rev_ids = {r["rule_id"] for r in v_adv["review_items"]}
    assert "TG-11" in fail_ids   # unchecked option leaked into note
    assert "TG-05" in fail_ids   # 0 learning-goal items
    assert "TG-07" in rev_ids    # 0 learning-goal items -> REVIEW
    assert "TG-02" in warn_ids   # scope_and_sequence mismatch -> WARN
    assert "OCR-CONF" in warn_ids  # scanned/OCR page flagged
