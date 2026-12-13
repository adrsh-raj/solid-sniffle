import {EvidenceGuide,RowGuide,measure,seriesName} from "./EvidenceGuide";
import {Reading} from "./ResearchDisplay";
import { PlotExplanation } from "./ResearchActions";
import React, { useEffect, useMemo, useState } from "react";
import { api, downloadText, exportRowsCsv, fmtNum } from "../api";
import { EChartBox } from "./EChartBox";
import { OnlineEvidencePanel } from "./OnlineEvidencePanel";

type ResearchProps = {
  result: any;
  askExplain: any;
  askExplainLoading: boolean;
  onExplainWithQwen: () => void;
  onRerunOptions: (opts: { variant_overrides?: Record<string, string>; lag_days?: number; alignment?: string }) => void;
  onError: (msg: string) => void;
};

export function ResearchExplorerView({
  result,
  askExplain,
  askExplainLoading,
  onExplainWithQwen,
  onRerunOptions,
  onError,
}: ResearchProps) {
  const [subView, setSubView] = useState<"summary" | "chart" | "sources">("summary");
  const [activeTarget, setActiveTarget] = useState<string>(result.reconciliation?.primary_target || result.primary_targets?.[0] || "");
  const [selectedEdge, setSelectedEdge] = useState<any>(null);
  const [selectedObs, setSelectedObs] = useState<any>(null);
  const [sourceInspector, setSourceInspector] = useState<any>(null);
  const [page,setPage]=useState(0);
  const [evFilter, setEvFilter] = useState<"all" | "included" | "excluded">("all");
  const [webQuery, setWebQuery] = useState<string>(result.question || "");
  const [webRes, setWebRes] = useState<any>(null);
  const [webLoading, setWebLoading] = useState<boolean>(false);
  const [showFeedbackForm, setShowFeedbackForm] = useState<boolean>(false);
  const [fbClaim, setFbClaim] = useState<string>("");
  const [fbCorrection, setFbCorrection] = useState<string>("");
  const [fbCategory, setFbCategory] = useState<string>("entity_role");
  const [fbStatusMsg, setFbStatusMsg] = useState<string>("");
  const [learningState, setLearningState] = useState<any>(null);
  const [journalMsg, setJournalMsg] = useState<string>("");

  useEffect(() => {
    setSubView("summary");setEvFilter("all");setPage(0);
    setActiveTarget(result.reconciliation?.primary_target || result.primary_targets?.[0] || "");
    setSelectedEdge(null);
    setSelectedObs(null);
    setSourceInspector(null);
    setWebQuery(result.question || "");
    setJournalMsg("");
    setFbStatusMsg("");
  }, [result.run_id]);

  async function refreshLearning() {
    try {
      const l = await api<any>("market/research/learning");
      setLearningState(l);
    } catch {
      // ignore initial optional fetch failure
    }
  }

  useEffect(() => {
    refreshLearning();
  }, [result.run_id]);

  const scatterData = useMemo(() => {
    const byT = result.charts?.scatter_by_target || {};
    if (activeTarget && byT[activeTarget]) {
      return byT[activeTarget];
    }
    return result.charts?.scatter || null;
  }, [result, activeTarget]);

  const evidenceRows: any[] = useMemo(() => {
    const byT = result.charts?.scatter_by_target || {};
    let rows: any[] = [];
    if (activeTarget && byT[activeTarget]) {
      rows = [...(byT[activeTarget].points || []), ...(byT[activeTarget].excluded_observations || [])].sort((a, b) =>
        String(b.date || "").localeCompare(String(a.date || ""))
      );
    } else {
      rows = result.evidence_table || [];
    }
    if (evFilter === "all") return rows;
    return rows.filter((r) => r.status === evFilter);
  }, [result, activeTarget, evFilter]);

  const xName=seriesName(scatterData?.x_series_id||result.driver_id,"First series");
  const yName=seriesName(scatterData?.y_series_id||activeTarget,"Second series");
  const start=page*50;
  const visible=evidenceRows.slice(start,start+50);
  const scatterOption = useMemo(() => {
    const pts = scatterData?.points || [];
    if (!pts.length) return null;
    return {
      tooltip: {
        trigger: "item",
        formatter: (p: any) => {
          const row = pts[p.dataIndex];
          if (!row) return "";
          return (
            `<b>${row.date}</b><br/>` +
            `X (${scatterData.x_series_id}): ${fmtNum(row.x, 4)} ${row.x_unit}<br/>` +
            `Y (${scatterData.y_series_id}): ${fmtNum(row.y, 4)} ${row.y_unit}<br/>` +
            `Venue: ${row.x_venue} / ${row.y_venue}<br/>` +
            `Click dot to inspect provenance`
          );
        },
      },
      grid: { left: 58, right: 24, top: 28, bottom: 44 },
      xAxis: {
        type: "value",
        name: scatterData.x_label,
        nameLocation: "middle",
        nameGap: 26,
        splitLine: { lineStyle: { color: "#1e293b" } },
      },
      yAxis: {
        type: "value",
        name: scatterData.y_label,
        splitLine: { lineStyle: { color: "#1e293b" } },
      },
      series: [
        {
          type: "scatter",
          symbolSize: (val: any, params: any) => {
            const row = pts[params?.dataIndex];
            if (row && selectedObs?.date === row.date) return 14;
            return row?.outlier_rank && row.outlier_rank <= 2 ? 11 : 8;
          },
          data: pts.map((r: any) => [r.x, r.y]),
          itemStyle: {
            color: (params: any) => {
              const row = pts[params.dataIndex];
              if (row && selectedObs?.date === row.date) return "#f43f5e";
              if (row?.outlier_rank && row.outlier_rank <= 2) return "#fbbf24";
              return "#38bdf8";
            },
          },
        },
      ],
    };
  }, [scatterData, selectedObs]);

  const tsOption = useMemo(() => {
    const ts = result.charts?.timeseries;
    const dates = ts?.dates || [];
    const panels = ts?.panels || [];
    if (!dates.length || !panels.length) return null;
    const n = panels.length;
    const topPad = 8;
    const gapPct = 9;
    const eachH = Math.max(12, Math.floor((82 - (n - 1) * gapPct) / n));
    const grids = panels.map((_: any, i: number) => ({
      left: 70,
      right: 18,
      top: `${topPad + i * (eachH + gapPct)}%`,
      height: `${eachH}%`,
    }));
    const xAxes = panels.map((_: any, i: number) => ({
      type: "category",
      gridIndex: i,
      data: dates,
      axisLabel: { show: i === n - 1, fontSize: 10 },
    }));
    const yAxes = panels.map((p: any, i: number) => ({
      type: "value",
      gridIndex: i,
      name: `${p.series_id} [${String(p.unit || "").includes("%") ? "% ret" : String(p.unit || "")}]`,
      nameLocation: "end",
      nameGap: 5,
      nameTextStyle: { fontSize: 9.5, color: "#94a3b8", align: "left", padding: [0, 0, 0, -45] },
      splitNumber: 2,
      splitLine: { lineStyle: { color: "#1e293b" } },
      axisLabel: { fontSize: 9.5 },
    }));
    const palette = ["#fbbf24", "#38bdf8", "#34d399", "#f472b6", "#a78bfa"];
    const series = panels.map((p: any, i: number) => ({
      name: `${p.series_id} (${p.unit})`,
      type: p.series_id.includes("CASH") ? "bar" : "line",
      xAxisIndex: i,
      yAxisIndex: i,
      connectNulls: false,
      showSymbol: dates.length <= 60,
      symbolSize: 5,
      data: p.values,
      itemStyle: { color: palette[i % palette.length] },
      lineStyle: { color: palette[i % palette.length], width: 1.8 },
    }));
    return {
      tooltip: { trigger: "axis", axisPointer: { type: "cross" } },
      axisPointer: { link: [{ xAxisIndex: "all" }] },
      grid: grids,
      xAxis: xAxes,
      yAxis: yAxes,
      series,
    };
  }, [result.charts]);

  const inspection=React.useRef(0);
  useEffect(()=>{inspection.current++},[page,evFilter,activeTarget,result.run_id]);
  async function inspectObservation(obsRow: any) {
    const request=++inspection.current;
    setSourceInspector(null);
    setSelectedObs(obsRow);
    const sid = obsRow.status === "included" ? scatterData?.x_series_id || result.driver_id : result.driver_id;
    const tid = obsRow.status === "included" ? scatterData?.y_series_id || activeTarget : activeTarget;
    if (!sid || !obsRow.date) return;
    try {
      const [srcX, srcY] = await Promise.all([
        api<any>(`market/research/source-record?series_id=${encodeURIComponent(sid)}&date=${encodeURIComponent(obsRow.date)}`),
        tid
          ? api<any>(`market/research/source-record?series_id=${encodeURIComponent(tid)}&date=${encodeURIComponent(obsRow.target_date || obsRow.date)}`)
          : Promise.resolve(null),
      ]);
      if(request===inspection.current)setSourceInspector({ row: obsRow, x_record: srcX, y_record: srcY });
    } catch (e) {
      onError(String(e));
    }
  }

  async function runFindEvidence(overrideQ?: string) {
    const qText = (overrideQ ?? webQuery).trim();
    if (!qText) return;
    setWebLoading(true);
    try {
      const r = await api<any>("market/research/find-evidence", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ query: qText }),
      });
      setWebRes(r);
    } catch (e) {
      onError(String(e));
    } finally {
      setWebLoading(false);
    }
  }

  function exportReproducibleBundle() {
    const payload = {
      exported_at: new Date().toISOString(),
      question: result.question,
      reproducibility_spec: result.reproducibility_spec,
      selected_series: result.selected_series,
      coverage: result.coverage,
      hypotheses: result.hypotheses,
      target_analyses: result.target_analyses,
      gold_sensitivity: result.gold_sensitivity,
      feature_combinations: result.feature_combinations,
      limitations: result.limitations,
      evidence_rows: evidenceRows,
    };
    downloadText(`${result.run_id || "quantdesk_research"}.json`, JSON.stringify(payload, null, 2), "application/json;charset=utf-8");
  }

  function exportReconciledCsv() {
    if (!evidenceRows.length) return;
    exportRowsCsv(`${result.run_id || "quantdesk"}_evidence.csv`, evidenceRows);
  }

  async function saveToJournal() {
    try {
      await api("ic/journal", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title: `Research Explorer (${result.run_id}): ${String(result.question || "").slice(0, 72)}`,
          body: `${result.answer}\n\nSeries: ${(result.selected_series || []).join(", ")}\nLimitations: ${(result.limitations || []).join(" | ")}`,
          strategy_id: "research_explorer",
          run_ids: [result.run_id],
          tags: ["research-explorer", "f8", ...(result.selected_series || []).slice(0, 3)],
        }),
      });
      setJournalMsg(`Saved ${result.run_id} to IC Research Journal.`);
    } catch (e) {
      onError(String(e));
    }
  }

  async function submitUserFeedback(e: React.FormEvent) {
    e.preventDefault();
    if (!fbClaim.trim() || !fbCorrection.trim()) return;
    try {
      const res = await api<any>("market/research/learning/feedback", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          run_id: result.run_id,
          disputed_claim: fbClaim.trim(),
          expected_correction: fbCorrection.trim(),
          evidence_ref: `${result.run_id}:${activeTarget || "catalog"}`,
          category: fbCategory,
          question: result.question,
          model_version: askExplain?.model || "qwen3:4b",
        }),
      });
      setFbStatusMsg(`Submitted correction ${res.feedback_id} (state: ${res.review_state}, split: ${res.split}).`);
      setFbClaim("");
      setFbCorrection("");
      await refreshLearning();
    } catch (err) {
      onError(String(err));
    }
  }

  async function reviewFeedbackItem(fid: string, decision: "approved" | "rejected") {
    try {
      await api(`market/research/learning/feedback/${encodeURIComponent(fid)}/review`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ decision, reviewer_role: "analyst", review_notes: "Reviewed in F8 UI" }),
      });
      await refreshLearning();
    } catch (err) {
      onError(String(err));
    }
  }

  async function exportApprovedTraining() {
    try {
      const r = await api<any>("market/research/learning/export", { method: "POST" });
      setFbStatusMsg(
        `Exported ${r.exported_count} approved train example(s) (${r.file_path}). Excluded: pending=${r.excluded_pending}, rejected=${r.excluded_rejected}, held_out=${r.excluded_held_out}.`
      );
      await refreshLearning();
    } catch (err) {
      onError(String(err));
    }
  }

  async function runEvalBaseline() {
    try {
      const r = await api<any>("market/research/learning/eval-baseline", { method: "POST" });
      setFbStatusMsg(`Baseline eval ${r.eval_id}: ${r.passed_cases}/${r.total_cases} (${r.pass_rate_pct}%).`);
      await refreshLearning();
    } catch (err) {
      onError(String(err));
    }
  }

  // Deterministic non-overlapping SVG layout for Relationship Graph
  const graphLayout = useMemo(() => {
    const nodes: any[] = result.graph?.nodes || [];
    const edges: any[] = result.graph?.edges || [];
    const W = 760;
    const H = 260;
    const pos: Record<string, { x: number; y: number }> = {};
    const driver = result.driver_id;
    const others = nodes.filter((n) => n.id !== driver && n.id !== "EXT_UNTESTED_FACTOR" && n.id !== result.control_id);
    if (driver && nodes.some((n) => n.id === driver)) {
      pos[driver] = { x: 130, y: 148 };
    }
    if (nodes.some((n) => n.id === "EXT_UNTESTED_FACTOR")) {
      pos["EXT_UNTESTED_FACTOR"] = { x: 130, y: 36 };
    }
    if (result.control_id && nodes.some((n) => n.id === result.control_id)) {
      pos[result.control_id] = { x: 350, y: 228 };
    }
    others.forEach((n, idx) => {
      const span = Math.max(1, others.length - 1);
      const yPos = others.length === 1 ? 115 : 46 + (idx / span) * 140;
      pos[n.id] = { x: 625, y: yPos };
    });
    return { W, H, nodes, edges, pos };
  }, [result.graph, result.driver_id, result.control_id]);

  const variantChoices = result.variant_choices || {};
  const tAnalyses = result.target_analyses || {};
  const fourEvents = learningState?.four_distinct_events || {};
  const headlineMeta = result.headline_metadata || {};
  const calcDetails = result.calculation_details || {};

  return (
    <div className="stack-sm" style={{ marginTop: 8 }} data-testid="research-explorer-view">
      <EvidenceGuide key={result.run_id+activeTarget} points={scatterData?.points||[]} x={xName} y={yName}/>
      {/* 1. One-Click View Switcher (Answer · Chart · Sources) + Qwen & Export */}
      <div className="row-between" style={{ flexWrap: "wrap", gap: 6 }} data-testid="research-view-tabs">
        <div className="row-gap">
          <button
            type="button"
            className={subView === "summary" ? "btn-primary" : ""}
            data-testid="research-tab-summary-btn"
            onClick={() => setSubView("summary")}
          >
            Answer
          </button>
          <button
            type="button"
            className={subView === "chart" ? "btn-primary" : ""}
            data-testid="research-tab-chart-btn"
            onClick={() => setSubView("chart")}
          >
            Chart ({scatterData?.total_points_count ?? result.reconciliation?.total_matched_points ?? 0} pts · Graph)
          </button>
          <button
            type="button"
            className={subView === "sources" ? "btn-primary" : ""}
            data-testid="research-tab-sources-btn"
            onClick={() => setSubView("sources")}
          >
            Sources ({evidenceRows.length})
          </button>
        </div>
        <div className="row-gap">
          <button type="button" className="btn-xs" data-testid="research-export-json" onClick={exportReproducibleBundle}>
            Export JSON ↓
          </button>
          <button type="button" className="btn-xs" data-testid="research-export-csv" onClick={exportReconciledCsv}>
            Export CSV ↓
          </button>
          <button type="button" className="btn-xs" data-testid="research-save-journal" onClick={saveToJournal}>
            Save Journal
          </button>
          <button
            type="button"
            className="btn-xs"
            data-testid="ask-qwen-explain-btn"
            disabled={askExplainLoading}
            onClick={onExplainWithQwen}
          >
            {askExplainLoading ? "Explaining with Qwen..." : "Explain with Qwen"}
          </button>
        </div>
      </div>
      {journalMsg && <small style={{ color: "#34d399", display: "block" }}>{journalMsg}</small>}

      {/* Optional Qwen Summary Box */}
      {askExplain && askExplain.bound_result_id === result.result_id && (
        <div className="panel-card" data-testid="ask-qwen-box" style={{ background: "#070c11", padding: 8 }}>
          <div className="row-between">
            <small className="mono" style={{ color: "#94a3b8" }}>
              {askExplain.used_qwen
                ? `Qwen (${askExplain.model || "qwen3:4b"} · Fresh · Grounded · ${askExplain.duration_ms ?? 0}ms · reason=${askExplain.done_reason || "stop"})`
                : `Deterministic Fallback · Not Model-Generated (${askExplain.duration_ms ?? 0}ms)`}
            </small>
            <span className={`badge ${askExplain.used_qwen ? "badge-cyan" : "badge-amber"}`}>
              {askExplain.used_qwen ? "QWEN SUMMARY" : "DATABASE SUMMARY"}
            </span>
          </div>
          {askExplain.error && (
            <small className="mono" style={{ display: "block", marginTop: 4, color: "#fbbf24" }} data-testid="ask-qwen-error">
              {askExplain.error}
            </small>
          )}
          <div className="mono" data-testid={askExplain.used_qwen && askExplain.text ? "ask-qwen-text" : "ask-fallback-summary"} style={{ marginTop: 4, color: "#e2e8f0", fontSize: 12 }}>
            {askExplain.used_qwen && askExplain.text ? <Reading text={askExplain.text}/> : (
              <>
                <strong>{askExplain.fallback_label || "Database summary."}</strong> {askExplain.fallback_text}
              </>
            )}
          </div>
        </div>
      )}

      {/* 2. Readable KPI Strip (Observation Period, Sample Size, Source, Queried at IST) */}
      <div className="kpi-strip">
        <div className="kpi-box">
          <small>OBSERVATION PERIOD</small>
          <b style={{ fontSize: 11 }} data-testid="research-obs-period">
            {headlineMeta.observation_period || result.coverage?.joint_overlap_range || "None"}
          </b>
        </div>
        <div className="kpi-box">
          <small>SAMPLE SIZE ({activeTarget || "PRIMARY"})</small>
          <b style={{ fontSize: 11 }} data-testid="research-reconcile-count">
            {scatterData?.total_points_count ?? result.reconciliation?.total_matched_points ?? 0} matched /{" "}
            {tAnalyses[activeTarget]?.excluded_count ?? result.reconciliation?.total_excluded_points ?? 0} excluded
          </b>
        </div>
        <div className="kpi-box">
          <small>SOURCE &amp; VENUE</small>
          <b style={{ fontSize: 11, overflowWrap: "anywhere" }} data-testid="research-source-meta">
            {headlineMeta.primary_venue || "Multi-source"} · {headlineMeta.primary_source || (result.selected_series || []).join(" · ")}
          </b>
        </div>
        <div className="kpi-box">
          <small>QUERIED AT (IST)</small>
          <b style={{ fontSize: 11 }} data-testid="ask-queried-at">{result.queried_at_ist} IST</b>
        </div>
      </div>

      {/* ANSWER SUB-VIEW: Plain-English Headline + Limitations + Collapsible Calculation Details */}
      {subView === "summary" && (
        <div className="stack-sm" data-testid="research-summary-subview">
          {result.limitations?.length > 0 && (
            <div className="panel-card" style={{ background: "#091018", padding: 8 }} data-testid="research-limitations">
              {(result.limitations || []).map((lim: string, i: number) => (
                <small key={i} className="mono" style={{ display: "block", color: "#cbd5e1", fontSize: 11 }}>
                  • {lim}
                </small>
              ))}
            </div>
          )}

          <details data-testid="ask-calculation-details">
            <summary style={{ cursor: "pointer", fontSize: 12, color: "#fbbf24", fontWeight: 700 }}>
              Calculation details (coefficients, sensitivity, series IDs &amp; methodology)
            </summary>
            <div className="stack-sm" style={{ marginTop: 8 }}>
              <div className="panel-card" style={{ background: "#081018", padding: 8 }}>
                <div className="mono" style={{ fontSize: 11, color: "#cbd5e1", marginBottom: 6 }}>
                  <div>Series IDs: {(calcDetails.series_ids || result.selected_series || []).join(", ")}</div>
                  <div>Formula: {calcDetails.return_formula || "100 * (price[t]/price[t-1] - 1); net_cr cash flows"}</div>
                  <div>Convention: {calcDetails.flow_sign_convention || "Negative net_cr = net outflows"}</div>
                </div>
                {(calcDetails.coefficients || []).length > 0 && (
                  <div style={{ overflowX: "auto" }}>
                    <table className="data-table">
                      <thead>
                        <tr>
                          <th>Pair</th>
                          <th>Matched / Excl</th>
                          <th>Pearson r</th>
                          <th>Spearman ρ</th>
                          <th>p_HAC</th>
                          <th>95% CI</th>
                          <th>Excl. Outlier r</th>
                        </tr>
                      </thead>
                      <tbody>
                        {(calcDetails.coefficients || []).map((c: any, idx: number) => (
                          <tr key={idx}>
                            <td>{c.pair}</td>
                            <td>{c.matched_n} / {c.excluded_n}</td>
                            <td>{c.pearson_r ?? "—"}</td>
                            <td>{c.spearman_rho ?? "—"}</td>
                            <td>{c.p_value_hac ?? "—"}</td>
                            <td>{c.ci95_low != null ? `[${c.ci95_low}, ${c.ci95_high}]` : "—"}</td>
                            <td>{c.without_top1_r ?? "—"}{c.top_extreme_date ? ` (${c.top_extreme_date})` : ""}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>

              {scatterData?.points?.length > 0 && <PlotExplanation key={result.result_id + scatterData.y_series_id} id={result.result_id} target={scatterData.y_series_id}/>}
              <div className="row-gap" style={{ alignItems: "stretch" }}>
                <div className="panel-card" style={{ flex: 1, minWidth: 320, marginBottom: 0, background: "#081018" }} data-testid="research-plan-panel">
                  <h3>Research Plan &amp; Execution Status</h3>
                  <div className="stack-xs">
                    {(result.research_plan || []).map((st: any) => (
                      <div key={st.step_id} className="row-between" style={{ borderBottom: "1px solid #1e293b", paddingBottom: 4 }}>
                        <div>
                          <strong style={{ fontSize: 11.5 }}>{st.title}</strong>
                          <small className="mono" style={{ display: "block", color: "#94a3b8", fontSize: 10.5 }}>
                            [{st.tool}] {st.detail}
                          </small>
                        </div>
                        <span
                          className={`badge ${
                            st.status === "complete"
                              ? "badge-green"
                              : st.status === "untested" || st.status === "proposed"
                              ? "badge-amber"
                              : "badge-red"
                          }`}
                        >
                          {String(st.status || "").toUpperCase()}
                        </span>
                      </div>
                    ))}
                  </div>
                </div>

                <div className="panel-card" style={{ flex: 1.2, minWidth: 340, marginBottom: 0, background: "#081018" }} data-testid="research-hypotheses-panel">
                  <h3>Competing Hypotheses &amp; USD vs INR Sensitivity</h3>
                  <div className="stack-xs">
                    {(result.hypotheses || []).map((h: any) => (
                      <div key={h.id} style={{ borderBottom: "1px solid #1e293b", paddingBottom: 4 }}>
                        <div className="row-between">
                          <strong style={{ fontSize: 11.5 }}>{h.label}</strong>
                          <span className={`badge ${h.status === "tested" ? "badge-cyan" : h.status === "untested" ? "badge-amber" : "badge-red"}`}>
                            {String(h.status).toUpperCase()}
                          </span>
                        </div>
                        <small className="mono" style={{ display: "block", color: "#cbd5e1", fontSize: 10.5 }}>
                          Outcome: {h.verdict}
                        </small>
                        <small style={{ display: "block", color: "#94a3b8", fontSize: 10 }}>
                          Timing: {h.timing} | Weakened if: {h.falsification_criterion}
                        </small>
                      </div>
                    ))}
                  </div>
                </div>
              </div>

              {result.feature_combinations && (
                <div className="panel-card" style={{ background: "#081018" }} data-testid="research-combos-panel">
                  <div className="row-between">
                    <h3>Bounded Feature &amp; Sequential Checks</h3>
                    <small className="mono" style={{ color: "#94a3b8" }}>
                      Tried {result.feature_combinations.combinations_tried} combinations (cap {result.feature_combinations.max_combinations_cap}) · Lags: {JSON.stringify(result.feature_combinations.lags_tried)}
                    </small>
                  </div>
                  <div style={{ overflowX: "auto", marginTop: 4 }}>
                    <table className="data-table">
                      <thead>
                        <tr>
                          <th>Condition</th>
                          <th>Lag</th>
                          <th>Hit Count</th>
                          <th>Baseline</th>
                          <th>Hit Mean Target</th>
                          <th>Baseline Mean</th>
                        </tr>
                      </thead>
                      <tbody>
                        {(result.feature_combinations.combinations || []).map((c: any) => (
                          <tr key={c.combo_id}>
                            <td>{c.label}</td>
                            <td>{c.lag === 0 ? "Same date (t)" : `Sequential t+${c.lag}`}</td>
                            <td>{c.hit_count}</td>
                            <td>{c.baseline_count}</td>
                            <td>{c.hit_mean_target ?? "—"}</td>
                            <td>{c.baseline_mean_target ?? "—"}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}
            </div>
          </details>
        </div>
      )}

      {/* CHART SUB-VIEW: Variants + Scatter + Time-Series + Relationship Graph */}
      {subView === "chart" && (
        <div className="stack-sm" data-testid="research-chart-subview">
          <div className="panel-card" style={{ background: "#081018", padding: 8 }}>
            <div className="row-gap" style={{ flexWrap: "wrap" }}>
              {Object.entries(variantChoices).map(([roleKey, info]: [string, any]) => (
                <label key={roleKey} className="inline-check" style={{ gap: 4 }}>
                  <span style={{ color: "#94a3b8", textTransform: "uppercase", fontSize: 10 }}>{roleKey}:</span>
                  <select
                    data-testid={`variant-select-${roleKey}`}
                    value={info.selected}
                    onChange={(e) => onRerunOptions({ variant_overrides: { [roleKey]: e.target.value } })}
                    style={{ fontSize: 11, padding: "2px 6px" }}
                  >
                    {(info.options || []).map((opt: any) => (
                      <option key={opt.series_id} value={opt.series_id}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                </label>
              ))}
              <label className="inline-check" style={{ gap: 4 }}>
                <span style={{ color: "#94a3b8", fontSize: 10 }}>LAG:</span>
                <select
                  data-testid="research-lag-select"
                  value={String(result.lag_days ?? 0)}
                  onChange={(e) => onRerunOptions({ lag_days: Number(e.target.value) })}
                  style={{ fontSize: 11, padding: "2px 6px" }}
                >
                  <option value="0">Same date (t, descriptive)</option>
                  <option value="1">Next session (t+1)</option>
                </select>
              </label>
              <label className="inline-check" style={{ gap: 4 }}>
                <span style={{ color: "#94a3b8", fontSize: 10 }}>TIMING:</span>
                <select
                  data-testid="research-alignment-select"
                  value={result.alignment || "same_calendar_date"}
                  onChange={(e) => onRerunOptions({ alignment: e.target.value })}
                  style={{ fontSize: 11, padding: "2px 6px" }}
                >
                  <option value="same_calendar_date">Same calendar date</option>
                  <option value="strict_prior_available">Strict prior available_at</option>
                </select>
              </label>
            </div>
          </div>

          {(result.primary_targets || []).length > 0 && (
            <div className="panel-card" style={{ background: "#081018" }}>
              <div className="row-between" style={{ marginBottom: 6 }}>
                <div className="row-gap">
                  <strong>Interactive Plots (Click scatter dot to inspect source record)</strong>
                  {(result.primary_targets || []).map((tid: string) => (
                    <button
                      key={tid}
                      type="button"
                      className={`btn-xs ${activeTarget === tid ? "btn-primary" : ""}`}
                      data-testid={`target-tab-${tid}`}
                      onClick={() => {setPage(0);setSelectedObs(null);setSourceInspector(null);setActiveTarget(tid)}}
                    >
                      {tid} (N={tAnalyses[tid]?.matched_count ?? 0})
                    </button>
                  ))}
                </div>
                {tAnalyses[activeTarget]?.event_study && (
                  <small className="mono" style={{ color: "#38bdf8" }}>
                    Event Mean Y: trigger={tAnalyses[activeTarget].event_study.trigger_group?.mean_y ?? "—"} (n=
                    {tAnalyses[activeTarget].event_study.trigger_group?.count ?? 0}) vs baseline=
                    {tAnalyses[activeTarget].event_study.baseline_group?.mean_y ?? "—"} (n=
                    {tAnalyses[activeTarget].event_study.baseline_group?.count ?? 0})
                  </small>
                )}
              </div>

              <div className="row-gap" style={{ alignItems: "stretch" }}>
                <div style={{ flex: 1, minWidth: 340 }}>
                  <EChartBox
                    option={scatterOption}
                    height={290}
                    title={scatterData?.title || "Matched Observation Scatter"}
                    onClickPoint={(idx) => {
                      const pt = (scatterData?.points || [])[idx];
                      if (pt) inspectObservation(pt);
                    }}
                  />
                </div>
                <div style={{ flex: 1.15, minWidth: 360 }}>
                  <EChartBox
                    option={tsOption}
                    height={290}
                    title="Aligned Series (Separate Units · Gaps Shown)"
                  />
                </div>
              </div>

              {sourceInspector && (
                <div className="panel-card" style={{ marginTop: 8, background: "#0b131c", borderColor: "#38bdf8" }} data-testid="source-record-inspector">
                  <div className="row-between">
                    <strong>Plotted Point Source Provenance ({sourceInspector.row?.date})</strong>
                    <button type="button" className="btn-xs" onClick={() => setSourceInspector(null)}>
                      Close
                    </button>
                  </div>
                  <RowGuide row={sourceInspector.row} x={xName} y={yName}/>
                {[[xName,sourceInspector.x_record],[yName,sourceInspector.y_record]].map(([name,record],i)=><p key={i}><strong>{name}</strong> · {record?.observation?.source||"Source unavailable"} · Available at {record?.observation?.available_at||"unknown time"}</p>)}
                <details><summary>Original source records</summary><pre style={{whiteSpace:"pre-wrap"}}>{JSON.stringify({driver:sourceInspector.x_record?.observation,target:sourceInspector.y_record?.observation},null,2)}</pre></details>
                </div>
              )}
            </div>
          )}

          {graphLayout.nodes.length > 0 && (
            <div className="panel-card" style={{ background: "#081018" }} data-testid="research-graph-panel">
              <div className="row-between">
                <div>
                  <h3>Relationship Graph (Click any edge to inspect calculation &amp; sources)</h3>
                  <small style={{ color: "#94a3b8" }}>
                    Solid lines = measured same-period associations (no arrow); Arrows = stated directional time lag or proposed hypothesis; Dashed = UNTESTED.
                  </small>
                </div>
                {result.gold_sensitivity && (
                  <span className="badge badge-cyan">
                    USD Gold r={result.gold_sensitivity.usd_r} (N={result.gold_sensitivity.usd_n}) vs INR Gold r={result.gold_sensitivity.inr_r} (N={result.gold_sensitivity.inr_n})
                  </span>
                )}
              </div>
              <svg
                viewBox={`0 0 ${graphLayout.W} ${graphLayout.H}`}
                style={{ width: "100%", height: 260, background: "#05090e", border: "1px solid #1e293b", marginTop: 6 }}
                data-testid="relationship-graph-svg"
              >
                <defs>
                  <marker id="qd-arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                    <path d="M 0 1 L 10 5 L 0 9 z" fill="#fbbf24" />
                  </marker>
                </defs>
                {graphLayout.edges.map((e: any) => {
                  const p1 = graphLayout.pos[e.from];
                  const p2 = graphLayout.pos[e.to];
                  if (!p1 || !p2) return null;
                  const tPos = e.relationship_type === "fx_mediation_link" ? 0.68 : (e.from === "EXT_UNTESTED_FACTOR" ? 0.5 : 0.36);
                  const mx = p1.x + (p2.x - p1.x) * tPos;
                  const my = p1.y + (p2.y - p1.y) * tPos - 6;
                  const isSelected = selectedEdge?.id === e.id;
                  const strokeColor = e.status === "untested" ? "#f59e0b" : e.status === "tested" ? "#38bdf8" : "#ef4444";
                  return (
                    <g
                      key={e.id}
                      data-testid={`graph-edge-${e.id}`}
                      style={{ cursor: "pointer", pointerEvents: "all" }}
                      onClick={() => setSelectedEdge(e)}
                    >
                      <line x1={p1.x} y1={p1.y} x2={p2.x} y2={p2.y} stroke="transparent" strokeWidth={14} />
                      <line
                        x1={p1.x}
                        y1={p1.y}
                        x2={p2.x}
                        y2={p2.y}
                        stroke={isSelected ? "#fde047" : strokeColor}
                        strokeWidth={isSelected ? 3 : 2}
                        strokeDasharray={e.status === "untested" ? "6,4" : undefined}
                        markerEnd={e.directed ? "url(#qd-arrow)" : undefined}
                      />
                      <rect x={mx - 88} y={my - 11} width={176} height={18} rx={3} fill="#0b131c" stroke={strokeColor} strokeWidth={0.8} />
                      <text x={mx} y={my + 2} textAnchor="middle" fill="#e2e8f0" fontSize="9.5" fontFamily="monospace">
                        {e.metric_label}
                      </text>
                    </g>
                  );
                })}
                {graphLayout.nodes.map((n: any) => {
                  const p = graphLayout.pos[n.id];
                  if (!p) return null;
                  const isUntested = n.domain === "untested_hypothesis";
                  return (
                    <g key={n.id}>
                      <rect
                        x={p.x - 86}
                        y={p.y - 18}
                        width={172}
                        height={36}
                        rx={4}
                        fill={isUntested ? "#271a06" : "#111827"}
                        stroke={isUntested ? "#f59e0b" : "#34d399"}
                        strokeWidth={1.2}
                      />
                      <text x={p.x} y={p.y - 3} textAnchor="middle" fill="#f8fafc" fontSize="10" fontWeight="bold" fontFamily="monospace">
                        {n.id}
                      </text>
                      <text x={p.x} y={p.y + 10} textAnchor="middle" fill="#94a3b8" fontSize="8.5" fontFamily="monospace">
                        {n.unit} · {n.venue}
                      </text>
                    </g>
                  );
                })}
              </svg>
              {selectedEdge && (
                <div className="panel-card" style={{ marginTop: 6, background: "#0b131c", borderColor: "#fbbf24" }} data-testid="graph-edge-inspector">
                  <div className="row-between">
                    <strong>
                      Edge: {selectedEdge.from} → {selectedEdge.to} ({selectedEdge.relationship_type})
                    </strong>
                    <span className={`badge ${selectedEdge.status === "untested" ? "badge-amber" : "badge-cyan"}`}>
                      {String(selectedEdge.status).toUpperCase()}
                    </span>
                  </div>
                  <div className="mono" style={{ fontSize: 11, color: "#cbd5e1", marginTop: 4 }}>
                    <div>Metric: {selectedEdge.metric_label} | p_HAC: {selectedEdge.calculation?.p_value_hac ?? "N/A"} | CI95: {JSON.stringify(selectedEdge.calculation?.block_boot_ci95_r ?? "N/A")}</div>
                    <div>Formula: {selectedEdge.calculation?.formula}</div>
                    <div>Sources: {selectedEdge.calculation?.sources}</div>
                    <div>Date Range: {selectedEdge.calculation?.date_range || "N/A"} | Matched: {selectedEdge.calculation?.matched_count} | Excluded: {selectedEdge.calculation?.excluded_count}</div>
                    {selectedEdge.arrow_meaning && <div>Arrow meaning: {selectedEdge.arrow_meaning}</div>}
                    <div>Limitations: {selectedEdge.calculation?.limitations}</div>
                  </div>
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {/* SOURCES SUB-VIEW: Reconciled Evidence Table, Online Evidence & Learning Corrections */}
      {subView === "sources" && (
        <div className="stack-sm" data-testid="research-sources-subview">
          <div className="panel-card" style={{ background: "#081018" }} data-testid="research-evidence-table-panel">
            <div className="row-between">
              <div>
                <h3>Evidence by date · {xName} and {yName}</h3>
                <small>
                  Showing {visible.length?start+1:0}–{start+visible.length} of {fmtNum(evidenceRows.length)} rows in this view. Included rows enter the calculation. Select a row to see its source.
                </small>
              </div>
              <div className="row-gap">
                {(["all", "included", "excluded"] as const).map((f) => (
                  <button
                    key={f}
                    type="button"
                    className={`btn-xs ${evFilter === f ? "btn-primary" : ""}`}
                    onClick={() => {setPage(0);setEvFilter(f);setSelectedObs(null);setSourceInspector(null)}}
                  >
                    {f.toUpperCase()}
                  </button>
                ))}
              </div>
            </div>

            <div className="qd-story">
              <RowGuide row={selectedObs||visible[0]} x={xName} y={yName}/>
              <div className="qd-controls">
                <button disabled={!page} onClick={()=>{setPage(page-1);setSelectedObs(null);setSourceInspector(null)}}>Previous 50</button>
                <span>Page {page+1} of {Math.max(1,Math.ceil(evidenceRows.length/50))}</span>
                <button disabled={start+50>=evidenceRows.length} onClick={()=>{setPage(page+1);setSelectedObs(null);setSourceInspector(null)}}>Next 50</button>
              </div>
            </div>
            <div key={page+evFilter+activeTarget} style={{ maxHeight: "48vh", overflow: "auto", marginTop: 6 }}>
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Date</th>
                    <th>Status</th>
                    <th>{xName}</th>
                    <th>{yName}</th>
                    <th>Venue</th>
                    <th>Source / Exclusion</th>
                  </tr>
                </thead>
                <tbody>
                  {visible.map((r: any, idx: number) => (
                    <tr
                      key={`${r.date}-${idx}`}
                      data-testid={`evidence-row-${r.date}`}
                      tabIndex={0} onKeyDown={e=>{if(e.key==="Enter")inspectObservation(r)}}
                      onClick={() => inspectObservation(r)}
                      style={{
                        cursor: "pointer",
                        background: selectedObs?.date === r.date ? "#1e293b" : undefined,
                      }}
                    >
                      <td>{r.date}</td>
                      <td>
                        <span className={`badge ${r.status === "included" ? "badge-green" : "badge-red"}`}>
                          {r.status}
                        </span>
                      </td>
                      <td>{measure(r.x,r.x_unit)}</td>
                      <td>{measure(r.y,r.y_unit)}{r.target_date&&r.target_date!==r.date&&<small> · {r.target_date}</small>}</td>
                      <td>{r.x_venue ? `${r.x_venue} / ${r.y_venue}` : "—"}</td>
                      <td>{r.status === "included" ? `${r.x_source} | ${r.y_source}` : `${r.reason}: ${r.detail}`}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            {sourceInspector && (
              <div className="panel-card" style={{ marginTop: 8, background: "#0b131c", borderColor: "#38bdf8" }} data-testid="source-record-inspector">
                <div className="row-between">
                  <strong>Observation Source Provenance ({sourceInspector.row?.date})</strong>
                  <button type="button" className="btn-xs" onClick={() => setSourceInspector(null)}>
                    Close
                  </button>
                </div>
                <pre className="mono" style={{ fontSize: 10.5, whiteSpace: "pre-wrap", color: "#cbd5e1", margin: "4px 0 0 0" }}>
                  {JSON.stringify(
                    {
                      driver: sourceInspector.x_record?.observation,
                      target: sourceInspector.y_record?.observation,
                    },
                    null,
                    2
                  )}
                </pre>
              </div>
            )}
          </div>

          <OnlineEvidencePanel
            webRes={webRes}
            webLoading={webLoading}
            queryValue={webQuery}
            onQueryChange={setWebQuery}
            onRunSearch={runFindEvidence}
          />
        </div>
      )}

      {/* 9. Learning Workflow: Feedback, Review Gate, Export & 4-State Ledger */}
      <div className="panel-card" style={{ background: "#081018" }} data-testid="learning-workflow-panel">
        <div className="row-between">
          <div>
            <h3>Research Learning Ledger &amp; Verified Corrections</h3>
            <small style={{ color: "#94a3b8" }}>
              Four separate events: Data Refresh vs Analyst Correction Review vs Train Export vs Model Weights (weights never auto-update).
            </small>
          </div>
          <div className="row-gap">
            <button type="button" className="btn-xs" data-testid="flag-correct-toggle-btn" onClick={() => setShowFeedbackForm((v) => !v)}>
              {showFeedbackForm ? "Hide Correction Form" : "Flag / Correct Finding"}
            </button>
            <button type="button" className="btn-xs" data-testid="export-training-btn" onClick={exportApprovedTraining}>
              Export Approved Train JSONL
            </button>
            <button type="button" className="btn-xs" data-testid="run-baseline-eval-btn" onClick={runEvalBaseline}>
              Run Baseline Eval
            </button>
          </div>
        </div>

        <div className="row-gap" style={{ marginTop: 6 }} data-testid="learning-four-events">
          <span className={`badge ${fourEvents.knowledge_refreshed?.occurred ? "badge-green" : "badge-amber"}`}>
            1. Knowledge Refreshed: {fourEvents.knowledge_refreshed?.occurred ? "YES" : "NO"}
          </span>
          <span className={`badge ${fourEvents.correction_reviewed?.occurred ? "badge-green" : "badge-amber"}`}>
            2. Correction Reviewed: {fourEvents.correction_reviewed?.occurred ? `YES (${fourEvents.correction_reviewed.count})` : "NO"}
          </span>
          <span className={`badge ${fourEvents.training_example_exported?.occurred ? "badge-green" : "badge-amber"}`}>
            3. Training Exported: {fourEvents.training_example_exported?.occurred ? `YES (${fourEvents.training_example_exported.count})` : "NO"}
          </span>
          <span className={`badge ${fourEvents.model_weights_updated?.occurred ? "badge-green" : "badge-amber"}`}>
            4. Model Weights Updated: {fourEvents.model_weights_updated?.occurred ? "YES" : "NO"}
          </span>
        </div>

        {fbStatusMsg && (
          <small className="mono" style={{ display: "block", marginTop: 6, color: "#34d399" }} data-testid="learning-status-msg">
            {fbStatusMsg}
          </small>
        )}

        {showFeedbackForm && (
          <form onSubmit={submitUserFeedback} className="stack-xs" style={{ marginTop: 8, padding: 8, background: "#0b131c", border: "1px solid #334155" }} data-testid="feedback-correction-form">
            <div className="row-gap">
              <label style={{ flex: 1 }}>
                Disputed Claim
                <input data-testid="fb-claim-input" value={fbClaim} onChange={(e) => setFbClaim(e.target.value)} placeholder="e.g. Nifty 50 had selling days" />
              </label>
              <label style={{ width: 180 }}>
                Target Category
                <select value={fbCategory} onChange={(e) => setFbCategory(e.target.value)}>
                  <option value="entity_role">entity_role</option>
                  <option value="series_selection">series_selection</option>
                  <option value="tool_args">tool_args</option>
                  <option value="insufficient_data">insufficient_data</option>
                  <option value="grounded_hypothesis">grounded_hypothesis</option>
                </select>
              </label>
            </div>
            <label>
              Expected Correction
              <input data-testid="fb-correction-input" value={fbCorrection} onChange={(e) => setFbCorrection(e.target.value)} placeholder="e.g. FPIs had net outflows; Nifty supplied return" />
            </label>
            <button type="submit" className="btn-primary" data-testid="fb-submit-btn" style={{ alignSelf: "flex-start" }}>
              Submit Correction (Pending Review)
            </button>
          </form>
        )}

        {(learningState?.feedback_items || []).length > 0 && (
          <div style={{ maxHeight: 150, overflow: "auto", marginTop: 8 }}>
            <table className="data-table">
              <thead>
                <tr>
                  <th>Category</th>
                  <th>Split</th>
                  <th>State</th>
                  <th>Correction</th>
                  <th>Review Action</th>
                </tr>
              </thead>
              <tbody>
                {(learningState?.feedback_items || []).slice(0, 10).map((fb: any) => (
                  <tr key={fb.feedback_id} data-testid={`fb-row-${fb.feedback_id}`}>
                    <td>{fb.category}</td>
                    <td>{fb.split}</td>
                    <td>
                      <span className={`badge ${fb.review_state === "approved" ? "badge-green" : fb.review_state === "rejected" ? "badge-red" : "badge-amber"}`}>
                        {fb.review_state}
                      </span>
                    </td>
                    <td>{fb.expected_correction}</td>
                    <td>
                      {fb.review_state === "pending_review" ? (
                        <div className="row-gap">
                          <button type="button" className="btn-xs" data-testid={`fb-approve-${fb.feedback_id}`} onClick={() => reviewFeedbackItem(fb.feedback_id, "approved")}>
                            Approve
                          </button>
                          <button type="button" className="btn-xs" onClick={() => reviewFeedbackItem(fb.feedback_id, "rejected")}>
                            Reject
                          </button>
                        </div>
                      ) : (
                        <small>{fb.reviewer_role}</small>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  );
}
