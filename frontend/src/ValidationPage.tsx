import React, { useState } from "react";
import { AlertTriangle, CheckCircle2, Download, FileCheck2, Loader2, ShieldCheck, XCircle } from "lucide-react";

interface SetDiff {
  template_count: number;
  output_count: number;
  matched: string[];
  missing_from_output: string[];
  extra_in_output: string[];
  parity_ratio: number;
}

interface ModuleSummary {
  module_id: string;
  name: string;
  score_percent: number;
  status: "PASS" | "WARNING" | "FAIL";
  passed: number;
  total: number;
  critical_failed: boolean;
}

interface ValidationRule {
  module_id: string;
  rule_id: string;
  name: string;
  severity: "CRITICAL" | "HIGH" | "MEDIUM" | "LOW";
  status: "PASS" | "WARNING" | "FAIL";
  passed: boolean;
  pages?: number[];
  page_label?: string;
  detail: string;
}

interface PageReportRow {
  page: number;
  pdf_word_count: number;
  word_recall: number;
  missing_paragraphs_count: number;
  missing_sample_words: string[];
  overset_issue: boolean;
  geometry_issue: boolean;
  visual_similarity?: number | null;
  issues: string[];
  status: "PASS" | "WARNING" | "FAIL";
}

interface PrepareResponse {
  prep_id: string;
  download_url: string;
  prepared_filename: string;
  actions_taken: string[];
  before_status: string;
  before_summary: { score_percent: number; failed: number; warnings: number };
  after_report: ValidationReport;
}

interface ValidationReport {
  validator_name: string;
  overall_status: "PASS" | "WARNING" | "FAIL";
  blocked_by_critical: boolean;
  summary: {
    total_rules: number;
    passed: number;
    warnings: number;
    failed: number;
    critical_failures: number;
    score_percent: number;
  };
  modules: ModuleSummary[];
  files: {
    pdf: {
      filename: string;
      page_count: number;
      word_count: number;
      paragraph_count: number;
      table_count: number;
      image_count: number;
    };
    template: {
      filename: string;
      format: string;
      inspection_mode: string;
      page_width_pt: number;
      page_height_pt: number;
      paragraph_styles_count: number;
      fonts_count: number;
    };
    output: {
      filename: string;
      format: string;
      inspection_mode: string;
      container_valid: boolean;
      page_count: number;
      page_width_pt: number;
      page_height_pt: number;
      paragraph_styles_count: number;
      fonts_count: number;
      table_count: number;
      cell_count: number;
      image_count: number;
      overset_frames: number;
    };
  };
  engines: {
    content_comparison: {
      word_recall: number;
      paragraph_recall: number;
      heading_recall: number;
      number_recall: number;
      special_symbol_recall: number;
      matched_words_count: number;
      total_pdf_words: number;
      missing_sample_words: string[];
      missing_paragraphs: string[];
    };
    template_comparison: {
      template_content_parity: number;
      matched_snippets_count: number;
      missing_snippets_count: number;
      missing_snippets: string[];
      paragraph_styles: SetDiff;
      character_styles: SetDiff;
      table_styles: SetDiff;
      cell_styles: SetDiff;
      object_styles: SetDiff;
      fonts: SetDiff;
      swatches: SetDiff;
      master_spreads: SetDiff;
    };
    visual_comparison: {
      available: boolean;
      note: string;
      pages_compared: number;
      avg_structural_similarity: number | null;
      unexpected_blank_pages?: number[];
      page_results: { page: number; structural_similarity: number; unexpected_blank: boolean }[];
    };
  };
  rules: ValidationRule[];
  page_report?: PageReportRow[];
}

export default function ValidationPage() {
  const [pdfFile, setPdfFile] = useState<File | null>(null);
  const [templateFile, setTemplateFile] = useState<File | null>(null);
  const [outputFile, setOutputFile] = useState<File | null>(null);
  const [outputPdfFile, setOutputPdfFile] = useState<File | null>(null);
  const [useInDesignHost, setUseInDesignHost] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [preparing, setPreparing] = useState(false);
  const [prepResult, setPrepResult] = useState<PrepareResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [report, setReport] = useState<ValidationReport | null>(null);
  const [selectedModule, setSelectedModule] = useState<string>("ALL");
  const [severityFilter, setSeverityFilter] = useState<string>("ALL");

  const handleValidate = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!pdfFile || !templateFile || !outputFile) {
      setError("Please select the Source PDF, Input InDesign Template, and Output InDesign file.");
      return;
    }
    setError(null);
    setSubmitting(true);
    try {
      const form = new FormData();
      form.append("pdf_file", pdfFile);
      form.append("template_file", templateFile);
      form.append("output_file", outputFile);
      if (outputPdfFile) form.append("output_pdf_file", outputPdfFile);
      form.append("use_indesign_host", String(useInDesignHost));

      const res = await fetch("/api/validate", { method: "POST", body: form });
      if (!res.ok) {
        const err = await res.json().catch(() => ({ detail: "Validation failed" }));
        throw new Error(err.detail || "Validation failed");
      }
      const data: ValidationReport = await res.json();
      setReport(data);
      setPrepResult(null);
      setSelectedModule("ALL");
      setSeverityFilter("ALL");
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Validation request failed");
    } finally {
      setSubmitting(false);
    }
  };

  const handlePrepare = async () => {
    if (!pdfFile || !templateFile || !outputFile) {
      setError("Please select the Source PDF, Input InDesign Template, and Output InDesign file.");
      return;
    }
    setError(null);
    setPreparing(true);
    try {
      const form = new FormData();
      form.append("pdf_file", pdfFile);
      form.append("template_file", templateFile);
      form.append("output_file", outputFile);
      form.append("use_indesign_host", String(useInDesignHost));

      const res = await fetch("/api/validate/prepare", { method: "POST", body: form });
      if (!res.ok) {
        const err = await res.json().catch(() => ({ detail: "Preparation failed" }));
        throw new Error(err.detail || "Preparation failed");
      }
      const data: PrepareResponse = await res.json();
      setPrepResult(data);
      setReport(data.after_report);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Preparation failed");
    } finally {
      setPreparing(false);
    }
  };

  const downloadHtmlReport = () => {
    if (!report) return;
    const rows = report.rules
      .map(
        (r) =>
          `<tr><td>${r.module_id}</td><td>${r.rule_id}</td><td>${r.name}</td><td>${r.page_label || "All"}</td><td>${r.severity}</td><td>${r.status}</td><td>${r.detail}</td></tr>`
      )
      .join("");
    const html = `<!doctype html><html><head><meta charset="utf-8"><title>INDD Validation Report</title>
<style>body{font-family:sans-serif;margin:32px;color:#161616}table{border-collapse:collapse;width:100%}th,td{border:1px solid #ddd;padding:8px;text-align:left;font-size:13px}th{background:#f5f5f5}</style>
</head><body><h1>${report.validator_name}</h1>
<p><strong>Verdict:</strong> ${report.overall_status} (${report.summary.score_percent}%) | <strong>Output:</strong> ${report.files.output.filename}</p>
<table><thead><tr><th>Module</th><th>Rule</th><th>Check</th><th>Page(s)</th><th>Severity</th><th>Status</th><th>Details</th></tr></thead><tbody>${rows}</tbody></table>
</body></html>`;
    const blob = new Blob([html], { type: "text/html" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "indd_validation_report.html";
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  };

  const filteredRules = report
    ? report.rules.filter(
        (r) =>
          (selectedModule === "ALL" || r.module_id === selectedModule) &&
          (severityFilter === "ALL" || r.severity === severityFilter)
      )
    : [];

  const contentCmp = report?.engines.content_comparison;
  const tplCmp = report?.engines.template_comparison;
  const visCmp = report?.engines.visual_comparison;

  return (
    <div className="grid">
      <div>
        <section className="card">
          <h2>Validation Inputs</h2>
          <form onSubmit={handleValidate}>
            <div className="field">
              <label>1. Source PDF Document (.pdf)</label>
              <input className="file-input" type="file" accept=".pdf" onChange={(e) => setPdfFile(e.target.files?.[0] ?? null)} />
            </div>

            <div className="field">
              <label>2. Input InDesign Template (.indd, .indt, .idml)</label>
              <input className="file-input" type="file" accept=".indd,.indt,.idml" onChange={(e) => setTemplateFile(e.target.files?.[0] ?? null)} />
            </div>

            <div className="field">
              <label>3. Output InDesign File (.indd, .idml)</label>
              <input className="file-input" type="file" accept=".indd,.idml" onChange={(e) => setOutputFile(e.target.files?.[0] ?? null)} />
            </div>

            <div className="field">
              <label>4. Exported Output PDF (optional, for Visual Diff)</label>
              <input className="file-input" type="file" accept=".pdf" onChange={(e) => setOutputPdfFile(e.target.files?.[0] ?? null)} />
            </div>

            <div className="field" style={{ display: "flex", alignItems: "center", gap: 8 }}>
              <input id="use-indesign-host" type="checkbox" checked={useInDesignHost} onChange={(e) => setUseInDesignHost(e.target.checked)} />
              <label htmlFor="use-indesign-host" style={{ margin: 0, fontWeight: 500, fontSize: 12 }}>
                Inspect via Adobe InDesign 2027 COM &amp; auto-export PDF (slower, full DOM)
              </label>
            </div>

            {error && <p style={{ color: "#b83a2d", fontSize: 13 }}>{error}</p>}
            <button className="btn btn-primary" type="submit" disabled={submitting || preparing}>
              {submitting ? <Loader2 size={15} className="spin" /> : <ShieldCheck size={15} />}
              {submitting ? "Running 10-Module Validation..." : "Run Validation Suite"}
            </button>

            <button
              type="button"
              className="btn btn-secondary"
              style={{ width: "100%", marginTop: 10 }}
              disabled={preparing || submitting}
              onClick={handlePrepare}
            >
              {preparing ? <Loader2 size={15} className="spin" /> : <FileCheck2 size={15} />}
              {preparing ? "Preparing Error-Free Doc..." : "Prepare Error-Free InDesign Doc"}
            </button>
          </form>
        </section>

        <section className="card">
          <h2>Comparison Architecture</h2>
          <ul style={{ margin: 0, paddingLeft: 18, fontSize: 13, color: "var(--muted)", lineHeight: 1.6 }}>
            <li><strong>Content Engine:</strong> Source PDF vs Output INDD (word, paragraph, heading, number &amp; math parity).</li>
            <li><strong>Template Engine:</strong> Template INDD vs Output INDD (styles, fonts, swatches, geometry, overrides).</li>
            <li><strong>Visual Engine:</strong> Source PDF vs Exported Output PDF (structural layout &amp; blank-page check).</li>
          </ul>
        </section>
      </div>

      <div>
        {!report ? (
          <section className="card">
            <h2>PDF-to-INDD Conversion Quality &amp; Template Compliance Validator</h2>
            <p style={{ color: "var(--muted)", margin: 0 }}>
              Upload a Source PDF, Input Template INDD/IDML, and Output INDD/IDML to run all 10 validation modules and 3 independent comparison engines.
            </p>
          </section>
        ) : (
          <>
            <section className="card">
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", flexWrap: "wrap", gap: 12 }}>
                <div>
                  <h2 style={{ marginBottom: 4 }}>{report.validator_name}</h2>
                  <div style={{ fontSize: 13, color: "var(--muted)" }}>
                    {report.files.output.filename} ({report.files.output.format.toUpperCase()} · {report.files.output.inspection_mode})
                  </div>
                </div>
                <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
                  <button type="button" className="btn btn-secondary" onClick={downloadHtmlReport}>
                    <Download size={14} /> HTML Report
                  </button>
                  <span
                    className={`badge ${
                      report.overall_status === "PASS" ? "badge-ok" : report.overall_status === "WARNING" ? "badge-warn" : "badge-fail"
                    }`}
                    style={{ fontSize: 14, padding: "6px 14px" }}
                  >
                    {report.overall_status === "PASS" && <CheckCircle2 size={14} style={{ verticalAlign: "middle", marginRight: 6 }} />}
                    {report.overall_status === "WARNING" && <AlertTriangle size={14} style={{ verticalAlign: "middle", marginRight: 6 }} />}
                    {report.overall_status === "FAIL" && <XCircle size={14} style={{ verticalAlign: "middle", marginRight: 6 }} />}
                    {report.overall_status} · {report.summary.score_percent}%
                  </span>
                </div>
              </div>

              {prepResult && (
                <div style={{ marginTop: 12, padding: "12px 14px", borderRadius: 8, background: "var(--ok-soft)", color: "var(--ok)", fontSize: 13 }}>
                  <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", flexWrap: "wrap", gap: 8 }}>
                    <div>
                      <strong>Prepared Document Ready:</strong> {prepResult.prepared_filename} · Score improved from{" "}
                      <strong>{prepResult.before_summary.score_percent}%</strong> ({prepResult.before_status}) to{" "}
                      <strong>{prepResult.after_report.summary.score_percent}%</strong> ({prepResult.after_report.overall_status})
                    </div>
                    <a className="btn btn-secondary" href={prepResult.download_url} download={prepResult.prepared_filename}>
                      <Download size={14} /> Download Prepared File
                    </a>
                  </div>
                  <ul style={{ margin: "8px 0 0", paddingLeft: 18 }}>
                    {prepResult.actions_taken.map((a, i) => (
                      <li key={i}>{a}</li>
                    ))}
                  </ul>
                </div>
              )}

              {report.blocked_by_critical && (
                <div style={{ marginTop: 12, padding: "10px 12px", borderRadius: 8, background: "var(--accent-soft)", color: "var(--accent)", fontSize: 13 }}>
                  <strong>Critical Acceptance Block:</strong> {report.summary.critical_failures} critical rule(s) failed (e.g., missing content, overset text, or unreadable INDD). Document cannot pass regardless of overall score.
                </div>
              )}

              <div className="metrics" style={{ marginTop: 16, marginBottom: 0 }}>
                {report.modules.map((m) => (
                  <div
                    key={m.module_id}
                    className="metric"
                    style={{ cursor: "pointer", borderColor: selectedModule === m.module_id ? "var(--accent)" : undefined }}
                    onClick={() => setSelectedModule(selectedModule === m.module_id ? "ALL" : m.module_id)}
                  >
                    <div className="metric-label">{m.module_id}: {m.name}</div>
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginTop: 6 }}>
                      <span className="metric-val" style={{ fontSize: 18 }}>{m.score_percent}%</span>
                      <span className={`badge ${m.status === "PASS" ? "badge-ok" : m.status === "WARNING" ? "badge-warn" : "badge-fail"}`}>
                        {m.status}
                      </span>
                    </div>
                  </div>
                ))}
              </div>
            </section>

            <section className="card">
              <h2>Engine 1: Content Comparison (Source PDF vs Output INDD)</h2>
              <div className="metrics" style={{ marginBottom: 12 }}>
                <div className="metric"><div className="metric-label">Word Recall</div><div className="metric-val">{((contentCmp?.word_recall ?? 0) * 100).toFixed(1)}%</div></div>
                <div className="metric"><div className="metric-label">Paragraph Match</div><div className="metric-val">{((contentCmp?.paragraph_recall ?? 0) * 100).toFixed(1)}%</div></div>
                <div className="metric"><div className="metric-label">Heading Retention</div><div className="metric-val">{((contentCmp?.heading_recall ?? 0) * 100).toFixed(1)}%</div></div>
                <div className="metric"><div className="metric-label">Numbers / Math</div><div className="metric-val">{((contentCmp?.number_recall ?? 0) * 100).toFixed(0)}% / {((contentCmp?.special_symbol_recall ?? 0) * 100).toFixed(0)}%</div></div>
              </div>
              {contentCmp && contentCmp.missing_paragraphs.length > 0 && (
                <div>
                  <strong style={{ fontSize: 12, color: "var(--accent)" }}>Missing Paragraphs ({contentCmp.missing_paragraphs.length}):</strong>
                  <div className="pill-list">
                    {contentCmp.missing_paragraphs.slice(0, 8).map((p, i) => <span key={i} className="pill">{p}</span>)}
                  </div>
                </div>
              )}
            </section>

            <section className="card">
              <h2>Engine 2: Template Compliance (Template INDD vs Output INDD)</h2>
              <table className="table">
                <thead>
                  <tr><th>Element</th><th>Template</th><th>Output</th><th>Matched</th><th>Missing</th><th>Extra</th></tr>
                </thead>
                <tbody>
                  {[
                    { label: "Paragraph Styles", d: tplCmp?.paragraph_styles },
                    { label: "Character Styles", d: tplCmp?.character_styles },
                    { label: "Table Styles", d: tplCmp?.table_styles },
                    { label: "Cell Styles", d: tplCmp?.cell_styles },
                    { label: "Object Styles", d: tplCmp?.object_styles },
                    { label: "Fonts", d: tplCmp?.fonts },
                    { label: "Swatches", d: tplCmp?.swatches },
                    { label: "Master Spreads", d: tplCmp?.master_spreads },
                  ].map((row) => (
                    <tr key={row.label}>
                      <td><strong>{row.label}</strong></td>
                      <td>{row.d?.template_count ?? 0}</td>
                      <td>{row.d?.output_count ?? 0}</td>
                      <td>{row.d?.matched.length ?? 0}</td>
                      <td style={{ color: (row.d?.missing_from_output.length ?? 0) > 0 ? "var(--accent)" : "inherit" }}>
                        {row.d?.missing_from_output.length ?? 0}
                      </td>
                      <td>{row.d?.extra_in_output.length ?? 0}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </section>

            <section className="card">
              <h2>Engine 3: Visual Comparison (Source PDF vs Exported Output PDF)</h2>
              {!visCmp?.available ? (
                <p style={{ fontSize: 13, color: "var(--muted)", margin: 0 }}>{visCmp?.note}</p>
              ) : (
                <>
                  <p style={{ fontSize: 13, color: "var(--muted)", marginTop: 0 }}>{visCmp.note}</p>
                  <div className="metrics" style={{ marginBottom: 12 }}>
                    <div className="metric"><div className="metric-label">Pages Compared</div><div className="metric-val">{visCmp.pages_compared}</div></div>
                    <div className="metric"><div className="metric-label">Avg Structural Similarity</div><div className="metric-val">{((visCmp.avg_structural_similarity ?? 0) * 100).toFixed(1)}%</div></div>
                    <div className="metric"><div className="metric-label">Unexpected Blank Pages</div><div className="metric-val">{visCmp.unexpected_blank_pages?.length ?? 0}</div></div>
                  </div>
                </>
              )}
            </section>

            <section className="card">
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", flexWrap: "wrap", gap: 8, marginBottom: 12 }}>
                <h2 style={{ margin: 0 }}>
                  <FileCheck2 size={14} style={{ verticalAlign: "middle", marginRight: 6 }} />
                  Validation Rules ({selectedModule === "ALL" ? "All Modules" : selectedModule})
                </h2>
                <div className="nav-tabs">
                  {(["ALL", "CRITICAL", "HIGH", "MEDIUM", "LOW"] as const).map((sev) => (
                    <button
                      key={sev}
                      type="button"
                      className={`nav-tab ${severityFilter === sev ? "active" : ""}`}
                      style={{ padding: "4px 10px", fontSize: 12 }}
                      onClick={() => setSeverityFilter(sev)}
                    >
                      {sev}
                    </button>
                  ))}
                </div>
              </div>

              <table className="table">
                <thead>
                  <tr><th>Module</th><th>Rule</th><th>Check</th><th>Page(s)</th><th>Severity</th><th>Status</th><th>Details</th></tr>
                </thead>
                <tbody>
                  {filteredRules.map((r) => (
                    <tr key={r.rule_id}>
                      <td><code>{r.module_id}</code></td>
                      <td><code>{r.rule_id}</code></td>
                      <td><strong>{r.name}</strong></td>
                      <td><span className="pill">{r.page_label || "All"}</span></td>
                      <td>{r.severity}</td>
                      <td>
                        <span className={`badge ${r.status === "PASS" ? "badge-ok" : r.status === "WARNING" ? "badge-warn" : "badge-fail"}`}>
                          {r.status}
                        </span>
                      </td>
                      <td>{r.detail}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </section>

            {report.page_report && report.page_report.length > 0 && (
              <section className="card">
                <h2>Page-by-Page Validation Report</h2>
                <table className="table">
                  <thead>
                    <tr>
                      <th>Page</th>
                      <th>PDF Words</th>
                      <th>Word Recall</th>
                      <th>Missing Paras</th>
                      <th>Overset</th>
                      <th>Geometry</th>
                      <th>Visual Sim</th>
                      <th>Status</th>
                      <th>Issues</th>
                    </tr>
                  </thead>
                  <tbody>
                    {report.page_report.map((row) => (
                      <tr key={row.page}>
                        <td><strong>Page {row.page}</strong></td>
                        <td>{row.pdf_word_count}</td>
                        <td>{(row.word_recall * 100).toFixed(1)}%</td>
                        <td>{row.missing_paragraphs_count}</td>
                        <td>{row.overset_issue ? "Yes" : "No"}</td>
                        <td>{row.geometry_issue ? "Issue" : "OK"}</td>
                        <td>{row.visual_similarity != null ? `${(row.visual_similarity * 100).toFixed(1)}%` : "—"}</td>
                        <td>
                          <span className={`badge ${row.status === "PASS" ? "badge-ok" : row.status === "WARNING" ? "badge-warn" : "badge-fail"}`}>
                            {row.status}
                          </span>
                        </td>
                        <td>{row.issues.length > 0 ? row.issues.join("; ") : "No issues"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </section>
            )}
          </>
        )}
      </div>
    </div>
  );
}
