// @vitest-environment jsdom
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiClient, ApiError } from "./api";
import {
  DailyTrendChart,
  EvalPassRateChart,
  HorizontalBarChart,
  StatusDonutChart,
  clampPercent,
  niceIntegerMax,
} from "./components/ObservabilityCharts";
import {
  CompanyObservabilityPage,
  TASK_STATUS_OPTIONS,
} from "./pages/CompanyObservabilityPage";
import {
  PlatformObservabilityPage,
  buildLangfuseWaterfall,
  formatPlatformError,
  isSafeHttpUrl,
} from "./pages/PlatformObservabilityPage";
import { parseHash } from "./router";
import type {
  DataSource,
  LangfuseObservation,
  PlatformOverview,
  TaskMetrics,
  TaskTrace,
} from "./types";

function makeMetrics(overrides: Partial<TaskMetrics> = {}): TaskMetrics {
  return {
    total_tasks: 12,
    terminal_tasks: 10,
    completed_tasks: 7,
    partial_tasks: 1,
    incomplete_tasks: 0,
    failed_tasks: 1,
    cancelled_tasks: 1,
    completion_rate: 0.7,
    partial_rate: 0.1,
    retry_count: 2,
    duration_p50_ms: 1200,
    duration_p95_ms: 4800,
    model_calls: 24,
    model_tokens: 18500,
    model_cost: "0.420000",
    rag_sufficient_rate: 0.85,
    citation_failure_rate: 0.05,
    daily: [
      {
        date: "2026-12-10",
        total_tasks: 0,
        completed_tasks: 0,
        partial_tasks: 0,
        incomplete_tasks: 0,
        failed_tasks: 0,
        cancelled_tasks: 0,
        completion_rate: 0,
      },
      {
        date: "2026-12-11",
        total_tasks: 5,
        completed_tasks: 4,
        partial_tasks: 0,
        incomplete_tasks: 0,
        failed_tasks: 1,
        cancelled_tasks: 0,
        completion_rate: 0.8,
      },
    ],
    failure_reasons: [{ reason: "sql_timeout", count: 2 }],
    ...overrides,
  };
}

function makeSource(): DataSource {
  return {
    id: 101,
    name: "华东经营库",
    dialect: "postgresql",
    connection_id: 1,
    connection_name: "pg-ro",
    status: "ready",
    last_error: null,
    active_schema_snapshot_id: 9,
  };
}

function makeOverview(overrides: Partial<PlatformOverview> = {}): PlatformOverview {
  return {
    heartbeats: [
      { process: "worker", age_seconds: 12.4, status: "ok" },
      { process: "outbox_dispatcher", age_seconds: null, status: "unavailable" },
    ],
    tasks_inflight: { running: 2 },
    outbox_unclaimed: { task_created: 1 },
    outbox_oldest_age_seconds: 15.2,
    leases_expired: 0,
    tasks_stranded: 0,
    billing_records: { settled: 40, reserved: 2 },
    reserved_billing_stale: 0,
    ...overrides,
  };
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("Batch 6: Zero-dependency SVG charts", () => {
  it("handles empty, all-zero, single-point, and multi-point data without NaN and provides accessible tables + --v3-* colors", () => {
    expect(niceIntegerMax(0)).toBe(4);
    expect(niceIntegerMax(9)).toBe(12);
    expect(clampPercent(1.5)).toBe(100);
    expect(clampPercent(-0.2)).toBe(0);
    expect(clampPercent(Number.NaN)).toBe(0);

    // Empty state
    const { rerender, container } = render(<DailyTrendChart data={[]} />);
    expect(screen.getByText(/暂无按天趋势数据/)).toBeTruthy();

    // All-zero daily tasks: bar height = 0, no NaN, role="img", expandable table
    rerender(
      <DailyTrendChart
        data={[
          {
            date: "2026-12-10",
            total_tasks: 0,
            completed_tasks: 0,
            partial_tasks: 0,
            incomplete_tasks: 0,
            failed_tasks: 0,
            cancelled_tasks: 0,
            completion_rate: 0,
          },
        ]}
      />,
    );
    const svg = container.querySelector("svg")!;
    expect(svg.getAttribute("role")).toBe("img");
    expect(svg.getAttribute("aria-label")).toContain("共 1 天数据");
    expect(svg.outerHTML).not.toContain("NaN");
    expect(svg.querySelector("rect")?.getAttribute("height")).toBe("0");
    // Colors strictly use var(--v3-*)
    expect(svg.querySelector("rect")?.getAttribute("fill")).toMatch(/^var\(--v3-/);
    expect(container.querySelector("details table")).toBeTruthy();

    // StatusDonutChart: text legend with counts & percentages
    cleanup();
    const donut = render(
      <StatusDonutChart
        segments={[
          { label: "已完成", value: 3, colorVar: "var(--v3-success)" },
          { label: "处理失败", value: 1, colorVar: "var(--v3-danger)" },
        ]}
      />,
    );
    expect(donut.container.querySelector("svg")?.getAttribute("role")).toBe("img");
    expect(donut.container.querySelector("svg")?.outerHTML).not.toContain("NaN");
    expect(donut.getByText("3（75%）")).toBeTruthy();
    expect(donut.getByText("1（25%）")).toBeTruthy();

    // Single-point EvalPassRateChart & HorizontalBarChart
    cleanup();
    const evalChart = render(
      <EvalPassRateChart
        points={[{ label: "run-1", passRate: 0.9, passed: 9, total: 10 }]}
      />,
    );
    expect(evalChart.container.querySelector("svg")?.outerHTML).not.toContain("NaN");

    cleanup();
    const barChart = render(
      <HorizontalBarChart
        title="测试分布"
        data={[{ label: "err_a", value: 0 }, { label: "err_b", value: 3 }]}
      />,
    );
    expect(barChart.container.querySelector("svg")?.outerHTML).not.toContain("NaN");
  });
});

describe("Batch 6: CompanyObservabilityPage", () => {
  it("switches 7/30/all windows (all omits days), enforces 9 status filters & since<until, paginates cursor, and renders truncated trace without trace_context", async () => {
    const user = userEvent.setup();
    const api = new ApiClient("tok");
    const metricsSpy = vi.spyOn(api, "taskMetrics").mockResolvedValue(makeMetrics());
    const tasksSpy = vi
      .spyOn(api, "observabilityTasks")
      .mockResolvedValueOnce({
        items: [
          {
            id: 501,
            conversation_id: 9,
            data_source_id: 101,
            data_source_name: "华东经营库",
            status: "completed",
            stage: "done",
            error_type: null,
            attempt_count: 1,
            duration_ms: 1450,
            model_calls: 2,
            model_tokens: 1800,
            model_cost: "0.021000",
            created_at: "2026-12-11T08:00:00Z",
            started_at: "2026-12-11T08:00:01Z",
            completed_at: "2026-12-11T08:00:02Z",
          },
        ],
        next_cursor: 500,
        has_more: true,
      })
      .mockResolvedValueOnce({
        items: [
          {
            id: 499,
            conversation_id: 8,
            data_source_id: 101,
            data_source_name: "华东经营库",
            status: "failed",
            stage: "data",
            error_type: "sql_timeout",
            attempt_count: 2,
            duration_ms: 3200,
            model_calls: 1,
            model_tokens: 900,
            model_cost: "0.010000",
            created_at: "2026-12-10T08:00:00Z",
            started_at: null,
            completed_at: null,
          },
        ],
        next_cursor: null,
        has_more: false,
      });

    const tracePayload: TaskTrace = {
      task: {
        id: 501,
        conversation_id: 9,
        data_source_id: 101,
        data_source_name: "华东经营库",
        status: "completed",
        stage: "done",
        error_type: null,
        attempt_count: 1,
        duration_ms: 1450,
        model_calls: 2,
        model_tokens: 1800,
        model_cost: "0.021000",
        created_at: "2026-12-11T08:00:00Z",
        started_at: "2026-12-11T08:00:01Z",
        completed_at: "2026-12-11T08:00:02Z",
      },
      events: [
        {
          id: 1,
          execution_attempt_id: 10,
          sequence: 1,
          event_type: "node_finished",
          node_name: "planner",
          tool_name: null,
          status: "ok",
          error_code: null,
          duration_ms: 320,
          created_at: "2026-12-11T08:00:01Z",
        },
      ],
      model_calls: [
        {
          id: 2,
          execution_attempt_id: 10,
          node_name: "planner",
          provider: "openai",
          model_name: "gpt-4o-mini",
          prompt_version: "v2",
          billing_status: "settled",
          prompt_tokens: 500,
          completion_tokens: 120,
          cost: "0.012000",
          duration_ms: 300,
          result_category: "success",
          error_code: null,
          created_at: "2026-12-11T08:00:01Z",
        },
      ],
      tool_calls: [
        {
          id: 3,
          execution_attempt_id: 10,
          tool_name: "run_sql",
          tool_contract_version: "1.0",
          status: "ok",
          error_code: null,
          error_class: null,
          attempt_no: 1,
          duration_ms: 180,
          created_at: "2026-12-11T08:00:01Z",
        },
      ],
      truncated: true,
    };
    const traceSpy = vi
      .spyOn(api, "observabilityTaskTrace")
      .mockResolvedValue(tracePayload);

    render(<CompanyObservabilityPage api={api} sources={[makeSource()]} />);

    await waitFor(() => {
      expect(metricsSpy).toHaveBeenCalledWith(7, expect.any(AbortSignal));
      expect(screen.getByText("任务 #501")).toBeTruthy();
    });

    // Exactly 9 backend statuses (+ "全部状态")
    const statusSelect = screen.getByLabelText("任务状态") as HTMLSelectElement;
    expect(statusSelect.options.length).toBe(TASK_STATUS_OPTIONS.length + 1);
    // Decision 42 step 2a-1 adds incomplete (user approval, see #2201).
    expect(TASK_STATUS_OPTIONS.length).toBe(10);

    // Switch to 30 days and then "全部" (must pass undefined, omitting days)
    await user.click(screen.getByRole("button", { name: "近 30 天" }));
    await waitFor(() => {
      expect(metricsSpy).toHaveBeenCalledWith(30, expect.any(AbortSignal));
    });
    await user.click(screen.getByRole("button", { name: "全部" }));
    await waitFor(() => {
      expect(metricsSpy).toHaveBeenCalledWith(undefined, expect.any(AbortSignal));
    });

    // Cursor pagination "加载更多"
    await user.click(screen.getByRole("button", { name: "加载更多" }));
    await waitFor(() => {
      expect(tasksSpy).toHaveBeenLastCalledWith(
        expect.objectContaining({ cursor: 500, limit: 20 }),
        expect.any(AbortSignal),
      );
      expect(screen.getByText("任务 #499")).toBeTruthy();
    });

    // Clicking task loads trace, shows 01 step & truncated notice, never shows trace_context
    await user.click(screen.getByRole("button", { name: /任务 #501/ }));
    await waitFor(() => {
      expect(traceSpy).toHaveBeenCalledWith(501, expect.any(AbortSignal));
      expect(screen.getByText(/超过 500 条上限/)).toBeTruthy();
      expect(screen.getByText("01")).toBeTruthy();
      expect(screen.getByText("run_sql")).toBeTruthy();
    });
    expect(document.body.textContent).not.toContain("trace_context");

    // Client validation since >= until blocks API call
    const callsBefore = tasksSpy.mock.calls.length;
    fireEvent.change(screen.getByLabelText("开始时间"), {
      target: { value: "2026-12-12T10:00" },
    });
    fireEvent.change(screen.getByLabelText("结束时间"), {
      target: { value: "2026-12-11T10:00" },
    });
    await user.click(screen.getByRole("button", { name: "筛选" }));
    expect(screen.getByRole("alert").textContent).toContain("开始时间必须早于结束时间");
    expect(tasksSpy.mock.calls.length).toBe(callsBefore);

    // 401 triggers onUnauthorized
    cleanup();
    const api401 = new ApiClient("tok");
    vi.spyOn(api401, "taskMetrics").mockRejectedValue(new ApiError(401, "expired"));
    vi.spyOn(api401, "observabilityTasks").mockResolvedValue({
      items: [],
      next_cursor: null,
      has_more: false,
    });
    const onUnauthorized = vi.fn();
    render(
      <CompanyObservabilityPage
        api={api401}
        sources={[]}
        onUnauthorized={onUnauthorized}
      />,
    );
    await waitFor(() => {
      expect(onUnauthorized).toHaveBeenCalled();
    });
  });
});

describe("Batch 6: PlatformObservabilityPage", () => {
  it("renders neutral unavailable heartbeats, static Grafana guide (no iframe), and isolated 500/503 migration error", async () => {
    const api = new ApiClient("tok");
    vi.spyOn(api, "platformOverview").mockResolvedValue(makeOverview());

    const { container } = render(
      <PlatformObservabilityPage
        api={api}
        route={parseHash("#/platform/overview")}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText("outbox_dispatcher")).toBeTruthy();
    });

    // Heartbeat unavailable is neutral (not red alert) and explains why
    expect(screen.getByText(/API 容器未挂载心跳目录时显示为不可用/)).toBeTruthy();
    const unavailBadge = screen.getByText("不可用");
    expect(unavailBadge.className).not.toContain("v3-ws-badge-err");
    expect(screen.getByText(/Grafana 与 Prometheus/)).toBeTruthy();
    expect(container.querySelector("iframe")).toBeNull();

    // 500/503 displays migration guidance inside platform page
    cleanup();
    const api503 = new ApiClient("tok");
    vi.spyOn(api503, "platformOverview").mockRejectedValue(
      new ApiError(503, "relation does not exist"),
    );
    render(
      <PlatformObservabilityPage
        api={api503}
        route={parseHash("#/platform/overview")}
      />,
    );
    await waitFor(() => {
      expect(screen.getByRole("alert").textContent).toContain(
        "平台观测不可用（可能尚未执行数据库迁移）",
      );
    });
  });

  it("renders companies comparison & eval aggregate trends (held-out aggregate only)", async () => {
    const api = new ApiClient("tok");
    vi.spyOn(api, "platformCompanies").mockResolvedValue({
      days: 7,
      items: [
        {
          company_id: 10,
          company_name: "华东示范制造",
          total_tasks: 20,
          completed_tasks: 18,
          partial_tasks: 1,
          incomplete_tasks: 0,
          failed_tasks: 1,
          cancelled_tasks: 0,
          completion_rate: 0.9,
          duration_p95_ms: 2500,
          model_cost: "1.200000",
        },
      ],
    });

    render(
      <PlatformObservabilityPage
        api={api}
        route={parseHash("#/platform/companies")}
      />,
    );
    await waitFor(() => {
      expect(screen.getByText(/华东示范制造（#10）/)).toBeTruthy();
    });

    cleanup();
    const apiEvals = new ApiClient("tok");
    vi.spyOn(apiEvals, "platformEvals").mockResolvedValue({
      items: [
        {
          run_id: "eval-20261215",
          dataset_name: "core-bench",
          dataset_version: "v3",
          git_commit: "abcdef123456",
          git_dirty: false,
          status: "completed",
          total_cases: 20,
          passed_cases: 17,
          pass_rate: 0.85,
          total_cost: "0.880000",
          started_at: "2026-12-15T01:00:00Z",
          finished_at: "2026-12-15T01:05:00Z",
          by_split: [
            { split: "held_out", total_scores: 10, passed_scores: 8, pass_rate: 0.8 },
          ],
          by_group: [
            {
              group_name: "sql_accuracy",
              split: "held_out",
              total_scores: 10,
              passed_scores: 8,
              pass_rate: 0.8,
            },
          ],
        },
      ],
    });
    render(
      <PlatformObservabilityPage
        api={apiEvals}
        route={parseHash("#/platform/evals")}
      />,
    );
    await waitFor(() => {
      expect(screen.getByText("eval-20261215")).toBeTruthy();
      expect(screen.getByText("held_out")).toBeTruthy();
      expect(screen.getByText("8 / 10")).toBeTruthy();
    });
  });

  it("validates Langfuse safe URLs, 502/504 errors, 4 health states, maxLength=200, span waterfall, and 401", async () => {
    // URL safety checks
    expect(isSafeHttpUrl("https://langfuse.example.com/traces/t1")).toBe(true);
    expect(isSafeHttpUrl("http://localhost:3000/traces/t1")).toBe(true);
    expect(isSafeHttpUrl("javascript:alert(1)")).toBe(false);
    expect(isSafeHttpUrl("data:text/html,<script>1</script>")).toBe(false);
    expect(isSafeHttpUrl("not a url")).toBe(false);

    // 502 / 504 distinct Chinese errors
    expect(
      formatPlatformError(new ApiError(502, "langfuse_auth_error"), "langfuse"),
    ).toContain("密钥错误或鉴权失败");
    expect(
      formatPlatformError(new ApiError(504, "langfuse_unreachable"), "langfuse"),
    ).toContain("Langfuse 服务不可达");

    // Waterfall helper with missing/zero timestamps produces no NaN
    const wf = buildLangfuseWaterfall(
      [
        {
          id: "root",
          parent_observation_id: null,
          type: "SPAN",
          name: "workflow",
          model: null,
          start_time: "2026-12-15T00:00:00.000Z",
          end_time: "2026-12-15T00:00:02.000Z",
          latency_ms: 2000,
          total_tokens: null,
          total_cost: null,
          level: "DEFAULT",
        },
        {
          id: "child",
          parent_observation_id: "root",
          type: "GENERATION",
          name: "planner_llm",
          model: "gpt-4o-mini",
          start_time: null,
          end_time: null,
          latency_ms: 0,
          total_tokens: 300,
          total_cost: 0.001,
          level: "DEFAULT",
        },
      ] as LangfuseObservation[],
      2000,
    );
    expect(wf.length).toBe(2);
    expect(wf[1].depth).toBe(1);
    expect(Number.isNaN(wf[1].leftPct)).toBe(false);
    expect(Number.isNaN(wf[1].widthPct)).toBe(false);

    // 1) not_configured state
    const apiNc = new ApiClient("tok");
    vi.spyOn(apiNc, "langfuseStatus").mockResolvedValue({
      status: "not_configured",
      ui_url: null,
    });
    render(
      <PlatformObservabilityPage
        api={apiNc}
        route={parseHash("#/platform/langfuse")}
      />,
    );
    await waitFor(() => {
      expect(screen.getByText("Langfuse 追踪尚未配置")).toBeTruthy();
    });

    // 2) unreachable state
    cleanup();
    const apiUn = new ApiClient("tok");
    vi.spyOn(apiUn, "langfuseStatus").mockResolvedValue({
      status: "unreachable",
      ui_url: "https://langfuse.example.com",
    });
    render(
      <PlatformObservabilityPage
        api={apiUn}
        route={parseHash("#/platform/langfuse")}
      />,
    );
    await waitFor(() => {
      expect(screen.getByText("Langfuse 服务不可达")).toBeTruthy();
    });

    // 3) auth_error state
    cleanup();
    const apiAe = new ApiClient("tok");
    vi.spyOn(apiAe, "langfuseStatus").mockResolvedValue({
      status: "auth_error",
      ui_url: "https://langfuse.example.com",
    });
    render(
      <PlatformObservabilityPage
        api={apiAe}
        route={parseHash("#/platform/langfuse")}
      />,
    );
    await waitFor(() => {
      expect(screen.getByText("Langfuse 密钥错误 / 鉴权失败")).toBeTruthy();
    });

    // 4) ok state: safe external link, blocks javascript: ui_url, maxLength=200, span waterfall
    cleanup();
    const user = userEvent.setup();
    const apiOk = new ApiClient("tok");
    vi.spyOn(apiOk, "langfuseStatus").mockResolvedValue({
      status: "ok",
      ui_url: "javascript:alert(1)", // must be blocked!
    });
    vi.spyOn(apiOk, "langfuseTraces").mockResolvedValue({
      items: [
        {
          id: "tr-001",
          name: "analysis_run",
          timestamp: "2026-12-15T02:00:00Z",
          latency_ms: 1500,
          total_cost: 0.015,
          total_tokens: 1200,
          level: "DEFAULT",
          ui_url: "https://langfuse.example.com/traces/tr-001",
        },
      ],
      page: 1,
      limit: 20,
      total_items: 1,
      total_pages: 1,
    });
    vi.spyOn(apiOk, "langfuseTraceDetail").mockResolvedValue({
      id: "tr-001",
      name: "analysis_run",
      timestamp: "2026-12-15T02:00:00Z",
      latency_ms: 1500,
      total_cost: 0.015,
      total_tokens: 1200,
      level: "DEFAULT",
      ui_url: "https://langfuse.example.com/traces/tr-001",
      observations: [
        {
          id: "obs-1",
          parent_observation_id: null,
          type: "GENERATION",
          name: "planner_step",
          model: "gpt-4o-mini",
          start_time: "2026-12-15T02:00:00.000Z",
          end_time: "2026-12-15T02:00:01.000Z",
          latency_ms: 1000,
          total_tokens: 600,
          total_cost: 0.008,
          level: "DEFAULT",
        },
      ],
    });

    render(
      <PlatformObservabilityPage
        api={apiOk}
        route={parseHash("#/platform/langfuse")}
      />,
    );
    await waitFor(() => {
      expect(screen.getByText("analysis_run")).toBeTruthy();
    });

    // Malicious top-level ui_url is blocked; name input enforces maxLength=200
    expect(screen.queryByRole("link", { name: "在 Langfuse 打开" })).toBeNull();
    const nameInput = screen.getByLabelText("追踪名称") as HTMLInputElement;
    expect(nameInput.maxLength).toBe(200);

    // Click trace -> loads waterfall and safe https link with noopener noreferrer
    await user.click(screen.getByRole("button", { name: /analysis_run/ }));
    await waitFor(() => {
      expect(screen.getByText("planner_step")).toBeTruthy();
    });
    const detailLink = screen.getByRole("link", {
      name: "在 Langfuse 打开此追踪",
    }) as HTMLAnchorElement;
    expect(detailLink.href).toBe("https://langfuse.example.com/traces/tr-001");
    expect(detailLink.rel).toBe("noopener noreferrer");
    expect(detailLink.target).toBe("_blank");

    // 401 triggers onUnauthorized
    cleanup();
    const api401 = new ApiClient("tok");
    vi.spyOn(api401, "langfuseStatus").mockRejectedValue(
      new ApiError(401, "expired"),
    );
    const onUnauthorized = vi.fn();
    render(
      <PlatformObservabilityPage
        api={api401}
        route={parseHash("#/platform/langfuse")}
        onUnauthorized={onUnauthorized}
      />,
    );
    await waitFor(() => {
      expect(onUnauthorized).toHaveBeenCalledTimes(1);
    });
  });
});
