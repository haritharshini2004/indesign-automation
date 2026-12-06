import re
from typing import Any, Optional
from pydantic import BaseModel, Field

from app.pipeline.catalog import load_tg_config
from app.pipeline.ir import DocumentBlock, DocumentIR


class TGCheckboxOption(BaseModel):
    label: str
    checked_in_source: bool = False
    rendered_unchecked_in_task: bool = True


class TGNote(BaseModel):
    block_id: str
    page_number: int
    raw_texts: list[str] = Field(default_factory=list)
    merged_text: str = ""
    listed_checked_options: list[str] = Field(default_factory=list)
    contains_unchecked_option: bool = False
    has_duplicate_text: bool = False


class TGStudentTask(BaseModel):
    block_id: str
    page_number: int
    box_title: str = "Student Facing Task"
    question_text: str = ""
    options: list[TGCheckboxOption] = Field(default_factory=list)
    notes: list[TGNote] = Field(default_factory=list)
    uses_template_box_style: bool = True
    has_invented_border: bool = False


class TGActivity(BaseModel):
    block_id: str
    page_number: int
    kind: str = "activity"  # warm_up | activity | lesson_synthesis | cool_down | practice_problems
    title: str = ""
    raw_title: str = ""
    duration: Optional[str] = None
    instructional_routines: list[str] = Field(default_factory=list)
    ask_say_cues: list[str] = Field(default_factory=list)
    tasks: list[TGStudentTask] = Field(default_factory=list)


class TGLearningGoals(BaseModel):
    block_id: Optional[str] = None
    page_number: int = 1
    title: str = "Student Facing Learning Goals"
    items: list[str] = Field(default_factory=list)
    uses_template_bullet_style: bool = True
    has_typed_star: bool = False


class TGLesson(BaseModel):
    lesson_number: int
    title: str = ""
    page_number: int = 1
    standards: list[str] = Field(default_factory=list)
    vocabulary: list[str] = Field(default_factory=list)
    learning_goals: Optional[TGLearningGoals] = None
    activities: list[TGActivity] = Field(default_factory=list)
    materials_to_gather: str = "none"
    materials_to_copy: str = "none"


class TGSection(BaseModel):
    section_id: str
    title: str = ""
    page_number: int = 1
    standards: list[str] = Field(default_factory=list)
    lessons: list[TGLesson] = Field(default_factory=list)


class TGUnitNarrative(BaseModel):
    page_number: int = 2
    added_title: str = "Unit Learning Goals"
    bullets: list[str] = Field(default_factory=list)
    key_terms: list[str] = Field(default_factory=list)


class TGMaterialsRow(BaseModel):
    lesson: str
    materials_to_gather: str = "none"
    materials_to_copy: str = "none"


class TGUnitModel(BaseModel):
    book: str = ""
    unit: str = ""
    page_sequence_detected: list[str] = Field(default_factory=list)
    unit_narrative: TGUnitNarrative = Field(default_factory=TGUnitNarrative)
    materials_table: list[TGMaterialsRow] = Field(default_factory=list)
    sections: list[TGSection] = Field(default_factory=list)
    digital_only_removed: list[str] = Field(default_factory=list)
    digital_only_remaining: list[dict[str, Any]] = Field(default_factory=list)
    ocr_low_confidence_pages: list[int] = Field(default_factory=list)
    scope_warnings: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)


def _sort_standards(stds: list[str], mode: str = "alphanumeric") -> list[str]:
    deduped = list(dict.fromkeys(s.strip() for s in stds if s.strip()))
    if mode in ("alphabetical", "alpha", "casefold"):
        return sorted(deduped, key=str.casefold)
    if mode == "numeric":
        return sorted(deduped, key=lambda s: [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", s)])
    return sorted(deduped, key=str.casefold)


def _dedupe_merge_notes(raw_notes: list[str]) -> tuple[str, bool]:
    seen_sentences: list[str] = []
    seen_set: set[str] = set()
    had_dup = False
    for note in raw_notes:
        for part in re.split(r"(?<=[.!?])\s+|\n+", note.strip()):
            clean = part.strip()
            if not clean:
                continue
            key = clean.lower()
            if key in seen_set:
                had_dup = True
            else:
                seen_set.add(key)
                seen_sentences.append(clean)
    return " ".join(seen_sentences), had_dup


def parse_tg_curriculum(
    doc_ir: DocumentIR,
    tg_cfg: Optional[dict[str, Any]] = None,
    scope_and_sequence: Optional[dict[str, Any]] = None,
    strip_digital_only: bool = True,
) -> TGUnitModel:
    cfg = tg_cfg or load_tg_config()
    added_titles = cfg.get("added_titles", {})
    empty_mat = str(cfg.get("materials", {}).get("empty_text", "none"))
    std_regex = re.compile(cfg.get("standards", {}).get("regex", r"\b\d+\.[A-Z]{1,4}\.[A-Z0-9]+(?:\.[a-z0-9]+)?\b"))
    std_sort_mode = str(cfg.get("standards", {}).get("sort_mode", "alphanumeric"))
    drop_words = [str(w) for w in cfg.get("title", {}).get("drop_words", [])]
    digital_res = [re.compile(p, re.I) for p in cfg.get("digital_only", {}).get("regex", [])]
    cue_words = [str(w) for w in cfg.get("swatch_roles", {}).get("ask_say_blue", {}).get("cue_words", ["ASK", "SAY"])]
    cue_re = re.compile(r"\b(" + "|".join(re.escape(w) for w in cue_words) + r")\b") if cue_words else None

    model = TGUnitModel(
        book=doc_ir.source_filename,
        unit=doc_ir.source_filename.rsplit(".", 1)[0],
        unit_narrative=TGUnitNarrative(added_title=str(added_titles.get("unit_narrative", "Unit Learning Goals"))),
    )

    all_blocks: list[DocumentBlock] = [b for p in doc_ir.pages for b in p.blocks]
    for p in doc_ir.pages:
        if p.is_scanned or p.ocr_applied:
            model.ocr_low_confidence_pages.append(p.page_number)

    # Filter digital-only content
    filtered_blocks: list[DocumentBlock] = []
    for blk in all_blocks:
        txt = blk.text or ""
        if digital_res and any(rx.search(txt) for rx in digital_res):
            if strip_digital_only:
                model.digital_only_removed.append(blk.block_id)
                continue
            model.digital_only_remaining.append({"block_id": blk.block_id, "page": blk.page_number, "text": txt[:80]})
        filtered_blocks.append(blk)

    current_section: Optional[TGSection] = None
    current_lesson: Optional[TGLesson] = None
    current_activity: Optional[TGActivity] = None
    current_task: Optional[TGStudentTask] = None
    seq_seen: list[str] = []
    section_outline_collect = False
    collecting_routines = False
    pending_routines: list[str] = []
    pending_duration: Optional[str] = None

    def _record_seq(tag: str) -> None:
        if not seq_seen or seq_seen[-1] != tag:
            seq_seen.append(tag)

    for blk in filtered_blocks:
        txt = (blk.text or "").strip()
        if not txt:
            continue

        # Page 2 narrative / key terms (before any section/lesson begins)
        if blk.page_number == 1 and blk.role == "title" and not re.search(r"check\s+your\s+readiness", txt, re.I):
            _record_seq("title_page")

        if re.match(r"^Section\s+Level\s+Planning\s+Guide\b", txt, re.I):
            _record_seq("unit_narrative")

        if re.match(r"^Materials\s+Needed\b", txt, re.I):
            _record_seq("materials_needed")
        elif re.match(r"^(?:Grade\s+[\d.]+\s+)?Check\s+Your\s+Readiness\s*\(?A\b", txt, re.I):
            _record_seq("check_your_readiness_a")
        elif re.match(r"^(?:Grade\s+[\d.]+\s+)?Check\s+Your\s+Readiness\s*\(?B\b", txt, re.I):
            _record_seq("check_your_readiness_b")

        sec_m = re.match(r"^Section\s+([A-Z0-9]+)\b(.*)$", txt, re.I)
        if sec_m and not re.match(r"^Section\s+Level\s+Planning\s+Guide\b", txt, re.I):
            _record_seq("section_opener")
            section_outline_collect = True
            current_section = TGSection(section_id=sec_m.group(1), title=txt, page_number=blk.page_number)
            model.sections.append(current_section)
            current_lesson = None
            current_activity = None
            current_task = None
            continue

        if re.match(r"^Section\s+Level\s+Planning\s+Guide\b", txt, re.I):
            continue

        # The section planning guide is a separate PDF in many batches. Its
        # objective bullets follow the Section A heading and may be vector bullets
        # rather than text glyphs, so collect semantic list items until its prose.
        if section_outline_collect:
            if blk.role == "list_item":
                model.unit_narrative.bullets.append(txt)
                continue
            if re.match(r"^Key\s+Terms\s*:", txt, re.I):
                terms = [t.strip() for t in txt.split(":", 1)[1].split(",") if t.strip()]
                model.unit_narrative.key_terms.extend(terms)
                continue
            if blk.role not in ("title", "heading_1", "heading_2", "heading_3"):
                section_outline_collect = False

        if re.match(r"^Instructional\s+Routines?\s*:?\s*$", txt, re.I):
            collecting_routines = True
            continue

        if collecting_routines:
            routine_target = current_activity.instructional_routines if current_activity is not None else pending_routines
            if blk.role == "list_item":
                routine_target.append(re.sub(r"^[•*\-–]+\s*", "", txt).strip())
                continue
            dur = re.search(r"\b(\d+\s*min(?:utes?)?)\b", txt, re.I)
            if dur and re.fullmatch(r"\s*\d+\s*min(?:utes?)?\s*", txt, re.I):
                if current_activity is not None and not current_activity.duration:
                    current_activity.duration = dur.group(1)
                elif pending_duration is None:
                    pending_duration = dur.group(1)
                continue
            if re.search(r"\bMLR\s*\d+\b", txt, re.I) or re.match(r"^(Algebra Talk|Think[- ]Pair[- ]Share|Anticipate,\s*Monitor)", txt, re.I):
                # Some PDFs omit the vector bullet from extracted text and combine
                # adjacent routine lines; recover the individual routine labels.
                mlr = re.search(r"\bMLR\s*\d+\b", txt, re.I)
                if mlr:
                    lead = txt[:mlr.start()].strip(" :;,.\t")
                    tail = txt[mlr.start():].strip()
                    if lead:
                        routine_target.append(lead)
                    routine_target.append(tail)
                else:
                    routine_target.append(txt.strip())
                continue
            if not re.match(r"^(Warm-?up|Activity\s+\d+|Lesson\s+Synthesis|Cool-?down|Practice\s+Problems)\b", txt, re.I):
                collecting_routines = False

        les_m = re.match(r"^Lesson\s+(\d+)\b(.*)$", txt, re.I)
        if les_m:
            _record_seq("lesson_opener")
            if current_section is None:
                current_section = TGSection(section_id="A", title="Section A", page_number=blk.page_number)
                model.sections.append(current_section)
            current_lesson = TGLesson(
                lesson_number=int(les_m.group(1)),
                title=txt,
                page_number=blk.page_number,
                materials_to_gather=empty_mat,
                materials_to_copy=empty_mat,
            )
            current_section.lessons.append(current_lesson)
            current_activity = None
            current_task = None
            continue

        # Pull bold vocabulary across the full lesson, including activity blocks.
        # The online-content manifest can later supply/confirm the canonical list;
        # this source-PDF pass is the local fallback.
        if current_lesson is not None and blk.spans:
            for sp in blk.spans:
                term = re.sub(r"\s+", " ", sp.text).strip(" \t\r\n:;,.\u2022")
                if sp.bold and term and len(term.split()) <= 4 and not re.match(
                    r"^(Lesson|Standards|Vocabulary|Key\s+Terms|Student|ASK|SAY|Answer|Question)\b", term, re.I
                ):
                    if term.casefold() not in {v.casefold() for v in current_lesson.vocabulary}:
                        current_lesson.vocabulary.append(term)

        # Standards & vocabulary on lesson opener
        if current_lesson is not None and current_activity is None:
            found_stds = std_regex.findall(txt)
            if found_stds:
                for st in found_stds:
                    if st not in current_lesson.standards:
                        current_lesson.standards.append(st)
            if re.match(r"^(Vocabulary|Key\s+Terms)\s*:", txt, re.I):
                terms = [t.strip() for t in txt.split(":", 1)[1].split(",") if t.strip()]
                current_lesson.vocabulary.extend(terms)
            materials_match = re.match(r"^Materials(?:\s+Needed)?\s*:\s*(.*)$", txt, re.I)
            if materials_match:
                # A lesson-opener material line defaults to the gather column.
                # Explicit copy/gather labels are split when the source provides them.
                values = materials_match.group(1).strip()
                copy_match = re.search(r"\b(?:materials\s+to\s+copy|copy)\s*:\s*(.*)$", values, re.I)
                gather_match = re.search(r"\b(?:materials\s+to\s+gather|gather)\s*:\s*(.*?)(?=\b(?:materials\s+to\s+copy|copy)\s*:|$)", values, re.I)
                if copy_match or gather_match:
                    if gather_match and gather_match.group(1).strip():
                        current_lesson.materials_to_gather = gather_match.group(1).strip()
                    if copy_match and copy_match.group(1).strip():
                        current_lesson.materials_to_copy = copy_match.group(1).strip()
                elif values:
                    current_lesson.materials_to_gather = values

        if re.match(r"^Student\s+Facing\s+Learning\s+Goals\b", txt, re.I) and current_lesson is not None:
            current_lesson.learning_goals = TGLearningGoals(block_id=blk.block_id, page_number=blk.page_number, title=txt)
            continue
        if current_lesson is not None and current_lesson.learning_goals is not None and current_activity is None and blk.role == "list_item":
            has_typed_star = txt.startswith(("★", "☆", "*"))
            current_lesson.learning_goals.items.append(txt)
            if has_typed_star:
                current_lesson.learning_goals.has_typed_star = True
            continue

        # Activities / Warm-up / Synthesis / Cool-down / Practice
        act_kind = None
        if re.match(r"^Warm-?up\b", txt, re.I):
            act_kind = "warm_up"
        elif re.match(r"^Activity\s+\d+\b", txt, re.I):
            act_kind = "activities"
        elif re.match(r"^\d+\.\d+\s*[:.]", txt) and not re.search(r"\b(?:Warm-?up|Cool-?down)\b", txt, re.I):
            # Many curriculum exports name activities with the lesson number
            # instead of an explicit "Activity 1" heading.
            act_kind = "activities"
        elif re.match(r"^Lesson\s+Synthesis\b", txt, re.I):
            act_kind = "lesson_synthesis"
        elif re.match(r"^Cool-?down\b", txt, re.I):
            act_kind = "cool_down"
        elif re.match(r"^Practice\s+Problems\b", txt, re.I):
            act_kind = "practice_problems"

        if act_kind is not None:
            _record_seq(act_kind)
            if current_lesson is None:
                if current_section is None:
                    current_section = TGSection(section_id="A", title="Section A", page_number=blk.page_number)
                    model.sections.append(current_section)
                current_lesson = TGLesson(lesson_number=1, title="Lesson 1", page_number=blk.page_number, materials_to_gather=empty_mat, materials_to_copy=empty_mat)
                current_section.lessons.append(current_lesson)
            cleaned_title = txt
            if act_kind == "warm_up":
                for dw in drop_words:
                    cleaned_title = re.sub(r"\s*[:\-–]?\s*\b" + re.escape(dw) + r"\b", "", cleaned_title, flags=re.I).strip()
            dur_m = re.search(r"\((\d+\s*min(?:utes?)?)\)", txt, re.I)
            current_activity = TGActivity(
                block_id=blk.block_id,
                page_number=blk.page_number,
                kind=act_kind,
                title=cleaned_title,
                raw_title=txt,
                duration=dur_m.group(1) if dur_m else pending_duration,
                instructional_routines=list(pending_routines),
            )
            pending_routines.clear()
            pending_duration = None
            current_lesson.activities.append(current_activity)
            current_task = None
            continue

        if current_activity is not None:
            if not current_activity.duration:
                dur_m = re.search(r"\b(\d+\s*min(?:utes?)?)\b", txt, re.I)
                if dur_m:
                    current_activity.duration = dur_m.group(1)
            if re.match(r"^Instructional\s+Routines?\s*:", txt, re.I):
                routines = [r.strip() for r in txt.split(":", 1)[1].split(",") if r.strip()]
                current_activity.instructional_routines.extend(routines)
            if cue_re:
                for cm in cue_re.findall(txt):
                    if cm not in current_activity.ask_say_cues:
                        current_activity.ask_say_cues.append(cm)

            # Student Facing Task & checkboxes
            if re.match(r"^(Student\s+Facing\s+Task|Question\s+\d+)\b", txt, re.I):
                current_task = TGStudentTask(
                    block_id=blk.block_id,
                    page_number=blk.page_number,
                    box_title=str(added_titles.get("student_facing_task", "Student Facing Task")),
                    question_text=txt,
                )
                current_activity.tasks.append(current_task)
                continue

            if current_task is not None:
                if re.match(r"^Note\s+for\s+Evaluating\s+Responses\s*:", txt, re.I):
                    note_body = txt.split(":", 1)[1].strip()
                    checked_opts = [opt.label for opt in current_task.options if opt.checked_in_source]
                    unchecked_opts = [opt.label for opt in current_task.options if not opt.checked_in_source]
                    # Check if note already has an unchecked option text (adversarial check)
                    contains_unchecked = any(re.search(r"\b" + re.escape(u) + r"\b", note_body, re.I) for u in unchecked_opts)
                    # Prepend checked options at start if checkbox question
                    if checked_opts:
                        prefix = ", ".join(checked_opts) + ". "
                        if not note_body.lower().startswith(checked_opts[0].lower()):
                            merged_body = prefix + note_body
                        else:
                            merged_body = note_body
                    else:
                        merged_body = note_body
                    if current_task.notes:
                        prev_note = current_task.notes[0]
                        prev_note.raw_texts.append(note_body)
                        merged_all, had_dup = _dedupe_merge_notes(prev_note.raw_texts)
                        prev_note.merged_text = (", ".join(checked_opts) + ". " + merged_all) if checked_opts else merged_all
                        prev_note.has_duplicate_text = had_dup
                        prev_note.contains_unchecked_option = prev_note.contains_unchecked_option or contains_unchecked
                    else:
                        merged_single, had_dup = _dedupe_merge_notes([merged_body])
                        current_task.notes.append(TGNote(
                            block_id=blk.block_id,
                            page_number=blk.page_number,
                            raw_texts=[note_body],
                            merged_text=merged_single,
                            listed_checked_options=checked_opts,
                            contains_unchecked_option=contains_unchecked,
                            has_duplicate_text=had_dup,
                        ))
                    continue

                # Checkbox option line: [x] Option A / [ ] Option B / ☑ / ☐
                cb_m = re.match(r"^(\[([xX\s])\]|([☑✓✔☐]))\s*(.+)$", txt)
                if cb_m:
                    mark = (cb_m.group(2) or cb_m.group(3) or "").strip()
                    is_checked = mark.lower() in ("x", "☑", "✓", "✔")
                    current_task.options.append(TGCheckboxOption(
                        label=cb_m.group(4).strip(),
                        checked_in_source=is_checked,
                        rendered_unchecked_in_task=True,
                    ))
                    continue

        # Materials table extraction
        if blk.role == "table" and blk.table is not None:
            hdrs = " ".join(c.text.lower() for c in blk.table.cells if c.is_header)
            if "materials" in hdrs or "lesson" in hdrs:
                _record_seq("materials_needed")
                by_row: dict[int, dict[int, str]] = {}
                for c in blk.table.cells:
                    if not c.is_header:
                        by_row.setdefault(c.row, {})[c.col] = c.text.strip()
                for r_idx in sorted(by_row):
                    cols_map = by_row[r_idx]
                    l_val = cols_map.get(0, "").strip() or f"Lesson {r_idx}"
                    g_val = cols_map.get(1, "").strip() or empty_mat
                    c_val = cols_map.get(2, "").strip() or empty_mat
                    model.materials_table.append(TGMaterialsRow(lesson=l_val, materials_to_gather=g_val, materials_to_copy=c_val))

    # Propagate deduplicated, sorted standards to each section opener strictly from its lesson openers (TG-20)
    for sec in model.sections:
        for les in sec.lessons:
            les.standards = _sort_standards(les.standards, std_sort_mode)
        sec_stds = [st for les in sec.lessons for st in les.standards]
        sec.standards = _sort_standards(sec_stds, std_sort_mode)

    # Populate materials_table from lessons if no explicit table was in source
    if not model.materials_table:
        for sec in model.sections:
            for les in sec.lessons:
                if not les.vocabulary:
                    les.vocabulary = ["None"]
                model.materials_table.append(TGMaterialsRow(
                    lesson=les.title or f"Lesson {les.lesson_number}",
                    materials_to_gather=les.materials_to_gather or empty_mat,
                    materials_to_copy=les.materials_to_copy or empty_mat,
                ))
    else:
        for sec in model.sections:
            for les in sec.lessons:
                if not les.vocabulary:
                    les.vocabulary = ["None"]

    model.page_sequence_detected = seq_seen

    # Cross-check against optional scope_and_sequence (TG-02)
    if scope_and_sequence:
        exp_sec = scope_and_sequence.get("sections")
        exp_les = scope_and_sequence.get("lessons")
        actual_les = sum(len(s.lessons) for s in model.sections)
        if exp_sec is not None and int(exp_sec) != len(model.sections):
            model.scope_warnings.append(f"Section count mismatch: source={len(model.sections)} vs scope_and_sequence={exp_sec}")
        if exp_les is not None and int(exp_les) != actual_les:
            model.scope_warnings.append(f"Lesson count mismatch: source={actual_les} vs scope_and_sequence={exp_les}")

    return model
