// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ReportView } from "./App";
import type { Report, Task } from "./types";

const report = {
  executive_summary: "华东区销售额为 100 万元。",
  confirmed_facts: [{ fact_id: "fact-1", statement: "华东区销售额为 100 万元。", data_evidence_ids: ["data-1"] }],
  hypotheses: [],
  recommendations: [],
  data_evidence: [{ evidence_id: "data-1", purpose: "销售额", columns: ["销售额"], rows: [[100]] }],
  document_citations: [],
  limitations: [],
} as unknown as Report;

function task(overrides: Partial<Task>): Task {
  return {
    id: 1, conversation_id: 1, status: "completed", stage: "completed", attempt_count: 1, duration_ms: 10,
    error_type: null, error_message: null, result_summary: "华东区销售额为 100 万元。", assistant_message_id: 2,
    assistant_content: "华东区销售额为 100 万元。", report, report_draft: null, review: null, observability: null,
    created_at: null, updated_at: null, ...overrides,
  };
}

afterEach(cleanup);

describe("ReportView render mode (P0.5)", () => {
  it("shows a short answer with the reason, and expands to the full report on click", async () => {
    render(<ReportView report={report} task={task({ render_mode: "answer", render_reason: "auto_default_answer" })} />);

    expect(screen.getByRole("heading", { name: "回答" })).toBeTruthy();
    expect(screen.getByText(/简单问题默认简答/)).toBeTruthy();
    expect(screen.queryByText("数据证据")).toBeNull();

    await userEvent.click(screen.getByRole("button", { name: "展开完整报告" }));

    expect(screen.getByRole("heading", { name: "经营分析结果" })).toBeTruthy();
    expect(screen.getByText("数据证据")).toBeTruthy();
  });

  it("shows the full report directly when the backend chose report", () => {
    render(<ReportView report={report} task={task({ render_mode: "report", render_reason: "auto_diagnostic" })} />);

    expect(screen.getByRole("heading", { name: "经营分析结果" })).toBeTruthy();
    expect(screen.getByText(/这是诊断类问题/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "展开完整报告" })).toBeNull();
  });

  it("marks an unreviewed cause and lists directions apart from advice (W2-3)", () => {
    const withCauses = {
      ...report,
      hypotheses: [{ statement: "可能原因（未核验）：大客户未续约。", support_level: "low", unverified: true, reasoning: "续约日期已过" }],
      recommendations: [
        { action: "跟进续约", rationale: "续约停滞", priority: "high", kind: "action" },
        { action: "核对续约进度", rationale: "可能影响销售额", priority: "medium", kind: "direction", verification_metric: "比较续约前后的销售额" },
      ],
    } as unknown as Report;
    render(<ReportView report={withCauses} task={task({})} />);

    const group = (title: string) => screen.getByRole("heading", { name: title }).parentElement!.textContent;
    expect(group("可能原因")).toContain("未核验");
    expect(group("可能原因")).not.toContain("支持度");
    expect(group("可能原因")).toContain("续约日期已过");
    expect(group("建议行动")).not.toContain("核对续约进度");
    expect(group("待验证方向")).toContain("核对续约进度");
    expect(group("待验证方向")).toContain("验证方法：比较续约前后的销售额");
  });

  it("keeps the old full-report view for tasks finished before P0.5", () => {
    render(<ReportView report={report} task={task({})} />);

    expect(screen.getByRole("heading", { name: "经营分析结果" })).toBeTruthy();
  });

  it("says why a failed task failed, not a generic hint (W1-1)", () => {
    const tooLong = "问题或对话太长，请缩小范围后再问。";
    const failed = { status: "failed", report: null, error_message: "分析工作流未能生成可返回的结果。" } as const;
    const { rerender } = render(<ReportView report={null} task={task({ ...failed, assistant_content: tooLong })} />);
    expect(screen.getByRole("alert").textContent).toContain(tooLong);
    expect(screen.getByRole("alert").textContent).not.toContain("数据源快照");

    for (const assistant_content of [null, failed.error_message]) {
      rerender(<ReportView report={null} task={task({ ...failed, assistant_content })} />);
      expect(screen.getByRole("alert").textContent).toContain("请检查数据源快照");
    }
  });

  it("shows a draft awaiting review with its notice once, even in answer mode", () => {
    render(<ReportView report={report} task={task({
      status: "awaiting_review", render_mode: "answer", render_reason: "auto_default_answer",
      review: { id: 1, status: "pending", reason_code: "review_policy_strict", decision_note: null, reviewed_at: null },
    })} />);

    expect(screen.getByRole("heading", { name: "经营分析结果" })).toBeTruthy();
    const notice = screen.getByText(/公司开启了严格审核/);
    expect(notice.textContent?.match(/正式结论发布/g)?.length).toBe(1);
  });

  it("says a completed task answered only partly, in both views (decision 42)", async () => {
    const partial = task({
      render_mode: "answer",
      report: { ...report, limitations: [{ message: "缺少原因资料。" }] },
      answer_result: { kind: "partial_answer", reason_code: "report_partial" },
    });
    render(<ReportView report={partial.report} task={partial} />);
    expect(screen.getByText("部分回答")).toBeTruthy();

    await userEvent.click(screen.getByRole("button", { name: "展开完整报告" }));

    expect(screen.getByText("部分回答")).toBeTruthy();
    expect(screen.getByRole("status").textContent).toContain("缺少原因资料。");
    expect(screen.queryByRole("heading", { name: "资料限制" })).toBeNull();
  });

  it("says an incomplete task with an empty report got no answer (codex #2241)", async () => {
    const empty = task({
      status: "incomplete", render_mode: "answer",
      report: { ...report, confirmed_facts: [], limitations: [{ message: "未检索到证据。" }] },
      answer_result: { kind: "cannot_answer", reason_code: "insufficient_evidence_empty_report" },
    });
    render(<ReportView report={empty.report} task={empty} />);
    await userEvent.click(screen.getByRole("button", { name: "展开完整报告" }));

    const banner = screen.getByRole("status").textContent;
    expect(banner).toContain("本次没有得到答案");
    expect(banner).toContain("未检索到证据。");
    expect(screen.queryByText("已完成")).toBeNull();
    expect(screen.queryByRole("heading", { name: "资料限制" })).toBeNull();
  });

  const note = {
    wanted: "回答你的问题：8月销售额为什么下降？",
    done: ["尝试查询经营数据。"],
    met: ["查询经营数据超时。"],
    stopped: "本次分析超过了总时限，所以停止。",
    advice: "把问题拆小后重新提问。",
  };

  it.each([
    ["failed", { status: "failed", report: null }],
    ["cancelled", { status: "cancelled", report: null }],
    ["incomplete without a report", { status: "incomplete", report: null }],
    ["incomplete with an empty report", { status: "incomplete", render_mode: "report" }],
    ["incomplete shown as a short answer", { status: "incomplete", render_mode: "answer" }],
    ["rejected", {
      status: "incomplete", report: null,
      review: { id: 1, status: "rejected", reason_code: "review_policy_strict", decision_note: "证据不足。", reviewed_at: null },
    }],
  ] as Array<[string, Partial<Task>]>)("explains an unfinished task in five parts: %s (W4-4)", (_name, overrides) => {
    const unfinished = task({ ...overrides, unfinished_explanation: note });
    render(<ReportView report={unfinished.report} task={unfinished} />);

    expect(screen.getAllByRole("term").map((item) => item.textContent)).toEqual(
      ["想做什么", "做了什么", "遇到什么", "为什么停", "建议"],
    );
    expect(screen.getByText(note.stopped)).toBeTruthy();
    expect(screen.queryByText(/后端尚未返回|请检查数据源快照/)).toBeNull();
    // Inside a live region a screen reader would read all five parts in one go (#325).
    expect(screen.getByText(note.stopped).closest('[role="alert"], [role="status"], [aria-live]')).toBeNull();
  });

  it("still announces that a task failed, with the hint when there is no explanation (#325)", () => {
    const failed = task({ status: "failed", report: null, error_message: "分析超时。", assistant_content: null });
    const { rerender } = render(<ReportView report={null} task={failed} />);
    expect(screen.getByRole("alert").textContent).toContain("分析超时。");
    expect(screen.getByRole("alert").textContent).toContain("请检查数据源快照");

    rerender(<ReportView report={null} task={{ ...failed, unfinished_explanation: note }} />);
    expect(screen.getByRole("alert").textContent).toContain("分析超时。");
  });

  it("keeps the old hint when there is no explanation", () => {
    render(<ReportView report={null} task={task({ status: "incomplete", report: null, unfinished_explanation: null })} />);

    expect(screen.queryByRole("term")).toBeNull();
    expect(screen.getByText(/后端尚未返回/)).toBeTruthy();
  });

  it("shows why a report was rejected, not the draft", () => {
    render(<ReportView report={null} task={task({
      status: "partial", report: null,
      review: { id: 1, status: "rejected", reason_code: "review_policy_strict", decision_note: "证据不足。", reviewed_at: null },
    })} />);

    expect(screen.getByRole("heading", { name: "报告未发布" })).toBeTruthy();
    expect(screen.getByRole("status").textContent).toContain("驳回理由：证据不足。");
  });
});

describe("ReportView feedback controls (N7)", () => {
  it("shows feedback buttons on completed/partial reports in both modes, and hides them elsewhere", () => {
    const onSubmitFeedback = vi.fn().mockResolvedValue(undefined);
    const { rerender } = render(
      <ReportView
        report={report}
        task={task({ render_mode: "answer" })}
        onSubmitFeedback={onSubmitFeedback}
      />,
    );
    expect(screen.getByRole("button", { name: "有用" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "有错" })).toBeTruthy();

    rerender(
      <ReportView
        report={report}
        task={task({ status: "partial", render_mode: "report" })}
        onSubmitFeedback={onSubmitFeedback}
      />,
    );
    expect(screen.getByRole("button", { name: "有用" })).toBeTruthy();

    for (const hidden of [
      task({ status: "awaiting_review" }),
      task({ status: "incomplete" }),
      task({ status: "failed", report: null }),
      task({
        status: "partial",
        review: { id: 1, status: "rejected", reason_code: "review_policy_strict", decision_note: "不通过", reviewed_at: null },
      }),
    ]) {
      rerender(<ReportView report={hidden.report} task={hidden} onSubmitFeedback={onSubmitFeedback} />);
      expect(screen.queryByRole("button", { name: "有用" })).toBeNull();
      expect(screen.queryByRole("button", { name: "有错" })).toBeNull();
    }
  });

  it("submits useful feedback on click and manages keyboard focus for issue form", async () => {
    const user = userEvent.setup();
    const onSubmitFeedback = vi.fn().mockResolvedValue(undefined);
    render(<ReportView report={report} task={task({})} onSubmitFeedback={onSubmitFeedback} />);

    await user.click(screen.getByRole("button", { name: "有用" }));
    expect(onSubmitFeedback).toHaveBeenCalledWith({ kind: "useful", comment: "" });

    const wrongBtn = screen.getByRole("button", { name: "有错" });
    expect(wrongBtn.getAttribute("aria-expanded")).toBe("false");

    await user.click(wrongBtn);
    expect(wrongBtn.getAttribute("aria-expanded")).toBe("true");
    expect(document.activeElement).toBe(screen.getByRole("radio", { name: "数字错误" }));

    await user.keyboard("{Escape}");
    expect(wrongBtn.getAttribute("aria-expanded")).toBe("false");
    expect(document.activeElement).toBe(wrongBtn);

    await user.click(wrongBtn);
    await user.click(screen.getByRole("radio", { name: "引用错误" }));
    const textarea = screen.getByLabelText(/补充原因/);
    await user.type(textarea, "引用了已作废制度");
    await user.click(screen.getByRole("button", { name: "提交反馈" }));

    await waitFor(() => {
      expect(onSubmitFeedback).toHaveBeenCalledWith({
        kind: "wrong_citation",
        comment: "引用了已作废制度",
      });
    });
  });

  it("validates comment length, surfaces errors with alert role, and renders confirmation as plain text", async () => {
    const user = userEvent.setup();
    const onSubmitFeedback = vi.fn().mockRejectedValueOnce(new Error("当前无权对该报告提交反馈。"));
    const { rerender } = render(
      <ReportView report={report} task={task({})} onSubmitFeedback={onSubmitFeedback} />,
    );

    await user.click(screen.getByRole("button", { name: "有用" }));
    expect((await screen.findByRole("alert")).textContent).toContain("当前无权对该报告提交反馈。");

    await user.click(screen.getByRole("button", { name: "有错" }));
    const textarea = screen.getByLabelText(/补充原因/);
    fireEvent.change(textarea, { target: { value: "超".repeat(501) } });
    expect(textarea.getAttribute("aria-invalid")).toBe("true");
    expect(screen.getByRole("alert").textContent).toContain("最多 500 字");
    expect((screen.getByRole("button", { name: "提交反馈" }) as HTMLButtonElement).disabled).toBe(true);

    rerender(
      <ReportView
        report={report}
        task={task({})}
        submittedFeedback={{ kind: "other", comment: "<script>alert(1)</script>" }}
        onSubmitFeedback={onSubmitFeedback}
      />,
    );
    const done = screen.getByRole("status");
    expect(done.textContent).toContain("已记录反馈：有错 · 其他问题（<script>alert(1)</script>）");
    expect(done.querySelector("script")).toBeNull();
  });
});
