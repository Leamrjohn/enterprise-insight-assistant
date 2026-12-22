/** Batch 6: Platform Observability 4-tab console (#/platform/*, is_platform_admin only). */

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
  EvalPassRateChart,
  HorizontalBarChart,
} from "../components/ObservabilityCharts";
import { navigate, type ParsedRoute } from "../router";
import type {
  LangfuseObservation,
  LangfuseStatus,
  LangfuseTraceDetail,
  LangfuseTraceList,
  PlatformCompanies,
  PlatformEvalRun,
  PlatformOverview,
} from "../types";

type PlatformTab = "overview" | "companies" | "evals" | "langfuse";
type DaysWindow = "all" | 7 | 30;

export interface WaterfallRow {
  obs: LangfuseObservation;
  depth: number;
  leftPct: number;
  widthPct: number;
}

/** Strict URL validation for external Langfuse links: allows only http: and https:. */
export function isSafeHttpUrl(url: string | null | undefined): url is string {
  if (!url) return false;
  try {
    const parsed = new URL(url);
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

/** Map platform & Langfuse API failures to clear, isolated Chinese messages. */
export function formatPlatformError(
  reason: unknown,
  scope: "platform" | "langfuse",
): string {
  if (reason instanceof ApiError) {
    if (scope === "langfuse") {
      if (reason.status === 504) {
        return "Langfuse 服务不可达（连接超时或网络异常），请检查 Langfuse 服务后重试。";
      }
      if (reason.status === 502) {
        if (reason.message.includes("auth")) {
          return "Langfuse 密钥错误或鉴权失败，请检查后端 LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY。";
        }
        return "Langfuse 密钥错误或上游服务异常（HTTP 502），请检查 Langfuse 凭据与运行状态。";
      }
      if (reason.status === 503) {
        if (reason.message.includes("langfuse_not_configured")) {
          return "Langfuse 尚未配置，请先在后端设置 LANGFUSE_HOST 与密钥。";
        }
        return "平台观测不可用（可能尚未执行数据库迁移）。";
      }
      if (reason.status === 500) {
        return "平台观测不可用（可能尚未执行数据库迁移）。";
      }
      if (reason.status === 404) {
        return "未找到该条 Langfuse 追踪记录。";
      }
    } else if (reason.status === 500 || reason.status === 503) {
      return "平台观测不可用（可能尚未执行数据库迁移）。";
    }
    return reason.message;
  }
  return reason instanceof Error ? reason.message : "加载失败，请稍后重试。";
}

/** Build depth-ordered waterfall rows with NaN-free relative offsets/widths. */
export function buildLangfuseWaterfall(
  observations: LangfuseObservation[],
  traceLatencyMs: number | null,
): WaterfallRow[] {
  if (observations.length === 0) return [];

  const byId = new Map<string, LangfuseObservation>();
  const children = new Map<string | null, LangfuseObservation[]>();
  for (const obs of observations) {
    byId.set(obs.id, obs);
  }
  for (const obs of observations) {
    const parentKey =
      obs.parent_observation_id && byId.has(obs.parent_observation_id)
        ? obs.parent_observation_id
        : null;
    const list = children.get(parentKey) ?? [];
    list.push(obs);
    children.set(parentKey, list);
  }

  const ordered: Array<{ obs: LangfuseObservation; depth: number }> = [];
  const visited = new Set<string>();
  function visit(parentId: string | null, depth: number) {
    const nodes = children.get(parentId) ?? [];
    for (const node of nodes) {
      if (visited.has(node.id)) continue;
      visited.add(node.id);
      ordered.push({ obs: node, depth });
      visit(node.id, Math.min(depth + 1, 8));
    }
  }
  visit(null, 0);
  // Append any cyclic orphans safely.
  for (const obs of observations) {
    if (!visited.has(obs.id)) {
      visited.add(obs.id);
      ordered.push({ obs, depth: 0 });
    }
  }

  const parseMs = (iso: string | null): number | null => {
    if (!iso) return null;
    const ts = Date.parse(iso);
    return Number.isFinite(ts) ? ts : null;
  };

  let minStart = Number.POSITIVE_INFINITY;
  let maxEnd = Number.NEGATIVE_INFINITY;
  for (const { obs } of ordered) {
    const s = parseMs(obs.start_time);
    const e = parseMs(obs.end_time);
    if (s !== null) {
      minStart = Math.min(minStart, s);
      const inferredEnd =
        e !== null
          ? e
          : obs.latency_ms !== null && Number.isFinite(obs.latency_ms)
            ? s + Math.max(0, obs.latency_ms)
            : s;
      maxEnd = Math.max(maxEnd, inferredEnd);
    }
  }

  const spanWindowMs =
    Number.isFinite(minStart) && Number.isFinite(maxEnd) && maxEnd > minStart
      ? maxEnd - minStart
      : traceLatencyMs && Number.isFinite(traceLatencyMs) && traceLatencyMs > 0
        ? traceLatencyMs
        : 0;

  return ordered.map(({ obs, depth }) => {
    const s = parseMs(obs.start_time);
    const e = parseMs(obs.end_time);
    const dur =
      obs.latency_ms !== null && Number.isFinite(obs.latency_ms) && obs.latency_ms >= 0
        ? obs.latency_ms
        : s !== null && e !== null && e >= s
          ? e - s
          : 0;

    if (spanWindowMs <= 0) {
      return { obs, depth, leftPct: 0, widthPct: dur > 0 ? 100 : 0 };
    }
    const offsetMs =
      s !== null && Number.isFinite(minStart) ? Math.max(0, s - minStart) : 0;
    const leftPct = Math.max(0, Math.min(98, (offsetMs / spanWindowMs) * 100));
    const rawWidth = dur > 0 ? (dur / spanWindowMs) * 100 : 2;
    const widthPct = Math.max(2, Math.min(100 - leftPct, rawWidth));
    return { obs, depth, leftPct, widthPct };
  });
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

function fmtDuration(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || !Number.isFinite(ms)) return "暂无";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  return `${(ms / 1000).toFixed(2)} s`;
}

function fmtPct(rate: number): string {
  if (!Number.isFinite(rate)) return "0%";
  return `${Math.round(Math.max(0, Math.min(1, rate)) * 100)}%`;
}

function tabFromPath(path: string): PlatformTab {
  if (path === "/platform/companies") return "companies";
  if (path === "/platform/evals") return "evals";
  if (path === "/platform/langfuse") return "langfuse";
  return "overview";
}

export function PlatformObservabilityPage({
  api,
  route,
  onUnauthorized,
}: {
  api: ApiClient;
  route: ParsedRoute;
  onUnauthorized?: () => void;
}) {
  const tab = tabFromPath(route.path);

  // Overview state
  const [overview, setOverview] = useState<PlatformOverview | null>(null);
  const [overviewLoading, setOverviewLoading] = useState(false);

  // Companies state
  const [companyDays, setCompanyDays] = useState<DaysWindow>(7);
  const [companies, setCompanies] = useState<PlatformCompanies | null>(null);
  const [companiesLoading, setCompaniesLoading] = useState(false);

  // Evals state
  const [evalRuns, setEvalRuns] = useState<PlatformEvalRun[]>([]);
  const [evalsLoading, setEvalsLoading] = useState(false);
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);

  // Langfuse state
  const [lfStatus, setLfStatus] = useState<LangfuseStatus | null>(null);
  const [lfLoading, setLfLoading] = useState(false);
  const [lfNameInput, setLfNameInput] = useState("");
  const [lfFromInput, setLfFromInput] = useState("");
  const [lfToInput, setLfToInput] = useState("");
  const [lfQuery, setLfQuery] = useState<{
    page: number;
    name?: string;
    fromTimestamp?: string;
    toTimestamp?: string;
  }>({ page: 1 });
  const [lfList, setLfList] = useState<LangfuseTraceList | null>(null);
  const [lfTracesLoading, setLfTracesLoading] = useState(false);
  const [lfDetail, setLfDetail] = useState<LangfuseTraceDetail | null>(null);
  const [lfDetailLoading, setLfDetailLoading] = useState(false);
  const [selectedTraceId, setSelectedTraceId] = useState<string | null>(null);

  // Error strictly isolated inside platform page
  const [tabError, setTabError] = useState("");

  const activeAbortRef = useRef<AbortController | null>(null);
  const traceDetailAbortRef = useRef<AbortController | null>(null);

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

  const loadOverview = useCallback(async () => {
    activeAbortRef.current?.abort();
    const controller = new AbortController();
    activeAbortRef.current = controller;
    setOverviewLoading(true);
    setTabError("");
    try {
      const data = await api.platformOverview(controller.signal);
      if (!controller.signal.aborted) setOverview(data);
    } catch (reason) {
      if (controller.signal.aborted || isAbortError(reason)) return;
      if (handleAuth(reason)) return;
      setTabError(formatPlatformError(reason, "platform"));
    } finally {
      if (activeAbortRef.current === controller) setOverviewLoading(false);
    }
  }, [api, handleAuth]);

  const loadCompanies = useCallback(
    async (win: DaysWindow) => {
      activeAbortRef.current?.abort();
      const controller = new AbortController();
      activeAbortRef.current = controller;
      setCompaniesLoading(true);
      setTabError("");
      try {
        const data = await api.platformCompanies(
          win === "all" ? undefined : win,
          controller.signal,
        );
        if (!controller.signal.aborted) setCompanies(data);
      } catch (reason) {
        if (controller.signal.aborted || isAbortError(reason)) return;
        if (handleAuth(reason)) return;
        setTabError(formatPlatformError(reason, "platform"));
      } finally {
        if (activeAbortRef.current === controller) setCompaniesLoading(false);
      }
    },
    [api, handleAuth],
  );

  const loadEvals = useCallback(async () => {
    activeAbortRef.current?.abort();
    const controller = new AbortController();
    activeAbortRef.current = controller;
    setEvalsLoading(true);
    setTabError("");
    try {
      const data = await api.platformEvals(20, controller.signal);
      if (controller.signal.aborted) return;
      setEvalRuns(data.items);
      setSelectedRunId((cur) =>
        cur && data.items.some((r) => r.run_id === cur)
          ? cur
          : (data.items[0]?.run_id ?? null),
      );
    } catch (reason) {
      if (controller.signal.aborted || isAbortError(reason)) return;
      if (handleAuth(reason)) return;
      setTabError(formatPlatformError(reason, "platform"));
    } finally {
      if (activeAbortRef.current === controller) setEvalsLoading(false);
    }
  }, [api, handleAuth]);

  const loadLangfuseTraces = useCallback(
    async (
      query: {
        page: number;
        name?: string;
        fromTimestamp?: string;
        toTimestamp?: string;
      },
      signal: AbortSignal,
    ) => {
      setLfTracesLoading(true);
      try {
        const data = await api.langfuseTraces(
          { ...query, limit: 20 },
          signal,
        );
        if (!signal.aborted) setLfList(data);
      } catch (reason) {
        if (signal.aborted || isAbortError(reason)) return;
        if (handleAuth(reason)) return;
        setTabError(formatPlatformError(reason, "langfuse"));
      } finally {
        if (!signal.aborted) setLfTracesLoading(false);
      }
    },
    [api, handleAuth],
  );

  const loadLangfuse = useCallback(
    async (query: {
      page: number;
      name?: string;
      fromTimestamp?: string;
      toTimestamp?: string;
    }) => {
      activeAbortRef.current?.abort();
      const controller = new AbortController();
      activeAbortRef.current = controller;
      setLfLoading(true);
      setTabError("");
      try {
        const status = await api.langfuseStatus(controller.signal);
        if (controller.signal.aborted) return;
        setLfStatus(status);
        if (status.status === "ok") {
          await loadLangfuseTraces(query, controller.signal);
        } else {
          setLfList(null);
          setLfDetail(null);
        }
      } catch (reason) {
        if (controller.signal.aborted || isAbortError(reason)) return;
        if (handleAuth(reason)) return;
        setTabError(formatPlatformError(reason, "langfuse"));
      } finally {
        if (activeAbortRef.current === controller) setLfLoading(false);
      }
    },
    [api, handleAuth, loadLangfuseTraces],
  );

  const loadLangfuseDetail = useCallback(
    async (traceId: string) => {
      traceDetailAbortRef.current?.abort();
      const controller = new AbortController();
      traceDetailAbortRef.current = controller;
      setSelectedTraceId(traceId);
      setLfDetailLoading(true);
      setLfDetail(null);
      setTabError("");
      try {
        const detail = await api.langfuseTraceDetail(traceId, controller.signal);
        if (!controller.signal.aborted) setLfDetail(detail);
      } catch (reason) {
        if (controller.signal.aborted || isAbortError(reason)) return;
        if (handleAuth(reason)) return;
        setTabError(formatPlatformError(reason, "langfuse"));
      } finally {
        if (traceDetailAbortRef.current === controller) {
          setLfDetailLoading(false);
        }
      }
    },
    [api, handleAuth],
  );

  useEffect(() => {
    setTabError("");
    if (tab === "overview") void loadOverview();
    else if (tab === "companies") void loadCompanies(companyDays);
    else if (tab === "evals") void loadEvals();
    else if (tab === "langfuse") void loadLangfuse(lfQuery);
    return () => {
      activeAbortRef.current?.abort();
      traceDetailAbortRef.current?.abort();
    };
  }, [
    tab,
    companyDays,
    lfQuery,
    loadOverview,
    loadCompanies,
    loadEvals,
    loadLangfuse,
  ]);

  function handleTabSelect(next: PlatformTab) {
    navigate(`#/platform/${next}`);
  }

  function handleLangfuseSearch(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setTabError("");
    const fromIso = lfFromInput ? new Date(lfFromInput).toISOString() : undefined;
    const toIso = lfToInput ? new Date(lfToInput).toISOString() : undefined;
    if (fromIso && toIso && new Date(fromIso) >= new Date(toIso)) {
      setTabError("开始时间必须早于结束时间。");
      return;
    }
    setLfQuery({
      page: 1,
      name: lfNameInput.trim() || undefined,
      fromTimestamp: fromIso,
      toTimestamp: toIso,
    });
  }

  const companyBars = useMemo(
    () =>
      (companies?.items ?? []).map((c) => ({
        label: c.company_name,
        value: c.total_tasks,
        displayValue: `${c.total_tasks} 任务（${fmtPct(c.completion_rate)}）`,
      })),
    [companies],
  );

  const evalTrendPoints = useMemo(
    () =>
      [...evalRuns].reverse().map((run) => ({
        label: run.run_id,
        passRate: run.pass_rate,
        passed: run.passed_cases,
        total: run.total_cases,
        meta: `${run.dataset_name}@${run.dataset_version}`,
      })),
    [evalRuns],
  );

  const selectedEvalRun = useMemo(
    () =>
      evalRuns.find((r) => r.run_id === selectedRunId) ?? evalRuns[0] ?? null,
    [evalRuns, selectedRunId],
  );

  const evalGroupBars = useMemo(
    () =>
      (selectedEvalRun?.by_group ?? []).map((g) => ({
        label: `${g.split} / ${g.group_name}`,
        value: Math.round(Math.max(0, Math.min(1, g.pass_rate)) * 100),
        displayValue: `${fmtPct(g.pass_rate)}（${g.passed_scores}/${g.total_scores}）`,
      })),
    [selectedEvalRun],
  );

  const waterfallRows = useMemo(
    () =>
      lfDetail
        ? buildLangfuseWaterfall(lfDetail.observations, lfDetail.latency_ms)
        : [],
    [lfDetail],
  );

  return (
    <>
      <ModuleBanner
        eyebrow="平台运维"
        title="平台观测"
        subtitle="全局健康心跳、跨公司聚合指标、离线评测趋势与脱敏 Langfuse 追踪（仅平台管理员可见）。"
        variant="observability"
        action={
          <button
            type="button"
            className="v3-btn-white"
            onClick={() => {
              if (tab === "overview") void loadOverview();
              else if (tab === "companies") void loadCompanies(companyDays);
              else if (tab === "evals") void loadEvals();
              else void loadLangfuse(lfQuery);
            }}
          >
            刷新当前视图
            <span className="v3-btn-white-arrow" aria-hidden="true">
              ↻
            </span>
          </button>
        }
      />

      <main className="v3-ws-container">
        <div className="v3-ws-tabs" role="tablist" aria-label="平台观测分区">
          {(
            [
              ["overview", "平台概览"],
              ["companies", "公司对比"],
              ["evals", "评测趋势"],
              ["langfuse", "Langfuse 追踪"],
            ] as Array<[PlatformTab, string]>
          ).map(([key, label]) => (
            <button
              key={key}
              type="button"
              role="tab"
              aria-selected={tab === key}
              className={tab === key ? "v3-btn-primary" : "v3-btn-secondary"}
              onClick={() => handleTabSelect(key)}
            >
              {label}
            </button>
          ))}
        </div>

        {tabError && (
          <p className="v3-alert-error" role="alert">
            {tabError}
          </p>
        )}

        {tab === "overview" && (
          <div className="v3-ws-stack">
            <section className="v3-obs-kpi-grid" aria-label="平台核心告警计数">
              <article className="v3-obs-kpi-card">
                <span className="v3-obs-kpi-label">过期执行租约</span>
                <strong className="v3-obs-kpi-value">
                  {overviewLoading && !overview
                    ? "…"
                    : (overview?.leases_expired ?? 0)}
                </strong>
                <p className="v3-obs-kpi-sub">需关注 Worker 续租健康</p>
              </article>
              <article className="v3-obs-kpi-card">
                <span className="v3-obs-kpi-label">滞留任务数</span>
                <strong className="v3-obs-kpi-value">
                  {overviewLoading && !overview
                    ? "…"
                    : (overview?.tasks_stranded ?? 0)}
                </strong>
                <p className="v3-obs-kpi-sub">等待恢复或重派的任务</p>
              </article>
              <article className="v3-obs-kpi-card">
                <span className="v3-obs-kpi-label">超期计费预占</span>
                <strong className="v3-obs-kpi-value">
                  {overviewLoading && !overview
                    ? "…"
                    : (overview?.reserved_billing_stale ?? 0)}
                </strong>
                <p className="v3-obs-kpi-sub">尚未结算的陈旧预占记录</p>
              </article>
              <article className="v3-obs-kpi-card">
                <span className="v3-obs-kpi-label">Outbox 最老未领</span>
                <strong className="v3-obs-kpi-value">
                  {overviewLoading && !overview
                    ? "…"
                    : `${Math.round(overview?.outbox_oldest_age_seconds ?? 0)} s`}
                </strong>
                <p className="v3-obs-kpi-sub">出站事件队列最大延迟</p>
              </article>
            </section>

            <div className="v3-grid-2">
              <section className="v3-ws-card" aria-label="后台进程心跳">
                <div className="v3-ws-head">
                  <h3>后台进程心跳</h3>
                </div>
                <p className="v3-obs-info-banner" style={{ marginBottom: 14 }}>
                  API 容器未挂载心跳目录时显示为不可用，属正常现象，并非故障告警。
                </p>
                {overview?.heartbeats?.length ? (
                  <div className="v3-ws-list">
                    {overview.heartbeats.map((hb) => (
                      <article key={hb.process} className="v3-ws-item">
                        <div className="v3-ws-head" style={{ marginBottom: 0 }}>
                          <strong className="v3-mono">{hb.process}</strong>
                          <span
                            className={
                              hb.status === "ok"
                                ? "v3-ws-badge v3-ws-badge-ok"
                                : "v3-ws-badge"
                            }
                          >
                            {hb.status === "ok"
                              ? `正常（${Math.round(hb.age_seconds ?? 0)} 秒前）`
                              : "不可用"}
                          </span>
                        </div>
                      </article>
                    ))}
                  </div>
                ) : (
                  <p className="v3-ws-empty">暂无心跳状态数据。</p>
                )}
              </section>

              <section className="v3-ws-card" aria-label="队列与计费分布">
                <div className="v3-ws-head">
                  <h3>在途任务、Outbox 与计费分布</h3>
                </div>
                <div className="v3-ws-stack">
                  <div>
                    <h4>在途任务分布</h4>
                    {overview && Object.keys(overview.tasks_inflight).length > 0 ? (
                      <div className="v3-obs-kv-list">
                        {Object.entries(overview.tasks_inflight).map(([k, v]) => (
                          <span key={k} className="v3-obs-kv-pill">
                            {k}：{v}
                          </span>
                        ))}
                      </div>
                    ) : (
                      <p className="v3-ws-muted">当前无在途任务。</p>
                    )}
                  </div>

                  <div>
                    <h4>Outbox 未领事件</h4>
                    {overview && Object.keys(overview.outbox_unclaimed).length > 0 ? (
                      <div className="v3-obs-kv-list">
                        {Object.entries(overview.outbox_unclaimed).map(([k, v]) => (
                          <span key={k} className="v3-obs-kv-pill">
                            {k}：{v}
                          </span>
                        ))}
                      </div>
                    ) : (
                      <p className="v3-ws-muted">当前无未领 Outbox 事件。</p>
                    )}
                  </div>

                  <div>
                    <h4>模型计费记录状态</h4>
                    {overview && Object.keys(overview.billing_records).length > 0 ? (
                      <div className="v3-obs-kv-list">
                        {Object.entries(overview.billing_records).map(([k, v]) => (
                          <span key={k} className="v3-obs-kv-pill">
                            {k}：{v}
                          </span>
                        ))}
                      </div>
                    ) : (
                      <p className="v3-ws-muted">暂无计费记录。</p>
                    )}
                  </div>
                </div>
              </section>
            </div>

            <section className="v3-ws-card" aria-label="Grafana 与 Prometheus 运维说明">
              <div className="v3-ws-head">
                <h3>Grafana 与 Prometheus 指标接入说明</h3>
              </div>
              <p className="v3-ws-muted" style={{ margin: 0 }}>
                平台时序监控与告警规则由内网 Prometheus 抓取后端指标导出器（`metrics_exporter` / `/metrics`）并在独立 Grafana 实例展示，本页不嵌套外部 iframe 以避免跨站鉴权与凭证暴露风险。长周期资源曲线与告警历史请前往运维团队配置的 Grafana 面板查看。
              </p>
            </section>
          </div>
        )}

        {tab === "companies" && (
          <div className="v3-ws-stack">
            <div className="v3-ws-tabs" role="group" aria-label="公司对比时间窗口">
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
                  aria-pressed={companyDays === win}
                  className={
                    companyDays === win ? "v3-btn-primary" : "v3-btn-secondary"
                  }
                  onClick={() => setCompanyDays(win)}
                >
                  {label}
                </button>
              ))}
            </div>

            <section className="v3-ws-card" aria-label="跨公司聚合任务对比">
              <div className="v3-ws-head">
                <div>
                  <h3>跨公司任务量与完成率对比</h3>
                  <p className="v3-ws-muted" style={{ margin: "4px 0 0" }}>
                    仅展示脱敏聚合指标，绝不暴露任何公司的问题、SQL 或业务数据。
                  </p>
                </div>
              </div>
              {companiesLoading && !companies ? (
                <p className="v3-ws-empty">正在加载公司聚合指标…</p>
              ) : (
                <HorizontalBarChart
                  data={companyBars}
                  title="跨公司任务量对比"
                  emptyText="当前时间窗口内暂无公司任务数据。"
                  barColorVar="var(--v3-navy)"
                  valueColumnLabel="任务量与完成率"
                />
              )}
            </section>

            <section className="v3-ws-card" aria-label="公司对比明细表">
              <div className="v3-ws-head">
                <h3>公司聚合明细</h3>
              </div>
              {companies?.items?.length ? (
                <div className="v3-obs-chart-wrap">
                  <table className="v3-obs-data-table">
                    <thead>
                      <tr>
                        <th>公司</th>
                        <th>任务总数</th>
                        <th>完成 / 部分 / 未完成 / 失败 / 取消</th>
                        <th>完成率</th>
                        <th>P95 耗时</th>
                        <th>模型费用</th>
                      </tr>
                    </thead>
                    <tbody>
                      {companies.items.map((row) => (
                        <tr key={row.company_id}>
                          <td>
                            {row.company_name}（#{row.company_id}）
                          </td>
                          <td>{row.total_tasks}</td>
                          <td>
                            {row.completed_tasks} / {row.partial_tasks} /{" "}
                            {row.incomplete_tasks} /{" "}
                            {row.failed_tasks} / {row.cancelled_tasks}
                          </td>
                          <td>{fmtPct(row.completion_rate)}</td>
                          <td>{fmtDuration(row.duration_p95_ms)}</td>
                          <td>{row.model_cost}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : (
                <p className="v3-ws-empty">暂无公司聚合记录。</p>
              )}
            </section>
          </div>
        )}

        {tab === "evals" && (
          <div className="v3-ws-stack">
            <section className="v3-ws-card" aria-label="离线评测通过率趋势">
              <div className="v3-ws-head">
                <div>
                  <h3>离线评测通过率趋势</h3>
                  <p className="v3-ws-muted" style={{ margin: "4px 0 0" }}>
                    严格遵守 held-out 防泄漏约束：仅展示聚合通过率，不展示单题明细或内部 ID。
                  </p>
                </div>
              </div>
              {evalsLoading && evalRuns.length === 0 ? (
                <p className="v3-ws-empty">正在加载评测记录…</p>
              ) : (
                <EvalPassRateChart points={evalTrendPoints} />
              )}
            </section>

            <div className="v3-ws-split">
              <section className="v3-ws-card" aria-label="历史评测运行列表">
                <div className="v3-ws-head">
                  <h3>最近评测运行</h3>
                </div>
                {evalRuns.length > 0 ? (
                  <div className="v3-ws-list">
                    {evalRuns.map((run) => (
                      <article
                        key={run.run_id}
                        className={
                          selectedEvalRun?.run_id === run.run_id
                            ? "v3-ws-item v3-active"
                            : "v3-ws-item"
                        }
                      >
                        <button
                          type="button"
                          className="v3-ws-item-main"
                          onClick={() => setSelectedRunId(run.run_id)}
                        >
                          <div
                            className="v3-ws-head"
                            style={{ width: "100%", marginBottom: 0 }}
                          >
                            <strong className="v3-mono">{run.run_id}</strong>
                            <span className="v3-ws-badge v3-ws-badge-ok">
                              {fmtPct(run.pass_rate)}
                            </span>
                          </div>
                          <small>
                            {run.dataset_name}@{run.dataset_version} ·{" "}
                            {run.passed_cases}/{run.total_cases} 通过
                          </small>
                          <small className="v3-mono">
                            commit {run.git_commit.slice(0, 8)}
                            {run.git_dirty ? " (dirty)" : ""} · {run.status}
                          </small>
                          <small className="v3-tabular">
                            费用 {run.total_cost ?? "-"} ·{" "}
                            {fmtTime(run.started_at)}
                          </small>
                        </button>
                      </article>
                    ))}
                  </div>
                ) : (
                  <p className="v3-ws-empty">暂无离线评测记录。</p>
                )}
              </section>

              <section className="v3-ws-card" aria-label="单次运行分组聚合">
                <div className="v3-ws-head">
                  <h3>
                    {selectedEvalRun
                      ? `运行 ${selectedEvalRun.run_id} 聚合分布`
                      : "运行聚合分布"}
                  </h3>
                </div>
                {selectedEvalRun ? (
                  <div className="v3-ws-stack">
                    <div>
                      <h4>按 Split 聚合（含 held-out 仅聚合率）</h4>
                      {selectedEvalRun.by_split.length > 0 ? (
                        <table className="v3-obs-data-table">
                          <thead>
                            <tr>
                              <th>Split</th>
                              <th>通过 / 总评分</th>
                              <th>通过率</th>
                            </tr>
                          </thead>
                          <tbody>
                            {selectedEvalRun.by_split.map((sp) => (
                              <tr key={sp.split}>
                                <td>{sp.split}</td>
                                <td>
                                  {sp.passed_scores} / {sp.total_scores}
                                </td>
                                <td>{fmtPct(sp.pass_rate)}</td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      ) : (
                        <p className="v3-ws-empty">该次运行无 Split 汇总。</p>
                      )}
                    </div>

                    <div>
                      <h4>按评测分组通过率（0%～100%）</h4>
                      <HorizontalBarChart
                        data={evalGroupBars}
                        title="按评测分组通过率"
                        emptyText="该次运行无分组汇总。"
                        maxOverride={100}
                        barColorVar="var(--v3-success)"
                        valueColumnLabel="通过率"
                      />
                    </div>
                  </div>
                ) : (
                  <p className="v3-ws-empty">请选择左侧评测运行查看聚合分布。</p>
                )}
              </section>
            </div>
          </div>
        )}

        {tab === "langfuse" && (
          <div className="v3-ws-stack">
            {lfLoading && !lfStatus ? (
              <section className="v3-ws-card">
                <p className="v3-ws-empty">正在检查 Langfuse 代理状态…</p>
              </section>
            ) : lfStatus && lfStatus.status === "not_configured" ? (
              <section className="v3-ws-card" aria-label="Langfuse 未配置">
                <h3>Langfuse 追踪尚未配置</h3>
                <p className="v3-obs-info-banner" style={{ marginTop: 12 }}>
                  当前后端未配置 `LANGFUSE_HOST`、`LANGFUSE_PUBLIC_KEY` 与 `LANGFUSE_SECRET_KEY`，不影响正常业务分析。如需启用脱敏链路追踪，请在后端环境变量中完成配置后刷新。
                </p>
              </section>
            ) : lfStatus && lfStatus.status === "unreachable" ? (
              <section className="v3-ws-card" aria-label="Langfuse 服务不可达">
                <h3>Langfuse 服务不可达</h3>
                <p className="v3-obs-warn-banner" style={{ marginTop: 12 }}>
                  后端代理当前无法连接 Langfuse 服务，请检查网络与容器运行状态。
                </p>
                <div style={{ marginTop: 14 }}>
                  <button
                    type="button"
                    className="v3-btn-primary"
                    onClick={() => void loadLangfuse(lfQuery)}
                  >
                    重试连接
                  </button>
                </div>
              </section>
            ) : lfStatus && lfStatus.status === "auth_error" ? (
              <section className="v3-ws-card" aria-label="Langfuse 鉴权失败">
                <h3>Langfuse 密钥错误 / 鉴权失败</h3>
                <p className="v3-alert-error" role="alert" style={{ marginTop: 12 }}>
                  Langfuse 返回 401/403，请检查后端环境变量中的公钥与私钥配置是否正确。
                </p>
                <div style={{ marginTop: 14 }}>
                  <button
                    type="button"
                    className="v3-btn-primary"
                    onClick={() => void loadLangfuse(lfQuery)}
                  >
                    重新检查
                  </button>
                </div>
              </section>
            ) : lfStatus && lfStatus.status === "ok" ? (
              <>
                <section className="v3-ws-card" aria-label="Langfuse 追踪筛选">
                  <div className="v3-ws-head">
                    <div>
                      <h3>脱敏 Langfuse 追踪</h3>
                      <p className="v3-ws-muted" style={{ margin: "4px 0 0" }}>
                        后端已自动剔除 prompt 输入、模型输出与原始元数据，仅返回结构与耗时费用摘要。
                      </p>
                    </div>
                    {isSafeHttpUrl(lfStatus.ui_url) && (
                      <a
                        className="v3-btn-secondary"
                        href={lfStatus.ui_url}
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        在 Langfuse 打开
                      </a>
                    )}
                  </div>

                  <form
                    className="v3-obs-filters"
                    onSubmit={handleLangfuseSearch}
                  >
                    <label className="v3-field">
                      追踪名称
                      <input
                        className="v3-input"
                        maxLength={200}
                        placeholder="按名称筛选（最多 200 字）"
                        value={lfNameInput}
                        onChange={(e) => setLfNameInput(e.target.value)}
                      />
                    </label>
                    <label className="v3-field">
                      开始时间
                      <input
                        className="v3-input"
                        type="datetime-local"
                        value={lfFromInput}
                        onChange={(e) => setLfFromInput(e.target.value)}
                      />
                    </label>
                    <label className="v3-field">
                      结束时间
                      <input
                        className="v3-input"
                        type="datetime-local"
                        value={lfToInput}
                        onChange={(e) => setLfToInput(e.target.value)}
                      />
                    </label>
                    <div className="v3-cta-row">
                      <button type="submit" className="v3-btn-primary">
                        查询追踪
                      </button>
                    </div>
                  </form>
                </section>

                <div className="v3-ws-split">
                  <section className="v3-ws-card" aria-label="Langfuse 追踪列表">
                    <div className="v3-ws-head">
                      <h3>追踪列表</h3>
                      <span className="v3-ws-muted v3-tabular">
                        第 {lfList?.page ?? lfQuery.page} 页
                        {lfList?.total_pages
                          ? ` / 共 ${lfList.total_pages} 页`
                          : ""}
                      </span>
                    </div>

                    {lfTracesLoading ? (
                      <p className="v3-ws-empty">正在读取 Langfuse 追踪…</p>
                    ) : lfList?.items?.length ? (
                      <div className="v3-ws-list">
                        {lfList.items.map((item) => (
                          <article
                            key={item.id}
                            className={
                              selectedTraceId === item.id
                                ? "v3-ws-item v3-active"
                                : "v3-ws-item"
                            }
                          >
                            <button
                              type="button"
                              className="v3-ws-item-main"
                              onClick={() => void loadLangfuseDetail(item.id)}
                            >
                              <div
                                className="v3-ws-head"
                                style={{ width: "100%", marginBottom: 0 }}
                              >
                                <strong>{item.name || item.id}</strong>
                                {item.level && (
                                  <span className="v3-ws-badge">
                                    {item.level}
                                  </span>
                                )}
                              </div>
                              <small className="v3-mono">{item.id}</small>
                              <small className="v3-tabular">
                                耗时 {fmtDuration(item.latency_ms)} · Tokens{" "}
                                {item.total_tokens ?? "-"} · 费用{" "}
                                {item.total_cost !== null
                                  ? item.total_cost.toFixed(6)
                                  : "-"}
                              </small>
                              <small className="v3-tabular">
                                {fmtTime(item.timestamp)}
                              </small>
                            </button>
                          </article>
                        ))}

                        <div className="v3-cta-row" style={{ marginTop: 6 }}>
                          <button
                            type="button"
                            className="v3-btn-secondary"
                            disabled={lfQuery.page <= 1}
                            onClick={() =>
                              setLfQuery((q) => ({
                                ...q,
                                page: Math.max(1, q.page - 1),
                              }))
                            }
                          >
                            上一页
                          </button>
                          <button
                            type="button"
                            className="v3-btn-secondary"
                            disabled={
                              lfList.total_pages !== null
                                ? lfQuery.page >= lfList.total_pages
                                : lfList.items.length < lfList.limit
                            }
                            onClick={() =>
                              setLfQuery((q) => ({ ...q, page: q.page + 1 }))
                            }
                          >
                            下一页
                          </button>
                        </div>
                      </div>
                    ) : (
                      <p className="v3-ws-empty">暂无匹配的追踪记录。</p>
                    )}
                  </section>

                  <section className="v3-ws-card" aria-label="Langfuse Span 瀑布图">
                    <div className="v3-ws-head">
                      <div>
                        <h3>Span 树与耗时瀑布图</h3>
                        <p className="v3-ws-muted" style={{ margin: "4px 0 0" }}>
                          按父子层级缩进并按相对时间轴展示耗时占比。
                        </p>
                      </div>
                      {isSafeHttpUrl(lfDetail?.ui_url) && (
                        <a
                          className="v3-btn-secondary"
                          href={lfDetail.ui_url}
                          target="_blank"
                          rel="noopener noreferrer"
                        >
                          在 Langfuse 打开此追踪
                        </a>
                      )}
                    </div>

                    {lfDetailLoading ? (
                      <p className="v3-ws-empty">正在加载 Span 详情…</p>
                    ) : lfDetail ? (
                      <div className="v3-ws-stack">
                        <dl className="v3-dl">
                          <div>
                            <dt>Trace ID</dt>
                            <dd className="v3-mono">{lfDetail.id}</dd>
                          </div>
                          <div>
                            <dt>总耗时 / Tokens / 费用</dt>
                            <dd className="v3-tabular">
                              {fmtDuration(lfDetail.latency_ms)} ·{" "}
                              {lfDetail.total_tokens ?? "-"} ·{" "}
                              {lfDetail.total_cost !== null
                                ? lfDetail.total_cost.toFixed(6)
                                : "-"}
                            </dd>
                          </div>
                        </dl>

                        {waterfallRows.length > 0 ? (
                          <div className="v3-obs-waterfall">
                            {waterfallRows.map(
                              ({ obs, depth, leftPct, widthPct }) => (
                                <div key={obs.id} className="v3-obs-span-row">
                                  <div style={{ paddingLeft: depth * 14 }}>
                                    <strong>{obs.name || obs.id}</strong>
                                    <div className="v3-ws-muted">
                                      {obs.type || "SPAN"}
                                      {obs.model ? ` · ${obs.model}` : ""}
                                      {obs.total_tokens !== null
                                        ? ` · ${obs.total_tokens} tok`
                                        : ""}
                                    </div>
                                  </div>
                                  <div
                                    className="v3-obs-span-track"
                                    aria-label={`${obs.name || obs.id} 相对耗时条`}
                                  >
                                    <div
                                      className={
                                        obs.level === "ERROR"
                                          ? "v3-obs-span-bar v3-obs-span-err"
                                          : obs.type === "GENERATION"
                                            ? "v3-obs-span-bar v3-obs-span-gen"
                                            : "v3-obs-span-bar"
                                      }
                                      style={{
                                        left: `${leftPct.toFixed(1)}%`,
                                        width: `${widthPct.toFixed(1)}%`,
                                      }}
                                    />
                                  </div>
                                  <span
                                    className="v3-tabular"
                                    style={{ textAlign: "right" }}
                                  >
                                    {fmtDuration(obs.latency_ms)}
                                  </span>
                                </div>
                              ),
                            )}
                          </div>
                        ) : (
                          <p className="v3-ws-empty">
                            该追踪暂无 Span / Generation 明细。
                          </p>
                        )}
                      </div>
                    ) : (
                      <p className="v3-ws-empty">
                        请从左侧选择一条追踪，查看其脱敏 Span 树与耗时瀑布图。
                      </p>
                    )}
                  </section>
                </div>
              </>
            ) : null}
          </div>
        )}
      </main>
    </>
  );
}
