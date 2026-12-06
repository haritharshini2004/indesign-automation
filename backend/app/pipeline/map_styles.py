import re
from typing import Any, Optional

from app.pipeline.catalog import extract_template_samples, load_fonts_config, load_global_config, load_mode_config, load_style_map
from app.pipeline.content_matcher import ROLE_COMPAT, MatchPlan, ReviewQueueItem, match_content_to_template
from app.pipeline.ir import DocumentBlock, DocumentIR, TemplateSpec
from app.pipeline.list_utils import normalize_for_match
from app.pipeline.tg_automation import detect_tg_profile


def _score_sample_by_role_and_look(blk: DocumentBlock, sample: dict[str, Any], limits: Optional[dict[str, Any]] = None) -> float:
    """Match PDF block to a template sample item purely by role and visual look (never by words)."""
    s_role = sample.get("role", "paragraph")
    if blk.role == "image":
        return 1.0 if s_role == "image" else 0.0
    if blk.role == "table":
        return 1.0 if s_role == "table" else 0.0
    if s_role in ("image", "table"):
        return 0.0
    sample_list_type = str(sample.get("list_type", "NoList") or "NoList")
    # A visually identical heading must not inherit a numbered/bulleted style
    # merely because another occurrence of the same words is a list label.
    if blk.role != "list_item" and sample_list_type not in ("", "NoList"):
        return 0.0
    if blk.role == "list_item" and blk.list_kind:
        expected = "BulletList" if blk.list_kind == "bullet" else "NumberedList"
        if sample_list_type != expected:
            return 0.0

    heading_roles = {"title", "heading_1", "heading_2", "heading_3"}
    compat = ROLE_COMPAT.get(blk.role, {blk.role})
    if s_role == blk.role:
        role_score = 1.0
    elif s_role in compat:
        role_score = 0.7
    elif blk.role in heading_roles and s_role in heading_roles:
        role_score = 0.55
    else:
        return 0.0

    look = sample.get("look", {})
    st_size = float(look.get("size", 11.0) or 11.0)
    size_diff = abs(blk.measured_size - st_size)
    size_score = max(0.0, 1.0 - (size_diff / max(6.0, st_size)))
    bold_score = 1.0 if blk.measured_bold == bool(look.get("bold", False)) else 0.3
    italic_score = 1.0 if blk.measured_italic == bool(look.get("italic", False)) else 0.5
    limits = limits or {}
    max_diff = float(limits.get("max_size_diff_pt", 2.0))
    # Look gate: a sample whose size/weight clearly differs is a DIFFERENT format, not a match
    if size_diff > max_diff:
        return 0.0
    if limits.get("require_bold_match", True) and blk.measured_bold != bool(look.get("bold", False)):
        return 0.0
    look_score = 0.6 * size_score + 0.25 * bold_score + 0.15 * italic_score

    # Prefer non-master content samples slightly over master header/footer samples unless role matches
    master_penalty = 0.05 if (sample.get("is_master") and blk.role not in ("caption", "footnote")) else 0.0
    return round(0.55 * role_score + 0.45 * look_score - master_penalty, 4)


def map_blocks_to_catalog(
    doc_ir: DocumentIR,
    template: TemplateSpec,
    catalog: dict[str, dict[str, Any]],
    blocks: list[DocumentBlock],
    mode: str = "se",
) -> MatchPlan:
    """
    R-M1..R-M4: Map every block using the 4-step ladder + YAML role_style_hints,
    enforcing heading hierarchy (QUESTION > PART) and avoiding NormalParagraphStyle catch-all.
    """
    g_cfg = load_global_config()
    cfg = load_mode_config(mode)
    smap = load_style_map(mode)
    hints: dict[str, list[str]] = cfg.get("role_style_hints", {})
    sample_limits: dict[str, Any] = cfg.get("sample_match", {}) or {}
    min_sample_score = float(sample_limits.get("min_score", 0.55))
    strict = bool(cfg.get("strict_template_only", False))
    forbidden = {s.lower() for s in g_cfg.get("styles", {}).get("forbid", [])}
    _ = load_fonts_config()

    plan = match_content_to_template(
        doc_ir=doc_ir,
        template=template,
        catalog=catalog,
        blocks=blocks,
        mode=mode,
    )

    para_entries = {k: v for k, v in catalog.items() if v.get("kind") == "para" and k.lower() not in forbidden}
    table_entries = {k: v for k, v in catalog.items() if v.get("kind") == "table"}
    samples = extract_template_samples(template, catalog)
    blk_by_id = {b.block_id: b for b in blocks}
    tx_profile_info = detect_tg_profile(template) if mode == "tg" else {}
    tx_style_flow = tx_profile_info.get("id") == "tx_im_te"
    tx_style_hints = tx_profile_info.get("style_hints", {}) if tx_style_flow else {}
    # Derive transition weights from ordered paragraphs in the template's own
    # stories. InDesign Next Style is deliberately ignored because the supplied
    # TX template sets every style's Next Style to itself.
    story_style_order: dict[str, dict[int, str]] = {}
    for sample in samples:
        story_id = str(sample.get("story_id") or "")
        order_raw = sample.get("story_order")
        style_id = str(sample.get("applied_paragraph_style_id") or "")
        if not story_id or order_raw is None or not style_id:
            continue
        try:
            order = int(order_raw)
        except (TypeError, ValueError):
            continue
        story_style_order.setdefault(story_id, {})[order] = style_id
    flow_counts: dict[tuple[str, str], int] = {}
    if tx_style_flow:
        for ordered in story_style_order.values():
            seq = [ordered[k] for k in sorted(ordered)]
            for prev_sid, next_sid in zip(seq, seq[1:]):
                flow_counts[(prev_sid, next_sid)] = flow_counts.get((prev_sid, next_sid), 0) + 1

    for mb_idx, mb in enumerate(plan.matched_blocks):
        blk = blk_by_id.get(mb.block_id)
        if blk is None:
            continue
        previous_style_id = (
            plan.matched_blocks[mb_idx - 1].applied_paragraph_style_id
            if tx_style_flow and mb_idx > 0 else ""
        )
        def _flow_rank(samp: dict[str, Any]) -> int:
            next_sid = str(samp.get("applied_paragraph_style_id") or "")
            return flow_counts.get((previous_style_id, next_sid), 0)

        previous_name = plan.matched_blocks[mb_idx - 1].applied_paragraph_style_name if tx_style_flow and mb_idx else ""

        def _tx_role_style_name() -> Optional[str]:
            """Resolve the TX style family from content role before visual look heuristics."""
            text = (blk.text or "").strip()
            if re.match(r"^(?:\d+\s*)?(?:min|mins|minutes)\b", text, re.IGNORECASE):
                candidates = ["Kiddom_Minutes"]
            elif blk.role == "title":
                candidates = ["Kiddom_Lesson Title"]
            elif re.match(r"^Activity\b", text, re.IGNORECASE):
                candidates = ["Kiddom_Activity Title"]
            elif blk.role == "heading_1":
                if "kiddom_minutes" in previous_name.casefold():
                    candidates = ["Kiddom_Header_2nd", "Kiddom_Header"]
                else:
                    candidates = ["Kiddom_Header"]
            elif blk.role == "heading_2":
                if "kiddom_nlf" in previous_name.casefold():
                    candidates = ["Kiddom_Header", "Kiddom_Header_2nd"]
                else:
                    candidates = ["Kiddom_Header_2nd"]
            elif blk.role == "heading_3" and re.search(r"student|learning goal", text, re.IGNORECASE):
                candidates = ["Student_Head"]
            elif blk.role == "heading_3":
                candidates = ["Kiddom_Header_2nd", "Kiddom_Lets"]
            elif blk.role == "list_item":
                prev_low = previous_name.casefold()
                if "ner_" in prev_low or prev_low.startswith("kiddom_ner"):
                    candidates = ["Kiddom_NER_BLFirst", "Kiddom_NER_NLL", *tx_style_hints.get("list_item", [])]
                elif "kiddom_lesson title" in prev_low and blk.list_kind == "number":
                    candidates = ["Kiddom_NLF", *tx_style_hints.get("list_item", [])]
                elif "kiddom_header" in prev_low and "2nd" not in prev_low and blk.list_kind == "number":
                    candidates = ["Kiddom_NER_NLL", "Kiddom_NLF", *tx_style_hints.get("list_item", [])]
                else:
                    candidates = list(tx_style_hints.get("list_item", []))
            elif blk.role == "paragraph":
                candidates = list(tx_style_hints.get("paragraph", []))
                prev_low = previous_name.casefold().strip()
                if "kiddom_header_2nd" in prev_low:
                    candidates = ["Kiddom_BodyText after space", *candidates]
                elif prev_low == "kiddom_header":
                    candidates = ["Kiddom_BodyText with space", "Kiddom_BodyText after space", "Kiddom_BodyText", *candidates]
                elif "sub_bllast" in prev_low:
                    sft_styles = [n for n in para_entries if n.casefold().startswith("kiddom_sft")]
                    candidates = [*sft_styles, *candidates]
                elif any(token in prev_low for token in ("blfirst", "bllast", "nlf", "nll", "sub_bl")):
                    candidates = ["Kiddom_BodyText", "Kiddom_BodyText with space", *candidates]
            else:
                candidates = list(tx_style_hints.get(blk.role, []))

            # Only use names present in the closed template catalog. Role chooses
            # the family; observed story flow breaks ties within that family.
            available = [
                name for name in dict.fromkeys(candidates)
                if name in para_entries and name.lower() not in forbidden
                and "normalparagraphstyle" not in name.casefold()
            ]
            if not available:
                return None
            if previous_style_id:
                scored = [(flow_counts.get((previous_style_id, para_entries[name]["self_id"]), 0), -idx, name)
                          for idx, name in enumerate(available)]
                if max(score for score, _, _ in scored) > 0:
                    return max(scored)[2]
            return available[0]

        # 1. Search all template pages & masters for a sample item matching by role and look (not words)
        best_sample: Optional[dict[str, Any]] = None
        best_sample_score = 0.0
        normalized_block_text = normalize_for_match(blk.text or "")
        expected_list_type = (
            "BulletList" if blk.list_kind == "bullet" else "NumberedList"
        ) if blk.role == "list_item" and blk.list_kind else None
        exact_samples = [
            samp for samp in samples
            if normalized_block_text and normalize_for_match(str(samp.get("text", ""))) == normalized_block_text
            and (expected_list_type is None or samp.get("list_type") == expected_list_type)
            and samp.get("role", "paragraph") in ROLE_COMPAT.get(blk.role, {blk.role})
            and (
                blk.role == "list_item"
                or str(samp.get("list_type", "NoList") or "NoList") in ("", "NoList")
            )
        ]
        # Exact authored template text is authoritative across all spreads and
        # masters; use the style from that actual paragraph before visual heuristics.
        if exact_samples:
            exact_samples.sort(key=lambda samp: (
                bool(samp.get("is_master")),
                -_score_sample_by_role_and_look(blk, samp, sample_limits),
                -_flow_rank(samp) if tx_style_flow else 0,
                samp.get("sample_id", ""),
            ))
            best_sample = exact_samples[0]
            best_sample_score = 1.0
        for samp in samples:
            if best_sample is not None and best_sample_score >= 1.0:
                break
            sc = _score_sample_by_role_and_look(blk, samp, sample_limits)
            rank = _flow_rank(samp) if tx_style_flow else 0
            best_rank = _flow_rank(best_sample) if tx_style_flow and best_sample is not None else 0
            # Role/look score remains primary; observed story transition is only
            # a tie-breaker between equally suitable template samples.
            if sc > best_sample_score or (sc == best_sample_score and rank > best_rank):
                best_sample_score = sc
                best_sample = samp

        if best_sample is not None and best_sample_score >= min_sample_score:
            mb.matched_sample_id = best_sample.get("sample_id")
            mb.matched_sample_source = best_sample.get("source")
            mb.matched_sample_attrs = dict(best_sample)
            if best_sample.get("applied_object_style_id"):
                mb.applied_object_style_id = best_sample["applied_object_style_id"]
                mb.applied_object_style_name = best_sample.get("applied_object_style_name")
            if blk.role == "table" and best_sample.get("applied_table_style_id"):
                mb.applied_table_style_id = best_sample["applied_table_style_id"]
                mb.applied_table_style_name = best_sample.get("applied_table_style_name")
            p_sid = best_sample.get("applied_paragraph_style_id", "")
            p_name = best_sample.get("applied_paragraph_style_name", "")
            if p_sid and p_name.lower() not in forbidden and "NormalParagraphStyle" not in p_sid:
                mb.applied_paragraph_style_id = p_sid
                mb.applied_paragraph_style_name = p_name
                mb.match_tier = "exact" if best_sample_score >= 0.8 else "scored"
                mb.confidence = min(1.0, best_sample_score)
                mb.fallback_used = False
                mb.fallback_reason = None

        # Exact authored content in the template wins. Otherwise, TX's explicit
        # role family wins over a merely similar-looking style from another role.
        tx_role_style_applied = False
        if tx_style_flow and not exact_samples:
            role_style_name = _tx_role_style_name()
            if role_style_name:
                role_style = para_entries[role_style_name]
                role_style_id = role_style["self_id"]
                mb.applied_paragraph_style_id = role_style_id
                mb.applied_paragraph_style_name = role_style_name
                mb.match_tier = "exact"
                mb.confidence = 1.0
                mb.fallback_used = False
                mb.fallback_reason = None
                tx_role_style_applied = True
                matching_role_samples = [
                    samp for samp in samples
                    if samp.get("applied_paragraph_style_id") == role_style_id
                    and samp.get("role") in ROLE_COMPAT.get(blk.role, {blk.role})
                ]
                if matching_role_samples:
                    matching_role_samples.sort(key=lambda samp: (-_flow_rank(samp), str(samp.get("sample_id", ""))))
                    mb.matched_sample_id = matching_role_samples[0].get("sample_id")
                    mb.matched_sample_source = matching_role_samples[0].get("source")
                    mb.matched_sample_attrs = dict(matching_role_samples[0])

        if tx_style_flow and previous_style_id and mb.matched_sample_id and not exact_samples:
            has_template_successor = any(prev_sid == previous_style_id for prev_sid, _ in flow_counts)
            if has_template_successor and flow_counts.get((previous_style_id, mb.applied_paragraph_style_id), 0) == 0:
                mb.match_tier = "NEEDS_STYLE"
                mb.fallback_used = False
                mb.fallback_reason = "Role-compatible style found, but this transition is not observed in the TX template stories."
                plan.review_queue.append(ReviewQueueItem(
                    page=blk.page_number,
                    block_id=blk.block_id,
                    role=blk.role,
                    text_preview=blk.text[:100],
                    assigned_default_style=mb.applied_paragraph_style_name,
                    best_score=best_sample_score,
                    reason=mb.fallback_reason,
                ))

        if blk.role == "table" and not mb.applied_table_style_id:
            t_cfg = smap.get("table", {})
            t_name = t_cfg.get("table")
            if t_name and t_name in table_entries:
                mb.applied_table_style_name = t_name
                mb.applied_table_style_id = table_entries[t_name]["self_id"]

        if tx_style_flow and not mb.matched_sample_id and not tx_role_style_applied:
            mb.match_tier = "NEEDS_STYLE"
            mb.fallback_used = True
            mb.fallback_reason = "No role-and-look compatible TX template sample; review instead of assigning a body fallback."
            plan.review_queue.append(ReviewQueueItem(
                page=blk.page_number,
                block_id=blk.block_id,
                role=blk.role,
                text_preview=blk.text[:100],
                assigned_default_style=mb.applied_paragraph_style_name,
                best_score=best_sample_score,
                reason=mb.fallback_reason,
            ))
            continue

        is_forbidden = mb.applied_paragraph_style_name.lower() in forbidden
        role_key = blk.role
        # 2. Explicit style_map_<mode>.json fallback when no template sample style was copied
        mapped_name = smap.get(role_key, {}).get("para") if isinstance(smap.get(role_key), dict) else None
        if blk.role == "list_item" and blk.list_kind:
            expected_type = "BulletList" if blk.list_kind == "bullet" else "NumberedList"
            typed_candidate = next(
                (name for name in hints.get("list_item", [])
                 if name in para_entries and para_entries[name].get("list_type") == expected_type),
                None,
            )
            if typed_candidate:
                mapped_name = typed_candidate
        if not tx_role_style_applied and not mb.matched_sample_id and mapped_name and mapped_name in para_entries:
            mb.applied_paragraph_style_name = mapped_name
            mb.applied_paragraph_style_id = para_entries[mapped_name]["self_id"]
            if mb.match_tier == "NEEDS_STYLE" and not strict:
                mb.match_tier = "scored"
                mb.fallback_used = False
                mb.fallback_reason = None
            continue

        if is_forbidden or (not mb.matched_sample_id and not tx_role_style_applied):
            for candidate_name in hints.get(role_key, []):
                if candidate_name in para_entries:
                    mb.applied_paragraph_style_name = candidate_name
                    mb.applied_paragraph_style_id = para_entries[candidate_name]["self_id"]
                    if mb.match_tier == "NEEDS_STYLE" and not strict:
                        mb.match_tier = "scored"
                        mb.fallback_used = False
                        mb.fallback_reason = None
                    break

        if mb.applied_paragraph_style_name.lower() in forbidden:
            mb.match_tier = "NEEDS_STYLE"
            mb.fallback_used = True
            mb.fallback_reason = "No matching template sample or style found"
            plan.review_queue.append(ReviewQueueItem(
                page=blk.page_number,
                block_id=blk.block_id,
                role=blk.role,
                text_preview=blk.text[:100],
                assigned_default_style=mb.applied_paragraph_style_name,
                best_score=best_sample_score,
                reason="No matching template sample or style found; needs review",
            ))

    # Remove resolved blocks from review_queue
    resolved_ids = {m.block_id for m in plan.matched_blocks if m.match_tier != "NEEDS_STYLE"}
    plan.review_queue = [rq for rq in plan.review_queue if rq.block_id not in resolved_ids]
    return plan
