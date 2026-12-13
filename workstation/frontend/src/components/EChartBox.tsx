import React, { useEffect, useRef } from "react";
import * as echarts from "echarts";

export function EChartBox({
  option,
  height = 310,
  focusIndex = null,
  title = "chart",
  onClickPoint,
}: {
  option: Record<string, any> | null;
  height?: number;
  focusIndex?: number | null;
  title?: string;
  onClickPoint?: (index: number, detail: any) => void;
}) {
  const host = useRef<HTMLDivElement>(null);
  const chartRef = useRef<echarts.ECharts | null>(null);

  useEffect(() => {
    if (!host.current || !option) return;
    const inst = echarts.init(host.current, undefined, { renderer: "svg" });
    chartRef.current = inst;
    inst.setOption({
      animation: false,
      backgroundColor: "transparent",
      textStyle: { color: "#cbd5e1", fontFamily: "ui-monospace, Menlo, monospace", fontSize: 11 },
      ...option,
    });
    if (onClickPoint) {
      inst.on("click", (params: any) => {
        if (typeof params?.dataIndex === "number") onClickPoint(params.dataIndex, params);
      });
    }
    const ro = new ResizeObserver(() => inst.resize());
    ro.observe(host.current);
    return () => {
      ro.disconnect();
      inst.dispose();
      chartRef.current = null;
    };
  }, [option, onClickPoint]);

  useEffect(() => {
    if (focusIndex !== null && chartRef.current) {
      chartRef.current.dispatchAction({
        type: "dataZoom",
        startValue: Math.max(0, focusIndex - 15),
        endValue: focusIndex + 15,
      });
      chartRef.current.dispatchAction({
        type: "showTip",
        seriesIndex: 0,
        dataIndex: focusIndex,
      });
    }
  }, [focusIndex]);

  function exportSvg() {
    if (!chartRef.current) return;
    const url = chartRef.current.getDataURL({ type: "svg" });
    const a = document.createElement("a");
    a.href = url;
    a.download = `${title.replace(/\s+/g, "_").toLowerCase()}.svg`;
    a.click();
  }

  function exportPng() {
    if (!host.current || !option) return;
    const tmp = document.createElement("div");
    tmp.style.width = `${host.current.clientWidth || 800}px`;
    tmp.style.height = `${height}px`;
    tmp.style.position = "fixed";
    tmp.style.left = "-9999px";
    document.body.appendChild(tmp);
    const c = echarts.init(tmp, undefined, { renderer: "canvas" });
    c.setOption({ animation: false, backgroundColor: "#0d131a", ...option });
    const url = c.getDataURL({ type: "png", pixelRatio: 2 });
    const a = document.createElement("a");
    a.href = url;
    a.download = `${title.replace(/\s+/g, "_").toLowerCase()}.png`;
    a.click();
    c.dispose();
    tmp.remove();
  }

  if (!option) {
    return <div className="empty-state">No series computed yet for {title}.</div>;
  }

  return (
    <div className="chart-wrap">
      <div className="chart-toolbar">
        <span className="chart-title">{title}</span>
        <div className="row-gap">
          <button type="button" className="btn-xs" onClick={exportSvg}>
            SVG ↓
          </button>
          <button type="button" className="btn-xs" onClick={exportPng}>
            PNG ↓
          </button>
        </div>
      </div>
      <div ref={host} style={{ width: "100%", height }} />
    </div>
  );
}
