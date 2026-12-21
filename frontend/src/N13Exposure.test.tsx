// @vitest-environment jsdom
/** N-13: owners/admins choose which discovered columns analysis may read. */

import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiClient } from "./api";
import { DataSourcesPage, parseCatalogSummary } from "./pages/DataSourcesPage";
import type { DataSource, Snapshot } from "./types";

const source: DataSource = {
  id: 101,
  name: "华东经营只读库",
  dialect: "postgresql",
  connection_id: 5,
  connection_name: "pg-east-ro",
  status: "ready",
  last_error: null,
  active_schema_snapshot_id: 11,
};

function snapshot(phoneExposed: boolean | undefined): Snapshot {
  const phone: Record<string, unknown> = { name: "phone", type: "text", nullable: true };
  if (phoneExposed !== undefined) phone.exposed = phoneExposed;
  return {
    id: 11,
    data_source_id: 101,
    fingerprint: "abcdef1234567890fedcba0987654321",
    catalog: {
      tables: {
        customers: [{ name: "name", type: "text", nullable: false }, phone],
      },
    },
    discovered_by_user_id: 1,
    created_at: "2026-12-10T08:00:00Z",
  };
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("N-13 data sources page: open for analysis", () => {
  it("reads a missing flag as open, like the backend", () => {
    const [table] = parseCatalogSummary(snapshot(undefined).catalog).tables;
    expect(table.columns.map((c) => c.exposed)).toEqual([true, true]);
    const [closed] = parseCatalogSummary(snapshot(false).catalog).tables;
    expect(closed.columns.map((c) => c.exposed)).toEqual([true, false]);
  });

  it("opens a closed column and saves the full set of open columns", async () => {
    const user = userEvent.setup();
    const api = new ApiClient("tok");
    vi.spyOn(api, "snapshots").mockResolvedValue([snapshot(false)]);
    const save = vi.spyOn(api, "setSnapshotExposure").mockResolvedValue(snapshot(true));
    render(
      <DataSourcesPage api={api} sources={[source]} refresh={vi.fn().mockResolvedValue(undefined)} />,
    );

    await user.click(await screen.findByRole("button", { name: /customers/ }));
    expect(screen.getByRole("button", { name: /开放 1/ })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "保存开放设置" })).toBeNull();
    const phone = screen.getByLabelText("开放给分析：customers.phone") as HTMLInputElement;
    expect(phone.checked).toBe(false);

    await user.click(phone);
    await user.click(screen.getByRole("button", { name: "保存开放设置" }));

    await waitFor(() =>
      expect(save).toHaveBeenCalledWith(101, 11, { customers: ["name", "phone"] }),
    );
    expect(await screen.findByText(/开放设置已保存/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "保存开放设置" })).toBeNull();
  });
});
