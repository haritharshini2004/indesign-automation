from typing import Any, Literal, Optional
from pydantic import BaseModel, Field


BlockRole = Literal[
    "title",
    "heading_1",
    "heading_2",
    "heading_3",
    "paragraph",
    "list_item",
    "caption",
    "footnote",
    "equation",
    "table",
    "image",
]


class BBox(BaseModel):
    x0: float
    y0: float
    x1: float
    y1: float

    @property
    def width(self) -> float:
        return max(0.0, self.x1 - self.x0)

    @property
    def height(self) -> float:
        return max(0.0, self.y1 - self.y0)


class TextSpan(BaseModel):
    text: str
    font_name: str = "Helvetica"
    font_size: float = 11.0
    bold: bool = False
    italic: bool = False
    color_hex: str = "#000000"
    bbox: Optional[BBox] = None
    origin_y: Optional[float] = None


class VectorRectIR(BaseModel):
    bbox: BBox
    fill_rgb: Optional[list[float]] = None
    stroke_rgb: Optional[list[float]] = None
    stroke_width: float = 0.75
    has_curves: bool = False
    corner_radius: float = 0.0


class TableCellIR(BaseModel):
    row: int
    col: int
    text: str
    is_header: bool = False
    bbox: Optional[BBox] = None
    spans: list[TextSpan] = Field(default_factory=list)


class TableIR(BaseModel):
    rows: int
    cols: int
    cells: list[TableCellIR] = Field(default_factory=list)


class ImageIR(BaseModel):
    asset_id: str
    file_path: str
    ext: str
    pixel_width: int
    pixel_height: int


class DocumentBlock(BaseModel):
    block_id: str
    page_number: int
    reading_order: int
    role: BlockRole
    bbox: BBox
    text: str = ""
    spans: list[TextSpan] = Field(default_factory=list)
    table: Optional[TableIR] = None
    image: Optional[ImageIR] = None
    alignment: Literal["left", "center", "right", "justify"] = "left"
    color_hex: str = "#000000"
    space_before_pt: float = 0.0
    space_after_pt: float = 6.0
    measured_font: str = "Helvetica"
    measured_size: float = 11.0
    measured_bold: bool = False
    measured_italic: bool = False
    measured_indent: float = 0.0
    after_page_break: bool = False
    linked_caption_id: Optional[str] = None
    list_group_id: Optional[str] = None
    # Structure-based list detection (list_structure.py). list_detected: True = confirmed list item,
    # False = looked like a list but failed evidence checks, None = not evaluated.
    list_detected: Optional[bool] = None
    list_kind: Optional[str] = None      # bullet | dash | number | alpha | roman
    list_marker: Optional[str] = None
    list_level: int = 0
    list_text_indent: Optional[float] = None   # x where item body text starts (hanging indent)
    equation_crop_path: Optional[str] = None


class PageIR(BaseModel):
    page_number: int
    width_pt: float
    height_pt: float
    column_count: int = 1
    is_scanned: bool = False
    ocr_applied: bool = False
    blocks: list[DocumentBlock] = Field(default_factory=list)
    vectors: list[VectorRectIR] = Field(default_factory=list)


class DocumentIR(BaseModel):
    source_filename: str
    page_count: int
    median_body_font_size: float = 11.0
    fonts_used: list[str] = Field(default_factory=list)
    pages: list[PageIR] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class ParagraphStyleSpec(BaseModel):
    self_id: str
    name: str
    font_family: str = "Times New Roman"
    font_style: str = "Regular"
    point_size: float = 11.0
    leading: Optional[float] = None
    space_before: float = 0.0
    space_after: float = 6.0
    justification: str = "LeftAlign"
    fill_color: str = "Color/Black"
    based_on: Optional[str] = None
    inferred_role: Optional[str] = None


class CharacterStyleSpec(BaseModel):
    self_id: str
    name: str
    font_family: Optional[str] = None
    font_style: Optional[str] = None
    point_size: Optional[float] = None
    fill_color: Optional[str] = None


class ObjectStyleSpec(BaseModel):
    self_id: str
    name: str
    stroke_color: Optional[str] = None
    stroke_weight: float = 0.0
    fill_color: Optional[str] = None


class TableStyleSpec(BaseModel):
    self_id: str
    name: str
    header_cell_style: Optional[str] = None
    body_cell_style: Optional[str] = None
    stroke_color: str = "Color/Black"
    stroke_weight: float = 0.5


class ColorSwatchSpec(BaseModel):
    self_id: str
    name: str
    space: str = "RGB"
    values: list[float] = Field(default_factory=lambda: [0.0, 0.0, 0.0])


class MarginSpec(BaseModel):
    top: float = 54.0
    bottom: float = 54.0
    left: float = 54.0
    right: float = 54.0
    column_count: int = 1
    column_gutter: float = 12.0


class MasterElementSpec(BaseModel):
    kind: Literal["text", "page_number", "rect"]
    bbox: BBox
    text: str = ""
    applied_paragraph_style: Optional[str] = None


class MasterSpreadSpec(BaseModel):
    self_id: str
    name: str
    elements: list[MasterElementSpec] = Field(default_factory=list)


class TemplateSpec(BaseModel):
    source_filename: str
    source_format: str
    extraction_method: str
    page_width_pt: float = 612.0
    page_height_pt: float = 792.0
    margins: MarginSpec = Field(default_factory=MarginSpec)
    paragraph_styles: list[ParagraphStyleSpec] = Field(default_factory=list)
    character_styles: list[CharacterStyleSpec] = Field(default_factory=list)
    object_styles: list[ObjectStyleSpec] = Field(default_factory=list)
    table_styles: list[TableStyleSpec] = Field(default_factory=list)
    fonts: list[str] = Field(default_factory=list)
    colors: list[ColorSwatchSpec] = Field(default_factory=list)
    master_spreads: list[MasterSpreadSpec] = Field(default_factory=list)
    sample_snippets: list[dict[str, str]] = Field(default_factory=list)
    raw_idml_path: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
