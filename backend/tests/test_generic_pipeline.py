from pathlib import Path
import zipfile

import fitz
import numpy as np
from PIL import Image

from app.pipeline.orchestrator import run_reconstruction_pipeline


def _build_generic_idml_template(
    path: Path,
    *,
    width: int = 612,
    height: int = 792,
    font_name: str = "Georgia",
    ty_offset: float = 0.0,
) -> None:
    styles_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Styles xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <RootParagraphStyleGroup Self="u98">
    <ParagraphStyle Self="ParagraphStyle/$ID/[No paragraph style]" Name="$ID/[No paragraph style]"/>
    <ParagraphStyle Self="ParagraphStyle/$ID/NormalParagraphStyle" Name="$ID/NormalParagraphStyle" PointSize="11"/>
    <ParagraphStyle Self="ParagraphStyle/Title" Name="Title" PointSize="22" SpaceAfter="10"><Properties><AppliedFont type="string">{font_name}</AppliedFont></Properties></ParagraphStyle>
    <ParagraphStyle Self="ParagraphStyle/Heading1" Name="Heading1" PointSize="16" SpaceAfter="6"><Properties><AppliedFont type="string">{font_name}</AppliedFont></Properties></ParagraphStyle>
    <ParagraphStyle Self="ParagraphStyle/Heading2" Name="Heading2" PointSize="13" SpaceAfter="4"><Properties><AppliedFont type="string">{font_name}</AppliedFont></Properties></ParagraphStyle>
    <ParagraphStyle Self="ParagraphStyle/Body" Name="Body" PointSize="10.5" SpaceAfter="6"><Properties><AppliedFont type="string">{font_name}</AppliedFont></Properties></ParagraphStyle>
    <ParagraphStyle Self="ParagraphStyle/Caption" Name="Caption" PointSize="9" SpaceAfter="4"><Properties><AppliedFont type="string">{font_name}</AppliedFont></Properties></ParagraphStyle>
  </RootParagraphStyleGroup>
  <RootCharacterStyleGroup Self="u99">
    <CharacterStyle Self="CharacterStyle/$ID/[No character style]" Name="$ID/[No character style]"/>
  </RootCharacterStyleGroup>
  <RootObjectStyleGroup Self="u9b">
    <ObjectStyle Self="ObjectStyle/$ID/[None]" Name="$ID/[None]"/>
    <ObjectStyle Self="ObjectStyle/$ID/[Normal Text Frame]" Name="$ID/[Normal Text Frame]"/>
    <ObjectStyle Self="ObjectStyle/$ID/[Normal Graphics Frame]" Name="$ID/[Normal Graphics Frame]"/>
  </RootObjectStyleGroup>
  <RootTableStyleGroup Self="u9a">
    <TableStyle Self="TableStyle/$ID/[No table style]" Name="$ID/[No table style]"/>
    <TableStyle Self="TableStyle/$ID/[Basic Table]" Name="$ID/[Basic Table]"/>
  </RootTableStyleGroup>
  <RootCellStyleGroup Self="u9c">
    <CellStyle Self="CellStyle/$ID/[None]" Name="$ID/[None]"/>
  </RootCellStyleGroup>
</idPkg:Styles>"""
    prefs_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Preferences xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <DocumentPreference PageWidth="{width}" PageHeight="{height}"/>
  <MarginPreference Top="48" Bottom="48" Left="54" Right="54" ColumnCount="1" ColumnGutter="12"/>
</idPkg:Preferences>"""
    fonts_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Fonts xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <FontFamily Self="ff1" Name="{font_name}"/>
</idPkg:Fonts>"""
    graphic_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Graphic xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <Color Self="Color/Black" Name="Black" Space="CMYK" ColorValue="0 0 0 100"/>
</idPkg:Graphic>"""
    master_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:MasterSpread xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <MasterSpread Self="ub0" Name="A-Master" PageCount="1"><Page Self="ub1" Name="A" GeometricBounds="0 0 {height} {width}" ItemTransform="1 0 0 1 0 {ty_offset}"/></MasterSpread>
</idPkg:MasterSpread>"""
    sample_spread = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Spread xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <Spread Self="tpl_spd" PageCount="1" BindingLocation="0" AllowPageShuffle="true" ShowMasterItems="true" ItemTransform="1 0 0 1 0 0">
    <Page Self="tpl_pg" Name="1" AppliedMaster="ub0" GeometricBounds="0 0 {height} {width}" ItemTransform="1 0 0 1 0 {ty_offset}">
      <MarginPreference Top="48" Bottom="48" Left="54" Right="54" ColumnCount="1" ColumnGutter="12"/>
    </Page>
    <TextFrame Self="tpl_sample_tf" ParentStory="tpl_sample_st" ContentType="TextType" ItemLayer="u305" AppliedObjectStyle="ObjectStyle/$ID/[Normal Text Frame]" PreviousTextFrame="n" NextTextFrame="n" ItemTransform="1 0 0 1 0 0">
      <Properties><PathGeometry><GeometryPathType PathOpen="false"><PathPointArray>
        <PathPointType Anchor="54 {54 + ty_offset}" LeftDirection="54 {54 + ty_offset}" RightDirection="54 {54 + ty_offset}"/>
        <PathPointType Anchor="54 {120 + ty_offset}" LeftDirection="54 {120 + ty_offset}" RightDirection="54 {120 + ty_offset}"/>
        <PathPointType Anchor="300 {120 + ty_offset}" LeftDirection="300 {120 + ty_offset}" RightDirection="300 {120 + ty_offset}"/>
        <PathPointType Anchor="300 {54 + ty_offset}" LeftDirection="300 {54 + ty_offset}" RightDirection="300 {54 + ty_offset}"/>
      </PathPointArray></GeometryPathType></PathGeometry></Properties>
    </TextFrame>
  </Spread>
</idPkg:Spread>"""
    container_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles><rootfile full-path="designmap.xml" media-type="text/xml"/></rootfiles>
</container>"""
    designmap_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<?aid style="50" type="document" readerVersion="6.0" featureSet="257" product="19.0(123)" ?>
<Document xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0" Self="d" ActiveLayer="u305" StoryList="tpl_sample_st">
  <Layer Self="u305" Name="Layer 1" Visible="true" Locked="false"/>
  <idPkg:Graphic src="Resources/Graphic.xml"/>
  <idPkg:Fonts src="Resources/Fonts.xml"/>
  <idPkg:Styles src="Resources/Styles.xml"/>
  <idPkg:Preferences src="Resources/Preferences.xml"/>
  <idPkg:MasterSpread src="MasterSpreads/MasterSpread_ub0.xml"/>
  <idPkg:Spread src="Spreads/Spread_tpl_spd.xml"/>
  <idPkg:Story src="Stories/Story_tpl_sample_st.xml"/>
</Document>"""
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/vnd.adobe.indesign-idml-package", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container_xml)
        zf.writestr("Resources/Styles.xml", styles_xml)
        zf.writestr("Resources/Preferences.xml", prefs_xml)
        zf.writestr("Resources/Fonts.xml", fonts_xml)
        zf.writestr("Resources/Graphic.xml", graphic_xml)
        zf.writestr("MasterSpreads/MasterSpread_ub0.xml", master_xml)
        zf.writestr("Spreads/Spread_tpl_spd.xml", sample_spread)
        zf.writestr("designmap.xml", designmap_xml)


def _assert_generic_validation(report: dict, mode: str) -> None:
    qc = report["quality_checks"]
    assert qc["byte_identical_pass"] is True
    assert qc["byte_identical_diffs"] == []
    assert qc["xml_syntax_errors_count"] == 0
    assert qc["overlapping_frames_count"] == 0
    assert qc["off_page_frames_count"] == 0
    assert qc["normal_style_uses_count"] == 0
    assert qc["duplicate_self_ids_count"] == 0
    assert qc["hairline_rectangles_count"] == 0
    assert qc["local_overrides_count"] == 0
    assert qc["text_word_recall"] >= 0.95
    if mode == "tg":
        assert qc["se_swatch_count"] == 0


def test_generic_text_only_worksheet_two_templates(tmp_path: Path):
    pdf_path = tmp_path / "text_only.pdf"
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    page.insert_text((54, 80), "Unit Overview Document", fontsize=22, fontname="hebo")
    page.insert_text((54, 130), "Section A: Key Concepts", fontsize=15, fontname="hebo")
    page.insert_textbox(fitz.Rect(54, 155, 550, 260), "Students explore proportional relationships across multiple representations.", fontsize=10.5, fontname="helv")
    doc.save(str(pdf_path))
    doc.close()

    tpl_letter = tmp_path / "tpl_letter.idml"
    _build_generic_idml_template(tpl_letter, width=612, height=792, font_name="Georgia", ty_offset=0.0)
    res_se_1 = run_reconstruction_pipeline(pdf_path, tpl_letter, tmp_path / "out_se_1", document_mode="se")
    _assert_generic_validation(res_se_1["report"], "se")
    res_tg_1 = run_reconstruction_pipeline(pdf_path, tpl_letter, tmp_path / "out_tg_1", document_mode="tg")
    _assert_generic_validation(res_tg_1["report"], "tg")

    tpl_a4 = tmp_path / "tpl_a4.idml"
    _build_generic_idml_template(tpl_a4, width=595, height=842, font_name="Helvetica", ty_offset=-421.0)
    res_se_2 = run_reconstruction_pipeline(pdf_path, tpl_a4, tmp_path / "out_se_2", document_mode="se")
    _assert_generic_validation(res_se_2["report"], "se")
    res_tg_2 = run_reconstruction_pipeline(pdf_path, tpl_a4, tmp_path / "out_tg_2", document_mode="tg")
    _assert_generic_validation(res_tg_2["report"], "tg")


def test_generic_table_worksheet(tmp_path: Path):
    pdf_path = tmp_path / "with_tables.pdf"
    tpl_path = tmp_path / "tpl.idml"
    _build_generic_idml_template(tpl_path)

    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    page.insert_text((54, 72), "Data Table Activity", fontsize=20, fontname="hebo")
    x0, y0, cw, rh = 54, 120, 120, 24
    grid = [["Item", "Cost", "Qty"], ["Apples", "2", "5"], ["Oranges", "3", ""]]
    for r_i, row in enumerate(grid):
        for c_i, val in enumerate(row):
            rx0 = x0 + c_i * cw
            ry0 = y0 + r_i * rh
            page.draw_rect(fitz.Rect(rx0, ry0, rx0 + cw, ry0 + rh), color=(0.3, 0.3, 0.3), width=0.8)
            if val:
                page.insert_text((rx0 + 6, ry0 + 16), val, fontsize=10, fontname="helv")
    doc.save(str(pdf_path))
    doc.close()

    res_se = run_reconstruction_pipeline(pdf_path, tpl_path, tmp_path / "out_se", document_mode="se")
    _assert_generic_validation(res_se["report"], "se")
    assert res_se["report"]["quality_checks"]["reconstructed_tables"] == 1
    assert res_se["report"]["quality_checks"]["reconstructed_table_cells"] == 9
    with zipfile.ZipFile(tmp_path / "out_se" / "final_document.idml", "r") as zf:
        stories_xml = "\n".join(zf.read(n).decode("utf-8") for n in zf.namelist() if n.startswith("Stories/"))
        assert "TopEdgeStrokeWeight" not in stories_xml
        assert "FillColor=" not in stories_xml


def test_generic_fractions_and_images_worksheet(tmp_path: Path):
    pdf_path = tmp_path / "fractions_images.pdf"
    tpl_path = tmp_path / "tpl.idml"
    _build_generic_idml_template(tpl_path)

    img_path = tmp_path / "diagram.png"
    arr = np.full((64, 96, 3), 140, dtype=np.uint8)
    Image.fromarray(arr).save(img_path)

    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    page.insert_text((54, 75), "Fraction Practice", fontsize=20, fontname="hebo")
    page.insert_text((54, 120), "Compute 12 3/4 plus 5 1/2.", fontsize=11, fontname="helv")
    page.insert_image(fitz.Rect(54, 160, 200, 260), filename=str(img_path))
    doc.save(str(pdf_path))
    doc.close()

    res_tg = run_reconstruction_pipeline(pdf_path, tpl_path, tmp_path / "out_tg", document_mode="tg")
    _assert_generic_validation(res_tg["report"], "tg")
    assert res_tg["report"]["quality_checks"]["placed_images"] >= 1


def test_template_sample_matching_by_role_and_look(tmp_path: Path):
    """Verify PDF items match template samples across spreads by role & look (not words) and copy exact frame/cell styles."""
    tpl_path = tmp_path / "rich_tpl.idml"
    styles_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Styles xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <RootParagraphStyleGroup Self="u98">
    <ParagraphStyle Self="ParagraphStyle/$ID/[No paragraph style]" Name="$ID/[No paragraph style]"/>
    <ParagraphStyle Self="ParagraphStyle/$ID/NormalParagraphStyle" Name="$ID/NormalParagraphStyle" PointSize="11"/>
    <ParagraphStyle Self="ParagraphStyle/Title" Name="Title" PointSize="22" FontStyle="Bold" SpaceAfter="10"><Properties><AppliedFont type="string">Georgia</AppliedFont></Properties></ParagraphStyle>
    <ParagraphStyle Self="ParagraphStyle/Body" Name="Body" PointSize="10.5" SpaceAfter="6"><Properties><AppliedFont type="string">Georgia</AppliedFont></Properties></ParagraphStyle>
  </RootParagraphStyleGroup>
  <RootCharacterStyleGroup Self="u99">
    <CharacterStyle Self="CharacterStyle/$ID/[No character style]" Name="$ID/[No character style]"/>
  </RootCharacterStyleGroup>
  <RootObjectStyleGroup Self="u9b">
    <ObjectStyle Self="ObjectStyle/$ID/[None]" Name="$ID/[None]"/>
    <ObjectStyle Self="ObjectStyle/$ID/[Normal Text Frame]" Name="$ID/[Normal Text Frame]"/>
    <ObjectStyle Self="ObjectStyle/$ID/[Normal Graphics Frame]" Name="$ID/[Normal Graphics Frame]"/>
    <ObjectStyle Self="ObjectStyle/SampleBox" Name="SampleBox" StrokeWeight="1" StrokeColor="Color/Black"/>
  </RootObjectStyleGroup>
  <RootTableStyleGroup Self="u9a">
    <TableStyle Self="TableStyle/$ID/[No table style]" Name="$ID/[No table style]"/>
    <TableStyle Self="TableStyle/SampleTable" Name="SampleTable"/>
  </RootTableStyleGroup>
  <RootCellStyleGroup Self="u9c">
    <CellStyle Self="CellStyle/$ID/[None]" Name="$ID/[None]"/>
    <CellStyle Self="CellStyle/HeaderShaded" Name="HeaderShaded"/>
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
</idPkg:Graphic>"""
    master_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:MasterSpread xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <MasterSpread Self="ub0" Name="A-Master" PageCount="1"><Page Self="ub1" Name="A" GeometricBounds="0 0 792 612"/></MasterSpread>
</idPkg:MasterSpread>"""
    spread_1 = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Spread xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <Spread Self="tpl_s1" PageCount="1" BindingLocation="0" ItemTransform="1 0 0 1 0 0">
    <Page Self="tpl_p1" Name="1" AppliedMaster="ub0" GeometricBounds="0 0 792 612" ItemTransform="1 0 0 1 0 0"/>
    <TextFrame Self="tpl_tf_title" ParentStory="tpl_st_title" AppliedObjectStyle="ObjectStyle/SampleBox" ItemTransform="1 0 0 1 0 0">
      <Properties><PathGeometry><GeometryPathType PathOpen="false"><PathPointArray>
        <PathPointType Anchor="54 54"/><PathPointType Anchor="54 90"/><PathPointType Anchor="500 90"/><PathPointType Anchor="500 54"/>
      </PathPointArray></GeometryPathType></PathGeometry></Properties>
      <TextFramePreference TextColumnCount="2" InsetSpacing="4 4 4 4" FirstBaselineOffset="AscentOffset" VerticalJustification="TopAlign"/>
    </TextFrame>
  </Spread>
</idPkg:Spread>"""
    spread_2 = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Spread xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <Spread Self="tpl_s2" PageCount="1" BindingLocation="0" ItemTransform="1 0 0 1 0 0">
    <Page Self="tpl_p2" Name="2" AppliedMaster="ub0" GeometricBounds="0 0 792 612" ItemTransform="1 0 0 1 0 0"/>
    <TextFrame Self="tpl_tf_tbl" ParentStory="tpl_st_tbl" AppliedObjectStyle="ObjectStyle/$ID/[Normal Text Frame]" ItemTransform="1 0 0 1 0 0">
      <Properties><PathGeometry><GeometryPathType PathOpen="false"><PathPointArray>
        <PathPointType Anchor="54 120"/><PathPointType Anchor="54 220"/><PathPointType Anchor="400 220"/><PathPointType Anchor="400 120"/>
      </PathPointArray></GeometryPathType></PathGeometry></Properties>
    </TextFrame>
  </Spread>
</idPkg:Spread>"""
    st_title = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Story xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <Story Self="tpl_st_title"><ParagraphStyleRange AppliedParagraphStyle="ParagraphStyle/Title"><CharacterStyleRange AppliedCharacterStyle="CharacterStyle/$ID/[No character style]"><Content>Completely Unrelated Template Words</Content></CharacterStyleRange></ParagraphStyleRange></Story>
</idPkg:Story>"""
    st_tbl = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Story xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <Story Self="tpl_st_tbl"><ParagraphStyleRange AppliedParagraphStyle="ParagraphStyle/Body"><CharacterStyleRange AppliedCharacterStyle="CharacterStyle/$ID/[No character style]"><Table Self="tpl_tbl" AppliedTableStyle="TableStyle/SampleTable" HeaderRowCount="1" BodyRowCount="1" ColumnCount="2"><Column Self="tc0" Name="0"/><Column Self="tc1" Name="1"/><Row Self="tr0" Name="0"/><Row Self="tr1" Name="1"/><Cell Self="tcell0" Name="0:0" AppliedCellStyle="CellStyle/HeaderShaded"><ParagraphStyleRange AppliedParagraphStyle="ParagraphStyle/Body"><CharacterStyleRange AppliedCharacterStyle="CharacterStyle/$ID/[No character style]"><Content>Col</Content></CharacterStyleRange></ParagraphStyleRange></Cell><Cell Self="tcell1" Name="0:1" AppliedCellStyle="CellStyle/$ID/[None]"><ParagraphStyleRange AppliedParagraphStyle="ParagraphStyle/Body"><CharacterStyleRange AppliedCharacterStyle="CharacterStyle/$ID/[No character style]"><Content>Val</Content></CharacterStyleRange></ParagraphStyleRange></Cell></Table></CharacterStyleRange></ParagraphStyleRange></Story>
</idPkg:Story>"""
    designmap = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<?aid style="50" type="document" readerVersion="6.0" featureSet="257" product="19.0(123)" ?>
<Document xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0" Self="d" ActiveLayer="u305" StoryList="tpl_st_title tpl_st_tbl">
  <Layer Self="u305" Name="Layer 1" Visible="true" Locked="false"/>
  <idPkg:Graphic src="Resources/Graphic.xml"/>
  <idPkg:Fonts src="Resources/Fonts.xml"/>
  <idPkg:Styles src="Resources/Styles.xml"/>
  <idPkg:Preferences src="Resources/Preferences.xml"/>
  <idPkg:MasterSpread src="MasterSpreads/MasterSpread_ub0.xml"/>
  <idPkg:Spread src="Spreads/Spread_tpl_s1.xml"/>
  <idPkg:Spread src="Spreads/Spread_tpl_s2.xml"/>
  <idPkg:Story src="Stories/Story_tpl_st_title.xml"/>
  <idPkg:Story src="Stories/Story_tpl_st_tbl.xml"/>
</Document>"""
    with zipfile.ZipFile(tpl_path, "w") as zf:
        zf.writestr("mimetype", "application/vnd.adobe.indesign-idml-package", compress_type=zipfile.ZIP_STORED)
        zf.writestr("Resources/Styles.xml", styles_xml)
        zf.writestr("Resources/Preferences.xml", prefs_xml)
        zf.writestr("Resources/Fonts.xml", fonts_xml)
        zf.writestr("Resources/Graphic.xml", graphic_xml)
        zf.writestr("MasterSpreads/MasterSpread_ub0.xml", master_xml)
        zf.writestr("Spreads/Spread_tpl_s1.xml", spread_1)
        zf.writestr("Spreads/Spread_tpl_s2.xml", spread_2)
        zf.writestr("Stories/Story_tpl_st_title.xml", st_title)
        zf.writestr("Stories/Story_tpl_st_tbl.xml", st_tbl)
        zf.writestr("designmap.xml", designmap)

    pdf_path = tmp_path / "science_review.pdf"
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    page.insert_text((54, 72), "Quarterly Science Review", fontsize=22, fontname="hebo")
    x0, y0, cw, rh = 54, 120, 120, 24
    for r_i, row in enumerate([["Trial", "Mass"], ["Alpha", "42"]]):
        for c_i, val in enumerate(row):
            page.draw_rect(fitz.Rect(x0 + c_i * cw, y0 + r_i * rh, x0 + (c_i + 1) * cw, y0 + (r_i + 1) * rh), color=(0.2, 0.2, 0.2), width=0.8)
            page.insert_text((x0 + c_i * cw + 6, y0 + r_i * rh + 16), val, fontsize=10, fontname="helv")
    doc.save(str(pdf_path))
    doc.close()

    out_dir = tmp_path / "out_rich"
    res = run_reconstruction_pipeline(pdf_path, tpl_path, out_dir, document_mode="se")
    _assert_generic_validation(res["report"], "se")
    assert (out_dir / "item_match_report.md").exists()
    assert len(res["report"]["item_match_report"]) >= 2

    with zipfile.ZipFile(out_dir / "final_document.idml", "r") as zf:
        spreads_xml = "\n".join(zf.read(n).decode("utf-8") for n in zf.namelist() if n.startswith("Spreads/"))
        stories_xml = "\n".join(zf.read(n).decode("utf-8") for n in zf.namelist() if n.startswith("Stories/"))
        assert "ObjectStyle/SampleBox" in spreads_xml
        assert 'TextColumnCount="2"' in spreads_xml
        assert 'InsetSpacing="4 4 4 4"' in spreads_xml
        assert "TableStyle/SampleTable" in stories_xml
        assert "CellStyle/HeaderShaded" in stories_xml


def test_control_char_sanitization_and_curved_border(tmp_path: Path):
    """Ensure XML-illegal control chars (e.g. 0x08) are stripped and curved-corner boxes / page borders render."""
    tpl_path = tmp_path / "tpl.idml"
    _build_generic_idml_template(tpl_path)

    pdf_path = tmp_path / "ctrl_curved.pdf"
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    page.insert_text((54, 72), "Unit\x08 Overview", fontsize=22, fontname="hebo")
    # Page border
    page.draw_rect(fitz.Rect(12, 12, 600, 780), color=(0.1, 0.1, 0.1), width=1.0)
    # Curved-corner callout shape (Bezier curves + lines)
    sh = page.new_shape()
    sh.draw_line((60, 120), (180, 120))
    sh.draw_bezier((180, 120), (190, 120), (190, 130), (190, 130))
    sh.draw_line((190, 130), (190, 160))
    sh.draw_bezier((190, 160), (190, 170), (180, 170), (180, 170))
    sh.draw_line((180, 170), (60, 170))
    sh.draw_bezier((60, 170), (50, 170), (50, 160), (50, 160))
    sh.draw_line((50, 160), (50, 130))
    sh.draw_bezier((50, 130), (50, 120), (60, 120), (60, 120))
    sh.finish(fill=(0.75, 0.89, 0.89), color=(0.2, 0.2, 0.2), width=0.8)
    sh.commit()
    doc.save(str(pdf_path))
    doc.close()

    out_dir = tmp_path / "out_ctrl"
    res = run_reconstruction_pipeline(pdf_path, tpl_path, out_dir, document_mode="se")
    _assert_generic_validation(res["report"], "se")
    with zipfile.ZipFile(out_dir / "final_document.idml", "r") as zf:
        spreads_xml = "\n".join(zf.read(n).decode("utf-8") for n in zf.namelist() if n.startswith("Spreads/"))
        assert "RoundedCorner" in spreads_xml
