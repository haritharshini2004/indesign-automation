import React, { useEffect, useState } from "react";
import { BookOpen, CheckCircle2, Download, FileText, Layers, Loader2, Play, RefreshCw, ShieldCheck } from "lucide-react";
import TgAutomationPage from "./TgAutomationPage";
import ValidationPage from "./ValidationPage";

interface JobSummary {
  id: string;
  pdf_filename: string;
  template_filename: string;
  status: string;
  current_stage: string;
  progress: number;
  error_message?: string | null;
  created_at: string;
}

interface ReviewQueueItem {
  page: number;
  block_id: string;
  role: string;
  text_preview: string;
  assigned_default_style: string;
  best_score: number;
  reason: string;
}

interface PageReportRow {
  pdf_page: number;
  indd_page: number;
  layout_id: string;
  blocks: number;
  mapped_exact: number;
  mapped_scored: number;
  needs_style: number;
  text_sim: number;
  tables_ok: boolean;
  math_ok: boolean;
  status: string;
}

interface JobDetail extends JobSummary {
  report_json?: {
    document_mode?: string;
    indd_generated?: boolean;
    indd_status?: string;
    indd_message?: string;
    style_matching?: {
      style_coverage_ratio: number;
      font_substitutions: { source_font: string; target_font: string; reason: string }[];
      fallback_blocks_count: number;
      review_queue_count?: number;
      review_queue?: ReviewQueueItem[];
    };
    quality_checks?: {
      text_word_recall: number;
      text_completeness_pass?: boolean;
      expected_images: number;
      placed_images: number;
      expected_tables: number;
      expected_table_cells: number;
      reconstructed_table_cells: number;
      expected_equations?: number;
      local_overrides_count?: number;
      created_styles_count?: number;
      style_compliance_pass?: boolean;
      page_dimensions_match_template: boolean;
      metadata_clean: boolean;
    };
    page_report?: PageReportRow[];
    warnings?: string[];
  } | null;
  available_files: string[];
  preview_pages: string[];
}

const STAGE_LABELS: Record<string, string> = {
  queued: "Queued — waiting to start",
  starting: "Initializing pipeline",
  stage_1_extract_pdf: "Stage 1: Extracting PDF text, images & tables",
  stage_1_clean_stream: "Stage 1: Cleaning artifacts & building content stream",
  stage_1_analyze_pdf: "Stage 1: Analyzing PDF content & layout",
  stage_2_export_indd_template: "Stage 2: Converting .indd template to .idml copy via InDesign",
  stage_2_analyze_template: "Stage 2: Indexing template styles, swatches & hashes",
  stage_2_build_catalog: "Stage 2: Building template style catalog",
  stage_3_match_layouts: "Stage 3: Matching PDF pages to template spreads",
  stage_3_match_styles: "Stage 3: Mapping content blocks to template styles",
  stage_3_match_content: "Stage 3: Matching content to template styles",
  stage_4_build_idml: "Stage 4: Cloning template & building IDML package",
  stage_4_export_indd_pdf: "Stage 4: Generating native .indd & preview PDF",
  stage_4_generate_document: "Stage 4: Reconstructing IDML, PDF & INDD",
  stage_5_quality_assurance: "Stage 5: Running quality assurance & visual diff",
  completed: "Completed",
  failed: "Failed",
};

function formatDuration(totalSec: number): string {
  const sec = Math.max(0, Math.round(totalSec));
  const mins = Math.floor(sec / 60);
  const rem = sec % 60;
  return mins > 0 ? `${mins}m ${rem}s` : `${rem}s`;
}

function parseUtcMs(iso: string): number {
  const hasTz = /(?:Z|[+-]\d{2}:\d{2})$/.test(iso);
  return new Date(hasTz ? iso : `${iso}Z`).getTime();
}

export default function App() {
  const [pathname, setPathname] = useState<string>(() => window.location.pathname);
  const [pdfFile, setPdfFile] = useState<File | null>(null);
  const [templateFile, setTemplateFile] = useState<File | null>(null);
  const [documentMode, setDocumentMode] = useState<"auto" | "se" | "tg">("auto");
  const [submitting, setSubmitting] = useState(false);
  const [downloadingFile, setDownloadingFile] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [jobs, setJobs] = useState<JobSummary[]>([]);
  const [selectedJobId, setSelectedJobId] = useState<string | null>(null);
  const [selectedJob, setSelectedJob] = useState<JobDetail | null>(null);

  const fetchJobs = async () => {
    try {
      const res = await fetch("/api/jobs");
      if (res.ok) {
        const data: JobSummary[] = await res.json();
        setJobs(data);
        if (!selectedJobId && data.length > 0) {
          setSelectedJobId(data[0].id);
        }
      }
    } catch {
      // Backend may not be running yet
    }
  };

  const fetchJobDetail = async (id: string) => {
    try {
      const res = await fetch(`/api/jobs/${id}`);
      if (res.ok) {
        const data: JobDetail = await res.json();
        setSelectedJob(data);
      }
    } catch {
      // ignore
    }
  };

  useEffect(() => {
    const onPopState = () => setPathname(window.location.pathname);
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, []);

  const navigate = (to: string) => {
    if (window.location.pathname !== to) {
      window.history.pushState({}, "", to);
      setPathname(to);
    }
  };

  useEffect(() => {
    fetchJobs();
  }, []);

  useEffect(() => {
    if (!selectedJobId) return;
    fetchJobDetail(selectedJobId);
  }, [selectedJobId]);

  const hasActiveJob =
    selectedJob?.status === "queued" ||
    selectedJob?.status === "processing" ||
    jobs.some((j) => j.status === "queued" || j.status === "processing");

  useEffect(() => {
    if (!selectedJobId || !hasActiveJob) return;
    const timer = setInterval(() => {
      fetchJobs();
      fetchJobDetail(selectedJobId);
    }, 2000);
    return () => clearInterval(timer);
  }, [selectedJobId, hasActiveJob]);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!pdfFile || !templateFile) {
      setError("Please select both a PDF document and an InDesign template (.indt, .indd, or .idml).");
      return;
    }
    setError(null);
    setSubmitting(true);
    try {
      const form = new FormData();
      form.append("pdf_file", pdfFile);
      form.append("template_file", templateFile);
      form.append("document_mode", documentMode);
      const res = await fetch("/api/jobs", { method: "POST", body: form });
      if (!res.ok) {
        const err = await res.json().catch(() => ({ detail: "Upload failed" }));
        throw new Error(err.detail || "Upload failed");
      }
      const created: JobSummary = await res.json();
      setSelectedJobId(created.id);
      await fetchJobs();
      await fetchJobDetail(created.id);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Failed to start job");
    } finally {
      setSubmitting(false);
    }
  };

  const handleDownload = async (jobId: string, fname: string) => {
    setDownloadingFile(fname);
    try {
      const res = await fetch(`/api/jobs/${jobId}/files/${fname}`);
      if (!res.ok) {
        throw new Error(`Failed to download ${fname}`);
      }
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = fname;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Download failed");
    } finally {
      setDownloadingFile(null);
    }
  };

  const report = selectedJob?.report_json;
  const qa = report?.quality_checks;
  const isValidationRoute = pathname === "/validation" || pathname.startsWith("/validation/");
  const isTgRoute = pathname === "/tg" || pathname.startsWith("/tg/");

  return (
    <div className="layout">
      <header className="header">
        <div>
          <h1>PDF-to-InDesign Reconstruction Studio</h1>
          <p>Reconstruct PDF content into native editable InDesign documents using your template styles — with zero output metadata.</p>
        </div>
        <div className="nav-tabs">
          <button
            type="button"
            className={`nav-tab ${!isValidationRoute && !isTgRoute ? "active" : ""}`}
            onClick={() => navigate("/")}
          >
            <Layers size={14} /> Reconstruction
          </button>
          <button
            type="button"
            className={`nav-tab ${isTgRoute ? "active" : ""}`}
            onClick={() => navigate("/tg")}
          >
            <BookOpen size={14} /> TG Automation
          </button>
          <button
            type="button"
            className={`nav-tab ${isValidationRoute ? "active" : ""}`}
            onClick={() => navigate("/validation")}
          >
            <ShieldCheck size={14} /> Validation
          </button>
          {!isValidationRoute && !isTgRoute && (
            <button className="btn btn-secondary" onClick={fetchJobs}>
              <RefreshCw size={14} /> Refresh
            </button>
          )}
        </div>
      </header>

      {isTgRoute ? (
        <TgAutomationPage />
      ) : isValidationRoute ? (
        <ValidationPage />
      ) : (
      <div className="grid">
        <div>
          <section className="card">
            <h2>New Reconstruction</h2>
            <form onSubmit={handleSubmit}>
              <div className="field">
                <label>1. Source PDF Document (.pdf)</label>
                <input
                  className="file-input"
                  type="file"
                  accept=".pdf"
                  onChange={(e) => setPdfFile(e.target.files?.[0] ?? null)}
                />
              </div>
              <div className="field">
                <label>2. InDesign Template (.indt, .indd, .idml)</label>
                <input
                  className="file-input"
                  type="file"
                  accept=".indt,.indd,.idml"
                  onChange={(e) => setTemplateFile(e.target.files?.[0] ?? null)}
                />
              </div>
              <div className="field">
                <label>3. Document Type / Layout Mode</label>
                <select
                  className="file-input"
                  value={documentMode}
                  onChange={(e) => setDocumentMode(e.target.value as "auto" | "se" | "tg")}
                >
                  <option value="auto">Auto-detect (SE vs TG from filename)</option>
                  <option value="se">SE — Preserve PDF Positions + Template Styles</option>
                  <option value="tg">TG — Reflow into Template Structure + Styles</option>
                </select>
              </div>
              {error && <p style={{ color: "#b83a2d", fontSize: 13 }}>{error}</p>}
              <button className="btn btn-primary" type="submit" disabled={submitting}>
                <Play size={15} /> {submitting ? "Uploading..." : "Reconstruct Document"}
              </button>
            </form>
          </section>

          <section className="card">
            <h2>Recent Jobs (Last 10)</h2>
            {jobs.length === 0 && <p style={{ fontSize: 13, color: "var(--muted)" }}>No conversion jobs yet.</p>}
            {jobs.map((j) => (
              <div
                key={j.id}
                className={`job-item ${j.id === selectedJobId ? "active" : ""}`}
                onClick={() => setSelectedJobId(j.id)}
              >
                <div className="job-title">{j.pdf_filename}</div>
                <div className="job-meta">
                  <span>{j.template_filename}</span>
                  <span>{j.status} ({j.progress}%)</span>
                </div>
              </div>
            ))}
          </section>
        </div>

        <div>
          {!selectedJob ? (
            <section className="card">
              <p style={{ color: "var(--muted)", margin: 0 }}>
                Upload a PDF and an InDesign template to begin reconstruction.
              </p>
            </section>
          ) : (
            <>
              <section className="card">
                <h2>Pipeline Status</h2>
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                  <strong>{STAGE_LABELS[selectedJob.current_stage] || selectedJob.current_stage}</strong>
                  <span>{selectedJob.progress}%</span>
                </div>
                <div className="progress-bar">
                  <div className="progress-fill" style={{ width: `${selectedJob.progress}%` }} />
                </div>
                {(selectedJob.status === "processing" || selectedJob.status === "queued") && (() => {
                  const createdMs = parseUtcMs(selectedJob.created_at);
                  const elapsedSec = Math.max(1, (Date.now() - createdMs) / 1000);
                  const pct = selectedJob.progress;
                  const remSec = pct > 0 && pct < 100 ? (elapsedSec * (100 - pct)) / pct : null;
                  const etaStr = remSec !== null ? new Date(Date.now() + remSec * 1000).toLocaleTimeString() : null;
                  return (
                    <div style={{ fontSize: 12, color: "var(--muted)", marginTop: 6 }}>
                      Elapsed: {formatDuration(elapsedSec)}
                      {remSec !== null && etaStr ? ` · Est. remaining: ~${formatDuration(remSec)} (Est. finish: ${etaStr})` : " · Calculating ETA..."}
                    </div>
                  );
                })()}
                {selectedJob.error_message && (
                  <p style={{ color: "#b83a2d", fontSize: 13, marginTop: 8 }}>{selectedJob.error_message}</p>
                )}
              </section>

              {selectedJob.status === "completed" && report && (
                <>
                  <section className="card">
                    <h2>Output Artifacts</h2>
                    <div className="downloads">
                      {selectedJob.available_files.map((fname) => {
                        const isDownloading = downloadingFile === fname;
                        const appHint =
                          fname === "final_document.idml"
                            ? " (InDesign)"
                            : fname === "final_document.pdf"
                              ? " (PDF Viewer)"
                              : fname === "final_document.indd"
                                ? " (InDesign)"
                                : "";
                        return (
                          <button
                            key={fname}
                            type="button"
                            className="btn btn-secondary"
                            disabled={isDownloading}
                            onClick={() => handleDownload(selectedJob.id, fname)}
                          >
                            {isDownloading ? <Loader2 size={14} className="spin" /> : <Download size={14} />}
                            {isDownloading ? `Downloading ${fname}...` : `${fname}${appHint}`}
                          </button>
                        );
                      })}
                    </div>
                    <div style={{ display: "flex", gap: 10, flexWrap: "wrap" }}>
                      {qa?.metadata_clean && (
                        <span className="badge badge-ok">
                          <CheckCircle2 size={12} style={{ verticalAlign: "middle", marginRight: 4 }} />
                          Clean Output: Zero Automation Metadata
                        </span>
                      )}
                      {report.indd_generated ? (
                        <span className="badge badge-ok">Native .INDD Generated</span>
                      ) : (
                        <span className="badge badge-warn">
                          .IDML &amp; .PDF Ready (.INDD requires local Adobe InDesign host)
                        </span>
                      )}
                    </div>
                  </section>

                  <section className="card">
                    <h2>Content, Order &amp; Style Validation</h2>
                    <div className="metrics">
                      <div className="metric">
                        <div className="metric-label">Text Completeness</div>
                        <div className="metric-val">{((qa?.text_word_recall ?? 0) * 100).toFixed(1)}%</div>
                      </div>
                      <div className="metric">
                        <div className="metric-label">Local Overrides</div>
                        <div className="metric-val">{qa?.local_overrides_count ?? 0}</div>
                      </div>
                      <div className="metric">
                        <div className="metric-label">Created Styles</div>
                        <div className="metric-val">{qa?.created_styles_count ?? 0}</div>
                      </div>
                      <div className="metric">
                        <div className="metric-label">NEEDS_STYLE Queue</div>
                        <div className="metric-val">{report.style_matching?.review_queue_count ?? 0}</div>
                      </div>
                      <div className="metric">
                        <div className="metric-label">Images Placed</div>
                        <div className="metric-val">
                          {qa?.placed_images ?? 0} / {qa?.expected_images ?? 0}
                        </div>
                      </div>
                      <div className="metric">
                        <div className="metric-label">Table Cells</div>
                        <div className="metric-val">
                          {qa?.reconstructed_table_cells ?? 0} / {qa?.expected_table_cells ?? 0}
                        </div>
                      </div>
                    </div>

                    {report.page_report && report.page_report.length > 0 && (
                      <div style={{ marginBottom: 16, overflowX: "auto" }}>
                        <h3 style={{ fontSize: 13, margin: "0 0 8px" }}>Page Report</h3>
                        <table className="table">
                          <thead>
                            <tr>
                              <th>PDF</th>
                              <th>INDD</th>
                              <th>Layout</th>
                              <th>Blocks</th>
                              <th>Exact</th>
                              <th>Scored</th>
                              <th>NEEDS_STYLE</th>
                              <th>Text Sim</th>
                              <th>Tables</th>
                              <th>Status</th>
                            </tr>
                          </thead>
                          <tbody>
                            {report.page_report.map((row) => (
                              <tr key={row.pdf_page}>
                                <td>{row.pdf_page}</td>
                                <td>{row.indd_page}</td>
                                <td>{row.layout_id}</td>
                                <td>{row.blocks}</td>
                                <td>{row.mapped_exact}</td>
                                <td>{row.mapped_scored}</td>
                                <td>{row.needs_style}</td>
                                <td>{(row.text_sim * 100).toFixed(1)}%</td>
                                <td>{row.tables_ok ? "OK" : "Check"}</td>
                                <td>
                                  <span className={`badge ${row.status === "PASS" ? "badge-ok" : "badge-warn"}`}>
                                    {row.status}
                                  </span>
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    )}

                    {report.style_matching?.review_queue && report.style_matching.review_queue.length > 0 && (
                      <div style={{ marginBottom: 16 }}>
                        <h3 style={{ fontSize: 13, margin: "0 0 8px" }}>Review Queue (NEEDS_STYLE)</h3>
                        <table className="table">
                          <thead>
                            <tr>
                              <th>Page</th>
                              <th>Block</th>
                              <th>Preview</th>
                              <th>Default Style</th>
                              <th>Score</th>
                            </tr>
                          </thead>
                          <tbody>
                            {report.style_matching.review_queue.map((rq) => (
                              <tr key={rq.block_id}>
                                <td>{rq.page}</td>
                                <td>{rq.role}</td>
                                <td>{rq.text_preview}</td>
                                <td>{rq.assigned_default_style}</td>
                                <td>{rq.best_score.toFixed(2)}</td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    )}

                    {report.style_matching && report.style_matching.font_substitutions.length > 0 && (
                      <div style={{ marginBottom: 16 }}>
                        <h3 style={{ fontSize: 13, margin: "0 0 8px" }}>
                          <Layers size={14} style={{ verticalAlign: "middle", marginRight: 6 }} />
                          Explicit Font Substitutions
                        </h3>
                        <table className="table">
                          <thead>
                            <tr>
                              <th>Source PDF Font</th>
                              <th>Template Font</th>
                            </tr>
                          </thead>
                          <tbody>
                            {report.style_matching.font_substitutions.map((fs, i) => (
                              <tr key={i}>
                                <td>{fs.source_font}</td>
                                <td>{fs.target_font}</td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    )}

                    {report.warnings && report.warnings.length > 0 && (
                      <div>
                        <h3 style={{ fontSize: 13, margin: "0 0 8px" }}>
                          <FileText size={14} style={{ verticalAlign: "middle", marginRight: 6 }} />
                          Notes &amp; Warnings
                        </h3>
                        <ul className="warning-list">
                          {report.warnings.map((w, idx) => (
                            <li key={idx}>{w}</li>
                          ))}
                        </ul>
                      </div>
                    )}
                  </section>

                  {selectedJob.preview_pages.length > 0 && (
                    <section className="card">
                      <h2>Template Reconstruction Preview (Original Left vs Template Output Right)</h2>
                      <div className="preview-grid">
                        {selectedJob.preview_pages.map((p, idx) => (
                          <div className="preview-card" key={p}>
                            <div className="preview-card-header">
                              <span>Page {idx + 1}</span>
                            </div>
                            <img src={`/api/jobs/${selectedJob.id}/previews/${p}`} alt={`Page ${idx + 1} comparison`} />
                          </div>
                        ))}
                      </div>
                    </section>
                  )}
                </>
              )}
            </>
          )}
        </div>
      </div>
      )}
    </div>
  );
}
