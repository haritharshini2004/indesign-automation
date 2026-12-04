# Changelog

All generic PDF-to-IDML conversion rules implemented and verified:

1. **Externalized Configuration (`global_config.json`, `style_map_se.json`, `style_map_tg.json`)**
   - Moved text joining/dehyphenation, artifact regexes & margin zones, classification rules, forbidden styles (`NormalParagraphStyle`), color clustering tolerance & swatch naming (`SE_{role}`), SE grid snap (`0.75 pt`), TG strict flags (`allow_source_colors=false`, `allow_local_formatting=false`), and validation rules out of Python code into JSON/YAML configs.
   - Verified via `test_generic_pipeline.py` across 3 distinct PDF types.

2. **Print Artifact Removal & Text Integrity (`clean.py`, `extract.py`)**
   - Pattern- and margin-based removal of browser timestamps, URLs, and `n/N` page counters.
   - Whole-span table cell assignment and stacked fraction / mixed-number grouping (`6 1/2`, `64 3/4`) preserving reading order.

3. **Closed Style Mapping & Forbidden Style Enforcement (`catalog.py`, `map_styles.py`)**
   - Block types map strictly through `style_map_<mode>.json` and template `StyleCatalog`, never falling back to `NormalParagraphStyle`.

4. **IDML Validity, Unique `Self` IDs & Real Tables/Lines (`idml_builder.py`)**
   - Namespaced table, row, column, and cell IDs (`<storyId>_tbl<n>_r<r>_c<c>`) and enforced global `Self` ID uniqueness across the entire IDML package.
   - Replaced hairline-rectangle lines with real `<GraphicLine>` elements and emitted real `<Table>` / `<Cell>` elements with clustered named swatches (`SE_Blue_Light`, `SE_Border_Gray`) in SE mode and zero `SE_` swatches in TG mode.
   - Added 0.75 pt grid snapping, page-bounds clamping, and non-overlapping frame enforcement.

5. **Automated Validation Gates (`qa_validator.py`)**
   - Added checks for `overlapping_frames_count == 0`, `off_page_frames_count == 0`, `normal_style_uses_count == 0`, `duplicate_self_ids_count == 0`, `hairline_rectangles_count == 0`, `local_overrides_count == 0`, and `se_swatch_count == 0` in TG mode.
   - Added `verify_byte_identical_to_template()` checking SHA-256 equality of `mimetype`, `META-INF/*`, `MasterSpreads/*`, `Resources/Styles.xml`, `Resources/Fonts.xml`, `Resources/Preferences.xml`, and unmodified `Resources/Graphic.xml` (`byte_identical_pass == True`).

6. **Byte-Identical Template IDML Cloning (`idml_builder.py`)**
   - Cloned `mimetype` (`ZIP_STORED`), `META-INF/*`, `XML/*`, `MasterSpreads/*`, master-referenced `Stories/*`, and `Resources/*` verbatim from template IDML packages, only extending `Resources/Graphic.xml` in SE mode when new clustered swatches are required.
   - Cloned template `Spreads/*.xml` (preserving `<Page ItemTransform>` offsets and stripping sample page items) and `designmap.xml` (preserving `<?aid ...?>`, `<Layer>`, and master story references).
   - Enforced `boxes.allow_invented = false` so `<Cell>` elements use `AppliedCellStyle` from `style_map_<mode>.json` without invented stroke or fill attributes.

7. **Teacher Guide (TG) Config, Curriculum Parser & Rules `TG-01`..`TG-30` (`tg_parser.py`, `tg_validator.py`)**
   - Added `global_tg_config.json`, `validation_tg.json` (`TG-01`..`TG-30` with `severity` and `status`), and expanded `style_map_tg.json`.
   - Built `parse_tg_curriculum()` modeling `book > unit > section > lesson > activity`, removing digital-only site items, adding `added_titles`, building the `Materials Needed` table (`empty_text="none"`), deduplicating/sorting section standards from lesson openers only (`TG-20`), merging duplicate notes (`TG-12`), and listing checked checkbox options before note explanations (`TG-10`/`TG-11`/`TG-13`).
   - Built `validate_tg_rules()` evaluating `TG-01`..`TG-30` (including `TG-30` running `pending_confirmation` rules `TG-22` and `TG-24` as `WARN`) and integrated into `orchestrator.py` and `conversion_report.json`.
   - Verified in `test_tg_pipeline.py` across 4 units/books (checkboxes, merged notes, missing vocabulary + duplicate standard, OCR/scanned pages) plus adversarial cases (`TG-11` unchecked option leak, `TG-07` zero learning goals, `TG-02` scope-and-sequence mismatch).
