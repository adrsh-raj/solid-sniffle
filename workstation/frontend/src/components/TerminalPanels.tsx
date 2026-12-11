import React, { useEffect, useMemo, useRef, useState } from "react";
import { api, fmtInr, fmtNum } from "../api";
import { formatFeedDate } from "../feedDates";
import { Dataset } from "./DataFeeds";
import { EChartBox } from "./EChartBox";
import { ResearchExplorerView } from "./ResearchExplorerView";
import { VirtualGrid } from "./VirtualGrid";

export function SignalLabPanel({
  datasetId,
  strategy,
  params,
  symbol,
  sigLab,
  onRunDiagnostics,
  busy,
  onError,
}: {
  datasetId: string;
  strategy: string;
  params: Record<string, any>;
  symbol: string | null;
  sigLab: any;
  onRunDiagnostics: (preproc: string[]) => Promise<void>;
  busy: boolean;
  onError: (msg: string) => void;
}) {
  const [preproc, setPreproc] = useState<string[]>(["winsorise", "z_score"]);
  const [orthoRes, setOrthoRes] = useState<any>(null);
  const [combMethod, setCombMethod] = useState("ic_weighted");
  const [combRes, setCombRes] = useState<any>(null);

  const diag = sigLab?.diagnostics;
  const decayOption = useMemo(() => {
    if (!diag?.decay_curve?.length) return null;
    return {
      tooltip: { trigger: "axis" },
      grid: { left: 52, right: 20, top: 20, bottom: 32 },
      xAxis: { type: "category", data: diag.decay_curve.map((x: any) => `${x.horizon}d`) },
      yAxis: { type: "value", splitLine: { lineStyle: { color: "#1e293b" } } },
      series: [
        {
          type: "bar",
          name: "Mean IC",
          data: diag.decay_curve.map((x: any) => x.mean_ic ?? x.metric ?? 0),
          itemStyle: { color: "#fbbf24" },
        },
      ],
    };
  }, [diag]);

  const quantOption = useMemo(() => {
    if (!diag?.horizons) return null;
    const keys = Object.keys(diag.horizons);
    const firstKey =
      keys.find((k) => {
        const q = diag.horizons[k]?.quantiles;
        return Array.isArray(q) ? q.length > 0 : Boolean(q?.quantiles?.length);
      }) || keys[0];
    const rawQ = diag.horizons[firstKey]?.quantiles;
    const qs = Array.isArray(rawQ) ? rawQ : rawQ?.quantiles || [];
    if (!qs?.length) return null;
    return {
      tooltip: { trigger: "axis" },
      grid: { left: 55, right: 20, top: 20, bottom: 32 },
      xAxis: { type: "category", data: qs.map((q: any) => `Q${q.quantile}`) },
      yAxis: { type: "value", axisLabel: { formatter: (v: number) => `${(v * 100).toFixed(2)}%` }, splitLine: { lineStyle: { color: "#1e293b" } } },
      series: [
        {
          type: "bar",
          name: `Mean Fwd Return (${firstKey}d)`,
          data: qs.map((q: any) => q.mean_return ?? 0),
          itemStyle: { color: "#34d399" },
        },
      ],
    };
  }, [diag]);

  async function runOrtho() {
    if (!datasetId) return;
    try {
      const r = await api("research/orthogonalise", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          dataset: datasetId,
          target_strategy: strategy,
          factor_strategies: ["cross_sectional_momentum", "trailing_volatility"],
          horizon: 5,
          params,
        }),
      });
      setOrthoRes(r);
    } catch (e) {
      onError(String(e));
    }
  }

  async function runCombine() {
    if (!datasetId) return;
    try {
      const r = await api("research/combine", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          dataset: datasetId,
          strategies: [strategy, "cross_sectional_momentum", "trailing_volatility"],
          method: combMethod,
          horizon: 5,
          min_train_dates: 20,
          params,
        }),
      });
      setCombRes(r);
    } catch (e) {
      onError(String(e));
    }
  }

  return (
    <div className="stack-md">
      <div className="panel-card">
        <div className="row-between">
          <h2>Signal Research Lab · {strategy} {symbol ? `(${symbol})` : "(Cross-Section)"}</h2>
          <div className="row-gap">
            {(["winsorise", "z_score", "rank_normalise", "sector_neutralise"] as const).map((step) => (
              <label key={step} className="inline-check">
                <input
                  type="checkbox"
                  checked={preproc.includes(step)}
                  onChange={(e) =>
                    setPreproc((p) => (e.target.checked ? [...p, step] : p.filter((x) => x !== step)))
                  }
                />
                {step}
              </label>
            ))}
            <button type="button" className="btn-primary" disabled={!datasetId || busy} onClick={() => onRunDiagnostics(preproc)}>
              {busy ? "Computing..." : "Compute IC Diagnostics"}
            </button>
          </div>
        </div>
        {!diag ? (
          <p className="empty-state">Select a dataset & strategy and click Compute IC Diagnostics (or enter `IC {strategy}` in command bar).</p>
        ) : (
          <div className="stack-sm">
            <div className="kpi-strip">
              <div className="kpi-box"><small>MODE</small><b>{diag.mode?.toUpperCase()}</b></div>
              <div className="kpi-box"><small>HALF-LIFE</small><b>{(diag.alpha_half_life_sessions ?? diag.alpha_half_life_days) != null ? `${fmtNum(diag.alpha_half_life_sessions ?? diag.alpha_half_life_days)}d` : "—"}</b></div>
              <div className="kpi-box"><small>RECOMMENDED HOLD</small><b>{(diag.recommended_holding_horizon ?? diag.recommended_holding_period) != null ? `${diag.recommended_holding_horizon ?? diag.recommended_holding_period}d` : "—"}</b></div>
              <div className="kpi-box"><small>COVERAGE</small><b>{fmtNum((diag.coverage?.coverage_ratio ?? 0) * 100)}%</b></div>
              {diag.fundamental_law && (
                <div className="kpi-box" title="Fundamental Law check using eigenvalue effective breadth"><small>FUNDAMENTAL IR</small><b>{fmtNum(diag.fundamental_law.predicted_ir)} vs {fmtNum(diag.fundamental_law.realized_ir)}</b></div>
              )}
            </div>
            <div className="grid-2">
              <EChartBox title={`IC Decay (${strategy})`} option={decayOption} height={240} />
              <EChartBox title={`Quantile Forward Returns`} option={quantOption} height={240} />
            </div>
            <VirtualGrid
              title="IC Horizons Matrix"
              height={190}
              rows={Object.entries(diag.horizons || {}).map(([h, d]: [string, any]) => {
                const q = Array.isArray(d.quantiles) ? {} : (d.quantiles || {});
                return {
                  horizon: `${h}d`,
                  mean_ic: d.mean_ic ?? d.ts_spearman_corr,
                  icir: d.icir ?? d.ts_pearson_corr,
                  hac_t_stat: d.hac_t_stat,
                  hit_rate: d.ic_hit_rate ?? d.hit_rate,
                  spread_ls_gross: d.quantile_spread_gross ?? q.gross_spread ?? d.long_short_spread,
                  spread_ls_net: d.quantile_spread_net ?? q.net_spread,
                  monotonicity: d.monotonicity ?? q.monotonicity,
                  turnover: d.turnover ?? q.mean_turnover,
                  breakeven_bps: d.breakeven_cost_bps ?? q.breakeven_cost_bps,
                };
              })}
            />
          </div>
        )}
      </div>

      <div className="grid-2">
        <div className="panel-card">
          <div className="row-between">
            <h3>Orthogonalisation & Residual Alpha</h3>
            <button type="button" disabled={!datasetId} onClick={runOrtho}>Run Orthogonalise</button>
          </div>
          {!orthoRes ? (
            <p className="empty-state">Regresses {strategy} on existing factors to verify independent residual IC.</p>
          ) : (
            <div className="kpi-strip">
              <div className="kpi-box"><small>RAW IC</small><b>{fmtNum(orthoRes.raw_ic, 4)}</b></div>
              <div className="kpi-box"><small>RESIDUAL IC</small><b>{fmtNum(orthoRes.residual_ic, 4)}</b></div>
              <div className="kpi-box"><small>MEAN FACTOR R²</small><b>{fmtNum(orthoRes.mean_factor_r2, 4)}</b></div>
            </div>
          )}
        </div>

        <div className="panel-card">
          <div className="row-between">
            <h3>Walk-Forward Signal Stacking</h3>
            <div className="row-gap">
              <select value={combMethod} onChange={(e) => setCombMethod(e.target.value)}>
                {["equal", "ic_weighted", "icir_weighted", "shrinkage", "pca", "ridge", "gbm"].map((m) => (
                  <option key={m}>{m}</option>
                ))}
              </select>
              <button type="button" disabled={!datasetId} onClick={runCombine}>Combine OOS</button>
            </div>
          </div>
          {!combRes ? (
            <p className="empty-state">Chronological walk-forward stacking across signals (PCA/Ridge/GBM fit on training only).</p>
          ) : (
            <div className="kpi-strip">
              <div className="kpi-box"><small>METHOD</small><b>{combRes.method}</b></div>
              <div className="kpi-box"><small>OOS DATES</small><b>{combRes.evaluated_dates}</b></div>
              <div className="kpi-box"><small>5D IC</small><b>{fmtNum(combRes.oos_diagnostics?.horizons?.["5"]?.mean_ic, 4)}</b></div>
              <div className="kpi-box"><small>5D ICIR</small><b>{fmtNum(combRes.oos_diagnostics?.horizons?.["5"]?.icir, 3)}</b></div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

export function PortfolioRiskPanel({
  datasetId,
  strategy,
  params,
  capital,
  lakhCrore,
  onError,
}: {
  datasetId: string;
  strategy: string;
  params: Record<string, any>;
  capital: number;
  lakhCrore: boolean;
  onError: (s: string) => void;
}) {
  const [method, setMethod] = useState("cost_aware");
  const [nameCap, setNameCap] = useState(0.30);
  const [secCap, setSecCap] = useState(0.55);
  const [grossCap, setGrossCap] = useState(1.0);
  const [optRes, setOptRes] = useState<any>(null);
  const [factorRes, setFactorRes] = useState<any>(null);
  const [busy, setBusy] = useState(false);

  async function runOptimize() {
    if (!datasetId) return;
    setBusy(true);
    try {
      const r = await api("portfolio/optimize", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          dataset: datasetId,
          method,
          strategy,
          params,
          constraints: {
            per_name_cap: nameCap,
            sector_cap: secCap,
            gross_cap: grossCap,
            capital,
          },
        }),
      });
      setOptRes(r);
      const fm = await api("risk/factor-model", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ dataset: datasetId, weights: r.executable_weights }),
      });
      setFactorRes(fm);
    } catch (e) {
      onError(String(e));
    } finally {
      setBusy(false);
    }
  }

  const secRiskOpt = useMemo(() => {
    const bySec = factorRes?.decomposition?.risk_by_sector || optRes?.risk_decomposition?.risk_by_sector;
    if (!bySec) return null;
    const secs = Object.keys(bySec);
    return {
      tooltip: { trigger: "axis" },
      grid: { left: 60, right: 20, top: 20, bottom: 32 },
      xAxis: { type: "category", data: secs },
      yAxis: { type: "value", splitLine: { lineStyle: { color: "#1e293b" } } },
      series: [{ type: "bar", name: "Component Risk", data: secs.map((s) => bySec[s]), itemStyle: { color: "#38bdf8" } }],
    };
  }, [optRes, factorRes]);

  return (
    <div className="stack-md">
      <div className="panel-card">
        <div className="row-between">
          <h2>Portfolio Construction & Barra Factor Model</h2>
          <div className="row-gap">
            <select value={method} onChange={(e) => setMethod(e.target.value)}>
              {["equal", "inverse_vol", "erc", "hrp", "shrinkage_mvo", "black_litterman", "cost_aware"].map((m) => (
                <option key={m}>{m}</option>
              ))}
            </select>
            <label className="inline-num">Name cap <input type="number" step="0.05" value={nameCap} onChange={(e) => setNameCap(+e.target.value)} /></label>
            <label className="inline-num">Sec cap <input type="number" step="0.05" value={secCap} onChange={(e) => setSecCap(+e.target.value)} /></label>
            <label className="inline-num">Gross cap <input type="number" step="0.1" value={grossCap} onChange={(e) => setGrossCap(+e.target.value)} /></label>
            <button type="button" className="btn-primary" disabled={!datasetId || busy} onClick={runOptimize}>
              {busy ? "Optimizing..." : "Optimize Portfolio"}
            </button>
          </div>
        </div>
        {!optRes ? (
          <p className="empty-state">Select a multi-symbol dataset and click Optimize Portfolio (command: `OPT {method}`).</p>
        ) : (
          <div className="stack-sm">
            <div className="kpi-strip">
              <div className="kpi-box"><small>SOLVER</small><b>{optRes.solver_status}</b></div>
              <div className="kpi-box"><small>FEASIBLE</small><b className={optRes.feasible ? "ok-txt" : "bad-txt"}>{optRes.feasible ? "YES" : "NO (SAFE FALLBACK)"}</b></div>
              <div className="kpi-box"><small>GROSS / CASH</small><b>{fmtNum(optRes.gross_exposure * 100)}% / {fmtNum(optRes.cash_weight * 100)}%</b></div>
              <div className="kpi-box"><small>PORTFOLIO VOL (ANN)</small><b>{fmtNum((optRes.risk_decomposition?.portfolio_vol_annual ?? 0) * 100)}%</b></div>
              <div className="kpi-box"><small>BETA / TE</small><b>{fmtNum(optRes.risk_decomposition?.portfolio_beta)} / {fmtNum((optRes.risk_decomposition?.tracking_error_annual ?? 0) * 100)}%</b></div>
              <div className="kpi-box"><small>EFF. BETS / HHI</small><b>{fmtNum(optRes.risk_decomposition?.effective_number_of_bets)} / {fmtNum(optRes.risk_decomposition?.hhi, 3)}</b></div>
            </div>
            {optRes.disabled_factors && Object.keys(optRes.disabled_factors).length > 0 && (
              <div className="warn-banner">
                Missing factor inputs deactivated (never faked): {Object.entries(optRes.disabled_factors).map(([k, v]) => `${k} -> ${v}`).join(" · ")}
              </div>
            )}
            <div className="grid-2">
              <VirtualGrid
                title="Executable Weights & Component Risk"
                height={240}
                rows={Object.keys(optRes.executable_weights || {}).map((s) => ({
                  symbol: s,
                  continuous_w: optRes.continuous_weights?.[s],
                  executable_w: optRes.executable_weights?.[s],
                  shares: optRes.executable_shares?.[s],
                  notional: fmtInr((optRes.executable_weights?.[s] ?? 0) * capital, lakhCrore),
                  marginal_risk: optRes.risk_decomposition?.marginal_risk_by_symbol?.[s],
                  component_risk: optRes.risk_decomposition?.component_risk_by_symbol?.[s],
                }))}
              />
              <EChartBox title="Risk Contribution by Sector" option={secRiskOpt} height={240} />
            </div>
            <div className="row-between">
              <small className="mono">Binding Constraints: {(optRes.binding_constraints || []).join(", ") || "None"}</small>
              <small className="mono">Shadow Prices: {JSON.stringify(optRes.shadow_prices || {})}</small>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

export function ValidationPanel({
  datasetId,
  strategy,
  params,
  capital,
  valRes,
  setValRes,
  onError,
}: {
  datasetId: string;
  strategy: string;
  params: Record<string, any>;
  capital: number;
  valRes: any;
  setValRes: (v: any) => void;
  onError: (s: string) => void;
}) {
  const [wfRes, setWfRes] = useState<any>(null);
  const [stabRes, setStabRes] = useState<any>(null);
  const [holdoutStatus, setHoldoutStatus] = useState<any>(null);
  const [reviewer, setReviewer] = useState("QUANT_LEAD");
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);

  async function runFullVal() {
    if (!datasetId) return;
    setBusy(true);
    try {
      const r = await api("validation/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          dataset: datasetId,
          strategy,
          params,
          candidate_params: strategy.startsWith("S") ? [params, params] : [{ fast: 5, slow: 15 }, { fast: 8, slow: 22 }, { fast: 12, slow: 30 }],
          capital,
          n_mc_sims: 100,
        }),
      });
      setValRes(r);
      setHoldoutStatus(r.holdout);
      const wf = await api("validation/walk-forward", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          dataset: datasetId,
          strategy,
          param_grid: strategy.startsWith("S") ? [params] : [{ fast: 5, slow: 15 }, { fast: 10, slow: 25 }],
          train_bars: 35,
          test_bars: 15,
          step_bars: 15,
        }),
      });
      setWfRes(wf);
      const st = await api("validation/stability", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ dataset: datasetId, strategy }),
      });
      setStabRes(st);
    } catch (e) {
      onError(String(e));
    } finally {
      setBusy(false);
    }
  }

  async function unlockHoldoutAction() {
    if (!datasetId) return;
    try {
      const hs = await api("validation/holdout/unlock", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ dataset: datasetId, reviewer, reason }),
      });
      setHoldoutStatus(hs);
    } catch (e) {
      onError(String(e));
    }
  }

  const wfOption = useMemo(() => {
    const wf = wfRes?.walk_forward;
    if (!wf?.stitched_equity?.length) return null;
    return {
      tooltip: { trigger: "axis" },
      grid: { left: 55, right: 20, top: 20, bottom: 32 },
      xAxis: { type: "category", data: wf.stitched_dates.map((s: string) => s.slice(0, 10)) },
      yAxis: { type: "value", scale: true, splitLine: { lineStyle: { color: "#1e293b" } } },
      series: [{ type: "line", name: "Stitched OOS Equity", data: wf.stitched_equity, showSymbol: false, lineStyle: { color: "#34d399", width: 2 } }],
    };
  }, [wfRes]);

  const heatOption = useMemo(() => {
    if (!stabRes?.sharpe_matrix) return null;
    const pts: any[] = [];
    stabRes.x_values.forEach((_: any, ix: number) => {
      stabRes.y_values.forEach((_: any, iy: number) => {
        pts.push([ix, iy, stabRes.sharpe_matrix[ix][iy]]);
      });
    });
    return {
      tooltip: { position: "top" },
      grid: { left: 50, right: 20, top: 15, bottom: 35 },
      xAxis: { type: "category", data: stabRes.x_values.map(String), name: stabRes.param_x },
      yAxis: { type: "category", data: stabRes.y_values.map(String), name: stabRes.param_y },
      visualMap: { min: -2, max: 3, calculable: true, orient: "horizontal", left: "center", bottom: 0, inRange: { color: ["#7f1d1d", "#f59e0b", "#10b981"] } },
      series: [{ type: "heatmap", data: pts, label: { show: true, color: "#0f172a" } }],
    };
  }, [stabRes]);

  return (
    <div className="stack-md">
      <div className="panel-card">
        <div className="row-between">
          <h2>Statistical Validation & Anti-Overfitting Suite</h2>
          <div className="row-gap">
            <button type="button" className="btn-primary" disabled={!datasetId || busy} onClick={runFullVal}>
              {busy ? "Validating..." : "Run Full Validation"}
            </button>
          </div>
        </div>
        {valRes && (
          <div className="stack-sm">
            <div className="kpi-strip">
              <div className="kpi-box"><small>GLOBAL TRIALS (EFF)</small><b>{valRes.trial_count} ({fmtNum(valRes.effective_trials, 1)})</b></div>
              <div className="kpi-box"><small>PSR (SR=0)</small><b>{fmtNum(valRes.psr?.psr, 3)}</b></div>
              <div className="kpi-box"><small>DEFLATED SHARPE (DSR)</small><b className={(valRes.dsr?.dsr ?? 0) < 0.8 ? "bad-txt" : "ok-txt"}>{fmtNum(valRes.dsr?.dsr, 3)}</b></div>
              <div className="kpi-box"><small>MIN TRL (BARS)</small><b>{valRes.min_trl?.min_trl_bars ?? valRes.min_trl?.undefined_reason}</b></div>
              <div className="kpi-box"><small>CSCV PBO</small><b className={(valRes.pbo?.pbo ?? 0) >= 0.4 ? "bad-txt" : "ok-txt"}>{valRes.pbo?.pbo !== undefined && valRes.pbo?.pbo !== null ? `${fmtNum(valRes.pbo.pbo * 100)}%` : "—"}</b></div>
              <div className="kpi-box"><small>MC P95 MDD / RANDOM PCT</small><b>{fmtNum((valRes.monte_carlo?.block_bootstrap?.p95_max_drawdown ?? 0) * 100)}% / {fmtNum((valRes.monte_carlo?.random_entry_baseline?.actual_beats_percentile ?? 0) * 100)}%</b></div>
            </div>
            {(valRes.warnings || []).length > 0 && (
              <div className="warn-banner">
                <strong>Skepticism Warnings:</strong>{" "}
                {valRes.warnings.map((w: any) => `[${w.severity}] ${w.code}: ${w.message}`).join(" | ")}
              </div>
            )}
          </div>
        )}
        <div className="grid-2" style={{ marginTop: 10 }}>
          <EChartBox title="Walk-Forward Stitched OOS Equity" option={wfOption} height={230} />
          <EChartBox title={`Parameter Stability (${stabRes?.param_x || "x"} vs ${stabRes?.param_y || "y"}) · Plateau=${fmtNum(stabRes?.plateau_vs_spike_score)}`} option={heatOption} height={230} />
        </div>
        {valRes?.cost_and_delay_stress && (
          <div className="grid-2" style={{ marginTop: 10 }}>
            <VirtualGrid title="Transaction Cost Stress (1x..3x)" height={160} rows={valRes.cost_and_delay_stress.cost_stress || []} />
            <VirtualGrid title="Execution Delay Stress (0..3 bars)" height={160} rows={valRes.cost_and_delay_stress.delay_stress || []} />
          </div>
        )}
      </div>

      <div className="panel-card">
        <div className="row-between">
          <h3>Final Holdout Governance Lock ({holdoutStatus?.holdout_used_badge || "LOCKED"})</h3>
          <div className="row-gap">
            <input value={reviewer} onChange={(e) => setReviewer(e.target.value)} placeholder="Reviewer" />
            <input value={reason} onChange={(e) => setReason(e.target.value)} placeholder="Unlock reason (>= 5 chars)" style={{ width: 220 }} />
            <button type="button" disabled={!datasetId || reason.trim().length < 5} onClick={unlockHoldoutAction}>
              Unlock Holdout (Logged)
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

export function RiskStressPanel({
  datasetId,
  symbols = [],
  capital,
  riskRes,
  onRunRisk,
  busy,
}: {
  datasetId: string;
  symbols?: string[];
  capital: number;
  riskRes: any;
  onRunRisk: (weights: Record<string, number>, dd: number, mode: string) => Promise<void>;
  busy: boolean;
}) {
  const [ddInput, setDdInput] = useState(0.08);
  const [shortMode, setShortMode] = useState("LONG_ONLY");
  const [sampleSym, setSampleSym] = useState(symbols[0] || "SYN_BANK_A");

  useEffect(() => {
    if (symbols.length && !symbols.includes(sampleSym)) {
      setSampleSym(symbols[0]);
    }
  }, [datasetId, symbols]);

  const ablationOption = useMemo(() => {
    const ab = riskRes?.ablation;
    if (!ab) return null;
    const keys = Object.keys(ab);
    return {
      tooltip: { trigger: "axis" },
      grid: { left: 55, right: 20, top: 20, bottom: 75 },
      xAxis: { type: "category", data: keys, axisLabel: { rotate: 28, fontSize: 10 } },
      yAxis: { type: "value", splitLine: { lineStyle: { color: "#1e293b" } } },
      series: [{ type: "bar", name: "Approved Gross Exposure", data: keys.map((k) => ab[k].gross_approved ?? 0), itemStyle: { color: "#ed956a" } }],
    };
  }, [riskRes]);

  return (
    <div className="stack-md">
      <div className="panel-card">
        <div className="row-between">
          <h2>Independent Risk Gate, Tail Risk & Stress Scenarios</h2>
          <div className="row-gap">
            <label className="inline-num">Test DD <input type="number" step="0.02" value={ddInput} onChange={(e) => setDdInput(+e.target.value)} /></label>
            <select value={shortMode} onChange={(e) => setShortMode(e.target.value)}>
              <option value="LONG_ONLY">LONG_ONLY</option>
              <option value="FUTURES">FUTURES</option>
              <option value="INTRADAY">INTRADAY</option>
            </select>
            <input value={sampleSym} onChange={(e) => setSampleSym(e.target.value)} style={{ width: 120 }} />
            <button
              type="button"
              className="btn-primary"
              disabled={!datasetId || busy}
              onClick={() => {
                const secondSym = symbols.find((s) => s !== sampleSym);
                const weights: Record<string, number> = secondSym
                  ? { [sampleSym]: 0.45, [secondSym]: -0.25 }
                  : { [sampleSym]: 0.65 };
                onRunRisk(weights, ddInput, shortMode);
              }}
            >
              {busy ? "Evaluating..." : "Run Risk & Stress Check"}
            </button>
          </div>
        </div>
        {!riskRes ? (
          <p className="empty-state">Click Run Risk & Stress Check (or enter `RISK` / `STRESS` in command bar).</p>
        ) : (
          <div className="stack-sm">
            <div className="kpi-strip">
              <div className="kpi-box"><small>CAPITAL</small><b>{fmtInr(capital)}</b></div>
              <div className="kpi-box"><small>BUDGET MULTIPLIER</small><b>{fmtNum(riskRes.eval?.gate?.budget_multiplier)}x</b></div>
              <div className="kpi-box"><small>APPROVED GROSS</small><b>{fmtNum((riskRes.eval?.gate?.gross_approved ?? 0) * 100)}%</b></div>
              <div className="kpi-box"><small>HIST VaR 95 / CVaR</small><b>{fmtNum((riskRes.eval?.tail_risk?.historical?.var ?? 0) * 100)}% / {fmtNum((riskRes.eval?.tail_risk?.historical?.cvar_es ?? 0) * 100)}%</b></div>
              <div className="kpi-box"><small>CF VaR 95 / DISAGREE</small><b>{fmtNum((riskRes.eval?.tail_risk?.cornish_fisher?.var ?? 0) * 100)}% / {fmtNum((riskRes.eval?.tail_risk?.model_disagreement_var ?? 0) * 100)}%</b></div>
              <div className="kpi-box"><small>EVT VaR 95</small><b>{riskRes.eval?.tail_risk?.evt?.var ? `${fmtNum(riskRes.eval.tail_risk.evt.var * 100)}%` : riskRes.eval?.tail_risk?.evt_undefined_reason}</b></div>
            </div>
            <div className="grid-2">
              <EChartBox title="Risk Control Layer Ablation (Gross Approved)" option={ablationOption} height={240} />
              <VirtualGrid title="Hypothetical Stress Shocks" height={240} rows={riskRes.eval?.stress_scenarios?.hypothetical_scenarios || []} />
            </div>
            <VirtualGrid title="Historical Crisis Windows Availability" height={175} rows={riskRes.eval?.stress_scenarios?.historical_scenarios || []} />
          </div>
        )}
      </div>
    </div>
  );
}

export function CompareCombinePanel({
  savedRuns,
  onError,
}: {
  savedRuns: any[];
  onError: (s: string) => void;
}) {
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [policy, setPolicy] = useState("common_dates");
  const [logScale, setLogScale] = useState(false);
  const [cmpRes, setCmpRes] = useState<any>(null);
  const [combMethod, setCombMethod] = useState("bayesian");
  const [combRes, setCombRes] = useState<any>(null);
  const [busy, setBusy] = useState(false);

  const defaultCompareGroup = useMemo(() => {
    const byDs: Record<string, any[]> = {};
    for (const r of savedRuns) {
      if (r.synthetic) continue;
      const k = String(r.dataset || "unknown");
      (byDs[k] ||= []).push(r);
    }
    const groups = Object.values(byDs).filter((g) => g.length >= 2);
    groups.sort((a, b) => b.length - a.length);
    if (groups.length > 0) return groups[0].slice(0, 4);
    return savedRuns.slice(0, 3);
  }, [savedRuns]);

  const ids = selectedIds.length >= 2 ? selectedIds : defaultCompareGroup.map((r) => r.id);
  const chipRuns = useMemo(() => {
    const seen = new Set<string>();
    const out: any[] = [];
    for (const r of [...defaultCompareGroup, ...savedRuns]) {
      if (seen.has(r.id)) continue;
      seen.add(r.id);
      out.push(r);
      if (out.length >= 12) break;
    }
    return out;
  }, [defaultCompareGroup, savedRuns]);

  async function runCompare() {
    if (ids.length < 2) {
      onError("Run at least 2 strategies first to compare.");
      return;
    }
    setBusy(true);
    onError("");
    try {
      const r = await api("comparison/compare", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ run_ids: ids, comparison_policy: policy }),
      });
      setCmpRes(r);
    } catch (e) {
      onError(String(e));
    } finally {
      setBusy(false);
    }
  }

  async function runCombineExplorer() {
    if (ids.length < 2) {
      onError("Need at least 2 runs for combination explorer.");
      return;
    }
    setBusy(true);
    onError("");
    try {
      const r = await api("comparison/combine", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ run_ids: ids, method: combMethod, n_trials_budget: 14 }),
      });
      setCombRes(r);
    } catch (e) {
      onError(String(e));
    } finally {
      setBusy(false);
    }
  }

  const overlayOpt = useMemo(() => {
    if (!cmpRes?.rebased_curves) return null;
    const rids = cmpRes.run_ids as string[];
    const dates = cmpRes.rebased_curves[rids[0]]?.map((x: any) => x.timestamp.slice(0, 10)) || [];
    const colors = ["#fbbf24", "#34d399", "#38bdf8", "#f472b6", "#a78bfa"];
    return {
      tooltip: { trigger: "axis" },
      legend: { data: rids.map((id) => id.slice(0, 8)), textStyle: { color: "#94a3b8" } },
      grid: { left: 55, right: 20, top: 32, bottom: 32 },
      xAxis: { type: "category", data: dates },
      yAxis: { type: "value", scale: true, splitLine: { lineStyle: { color: "#1e293b" } } },
      series: rids.map((rid, idx) => ({
        type: "line",
        name: rid.slice(0, 8),
        showSymbol: false,
        lineStyle: { color: colors[idx % colors.length], width: 2 },
        data: cmpRes.rebased_curves[rid].map((p: any) => (logScale ? p.log_rebased : p.rebased_100)),
      })),
    };
  }, [cmpRes, logScale]);

  const corrOpt = useMemo(() => {
    const cm = cmpRes?.correlation_matrix;
    if (!cm) return null;
    const keys = Object.keys(cm);
    const dataPts: any[] = [];
    keys.forEach((a, i) => keys.forEach((b, j) => dataPts.push([i, j, cm[a][b]])));
    return {
      tooltip: { position: "top" },
      grid: { left: 75, right: 20, top: 20, bottom: 45 },
      xAxis: { type: "category", data: keys.map((k) => k.slice(0, 8)) },
      yAxis: { type: "category", data: keys.map((k) => k.slice(0, 8)) },
      visualMap: { min: -1, max: 1, calculable: false, inRange: { color: ["#ef4444", "#1e293b", "#10b981"] } },
      series: [{ type: "heatmap", data: dataPts, label: { show: true, color: "#f8fafc" } }],
    };
  }, [cmpRes]);

  return (
    <div className="stack-md">
      <div className="panel-card">
        <div className="row-between">
          <h2>Comparison & Combination Workbench ({savedRuns.length} saved runs)</h2>
          <div className="row-gap">
            <select value={policy} onChange={(e) => setPolicy(e.target.value)}>
              <option value="common_dates">common_dates</option>
              <option value="strict_fail">strict_fail</option>
              <option value="union_sparse_disclosure">union_sparse_disclosure</option>
            </select>
            <label className="inline-check">
              <input type="checkbox" checked={logScale} onChange={(e) => setLogScale(e.target.checked)} /> Log Scale
            </label>
            <button type="button" className="btn-primary" disabled={busy || ids.length < 2} onClick={runCompare}>
              Compare Runs
            </button>
          </div>
        </div>
        <div className="chip-row">
          {chipRuns.map((r) => {
            const checked = ids.includes(r.id);
            return (
              <label key={r.id} className="chip-check">
                <input
                  type="checkbox"
                  checked={checked}
                  onChange={(e) => {
                    if (e.target.checked) setSelectedIds([...new Set([...ids, r.id])]);
                    else setSelectedIds(ids.filter((x) => x !== r.id));
                  }}
                />
                {r.strategy} ({r.id.slice(0, 6)})
              </label>
            );
          })}
        </div>
        {cmpRes?.incompatibilities?.length > 0 && (
          <div className="warn-banner">Incompatibilities detected: {cmpRes.incompatibilities.join(" · ")}</div>
        )}
        <div className="grid-2" style={{ marginTop: 8 }}>
          <EChartBox title="Rebased Equity Overlay (100 Base)" option={overlayOpt} height={240} />
          <EChartBox title="Return Correlation Matrix" option={corrOpt} height={240} />
        </div>
        {cmpRes?.metrics_matrix && (
          <VirtualGrid title="Metrics Comparison Matrix" height={180} rows={cmpRes.metrics_matrix} />
        )}
      </div>

      <div className="panel-card">
        <div className="row-between">
          <h3>Shared-Capital Netted Combination Explorer</h3>
          <div className="row-gap">
            <select value={combMethod} onChange={(e) => setCombMethod(e.target.value)}>
              {["equal", "risk_parity", "grid", "random", "bayesian"].map((m) => <option key={m}>{m}</option>)}
            </select>
            <button type="button" disabled={busy || ids.length < 2} onClick={runCombineExplorer}>Run Explorer</button>
          </div>
        </div>
        {combRes && (
          <div className="stack-sm">
            {combRes.overfitting_warning && <div className="warn-banner">{combRes.overfitting_warning}</div>}
            <div className="kpi-strip">
              <div className="kpi-box"><small>EVALUATED / GLOBAL TRIALS</small><b>{combRes.n_combinations_evaluated} / {combRes.global_trial_count}</b></div>
              <div className="kpi-box"><small>BEST SHARPE / DSR</small><b>{fmtNum(combRes.best_combination?.metrics?.sharpe)} / {fmtNum(combRes.best_deflated_sharpe?.dsr, 3)}</b></div>
              <div className="kpi-box"><small>NETTING TURNOVER SAVED</small><b>{fmtNum(combRes.best_combination?.metrics?.netting_turnover_savings_pct)}%</b></div>
            </div>
            <VirtualGrid
              title="Pareto Frontier (Non-Dominated Return / Drawdown / Turnover)"
              height={170}
              rows={(combRes.pareto_frontier || []).map((p: any) => ({
                weights: JSON.stringify(p.weights),
                ...p.metrics,
              }))}
            />
          </div>
        )}
      </div>
    </div>
  );
}

export function GovernanceICPanel({
  datasetId,
  strategy,
  lastRunId,
  lastValId,
  onError,
}: {
  datasetId: string;
  strategy: string;
  lastRunId: string | null;
  lastValId: string | null;
  onError: (s: string) => void;
}) {
  const [dossiers, setDossiers] = useState<any[]>([]);
  const [activeDossier, setActiveDossier] = useState<any>(null);
  const [hypothesis, setHypothesis] = useState("Causal alpha hypothesis pre-registered before tuning.");
  const [plannedTrials, setPlannedTrials] = useState(10);
  const [icirInput, setIcirInput] = useState(0.65);
  const [reviewer, setReviewer] = useState("PM_COMMITTEE");
  const [role, setRole] = useState<"Researcher" | "Risk" | "PM">("PM");
  const [targetStage, setTargetStage] = useState<"RESEARCH" | "INCUBATION" | "PILOT" | "SCALED">("INCUBATION");
  const [meeting, setMeeting] = useState<any>(null);

  async function refreshAll() {
    try {
      const [ds, mtg] = await Promise.all([api<any[]>("ic/dossiers"), api("ic/meeting")]);
      setDossiers(ds);
      setMeeting(mtg);
      if (!activeDossier && ds.length) setActiveDossier(ds[0]);
    } catch (e) {
      onError(String(e));
    }
  }

  async function createPreregAndDossier() {
    try {
      let prId: string | undefined;
      if (datasetId) {
        const pr = await api<any>("ic/preregistrations", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            strategy_id: strategy,
            dataset_id: datasetId,
            hypothesis,
            success_criteria: { min_dsr: 0.8 },
            planned_trials: plannedTrials,
          }),
        });
        prId = pr.prereg_id;
      }
      const dos = await api<any>("ic/dossiers", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          strategy_id: strategy,
          run_id: lastRunId,
          validation_report_id: lastValId,
          prereg_id: prId,
          icir: icirInput,
        }),
      });
      setActiveDossier(dos);
      await refreshAll();
    } catch (e) {
      onError(String(e));
    }
  }

  async function promoteVerdict(verdict: "APPROVE" | "CONDITIONAL" | "REJECT") {
    if (!activeDossier) return;
    try {
      await api("ic/decisions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          dossier_id: activeDossier.dossier_id,
          target_stage: verdict === "APPROVE" ? targetStage : activeDossier.stage,
          verdict,
          reviewer_role: role,
          reviewer,
          notes: `IC review verdict=${verdict} for ${activeDossier.strategy_id}`,
        }),
      });
      await refreshAll();
    } catch (e) {
      onError(String(e));
    }
  }

  return (
    <div className="stack-md">
      <div className="panel-card">
        <div className="row-between">
          <h2>Investment Committee Governance (PAPER ONLY)</h2>
          <div className="row-gap">
            <button type="button" onClick={refreshAll}>Refresh IC Registry</button>
            <button type="button" className="btn-primary" onClick={createPreregAndDossier}>
              Pre-Register & Generate Dossier ({strategy})
            </button>
          </div>
        </div>
        <div className="grid-3">
          <label>Hypothesis Pre-Reg <input value={hypothesis} onChange={(e) => setHypothesis(e.target.value)} /></label>
          <label>Planned Trial Budget <input type="number" value={plannedTrials} onChange={(e) => setPlannedTrials(+e.target.value)} /></label>
          <label>Observed ICIR <input type="number" step="0.05" value={icirInput} onChange={(e) => setIcirInput(+e.target.value)} /></label>
        </div>

        {activeDossier && (
          <div className="stack-sm" style={{ marginTop: 10 }}>
            <div className="kpi-strip">
              <div className="kpi-box"><small>DOSSIER / STRATEGY</small><b>{activeDossier.dossier_id} · {activeDossier.strategy_id}</b></div>
              <div className="kpi-box"><small>STAGE (PAPER)</small><b>{activeDossier.stage}</b></div>
              <div className="kpi-box"><small>SCORECARD</small><b>{fmtNum(activeDossier.scorecard?.total_score)} / 100</b></div>
              <div className="kpi-box"><small>MISSING EVIDENCE (=0 PTS)</small><b>{(activeDossier.scorecard?.missing_evidence || []).length} fields</b></div>
            </div>
            {(activeDossier.scorecard?.hard_blocks || []).length > 0 && (
              <div className="warn-banner">
                <strong>PROMOTION HARD BLOCKS:</strong> {activeDossier.scorecard.hard_blocks.join(" · ")}
              </div>
            )}
            <div className="row-between">
              <div className="row-gap">
                <select value={role} onChange={(e) => setRole(e.target.value as any)}>
                  <option>Researcher</option><option>Risk</option><option>PM</option>
                </select>
                <input value={reviewer} onChange={(e) => setReviewer(e.target.value)} style={{ width: 130 }} />
                <select value={targetStage} onChange={(e) => setTargetStage(e.target.value as any)}>
                  <option>INCUBATION</option><option>PILOT</option><option>SCALED</option>
                </select>
                <button type="button" onClick={() => promoteVerdict("APPROVE")}>Approve Promotion</button>
                <button type="button" onClick={() => promoteVerdict("CONDITIONAL")}>Log Conditional</button>
              </div>
              <div className="row-gap">
                <a className="btn-link" href={`/api/ic/dossiers/${activeDossier.dossier_id}/memo?format=html`} target="_blank" rel="noreferrer">
                  Open HTML Memo ↗
                </a>
                <a className="btn-link" href={`/api/ic/dossiers/${activeDossier.dossier_id}/memo?format=pdf`} download={`ic_memo_${activeDossier.dossier_id}.pdf`}>
                  Export PDF Memo ↓
                </a>
              </div>
            </div>
            <VirtualGrid
              title="Scorecard Criteria Breakdown"
              height={200}
              rows={Object.entries(activeDossier.scorecard?.breakdown || {}).map(([k, v]: [string, any]) => ({
                criterion: k,
                weight: v.weight,
                normalized: v.normalized_score,
                weighted_points: v.weighted_points,
              }))}
            />
          </div>
        )}
      </div>

      {meeting?.ranked_candidates?.length > 0 && (
        <div className="panel-card">
          <VirtualGrid
            title="IC Meeting Ranked Candidates"
            height={180}
            rows={meeting.ranked_candidates}
            onSelectRow={(row) => {
              const found = dossiers.find((d) => d.dossier_id === row.dossier_id);
              if (found) setActiveDossier(found);
            }}
          />
        </div>
      )}
    </div>
  );
}

export function DataRegistryPanel({
  activeDataset,
  onError,
}: {
  activeDataset: Dataset | undefined;
  onError: (s: string) => void;
}) {
  const [caps, setCaps] = useState<any[]>([]);
  const [cals, setCals] = useState<any[]>([]);
  const [fees, setFees] = useState<any[]>([]);
  const [summary, setSummary] = useState<any>(null);
  const [covData, setCovData] = useState<any>({ years: [], rows: [], total_instruments: 0 });
  const [quarantine, setQuarantine] = useState<any[]>([]);
  const [recon, setRecon] = useState<any[]>([]);
  const [optSchemas, setOptSchemas] = useState<any[]>([]);
  const [universes, setUniverses] = useState<string[]>([]);
  const [sectorsList, setSectorsList] = useState<string[]>([]);

  // Data Control Centre job controls
  const [dlUniverse, setDlUniverse] = useState("NIFTY200");
  const [dlTf, setDlTf] = useState("1d");
  const [dlStart, setDlStart] = useState("2016-01-01");
  const [dlEnd, setDlEnd] = useState("2026-12-08");
  const [dlCustomSyms, setDlCustomSyms] = useState("");
  const [dlJobs, setDlJobs] = useState<any[]>([]);
  const [covTf, setCovTf] = useState("1d");
  const [covUni, setCovUni] = useState("");
  const [covSector, setCovSector] = useState("");
  const [covIssue, setCovIssue] = useState("");
  const [busy, setBusy] = useState(false);

  // P1/P2 Inventory, Bundle Importer, Sample Viewer & Per-Source State
  const [invData, setInvData] = useState<any>({ series: [], sources: [], bundles: [], fii_dii_unit_integrity: {} });
  const [invSource, setInvSource] = useState("");
  const [invSeriesFilter, setInvSeriesFilter] = useState("");
  const [invYear, setInvYear] = useState("");
  const [invQuality, setInvQuality] = useState("");
  const [selectedSampleSid, setSelectedSampleSid] = useState("BIS_IN_POLICY_RATE");
  const [sampleYear, setSampleYear] = useState("");
  const [sampleRows, setSampleRows] = useState<any[]>([]);
  const [bundleStatus, setBundleStatus] = useState("");
  const [sourceRefreshMsg, setSourceRefreshMsg] = useState("");
  const [sourceBusyKey, setSourceBusyKey] = useState<string | null>(null);
  const [schedData, setSchedData] = useState<any>({ feeds: [], recent_runs: [], next_scheduled_run_ist: "", tracked_instrument_watermarks: 0 });
  const [schedBusyKey, setSchedBusyKey] = useState<string | null>(null);
  const [schedMsg, setSchedMsg] = useState("");
  const [fiiCoverage, setFiiCoverage] = useState<any>(null);
  const [qwenExplain, setQwenExplain] = useState<any>(null);
  const [qwenLoading, setQwenLoading] = useState(false);
  const [askInput, setAskInput] = useState("");
  const [askLoading, setAskLoading] = useState(false);
  const [askError, setAskError] = useState("");
  const [askResult, setAskResult] = useState<any>(null);
  const [askExplain, setAskExplain] = useState<any>(null);
  const [askExplainLoading, setAskExplainLoading] = useState(false);
  const askSeqRef = useRef(0);
  const askExplainSeqRef = useRef(0);
  const askAbortRef = useRef<AbortController | null>(null);
  const askOptsRef = useRef<{ variant_overrides?: Record<string, string>; lag_days?: number; alignment?: string }>({});
  const lastAskQuestionRef = useRef("");
  const zipInputRef = useRef<HTMLInputElement>(null);

  async function refreshInventory() {
    const iq = new URLSearchParams();
    if (invSource.trim()) iq.set("source", invSource.trim());
    if (invSeriesFilter.trim()) iq.set("series_id", invSeriesFilter.trim());
    if (invYear.trim()) iq.set("year", invYear.trim());
    if (invQuality) iq.set("quality_disposition", invQuality);
    const inv = await api<any>(`market/data-inventory?${iq.toString()}`);
    setInvData(inv || { series: [], sources: [], bundles: [], fii_dii_unit_integrity: {} });
  }

  async function loadSamples(sid = selectedSampleSid, yr = sampleYear) {
    if (!sid) return;
    try {
      const q = new URLSearchParams({ series_id: sid, limit: "25" });
      if (yr.trim()) q.set("year", yr.trim());
      const res = await api<{ samples: any[]; count: number }>(`market/series-samples?${q.toString()}`);
      setSampleRows(res.samples || []);
    } catch (e) {
      onError(String(e));
    }
  }

  async function importZipBundle(file?: File) {
    setBusy(true);
    setBundleStatus("");
    try {
      const fd = new FormData();
      if (file) fd.append("file", file);
      else fd.append("bundle_name", "QuantDesk_India_Historical_Reference.zip");
      const res = await api<any>("market/import-reference-bundle", { method: "POST", body: fd });
      setBundleStatus(
        `${res.status?.toUpperCase()}: bundle=${String(res.bundle_id || "").slice(0, 12)} | valid=${res.valid_rows} | rejected=${res.rejected_rows} | coverage_match=${String(res.coverage_match)} | series=${res.series_count}`,
      );
      await refreshRegistries();
    } catch (e) {
      onError(String(e));
    } finally {
      setBusy(false);
    }
  }

  async function refreshSingleSource(sourceKey: string) {
    setSourceBusyKey(sourceKey);
    setSourceRefreshMsg("");
    try {
      const res = await api<any>(`market/sources/${sourceKey}/refresh`, { method: "POST" });
      setSourceRefreshMsg(`${sourceKey}: ${res.status}${res.error ? ` — ${res.error}` : ""}`);
      await refreshRegistries();
    } catch (e) {
      setSourceRefreshMsg(`${sourceKey}: failed — ${String(e)}`);
    } finally {
      setSourceBusyKey(null);
    }
  }

  async function runScheduledSync(feedKeys?: string[]) {
    const label = feedKeys && feedKeys.length === 1 ? feedKeys[0] : "ALL";
    setSchedBusyKey(label);
    setSchedMsg("");
    try {
      const res = await api<any>("market/scheduler/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ trigger_kind: "manual", feed_keys: feedKeys || null }),
      });
      setSchedMsg(
        `Scheduler [${label}]: status=${res.status} · succeeded=${res.feeds_succeeded ?? 0} · failed=${res.feeds_failed ?? 0} · missed_recovered=${res.missed_recovered ?? 0}`,
      );
      await refreshRegistries();
    } catch (e) {
      setSchedMsg(`Scheduler [${label}] failed: ${String(e)}`);
    } finally {
      setSchedBusyKey(null);
    }
  }

  async function explainDailyFiiCoverage() {
    setQwenLoading(true);
    try {
      const res = await api<any>("market/fii-cash-coverage/explain", { method: "POST" });
      if (res?.coverage) {
        setFiiCoverage(res.coverage);
      }
      setQwenExplain(res?.explanation || { status: "error", error: "Empty response from backend", fresh: true, persisted: false });
    } catch (e) {
      setQwenExplain({
        status: "unavailable",
        model: "qwen3:4b",
        text: null,
        error: `Explain call failed (${String(e)}). Verified SQL card remains usable.`,
        fresh: true,
        persisted: false,
      });
    } finally {
      setQwenLoading(false);
    }
  }

  async function submitAskQuestion(
    overrideQuestion?: string,
    opts?: { variant_overrides?: Record<string, string>; lag_days?: number; alignment?: string }
  ) {
    const qText = (overrideQuestion !== undefined ? overrideQuestion : askInput).trim();
    const isNewQuestion = qText !== lastAskQuestionRef.current;
    if (overrideQuestion !== undefined) {
      setAskInput(overrideQuestion);
      askOptsRef.current = opts || {};
    } else if (isNewQuestion && !opts) {
      // Clear prior question's variant/lag overrides when typing a new question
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
    const seq = ++askSeqRef.current;
    askExplainSeqRef.current += 1;
    setAskError("");
    setAskLoading(true);
    setAskExplainLoading(false);
    setAskExplain(null);
    if (!opts) {
      setAskResult(null);
    }
    try {
      const effOpts = opts ? askOptsRef.current : (overrideQuestion !== undefined ? (opts || {}) : askOptsRef.current);
      const res = await api<any>("market/ask", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        signal: ctrl.signal,
        body: JSON.stringify({
          question: qText,
          variant_overrides: effOpts.variant_overrides || undefined,
          lag_days: effOpts.lag_days ?? 0,
          alignment: effOpts.alignment ?? "same_calendar_date",
        }),
      });
      if (seq !== askSeqRef.current) return;
      setAskResult(res);
    } catch (e: any) {
      if (seq !== askSeqRef.current || e?.name === "AbortError") return;
      setAskError(`Ask request failed: ${String(e)}`);
    } finally {
      if (seq === askSeqRef.current) {
        setAskLoading(false);
      }
    }
  }

  async function explainAskResultWithQwen() {
    if (!askResult || !askResult.result_id) return;
    const targetAskSeq = askSeqRef.current;
    const targetResultId = askResult.result_id;
    const targetSnapshot = askResult;
    const expSeq = ++askExplainSeqRef.current;
    setAskExplainLoading(true);
    try {
      const res = await api<any>("market/ask/explain", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ result_id: targetResultId, ask_result: targetSnapshot }),
      });
      if (targetAskSeq !== askSeqRef.current || expSeq !== askExplainSeqRef.current) return;
      const exp = res?.explanation || {
        status: "error",
        used_qwen: false,
        fallback_label: "Database summary.",
        fallback_text: targetSnapshot.database_summary || targetSnapshot.answer,
        error: "Empty explanation response from backend.",
      };
      setAskExplain({ ...exp, bound_result_id: targetResultId });
    } catch (e) {
      if (targetAskSeq !== askSeqRef.current || expSeq !== askExplainSeqRef.current) return;
      setAskExplain({
        result_id: targetResultId,
        bound_result_id: targetResultId,
        status: "unavailable",
        used_qwen: false,
        model: "qwen3:4b",
        text: null,
        fallback_label: "Database summary.",
        fallback_text: targetSnapshot.database_summary || targetSnapshot.answer,
        error: `Explain request failed (${String(e)}); showing Database summary.`,
        fresh: true,
        persisted: false,
      });
    } finally {
      if (expSeq === askExplainSeqRef.current) {
        setAskExplainLoading(false);
      }
    }
  }

  async function refreshRegistries() {
    try {
      const q = new URLSearchParams({ timeframe: covTf, limit: "300" });
      if (covUni) q.set("universe_id", covUni);
      if (covSector) q.set("sector", covSector);
      if (covIssue) q.set("filter_issue", covIssue);
      const iq = new URLSearchParams();
      if (invSource.trim()) iq.set("source", invSource.trim());
      if (invSeriesFilter.trim()) iq.set("series_id", invSeriesFilter.trim());
      if (invYear.trim()) iq.set("year", invYear.trim());
      if (invQuality) iq.set("quality_disposition", invQuality);
      const [c, cl, fm, sm, cv, qr, rc, os, uv, jb, inv, sc, fiiCov] = await Promise.all([
        api<{ capabilities: any[] }>("capabilities"),
        api<{ calendars: any[] }>("calendars"),
        api<{ schedules: any[] }>("cost-models"),
        api<any>("market/summary"),
        api<any>(`market/coverage?${q.toString()}`),
        api<{ items: any[] }>("market/quarantine?limit=100"),
        api<{ items: any[] }>("market/reconciliation?limit=100"),
        api<{ schemas: any[] }>("market/optional-schemas"),
        api<{ universes: any[]; sectors: string[] }>("market/universes"),
        api<{ jobs: any[] }>("data/jobs"),
        api<any>(`market/data-inventory?${iq.toString()}`).catch(() => ({ series: [], sources: [], bundles: [], fii_dii_unit_integrity: {} })),
        api<any>("market/scheduler-status").catch(() => ({ feeds: [], recent_runs: [], next_scheduled_run_ist: "", tracked_instrument_watermarks: 0 })),
        api<any>("market/fii-cash-coverage").catch(() => null),
      ]);
      setCaps(c.capabilities || []);
      setCals(cl.calendars || []);
      setFees(fm.schedules || []);
      setSummary(sm);
      setCovData(cv || { years: [], rows: [], total_instruments: 0 });
      setQuarantine(qr.items || []);
      setRecon(rc.items || []);
      setOptSchemas(os.schemas || []);
      setUniverses((uv.universes || []).map((u: any) => u.universe_id));
      setSectorsList(uv.sectors || []);
      setDlJobs(jb.jobs || []);
      setInvData(inv || { series: [], sources: [], bundles: [], fii_dii_unit_integrity: {} });
      setSchedData(sc || { feeds: [], recent_runs: [], next_scheduled_run_ist: "", tracked_instrument_watermarks: 0 });
      if (fiiCov) {
        setFiiCoverage(fiiCov);
      }
      if (selectedSampleSid) {
        await loadSamples(selectedSampleSid, sampleYear);
      }
    } catch (e) {
      onError(String(e));
    }
  }

  useEffect(() => {
    refreshRegistries();
  }, [covTf, covUni, covSector, covIssue]);

  useEffect(() => {
    refreshInventory().catch(() => undefined);
  }, [invSource, invSeriesFilter, invYear, invQuality]);

  useEffect(() => {
    if (selectedSampleSid) loadSamples(selectedSampleSid, sampleYear);
  }, [selectedSampleSid, sampleYear]);

  useEffect(() => {
    const active = dlJobs.filter((j) => j.status === "queued" || j.status === "running");
    if (!active.length) return;
    const t = setInterval(async () => {
      try {
        const res = await api<{ jobs: any[] }>("data/jobs");
        setDlJobs(res.jobs || []);
        if (!(res.jobs || []).some((j) => j.status === "queued" || j.status === "running")) {
          refreshRegistries();
        }
      } catch {
        // ignore transient poll
      }
    }, 1000);
    return () => clearInterval(t);
  }, [dlJobs]);

  async function startDownload() {
    setBusy(true);
    try {
      const syms = dlUniverse === "CUSTOM" && dlCustomSyms.trim()
        ? dlCustomSyms.split(/[,\s]+/).map((x) => x.trim().toUpperCase()).filter(Boolean)
        : null;
      await api("data/jobs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          universe: dlUniverse,
          timeframe: dlTf,
          start_date: dlStart,
          end_date: dlEnd,
          symbols: syms,
          background: true,
        }),
      });
      await refreshRegistries();
    } catch (e) {
      onError(String(e));
    } finally {
      setBusy(false);
    }
  }

  async function triggerIncremental() {
    setBusy(true);
    try {
      await api("data/incremental-update", { method: "POST" });
      await refreshRegistries();
    } catch (e) {
      onError(String(e));
    } finally {
      setBusy(false);
    }
  }

  async function controlJob(jobId: string, action: "pause" | "resume" | "cancel" | "retry_failed") {
    try {
      await api(`data/jobs/${jobId}/control`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action }),
      });
      await refreshRegistries();
    } catch (e) {
      onError(String(e));
    }
  }

  const latestRun =
    schedData.authoritative_last_run ||
    (schedData.recent_runs || []).find((r: any) => !r.clock_anomaly && r.finished_at) ||
    schedData.recent_runs?.[0];
  const clockAnomalyCount = Number(schedData.clock_anomaly_count || 0);
  const latestJob = dlJobs[0] || null;
  const pct = latestJob && latestJob.total_instruments > 0
    ? Math.round(((latestJob.completed_instruments + latestJob.failed_instruments) / latestJob.total_instruments) * 100)
    : 0;

  return (
    <div className="stack-md">
      <div className="panel-card">
        <div className="row-between">
          <h2>Institutional Data Control Centre &amp; Provenance</h2>
          <div className="row-gap">
            <button type="button" disabled={busy} onClick={triggerIncremental}>Incremental Update</button>
            <button type="button" className="btn-primary" onClick={refreshRegistries}>Load Registries</button>
          </div>
        </div>

        <div className="kpi-strip" style={{ marginTop: 8 }} aria-label="Data and sync dates">
          <div className="kpi-box"><small>SELECTED DATASET THROUGH</small><b>{formatFeedDate(activeDataset?.last, activeDataset?.frequency === "1d")}</b></div>
          <div className="kpi-box">
            <small>{latestRun && !latestRun.finished_at ? "LAST SYNC STARTED" : "LAST SYNC FINISHED"}</small>
            <b data-testid="top-last-sync-finished">{formatFeedDate(latestRun?.finished_at || latestRun?.started_at)}</b>
            {latestRun && <small>{latestRun.status}</small>}
            {clockAnomalyCount > 0 && (
              <small style={{ color: "#fbbf24" }} data-testid="top-clock-anomaly-badge">
                ⚠ {clockAnomalyCount} skewed audit record excluded
              </small>
            )}
          </div>
          <div className="kpi-box"><small>NEXT SCHEDULED SYNC</small><b>{formatFeedDate(schedData.next_scheduled_run_ist)}</b></div>
        </div>

        {summary && (
          <div className="kpi-strip" style={{ marginTop: 8 }}>
            <div className="kpi-box"><small>INSTRUMENT MASTER</small><b>{fmtNum(summary.instrument_master_count, 0)}</b></div>
            <div className="kpi-box"><small>TIMEFRAMES</small><b>{(summary.timeframes || []).map((t: any) => `${t.timeframe}:${t.instruments}`).join(" · ") || "—"}</b></div>
            <div className="kpi-box"><small>DISK USAGE / FREE</small><b>{summary.disk_used_mb} MB / {summary.disk_free_gb} GB</b></div>
            <div className="kpi-box"><small>VERIFIED CALENDARS</small><b>{(summary.calendars_registered || []).filter((c: any) => c.status === "VERIFIED").length} yrs</b></div>
            <div className="kpi-box"><small>DAILY CASH / PART-OI (CONTRACTS)</small><b>{summary.auxiliary_counts?.fii_dii_cash_days ?? 0}d INR Cr / {summary.auxiliary_counts?.participant_oi_days ?? 0}d Ctr</b></div>
            <div className="kpi-box"><small>MONTHLY REF CASH / IDX VALUATIONS</small><b>{summary.auxiliary_counts?.fii_dii_monthly_months ?? 0}m / {summary.auxiliary_counts?.index_valuation_rows ?? 0} rows</b></div>
            <div className="kpi-box"><small>QUARANTINE / RECON</small><b>{summary.quarantined_anomalies ?? 0} / {Object.entries(summary.reconciliation_summary || {}).map(([k, v]) => `${k}:${v}`).join(",") || "0"}</b></div>
          </div>
        )}

        {/* Authoritative Read-Only Daily FII Coverage + Fresh Local Qwen Explainer */}
        <div className="panel-card" style={{ marginTop: 8, background: "#070c11" }} data-testid="f8-daily-fii-coverage-card">
          <div className="row-between">
            <div>
              <strong>Daily FII coverage</strong>
              <small style={{ display: "block", color: "#94a3b8" }}>
                Direct SQL query over verified daily FII/FPI cash rows (excludes monthly, REFERENCE_ONLY, and QUARANTINED data).
              </small>
            </div>
            <div className="row-gap">
              <span className="badge badge-green">VERIFIED SQL</span>
              <button
                type="button"
                className="btn-primary"
                data-testid="qwen-explain-btn"
                disabled={qwenLoading}
                onClick={explainDailyFiiCoverage}
              >
                {qwenLoading ? "Qwen se puch rahe hain..." : "Qwen se samjhao"}
              </button>
            </div>
          </div>

          <div className="kpi-strip" style={{ marginTop: 8 }}>
            <div className="kpi-box">
              <small>DISTINCT TRADING DATES</small>
              <b data-testid="fii-cov-count">
                {fiiCoverage ? fmtNum(fiiCoverage.distinct_dates_count, 0) : "—"}
              </b>
            </div>
            <div className="kpi-box">
              <small>LATEST TRADING DATE</small>
              <b data-testid="fii-cov-latest-date">
                {fiiCoverage ? (fiiCoverage.latest_trading_date || "None (empty)") : "—"}
              </b>
            </div>
            <div className="kpi-box">
              <small>LATEST SOURCES / VENUES</small>
              <b data-testid="fii-cov-sources" style={{ fontSize: 12 }}>
                {fiiCoverage?.latest_date_sources?.length
                  ? fiiCoverage.latest_date_sources.map((s: any) => `${s.source} (${s.venue_scope})`).join(" · ")
                  : "—"}
              </b>
            </div>
            <div className="kpi-box">
              <small>QUERIED AT (IST)</small>
              <b data-testid="fii-cov-queried-at" style={{ fontSize: 12 }}>
                {fiiCoverage?.queried_at_ist ? `${fiiCoverage.queried_at_ist} IST` : "—"}
              </b>
            </div>
          </div>

          {qwenExplain && (
            <div
              className="panel-card"
              data-testid="qwen-explain-box"
              style={{ marginTop: 8, padding: 8, background: "#0b131c", borderColor: "#334155" }}
            >
              <div className="row-between">
                <small className="mono" style={{ color: "#94a3b8" }}>
                  Ollama ({qwenExplain.model || "qwen3:4b"} · Fresh · Not Saved · {qwenExplain.duration_ms ?? 0}ms
                  {qwenExplain.eval_count != null ? ` · tokens=${qwenExplain.prompt_eval_count ?? 0}+${qwenExplain.eval_count}` : ""}
                  {qwenExplain.done_reason ? ` · reason=${qwenExplain.done_reason}` : ""})
                </small>
                <span className={`badge ${qwenExplain.status === "ok" ? "badge-cyan" : "badge-amber"}`}>
                  {String(qwenExplain.status || "error").toUpperCase()}
                </span>
              </div>
              {qwenExplain.mismatch_warning && (
                <div className="warn-banner" style={{ marginTop: 6 }} data-testid="qwen-mismatch-warning">
                  {qwenExplain.mismatch_warning}
                </div>
              )}
              {qwenExplain.error && (
                <small className="mono" style={{ display: "block", marginTop: 6, color: "#fbbf24" }} data-testid="qwen-error-msg">
                  {qwenExplain.error}
                </small>
              )}
              {qwenExplain.fallback_text && (
                <div
                  className="mono"
                  data-testid="qwen-fallback-summary"
                  style={{ marginTop: 6, color: "#e2e8f0", fontSize: 12 }}
                >
                  <strong>{qwenExplain.fallback_label || "Database summary."}</strong> {qwenExplain.fallback_text}
                </div>
              )}
              {qwenExplain.status === "ok" && qwenExplain.text && (
                <div
                  className="mono"
                  data-testid="qwen-explain-text"
                  style={{ marginTop: 6, whiteSpace: "pre-line", color: "#e2e8f0", fontSize: 12 }}
                >
                  {qwenExplain.text}
                </div>
              )}
            </div>
          )}
        </div>

        {/* Ask QuantDesk: Read-Only Research Q&A (Tool A + Tool B) with Grounded Optional Qwen Explainer */}
        <div className="panel-card" style={{ marginTop: 8, background: "#070c11" }} data-testid="f8-ask-quantdesk-card">
          <div className="row-between">
            <div>
              <strong>Ask QuantDesk</strong>
              <small style={{ display: "block", color: "#94a3b8" }}>
                Verified read-only research Q&amp;A across daily FII cash history and Nifty 50 Index next-session behavior after FII net selling (English or Hinglish).
              </small>
            </div>
            <div className="row-gap">
              <span className="badge badge-cyan">READ-ONLY SQL · PYTHON</span>
              {askResult?.intent && askResult.intent !== "unsupported" && (
                <span className="badge badge-green" data-testid="ask-intent-badge">
                  {askResult.intent === "daily_fii_coverage"
                    ? "TOOL A · COVERAGE"
                    : askResult.intent === "research_explorer"
                    ? "RESEARCH EXPLORER · MULTI-SERIES"
                    : "TOOL B · EVENT STUDY"}
                </span>
              )}
            </div>
          </div>

          <form
            style={{ display: "flex", gap: 6, marginTop: 8, alignItems: "center" }}
            onSubmit={(e) => {
              e.preventDefault();
              submitAskQuestion();
            }}
          >
            <label htmlFor="ask-quantdesk-input" style={{ fontSize: 11, color: "#94a3b8", whiteSpace: "nowrap" }}>
              Question
            </label>
            <input
              id="ask-quantdesk-input"
              data-testid="ask-quantdesk-input"
              type="text"
              style={{ flex: 1 }}
              value={askInput}
              placeholder="Ask in English or Hinglish, e.g. FII data kab tak hai?"
              onChange={(e) => {
                setAskInput(e.target.value);
                if (askError) setAskError("");
              }}
            />
            <button
              type="submit"
              className="btn-primary"
              data-testid="ask-quantdesk-submit"
            >
              {askLoading ? "Ask (Updating...)" : "Ask"}
            </button>
          </form>

          <div className="row-gap" style={{ marginTop: 6, flexWrap: "wrap" }}>
            <small style={{ color: "#94a3b8" }}>Examples:</small>
            <button
              type="button"
              className="btn-xs"
              data-testid="ask-example-coverage"
              onClick={() => submitAskQuestion("How much daily FII cash-flow history do I have?")}
            >
              How much daily FII cash-flow history do I have?
            </button>
            <button
              type="button"
              className="btn-xs"
              data-testid="ask-example-nifty-decline"
              onClick={() => submitAskQuestion("After FII net selling, how often did Nifty 50 fall the next trading day?")}
            >
              After FII net selling, how often did Nifty 50 fall the next trading day?
            </button>
            <button
              type="button"
              className="btn-xs"
              data-testid="ask-example-flagship-commodities"
              onClick={() => submitAskQuestion("FII selling aur commodities ke beech koi relation hai? Crude aur gold check karo. Rupee ka bhi role ho sakta hai?")}
            >
              FII selling vs Crude, Gold &amp; Rupee?
            </button>
            <button
              type="button"
              className="btn-xs"
              data-testid="ask-example-crude-usdinr"
              onClick={() => submitAskQuestion("What is the relationship between Brent crude oil and USD/INR?")}
            >
              Brent Crude vs USD/INR?
            </button>
          </div>

          {askLoading && (
            <small className="mono" style={{ display: "block", marginTop: 8, color: "#38bdf8" }} data-testid="ask-quantdesk-loading">
              Running read-only database check...
            </small>
          )}

          {askError && (
            <div className="warn-banner" style={{ marginTop: 8 }} data-testid="ask-quantdesk-error">
              {askError}
            </div>
          )}

          {askResult && (
            <div
              className="panel-card"
              data-testid="ask-quantdesk-result"
              style={{ marginTop: 8, padding: 10, background: "#0b131c", borderColor: "#334155" }}
            >
              <div className="row-between">
                <div className="mono" data-testid="ask-direct-answer" style={{ color: "#f8fafc", fontWeight: 700, fontSize: 12.5 }}>
                  {askResult.answer}
                </div>
                <span
                  className={`badge ${askResult.status === "ok" ? "badge-green" : askResult.status === "insufficient_data" ? "badge-amber" : "badge-red"}`}
                  data-testid="ask-status-badge"
                >
                  {String(askResult.status || "error").toUpperCase()}
                </span>
              </div>

              {askResult.intent === "research_explorer" ? (
                <ResearchExplorerView
                  result={askResult}
                  askExplain={askExplain}
                  askExplainLoading={askExplainLoading}
                  onExplainWithQwen={explainAskResultWithQwen}
                  onRerunOptions={(opts) => submitAskQuestion(undefined, opts)}
                  onError={onError}
                />
              ) : askResult.intent === "unsupported" ? (
                <div style={{ marginTop: 8 }}>
                  <small style={{ display: "block", color: "#94a3b8", marginBottom: 4 }}>
                    Supported questions you can click:
                  </small>
                  <div className="row-gap" style={{ flexWrap: "wrap" }}>
                    {(askResult.supported_examples || []).map((ex: string, idx: number) => (
                      <button
                        key={ex}
                        type="button"
                        className="btn-xs"
                        data-testid={`ask-unsupported-example-${idx}`}
                        onClick={() => submitAskQuestion(ex)}
                      >
                        {ex}
                      </button>
                    ))}
                  </div>
                  <div className="mono" style={{ marginTop: 6, color: "#94a3b8", fontSize: 11 }} data-testid="ask-queried-at">
                    Queried at (IST): {askResult.queried_at_ist} IST
                  </div>
                </div>
              ) : (
                <>
                  <div className="kpi-strip" style={{ marginTop: 8 }}>
                    <div className="kpi-box">
                      <small>SOURCE / VENUE</small>
                      <b data-testid="ask-source-meta" style={{ fontSize: 11.5, overflowWrap: "anywhere" }}>
                        {askResult.intent === "daily_fii_coverage"
                          ? ((askResult.source_metadata?.sources || []).join(" · ") || "None")
                          : `${askResult.result?.venue_used || "None"}${askResult.source_metadata?.cash_sources?.length ? ` · ${askResult.source_metadata.cash_sources.join(", ")}` : ""}`}
                      </b>
                    </div>
                    <div className="kpi-box">
                      <small>OBSERVATION PERIOD</small>
                      <b data-testid="ask-obs-period" style={{ fontSize: 11.5, overflowWrap: "anywhere" }}>
                        {askResult.intent === "daily_fii_coverage"
                          ? (askResult.result?.observation_period || "None")
                          : (askResult.result?.usable_date_range || "None")}
                      </b>
                    </div>
                    <div className="kpi-box">
                      <small>
                        {askResult.intent === "daily_fii_coverage"
                          ? "SAMPLE SIZE"
                          : askResult.result?.single_observation_warning
                          ? "OUTCOME (SINGLE OBSERVATION)"
                          : "SAMPLE SIZE & RATE"}
                      </small>
                      <b data-testid="ask-sample-size" style={{ fontSize: 11.5, overflowWrap: "anywhere" }}>
                        {askResult.intent === "daily_fii_coverage"
                          ? `${askResult.result?.distinct_dates_count ?? 0} date(s) / ${askResult.result?.eligible_rows_count ?? 0} rows`
                          : askResult.result?.matched_selling_days > 0
                          ? `${askResult.result.outcome_fraction} (${Number(askResult.result.observed_decline_rate_pct).toFixed(2)}%) · ${askResult.result.matched_selling_days} matched / ${askResult.result.total_selling_days} selling`
                          : `0 matched / ${askResult.result?.total_selling_days ?? 0} selling (${askResult.result?.total_eligible_cash_sessions ?? 0} eligible)`}
                      </b>
                    </div>
                    <div className="kpi-box">
                      <small>
                        {askResult.intent === "daily_fii_coverage" ? "LATEST TRADING DATE" : "INDEX SERIES"}
                      </small>
                      <b data-testid="ask-extra-metric" style={{ fontSize: 11.5, overflowWrap: "anywhere" }}>
                        {askResult.intent === "daily_fii_coverage"
                          ? (askResult.result?.latest_trading_date || "None")
                          : `${askResult.result?.index_series?.instrument_id || "NSE_INDEX|Nifty 50"} (${askResult.result?.index_series?.available ? "1d OK" : "MISSING"})`}
                      </b>
                    </div>
                    <div className="kpi-box">
                      <small>QUERIED AT (IST)</small>
                      <b data-testid="ask-queried-at" style={{ fontSize: 11.5, overflowWrap: "anywhere" }}>
                        {askResult.queried_at_ist} IST
                      </b>
                    </div>
                    <div className="kpi-box">
                      <small>LAST SUCCESSFUL SYNC</small>
                      <b data-testid="ask-last-sync" style={{ fontSize: 11.5 }}>
                        {askResult.last_successful_sync_ist ? formatFeedDate(askResult.last_successful_sync_ist) : "Not recorded"}
                      </b>
                    </div>
                  </div>

                  {askResult.limitations?.length > 0 && (
                    <div style={{ marginTop: 6 }} data-testid="ask-limitations">
                      {askResult.limitations.map((lim: string, i: number) => (
                        <small key={i} className="mono" style={{ display: "block", color: "#cbd5e1", fontSize: 11 }}>
                          • {lim}
                        </small>
                      ))}
                    </div>
                  )}

                  <div className="row-between" style={{ marginTop: 8, alignItems: "flex-start", gap: 8 }}>
                    <details data-testid="ask-how-calculated" style={{ flex: 1 }}>
                      <summary style={{ cursor: "pointer", fontSize: 11.5, color: "#94a3b8" }}>
                        How this was calculated
                      </summary>
                      <div className="mono" style={{ marginTop: 6, fontSize: 11, color: "#cbd5e1" }}>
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
                        <small className="mono" style={{ display: "block", marginTop: 6, color: "#fbbf24" }} data-testid="ask-qwen-error">
                          {askExplain.error}
                        </small>
                      )}
                      {askExplain.used_qwen && askExplain.text ? (
                        <div className="mono" data-testid="ask-qwen-text" style={{ marginTop: 6, color: "#e2e8f0", fontSize: 12 }}>
                          {askExplain.text}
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

        {/* Historical Reference Bundle Importer & Receipts */}
        <div className="panel-card" style={{ marginTop: 8, background: "#070c11" }}>
          <div className="row-between">
            <div>
              <strong>Historical Reference Pack Import (Validated Staging → REFERENCE_ONLY)</strong>
              <small style={{ display: "block", color: "#94a3b8" }}>
                Validates observations SHA-256, unique keys, coverage.csv, and units without promoting monthly/unverified timestamps into daily S17/S18 signals.
              </small>
            </div>
            <div className="row-gap">
              <input
                ref={zipInputRef}
                type="file"
                accept=".zip"
                data-testid="reference-zip-input"
                onChange={(e) => {
                  const f = e.target.files?.[0];
                  if (f) importZipBundle(f);
                }}
              />
              <button
                type="button"
                className="btn-primary"
                data-testid="import-workspace-bundle-btn"
                disabled={busy}
                onClick={() => importZipBundle()}
              >
                Import Workspace Reference Pack
              </button>
            </div>
          </div>
          {bundleStatus && (
            <div className="ok-txt" data-testid="bundle-import-status" style={{ marginTop: 6 }}>
              {bundleStatus}
            </div>
          )}
          {(invData.bundles || []).length > 0 && (
            <small className="mono" style={{ display: "block", marginTop: 6, color: "#cbd5e1" }}>
              Imported Bundle(s): {(invData.bundles || []).map((b: any) => `${b.bundle_name} (${b.snapshot_date} · valid ${b.valid_rows}/${b.total_rows} · coverage_match=${b.coverage_match})`).join(" | ")}
            </small>
          )}
        </div>

        {activeDataset && (
          <div className="kpi-strip" style={{ marginTop: 6 }}>
            <div className="kpi-box"><small>ACTIVE SNAPSHOT</small><b>{activeDataset.name}</b></div>
            <div className="kpi-box"><small>ROWS / SYMBOLS</small><b>{activeDataset.rows} / {activeDataset.symbols.length}</b></div>
            <div className="kpi-box"><small>CALENDAR STATE</small><b>{activeDataset.quality?.calendar_state || "UNVERIFIED"}</b></div>
            <div className="kpi-box"><small>GAPS / DUPS / OUTLIERS</small><b>{activeDataset.quality?.gaps ?? 0} / {activeDataset.quality?.duplicate_keys ?? 0} / {activeDataset.quality?.outliers ?? 0}</b></div>
          </div>
        )}
      </div>

      {/* Bulk Downloader & Job Control Panel */}
      <div className="panel-card">
        <div className="row-between">
          <h3>Upstox V3 Primary Bulk Acquisition Engine</h3>
          <div className="row-gap">
            <button type="button" className="btn-primary" disabled={busy} onClick={startDownload}>
              {busy ? "Starting..." : "Download Selection"}
            </button>
          </div>
        </div>
        <div className="grid-4" style={{ marginTop: 6 }}>
          <label>
            Universe / Scope
            <select value={dlUniverse} onChange={(e) => setDlUniverse(e.target.value)}>
              <option value="NIFTY200">NIFTY200 (200 stocks)</option>
              <option value="NIFTY50">NIFTY50 (50 stocks)</option>
              <option value="NIFTY100">NIFTY100 (100 stocks)</option>
              <option value="NIFTY500">NIFTY500 (500 stocks)</option>
              <option value="NIFTY200_WITH_SEED">NIFTY200 + Exited Seed</option>
              <option value="INDICES_ALL">Benchmark &amp; Sector Indices + VIX</option>
              <option value="INTRADAY_LIQUID">Intraday Liquid Leaders (13)</option>
              <option value="ACTIVE_FUTURES">Active MCX/FX/NSE Futures</option>
              <option value="CUSTOM">Custom Symbols</option>
            </select>
          </label>
          <label>
            Timeframe
            <select value={dlTf} onChange={(e) => setDlTf(e.target.value)}>
              <option value="1d">1d (Daily 2016–2026)</option>
              <option value="1wk">1wk (Weekly)</option>
              <option value="1h">1h (Hourly 2022+)</option>
              <option value="15m">15m (Intraday 2022+)</option>
              <option value="5m">5m (Intraday 2022+)</option>
            </select>
          </label>
          <label>
            Start Date
            <input type="date" value={dlStart} onChange={(e) => setDlStart(e.target.value)} />
          </label>
          <label>
            End Date
            <input type="date" value={dlEnd} onChange={(e) => setDlEnd(e.target.value)} />
          </label>
        </div>
        {dlUniverse === "CUSTOM" && (
          <label style={{ marginTop: 6 }}>
            Custom Symbols (comma-separated, e.g. INFY,TCS,HDFCBANK)
            <input value={dlCustomSyms} onChange={(e) => setDlCustomSyms(e.target.value)} />
          </label>
        )}

        {latestJob && (
          <div className="panel-card" style={{ marginTop: 8, background: "#070c11" }}>
            <div className="row-between">
              <small className="mono">
                Job <strong>{latestJob.job_id}</strong> ({latestJob.universe} · {latestJob.timeframe}) · Status: <strong>{latestJob.status}</strong> · Current: {latestJob.current_instrument || "—"}
              </small>
              <div className="row-gap">
                {latestJob.status === "running" && (
                  <>
                    <button type="button" className="btn-xs" onClick={() => controlJob(latestJob.job_id, "pause")}>Pause</button>
                    <button type="button" className="btn-xs" onClick={() => controlJob(latestJob.job_id, "cancel")}>Cancel</button>
                  </>
                )}
                {(latestJob.status === "paused" || latestJob.status === "paused_auth") && (
                  <button type="button" className="btn-xs" onClick={() => controlJob(latestJob.job_id, "resume")}>Resume</button>
                )}
                {latestJob.failed_instruments > 0 && (
                  <button type="button" className="btn-xs" onClick={() => controlJob(latestJob.job_id, "retry_failed")}>Retry Failed ({latestJob.failed_instruments})</button>
                )}
              </div>
            </div>
            <progress value={pct} max={100} style={{ width: "100%", height: 10, marginTop: 6 }} />
            <div className="row-between" style={{ marginTop: 4 }}>
              <small className="mono">
                Completed: {latestJob.completed_instruments}/{latestJob.total_instruments} · Failed: {latestJob.failed_instruments} · Bars: {latestJob.total_bars} · Throughput: {latestJob.throughput_bars_sec} bars/s · ETA: {latestJob.eta_seconds}s · Last update: {String(latestJob.updated_at || "").slice(0, 19)}
              </small>
            </div>
            {latestJob.error_summary && <div className="warn-banner" style={{ marginTop: 4 }}>{latestJob.error_summary}</div>}
          </div>
        )}
      </div>

      {/* Configured Feed Refresh Schedule & Watermarks (F8) */}
      <div className="panel-card" data-testid="f8-scheduler-feeds">
        <div className="row-between">
          <div>
            <h3>Configured Feed Auto-Refresh &amp; Per-Feed Watermarks</h3>
            <small className="mono" style={{ color: "#94a3b8" }}>
              Tracked Symbol/TF Watermarks: {schedData.tracked_instrument_watermarks ?? 0}
            </small>
          </div>
          <div className="row-gap">
            <button
              type="button"
              className="btn-primary"
              data-testid="scheduler-run-all-btn"
              disabled={schedBusyKey !== null}
              onClick={() => runScheduledSync()}
            >
              {schedBusyKey === "ALL" ? "Syncing All Feeds..." : "Run Scheduled Sync Now"}
            </button>
          </div>
        </div>
        {schedMsg && (
          <div className="mono" style={{ marginTop: 6, fontSize: 12, color: "#cbd5e1" }} data-testid="scheduler-run-msg">
            {schedMsg}
          </div>
        )}
        <div className="grid-2" style={{ marginTop: 8 }}>
          {(schedData.feeds || []).map((fd: any) => {
            const st = String(fd.status || "NEEDS DATA");
            const badgeCls =
              st === "OK"
                ? "badge-green"
                : st === "PARTIAL"
                  ? "badge-amber"
                  : "badge-red";
            const lagSample = (fd.lagging_sample || [])
              .slice(0, 3)
              .map((x: any) => `${x.symbol}:${x.latest_actual_obs}`)
              .join(", ");
            return (
              <div
                key={fd.feed_key}
                className="panel-card"
                data-testid={`sched-feed-${fd.feed_key}`}
                style={{ padding: 8, background: "#070c11" }}
              >
                <div className="row-between">
                  <div>
                    <strong style={{ fontSize: 12 }}>{fd.label}</strong>
                    <small className="mono" style={{ display: "block", color: "#94a3b8" }}>
                      Source: {fd.source}
                    </small>
                  </div>
                  <div className="row-gap">
                    <span className={`badge ${badgeCls}`} data-testid={`sched-status-${fd.feed_key}`}>{st}</span>
                    <button
                      type="button"
                      className="btn-xs"
                      disabled={schedBusyKey !== null}
                      onClick={() => runScheduledSync([fd.feed_key])}
                    >
                      {schedBusyKey === fd.feed_key ? "Syncing..." : "Sync"}
                    </button>
                  </div>
                </div>
                <small className="mono" style={{ display: "block", marginTop: 4, color: "#cbd5e1" }}>
                  Frequency: {fd.frequency} · Rows: {fmtNum(fd.persisted_rows, 0)} · Latest Obs: {formatFeedDate(fd.latest_actual_observation)}
                </small>
                <small className="mono" style={{ display: "block", color: "#64748b" }}>
                  Last Success Fetch: {formatFeedDate(fd.last_successful_fetch)} · Next Run (IST): {formatFeedDate(schedData.next_scheduled_run_ist)}
                </small>
                {lagSample && (
                  <small className="mono" style={{ display: "block", color: "#f59e0b" }}>
                    Lagging symbol(s): {lagSample}
                  </small>
                )}
                {fd.last_error && (
                  <small className="mono" style={{ display: "block", color: st === "TOKEN_EXPIRED" || st === "FAILED" ? "#f87171" : "#fbbf24" }}>
                    {fd.failure_kind ? `[${fd.failure_kind}] ` : ""}{fd.last_error}
                  </small>
                )}
              </div>
            );
          })}
        </div>
      </div>

      {/* Independent Per-Source Readiness & Retries (F8) */}
      <div className="panel-card" data-testid="f8-source-cards">
        <div className="row-between">
          <h3>Provider Sources (Independent Quality &amp; Refresh)</h3>
          {sourceRefreshMsg && <small className="mono">{sourceRefreshMsg}</small>}
        </div>
        <div className="grid-3" style={{ marginTop: 6 }}>
          {(invData.sources || []).map((src: any) => {
            const pillClass =
              src.status === "VERIFIED" || src.status === "VERIFIED_CONTRACTS"
                ? "badge-green"
                : src.status === "REFERENCE_ONLY"
                  ? "badge-amber"
                  : "badge-red";
            return (
              <div
                key={src.source_key}
                className="panel-card"
                data-testid={`source-card-${src.source_key}`}
                style={{ padding: 8, background: "#070c11" }}
              >
                <div className="row-between">
                  <strong style={{ fontSize: 12 }}>{src.label}</strong>
                  <span className={`badge ${pillClass}`}>{src.status}</span>
                </div>
                <small className="mono" style={{ display: "block", marginTop: 4, color: "#94a3b8" }}>
                  Series: {src.series_count} · Rows: {fmtNum(src.total_rows, 0)} · Span: {src.min_date || "—"} .. {src.max_date || "—"}
                </small>
                <div className="row-between" style={{ marginTop: 4 }}>
                  <small className="mono" style={{ color: "#64748b" }}>
                    Refresh: {src.last_refresh ? String(src.last_refresh).slice(0, 19) : "never"}
                  </small>
                  {src.can_refresh && (
                    <button
                      type="button"
                      className="btn-xs"
                      disabled={sourceBusyKey === src.source_key}
                      onClick={() => refreshSingleSource(src.source_key)}
                    >
                      {sourceBusyKey === src.source_key ? "Refreshing..." : "Retry / Refresh"}
                    </button>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      </div>

      {/* "Mere Paas Kya Data Hai?" Series Inventory & Samples Viewer */}
      <div className="panel-card" data-testid="f8-data-inventory">
        <div className="row-between">
          <h3>Data Inventory — Mere Paas Kya Data Hai? ({(invData.series || []).length} / {invData.total_series_count ?? 0} series)</h3>
          <div className="row-gap">
            <input
              placeholder="Filter series..."
              aria-label="Filter series"
              value={invSeriesFilter}
              onChange={(e) => setInvSeriesFilter(e.target.value)}
            />
            <input
              placeholder="Filter source..."
              aria-label="Filter source"
              value={invSource}
              onChange={(e) => setInvSource(e.target.value)}
              style={{ width: 120 }}
            />
            <input
              placeholder="Year (e.g. 2025)"
              aria-label="Filter inventory year"
              value={invYear}
              onChange={(e) => setInvYear(e.target.value)}
              style={{ width: 105 }}
            />
            <select value={invQuality} aria-label="Filter quality" onChange={(e) => setInvQuality(e.target.value)}>
              <option value="">All Dispositions</option>
              <option value="VALID">VALID (Promoted)</option>
              <option value="REFERENCE_ONLY">REFERENCE_ONLY</option>
            </select>
          </div>
        </div>
        <VirtualGrid
          title="Click any series row below to inspect sample values & publication timestamps"
          height={250}
          rows={(invData.series || []).map((r: any) => ({
            series_id: r.series_id,
            source: r.source,
            frequency: r.frequency,
            units: r.units,
            min_date: r.min_date,
            max_date: r.max_date,
            valid_count: r.valid_count,
            rejected_count: r.rejected_count,
            latest_observation: r.latest_observation,
            latest_publication: r.latest_publication,
            gaps: r.gaps,
            vintage_id: r.vintage_id,
            quality_disposition: r.quality_disposition,
            pit_status: r.pit_status,
            consuming_strategies: r.consuming_strategies,
          }))}
          onSelectRow={(row) => setSelectedSampleSid(String(row.series_id))}
        />

        <div className="panel-card" style={{ marginTop: 8, background: "#070c11" }} data-testid="f8-samples-panel">
          <div className="row-between">
            <div className="row-gap">
              <strong>Sample Values: {selectedSampleSid}</strong>
              {[
                "BIS_IN_POLICY_RATE",
                "INDIRLTLT01STM",
                "IRSTCI01INM156N",
                "FII_DII_CASH_MONTHLY_MONEYCONTROL_SECONDARY",
                "NIFTY_50_VALUATIONS",
                "FNO_PARTICIPANT_OI",
                "USDINR",
              ].map((sid) => (
                <button
                  key={sid}
                  type="button"
                  className={`btn-xs ${selectedSampleSid === sid ? "btn-primary" : ""}`}
                  onClick={() => setSelectedSampleSid(sid)}
                >
                  {sid}
                </button>
              ))}
            </div>
            <div className="row-gap">
              <input
                placeholder="Sample year..."
                value={sampleYear}
                onChange={(e) => setSampleYear(e.target.value)}
                style={{ width: 100 }}
              />
              <button type="button" className="btn-xs" onClick={() => loadSamples(selectedSampleSid, sampleYear)}>
                Reload Samples
              </button>
            </div>
          </div>
          <VirtualGrid title={`${selectedSampleSid} (${sampleRows.length} recent rows shown)`} height={175} rows={sampleRows} />
        </div>
      </div>

      {/* Instrument x Year Coverage Matrix */}
      <div className="panel-card">
        <div className="row-between">
          <h3>Central Market Coverage Matrix ({covData.total_instruments} instruments matched)</h3>
          <div className="row-gap">
            <select value={covTf} onChange={(e) => setCovTf(e.target.value)}>
              {["1d", "1h", "15m", "5m"].map((tf) => <option key={tf} value={tf}>TF: {tf}</option>)}
            </select>
            <select value={covUni} onChange={(e) => setCovUni(e.target.value)}>
              <option value="">All Universes</option>
              {universes.map((u) => <option key={u} value={u}>{u}</option>)}
            </select>
            <select value={covSector} onChange={(e) => setCovSector(e.target.value)}>
              <option value="">All Sectors</option>
              {sectorsList.map((s) => <option key={s} value={s}>{s}</option>)}
            </select>
            <select value={covIssue} onChange={(e) => setCovIssue(e.target.value)}>
              <option value="">All Health States</option>
              <option value="missing_data">Missing Data</option>
              <option value="stale_data">Stale Data</option>
              <option value="unverified_actions">Unverified Actions</option>
              <option value="incomplete_history">Incomplete History</option>
              <option value="quarantined_dups">Quarantined Dups</option>
            </select>
          </div>
        </div>
        <VirtualGrid title="Instrument × Year Bar Counts" height={220} rows={covData.rows || []} />
      </div>

      <div className="grid-2">
        <VirtualGrid title="Data Quarantine & Duplicate Audit Log" height={180} rows={quarantine} />
        <VirtualGrid title="Cross-Source Close Price Reconciliation (Upstox vs NSE BhavCopy)" height={180} rows={recon} />
      </div>

      <div className="grid-2">
        <VirtualGrid title="Dataset Capability Matrix" height={190} rows={caps} />
        <VirtualGrid title="Versioned NSE Calendars (2016–2026)" height={190} rows={cals} />
      </div>

      <div className="grid-2">
        <VirtualGrid title="Optional Auxiliary Datasets & Required Schemas" height={180} rows={optSchemas} />
        <VirtualGrid title="Versioned Fee Schedules & Cost Modes" height={180} rows={fees} />
      </div>
    </div>
  );
}
