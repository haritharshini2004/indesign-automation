from pathlib import Path
import zipfile

from app.pipeline.content_matcher import MatchPlan, _match_against_template_snippets
from app.pipeline.ir import BBox, DocumentBlock, DocumentIR, PageIR
from app.pipeline.list_utils import normalize_for_match, strip_list_markers
from app.pipeline.template_analyzer import analyze_template
from app.pipeline.template_fill import fill_template_idml


def test_strip_and_normalize_list_markers():
    cases = [
        ("• The system must be accessible", "The system must be accessible"),
        ("● Item one", "Item one"),
        ("○ Item two", "Item two"),
        ("▪ Item three", "Item three"),
        ("– Dashed item", "Dashed item"),
        ("- Hyphen item", "Hyphen item"),
        ("1. First step", "First step"),
        ("1) Second step", "Second step"),
        ("(a) Sub-item alpha", "Sub-item alpha"),
        ("(i) Roman sub-item", "Roman sub-item"),
        ("Item with trailing bullet •", "Item with trailing bullet"),
    ]
    for raw, expected in cases:
        assert strip_list_markers(raw) == expected
        assert normalize_for_match(raw) == expected.lower()

    # Meaningful symbols/numbers in content must never be stripped
    preserved = [
        "-5 degrees below zero",
        "1.5 cups of water",
        "(x + 1) squared",
        "I have two apples",
        "a fraction of the total",
    ]
    for txt in preserved:
        assert strip_list_markers(txt) == txt


def test_snippet_matching_ignores_list_markers():
    snippets = [
        {
            "role": "list_item",
            "text": "The system must be accessible",
            "style_id": "ParagraphStyle/Bullets",
            "style_name": "Bullets",
        }
    ]
    role, matched_txt, style_id, style_name = _match_against_template_snippets(
        "• The system must be accessible", snippets
    )
    assert style_id == "ParagraphStyle/Bullets"
    assert style_name == "Bullets"
    assert matched_txt == "The system must be accessible"


def test_se_and_tg_preserve_template_list_formatting(tmp_path: Path):
    styles_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Styles xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <RootParagraphStyleGroup Self="u98">
    <ParagraphStyle Self="ParagraphStyle/$ID/[No paragraph style]" Name="$ID/[No paragraph style]"/>
    <ParagraphStyle Self="ParagraphStyle/$ID/NormalParagraphStyle" Name="$ID/NormalParagraphStyle" PointSize="11"/>
    <ParagraphStyle Self="ParagraphStyle/Bullets" Name="Bullets" PointSize="10.5" LeftIndent="18" FirstLineIndent="-12" SpaceAfter="4" BulletsAndNumberingListType="BulletList">
      <Properties><AppliedFont type="string">Georgia</AppliedFont></Properties>
    </ParagraphStyle>
  </RootParagraphStyleGroup>
  <RootCharacterStyleGroup Self="u99">
    <CharacterStyle Self="CharacterStyle/$ID/[No character style]" Name="$ID/[No character style]"/>
  </RootCharacterStyleGroup>
  <RootObjectStyleGroup Self="u9b">
    <ObjectStyle Self="ObjectStyle/$ID/[None]" Name="$ID/[None]"/>
    <ObjectStyle Self="ObjectStyle/$ID/[Normal Text Frame]" Name="$ID/[Normal Text Frame]"/>
  </RootObjectStyleGroup>
  <RootTableStyleGroup Self="u9a">
    <TableStyle Self="TableStyle/$ID/[No table style]" Name="$ID/[No table style]"/>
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
</idPkg:Graphic>"""
    master_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:MasterSpread xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <MasterSpread Self="ub0" Name="A-Master" PageCount="1"><Page Self="ub1" Name="A" GeometricBounds="0 0 792 612"/></MasterSpread>
</idPkg:MasterSpread>"""
    designmap = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Document xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0" Self="d" StoryList="u100">
  <idPkg:Graphic src="Resources/Graphic.xml"/>
  <idPkg:Styles src="Resources/Styles.xml"/>
  <idPkg:Preferences src="Resources/Preferences.xml"/>
  <idPkg:MasterSpread src="MasterSpreads/MasterSpread_ub0.xml"/>
  <idPkg:Spread src="Spreads/Spread_s1.xml"/>
  <idPkg:Story src="Stories/Story_u100.xml"/>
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
    story1 = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Story xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <Story Self="u100">
    <ParagraphStyleRange AppliedParagraphStyle="ParagraphStyle/Bullets">
      <CharacterStyleRange AppliedCharacterStyle="CharacterStyle/$ID/[No character style]"><Content>The system must be accessible</Content><Br/></CharacterStyleRange>
    </ParagraphStyleRange>
  </Story>
</idPkg:Story>"""

    tpl_path = tmp_path / "list_tpl.idml"
    with zipfile.ZipFile(tpl_path, "w") as zf:
        zf.writestr("mimetype", "application/vnd.adobe.indesign-idml-package", compress_type=zipfile.ZIP_STORED)
        zf.writestr("Resources/Styles.xml", styles_xml)
        zf.writestr("Resources/Preferences.xml", prefs_xml)
        zf.writestr("Resources/Graphic.xml", graphic_xml)
        zf.writestr("MasterSpreads/MasterSpread_ub0.xml", master_xml)
        zf.writestr("designmap.xml", designmap)
        zf.writestr("Spreads/Spread_s1.xml", spread1)
        zf.writestr("Stories/Story_u100.xml", story1)

    tpl_spec = analyze_template(tpl_path)
    doc_ir = DocumentIR(
        source_filename="list_input.pdf",
        page_count=1,
        pages=[
            PageIR(
                page_number=1,
                width_pt=612,
                height_pt=792,
                blocks=[
                    DocumentBlock(
                        block_id="b1",
                        page_number=1,
                        reading_order=1,
                        role="list_item",
                        bbox=BBox(x0=54, y0=60, x1=400, y1=80),
                        text="• The system must be accessible",
                    )
                ],
            )
        ],
    )

    for mode in ("se", "tg"):
        out_idml = tmp_path / f"out_{mode}.idml"
        out_path, _, fill_rep = fill_template_idml(
            doc_ir=doc_ir,
            template=tpl_spec,
            match_plan=MatchPlan(),
            stream_blocks=doc_ir.pages[0].blocks,
            output_idml_path=out_idml,
            mode=mode,
        )
        assert out_path is not None and out_path.exists()
        assert len(fill_rep.matched) == 1
        with zipfile.ZipFile(out_path) as zf:
            st_xml = zf.read("Stories/Story_u100.xml").decode("utf-8")
            assert 'AppliedParagraphStyle="ParagraphStyle/Bullets"' in st_xml
            assert "<Content>The system must be accessible</Content>" in st_xml
            assert "•" not in st_xml
            # Template Styles.xml (including BulletsAndNumberingListType="BulletList") preserved byte-for-byte
            assert zf.read("Resources/Styles.xml") == styles_xml.encode("utf-8")
