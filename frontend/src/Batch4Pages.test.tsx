// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError, type ApiClient } from "./api";
import { ConfirmDialog } from "./components/ConfirmDialog";
import { UPLOADS_ENABLED } from "./config/features";
import {
  ApprovalsCenterPage,
  JSON_TRUNCATE_LIMIT,
  SafeJsonBlock,
} from "./pages/ApprovalsCenterPage";
import {
  DOC_POLL_BACKOFF_MS,
  DocumentsWorkspacePage,
} from "./pages/DocumentsWorkspacePage";
import { MemoryGlossaryPage } from "./pages/MemoryGlossaryPage";
import type {
  CurrentUser,
  DocumentItem,
  GlossaryTerm,
  MemoryItem,
  ReviewRequest,
  WriteOperation,
} from "./types";

function makeUser(role: CurrentUser["role"] = "admin"): CurrentUser {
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
    id: 101,
    company_id: 10,
    uploaded_by_user_id: 1,
    name: "华东区复盘纪要",
    content: "正文内容",
    source: "经营例会",
    status: "completed",
    error_message: null,
    min_view_role: "any",
    file_type: null,
    file_size: null,
    created_at: "2026-12-10T00:00:00Z",
    updated_at: "2026-12-10T00:00:00Z",
    ...overrides,
  };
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

describe("ConfirmDialog accessibility & busy lock", () => {
  it("exposes dialog/modal semantics, closes on Esc, restores focus, and locks while busy", async () => {
    const onCancel = vi.fn();
    const onConfirm = vi.fn();

    const trigger = document.createElement("button");
    trigger.textContent = "触发按钮";
    document.body.appendChild(trigger);
    trigger.focus();

    const { rerender } = render(
      <ConfirmDialog
        open
        title="确认删除"
        targetLabel="重要文档"
        description="删除不可恢复"
        busy={false}
        onCancel={onCancel}
        onConfirm={onConfirm}
      />,
    );

    const dialog = screen.getByRole("dialog");
    expect(dialog.getAttribute("aria-modal")).toBe("true");
    expect(screen.getByText("重要文档")).toBeTruthy();

    // Esc closes when not busy
    fireEvent.keyDown(document, { key: "Escape" });
    expect(onCancel).toHaveBeenCalledTimes(1);

    // Busy locks Esc and disables buttons
    rerender(
      <ConfirmDialog
        open
        title="确认删除"
        targetLabel="重要文档"
        description="删除不可恢复"
        busy
        onCancel={onCancel}
        onConfirm={onConfirm}
      />,
    );
    fireEvent.keyDown(document, { key: "Escape" });
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect((screen.getByRole("button", { name: "取消" }) as HTMLButtonElement).disabled).toBe(true);

    // Closing restores focus to trigger
    rerender(
      <ConfirmDialog
        open={false}
        title="确认删除"
        targetLabel="重要文档"
        description="删除不可恢复"
        busy={false}
        onCancel={onCancel}
        onConfirm={onConfirm}
      />,
    );
    expect(document.activeElement).toBe(trigger);
    trigger.remove();
  });
});

describe("DocumentsWorkspacePage (Batch 4)", () => {
  it("never mounts DocumentUploadPanel when UPLOADS_ENABLED=false, confirms delete, and hides writes for viewer", async () => {
    const deleteDocument = vi.fn().mockResolvedValue(makeDoc());
    const refreshDocuments = vi.fn().mockResolvedValue(undefined);
    const api = {
      documentChunks: vi.fn().mockResolvedValue([]),
      deleteDocument,
    } as unknown as ApiClient;

    const { container } = render(
      <DocumentsWorkspacePage
        api={api}
        user={makeUser("admin")}
        documents={[makeDoc()]}
        refreshDocuments={refreshDocuments}
      />,
    );

    expect(UPLOADS_ENABLED).toBe(false);
    expect(container.querySelectorAll('input[type="file"]').length).toBe(0);
    expect(screen.queryByLabelText("文档文件上传")).toBeNull();

    // Delete requires confirmation dialog showing document name
    await userEvent.click(screen.getByRole("button", { name: "删除" }));
    expect(screen.getByRole("dialog")).toBeTruthy();
    expect(screen.getAllByText("华东区复盘纪要").length).toBeGreaterThan(0);
    await userEvent.click(screen.getByRole("button", { name: "确认删除" }));
    await waitFor(() => expect(deleteDocument).toHaveBeenCalledWith(101));

    // Viewer cannot create or delete
    cleanup();
    render(
      <DocumentsWorkspacePage
        api={api}
        user={makeUser("viewer")}
        documents={[makeDoc({ uploaded_by_user_id: 99 })]}
        refreshDocuments={refreshDocuments}
      />,
    );
    expect(screen.queryByRole("button", { name: /录入文本资料/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "删除" })).toBeNull();
  });

  it("polls processing documents with backoff, pauses when hidden, and aborts on unmount", async () => {
    vi.useFakeTimers();
    let lastSignal: AbortSignal | undefined;
    const refreshDocuments = vi.fn().mockImplementation(async (signal?: AbortSignal) => {
      lastSignal = signal;
    });
    const api = { documentChunks: vi.fn().mockResolvedValue([]) } as unknown as ApiClient;

    const { unmount } = render(
      <DocumentsWorkspacePage
        api={api}
        user={makeUser("analyst")}
        documents={[makeDoc({ status: "processing" })]}
        refreshDocuments={refreshDocuments}
      />,
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(DOC_POLL_BACKOFF_MS[0]);
    });
    expect(refreshDocuments).toHaveBeenCalledTimes(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(DOC_POLL_BACKOFF_MS[1]);
    });
    expect(refreshDocuments).toHaveBeenCalledTimes(2);

    // Hidden pauses polling
    setVisibility("hidden");
    fireEvent(document, new Event("visibilitychange"));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30000);
    });
    expect(refreshDocuments).toHaveBeenCalledTimes(2);

    // Visible triggers immediate poll
    setVisibility("visible");
    await act(async () => {
      fireEvent(document, new Event("visibilitychange"));
      await Promise.resolve();
    });
    expect(refreshDocuments).toHaveBeenCalledTimes(3);

    // Unmount aborts in-flight controller
    unmount();
    expect(lastSignal?.aborted).toBe(true);
  });

  it("wires uploadDocument end-to-end when UPLOADS_ENABLED is mocked true", async () => {
    vi.resetModules();
    vi.doMock("./config/features", () => ({ UPLOADS_ENABLED: true }));
    try {
      const { DocumentsWorkspacePage: EnabledDocsPage } = await import(
        "./pages/DocumentsWorkspacePage"
      );
      const uploadedDoc = makeDoc({
        id: 202,
        name: "report.pdf",
        status: "processing",
      });
      const uploadDocument = vi.fn().mockResolvedValue(uploadedDoc);
      const refreshDocuments = vi.fn().mockResolvedValue(undefined);
      const api = {
        documentChunks: vi.fn().mockResolvedValue([]),
        uploadDocument,
      } as unknown as ApiClient;

      render(
        <EnabledDocsPage
          api={api}
          user={makeUser("analyst")}
          documents={[makeDoc()]}
          refreshDocuments={refreshDocuments}
        />,
      );

      const input = screen.getByLabelText("选择上传文档") as HTMLInputElement;
      const file = new File(["pdf-bytes"], "report.pdf", {
        type: "application/pdf",
      });
      await userEvent.upload(input, file);

      await waitFor(() => {
        expect(uploadDocument).toHaveBeenCalledWith(file);
        expect(refreshDocuments).toHaveBeenCalledTimes(1);
        expect(screen.getByRole("status").textContent).toContain("report.pdf");
      });
    } finally {
      vi.doUnmock("./config/features");
      vi.resetModules();
    }
  });
});

describe("MemoryGlossaryPage (Batch 4)", () => {
  it("shows the core-memory notice only when the feature is off", async () => {
    const make = (used: boolean) =>
      ({
        coreMemoryBlocks: vi.fn().mockResolvedValue([]),
        coreMemoryStatus: vi.fn().mockResolvedValue({ used_for_analysis: used }),
      }) as unknown as ApiClient;
    const notice = "核心记忆功能未启用，保存的内容不影响分析。";

    render(<MemoryGlossaryPage api={make(false)} user={makeUser("viewer")} />);
    await waitFor(() => expect(screen.getByText(notice)).toBeTruthy());

    cleanup();
    const on = make(true);
    render(<MemoryGlossaryPage api={on} user={makeUser("viewer")} />);
    await waitFor(() => expect(on.coreMemoryStatus).toHaveBeenCalled());
    expect(screen.queryByText(notice)).toBeNull();
  });

  it("allows viewer core-block edit and approved glossary view only; allows admin glossary retire with confirm", async () => {
    const updateCoreMemoryBlock = vi.fn().mockResolvedValue({
      id: 1,
      block_key: "user_preferences",
      content: "偏好看华东区",
      version: 2,
      updated_by: 1,
      created_at: "2026-12-10T00:00:00Z",
      updated_at: "2026-12-10T01:00:00Z",
    });
    const retireGlossaryTerm = vi.fn().mockResolvedValue({});
    const sampleTerm: GlossaryTerm = {
      id: 5,
      term: "回款率",
      aliases: ["收款率"],
      definition: "已收款除以应收总额",
      kind: "metric",
      metric_definition_ref: null,
      status: "approved",
      version: 1,
      created_by: 1,
      created_at: "2026-12-10T00:00:00Z",
      approved_by: 1,
      approved_at: "2026-12-10T00:00:00Z",
      retired_by: null,
      retired_at: null,
    };
    const sampleMem: MemoryItem = {
      id: 7,
      user_id: 1,
      source_task_id: 12,
      layer: "episodic",
      status: "flagged",
      content: { summary: "华南口径备忘" },
      confidence: 0.8,
      importance: 0.7,
      use_count: 1,
      last_used_at: null,
      expires_at: null,
      superseded_by_id: null,
      created_at: "2026-12-10T00:00:00Z",
    };

    const api = {
      coreMemoryBlocks: vi.fn().mockResolvedValue([]),
      coreMemoryStatus: vi.fn().mockResolvedValue({ used_for_analysis: true }),
      updateCoreMemoryBlock,
      deleteCoreMemoryBlock: vi.fn().mockResolvedValue({ deleted: true, block_key: "user_preferences" }),
      memories: vi.fn().mockResolvedValue([sampleMem]),
      memoryAudit: vi.fn().mockResolvedValue([]),
      glossary: vi.fn().mockResolvedValue([sampleTerm]),
      retireGlossaryTerm,
    } as unknown as ApiClient;

    // 1. Viewer saves personal core block and sees glossary without admin controls
    render(<MemoryGlossaryPage api={api} user={makeUser("viewer")} />);
    const prefBox = screen.getByLabelText(/user_preferences/);
    await userEvent.type(prefBox, "偏好看华东区");
    await userEvent.click(screen.getAllByRole("button", { name: "保存" })[0]);
    await waitFor(() =>
      expect(updateCoreMemoryBlock).toHaveBeenCalledWith("user_preferences", "偏好看华东区"),
    );

    await userEvent.click(screen.getByRole("tab", { name: "公司术语表" }));
    await waitFor(() => expect(screen.getByText(/回款率/)).toBeTruthy());
    expect(screen.queryByRole("button", { name: "停用术语" })).toBeNull();
    expect(screen.queryByRole("button", { name: "创建术语草稿" })).toBeNull();

    // 2. Admin can retire term via ConfirmDialog
    cleanup();
    render(<MemoryGlossaryPage api={api} user={makeUser("admin")} />);
    await userEvent.click(screen.getByRole("tab", { name: "公司术语表" }));
    await userEvent.click(await screen.findByRole("button", { name: "停用术语" }));
    expect(screen.getByRole("dialog")).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "确认停用" }));
    await waitFor(() => expect(retireGlossaryTerm).toHaveBeenCalledWith(5));
  });
});

describe("ApprovalsCenterPage & SafeJsonBlock (Batch 4)", () => {
  it("renders draft_error states explicitly, confirms reject, and truncates long write JSON safely", async () => {
    const longPayload = {
      xss: '<img src=x onerror="alert(1)">',
      note: "A".repeat(JSON_TRUNCATE_LIMIT + 300),
    };
    const reviews: ReviewRequest[] = [
      {
        id: 1,
        task_id: 10,
        task_question: "华东区销售额",
        status: "pending",
        reason_code: "review_policy_strict",
        report_draft: null,
        draft_error: "missing",
        created_at: "2026-12-10T00:00:00Z",
      },
      {
        id: 2,
        task_id: 11,
        task_question: "华南区回款",
        status: "pending",
        reason_code: "review_policy_strict",
        report_draft: null,
        draft_error: "invalid",
        created_at: "2026-12-10T00:00:00Z",
      },
    ];
    const writeOp: WriteOperation = {
      id: 33,
      task_id: 10,
      tool_name: "save_report",
      risk: "medium",
      arguments: longPayload,
      status: "pending_approval",
      result: null,
      error_code: null,
      decided_at: null,
      applied_at: null,
      undo_until: null,
      undone_at: null,
      created_at: "2026-12-10T00:00:00Z",
    };

    const rejectReview = vi.fn().mockResolvedValue({ task_id: 10, status: "partial", review_status: "rejected" });
    const api = {
      reviewRequests: vi.fn().mockResolvedValue(reviews),
      approveReview: vi.fn().mockResolvedValue({}),
      rejectReview,
      writeOperations: vi.fn().mockResolvedValue([writeOp]),
      writeOperation: vi.fn().mockResolvedValue(writeOp),
      approveWriteOperation: vi.fn().mockResolvedValue(writeOp),
      rejectWriteOperation: vi.fn().mockResolvedValue(writeOp),
      undoWriteOperation: vi.fn().mockResolvedValue(writeOp),
    } as unknown as ApiClient;

    const { container } = render(
      <ApprovalsCenterPage api={api} user={makeUser("admin")} />,
    );

    await waitFor(() => {
      expect(screen.getByText(/草稿缺失/)).toBeTruthy();
      expect(screen.getByText(/草稿无法解析/)).toBeTruthy();
    });

    // Reject review triggers ConfirmDialog
    await userEvent.click(screen.getAllByRole("button", { name: "驳回报告" })[0]);
    expect(screen.getByRole("dialog")).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "确认驳回" }));
    await waitFor(() => expect(rejectReview).toHaveBeenCalledWith(1, ""));

    // Switch to Write Operations tab: safe plain-text JSON with >2000 truncation & expand toggle
    await userEvent.click(screen.getByRole("tab", { name: "写操作审批" }));
    await userEvent.click(await screen.findByRole("button", { name: /操作 #33/ }));

    await waitFor(() => expect(screen.getByText(/已截断/)).toBeTruthy());
    expect(container.querySelector("img")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "展开" }));
    expect(screen.queryByText(/已截断/)).toBeNull();
    expect(screen.getByRole("button", { name: "收起" })).toBeTruthy();
  });

  it("shows the whole draft before approval and cannot approve without one (W0-2b)", async () => {
    const reviews: ReviewRequest[] = [
      {
        id: 3,
        task_id: 12,
        task_question: "八月销售",
        status: "pending",
        reason_code: "review_policy_strict",
        report_draft: {
          executive_summary: "摘要",
          data_evidence: [{ evidence_id: "d1", purpose: "月度销售", columns: ["销售额"], rows: [[123456]] }],
          document_findings: [{ statement: "客户减少采购", citation_chunk_ids: [8] }],
          document_citations: [{ chunk_id: 8, document_id: 1, excerpt: "采购计划缩减", score: null }],
          recommendations: [{ action: "复核客户计划" }],
          limitations: [{ message: "九月数据未入库" }],
        },
        draft_error: null,
        created_at: "2026-12-10T00:00:00Z",
      },
      {
        id: 4,
        task_id: 13,
        task_question: "无草稿",
        status: "pending",
        reason_code: "review_policy_strict",
        report_draft: null,
        draft_error: "missing",
        created_at: "2026-12-10T00:00:00Z",
      },
    ];
    const api = {
      reviewRequests: vi.fn().mockResolvedValue(reviews),
      approveReview: vi.fn().mockResolvedValue({}),
      rejectReview: vi.fn(),
      writeOperations: vi.fn().mockResolvedValue([]),
    } as unknown as ApiClient;

    render(<ApprovalsCenterPage api={api} user={makeUser("admin")} />);

    await waitFor(() => expect(screen.getByText(/123456/)).toBeTruthy());
    for (const text of [/客户减少采购/, /采购计划缩减/, /复核客户计划/, /九月数据未入库/]) {
      expect(screen.getByText(text)).toBeTruthy();
    }
    const approve = screen.getAllByRole("button", { name: "批准发布" });
    expect((approve[0] as HTMLButtonElement).disabled).toBe(false);
    expect((approve[1] as HTMLButtonElement).disabled).toBe(true);
  });

  it("lets an admin approve or, once confirmed, reject a budget request (#341)", async () => {
    const request = {
      id: 7,
      task_id: 70,
      user_name: "小王",
      amount: "0.15",
      requested_at: "2026-12-26T00:00:00Z",
      expires_at: "2026-12-27T00:00:00Z",
    };
    const budgetApprovals = vi.fn().mockResolvedValue([request]);
    const approveBudget = vi.fn().mockRejectedValue(new ApiError(409, "公司本月的模型额度不够，不能批准。"));
    const rejectBudget = vi.fn().mockResolvedValue({ task_id: 70, status: "incomplete" });
    const api = {
      reviewRequests: vi.fn().mockResolvedValue([]),
      writeOperations: vi.fn().mockResolvedValue([]),
      budgetApprovals,
      approveBudget,
      rejectBudget,
    } as unknown as ApiClient;
    render(<ApprovalsCenterPage api={api} user={makeUser("admin")} />);
    await userEvent.click(screen.getByRole("tab", { name: "追加预算申请" }));

    expect(await screen.findByText("小王 申请再用一份预算，最多 $0.15")).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "批准追加" }));
    expect((await screen.findByRole("alert")).textContent).toContain("公司本月的模型额度不够");
    expect(approveBudget).toHaveBeenCalledWith(7);

    await userEvent.click(screen.getByRole("button", { name: "拒绝追加" }));
    expect(rejectBudget).not.toHaveBeenCalled();
    budgetApprovals.mockResolvedValue([]);
    await userEvent.click(screen.getByRole("button", { name: "确认拒绝" }));
    expect(await screen.findByText("当前没有需要你处理的追加预算申请。")).toBeTruthy();
    expect(rejectBudget).toHaveBeenCalledWith(7);

    cleanup();
    render(<ApprovalsCenterPage api={api} user={makeUser("analyst")} />);
    expect(screen.queryByRole("tab", { name: "追加预算申请" })).toBeNull();
  });

  it("hides report review tab for non-admin and calls onUnauthorized on 401", async () => {
    const onUnauthorized = vi.fn();
    const reviewRequests = vi.fn();
    const api = {
      reviewRequests,
      writeOperations: vi.fn().mockRejectedValue(new ApiError(401, "未登录")),
    } as unknown as ApiClient;

    render(
      <ApprovalsCenterPage
        api={api}
        user={makeUser("analyst")}
        onUnauthorized={onUnauthorized}
      />,
    );

    expect(screen.queryByRole("tab", { name: /报告人工审核/ })).toBeNull();
    expect(reviewRequests).not.toHaveBeenCalled();
    await waitFor(() => expect(onUnauthorized).toHaveBeenCalledTimes(1));

    // Also sanity-check SafeJsonBlock directly for short JSON (no expand button)
    cleanup();
    render(<SafeJsonBlock label="短参数" value={{ a: 1 }} />);
    expect(screen.queryByRole("button", { name: "展开" })).toBeNull();
  });
});
