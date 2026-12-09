import React, { useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { create } from "zustand";
import * as echarts from "echarts";
import {
  useReactTable,
  getCoreRowModel,
  getSortedRowModel,
  flexRender,
  ColumnDef,
  SortingState,
} from "@tanstack/react-table";
import { useVirtualizer } from "@tanstack/react-virtual";
import "./style.css";

type Dataset = {
  id: string;
  name: string;
  symbols: string[];
  synthetic: boolean;
  rows: number;
  adjustment: string;
  has_actions?: boolean;
  quality: Record<string, string | number>;
};
type Row = Record<string, string | number | null>;
type Run = {
  id: string;
  config: {
    dataset: string;
    symbol: string | null;
    strategy: string;
    params: { fast: number; slow: number };
  };
  synthetic: boolean;
  ledger: Row[];
  fills: Row[];
  actions: Row[];
  metrics: Record<string, number>;
  trial_count?: number;
  members?: {
    symbol: string;
    id: string;
    bars: number;
    fills: number;
    gross_pnl: number;
  }[];
  fill_count?: number;
};
const useDesk = create<{ run: Run | null; setRun: (r: Run) => void }>(
  (set) => ({ run: null, setRun: (run) => set({ run }) }),
);
const fmt = (n: number) =>
  n.toLocaleString("en-IN", { maximumFractionDigits: 2 });
async function api(path: string, options?: RequestInit) {
  const res = await fetch("/api/" + path, options);
  const body = await res.json();
  if (!res.ok)
    throw Error(
      typeof body.detail === "string"
        ? body.detail
        : JSON.stringify(body.detail),
    );
  return body;
}
function Grid({ rows, select }: { rows: Row[]; select: (n: number) => void }) {
  const parent = useRef<HTMLDivElement>(null);
  const [sorting, setSorting] = useState<SortingState>([]);
  const cols = React.useMemo<ColumnDef<Row>[]>(
    () =>
      Object.keys(rows[0] || {}).map((k) => ({
        accessorKey: k,
        header: k,
        cell: (ctx) => {
          const value = ctx.getValue();
          return typeof value === "number" ? fmt(value) : String(value ?? "—");
        },
      })),
    [rows],
  );
  const table = useReactTable({
    data: rows,
    columns: cols,
    getCoreRowModel: getCoreRowModel(),
    getSortedRowModel: getSortedRowModel(),
    state: { sorting },
    onSortingChange: setSorting,
  });
  const ordered = table.getRowModel().rows;
  const virtual = useVirtualizer({
    count: ordered.length,
    getScrollElement: () => parent.current,
    estimateSize: () => 29,
    overscan: 8,
  });
  const items = virtual.getVirtualItems();
  return (
    <div className="gridbox" ref={parent}>
      <table>
        <thead>
          <tr>
            {table.getFlatHeaders().map((h) => (
              <th key={h.id}>
                <button onClick={h.column.getToggleSortingHandler()}>
                  {h.id}{" "}
                  {h.column.getIsSorted() === "desc"
                    ? "↓"
                    : h.column.getIsSorted() === "asc"
                      ? "↑"
                      : ""}
                </button>
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          <tr style={{ height: items[0]?.start ?? 0 }} />
          {items.map((i) => {
            const r = ordered[i.index];
            return (
              <tr
                key={r.id}
                onClick={() =>
                  select(Number(r.original.fill_bar ?? r.original.bar))
                }
              >
                {r.getVisibleCells().map((c) => (
                  <td key={c.id}>
                    {flexRender(c.column.columnDef.cell, c.getContext())}
                  </td>
                ))}
              </tr>
            );
          })}
          <tr
            style={{
              height: virtual.getTotalSize() - (items.at(-1)?.end ?? 0),
            }}
          />
        </tbody>
      </table>
      {!rows.length && <p>No fills for these parameters.</p>}
    </div>
  );
}
function Chart({
  run,
  bar,
  view,
}: {
  run: Run;
  bar: number | null;
  view: string;
}) {
  const div = useRef<HTMLDivElement>(null),
    chart = useRef<echarts.ECharts>();
  useEffect(() => {
    const instance = echarts.init(div.current!, undefined, {
      renderer: "canvas",
    });
    chart.current = instance;
    const rows = run.ledger,
      dates = rows.map((r) => String(r.timestamp));
    const line = (name: string, key: string, color: string) => ({
      type: "line",
      name,
      data: rows.map((r) => r[key]),
      showSymbol: false,
      lineStyle: { color, width: 2 },
      itemStyle: { color },
    });
    const series =
      view === "Price"
        ? [
            {
              type: "candlestick",
              name: "OHLC",
              data: rows.map((r) => [r.open, r.close, r.low, r.high]),
              itemStyle: {
                color: "#55d5ac",
                color0: "#ef8184",
                borderColor: "#55d5ac",
                borderColor0: "#ef8184",
              },
              markPoint: {
                symbolSize: 22,
                data: run.fills.map((f) => ({
                  coord: [String(f.timestamp), f.price],
                  value: f.side === "BUY" ? "B" : "S",
                  itemStyle: {
                    color: f.side === "BUY" ? "#75e6b2" : "#ffa266",
                  },
                })),
              },
            },
            line(
              run.config.strategy === "MA crossover" ? "Fast MA" : "Prior low",
              "fast",
              "#ffc168",
            ),
            line(
              run.config.strategy === "MA crossover" ? "Slow MA" : "Prior high",
              "slow",
              "#80a8f1",
            ),
          ]
        : [
            line(
              view,
              view === "Equity" ? "equity" : "drawdown",
              view === "Equity" ? "#63d4bf" : "#ed956a",
            ),
          ];
    instance.setOption({
      animation: false,
      backgroundColor: "transparent",
      textStyle: { color: "#bac5cb" },
      grid: { left: 78, right: 22, top: 20, bottom: 64 },
      tooltip: { trigger: "axis", axisPointer: { type: "cross" } },
      xAxis: {
        type: "category",
        data: dates,
        axisLabel: { formatter: (s: string) => s.slice(0, 10) },
      },
      yAxis: {
        type: "value",
        scale: true,
        axisLabel: {
          formatter: (n: number) =>
            view === "Drawdown" ? fmt(n * 100) + "%" : fmt(n),
        },
        splitLine: { lineStyle: { color: "#253039" } },
      },
      dataZoom: [{ type: "inside" }, { type: "slider", height: 16, bottom: 8 }],
      series,
    });
    const observer = new ResizeObserver(() => instance.resize());
    observer.observe(div.current!);
    return () => {
      observer.disconnect();
      instance.dispose();
    };
  }, [run, view]);
  useEffect(() => {
    if (bar !== null) {
      const c = chart.current;
      c?.dispatchAction({
        type: "dataZoom",
        startValue: Math.max(0, bar - 12),
        endValue: Math.min(run.ledger.length - 1, bar + 12),
      });
      c?.dispatchAction({ type: "showTip", seriesIndex: 0, dataIndex: bar });
    }
  }, [bar, view, run]);
  return <div className="chart" ref={div} />;
}
const fields = [
  "timestamp",
  "symbol",
  "open",
  "high",
  "low",
  "close",
  "volume",
  "bid",
  "ask",
  "oi",
  "share_multiplier",
  "dividend",
];
function Importer({
  done,
  fail,
}: {
  done: (d: Dataset) => void;
  fail: (s: string) => void;
}) {
  const [file, setFile] = useState<File>(),
    [calendar, setCalendar] = useState<File>(),
    [cols, setCols] = useState<string[]>([]),
    [sample, setSample] = useState<Row[]>([]),
    [map, setMap] = useState<Record<string, string>>({}),
    [adj, setAdj] = useState("unknown"),
    [synthetic, setSynthetic] = useState(false);
  async function choose(f?: File) {
    if (!f) return;
    setCols([]);
    setFile(f);
    const form = new FormData();
    form.append("file", f);
    try {
      const p = await api("preview", { method: "POST", body: form });
      setCols(p.columns);
      setSample(p.sample);
      setMap(
        Object.fromEntries(
          fields.map((k) => [
            k,
            p.columns.find((c: string) => c.toLowerCase() === k) || "",
          ]),
        ),
      );
    } catch (e) {
      fail(String(e));
    }
  }
  async function save() {
    if (!file) return;
    const form = new FormData();
    form.append("file", file);
    form.append(
      "mapping",
      JSON.stringify(
        Object.fromEntries(Object.entries(map).filter(([, v]) => v)),
      ),
    );
    if (calendar) form.append("calendar", calendar);
    form.append("adjustment", adj);
    form.append("synthetic", String(synthetic));
    try {
      done(await api("datasets", { method: "POST", body: form }));
      setCols([]);
    } catch (e) {
      fail(String(e));
    }
  }
  return (
    <details>
      <summary>Import CSV / Parquet</summary>
      <label
        className="drop"
        onDragOver={(e) => e.preventDefault()}
        onDrop={(e) => {
          e.preventDefault();
          choose(e.dataTransfer.files[0]);
        }}
      >
        Drop bars or choose file
        <input
          type="file"
          accept=".csv,.parquet"
          onChange={(e) => choose(e.target.files?.[0])}
        />
      </label>
      {cols.length > 0 && (
        <>
          <pre>{JSON.stringify(sample[0], null, 2)}</pre>
          {fields.map((k) => (
            <label key={k}>
              {k}
              <select
                value={map[k]}
                onChange={(e) => setMap({ ...map, [k]: e.target.value })}
              >
                <option value="">Select column</option>
                {cols.map((c) => (
                  <option key={c}>{c}</option>
                ))}
              </select>
            </label>
          ))}
          <label>
            Adjustment
            <select value={adj} onChange={(e) => setAdj(e.target.value)}>
              {["unknown", "raw", "vendor-adjusted"].map((v) => (
                <option key={v}>{v}</option>
              ))}
            </select>
          </label>
          <label>
            <input
              type="checkbox"
              checked={synthetic}
              onChange={(e) => setSynthetic(e.target.checked)}
            />{" "}
            Synthetic source
          </label>
          <label>
            Trading calendar (optional CSV with date column)
            <input
              type="file"
              accept=".csv"
              onChange={(e) => setCalendar(e.target.files?.[0])}
            />
          </label>
          <button onClick={save}>Import dataset</button>
        </>
      )}
    </details>
  );
}
const metrics = [
  ["total_return", "Gross return", "Final equity / starting capital − 1"],
  [
    "gross_pnl",
    "Gross P&L",
    "Final cash + shares × last close − starting capital",
  ],
  [
    "max_drawdown",
    "Max drawdown",
    "Largest 1 − equity / running peak, including starting capital",
  ],
  ["exposure", "Exposure", "Bars held at close / total bars"],
];
type Choice = { key: string; label: string; industry: string };
function Feed({ done }: { done: (d: Dataset) => void }) {
  const [groups, setGroups] = useState<{
    baskets: string[];
    markets: string[];
  }>({ baskets: [], markets: [] });
  const [group, setGroup] = useState("Nifty 200"),
    [choices, setChoices] = useState<Choice[]>([]),
    [observed, setObserved] = useState("");
  const [industry, setIndustry] = useState(""),
    [key, setKey] = useState(""),
    [search, setSearch] = useState("");
  const [start, setStart] = useState("2025-01-01"),
    [end, setEnd] = useState("2025-01-31");
  const [status, setStatus] = useState(""),
    [loading, setLoading] = useState(false),
    [pending, setPending] = useState(false);
  useEffect(() => {
    api("upstox/groups")
      .then(setGroups)
      .catch((e) => setStatus(String(e)));
  }, []);
  const basket = groups.baskets.includes(group);
  const filtered = choices.filter(
    (c) =>
      (!industry || c.industry === industry) &&
      (!search || c.label.toLowerCase().includes(search.toLowerCase())),
  );
  async function load() {
    setLoading(true);
    setChoices([]);
    setKey("");
    setIndustry("");
    setSearch("");
    setStatus("Loading instruments…");
    try {
      const c = await api("upstox/catalog?group=" + encodeURIComponent(group));
      setChoices(c.items);
      setObserved(c.observed);
      setStatus(c.items.length + " instruments");
    } catch (e) {
      setStatus(String(e));
    } finally {
      setLoading(false);
    }
  }
  async function fetchBars() {
    setPending(true);
    setStatus(
      "Fetching daily candles. Completed instrument responses are cached.",
    );
    try {
      const r = await api("upstox/fetch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ group, industry, key, start, end }),
      });
      done(r.dataset);
      setStatus(
        r.received +
          "/" +
          r.requested +
          " instruments · " +
          r.dataset.rows +
          " bars" +
          (r.missing.length ? " · No candles: " + r.missing.join(", ") : ""),
      );
    } catch (e) {
      setStatus(String(e));
    } finally {
      setPending(false);
    }
  }
  return (
    <details open>
      <summary>Fetch from Upstox</summary>
      <fieldset disabled={loading || pending}>
        <label>
          Market / constituent basket
          <select
            value={group}
            onChange={(e) => {
              setGroup(e.target.value);
              if (groups.markets.includes(e.target.value)) {
                const day = (back: number) =>
                  new Date(Date.now() - back * 86400000)
                    .toISOString()
                    .slice(0, 10);
                setStart(day(31));
                setEnd(day(1));
              }
              setChoices([]);
              setIndustry("");
              setKey("");
              setSearch("");
              setObserved("");
              setStatus("");
            }}
          >
            {[...groups.baskets, ...groups.markets].map((g) => (
              <option key={g}>{g}</option>
            ))}
          </select>
        </label>
        <button onClick={load}>Load instruments</button>
        {choices.length > 0 && (
          <>
            <small>Catalog observed {observed.slice(0, 10)}</small>
            {basket && (
              <label>
                Industry
                <select
                  value={industry}
                  onChange={(e) => {
                    setIndustry(e.target.value);
                    setKey("");
                    setSearch("");
                  }}
                >
                  <option value="">All industries</option>
                  {[...new Set(choices.map((c) => c.industry))]
                    .sort()
                    .map((i) => (
                      <option key={i}>{i}</option>
                    ))}
                </select>
              </label>
            )}
            <label>
              Find instrument
              <input
                value={search}
                onChange={(e) => {
                  setSearch(e.target.value);
                  setKey("");
                }}
                placeholder={basket ? "Symbol" : "Contract / expiry"}
              />
            </label>
            <label>
              Instrument
              <select value={key} onChange={(e) => setKey(e.target.value)}>
                <option value="">
                  {basket && !search
                    ? "Entire selected basket"
                    : "Select instrument"}
                </option>
                {filtered.map((c) => (
                  <option key={c.key} value={c.key}>
                    {basket ? c.label : c.label + " · " + c.key.split("|")[0]}
                  </option>
                ))}
              </select>
            </label>
            <label>
              From
              <input
                type="date"
                value={start}
                onChange={(e) => setStart(e.target.value)}
              />
            </label>
            <label>
              Through
              <input
                type="date"
                value={end}
                onChange={(e) => setEnd(e.target.value)}
              />
            </label>
            <button
              disabled={
                !start || !end || start > end || (!key && (!basket || !!search))
              }
              onClick={fetchBars}
            >
              Fetch daily candles
            </button>
          </>
        )}
      </fieldset>
      <p role="status">{status}</p>
    </details>
  );
}
function App() {
  const [ds, setDs] = useState<Dataset[]>([]),
    [id, setId] = useState(""),
    [symbol, setSymbol] = useState(""),
    [algos, setAlgos] = useState([
      "MA crossover",
      "Channel breakout",
      "Channel reversal",
    ]),
    [comparison, setComparison] = useState<Run[]>([]),
    [fast, setFast] = useState(5),
    [slow, setSlow] = useState(20),
    [capital, setCapital] = useState(100000),
    [adjusted, setAdjusted] = useState(false),
    [mode, setMode] = useState("vectorised"),
    [busy, setBusy] = useState(false),
    [err, fail] = useState(""),
    [view, setView] = useState("Equity"),
    [blot, setBlot] = useState(false),
    [bar, setBar] = useState<number | null>(null),
    [sigLab, setSigLab] = useState<Record<string, any> | null>(null);
  const { run, setRun } = useDesk(),
    d = ds.find((x) => x.id === id);
  function pick(x: Dataset) {
    setAdjusted(!!x.has_actions);
    setId(x.id);
    setSymbol("");
    setComparison([]);
    setSigLab(null);
    useDesk.setState({ run: null });
  }
  async function runSignalLab(x: string, s: string) {
    if (!x || !algos.length) return;
    setBusy(true);
    fail("");
    try {
      const res = await api("research/diagnostics", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          dataset: x,
          strategy: algos[0],
          symbol: s || null,
          params: { fast, slow },
          preprocessing: ["winsorise", "z_score"],
        }),
      });
      setSigLab(res.diagnostics);
    } catch (e) {
      fail(String(e));
    } finally {
      setBusy(false);
    }
  }
  async function execute(x: string, s: string) {
    setBusy(true);
    fail("");
    try {
      const completed: Run[] = [];
      for (const strategy of algos) {
        const r = await api("runs", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            dataset: x,
            symbol: s || null,
            params: { fast, slow },
            capital,
            mode,
            adjusted,
            strategy,
          }),
        });
        completed.push(r);
        setComparison([...completed]);
        if (completed.length === 1) {
          setRun(r);
          setView("Equity");
          setBlot(!!r.members);
        }
      }
      setBar(null);
    } catch (e) {
      fail(String(e));
    } finally {
      setBusy(false);
    }
  }
  useEffect(() => {
    api("datasets")
      .then((list: Dataset[]) => {
        setDs(list);
        const initial = list[0];
        if (initial) pick(initial);
      })
      .catch((e) => fail(String(e)));
  }, []);
  return (
    <>
      <header>
        <strong>QuantDesk</strong>
        <span>Research workstation</span>
        <span className="ml-auto">LOCAL / PAPER</span>
      </header>
      <main>
        <aside>
          <h2>Data manager</h2>
          <label>
            Dataset
            <select
              value={id}
              onChange={(e) => pick(ds.find((x) => x.id === e.target.value)!)}
            >
              {ds.map((x) => (
                <option key={x.id} value={x.id}>
                  {x.name}
                </option>
              ))}
            </select>
          </label>
          <Feed
            done={(x) => {
              setDs((old) => [...old.filter((y) => y.id !== x.id), x]);
              pick(x);
              fail("");
            }}
          />
          <Importer
            done={(x) => {
              setDs((old) => [...old.filter((y) => y.id !== x.id), x]);
              pick(x);
              fail("");
            }}
            fail={fail}
          />
          {d && (
            <details>
              <summary>Quality · {fmt(d.rows)} bars</summary>
              <dl>
                {Object.entries({
                  ...d.quality,
                  adjustment: d.adjustment,
                  sha256: d.id,
                }).map(([k, v]) => (
                  <React.Fragment key={k}>
                    <dt>{k}</dt>
                    <dd>{v}</dd>
                  </React.Fragment>
                ))}
              </dl>
            </details>
          )}
          <h2>Backtest selection</h2>
          <form
            onSubmit={(e) => {
              e.preventDefault();
              execute(id, symbol);
            }}
          >
            <label>
              Run scope
              <select
                value={symbol}
                onChange={(e) => setSymbol(e.target.value)}
              >
                <option value="">
                  Entire dataset ({d?.symbols.length ?? 0} symbols)
                </option>
                {d?.symbols.map((s) => <option key={s}>{s}</option>)}
              </select>
            </label>
            <fieldset>
              <legend>Strategies</legend>
              {["MA crossover", "Channel breakout", "Channel reversal"].map(
                (name) => (
                  <label key={name}>
                    <input
                      type="checkbox"
                      checked={algos.includes(name)}
                      onChange={(e) =>
                        setAlgos(
                          e.target.checked
                            ? [...algos, name]
                            : algos.filter((a) => a !== name),
                        )
                      }
                    />
                    {name}
                  </label>
                ),
              )}
            </fieldset>
            {(
              [
                ["Fast bars", fast, setFast],
                ["Slow bars", slow, setSlow],
                ["Capital · INR", capital, setCapital],
              ] as const
            ).map(([label, v, f]) => (
              <label key={label}>
                {label}
                <input
                  required
                  type="number"
                  min="1"
                  value={v}
                  onChange={(e) => f(Number(e.target.value))}
                />
              </label>
            ))}
            <label>
              Signal engine
              <select value={mode} onChange={(e) => setMode(e.target.value)}>
                <option>vectorised</option>
                <option>event</option>
              </select>
            </label>
            {d?.has_actions && (
              <label>
                <input
                  type="checkbox"
                  checked={adjusted}
                  onChange={(e) => setAdjusted(e.target.checked)}
                />{" "}
                Apply split, bonus and dividend data
              </label>
            )}
            <button className="primary" disabled={!id || busy || !algos.length}>
              {busy ? "Running…" : "Run backtest ↵"}
            </button>
            <button
              type="button"
              disabled={!id || busy || !algos.length}
              onClick={() => runSignalLab(id, symbol)}
            >
              Signal Lab (IC)
            </button>
          </form>
        </aside>
        <article>
          {err && <p role="alert">{err}</p>}
          {sigLab && (
            <section>
              <h2>Signal Research Lab ({sigLab.mode})</h2>
              {sigLab.mode === "cross_sectional" && sigLab.horizons?.["5"] ? (
                <p>
                  H5 Mean IC: {sigLab.horizons["5"].mean_ic ?? "N/A"} · ICIR:{" "}
                  {sigLab.horizons["5"].icir ?? "N/A"} · HAC t:{" "}
                  {sigLab.horizons["5"].hac_t_stat ?? "N/A"} · Rec Horizon:{" "}
                  {sigLab.recommended_holding_horizon}d · Coverage:{" "}
                  {fmt((sigLab.coverage?.coverage_ratio ?? 0) * 100)}%
                </p>
              ) : (
                <p>
                  Time-Series Mode · Autocorr:{" "}
                  {sigLab.time_series_autocorrelation ?? "N/A"} · H5 Spread:{" "}
                  {sigLab.horizons?.["5"]?.long_short_spread ?? "N/A"}
                </p>
              )}
            </section>
          )}
          {comparison.length > 0 && (
            <section>
              <h2>Strategy comparison</h2>
              <p>
                Same starting capital per strategy. Basket capital is split
                equally at the start and each stock keeps its own cash.
              </p>
              <table>
                <thead>
                  <tr>
                    {[
                      "Inspect strategy",
                      "Stocks",
                      "Gross return",
                      "Gross P&L",
                      "Max drawdown",
                      "Fills",
                    ].map((h) => (
                      <th key={h}>{h}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {comparison.map((r) => (
                    <tr key={r.id}>
                      <td>
                        <button
                          onClick={() => {
                            setRun(r);
                            setView("Equity");
                            setBar(null);
                            setBlot(!!r.members);
                          }}
                        >
                          {r.config.strategy}
                        </button>
                      </td>
                      <td>{r.members?.length ?? 1}</td>
                      <td>{fmt(100 * r.metrics.total_return)}%</td>
                      <td>₹{fmt(r.metrics.gross_pnl)}</td>
                      <td>{fmt(100 * r.metrics.max_drawdown)}%</td>
                      <td>{r.fill_count ?? r.fills.length}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </section>
          )}
          {!run ? (
            <section>
              <h1>Backtest detail</h1>
              <p>
                Select a dataset and run the selected strategies to inspect the
                equity curve and fill ledger.
              </p>
            </section>
          ) : (
            <>
              <section>
                <small>
                  {run.synthetic ? "SYNTHETIC DEMO" : "IMPORTED DATA"} ·
                  HISTORICAL REPLAY
                </small>
                <h1>
                  {run.config.symbol ??
                    "Basket · " + run.members?.length + " stocks"}{" "}
                  <em>/</em> {run.config.strategy}
                </h1>
                <p>
                  {run.config.params.fast} / {run.config.params.slow} bars ·
                  Next-open fills{" "}
                  {run.trial_count
                    ? "· Trials " + run.trial_count
                    : "· Stock allocation detail"}
                </p>
                <p className="warn">
                  Gross simulation · zero fees and slippage · historical
                  outcomes
                </p>
                <div className="metrics">
                  {metrics.map(([k, n, f]) => (
                    <div title={f} key={k}>
                      <small>{n}</small>
                      <b>
                        {k === "gross_pnl"
                          ? "₹" + fmt(run.metrics[k])
                          : fmt(run.metrics[k] * 100) + "%"}
                      </b>
                    </div>
                  ))}
                </div>
              </section>
              <section>
                <nav>
                  {(run.members
                    ? ["Equity", "Drawdown"]
                    : ["Equity", "Drawdown", "Price"]
                  ).map((s) => (
                    <button
                      aria-pressed={view === s}
                      key={s}
                      onClick={() => setView(s)}
                    >
                      {s}
                    </button>
                  ))}
                </nav>
                <Chart run={run} view={view} bar={bar} />
              </section>
              <section>
                <nav>
                  {!run.members && (
                    <button aria-pressed={!blot} onClick={() => setBlot(false)}>
                      Fills ({run.fills.length})
                    </button>
                  )}
                  <button aria-pressed={blot} onClick={() => setBlot(true)}>
                    Bar ledger ({run.ledger.length})
                  </button>
                  <a href={"/api/runs/" + run.id} download="quantdesk-run.json">
                    Export JSON ↓
                  </a>
                </nav>
                <Grid
                  rows={blot ? run.ledger : run.fills}
                  select={(n) => {
                    setBar(n);
                    setView(run.members ? "Equity" : "Price");
                  }}
                />
              </section>
              {run.members && (
                <section>
                  <h2>Stock contributions</h2>
                  <table>
                    <thead>
                      <tr>
                        <th>Inspect symbol</th>
                        <th>Bars</th>
                        <th>Fills</th>
                        <th>Gross P&L</th>
                      </tr>
                    </thead>
                    <tbody>
                      {run.members.map((m) => (
                        <tr key={m.id}>
                          <td>
                            <button
                              onClick={async () => {
                                try {
                                  const detail = await api("runs/" + m.id);
                                  setRun(detail);
                                  setBar(null);
                                  setView("Price");
                                  setBlot(false);
                                } catch (e) {
                                  fail(String(e));
                                }
                              }}
                            >
                              {m.symbol}
                            </button>
                          </td>
                          <td>{m.bars}</td>
                          <td>{m.fills}</td>
                          <td>₹{fmt(m.gross_pnl)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </section>
              )}
              {run.actions.length > 0 && (
                <section>
                  <h2>Corporate actions</h2>
                  <Grid
                    rows={run.actions}
                    select={(n) => {
                      setBar(n);
                      setView(run.members ? "Equity" : "Price");
                    }}
                  />
                </section>
              )}
              <footer>
                Run {run.id} · Dataset {run.config.dataset}
              </footer>
            </>
          )}
        </article>
      </main>
    </>
  );
}
createRoot(document.getElementById("root")!).render(<App />);
