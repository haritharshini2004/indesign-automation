import copy
import re
import shutil
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import escape

from lxml import etree as LET

from app.pipeline.catalog import load_global_config, load_style_map
from app.pipeline.content_matcher import MatchPlan
from app.pipeline.ir import BBox, DocumentBlock, DocumentIR, TemplateSpec


IDML_MIMETYPE = "application/vnd.adobe.indesign-idml-package"
_XML_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _xml_safe(text: str | None) -> str:
    if not text:
        return ""
    return _XML_CTRL_RE.sub("", text)

CONTAINER_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="designmap.xml" media-type="text/xml"/>
  </rootfiles>
</container>
"""

TAGS_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:Tags xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <XMLTag Self="XMLTag/Root" Name="Root">
    <Properties>
      <TagColor type="enumeration">LightBlue</TagColor>
    </Properties>
  </XMLTag>
</idPkg:Tags>
"""

BACKING_STORY_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<idPkg:BackingStory xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">
  <XmlStory Self="uc0" StoryTitle="$ID/" AppliedTOCStyle="n" TrackChanges="false" StoryOrientation="Horizontal" StoryDirection="LeftToRightDirection">
    <StoryPreference OpticalMarginAlignment="false" OpticalMarginSize="12" FrameType="TextFrameType" StoryOrientation="Horizontal" StoryDirection="LeftToRightDirection"/>
    <InCopyExportOption IncludeGraphicProxies="true" IncludeAllResources="false"/>
    <XMLElement Self="di2" MarkupTag="XMLTag/Root"/>
  </XmlStory>
</idPkg:BackingStory>
"""


def _build_styles_xml(template: TemplateSpec) -> str:
    p_styles = [
        '    <ParagraphStyle Self="ParagraphStyle/$ID/[No paragraph style]" Name="$ID/[No paragraph style]"/>',
        '    <ParagraphStyle Self="ParagraphStyle/$ID/NormalParagraphStyle" Name="$ID/NormalParagraphStyle" '
        'PointSize="11" SpaceBefore="0" SpaceAfter="6" Justification="LeftAlign" FillColor="Color/Black">\n'
        '      <Properties><AppliedFont type="string">Times New Roman</AppliedFont></Properties>\n'
        '    </ParagraphStyle>',
    ]
    seen_para = {"$ID/[No paragraph style]", "$ID/NormalParagraphStyle", "NormalParagraphStyle"}
    for st in template.paragraph_styles:
        if "$ID/" in st.self_id or st.name in seen_para:
            continue
        seen_para.add(st.name)
        p_styles.append(
            f'    <ParagraphStyle Self="{escape(st.self_id)}" Name="{escape(st.name)}" '
            f'PointSize="{st.point_size}" SpaceBefore="{st.space_before}" SpaceAfter="{st.space_after}" '
            f'Justification="{escape(st.justification)}" FontStyle="{escape(st.font_style)}" '
            f'FillColor="{escape(st.fill_color)}">\n'
            f'      <Properties>\n'
            f'        <AppliedFont type="string">{escape(st.font_family)}</AppliedFont>\n'
            f'      </Properties>\n'
            f'    </ParagraphStyle>'
        )

    c_styles = [
        '    <CharacterStyle Self="CharacterStyle/$ID/[No character style]" Name="$ID/[No character style]"/>',
    ]
    seen_cs = {"$ID/[No character style]"}
    for cs in template.character_styles:
        if "$ID/" in cs.self_id or cs.name in seen_cs:
            continue
        seen_cs.add(cs.name)
        attrs = f'Self="{escape(cs.self_id)}" Name="{escape(cs.name)}"'
        if cs.font_style:
            attrs += f' FontStyle="{escape(cs.font_style)}"'
        if cs.point_size:
            attrs += f' PointSize="{cs.point_size}"'
        c_styles.append(f"    <CharacterStyle {attrs}/>")

    o_styles = [
        '    <ObjectStyle Self="ObjectStyle/$ID/[None]" Name="$ID/[None]"/>',
        '    <ObjectStyle Self="ObjectStyle/$ID/[Normal Text Frame]" Name="$ID/[Normal Text Frame]" StrokeWeight="0" FillColor="Swatch/None"/>',
        '    <ObjectStyle Self="ObjectStyle/$ID/[Normal Graphics Frame]" Name="$ID/[Normal Graphics Frame]" StrokeWeight="0" FillColor="Swatch/None"/>',
    ]
    for os_spec in template.object_styles:
        if "$ID/" in os_spec.self_id:
            continue
        attrs = f'Self="{escape(os_spec.self_id)}" Name="{escape(os_spec.name)}" StrokeWeight="{os_spec.stroke_weight}"'
        if os_spec.stroke_color:
            attrs += f' StrokeColor="{escape(os_spec.stroke_color)}"'
        if os_spec.fill_color:
            attrs += f' FillColor="{escape(os_spec.fill_color)}"'
        o_styles.append(f"    <ObjectStyle {attrs}/>")

    t_styles = [
        '    <TableStyle Self="TableStyle/$ID/[No table style]" Name="$ID/[No table style]"/>',
        '    <TableStyle Self="TableStyle/$ID/[Basic Table]" Name="$ID/[Basic Table]"/>',
    ]
    for ts in template.table_styles:
        if "$ID/" in ts.self_id:
            continue
        t_styles.append(f'    <TableStyle Self="{escape(ts.self_id)}" Name="{escape(ts.name)}"/>')

    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<idPkg:Styles xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">\n'
        '  <RootParagraphStyleGroup Self="u98">\n'
        + "\n".join(p_styles)
        + "\n  </RootParagraphStyleGroup>\n"
        '  <RootCharacterStyleGroup Self="u99">\n'
        + "\n".join(c_styles)
        + "\n  </RootCharacterStyleGroup>\n"
        '  <RootObjectStyleGroup Self="u9b">\n'
        + "\n".join(o_styles)
        + '\n  </RootObjectStyleGroup>\n'
        '  <RootTableStyleGroup Self="u9a">\n'
        + "\n".join(t_styles)
        + "\n  </RootTableStyleGroup>\n"
        '  <RootCellStyleGroup Self="u9c">\n'
        '    <CellStyle Self="CellStyle/$ID/[None]" Name="$ID/[None]"/>\n'
        '  </RootCellStyleGroup>\n'
        "</idPkg:Styles>\n"
    )


def _snap(val: float, grid: float = 0.75) -> float:
    return round(val / grid) * grid


def _cluster_rgb_swatches(raw_rgbs: list[list[float]], tol: float = 18.0) -> tuple[list[tuple[str, int, int, int]], dict[tuple[int, int, int], str]]:
    """Cluster near-duplicate RGB colors into named swatches (e.g. SE_Blue_Light, SE_Border_Gray)."""
    clusters: list[tuple[str, int, int, int]] = []
    lookup: dict[tuple[int, int, int], str] = {}

    for rgb in raw_rgbs:
        r = int(round(max(0.0, min(1.0, rgb[0])) * 255))
        g = int(round(max(0.0, min(1.0, rgb[1])) * 255))
        b = int(round(max(0.0, min(1.0, rgb[2])) * 255))
        if r <= 8 and g <= 8 and b <= 8:
            lookup[(r, g, b)] = "Color/Black"
            continue
        if r >= 248 and g >= 248 and b >= 248:
            lookup[(r, g, b)] = "Color/Paper"
            continue

        matched_sid = None
        for sid, cr, cg, cb in clusters:
            if ((r - cr) ** 2 + (g - cg) ** 2 + (b - cb) ** 2) ** 0.5 <= tol:
                matched_sid = sid
                break
        if matched_sid is None:
            if abs(r - g) <= 18 and abs(g - b) <= 18 and 60 <= r <= 170:
                name = "SE_Border_Gray"
            elif b > r + 25 and r >= 150:
                name = "SE_Blue_Light"
            elif b > r + 40:
                name = "SE_Heading_Blue"
            else:
                name = f"SE_Swatch_{r}_{g}_{b}"
            # Ensure unique name if multiple shades exist
            existing_names = {c[0] for c in clusters}
            base = name
            suffix = 2
            while f"Color/{name}" in existing_names:
                name = f"{base}_{suffix}"
                suffix += 1
            matched_sid = f"Color/{name}"
            clusters.append((matched_sid, r, g, b))
        lookup[(r, g, b)] = matched_sid

    return clusters, lookup


def _rgb_to_swatch_id(rgb: list[float], swatch_lookup: dict[tuple[int, int, int], str] | None = None) -> str:
    r = int(round(max(0.0, min(1.0, rgb[0])) * 255))
    g = int(round(max(0.0, min(1.0, rgb[1])) * 255))
    b = int(round(max(0.0, min(1.0, rgb[2])) * 255))
    if swatch_lookup and (r, g, b) in swatch_lookup:
        return swatch_lookup[(r, g, b)]
    if r <= 8 and g <= 8 and b <= 8:
        return "Color/Black"
    if r >= 248 and g >= 248 and b >= 248:
        return "Color/Paper"
    return f"Color/RGB_{r}_{g}_{b}"


def _build_graphic_xml(
    template: TemplateSpec,
    clustered_swatches: list[tuple[str, int, int, int]] | None = None,
) -> str:
    colors = [
        '    <Swatch Self="Swatch/None" Name="None" ColorEditable="false" ColorRemovable="false" Visible="true"/>',
        '    <Color Self="Color/Black" Name="Black" Model="Process" Space="CMYK" ColorValue="0 0 0 100"/>',
        '    <Color Self="Color/Paper" Name="Paper" Model="Process" Space="CMYK" ColorValue="0 0 0 0"/>',
    ]
    seen_ids = {"Color/Black", "Color/Paper"}
    for c in template.colors:
        if c.self_id in seen_ids:
            continue
        seen_ids.add(c.self_id)
        vals = " ".join(str(v) for v in c.values) if c.values else "0 0 0"
        colors.append(
            f'    <Color Self="{escape(c.self_id)}" Name="{escape(c.name)}" '
            f'Model="Process" Space="{escape(c.space)}" ColorValue="{vals}"/>'
        )
    for sid, r, g, b in clustered_swatches or []:
        if sid in seen_ids:
            continue
        seen_ids.add(sid)
        colors.append(
            f'    <Color Self="{escape(sid)}" Name="{escape(sid.split("/", 1)[-1])}" '
            f'Model="Process" Space="RGB" ColorValue="{r} {g} {b}"/>'
        )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<idPkg:Graphic xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">\n'
        + "\n".join(colors)
        + "\n</idPkg:Graphic>\n"
    )


def _build_fonts_xml(template: TemplateSpec) -> str:
    fams = []
    for idx, fname in enumerate(template.fonts or ["Times New Roman"], start=1):
        ps_base = fname.replace(" ", "")
        font_entries = []
        for style_name, ps_suffix in (
            ("Regular", ""),
            ("Bold", "-Bold"),
            ("Italic", "-Italic"),
            ("Bold Italic", "-BoldItalic"),
        ):
            sid = style_name.lower().replace(" ", "_")
            font_entries.append(
                f'    <Font Self="di_f_{idx}_{sid}" FontFamily="{escape(fname)}" '
                f'Name="{escape(fname)} {style_name}" FontStyleName="{style_name}" '
                f'PostScriptName="{escape(ps_base + ps_suffix)}"/>'
            )
        fams.append(
            f'  <FontFamily Self="di_ff_{idx}" Name="{escape(fname)}">\n'
            + "\n".join(font_entries)
            + "\n  </FontFamily>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<idPkg:Fonts xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">\n'
        + "\n".join(fams)
        + "\n</idPkg:Fonts>\n"
    )


def _build_preferences_xml(template: TemplateSpec) -> str:
    m = template.margins
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<idPkg:Preferences xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">\n'
        f'  <DocumentPreference PageWidth="{template.page_width_pt}" PageHeight="{template.page_height_pt}" '
        f'FacingPages="false" PagesPerDocument="1" DocumentBleedTopOffset="0" DocumentBleedBottomOffset="0" '
        f'DocumentBleedInsideOrLeftOffset="0" DocumentBleedOutsideOrRightOffset="0"/>\n'
        f'  <MarginPreference ColumnCount="{m.column_count}" ColumnGutter="{m.column_gutter}" '
        f'Top="{m.top}" Bottom="{m.bottom}" Left="{m.left}" Right="{m.right}"/>\n'
        '</idPkg:Preferences>\n'
    )


def _build_master_spread_xml(template: TemplateSpec, doc_title: str = "") -> str:
    w = template.page_width_pt
    h = template.page_height_pt
    m = template.margins
    header_style = next(
        (s.self_id for s in template.paragraph_styles if "running header" in s.name.lower() or "header" in s.name.lower()),
        "ParagraphStyle/$ID/NormalParagraphStyle",
    )
    footer_style = next(
        (s.self_id for s in template.paragraph_styles if "footer" in s.name.lower() or "caption" in s.name.lower()),
        "ParagraphStyle/$ID/NormalParagraphStyle",
    )
    hdr_y0 = max(12.0, m.top * 0.35)
    hdr_y1 = max(hdr_y0 + 16.0, m.top * 0.85)
    ftr_y0 = h - max(24.0, m.bottom * 0.65)
    ftr_y1 = h - max(8.0, m.bottom * 0.25)
    hdr_geom = _path_geometry_xml(m.left, hdr_y0, w - m.right, hdr_y1)
    ftr_geom = _path_geometry_xml(m.left, ftr_y0, w - m.right, ftr_y1)

    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<idPkg:MasterSpread xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">\n'
        '  <MasterSpread Self="ub0" Name="A-Master" NamePrefix="A" BaseName="Master" PageCount="1">\n'
        f'    <Page Self="ub1" Name="A" GeometricBounds="0 0 {h} {w}" ItemTransform="1 0 0 1 0 0">\n'
        f'      <MarginPreference ColumnCount="{m.column_count}" ColumnGutter="{m.column_gutter}" '
        f'Top="{m.top}" Bottom="{m.bottom}" Left="{m.left}" Right="{m.right}"/>\n'
        '    </Page>\n'
        '    <TextFrame Self="ub_hdr_tf" ParentStory="ub_hdr_st" ContentType="TextType" ItemLayer="u305" '
        'AppliedObjectStyle="ObjectStyle/$ID/[Normal Text Frame]" PreviousTextFrame="n" NextTextFrame="n" ItemTransform="1 0 0 1 0 0">\n'
        f'{hdr_geom}\n'
        '    </TextFrame>\n'
        '    <TextFrame Self="ub_ftr_tf" ParentStory="ub_ftr_st" ContentType="TextType" ItemLayer="u305" '
        'AppliedObjectStyle="ObjectStyle/$ID/[Normal Text Frame]" PreviousTextFrame="n" NextTextFrame="n" ItemTransform="1 0 0 1 0 0">\n'
        f'{ftr_geom}\n'
        '    </TextFrame>\n'
        '  </MasterSpread>\n'
        '</idPkg:MasterSpread>\n'
    )


def _build_master_story_xml(story_id: str, style_id: str, content_xml: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<idPkg:Story xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">\n'
        f'  <Story Self="{escape(story_id)}" TrackChanges="false">\n'
        f'    <ParagraphStyleRange AppliedParagraphStyle="{escape(style_id)}">\n'
        '      <CharacterStyleRange AppliedCharacterStyle="CharacterStyle/$ID/[No character style]">\n'
        f'        {content_xml}\n'
        '      </CharacterStyleRange>\n'
        '    </ParagraphStyleRange>\n'
        '  </Story>\n'
        '</idPkg:Story>\n'
    )


def _build_story_xml(
    story_id: str,
    blocks: list[DocumentBlock],
    style_map: dict[str, str],
    table_style_map: dict[str, str],
    valid_char_styles: dict[str, str] | None = None,
    swatch_lookup: dict[tuple[int, int, int], str] | None = None,
    cell_style_cfg: dict[str, str] | None = None,
    allow_invented_boxes: bool = False,
    sample_attrs_by_block: dict[str, dict] | None = None,
) -> str:
    body_parts: list[str] = []
    char_lookup = valid_char_styles or {}
    no_char = "CharacterStyle/$ID/[No character style]"
    c_cfg = cell_style_cfg or {}
    s_attrs_map = sample_attrs_by_block or {}

    for tbl_idx, blk in enumerate(blocks):
        p_style = style_map.get(blk.block_id, "ParagraphStyle/$ID/NormalParagraphStyle")
        if blk.role == "table" and blk.table is not None:
            t_style = table_style_map.get(blk.block_id) or "TableStyle/$ID/[Basic Table]"
            t = blk.table
            col_widths = [max(40.0, blk.bbox.width / max(1, t.cols))] * t.cols
            if any(c.bbox is not None for c in t.cells):
                raw_w = [0.0] * t.cols
                for c in t.cells:
                    if c.bbox is not None and 0 <= c.col < t.cols:
                        raw_w[c.col] = max(raw_w[c.col], c.bbox.width)
                if sum(raw_w) > 0:
                    col_widths = [max(24.0, w) for w in raw_w]

            tbl_uid = f"{story_id}_tbl{tbl_idx}"
            col_defs = "\n".join(
                f'          <Column Self="{tbl_uid}_c{c}" Name="{c}" SingleColumnWidth="{col_widths[c]:.2f}"/>'
                for c in range(t.cols)
            )
            row_defs = "\n".join(
                f'          <Row Self="{tbl_uid}_r{r}" Name="{r}" SingleRowHeight="22"/>'
                for r in range(t.rows)
            )
            table_fill = next(
                (sid for sid in swatch_lookup.values() if "Blue_Light" in sid),
                "",
            ) if swatch_lookup else ""
            border_swatch = next(
                (sid for sid in swatch_lookup.values() if "Border_Gray" in sid),
                "Color/Black",
            ) if swatch_lookup else "Color/Black"
            s_attrs = s_attrs_map.get(blk.block_id, {})
            cell_defs = []
            for cell in t.cells:
                role_key = "header_cell" if cell.is_header else ("answer_cell" if not cell.text.strip() else "body_cell")
                applied_cell_style = s_attrs.get(f"{role_key}_style") or c_cfg.get(role_key) or "CellStyle/$ID/[None]"
                fill_attr = ""
                border_attrs = ""
                if allow_invented_boxes:
                    fill_attr = f' FillColor="{escape(table_fill)}"' if (cell.is_header and table_fill) else ""
                    border_attrs = (
                        f' TopEdgeStrokeWeight="0.75" BottomEdgeStrokeWeight="0.75" '
                        f'LeftEdgeStrokeWeight="0.75" RightEdgeStrokeWeight="0.75" '
                        f'TopEdgeStrokeColor="{escape(border_swatch)}" BottomEdgeStrokeColor="{escape(border_swatch)}" '
                        f'LeftEdgeStrokeColor="{escape(border_swatch)}" RightEdgeStrokeColor="{escape(border_swatch)}"'
                    )
                cell_defs.append(
                    f'          <Cell Self="{tbl_uid}_r{cell.row}_c{cell.col}" Name="{cell.col}:{cell.row}" '
                    f'AppliedCellStyle="{escape(applied_cell_style)}" RowSpan="1" ColumnSpan="1"{fill_attr}{border_attrs}>\n'
                    f'            <ParagraphStyleRange AppliedParagraphStyle="{escape(p_style)}">\n'
                    f'              <CharacterStyleRange AppliedCharacterStyle="{no_char}">\n'
                    f'                <Content>{escape(_xml_safe(cell.text))}</Content>\n'
                    f'              </CharacterStyleRange>\n'
                    f'            </ParagraphStyleRange>\n'
                    f'          </Cell>'
                )
            body_parts.append(
                f'    <ParagraphStyleRange AppliedParagraphStyle="{escape(p_style)}">\n'
                f'      <CharacterStyleRange AppliedCharacterStyle="{no_char}">\n'
                f'        <Table Self="{tbl_uid}" AppliedTableStyle="{escape(t_style)}" '
                f'HeaderRowCount="1" BodyRowCount="{max(0, t.rows - 1)}" ColumnCount="{t.cols}">\n'
                f'{col_defs}\n{row_defs}\n' + "\n".join(cell_defs) + "\n"
                f'        </Table>\n'
                f'        <Br/>\n'
                f'      </CharacterStyleRange>\n'
                f'    </ParagraphStyleRange>'
            )
        elif blk.role == "equation" and blk.equation_crop_path:
            # Equation marker in story (vector crop placed on spread with template object style)
            body_parts.append(
                f'    <ParagraphStyleRange AppliedParagraphStyle="{escape(p_style)}">\n'
                f'      <CharacterStyleRange AppliedCharacterStyle="{no_char}">\n'
                f'        <Content>{escape(_xml_safe(blk.text))}</Content>\n'
                f'        <Br/>\n'
                f'      </CharacterStyleRange>\n'
                f'    </ParagraphStyleRange>'
            )
        else:
            if blk.spans:
                char_ranges = []
                for sp in blk.spans:
                    if sp.bold and sp.italic and "bold_italic" in char_lookup:
                        c_style = char_lookup["bold_italic"]
                    elif sp.bold and "bold" in char_lookup:
                        c_style = char_lookup["bold"]
                    elif sp.italic and "italic" in char_lookup:
                        c_style = char_lookup["italic"]
                    else:
                        c_style = no_char
                    char_ranges.append(
                        f'      <CharacterStyleRange AppliedCharacterStyle="{escape(c_style)}">\n'
                        f'        <Content>{escape(_xml_safe(sp.text))}</Content>\n'
                        f'      </CharacterStyleRange>'
                    )
                char_ranges.append(
                    f'      <CharacterStyleRange AppliedCharacterStyle="{no_char}">\n'
                    '        <Br/>\n'
                    '      </CharacterStyleRange>'
                )
                body_parts.append(
                    f'    <ParagraphStyleRange AppliedParagraphStyle="{escape(p_style)}">\n'
                    + "\n".join(char_ranges)
                    + "\n    </ParagraphStyleRange>"
                )
            else:
                body_parts.append(
                    f'    <ParagraphStyleRange AppliedParagraphStyle="{escape(p_style)}">\n'
                    f'      <CharacterStyleRange AppliedCharacterStyle="{no_char}">\n'
                    f'        <Content>{escape(_xml_safe(blk.text))}</Content>\n'
                    f'        <Br/>\n'
                    f'      </CharacterStyleRange>\n'
                    f'    </ParagraphStyleRange>'
                )

    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<idPkg:Story xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">\n'
        f'  <Story Self="{escape(story_id)}" TrackChanges="false" StoryOrientation="Horizontal" StoryDirection="LeftToRightDirection">\n'
        '    <StoryPreference OpticalMarginAlignment="false" OpticalMarginSize="12" FrameType="TextFrameType"/>\n'
        + "\n".join(body_parts)
        + "\n  </Story>\n"
        "</idPkg:Story>\n"
    )


def _path_geometry_xml(x0: float, y0: float, x1: float, y1: float) -> str:
    pts = [(x0, y0), (x0, y1), (x1, y1), (x1, y0)]
    p_tags = "\n".join(
        f'            <PathPointType Anchor="{px} {py}" LeftDirection="{px} {py}" RightDirection="{px} {py}"/>'
        for px, py in pts
    )
    return (
        '      <Properties>\n'
        '        <PathGeometry>\n'
        '          <GeometryPathType PathOpen="false">\n'
        '            <PathPointArray>\n'
        f'{p_tags}\n'
        '            </PathPointArray>\n'
        '          </GeometryPathType>\n'
        '        </PathGeometry>\n'
        '      </Properties>'
    )


def _parse_page_transform(transform_str: str | None) -> tuple[float, float]:
    if not transform_str:
        return 0.0, 0.0
    parts = transform_str.split()
    if len(parts) == 6:
        try:
            return float(parts[4]), float(parts[5])
        except ValueError:
            return 0.0, 0.0
    return 0.0, 0.0


def _extract_template_spread_shell(tpl_zf: zipfile.ZipFile) -> tuple[bytes | None, float, float, str]:
    spread_entries = sorted(n for n in tpl_zf.namelist() if n.startswith("Spreads/") and n.endswith(".xml"))
    if not spread_entries:
        return None, 0.0, 0.0, "ub0"
    raw = tpl_zf.read(spread_entries[0])
    root = LET.fromstring(raw)
    spread_el = next((ch for ch in list(root) if isinstance(ch.tag, str) and ch.tag.split("}")[-1] == "Spread"), None)
    if spread_el is None:
        return None, 0.0, 0.0, "ub0"

    pages = [ch for ch in list(spread_el) if isinstance(ch.tag, str) and ch.tag.split("}")[-1] == "Page"]
    tx, ty = 0.0, 0.0
    applied_master = "ub0"
    if pages:
        tx, ty = _parse_page_transform(pages[0].get("ItemTransform"))
        applied_master = pages[0].get("AppliedMaster") or "ub0"
        for extra_pg in pages[1:]:
            spread_el.remove(extra_pg)
    spread_el.set("PageCount", "1")

    strip_tags = {
        "TextFrame", "Rectangle", "GraphicLine", "Group", "Polygon", "Oval", "TextPath",
        "PDF", "EPS", "Image", "Sound", "Movie", "MultiStateObject", "Button", "MetadataPacketPreference",
    }
    for ch in list(spread_el):
        if isinstance(ch.tag, str) and ch.tag.split("}")[-1] in strip_tags:
            spread_el.remove(ch)

    return LET.tostring(root, encoding="utf-8", xml_declaration=True), tx, ty, applied_master


def _instantiate_cloned_spread(
    shell_bytes: bytes,
    spread_id: str,
    page_id: str,
    page_num: int,
    item_xml_snippets: list[str],
) -> bytes:
    root = LET.fromstring(shell_bytes)
    spread_el = next((ch for ch in list(root) if isinstance(ch.tag, str) and ch.tag.split("}")[-1] == "Spread"), None)
    if spread_el is not None:
        spread_el.set("Self", spread_id)
        for ch in list(spread_el):
            if isinstance(ch.tag, str) and ch.tag.split("}")[-1] == "Page":
                ch.set("Self", page_id)
                ch.set("Name", str(page_num))
                break
        for snippet in item_xml_snippets:
            if snippet.strip():
                spread_el.append(LET.fromstring(snippet.strip().encode("utf-8")))
    return LET.tostring(root, encoding="utf-8", xml_declaration=True)


def _build_cloned_designmap(
    tpl_designmap_bytes: bytes,
    spread_srcs: list[str],
    story_srcs: list[str],
    story_ids: list[str],
    master_story_ids: list[str],
) -> bytes:
    idpkg_ns = "http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging"
    root = LET.fromstring(tpl_designmap_bytes)

    all_story_ids: list[str] = []
    for sid in master_story_ids + story_ids:
        if sid and sid not in all_story_ids:
            all_story_ids.append(sid)
    root.set("StoryList", " ".join(all_story_ids))

    backing_idx = None
    for ch in list(root):
        if not isinstance(ch.tag, str):
            continue
        local = ch.tag.split("}")[-1]
        if local in ("Spread", "Story"):
            root.remove(ch)
    for idx, ch in enumerate(list(root)):
        if isinstance(ch.tag, str) and ch.tag.split("}")[-1] == "BackingStory":
            backing_idx = idx
            break

    insert_at = backing_idx if backing_idx is not None else len(root)
    for src in spread_srcs:
        el = LET.Element(f"{{{idpkg_ns}}}Spread", src=src)
        root.insert(insert_at, el)
        insert_at += 1
    for src in story_srcs:
        el = LET.Element(f"{{{idpkg_ns}}}Story", src=src)
        root.insert(insert_at, el)
        insert_at += 1

    aid_pi = '<?aid style="50" type="document" readerVersion="6.0" featureSet="257" product="19.0(123)" ?>\n'
    raw_text = tpl_designmap_bytes.decode("utf-8", errors="ignore")
    for line in raw_text.splitlines():
        if line.strip().startswith("<?aid "):
            aid_pi = line.strip() + "\n"
            break
    body_xml = LET.tostring(root, encoding="unicode")
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n' + aid_pi + body_xml + "\n").encode("utf-8")


def _append_se_swatches_to_graphic_xml(
    graphic_bytes: bytes,
    clustered_swatches: list[tuple[str, int, int, int]],
) -> tuple[bytes, bool]:
    if not clustered_swatches:
        return graphic_bytes, False
    root = LET.fromstring(graphic_bytes)
    existing_sids = {el.get("Self") for el in root.iter() if isinstance(el.tag, str) and el.get("Self")}
    added = False
    for sid, r, g, b in clustered_swatches:
        if sid not in existing_sids:
            cname = sid.replace("Color/", "")
            el = LET.Element("Color", Self=sid, Name=cname, Model="Process", Space="RGB", ColorValue=f"{int(r)} {int(g)} {int(b)}")
            root.append(el)
            added = True
    if not added:
        return graphic_bytes, False
    return LET.tostring(root, encoding="utf-8", xml_declaration=True), True


def _load_template_elements(tpl_zf: zipfile.ZipFile) -> tuple[dict[tuple[str, str], LET._Element], dict[str, bytes]]:
    """Index raw XML elements from template Spreads/MasterSpreads and raw Stories bytes."""
    spread_items: dict[tuple[str, str], LET._Element] = {}
    stories: dict[str, bytes] = {}
    for entry in tpl_zf.namelist():
        if entry.startswith(("Spreads/", "MasterSpreads/")) and entry.endswith(".xml"):
            try:
                root = LET.fromstring(tpl_zf.read(entry))
                for el in root.iter():
                    if isinstance(el.tag, str) and el.tag.split("}")[-1] in ("TextFrame", "Rectangle", "GraphicLine", "Oval", "Polygon"):
                        sid = el.get("Self")
                        if sid:
                            spread_items[(entry, sid)] = el
            except LET.XMLSyntaxError:
                continue
        elif entry.startswith("Stories/") and entry.endswith(".xml"):
            raw = tpl_zf.read(entry)
            try:
                s_root = LET.fromstring(raw)
                st_el = next((el for el in s_root.iter() if isinstance(el.tag, str) and el.tag.split("}")[-1] == "Story"), None)
                if st_el is not None and st_el.get("Self"):
                    stories[st_el.get("Self")] = raw
            except LET.XMLSyntaxError:
                continue
    return spread_items, stories


def _clone_template_story(
    tpl_story_bytes: bytes,
    story_id: str,
    blk: DocumentBlock,
    target_p_style: str,
    valid_char_styles: dict[str, str],
) -> bytes | None:
    """Clone a template Story XML, keeping all story/paragraph/character/table properties and replacing only content."""
    try:
        root = LET.fromstring(tpl_story_bytes)
    except LET.XMLSyntaxError:
        return None
    st_el = next((el for el in root.iter() if isinstance(el.tag, str) and el.tag.split("}")[-1] == "Story"), None)
    if st_el is None:
        return None
    st_el.set("Self", story_id)

    psrs = [ch for ch in list(st_el) if isinstance(ch.tag, str) and ch.tag.split("}")[-1] == "ParagraphStyleRange"]
    if not psrs:
        return None

    # Find matching ParagraphStyleRange template, or first ParagraphStyleRange
    tpl_psr = next((p for p in psrs if p.get("AppliedParagraphStyle") == target_p_style), psrs[0])
    for p in psrs:
        st_el.remove(p)

    new_psr = copy.deepcopy(tpl_psr)
    if target_p_style:
        new_psr.set("AppliedParagraphStyle", target_p_style)

    if blk.role == "table" and blk.table is not None:
        t = blk.table
        tbl_el = next((el for el in new_psr.iter() if isinstance(el.tag, str) and el.tag.split("}")[-1] == "Table"), None)
        if tbl_el is None:
            return None
        tbl_uid = f"{story_id}_tbl0"
        tbl_el.set("Self", tbl_uid)
        tbl_el.set("HeaderRowCount", "1")
        tbl_el.set("BodyRowCount", str(max(0, t.rows - 1)))
        tbl_el.set("ColumnCount", str(t.cols))

        cols_old = [c for c in list(tbl_el) if isinstance(c.tag, str) and c.tag.split("}")[-1] == "Column"]
        rows_old = [r for r in list(tbl_el) if isinstance(r.tag, str) and r.tag.split("}")[-1] == "Row"]
        cells_old = [c for c in list(tbl_el) if isinstance(c.tag, str) and c.tag.split("}")[-1] == "Cell"]
        col_proto = copy.deepcopy(cols_old[0]) if cols_old else LET.Element("Column")
        row_proto = copy.deepcopy(rows_old[0]) if rows_old else LET.Element("Row")
        hdr_cell_proto = copy.deepcopy(cells_old[0]) if cells_old else LET.Element("Cell")
        body_cell_proto = copy.deepcopy(cells_old[-1]) if cells_old else copy.deepcopy(hdr_cell_proto)

        for old_ch in cols_old + rows_old + cells_old:
            tbl_el.remove(old_ch)

        col_widths = [max(40.0, blk.bbox.width / max(1, t.cols))] * t.cols
        if any(c.bbox is not None for c in t.cells):
            raw_w = [0.0] * t.cols
            for c in t.cells:
                if c.bbox is not None and 0 <= c.col < t.cols:
                    raw_w[c.col] = max(raw_w[c.col], c.bbox.width)
            if sum(raw_w) > 0:
                col_widths = [max(24.0, w) for w in raw_w]

        for c in range(t.cols):
            col_el = copy.deepcopy(col_proto)
            col_el.set("Self", f"{tbl_uid}_c{c}")
            col_el.set("Name", str(c))
            col_el.set("SingleColumnWidth", f"{col_widths[c]:.2f}")
            tbl_el.append(col_el)
        for r in range(t.rows):
            row_el = copy.deepcopy(row_proto)
            row_el.set("Self", f"{tbl_uid}_r{r}")
            row_el.set("Name", str(r))
            tbl_el.append(row_el)
        for cell in t.cells:
            c_el = copy.deepcopy(hdr_cell_proto if cell.is_header else body_cell_proto)
            c_el.set("Self", f"{tbl_uid}_r{cell.row}_c{cell.col}")
            c_el.set("Name", f"{cell.col}:{cell.row}")
            c_el.set("RowSpan", "1")
            c_el.set("ColumnSpan", "1")
            c_contents = [el for el in c_el.iter() if isinstance(el.tag, str) and el.tag.split("}")[-1] == "Content"]
            if c_contents:
                c_contents[0].text = _xml_safe(cell.text)
                for extra in c_contents[1:]:
                    extra.text = ""
            tbl_el.append(c_el)
        st_el.append(new_psr)
        return LET.tostring(root, encoding="utf-8", xml_declaration=True)

    # Text block: preserve ParagraphStyleRange & CharacterStyleRange template attributes, replace only Content
    csrs = [ch for ch in list(new_psr) if isinstance(ch.tag, str) and ch.tag.split("}")[-1] == "CharacterStyleRange"]
    tpl_csr = copy.deepcopy(csrs[0]) if csrs else LET.Element("CharacterStyleRange", AppliedCharacterStyle="CharacterStyle/$ID/[No character style]")
    for ch in csrs:
        new_psr.remove(ch)

    if blk.spans:
        for sp in blk.spans:
            csr = copy.deepcopy(tpl_csr)
            if sp.bold and sp.italic and "bold_italic" in valid_char_styles:
                csr.set("AppliedCharacterStyle", valid_char_styles["bold_italic"])
            elif sp.bold and "bold" in valid_char_styles:
                csr.set("AppliedCharacterStyle", valid_char_styles["bold"])
            elif sp.italic and "italic" in valid_char_styles:
                csr.set("AppliedCharacterStyle", valid_char_styles["italic"])
            for sub in list(csr):
                if isinstance(sub.tag, str) and sub.tag.split("}")[-1] in ("Content", "Br"):
                    csr.remove(sub)
            cnt = LET.SubElement(csr, "Content")
            cnt.text = _xml_safe(sp.text)
            new_psr.append(csr)
        br_csr = copy.deepcopy(tpl_csr)
        for sub in list(br_csr):
            if isinstance(sub.tag, str) and sub.tag.split("}")[-1] in ("Content", "Br"):
                br_csr.remove(sub)
        LET.SubElement(br_csr, "Br")
        new_psr.append(br_csr)
    else:
        csr = copy.deepcopy(tpl_csr)
        for sub in list(csr):
            if isinstance(sub.tag, str) and sub.tag.split("}")[-1] in ("Content", "Br"):
                csr.remove(sub)
        cnt = LET.SubElement(csr, "Content")
        cnt.text = _xml_safe(blk.text)
        LET.SubElement(csr, "Br")
        new_psr.append(csr)

    st_el.append(new_psr)
    return LET.tostring(root, encoding="utf-8", xml_declaration=True)


def _clone_template_spread_item(
    tpl_el: LET._Element,
    new_self: str,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    new_parent_story: str | None = None,
    rel_link: str | None = None,
) -> str:
    """Deep-copy a template TextFrame/Rectangle/GraphicLine, changing ONLY Self, ParentStory/Link, and position."""
    el = copy.deepcopy(tpl_el)
    el.set("Self", new_self)
    el.set("ItemTransform", "1 0 0 1 0 0")
    if new_parent_story is not None:
        el.set("ParentStory", new_parent_story)
        if "PreviousTextFrame" in el.attrib:
            el.set("PreviousTextFrame", "n")
        if "NextTextFrame" in el.attrib:
            el.set("NextTextFrame", "n")
    pts = [p for p in el.iter() if isinstance(p.tag, str) and p.tag.split("}")[-1] == "PathPointType"]
    coords = [(x0, y0), (x0, y1), (x1, y1), (x1, y0)]
    if len(pts) >= 4:
        for p_el, (px, py) in zip(pts[:4], coords):
            val = f"{px} {py}"
            p_el.set("Anchor", val)
            p_el.set("LeftDirection", val)
            p_el.set("RightDirection", val)
    if rel_link is not None:
        for lnk in el.iter():
            if isinstance(lnk.tag, str) and lnk.tag.split("}")[-1] == "Link":
                lnk.set("LinkResourceURI", f"file:{rel_link}")
    return LET.tostring(el, encoding="unicode")


def _build_spread_xml(
    spread_id: str,
    page_id: str,
    page_num: int,
    template: TemplateSpec,
    text_frame_id: str,
    story_id: str,
    prev_frame: str,
    next_frame: str,
    image_blocks: list[DocumentBlock],
    links_rel_map: dict[str, str],
    cloned_spread_shell: bytes | None = None,
    tx: float = 0.0,
    ty: float = 0.0,
) -> str | bytes:
    w = template.page_width_pt
    h = template.page_height_pt
    m = template.margins
    master_self = "ub0" if template.extraction_method != "idml_xml" else (template.master_spreads[0].self_id if template.master_spreads else "ub0")

    tf_geom = _path_geometry_xml(m.left + tx, m.top + ty, w - m.right + tx, h - m.bottom + ty)
    pn_y0 = h - max(18.0, m.bottom * 0.65)
    pn_y1 = h - max(6.0, m.bottom * 0.25)
    pn_geom = _path_geometry_xml(m.left + tx, pn_y0 + ty, w - m.right + tx, pn_y1 + ty)

    rect_items: list[str] = []
    usable_w = max(72.0, w - m.left - m.right)
    img_y = m.top
    for idx, img_blk in enumerate(image_blocks, start=1):
        if not img_blk.image:
            continue
        bb = img_blk.bbox
        aspect = bb.height / max(1.0, bb.width)
        draw_w = min(usable_w, max(48.0, bb.width))
        draw_h = min(h - m.top - m.bottom, draw_w * aspect)
        rel_link = links_rel_map.get(img_blk.image.asset_id, img_blk.image.file_path)
        rect_geom = _path_geometry_xml(m.left + tx, img_y + ty, m.left + draw_w + tx, img_y + draw_h + ty)
        rect_items.append(
            f'    <Rectangle Self="{spread_id}_rect_{idx}" ContentType="GraphicType" ItemLayer="u305" '
            f'AppliedObjectStyle="ObjectStyle/$ID/[Normal Graphics Frame]" ItemTransform="1 0 0 1 0 0">\n'
            f'{rect_geom}\n'
            f'      <Image Self="{spread_id}_img_{idx}" Space="RGB">\n'
            f'        <Link Self="{spread_id}_lnk_{idx}" LinkResourceURI="file:{escape(rel_link)}"/>\n'
            f'      </Image>\n'
            f'    </Rectangle>'
        )
        img_y += draw_h + 10.0

    tf_cols = m.column_count if m.column_count <= 2 else 1
    tf_xml = (
        f'    <TextFrame Self="{text_frame_id}" ParentStory="{story_id}" ContentType="TextType" ItemLayer="u305" '
        f'AppliedObjectStyle="ObjectStyle/$ID/[Normal Text Frame]" PreviousTextFrame="{prev_frame}" NextTextFrame="{next_frame}" '
        f'ItemTransform="1 0 0 1 0 0">\n'
        f'{tf_geom}\n'
        f'      <TextFramePreference TextColumnCount="{tf_cols}" TextColumnGutter="{m.column_gutter}" InsetSpacing="0 0 0 0" FirstBaselineOffset="AscentOffset" VerticalJustification="TopAlign"/>\n'
        f'    </TextFrame>'
    )
    pn_xml = (
        f'    <TextFrame Self="{spread_id}_pn" ParentStory="{story_id}_pn_story" ContentType="TextType" ItemLayer="u305" '
        f'AppliedObjectStyle="ObjectStyle/$ID/[Normal Text Frame]" PreviousTextFrame="n" NextTextFrame="n" '
        f'ItemTransform="1 0 0 1 0 0">\n'
        f'{pn_geom}\n'
        f'    </TextFrame>'
    )
    if cloned_spread_shell is not None:
        return _instantiate_cloned_spread(cloned_spread_shell, spread_id, page_id, page_num, [tf_xml, pn_xml] + rect_items)

    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<idPkg:Spread xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">\n'
        f'  <Spread Self="{spread_id}" PageCount="1" BindingLocation="0" AllowPageShuffle="true" ShowMasterItems="true" ItemTransform="1 0 0 1 0 0">\n'
        f'    <Page Self="{page_id}" Name="{page_num}" AppliedMaster="{escape(master_self)}" '
        f'GeometricBounds="0 0 {h} {w}" ItemTransform="1 0 0 1 0 0">\n'
        f'      <MarginPreference ColumnCount="{m.column_count}" ColumnGutter="{m.column_gutter}" '
        f'Top="{m.top}" Bottom="{m.bottom}" Left="{m.left}" Right="{m.right}"/>\n'
        f'    </Page>\n'
        f'{tf_xml}\n'
        f'{pn_xml}\n'
        + ("\n".join(rect_items) + "\n" if rect_items else "")
        + "  </Spread>\n"
        "</idPkg:Spread>\n"
    )


def _build_page_number_story(story_id: str, page_num: int, style_id: str = "ParagraphStyle/$ID/NormalParagraphStyle") -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<idPkg:Story xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">\n'
        f'  <Story Self="{escape(story_id)}" TrackChanges="false">\n'
        f'    <ParagraphStyleRange AppliedParagraphStyle="{escape(style_id)}">\n'
        '      <CharacterStyleRange AppliedCharacterStyle="CharacterStyle/$ID/[No character style]">\n'
        f'        <Content>{page_num}</Content>\n'
        '      </CharacterStyleRange>\n'
        '    </ParagraphStyleRange>\n'
        '  </Story>\n'
        '</idPkg:Story>\n'
    )


def _strip_xmp_from_xml(xml_bytes: bytes) -> bytes:
    """Remove any XMP / MetadataPacket elements from cloned template XML."""
    try:
        root = ET.fromstring(xml_bytes)
        for parent in root.iter():
            to_remove = [
                child for child in list(parent)
                if "MetadataPacket" in child.tag or "xmpmeta" in child.tag.lower()
            ]
            for child in to_remove:
                parent.remove(child)
        return ET.tostring(root, encoding="utf-8", xml_declaration=True)
    except ET.ParseError:
        return xml_bytes


def _expand_se_blocks(text_blocks: list[DocumentBlock]) -> list[DocumentBlock]:
    """Split blocks that contain widely separated horizontal spans (e.g. 'Name:' and 'Date:') into exact-position blocks."""
    expanded: list[DocumentBlock] = []
    for blk in text_blocks:
        if blk.role == "table" or not blk.spans or not any(s.bbox is not None for s in blk.spans):
            expanded.append(blk)
            continue

        # Group spans into horizontal clusters where consecutive spans on the same line are <= 18pt apart
        sorted_spans = sorted(
            [s for s in blk.spans if s.text.strip()],
            key=lambda s: (round((s.bbox.y0 if s.bbox else blk.bbox.y0) / 10.0), s.bbox.x0 if s.bbox else blk.bbox.x0),
        )
        if not sorted_spans:
            expanded.append(blk)
            continue

        clusters: list[list] = [[sorted_spans[0]]]
        for sp in sorted_spans[1:]:
            prev_sp = clusters[-1][-1]
            py = prev_sp.bbox.y0 if prev_sp.bbox else blk.bbox.y0
            cy = sp.bbox.y0 if sp.bbox else blk.bbox.y0
            px1 = prev_sp.bbox.x1 if prev_sp.bbox else blk.bbox.x1
            cx0 = sp.bbox.x0 if sp.bbox else blk.bbox.x0
            if abs(cy - py) < 8.0 and (cx0 - px1) > 24.0:
                clusters.append([sp])
            else:
                clusters[-1].append(sp)

        if len(clusters) == 1:
            expanded.append(blk)
        else:
            for c_idx, cl in enumerate(clusters):
                xs0 = [s.bbox.x0 for s in cl if s.bbox]
                ys0 = [s.bbox.y0 for s in cl if s.bbox]
                xs1 = [s.bbox.x1 for s in cl if s.bbox]
                ys1 = [s.bbox.y1 for s in cl if s.bbox]
                c_bbox = BBox(
                    x0=min(xs0) if xs0 else blk.bbox.x0,
                    y0=min(ys0) if ys0 else blk.bbox.y0,
                    x1=max(xs1) if xs1 else blk.bbox.x1,
                    y1=max(ys1) if ys1 else blk.bbox.y1,
                )
                c_copy = blk.model_copy(deep=True)
                c_copy.block_id = f"{blk.block_id}_c{c_idx}"
                c_copy.bbox = c_bbox
                c_copy.spans = cl
                c_copy.text = " ".join(s.text.strip() for s in cl)
                expanded.append(c_copy)
    return expanded


def _build_positioned_spread_xml(
    spread_id: str,
    page_id: str,
    page_num: int,
    template: TemplateSpec,
    text_blocks: list[DocumentBlock],
    story_ids_by_block: dict[str, str],
    image_blocks: list[DocumentBlock],
    links_rel_map: dict[str, str],
    vectors: list | None = None,
    swatch_lookup: dict[tuple[int, int, int], str] | None = None,
    cloned_spread_shell: bytes | None = None,
    tx: float = 0.0,
    ty: float = 0.0,
    object_style_map: dict[str, str] | None = None,
    sample_attrs_by_block: dict[str, dict] | None = None,
    tpl_spread_items: dict[tuple[str, str], LET._Element] | None = None,
) -> str | bytes:
    w = template.page_width_pt
    h = template.page_height_pt
    m = template.margins
    master_self = "ub0" if template.extraction_method != "idml_xml" else (template.master_spreads[0].self_id if template.master_spreads else "ub0")

    # Pick existing template object styles for graphics/lines/objects if available
    default_gfx_style = next(
        (os_s.self_id for os_s in template.object_styles if "$ID/" not in os_s.self_id and any(k in os_s.name.lower() for k in ("graphic", "image", "line", "box", "frame"))),
        "ObjectStyle/$ID/[Normal Graphics Frame]",
    )

    # Emit real <GraphicLine> objects for standalone rules/answer lines, and <Rectangle> for curved boxes / page borders
    table_boxes = [b.bbox for b in text_blocks if b.role == "table"]
    line_items: list[str] = []
    vec_rect_items: list[str] = []
    for v_idx, vec in enumerate(vectors or [], start=1):
        vb = vec.bbox
        in_table = any(
            vb.x0 >= tb.x0 - 4 and vb.x1 <= tb.x1 + 4 and vb.y0 >= tb.y0 - 4 and vb.y1 <= tb.y1 + 4
            for tb in table_boxes
        )
        if in_table:
            continue
        vw = vb.x1 - vb.x0
        vh = vb.y1 - vb.y0
        if vh <= 3.0 and vw >= 20.0:
            lx0, ly0 = _snap(max(12.0, vb.x0)) + tx, _snap(max(12.0, (vb.y0 + vb.y1) * 0.5)) + ty
            lx1 = _snap(min(w - 12.0, vb.x1)) + tx
            stroke_swatch = _rgb_to_swatch_id(vec.stroke_rgb, swatch_lookup) if vec.stroke_rgb else (_rgb_to_swatch_id(vec.fill_rgb, swatch_lookup) if vec.fill_rgb else "Color/Black")
            line_items.append(
                f'    <GraphicLine Self="{spread_id}_line_{v_idx}" ContentType="Unassigned" ItemLayer="u305" '
                f'AppliedObjectStyle="{escape(default_gfx_style)}" StrokeWeight="{max(0.5, vec.stroke_width):.2f}" '
                f'StrokeColor="{escape(stroke_swatch)}" ItemTransform="1 0 0 1 0 0">\n'
                f'      <Properties><PathGeometry><GeometryPathType PathOpen="true"><PathPointArray>\n'
                f'        <PathPointType Anchor="{lx0} {ly0}" LeftDirection="{lx0} {ly0}" RightDirection="{lx0} {ly0}"/>\n'
                f'        <PathPointType Anchor="{lx1} {ly0}" LeftDirection="{lx1} {ly0}" RightDirection="{lx1} {ly0}"/>\n'
                f'      </PathPointArray></GeometryPathType></PathGeometry></Properties>\n'
                f'    </GraphicLine>'
            )
        elif vh > 12.0 and vw >= 20.0 and (getattr(vec, "has_curves", False) or (vw >= w * 0.65 and vh >= h * 0.65)):
            rx0, ry0 = _snap(max(0.0, vb.x0)) + tx, _snap(max(0.0, vb.y0)) + ty
            rx1, ry1 = _snap(min(w, vb.x1)) + tx, _snap(min(h, vb.y1)) + ty
            geom = _path_geometry_xml(rx0, ry0, rx1, ry1)
            stroke_attr = f' StrokeWeight="{max(0.25, vec.stroke_width):.2f}" StrokeColor="Color/Black"' if vec.stroke_rgb else ""
            corner_attr = ""
            if getattr(vec, "has_curves", False):
                cr = max(2.0, float(getattr(vec, "corner_radius", 6.0) or 6.0))
                corner_attr = (
                    f' TopLeftCornerOption="RoundedCorner" TopRightCornerOption="RoundedCorner" '
                    f'BottomLeftCornerOption="RoundedCorner" BottomRightCornerOption="RoundedCorner" '
                    f'TopLeftCornerRadius="{cr}" TopRightCornerRadius="{cr}" '
                    f'BottomLeftCornerRadius="{cr}" BottomRightCornerRadius="{cr}"'
                )
            vec_rect_items.append(
                f'    <Rectangle Self="{spread_id}_vec_{v_idx}" ContentType="Unassigned" ItemLayer="u305" '
                f'AppliedObjectStyle="{escape(default_gfx_style)}"{stroke_attr}{corner_attr} ItemTransform="1 0 0 1 0 0">\n'
                f'{geom}\n'
                f'    </Rectangle>'
            )

    # Sort text blocks by (y, x), snap to 0.75pt grid, clamp within page bounds, and guarantee 0 frame overlap
    ordered_tb = sorted(text_blocks, key=lambda b: (round(b.bbox.y0 / 10.0), b.bbox.x0))
    placed_boxes: list[tuple[float, float, float, float]] = []
    frame_items: list[str] = []
    for idx, blk in enumerate(ordered_tb):
        st_id = story_ids_by_block[blk.block_id]
        bb = blk.bbox
        x0 = _snap(max(12.0, min(w - 60.0, bb.x0)))
        y0 = _snap(max(12.0, min(h - 36.0, bb.y0)))

        next_x0 = w - 12.0
        for nxt in ordered_tb[idx + 1 :]:
            if abs(nxt.bbox.y0 - bb.y0) < 14.0 and nxt.bbox.x0 > bb.x0 + 10.0:
                next_x0 = min(next_x0, _snap(nxt.bbox.x0) - 4.0)
                break

        if blk.role == "table" and blk.table is not None:
            y1 = _snap(min(h - 12.0, max(bb.y1 + 24.0, y0 + blk.table.rows * 24.0 + 12.0)))
            x1 = _snap(min(w - 12.0, max(bb.x1 + 8.0, x0 + 48.0)))
        else:
            y1 = _snap(min(h - 12.0, max(bb.y1 + 6.0, y0 + 18.0)))
            x1 = _snap(min(next_x0, max(bb.x1 + 18.0, x0 + 48.0)))
            x1 = max(x1, min(next_x0, x0 + 24.0))

        # Ensure zero 2D overlap against any already-placed frame
        for px0, py0, px1, py1 in placed_boxes:
            if not (x1 <= px0 + 0.5 or x0 >= px1 - 0.5 or y1 <= py0 + 0.5 or y0 >= py1 - 0.5):
                if abs(y0 - py0) < 12.0 and x0 >= px1 - 12.0:
                    x0 = _snap(px1 + 1.5)
                    x1 = max(x1, min(w - 12.0, x0 + 24.0))
                elif y0 < py0 < y1:
                    y1 = _snap(max(y0 + 12.0, py0 - 1.5))
                elif py0 <= y0 < py1:
                    shift = (py1 + 1.5) - y0
                    y0 = _snap(py1 + 1.5)
                    y1 = _snap(min(h - 12.0, y1 + shift))

        placed_boxes.append((x0, y0, x1, y1))
        s_attrs = (sample_attrs_by_block or {}).get(blk.block_id, {})
        tpl_key = (s_attrs.get("spread_path", ""), s_attrs.get("element_self", ""))
        tpl_el = (tpl_spread_items or {}).get(tpl_key)
        if tpl_el is not None:
            frame_items.append(
                _clone_template_spread_item(
                    tpl_el,
                    new_self=f"tf_{blk.block_id}",
                    x0=x0 + tx,
                    y0=y0 + ty,
                    x1=x1 + tx,
                    y1=y1 + ty,
                    new_parent_story=st_id,
                )
            )
        else:
            geom = _path_geometry_xml(x0 + tx, y0 + ty, x1 + tx, y1 + ty)
            obj_style = s_attrs.get("applied_object_style_id") or (object_style_map or {}).get(blk.block_id) or "ObjectStyle/$ID/[Normal Text Frame]"
            tfp_dict = s_attrs.get("text_frame_preference") or {}
            if tfp_dict:
                tfp_attrs_str = " ".join(f'{escape(str(k))}="{escape(str(v))}"' for k, v in tfp_dict.items())
            else:
                tfp_attrs_str = 'TextColumnCount="1" TextColumnGutter="12" InsetSpacing="0 0 0 0" FirstBaselineOffset="AscentOffset" VerticalJustification="TopAlign"'
            frame_items.append(
                f'    <TextFrame Self="tf_{blk.block_id}" ParentStory="{st_id}" ContentType="TextType" ItemLayer="u305" '
                f'AppliedObjectStyle="{escape(obj_style)}" PreviousTextFrame="n" NextTextFrame="n" '
                f'ItemTransform="1 0 0 1 0 0">\n'
                f'{geom}\n'
                f'      <TextFramePreference {tfp_attrs_str}/>\n'
                f'    </TextFrame>'
            )

    rect_items: list[str] = []
    for idx, img_blk in enumerate(image_blocks, start=1):
        if not img_blk.image:
            continue
        bb = img_blk.bbox
        rel_link = links_rel_map.get(img_blk.image.asset_id, img_blk.image.file_path)
        s_attrs = (sample_attrs_by_block or {}).get(img_blk.block_id, {})
        tpl_key = (s_attrs.get("spread_path", ""), s_attrs.get("element_self", ""))
        tpl_el = (tpl_spread_items or {}).get(tpl_key)
        if tpl_el is not None:
            rect_items.append(
                _clone_template_spread_item(
                    tpl_el,
                    new_self=f"{spread_id}_rect_{idx}",
                    x0=bb.x0 + tx,
                    y0=bb.y0 + ty,
                    x1=bb.x1 + tx,
                    y1=bb.y1 + ty,
                    rel_link=rel_link,
                )
            )
        else:
            rect_geom = _path_geometry_xml(bb.x0 + tx, bb.y0 + ty, bb.x1 + tx, bb.y1 + ty)
            img_obj_style = s_attrs.get("applied_object_style_id") or (object_style_map or {}).get(img_blk.block_id) or default_gfx_style
            rect_items.append(
                f'    <Rectangle Self="{spread_id}_rect_{idx}" ContentType="GraphicType" ItemLayer="u305" '
                f'AppliedObjectStyle="{escape(img_obj_style)}" ItemTransform="1 0 0 1 0 0">\n'
                f'{rect_geom}\n'
                f'      <Image Self="{spread_id}_img_{idx}" Space="RGB">\n'
                f'        <Link Self="{spread_id}_lnk_{idx}" LinkResourceURI="file:{escape(rel_link)}"/>\n'
                f'      </Image>\n'
                f'    </Rectangle>'
            )

    if cloned_spread_shell is not None:
        return _instantiate_cloned_spread(cloned_spread_shell, spread_id, page_id, page_num, vec_rect_items + line_items + frame_items + rect_items)

    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<idPkg:Spread xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" DOMVersion="19.0">\n'
        f'  <Spread Self="{spread_id}" PageCount="1" BindingLocation="0" AllowPageShuffle="true" ShowMasterItems="true" ItemTransform="1 0 0 1 0 0">\n'
        f'    <Page Self="{page_id}" Name="{page_num}" AppliedMaster="{escape(master_self)}" '
        f'GeometricBounds="0 0 {h} {w}" ItemTransform="1 0 0 1 0 0">\n'
        f'      <MarginPreference ColumnCount="{m.column_count}" ColumnGutter="{m.column_gutter}" '
        f'Top="{m.top}" Bottom="{m.bottom}" Left="{m.left}" Right="{m.right}"/>\n'
        f'    </Page>\n'
        + ("\n".join(vec_rect_items) + "\n" if vec_rect_items else "")
        + ("\n".join(line_items) + "\n" if line_items else "")
        + ("\n".join(frame_items) + "\n" if frame_items else "")
        + ("\n".join(rect_items) + "\n" if rect_items else "")
        + "  </Spread>\n"
        "</idPkg:Spread>\n"
    )


def build_idml(
    doc_ir: DocumentIR,
    template: TemplateSpec,
    match_plan: MatchPlan,
    output_idml_path: Path,
    mode: str = "se",
    stream_blocks: list[DocumentBlock] | None = None,
) -> tuple[Path, list[dict]]:
    style_map = {m.block_id: m.applied_paragraph_style_id for m in match_plan.matched_blocks}
    table_style_map = {m.block_id: (m.applied_table_style_id or "") for m in match_plan.matched_blocks}
    object_style_map = {m.block_id: (m.applied_object_style_id or "") for m in match_plan.matched_blocks}
    sample_attrs_by_block = {m.block_id: dict(m.matched_sample_attrs) for m in match_plan.matched_blocks if m.matched_sample_attrs}

    valid_char_styles: dict[str, str] = {}
    for cs in template.character_styles:
        low = cs.name.lower()
        if "bold" in low and "italic" in low:
            valid_char_styles["bold_italic"] = cs.self_id
        elif "bold" in low:
            valid_char_styles["bold"] = cs.self_id
        elif "italic" in low:
            valid_char_styles["italic"] = cs.self_id

    links_dir = output_idml_path.parent / "Links"
    links_dir.mkdir(parents=True, exist_ok=True)
    links_rel_map: dict[str, str] = {}

    active_blocks = stream_blocks if stream_blocks is not None else [b for p in doc_ir.pages for b in p.blocks]
    for blk in active_blocks:
        if blk.role == "image" and blk.image:
            src = Path(blk.image.file_path)
            if src.exists():
                dst = links_dir / src.name
                shutil.copy2(src, dst)
                links_rel_map[blk.image.asset_id] = f"Links/{src.name}"
        elif blk.role == "equation" and blk.equation_crop_path:
            src = Path(blk.equation_crop_path)
            if src.exists():
                dst = links_dir / src.name
                shutil.copy2(src, dst)
                links_rel_map[blk.block_id] = f"Links/{src.name}"

    spread_refs: list[str] = []
    story_refs: list[str] = []
    spread_srcs: list[str] = []
    story_srcs: list[str] = []
    story_ids: list[str] = []
    master_story_ids: list[str] = []
    source_map: list[dict] = []

    g_cfg = load_global_config()
    allow_invented_boxes = bool(g_cfg.get("boxes", {}).get("allow_invented", False))
    color_tol = float(g_cfg.get("color", {}).get("cluster_tolerance", 18.0))
    allow_se_swatches = (mode == "se") or bool(g_cfg.get("tg", {}).get("allow_source_colors", False))

    smap_cfg = load_style_map(mode)
    cell_style_by_name = {cs.name: cs.self_id for cs in getattr(template, "cell_styles", [])}
    raw_table_cfg = smap_cfg.get("table", {}) if isinstance(smap_cfg.get("table"), dict) else {}
    cell_style_cfg: dict[str, str] = {}
    for ck in ("header_cell", "body_cell", "answer_cell"):
        cval = raw_table_cfg.get(ck)
        if isinstance(cval, str) and cval:
            cell_style_cfg[ck] = cval if cval.startswith("CellStyle/") else cell_style_by_name.get(cval, "CellStyle/$ID/[None]")

    raw_rgbs: list[list[float]] = []
    if allow_se_swatches:
        for p in doc_ir.pages:
            for v in p.vectors:
                if v.fill_rgb:
                    raw_rgbs.append(v.fill_rgb)
                if v.stroke_rgb:
                    raw_rgbs.append(v.stroke_rgb)
    clustered_swatches, swatch_lookup = _cluster_rgb_swatches(raw_rgbs, tol=color_tol)

    cloned_spread_shell: bytes | None = None
    tpl_designmap_bytes: bytes | None = None
    tpl_spread_items: dict[tuple[str, str], LET._Element] = {}
    tpl_stories: dict[str, bytes] = {}
    tx, ty = 0.0, 0.0

    with zipfile.ZipFile(output_idml_path, "w") as zf:
        is_idml_tpl = bool(template.raw_idml_path and Path(template.raw_idml_path).exists() and zipfile.is_zipfile(template.raw_idml_path))
        copied_entries: set[str] = set()
        cloned_resources = False
        master_spread_files: list[str] = []

        if is_idml_tpl:
            with zipfile.ZipFile(template.raw_idml_path, "r") as tpl_zf:
                tpl_names = tpl_zf.namelist()
                # 1. Uncompressed mimetype must be first entry per IDML spec (byte-identical)
                if "mimetype" in tpl_names:
                    zf.writestr("mimetype", tpl_zf.read("mimetype"), compress_type=zipfile.ZIP_STORED)
                else:
                    zf.writestr("mimetype", IDML_MIMETYPE, compress_type=zipfile.ZIP_STORED)
                copied_entries.add("mimetype")

                # 2. Byte-identical copy of META-INF/*, XML/*, MasterSpreads/*, Resources/* (never alter template properties/swatches/styles)
                for entry in tpl_names:
                    if entry.endswith("/") or entry == "mimetype":
                        continue
                    if entry.startswith(("META-INF/", "XML/", "MasterSpreads/", "Resources/")):
                        raw_bytes = tpl_zf.read(entry)
                        zf.writestr(entry, raw_bytes, compress_type=zipfile.ZIP_DEFLATED)
                        copied_entries.add(entry)
                        if entry.startswith("Resources/"):
                            cloned_resources = True
                        if entry.startswith("MasterSpreads/") and entry.endswith(".xml"):
                            master_spread_files.append(entry)
                            try:
                                m_root = LET.fromstring(raw_bytes)
                                for el in m_root.iter():
                                    ps = el.get("ParentStory")
                                    if ps and ps not in master_story_ids:
                                        master_story_ids.append(ps)
                            except LET.XMLSyntaxError:
                                pass

                # Copy any master-referenced stories verbatim
                for m_sid in master_story_ids:
                    m_story_path = f"Stories/Story_{m_sid}.xml"
                    if m_story_path in tpl_names and m_story_path not in copied_entries:
                        zf.writestr(m_story_path, tpl_zf.read(m_story_path), compress_type=zipfile.ZIP_DEFLATED)
                        copied_entries.add(m_story_path)
                        story_srcs.append(m_story_path)
                        story_refs.append(f'  <idPkg:Story src="{m_story_path}"/>')

                cloned_spread_shell, tx, ty, _ = _extract_template_spread_shell(tpl_zf)
                tpl_spread_items, tpl_stories = _load_template_elements(tpl_zf)
                if "designmap.xml" in tpl_names:
                    tpl_designmap_bytes = tpl_zf.read("designmap.xml")
        else:
            zf.writestr("mimetype", IDML_MIMETYPE, compress_type=zipfile.ZIP_STORED)
            copied_entries.add("mimetype")

        if "META-INF/container.xml" not in copied_entries:
            zf.writestr("META-INF/container.xml", CONTAINER_XML, compress_type=zipfile.ZIP_DEFLATED)
        if "XML/Tags.xml" not in copied_entries:
            zf.writestr("XML/Tags.xml", TAGS_XML, compress_type=zipfile.ZIP_DEFLATED)
        if "XML/BackingStory.xml" not in copied_entries:
            zf.writestr("XML/BackingStory.xml", BACKING_STORY_XML, compress_type=zipfile.ZIP_DEFLATED)

        if not cloned_resources:
            zf.writestr("Resources/Styles.xml", _build_styles_xml(template), compress_type=zipfile.ZIP_DEFLATED)
            zf.writestr("Resources/Graphic.xml", _build_graphic_xml(template, clustered_swatches), compress_type=zipfile.ZIP_DEFLATED)
            zf.writestr("Resources/Fonts.xml", _build_fonts_xml(template), compress_type=zipfile.ZIP_DEFLATED)
            zf.writestr("Resources/Preferences.xml", _build_preferences_xml(template), compress_type=zipfile.ZIP_DEFLATED)
            zf.writestr("MasterSpreads/MasterSpread_ub0.xml", _build_master_spread_xml(template, doc_ir.source_filename), compress_type=zipfile.ZIP_DEFLATED)
            master_spread_files.append("MasterSpreads/MasterSpread_ub0.xml")
            header_style = next(
                (s.self_id for s in template.paragraph_styles if "running header" in s.name.lower() or "header" in s.name.lower()),
                "ParagraphStyle/$ID/NormalParagraphStyle",
            )
            footer_style = next(
                (s.self_id for s in template.paragraph_styles if "footer" in s.name.lower() or "caption" in s.name.lower()),
                "ParagraphStyle/$ID/NormalParagraphStyle",
            )
            hdr_title = escape(Path(doc_ir.source_filename).stem)
            zf.writestr("Stories/Story_ub_hdr_st.xml", _build_master_story_xml("ub_hdr_st", header_style, f"<Content>{hdr_title}</Content>"), compress_type=zipfile.ZIP_DEFLATED)
            zf.writestr("Stories/Story_ub_ftr_st.xml", _build_master_story_xml("ub_ftr_st", footer_style, "<Content><?ACE 18?></Content>"), compress_type=zipfile.ZIP_DEFLATED)
            story_refs.extend(['  <idPkg:Story src="Stories/Story_ub_hdr_st.xml"/>', '  <idPkg:Story src="Stories/Story_ub_ftr_st.xml"/>'])
            story_srcs.extend(["Stories/Story_ub_hdr_st.xml", "Stories/Story_ub_ftr_st.xml"])
            story_ids.extend(["ub_hdr_st", "ub_ftr_st"])
        elif not master_spread_files:
            zf.writestr("MasterSpreads/MasterSpread_ub0.xml", _build_master_spread_xml(template), compress_type=zipfile.ZIP_DEFLATED)
            master_spread_files.append("MasterSpreads/MasterSpread_ub0.xml")

        # 3. Pour ordered content stream: SE keeps exact PDF positions + template styles; TG pours into threaded template frames
        if mode == "se":
            for page in doc_ir.pages:
                p_num = page.page_number
                spread_id = f"spd_{p_num}"
                page_id = f"pg_{p_num}"

                raw_text_blocks = [b for b in page.blocks if b.role != "image"]
                text_blocks = _expand_se_blocks(raw_text_blocks)
                for tb in text_blocks:
                    if tb.block_id not in style_map:
                        base_id = tb.block_id.rsplit("_c", 1)[0]
                        style_map[tb.block_id] = style_map.get(base_id, "ParagraphStyle/$ID/NormalParagraphStyle")
                        table_style_map[tb.block_id] = table_style_map.get(base_id, "")
                        object_style_map[tb.block_id] = object_style_map.get(base_id, "")
                        if base_id in sample_attrs_by_block:
                            sample_attrs_by_block[tb.block_id] = sample_attrs_by_block[base_id]
                image_blocks = [b for b in page.blocks if b.role == "image"]

                story_ids_by_block: dict[str, str] = {}
                for blk in text_blocks:
                    st_id = f"st_{blk.block_id}"
                    story_ids_by_block[blk.block_id] = st_id
                    s_attrs = sample_attrs_by_block.get(blk.block_id, {})
                    tpl_st_bytes = tpl_stories.get(s_attrs.get("story_id", ""))
                    cloned_story = (
                        _clone_template_story(
                            tpl_st_bytes,
                            st_id,
                            blk,
                            style_map.get(blk.block_id, ""),
                            valid_char_styles,
                        )
                        if tpl_st_bytes is not None
                        else None
                    )
                    story_xml = cloned_story if cloned_story is not None else _build_story_xml(
                        st_id, [blk], style_map, table_style_map, valid_char_styles, swatch_lookup,
                        cell_style_cfg=cell_style_cfg, allow_invented_boxes=allow_invented_boxes,
                        sample_attrs_by_block=sample_attrs_by_block,
                    )
                    st_path = f"Stories/Story_{st_id}.xml"
                    zf.writestr(st_path, story_xml, compress_type=zipfile.ZIP_DEFLATED)
                    story_refs.append(f'  <idPkg:Story src="{st_path}"/>')
                    story_srcs.append(st_path)
                    story_ids.append(st_id)
                    source_map.append({
                        "pdf_page": p_num,
                        "block_id": blk.block_id,
                        "indd_page": p_num,
                        "frame_id": f"tf_{blk.block_id}",
                    })

                spread_xml = _build_positioned_spread_xml(
                    spread_id=spread_id,
                    page_id=page_id,
                    page_num=p_num,
                    template=template,
                    text_blocks=text_blocks,
                    story_ids_by_block=story_ids_by_block,
                    image_blocks=image_blocks,
                    links_rel_map=links_rel_map,
                    vectors=page.vectors,
                    swatch_lookup=swatch_lookup,
                    cloned_spread_shell=cloned_spread_shell,
                    tx=tx,
                    ty=ty,
                    object_style_map=object_style_map,
                    sample_attrs_by_block=sample_attrs_by_block,
                    tpl_spread_items=tpl_spread_items,
                )
                sp_path = f"Spreads/Spread_{spread_id}.xml"
                zf.writestr(sp_path, spread_xml, compress_type=zipfile.ZIP_DEFLATED)
                spread_refs.append(f'  <idPkg:Spread src="{sp_path}"/>')
                spread_srcs.append(sp_path)
        else:
            pages_nums = sorted({b.page_number for b in active_blocks}) or [1]
            total_pages = len(pages_nums)
            main_story_id = "st_main"
            text_stream = [b for b in active_blocks if b.role != "image"]
            story_xml = _build_story_xml(
                main_story_id, text_stream, style_map, table_style_map, valid_char_styles, swatch_lookup,
                cell_style_cfg=cell_style_cfg, allow_invented_boxes=allow_invented_boxes,
                sample_attrs_by_block=sample_attrs_by_block,
            )
            st_path = f"Stories/Story_{main_story_id}.xml"
            zf.writestr(st_path, story_xml, compress_type=zipfile.ZIP_DEFLATED)
            story_refs.append(f'  <idPkg:Story src="{st_path}"/>')
            story_srcs.append(st_path)
            story_ids.append(main_story_id)

            for idx, p_num in enumerate(pages_nums):
                indd_page = idx + 1
                spread_id = f"spd_{indd_page}"
                page_id = f"pg_{indd_page}"
                tf_id = f"tf_{indd_page}"
                pn_story_id = f"{spread_id}_pn_story"
                prev_frame = f"tf_{indd_page - 1}" if idx > 0 else "n"
                next_frame = f"tf_{indd_page + 1}" if idx < total_pages - 1 else "n"

                page_imgs = [b for b in active_blocks if b.page_number == p_num and b.role == "image"]
                for b in active_blocks:
                    if b.page_number == p_num:
                        source_map.append({
                            "pdf_page": b.page_number,
                            "block_id": b.block_id,
                            "indd_page": indd_page,
                            "frame_id": tf_id if b.role != "image" else f"{spread_id}_rect",
                        })

                _pn_style = next((st.self_id for kw in ("page number", "folio", "footer", "running", "body") for st in template.paragraph_styles if kw in st.name.lower()), "ParagraphStyle/$ID/NormalParagraphStyle")
                pn_story_xml = _build_page_number_story(pn_story_id, indd_page, _pn_style)
                spread_xml = _build_spread_xml(
                    spread_id=spread_id,
                    page_id=page_id,
                    page_num=indd_page,
                    template=template,
                    text_frame_id=tf_id,
                    story_id=main_story_id,
                    prev_frame=prev_frame,
                    next_frame=next_frame,
                    image_blocks=page_imgs,
                    links_rel_map=links_rel_map,
                    cloned_spread_shell=cloned_spread_shell,
                    tx=tx,
                    ty=ty,
                )
                pn_path = f"Stories/Story_{pn_story_id}.xml"
                sp_path = f"Spreads/Spread_{spread_id}.xml"
                zf.writestr(pn_path, pn_story_xml, compress_type=zipfile.ZIP_DEFLATED)
                zf.writestr(sp_path, spread_xml, compress_type=zipfile.ZIP_DEFLATED)
                story_refs.append(f'  <idPkg:Story src="{pn_path}"/>')
                story_srcs.append(pn_path)
                spread_refs.append(f'  <idPkg:Spread src="{sp_path}"/>')
                spread_srcs.append(sp_path)
                story_ids.append(pn_story_id)

        master_refs = "\n".join(f'  <idPkg:MasterSpread src="{escape(mp)}"/>' for mp in master_spread_files)

        # 4. Valid IDML designmap.xml (cloned from template when available, else generated)
        if tpl_designmap_bytes is not None:
            designmap_bytes = _build_cloned_designmap(tpl_designmap_bytes, spread_srcs, story_srcs, story_ids, master_story_ids)
            zf.writestr("designmap.xml", designmap_bytes, compress_type=zipfile.ZIP_DEFLATED)
        else:
            all_sids = master_story_ids + story_ids
            designmap = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                '<?aid style="50" type="document" readerVersion="6.0" featureSet="257" product="19.0(123)" ?>\n'
                '<Document xmlns:idPkg="http://ns.adobe.com/AdobeInDesign/idml/1.0/packaging" '
                f'DOMVersion="19.0" Self="d" ActiveLayer="u305" StoryList="{" ".join(all_sids)}">\n'
                '  <Layer Self="u305" Name="Layer 1" Visible="true" Locked="false" IgnoreWrap="false" ShowGuides="true" LockGuides="false" UI="true" Expendable="true" Printable="true">\n'
                '    <Properties><LayerColor type="enumeration">LightBlue</LayerColor></Properties>\n'
                '  </Layer>\n'
                '  <idPkg:Graphic src="Resources/Graphic.xml"/>\n'
                '  <idPkg:Fonts src="Resources/Fonts.xml"/>\n'
                '  <idPkg:Styles src="Resources/Styles.xml"/>\n'
                '  <idPkg:Preferences src="Resources/Preferences.xml"/>\n'
                '  <idPkg:Tags src="XML/Tags.xml"/>\n'
                f'{master_refs}\n'
                + "\n".join(spread_refs) + "\n"
                + "\n".join(story_refs) + "\n"
                '  <idPkg:BackingStory src="XML/BackingStory.xml"/>\n'
                '</Document>\n'
            )
            zf.writestr("designmap.xml", designmap, compress_type=zipfile.ZIP_DEFLATED)

    return output_idml_path, source_map
