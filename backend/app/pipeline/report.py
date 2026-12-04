import csv
import html
import json
from pathlib import Path
from typing import Any


def write_validation_reports(report: dict[str, Any], output_dir: Path) -> dict[str, Path]:
    """Section 3 & 6: Write conversion_report.json, review_queue.json, validation_report.csv, and validation_report.html."""
    output_dir.mkdir(parents=True, exist_ok=True)

    json_path = output_dir / "conversion_report.json"
    json_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    rq_path = output_dir / "review_queue.json"
    rq_items = report.get("style_matching", {}).get("review_queue", [])
    rq_path.write_text(json.dumps(rq_items, indent=2), encoding="utf-8")

    csv_path = output_dir / "validation_report.csv"
    rows = report.get("page_report", [])
    fieldnames = [
        "pdf_page",
        "indd_page",
        "layout_id",
        "match_score",
        "blocks",
        "mapped_exact",
        "mapped_scored",
        "needs_style",
        "text_sim",
        "tables_ok",
        "math_ok",
        "links_ok",
        "status",
    ]
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for r in rows:
            writer.writerow(r)

    html_path = output_dir / "validation_report.html"
    qc = report.get("quality_checks", {})
    tr_html = "\n".join(
        "<tr>"
        + "".join(f"<td>{html.escape(str(r.get(col, '')))}</td>" for col in fieldnames)
        + "</tr>"
        for r in rows
    )
    html_doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<title>Validation Report</title>
<style>
body {{ font-family: system-ui, sans-serif; margin: 24px; color: #1a1a1a; }}
table {{ border-collapse: collapse; width: 100%; margin-top: 16px; }}
th, td {{ border: 1px solid #d4d4d4; padding: 8px 10px; text-align: left; font-size: 13px; }}
th {{ background: #f4f4f4; }}
</style>
</head>
<body>
<h1>Document Validation Report ({html.escape(str(report.get('document_mode', 'se')).upper())})</h1>
<p>Text Completeness: <strong>{qc.get('text_word_recall', 0) * 100:.2f}%</strong> |
Local Overrides: <strong>{qc.get('local_overrides_count', 0)}</strong> |
Created Styles: <strong>{qc.get('created_styles_count', 0)}</strong> |
Duplicate Styles: <strong>{qc.get('duplicate_styles_count', 0)}</strong></p>
<table>
<thead><tr>{"".join(f"<th>{c}</th>" for c in fieldnames)}</tr></thead>
<tbody>{tr_html}</tbody>
</table>
</body>
</html>
"""
    html_path.write_text(html_doc, encoding="utf-8")

    md_path = output_dir / "item_match_report.md"
    items = report.get("item_match_report", [])
    md_lines = [
        "# Item Match & Review Report",
        "",
        "| Page | Block ID | Type | Template Sample | Style Used | Status |",
        "|---:|---|---|---|---|---|",
    ]
    for it in items:
        samp = it.get("matched_sample_id") or "*(none)*"
        style_used = it.get("applied_table_style") or it.get("applied_paragraph_style") or it.get("applied_object_style") or "-"
        md_lines.append(
            f"| {it.get('pdf_page', '')} | {it.get('block_id', '')} | {it.get('role', '')} | {samp} | {style_used} | {it.get('status', '')} |"
        )
    review_items = [it for it in items if it.get("status") == "needs_review"]
    if review_items:
        md_lines.extend(["", "## Needs Review", ""])
        for rv in review_items:
            md_lines.append(f"- Page {rv.get('pdf_page')} `{rv.get('block_id')}` ({rv.get('role')}): {rv.get('reason') or 'Unmatched'}")
    md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    return {
        "json": json_path,
        "review_queue": rq_path,
        "csv": csv_path,
        "html": html_path,
        "item_match_md": md_path,
    }
