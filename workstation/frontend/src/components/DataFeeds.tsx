import React, { useEffect, useState } from "react";
import { api, Row } from "../api";

export type Dataset = {
  id: string;
  name: string;
  symbols: string[];
  synthetic: boolean;
  rows: number;
  adjustment: string;
  last?: string;
  frequency?: string;
  has_actions?: boolean;
  quality: Record<string, any>;
};

const MAPPING_FIELDS = [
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
  "available_at",
  "instrument_id",
  "share_multiplier",
  "dividend",
];

export function CsvImporter({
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
      setSample(p.sample || []);
      setMap(
        Object.fromEntries(
          MAPPING_FIELDS.map((k) => [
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
    form.append("mapping", JSON.stringify(Object.fromEntries(Object.entries(map).filter(([, v]) => v))));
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
      <label>
        Market file
        <input type="file" accept=".csv,.parquet" onChange={(e) => choose(e.target.files?.[0])} />
      </label>
      {cols.length > 0 && (
        <div className="stack-sm">
          <small>Sample rows: {sample.length}</small>
          {MAPPING_FIELDS.map((k) => (
            <label key={k}>
              {k}
              <select value={map[k] || ""} onChange={(e) => setMap({ ...map, [k]: e.target.value })}>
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
          <label className="row-gap">
            <input type="checkbox" checked={synthetic} onChange={(e) => setSynthetic(e.target.checked)} />
            Synthetic source
          </label>
          <label>
            Calendar CSV (optional)
            <input type="file" accept=".csv" onChange={(e) => setCalendar(e.target.files?.[0])} />
          </label>
          <button type="button" className="btn-primary" onClick={save}>
            Import dataset
          </button>
        </div>
      )}
    </details>
  );
}

type Choice = { key: string; label: string; industry: string };

export function UpstoxFeed({ done }: { done: (d: Dataset) => void }) {
  const [groups, setGroups] = useState<{ baskets: string[]; markets: string[] }>({ baskets: [], markets: [] });
  const [group, setGroup] = useState("Nifty 200");
  const [choices, setChoices] = useState<Choice[]>([]);
  const [observed, setObserved] = useState("");
  const [industry, setIndustry] = useState("");
  const [key, setKey] = useState("");
  const [search, setSearch] = useState("");
  const [start, setStart] = useState("2025-01-01");
  const [end, setEnd] = useState("2025-01-31");
  const [status, setStatus] = useState("");
  const [loading, setLoading] = useState(false);
  const [pending, setPending] = useState(false);

  useEffect(() => {
    api<{ baskets: string[]; markets: string[] }>("upstox/groups")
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
    setStatus("Loading Upstox catalog...");
    try {
      const c = await api<any>("upstox/catalog?group=" + encodeURIComponent(group));
      setChoices(c.items || []);
      setObserved(c.observed || "");
      setStatus(`${(c.items || []).length} instruments`);
    } catch (e) {
      setStatus(String(e));
    } finally {
      setLoading(false);
    }
  }

  async function fetchBars() {
    setPending(true);
    setStatus("Fetching Upstox historical candles...");
    try {
      const r = await api<any>("upstox/fetch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ group, industry, key, start, end }),
      });
      done(r.dataset);
      setStatus(`${r.received}/${r.requested} instruments · ${r.dataset.rows} bars`);
    } catch (e) {
      setStatus(String(e));
    } finally {
      setPending(false);
    }
  }

  return (
    <details>
      <summary>Upstox Historical Feed (Primary)</summary>
      <fieldset disabled={loading || pending}>
        <label>
          Market / basket
          <select
            value={group}
            onChange={(e) => {
              setGroup(e.target.value);
              setChoices([]);
              setIndustry("");
              setKey("");
              setSearch("");
              setStatus("");
            }}
          >
            {[...groups.baskets, ...groups.markets].map((g) => (
              <option key={g}>{g}</option>
            ))}
          </select>
        </label>
        <button type="button" onClick={load}>
          Load catalog
        </button>
        {choices.length > 0 && (
          <div className="stack-xs">
            <small>Observed {observed.slice(0, 10)}</small>
            {basket && (
              <label>
                Industry filter
                <select value={industry} onChange={(e) => setIndustry(e.target.value)}>
                  <option value="">All industries</option>
                  {[...new Set(choices.map((c) => c.industry))].sort().map((i) => (
                    <option key={i}>{i}</option>
                  ))}
                </select>
              </label>
            )}
            <label>
              Search
              <input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Symbol / contract" />
            </label>
            <label>
              Instrument
              <select value={key} onChange={(e) => setKey(e.target.value)}>
                <option value="">{basket && !search ? "Entire basket" : "Select"}</option>
                {filtered.slice(0, 250).map((c) => (
                  <option key={c.key} value={c.key}>
                    {c.label}
                  </option>
                ))}
              </select>
            </label>
            <div className="grid-2">
              <label>
                From
                <input type="date" value={start} onChange={(e) => setStart(e.target.value)} />
              </label>
              <label>
                Through
                <input type="date" value={end} onChange={(e) => setEnd(e.target.value)} />
              </label>
            </div>
            <button type="button" disabled={!start || !end || start > end} onClick={fetchBars}>
              Fetch historical candles
            </button>
          </div>
        )}
      </fieldset>
      {status && <p role="status" className="status-text">{status}</p>}
    </details>
  );
}
