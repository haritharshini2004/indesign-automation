import hashlib
import json
import re
import zipfile
from pathlib import Path

import fitz
import pytest

from app.pipeline.orchestrator import run_reconstruction_pipeline
from tests.test_generic_pipeline import _build_generic_idml_template


def _make_template(tmp: Path, with_table: bool = False) -> Path:
    tpl = tmp / "tpl.idml"
    _build_generic_idml_template(tpl)
    def frame(self_, story, y0, y1, extra=""):
        return f'''<TextFrame Self="{self_}" ParentStory="{story}" ContentType="TextType" ItemLayer="u305" AppliedObjectStyle="ObjectStyle/$ID/[Normal Text Frame]" PreviousTextFrame="n" NextTextFrame="n" ItemTransform="1 0 0 1 0 0"><Properties><PathGeometry><GeometryPathType PathOpen="false"><PathPointArray>
    <PathPointType Anchor="54 {y0}" LeftDirection="54 {y0}" RightDirection="54 {y0}"/><PathPointType Anchor="54 {y1}" LeftDirection="54 {y1}" RightDirection="54 {y1}"/><PathPointType Anchor="500 {y1}" LeftDirection="500 {y1}" RightDirection="500 {y1}"/><PathPointType Anchor="500 {y0}" LeftDirection="500 {y0}" RightDirection="500 {y0}"/></PathPointArray></GeometryPathType></PathGeometry></Properties><TextFramePreference TextColumnCount="1" InsetSpacing="4 4 4 4"/></TextFrame>'''
    def ps(style, txt): return f'<ParagraphStyleRange AppliedParagraphStyle="ParagraphStyle/{style}"><CharacterStyleRange AppliedCharacterStyle="CharacterStyle/$ID/[No character style]"><Content>{txt}</Content><Br/></CharacterStyleRange></ParagraphStyleRange>'
    def story(sid, body): return f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><idPkg:Story xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0"><Story Self="{sid}">{body}</Story></idPkg:Story>'
    spread = f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?><idPkg:Spread xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0"><Spread Self="tpl_spd" PageCount="1" ItemTransform="1 0 0 1 0 0"><Page Self="tpl_pg" Name="1" AppliedMaster="ub0" GeometricBounds="0 0 792 612" ItemTransform="1 0 0 1 0 0"><MarginPreference Top="48" Bottom="48" Left="54" Right="54" ColumnCount="1" ColumnGutter="12"/></Page>
    {frame("f_title","st_title",54,90)}
    {frame("f_note","st_note",100,120)}
    {frame("f_body","st_body",130,250)}
    {frame("f_old","st_old",300,330)}
    </Spread></idPkg:Spread>'''
    with zipfile.ZipFile(tpl,"r") as z: files = {n: z.read(n) for n in z.namelist()}
    files["Spreads/Spread_tpl_spd.xml"] = spread.encode()
    files["Stories/Story_st_title.xml"] = story("st_title", ps("Title","Template Title Here")).encode()
    files["Stories/Story_st_note.xml"] = story("st_note", ps("Caption","TEMPLATE-ONLY NOTE no pdf counterpart")).encode()
    files["Stories/Story_st_body.xml"] = story("st_body", ps("Body","Template body placeholder.")).encode()
    files["Stories/Story_st_old.xml"] = story("st_old", ps("Body","Leftover placeholder paragraph two.")).encode()

    if with_table:
        tbl = ('<ParagraphStyleRange AppliedParagraphStyle="ParagraphStyle/Body"><CharacterStyleRange AppliedCharacterStyle="CharacterStyle/$ID/[No character style]">'
               '<Table Self="tpl_tbl" AppliedTableStyle="TableStyle/$ID/[Basic Table]" HeaderRowCount="1" BodyRowCount="1" ColumnCount="2">'
               '<Row Self="tr0" Name="0"/><Row Self="tr1" Name="1"/><Column Self="tc0" Name="0" SingleColumnWidth="100"/><Column Self="tc1" Name="1" SingleColumnWidth="100"/>'
               + "".join(f'<Cell Self="tcell{r}{c}" Name="{c}:{r}" AppliedCellStyle="CellStyle/$ID/[None]"><ParagraphStyleRange AppliedParagraphStyle="ParagraphStyle/Body"><CharacterStyleRange AppliedCharacterStyle="CharacterStyle/$ID/[No character style]"><Content>x</Content></CharacterStyleRange></ParagraphStyleRange></Cell>' for r in (0, 1) for c in (0, 1))
               + '</Table><Br/></CharacterStyleRange></ParagraphStyleRange>')
        files["Stories/Story_st_old.xml"] = story("st_old", tbl).encode()
    dm = files["designmap.xml"].decode().replace('StoryList="tpl_sample_st"','StoryList="st_title st_note st_body st_old"').replace('<idPkg:Story src="Stories/Story_tpl_sample_st.xml"/>','<idPkg:Story src="Stories/Story_st_title.xml"/><idPkg:Story src="Stories/Story_st_note.xml"/><idPkg:Story src="Stories/Story_st_body.xml"/><idPkg:Story src="Stories/Story_st_old.xml"/>')
    files["designmap.xml"] = dm.encode()
    tpl.unlink()
    with zipfile.ZipFile(tpl, "w") as z:
        z.writestr("mimetype", files.pop("mimetype"), compress_type=zipfile.ZIP_STORED)
        for n, d in files.items():
            z.writestr(n, d)
    return tpl


def _make_pdf(tmp: Path, paragraphs: list[str], table: bool = False) -> Path:
    pdf = tmp / "doc.pdf"
    d = fitz.open()
    p = d.new_page(width=612, height=792)
    p.insert_text((54, 80), "Unit Overview Document", fontsize=22, fontname="hebo")
    y = 130
    for t in paragraphs:
        p.insert_textbox(fitz.Rect(54, y, 550, y + 36), t, fontsize=10.5, fontname="helv")
        y += 48
    if table:
        x0, y0, cw, rh = 54, y + 20, 120, 24
        for r, row in enumerate([["Item", "Cost"], ["Apples", "2"], ["Pears", "3"]]):
            for c, val in enumerate(row):
                p.draw_rect(fitz.Rect(x0 + c * cw, y0 + r * rh, x0 + (c + 1) * cw, y0 + (r + 1) * rh), color=(0.3, 0.3, 0.3), width=0.8)
                p.insert_text((x0 + c * cw + 6, y0 + r * rh + 16), val, fontsize=10, fontname="helv")
    d.save(str(pdf))
    return pdf


def _sha(zf, n):
    return hashlib.sha256(zf.read(n)).hexdigest()


PARAS = ["Students explore proportional relationships across multiple representations.",
         "Second paragraph covers ratios and unit rates in real contexts.",
         "Third paragraph asks learners to compare tables, graphs and equations."]


@pytest.mark.parametrize("mode", ["se", "tg"])
def test_template_is_preserved_and_content_is_poured_in(tmp_path: Path, mode: str):
    tpl = _make_template(tmp_path)
    pdf = _make_pdf(tmp_path, PARAS)
    out = tmp_path / "out"
    run_reconstruction_pipeline(pdf, tpl, out, document_mode=mode)
    rep = json.loads((out / "template_fill_report.json").read_text())
    assert rep["word_recall"] == 1.0 and rep["deleted_after_verification"] is True
    assert [x["text"] for x in rep["template_removed"]] == ["TEMPLATE-ONLY NOTE no pdf counterpart"] or any("TEMPLATE-ONLY" in x["text"] for x in rep["template_removed"])
    with zipfile.ZipFile(out / "final_document.idml") as zo, zipfile.ZipFile(tpl) as zt:
        for n in zt.namelist():
            if n.startswith(("Resources/", "MasterSpreads/", "META-INF/")) or n == "mimetype":
                assert _sha(zo, n) == _sha(zt, n), f"template entry changed: {n}"
        stories = "".join(zo.read(n).decode() for n in zo.namelist() if n.startswith("Stories/"))
        spread = zo.read("Spreads/Spread_tpl_spd.xml").decode()
    for t in PARAS:
        assert t.split()[0] in stories
    assert "TEMPLATE-ONLY NOTE" not in stories and "f_note" not in spread      # unmatched template item removed
    assert "NormalParagraphStyle" not in stories                               # only template styles used
    assert "ParagraphStyle/Title" in stories and "ParagraphStyle/Body" in stories


def test_se_and_tg_produce_same_template_design(tmp_path: Path):
    tpl = _make_template(tmp_path)
    pdf = _make_pdf(tmp_path, PARAS)
    res = {}
    for mode in ("se", "tg"):
        out = tmp_path / f"out_{mode}"
        run_reconstruction_pipeline(pdf, tpl, out, document_mode=mode)
        with zipfile.ZipFile(out / "final_document.idml") as zo:
            res[mode] = {n: zo.read(n) for n in zo.namelist()}
    assert res["se"].keys() == res["tg"].keys()


def test_nothing_deleted_when_content_cannot_be_placed(tmp_path: Path):
    """If any PDF text cannot be placed, staged template items must NOT be deleted (no content loss)."""
    tpl = _make_template(tmp_path)
    pdf = tmp_path / "heading_only.pdf"
    d = fitz.open()
    p = d.new_page(width=612, height=792)
    p.insert_text((54, 80), "Unit Overview Document", fontsize=22, fontname="hebo")
    p.insert_text((54, 130), "Small print figure source line", fontsize=7, fontname="helv")   # no template style with that look/proto
    d.save(str(pdf))
    out = tmp_path / "out"
    run_reconstruction_pipeline(pdf, tpl, out, document_mode="tg")
    rep = json.loads((out / "template_fill_report.json").read_text())
    assert rep["word_recall"] == 1.0 or rep["deleted_after_verification"] is False


def test_table_is_poured_into_template_table(tmp_path: Path):
    tpl = _make_template(tmp_path, with_table=True)
    pdf = _make_pdf(tmp_path, PARAS[:1], table=True)
    out = tmp_path / "out"
    run_reconstruction_pipeline(pdf, tpl, out, document_mode="se")
    with zipfile.ZipFile(out / "final_document.idml") as zo:
        xml = "".join(zo.read(n).decode() for n in zo.namelist() if n.startswith("Stories/"))
    assert xml.count("<Cell ") == 6 and "Apples" in xml and "Pears" in xml
    assert "AppliedTableStyle=\"TableStyle/$ID/[Basic Table]\"" in xml
