// @vitest-environment jsdom
/** N-4 step 2b: stale document scope in chat; retire / restore on the documents page. */

import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError, type ApiClient } from "./api";
import { AssistantWorkspacePage } from "./pages/AssistantWorkspacePage";
import { DocumentsWorkspacePage } from "./pages/DocumentsWorkspacePage";
import type { AssistantDataSource, CurrentUser, DocumentItem } from "./types";

function makeUser(role: CurrentUser["role"]): CurrentUser {
  return {
    id: 1,
    name: "测试用户",
    username: "tester",
    role,
    is_active: true,
    created_at: "2026-12-01T00:00:00Z",
    company_id: 10,
    company_name: "华东示例公司",
    membership_status: "approved",
  };
}

function makeDoc(overrides: Partial<DocumentItem> = {}): DocumentItem {
  return {
    id: 200,
    company_id: 10,
    uploaded_by_user_id: 1,
    name: "现行制度",
    content: "正文",
    source: "手工录入",
    status: "completed",
    error_message: null,
    min_view_role: "any",
    file_type: null,
    file_size: null,
    created_at: "2026-12-01T00:00:00Z",
    updated_at: "2026-12-01T00:00:00Z",
    ...overrides,
  };
}

const sources: AssistantDataSource[] = [
  { id: 100, name: "经营只读库", status: "ready", active_schema_snapshot_id: 5 },
];

function chatApi(sendMessage: ReturnType<typeof vi.fn>): ApiClient {
  const message = {
    id: 2,
    role: "assistant",
    content: null,
    status: "queued",
    analysis_task_id: 11,
    created_at: "2026-12-10T00:00:00Z",
    updated_at: "2026-12-10T00:00:00Z",
  };
  return {
    createConversation: vi.fn().mockResolvedValue({
      id: 1,
      title: "差旅",
      data_source_id: 100,
      created_at: "2026-12-10T00:00:00Z",
      updated_at: "2026-12-10T00:00:00Z",
    }),
    sendMessage,
    messages: vi.fn().mockResolvedValue([]),
    task: vi.fn().mockReturnValue(new Promise(() => undefined)),
    cancelTask: vi.fn(),
    retryTask: vi.fn(),
    _message: message,
  } as unknown as ApiClient;
}

function accepted(excluded: { id: number; name: string }[] = []) {
  const message = {
    id: 2,
    role: "assistant",
    content: null,
    status: "queued",
    analysis_task_id: 11,
    created_at: "2026-12-10T00:00:00Z",
    updated_at: "2026-12-10T00:00:00Z",
  };
  return {
    task_id: 11,
    status: "queued",
    user_message: { ...message, id: 1, role: "user", content: "差旅标准" },
    assistant_message: message,
    excluded_documents: excluded,
  };
}

function renderChat(api: ApiClient, refreshDocuments = vi.fn().mockResolvedValue(undefined)) {
  render(
    <AssistantWorkspacePage
      api={api}
      user={makeUser("analyst")}
      sources={sources}
      documents={[makeDoc(), makeDoc({ id: 201, name: "旧制度" })]}
      conversations={[]}
      refreshConversations={vi.fn().mockResolvedValue(undefined)}
      refreshDocuments={refreshDocuments}
    />,
  );
  return refreshDocuments;
}

async function ask() {
  await userEvent.type(screen.getByLabelText("经营问题"), "差旅标准是多少");
  await userEvent.click(screen.getByRole("button", { name: "发起分析" }));
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("N-4 chat: a stale document list", () => {
  it("leaves the scope to the server until the user changes it, and names what was left out", async () => {
    const sendMessage = vi.fn().mockResolvedValue(accepted([{ id: 201, name: "旧制度" }]));
    const refresh = renderChat(chatApi(sendMessage));
    await waitFor(() => expect(refresh).toHaveBeenCalled()); // on entering the page

    await ask();

    await waitFor(() => expect(sendMessage).toHaveBeenCalled());
    expect(sendMessage.mock.calls[0][2]).toBeUndefined();
    expect(await screen.findByText("以下资料已停用，本次未使用：旧制度")).toBeTruthy();
  });

  it("sends the user's own selection once they changed it", async () => {
    const sendMessage = vi.fn().mockResolvedValue(accepted());
    renderChat(chatApi(sendMessage));

    await userEvent.click(screen.getByRole("checkbox", { name: /旧制度/ }));
    await ask();

    await waitFor(() => expect(sendMessage).toHaveBeenCalled());
    expect(sendMessage.mock.calls[0][2]).toEqual([200]);
  });

  it("drops a document from a changed selection once it leaves the list (review #2097)", async () => {
    const sendMessage = vi.fn().mockResolvedValue(accepted());
    const props = {
      api: chatApi(sendMessage),
      user: makeUser("analyst"),
      sources,
      conversations: [],
      refreshConversations: vi.fn().mockResolvedValue(undefined),
      refreshDocuments: vi.fn().mockResolvedValue(undefined),
    };
    const third = makeDoc({ id: 202, name: "第三份" });
    const { rerender } = render(
      <AssistantWorkspacePage
        {...props}
        documents={[makeDoc(), makeDoc({ id: 201, name: "旧制度" }), third]}
      />,
    );
    await userEvent.click(screen.getByRole("checkbox", { name: /第三份/ })); // selection: 200, 201

    rerender(<AssistantWorkspacePage {...props} documents={[makeDoc(), third]} />); // 201 is gone
    await ask();

    await waitFor(() => expect(sendMessage).toHaveBeenCalled());
    expect(sendMessage.mock.calls[0][2]).toEqual([200]);
  });

  it("refreshes the document list when a send is refused", async () => {
    const sendMessage = vi
      .fn()
      .mockRejectedValue(new ApiError(422, "所选资料都已停用：旧制度。请重新勾选。"));
    const refresh = renderChat(chatApi(sendMessage));
    await waitFor(() => expect(refresh).toHaveBeenCalledTimes(1));

    await ask();

    expect(await screen.findByText(/所选资料都已停用/)).toBeTruthy();
    await waitFor(() => expect(refresh).toHaveBeenCalledTimes(2));
  });
});

describe("W1-3 chat: the deep analysis switch", () => {
  it("sends the depth only while the switch is on, and keeps it on after sending", async () => {
    const sendMessage = vi.fn().mockResolvedValue(accepted());
    renderChat(chatApi(sendMessage));

    await ask();
    await waitFor(() => expect(sendMessage).toHaveBeenCalledTimes(1));
    expect(sendMessage.mock.calls[0][3]).toBeUndefined();

    const deep = screen.getByRole<HTMLInputElement>("checkbox", { name: /深度分析/ });
    await waitFor(() => expect(deep.disabled).toBe(false));
    await userEvent.click(deep);
    await ask();
    await waitFor(() => expect(sendMessage).toHaveBeenCalledTimes(2));
    expect(sendMessage.mock.calls[1][3]).toBe("diagnostic");
    expect(deep.checked).toBe(true);

    await userEvent.click(screen.getByRole("button", { name: /新建|新会话|新对话/ }));
    expect(deep.checked).toBe(false);
  });

  it("is turned off when another conversation is opened", async () => {
    const conversation = (id: number, title: string) => ({
      id,
      title,
      data_source_id: 100,
      created_at: "2026-12-10T00:00:00Z",
      updated_at: "2026-12-10T00:00:00Z",
    });
    render(
      <AssistantWorkspacePage
        api={chatApi(vi.fn())}
        user={makeUser("analyst")}
        sources={sources}
        documents={[]}
        conversations={[conversation(1, "甲会话"), conversation(2, "乙会话")]}
        refreshConversations={vi.fn().mockResolvedValue(undefined)}
      />,
    );
    const deep = screen.getByRole<HTMLInputElement>("checkbox", { name: /深度分析/ });
    await userEvent.click(deep);
    expect(deep.checked).toBe(true);

    await userEvent.click(screen.getByRole("button", { name: /乙会话/ }));
    expect(deep.checked).toBe(false);
  });
});

describe("N-4 documents page: retire and restore", () => {
  it("lets an admin see retired documents and ask to restore one", async () => {
    const restoreDocument = vi.fn().mockResolvedValue({ id: 31, status: "pending_approval" });
    const api = {
      documentChunks: vi.fn().mockResolvedValue([]),
      retiredDocuments: vi.fn().mockResolvedValue([makeDoc({ id: 300, name: "旧制度" })]),
      restoreDocument,
    } as unknown as ApiClient;
    render(
      <DocumentsWorkspacePage
        api={api}
        user={makeUser("admin")}
        documents={[makeDoc()]}
        refreshDocuments={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    await userEvent.click(screen.getByRole("button", { name: "查看已停用资料" }));
    await userEvent.click(await screen.findByRole("button", { name: "申请恢复启用" }));

    await waitFor(() => expect(restoreDocument).toHaveBeenCalledWith(300, expect.any(String)));
    expect(await screen.findByText(/写操作 #31/)).toBeTruthy();
  });

  it("does not show retired documents to an analyst", () => {
    render(
      <DocumentsWorkspacePage
        api={{ documentChunks: vi.fn().mockResolvedValue([]) } as unknown as ApiClient}
        user={makeUser("analyst")}
        documents={[makeDoc()]}
        refreshDocuments={vi.fn().mockResolvedValue(undefined)}
      />,
    );
    expect(screen.queryByRole("button", { name: "查看已停用资料" })).toBeNull();
  });

  it("offers to retire a cited document that cannot be deleted", async () => {
    const retireDocument = vi.fn().mockResolvedValue({ id: 32, status: "pending_approval" });
    const api = {
      documentChunks: vi.fn().mockResolvedValue([]),
      deleteDocument: vi
        .fn()
        .mockRejectedValue(new ApiError(409, "该文档已被历史分析任务引用，不能删除，只能停用")),
      retireDocument,
    } as unknown as ApiClient;
    render(
      <DocumentsWorkspacePage
        api={api}
        user={makeUser("analyst")}
        documents={[makeDoc()]}
        refreshDocuments={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    await userEvent.click(screen.getByRole("button", { name: "删除" }));
    await userEvent.click(screen.getByRole("button", { name: "确认删除" }));
    await userEvent.click(await screen.findByRole("button", { name: "申请停用“现行制度”" }));

    await waitFor(() => expect(retireDocument).toHaveBeenCalledWith(200, expect.any(String)));
    expect(await screen.findByText(/写操作 #32/)).toBeTruthy();
  });
});

describe("W3-3 chat: the question length limit", () => {
  it("says how long the question is and sends nothing until it fits", async () => {
    const sendMessage = vi.fn().mockResolvedValue(accepted());
    const api = chatApi(sendMessage);
    renderChat(api);
    const box = screen.getByLabelText("经营问题");
    const button = screen.getByRole<HTMLButtonElement>("button", { name: "发起分析" });

    fireEvent.change(box, { target: { value: "问".repeat(1001) } });
    expect(screen.getByText(/一次最多 1000 字，现在 1001 字（已超出 1 字）/)).toBeTruthy();
    expect(box.getAttribute("aria-invalid")).toBe("true");
    expect(button.disabled).toBe(true);
    fireEvent.submit(box.closest("form")!);
    expect(api.createConversation).not.toHaveBeenCalled();

    // 1000 characters, one of them an emoji (two UTF-16 units), plus outer blanks.
    fireEvent.change(box, { target: { value: ` ${"问".repeat(999)}📈 ` } });
    expect(screen.queryByText(/一次最多 1000 字/)).toBeNull();
    expect(box.hasAttribute("aria-invalid")).toBe(false);
    await userEvent.click(button);
    await waitFor(() => expect(sendMessage).toHaveBeenCalledTimes(1));
  });

  it("shows a non-blocking hint for medium-length questions and does not show one below threshold", async () => {
    const sendMessage = vi.fn().mockResolvedValue(accepted());
    const api = chatApi(sendMessage);
    renderChat(api);
    const box = screen.getByLabelText("经营问题");
    const button = screen.getByRole<HTMLButtonElement>("button", { name: "发起分析" });

    fireEvent.change(box, { target: { value: "问".repeat(399) } });
    expect(screen.queryByText(/问题较长/)).toBeNull();

    fireEvent.change(box, { target: { value: "问".repeat(400) } });
    const mediumHint = screen.getByRole("status");
    expect(mediumHint.textContent).toContain("问题较长（当前 400/1000 字），建议拆成多个问题以获得更准确的分析");
    expect(button.disabled).toBe(false);

    fireEvent.change(box, { target: { value: "问".repeat(950) } });
    expect(screen.getByRole("status").textContent).toContain(
      "问题较长且接近上限（当前 950/1000 字，还可输入 50 字），建议拆成多个问题以获得更准确的分析",
    );
    expect(button.disabled).toBe(false);

    await userEvent.click(button);
    await waitFor(() => expect(sendMessage).toHaveBeenCalledTimes(1));
  });
});

describe("R6 documents page: pages that could not be read", () => {
  const show = (doc: DocumentItem) =>
    render(
      <DocumentsWorkspacePage
        api={{ documentChunks: vi.fn().mockResolvedValue([]) } as unknown as ApiClient}
        user={makeUser("analyst")}
        documents={[doc]}
        refreshDocuments={vi.fn().mockResolvedValue(undefined)}
      />,
    );

  it("names the pages of a PDF that held no text", async () => {
    show(makeDoc({ file_type: ".pdf", parse_report: { pages: 5, empty_pages: [3, 5] } }));
    expect((await screen.findByRole("note")).textContent).toContain("第 3、5 页没有可读取的文字");
  });

  it("says nothing when every page was read or nothing is known", async () => {
    for (const parse_report of [{ pages: 2, empty_pages: [] }, null, undefined]) {
      const { unmount } = show(makeDoc({ parse_report }));
      await screen.findByText("资料处理完成，但当前没有可展示的分块。");
      expect(screen.queryByRole("note")).toBeNull();
      unmount();
    }
  });
});
