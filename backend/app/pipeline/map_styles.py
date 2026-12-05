from typing import Any, Optional

from app.pipeline.catalog import extract_template_samples, load_fonts_config, load_global_config, load_mode_config, load_style_map
from app.pipeline.content_matcher import ROLE_COMPAT, MatchPlan, ReviewQueueItem, match_content_to_template
from app.pipeline.ir import DocumentBlock, DocumentIR, TemplateSpec
from app.pipeline.list_styles import pick_list_style, style_is_list, style_list_family


def _score_sample_by_role_and_look(blk: DocumentBlock, sample: dict[str, Any], limits: Optional[dict[str, Any]] = None) -> float:
    """Match PDF block to a template sample item purely by role and visual look (never by words)."""
    s_role = sample.get("role", "paragraph")
    if blk.role == "image":
        return 1.0 if s_role == "image" else 0.0
    if blk.role == "table":
        return 1.0 if s_role == "table" else 0.0
    if s_role in ("image", "table"):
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

    for mb in plan.matched_blocks:
        blk = blk_by_id.get(mb.block_id)
        if blk is None:
            continue

        # 1. Search all template pages & masters for a sample item matching by role and look (not words)
        best_sample: Optional[dict[str, Any]] = None
        best_sample_score = 0.0
        for samp in samples:
            sc = _score_sample_by_role_and_look(blk, samp, sample_limits)
            if sc > best_sample_score:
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

        if blk.role == "table" and not mb.applied_table_style_id:
            t_cfg = smap.get("table", {})
            t_name = t_cfg.get("table")
            if t_name and t_name in table_entries:
                mb.applied_table_style_name = t_name
                mb.applied_table_style_id = table_entries[t_name]["self_id"]

        # 1b. Detected list items must land on an existing template LIST style of the right kind/level
        #     (bullet vs numbered vs checkbox, nesting depth) - never on a body style, never on the wrong family.
        if blk.role == "list_item" and blk.list_detected:
            cur_name = mb.applied_paragraph_style_name
            cur_ent = para_entries.get(cur_name) if cur_name else None
            want_name = pick_list_style(catalog, blk.list_kind, blk.list_level, forbidden)
            cur_fam = style_list_family(cur_name, cur_ent) if cur_ent else None
            want_fam = style_list_family(want_name, para_entries[want_name]) if want_name and want_name in para_entries else None
            exact_list = mb.match_tier == "exact" and cur_ent is not None and style_is_list(cur_ent) and cur_fam == want_fam
            if want_name and want_name in para_entries and not exact_list and cur_name != want_name:
                mb.applied_paragraph_style_name = want_name
                mb.applied_paragraph_style_id = para_entries[want_name]["self_id"]
                if mb.match_tier == "NEEDS_STYLE":
                    mb.match_tier = "scored"
                    mb.fallback_used = False
                    mb.fallback_reason = None
                continue

        is_forbidden = mb.applied_paragraph_style_name.lower() in forbidden
        role_key = blk.role
        # 2. Explicit style_map_<mode>.json fallback when no template sample style was copied
        mapped_name = smap.get(role_key, {}).get("para") if isinstance(smap.get(role_key), dict) else None
        if not mb.matched_sample_id and mapped_name and mapped_name in para_entries:
            mb.applied_paragraph_style_name = mapped_name
            mb.applied_paragraph_style_id = para_entries[mapped_name]["self_id"]
            if mb.match_tier == "NEEDS_STYLE" and not strict:
                mb.match_tier = "scored"
                mb.fallback_used = False
                mb.fallback_reason = None
            continue

        if is_forbidden or (not mb.matched_sample_id and role_key in ("heading_1", "heading_2", "heading_3", "title", "caption", "footnote", "list_item")):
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
