import React, { useEffect, useState } from "react";
import {
  AlertTriangle,
  BookOpen,
  CheckCircle2,
  Download,
  FileText,
  Loader2,
  Play,
  RefreshCw,
  ShieldCheck,
  XCircle,
} from "lucide-react";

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

interface TGRuleResult {
  rule_id: string;
  name: string;
  passed: boolean;
  severity: string;
  status: string;
  page: number;
  block_id: string;
  message: string;
}

interface TGJobDetail extends JobSummary {
  report_json?: {
    document_mode?: string;
    template_cloned_from_idml?: boolean;
    indd_generated?: boolean;
    tg_profile?: {
      id: string;
      label: string;
      resolved_styles?: Record<string, string | null>;
    };
    tg_inputs?: { filename: string; start_page: number; end_page: number; page_count: number }[];
    tg_normalizations?: {
      applied: boolean;
      count: number;
      changes: { rule: string; page: number; block_id: string; detail: string }[];
    };
    tg_unit_summary?: {
      sections: number;
      lessons: number;
      materials_rows: number;
      digital_only_removed: string[];
    };
    tg_validation?: {
      passed: boolean;
      fail_count: number;
      warn_count: number;
      review_count: number;
      rules: TGRuleResult[];
      client_qc?: { id: string; requirement: string; status: string; detail: string }[];
    };
    quality_checks?: {
      text_word_recall: number;
      local_overrides_count?: number;
      created_styles_count?: number;
      page_dimensions_match_template: boolean;
      byte_identical_pass?: boolean;
    };
  } | null;
  available_files: string[];
  preview_pages: string[];
}

interface GlobalRuleMeta {
  name: string;
  severity: string;
  status: string;
}

export default function TgAutomationPage() {
  const [inputFiles, setInputFiles] = useState<File[]>([]);
  const [templateFile, setTemplateFile] = useState<File | null>(null);
  const [tgProfile, setTgProfile] = useState<string>("auto");
  const [applyTgRules, setApplyTgRules] = useState<boolean>(true);
  const [sortInputs, setSortInputs] = useState<boolean>(true);
  const [submitting, setSubmitting] = useState(false);
  const [downloadingFile, setDownloadingFile] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [job, setJob] = useState<TGJobDetail | null>(null);
  const [globalRules, setGlobalRules] = useState<Record<string, GlobalRuleMeta>>({});
  const [showRuleList, setShowRuleList] = useState(false);

  useEffect(() => {
    fetch("/api/tg/rules")
      .then((r) => (r.ok ? r.json() : null))
      .then((data) => {
        if (data?.rules) setGlobalRules(data.rules);
      })
      .catch(() => {});
  }, []);

  const isActive = job?.status === "queued" || job?.status === "processing";

  const refreshJob = async (id: string) => {
    try {
      const res = await fetch(`/api/jobs/${id}`);
      if (res.ok) {
        setJob(await res.json());
      }
    } catch {
      // ignore transient poll errors
    }
  };

  useEffect(() => {
    if (!job?.id || !isActive) return;
    const timer = setInterval(() => refreshJob(job.id), 2000);
    return () => clearInterval(timer);
  }, [job?.id, isActive]);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (inputFiles.length === 0 || !templateFile) {
      setError("Please select one or more TG PDF/DOCX inputs and an InDesign template (.indt, .indd, or .idml).");
      return;
    }
    setError(null);
    setSubmitting(true);
    try {
      const form = new FormData();
      inputFiles.forEach((f) => form.append("input_files", f));
      form.append("template_file", templateFile);
      form.append("tg_profile", tgProfile);
      form.append("apply_tg_rules", String(applyTgRules));
      form.append("sort_inputs", String(sortInputs));

      const res = await fetch("/api/tg/jobs", { method: "POST", body: form });
      if (!res.ok) {
        const err = await res.json().catch(() => ({ detail: "TG job submission failed" }));
        throw new Error(err.detail || "TG job submission failed");
      }
      const created: JobSummary = await res.json();
      await refreshJob(created.id);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Failed to start TG automation job");
    } finally {
      setSubmitting(false);
    }
  };

  const handleDownload = async (fname: string) => {
    if (!job) return;
    setDownloadingFile(fname);
    try {
      const res = await fetch(`/api/jobs/${job.id}/files/${fname}`);
      if (!res.ok) throw new Error(`Failed to download ${fname}`);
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

  const report = job?.report_json;
  const tgVal = report?.tg_validation;

  return (
    <div className="grid">
      <div>
        <section className="card">
          <h2>
            <BookOpen size={18} style={{ verticalAlign: "middle", marginRight: 6 }} />
            TG InDesign Automation
          </h2>
          <p className="muted" style={{ marginTop: 0 }}>
            Upload lesson PDFs or Word manuscripts along with a TG InDesign template to generate a template-preserved
            IDML/INDD/PDF validated against the global TG-01 to TG-30 ruleset.
          </p>

          <form onSubmit={handleSubmit}>
            <div className="field">
              <label>1. TG Input Documents (.pdf or .docx — single or multiple)</label>
              <input
                className="file-input"
                type="file"
                accept=".pdf,.docx"
                multiple
                onChange={(e) => setInputFiles(Array.from(e.target.files ?? []))}
              />
              {inputFiles.length > 0 && (
                <div className="muted" style={{ marginTop: 6, fontSize: 12 }}>
                  {inputFiles.length} file{inputFiles.length > 1 ? "s" : ""} selected:{" "}
                  {inputFiles.map((f) => f.name).join(", ")}
                </div>
              )}
            </div>

            <div className="field">
              <label>2. TG InDesign Template (.indt, .indd, .idml)</label>
              <input
                className="file-input"
                type="file"
                accept=".indt,.indd,.idml"
                onChange={(e) => setTemplateFile(e.target.files?.[0] ?? null)}
              />
            </div>

            <div className="field">
              <label>3. TG Template Profile</label>
              <select className="file-input" value={tgProfile} onChange={(e) => setTgProfile(e.target.value)}>
                <option value="auto">Auto-Detect from Template Styles (Recommended)</option>
                <option value="tx_im_te">TX IM Teacher Edition (Kiddom_*)</option>
                <option value="ga_im_tg">GA IM Teacher Guide (Master KDM_TG_IM)</option>
                <option value="ca_el_tg">CA EL Teacher Guide (KDM_EL_TG)</option>
                <option value="generic_tg">Generic Teacher Guide</option>
              </select>
            </div>

            <div className="field" style={{ display: "flex", flexDirection: "column", gap: 6 }}>
              <label style={{ display: "flex", alignItems: "center", gap: 8, cursor: "pointer" }}>
                <input
                  type="checkbox"
                  checked={applyTgRules}
                  onChange={(e) => setApplyTgRules(e.target.checked)}
                />
                Apply TG editorial rules (Warm-Up / Cool-Down / Student-Facing Task, digital-only removal, Lesson Synthesis 5 min)
              </label>
              <label style={{ display: "flex", alignItems: "center", gap: 8, cursor: "pointer" }}>
                <input
                  type="checkbox"
                  checked={sortInputs}
                  onChange={(e) => setSortInputs(e.target.checked)}
                />
                Sort multiple input files naturally by filename (01_, 02_, ...)
              </label>
            </div>

            {error && <div className="alert alert-error">{error}</div>}

            <button className="btn btn-primary" type="submit" disabled={submitting}>
              {submitting ? <Loader2 size={15} className="spin" /> : <Play size={15} />}
              {submitting ? "Starting TG Automation..." : "Generate TG InDesign Package"}
            </button>
          </form>
        </section>

        <section className="card" style={{ marginTop: 16 }}>
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
            <h3 style={{ margin: 0 }}>
              <ShieldCheck size={16} style={{ verticalAlign: "middle", marginRight: 6 }} />
              Global TG Rules ({Object.keys(globalRules).length})
            </h3>
            <button
              type="button"
              className="btn btn-secondary"
              onClick={() => setShowRuleList((v) => !v)}
            >
              {showRuleList ? "Hide Rules" : "View TG-01..TG-30"}
            </button>
          </div>
          {showRuleList && (
            <div className="table-wrap" style={{ marginTop: 12, maxHeight: 320, overflowY: "auto" }}>
              <table>
                <thead>
                  <tr>
                    <th>Rule</th>
                    <th>Requirement</th>
                    <th>Severity</th>
                  </tr>
                </thead>
                <tbody>
                  {Object.entries(globalRules).map(([id, meta]) => (
                    <tr key={id}>
                      <td><strong>{id}</strong></td>
                      <td>{meta.name}</td>
                      <td>
                        <span className={`badge ${meta.status === "pending_confirmation" ? "badge-warn" : ""}`}>
                          {meta.status === "pending_confirmation" ? "WARN (pending)" : meta.severity}
                        </span>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      </div>

      <div>
        {!job ? (
          <section className="card">
            <h2>TG Automation Output &amp; Global Validation</h2>
            <p className="muted">
              Submit your TG input PDFs/DOCX and template on the left to build a template-preserved IDML/INDD/PDF and
              inspect the TG-01 to TG-30 global validation report.
            </p>
          </section>
        ) : (
          <section className="card">
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 12 }}>
              <div>
                <h2 style={{ margin: 0 }}>{job.pdf_filename}</h2>
                <div className="muted" style={{ fontSize: 12 }}>
                  Template: {job.template_filename} &bull; Status: <strong>{job.status}</strong> ({job.progress}%)
                </div>
              </div>
              <button className="btn btn-secondary" onClick={() => refreshJob(job.id)}>
                <RefreshCw size={14} /> Refresh
              </button>
            </div>

            {isActive && (
              <div className="alert" style={{ marginTop: 12 }}>
                <Loader2 size={15} className="spin" style={{ marginRight: 6 }} />
                Running stage: <code>{job.current_stage}</code>
              </div>
            )}

            {job.status === "failed" && job.error_message && (
              <div className="alert alert-error" style={{ marginTop: 12 }}>
                {job.error_message}
              </div>
            )}

            {job.available_files.length > 0 && (
              <div style={{ display: "flex", flexWrap: "wrap", gap: 8, marginTop: 14 }}>
                {job.available_files.map((fname) => (
                  <button
                    key={fname}
                    className="btn btn-secondary"
                    disabled={downloadingFile === fname}
                    onClick={() => handleDownload(fname)}
                  >
                    <Download size={14} /> {downloadingFile === fname ? "Downloading..." : fname}
                  </button>
                ))}
              </div>
            )}

            {report && (
              <>
                <div className="stats-grid" style={{ marginTop: 16 }}>
                  <div className="stat-box">
                    <div className="stat-label">TG Profile</div>
                    <div className="stat-value" style={{ fontSize: 15 }}>
                      {report.tg_profile?.label || "Generic TG"}
                    </div>
                  </div>
                  <div className="stat-box">
                    <div className="stat-label">Template Preserved</div>
                    <div className="stat-value" style={{ fontSize: 15 }}>
                      {report.template_cloned_from_idml ? "Yes (IDML Clone)" : "Partial"}
                    </div>
                  </div>
                  <div className="stat-box">
                    <div className="stat-label">Normalizations</div>
                    <div className="stat-value">{report.tg_normalizations?.count ?? 0}</div>
                  </div>
                  <div className="stat-box">
                    <div className="stat-label">Word Recall</div>
                    <div className="stat-value">
                      {Math.round((report.quality_checks?.text_word_recall ?? 0) * 100)}%
                    </div>
                  </div>
                </div>

                {report.tg_inputs && report.tg_inputs.length > 0 && (
                  <div style={{ marginTop: 14 }}>
                    <h3 style={{ marginBottom: 6 }}>
                      <FileText size={15} style={{ verticalAlign: "middle", marginRight: 6 }} />
                      Merged Source Inputs ({report.tg_inputs.length})
                    </h3>
                    <div className="muted" style={{ fontSize: 12 }}>
                      {report.tg_inputs
                        .map((inp) => `${inp.filename} (pp. ${inp.start_page}-${inp.end_page})`)
                        .join(" • ")}
                    </div>
                  </div>
                )}

                {tgVal && (
                  <div style={{ marginTop: 18 }}>
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                      <h3 style={{ margin: 0 }}>Global TG Validation (TG-01 to TG-30)</h3>
                      <div style={{ display: "flex", gap: 8 }}>
                        <span className={`badge ${tgVal.passed ? "badge-pass" : "badge-fail"}`}>
                          {tgVal.passed ? "PASSED" : `${tgVal.fail_count} FAILED`}
                        </span>
                        {tgVal.warn_count > 0 && <span className="badge badge-warn">{tgVal.warn_count} WARN</span>}
                        {tgVal.review_count > 0 && <span className="badge">{tgVal.review_count} REVIEW</span>}
                      </div>
                    </div>

                    <div className="table-wrap" style={{ marginTop: 10, maxHeight: 420, overflowY: "auto" }}>
                      <table>
                        <thead>
                          <tr>
                            <th>Rule</th>
                            <th>Status</th>
                            <th>Page</th>
                            <th>Detail</th>
                          </tr>
                        </thead>
                        <tbody>
                          {tgVal.rules.map((r) => (
                            <tr key={r.rule_id}>
                              <td><strong>{r.rule_id}</strong></td>
                              <td>
                                {r.passed ? (
                                  <span style={{ color: "#15803d", display: "inline-flex", alignItems: "center", gap: 4 }}>
                                    <CheckCircle2 size={14} /> PASS
                                  </span>
                                ) : r.severity === "WARN" || r.severity === "REVIEW" ? (
                                  <span style={{ color: "#b45309", display: "inline-flex", alignItems: "center", gap: 4 }}>
                                    <AlertTriangle size={14} /> {r.severity}
                                  </span>
                                ) : (
                                  <span style={{ color: "#b91c1c", display: "inline-flex", alignItems: "center", gap: 4 }}>
                                    <XCircle size={14} /> FAIL
                                  </span>
                                )}
                              </td>
                              <td>{r.page}</td>
                              <td>{r.message}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </div>
                )}
                {tgVal?.client_qc && (
                  <div style={{ marginTop: 18 }}>
                    <h3 style={{ margin: "0 0 10px" }}>Kiddom Content and Design QC</h3>
                    <div className="table-wrap" style={{ maxHeight: 360, overflowY: "auto" }}>
                      <table>
                        <thead>
                          <tr><th>Check</th><th>Status</th><th>Requirement</th><th>Detail</th></tr>
                        </thead>
                        <tbody>
                          {tgVal.client_qc.map((check) => (
                            <tr key={check.id}>
                              <td><strong>{check.id}</strong></td>
                              <td>{check.status.toUpperCase()}</td>
                              <td>{check.requirement}</td>
                              <td>{check.detail}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </div>
                )}
              </>
            )}
          </section>
        )}
      </div>
    </div>
  );
}
