import { useEffect, useRef, useState } from "react";

import type { SeriesSample } from "../types";

type SparkField = "utilization_percent" | "memory_used_mib";

interface SparklineProps {
  samples: SeriesSample[];
  gpuIndex: number;
  field: SparkField;
  max?: number;
  label: string;
  suffix?: string;
  valueScale?: number;
  windowMs?: number;
}

function fieldValue(sample: SeriesSample, field: SparkField): number {
  if (field === "memory_used_mib") {
    if (sample.memory_used_mib != null) return sample.memory_used_mib;
    const total = Number(sample.memory_total_mib ?? 0);
    const free = Number(sample.memory_free_mib ?? 0);
    return Math.max(0, total - free);
  }
  return Number(sample.utilization_percent ?? 0);
}

function toneFor(ratio: number): "good" | "warn" | "bad" {
  if (ratio >= 0.85) {
    return "bad";
  }
  if (ratio >= 0.6) {
    return "warn";
  }
  return "good";
}

export function Sparkline({
  samples,
  gpuIndex,
  field,
  max,
  label,
  suffix,
  valueScale = 1,
  windowMs = 5 * 60 * 1000,
}: SparklineProps) {
  const chartRef = useRef<HTMLDivElement | null>(null);
  const [size, setSize] = useState({ width: 360, height: 92 });

  useEffect(() => {
    const element = chartRef.current;
    if (element === null) {
      return;
    }
    const update = () => {
      const width = Math.round(element.clientWidth);
      const height = Math.round(element.clientHeight);
      if (width <= 0 || height <= 0) {
        return;
      }
      setSize((current) =>
        current.width === width && current.height === height
          ? current
          : { width, height },
      );
    };
    update();
    const observer = new ResizeObserver(update);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  const timed = samples
    .filter((sample) => sample.gpu_index === gpuIndex)
    .map((sample) => ({ sample, time: Date.parse(sample.generated_at) }))
    .filter((item) => Number.isFinite(item.time));
  const latestTime =
    timed.length > 0 ? Math.max(...timed.map((item) => item.time)) : Date.now();
  const visible = timed
    .filter((item) => latestTime - item.time <= windowMs)
    .sort((left, right) => left.time - right.time);
  const points = visible.map((item) => fieldValue(item.sample, field));

  if (points.length === 0) {
    return (
      <div className="sparkline">
        <div className="sparkline-header">
          <span>{label}</span>
        </div>
        <div className="sparkline-chart" ref={chartRef}>
          <span className="muted">暂无样本</span>
        </div>
      </div>
    );
  }

  const width = size.width;
  const height = size.height;
  const ceiling = Math.max(max ?? Math.max(...points, 1), 1);
  const left = 40;
  const right = Math.max(left + 40, width - 2);
  const top = 10;
  const bottom = Math.max(top + 24, height - 2);
  const plotWidth = right - left;
  const barWidth = Math.max(2, Math.min(8, plotWidth / 60));
  const yFor = (value: number) =>
    bottom - (Math.min(Math.max(value, 0), ceiling) / ceiling) * (bottom - top);
  // 最新样本固定在右边界，旧样本向左展开，断连恢复后仍从右侧进入。
  const xFor = (time: number) =>
    right -
    barWidth / 2 -
    ((latestTime - time) / Math.max(windowMs, 1)) * (plotWidth - barWidth);
  const latest = points[points.length - 1];
  const tone = toneFor(latest / ceiling);
  const format = (value: number) => String(Math.round(value * valueScale));
  const ticks = [ceiling, ceiling / 2, 0];
  const tickYs = [top, (top + bottom) / 2, bottom];

  return (
    <div className="sparkline">
      <div className="sparkline-header">
        <span>{label}</span>
        <strong className={tone}>
          {format(latest)}
          {suffix ?? ""}
        </strong>
      </div>
      <div className="sparkline-chart" ref={chartRef}>
        <svg viewBox={`0 0 ${width} ${height}`} preserveAspectRatio="none">
          {ticks.map((tick, index) => (
            <g key={index}>
              <line
                x1={left}
                y1={tickYs[index]}
                x2={right}
                y2={tickYs[index]}
                className="sparkline-grid"
              />
              <text
                x={left - 4}
                y={tickYs[index] + (index === ticks.length - 1 ? -3 : 3)}
                textAnchor="end"
                className="sparkline-tick"
              >
                {format(tick)}
                {suffix ?? ""}
              </text>
            </g>
          ))}
          {visible.map((item, index) => {
            const value = Math.min(
              Math.max(fieldValue(item.sample, field), 0),
              ceiling,
            );
            const y = yFor(value);
            const barHeight = Math.max(bottom - y, 2);
            const x = xFor(item.time);
            return (
              <rect
                key={`${item.time}-${index}`}
                x={(x - barWidth / 2).toFixed(1)}
                y={(bottom - barHeight).toFixed(1)}
                width={barWidth.toFixed(1)}
                height={barHeight.toFixed(1)}
                rx={1}
                className={`sparkline-bar ${toneFor(value / ceiling)}`}
              />
            );
          })}
        </svg>
      </div>
    </div>
  );
}
