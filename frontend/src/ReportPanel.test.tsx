// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { ReportView } from "./components/ReportPanel";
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
