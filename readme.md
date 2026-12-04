# PDF-to-INDD Template-Based Reconstruction System

## Objective

Develop an automated system that accepts two user inputs:

1. An original PDF document.
2. An Adobe InDesign template (.INDT or .INDD).

The system must reconstruct the PDF's content into a new, editable Adobe InDesign document using the supplied template's actual design properties.

## Core principle

The PDF is the source of truth for content.

The InDesign template is the source of truth for design and formatting.

Do not simply place the original PDF into InDesign as a graphic. Reconstruct its content using native InDesign objects.

## Processing pipeline

### Stage 1: Analyze PDF
- Extract all text, paragraphs and reading order.
- Identify headings, subheadings and body content.
- Extract images and graphics.
- Detect tables, equations, lists and captions.
- Extract page dimensions and coordinates.
- Identify scanned pages and perform OCR when required.

### Stage 2: Analyze InDesign template
- Open the supplied template using Adobe InDesign automation.
- Extract document dimensions and margins.
- Extract paragraph styles.
- Extract character styles.
- Extract object styles.
- Extract table and cell styles.
- Extract fonts and colors.
- Extract parent pages, headers and footers.
- Extract page layouts, columns and text frame properties.
- Preserve existing template design elements.

### Stage 3: Intelligent content matching
- Map PDF titles to appropriate template title styles.
- Map headings to matching heading styles.
- Map paragraphs to body styles.
- Map captions to caption styles.
- Map tables to template table styles.
- Map figures to template image properties.
- Map footnotes and references to their respective styles.
- Maintain content hierarchy and reading order.
- Handle missing styles through explicit fallback rules.

### Stage 4: Generate InDesign document
- Create a new document based on the supplied template.
- Generate the required pages.
- Create native editable text frames.
- Insert extracted images and graphics.
- Reconstruct tables as native InDesign tables.
- Apply actual template paragraph and character styles.
- Link text frames across pages.
- Preserve parent-page elements.
- Apply correct page numbering.
- Save the output as an actual .indd file.
- Export an .idml file and PDF.

### Stage 5: Quality assurance
- Compare extracted text against generated document content.
- Detect missing or duplicated text.
- Detect overset text frames.
- Detect missing fonts.
- Detect missing images.
- Validate style application.
- Validate page dimensions and margins.
- Check table completeness.
- Render the generated document and perform visual comparison.

## Output files
- final_document.indd
- final_document.idml
- final_document.pdf
- conversion_report.json
- conversion_preview/

## Technical requirements
- React frontend.
- Python backend using Django or FastAPI.
- PyMuPDF for PDF extraction.
- OCR engine for scanned PDFs.
- OpenCV for layout analysis.
- JSON intermediate document representation.
- Adobe InDesign UXP scripting or supported ExtendScript automation for native document creation.
- PostgreSQL for job and template metadata.
- Background job processing for large documents.

## Critical restrictions
- Never treat the entire original PDF page as a single image.
- Never discard content because a style is missing.
- Never silently substitute fonts without reporting it.
- Never claim successful conversion if the generated INDD file cannot be opened in Adobe InDesign.
- Never claim 100% visual accuracy without validation.

Build this as a modular, production-ready application. Start with a working MVP supporting text-based PDFs and one supplied INDT template, then extend it to complex books, tables, graphics and scanned documents.