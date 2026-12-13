import {Discovery} from "./components/Discovery";
import React, { useEffect, useMemo, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { create } from "zustand";
import "./style.css";
import { api, downloadText, fmtInr, fmtNum, Row } from "./api";
import { EChartBox } from "./components/EChartBox";
import { ResearchWorkspace } from "./components/ResearchWorkspace";
import { VirtualGrid } from "./components/VirtualGrid";
import { CsvImporter, Dataset, UpstoxFeed } from "./components/DataFeeds";
import {
  CompareCombinePanel,
  DataRegistryPanel,
  GovernanceICPanel,
  PortfolioRiskPanel,
  RiskStressPanel,
  SignalLabPanel,
  ValidationPanel,
} from "./components/TerminalPanels";

type StrategyCatalogItem = {
  strategy_id: string;
  name: string;
  version: string;
  hypothesis: string;
  economic_rationale: string;
  formulas: string;
  required_datasets: string[];
  output_type: string;
  available: boolean;
  data_status: string;
  readiness_state?: string;
  status_reason?: string;
  required_history_bars?: number;
  minimum_symbols?: number;
  observed_max_bars?: number;
  observed_instruments?: number;
  usable_instruments?: number;
  recommended_scopes?: string[];
  search_space?: Record<string, any>;
};

type TerminalStore = {
  activeRun: any | null;
  activeRunSignature: string | null;
  setActiveRun: (r: any, signature?: string | null) => void;
  clearActiveRun: () => void;
};

const useTerminalStore = create<TerminalStore>((set) => ({
  activeRun: null,
  activeRunSignature: null,
  setActiveRun: (activeRun, activeRunSignature = null) => set({ activeRun, activeRunSignature }),
  clearActiveRun: () => set({ activeRun: null, activeRunSignature: null }),
}));

const TABS = [
  { id: "backtest", key: "F1", label: "F1 Backtest & Chart" },
  { id: "signals", key: "F2", label: "F2 Signal Lab" },
  { id: "portfolio", key: "F3", label: "F3 Portfolio & Factor" },
  { id: "validation", key: "F4", label: "F4 Validation & MC" },
  { id: "risk", key: "F5", label: "F5 Risk & Stress" },
  { id: "compare", key: "F6", label: "F6 Compare & Combine" },
  { id: "ic", key: "F7", label: "F7 IC Governance" },
  { id: "data", key: "F8", label: "F8 Data & Calendars" },
  { id: "research", key: "F9", label: "Research" },
  { id: "discovery", key: "F10", label: "Discovery" },
] as const;

type TabId = (typeof TABS)[number]["id"];

const COMMAND_HINTS = [
  "BT S03",
  "BT S01",
  "BT S19",
  "BT MA",
  "IC S02",
  "IC S19",
  "OPT cost_aware",
  "OPT hrp",
  "WF S13",
  "CMP ALL",
  "RISK",
  "STRESS",
  "DOSSIER S03",
  "MEMO",
];

function TerminalApp() {
  const { activeRun, activeRunSignature, setActiveRun, clearActiveRun } = useTerminalStore();

  // Workspace datasets, strategies & runs
  const [datasets, setDatasets] = useState<Dataset[]>([]);
  const [datasetId, setDatasetId] = useState("");
  const [includeSynthList, setIncludeSynthList] = useState(true);
  const [strategies, setStrategies] = useState<StrategyCatalogItem[]>([]);
  const [baselines, setBaselines] = useState<string[]>(["MA crossover", "Channel breakout", "Channel reversal"]);
  const [taxonomy, setTaxonomy] = useState<{ sector: string; industries: string[] }[]>([]);
  const [marketSectors, setMarketSectors] = useState<string[]>([]);
  const [marketIndustries, setMarketIndustries] = useState<string[]>([]);
  const [savedRuns, setSavedRuns] = useState<any[]>([]);

  // Explorer selection & Catalog-Backed Scope Builder state
  const [scopeType, setScopeType] = useState("ALL_DATASET");
  const [scopeSector, setScopeSector] = useState("IT");
  const [scopeIndustry, setScopeIndustry] = useState("");
  const [customBasketText, setCustomBasketText] = useState("INFY,TCS,HDFCBANK,ICICIBANK");
  const [scopeTimeframe, setScopeTimeframe] = useState("1d");
  const [scopeStart, setScopeStart] = useState("2016-01-01");
  const [scopeEnd, setScopeEnd] = useState("2026-12-08");
  const [universePolicy, setUniversePolicy] = useState<"AUTO" | "HISTORICAL_PIT" | "CURRENT_BASKET_EXPLORATORY">("AUTO");
  const [allowPreEntryWarmup, setAllowPreEntryWarmup] = useState(false);
  const [assemblyInfo, setAssemblyInfo] = useState<any>(null);
  const [dataRevision, setDataRevision] = useState("");
  const [blockedRunReason, setBlockedRunReason] = useState("");
  const [symSearch, setSymSearch] = useState("");
  const [selectedSymbol, setSelectedSymbol] = useState("");
  const [selectedStrategies, setSelectedStrategies] = useState<string[]>(["MA crossover"]);
  const [primaryStrategy, setPrimaryStrategy] = useState("MA crossover");

  // Strategy & Execution Parameters (Right Panel)
  const [fast, setFast] = useState(5);
  const [slow, setSlow] = useState(20);
  const [customParamsJson, setCustomParamsJson] = useState("{}");
  const [capital, setCapital] = useState(100000);
  const [adjusted, setAdjusted] = useState(false);
  const [execMode, setExecMode] = useState<"vectorised" | "event">("vectorised");
  const [costModel, setCostModel] = useState("india_delivery");
  const [costMode, setCostMode] = useState("ILLUSTRATIVE");
  const [slipModel, setSlipModel] = useState("none");
  const [slipBps, setSlipBps] = useState(0);
  const [shortPolicy, setShortPolicy] = useState<"LONG_ONLY" | "INTRADAY" | "FUTURES">("LONG_ONLY");
  const [delayBars, setDelayBars] = useState(0);
  const [respectHoldout, setRespectHoldout] = useState(false);
  const [lakhCrore, setLakhCrore] = useState(false);

  // Navigation, Layout, Command Bar & Async Console state
  const [activeTab, setActiveTab] = useState<TabId>("backtest");
  const [archiveRequest,openArchive]=useState(0);
  function browseArchive(){
    openArchive(n=>n+1);
    setActiveTab("discovery");
    setErrorMsg("");
  }
  const [visited, setVisited] = useState<Partial<Record<TabId,boolean>>>({});
  useEffect(()=>{
    if(activeTab==="research"||activeTab==="discovery")setVisited(prev=>({...prev,[activeTab]:true}));
  },[activeTab]);
  const [chartView, setChartView] = useState<"Equity" | "Drawdown" | "Price">("Equity");
  const [eqLogScale, setEqLogScale] = useState(false);
  const [focusBar, setFocusBar] = useState<number | null>(null);
  const [bottomTab, setBottomTab] = useState<"blotter" | "jobs" | "risk" | "trials" | "journal" | "workspaces">("blotter");
  const [maximizeCenter, setMaximizeCenter] = useState(false);
  const [researchShowSidebars, setResearchShowSidebars] = useState(false);
  const [researchShowBlotter, setResearchShowBlotter] = useState(false);
  const [leftW, setLeftW] = useState(275);
  const [rightW, setRightW] = useState(265);
  const [bottomH, setBottomH] = useState(225);

  const [cmdText, setCmdText] = useState("");
  const [cmdHistory, setCmdHistory] = useState<string[]>([]);
  const [cmdHistIdx, setCmdHistIdx] = useState(-1);
  const [showSuggest, setShowSuggest] = useState(false);
  const cmdRef = useRef<HTMLInputElement>(null);

  // Data outputs across panels
  const [sigLab, setSigLab] = useState<any>(null);
  const [valRes, setValRes] = useState<any>(null);
  const [riskRes, setRiskRes] = useState<any>(null);
  const [trialLog, setTrialLog] = useState<any>({ total_attempts: 0, effective_distinct_configs: 0, items: [] });
  const [activeJobs, setActiveJobs] = useState<any[]>([]);
  const [journal, setJournal] = useState<any[]>([]);
  const [journalSearch, setJournalSearch] = useState("");
  const [newNoteTitle, setNewNoteTitle] = useState("");
  const [newNoteBody, setNewNoteBody] = useState("");
  const [workspaces, setWorkspaces] = useState<any[]>([]);
  const [wsName, setWsName] = useState("Default Terminal");

  const [busy, setBusy] = useState(false);
  const [errorMsg, setErrorMsg] = useState("");
  const [holdoutBadge, setHoldoutBadge] = useState("HOLDOUT LOCKED");
  const [synSeed, setSynSeed] = useState(42);
  const [synMode, setSynMode] = useState("planted_trend");

  const activeDs = useMemo(() => datasets.find((d) => d.id === datasetId), [datasets, datasetId]);
  const activeStratMeta = useMemo(
    () => strategies.find((s) => s.strategy_id === primaryStrategy),
    [strategies, primaryStrategy],
  );
  const currentConfigSignature = useMemo(
    () =>
      JSON.stringify({
        dataset: datasetId,
        symbol: selectedSymbol || "",
        strategy: primaryStrategy,
        execMode,
        costModel,
        costMode,
        shortPolicy,
        adjusted,
        respectHoldout,
        params: primaryStrategy.startsWith("S") ? customParamsJson : `${fast}:${slow}`,
      }),
    [datasetId, selectedSymbol, primaryStrategy, execMode, costModel, costMode, shortPolicy, adjusted, respectHoldout, customParamsJson, fast, slow],
  );
  const isResultStale = Boolean(
    activeRun && (
      activeRunSignature
        ? activeRunSignature !== currentConfigSignature
        : (activeRun.config?.strategy !== primaryStrategy || activeRun.config?.dataset !== datasetId || (activeRun.config?.symbol || "") !== selectedSymbol)
    ),
  );

  useEffect(() => {
    api<{warnings?: string[]}>("startup").then(status => {
      if (status?.warnings?.length) setErrorMsg("Partial update · " + status.warnings.join(" · "));
    }).catch(() => {});
  }, []);

  async function refreshInitial() {
    try {
      const [dsRes, taxRes, trRes, runsRes, jRes, wsRes, muRes] = await Promise.all([
        api<Dataset[]>(`datasets?include_synthetic=${includeSynthList}`),
        api<{ sectors: { sector: string; industries: string[] }[] }>("taxonomy"),
        api<any>("trials"),
        api<any[]>("runs"),
        api<any[]>("ic/journal"),
        api<any[]>("workspaces"),
        api<{ sectors: string[]; industries: string[] }>("market/universes").catch(() => ({ sectors: [], industries: [] })),
      ]);
      setDatasets(Array.isArray(dsRes) ? dsRes : []);
      setTaxonomy(Array.isArray(taxRes?.sectors) ? taxRes.sectors : []);
      setMarketSectors(Array.isArray(muRes?.sectors) ? muRes.sectors : []);
      setMarketIndustries(Array.isArray(muRes?.industries) ? muRes.industries : []);
      if (!scopeIndustry && muRes?.industries?.length) setScopeIndustry(muRes.industries[0]);
      setTrialLog(trRes || { total_attempts: 0, effective_distinct_configs: 0, items: [] });
      setSavedRuns(Array.isArray(runsRes) ? runsRes : []);
      setJournal(Array.isArray(jRes) ? jRes : []);
      setWorkspaces(Array.isArray(wsRes) ? wsRes : []);
      if (!datasetId && dsRes.length) {
        selectDataset(dsRes[0]);
      }
    } catch (e) {
      setErrorMsg(String(e));
    }
  }

  async function refreshStrategiesCatalog(dsId: string, modeVal = shortPolicy, symVal = selectedSymbol) {
    try {
      const qs = new URLSearchParams({ position_mode: modeVal });
      if (dsId) qs.set("dataset_id", dsId);
      if (symVal) qs.set("symbol", symVal);
      const res = await api<{ strategies: StrategyCatalogItem[]; baseline_strategies: string[]; data_revision?: string }>(`strategies?${qs.toString()}`);
      setStrategies(res.strategies || []);
      setBaselines(res.baseline_strategies || baselines);
      if (res.data_revision) setDataRevision(res.data_revision);
    } catch {
      // Ignore transient catalog lookup errors before dataset exists
    }
  }

  useEffect(() => {
    refreshInitial();
  }, [includeSynthList]);

  useEffect(() => {
    refreshStrategiesCatalog(datasetId, shortPolicy, selectedSymbol);
    if (datasetId) {
      api<any>(`validation/holdout/${datasetId}`)
        .then((hs) => setHoldoutBadge(hs.holdout_used_badge || "HOLDOUT LOCKED"))
        .catch(() => setHoldoutBadge("HOLDOUT LOCKED"));
    }
  }, [datasetId, selectedSymbol, shortPolicy]);

  // Function keys + Ctrl+K global navigation
  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        cmdRef.current?.focus();
        return;
      }
      const fTab = TABS.find((t) => t.key === e.key);
      if (fTab) {
        e.preventDefault();
        if (fTab.id === "research") {
          setResearchShowSidebars(false);
          setResearchShowBlotter(false);
        }
        setActiveTab(fTab.id);
      }
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  // Poll active background jobs while any job is queued/running
  useEffect(() => {
    const running = activeJobs.filter((j) => j.status === "queued" || j.status === "running");
    if (!running.length) return;
    const t = setInterval(async () => {
      const updated = await Promise.all(
        activeJobs.map(async (j) => {
          if (j.status === "succeeded" || j.status === "failed" || j.status === "cancelled") return j;
          try {
            return await api<any>(`jobs/${j.job_id}`);
          } catch {
            return j;
          }
        }),
      );
      setActiveJobs(updated);
      const newlyDone = updated.find((u, i) => u.status === "succeeded" && activeJobs[i].status !== "succeeded" && u.result_id);
      if (newlyDone) {
        try {
          const r = await api<any>(`runs/${newlyDone.result_id}`);
          setActiveRun(r);
          setSavedRuns(await api<any[]>("runs"));
          setTrialLog(await api<any>("trials"));
        } catch {
          // ignore
        }
      }
    }, 600);
    return () => clearInterval(t);
  }, [activeJobs]);

  function selectDataset(d: Dataset) {
    setDatasetId(d.id);
    setAdjusted(!!d.has_actions);
    setSelectedSymbol("");
    setSigLab(null);
    setValRes(null);
    setBlockedRunReason("");
    setErrorMsg("");
  }

  function parsedParams(): Record<string, any> {
    if (primaryStrategy.startsWith("S")) {
      try {
        return JSON.parse(customParamsJson || "{}");
      } catch {
        throw new Error("Invalid JSON in Strategy Parameters override");
      }
    }
    return { fast, slow };
  }

  async function executeBacktest(stratOverride?: string, symOverride?: string, dsOverride?: string) {
    const effDs = dsOverride || datasetId;
    if (!effDs) {
      setErrorMsg("Select or load a dataset first.");
      return;
    }
    setBusy(true);
    setErrorMsg("");
    setBlockedRunReason("");
    try {
      const st = stratOverride || primaryStrategy;
      const pObj = st === primaryStrategy ? parsedParams() : st.startsWith("S") ? {} : { fast, slow };
      const body = {
        dataset: effDs,
        symbol: symOverride !== undefined ? symOverride || null : selectedSymbol || null,
        strategy: st,
        adjusted,
        mode: execMode,
        params: pObj,
        capital,
        cost_model: costModel,
        cost_mode: costMode,
        slippage_model: slipModel,
        slippage_bps: slipBps,
        delay_bars: delayBars,
        short_leg_policy: shortPolicy,
        respect_holdout: respectHoldout,
        include_analytics: true,
      };
      const res = await api<any>("runs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const sigForRes = JSON.stringify({
        dataset: body.dataset,
        symbol: body.symbol || "",
        strategy: body.strategy,
        execMode: body.mode,
        costModel: body.cost_model,
        costMode: body.cost_mode,
        shortPolicy: body.short_leg_policy,
        adjusted: body.adjusted,
        respectHoldout: body.respect_holdout,
        params: body.strategy.startsWith("S") ? (st === primaryStrategy ? customParamsJson : "{}") : `${fast}:${slow}`,
      });
      setActiveRun(res, sigForRes);
      setFocusBar(null);
      setChartView(res.members ? "Equity" : "Price");
      setActiveTab("backtest");
      const [tr, sr] = await Promise.all([api<any>("trials"), api<any[]>("runs")]);
      setTrialLog(tr);
      setSavedRuns(sr);
    } catch (e) {
      const msg = String(e);
      setBlockedRunReason(msg);
      setErrorMsg(msg);
    } finally {
      setBusy(false);
    }
  }

  async function enqueueBackgroundRun() {
    if (!datasetId) return;
    try {
      const job = await api<any>("jobs/runs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          dataset: datasetId,
          symbol: selectedSymbol || null,
          strategy: primaryStrategy,
          adjusted,
          mode: execMode,
          params: parsedParams(),
          capital,
          cost_model: costModel,
          short_leg_policy: shortPolicy,
          include_analytics: true,
        }),
      });
      setActiveJobs((prev) => [job, ...prev]);
      setBottomTab("jobs");
    } catch (e) {
      setErrorMsg(String(e));
    }
  }

  async function cancelJobAction(jobId: string) {
    try {
      const res = await api<any>(`jobs/${jobId}/cancel`, { method: "POST" });
      setActiveJobs((prev) => prev.map((j) => (j.job_id === jobId ? res : j)));
    } catch (e) {
      setErrorMsg(String(e));
    }
  }

  async function generateSyntheticDemo() {
    setBusy(true);
    setErrorMsg("");
    try {
      const ds = await api<Dataset>("datasets/synthetic", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ seed: synSeed, periods: 140, mode: synMode }),
      });
      const dsList = await api<Dataset[]>("datasets?include_synthetic=true");
      setDatasets(dsList);
      selectDataset(ds);
    } catch (e) {
      const msg = String(e);
      setBlockedRunReason(msg);
      setErrorMsg(msg);
    } finally {
      setBusy(false);
    }
  }

  async function runSignalDiagnostics(preproc: string[], stratOverride?: string) {
    if (!datasetId) return;
    setBusy(true);
    setErrorMsg("");
    try {
      const st = stratOverride || primaryStrategy;
      const r = await api("research/diagnostics", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          dataset: datasetId,
          strategy: st,
          params: st === primaryStrategy ? parsedParams() : {},
          symbol: selectedSymbol || null,
          preprocessing: preproc,
          horizons: [1, 2, 5, 10, 20],
        }),
      });
      setSigLab(r);
      setActiveTab("signals");
    } catch (e) {
      const msg = String(e);
      setBlockedRunReason(msg);
      setErrorMsg(msg);
    } finally {
      setBusy(false);
    }
  }

  async function runRiskCheck(weights: Record<string, number>, dd: number, modeVal: string) {
    if (!datasetId) return;
    setBusy(true);
    setErrorMsg("");
    try {
      const payload = {
        dataset: datasetId,
        proposed_weights: weights,
        capital,
        drawdown: dd,
        short_leg_policy: modeVal,
      };
      const [ev, ab] = await Promise.all([
        api("risk/evaluate", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }),
        api("risk/layer-ablation", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }),
      ]);
      setRiskRes({ eval: ev, ablation: ab.ablation });
      setActiveTab("risk");
      setBottomTab("risk");
    } catch (e) {
      const msg = String(e);
      setBlockedRunReason(msg);
      setErrorMsg(msg);
    } finally {
      setBusy(false);
    }
  }

  async function runMultiStrategyBatch() {
    if (!datasetId || !selectedStrategies.length) return;
    setBusy(true);
    setErrorMsg("");
    try {
      for (const st of selectedStrategies) {
        await api("runs", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            dataset: datasetId,
            symbol: selectedSymbol || null,
            strategy: st,
            params: st.startsWith("S") ? {} : { fast, slow },
            capital,
            cost_model: costModel,
            short_leg_policy: shortPolicy,
            include_analytics: true,
          }),
        });
      }
      setSavedRuns(await api<any[]>("runs"));
      setTrialLog(await api<any>("trials"));
      setActiveTab("compare");
    } catch (e) {
      const msg = String(e);
      setBlockedRunReason(msg);
      setErrorMsg(msg);
    } finally {
      setBusy(false);
    }
  }

  // Bloomberg command grammar parser -> actual actions
  async function executeCommand(rawCmd: string) {
    const clean = rawCmd.trim();
    if (!clean) return;
    setCmdHistory((prev) => [clean, ...prev.slice(0, 30)]);
    setCmdHistIdx(-1);
    setShowSuggest(false);

    const parts = clean.split(/\s+/);
    const verb = parts[0].toUpperCase();
    const arg1 = parts[1] || "";
    const arg2 = parts[2] || "";

    try {
      if (verb === "BT") {
        const strat = arg1.toUpperCase() === "MA" ? "MA crossover" : arg1 || primaryStrategy;
        setPrimaryStrategy(strat);
        let symOvr: string | undefined = undefined;
        let dsOvr: string | undefined = undefined;
        if (arg2) {
          const upper = arg2.toUpperCase();
          const norm = upper === "NIFTY200" ? "NIFTY_200" : upper;
          const dsSym = (activeDs?.symbols || []).find((s) => s.toUpperCase() === upper);
          if (dsSym) {
            symOvr = dsSym;
            setSelectedSymbol(dsSym);
          } else {
            const matchedDs = datasets.find(
              (d) =>
                d.name.toUpperCase().includes(norm) ||
                d.name.toUpperCase().includes(upper) ||
                (d.symbols || []).includes(upper),
            );
            if (matchedDs) {
              dsOvr = matchedDs.id;
              setDatasetId(matchedDs.id);
              const singleSym = (matchedDs.symbols || []).length === 1 ? "" : (matchedDs.symbols || []).includes(upper) ? upper : "";
              symOvr = singleSym;
              setSelectedSymbol(singleSym);
            } else {
              symOvr = arg2;
              setSelectedSymbol(arg2);
            }
          }
        }
        await executeBacktest(strat, symOvr, dsOvr);
      } else if (verb === "IC") {
        const strat = arg1 || primaryStrategy;
        setPrimaryStrategy(strat);
        await runSignalDiagnostics(["winsorise", "z_score"], strat);
      } else if (verb === "OPT") {
        setActiveTab("portfolio");
      } else if (verb === "WF") {
        setActiveTab("validation");
      } else if (verb === "CMP") {
        setActiveTab("compare");
      } else if (verb === "RISK" || verb === "STRESS") {
        const defaultW = Object.fromEntries((activeDs?.symbols || []).slice(0, 3).map((s) => [s, 0.3]));
        await runRiskCheck(defaultW, 0.08, shortPolicy);
      } else if (verb === "DOSSIER" || verb === "MEMO") {
        if (arg1) setPrimaryStrategy(arg1);
        setActiveTab("ic");
      } else {
        throw new Error(`Unknown command "${clean}". Try: BT S03, IC S19, OPT, WF, CMP, RISK, DOSSIER S03, MEMO.`);
      }
    } catch (e) {
      setErrorMsg(String(e));
    }
  }

  async function saveWorkspaceAction() {
    try {
      const ws = await api("workspaces", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          name: wsName,
          layout: { leftW, rightW, bottomH, activeTab, lakhCrore },
          state: { datasetId, selectedSymbol, primaryStrategy, activeRunId: activeRun?.id },
          notes: "Saved from terminal layout",
        }),
      });
      setWorkspaces(await api<any[]>("workspaces"));
      setBottomTab("workspaces");
      if (!ws.workspace_id) setErrorMsg("Workspace save failed");
    } catch (e) {
      setErrorMsg(String(e));
    }
  }

  async function addJournalNote() {
    if (!newNoteTitle.trim() || !newNoteBody.trim()) return;
    try {
      await api("ic/journal", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title: newNoteTitle,
          body: newNoteBody,
          strategy_id: primaryStrategy,
          run_ids: activeRun ? [activeRun.id] : [],
          tags: ["terminal_note"],
        }),
      });
      setNewNoteTitle("");
      setNewNoteBody("");
      setJournal(await api<any[]>(`ic/journal?q=${encodeURIComponent(journalSearch)}`));
    } catch (e) {
      setErrorMsg(String(e));
    }
  }

  // Candlestick + BUY/SELL markers or Equity/Drawdown chart builder for F1
  const mainChartOption = useMemo(() => {
    if (!activeRun?.ledger?.length) return null;
    const rows: Row[] = activeRun.ledger;
    const dates = rows.map((r) => String(r.timestamp));

    if (chartView === "Price" && !activeRun.members && rows[0]?.open !== undefined) {
      const fills: Row[] = activeRun.fills || [];
      const markPoints = fills.map((f) => ({
        name: String(f.side),
        coord: [Number(f.fill_bar), Number(f.execution_price ?? f.price)],
        value: `${f.side} ${f.quantity}`,
        itemStyle: { color: f.side === "BUY" ? "#34d399" : "#f87171" },
      }));
      return {
        tooltip: { trigger: "axis", axisPointer: { type: "cross" } },
        grid: { left: 68, right: 20, top: 24, bottom: 56 },
        xAxis: { type: "category", data: dates, axisLabel: { formatter: (s: string) => s.slice(0, 10) } },
        yAxis: { type: "value", scale: true, splitLine: { lineStyle: { color: "#1e293b" } } },
        dataZoom: [{ type: "inside" }, { type: "slider", height: 15, bottom: 6 }],
        series: [
          {
            type: "candlestick",
            name: "OHLC",
            data: rows.map((r) => [r.open, r.close, r.low, r.high]),
            itemStyle: { color: "#10b981", color0: "#ef4444", borderColor: "#10b981", borderColor0: "#ef4444" },
            markPoint: { data: markPoints, symbolSize: 36 },
          },
        ],
      };
    }

    const eqVals = rows.map((r) => {
      const val = Number(r.equity);
      return eqLogScale ? Math.log(Math.max(val, 1)) : val;
    });
    const ddVals = rows.map((r) => Number(r.drawdown ?? 0) * 100);
    return {
      tooltip: { trigger: "axis", axisPointer: { type: "cross" } },
      grid: { left: 74, right: 20, top: 24, bottom: 56 },
      xAxis: { type: "category", data: dates, axisLabel: { formatter: (s: string) => s.slice(0, 10) } },
      yAxis: {
        type: "value",
        scale: true,
        axisLabel: {
          formatter: (v: number) =>
            chartView === "Drawdown" ? `${v.toFixed(1)}%` : eqLogScale ? v.toFixed(2) : fmtNum(v, 0),
        },
        splitLine: { lineStyle: { color: "#1e293b" } },
      },
      dataZoom: [{ type: "inside" }, { type: "slider", height: 15, bottom: 6 }],
      series: [
        {
          type: "line",
          name: chartView === "Drawdown" ? "Drawdown %" : eqLogScale ? "Log Equity" : "Equity",
          data: chartView === "Drawdown" ? ddVals : eqVals,
          showSymbol: false,
          lineStyle: { color: chartView === "Drawdown" ? "#f87171" : "#34d399", width: 2 },
          areaStyle: chartView === "Drawdown" ? { color: "rgba(248,113,113,0.18)" } : { color: "rgba(52,211,153,0.10)" },
        },
      ],
    };
  }, [activeRun, chartView, eqLogScale]);

  async function assembleScopeAction(overrideScope?: string) {
    const sc = overrideScope || scopeType;
    if (sc === "ALL_DATASET") return;
    setBusy(true);
    setErrorMsg("");
    try {
      const syms =
        sc === "SINGLE"
          ? [selectedSymbol || "INFY"]
          : sc === "CUSTOM_BASKET" || sc === "BUSINESS_GROUP"
            ? customBasketText.split(/[,\s]+/).map((s) => s.trim().toUpperCase()).filter(Boolean)
            : sc === "INDEX" && selectedSymbol
              ? [selectedSymbol]
              : undefined;
      const body = {
        scope_type: sc,
        timeframe: scopeTimeframe,
        start_date: scopeStart,
        end_date: scopeEnd,
        symbols: syms,
        sectors: sc === "SECTOR" ? [scopeSector] : undefined,
        industries: sc === "INDUSTRY" && scopeIndustry ? [scopeIndustry] : undefined,
        universe_policy: universePolicy,
        allow_pre_entry_warmup: allowPreEntryWarmup,
        warmup_bars: activeStratMeta?.required_history_bars || 0,
      };
      const res = await api<any>("market/assemble", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      setAssemblyInfo(res);
      const dsList = await api<Dataset[]>(`datasets?include_synthetic=${includeSynthList}`);
      setDatasets(Array.isArray(dsList) ? dsList : []);
      if (res?.dataset) {
        selectDataset(res.dataset);
      }
    } catch (e) {
      const msg = String(e);
      setBlockedRunReason(msg);
      setErrorMsg(msg);
    } finally {
      setBusy(false);
    }
  }

  function exportSelfContainedRunHtml() {
    if (!activeRun) return;
    const prov = activeRun.provenance || {};
    const html = `<!DOCTYPE html><html><head><meta charset="utf-8"><title>QuantDesk Report ${activeRun.id}</title>
<style>body{font-family:monospace;background:#0a0f14;color:#e2e8f0;padding:24px;}table{border-collapse:collapse;width:100%;}th,td{border:1px solid #334155;padding:6px;}</style></head>
<body><h1>QuantDesk Simulation Report (${activeRun.config?.strategy}) - RESEARCH / PAPER ONLY</h1>
<p>Run ID: ${activeRun.id} | Dataset: ${activeRun.config?.dataset} | Synthetic: ${activeRun.synthetic}</p>
<p>Membership Policy: ${prov.membership_policy || "direct"} | Membership Rev: ${prov.membership_revision || "n/a"} | Exploratory: ${String(!!prov.exploratory_only)}</p>
<p>Data Revision: ${prov.data_revision || activeRun.config?.data_revision || "n/a"} | Cash Unit: ${prov.cash_unit || "INR crore"} | OI Unit: ${prov.derivatives_oi_unit || "contracts"} | Cost Mode: ${prov.cost_mode || "ILLUSTRATIVE"}</p>
<p>Superseded: ${String(!!(activeRun.superseded || prov.superseded))} ${activeRun.superseded_reason ? `(${activeRun.superseded_reason})` : ""}</p>
<p>Provenance Badges: ${(prov.badges || []).join(", ")}</p>
<pre>${JSON.stringify(activeRun.metrics, null, 2)}</pre>
<h2>Fills (${(activeRun.fills || []).length})</h2>
<pre>${JSON.stringify((activeRun.fills || []).slice(0, 100), null, 2)}</pre></body></html>`;
    downloadText(`quantdesk_report_${activeRun.id.slice(0, 8)}.html`, html, "text/html");
  }

  // Drag splitters
  function startDrag(which: "left" | "right" | "bottom", startClient: number, startSize: number) {
    const onMove = (ev: MouseEvent) => {
      if (which === "left") setLeftW(Math.max(200, Math.min(460, startSize + (ev.clientX - startClient))));
      if (which === "right") setRightW(Math.max(210, Math.min(450, startSize - (ev.clientX - startClient))));
      if (which === "bottom") setBottomH(Math.max(120, Math.min(450, startSize - (ev.clientY - startClient))));
    };
    const onUp = () => {
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
    };
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
  }

  const filteredSymbols = useMemo(
    () => (activeDs?.symbols || []).filter((s) => !symSearch || s.toLowerCase().includes(symSearch.toLowerCase())),
    [activeDs, symSearch],
  );
  const matchingHints = useMemo(
    () => COMMAND_HINTS.filter((c) => !cmdText || c.toLowerCase().includes(cmdText.toLowerCase())),
    [cmdText],
  );
  const indexScopeSelected = ["NIFTY_50", "NIFTY_100", "NIFTY_200", "NIFTY_500"].includes(scopeType);
  const showSidebars = activeTab !== "discovery" && !maximizeCenter && (activeTab !== "research" || researchShowSidebars);
  const showBottomConsole = activeTab !== "discovery" && (activeTab !== "research" || researchShowBlotter);

  return (
    <div className="terminal-root">
      {/* Top Bloomberg Header & Command Bar */}
      <header className="term-header">
        <div className="row-gap">
          <span className="brand">QUANTDESK // INDIA</span>
          <small>v2.0 RESEARCH WORKSTATION</small>
        </div>
        <div className="cmd-wrap">
          <input
            ref={cmdRef}
            className="cmd-input"
            aria-label="Command bar"
            placeholder="CMD (Ctrl+K): BT S03 · IC S19 · OPT cost_aware · WF S13 · CMP · RISK · DOSSIER S03 · MEMO"
            value={cmdText}
            onFocus={() => setShowSuggest(true)}
            onBlur={() => setTimeout(() => setShowSuggest(false), 180)}
            onChange={(e) => {
              setCmdText(e.target.value);
              setShowSuggest(true);
            }}
            onKeyDown={(e) => {
              if (e.key === "Enter") executeCommand(cmdText);
              else if (e.key === "ArrowUp" && cmdHistory.length) {
                const nxt = Math.min(cmdHistory.length - 1, cmdHistIdx + 1);
                setCmdHistIdx(nxt);
                setCmdText(cmdHistory[nxt]);
              } else if (e.key === "ArrowDown") {
                const nxt = cmdHistIdx - 1;
                setCmdHistIdx(nxt);
                setCmdText(nxt >= 0 ? cmdHistory[nxt] : "");
              }
            }}
          />
          <button type="button" className="btn-primary" onClick={() => executeCommand(cmdText)}>
            GO
          </button>
          {showSuggest && matchingHints.length > 0 && (
            <div className="cmd-suggest">
              {matchingHints.map((hint) => (
                <button
                  key={hint}
                  type="button"
                  onMouseDown={() => {
                    setCmdText(hint);
                    executeCommand(hint);
                  }}
                >
                  {hint}
                </button>
              ))}
            </div>
          )}
        </div>
        <div className="row-gap">
          <button
            type="button"
            aria-pressed={lakhCrore}
            onClick={() => setLakhCrore((v) => !v)}
            title="Toggle Indian Lakh/Crore vs standard en-IN formatting"
          >
            {lakhCrore ? "₹ L/Cr ON" : "₹ L/Cr OFF"}
          </button>
          <button type="button" onClick={() => setMaximizeCenter((m) => !m)}>
            {maximizeCenter ? "Restore Panes" : "Pop-Out Center"}
          </button>
        </div>
      </header>

      {/* Persistent Provenance & Compliance Badges Bar */}
      <div className="badge-bar" data-testid="provenance-badges">
        <span className="badge badge-cyan">PAPER ONLY · NO LIVE ORDERS</span>
        {activeDs && (
          <span className={`badge ${activeDs.synthetic ? "badge-amber" : "badge-green"}`}>
            {activeDs.synthetic ? "SYNTHETIC FIXTURE" : "HISTORICAL RESEARCH"}
          </span>
        )}
        <span className={`badge ${costMode === "VERIFIED_HISTORICAL" ? "badge-green" : "badge-amber"}`}>
          {costMode === "ILLUSTRATIVE" ? "ILLUSTRATIVE COSTS" : `COST MODE: ${costMode}`}
        </span>
        <span className={`badge ${activeDs?.quality?.calendar_verified_for_acceptance ? "badge-green" : "badge-red"}`}>
          {activeDs?.quality?.calendar_verified_for_acceptance
            ? "CALENDAR: VERIFIED"
            : `UNVERIFIED CALENDAR (${activeDs?.quality?.calendar_state || "UNKNOWN"})`}
        </span>
        {activeDs?.quality?.membership_policy && (
          <span className={`badge ${activeDs.quality.pit_verified && !activeDs.quality.exploratory_only ? "badge-green" : "badge-amber"}`}>
            {activeDs.quality.membership_policy}
          </span>
        )}
        {(indexScopeSelected || activeDs?.quality?.survivorship_warning) && (
          <span className="badge badge-red">SURVIVORSHIP RISK</span>
        )}
        {(activeRun?.superseded || activeRun?.provenance?.superseded) && (
          <span className="badge badge-red">SUPERSEDED RUN</span>
        )}
        {activeStratMeta && !activeStratMeta.available && (
          <span className="badge badge-red">{activeStratMeta.data_status}</span>
        )}
        {dataRevision && <span className="badge" data-testid="data-revision-badge">REV: {dataRevision.slice(0, 12)}</span>}
        <span className={`badge ${holdoutBadge.includes("LOCKED") ? "badge-green" : "badge-red"}`}>
          {holdoutBadge}
        </span>
        <span className="badge">GLOBAL TRIALS: {trialLog.total_attempts} (EFF: {trialLog.effective_distinct_configs})</span>
      </div>

      {/* Function Keys Navigation Bar */}
      <div className="fkey-strip" role="tablist">
        {TABS.map((t) => (
          <button
            key={t.id}
            role="tab"
            type="button"
            aria-selected={activeTab === t.id}
            aria-pressed={activeTab === t.id}
            onClick={() => {
              setErrorMsg("");
              if (t.id === "research") {
                setResearchShowSidebars(false);
                setResearchShowBlotter(false);
              }
              setActiveTab(t.id);
            }}
          >
            {t.label}
          </button>
        ))}
      </div>

      {errorMsg && (
        <div className="err-banner" role="alert">
          <span>ERROR: {errorMsg}</span>
          <button type="button" className="btn-xs" onClick={() => setErrorMsg("")}>
            Dismiss
          </button>
        </div>
      )}

      {/* Main Dockable / Resizable 3-Pane + Bottom Console Terminal Grid */}
      <div className="workspace-grid">
        {showSidebars && (
          <>
            <aside className="pane-left" style={{ width: leftW }}>
              <h2>1. Dataset & Feeds</h2>
              <label>
                Active dataset ({datasets.length})
                <select
                  value={datasetId}
                  onChange={(e) => {
                    if(e.target.value==="archive-2004"){browseArchive();return}
                    const found = datasets.find((d) => d.id === e.target.value);
                    if (found) selectDataset(found);
                  }}
                >
                  <optgroup label="Historical archive · browse only">
                    <option value="archive-2004">2004–2013 · NSE equities + Nifty index ↗</option>
                  </optgroup>
                  {!datasets.length && <option value="">No dataset loaded</option>}
                  {datasets.map((d) => (
                    <option key={d.id} value={d.id}>
                      {d.synthetic ? "[SYN] " : "[REAL] "}
                      {d.name} ({d.symbols.length} syms)
                    </option>
                  ))}
                </select>
              </label>
              <button className="qd-archive-link" onClick={browseArchive}>Browse NSE archive · 2004–2013 ↗</button>
              <label className="inline-check">
                <input type="checkbox" checked={includeSynthList} onChange={(e) => setIncludeSynthList(e.target.checked)} />
                Show SYNTHETIC fixtures
              </label>
              <div className="panel-card" style={{ marginTop: 6 }}>
                <h3>Synthetic Lab Generator</h3>
                <div className="grid-2">
                  <select value={synMode} onChange={(e) => setSynMode(e.target.value)}>
                    <option value="planted_trend">planted_trend</option>
                    <option value="null_random_walk">null_random_walk</option>
                    <option value="regime_shift">regime_shift</option>
                    <option value="lead_lag">lead_lag</option>
                    <option value="coint_pairs">coint_pairs</option>
                  </select>
                  <input type="number" value={synSeed} onChange={(e) => setSynSeed(+e.target.value)} />
                </div>
                <button type="button" style={{ width: "100%", marginTop: 6 }} disabled={busy} onClick={generateSyntheticDemo}>
                  Generate Synthetic Sample
                </button>
              </div>
              <CsvImporter done={(d) => { refreshInitial(); selectDataset(d); }} fail={setErrorMsg} />
              <UpstoxFeed done={(d) => { refreshInitial(); selectDataset(d); }} />

              <h2 style={{ marginTop: 12 }}>2. Research Scope & Universe</h2>
              <label>
                Scope
                <select value={scopeType} onChange={(e) => setScopeType(e.target.value)}>
                  <option value="ALL_DATASET">Entire Loaded Dataset</option>
                  <option value="SINGLE">Individual Stock</option>
                  <option value="CUSTOM_BASKET">Custom Basket / Multi-Stock</option>
                  <option value="SECTOR">Sector</option>
                  <option value="INDUSTRY">Industry</option>
                  <option value="BUSINESS_GROUP">Business Group</option>
                  <option value="NIFTY_50">Nifty 50 (Backfill PIT Warn)</option>
                  <option value="NIFTY_100">Nifty 100 (Backfill PIT Warn)</option>
                  <option value="NIFTY_200">Nifty 200 (Backfill PIT Warn)</option>
                  <option value="NIFTY_500">Nifty 500 (Backfill PIT Warn)</option>
                  <option value="INDEX">Index</option>
                  <option value="COMMODITY">Commodity</option>
                  <option value="CURRENCY">Currency</option>
                  <option value="CROSS_ASSET">Cross-Asset Panel</option>
                </select>
              </label>
              {scopeType !== "ALL_DATASET" && (
                <div className="panel-card" style={{ padding: 6, marginTop: 4 }}>
                  {scopeType === "SECTOR" && (
                    <label>
                      Sector
                      <select value={scopeSector} onChange={(e) => setScopeSector(e.target.value)}>
                        {(marketSectors.length ? marketSectors : taxonomy.map((t) => t.sector)).map((s) => (
                          <option key={s} value={s}>{s}</option>
                        ))}
                      </select>
                    </label>
                  )}
                  {scopeType === "INDUSTRY" && (
                    <label>
                      Industry
                      <select value={scopeIndustry} onChange={(e) => setScopeIndustry(e.target.value)}>
                        {marketIndustries.map((ind) => (
                          <option key={ind} value={ind}>{ind}</option>
                        ))}
                      </select>
                    </label>
                  )}
                  {(scopeType === "CUSTOM_BASKET" || scopeType === "BUSINESS_GROUP" || scopeType === "SINGLE") && (
                    <label>
                      {scopeType === "SINGLE" ? "Stock Symbol" : "Symbols (comma-separated)"}
                      <input
                        value={scopeType === "SINGLE" ? (selectedSymbol || "INFY") : customBasketText}
                        onChange={(e) =>
                          scopeType === "SINGLE"
                            ? setSelectedSymbol(e.target.value.toUpperCase())
                            : setCustomBasketText(e.target.value.toUpperCase())
                        }
                      />
                    </label>
                  )}
                  <div className="grid-2">
                    <label>
                      Timeframe
                      <select value={scopeTimeframe} onChange={(e) => setScopeTimeframe(e.target.value)}>
                        <option value="1d">1d</option>
                        <option value="1h">1h</option>
                        <option value="15m">15m</option>
                        <option value="5m">5m</option>
                        <option value="1wk">1wk</option>
                      </select>
                    </label>
                    <label>
                      From
                      <input type="date" value={scopeStart} onChange={(e) => setScopeStart(e.target.value)} />
                    </label>
                  </div>
                  {indexScopeSelected && (
                    <div className="stack-xs" style={{ marginTop: 4 }}>
                      <label>
                        Membership Policy
                        <select value={universePolicy} onChange={(e) => setUniversePolicy(e.target.value as any)}>
                          <option value="AUTO">AUTO (Historical PIT or Exploratory)</option>
                          <option value="HISTORICAL_PIT">HISTORICAL_PIT (Strict Verified Only)</option>
                          <option value="CURRENT_BASKET_EXPLORATORY">CURRENT_BASKET_EXPLORATORY</option>
                        </select>
                      </label>
                      <label className="inline-check">
                        <input
                          type="checkbox"
                          checked={allowPreEntryWarmup}
                          onChange={(e) => setAllowPreEntryWarmup(e.target.checked)}
                        />
                        Allow pre-entry indicator warm-up
                      </label>
                    </div>
                  )}
                  <button
                    type="button"
                    className="btn-primary"
                    style={{ width: "100%", marginTop: 4 }}
                    disabled={busy}
                    onClick={() => assembleScopeAction()}
                  >
                    {busy ? "Assembling..." : "Assemble Scope from Market Store"}
                  </button>
                  {assemblyInfo && (
                    <small style={{ display: "block", marginTop: 4, color: "#94a3b8" }}>
                      Selected: {assemblyInfo.selected_instrument_count} · Eligible: {assemblyInfo.eligible_instrument_count} · Excluded: {(assemblyInfo.excluded_instruments || []).length} · Common Dates: {assemblyInfo.common_date_count} · {assemblyInfo.estimated_rows} bars ({assemblyInfo.estimated_memory_mb} MB)
                    </small>
                  )}
                </div>
              )}
              {indexScopeSelected && (
                <div className="warn-banner">Historical constituent membership intervals required for unbiased index backtesting (SURVIVORSHIP RISK).</div>
              )}
              <label>
                Search Instruments / Symbols
                <input value={symSearch} onChange={(e) => setSymSearch(e.target.value)} placeholder="Filter symbol..." />
              </label>
              <label>
                Symbol / Basket
                <select value={selectedSymbol} onChange={(e) => setSelectedSymbol(e.target.value)}>
                  <option value="">All symbols ({filteredSymbols.length})</option>
                  {filteredSymbols.map((s) => <option key={s} value={s}>{s}</option>)}
                </select>
              </label>
              <details>
                <summary>19-Sector Indian Taxonomy ({taxonomy.length})</summary>
                <div className="tree-list">
                  {taxonomy.map((t) => (
                    <div key={t.sector} style={{ fontSize: 11, padding: "2px 0", borderBottom: "1px solid #161f2b" }}>
                      <strong style={{ color: "#fbbf24" }}>{t.sector}</strong>:{" "}
                      {(t.industries || []).join(", ")}
                    </div>
                  ))}
                </div>
              </details>

              <h2 style={{ marginTop: 12 }}>3. Active F1 Strategy vs F6 Compare</h2>
              <small style={{ display: "block", color: "#94a3b8", marginBottom: 4 }}>
                Authoritative F1 Strategy: <strong style={{ color: "#fbbf24" }}>{primaryStrategy}</strong> (click name). Checkboxes select F6 Batch Compare only.
              </small>
              <div className="tree-list" style={{ maxHeight: 260 }}>
                {baselines.map((b) => (
                  <div key={b} className="strategy-item">
                    <label className="inline-check">
                      <input
                        type="checkbox"
                        checked={selectedStrategies.includes(b)}
                        onChange={(e) =>
                          setSelectedStrategies((p) => (e.target.checked ? [...p, b] : p.filter((x) => x !== b)))
                        }
                      />
                      <span
                        className="clickable-row"
                        style={{ color: primaryStrategy === b ? "#fbbf24" : "#e2e8f0" }}
                        onClick={() => setPrimaryStrategy(b)}
                      >
                        {b}
                      </span>
                    </label>
                    <span className="ok-txt">READY</span>
                  </div>
                ))}
                {strategies.map((s) => (
                  <div key={s.strategy_id} className="strategy-item" title={s.status_reason || s.hypothesis}>
                    <label className="inline-check">
                      <input
                        type="checkbox"
                        disabled={!s.available}
                        checked={selectedStrategies.includes(s.strategy_id)}
                        onChange={(e) =>
                          setSelectedStrategies((p) =>
                            e.target.checked ? [...p, s.strategy_id] : p.filter((x) => x !== s.strategy_id),
                          )
                        }
                      />
                      <span
                        className="clickable-row"
                        style={{ color: primaryStrategy === s.strategy_id ? "#fbbf24" : "#e2e8f0" }}
                        onClick={() => setPrimaryStrategy(s.strategy_id)}
                      >
                        {s.strategy_id} {s.name}
                      </span>
                    </label>
                    <span className={s.available ? "ok-txt" : "bad-txt"} style={{ fontSize: 10 }}>
                      {s.available ? s.output_type.toUpperCase() : (s.readiness_state === "INSUFFICIENT_HISTORY" ? `SHORT HIST ${s.observed_max_bars??0}/${s.required_history_bars??"?"}` : s.readiness_state === "INSUFFICIENT_INSTRUMENTS" ? "NEED BASKET" : "NEEDS DATA")}
                    </span>
                  </div>
                ))}
              </div>
              <button type="button" style={{ width: "100%", marginTop: 6 }} disabled={busy || !selectedStrategies.length} onClick={runMultiStrategyBatch}>
                Run Selected ({selectedStrategies.length}) & Compare
              </button>
            </aside>
            <div className="splitter-v" onMouseDown={(e) => startDrag("left", e.clientX, leftW)} />
          </>
        )}

        {/* Center Main Workspace + Bottom Virtualized Console */}
        <section className="pane-center-col" style={{ margin: 0, padding: 0, border: "none", background: "transparent" }}>
          <div className="center-scroll">
            {activeTab === "backtest" && (
              <div className="stack-md">
                {activeStratMeta ? (
                  <div className="panel-card" data-testid="f1-strategy-readiness-card">
                    <div className="row-between">
                      <strong>ACTIVE F1 STRATEGY: {activeStratMeta.strategy_id} — {activeStratMeta.name} (v{activeStratMeta.version})</strong>
                      <div className="row-gap">
                        <span className={activeStratMeta.available ? "ok-txt" : "bad-txt"} data-testid="f1-readiness-state">
                          {activeStratMeta.readiness_state || activeStratMeta.data_status}
                        </span>
                        {!activeStratMeta.available && selectedSymbol && activeDs && activeDs.symbols.length >= (activeStratMeta.minimum_symbols || 4) && (
                          <button type="button" className="btn-xs btn-primary" onClick={() => setSelectedSymbol("")}>
                            Use All {activeDs.symbols.length} Symbols in Active Dataset
                          </button>
                        )}
                        {!activeStratMeta.available && (
                          <button type="button" className="btn-xs" onClick={() => { setScopeType("NIFTY_200"); assembleScopeAction("NIFTY_200"); }}>
                            Assemble NIFTY_200 (1d)
                          </button>
                        )}
                      </div>
                    </div>
                    <small className="mono" style={{ display: "block", marginTop: 4, color: "#cbd5e1" }} data-testid="f1-counts-provenance">
                      Dataset: {activeDs?.name || "none"} · Scope Policy: {activeDs?.quality?.membership_policy || "direct"} · Selected: {activeStratMeta.observed_instruments ?? 0} syms · Min Required: {activeStratMeta.minimum_symbols ?? 1} · Usable After Filter: {activeStratMeta.usable_instruments ?? 0} · Expected: {activeStratMeta.required_datasets.join(", ")} · Data Rev: {dataRevision || "n/a"}
                    </small>
                    <small style={{ display: "block", marginTop: 3 }} data-testid="f1-blocker-reason">
                      {activeStratMeta.available ? "Status: " : "Blocker: "}{activeStratMeta.status_reason || activeStratMeta.data_status} | Hypothesis: {activeStratMeta.hypothesis}
                    </small>
                  </div>
                ) : (
                  <div className="panel-card">
                    <div className="row-between">
                      <strong>ACTIVE F1 STRATEGY: {primaryStrategy}</strong>
                      <span className="ok-txt">READY ({selectedSymbol ? `1 sym: ${selectedSymbol}` : activeDs ? `${activeDs.symbols.length} syms` : "pending dataset"} · Rev {dataRevision || "n/a"})</span>
                    </div>
                  </div>
                )}

                {blockedRunReason && (
                  <div className="err-banner" data-testid="blocked-run-banner" role="alert">
                    <strong>BACKTEST BLOCKED ({primaryStrategy}):</strong> {blockedRunReason} — Blocked runs never produce synthetic zero-return equity results.
                  </div>
                )}

                {isResultStale && activeRun && (
                  <div className="warn-banner" data-testid="stale-run-banner">
                    <div className="row-between">
                      <span>
                        <strong>STALE / PREVIOUS RUN RESULT:</strong> {activeRun.config?.strategy} (Run {activeRun.id?.slice(0, 8)} · {activeRun.config?.symbol ?? "Basket"} · Return {fmtNum((activeRun.metrics?.total_return ?? 0) * 100)}%) — belongs to that earlier run, NOT current selection (<strong>{primaryStrategy}</strong> / {selectedSymbol || activeDs?.name || "dataset"}).
                      </span>
                      <div className="row-gap">
                        <button type="button" className="btn-xs" onClick={() => { clearActiveRun(); setBlockedRunReason(""); }}>Clear Stale Result</button>
                        <button type="button" className="btn-xs btn-primary" disabled={!datasetId || busy} onClick={() => executeBacktest()}>
                          Run {primaryStrategy}
                        </button>
                      </div>
                    </div>
                  </div>
                )}

                {!activeRun ? (
                  <div className="panel-card">
                    <h1>Backtest Workspace · {primaryStrategy}</h1>
                    <p className="empty-state">
                      Selected: <strong>{primaryStrategy}</strong> on <strong>{activeDs?.name || "no dataset selected"}</strong>. Click Run Backtest (or press Ctrl+K and type <code>BT S03</code>).
                    </p>
                  </div>
                ) : (
                  <>
                    <div className="panel-card">
                      <div className="row-between">
                        <div>
                          <h2>
                            {isResultStale ? "PREVIOUS RUN · " : "DISPLAYED RESULT · "}
                            {activeRun.config.symbol ?? `Basket (${activeRun.members?.length || 0} instruments)`} / {activeRun.config.strategy}
                            {(activeRun.superseded || activeRun.provenance?.superseded) && (
                              <span className="badge badge-red" style={{ marginLeft: 8 }}>SUPERSEDED</span>
                            )}
                          </h2>
                          <small className="mono">
                            Run {activeRun.id.slice(0, 12)} · Dataset {String(activeRun.config.dataset || "").slice(0, 10)} · Rev {activeRun.provenance?.data_revision || activeRun.config?.data_revision || "n/a"} · Membership {activeRun.provenance?.membership_policy || "direct"} · Cash {activeRun.provenance?.cash_unit || "INR crore"} / OI {activeRun.provenance?.derivatives_oi_unit || "contracts"} · Mode: {activeRun.config.mode} · Params: {JSON.stringify(activeRun.config.params || {})}
                          </small>
                          {(activeRun.superseded_reason || activeRun.provenance?.superseded_reason) && (
                            <small className="bad-txt" style={{ display: "block" }}>
                              Superseded Reason: {activeRun.superseded_reason || activeRun.provenance?.superseded_reason}
                            </small>
                          )}
                        </div>
                        <div className="row-gap">
                          <a className="btn-link" href={`/api/runs/${activeRun.id}`} download={`quantdesk_run_${activeRun.id.slice(0, 8)}.json`}>
                            Export JSON ↓
                          </a>
                          <button type="button" className="btn-link" onClick={exportSelfContainedRunHtml}>
                            Export HTML Report ↓
                          </button>
                        </div>
                      </div>
                      <div className="kpi-strip" style={{ marginTop: 8 }}>
                        <div className="kpi-box"><small>TOTAL RETURN</small><b>{fmtNum((activeRun.metrics.total_return ?? 0) * 100)}%</b></div>
                        <div className="kpi-box"><small>GROSS P&amp;L</small><b>{fmtInr(activeRun.metrics.gross_pnl, lakhCrore)}</b></div>
                        <div className="kpi-box"><small>NET P&amp;L</small><b>{fmtInr(activeRun.metrics.net_pnl ?? activeRun.metrics.gross_pnl, lakhCrore)}</b></div>
                        <div className="kpi-box"><small>TOTAL COSTS</small><b>{fmtInr(activeRun.metrics.total_cost ?? 0, lakhCrore)}</b></div>
                        <div className="kpi-box"><small>MAX DRAWDOWN</small><b className="bad-txt">{fmtNum((activeRun.metrics.max_drawdown ?? 0) * 100)}%</b></div>
                        <div className="kpi-box"><small>EXPOSURE</small><b>{fmtNum((activeRun.metrics.exposure ?? 0) * 100)}%</b></div>
                        {activeRun.analytics?.summary && (
                          <>
                            <div className="kpi-box"><small>SHARPE / SORTINO</small><b>{fmtNum(activeRun.analytics.summary.sharpe)} / {fmtNum(activeRun.analytics.summary.sortino)}</b></div>
                            <div className="kpi-box"><small>WIN RATE / PF</small><b>{fmtNum((activeRun.analytics.summary.win_rate ?? 0) * 100)}% / {fmtNum(activeRun.analytics.summary.profit_factor)}</b></div>
                          </>
                        )}
                      </div>
                    </div>

                    <div className="panel-card">
                      <div className="row-between" style={{ marginBottom: 6 }}>
                        <div className="row-gap">
                          {(activeRun.members ? ["Equity", "Drawdown"] : ["Equity", "Drawdown", "Price"]).map((v) => (
                            <button
                              key={v}
                              type="button"
                              aria-pressed={chartView === v}
                              onClick={() => setChartView(v as any)}
                            >
                              {v}
                            </button>
                          ))}
                        </div>
                        {chartView === "Equity" && (
                          <label className="inline-check">
                            <input type="checkbox" checked={eqLogScale} onChange={(e) => setEqLogScale(e.target.checked)} />
                            Log Equity Scale
                          </label>
                        )}
                      </div>
                      <EChartBox
                        title={`${activeRun.config.strategy} · ${chartView}`}
                        option={mainChartOption}
                        height={310}
                        focusIndex={focusBar}
                      />
                    </div>

                    {activeRun.members && (
                      <div className="panel-card">
                        <VirtualGrid
                          title="Basket Constituents Breakdown (Click row to drill into stock OHLC & trade markers)"
                          height={180}
                          rows={activeRun.members}
                          onSelectRow={async (m: any) => {
                            try {
                              const detail = await api(`runs/${m.id}`);
                              setActiveRun(detail);
                              setFocusBar(null);
                              setChartView("Price");
                            } catch (e) {
                              setErrorMsg(String(e));
                            }
                          }}
                        />
                      </div>
                    )}
                  </>
                )}
              </div>
            )}

            {activeTab === "signals" && (
              <SignalLabPanel
                datasetId={datasetId}
                strategy={primaryStrategy}
                params={(() => { try { return parsedParams(); } catch { return {}; } })()}
                symbol={selectedSymbol || null}
                sigLab={sigLab}
                onRunDiagnostics={(p) => runSignalDiagnostics(p)}
                busy={busy}
                onError={setErrorMsg}
              />
            )}

            {activeTab === "portfolio" && (
              <PortfolioRiskPanel
                datasetId={datasetId}
                strategy={primaryStrategy}
                params={(() => { try { return parsedParams(); } catch { return {}; } })()}
                capital={capital}
                lakhCrore={lakhCrore}
                onError={setErrorMsg}
              />
            )}

            {activeTab === "validation" && (
              <ValidationPanel
                datasetId={datasetId}
                strategy={primaryStrategy}
                params={(() => { try { return parsedParams(); } catch { return {}; } })()}
                capital={capital}
                valRes={valRes}
                setValRes={setValRes}
                onError={setErrorMsg}
              />
            )}

            {activeTab === "risk" && (
              <RiskStressPanel
                datasetId={datasetId}
                symbols={activeDs?.symbols || []}
                capital={capital}
                riskRes={riskRes}
                onRunRisk={runRiskCheck}
                busy={busy}
              />
            )}

            {activeTab === "compare" && (
              <CompareCombinePanel savedRuns={savedRuns} onError={setErrorMsg} />
            )}

            {activeTab === "ic" && (
              <GovernanceICPanel
                datasetId={datasetId}
                strategy={primaryStrategy}
                lastRunId={activeRun?.id || null}
                lastValId={valRes?.report_id || null}
                onError={setErrorMsg}
              />
            )}

            {activeTab === "data" && (
              <DataRegistryPanel activeDataset={activeDs} onError={setErrorMsg} />
            )}

            {(visited.discovery || activeTab==="discovery") && <div hidden={activeTab!=="discovery"} style={{height:"100%"}}>
              <Discovery archiveRequest={archiveRequest} datasets={datasets} selected={datasetId}/>
            </div>}
            {(visited.research || activeTab==="research") && <div hidden={activeTab!=="research"} style={{height:"100%",overflow:"auto"}}>
              <ResearchWorkspace onError={setErrorMsg} />
            </div>}
          </div>

          {showBottomConsole ? (
            <>
              <div className="splitter-h" onMouseDown={(e) => startDrag("bottom", e.clientY, bottomH)} />

              {/* Bottom Console Drawer */}
              <div className="bottom-console" style={{ height: bottomH }}>
            <div className="row-between" style={{ marginBottom: 6 }}>
              <div className="row-gap">
                {[
                  ["blotter", `Trade Blotter (${activeRun?.fills?.length || 0})`],
                  ["jobs", `Run Queue (${activeJobs.length})`],
                  ["risk", `Risk Events (${riskRes?.eval?.gate?.risk_events?.length || 0})`],
                  ["trials", `Global Trial Log (${trialLog.total_attempts})`],
                  ["journal", `Research Journal (${journal.length})`],
                  ["workspaces", `Saved Layouts (${workspaces.length})`],
                ].map(([id, lbl]) => (
                  <button
                    key={id}
                    type="button"
                    aria-pressed={bottomTab === id}
                    onClick={() => setBottomTab(id as any)}
                  >
                    {lbl}
                  </button>
                ))}
              </div>
              {activeRun?.ledger && bottomTab === "blotter" && (
                <small className="mono">Click any fill row to highlight &amp; zoom candlestick bar</small>
              )}
            </div>

            {bottomTab === "blotter" && (
              <VirtualGrid
                title={activeRun?.members ? "Bar Ledger" : "Simulated Fills"}
                height={bottomH - 52}
                emptyText="Execute a backtest to populate simulated fills & bar ledger."
                rows={activeRun ? (activeRun.fills?.length ? activeRun.fills : activeRun.ledger || []) : []}
                onSelectRow={(row) => {
                  const barIdx = Number(row.fill_bar ?? row.bar ?? 0);
                  setFocusBar(barIdx);
                  setActiveTab("backtest");
                  if (!activeRun?.members) setChartView("Price");
                }}
              />
            )}

            {bottomTab === "jobs" && (
              <div className="stack-xs">
                <table>
                  <thead>
                    <tr><th>Job ID</th><th>Kind</th><th>Status</th><th>Progress</th><th>Message</th><th>Action</th></tr>
                  </thead>
                  <tbody>
                    {!activeJobs.length && <tr><td colSpan={6} className="empty-state">No background jobs submitted.</td></tr>}
                    {activeJobs.map((j) => (
                      <tr key={j.job_id}>
                        <td>{j.job_id.slice(0, 10)}</td>
                        <td>{j.kind}</td>
                        <td>{j.status}</td>
                        <td>{Math.round((j.progress || 0) * 100)}%</td>
                        <td>{j.message}</td>
                        <td>
                          {(j.status === "queued" || j.status === "running") && (
                            <button type="button" className="btn-xs" onClick={() => cancelJobAction(j.job_id)}>
                              Cancel Job
                            </button>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}

            {bottomTab === "risk" && (
              <VirtualGrid
                title="Independent Risk Gate Audit Log"
                height={bottomH - 52}
                emptyText="Run Risk & Stress Check (F5) to inspect rule verdicts."
                rows={riskRes?.eval?.gate?.risk_events || []}
              />
            )}

            {bottomTab === "trials" && (
              <VirtualGrid
                title="Global Persistent Trial Registry"
                height={bottomH - 52}
                rows={(trialLog.items || []).map((t: any) => ({
                  attempt_id: t.attempt_id.slice(0, 10),
                  strategy: t.strategy_id,
                  status: t.status,
                  params: JSON.stringify(t.params),
                  created_at: t.created_at,
                }))}
              />
            )}

            {bottomTab === "journal" && (
              <div className="stack-xs">
                <div className="row-gap">
                  <input
                    placeholder="Search journal..."
                    value={journalSearch}
                    onChange={async (e) => {
                      setJournalSearch(e.target.value);
                      setJournal(await api<any[]>(`ic/journal?q=${encodeURIComponent(e.target.value)}`));
                    }}
                  />
                  <input placeholder="Note title" value={newNoteTitle} onChange={(e) => setNewNoteTitle(e.target.value)} />
                  <input placeholder="Research observation / link to run" value={newNoteBody} onChange={(e) => setNewNoteBody(e.target.value)} style={{ flex: 1 }} />
                  <button type="button" onClick={addJournalNote}>Add Note</button>
                </div>
                <VirtualGrid title="Research Journal Entries" height={bottomH - 85} rows={journal} />
              </div>
            )}

            {bottomTab === "workspaces" && (
              <div className="stack-xs">
                <div className="row-gap">
                  <input value={wsName} onChange={(e) => setWsName(e.target.value)} placeholder="Workspace name" />
                  <button type="button" className="btn-primary" onClick={saveWorkspaceAction}>Save Current Layout &amp; Notes</button>
                </div>
                <VirtualGrid
                  title="Saved Workspaces (Click to restore)"
                  height={bottomH - 85}
                  rows={workspaces}
                  onSelectRow={(ws: any) => {
                    const l = ws.layout || {};
                    if (l.leftW) setLeftW(l.leftW);
                    if (l.rightW) setRightW(l.rightW);
                    if (l.bottomH) setBottomH(l.bottomH);
                    if (l.activeTab) setActiveTab(l.activeTab);
                    if (typeof l.lakhCrore === "boolean") setLakhCrore(l.lakhCrore);
                  }}
                />
              </div>
            )}
              </div>
            </>
          ) : (
            <div
              className="badge-bar"
              style={{ borderTop: "1px solid #1e293b", justifyContent: "space-between", padding: "4px 12px" }}
              data-testid="research-collapsed-bars-strip"
            >
              <small style={{ color: "#94a3b8" }}>
                Research focus mode: Strategy sidebar, Execution parameters &amp; Trade blotter collapsed cleanly.
              </small>
              <div className="row-gap">
                <button
                  type="button"
                  className="btn-xs"
                  data-testid="research-toggle-sidebars-btn"
                  onClick={() => setResearchShowSidebars((v) => !v)}
                >
                  {researchShowSidebars ? "Hide Sidebars" : "Show Strategy & Params"}
                </button>
                <button
                  type="button"
                  className="btn-xs"
                  data-testid="research-toggle-blotter-btn"
                  onClick={() => setResearchShowBlotter((v) => !v)}
                >
                  {researchShowBlotter ? "Hide Blotter Drawer" : "Show Blotter Drawer"}
                </button>
              </div>
            </div>
          )}
        </section>

        {showSidebars && (
          <>
            <div className="splitter-v" onMouseDown={(e) => startDrag("right", e.clientX, rightW)} />
            <aside className="pane-right" style={{ width: rightW }}>
              <h2>Parameters &amp; Execution</h2>
              <label>
                Active Strategy
                <select value={primaryStrategy} onChange={(e) => setPrimaryStrategy(e.target.value)}>
                  {baselines.map((b) => <option key={b} value={b}>{b}</option>)}
                  {strategies.map((s) => (
                    <option key={s.strategy_id} value={s.strategy_id}>
                      {s.strategy_id} {s.name}
                    </option>
                  ))}
                </select>
              </label>

              {!primaryStrategy.startsWith("S") ? (
                <div className="grid-2">
                  <label>Fast <input type="number" min={2} max={200} value={fast} onChange={(e) => setFast(+e.target.value)} /></label>
                  <label>Slow <input type="number" min={2} max={400} value={slow} onChange={(e) => setSlow(+e.target.value)} /></label>
                </div>
              ) : (
                <label>
                  Plugin Params (JSON)
                  <textarea rows={3} value={customParamsJson} onChange={(e) => setCustomParamsJson(e.target.value)} />
                </label>
              )}

              <label>
                Capital (INR)
                <input type="number" min={1000} step={10000} value={capital} onChange={(e) => setCapital(+e.target.value)} />
              </label>

              <div className="grid-2">
                <label>
                  Engine Mode
                  <select value={execMode} onChange={(e) => setExecMode(e.target.value as any)}>
                    <option value="vectorised">vectorised</option>
                    <option value="event">event</option>
                  </select>
                </label>
                <label>
                  Position Policy
                  <select value={shortPolicy} onChange={(e) => setShortPolicy(e.target.value as any)}>
                    <option value="LONG_ONLY">LONG_ONLY</option>
                    <option value="INTRADAY">INTRADAY</option>
                    <option value="FUTURES">FUTURES</option>
                  </select>
                </label>
              </div>

              <label>
                India Cost Schedule
                <select value={costModel} onChange={(e) => setCostModel(e.target.value)}>
                  <option value="india_delivery">india_delivery</option>
                  <option value="india_intraday">india_intraday</option>
                  <option value="india_futures">india_futures</option>
                  <option value="india_options">india_options</option>
                  <option value="upstox_delivery">upstox_delivery</option>
                  <option value="zero">zero (gross baseline)</option>
                </select>
              </label>

              <label>
                Cost Basis Mode
                <select value={costMode} onChange={(e) => setCostMode(e.target.value)}>
                  <option value="ILLUSTRATIVE">ILLUSTRATIVE</option>
                  <option value="USER_CONFIGURED">USER_CONFIGURED</option>
                  <option value="VERIFIED_HISTORICAL">VERIFIED_HISTORICAL</option>
                </select>
              </label>

              {costMode==="VERIFIED_HISTORICAL" && costModel==="india_delivery" && <small>Upstox standard delivery requires a dated tariff for every session. Check coverage under F10 before running.</small>}
              <div className="grid-2">
                <label>
                  Slippage Model
                  <select value={slipModel} onChange={(e) => setSlipModel(e.target.value)}>
                    <option value="none">none</option>
                    <option value="fixed_bps">fixed_bps</option>
                    <option value="vol_scaled">vol_scaled</option>
                    <option value="sqrt_impact">sqrt_impact</option>
                  </select>
                </label>
                <label>
                  Slip Bps / Delay
                  <div className="grid-2">
                    <input type="number" min={0} value={slipBps} onChange={(e) => setSlipBps(+e.target.value)} />
                    <input type="number" min={0} max={10} value={delayBars} onChange={(e) => setDelayBars(+e.target.value)} />
                  </div>
                </label>
              </div>

              <label className="inline-check">
                <input type="checkbox" checked={adjusted} disabled={!activeDs?.has_actions} onChange={(e) => setAdjusted(e.target.checked)} />
                Corporate action adjusted
              </label>
              <label className="inline-check">
                <input type="checkbox" checked={respectHoldout} onChange={(e) => setRespectHoldout(e.target.checked)} />
                Exclude locked holdout partition
              </label>

              <div className="stack-xs" style={{ marginTop: 10 }}>
                <button type="button" className="btn-primary" disabled={!datasetId || busy} onClick={() => executeBacktest()}>
                  {busy ? "Executing..." : "Run Backtest (Sync)"}
                </button>
                <button type="button" disabled={!datasetId} onClick={enqueueBackgroundRun}>
                  Queue Background Job (Cancelable)
                </button>
                <button type="button" disabled={!datasetId || busy} onClick={() => runSignalDiagnostics(["winsorise", "z_score"])}>
                  Quick IC Diagnostics
                </button>
              </div>
            </aside>
          </>
        )}
      </div>
    </div>
  );
}

createRoot(document.getElementById("root")!).render(<TerminalApp />);
