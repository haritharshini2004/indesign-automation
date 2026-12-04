from pathlib import Path
import zipfile

import fitz
from fastapi.testclient import TestClient

from app.main import app
from app.pipeline.ir import BBox, DocumentBlock, DocumentIR, PageIR, ParagraphStyleSpec, TemplateSpec
from app.pipeline.tg_automation import detect_tg_profile, merge_tg_inputs, normalize_tg_ir


def _make_minimal_tg_idml(path: Path) -> None:
    styles_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Styles xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <RootParagraphStyleGroup Self="u98">
    <ParagraphStyle Self="ParagraphStyle/$ID/[No paragraph style]" Name="$ID/[No paragraph style]"/>
    <ParagraphStyle Self="ParagraphStyle/$ID/NormalParagraphStyle" Name="$ID/NormalParagraphStyle" PointSize="11"/>
    <ParagraphStyle Self="ParagraphStyle/Kiddom_Lesson Title" Name="Kiddom_Lesson Title" PointSize="20" FontStyle="Bold"><Properties><AppliedFont type="string">Georgia</AppliedFont></Properties></ParagraphStyle>
    <ParagraphStyle Self="ParagraphStyle/Kiddom_Header" Name="Kiddom_Header" PointSize="15" FontStyle="Bold"><Properties><AppliedFont type="string">Georgia</AppliedFont></Properties></ParagraphStyle>
    <ParagraphStyle Self="ParagraphStyle/Kiddom_Header_2nd" Name="Kiddom_Header_2nd" PointSize="13" FontStyle="Bold"><Properties><AppliedFont type="string">Georgia</AppliedFont></Properties></ParagraphStyle>
    <ParagraphStyle Self="ParagraphStyle/Kiddom_BodyText with space" Name="Kiddom_BodyText with space" PointSize="10.5"><Properties><AppliedFont type="string">Georgia</AppliedFont></Properties></ParagraphStyle>
    <ParagraphStyle Self="ParagraphStyle/Kiddom_NER_Text " Name="Kiddom_NER_Text " PointSize="10.5" FillColor="Color/Magenta"><Properties><AppliedFont type="string">Georgia</AppliedFont></Properties></ParagraphStyle>
  </RootParagraphStyleGroup>
  <RootCharacterStyleGroup Self="u99">
    <CharacterStyle Self="CharacterStyle/$ID/[No character style]" Name="$ID/[No character style]"/>
    <CharacterStyle Self="CharacterStyle/Ask/Say" Name="Ask/Say" FontStyle="Bold" PointSize="11" FillColor="Color/Blue"/>
  </RootCharacterStyleGroup>
  <RootObjectStyleGroup Self="u9b">
    <ObjectStyle Self="ObjectStyle/$ID/[None]" Name="$ID/[None]"/>
    <ObjectStyle Self="ObjectStyle/$ID/[Normal Text Frame]" Name="$ID/[Normal Text Frame]"/>
  </RootObjectStyleGroup>
  <RootTableStyleGroup Self="u9a">
    <TableStyle Self="TableStyle/$ID/[No table style]" Name="$ID/[No table style]"/>
    <TableStyle Self="TableStyle/$ID/[Basic Table]" Name="$ID/[Basic Table]"/>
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
        zf.writestr("Resources/Graphic.xml", graphic_xml)
        zf.writestr("MasterSpreads/MasterSpread_ub0.xml", master_xml)


def test_detect_tg_profile_families():
    tx_spec = TemplateSpec(
        source_filename="tx.idml",
        source_format="idml",
        extraction_method="idml_xml",
        paragraph_styles=[ParagraphStyleSpec(self_id="ParagraphStyle/Kiddom_BodyText", name="Kiddom_BodyText")],
    )
    assert detect_tg_profile(tx_spec)["id"] == "tx_im_te"

    ga_spec = TemplateSpec(
        source_filename="ga.idml",
        source_format="idml",
        extraction_method="idml_xml",
        paragraph_styles=[ParagraphStyleSpec(self_id="ParagraphStyle/Tabs:H3 - Warm Up", name="Tabs:H3 - Warm Up")],
    )
    assert detect_tg_profile(ga_spec)["id"] == "ga_im_tg"

    ca_spec = TemplateSpec(
        source_filename="ca.idml",
        source_format="idml",
        extraction_method="idml_xml",
        paragraph_styles=[ParagraphStyleSpec(self_id="ParagraphStyle/Body:Body", name="Body:Body")],
    )
    assert detect_tg_profile(ca_spec)["id"] == "ca_el_tg"


def test_merge_tg_inputs_and_normalize(tmp_path: Path):
    p1 = tmp_path / "02_Lesson.pdf"
    p2 = tmp_path / "01_Intro.pdf"
    for p, txt in [(p1, "Warm-up: Algebra Talk"), (p2, "Section A")]:
        d = fitz.open()
        pg = d.new_page()
        pg.insert_text((54, 72), txt)
        d.save(str(p))
        d.close()

    merged, manifest = merge_tg_inputs([p1, p2], work_dir=tmp_path / "m", sort_naturally=True)
    assert merged.exists()
    assert [m["filename"] for m in manifest] == ["01_Intro.pdf", "02_Lesson.pdf"]

    ir = DocumentIR(
        source_filename="test.pdf",
        page_count=1,
        pages=[
            PageIR(
                page_number=1,
                width_pt=612,
                height_pt=792,
                blocks=[
                    DocumentBlock(block_id="b1", page_number=1, reading_order=1, role="heading_2", bbox=BBox(x0=54, y0=60, x1=400, y1=80), text="1.1: Warm-up - Algebra"),
                    DocumentBlock(block_id="b2", page_number=1, reading_order=2, role="paragraph", bbox=BBox(x0=54, y0=90, x1=400, y1=110), text="Students will have a text field to enter their response."),
                    DocumentBlock(block_id="b3", page_number=1, reading_order=3, role="heading_2", bbox=BBox(x0=54, y0=120, x1=400, y1=140), text="Lesson Synthesis"),
                    DocumentBlock(block_id="b4", page_number=1, reading_order=4, role="heading_3", bbox=BBox(x0=54, y0=150, x1=400, y1=170), text="Student Facing Task"),
                ],
            )
        ],
    )
    norm_ir, changes = normalize_tg_ir(ir, apply_rules=True)
    texts = [b.text for b in norm_ir.pages[0].blocks]
    assert "1.1: Warm-Up - Algebra" in texts
    assert "Lesson Synthesis (5 min)" in texts
    assert "Student-Facing Task" in texts
    assert not any("text field" in t for t in texts)
    assert len(changes) >= 4


def test_tg_api_endpoints(tmp_path: Path):
    client = TestClient(app)

    rules_resp = client.get("/api/tg/rules")
    assert rules_resp.status_code == 200
    assert "TG-01" in rules_resp.json()["rules"]

    pdf_a = tmp_path / "01_Check.pdf"
    pdf_b = tmp_path / "02_Warmup.pdf"
    for p, txt in [(pdf_a, "Grade 6.1 Check Your Readiness (A)"), (pdf_b, "1.1: Warm-up - Algebra Talk")]:
        d = fitz.open()
        pg = d.new_page()
        pg.insert_text((54, 72), txt, fontsize=14)
        d.save(str(p))
        d.close()

    tpl = tmp_path / "tx_tpl.idml"
    _make_minimal_tg_idml(tpl)

    with pdf_a.open("rb") as fa, pdf_b.open("rb") as fb, tpl.open("rb") as ft:
        resp = client.post(
            "/api/tg/jobs",
            files=[
                ("input_files", (pdf_a.name, fa, "application/pdf")),
                ("input_files", (pdf_b.name, fb, "application/pdf")),
                ("template_file", (tpl.name, ft, "application/octet-stream")),
            ],
            data={"tg_profile": "auto", "apply_tg_rules": "true", "sort_inputs": "true"},
        )
    assert resp.status_code == 200
    job_id = resp.json()["id"]

    job_resp = client.get(f"/api/jobs/{job_id}")
    assert job_resp.status_code == 200
    assert job_resp.json()["status"] in ("queued", "processing", "completed")


def test_template_fill_prunes_empty_spreads_and_places_new_objects(tmp_path: Path):
    """Verify empty spreads/paragraphs are pruned and extra images/tables are placed inline."""
    from app.pipeline.content_matcher import MatchPlan
    from app.pipeline.ir import ImageIR, TableCellIR, TableIR
    from app.pipeline.template_analyzer import analyze_template
    from app.pipeline.template_fill import fill_template_idml

    tpl_path = tmp_path / "multi_spread_tpl.idml"
    # Build a 2-spread IDML where Spread 2 has a frame whose story has no matched content
    _make_minimal_tg_idml(tpl_path)
    designmap = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Document xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0" Self="d" StoryList="u100 u200">
  <idPkg:Graphic src="Resources/Graphic.xml"/>
  <idPkg:Fonts src="Resources/Fonts.xml"/>
  <idPkg:Styles src="Resources/Styles.xml"/>
  <idPkg:Preferences src="Resources/Preferences.xml"/>
  <idPkg:MasterSpread src="MasterSpreads/MasterSpread_ub0.xml"/>
  <idPkg:Spread src="Spreads/Spread_s1.xml"/>
  <idPkg:Spread src="Spreads/Spread_s2.xml"/>
  <idPkg:Story src="Stories/Story_u100.xml"/>
  <idPkg:Story src="Stories/Story_u200.xml"/>
</Document>"""
    spread1 = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Spread xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <Spread Self="s1" PageCount="1">
    <Page Self="p1" Name="1" GeometricBounds="0 0 792 612" ItemTransform="1 0 0 1 0 0"/>
    <TextFrame Self="tf1" ParentStory="u100" ItemTransform="1 0 0 1 0 0">
      <Properties><PathGeometry><GeometryPathType PathOpen="false"><PathPointArray>
        <PathPointType Anchor="54 54"/><PathPointType Anchor="54 738"/><PathPointType Anchor="558 738"/><PathPointType Anchor="558 54"/>
      </PathPointArray></GeometryPathType></PathGeometry></Properties>
    </TextFrame>
  </Spread>
</idPkg:Spread>"""
    spread2 = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Spread xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <Spread Self="s2" PageCount="1">
    <Page Self="p2" Name="2" GeometricBounds="0 0 792 612" ItemTransform="1 0 0 1 0 0"/>
    <TextFrame Self="tf2" ParentStory="u200" ItemTransform="1 0 0 1 0 0">
      <Properties><PathGeometry><GeometryPathType PathOpen="false"><PathPointArray>
        <PathPointType Anchor="54 54"/><PathPointType Anchor="54 738"/><PathPointType Anchor="558 738"/><PathPointType Anchor="558 54"/>
      </PathPointArray></GeometryPathType></PathGeometry></Properties>
    </TextFrame>
  </Spread>
</idPkg:Spread>"""
    story1 = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Story xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <Story Self="u100">
    <ParagraphStyleRange AppliedParagraphStyle="ParagraphStyle/Kiddom_Lesson Title">
      <CharacterStyleRange AppliedCharacterStyle="CharacterStyle/$ID/[No character style]"><Content>Template Title</Content><Br/></CharacterStyleRange>
    </ParagraphStyleRange>
  </Story>
</idPkg:Story>"""
    story2 = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Story xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <Story Self="u200">
    <ParagraphStyleRange AppliedParagraphStyle="ParagraphStyle/Kiddom_BodyText with space">
      <CharacterStyleRange AppliedCharacterStyle="CharacterStyle/$ID/[No character style]"><Content>Unused Template Placeholder</Content><Br/></CharacterStyleRange>
    </ParagraphStyleRange>
  </Story>
</idPkg:Story>"""
    with zipfile.ZipFile(tpl_path, "a") as zf:
        zf.writestr("designmap.xml", designmap)
        zf.writestr("Spreads/Spread_s1.xml", spread1)
        zf.writestr("Spreads/Spread_s2.xml", spread2)
        zf.writestr("Stories/Story_u100.xml", story1)
        zf.writestr("Stories/Story_u200.xml", story2)

    # Create a tiny PNG image
    from PIL import Image
    img_path = tmp_path / "extra_fig.png"
    Image.new("RGB", (60, 40), (120, 180, 220)).save(img_path)

    doc_ir = DocumentIR(
        source_filename="lesson1.pdf",
        page_count=1,
        pages=[
            PageIR(
                page_number=1,
                width_pt=612,
                height_pt=792,
                blocks=[
                    DocumentBlock(block_id="b1", page_number=1, reading_order=1, role="title", bbox=BBox(x0=54, y0=54, x1=400, y1=80), text="Grade 6.1 Check Your Readiness"),
                    DocumentBlock(
                        block_id="b2", page_number=1, reading_order=2, role="image",
                        bbox=BBox(x0=54, y0=100, x1=174, y1=180),
                        image=ImageIR(asset_id="img1", file_path=str(img_path), ext="png", pixel_width=60, pixel_height=40),
                    ),
                    DocumentBlock(
                        block_id="b3", page_number=1, reading_order=3, role="table",
                        bbox=BBox(x0=54, y0=200, x1=400, y1=260),
                        table=TableIR(rows=1, cols=2, cells=[TableCellIR(row=0, col=0, text="A"), TableCellIR(row=0, col=1, text="B")]),
                    ),
                ],
            )
        ],
    )
    tpl_spec = analyze_template(tpl_path)
    out_idml = tmp_path / "out.idml"
    out_path, _, fill_rep = fill_template_idml(
        doc_ir=doc_ir,
        template=tpl_spec,
        match_plan=MatchPlan(),
        stream_blocks=doc_ir.pages[0].blocks,
        output_idml_path=out_idml,
        mode="tg",
    )
    assert out_path is not None and out_path.exists()
    assert not fill_rep.unplaced

    with zipfile.ZipFile(out_path) as zf:
        names = zf.namelist()
        assert "Spreads/Spread_s1.xml" in names
        assert "Spreads/Spread_s2.xml" not in names  # empty spread pruned
        assert "Links/extra_fig.png" in names
        s1_xml = zf.read("Stories/Story_u100.xml").decode("utf-8")
        assert "Grade 6.1 Check Your Readiness" in s1_xml
        assert "<Image " in s1_xml
        assert "<Table " in s1_xml


def test_tg_continuous_flow_magenta_asksay_taskbox_and_asc_standards(tmp_path: Path):
    """Verify magenta answers, blue ASK/SAY cues, bordered Student-Facing Task box, and ASC standards."""
    from app.pipeline.content_matcher import MatchPlan
    from app.pipeline.template_analyzer import analyze_template
    from app.pipeline.template_fill import fill_template_idml
    from app.pipeline.tg_automation import discover_template_tg_roles

    tpl_path = tmp_path / "tg_roles_tpl.idml"
    _make_minimal_tg_idml(tpl_path)
    designmap = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Document xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0" Self="d" StoryList="u100 u200">
  <idPkg:Graphic src="Resources/Graphic.xml"/>
  <idPkg:Fonts src="Resources/Fonts.xml"/>
  <idPkg:Styles src="Resources/Styles.xml"/>
  <idPkg:Preferences src="Resources/Preferences.xml"/>
  <idPkg:MasterSpread src="MasterSpreads/MasterSpread_ub0.xml"/>
  <idPkg:Spread src="Spreads/Spread_s1.xml"/>
  <idPkg:Spread src="Spreads/Spread_s2.xml"/>
  <idPkg:Story src="Stories/Story_u100.xml"/>
  <idPkg:Story src="Stories/Story_u200.xml"/>
</Document>"""
    spread1 = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Spread xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <Spread Self="s1" PageCount="1">
    <Page Self="p1" Name="1" GeometricBounds="0 0 792 612" ItemTransform="1 0 0 1 0 0"/>
    <TextFrame Self="tf1" ParentStory="u100" ItemTransform="1 0 0 1 0 0">
      <Properties><PathGeometry><GeometryPathType PathOpen="false"><PathPointArray>
        <PathPointType Anchor="54 54"/><PathPointType Anchor="54 738"/><PathPointType Anchor="558 738"/><PathPointType Anchor="558 54"/>
      </PathPointArray></GeometryPathType></PathGeometry></Properties>
    </TextFrame>
  </Spread>
</idPkg:Spread>"""
    spread2 = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Spread xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <Spread Self="s2" PageCount="1">
    <Page Self="p2" Name="2" GeometricBounds="0 0 792 612" ItemTransform="1 0 0 1 0 0"/>
    <TextFrame Self="tf2" ParentStory="u200" ItemTransform="1 0 0 1 0 0">
      <Properties><PathGeometry><GeometryPathType PathOpen="false"><PathPointArray>
        <PathPointType Anchor="54 54"/><PathPointType Anchor="54 738"/><PathPointType Anchor="558 738"/><PathPointType Anchor="558 54"/>
      </PathPointArray></GeometryPathType></PathGeometry></Properties>
    </TextFrame>
  </Spread>
</idPkg:Spread>"""
    story1 = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Story xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <Story Self="u100">
    <ParagraphStyleRange AppliedParagraphStyle="ParagraphStyle/Kiddom_BodyText with space">
      <CharacterStyleRange AppliedCharacterStyle="CharacterStyle/$ID/[No character style]"><Content>Body slot</Content><Br/></CharacterStyleRange>
    </ParagraphStyleRange>
  </Story>
</idPkg:Story>"""
    story2 = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Story xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <Story Self="u200">
    <ParagraphStyleRange AppliedParagraphStyle="ParagraphStyle/Kiddom_Lesson Title">
      <CharacterStyleRange AppliedCharacterStyle="CharacterStyle/$ID/[No character style]"><Content>Sample Title</Content><Br/></CharacterStyleRange>
    </ParagraphStyleRange>
  </Story>
</idPkg:Story>"""
    with zipfile.ZipFile(tpl_path, "a") as zf:
        zf.writestr("designmap.xml", designmap)
        zf.writestr("Spreads/Spread_s1.xml", spread1)
        zf.writestr("Spreads/Spread_s2.xml", spread2)
        zf.writestr("Stories/Story_u100.xml", story1)
        zf.writestr("Stories/Story_u200.xml", story2)
        roles = discover_template_tg_roles(zf.read("Resources/Styles.xml"), zf.read("Resources/Graphic.xml"))
    assert roles["magenta_answer_style"] == "ParagraphStyle/Kiddom_NER_Text "
    assert roles["ask_say_char_style"] == "CharacterStyle/Ask/Say"

    ir = DocumentIR(
        source_filename="lesson1.pdf",
        page_count=1,
        pages=[
            PageIR(
                page_number=1,
                width_pt=612,
                height_pt=792,
                blocks=[
                    DocumentBlock(block_id="b1", page_number=1, reading_order=1, role="paragraph", bbox=BBox(x0=54, y0=54, x1=400, y1=72), text="Standards: 6.RP.A.1, 6.EE.A.1, 6.EE.A.2"),
                    DocumentBlock(block_id="b2", page_number=1, reading_order=2, role="paragraph", bbox=BBox(x0=54, y0=80, x1=400, y1=100), text='ASK: "How do you know?"'),
                    DocumentBlock(block_id="b3", page_number=1, reading_order=3, role="heading_3", bbox=BBox(x0=54, y0=110, x1=400, y1=130), text="Student-Facing Task"),
                    DocumentBlock(block_id="b4", page_number=1, reading_order=4, role="paragraph", bbox=BBox(x0=54, y0=135, x1=400, y1=155), text="Write an expression for the area."),
                    DocumentBlock(block_id="b5", page_number=1, reading_order=5, role="heading_3", bbox=BBox(x0=54, y0=165, x1=400, y1=185), text="Note for Evaluating Responses"),
                    DocumentBlock(block_id="b6", page_number=1, reading_order=6, role="paragraph", bbox=BBox(x0=54, y0=190, x1=400, y1=210), text="Sample response: 6x"),
                ],
            )
        ],
    )
    norm_ir, _ = normalize_tg_ir(ir, apply_rules=True)
    assert norm_ir.pages[0].blocks[0].text == "Standards: 6.EE.A.1, 6.EE.A.2, 6.RP.A.1"

    tpl_spec = analyze_template(tpl_path)
    out_idml = tmp_path / "out_tg.idml"
    out_path, _, _ = fill_template_idml(
        doc_ir=norm_ir,
        template=tpl_spec,
        match_plan=MatchPlan(),
        stream_blocks=norm_ir.pages[0].blocks,
        output_idml_path=out_idml,
        mode="tg",
    )
    assert out_path is not None and out_path.exists()
    with zipfile.ZipFile(out_path) as zf:
        s1_xml = zf.read("Stories/Story_u100.xml").decode("utf-8")
        assert 'AppliedCharacterStyle="CharacterStyle/Ask/Say"' in s1_xml
        assert 'AppliedParagraphStyle="ParagraphStyle/Kiddom_NER_Text "' in s1_xml
        assert 'TopEdgeStrokeWeight="1"' in s1_xml
        assert "Student-Facing Task" in s1_xml
        assert "Spreads/Spread_s2.xml" not in zf.namelist()
