/** Batch 6: Zero-dependency accessible SVG charts strictly using --v3-* design tokens. */

import type { DailyTaskMetric } from "../types";

export interface HorizontalBarDatum {
  label: string;
  value: number;
  displayValue?: string;
  sublabel?: string;
}

export interface DonutSegment {
  label: string;
  value: number;
  colorVar: string;
}

export interface EvalRatePoint {
  label: string;
  passRate: number;
  passed: number;
  total: number;
  meta?: string;
}

/** Return an integer upper bound divisible by stepCount (never 0, never NaN). */
export function niceIntegerMax(maxValue: number, stepCount = 4): number {
  const safe = Number.isFinite(maxValue) && maxValue > 0 ? Math.ceil(maxValue) : 0;
  if (safe <= stepCount) return stepCount;
  const rawStep = Math.ceil(safe / stepCount);
  return rawStep * stepCount;
}

/** Clamp a 0..1 ratio to a safe 0..100 percentage number (never NaN). */
export function clampPercent(ratio: number): number {
  if (!Number.isFinite(ratio)) return 0;
  const pct = ratio * 100;
  return Math.max(0, Math.min(100, pct));
}

function fmtPct(ratio: number): string {
  return `${Math.round(clampPercent(ratio))}%`;
}

/** Dual-axis daily task count (bars) + completion rate 0..100% (line). */
export function DailyTrendChart({
  data,
  title = "按天任务数与完成率趋势",
}: {
  data: DailyTaskMetric[];
  title?: string;
}) {
  if (data.length === 0) {
    return <p className="v3-ws-empty">当前时间窗口内暂无按天趋势数据。</p>;
  }

  const width = 680;
  const height = 240;
  const padLeft = 44;
  const padRight = 48;
  const padTop = 20;
  const padBottom = 42;
  const plotW = width - padLeft - padRight;
  const plotH = height - padTop - padBottom;

  const maxTasksRaw = data.reduce(
    (m, d) => Math.max(m, Number.isFinite(d.total_tasks) ? d.total_tasks : 0),
    0,
  );
  const yMax = niceIntegerMax(maxTasksRaw, 4);
  const yTicks = [0, yMax / 4, yMax / 2, (yMax * 3) / 4, yMax];
  const pctTicks = [0, 50, 100];

  const slotW = plotW / data.length;
  const barW = Math.max(6, Math.min(28, slotW * 0.52));

  const points = data.map((d, index) => {
    const cx = padLeft + slotW * index + slotW / 2;
    const safeTotal = Number.isFinite(d.total_tasks) && d.total_tasks > 0 ? d.total_tasks : 0;
    const barH = safeTotal === 0 ? 0 : (safeTotal / yMax) * plotH;
    const barY = padTop + plotH - barH;
    const pct = clampPercent(d.completion_rate);
    const lineY = padTop + plotH - (pct / 100) * plotH;
    return { d, cx, barH, barY, pct, lineY, safeTotal };
  });

  const linePath = points
    .map((p, i) => `${i === 0 ? "M" : "L"}${p.cx.toFixed(1)},${p.lineY.toFixed(1)}`)
    .join(" ");

  const labelStep = data.length > 10 ? Math.ceil(data.length / 7) : 1;

  return (
    <div>
      <div className="v3-obs-chart-wrap">
        <svg
          className="v3-obs-svg"
          viewBox={`0 0 ${width} ${height}`}
          role="img"
          aria-label={`${title}，共 ${data.length} 天数据`}
        >
          <title>{title}</title>

          {yTicks.map((tick) => {
            const y = padTop + plotH - (tick / yMax) * plotH;
            return (
              <g key={tick}>
                <line
                  x1={padLeft}
                  y1={y}
                  x2={padLeft + plotW}
                  y2={y}
                  stroke="var(--v3-border)"
                  strokeDasharray={tick === 0 ? undefined : "3 3"}
                  strokeWidth={1}
                />
                <text
                  x={padLeft - 8}
                  y={y + 4}
                  textAnchor="end"
                  fontSize="11"
                  fill="var(--v3-muted)"
                >
                  {Math.round(tick)}
                </text>
              </g>
            );
          })}

          {pctTicks.map((pct) => {
            const y = padTop + plotH - (pct / 100) * plotH;
            return (
              <text
                key={pct}
                x={padLeft + plotW + 8}
                y={y + 4}
                textAnchor="start"
                fontSize="11"
                fill="var(--v3-accent)"
              >
                {pct}%
              </text>
            );
          })}

          {points.map(({ d, cx, barH, barY, safeTotal }, idx) => (
            <g key={d.date}>
              <rect
                x={cx - barW / 2}
                y={barY}
                width={barW}
                height={barH}
                rx={3}
                fill="var(--v3-accent-soft)"
              >
                <title>
                  {d.date}：任务 {safeTotal} 个，完成率 {fmtPct(d.completion_rate)}
                </title>
              </rect>
              {(idx % labelStep === 0 || idx === data.length - 1) && (
                <text
                  x={cx}
                  y={padTop + plotH + 20}
                  textAnchor="middle"
                  fontSize="11"
                  fill="var(--v3-muted)"
                >
                  {d.date.slice(5)}
                </text>
              )}
            </g>
          ))}

          {points.length > 1 && (
            <path
              d={linePath}
              fill="none"
              stroke="var(--v3-navy)"
              strokeWidth={2}
            />
          )}

          {points.map(({ d, cx, lineY, pct }) => (
            <circle
              key={`pt-${d.date}`}
              cx={cx}
              cy={lineY}
              r={3.5}
              fill="var(--v3-navy)"
              stroke="var(--v3-surface)"
              strokeWidth={1.5}
            >
              <title>
                {d.date} 完成率 {Math.round(pct)}%
              </title>
            </circle>
          ))}
        </svg>
      </div>

      <div className="v3-obs-kv-list" style={{ marginTop: 8 }}>
        <span className="v3-obs-kv-pill">
          <span
            className="v3-obs-legend-swatch"
            style={{ background: "var(--v3-accent-soft)", marginRight: 0 }}
          />
          左轴：每日任务总数
        </span>
        <span className="v3-obs-kv-pill">
          <span
            className="v3-obs-legend-swatch"
            style={{ background: "var(--v3-navy)", marginRight: 0 }}
          />
          右轴：完成率（0%～100%）
        </span>
      </div>

      <details className="v3-details">
        <summary>展开按天数据表（{data.length} 行）</summary>
        <table className="v3-obs-data-table">
          <thead>
            <tr>
              <th>日期（UTC）</th>
              <th>总数</th>
              <th>完成</th>
              <th>部分</th>
              <th>未完成</th>
              <th>失败</th>
              <th>取消</th>
              <th>完成率</th>
            </tr>
          </thead>
          <tbody>
            {data.map((row) => (
              <tr key={row.date}>
                <td>{row.date}</td>
                <td>{row.total_tasks}</td>
                <td>{row.completed_tasks}</td>
                <td>{row.partial_tasks}</td>
                <td>{row.incomplete_tasks}</td>
                <td>{row.failed_tasks}</td>
                <td>{row.cancelled_tasks}</td>
                <td>{fmtPct(row.completion_rate)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </details>
    </div>
  );
}

/** Accessible status donut chart: always paired with text legend + counts + percentages. */
export function StatusDonutChart({
  segments,
  title = "任务状态分布",
}: {
  segments: DonutSegment[];
  title?: string;
}) {
  const total = segments.reduce(
    (sum, s) => sum + (Number.isFinite(s.value) && s.value > 0 ? s.value : 0),
    0,
  );
  const radius = 58;
  const strokeWidth = 20;
  const circumference = 2 * Math.PI * radius;

  let offset = 0;
  const arcs = segments.map((seg) => {
    const safeVal = Number.isFinite(seg.value) && seg.value > 0 ? seg.value : 0;
    const share = total > 0 ? safeVal / total : 0;
    const length = share * circumference;
    const dashOffset = -offset;
    offset += length;
    return {
      ...seg,
      safeVal,
      pctText: total > 0 ? `${Math.round(share * 100)}%` : "0%",
      length,
      dashOffset,
    };
  });

  return (
    <div>
      <div className="v3-obs-donut-layout">
        <svg
          className="v3-obs-svg"
          viewBox="0 0 160 160"
          role="img"
          aria-label={`${title}，总计 ${total} 个终态任务`}
        >
          <title>{title}</title>
          <circle
            cx={80}
            cy={80}
            r={radius}
            fill="none"
            stroke="var(--v3-bg)"
            strokeWidth={strokeWidth}
          />
          {total > 0 &&
            arcs.map(
              (arc) =>
                arc.length > 0 && (
                  <circle
                    key={arc.label}
                    cx={80}
                    cy={80}
                    r={radius}
                    fill="none"
                    stroke={arc.colorVar}
                    strokeWidth={strokeWidth}
                    strokeDasharray={`${arc.length.toFixed(2)} ${circumference.toFixed(2)}`}
                    strokeDashoffset={arc.dashOffset.toFixed(2)}
                    transform="rotate(-90 80 80)"
                  >
                    <title>
                      {arc.label}：{arc.safeVal}（{arc.pctText}）
                    </title>
                  </circle>
                ),
            )}
          <text
            x={80}
            y={76}
            textAnchor="middle"
            fontSize="22"
            fontWeight="700"
            fill="var(--v3-navy)"
          >
            {total}
          </text>
          <text
            x={80}
            y={96}
            textAnchor="middle"
            fontSize="11"
            fill="var(--v3-muted)"
          >
            终态合计
          </text>
        </svg>

        <ul className="v3-obs-legend">
          {arcs.map((arc) => (
            <li key={arc.label} className="v3-obs-legend-item">
              <span>
                <span
                  className="v3-obs-legend-swatch"
                  style={{ background: arc.colorVar }}
                />
                {arc.label}
              </span>
              <strong className="v3-tabular">
                {arc.safeVal}（{arc.pctText}）
              </strong>
            </li>
          ))}
        </ul>
      </div>

      <details className="v3-details">
        <summary>展开状态数据表</summary>
        <table className="v3-obs-data-table">
          <thead>
            <tr>
              <th>状态</th>
              <th>任务数</th>
              <th>占比</th>
            </tr>
          </thead>
          <tbody>
            {arcs.map((arc) => (
              <tr key={arc.label}>
                <td>{arc.label}</td>
                <td>{arc.safeVal}</td>
                <td>{arc.pctText}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </details>
    </div>
  );
}

/** Horizontal bar chart for failure reasons, company comparison, or eval group pass rates. */
export function HorizontalBarChart({
  data,
  title,
  emptyText = "暂无分布数据。",
  maxOverride,
  barColorVar = "var(--v3-accent)",
  valueColumnLabel = "数值",
}: {
  data: HorizontalBarDatum[];
  title: string;
  emptyText?: string;
  maxOverride?: number;
  barColorVar?: string;
  valueColumnLabel?: string;
}) {
  if (data.length === 0) {
    return <p className="v3-ws-empty">{emptyText}</p>;
  }

  const rowH = 34;
  const width = 560;
  const labelW = 180;
  const valueW = 76;
  const barAreaW = width - labelW - valueW - 16;
  const height = data.length * rowH + 16;

  const rawMax = data.reduce(
    (m, d) => Math.max(m, Number.isFinite(d.value) && d.value > 0 ? d.value : 0),
    0,
  );
  const scaleMax =
    maxOverride && maxOverride > 0 ? maxOverride : niceIntegerMax(rawMax, 4);

  return (
    <div>
      <div className="v3-obs-chart-wrap">
        <svg
          className="v3-obs-svg"
          viewBox={`0 0 ${width} ${height}`}
          role="img"
          aria-label={`${title}，共 ${data.length} 项`}
        >
          <title>{title}</title>
          {data.map((item, idx) => {
            const safeVal =
              Number.isFinite(item.value) && item.value > 0 ? item.value : 0;
            const y = 8 + idx * rowH;
            const barW =
              safeVal === 0 ? 0 : Math.min(barAreaW, (safeVal / scaleMax) * barAreaW);
            const shownLabel =
              item.label.length > 22 ? `${item.label.slice(0, 21)}…` : item.label;
            const textVal = item.displayValue ?? String(safeVal);
            return (
              <g key={`${item.label}-${idx}`}>
                <text
                  x={labelW - 10}
                  y={y + 18}
                  textAnchor="end"
                  fontSize="12"
                  fill="var(--v3-ink)"
                >
                  {shownLabel}
                </text>
                <rect
                  x={labelW}
                  y={y + 6}
                  width={barAreaW}
                  height={16}
                  rx={4}
                  fill="var(--v3-bg)"
                />
                <rect
                  x={labelW}
                  y={y + 6}
                  width={barW}
                  height={16}
                  rx={4}
                  fill={barColorVar}
                >
                  <title>
                    {item.label}：{textVal}
                  </title>
                </rect>
                <text
                  x={labelW + barAreaW + 10}
                  y={y + 18}
                  textAnchor="start"
                  fontSize="12"
                  fontWeight="600"
                  fill="var(--v3-navy)"
                >
                  {textVal}
                </text>
              </g>
            );
          })}
        </svg>
      </div>

      <details className="v3-details">
        <summary>展开明细数据表（{data.length} 项）</summary>
        <table className="v3-obs-data-table">
          <thead>
            <tr>
              <th>项目</th>
              <th>{valueColumnLabel}</th>
            </tr>
          </thead>
          <tbody>
            {data.map((item, idx) => (
              <tr key={`${item.label}-${idx}`}>
                <td>
                  {item.label}
                  {item.sublabel ? `（${item.sublabel}）` : ""}
                </td>
                <td>{item.displayValue ?? item.value}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </details>
    </div>
  );
}

/** Evaluation run pass-rate trend line (0%..100% fixed Y-axis). */
export function EvalPassRateChart({
  points,
  title = "评测运行通过率趋势",
}: {
  points: EvalRatePoint[];
  title?: string;
}) {
  if (points.length === 0) {
    return <p className="v3-ws-empty">暂无离线评测运行记录。</p>;
  }

  const width = 640;
  const height = 220;
  const padLeft = 48;
  const padRight = 24;
  const padTop = 20;
  const padBottom = 42;
  const plotW = width - padLeft - padRight;
  const plotH = height - padTop - padBottom;
  const pctTicks = [0, 25, 50, 75, 100];

  const coords = points.map((p, index) => {
    const cx =
      points.length === 1
        ? padLeft + plotW / 2
        : padLeft + (plotW * index) / (points.length - 1);
    const pct = clampPercent(p.passRate);
    const cy = padTop + plotH - (pct / 100) * plotH;
    return { p, cx, cy, pct };
  });

  const linePath = coords
    .map((c, i) => `${i === 0 ? "M" : "L"}${c.cx.toFixed(1)},${c.cy.toFixed(1)}`)
    .join(" ");

  const labelStep = points.length > 8 ? Math.ceil(points.length / 6) : 1;

  return (
    <div>
      <div className="v3-obs-chart-wrap">
        <svg
          className="v3-obs-svg"
          viewBox={`0 0 ${width} ${height}`}
          role="img"
          aria-label={`${title}，共 ${points.length} 次运行`}
        >
          <title>{title}</title>

          {pctTicks.map((pct) => {
            const y = padTop + plotH - (pct / 100) * plotH;
            return (
              <g key={pct}>
                <line
                  x1={padLeft}
                  y1={y}
                  x2={padLeft + plotW}
                  y2={y}
                  stroke="var(--v3-border)"
                  strokeDasharray={pct === 0 ? undefined : "3 3"}
                  strokeWidth={1}
                />
                <text
                  x={padLeft - 8}
                  y={y + 4}
                  textAnchor="end"
                  fontSize="11"
                  fill="var(--v3-muted)"
                >
                  {pct}%
                </text>
              </g>
            );
          })}

          {coords.length > 1 && (
            <path
              d={linePath}
              fill="none"
              stroke="var(--v3-accent)"
              strokeWidth={2.5}
            />
          )}

          {coords.map(({ p, cx, cy, pct }, idx) => (
            <g key={`${p.label}-${idx}`}>
              <circle
                cx={cx}
                cy={cy}
                r={4.5}
                fill="var(--v3-navy)"
                stroke="var(--v3-surface)"
                strokeWidth={1.5}
              >
                <title>
                  {p.label}：通过率 {Math.round(pct)}%（{p.passed}/{p.total}）
                </title>
              </circle>
              {(idx % labelStep === 0 || idx === coords.length - 1) && (
                <text
                  x={cx}
                  y={padTop + plotH + 20}
                  textAnchor="middle"
                  fontSize="11"
                  fill="var(--v3-muted)"
                >
                  {p.label.slice(0, 10)}
                </text>
              )}
            </g>
          ))}
        </svg>
      </div>

      <details className="v3-details">
        <summary>展开评测趋势数据表（{points.length} 次）</summary>
        <table className="v3-obs-data-table">
          <thead>
            <tr>
              <th>运行</th>
              <th>通过用例</th>
              <th>通过率</th>
            </tr>
          </thead>
          <tbody>
            {points.map((p, idx) => (
              <tr key={`${p.label}-${idx}`}>
                <td>
                  {p.label}
                  {p.meta ? `（${p.meta}）` : ""}
                </td>
                <td>
                  {p.passed} / {p.total}
                </td>
                <td>{fmtPct(p.passRate)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </details>
    </div>
  );
}
