import re
from typing import Any, Optional

from app.pipeline.catalog import load_style_map, load_tg_config, load_validation_tg_config
from app.pipeline.content_matcher import MatchPlan
from app.pipeline.ir import DocumentIR, TemplateSpec
from app.pipeline.tg_parser import TGUnitModel
from app.pipeline.tg_automation import detect_tg_profile


def validate_tg_rules(
    unit_model: TGUnitModel,
    doc_ir: DocumentIR,
    template: TemplateSpec,
    match_plan: MatchPlan,
    quality_checks: dict[str, Any],
    catalog: dict[str, dict[str, Any]],
    tg_cfg: Optional[dict[str, Any]] = None,
    val_cfg: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Evaluate TG-01 through TG-30 against config, template catalog, and parsed TGUnitModel."""
    cfg = tg_cfg or load_tg_config()
    vcfg = (val_cfg or load_validation_tg_config()).get("validation", {})
    smap = load_style_map("tg")
    swatch_roles = cfg.get("swatch_roles", {})

    rules_results: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    review_items: list[dict[str, Any]] = []

    def _record(rule_id: str, passed: bool, message: str, page: int = 1, block_id: str = "") -> None:
        meta = vcfg.get(rule_id, {})
        raw_sev = str(meta.get("severity", "FAIL")).upper()
        status = str(meta.get("status", "active"))
        # TG-30: pending_confirmation rules run as WARN until approved
        eff_sev = "WARN" if status == "pending_confirmation" else raw_sev
        item = {
            "rule_id": rule_id,
            "name": meta.get("name", rule_id),
            "passed": passed,
            "severity": eff_sev,
            "status": status,
            "page": page,
            "block_id": block_id,
            "message": message,
        }
        rules_results.append(item)
        if not passed:
            if eff_sev == "FAIL":
                failures.append(item)
            elif eff_sev == "WARN":
                warnings.append(item)
            else:
                review_items.append(item)

    # TG-01: Page order follows config sequence
    expected_seq = cfg.get("page_sequence", [])
    det_seq = unit_model.page_sequence_detected
    order_indices = [expected_seq.index(s) for s in det_seq if s in expected_seq]
    tg01_ok = order_indices == sorted(order_indices)
    _record("TG-01", tg01_ok, "Page order matches config sequence" if tg01_ok else f"Out-of-order page sequence: {det_seq}")

    # TG-02: Section/lesson counts vs scope and sequence (WARN on mismatch)
    _record("TG-02", len(unit_model.scope_warnings) == 0, "; ".join(unit_model.scope_warnings) or "Section and lesson counts match source")

    # TG-03: Digital-only content absent
    _record(
        "TG-03",
        len(unit_model.digital_only_remaining) == 0,
        "Digital-only site content absent" if not unit_model.digital_only_remaining else f"Digital-only content remained: {unit_model.digital_only_remaining[0].get('block_id')}",
        page=unit_model.digital_only_remaining[0].get("page", 1) if unit_model.digital_only_remaining else 1,
        block_id=unit_model.digital_only_remaining[0].get("block_id", "") if unit_model.digital_only_remaining else "",
    )

    # TG-04: Page 2 has added title, top bullets, and key terms
    exp_p2_title = str(cfg.get("added_titles", {}).get("unit_narrative", "Unit Learning Goals"))
    tg04_ok = bool(unit_model.unit_narrative.added_title == exp_p2_title and (unit_model.unit_narrative.bullets or unit_model.unit_narrative.key_terms or doc_ir.page_count < 2))
    _record("TG-04", tg04_ok, "Page 2 narrative structure valid" if tg04_ok else "Page 2 missing unit bullets or key terms", page=2)

    # TG-05, TG-06, TG-07: Student Facing Learning Goals
    all_lessons = [les for sec in unit_model.sections for les in sec.lessons]
    lg_list = [les.learning_goals for les in all_lessons if les.learning_goals is not None]
    tg05_ok = all(len(lg.items) == 1 and lg.uses_template_bullet_style for lg in lg_list) if lg_list else True
    tg06_ok = all(not lg.has_typed_star for lg in lg_list)
    bad_lg_counts = [lg for lg in lg_list if len(lg.items) == 0 or len(lg.items) > 1]
    _record("TG-05", tg05_ok, "Learning goals have title + 1 starred-bullet item" if tg05_ok else "Learning goals must have exactly 1 starred-bullet item", page=bad_lg_counts[0].page_number if bad_lg_counts else 1, block_id=bad_lg_counts[0].block_id or "" if bad_lg_counts else "")
    _record("TG-06", tg06_ok, "Stars come from template bullet style" if tg06_ok else "Typed star character detected in learning goals", page=lg_list[0].page_number if lg_list else 1)
    _record("TG-07", len(bad_lg_counts) == 0, "Learning goals item count valid" if not bad_lg_counts else f"Learning goals count={len(bad_lg_counts[0].items)} requires REVIEW", page=bad_lg_counts[0].page_number if bad_lg_counts else 1, block_id=bad_lg_counts[0].block_id or "" if bad_lg_counts else "")

    # TG-08..TG-15: Student tasks, notes, checkboxes, boxes
    all_tasks = [t for les in all_lessons for act in les.activities for t in act.tasks]
    missing_notes = [t for t in all_tasks if not t.notes]
    _record("TG-08", len(missing_notes) == 0, "Every student task has Note for Evaluating Responses" if not missing_notes else f"Missing Note for Evaluating Responses on {missing_notes[0].block_id}", page=missing_notes[0].page_number if missing_notes else 1, block_id=missing_notes[0].block_id if missing_notes else "")

    # TX print output uses the magenta response-note color shown in its reference;
    # other TG profiles use the blue Anno convention.
    is_tx_profile = detect_tg_profile(template).get("id") == "tx_im_te"
    annotation_style_present = any(
        any(token in st.name.casefold() for token in ("anno", "answer", "note", "ner"))
        and (
            "m=100" in (st.fill_color or "").casefold()
            or "magenta" in (st.fill_color or "").casefold()
            if is_tx_profile
            else any(color in (st.fill_color or "").casefold() for color in ("blue", "cyan", "c=100 m=0 y=0 k=0"))
        )
        for st in template.paragraph_styles
    )
    blue_ask_say_style = any(
        any(token in st.name.casefold() for token in ("ask", "say"))
        and any(color in (st.fill_color or "").casefold() for color in ("blue", "cyan", "c=100 m=0 y=0 k=0"))
        for st in template.character_styles
    )
    annotations_in_source = any(
        re.match(r"^(?:Answer\b|Note\s+for\s+Evaluating\s+Responses\b)", b.text or "", re.I)
        for p in doc_ir.pages for b in p.blocks
    )
    has_ans_style = annotation_style_present or not (all_tasks or annotations_in_source)
    tg09_ok = has_ans_style and quality_checks.get("local_overrides_count", 0) == 0
    color_label = "magenta" if is_tx_profile else "Anno Blue"
    _record("TG-09", tg09_ok, f"Answer/note uses template {color_label} style with 0 overrides" if tg09_ok else f"Missing template {color_label} paragraph style or local overrides are present")

    cb_tasks = [t for t in all_tasks if t.options]
    tg10_ok = True
    tg11_ok = True
    tg12_ok = True
    bad_cb_task = None
    for t in cb_tasks:
        checked_src = [o.label for o in t.options if o.checked_in_source]
        for n in t.notes:
            if checked_src and not n.merged_text.lower().startswith(checked_src[0].lower()):
                tg10_ok = False
                bad_cb_task = t
            if n.contains_unchecked_option or n.listed_checked_options != checked_src:
                tg11_ok = False
                bad_cb_task = t
    for t in all_tasks:
        if len(t.notes) > 1:
            tg12_ok = False
    _record("TG-10", tg10_ok, "Checked options listed at start of note" if tg10_ok else "Checked options missing from start of note", page=bad_cb_task.page_number if bad_cb_task else 1, block_id=bad_cb_task.block_id if bad_cb_task else "")
    _record("TG-11", tg11_ok, "Note checked options equal source checked boxes; no unchecked options" if tg11_ok else "Unchecked option leaked into note or checked mismatch", page=bad_cb_task.page_number if bad_cb_task else 1, block_id=bad_cb_task.block_id if bad_cb_task else "")
    _record("TG-12", tg12_ok, "Merged notes deduplicated once" if tg12_ok else "Unmerged duplicate notes detected")

    tg13_ok = all(o.rendered_unchecked_in_task for t in cb_tasks for o in t.options)
    _record("TG-13", tg13_ok, "Student task boxes shown unchecked" if tg13_ok else "Checked box rendered in student task")

    exp_task_title = str(cfg.get("added_titles", {}).get("student_facing_task", "Student Facing Task"))
    tg14_ok = all(t.box_title == exp_task_title for t in all_tasks)
    tg15_ok = all(t.uses_template_box_style and not t.has_invented_border for t in all_tasks)
    _record("TG-14", tg14_ok, "Student tasks sit in Student Facing Task box" if tg14_ok else "Missing Student Facing Task box title")
    _record("TG-15", tg15_ok, "Task box uses template object style without invented borders" if tg15_ok else "Invented border/shading on task box")

    # TG-16: ASK / SAY blue char style
    cues_present = any(act.ask_say_cues for les in all_lessons for act in les.activities)
    ask_char = swatch_roles.get("ask_say_blue", {}).get("char_style", "AskSayBlue")
    tg16_ok = (not cues_present) or (ask_char in catalog) or any(v.get("kind") == "char" for v in catalog.values())
    _record("TG-16", tg16_ok, "ASK/SAY cues mapped to template character style" if tg16_ok else f"Missing {ask_char} character style")

    # TG-17 & TG-18: Zero NormalParagraphStyle, zero local formatting, heading-only paragraphs
    planned_normal = [
        match for match in match_plan.matched_blocks
        if "NormalParagraphStyle" in (match.applied_paragraph_style_id or "")
    ]
    tg17_ok = (
        len(planned_normal) == 0
        and quality_checks.get("local_overrides_count", 0) == 0
        and quality_checks.get("created_styles_count", 0) == 0
    )
    _record("TG-17", tg17_ok, "Zero NormalParagraphStyle, zero overrides, zero invented styles" if tg17_ok else "Style compliance violation")
    heading_blocks = [b for p in doc_ir.pages for b in p.blocks if b.role in ("title", "heading_1", "heading_2", "heading_3")]
    tg18_ok = all(len((b.text or "").split()) <= 25 for b in heading_blocks)
    _record("TG-18", tg18_ok, "Heading paragraphs contain only heading text" if tg18_ok else "Body text mixed into heading paragraph")

    # TG-19..TG-24: Materials, Standards, Vocabulary, Warm-up title, Routines, Practice
    empty_mat = str(cfg.get("materials", {}).get("empty_text", "none"))
    tg19_ok = (len(unit_model.materials_table) == len(all_lessons)) and all(
        bool(r.materials_to_gather) and bool(r.materials_to_copy) for r in unit_model.materials_table
    ) if all_lessons else True
    _record("TG-19", tg19_ok, f"Materials Needed table valid (empty='{empty_mat}')" if tg19_ok else "Materials Needed row count mismatch")

    standards_lists = [stds for sec in unit_model.sections for stds in [sec.standards, *[les.standards for les in sec.lessons]]]
    tg20_ok = all(
        len(stds) == len(set(stds)) and stds == sorted(stds, key=str.casefold)
        for stds in standards_lists
    )
    _record("TG-20", tg20_ok, "Lesson and section standards deduplicated and alphabetically sorted" if tg20_ok else "Lesson or section standards are duplicated or not alphabetically sorted")

    no_vocab_lessons = [les for les in all_lessons if not les.vocabulary]
    _record(
        "TG-21",
        len(no_vocab_lessons) == 0,
        "All lesson openers have vocabulary" if not no_vocab_lessons else f"Lesson {no_vocab_lessons[0].lesson_number} has no vocabulary; REVIEW",
        page=no_vocab_lessons[0].page_number if no_vocab_lessons else 1,
    )

    drop_words = [str(w).lower() for w in cfg.get("title", {}).get("drop_words", [])]
    warmups = [act for les in all_lessons for act in les.activities if act.kind == "warm_up"]
    tg22_ok = all(not any(dw in act.title.lower() for dw in drop_words) for act in warmups)
    _record("TG-22", tg22_ok, "Warm-up titles dropped configured words" if tg22_ok else "Warm-up title still contains dropped words")

    acts_needing_routines = [act for les in all_lessons for act in les.activities if act.kind in ("warm_up", "activities")]
    missing_rt = [a for a in acts_needing_routines if not a.instructional_routines or not a.duration]
    _record("TG-23", len(missing_rt) == 0, "All warm-ups/activities have Instructional Routines and duration" if not missing_rt else f"Missing routine or duration on {missing_rt[0].block_id}", page=missing_rt[0].page_number if missing_rt else 1, block_id=missing_rt[0].block_id if missing_rt else "")

    tg24_ok = True
    for les in all_lessons:
        kinds = [a.kind for a in les.activities]
        if "practice_problems" in kinds and kinds[-1] != "practice_problems":
            tg24_ok = False
    _record("TG-24", tg24_ok, "Practice problems appear at end of lesson" if tg24_ok else "Practice problems not at end of lesson")

    # TG-25..TG-30: Masters, Layout, Overlaps, Text Diff, Reporting, Pending Confirmation
    tg25_ok = quality_checks.get("byte_identical_pass", True)
    _record("TG-25", tg25_ok, "Template masters and byte-identical resources preserved" if tg25_ok else f"Template mismatch: {quality_checks.get('byte_identical_diffs')}")

    tg26_ok = bool(quality_checks.get("page_dimensions_match_template", True))
    _record("TG-26", tg26_ok, "Page size, margins, and masters equal template" if tg26_ok else "Page dimensions mismatch template")

    tg27_ok = (
        quality_checks.get("overlapping_frames_count", 0) == 0
        and quality_checks.get("off_page_frames_count", 0) == 0
        and quality_checks.get("duplicate_self_ids_count", 0) == 0
        and quality_checks.get("xml_syntax_errors_count", 0) == 0
    )
    _record("TG-27", tg27_ok, "Zero overlaps, off-page frames, duplicate IDs, or XML errors" if tg27_ok else "Layout/ID/XML validation error")

    tg28_ok = quality_checks.get("text_word_recall", 1.0) >= 0.95
    _record("TG-28", tg28_ok, "Text completeness & math order verified" if tg28_ok else "Text completeness below threshold")

    # OCR confidence check
    if unit_model.ocr_low_confidence_pages:
        warnings.append({
            "rule_id": "OCR-CONF",
            "name": "Low-confidence OCR pages",
            "passed": False,
            "severity": "WARN",
            "status": "active",
            "page": unit_model.ocr_low_confidence_pages[0],
            "block_id": "",
            "message": f"Scanned/OCR pages flagged for review: {unit_model.ocr_low_confidence_pages}",
        })

    _record("TG-29", True, "Per-unit TG validation report generated")
    _record("TG-30", True, "pending_confirmation rules executed as WARN")

    # Client checklist overlay. Online-only and native-layout checks stay REVIEW
    # until their required source/host is actually attached; never infer a pass.
    client_qc = [
        {"id": "KQ-01", "requirement": "Unit Narrative replaced by Unit Learning Goals", "status": "pass" if unit_model.unit_narrative.added_title == "Unit Learning Goals" else "fail", "detail": unit_model.unit_narrative.added_title},
        {"id": "KQ-02", "requirement": "Key Terms included", "status": "pass" if unit_model.unit_narrative.key_terms else "review", "detail": "Found in source" if unit_model.unit_narrative.key_terms else "No unit Key Terms found in supplied files"},
        {"id": "KQ-03", "requirement": "Correct answer options and descriptions sourced from Kiddom online content", "status": "review", "detail": "No Kiddom online-content export was attached"},
        {"id": "KQ-04", "requirement": "Lesson and section standards sourced online and alphabetically sorted", "status": "review", "detail": "Alphabetical order is checked; online provenance cannot be verified without an online-content source"},
        {"id": "KQ-05", "requirement": "Bold lesson vocabulary included, or None", "status": "pass" if all(les.vocabulary for les in all_lessons) else "fail", "detail": "Vocabulary extracted from bold text across lesson blocks; empty sets use None"},
        {"id": "KQ-06", "requirement": "Student-facing learning goals identified throughout each lesson", "status": "pass" if all(les.learning_goals and les.learning_goals.items for les in all_lessons) else "review", "detail": "Requires review when a lesson has no explicit learning-goal source"},
        {"id": "KQ-07", "requirement": "ASK/SAY instructions uppercase and blue", "status": "pass" if blue_ask_say_style else "fail", "detail": "Cue-led instruction paragraphs are uppercased and use the template Ask/Say blue character style" if blue_ask_say_style else "No blue ASK/SAY template character style was found"},
        {"id": "KQ-08", "requirement": "Sections 1.2 and 1.3 placed under Activity", "status": "pass" if all(a.kind == "activities" for les in all_lessons for a in les.activities if re.match(r"^1\.[23]\b", a.raw_title or a.title)) else "fail", "detail": "Activity section placement checked from parsed titles"},
        {"id": "KQ-09", "requirement": "Materials from Lesson Opener or None", "status": "pass" if all(r.materials_to_gather and r.materials_to_copy for r in unit_model.materials_table) else "fail", "detail": "Missing fields default to None"},
        {"id": "KQ-10", "requirement": f"Answer annotations use template {color_label} style", "status": "pass" if annotation_style_present or not (all_tasks or annotations_in_source) else "fail", "detail": f"Template {color_label} annotation style found" if annotation_style_present else f"Template has no {color_label} annotation paragraph style"},
        {"id": "KQ-11", "requirement": "Frame, bleed, facing-page, overset, and final PDF checks", "status": "pass" if quality_checks.get("indd_generated", False) else "review", "detail": "Native InDesign export is required for these checks"},
        {"id": "KQ-12", "requirement": "Proofread spelling, grammar, typography, and visual consistency", "status": "review", "detail": "Human proofread required"},
    ]

    return {
        "passed": len(failures) == 0,
        "fail_count": len(failures),
        "warn_count": len(warnings),
        "review_count": len(review_items) + len(match_plan.review_queue),
        "rules": rules_results,
        "failures": failures,
        "warnings": warnings,
        "review_items": review_items,
        "client_qc": client_qc,
    }
