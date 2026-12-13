import React, { useState } from "react";

export function formatTavilyOutcomeLabel(tav: any): { text: string; badgeClass: string } {
  const outcome = String(tav?.outcome || tav?.status || "unknown");
  const code = tav?.http_status ? ` (HTTP ${tav.http_status})` : "";
  switch (outcome) {
    case "success":
    case "ready":
      return {
        text: `Tavily: Success (${tav?.lead_count ?? 0} leads${code})`,
        badgeClass: "badge-green",
      };
    case "missing_key":
      return {
        text: "Tavily: Missing API key (TAVILY_API_KEY not set in backend)",
        badgeClass: "badge-amber",
      };
    case "auth_failed":
      return {
        text: `Tavily: Authentication failed${code}`,
        badgeClass: "badge-red",
      };
    case "quota_exceeded":
      return {
        text: `Tavily: Quota / rate limit exceeded${code}`,
        badgeClass: "badge-red",
      };
    case "timeout":
      return {
        text: `Tavily: Request timed out${code}`,
        badgeClass: "badge-amber",
      };
    case "zero_results":
      return {
        text: `Tavily: 0 results returned${code}`,
        badgeClass: "badge-amber",
      };
    case "skipped_direct_url":
    case "disabled_by_caller":
      return {
        text: "Tavily: Skipped (direct source mode)",
        badgeClass: "badge-cyan",
      };
    default:
      return {
        text: `Tavily: ${outcome}${code}`,
        badgeClass: "badge-amber",
      };
  }
}

export function provenanceBadge(it: any): { label: string; cls: string } {
  const mode = String(it?.provenance_mode || it?.retrieval_path || "");
  if (mode === "cached" || it?.from_cache) {
    return { label: "CACHED VERIFIED", cls: "badge-amber" };
  }
  if (mode.includes("tavily")) {
    return { label: "TAVILY DISCOVERY", cls: "badge-cyan" };
  }
  if (mode.includes("direct_official")) {
    return { label: "DIRECT OFFICIAL ARCHIVE", cls: "badge-green" };
  }
  if (mode.includes("direct_url")) {
    return { label: "DIRECT SOURCE", cls: "badge-cyan" };
  }
  return { label: mode.toUpperCase() || "WEB SOURCE", cls: "badge-amber" };
}

export function Overview({report}:{report:any}) {
  if(!report?.notice && !report?.overview) return null;
  return <section className="qd-overview">
    {report.overview && <h3>Research overview · Qwen</h3>}
    {report.overview?.map((row:any,i:number)=><React.Fragment key={i}>{row.section&&row.section!==report.overview[i-1]?.section&&<h4>{row.section}</h4>}<p>{row.claim} {row.sources.map((n:number)=>
      <a key={n} href={report.sources[n-1].url} target="_blank" rel="noreferrer">[{n}] </a>)}</p></React.Fragment>)}
    {report.comparisons?.map((v:any,i:number)=><details key={i} open={v.conflict}>
      <summary>FY ending {v.fy_end} · {v.scope} {v.metric} · {v.conflict?"Conflicting figures":"Matching figures"} · {v.preferred?"Preferred ₹"+v.preferred.crore+" crore":"Unresolved"}</summary>
      {v.observations.map((x:any,j:number)=><p key={j}><a href={report.sources[x.source-1].url} target="_blank" rel="noreferrer">[{x.source}]</a> {x.excerpt}</p>)}
    </details>)}
    <small>{report.notice}</small>
    <ol>{report.sources?.map((s:any,i:number)=><li key={i}><a href={s.url} target="_blank" rel="noreferrer">{s.title || s.domain}</a> · {s.authority} · {s.published_at || "Date unknown"} · {s.page_or_table_ref} {s.from_cache && " · cached"}</li>)}</ol>
  </section>;
}

export function OnlineEvidencePanel({
  webRes,
  webLoading,
  queryValue,
  onQueryChange,
  onRunSearch,
  hideSearchBar = false,
}: {
  webRes: any;
  webLoading: boolean;
  queryValue?: string;
  onQueryChange?: (val: string) => void;
  onRunSearch?: (overrideQuery?: string) => void;
  hideSearchBar?: boolean;
}) {
  const [selectedPassage, setSelectedPassage] = useState<any>(null);
  const tavInfo = webRes?.tavily_outcome ? formatTavilyOutcomeLabel(webRes.tavily_outcome) : null;

  return (
    <div className="panel-card" style={{ background: "#081018" }} data-testid="find-online-evidence-panel">
      <div className="row-between" style={{ flexWrap: "wrap", gap: 6 }}>
        <div>
          <h3>Online Evidence &amp; Provider Diagnostics</h3>
          <small style={{ color: "#94a3b8" }}>
            Separates Found on Web leads from Source Verified documents. Official archives and cached records remain labeled separately from Tavily leads.
          </small>
        </div>
        <div className="row-gap">
          {tavInfo && (
            <span className={`badge ${tavInfo.badgeClass}`} data-testid="tavily-outcome-badge">
              {tavInfo.text}
            </span>
          )}
          {webRes?.path_used && <span className="badge badge-cyan">{webRes.path_used}</span>}
        </div>
      </div>

      {!hideSearchBar && onRunSearch && (
        <div className="row-gap" style={{ marginTop: 8 }}>
          <input
            type="text"
            data-testid="online-evidence-input"
            value={queryValue ?? ""}
            onChange={(e) => onQueryChange?.(e.target.value)}
            style={{ flex: 1 }}
            placeholder="e.g. Brent crude oil EIA spot, Motilal Oswal filing, or NSDL FPI archive"
            onKeyDown={(e) => {
              if (e.key === "Enter") {
                e.preventDefault();
                onRunSearch(queryValue);
              }
            }}
          />
          <button
            type="button"
            className="btn-primary"
            data-testid="find-online-evidence-btn"
            disabled={webLoading}
            onClick={() => onRunSearch(queryValue)}
          >
            {webLoading ? "Searching Online..." : "Find Online Evidence"}
          </button>
        </div>
      )}

      {webRes && (
        <div className="stack-xs" style={{ marginTop: 8 }} data-testid="online-evidence-results">
          <Overview report={webRes}/>
          {webRes.tavily_outcome?.message && (
            <small className="mono" style={{ color: "#cbd5e1" }} data-testid="tavily-outcome-detail">
              Provider status: {webRes.tavily_outcome.message}
              {webRes.tavily_outcome.latency_ms ? ` (${webRes.tavily_outcome.latency_ms} ms)` : ""}
            </small>
          )}

          {Array.isArray(webRes.request_trace) && webRes.request_trace.length > 0 && (
            <div className="row-gap" style={{ flexWrap: "wrap" }} data-testid="online-request-trace">
              {webRes.request_trace.map((step: any, idx: number) => (
                <span key={idx} className="badge" style={{ fontSize: 10 }}>
                  {idx + 1}. {step.step}: {step.status}
                </span>
              ))}
            </div>
          )}

          {webRes.errors?.length > 0 && (
            <small className="mono" style={{ color: "#fbbf24" }} data-testid="online-evidence-errors">
              Notices: {webRes.errors.join(" | ")}
            </small>
          )}

          {(webRes.web_leads || []).length > 0 && (
            <div className="panel-card" style={{ background: "#070c12", padding: 6 }} data-testid="tavily-web-leads">
              <strong style={{ fontSize: 11, color: "#38bdf8" }}>
                Found on Web (Tavily Leads — {webRes.web_leads.length})
              </strong>
              {(webRes.web_leads || []).map((ld: any, idx: number) => (
                <div key={idx} style={{ marginTop: 4, borderTop: idx ? "1px solid #1e293b" : "none", paddingTop: idx ? 4 : 0 }}>
                  <div className="row-between">
                    <a href={ld.url} target="_blank" rel="noreferrer" style={{ color: "#7dd3fc", fontSize: 11 }}>
                      {ld.title || ld.url}
                    </a>
                    <span className="badge badge-amber">{ld.state || "found_on_web"}</span>
                  </div>
                  {ld.snippet && (
                    <small className="mono" style={{ display: "block", color: "#94a3b8", fontSize: 10.5 }}>
                      {ld.snippet}
                    </small>
                  )}
                </div>
              ))}
            </div>
          )}

          {(webRes.items || []).map((it: any, i: number) => {
            const pBadge = provenanceBadge(it);
            return (
              <div key={i} className="panel-card" style={{ background: "#0b131c", padding: 6 }} data-testid={`online-item-${i}`}>
                <div className="row-between" style={{ flexWrap: "wrap", gap: 6 }}>
                  <div>
                    <strong>{it.publisher}: {it.title}</strong>
                    <div className="mono" style={{ fontSize: 10.5, color: "#94a3b8" }}>
                      URL:{" "}
                      <a href={it.url} target="_blank" rel="noreferrer" style={{ color: "#7dd3fc" }}>
                        {it.url}
                      </a>{" "}
                      | Period: {it.observation_period || "N/A"} | PubDate Known: {String(it.publication_date_known)}
                    </div>
                  </div>
                  <div className="row-gap">
                    <span className={`badge ${pBadge.cls}`}>{pBadge.label}</span>
                    <span className={`badge ${it.source_verified ? "badge-green" : "badge-red"}`}>
                      {it.state}
                    </span>
                    <span className={`badge ${it.eligible_for_numerical_analysis ? "badge-cyan" : "badge-amber"}`}>
                      {it.eligible_for_numerical_analysis ? "NUMERICAL ELIGIBLE" : "CITATION ONLY"}
                    </span>
                    {it.source_verified && (
                      <button type="button" className="btn-xs" onClick={() => setSelectedPassage(it)}>
                        Open Passage
                      </button>
                    )}
                  </div>
                </div>
                {it.rejection_reason && (
                  <small className="mono" style={{ color: "#cbd5e1", display: "block", marginTop: 3 }}>
                    Gate note: {it.rejection_reason}
                  </small>
                )}
              </div>
            );
          })}

          {selectedPassage && (
            <div className="panel-card" style={{ background: "#05090e", borderColor: "#fbbf24" }} data-testid="evidence-passage-viewer">
              <div className="row-between">
                <strong>
                  {selectedPassage.page_or_table_ref} ({selectedPassage.figure_vs_commentary})
                </strong>
                <button type="button" className="btn-xs" onClick={() => setSelectedPassage(null)}>
                  Close
                </button>
              </div>
              <div className="mono" style={{ fontSize: 10.5, color: "#94a3b8" }}>
                Origin: {provenanceBadge(selectedPassage).label} | SHA-256: {selectedPassage.raw_sha256} | Published: {selectedPassage.published_at || "Unknown"}
              </div>
              <p className="mono" style={{ fontSize: 11, color: "#e2e8f0", margin: "4px 0 0 0", whiteSpace: "pre-wrap" }}>
                {selectedPassage.passage_excerpt}
              </p>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
