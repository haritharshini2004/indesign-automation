import re
from difflib import SequenceMatcher
from typing import Any, Literal, Optional
from pydantic import BaseModel, Field

from app.pipeline.ir import BlockRole, DocumentBlock, DocumentIR, TemplateSpec
from app.pipeline.list_utils import normalize_for_match
from app.pipeline.style_catalog import load_mode_config


class MatchedBlock(BaseModel):
    block_id: str
    page_number: int
    reading_order: int
    role: BlockRole
    applied_paragraph_style_id: str
    applied_paragraph_style_name: str
    applied_table_style_id: Optional[str] = None
    applied_table_style_name: Optional[str] = None
    applied_object_style_id: Optional[str] = None
    applied_object_style_name: Optional[str] = None
    match_tier: Literal["exact", "scored", "NEEDS_STYLE"] = "scored"
    confidence: float = 1.0
    matched_via_template_content: bool = False
    template_content_match: Optional[str] = None
    matched_sample_id: Optional[str] = None
    matched_sample_source: Optional[str] = None
    matched_sample_attrs: dict[str, Any] = Field(default_factory=dict)
    fallback_used: bool = False
    fallback_reason: Optional[str] = None


class ReviewQueueItem(BaseModel):
    page: int
    block_id: str
    role: BlockRole
    text_preview: str
    assigned_default_style: str
    best_score: float
    reason: str


class FontSubstitution(BaseModel):
    source_font: str
    target_font: str
    reason: str


class MatchPlan(BaseModel):
    matched_blocks: list[MatchedBlock] = Field(default_factory=list)
    review_queue: list[ReviewQueueItem] = Field(default_factory=list)
    font_substitutions: list[FontSubstitution] = Field(default_factory=list)
    style_coverage_ratio: float = 1.0
    warnings: list[str] = Field(default_factory=list)


ROLE_COMPAT: dict[str, set[str]] = {
    "title": {"title", "heading_1"},
    "heading_1": {"heading_1", "title", "heading_2"},
    "heading_2": {"heading_2", "heading_1", "heading_3"},
    "heading_3": {"heading_3", "heading_2"},
    "paragraph": {"paragraph"},
    "list_item": {"list_item", "paragraph"},
    "caption": {"caption", "footnote"},
    "footnote": {"footnote", "caption"},
    "equation": {"equation", "paragraph"},
    "table": {"paragraph"},
    "image": {"caption", "paragraph"},
}


def _match_against_template_snippets(
    text: str,
    snippets: list[dict[str, str]],
) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    clean = text.strip()
    if not clean or not snippets or len(clean) > 160:
        return None, None, None, None
    low = normalize_for_match(clean)
    if not low:
        return None, None, None, None
    tokens_a = set(re.findall(r"[a-z0-9]+", low))
    best_score = 0.0
    best_snippet: Optional[dict[str, str]] = None
    for snip in snippets:
        s_txt = snip.get("text", "").strip()
        if not s_txt:
            continue
        s_low = normalize_for_match(s_txt)
        if not s_low:
            continue
        tokens_b = set(re.findall(r"[a-z0-9]+", s_low))
        jaccard = (len(tokens_a & tokens_b) / len(tokens_a | tokens_b)) if (tokens_a and tokens_b) else 0.0
        seq_ratio = SequenceMatcher(None, low[:80], s_low[:80]).ratio()
        prefix_bonus = 0.25 if (re.match(r"^\d+\.\d+[:\s]", low) and re.match(r"^\d+\.\d+[:\s]", s_low)) else 0.0
        score = max(jaccard, seq_ratio) + prefix_bonus
        if score > best_score:
            best_score = score
            best_snippet = snip
    if best_snippet is not None and best_score >= 0.52:
        return (
            best_snippet.get("role"),
            best_snippet.get("text"),
            best_snippet.get("style_id"),
            best_snippet.get("style_name"),
        )
    return None, None, None, None


def _score_para_style(
    blk: DocumentBlock,
    effective_role: str,
    prev_blk: Optional[DocumentBlock],
    style_name: str,
    entry: dict[str, Any],
    weights: dict[str, float],
    size_tol: float,
) -> tuple[float, bool]:
    """Compute weighted similarity score and whether it qualifies as an Exact match."""
    st_size = float(entry.get("size", 11.0))
    st_bold = entry.get("weight", "Regular").lower() == "bold"
    st_italic = bool(entry.get("italic", False))
    st_font = str(entry.get("font", "")).lower()
    st_role = entry.get("inferred_role")
    rules = set(entry.get("usage_rules", []))

    # 1. Size similarity (30%)
    size_diff = abs(blk.measured_size - st_size)
    size_exact = size_diff <= size_tol
    size_sim = max(0.0, 1.0 - (size_diff / max(6.0, st_size)))

    # 2. Weight/italic (25%)
    wt_match = 1.0 if (blk.measured_bold == st_bold and blk.measured_italic == st_italic) else (0.5 if blk.measured_bold == st_bold else 0.0)
    wt_exact = blk.measured_bold == st_bold and blk.measured_italic == st_italic

    # 3. Font family (15%)
    clean_src_font = blk.measured_font.split("+")[-1].split("-")[0].lower()
    font_exact = bool(clean_src_font and st_font and (clean_src_font in st_font or st_font in clean_src_font))
    font_sim = 1.0 if font_exact else 0.25

    # 4. Color (10%)
    color_sim = 1.0 if blk.color_hex == "#000000" else 0.6

    # 5. Role by position (10%)
    compat_roles = ROLE_COMPAT.get(effective_role, {effective_role})
    role_sim = 1.0 if st_role == effective_role else (0.65 if st_role in compat_roles else 0.1)

    # 6. Context from neighbouring blocks & template usage rules (10%)
    ctx_sim = 0.5
    if blk.after_page_break and "follows_page_break" in rules:
        ctx_sim = 1.0
    elif prev_blk is not None:
        if prev_blk.role in ("title", "heading_1", "heading_2") and "after_heading" in rules:
            ctx_sim = 1.0
        elif prev_blk.role in ("image", "table") and "after_image_or_table" in rules:
            ctx_sim = 1.0
        elif "question" in prev_blk.text.lower() and "after_question" in rules:
            ctx_sim = 1.0

    score = (
        weights.get("size", 0.30) * size_sim
        + weights.get("weight_italic", 0.25) * wt_match
        + weights.get("font_family", 0.15) * font_sim
        + weights.get("color", 0.10) * color_sim
        + weights.get("role_position", 0.10) * role_sim
        + weights.get("context", 0.10) * ctx_sim
    )
    is_exact = size_exact and wt_exact and font_exact and role_sim >= 0.65
    return round(score, 4), is_exact


def match_content_to_template(
    doc_ir: DocumentIR,
    template: TemplateSpec,
    catalog: Optional[dict[str, dict[str, Any]]] = None,
    blocks: Optional[list[DocumentBlock]] = None,
    mode: str = "se",
) -> MatchPlan:
    cfg = load_mode_config(mode)
    weights = cfg.get("weights", {})
    size_tol = float(cfg.get("exact_size_tolerance_pt", 0.5))
    threshold = float(cfg.get("review_threshold", 0.45))

    if catalog is None:
        from app.pipeline.style_catalog import build_style_catalog
        catalog = build_style_catalog(template)

    from app.pipeline.catalog import load_global_config
    _forbid = {x.lower() for x in load_global_config().get("styles", {}).get("forbid", [])}
    # Forbidden styles (NormalParagraphStyle, [No paragraph style]) are never match candidates
    para_entries = {k: v for k, v in catalog.items() if v.get("kind") == "para" and k.lower() not in _forbid}
    table_entries = {k: v for k, v in catalog.items() if v.get("kind") == "table"}
    object_entries = {k: v for k, v in catalog.items() if v.get("kind") == "object"}

    # Choose default template style (never pick NormalParagraphStyle if a named body style exists)
    default_para_name = next(
        (k for k, v in para_entries.items() if v.get("inferred_role") == "paragraph" and "normalparagraphstyle" not in k.lower()),
        next(
            (k for k in para_entries.keys() if "normalparagraphstyle" not in k.lower()),
            next(iter(para_entries.keys()), "$ID/NormalParagraphStyle"),
        ),
    )
    default_para_id = para_entries[default_para_name]["self_id"] if default_para_name in para_entries else "ParagraphStyle/$ID/NormalParagraphStyle"

    default_table_name = next(iter(table_entries.keys()), "$ID/[Basic Table]")
    default_table_id = table_entries[default_table_name]["self_id"] if default_table_name in table_entries else "TableStyle/$ID/[Basic Table]"

    default_object_name = next(iter(object_entries.keys()), "$ID/[Normal Graphics Frame]")
    default_object_id = object_entries[default_object_name]["self_id"] if default_object_name in object_entries else "ObjectStyle/$ID/[Normal Graphics Frame]"

    stream_blocks = blocks if blocks is not None else [b for p in doc_ir.pages for b in p.blocks]

    matched: list[MatchedBlock] = []
    review_queue: list[ReviewQueueItem] = []
    exact_or_scored = 0
    total_blocks = len(stream_blocks)

    prev_blk: Optional[DocumentBlock] = None
    for blk in stream_blocks:
        # Match strictly by role and visual look (never by sample words)
        matched_role, snippet_text, snip_style_id, snip_style_name = None, None, None, None
        effective_role = blk.role

        if blk.role == "table":
            matched.append(
                MatchedBlock(
                    block_id=blk.block_id,
                    page_number=blk.page_number,
                    reading_order=blk.reading_order,
                    role=blk.role,
                    applied_paragraph_style_id=default_para_id,
                    applied_paragraph_style_name=default_para_name,
                    applied_table_style_id=default_table_id,
                    applied_table_style_name=default_table_name,
                    match_tier="exact" if table_entries else "NEEDS_STYLE",
                    confidence=1.0 if table_entries else 0.4,
                    fallback_used=not bool(table_entries),
                )
            )
            if table_entries:
                exact_or_scored += 1
            prev_blk = blk
            continue

        if blk.role in ("image", "equation"):
            has_obj = bool(object_entries)
            matched.append(
                MatchedBlock(
                    block_id=blk.block_id,
                    page_number=blk.page_number,
                    reading_order=blk.reading_order,
                    role=blk.role,
                    applied_paragraph_style_id=default_para_id,
                    applied_paragraph_style_name=default_para_name,
                    applied_object_style_id=default_object_id,
                    applied_object_style_name=default_object_name,
                    match_tier="scored" if has_obj else "exact",
                    confidence=0.85,
                )
            )
            exact_or_scored += 1
            prev_blk = blk
            continue

        # Score against every paragraph style in the closed catalog
        best_name = default_para_name
        best_id = default_para_id
        best_score = 0.0
        best_exact = False

        # If the template content itself matched and supplies an exact catalog style_id, use it directly
        if snip_style_id and any(v.get("self_id") == snip_style_id for v in para_entries.values()):
            best_id = snip_style_id
            best_name = snip_style_name or snip_style_id.split("/", 1)[-1]
            best_score = 1.0
            best_exact = True
        else:
            best_exact_score = -1.0
            for sname, sentry in para_entries.items():
                sc, is_ex = _score_para_style(blk, effective_role, prev_blk, sname, sentry, weights, size_tol)
                if is_ex:
                    # pick the BEST exact candidate, not the first one in dict order
                    if sc > best_exact_score:
                        best_exact_score = sc
                        best_name, best_id, best_score, best_exact = sname, sentry["self_id"], 1.0, True
                elif not best_exact and sc > best_score:
                    best_score = sc
                    best_name = sname
                    best_id = sentry["self_id"]

        # Look gate: a "scored" style whose size is far from the PDF text is NOT a template match
        look_limit = float(cfg.get("look_mismatch_flag_pt", 2.0))
        chosen = para_entries.get(best_name)
        look_mismatch = bool(
            chosen is not None and not best_exact
            and abs(blk.measured_size - float(chosen.get("size", blk.measured_size))) > look_limit
        )

        if best_exact:
            tier: Literal["exact", "scored", "NEEDS_STYLE"] = "exact"
            fb = False
            reason = None
            exact_or_scored += 1
        elif best_score >= threshold and para_entries and not look_mismatch:
            tier = "scored"
            fb = False
            reason = None
            exact_or_scored += 1
        else:
            tier = "NEEDS_STYLE"
            fb = True
            if look_mismatch:
                reason = (f"Closest template style '{best_name}' differs from PDF text size "
                          f"({blk.measured_size:.1f}pt vs {chosen.get('size')}pt) by more than {look_limit}pt; needs review.")
            else:
                reason = f"Best catalog similarity {best_score:.2f} below threshold {threshold:.2f}; assigned default '{default_para_name}'."
                best_name = default_para_name
                best_id = default_para_id
            review_queue.append(
                ReviewQueueItem(
                    page=blk.page_number,
                    block_id=blk.block_id,
                    role=blk.role,
                    text_preview=blk.text[:80],
                    assigned_default_style=best_name,
                    best_score=best_score,
                    reason=reason,
                )
            )

        matched.append(
            MatchedBlock(
                block_id=blk.block_id,
                page_number=blk.page_number,
                reading_order=blk.reading_order,
                role=blk.role,
                applied_paragraph_style_id=best_id,
                applied_paragraph_style_name=best_name,
                match_tier=tier,
                confidence=best_score,
                matched_via_template_content=(snippet_text is not None),
                template_content_match=snippet_text,
                fallback_used=fb,
                fallback_reason=reason,
            )
        )
        prev_blk = blk

    # Track font substitutions explicitly
    template_fonts_lower = {f.lower(): f for f in template.fonts}
    primary_template_font = template.fonts[0] if template.fonts else "Times New Roman"
    font_subs: list[FontSubstitution] = []
    for src_font in doc_ir.fonts_used:
        clean_src = src_font.split("+")[-1]
        if clean_src.lower() not in template_fonts_lower:
            font_subs.append(
                FontSubstitution(
                    source_font=src_font,
                    target_font=primary_template_font,
                    reason=f"Source PDF font '{src_font}' is not in template fonts; mapped to '{primary_template_font}'.",
                )
            )

    coverage = (exact_or_scored / total_blocks) if total_blocks > 0 else 1.0
    warnings: list[str] = []
    if review_queue:
        warnings.append(f"{len(review_queue)} block(s) flagged NEEDS_STYLE in review queue.")

    return MatchPlan(
        matched_blocks=matched,
        review_queue=review_queue,
        font_substitutions=font_subs,
        style_coverage_ratio=round(coverage, 3),
        warnings=warnings,
    )
