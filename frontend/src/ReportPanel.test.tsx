// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { citationSource, ReportView } from "./components/ReportPanel";
import type { Report, Task } from "./types";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

it("shows document findings with their citations in the full report", () => {
  const report: Report = {
    document_findings: [{ statement: "客户减少采购", citation_chunk_ids: [8, 9] }],
  };
  const task = { status: "completed", render_mode: "report" } as Task;
  render(<ReportView report={report} task={task} />);

  expect(screen.getByRole("heading", { name: "资料结论" })).toBeTruthy();
  expect(screen.getByRole("listitem").textContent).toBe("客户减少采购（引用 8、9）");
});

it("names the cited document, and falls back to its id in older reports", () => {
  const citation = { chunk_id: 8, document_id: 5, excerpt: "上限520元", score: null };
  const source = {
    document_name: "差旅制度.md",
    version_number: 2,
    page_number: null,
    effective_from: "2025-01-01",
    effective_to: null,
  };
  expect(citationSource({ ...citation, source })).toBe(
    "差旅制度.md · 第 2 版 · 有效期 2025-01-01 至今",
  );
  expect(
    citationSource({ ...citation, source: { ...source, page_number: 3 } }),
  ).toBe("差旅制度.md · 第 2 版 · 第 3 页 · 有效期 2025-01-01 至今");
  expect(
    citationSource({ ...citation, source: { ...source, effective_to: "2025-12-31" } }),
  ).toContain("至 2025-12-31");
  // A replaced version may have an end date and no start date.
  expect(
    citationSource({
      ...citation,
      source: { ...source, effective_from: null, effective_to: "2025-12-31" },
    }),
  ).toBe("差旅制度.md · 第 2 版 · 有效期至 2025-12-31");
  expect(citationSource(citation)).toBe("文档 #5");
});

it("shows the pages and headings of a cited section, when they are known", () => {
  const source = {
    document_name: "员工手册.pdf",
    version_number: null,
    page_number: 3,
    page_end: 4,
    heading_path: ["员工手册", "华东区", "退货"],
    effective_from: null,
    effective_to: null,
  };
  const shown = (changes: object) =>
    citationSource({
      chunk_id: 8,
      document_id: 5,
      excerpt: "7天",
      score: null,
      source: { ...source, ...changes },
    });
  expect(shown({})).toBe("员工手册.pdf · 第 3–4 页 · 华东区 > 退货");
  expect(shown({ page_end: 3, ocr: true })).toBe(
    "员工手册.pdf · 第 3 页 · 华东区 > 退货 · 扫描识别，数字请核对原件",
  );
  // A title that is not the file name says something new.
  expect(shown({ heading_path: ["退货制度"] })).toBe("员工手册.pdf · 第 3–4 页 · 退货制度");
  expect(shown({ heading_path: ["员工手册"] })).toBe("员工手册.pdf · 第 3–4 页");
});

it("shows trace copy button in report and answer cards and copies trace_id", async () => {
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText },
  });

  const traceId = "0123456789abcdef0123456789abcdef";
  const report: Report = { executive_summary: "华东区销售额下降 10%。" };

  render(
    <ReportView
      report={report}
      task={{ status: "completed", render_mode: "report", trace_id: traceId } as Task}
    />,
  );
  fireEvent.click(screen.getByRole("button", { name: "复制追踪编号" }));
  await waitFor(() => {
    expect(writeText).toHaveBeenCalledWith(traceId);
    expect(screen.getByRole("status").textContent).toContain("已复制追踪编号");
  });

  cleanup();
  writeText.mockClear();

  render(
    <ReportView
      report={report}
      task={{ status: "completed", render_mode: "answer", trace_id: traceId } as Task}
    />,
  );
  fireEvent.click(screen.getByRole("button", { name: "复制追踪编号" }));
  await waitFor(() => {
    expect(writeText).toHaveBeenCalledWith(traceId);
    expect(screen.getByRole("status").textContent).toContain("已复制追踪编号");
  });
});

it("hides trace copy button when task has no trace_id", () => {
  const report: Report = { executive_summary: "旧任务报告" };
  render(
    <ReportView
      report={report}
      task={{ status: "completed", render_mode: "report", trace_id: null } as Task}
    />,
  );
  expect(screen.queryByRole("button", { name: "复制追踪编号" })).toBeNull();
});
