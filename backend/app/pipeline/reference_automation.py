"""Compare a source document with a reference output and reconstruct it in an IDML template.

Example (PowerShell):
    python -m app.pipeline.reference_automation `
      --input "TG/Practice_Set_1/Manuscript/Lesson 1" `
      --template "TE_Template_Grade_6+_Template.idml" `
      --reference "TG- output/KDM_TX_IM_TE_EN_G6_B1_v2026_U1/KDM_TX_IM_TE_EN_G6_B1_v2026_U1 1.pdf" `
      --out "work/rebuilt_tx" --mode tg

The reference output is used only for QA comparison. Input text and template styles remain
the sources of truth during reconstruction; content is aligned into existing template slots
by the shared template-fill pipeline.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import zipfile
from collections import Counter
from pathlib import Path
from typing import Any

# Make the module runnable both as ``python -m app.pipeline.reference_automation``
# from backend/ and as ``python backend/app/pipeline/reference_automation.py``
# from the repository root.
REPO_ROOT = Path(__file__).resolve().parents[3]
BACKEND_ROOT = REPO_ROOT / "backend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import fitz
from lxml import etree

from app.pipeline.orchestrator import run_reconstruction_pipeline
from app.pipeline.tg_automation import merge_tg_inputs


SUPPORTED_INPUTS = {".pdf", ".docx"}
WORD_RE = re.compile(r"[\w]+(?:['’][\w]+)?", re.UNICODE)


def _resolve_user_path(value: str | Path) -> Path:
    """Resolve relative CLI paths from the repository root, regardless of cwd."""
    path = Path(value).expanduser()
    return path.resolve() if path.is_absolute() else (REPO_ROOT / path).resolve()


def _natural_key(path: Path) -> list[Any]:
    return [int(part) if part.isdigit() else part.casefold() for part in re.split(r"(\d+)", path.name)]


def _expand_inputs(values: list[str], *, natural_sort: bool) -> list[Path]:
    result: list[Path] = []
    for value in values:
        path = _resolve_user_path(value)
        if path.is_dir():
            found = [p.resolve() for p in path.rglob("*") if p.is_file() and p.suffix.lower() in SUPPORTED_INPUTS]
            result.extend(sorted(found, key=_natural_key) if natural_sort else found)
        elif path.is_file() and path.suffix.lower() in SUPPORTED_INPUTS:
            result.append(path)
        else:
            raise FileNotFoundError(f"Input must be a PDF/DOCX file or a directory containing them: {path}")

    unique: list[Path] = []
    seen: set[Path] = set()
    for path in result:
        if path not in seen:
            seen.add(path)
            unique.append(path)
    if not unique:
        raise ValueError("No PDF or DOCX inputs were found.")
    return sorted(unique, key=_natural_key) if natural_sort else unique


def _pdf_text_and_pages(path: Path) -> tuple[str, int]:
    with fitz.open(str(path)) as document:
        return "\n".join(page.get_text() for page in document), len(document)


def _tokens(text: str) -> list[str]:
    return [token.casefold() for token in WORD_RE.findall(text)]


def _compare_texts(source_text: str, other_text: str) -> dict[str, Any]:
    source_counts = Counter(_tokens(source_text))
    other_counts = Counter(_tokens(other_text))
    source_total = sum(source_counts.values())
    other_total = sum(other_counts.values())
    shared = sum((source_counts & other_counts).values())
    unique_shared = sum(1 for token in source_counts if other_counts[token])
    missing_examples = [
        {"token": token, "missing_occurrences": count - other_counts[token]}
        for token, count in source_counts.most_common()
        if count > other_counts[token]
    ][:25]
    return {
        "source_tokens": source_total,
        "other_tokens": other_total,
        "source_unique_tokens": len(source_counts),
        "other_unique_tokens": len(other_counts),
        "shared_unique_tokens": unique_shared,
        "unique_source_recall": round(unique_shared / len(source_counts), 4) if source_counts else 1.0,
        "shared_tokens": shared,
        "source_recall": round(shared / source_total, 4) if source_total else 1.0,
        "other_precision": round(shared / other_total, 4) if other_total else 1.0,
        "missing_source_token_occurrences": source_total - shared,
        "extra_other_token_occurrences": other_total - shared,
        "missing_token_examples": missing_examples,
    }


def _template_inventory(path: Path) -> dict[str, Any]:
    if path.suffix.lower() not in {".idml", ".zip"} or not zipfile.is_zipfile(path):
        return {"path": str(path), "inventory_available": False, "reason": "Template is not an IDML package."}

    with zipfile.ZipFile(path) as package:
        if "Resources/Styles.xml" not in package.namelist():
            return {"path": str(path), "inventory_available": False, "reason": "IDML has no Resources/Styles.xml."}
        root = etree.fromstring(package.read("Resources/Styles.xml"))
        styles = root.xpath(".//*[local-name()='ParagraphStyle']")
        list_styles = [
            {
                "name": style.get("Name", ""),
                "self_id": style.get("Self", ""),
                "list_type": style.get("BulletsAndNumberingListType", "NoList"),
            }
            for style in styles
            if style.get("BulletsAndNumberingListType", "NoList") not in ("", "NoList")
        ]
        spreads = [name for name in package.namelist() if name.startswith("Spreads/") and name.endswith(".xml")]
        story_files = [name for name in package.namelist() if name.startswith("Stories/") and name.endswith(".xml")]
        paragraph_ranges = 0
        for name in story_files:
            story_root = etree.fromstring(package.read(name))
            paragraph_ranges += len(story_root.xpath(".//*[local-name()='ParagraphStyleRange']"))
    return {
        "path": str(path),
        "inventory_available": True,
        "paragraph_style_count": len(styles),
        "paragraph_slot_count": paragraph_ranges,
        "spread_count": len(spreads),
        "story_count": len(story_files),
        "list_styles": list_styles,
    }


def _assert_safe_output(out_dir: Path, protected_files: list[Path], input_roots: list[Path]) -> None:
    out = out_dir.resolve()
    for path in protected_files:
        resolved = path.resolve()
        if out == resolved.parent or out in resolved.parents:
            raise ValueError(f"Output directory would overwrite or contain a source/reference/template file: {out} and {resolved}")
    for root in input_roots:
        resolved = root.resolve()
        if out == resolved or resolved in out.parents or out in resolved.parents:
            raise ValueError(f"Output directory overlaps an input directory: {out} and {resolved}")


def run(args: argparse.Namespace) -> dict[str, Any]:
    input_paths = _expand_inputs(args.input, natural_sort=not args.preserve_input_order)
    input_roots = []
    for value in args.input:
        original = _resolve_user_path(value)
        input_roots.append(original if original.is_dir() else original.parent)
    template = _resolve_user_path(args.template)
    reference = _resolve_user_path(args.reference) if args.reference else None
    out_dir = _resolve_user_path(args.out)
    if not template.is_file():
        raise FileNotFoundError(f"Template not found: {template}")
    if template.suffix.lower() not in {".idml", ".indt", ".indd"}:
        raise ValueError("Template must be .idml, .indt, or .indd.")
    if reference is not None and (not reference.is_file() or reference.suffix.lower() != ".pdf"):
        raise FileNotFoundError(f"Reference output must be an existing PDF: {reference}")
    protected_files = [*input_paths, template, *([reference] if reference else [])]
    _assert_safe_output(out_dir, protected_files, input_roots)
    out_dir.mkdir(parents=True, exist_ok=True)

    merged_pdf, manifest = merge_tg_inputs(
        input_paths=input_paths,
        work_dir=out_dir / "_input_build",
        sort_naturally=not args.preserve_input_order,
    )
    source_text, source_pages = _pdf_text_and_pages(merged_pdf)
    report: dict[str, Any] = {
        "mode": args.mode,
        "inputs": [str(path) for path in input_paths],
        "input_manifest": manifest,
        "source_pdf": str(merged_pdf),
        "source_page_count": source_pages,
        "template": _template_inventory(template),
        "reference_pdf": str(reference) if reference else None,
        "comparisons": {},
        "output_dir": str(out_dir),
        "reconstruction": None,
    }

    if reference is not None:
        reference_text, reference_pages = _pdf_text_and_pages(reference)
        report["reference_page_count"] = reference_pages
        report["comparisons"]["source_to_reference"] = _compare_texts(source_text, reference_text)

    if not args.compare_only:
        result = run_reconstruction_pipeline(
            pdf_path=merged_pdf,
            template_path=template,
            output_dir=out_dir,
            document_mode=args.mode,
            apply_tg_rules=not args.no_tg_normalization,
            tg_inputs_manifest=manifest,
        )
        generated_pdf = out_dir / "final_document.pdf"
        if not generated_pdf.is_file():
            raise RuntimeError("The reconstruction pipeline completed without producing final_document.pdf.")
        generated_text, generated_pages = _pdf_text_and_pages(generated_pdf)
        report["generated_pdf"] = str(generated_pdf)
        report["generated_page_count"] = generated_pages
        generated_indd = out_dir / "final_document.indd"
        if generated_indd.is_file():
            report["generated_indd"] = str(generated_indd)
        report["comparisons"]["source_to_generated"] = _compare_texts(source_text, generated_text)
        if reference is not None:
            reference_text, _ = _pdf_text_and_pages(reference)
            report["comparisons"]["reference_to_generated"] = _compare_texts(reference_text, generated_text)

        fill_report_path = out_dir / "template_fill_report.json"
        fill_report = json.loads(fill_report_path.read_text(encoding="utf-8")) if fill_report_path.is_file() else {}
        quality = result["report"].get("quality_checks", {})
        native_generated = bool(result["report"].get("indd_generated"))
        report["reconstruction"] = {
            "validation_passed": result["report"].get("validation_passed", False),
            "output_origin": quality.get("output_origin"),
            "primary_output": str(generated_indd) if native_generated and generated_indd.is_file() else str(out_dir / "final_document.idml"),
            "indd_generated": native_generated,
            "text_word_recall": quality.get("text_word_recall"),
            "overset_risk_pages": quality.get("overset_risk_pages", []),
            "local_overrides_count": quality.get("local_overrides_count"),
            "created_styles_count": quality.get("created_styles_count"),
            "review_queue_count": result["report"].get("style_matching", {}).get("review_queue_count"),
            "template_fill": {
                "template_slots": fill_report.get("template_slots"),
                "matched": len(fill_report.get("matched", [])),
                "inserted_extra": len(fill_report.get("inserted_extra", [])),
                "unplaced": fill_report.get("unplaced", []),
                "warnings": fill_report.get("warnings", []),
            },
        }

    report_path = out_dir / "reference_comparison.json"
    report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Compare PDF/DOCX input with a reference output, then reconstruct input content "
            "in an IDML/INDD template. Relative paths are resolved from the repository root."
        ),
        epilog=(
            "Run from the repository root with: python backend/app/pipeline/reference_automation.py "
            "--input 'TG/Practice_Set_1/Manuscript/Lesson 1' "
            "--template 'TE_Template_Grade_6+_Template.idml' "
            "--reference 'TG- output/KDM_TX_IM_TE_EN_G6_B1_v2026_U1/KDM_TX_IM_TE_EN_G6_B1_v2026_U1 1.pdf' "
            "--out 'storage/reference_rebuild/TX' --mode tg"
        ),
    )
    parser.add_argument("--input", nargs="+", required=True, help="PDF/DOCX file paths and/or input directories.")
    parser.add_argument("--template", required=True, help="Template path (.idml, .indt, or .indd).")
    parser.add_argument("--reference", help="Optional existing output PDF used only for comparison.")
    parser.add_argument("--out", required=True, help="New output directory; must not be inside input/template/reference directories.")
    parser.add_argument("--mode", choices=("tg", "se"), default="tg")
    parser.add_argument("--preserve-input-order", action="store_true", help="Use supplied/discovered input order instead of natural filename order.")
    parser.add_argument("--no-tg-normalization", action="store_true", help="Disable TG wording normalization rules.")
    parser.add_argument("--compare-only", action="store_true", help="Compare source, reference PDF, and template inventory without rebuilding.")
    args = parser.parse_args(argv)
    try:
        report = run(args)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    print(json.dumps({
        "report": str(Path(args.out).resolve() / "reference_comparison.json"),
        "input_files": len(report["inputs"]),
        "source_pages": report["source_page_count"],
        "reference_pages": report.get("reference_page_count"),
        "generated_pages": report.get("generated_page_count"),
        "generated_indd": report.get("generated_indd"),
        "comparisons": report["comparisons"],
        "reconstruction": report["reconstruction"],
    }, indent=2, ensure_ascii=False))
    if report.get("reconstruction") and not report["reconstruction"].get("validation_passed", False):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
