// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError, type ApiClient } from "./api";
import {
  AssistantWorkspacePage,
  POLL_BACKOFF_MS,
  REVIEW_POLL_MS,
} from "./pages/AssistantWorkspacePage";
import { TASK_STATUS_META } from "./components/ReportPanel";
import type {
  AssistantDataSource,
  Conversation,
  ConversationMessage,
  CurrentUser,
  DocumentItem,
  Report,
  Task,
  TaskStatus,
} from "./types";

function makeUser(role: CurrentUser["role"] = "analyst"): CurrentUser {
  return {
    id: 1,
    name: "分析员",
    username: "analyst1",
    role,
    is_active: true,
    created_at: "2026-12-01T00:00:00Z",
    company_id: 10,
    company_name: "华东示例公司",
    membership_status: "approved",
  };
}

const sampleSources: AssistantDataSource[] = [
  { id: 100, name: "经营只读库", status: "ready", active_schema_snapshot_id: 5 },
];

const sampleDocs: DocumentItem[] = [
  {
    id: 200,
    company_id: 10,
    uploaded_by_user_id: 1,
    name: "Q3 复盘纪要",
    content: "摘要",
    source: "手工录入",
    status: "completed",
    error_message: null,
    min_view_role: "any",
    file_type: null,
    file_size: null,
    created_at: "2026-12-01T00:00:00Z",
    updated_at: "2026-12-01T00:00:00Z",
  },
];

const sampleConversations: Conversation[] = [
  {
    id: 1,
    title: "华东销售分析",
    data_source_id: 100,
    created_at: "2026-12-10T00:00:00Z",
    updated_at: "2026-12-10T01:00:00Z",
  },
  {
    id: 2,
    title: "华南回款排查",
    data_source_id: 100,
    created_at: "2026-12-11T00:00:00Z",
    updated_at: "2026-12-11T01:00:00Z",
  },
];

function makeTask(overrides: Partial<Task> = {}): Task {
  return {
    id: 11,
    conversation_id: 1,
    status: "completed",
    stage: "completed",
    attempt_count: 1,
    duration_ms: 1200,
    error_type: null,
    error_message: null,
    result_summary: "完成汇总",
    assistant_message_id: 2,
    assistant_content: "华东销售额为 100 万。",
    report: {
      executive_summary: "华东销售额为 100 万。",
      confirmed_facts: [{ statement: "华东销售额为 100 万。" }],
      limitations: [],
    },
    report_draft: null,
    render_mode: "report",
    render_reason: "auto_diagnostic",
    review: null,
    observability: null,
    created_at: "2026-12-10T01:00:00Z",
    updated_at: "2026-12-10T01:00:01Z",
    ...overrides,
  };
}

function makeMessages(
  conversationId: number,
  taskId: number,
  status: TaskStatus,
  assistantContent = "系统回复",
): ConversationMessage[] {
  return [
    {
      id: conversationId * 10 + 1,
      role: "user",
      content: `会话${conversationId}的问题`,
      status: "completed",
      analysis_task_id: null,
      created_at: "2026-12-10T01:00:00Z",
      updated_at: "2026-12-10T01:00:00Z",
    },
    {
      id: conversationId * 10 + 2,
      role: "assistant",
      content: assistantContent,
      status,
      analysis_task_id: taskId,
      created_at: "2026-12-10T01:00:01Z",
      updated_at: "2026-12-10T01:00:01Z",
    },
  ];
}

function makeMockApi(overrides: Partial<ApiClient> = {}): ApiClient {
  return {
    messages: vi.fn(),
    task: vi.fn(),
    createConversation: vi.fn(),
    sendMessage: vi.fn(),
    cancelTask: vi.fn(),
    retryTask: vi.fn(),
    extendTaskBudget: vi.fn(),
    declineTaskBudget: vi.fn(),
    submitTaskFeedback: vi.fn(),
    ...overrides,
  } as unknown as ApiClient;
}

function setVisibility(state: DocumentVisibilityState) {
  Object.defineProperty(document, "visibilityState", {
    configurable: true,
    value: state,
  });
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  setVisibility("visible");
  vi.restoreAllMocks();
});

describe("AssistantWorkspacePage (Batch 3)", () => {
  const allStatuses: TaskStatus[] = [
    "queued",
    "running",
    "retrying",
    "awaiting_review",
    "completed",
    "partial",
    "needs_clarification",
    "waiting_user",
    "failed",
    "cancelled",
  ];

  it.each(allStatuses)(
    "renders task status %s with correct action button rules",
    async (status) => {
      const waiting = ["waiting_user", "needs_clarification"].includes(status);
      const partialReport: Report | null =
        status === "partial"
          ? {
              executive_summary: "仅有文档证据",
              limitations: ["经营库查询失败，仅保留文档结论"],
            }
          : status === "completed"
            ? { executive_summary: "完整结果" }
            : null;
      const t = makeTask({
        status,
        report: partialReport,
        assistant_content:
          waiting ? "请说明要查看哪一个季度？" : "状态回复",
        error_message: status === "failed" ? "查询超时" : null,
      });

      const api = makeMockApi({
        messages: vi.fn().mockResolvedValue(makeMessages(1, t.id, status)),
        task: vi.fn().mockResolvedValue(t),
      });

      render(
        <AssistantWorkspacePage
          api={api}
          user={makeUser("analyst")}
          sources={sampleSources}
          documents={sampleDocs}
          conversations={[sampleConversations[0]]}
          refreshConversations={vi.fn().mockResolvedValue(undefined)}
        />,
      );

      await waitFor(() => {
        expect(screen.getAllByText(TASK_STATUS_META[status].label).length).toBeGreaterThan(0);
      });

      const shouldCancel = ["queued", "running", "retrying"].includes(status);
      const shouldRetry = ["failed", "cancelled"].includes(status);
      expect(Boolean(screen.queryByRole("button", { name: "取消分析" }))).toBe(shouldCancel);
      expect(Boolean(screen.queryByRole("button", { name: "重新发起" }))).toBe(shouldRetry);

      if (status === "partial") {
        expect(screen.getByText(/经营库查询失败，仅保留文档结论/)).toBeTruthy();
      }
      if (waiting) {
        expect(screen.getByPlaceholderText("补充回答上面的问题…")).toBeTruthy();
        expect(screen.getAllByText(/请说明要查看哪一个季度/).length).toBeGreaterThan(0);
      }
    },
  );

  it("never renders report_draft in chat DOM for awaiting_review or rejected tasks", async () => {
    const secretDraft: Report = {
      executive_summary: "SECRET_DRAFT_CONTENT_NEVER_SHOW",
      confirmed_facts: [{ statement: "SECRET_DRAFT_FACT" }],
    };

    for (const scenario of [
      makeTask({
        status: "awaiting_review",
        report: null,
        report_draft: secretDraft,
        review: {
          id: 1,
          status: "pending",
          reason_code: "review_policy_strict",
          decision_note: null,
          reviewed_at: null,
        },
      }),
      makeTask({
        status: "partial",
        report: null,
        report_draft: secretDraft,
        review: {
          id: 2,
          status: "rejected",
          reason_code: "review_policy_strict",
          decision_note: "缺少关键数据支撑。",
          reviewed_at: "2026-12-10T02:00:00Z",
        },
      }),
    ]) {
      cleanup();
      const api = makeMockApi({
        messages: vi.fn().mockResolvedValue(makeMessages(1, scenario.id, scenario.status)),
        task: vi.fn().mockResolvedValue(scenario),
      });

      const { container } = render(
        <AssistantWorkspacePage
          api={api}
          user={makeUser("admin")}
          sources={sampleSources}
          documents={sampleDocs}
          conversations={[sampleConversations[0]]}
          refreshConversations={vi.fn().mockResolvedValue(undefined)}
        />,
      );

      await waitFor(() => {
        expect(api.task).toHaveBeenCalled();
      });

      expect(container.textContent).not.toContain("SECRET_DRAFT_CONTENT_NEVER_SHOW");
      expect(container.textContent).not.toContain("SECRET_DRAFT_FACT");
      if (scenario.review?.status === "rejected") {
        expect(screen.getByText("报告未发布")).toBeTruthy();
        expect(screen.getByText(/缺少关键数据支撑/)).toBeTruthy();
      }
    }
  });

  it("uses 2s->4s->8s->10s backoff polling, pauses when hidden, and polls immediately when visible again", async () => {
    vi.useFakeTimers();
    let pollCount = 0;
    const taskFn = vi.fn().mockImplementation(async () => {
      pollCount += 1;
      // 1 initial load + 4 backoff polls stay running; 6th (on visibility restore) completes
      if (pollCount >= 6) return makeTask({ status: "completed" });
      return makeTask({ status: "running", report: null });
    });
    const api = makeMockApi({
      messages: vi.fn().mockResolvedValue(makeMessages(1, 11, "running")),
      task: taskFn,
    });

    render(
      <AssistantWorkspacePage
        api={api}
        user={makeUser("analyst")}
        sources={sampleSources}
        documents={sampleDocs}
        conversations={[sampleConversations[0]]}
        refreshConversations={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    // Flush initial load microtasks
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(taskFn).toHaveBeenCalledTimes(1);

    // Verify 2s -> 4s -> 8s -> 10s backoff cadence cleanly without timer overshoot
    for (let i = 0; i < POLL_BACKOFF_MS.length; i += 1) {
      const expectedCalls = i + 2;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(POLL_BACKOFF_MS[i] - 50);
      });
      expect(taskFn).toHaveBeenCalledTimes(expectedCalls - 1);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50);
      });
      expect(taskFn).toHaveBeenCalledTimes(expectedCalls);
    }

    // Hide tab -> no polls even after 30s
    setVisibility("hidden");
    fireEvent(document, new Event("visibilitychange"));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30000);
    });
    expect(taskFn).toHaveBeenCalledTimes(5);

    // Show tab -> immediate poll transitions to completed and stops further timers
    setVisibility("visible");
    await act(async () => {
      fireEvent(document, new Event("visibilitychange"));
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(taskFn).toHaveBeenCalledTimes(6);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(30000);
    });
    expect(taskFn).toHaveBeenCalledTimes(6);
  });

  it("aborts in-flight request and discards stale response when switching conversations", async () => {
    let resolveConv1!: (msgs: ConversationMessage[]) => void;
    let conv1Signal: AbortSignal | undefined;

    const messagesFn = vi.fn().mockImplementation((convId: number, signal?: AbortSignal) => {
      if (convId === 1) {
        conv1Signal = signal;
        return new Promise<ConversationMessage[]>((resolve) => {
          resolveConv1 = resolve;
        });
      }
      return Promise.resolve(makeMessages(2, 22, "completed", "会话2的真实回答"));
    });
    const taskFn = vi.fn().mockImplementation(async (convId: number) =>
      makeTask({
        id: convId === 2 ? 22 : 11,
        conversation_id: convId,
        assistant_content: `任务${convId}内容`,
        report: { executive_summary: `会话${convId}报告摘要` },
      }),
    );

    const api = makeMockApi({ messages: messagesFn, task: taskFn });
    render(
      <AssistantWorkspacePage
        api={api}
        user={makeUser("analyst")}
        sources={sampleSources}
        documents={sampleDocs}
        conversations={sampleConversations}
        refreshConversations={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    // Switch immediately to conversation 2 while conversation 1 is still pending
    await userEvent.click(screen.getByRole("button", { name: /华南回款排查/ }));

    expect(conv1Signal?.aborted).toBe(true);
    await waitFor(() => {
      expect(screen.getByText("会话2的真实回答")).toBeTruthy();
    });

    // Stale conversation 1 response arrives late -> must be discarded
    await act(async () => {
      resolveConv1(makeMessages(1, 11, "completed", "过期的会话1内容"));
      await Promise.resolve();
    });

    expect(screen.queryByText("过期的会话1内容")).toBeNull();
    expect(screen.getByText("会话2的真实回答")).toBeTruthy();
  });

  it("enforces viewer read-only mode and handles 409 conflict on retry", async () => {
    const failedTask = makeTask({
      id: 99,
      status: "failed",
      report: null,
      error_message: "执行超时",
    });

    // 1. Viewer: no composer, no new button, no retry button
    const viewerApi = makeMockApi({
      messages: vi.fn().mockResolvedValue(makeMessages(1, 99, "failed")),
      task: vi.fn().mockResolvedValue(failedTask),
    });
    render(
      <AssistantWorkspacePage
        api={viewerApi}
        user={makeUser("viewer")}
        sources={[]}
        documents={sampleDocs}
        conversations={[sampleConversations[0]]}
        refreshConversations={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText(/当前账户为只读查看者/)).toBeTruthy();
    });
    expect(screen.queryByLabelText("经营问题")).toBeNull();
    expect(screen.queryByRole("button", { name: "新建" })).toBeNull();
    expect(screen.queryByRole("button", { name: "重新发起" })).toBeNull();

    // 2. Analyst: retry returning 409 displays backend error and disables retry button
    cleanup();
    const analystApi = makeMockApi({
      messages: vi.fn().mockResolvedValue(makeMessages(1, 99, "failed")),
      task: vi.fn().mockResolvedValue(failedTask),
      retryTask: vi
        .fn()
        .mockRejectedValue(new ApiError(409, "数据源契约快照已变更，无法直接重试")),
    });
    render(
      <AssistantWorkspacePage
        api={analystApi}
        user={makeUser("analyst")}
        sources={sampleSources}
        documents={sampleDocs}
        conversations={[sampleConversations[0]]}
        refreshConversations={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    const retryBtn = await screen.findByRole("button", { name: "重新发起" });
    await userEvent.click(retryBtn);

    await waitFor(() => {
      expect(screen.getByText("数据源契约快照已变更，无法直接重试")).toBeTruthy();
      expect((retryBtn as HTMLButtonElement).disabled).toBe(true);
    });
  });

  it("recovers after transient poll error and shows retry banner after 3 consecutive failures", async () => {
    vi.useFakeTimers();

    // Case A: 1st poll fails (502), 2nd poll succeeds with completed
    let callsA = 0;
    const taskFnA = vi.fn().mockImplementation(async () => {
      callsA += 1;
      if (callsA === 1) return makeTask({ status: "running", report: null });
      if (callsA === 2) throw new ApiError(502, "Bad Gateway");
      return makeTask({ status: "completed" });
    });
    const apiA = makeMockApi({
      messages: vi.fn().mockResolvedValue(makeMessages(1, 11, "running")),
      task: taskFnA,
    });
    render(
      <AssistantWorkspacePage
        api={apiA}
        user={makeUser("analyst")}
        sources={sampleSources}
        documents={sampleDocs}
        conversations={[sampleConversations[0]]}
        refreshConversations={vi.fn().mockResolvedValue(undefined)}
      />,
    );
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(taskFnA).toHaveBeenCalledTimes(1);

    // 1st poll at 2s throws 502 -> keeps polling
    await act(async () => {
      await vi.advanceTimersByTimeAsync(POLL_BACKOFF_MS[0]);
    });
    expect(taskFnA).toHaveBeenCalledTimes(2);
    expect(screen.queryByText(/连接中断/)).toBeNull();

    // 2nd poll at +4s succeeds and completes
    await act(async () => {
      await vi.advanceTimersByTimeAsync(POLL_BACKOFF_MS[1]);
    });
    expect(taskFnA).toHaveBeenCalledTimes(3);
    expect(screen.getAllByText("已完成").length).toBeGreaterThan(0);

    // Case B: 3 consecutive poll failures -> stops and shows retry button
    cleanup();
    let callsB = 0;
    const taskFnB = vi.fn().mockImplementation(async () => {
      callsB += 1;
      if (callsB === 1) return makeTask({ status: "running", report: null });
      if (callsB <= 4) throw new ApiError(502, "Bad Gateway");
      return makeTask({ status: "completed" });
    });
    const apiB = makeMockApi({
      messages: vi.fn().mockResolvedValue(makeMessages(1, 11, "running")),
      task: taskFnB,
    });
    render(
      <AssistantWorkspacePage
        api={apiB}
        user={makeUser("analyst")}
        sources={sampleSources}
        documents={sampleDocs}
        conversations={[sampleConversations[0]]}
        refreshConversations={vi.fn().mockResolvedValue(undefined)}
      />,
    );
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    for (let i = 0; i < 3; i += 1) {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(POLL_BACKOFF_MS[i]);
      });
    }
    expect(taskFnB).toHaveBeenCalledTimes(4);
    expect(screen.getByText(/连接中断/)).toBeTruthy();

    // No more automatic polling after 3 failures
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30000);
    });
    expect(taskFnB).toHaveBeenCalledTimes(4);

    // Clicking retry resumes polling and resolves to completed
    fireEvent.click(screen.getByRole("button", { name: "点击重试" }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(POLL_BACKOFF_MS[0]);
    });
    expect(taskFnB).toHaveBeenCalledTimes(5);
    expect(screen.getAllByText("已完成").length).toBeGreaterThan(0);
  });

  it("calls onUnauthorized when a mid-chat request returns 401", async () => {
    vi.useFakeTimers();
    const onUnauthorized = vi.fn();
    let calls = 0;
    const taskFn = vi.fn().mockImplementation(async () => {
      calls += 1;
      if (calls === 1) return makeTask({ status: "running", report: null });
      throw new ApiError(401, "登录令牌无效或已过期");
    });
    const api = makeMockApi({
      messages: vi.fn().mockResolvedValue(makeMessages(1, 11, "running")),
      task: taskFn,
    });

    render(
      <AssistantWorkspacePage
        api={api}
        user={makeUser("analyst")}
        sources={sampleSources}
        documents={sampleDocs}
        conversations={[sampleConversations[0]]}
        refreshConversations={vi.fn().mockResolvedValue(undefined)}
        onUnauthorized={onUnauthorized}
      />,
    );
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(POLL_BACKOFF_MS[0]);
    });
    expect(onUnauthorized).toHaveBeenCalledTimes(1);
  });

  it("slow-polls awaiting_review every 30s and updates when approved", async () => {
    vi.useFakeTimers();
    let calls = 0;
    const taskFn = vi.fn().mockImplementation(async () => {
      calls += 1;
      if (calls === 1) {
        return makeTask({
          status: "awaiting_review",
          report: null,
          review: {
            id: 1,
            status: "pending",
            reason_code: "review_policy_strict",
            decision_note: null,
            reviewed_at: null,
          },
        });
      }
      return makeTask({ status: "completed" });
    });
    const api = makeMockApi({
      messages: vi.fn().mockResolvedValue(makeMessages(1, 11, "awaiting_review")),
      task: taskFn,
    });

    render(
      <AssistantWorkspacePage
        api={api}
        user={makeUser("analyst")}
        sources={sampleSources}
        documents={sampleDocs}
        conversations={[sampleConversations[0]]}
        refreshConversations={vi.fn().mockResolvedValue(undefined)}
      />,
    );
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(taskFn).toHaveBeenCalledTimes(1);

    // Must not poll before 30s
    await act(async () => {
      await vi.advanceTimersByTimeAsync(REVIEW_POLL_MS - 100);
    });
    expect(taskFn).toHaveBeenCalledTimes(1);

    // At 30s, polls and receives approved completed report
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(taskFn).toHaveBeenCalledTimes(2);
    expect(screen.getAllByText("已完成").length).toBeGreaterThan(0);
  });

  it.each([
    ["incomplete", "未完成"],
    ["waiting_user", "请补充信息"],
  ] as const)("stops polling once a task ends %s (decision 42)", async (ended, label) => {
    vi.useFakeTimers();
    let calls = 0;
    const taskFn = vi.fn().mockImplementation(async () => {
      calls += 1;
      return makeTask({
        status: calls === 1 ? "running" : ended,
        report: null,
      });
    });
    const api = makeMockApi({
      messages: vi.fn().mockResolvedValue(makeMessages(1, 11, "running")),
      task: taskFn,
    });

    render(
      <AssistantWorkspacePage
        api={api}
        user={makeUser("analyst")}
        sources={sampleSources}
        documents={sampleDocs}
        conversations={[sampleConversations[0]]}
        refreshConversations={vi.fn().mockResolvedValue(undefined)}
      />,
    );
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(taskFn).toHaveBeenCalledTimes(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(POLL_BACKOFF_MS[0]);
    });
    expect(taskFn).toHaveBeenCalledTimes(2);

    // It is terminal: no further polls, even after the slow review interval
    await act(async () => {
      await vi.advanceTimersByTimeAsync(REVIEW_POLL_MS * 2);
    });
    expect(taskFn).toHaveBeenCalledTimes(2);
    expect(screen.getAllByText(label).length).toBeGreaterThan(0);
  });

  it("hides the retry button when a failed task has can_retry=false (Issue #257)", async () => {
    const t = makeTask({
      status: "failed",
      can_retry: false,
      report: null,
      assistant_content: "问题或对话太长，请缩小范围后再问。",
      result_summary: "问题或对话太长，请缩小范围后再问。",
      error_message: "分析工作流未能生成可返回的结果。",
    });
    const api = makeMockApi({
      messages: vi
        .fn()
        .mockResolvedValue(
          makeMessages(1, t.id, "failed", "问题或对话太长，请缩小范围后再问。"),
        ),
      task: vi.fn().mockResolvedValue(t),
    });

    render(
      <AssistantWorkspacePage
        api={api}
        user={makeUser("analyst")}
        sources={sampleSources}
        documents={sampleDocs}
        conversations={[sampleConversations[0]]}
        refreshConversations={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    await waitFor(() => {
      expect(screen.getAllByText(/问题或对话太长，请缩小范围后再问/).length).toBeGreaterThan(0);
    });
    expect(screen.queryByRole("button", { name: "重新发起" })).toBeNull();
  });

  it("shows the retry button when backend sets can_retry=true on failed or stopped-early tasks", async () => {
    for (const scenario of [
      makeTask({
        status: "failed",
        can_retry: true,
        report: null,
        error_message: "模型服务暂时不可用",
      }),
      makeTask({
        status: "partial",
        can_retry: true,
        report: { executive_summary: "部分结果" },
      }),
    ]) {
      cleanup();
      const api = makeMockApi({
        messages: vi.fn().mockResolvedValue(makeMessages(1, scenario.id, scenario.status)),
        task: vi.fn().mockResolvedValue(scenario),
      });

      render(
        <AssistantWorkspacePage
          api={api}
          user={makeUser("analyst")}
          sources={sampleSources}
          documents={sampleDocs}
          conversations={[sampleConversations[0]]}
          refreshConversations={vi.fn().mockResolvedValue(undefined)}
        />,
      );

      await waitFor(() => {
        expect(screen.getByRole("button", { name: "重新发起" })).toBeTruthy();
      });
    }
  });

  describe("a task that waits for budget (#341)", () => {
    const waiting = makeTask({
      status: "waiting_user",
      stage: "waiting_user",
      can_retry: false,
      report: null,
      assistant_content: "本次分析的预算已用完，目前查到的内容已保存。",
      budget_wait: { can_extend: true, remaining: 2 },
    });

    function open(overrides: Partial<ApiClient>, role: "analyst" | "viewer" = "analyst", task = waiting) {
      const api = makeMockApi({
        messages: vi.fn().mockResolvedValue(makeMessages(1, waiting.id, "incomplete")),
        task: vi.fn().mockResolvedValue(task),
        ...overrides,
      });
      render(
        <AssistantWorkspacePage
          api={api}
          user={makeUser(role)}
          sources={sampleSources}
          documents={sampleDocs}
          conversations={[sampleConversations[0]]}
          refreshConversations={vi.fn().mockResolvedValue(undefined)}
        />,
      );
      return api;
    }

    it.each([
      ["继续尝试", "extendTaskBudget"],
      ["先看已有结果", "declineTaskBudget"],
    ] as const)("%s queues the same task and polls it to its end", async (button, method) => {
      const task = vi.fn().mockResolvedValueOnce(waiting).mockResolvedValue(makeTask());
      const queued = makeTask({ status: "queued", stage: "queued", report: null, budget_wait: null });
      const api = open({ task, [method]: vi.fn().mockResolvedValue(queued) });

      const choice = await screen.findByRole("button", { name: button });
      expect(screen.getAllByText("等你决定").length).toBeGreaterThan(0);
      // It asks for no answer.
      expect(screen.queryByText("请补充信息")).toBeNull();
      expect(screen.queryByRole("button", { name: "补充并继续" })).toBeNull();
      expect(screen.queryByRole("button", { name: "重新发起" })).toBeNull();

      vi.useFakeTimers();
      await act(async () => {
        choice.click();
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(api[method]).toHaveBeenCalledWith(1, waiting.id);
      expect(screen.queryByRole("button", { name: button })).toBeNull();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(POLL_BACKOFF_MS[0]);
      });
      expect(screen.getAllByText("已完成").length).toBeGreaterThan(0);
    });

    it("waits for an admin when more budget passes the member's cap, and goes on by itself", async () => {
      const asked = {
        ...waiting,
        budget_wait: { can_extend: false, remaining: 2, approval_expires_at: "2026-12-27T00:00:00Z" },
      };
      const task = vi.fn().mockResolvedValueOnce(waiting).mockResolvedValueOnce(asked).mockResolvedValue(makeTask());
      open({ task, extendTaskBudget: vi.fn().mockResolvedValue(asked) });
      const more = await screen.findByRole("button", { name: "继续尝试" });

      vi.useFakeTimers();
      await act(async () => {
        more.click();
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(screen.getAllByText("等待批准").length).toBeGreaterThan(0);
      expect(screen.getByText(/已向公司管理员申请/)).toBeTruthy();
      expect(screen.queryByRole("button", { name: "继续尝试" })).toBeNull();
      expect(screen.getByRole("button", { name: "先看已有结果" })).toBeTruthy();
      const calls = task.mock.calls.length;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(REVIEW_POLL_MS - 1);
      });
      expect(task.mock.calls.length).toBe(calls);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(REVIEW_POLL_MS + 1);
      });
      expect(screen.getAllByText("已完成").length).toBeGreaterThan(0);
    });

    it("says why more budget is refused and keeps both choices", async () => {
      open({
        extendTaskBudget: vi.fn().mockRejectedValue(new ApiError(409, "你本月的模型额度不够再试一次。")),
      });
      await userEvent.click(await screen.findByRole("button", { name: "继续尝试" }));
      expect((await screen.findByRole("alert")).textContent).toContain("你本月的模型额度不够再试一次。");
      expect(screen.getByRole("button", { name: "继续尝试" })).toBeTruthy();
      expect(screen.getByRole("button", { name: "先看已有结果" })).toBeTruthy();
    });

    it("offers only the result when no more budget can be added, and nothing to a viewer", async () => {
      const closed = { ...waiting, budget_wait: { can_extend: false, remaining: 0 } };
      open({}, "analyst", closed);
      expect(await screen.findByRole("button", { name: "先看已有结果" })).toBeTruthy();
      expect(screen.queryByRole("button", { name: "继续尝试" })).toBeNull();
      cleanup();

      open({}, "viewer");
      expect((await screen.findAllByText("等你决定")).length).toBeGreaterThan(0);
      expect(screen.queryByRole("button", { name: "先看已有结果" })).toBeNull();
    });
  });

  it("submits report feedback on a completed report including for viewer, and keeps confirmation per task", async () => {
    const user = userEvent.setup();
    const submitTaskFeedback = vi.fn().mockResolvedValue({
      write_operation_id: 5,
      feedback_id: 9,
      task_id: 11,
      kind: "wrong_number",
      comment: "数字偏高",
      status: "applied",
    });
    const api = makeMockApi({
      messages: vi.fn().mockResolvedValue(makeMessages(1, 11, "completed")),
      task: vi.fn().mockResolvedValue(makeTask({ status: "completed" })),
      submitTaskFeedback,
    });

    render(
      <AssistantWorkspacePage
        api={api}
        user={makeUser("viewer")}
        sources={sampleSources}
        documents={sampleDocs}
        conversations={[sampleConversations[0]]}
        refreshConversations={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    await user.click(await screen.findByRole("button", { name: "有错" }));
    await user.type(screen.getByLabelText(/补充原因/), "数字偏高");
    await user.click(screen.getByRole("button", { name: "提交反馈" }));

    await waitFor(() => {
      expect(submitTaskFeedback).toHaveBeenCalledWith(1, 11, {
        kind: "wrong_number",
        comment: "数字偏高",
      });
    });
    expect(screen.getByRole("status").textContent).toContain(
      "已记录反馈：有错 · 数字错误（数字偏高）",
    );
  });

  it("reuses the same Idempotency-Key on retry after failure, and generates a new key after switching conversation", async () => {
    const user = userEvent.setup();
    let seq = 0;
    const originalCrypto = globalThis.crypto;
    vi.stubGlobal("crypto", {
      ...originalCrypto,
      randomUUID: () => `msg-key-${++seq}`,
    });

    const sendMessage = vi
      .fn()
      .mockRejectedValueOnce(new ApiError(503, "服务暂时不可用，请稍后重试。"))
      .mockResolvedValueOnce({
        task_id: 21,
        status: "queued",
        user_message: makeMessages(1, 21, "completed")[0],
        assistant_message: makeMessages(1, 21, "queued")[1],
        excluded_documents: [],
      })
      .mockRejectedValueOnce(new ApiError(503, "服务暂时不可用"))
      .mockResolvedValueOnce({
        task_id: 22,
        status: "queued",
        user_message: makeMessages(2, 22, "completed")[0],
        assistant_message: makeMessages(2, 22, "queued")[1],
        excluded_documents: [],
      });

    const api = makeMockApi({
      messages: vi.fn().mockImplementation(async (convId: number) =>
        makeMessages(convId, convId === 1 ? 11 : 12, "completed"),
      ),
      task: vi.fn().mockImplementation(async (convId: number, taskId: number) =>
        makeTask({ id: taskId, conversation_id: convId, status: "completed" }),
      ),
      sendMessage,
    });

    try {
      render(
        <AssistantWorkspacePage
          api={api}
          user={makeUser("analyst")}
          sources={sampleSources}
          documents={sampleDocs}
          conversations={sampleConversations}
          refreshConversations={vi.fn().mockResolvedValue(undefined)}
        />,
      );

      const input = await screen.findByLabelText("经营问题");
      await user.type(input, "华东销售额变化");
      await user.click(screen.getByRole("button", { name: "发起分析" }));
      await screen.findByRole("alert");

      // Retry same question on the same conversation -> must reuse msg-key-1.
      await user.click(screen.getByRole("button", { name: "发起分析" }));
      await waitFor(() => expect(sendMessage).toHaveBeenCalledTimes(2));
      expect(sendMessage.mock.calls[0][4]).toBe("msg-key-1");
      expect(sendMessage.mock.calls[1][4]).toBe("msg-key-1");

      // Now fail on conversation 1, then switch to conversation 2 with same text -> new key!
      await user.type(input, "同一问题切会话");
      await user.click(screen.getByRole("button", { name: "发起分析" }));
      await screen.findByRole("alert");

      await user.click(screen.getByRole("button", { name: /华南回款排查/ }));
      await waitFor(() => expect(screen.getByRole("heading", { name: "华南回款排查" })).toBeTruthy());
      await user.click(screen.getByRole("button", { name: "发起分析" }));
      await waitFor(() => expect(sendMessage).toHaveBeenCalledTimes(4));
      expect(sendMessage.mock.calls[2][0]).toBe(1);
      expect(sendMessage.mock.calls[3][0]).toBe(2);
      expect(sendMessage.mock.calls[2][4]).toBe("msg-key-2");
      expect(sendMessage.mock.calls[3][4]).toBe("msg-key-3");
      expect(sendMessage.mock.calls[3][4]).not.toBe(sendMessage.mock.calls[2][4]);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("keeps pending Idempotency-Key when retryTask returns 409 after a send failure", async () => {
    const user = userEvent.setup();
    let seq = 0;
    const originalCrypto = globalThis.crypto;
    vi.stubGlobal("crypto", {
      ...originalCrypto,
      randomUUID: () => `retry-409-key-${++seq}`,
    });

    const sendMessage = vi
      .fn()
      .mockRejectedValueOnce(new ApiError(503, "服务暂时不可用，请稍后重试。"))
      .mockResolvedValueOnce({
        task_id: 31,
        status: "queued",
        user_message: makeMessages(1, 31, "completed")[0],
        assistant_message: makeMessages(1, 31, "queued")[1],
        excluded_documents: [],
      });
    const retryTask = vi.fn().mockRejectedValueOnce(new ApiError(409, "任务已重试"));

    const api = makeMockApi({
      messages: vi.fn().mockResolvedValue(makeMessages(1, 11, "failed")),
      task: vi.fn().mockResolvedValue(
        makeTask({ id: 11, conversation_id: 1, status: "failed", can_retry: true }),
      ),
      sendMessage,
      retryTask,
    });

    try {
      render(
        <AssistantWorkspacePage
          api={api}
          user={makeUser("analyst")}
          sources={sampleSources}
          documents={sampleDocs}
          conversations={[sampleConversations[0]]}
          refreshConversations={vi.fn().mockResolvedValue(undefined)}
        />,
      );

      const input = await screen.findByLabelText("经营问题");
      await user.type(input, "发送超时后点旧任务重试");
      await user.click(screen.getByRole("button", { name: "发起分析" }));
      await screen.findByRole("alert");

      // Click retry on the old failed task -> returns 409; must NOT wipe sendMessage's key.
      await user.click(await screen.findByRole("button", { name: "重新发起" }));
      await waitFor(() => expect(retryTask).toHaveBeenCalledTimes(1));

      await user.click(screen.getByRole("button", { name: "发起分析" }));
      await waitFor(() => expect(sendMessage).toHaveBeenCalledTimes(2));
      expect(sendMessage.mock.calls[0][4]).toBe("retry-409-key-1");
      expect(sendMessage.mock.calls[1][4]).toBe("retry-409-key-1");
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
