import {Activity, Reading} from "./ResearchDisplay";
import {Report} from "./Discovery";
import { EquityBrief } from "./EquityBrief";
import { Action, FilingFeed, PlotExplanation } from "./ResearchActions";
import React, { useEffect, useMemo, useRef, useState } from "react";
import { api, fmtNum } from "../api";
import { EChartBox } from "./EChartBox";
import { formatTavilyOutcomeLabel, OnlineEvidencePanel, provenanceBadge } from "./OnlineEvidencePanel";
import { ResearchExplorerView } from "./ResearchExplorerView";

function formatSyncTimestamp(iso: string | null | undefined): string {
  if (!iso) return "Not recorded";
  const m = String(iso).match(/^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}:\d{2})([+-]\d{2}:\d{2})?$/);
  if (m) return `${m[1]} ${m[2]} IST`;
  return String(iso);
}

const DEFAULT_EXAMPLES: Array<{ testId: string; label: string; question: string }> = [
  {
    testId: "ask-example-flagship-commodities",
    label: "FII selling & commodities / rupee?",
    question: "FII selling aur commodities ke beech koi relation hai? Crude aur gold check karo. Rupee ka bhi role ho sakta hai?",
  },
  {
    testId: "ask-example-crude-usdinr",
    label: "Brent crude vs USD/INR?",
    question: "What is the relationship between Brent crude oil and USD/INR?",
  },
  {
    testId: "ask-example-company-lookup",
    label: "motilal oswal share",
    question: "motilal oswal share",
  },
  {
    testId: "ask-example-coverage",
    label: "How much daily FII cash-flow history do I have?",
    question: "How much daily FII cash-flow history do I have?",
  },
  {
    testId: "ask-example-nifty-decline",
    label: "After FII net selling, how often did Nifty 50 fall the next trading day?",
    question: "After FII net selling, how often did Nifty 50 fall the next trading day?",
  },
];

export function ResearchWorkspace({ onError }: { onError: (msg: string) => void }) {
  const [askQuestion, setAskQuestion] = useState("");
  const [askLoading, setAskLoading] = useState(false);
  const [askError, setAskError] = useState("");
  const [askResult, setAskResult] = useState<any>(null);
  const [askExplainLoading, setAskExplainLoading] = useState(false);
  const [askExplain, setAskExplain] = useState<any>(null);

  const [tavilyEnv, setTavilyEnv] = useState<any>(null);
  const [capabilities, setCapabilities] = useState<any[]>([]);
  const [standaloneWebRes, setStandaloneWebRes] = useState<any>(null);
  const [standaloneWebLoading, setStandaloneWebLoading] = useState(false);

  const [companySubView, setCompanySubView] = useState<"price_history" | "latest_filing" | "search_online">("price_history");
  const [filingLoading, setFilingLoading] = useState(false);
  const [filingResult, setFilingResult] = useState<any>(null);
  const [historyRequest, setHistoryRequest] = useState("");
  async function downloadHistory(symbol: string) {
    const current = askReqSeqRef.current;
    setHistoryRequest("Submitting…");
    try {
      const job = await api("data/jobs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ universe: "CUSTOM", symbols: [symbol], timeframe: "1d" }),
      });
      if (current === askReqSeqRef.current) setHistoryRequest(`Job ${job.job_id}: ${job.status}. Track it in F8, then ask again.`);
    } catch (error) {
      if (current === askReqSeqRef.current) {
        setHistoryRequest("");
        setAskError(String(error));
      }
    }
  }
  const [selectedMatchId, setSelectedMatchId] = useState<string | null>(null);

  const askReqSeqRef = useRef(0);
  const askExplainSeqRef = useRef(0);
  const filingSeqRef = useRef(0);
  const onlineSeqRef = useRef(0);
  const askAbortRef = useRef<AbortController | null>(null);
  const askOptsRef = useRef<{ variant_overrides?: Record<string, string>; lag_days?: number; alignment?: string }>({});
  const lastAskQuestionRef = useRef("");

  useEffect(() => {
    api<any>("market/research/tavily-status")
      .then((res) => setTavilyEnv(res))
      .catch(() => {});
    api<any>("market/research/capabilities")
      .then((res) => {
        if (Array.isArray(res?.capabilities)) setCapabilities(res.capabilities);
        if (res?.tavily_status) setTavilyEnv(res.tavily_status);
      })
      .catch(() => {});
  }, []);

  async function submitAskQuestion(
    overrideQuestion?: string,
    opts?: { variant_overrides?: Record<string, string>; lag_days?: number; alignment?: string; instrument_id?: string | null; include_filing?: boolean },
  ) {
    const qText = (overrideQuestion ?? askQuestion).trim();
    const isNewQuestion = qText !== lastAskQuestionRef.current;
    if (overrideQuestion !== undefined) {
      setAskQuestion(overrideQuestion);
      askOptsRef.current = {
        variant_overrides: opts?.variant_overrides,
        lag_days: opts?.lag_days,
        alignment: opts?.alignment,
      };
    } else if (isNewQuestion && !opts) {
      askOptsRef.current = {};
    } else if (opts) {
      askOptsRef.current = {
        ...askOptsRef.current,
        ...opts,
        variant_overrides: {
          ...(askOptsRef.current.variant_overrides || {}),
          ...(opts.variant_overrides || {}),
        },
      };
    }
    if (!qText) {
      setAskError("Please enter a question or click one of the example questions.");
      return;
    }
    lastAskQuestionRef.current = qText;
    if (askAbortRef.current) {
      askAbortRef.current.abort();
    }
    const ctrl = new AbortController();
    askAbortRef.current = ctrl;
    const reqId = ++askReqSeqRef.current;
    askExplainSeqRef.current += 1;
    filingSeqRef.current += 1;
    setAskError("");
    setAskExplain(null);
    setAskExplainLoading(false);
    setFilingResult(null);
    setFilingLoading(false);
    setStandaloneWebRes(null);
    setAskLoading(true);
    try {
      const mergedOpts = askOptsRef.current;
      const bodyPayload: Record<string, any> = { question: qText };
      if (mergedOpts.variant_overrides) bodyPayload.variant_overrides = mergedOpts.variant_overrides;
      if (typeof mergedOpts.lag_days === "number") bodyPayload.lag_days = mergedOpts.lag_days;
      if (mergedOpts.alignment) bodyPayload.alignment = mergedOpts.alignment;
      if (opts?.instrument_id) bodyPayload.instrument_id = opts.instrument_id;
      if (typeof opts?.include_filing === "boolean") bodyPayload.include_filing = opts.include_filing;

      const res = await api<any>("market/ask", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        signal: ctrl.signal,
        body: JSON.stringify(bodyPayload),
      });
      if (reqId !== askReqSeqRef.current) return;
      setHistoryRequest("");
      setAskResult(res);
      if (res?.intent === "company_research") {
        setSelectedMatchId(res.selected_instrument?.instrument_id || null);
        if (res.latest_filing) {
          setFilingResult(res.latest_filing);
          setCompanySubView("latest_filing");
        } else {
          setCompanySubView(res.action_hint === "latest_filing" ? "latest_filing" : "price_history");
        }
      } else {
        setSelectedMatchId(null);
      }
    } catch (e: any) {
      if (reqId !== askReqSeqRef.current || e?.name === "AbortError") return;
      const msg = String(e);
      setAskError(msg);
      onError(msg);
    } finally {
      if (reqId === askReqSeqRef.current) {
        setAskLoading(false);
      }
    }
  }

  async function runStandaloneOnlineSearch(overrideQuery?: string) {
    const qText = (overrideQuery ?? askQuestion).trim();
    if (!qText) {
      setAskError("Enter a topic, company, or series to search online.");
      return;
    }
    if (overrideQuery !== undefined) {
      setAskQuestion(overrideQuery);
    }
    const reqId = ++onlineSeqRef.current;
    setAskError("");
    setStandaloneWebLoading(true);
    try {
      const res = await api<any>("market/research/find-evidence", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ query: qText, use_tavily_if_configured: true }),
      });
      if (reqId !== onlineSeqRef.current) return;
      setStandaloneWebRes(res);
      if (askResult?.intent === "company_research") {
        setCompanySubView("search_online");
      }
    } catch (e) {
      if (reqId !== onlineSeqRef.current) return;
      setAskError(String(e));
      onError(String(e));
    } finally {
      if (reqId === onlineSeqRef.current) {
        setStandaloneWebLoading(false);
      }
    }
  }

  async function loadCompanyLatestFiling(instrumentId: string, queryHint?: string) {
    const reqId = ++filingSeqRef.current;
    setCompanySubView("latest_filing");
    setFilingLoading(true);
    setAskError("");
    try {
      const res = await api<any>("market/research/company-filing", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          instrument_id: instrumentId,
          query_hint: queryHint || askQuestion || null,
          use_tavily: false,
        }),
      });
      if (reqId !== filingSeqRef.current) return;
      setFilingResult(res);
    } catch (e) {
      if (reqId !== filingSeqRef.current) return;
      const msg = String(e);
      setAskError(msg);
      onError(msg);
    } finally {
      if (reqId === filingSeqRef.current) {
        setFilingLoading(false);
      }
    }
  }

  async function explainAskResultWithQwen() {
    if (!askResult || !askResult.result_id) return;
    const targetAskSeq = askReqSeqRef.current;
    const explainId = ++askExplainSeqRef.current;
    const targetResultId = askResult.result_id;
    const targetSnapshot = askResult;
    setAskExplainLoading(true);
    try {
      const symbols = targetSnapshot.intent==="equity_pair" ? Object.keys(targetSnapshot.result?.financials||{}) :
        targetSnapshot.selected_instrument?.segment==="NSE_EQ" ? [targetSnapshot.selected_instrument.symbol] : [];
      if(symbols.length){
        const report=await api("discovery/research",{method:"POST",headers:{"Content-Type":"application/json"},
          body:JSON.stringify({question:targetSnapshot.question||askQuestion||symbols.join(" vs "),symbols})});
        if(targetAskSeq===askReqSeqRef.current && explainId===askExplainSeqRef.current)
          setAskExplain({report,bound_result_id:targetResultId});
        return;
      }
      const res = await api<any>("market/ask/explain", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ result_id: targetResultId, ask_result: targetSnapshot }),
      });
      if (targetAskSeq !== askReqSeqRef.current || explainId !== askExplainSeqRef.current) return;
      const exp = res?.explanation || (res?.status || res?.used_qwen !== undefined ? res : null) || {
        status: "error",
        used_qwen: false,
        fallback_label: "Database summary.",
        fallback_text: targetSnapshot.database_summary || targetSnapshot.answer,
        error: "Empty explanation response from backend.",
      };
      setAskExplain({ ...exp, bound_result_id: targetResultId });
    } catch (e) {
      if (targetAskSeq !== askReqSeqRef.current || explainId !== askExplainSeqRef.current) return;
      setAskExplain({
        bound_result_id: targetResultId,
        status: "database_summary",
        used_qwen: false,
        fallback_label: "Database summary.",
        fallback_text: targetSnapshot.database_summary || targetSnapshot.answer || String(e),
        error: String(e),
        duration_ms: 0,
      });
    } finally {
      if (explainId === askExplainSeqRef.current) {
        setAskExplainLoading(false);
      }
    }
  }

  const companyPriceChartOption = useMemo(() => {
    const ph = askResult?.price_history;
    const pts = ph?.chart_series || [];
    if (!pts.length) return null;
    return {
      tooltip: { trigger: "axis", axisPointer: { type: "cross" } },
      grid: { left: 60, right: 18, top: 28, bottom: 38 },
      xAxis: { type: "category", data: pts.map((p: any) => p.date), axisLabel: { fontSize: 10 } },
      yAxis: {
        type: "value",
        scale: true,
        name: ph?.unit || "INR",
        nameTextStyle: { fontSize: 10, color: "#94a3b8" },
        splitLine: { lineStyle: { color: "#1e293b" } },
      },
      dataZoom: [{ type: "inside" }, { type: "slider", height: 14, bottom: 4 }],
      series: [
        {
          name: `${ph?.symbol || "Equity"} Close`,
          type: "line",
          showSymbol: pts.length <= 40,
          data: pts.map((p: any) => p.close),
          lineStyle: { color: "#38bdf8", width: 2 },
          areaStyle: { color: "rgba(56,189,248,0.12)" },
        },
      ],
    };
  }, [askResult]);

  const tavHeaderBadge = tavilyEnv
    ? formatTavilyOutcomeLabel({ outcome: tavilyEnv.status, message: tavilyEnv.message })
    : null;

  return (
    <div className="stack-md" data-testid="research-workspace">
      <div className="panel-card" style={{ background: "#070c11" }} data-testid="f8-ask-quantdesk-card">
        <div className="row-between" style={{ flexWrap: "wrap", gap: 6 }}>
          <div>
            <h2 style={{ margin: 0 }}>Research // Ask QuantDesk</h2>
            <small style={{ color: "#94a3b8" }}>
              Plain-English answers first from verified local catalogs, exchange filings, and web search. Charts, graphs, and calculations stay 1 click away.
            </small>
          </div>
          <div className="row-gap">
            {tavHeaderBadge && (
              <span
                className={`badge ${tavHeaderBadge.badgeClass}`}
                title={tavilyEnv?.message || "Tavily key diagnostic"}
                data-testid="tavily-env-status-badge"
              >
                {tavHeaderBadge.text}
              </span>
            )}
            {askResult?.intent && askResult.intent !== "unsupported" && (
              <span className="badge badge-cyan" data-testid="ask-intent-badge">
                {askResult.intent}
              </span>
            )}
          </div>
        </div>

        {/* Question Box + Ask + Search Online Right Beside Input */}
        <form
          onSubmit={(e) => {
            e.preventDefault();
            submitAskQuestion();
          }}
          className="row-gap"
          style={{ marginTop: 10, alignItems: "center" }}
        >
          <input
            id="ask-quantdesk-input"
            data-testid="ask-quantdesk-input"
            type="text"
            value={askQuestion}
            onChange={(e) => setAskQuestion(e.target.value)}
            placeholder="Ask about a company (e.g. motilal oswal share), FPI flows, Brent crude, gold, or USD/INR..."
            style={{ flex: 1, padding: "7px 10px", fontSize: 13 }}
          />
          <button
            type="submit"
            className="btn-primary"
            aria-busy={askLoading} data-testid="ask-quantdesk-submit"
            style={{ padding: "7px 14px" }}
          >
            {askLoading ? "Ask (Updating...)" : "Ask"}
          </button>
          <button
            type="button"
            aria-busy={standaloneWebLoading} data-testid="search-online-btn"
            disabled={standaloneWebLoading}
            onClick={() => runStandaloneOnlineSearch()}
            style={{ padding: "7px 12px" }}
            title="Run independent Tavily + official source online search regardless of local catalog or Qwen status"
          >
            {standaloneWebLoading ? "Searching..." : "Search online"}
          </button>
        </form>

        {/* Example Questions */}
        <div className="row-gap" style={{ marginTop: 8, flexWrap: "wrap" }} data-testid="ask-examples-row">
          <small style={{ color: "#94a3b8" }}>Examples:</small>
          {DEFAULT_EXAMPLES.map((ex) => (
            <button
              key={ex.testId}
              type="button"
              className="btn-xs"
              data-testid={ex.testId}
              onClick={() => submitAskQuestion(ex.question)}
            >
              {ex.label}
            </button>
          ))}
        </div>

        {askLoading&&<Activity label="Reading local evidence"/>}
        {askExplainLoading&&<Activity label="Python analysis and Qwen explanation"/>}
        {standaloneWebLoading&&<Activity label="Searching and comparing online sources"/>}
        {filingLoading&&<Activity label="Opening exchange disclosure"/>}
        {askLoading && (
          <small className="mono" style={{ display: "block", marginTop: 8, color: "#38bdf8" }} data-testid="ask-quantdesk-loading">
            Running read-only database query...
          </small>
        )}

        {askError && (
          <div className="err-banner" style={{ marginTop: 8 }} data-testid="ask-quantdesk-error">
            <span>{askError}</span>
          </div>
        )}

        {/* Standalone Search Online Result Drawer (Works even if local catalog has 0 matches or Qwen is offline) */}
        {standaloneWebRes && askResult?.intent !== "company_research" && (
          <div style={{ marginTop: 10 }}>
            <OnlineEvidencePanel
              webRes={standaloneWebRes}
              webLoading={standaloneWebLoading}
              hideSearchBar={true}
            />
          </div>
        )}

        {/* Structured Result Area */}
        {askResult && (
          <div
            className="panel-card"
            data-testid="ask-quantdesk-result"
            style={{ marginTop: 10, background: "#0b131c", borderColor: "#1e293b" }}
          >
            {/* Plain-English Finding First */}
            <div className="row-between" style={{ alignItems: "flex-start", gap: 8 }}>
              <div
                data-testid="ask-direct-answer"
                style={{ fontSize: 15, fontWeight: 700, color: "#f8fafc", lineHeight: 1.45 }}
              >
                {askResult.answer}
              </div>
              <span
                className={`badge ${
                  askResult.status === "ok"
                    ? "badge-green"
                    : askResult.status === "insufficient_data" || askResult.status === "no_local_bars"
                      ? "badge-amber"
                      : "badge-red"
                }`}
                data-testid="ask-status-badge"
              >
                {String(askResult.status || "error").toUpperCase()}
              </span>
            </div>

            {askResult.intent === "equity_pair" && askResult.status === "ok" && (() => {
              const target = askResult.target;
              const plot = askResult.charts.scatter_by_target[target];
              return <section className="panel-card">
                <EquityBrief key={askResult.result_id} stats={askResult.result}/>
                <EChartBox height={300} title="Matched daily returns" option={{
                  xAxis: { type: "value", name: plot.x_label, nameLocation: "middle", nameGap: 25 },
                  yAxis: { type: "value", name: plot.y_label },
                  tooltip: { trigger: "item" },
                  series: [{ type: "scatter", symbolSize: 5, data: plot.points.map((p: any) => ({name:p.date,value:[p.x,p.y]})) }]
                }}/>
                <p>{askResult.result.sources.join(" · ")} · Each point represents one matched return interval.</p>
                <button disabled={askExplainLoading} onClick={explainAskResultWithQwen}>{askExplainLoading?"Running Python tools…":"Deep comparison with Qwen"}</button>
                {askExplain?.bound_result_id===askResult.result_id && askExplain.error && <p role="alert">{askExplain.error}</p>}
                <PlotExplanation key={askResult.result_id} id={askResult.result_id} target={target} brief/>
              </section>;
            })()}
            {askResult.intent==="equity_pair" && askExplain?.report && askExplain.bound_result_id===askResult.result_id && <section className="qd-lab" style={{height:"auto"}}><Report key={askExplain.report.report_id} report={askExplain.report}/></section>}
            {/* 1. Multi-Series Research Explorer */}
            {askResult.intent === "research_explorer" && (
              <ResearchExplorerView
                result={askResult}
                askExplain={askExplain}
                askExplainLoading={askExplainLoading}
                onExplainWithQwen={explainAskResultWithQwen}
                onRerunOptions={(opts) => submitAskQuestion(askResult.question, opts)}
                onError={onError}
              />
            )}

            {/* 2. Company / Equity Catalog Resolution + Disambiguation + Price History + Latest Filing + Search Online */}
            {askResult.intent === "company_research" && (
              <div className="stack-sm" style={{ marginTop: 10 }} data-testid="company-research-view">
                {askResult.issuer_ledger?.ownership&&<IssuerEvidence ledger={askResult.issuer_ledger}/>}
                {askResult.nse_actions?.length>0&&<details className="panel-card">
                  <summary>NSE corporate actions · latest {askResult.nse_actions.length} by ex-date</summary>
                  <p>Symbol matches only. Check ISIN and announcement time before historical use.</p>
                  {askResult.nse_actions.map((a:any,i:number)=><p key={i}><a href={a.url} target="_blank" rel="noreferrer">{a.ex_date} · {a.isin}</a>　{a.subject}</p>)}
                </details>}
                {/* Plausible Matches Selector */}
                {(askResult.matches || []).length > 0 && (
                  <div className="panel-card" style={{ background: "#081018", padding: 8 }} data-testid="company-matches-bar">
                    <small style={{ color: "#94a3b8", display: "block", marginBottom: 4 }}>
                      Catalog matches ({askResult.matches.length}) — click to switch exact security:
                    </small>
                    <div className="row-gap" style={{ flexWrap: "wrap" }}>
                      {(askResult.matches || []).map((m: any) => {
                        const active = (selectedMatchId || askResult.selected_instrument?.instrument_id) === m.instrument_id;
                        return (
                          <button
                            key={m.instrument_id}
                            type="button"
                            className={`btn-xs ${active ? "btn-primary" : ""}`}
                            data-testid={`company-match-${m.instrument_id}`}
                            onClick={() => { if (!active) submitAskQuestion(askResult.question, { instrument_id: m.instrument_id }); }}
                          >
                            {m.symbol} · {m.company_name} ({m.segment} · {m.local_bars_1d} bars)
                          </button>
                        );
                      })}
                    </div>
                  </div>
                )}

                {/* Action Buttons: Price history · Latest filing · Search online · Explain with Qwen */}
                <div className="row-between" style={{ flexWrap: "wrap", gap: 6 }} data-testid="company-action-buttons">
                  <div className="row-gap">
                    <button
                      type="button"
                      className={companySubView === "price_history" ? "btn-primary" : ""}
                      data-testid="company-btn-price-history"
                      onClick={() => setCompanySubView("price_history")}
                    >
                      Price history
                    </button>
                    <button
                      type="button"
                      className={companySubView === "latest_filing" ? "btn-primary" : ""}
                      aria-busy={filingLoading} data-testid="company-btn-latest-filing"
                      disabled={filingLoading}
                      onClick={() =>
                        loadCompanyLatestFiling(
                          askResult.selected_instrument?.instrument_id,
                          askResult.question,
                        )
                      }
                    >
                      {filingLoading ? "Loading Filing..." : "Latest filing"}
                    </button>
                    <button
                      type="button"
                      className={companySubView === "search_online" ? "btn-primary" : ""}
                      aria-busy={standaloneWebLoading} data-testid="company-btn-search-online"
                      disabled={standaloneWebLoading}
                      onClick={() => {
                        const sel = askResult.selected_instrument;
                        runStandaloneOnlineSearch(
                          `${sel?.company_name || ""} ${sel?.symbol || ""} corporate announcement financial results NSE`.trim(),
                        );
                      }}
                    >
                      {standaloneWebLoading ? "Searching..." : "Search online"}
                    </button>
                  </div>
                  <button
                    type="button"
                    className="btn-xs"
                    hidden={companySubView === "latest_filing"} data-testid="ask-qwen-explain-btn"
                    disabled={askExplainLoading}
                    onClick={explainAskResultWithQwen}
                  >
                    {askExplainLoading ? "Explaining with Qwen..." : "Explain with Qwen"}
                  </button>
                </div>

                {/* Company KPI Strip */}
                <div className="kpi-strip">
                  <div className="kpi-box">
                    <small>SECURITY / ISIN</small>
                    <b style={{ fontSize: 11 }} data-testid="company-meta-symbol">
                      {askResult.selected_instrument?.symbol} · {askResult.selected_instrument?.isin || "n/a"}
                    </b>
                  </div>
                  <div className="kpi-box">
                    <small>LAST AVAILABLE DATE</small>
                    <b style={{ fontSize: 11 }} data-testid="company-last-date">
                      {askResult.price_history?.last_available_date || "No local bars"}
                    </b>
                  </div>
                  <div className="kpi-box">
                    <small>LOCAL HISTORY / CLOSE</small>
                    <b style={{ fontSize: 11 }} data-testid="company-last-close">
                      {askResult.price_history?.status === "ok"
                        ? `₹${fmtNum(askResult.price_history.last_close, 2)} (${askResult.price_history.total_bars} bars)`
                        : "0 local daily bars"}
                    </b>
                  </div>
                  <div className="kpi-box">
                    <small>QUERIED AT (IST)</small>
                    <b style={{ fontSize: 11 }} data-testid="ask-queried-at">
                      {askResult.queried_at_ist} IST
                    </b>
                  </div>
                </div>

                {/* Price History Sub-view */}
                {companySubView === "price_history" && (
                  <div className="panel-card" style={{ background: "#081018" }} data-testid="company-price-history-panel">
                    {askResult.price_history?.status === "ok" ? (
                      <>
                        <div className="row-between" style={{ marginBottom: 6 }}>
                          <strong>
                            Local Daily Price History ({askResult.price_history.first_available_date} to {askResult.price_history.last_available_date})
                          </strong>
                          <small className="mono" style={{ color: "#94a3b8" }}>
                            1D: {askResult.price_history.change_1d_pct ?? "—"}% | 20-bar: {askResult.price_history.return_20_bars_pct ?? "—"}% | 252-bar: {askResult.price_history.return_252_bars_pct ?? "—"}% | 52W High/Low: ₹{fmtNum(askResult.price_history.period_high_252, 2)} / ₹{fmtNum(askResult.price_history.period_low_252, 2)}
                          </small>
                        </div>
                        {companyPriceChartOption && (
                          <EChartBox
                            option={companyPriceChartOption}
                            height={260}
                            title={`${askResult.selected_instrument?.symbol || "Equity"} Close History`}
                          />
                        )}
                      </>
                    ) : (
                      <small className="mono" style={{ color: "#fbbf24" }}>
                        {(askResult.price_history?.limitations || ["No local daily OHLCV bars stored for this instrument."]).join(" ")}
                      </small>
                    )}

                    {askResult.price_history?.status !== "ok" && askResult.selected_instrument?.segment === "NSE_EQ" && (
                      <div className="row-gap">
                        <button disabled={!!historyRequest} onClick={() => downloadHistory(askResult.selected_instrument.symbol)}>
                          Download daily prices (Upstox)
                        </button>
                        <small role="status">{historyRequest}</small>
                      </div>
                    )}
                    <details style={{ marginTop: 8 }} data-testid="ask-calculation-details">
                      <summary style={{ cursor: "pointer", fontSize: 11.5, color: "#fbbf24" }}>
                        Calculation details (source, catalog ID &amp; adjustments)
                      </summary>
                      <div className="mono" style={{ fontSize: 11, color: "#cbd5e1", marginTop: 4 }}>
                        <div>Instrument ID: {askResult.selected_instrument?.instrument_id} | Segment: {askResult.selected_instrument?.segment}</div>
                        <div>Sector / Industry: {askResult.selected_instrument?.sector || "n/a"} / {askResult.selected_instrument?.industry || "n/a"}</div>
                        <div>Feed Sources: {(askResult.price_history?.sources || []).join(", ") || "None"} | Adjustment: {askResult.price_history?.adjustment || "n/a"}</div>
                        <div>Timeframes available: {(askResult.price_history?.timeframes_available || []).join(", ") || "None"}</div>
                      </div>
                    </details>
                  </div>
                )}

                {/* Latest Filing Sub-view */}
                {companySubView === "latest_filing" && (
                  <div className="panel-card" style={{ background: "#081018" }} data-testid="company-latest-filing-panel">
                    <a href={`https://www.nseindia.com/companies-listing/corporate-filings-announcements?symbol=${encodeURIComponent(askResult.selected_instrument.symbol)}`} target="_blank" rel="noreferrer">Open NSE announcements ↗</a>
                    {filingLoading && <small className="mono">Opening the latest NSE disclosure…</small>}
                    {!filingLoading && filingResult && (
                      <div className="stack-xs">
                        <div className="row-between" style={{ flexWrap: "wrap", gap: 6 }}>
                          <strong>Official Filing &amp; Verification Provenance</strong>
                          <div className="row-gap">
                            {filingResult.tavily_outcome && (
                              <span
                                className={`badge ${formatTavilyOutcomeLabel(filingResult.tavily_outcome).badgeClass}`}
                                data-testid="filing-tavily-outcome"
                              >
                                {formatTavilyOutcomeLabel(filingResult.tavily_outcome).text}
                              </span>
                            )}
                            {filingResult.primary_filing && (
                              <span
                                className={`badge ${provenanceBadge(filingResult.primary_filing).cls}`}
                                data-testid="filing-provenance-badge"
                              >
                                {provenanceBadge(filingResult.primary_filing).label}
                              </span>
                            )}
                          </div>
                        </div>

                        {filingResult.tavily_outcome?.message && (
                          <small className="mono" style={{ color: "#cbd5e1" }} data-testid="filing-tavily-message">
                            Tavily check: {filingResult.tavily_outcome.message}
                          </small>
                        )}

                        {filingResult.tavily_discovered_url && (
                          <div className="mono" style={{ fontSize: 11, color: "#7dd3fc" }} data-testid="filing-tavily-url">
                            Tavily-discovered URL:{" "}
                            <a href={filingResult.tavily_discovered_url} target="_blank" rel="noreferrer" style={{ color: "#7dd3fc" }}>
                              {filingResult.tavily_discovered_url}
                            </a>
                          </div>
                        )}

                        {filingResult.primary_filing ? (
                          <div className="panel-card" style={{ background: "#05090e", borderColor: "#38bdf8", padding: 8 }} data-testid="primary-filing-card">
                            <div className="row-between">
                              <strong>{filingResult.primary_filing.title}</strong>
                              <span className="badge badge-green">
                                {filingResult.primary_filing.filing_date}
                              </span>
                            </div>
                            <div className="mono" style={{ fontSize: 11, color: "#cbd5e1", marginTop: 4 }}>
                              <div>Publisher: {filingResult.primary_filing.publisher}</div>
                              <div>
                                Original document URL:{" "}
                                <a
                                  href={filingResult.primary_filing.original_document_url}
                                  target="_blank"
                                  rel="noreferrer"
                                  style={{ color: "#38bdf8" }}
                                  data-testid="filing-original-url"
                                >
                                  {filingResult.primary_filing.original_document_url}
                                </a>
                              </div>
                              <div>Page / Section used: <strong style={{ color: "#fbbf24" }} data-testid="filing-page-section">{filingResult.primary_filing.section_or_subject}</strong></div>

                              <div>SHA-256: {filingResult.primary_filing.content_sha256} | Nature: {filingResult.primary_filing.figure_vs_commentary}</div>
                            </div>
                            <div className="panel-card" style={{ marginTop: 6, background: "#0b131c", padding: 6 }} data-testid="filing-passage-excerpt">
                              <Reading title="Exchange disclosure · Subject" text={filingResult.primary_filing.filing_subject}/>
                              {/^https?:/.test(filingResult.primary_filing.original_document_url||"")&&<Action key={filingResult.primary_filing.original_document_url} label="Summarize this filing with Qwen" pending="Reading PDF pages with Qwen…" route="market/research/filing-action" body={{action:"summary",url:filingResult.primary_filing.original_document_url}}/>}
                              <details><summary>Verified passage excerpt · original PDF text</summary>
                                <Reading title="Source excerpt" text={filingResult.primary_filing.passage_excerpt}/>
                              </details>
                            </div>
                          </div>
                        ) : (
                          <small className="mono" style={{ color: "#fbbf24" }}>
                            Could not open an original filing PDF. Notices: {(filingResult.errors || []).join(" | ")}
                          </small>
                        )}

                        {(filingResult.recent_filings || []).length > 0 && (
                          <FilingFeed key={askResult.selected_instrument?.instrument_id} symbol={askResult.selected_instrument?.symbol} rows={filingResult.recent_filings} />
                        )}

                        {Array.isArray(filingResult.request_trace) && (
                          <div className="row-gap" style={{ flexWrap: "wrap" }} data-testid="filing-request-trace">
                            {filingResult.request_trace.map((st: any, idx: number) => (
                              <span key={idx} className="badge" style={{ fontSize: 10 }}>
                                {idx + 1}. {st.step}: {st.status}
                              </span>
                            ))}
                          </div>
                        )}
                      </div>
                    )}
                  </div>
                )}

                {/* Company Search Online Sub-view */}
                {companySubView === "search_online" && (
                  <OnlineEvidencePanel
                    webRes={standaloneWebRes}
                    webLoading={standaloneWebLoading}
                    hideSearchBar={true}
                  />
                )}

                {askExplain?.report && askExplain.bound_result_id===askResult.result_id && <section className="qd-lab" style={{height:"auto"}} data-testid="ask-qwen-box"><Report key={askExplain.report.report_id} report={askExplain.report}/></section>}
                {askExplain && !askExplain.report && askExplain.bound_result_id === askResult.result_id && (
                  <div className="panel-card" data-testid="ask-qwen-box" style={{ background: "#070c11", padding: 8 }}>
                    <div className="row-between">
                      <small className="mono" style={{ color: "#94a3b8" }}>
                        {askExplain.used_qwen ? `Qwen (${askExplain.model || "qwen3:4b"})` : "Deterministic Fallback"}
                      </small>
                      <span className={`badge ${askExplain.used_qwen ? "badge-cyan" : "badge-amber"}`}>
                        {askExplain.used_qwen ? "QWEN SUMMARY" : "DATABASE SUMMARY"}
                      </span>
                    </div>
                    <div className="mono" data-testid={askExplain.used_qwen && askExplain.text ? "ask-qwen-text" : "ask-fallback-summary"} style={{ marginTop: 6, color: "#e2e8f0", fontSize: 12 }}>
                      {askExplain.used_qwen && askExplain.text ? <Reading text={askExplain.text}/> : (
                        <>
                          {askExplain.error && <p role="alert">{askExplain.error}</p>}<strong>{askExplain.fallback_label || "Database summary."}</strong> {askExplain.fallback_text}
                        </>
                      )}
                    </div>
                  </div>
                )}
              </div>
            )}

            {/* 3. Unsupported Query Card */}
            {askResult.intent === "unsupported" && (
              <div style={{ marginTop: 8 }} data-testid="ask-unsupported-box">
                <small style={{ color: "#94a3b8", display: "block", marginBottom: 6 }}>
                  {capabilities.length ? "Available QuantDesk research capabilities:" : "Supported queries in QuantDesk:"}
                </small>
                <div className="row-gap" style={{ flexWrap: "wrap" }}>
                  {(askResult.supported_examples || []).map((ex: string, idx: number) => (
                    <button
                      key={idx}
                      type="button"
                      className="btn-xs"
                      data-testid={`ask-unsupported-example-${idx}`}
                      onClick={() => submitAskQuestion(ex)}
                    >
                      {ex}
                    </button>
                  ))}
                  <button
                    type="button"
                    className="btn-xs"
                    data-testid="unsupported-search-online-btn"
                    onClick={() => runStandaloneOnlineSearch(askResult.question)}
                  >
                    Search online for &ldquo;{askResult.question}&rdquo;
                  </button>
                </div>
                <small className="mono" style={{ display: "block", marginTop: 6, color: "#94a3b8" }}>
                  Queried at (IST): {askResult.queried_at_ist} IST
                </small>
              </div>
            )}

            {/* 4. Legacy Tool A & Tool B Cards */}
            {(askResult.intent === "daily_fii_coverage" || askResult.intent === "nifty_decline_after_fii_selling") && (
              <>
                <div className="kpi-strip" style={{ marginTop: 8 }}>
                  <div className="kpi-box">
                    <small>SOURCE &amp; VENUE</small>
                    <b style={{ fontSize: 11, overflowWrap: "anywhere" }} data-testid="ask-source-meta">
                      {askResult.intent === "daily_fii_coverage"
                        ? ((askResult.source_metadata?.sources || []).join(" · ") || "None")
                        : `${askResult.result?.venue_used || "None"}${askResult.source_metadata?.cash_sources?.length ? ` · ${askResult.source_metadata.cash_sources.join(", ")}` : ""}`}
                    </b>
                  </div>
                  <div className="kpi-box">
                    <small>OBSERVATION PERIOD</small>
                    <b style={{ fontSize: 11 }} data-testid="ask-obs-period">
                      {askResult.intent === "daily_fii_coverage"
                        ? (askResult.result?.observation_period || "None")
                        : (askResult.result?.usable_date_range || "None")}
                    </b>
                  </div>
                  <div className="kpi-box">
                    <small>SAMPLE SIZE</small>
                    <b style={{ fontSize: 11 }} data-testid="ask-sample-size">
                      {askResult.intent === "daily_fii_coverage"
                        ? `${askResult.result?.distinct_dates_count ?? 0} trading dates (${askResult.result?.eligible_rows_count ?? 0} rows)`
                        : askResult.result?.single_observation_warning
                          ? `${askResult.result?.outcome_fraction} (${Number(askResult.result?.observed_decline_rate_pct).toFixed(2)}% · single observation)`
                          : askResult.result?.outcome_fraction
                            ? `${askResult.result?.outcome_fraction} (${Number(askResult.result?.observed_decline_rate_pct).toFixed(2)}% · matched ${askResult.result?.matched_selling_days}/${askResult.result?.total_selling_days} selling days)`
                            : `0 matched / ${askResult.result?.total_selling_days ?? 0} selling (${askResult.result?.total_eligible_cash_sessions ?? 0} eligible)`}
                    </b>
                  </div>
                  <div className="kpi-box">
                    <small>{askResult.intent === "daily_fii_coverage" ? "LATEST TRADING DATE" : "INDEX SERIES"}</small>
                    <b style={{ fontSize: 11 }} data-testid="ask-extra-metric">
                      {askResult.intent === "daily_fii_coverage"
                        ? (askResult.result?.latest_trading_date || "None")
                        : `${askResult.result?.index_series?.instrument_id || "NSE_INDEX|Nifty 50"} (${askResult.result?.index_series?.available ? "1d OK" : "MISSING"})`}
                    </b>
                  </div>
                  <div className="kpi-box">
                    <small>QUERIED AT (IST)</small>
                    <b style={{ fontSize: 11 }} data-testid="ask-queried-at">
                      {askResult.queried_at_ist} IST
                    </b>
                  </div>
                  <div className="kpi-box">
                    <small>LAST SUCCESSFUL SYNC</small>
                    <b style={{ fontSize: 11 }} data-testid="ask-last-sync">
                      {askResult.last_successful_sync_ist ? formatSyncTimestamp(askResult.last_successful_sync_ist) : "Not recorded"}
                    </b>
                  </div>
                </div>

                {askResult.limitations?.length > 0 && (
                  <div style={{ marginTop: 6 }} data-testid="ask-limitations">
                    {(askResult.limitations || []).map((lim: string, i: number) => (
                      <small key={i} className="mono" style={{ display: "block", color: "#fbbf24" }}>
                        Limitation: {lim}
                      </small>
                    ))}
                  </div>
                )}

                <div className="row-between" style={{ marginTop: 8, alignItems: "flex-start" }}>
                  <details data-testid="ask-how-calculated" style={{ flex: 1, marginRight: 10 }}>
                    <summary style={{ cursor: "pointer", fontSize: 11.5, color: "#94a3b8" }}>
                      How this was calculated / Calculation details
                    </summary>
                    <div className="mono" style={{ marginTop: 6, fontSize: 11, color: "#cbd5e1", lineHeight: 1.5 }}>
                      <div>Formula: {askResult.calculation?.formula}</div>
                      {askResult.intent === "daily_fii_coverage" ? (
                        <>
                          <div>Filters: {(askResult.calculation?.filters || []).join("; ")}</div>
                          <div>Deduplication: {askResult.calculation?.deduplication}</div>
                        </>
                      ) : (
                        <>
                          <div>Selling rule: {askResult.calculation?.selling_rule}</div>
                          <div>Decline rule: {askResult.calculation?.decline_rule}</div>
                          <div>
                            Venue: {askResult.result?.venue_used || "None"}
                            {askResult.result?.venue_fallback_used ? " (fallback)" : ""} · Index series: {askResult.calculation?.index_series}
                          </div>
                          {askResult.result?.venue_fallback_note && (
                            <div>Venue note: {askResult.result.venue_fallback_note}</div>
                          )}
                          <div>
                            Matched: {askResult.result?.matched_selling_days ?? 0} (declines {askResult.result?.decline_count ?? 0}, flat {askResult.result?.flat_count ?? 0}, rise {askResult.result?.rise_count ?? 0}) · Unmatched: {askResult.result?.unmatched_selling_days ?? 0}
                            {Object.keys(askResult.result?.unmatched_reasons || {}).length
                              ? ` (${Object.entries(askResult.result.unmatched_reasons).map(([k, v]) => `${k}: ${v}`).join(", ")})`
                              : ""}
                            {askResult.result?.conflicted_excluded_sessions > 0
                              ? ` · Conflicts excluded: ${askResult.result.conflicted_excluded_sessions}`
                              : ""}
                          </div>
                          {askResult.result?.sample_pairs_preview?.[0] && (
                            <div data-testid="ask-sample-pair-row">
                              Sample pair: {askResult.result.sample_pairs_preview[0].selling_session} (FII net {askResult.result.sample_pairs_preview[0].fii_net_cr} Cr, Nifty close {askResult.result.sample_pairs_preview[0].nifty_close_t}) → {askResult.result.sample_pairs_preview[0].next_session} (Nifty close {askResult.result.sample_pairs_preview[0].nifty_close_next}, {askResult.result.sample_pairs_preview[0].outcome})
                            </div>
                          )}
                          <div>Calendar rule: {askResult.calculation?.calendar_rule}</div>
                        </>
                      )}
                    </div>
                  </details>

                  <button
                    type="button"
                    data-testid="ask-qwen-explain-btn"
                    disabled={askExplainLoading || askLoading}
                    onClick={explainAskResultWithQwen}
                  >
                    {askExplainLoading ? "Explaining with Qwen..." : "Explain with Qwen"}
                  </button>
                </div>

                {askExplain && askExplain.bound_result_id === askResult.result_id && (
                  <div
                    className="panel-card"
                    data-testid="ask-qwen-box"
                    style={{ marginTop: 8, padding: 8, background: "#070c11", borderColor: "#334155" }}
                  >
                    <div className="row-between">
                      <small className="mono" style={{ color: "#94a3b8" }}>
                        {askExplain.used_qwen
                          ? `Qwen (${askExplain.model || "qwen3:4b"} · Fresh · Grounded · ${askExplain.duration_ms ?? 0}ms${askExplain.eval_count != null ? ` · tokens=${askExplain.prompt_eval_count ?? 0}+${askExplain.eval_count}` : ""}${askExplain.done_reason ? ` · reason=${askExplain.done_reason}` : ""})`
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
                    {askExplain.used_qwen && askExplain.text ? (
                      <div className="mono" data-testid="ask-qwen-text" style={{ marginTop: 6, color: "#e2e8f0", fontSize: 12 }}>
                        <Reading text={askExplain.text}/>
                      </div>
                    ) : (
                      <div className="mono" data-testid="ask-fallback-summary" style={{ marginTop: 6, color: "#e2e8f0", fontSize: 12 }}>
                        <strong>{askExplain.fallback_label || "Database summary."}</strong> {askExplain.fallback_text}
                      </div>
                    )}
                  </div>
                )}
              </>
            )}
          </div>
        )}
      </div>
    </div>
  );
}


function IssuerEvidence({ledger}:{ledger:any}){
  const {ownership,results,disclosures,latest}=ledger;
  const now=ownership[0], quarter=results[0];
  if(!now&&!quarter&&!latest.length)return null;
  const cr=(n:number|null)=>n==null?"—":"₹"+fmtNum(n/1e7,2)+" cr";
  return <section className="qd-story">
    <h3>Exchange filings · what was reported</h3>
    {now&&<><p>For the period ending <strong>{now.period}</strong>, promoters held {now.promoter_pct==null?"an undisclosed percentage":fmtNum(now.promoter_pct)+"%"} and public shareholders held {now.public_pct==null?"an undisclosed percentage":fmtNum(now.public_pct)+"%"}. {now.shares!=null&&<>The filing reported <strong>{fmtNum(now.shares,0)} shares</strong>.</>} <a href={now.url} target="_blank" rel="noreferrer">Ownership filing ↗</a></p>
    <small>Public holding and the index investible weight factor are different measures.</small></>}
    {quarter&&<><p>Latest parsed consolidated quarter ending <strong>{quarter.period}</strong> · Newer reports may exist.</p>
      <div className="qd-stats"><div>Operating revenue<b>{cr(quarter.revenue_inr)}</b></div><div>Profit for the period<b>{cr(quarter.profit_inr)}</b></div><div>Basic EPS<b>{quarter.basic_eps_inr==null?"—":"₹"+fmtNum(quarter.basic_eps_inr)}</b></div></div></>}
    {[[ownership,"Ownership history"],[results,"Quarterly results"],[disclosures,"Classified announcements"],[latest,"Latest announcements"]].map(([items,title])=>items.length>0&&<details key={title}>
      <summary>{title} · latest {items.length}</summary>
      {items.map((f:any)=><p key={f.record_id+f.available_at}><a href={f.url} target="_blank" rel="noreferrer">{f.period} · {f.label} ↗</a> · Published {f.available_at.slice(0,19).replace("T"," ")} IST
        {f.kind==="shp"&&<> · Shares {fmtNum(f.shares,0)} · Promoter % {fmtNum(f.promoter_pct)} · Public % {fmtNum(f.public_pct)}</>}
        {f.kind==="res"&&<> · Revenue {cr(f.revenue_inr)} · Profit {cr(f.profit_inr)} · EPS ₹ {fmtNum(f.basic_eps_inr)}</>}</p>)}
    </details>)}
    <small>Matched by reported symbol. An announcement alone does not confirm an ex-date. Missing figures are shown as dashes.</small>
  </section>
}
