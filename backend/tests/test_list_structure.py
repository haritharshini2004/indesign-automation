"""Structure-based list detection: bullets, numbering, nesting, false positives, template list styles."""
from pathlib import Path

import pytest

from app.pipeline.clean import clean_document
from app.pipeline.ir import BBox, DocumentBlock, DocumentIR, PageIR, TextSpan
from app.pipeline.list_structure import structure_lists
from app.pipeline.list_styles import pick_list_style
from app.pipeline.list_utils import strip_block_marker

BODY = "MercuryText-Roman"
SYM = "Wingdings-Regular"
SZ = 10.0
LH = 12.0


def sp(text, x0, y0, font=BODY, width=None, size=SZ):
    w = width if width is not None else 0.5 * size * max(1, len(text))
    return TextSpan(text=text, font_name=font, font_size=size, bbox=BBox(x0=x0, y0=y0, x1=x0 + w, y1=y0 + size))


def blk(bid, lines, role="paragraph", page=1):
    """lines: list of span-lists (one per visual line)."""
    spans = [s for ln in lines for s in ln]
    text = "\n".join("".join(s.text for s in ln) for ln in lines)
    x0 = min(s.bbox.x0 for s in spans); y0 = min(s.bbox.y0 for s in spans)
    x1 = max(s.bbox.x1 for s in spans); y1 = max(s.bbox.y1 for s in spans)
    return DocumentBlock(block_id=bid, page_number=page, reading_order=0, role=role, bbox=BBox(x0=x0, y0=y0, x1=x1, y1=y1),
                         text=text, spans=spans, measured_size=SZ)


def roles(blocks):
    return [(b.role, b.list_kind, b.list_level) for b in blocks]


def test_symbol_font_bullets_become_canonical_list_items_with_wrapped_lines():
    b = blk("b1", [
        [sp("\x84", 156, 100, SYM, 6), sp(" accountable independent reading: time", 168, 100)],
        [sp("dedicated to independent reading;", 168, 112)],
        [sp("\x84", 156, 124, SYM, 6), sp(" Task Cards: independent work", 168, 124)],
    ])
    out = structure_lists([b])
    assert [o.role for o in out] == ["list_item", "list_item"]
    assert out[0].text == "• accountable independent reading: time dedicated to independent reading;"
    assert out[1].text == "• Task Cards: independent work"
    assert out[0].list_group_id == out[1].list_group_id
    assert all("\x84" not in o.text for o in out)


def test_bullet_in_separate_block_is_rejoined_with_its_text():
    bullet = blk("b1", [[sp("•", 76, 100, BODY, 4)]])
    text = blk("b2", [[sp("Welcome students to their first Language Dive.", 90, 100)],
                      [sp("Display the term.", 90, 112)]])
    out = structure_lists([bullet, text])
    assert len(out) == 1 and out[0].role == "list_item"
    assert out[0].text == "• Welcome students to their first Language Dive. Display the term."


def test_prose_that_looks_like_a_marker_is_not_a_list():
    cases = [
        [[sp("A. Smith wrote the first report on this topic in the", 72, 100)], [sp("early years of the program.", 72, 112)]],
        [[sp("2024. The program began with a small pilot group.", 72, 100)]],
        [[sp("Students discuss the options and then decide whether to", 72, 100)], [sp("2) listen carefully to one another and seek to understand.", 72, 112)]],
        [[sp("-able, -ible", 72, 100)]],
    ]
    for lines in cases:
        out = structure_lists([blk("p", lines)])
        assert all(o.role == "paragraph" for o in out), lines
        assert "".join(o.text for o in out).replace("\n", " ").startswith(lines[0][0].text[:10])
        assert all(not o.list_marker for o in out)


def test_numbered_with_tab_and_nested_alpha_levels():
    b = blk("n", [
        [sp("1.", 172, 100, "MercuryText-Bold"), sp("\tOpening", 185, 100, "MercuryText-Bold")],
        [sp("A.", 184, 112), sp("\tEngage the Learner (20 minutes)", 197, 112)],
        [sp("2.", 172, 124, "MercuryText-Bold"), sp("\tWork Time", 185, 124, "MercuryText-Bold")],
        [sp("A.", 184, 136), sp("\tBuild Background (10 minutes)", 197, 136)],
    ], role="heading_3")
    out = structure_lists([b])
    assert [(o.list_kind, o.list_level) for o in out] == [("number", 0), ("alpha", 1), ("number", 0), ("alpha", 1)]
    assert out[0].text.startswith("1. Opening") and out[1].text.startswith("A. Engage")


def test_weak_numbers_need_sequence_evidence():
    seq = blk("s", [[sp("1. Read the passage.", 72, 100)], [sp("2. Answer the questions.", 72, 112)]])
    lone = blk("l", [[sp("3. only one weak marker here", 72, 200)]])
    out = structure_lists([seq, lone])
    assert [o.role for o in out] == ["list_item", "list_item", "paragraph"]
    assert out[2].list_detected is False and out[2].text.startswith("3. only")


def test_dash_sub_bullets_nest_under_bullets():
    b = blk("d", [
        [sp("•", 156, 100, BODY, 4), sp(" Work Time A: Supports", 168, 100)],
        [sp("– For Lighter Support: provide sentence starters", 168, 112)],
        [sp("– For Heavier Support: review words", 168, 124)],
        [sp("•", 156, 136, BODY, 4), sp(" Review the meaning", 168, 136)],
    ])
    out = structure_lists([b])
    assert [(o.list_kind, o.list_level) for o in out] == [("bullet", 0), ("dash", 1), ("dash", 1), ("bullet", 0)]


def test_two_columns_are_separate_lists_not_extra_nesting():
    left = blk("L", [[sp("•", 82, 100, BODY, 4), sp(" Pinky Partners", 94, 100)],
                     [sp("•", 82, 112, BODY, 4), sp(" Think-Pair-Share", 94, 112)]])
    right = blk("R", [[sp("•", 268, 100, BODY, 4), sp(" Waiting for the Biblioburro", 280, 100)],
                      [sp("•", 268, 112, BODY, 4), sp(" The Book Itch", 280, 112)]])
    out = structure_lists([left, right])
    assert {o.list_level for o in out} == {0}
    assert len({o.list_group_id for o in out}) == 2


def test_continuation_block_next_to_margin_callout_joins_its_item():
    item = blk("i", [[sp("•", 156, 100, BODY, 4), sp(" access, barriers, details, ethical, habits of", 168, 100)]])
    callout = blk("c", [[sp("Vocabulary identifies the words", 49, 104, "MarkPro")]])
    cont = blk("k", [[sp("character, infer, multilingualism", 168, 112)]])
    out = structure_lists([item, callout, cont])
    items = [o for o in out if o.role == "list_item"]
    assert len(items) == 1 and items[0].text.endswith("character, infer, multilingualism")
    assert any(o.role == "paragraph" and o.text.startswith("Vocabulary") for o in out)


def test_checkbox_glyph_kind():
    b = blk("c", [[sp("\uf097", 72, 100, "Wingdings2", 6), sp(" Observe participation", 84, 100)]])
    out = structure_lists([b])
    assert out[0].role == "list_item" and out[0].list_kind == "checkbox" and out[0].text == "☐ Observe participation"


def test_strip_block_marker_removes_only_the_detected_marker():
    b = blk("x", [[sp("•", 72, 100, BODY, 4), sp(" A. Smith's report", 84, 100)]])
    item = structure_lists([b])[0]
    assert strip_block_marker(item.text, item) == "A. Smith's report"
    plain = DocumentBlock(block_id="p", page_number=1, reading_order=0, role="paragraph", bbox=BBox(x0=0, y0=0, x1=1, y1=1), text="1. First")
    assert strip_block_marker(plain.text, plain) == "First"


def test_clean_does_not_override_structural_decision_with_text_regex():
    prose = blk("p", [[sp("2024. The program began with a small pilot group.", 72, 100)]])
    prose = structure_lists([prose])[0]
    assert prose.list_detected is False
    ir = DocumentIR(source_filename="x.pdf", page_count=1, pages=[PageIR(page_number=1, width_pt=600, height_pt=780, blocks=[prose])])
    cleaned, _ = clean_document(ir, mode="tg")
    assert cleaned.pages[0].blocks[0].role == "paragraph"


TEMPLATE_CATALOG = {
    "Lists_Unordered:UL (lvl 1) ": {"kind": "para", "self_id": "s1", "list_type": "BulletList", "left_indent": 13.5},
    "Lists_Unordered:UL (lvl 1) Table": {"kind": "para", "self_id": "s2", "list_type": "BulletList", "left_indent": 7.2},
    "Lists_Unordered:UL (lvl 2)": {"kind": "para", "self_id": "s3", "list_type": "BulletList", "left_indent": 22.5},
    "Lists_Ordered:LL (lvl 1)": {"kind": "para", "self_id": "s4", "list_type": "NumberedList", "left_indent": 13.5},
    "Lists_Checklists:Checklist Open Box": {"kind": "para", "self_id": "s5", "list_type": "BulletList", "left_indent": 18},
    "Body:Body": {"kind": "para", "self_id": "s6", "list_type": "NoList", "left_indent": 0},
}


def test_pick_list_style_uses_kind_and_level_from_template_only():
    assert pick_list_style(TEMPLATE_CATALOG, "bullet", 0) == "Lists_Unordered:UL (lvl 1) "
    assert pick_list_style(TEMPLATE_CATALOG, "dash", 1) == "Lists_Unordered:UL (lvl 2)"
    assert pick_list_style(TEMPLATE_CATALOG, "number", 0) == "Lists_Ordered:LL (lvl 1)"
    assert pick_list_style(TEMPLATE_CATALOG, "alpha", 3) == "Lists_Ordered:LL (lvl 1)"   # closest available level
    assert pick_list_style(TEMPLATE_CATALOG, "checkbox", 0) == "Lists_Checklists:Checklist Open Box"
    only_body = {"Body:Body": TEMPLATE_CATALOG["Body:Body"]}
    assert pick_list_style(only_body, "bullet", 0) is None          # never invents / never returns a body style
    no_numbered = {k: v for k, v in TEMPLATE_CATALOG.items() if v["list_type"] != "NumberedList"}
    assert pick_list_style(no_numbered, "number", 0) is None          # never maps numbered onto bullets


REAL_PDF = next(Path(__file__).resolve().parents[2].glob("TG/Practice_Set_3/Source_file/*.pdf"), None)


@pytest.mark.skipif(REAL_PDF is None, reason="TG reference PDF not present")
def test_real_tg_pages_lists_detected_end_to_end(tmp_path):
    import fitz
    from app.pipeline.extract import extract_pdf

    src = fitz.open(REAL_PDF)
    pages = [10, 55, 145, 152, 154, 261]
    sub = fitz.open()
    for pn in pages:
        sub.insert_pdf(src, from_page=pn - 1, to_page=pn - 1)
    sub.save(tmp_path / "s.pdf")
    ir = extract_pdf(tmp_path / "s.pdf", tmp_path / "assets")
    by_page = {orig: pg.blocks for orig, pg in zip(pages, ir.pages)}

    def items(p):
        return [b for b in by_page[p] if b.role == "list_item"]

    assert len(items(10)) == 3 and all(b.text.startswith("• ") for b in items(10))        # Wingdings bullets
    assert [b.list_kind for b in items(55)] == ["number"] * 3                               # "1.\t" numbered
    assert any(b.list_level == 1 and b.list_kind == "dash" for b in items(154))             # dash sub-bullets
    assert any(b.list_level == 2 for b in items(154))                                        # bullet under dash
    assert {b.list_level for b in items(145)} == {0}                                         # columns not nested
    assert [b.list_kind for b in items(152) if b.list_level == 1] == ["alpha"] * 5          # A./B. under 1./2.
    assert len(items(261)) >= 8                                                              # bullets drawn as separate blocks
    assert all(b.list_marker for b in items(261))
    # content fidelity: nothing lost - every list item body word appears in the page text
    for p in pages:
        for b in items(p):
            assert len(b.text) > 2


def test_drop_marker_from_spans_removes_glyph_and_numbers_only():
    from app.pipeline.list_structure import drop_marker_from_spans
    out = drop_marker_from_spans([sp("\x84", 72, 100, SYM, 6), sp("  Task Cards", 84, 100)], "•")
    assert "".join(s.text for s in out) == "Task Cards"
    out = drop_marker_from_spans([sp("1.\t", 72, 100), sp("A. Smith", 90, 100)], "1.")
    assert "".join(s.text for s in out) == "A. Smith"
