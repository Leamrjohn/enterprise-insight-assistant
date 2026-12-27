// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { citationSource, ReportView } from "./components/ReportPanel";
import type { Report, Task } from "./types";

afterEach(cleanup);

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
