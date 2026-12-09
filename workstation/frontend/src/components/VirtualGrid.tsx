import React, { useMemo, useRef, useState } from "react";
import {
  ColumnDef,
  SortingState,
  flexRender,
  getCoreRowModel,
  getSortedRowModel,
  useReactTable,
} from "@tanstack/react-table";
import { useVirtualizer } from "@tanstack/react-virtual";
import { exportRowsCsv, fmtNum, Row } from "../api";

export function VirtualGrid({
  rows,
  title = "table",
  emptyText = "No records.",
  height = 240,
  onSelectRow,
}: {
  rows: Row[];
  title?: string;
  emptyText?: string;
  height?: number;
  onSelectRow?: (row: Row, idx: number) => void;
}) {
  const parent = useRef<HTMLDivElement>(null);
  const [sorting, setSorting] = useState<SortingState>([]);

  const cols = useMemo<ColumnDef<Row>[]>(() => {
    const keys = rows.length ? Object.keys(rows[0]) : [];
    return keys.map((k) => ({
      accessorKey: k,
      header: k,
      cell: (ctx) => {
        const val = ctx.getValue();
        if (typeof val === "number") return fmtNum(val, 4);
        if (typeof val === "boolean") return val ? "TRUE" : "FALSE";
        if (val && typeof val === "object") return JSON.stringify(val);
        return String(val ?? "—");
      },
    }));
  }, [rows]);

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
    estimateSize: () => 26,
    overscan: 10,
  });
  const items = virtual.getVirtualItems();

  return (
    <div>
      <div className="row-between" style={{ marginBottom: 4 }}>
        <small className="mono">{title} ({rows.length})</small>
        {rows.length > 0 && (
          <button
            type="button"
            className="btn-xs"
            onClick={() => exportRowsCsv(`${title.replace(/\s+/g, "_").toLowerCase()}.csv`, rows)}
          >
            Export CSV ↓
          </button>
        )}
      </div>
      <div className="gridbox" ref={parent} style={{ maxHeight: height }}>
        {!rows.length ? (
          <p className="empty-state">{emptyText}</p>
        ) : (
          <table>
            <thead>
              <tr>
                {table.getFlatHeaders().map((h) => (
                  <th key={h.id}>
                    <button type="button" className="th-btn" onClick={h.column.getToggleSortingHandler()}>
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
              {items.map((vi) => {
                const r = ordered[vi.index];
                return (
                  <tr
                    key={r.id}
                    className={onSelectRow ? "clickable-row" : undefined}
                    onClick={() => onSelectRow?.(r.original, vi.index)}
                  >
                    {r.getVisibleCells().map((c) => (
                      <td key={c.id} className="mono">
                        {flexRender(c.column.columnDef.cell, c.getContext())}
                      </td>
                    ))}
                  </tr>
                );
              })}
              <tr style={{ height: virtual.getTotalSize() - (items.at(-1)?.end ?? 0) }} />
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
}
