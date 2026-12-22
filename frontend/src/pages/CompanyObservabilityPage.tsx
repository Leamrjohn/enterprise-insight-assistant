/** Batch 6: Company Observability page (#/company/observability, owner/admin). */

import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type FormEvent,
} from "react";
import { ApiClient, ApiError } from "../api";
import { ModuleBanner } from "../components/AppShell";
import {
  DailyTrendChart,
  HorizontalBarChart,
  StatusDonutChart,
} from "../components/ObservabilityCharts";
import type {
  DataSource,
  ObservabilityTaskItem,
  TaskMetrics,
  TaskStatus,
  TaskTrace,
} from "../types";

export const TASK_STATUS_OPTIONS: Array<{ value: TaskStatus; label: string }> = [
  { value: "queued", label: "等待执行" },
  { value: "running", label: "正在分析" },
  { value: "retrying", label: "正在重试" },
  { value: "awaiting_review", label: "等待人工审核" },
  { value: "completed", label: "已完成" },
  { value: "partial", label: "部分完成" },
  { value: "incomplete", label: "未完成" },
  { value: "failed", label: "处理失败" },
  { value: "cancelled", label: "已取消" },
  { value: "needs_clarification", label: "请补充信息" },
];

const STATUS_LABEL_MAP: Record<string, string> = Object.fromEntries(
  TASK_STATUS_OPTIONS.map((item) => [item.value, item.label]),
);

type DaysWindow = "all" | 7 | 30;

function errMsg(reason: unknown): string {
  return reason instanceof Error ? reason.message : "操作失败，请稍后重试。";
}

function isAbortError(reason: unknown): boolean {
  return (
    (reason instanceof DOMException && reason.name === "AbortError") ||
    (reason instanceof Error && reason.name === "AbortError")
  );
}

function fmtTime(value?: string | null): string {
  return value
    ? new Intl.DateTimeFormat("zh-CN", {
        dateStyle: "medium",
        timeStyle: "short",
      }).format(new Date(value))
    : "未记录";
}

function fmtPct(rate: number | null | undefined): string {
  if (rate === null || rate === undefined || !Number.isFinite(rate)) return "暂无";
  return `${Math.round(Math.max(0, Math.min(1, rate)) * 100)}%`;
}

function fmtDuration(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || !Number.isFinite(ms)) return "暂无";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  return `${(ms / 1000).toFixed(2)} s`;
}

function statusBadgeClass(status: string): string {
  if (status === "completed") return "v3-ws-badge v3-ws-badge-ok";
  if (status === "failed" || status === "cancelled") {
    return "v3-ws-badge v3-ws-badge-err";
  }
  return "v3-ws-badge v3-ws-badge-warn";
}

export function CompanyObservabilityPage({
  api,
  sources,
  onUnauthorized,
}: {
  api: ApiClient;
  sources: DataSource[];
  onUnauthorized?: () => void;
}) {
  const [daysWindow, setDaysWindow] = useState<DaysWindow>(7);
  const [metrics, setMetrics] = useState<TaskMetrics | null>(null);
  const [metricsLoading, setMetricsLoading] = useState(true);

  // Task list filters
  const [statusFilter, setStatusFilter] = useState<"" | TaskStatus>("");
  const [sourceFilter, setSourceFilter] = useState("");
  const [sinceInput, setSinceInput] = useState("");
  const [untilInput, setUntilInput] = useState("");
  const [appliedFilters, setAppliedFilters] = useState<{
    status?: TaskStatus;
    data_source_id?: number;
    since?: string;
    until?: string;
  }>({});

  const [tasks, setTasks] = useState<ObservabilityTaskItem[]>([]);
  const [nextCursor, setNextCursor] = useState<number | null>(null);
  const [hasMore, setHasMore] = useState(false);
  const [tasksLoading, setTasksLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);

  // Single-task trace
  const [selectedTaskId, setSelectedTaskId] = useState<number | null>(null);
  const [trace, setTrace] = useState<TaskTrace | null>(null);
  const [traceLoading, setTraceLoading] = useState(false);

  const [error, setError] = useState("");

  const metricsAbortRef = useRef<AbortController | null>(null);
  const tasksAbortRef = useRef<AbortController | null>(null);
  const traceAbortRef = useRef<AbortController | null>(null);

  const handleAuth = useCallback(
    (reason: unknown): boolean => {
      if (reason instanceof ApiError && reason.status === 401) {
        onUnauthorized?.();
        return true;
      }
      return false;
    },
    [onUnauthorized],
  );

  const loadMetrics = useCallback(
    async (win: DaysWindow) => {
      metricsAbortRef.current?.abort();
      const controller = new AbortController();
      metricsAbortRef.current = controller;
      setMetricsLoading(true);
      try {
        const data = await api.taskMetrics(
          win === "all" ? undefined : win,
          controller.signal,
        );
        if (!controller.signal.aborted) setMetrics(data);
      } catch (reason) {
        if (controller.signal.aborted || isAbortError(reason)) return;
        if (handleAuth(reason)) return;
        setError(errMsg(reason));
      } finally {
        if (metricsAbortRef.current === controller) {
          setMetricsLoading(false);
        }
      }
    },
    [api, handleAuth],
  );

  const loadTasks = useCallback(
    async (
      filters: {
        status?: TaskStatus;
        data_source_id?: number;
        since?: string;
        until?: string;
      },
      cursor?: number,
    ) => {
      tasksAbortRef.current?.abort();
      const controller = new AbortController();
      tasksAbortRef.current = controller;
      if (cursor) setLoadingMore(true);
      else setTasksLoading(true);
      try {
        const page = await api.observabilityTasks(
          { ...filters, cursor, limit: 20 },
          controller.signal,
        );
        if (controller.signal.aborted) return;
        if (cursor) {
          setTasks((prev) => {
            const seen = new Set(prev.map((item) => item.id));
            return [
              ...prev,
              ...page.items.filter((item) => !seen.has(item.id)),
            ];
          });
        } else {
          setTasks(page.items);
        }
        setNextCursor(page.next_cursor);
        setHasMore(page.has_more);
      } catch (reason) {
        if (controller.signal.aborted || isAbortError(reason)) return;
        if (handleAuth(reason)) return;
        setError(errMsg(reason));
      } finally {
        if (tasksAbortRef.current === controller) {
          setTasksLoading(false);
          setLoadingMore(false);
        }
      }
    },
    [api, handleAuth],
  );

  const loadTrace = useCallback(
    async (taskId: number) => {
      traceAbortRef.current?.abort();
      const controller = new AbortController();
      traceAbortRef.current = controller;
      setSelectedTaskId(taskId);
      setTraceLoading(true);
      setTrace(null);
      setError("");
      try {
        const data = await api.observabilityTaskTrace(taskId, controller.signal);
        if (!controller.signal.aborted) setTrace(data);
      } catch (reason) {
        if (controller.signal.aborted || isAbortError(reason)) return;
        if (handleAuth(reason)) return;
        setError(errMsg(reason));
      } finally {
        if (traceAbortRef.current === controller) {
          setTraceLoading(false);
        }
      }
    },
    [api, handleAuth],
  );

  useEffect(() => {
    void loadMetrics(daysWindow);
    return () => {
      metricsAbortRef.current?.abort();
    };
  }, [daysWindow, loadMetrics]);

  useEffect(() => {
    void loadTasks(appliedFilters);
    return () => {
      tasksAbortRef.current?.abort();
    };
  }, [appliedFilters, loadTasks]);

  useEffect(() => {
    return () => {
      traceAbortRef.current?.abort();
    };
  }, []);

  function handleApplyFilters(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError("");
    const sinceIso = sinceInput ? new Date(sinceInput).toISOString() : undefined;
    const untilIso = untilInput ? new Date(untilInput).toISOString() : undefined;
    if (sinceIso && untilIso && new Date(sinceIso) >= new Date(untilIso)) {
      setError("开始时间必须早于结束时间。");
      return;
    }
    setAppliedFilters({
      status: statusFilter || undefined,
      data_source_id: sourceFilter ? Number(sourceFilter) : undefined,
      since: sinceIso,
      until: untilIso,
    });
  }

  function handleResetFilters() {
    setStatusFilter("");
    setSourceFilter("");
    setSinceInput("");
    setUntilInput("");
    setError("");
    setAppliedFilters({});
  }

  function handleRefreshAll() {
    setError("");
    void loadMetrics(daysWindow);
    void loadTasks(appliedFilters);
    if (selectedTaskId !== null) {
      void loadTrace(selectedTaskId);
    }
  }

  const donutSegments = useMemo(
    () =>
      metrics
        ? [
            {
              label: "已完成",
              value: metrics.completed_tasks,
              colorVar: "var(--v3-success)",
            },
            {
              label: "部分完成",
              value: metrics.partial_tasks,
              colorVar: "var(--v3-warning)",
            },
            {
              label: "未完成",
              value: metrics.incomplete_tasks,
              colorVar: "var(--v3-warning)",
            },
            {
              label: "处理失败",
              value: metrics.failed_tasks,
              colorVar: "var(--v3-danger)",
            },
            {
              label: "已取消",
              value: metrics.cancelled_tasks,
              colorVar: "var(--v3-muted)",
            },
          ]
        : [],
    [metrics],
  );

  const failureBars = useMemo(
    () =>
      (metrics?.failure_reasons ?? []).map((item) => ({
        label: item.reason,
        value: item.count,
        displayValue: `${item.count} 次`,
      })),
    [metrics],
  );

  return (
    <>
      <ModuleBanner
        eyebrow="运行观测"
        title="公司观测"
        subtitle="本公司任务执行指标、按天趋势、失败原因分布与单任务执行轨迹（仅聚合当前公司数据）。"
        variant="observability"
        action={
          <button
            type="button"
            className="v3-btn-white"
            onClick={handleRefreshAll}
          >
            刷新指标
            <span className="v3-btn-white-arrow" aria-hidden="true">
              ↻
            </span>
          </button>
        }
      />

      <main className="v3-ws-container">
        <div className="v3-ws-head" style={{ marginBottom: 0 }}>
          <div className="v3-ws-tabs" role="group" aria-label="统计时间窗口">
            {(
              [
                [7, "近 7 天"],
                [30, "近 30 天"],
                ["all", "全部"],
              ] as Array<[DaysWindow, string]>
            ).map(([win, label]) => (
              <button
                key={String(win)}
                type="button"
                aria-pressed={daysWindow === win}
                className={
                  daysWindow === win ? "v3-btn-primary" : "v3-btn-secondary"
                }
                onClick={() => {
                  setError("");
                  setDaysWindow(win);
                }}
              >
                {label}
              </button>
            ))}
          </div>
          {metrics && (
            <div className="v3-obs-kv-list">
              <span className="v3-obs-kv-pill">
                文档证据充分率：{fmtPct(metrics.rag_sufficient_rate)}
              </span>
              <span className="v3-obs-kv-pill">
                引用校验失败率：{fmtPct(metrics.citation_failure_rate)}
              </span>
              <span className="v3-obs-kv-pill">
                重试次数：{metrics.retry_count}
              </span>
            </div>
          )}
        </div>

        {error && (
          <p className="v3-alert-error" role="alert">
            {error}
          </p>
        )}

        <section className="v3-obs-kpi-grid" aria-label="公司核心任务指标">
          <article className="v3-obs-kpi-card">
            <span className="v3-obs-kpi-label">任务总数</span>
            <strong className="v3-obs-kpi-value">
              {metricsLoading && !metrics ? "…" : (metrics?.total_tasks ?? 0)}
            </strong>
            <p className="v3-obs-kpi-sub">
              终态任务 {metrics?.terminal_tasks ?? 0} 个
            </p>
          </article>
          <article className="v3-obs-kpi-card">
            <span className="v3-obs-kpi-label">任务完成率</span>
            <strong className="v3-obs-kpi-value">
              {metricsLoading && !metrics
                ? "…"
                : fmtPct(metrics?.completion_rate ?? 0)}
            </strong>
            <p className="v3-obs-kpi-sub">
              部分完成率 {fmtPct(metrics?.partial_rate ?? 0)}
            </p>
          </article>
          <article className="v3-obs-kpi-card">
            <span className="v3-obs-kpi-label">执行耗时（P50 / P95）</span>
            <strong className="v3-obs-kpi-value">
              {metricsLoading && !metrics
                ? "…"
                : fmtDuration(metrics?.duration_p50_ms)}
            </strong>
            <p className="v3-obs-kpi-sub">
              P95：{fmtDuration(metrics?.duration_p95_ms)}
            </p>
          </article>
          <article className="v3-obs-kpi-card">
            <span className="v3-obs-kpi-label">模型费用与用量</span>
            <strong className="v3-obs-kpi-value">
              {metricsLoading && !metrics ? "…" : (metrics?.model_cost ?? "0")}
            </strong>
            <p className="v3-obs-kpi-sub">
              {metrics?.model_calls ?? 0} 次调用 ·{" "}
              {(metrics?.model_tokens ?? 0).toLocaleString("zh-CN")} Tokens
            </p>
          </article>
        </section>

        <section className="v3-ws-card" aria-label="按天任务与完成率趋势">
          <div className="v3-ws-head">
            <div>
              <h3>按天任务数与完成率</h3>
              <p className="v3-ws-muted" style={{ margin: "4px 0 0" }}>
                按 UTC 自然日聚合，空日自动补 0。
              </p>
            </div>
          </div>
          {daysWindow === "all" && !(metrics?.daily?.length) ? (
            <p className="v3-ws-empty">
              选择“近 7 天”或“近 30 天”查看按天趋势图。
            </p>
          ) : (
            <DailyTrendChart data={metrics?.daily ?? []} />
          )}
        </section>

        <div className="v3-grid-2">
          <section className="v3-ws-card" aria-label="终态分布">
            <div className="v3-ws-head">
              <h3>任务状态分布</h3>
            </div>
            <StatusDonutChart segments={donutSegments} />
          </section>

          <section className="v3-ws-card" aria-label="失败原因分布">
            <div className="v3-ws-head">
              <h3>失败与异常原因分布</h3>
            </div>
            <HorizontalBarChart
              data={failureBars}
              title="失败与异常原因分布"
              emptyText="当前时间窗口内暂无失败或异常记录。"
              barColorVar="var(--v3-danger)"
              valueColumnLabel="次数"
            />
          </section>
        </div>

        <div className="v3-ws-split">
          <section className="v3-ws-card" aria-label="跨会话任务列表">
            <div className="v3-ws-head">
              <div>
                <h3>跨会话任务列表</h3>
                <p className="v3-ws-muted" style={{ margin: "4px 0 0" }}>
                  点击任务查看执行节点、模型调用与工具调用轨迹。
                </p>
              </div>
              <span className="v3-ws-muted v3-tabular">
                已载入 {tasks.length} 条
              </span>
            </div>

            <form className="v3-obs-filters" onSubmit={handleApplyFilters}>
              <label className="v3-field">
                任务状态
                <select
                  className="v3-select"
                  value={statusFilter}
                  onChange={(e) =>
                    setStatusFilter(e.target.value as "" | TaskStatus)
                  }
                >
                  <option value="">全部状态</option>
                  {TASK_STATUS_OPTIONS.map((opt) => (
                    <option key={opt.value} value={opt.value}>
                      {opt.label}
                    </option>
                  ))}
                </select>
              </label>

              <label className="v3-field">
                数据源
                <select
                  className="v3-select"
                  value={sourceFilter}
                  onChange={(e) => setSourceFilter(e.target.value)}
                >
                  <option value="">全部数据源</option>
                  {sources.map((src) => (
                    <option key={src.id} value={src.id}>
                      {src.name}
                    </option>
                  ))}
                </select>
              </label>

              <label className="v3-field">
                开始时间
                <input
                  className="v3-input"
                  type="datetime-local"
                  value={sinceInput}
                  onChange={(e) => setSinceInput(e.target.value)}
                />
              </label>

              <label className="v3-field">
                结束时间
                <input
                  className="v3-input"
                  type="datetime-local"
                  value={untilInput}
                  onChange={(e) => setUntilInput(e.target.value)}
                />
              </label>

              <div className="v3-cta-row">
                <button type="submit" className="v3-btn-primary">
                  筛选
                </button>
                <button
                  type="button"
                  className="v3-btn-secondary"
                  onClick={handleResetFilters}
                >
                  重置
                </button>
              </div>
            </form>

            <div style={{ marginTop: 16 }}>
              {tasksLoading ? (
                <p className="v3-ws-empty">正在加载任务列表…</p>
              ) : tasks.length > 0 ? (
                <div className="v3-ws-list">
                  {tasks.map((item) => (
                    <article
                      key={item.id}
                      className={
                        selectedTaskId === item.id
                          ? "v3-ws-item v3-active"
                          : "v3-ws-item"
                      }
                    >
                      <button
                        type="button"
                        className="v3-ws-item-main"
                        onClick={() => void loadTrace(item.id)}
                      >
                        <div
                          className="v3-ws-head"
                          style={{ width: "100%", marginBottom: 0 }}
                        >
                          <strong className="v3-tabular">任务 #{item.id}</strong>
                          <span className={statusBadgeClass(item.status)}>
                            {STATUS_LABEL_MAP[item.status] ?? item.status}
                          </span>
                        </div>
                        <small>
                          阶段：{item.stage} · 数据源：
                          {item.data_source_name ?? "未指定"}
                        </small>
                        <small className="v3-tabular">
                          耗时 {fmtDuration(item.duration_ms)} · 模型{" "}
                          {item.model_calls} 次（{item.model_cost}）· 尝试{" "}
                          {item.attempt_count} 次
                        </small>
                        {item.error_type && (
                          <small style={{ color: "var(--v3-danger)" }}>
                            错误类型：{item.error_type}
                          </small>
                        )}
                        <small className="v3-tabular">
                          创建于 {fmtTime(item.created_at)}
                        </small>
                      </button>
                    </article>
                  ))}

                  {hasMore && nextCursor !== null && (
                    <button
                      type="button"
                      className="v3-btn-secondary"
                      disabled={loadingMore}
                      onClick={() =>
                        void loadTasks(appliedFilters, nextCursor)
                      }
                    >
                      {loadingMore ? "正在加载更多…" : "加载更多"}
                    </button>
                  )}
                </div>
              ) : (
                <p className="v3-ws-empty">当前筛选条件下暂无任务记录。</p>
              )}
            </div>
          </section>

          <section className="v3-ws-card" aria-label="单任务执行轨迹">
            <div className="v3-ws-head">
              <div>
                <h3>单任务执行轨迹</h3>
                <p className="v3-ws-muted" style={{ margin: "4px 0 0" }}>
                  仅展示脱敏后的节点状态、耗时、模型计费与工具调用元数据。
                </p>
              </div>
            </div>

            {traceLoading ? (
              <p className="v3-ws-empty">正在读取任务轨迹…</p>
            ) : trace ? (
              <div className="v3-ws-stack">
                <dl className="v3-dl">
                  <div>
                    <dt>任务编号</dt>
                    <dd className="v3-tabular">#{trace.task.id}</dd>
                  </div>
                  <div>
                    <dt>当前状态</dt>
                    <dd>
                      {STATUS_LABEL_MAP[trace.task.status] ?? trace.task.status}
                    </dd>
                  </div>
                  <div>
                    <dt>耗时 / 尝试次数</dt>
                    <dd className="v3-tabular">
                      {fmtDuration(trace.task.duration_ms)} ·{" "}
                      {trace.task.attempt_count} 次
                    </dd>
                  </div>
                  <div>
                    <dt>模型调用与费用</dt>
                    <dd className="v3-tabular">
                      {trace.task.model_calls} 次 · {trace.task.model_tokens}{" "}
                      Tokens · {trace.task.model_cost}
                    </dd>
                  </div>
                </dl>

                {trace.truncated && (
                  <p className="v3-obs-warn-banner" role="status">
                    该任务轨迹记录已超过 500 条上限，当前已截断仅展示前 500 条。
                  </p>
                )}

                <div>
                  <h4>执行步骤时间线（{trace.events.length}）</h4>
                  {trace.events.length > 0 ? (
                    <div className="v3-obs-timeline">
                      {trace.events.map((ev, idx) => (
                        <article key={ev.id} className="v3-obs-step-card">
                          <span className="v3-obs-step-idx">
                            {String(idx + 1).padStart(2, "0")}
                          </span>
                          <div>
                            <div
                              className="v3-ws-head"
                              style={{ marginBottom: 2 }}
                            >
                              <strong>
                                {ev.node_name || ev.tool_name || ev.event_type}
                              </strong>
                              <span className="v3-ws-muted v3-tabular">
                                {fmtDuration(ev.duration_ms)}
                              </span>
                            </div>
                            <p className="v3-ws-muted" style={{ margin: 0 }}>
                              事件：{ev.event_type}
                              {ev.status ? ` · 状态：${ev.status}` : ""}
                              {ev.error_code ? ` · 错误码：${ev.error_code}` : ""}
                              {" · "}
                              {fmtTime(ev.created_at)}
                            </p>
                          </div>
                        </article>
                      ))}
                    </div>
                  ) : (
                    <p className="v3-ws-empty">暂无节点事件记录。</p>
                  )}
                </div>

                <div>
                  <h4>模型调用记录（{trace.model_calls.length}）</h4>
                  {trace.model_calls.length > 0 ? (
                    <div className="v3-obs-chart-wrap">
                      <table className="v3-obs-data-table">
                        <thead>
                          <tr>
                            <th>节点</th>
                            <th>模型</th>
                            <th>计费状态</th>
                            <th>Token（入/出）</th>
                            <th>费用</th>
                            <th>耗时</th>
                            <th>结果</th>
                          </tr>
                        </thead>
                        <tbody>
                          {trace.model_calls.map((mc) => (
                            <tr key={mc.id}>
                              <td>{mc.node_name}</td>
                              <td>
                                {mc.provider}/{mc.model_name}
                                {mc.prompt_version ? ` (${mc.prompt_version})` : ""}
                              </td>
                              <td>{mc.billing_status}</td>
                              <td>
                                {mc.prompt_tokens} / {mc.completion_tokens}
                              </td>
                              <td>{mc.cost ?? "-"}</td>
                              <td>{fmtDuration(mc.duration_ms)}</td>
                              <td>
                                {mc.result_category}
                                {mc.error_code ? ` (${mc.error_code})` : ""}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  ) : (
                    <p className="v3-ws-empty">暂无模型调用记录。</p>
                  )}
                </div>

                <div>
                  <h4>工具调用记录（{trace.tool_calls.length}）</h4>
                  {trace.tool_calls.length > 0 ? (
                    <div className="v3-obs-chart-wrap">
                      <table className="v3-obs-data-table">
                        <thead>
                          <tr>
                            <th>工具</th>
                            <th>契约版本</th>
                            <th>尝试</th>
                            <th>状态</th>
                            <th>耗时</th>
                            <th>错误分类</th>
                          </tr>
                        </thead>
                        <tbody>
                          {trace.tool_calls.map((tc) => (
                            <tr key={tc.id}>
                              <td>{tc.tool_name}</td>
                              <td>{tc.tool_contract_version}</td>
                              <td>#{tc.attempt_no}</td>
                              <td>{tc.status}</td>
                              <td>{fmtDuration(tc.duration_ms)}</td>
                              <td>
                                {tc.error_class || tc.error_code || "-"}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  ) : (
                    <p className="v3-ws-empty">暂无工具调用记录。</p>
                  )}
                </div>
              </div>
            ) : (
              <p className="v3-ws-empty">
                请从左侧任务列表中选择一条任务，查看其编号步骤时间线与调用明细。
              </p>
            )}
          </section>
        </div>
      </main>
    </>
  );
}
