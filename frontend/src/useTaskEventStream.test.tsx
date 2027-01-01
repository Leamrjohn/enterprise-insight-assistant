// @vitest-environment jsdom
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiClient } from "./api";
import {
  SSE_RECONNECT_BACKOFF_MS,
  createSseParser,
  useTaskEventStream,
} from "./hooks/useTaskEventStream";
import { AssistantWorkspacePage } from "./pages/AssistantWorkspacePage";
import type {
  AssistantDataSource,
  Conversation,
  ConversationMessage,
  CurrentUser,
  DocumentItem,
  Task,
} from "./types";

function makeSseResponse(chunks: string[], status = 200): Response {
  const encoder = new TextEncoder();
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) {
        controller.enqueue(encoder.encode(chunk));
      }
      controller.close();
    },
  });
  return new Response(stream, {
    status,
    headers: { "Content-Type": "text/event-stream" },
  });
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("createSseParser", () => {
  it("parses split chunks, CRLF, multi-line data, and ignores keepalive comments", () => {
    const parser = createSseParser();
    const part1 = parser.feed(": keepalive\r\n\r\nid: 10\r\nevent: prog");
    expect(part1).toEqual([]);

    const part2 = parser.feed(
      'ress\r\ndata: {"event_id":10,\r\ndata: "message":"正在查询经营数据库…"}\r\n\r\n',
    );
    expect(part2).toEqual([
      {
        id: "10",
        event: "progress",
        data: '{"event_id":10,\n"message":"正在查询经营数据库…"}',
      },
    ]);

    const part3 = parser.feed('event: done\ndata: {"status":"completed"}');
    expect(part3).toEqual([]);
    expect(parser.flush()).toEqual([
      { event: "done", data: '{"status":"completed"}' },
    ]);
  });
});

describe("ApiClient.streamTaskEvents", () => {
  it("sends Authorization Bearer and Last-Event-ID via fetch", async () => {
    const fetchSpy = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValue(makeSseResponse([]));
    const client = new ApiClient("jwt-secret-token");

    await client.streamTaskEvents(5, 88, { lastEventId: 12 });

    expect(fetchSpy).toHaveBeenCalledTimes(1);
    const [url, init] = fetchSpy.mock.calls[0];
    expect(url).toBe("/api/conversations/5/tasks/88/events");
    expect(init?.method).toBe("GET");
    expect(init?.headers).toEqual({
      Accept: "text/event-stream",
      Authorization: "Bearer jwt-secret-token",
      "Last-Event-ID": "12",
    });
  });
});

function StreamProbe({
  api,
  onDone,
  onUnauthorized,
}: {
  api: ApiClient;
  onDone?: () => void;
  onUnauthorized?: () => void;
}) {
  const state = useTaskEventStream({
    api,
    conversationId: 1,
    taskId: 11,
    enabled: true,
    onDone,
    onUnauthorized,
  });
  return (
    <div>
      <span data-testid="fallback">{String(state.fallbackToPolling)}</span>
      <span data-testid="last-id">{String(state.lastEventId ?? "")}</span>
      <ul>
        {state.steps.map((step) => (
          <li key={step.event_id}>{step.message}</li>
        ))}
      </ul>
    </div>
  );
}

describe("useTaskEventStream", () => {
  it("reconnects with Last-Event-ID after premature EOF and finishes on done", async () => {
    vi.useFakeTimers();
    const calls: Array<number | null | undefined> = [];
    const onDone = vi.fn();

    const streamTaskEvents = vi
      .fn()
      .mockImplementation(async (_cid, _tid, opts) => {
        calls.push(opts?.lastEventId);
        if (calls.length === 1) {
          return makeSseResponse([
            'id: 101\nevent: progress\ndata: {"event_id":101,"type":"stage_started","stage":"querying_data","status":"running","message":"正在查询经营数据库…","created_at":null,"terminal":false}\n\n',
          ]);
        }
        return makeSseResponse([
          'id: 102\nevent: progress\ndata: {"event_id":102,"type":"stage_started","stage":"composing_report","status":"running","message":"正在核对数据与引用依据…","created_at":null,"terminal":false}\n\n',
          'event: done\ndata: {"task_id":11,"status":"completed","message":"分析已完成"}\n\n',
        ]);
      });

    const api = { streamTaskEvents } as unknown as ApiClient;
    render(<StreamProbe api={api} onDone={onDone} />);

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText("正在查询经营数据库…")).toBeTruthy();
    expect(calls).toEqual([null]);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(SSE_RECONNECT_BACKOFF_MS[0] + 10);
    });

    expect(calls).toEqual([null, 101]);
    expect(screen.getByText("正在核对数据与引用依据…")).toBeTruthy();
    expect(screen.getByTestId("last-id").textContent).toBe("102");
    expect(onDone).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("fallback").textContent).toBe("false");
  });

  it("falls back to polling after exhausting reconnect attempts", async () => {
    vi.useFakeTimers();
    const streamTaskEvents = vi
      .fn()
      .mockRejectedValue(new Error("network down"));
    const api = { streamTaskEvents } as unknown as ApiClient;

    render(<StreamProbe api={api} />);

    for (const delay of SSE_RECONNECT_BACKOFF_MS) {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(delay + 10);
      });
    }

    expect(streamTaskEvents).toHaveBeenCalledTimes(
      SSE_RECONNECT_BACKOFF_MS.length + 1,
    );
    expect(screen.getByTestId("fallback").textContent).toBe("true");
  });

  it("stops reconnecting when the server closes every stream at once", async () => {
    vi.useFakeTimers();
    const streamTaskEvents = vi
      .fn()
      .mockImplementation(async () => makeSseResponse([]));
    const api = { streamTaskEvents } as unknown as ApiClient;

    render(<StreamProbe api={api} />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });

    expect(streamTaskEvents).toHaveBeenCalledTimes(
      SSE_RECONNECT_BACKOFF_MS.length + 1,
    );
    expect(screen.getByTestId("fallback").textContent).toBe("true");
  });

  it("triggers onUnauthorized immediately on 401 without reconnecting", async () => {
    const onUnauthorized = vi.fn();
    const streamTaskEvents = vi
      .fn()
      .mockResolvedValue(new Response(null, { status: 401 }));
    const api = { streamTaskEvents } as unknown as ApiClient;

    render(<StreamProbe api={api} onUnauthorized={onUnauthorized} />);

    await waitFor(() => expect(onUnauthorized).toHaveBeenCalledTimes(1));
    expect(streamTaskEvents).toHaveBeenCalledTimes(1);
  });
});

describe("AssistantWorkspacePage SSE integration", () => {
  const user: CurrentUser = {
    id: 1,
    name: "分析员",
    username: "analyst1",
    role: "analyst",
    is_active: true,
    created_at: "2026-12-01T00:00:00Z",
    company_id: 10,
    company_name: "华东示例公司",
    membership_status: "approved",
  };
  const sources: AssistantDataSource[] = [
    { id: 100, name: "经营只读库", status: "ready", active_schema_snapshot_id: 5 },
  ];
  const documents: DocumentItem[] = [];
  const conversations: Conversation[] = [
    {
      id: 1,
      title: "华东销售分析",
      data_source_id: 100,
      created_at: "2026-12-10T00:00:00Z",
      updated_at: "2026-12-10T01:00:00Z",
    },
  ];

  const runningMessages: ConversationMessage[] = [
    {
      id: 11,
      role: "user",
      content: "华东销售额如何？",
      status: "completed",
      analysis_task_id: null,
      created_at: "2026-12-10T01:00:00Z",
      updated_at: "2026-12-10T01:00:00Z",
    },
    {
      id: 12,
      role: "assistant",
      content: "",
      status: "running",
      analysis_task_id: 11,
      created_at: "2026-12-10T01:00:01Z",
      updated_at: "2026-12-10T01:00:01Z",
    },
  ];

  const runningTask: Task = {
    id: 11,
    conversation_id: 1,
    status: "running",
    stage: "querying_data",
    attempt_count: 1,
    duration_ms: null,
    error_type: null,
    error_message: null,
    result_summary: null,
    assistant_message_id: 12,
    assistant_content: null,
    report: null,
    report_draft: null,
    review: null,
    observability: null,
    created_at: "2026-12-10T01:00:00Z",
    updated_at: "2026-12-10T01:00:01Z",
  };

  it("renders Chinese progress steps from SSE and fetches final verified task on done", async () => {
    const completedTask: Task = {
      ...runningTask,
      status: "completed",
      stage: "completed",
      result_summary: "华东销售额 100 万",
      assistant_content: "华东销售额 100 万",
      report: {
        executive_summary: "华东销售额 100 万。",
        confirmed_facts: [{ statement: "华东销售额 100 万。" }],
        limitations: [],
      },
      render_mode: "report",
    };

    let resolveDone!: () => void;
    const gate = new Promise<void>((r) => {
      resolveDone = r;
    });
    const encoder = new TextEncoder();
    const stream = new ReadableStream<Uint8Array>({
      async start(controller) {
        controller.enqueue(
          encoder.encode(
            'id: 1\nevent: progress\ndata: {"event_id":1,"type":"stage_started","stage":"querying_data","status":"running","message":"正在查询经营数据库…","created_at":null,"terminal":false}\n\n',
          ),
        );
        await gate;
        controller.enqueue(
          encoder.encode(
            'event: done\ndata: {"task_id":11,"status":"completed","message":"分析已完成"}\n\n',
          ),
        );
        controller.close();
      },
    });

    const api = {
      messages: vi.fn().mockResolvedValue(runningMessages),
      task: vi
        .fn()
        .mockResolvedValueOnce(runningTask)
        .mockResolvedValueOnce(completedTask),
      streamTaskEvents: vi
        .fn()
        .mockResolvedValue(
          new Response(stream, {
            status: 200,
            headers: { "Content-Type": "text/event-stream" },
          }),
        ),
    } as unknown as ApiClient;

    render(
      <AssistantWorkspacePage
        api={api}
        user={user}
        sources={sources}
        documents={documents}
        conversations={conversations}
        refreshConversations={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    await waitFor(() =>
      expect(screen.getByText("正在查询经营数据库…")).toBeTruthy(),
    );
    expect(api.task).toHaveBeenCalledTimes(1);

    resolveDone();

    await waitFor(() =>
      expect(screen.getAllByText("华东销售额 100 万。").length).toBeGreaterThan(0),
    );
    expect(api.task).toHaveBeenCalledTimes(2);
  });

  const renderPage = (api: ApiClient) =>
    render(
      <AssistantWorkspacePage
        api={api}
        user={user}
        sources={sources}
        documents={documents}
        conversations={conversations}
        refreshConversations={vi.fn().mockResolvedValue(undefined)}
      />,
    );

  const done: Task = {
    ...runningTask,
    status: "completed",
    stage: "completed",
    assistant_content: "华东销售额 100 万",
    report: {
      executive_summary: "华东销售额 100 万。",
      confirmed_facts: [{ statement: "华东销售额 100 万。" }],
      limitations: [],
    },
    render_mode: "report",
  };

  const openStream = () => new Response(new ReadableStream<Uint8Array>());

  // One act per second: React only registers new timers when an act ends.
  const runSeconds = async (seconds: number) => {
    for (let i = 0; i < seconds; i += 1) {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1000);
      });
    }
  };

  it("keeps task status fresh while the stream is connected", async () => {
    vi.useFakeTimers();
    const api = {
      messages: vi.fn().mockResolvedValue(runningMessages),
      task: vi.fn().mockResolvedValueOnce(runningTask).mockResolvedValue(done),
      streamTaskEvents: vi.fn().mockResolvedValue(openStream()),
    } as unknown as ApiClient;

    renderPage(api);
    await runSeconds(15);

    expect(screen.getAllByText("华东销售额 100 万。").length).toBeGreaterThan(0);
  });

  it.each([
    ["the refresh after done fails", new Error("boom")],
    ["the task was requeued before the refresh after done", runningTask],
  ])("recovers by polling when %s", async (_name, afterDone) => {
    vi.useFakeTimers();
    const task = vi.fn().mockResolvedValueOnce(runningTask);
    if (afterDone instanceof Error) task.mockRejectedValueOnce(afterDone);
    else task.mockResolvedValueOnce(afterDone);
    task.mockResolvedValue(done);
    const api = {
      messages: vi.fn().mockResolvedValue(runningMessages),
      task,
      streamTaskEvents: vi
        .fn()
        .mockImplementation(async () =>
          makeSseResponse(['event: done\ndata: {"status":"completed"}\n\n']),
        ),
    } as unknown as ApiClient;

    renderPage(api);
    await runSeconds(15);

    expect(screen.getAllByText("华东销售额 100 万。").length).toBeGreaterThan(0);
  });
});
