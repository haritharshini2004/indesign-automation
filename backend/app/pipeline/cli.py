import argparse
import sys
from pathlib import Path

from app.pipeline.orchestrator import run_reconstruction_pipeline


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PDF to InDesign Automation Tool (SE / TG)")
    parser.add_argument("--type", required=True, choices=["SE", "TG", "se", "tg"], help="Document type (SE or TG)")
    parser.add_argument("--pdf", required=True, type=Path, help="Path to source PDF")
    parser.add_argument("--template", required=True, type=Path, help="Path to template (.idml, .indt, .indd)")
    parser.add_argument("--out", required=True, type=Path, help="Output directory")
    parser.add_argument("--strict", action="store_true", help="Exit non-zero if any validation gate fails")
    args = parser.parse_args(argv)

    if not args.pdf.exists():
        print(f"ERROR: Source PDF not found: {args.pdf}", file=sys.stderr)
        return 2
    if not args.template.exists():
        print(f"ERROR: Template not found: {args.template}", file=sys.stderr)
        return 2

    result = run_reconstruction_pipeline(
        pdf_path=args.pdf,
        template_path=args.template,
        output_dir=args.out,
        document_mode=args.type.lower(),
    )
    report = result["report"]
    qc = report.get("quality_checks", {})
    print(
        f"Mode={report.get('document_mode', '').upper()} | "
        f"TextRecall={qc.get('text_word_recall', 0) * 100:.2f}% | "
        f"Overrides={qc.get('local_overrides_count', 0)} | "
        f"CreatedStyles={qc.get('created_styles_count', 0)} | "
        f"Duplicates={qc.get('duplicate_styles_count', 0)} | "
        f"NEEDS_STYLE={report.get('style_matching', {}).get('review_queue_count', 0)}"
    )
    if args.strict and not report.get("validation_passed", False):
        print("VALIDATION FAILED", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
