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
  CompanyMembersPage,
  mayManageMember,
} from "./pages/CompanyMembersPage";
import {
  DataSourcesPage,
  parseCatalogSummary,
} from "./pages/DataSourcesPage";
import type {
  CompanyInvitation,
  CompanyMember,
  CurrentUser,
  DataSource,
  MembershipApplication,
  Snapshot,
} from "./types";

function makeUser(overrides: Partial<CurrentUser> = {}): CurrentUser {
  return {
    id: 1,
    name: "张老板",
    username: "owner_zhang",
    role: "owner",
    is_active: true,
    created_at: "2026-12-01T00:00:00Z",
    company_id: 10,
    company_name: "华东示范制造",
    membership_status: "approved",
    default_output_mode: "auto",
    company_review_policy: "auto",
    is_platform_admin: false,
    ...overrides,
  };
}

function makeSource(overrides: Partial<DataSource> = {}): DataSource {
  return {
    id: 101,
    name: "华东经营只读库",
    dialect: "postgresql",
    connection_id: 5,
    connection_name: "pg-east-ro",
    status: "ready",
    last_error: null,
    active_schema_snapshot_id: 11,
    ...overrides,
  };
}

function makeSnapshot(overrides: Partial<Snapshot> = {}): Snapshot {
  return {
    id: 11,
    data_source_id: 101,
    fingerprint: "abcdef1234567890fedcba0987654321",
    catalog: {
      dialect: "postgresql",
      schema: "sales",
      tables: {
        orders: [
          { name: "order_id", type: "bigint", nullable: false },
          { name: "amount", type: "numeric", nullable: false },
          { name: "region", type: "text", nullable: true },
        ],
        customers: [
          { name: "customer_id", type: "bigint", nullable: false },
          { name: "name", type: "text", nullable: false },
        ],
      },
      joins: [
        {
          left_table: "orders",
          left_column: "customer_id",
          right_table: "customers",
          right_column: "customer_id",
        },
      ],
    },
    discovered_by_user_id: 1,
    created_at: "2026-12-10T08:00:00Z",
    ...overrides,
  };
}

function makeMember(overrides: Partial<CompanyMember> = {}): CompanyMember {
  return {
    id: 1,
    user_id: 1,
    user_name: "张老板",
    username: "owner_zhang",
    is_active: true,
    role: "owner",
    status: "approved",
    created_at: "2026-12-01T00:00:00Z",
    ...overrides,
  };
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("Batch 5: DataSourcesPage", () => {
  it("renders catalog summary collapsed by default, expands per-table columns, and keeps raw JSON safe and truncated", async () => {
    const user = userEvent.setup();
    const api = new ApiClient("tok");
    const longFiller = "x".repeat(2400);
    const snap = makeSnapshot({
      catalog: {
        dialect: "postgresql",
        schema: "sales",
        tables: {
          orders: [
            { name: "order_id", type: "bigint", nullable: false },
            { name: "amount", type: "numeric", nullable: false },
            { name: "xss_col", type: "<script>alert(1)</script>", nullable: true },
          ],
          customers: [
            { name: "customer_id", type: "bigint", nullable: false },
            { name: "name", type: "text", nullable: false },
          ],
        },
        joins: [{ left_table: "orders", left_column: "customer_id", right_table: "customers", right_column: "customer_id" }],
        note: longFiller,
      },
    });
    vi.spyOn(api, "snapshots").mockResolvedValue([snap]);

    const summary = parseCatalogSummary(snap.catalog);
    expect(summary.tableCount).toBe(2);
    expect(summary.columnCount).toBe(5);

    const { container } = render(
      <DataSourcesPage api={api} sources={[makeSource()]} refresh={vi.fn().mockResolvedValue(undefined)} />,
    );

    await waitFor(() => {
      expect(screen.getByText(/共 2 张表 · 5 列/)).toBeTruthy();
    });

    // Columns are hidden until a table is expanded.
    expect(screen.queryByText("order_id")).toBeNull();
    expect(screen.getByRole("button", { name: /orders/ })).toBeTruthy();
    expect(screen.getByRole("button", { name: /customers/ })).toBeTruthy();

    await user.click(screen.getByRole("button", { name: /orders/ }));
    expect(screen.getByText("order_id")).toBeTruthy();
    const colList = container.querySelector(".v3-ws-catalog-cols") as HTMLElement;
    expect(colList).toBeTruthy();
    expect(within(colList).getByText(/<script>alert\(1\)<\/script>/)).toBeTruthy();
    expect(container.querySelector("script")).toBeNull();

    // Raw JSON lives in collapsed details with SafeJsonBlock truncation.
    const details = container.querySelector("details") as HTMLDetailsElement;
    expect(details).toBeTruthy();
    expect(details.open).toBe(false);
    expect(within(details).getByText(/已截断/)).toBeTruthy();
  });

  it("activates a snapshot only after ConfirmDialog showing real snapshot fields (no fake version)", async () => {
    const user = userEvent.setup();
    const api = new ApiClient("tok");
    const activeSnap = makeSnapshot({ id: 11, fingerprint: "111111111111aaaa" });
    const candidateSnap = makeSnapshot({
      id: 12,
      fingerprint: "abcdef1234569999",
      created_at: "2026-12-12T09:30:00Z",
    });
    vi.spyOn(api, "snapshots").mockResolvedValue([candidateSnap, activeSnap]);
    const activateSpy = vi.spyOn(api, "activateSnapshot").mockResolvedValue(candidateSnap);
    const refresh = vi.fn().mockResolvedValue(undefined);

    render(<DataSourcesPage api={api} sources={[makeSource()]} refresh={refresh} />);

    await waitFor(() => {
      expect(screen.getByText("快照 #12")).toBeTruthy();
    });

    // Click "设为启用快照" for snapshot #12
    await user.click(screen.getByRole("button", { name: "设为启用快照" }));

    const dialog = screen.getByRole("dialog");
    expect(dialog.textContent).toContain("快照 #12");
    expect(dialog.textContent).toContain("指纹 abcdef123456");
    expect(dialog.textContent).toContain("华东经营只读库");
    expect(dialog.textContent).not.toContain("版本");

    // Cancel first -> no API call
    await user.click(within(dialog).getByRole("button", { name: "取消" }));
    expect(activateSpy).not.toHaveBeenCalled();

    // Confirm -> calls API
    await user.click(screen.getByRole("button", { name: "设为启用快照" }));
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "确认启用" }));

    await waitFor(() => {
      expect(activateSpy).toHaveBeenCalledWith(101, 12);
    });
    expect(refresh).toHaveBeenCalled();
  });

  it("disables discover button during sync discovery, aborts on unmount, and surfaces backend error verbatim", async () => {
    const user = userEvent.setup();
    const api = new ApiClient("tok");
    vi.spyOn(api, "snapshots").mockResolvedValue([makeSnapshot()]);

    let capturedSignal: AbortSignal | undefined;
    let rejectDiscover: ((reason: unknown) => void) | undefined;
    vi.spyOn(api, "discover").mockImplementation((_id, signal) => {
      capturedSignal = signal;
      return new Promise((_resolve, reject) => {
        rejectDiscover = reject;
      });
    });
    const refresh = vi.fn().mockResolvedValue(undefined);

    const { unmount } = render(
      <DataSourcesPage api={api} sources={[makeSource()]} refresh={refresh} />,
    );

    await waitFor(() => {
      expect(screen.getByRole("button", { name: "发现新快照" })).toBeTruthy();
    });

    await user.click(screen.getByRole("button", { name: "发现新快照" }));
    const busyBtn = screen.getByRole("button", { name: "正在连接数据源…" }) as HTMLButtonElement;
    expect(busyBtn.disabled).toBe(true);
    expect(capturedSignal?.aborted).toBe(false);

    // Unmount aborts in-flight synchronous discovery.
    unmount();
    expect(capturedSignal?.aborted).toBe(true);
    rejectDiscover?.(new DOMException("Aborted", "AbortError"));

    // Switching data source also aborts in-flight synchronous discovery.
    const apiSwitch = new ApiClient("tok");
    vi.spyOn(apiSwitch, "snapshots").mockResolvedValue([makeSnapshot()]);
    let switchSignal: AbortSignal | undefined;
    vi.spyOn(apiSwitch, "discover").mockImplementation((_id, signal) => {
      switchSignal = signal;
      return new Promise(() => {});
    });
    const sourceA = makeSource({ id: 101, name: "华东只读库" });
    const sourceB = makeSource({ id: 102, name: "华南只读库" });
    render(
      <DataSourcesPage api={apiSwitch} sources={[sourceA, sourceB]} refresh={refresh} />,
    );
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "发现新快照" })).toBeTruthy();
    });
    await user.click(screen.getByRole("button", { name: "发现新快照" }));
    expect(switchSignal?.aborted).toBe(false);
    await user.click(screen.getByRole("button", { name: /华南只读库/ }));
    expect(switchSignal?.aborted).toBe(true);
    cleanup();

    // Now test failure verbatim display.
    const api2 = new ApiClient("tok");
    vi.spyOn(api2, "snapshots").mockResolvedValue([makeSnapshot()]);
    vi.spyOn(api2, "discover").mockRejectedValue(
      new ApiError(500, "Schema discovery failed: connection refused"),
    );

    render(<DataSourcesPage api={api2} sources={[makeSource()]} refresh={refresh} />);
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "发现新快照" })).toBeTruthy();
    });

    await user.click(screen.getByRole("button", { name: "发现新快照" }));
    await waitFor(() => {
      expect(screen.getByRole("alert").textContent).toContain(
        "Schema discovery failed: connection refused",
      );
    });
  });

  it("filters create-source modal to active connections only and triggers onUnauthorized on 401", async () => {
    const user = userEvent.setup();
    const api = new ApiClient("tok");
    vi.spyOn(api, "snapshots").mockResolvedValue([]);
    vi.spyOn(api, "dataConnections").mockResolvedValue([
      { id: 1, name: "active-ro", status: "active" },
      { id: 2, name: "disabled-ro", status: "disabled" },
    ]);
    const createSpy = vi
      .spyOn(api, "createDataSource")
      .mockResolvedValue(makeSource({ id: 202, name: "华南库" }));

    render(
      <DataSourcesPage
        api={api}
        sources={[makeSource()]}
        refresh={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    await user.click(screen.getByRole("button", { name: /添加只读数据源/ }));
    const dialog = screen.getByRole("dialog");

    await waitFor(() => {
      expect(within(dialog).getByRole("option", { name: "active-ro" })).toBeTruthy();
    });
    expect(within(dialog).queryByRole("option", { name: "disabled-ro" })).toBeNull();

    await user.type(within(dialog).getByLabelText("数据源名称"), "华南库");
    await user.selectOptions(within(dialog).getByLabelText("平台连接"), "1");
    await user.click(within(dialog).getByRole("button", { name: "创建数据源" }));

    await waitFor(() => {
      expect(createSpy).toHaveBeenCalledWith({ name: "华南库", connection_id: 1 });
    });

    // When no active connections exist, shows guidance and disables submit
    cleanup();
    const apiNoConn = new ApiClient("tok");
    vi.spyOn(apiNoConn, "snapshots").mockResolvedValue([]);
    vi.spyOn(apiNoConn, "dataConnections").mockResolvedValue([
      { id: 2, name: "disabled-ro", status: "disabled" },
    ]);
    render(
      <DataSourcesPage
        api={apiNoConn}
        sources={[makeSource()]}
        refresh={vi.fn().mockResolvedValue(undefined)}
      />,
    );
    await user.click(screen.getByRole("button", { name: /添加只读数据源/ }));
    const emptyDialog = screen.getByRole("dialog");
    await waitFor(() => {
      expect(within(emptyDialog).getByText(/没有可用的平台连接/)).toBeTruthy();
    });
    expect(
      (within(emptyDialog).getByRole("button", { name: "创建数据源" }) as HTMLButtonElement)
        .disabled,
    ).toBe(true);

    // 401 triggers onUnauthorized
    cleanup();
    const api401 = new ApiClient("tok");
    vi.spyOn(api401, "snapshots").mockRejectedValue(new ApiError(401, "expired"));
    const onUnauthorized = vi.fn();
    render(
      <DataSourcesPage
        api={api401}
        sources={[makeSource()]}
        refresh={vi.fn().mockResolvedValue(undefined)}
        onUnauthorized={onUnauthorized}
      />,
    );
    await waitFor(() => {
      expect(onUnauthorized).toHaveBeenCalledTimes(1);
    });
  });
});

describe("Batch 5: CompanyMembersPage", () => {
  it("mirrors backend may_manage_member strictly for admin vs owner and surfaces 409 verbatim", async () => {
    // Pure role-rank checks
    expect(mayManageMember("owner", "owner", "admin")).toBe(true);
    expect(mayManageMember("admin", "admin", "analyst")).toBe(false);
    expect(mayManageMember("admin", "owner", "viewer")).toBe(false);
    expect(mayManageMember("admin", "analyst", "admin")).toBe(false);
    expect(mayManageMember("admin", "analyst", "owner")).toBe(false);
    expect(mayManageMember("admin", "analyst", "viewer")).toBe(true);
    expect(mayManageMember("analyst", "viewer", "viewer")).toBe(false);

    const api = new ApiClient("tok");
    vi.spyOn(api, "membershipApplications").mockResolvedValue([]);

    const adminUser = makeUser({ id: 2, name: "李管", username: "admin_li", role: "admin" });
    const members: CompanyMember[] = [
      makeMember({ id: 1, user_id: 1, user_name: "张老板", username: "owner_zhang", role: "owner" }),
      makeMember({ id: 2, user_id: 2, user_name: "李管", username: "admin_li", role: "admin" }),
      makeMember({ id: 3, user_id: 3, user_name: "王分析", username: "analyst_wang", role: "analyst" }),
    ];

    render(
      <CompanyMembersPage
        api={api}
        user={adminUser}
        members={members}
        invitations={[]}
        refreshUser={vi.fn().mockResolvedValue(undefined)}
        refreshMembers={vi.fn().mockResolvedValue(undefined)}
        refreshInvitations={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    // Admin never sees password reset entry.
    expect(screen.queryByRole("button", { name: "重置密码" })).toBeNull();

    // Owner and self selects are disabled; analyst select is enabled with admin/owner options disabled.
    const ownerSelect = screen.getByLabelText("成员 张老板 的角色") as HTMLSelectElement;
    const selfSelect = screen.getByLabelText("成员 李管 的角色") as HTMLSelectElement;
    const analystSelect = screen.getByLabelText("成员 王分析 的角色") as HTMLSelectElement;
    expect(ownerSelect.disabled).toBe(true);
    expect(selfSelect.disabled).toBe(true);
    expect(analystSelect.disabled).toBe(false);
    expect((within(analystSelect).getByRole("option", { name: "所有者" }) as HTMLOptionElement).disabled).toBe(true);
    expect((within(analystSelect).getByRole("option", { name: "管理员" }) as HTMLOptionElement).disabled).toBe(true);
    expect((within(analystSelect).getByRole("option", { name: "查看者" }) as HTMLOptionElement).disabled).toBe(false);

    // Backend 409 surfaces verbatim (e.g. last-owner restriction).
    cleanup();
    const ownerApi = new ApiClient("tok");
    vi.spyOn(ownerApi, "membershipApplications").mockResolvedValue([]);
    vi.spyOn(ownerApi, "updateMember").mockRejectedValue(
      new ApiError(409, "cannot change the last owner"),
    );
    const ownerUser = makeUser({ id: 1, role: "owner" });
    const twoOwners = [
      makeMember({ id: 1, user_id: 1, user_name: "张老板", role: "owner" }),
      makeMember({ id: 9, user_id: 9, user_name: "副老板", username: "owner_2", role: "owner" }),
    ];
    render(
      <CompanyMembersPage
        api={ownerApi}
        user={ownerUser}
        members={twoOwners}
        invitations={[]}
        refreshUser={vi.fn().mockResolvedValue(undefined)}
        refreshMembers={vi.fn().mockResolvedValue(undefined)}
        refreshInvitations={vi.fn().mockResolvedValue(undefined)}
      />,
    );
    fireEvent.change(screen.getByLabelText("成员 副老板 的角色"), { target: { value: "admin" } });
    await waitFor(() => {
      expect(screen.getByRole("alert").textContent).toContain("cannot change the last owner");
    });
  });

  it("enforces owner-only password reset rules: preserves input on validation/API failure and clears on success", async () => {
    const user = userEvent.setup();
    const api = new ApiClient("tok");
    vi.spyOn(api, "membershipApplications").mockResolvedValue([]);
    const resetSpy = vi
      .spyOn(api, "resetMemberPassword")
      .mockRejectedValueOnce(new ApiError(409, "reset rejected temporarily"))
      .mockResolvedValueOnce(undefined);
    const consoleSpy = vi.spyOn(console, "error").mockImplementation(() => {});

    const members: CompanyMember[] = [
      makeMember({ id: 1, user_id: 1, user_name: "张老板", username: "owner_zhang", role: "owner" }),
      makeMember({ id: 2, user_id: 2, user_name: "王分析", username: "analyst_wang", role: "analyst" }),
      makeMember({ id: 3, user_id: 3, user_name: "旧密钥用户", username: null, role: "viewer" }),
    ];

    render(
      <CompanyMembersPage
        api={api}
        user={makeUser({ id: 1, role: "owner" })}
        members={members}
        invitations={[]}
        refreshUser={vi.fn().mockResolvedValue(undefined)}
        refreshMembers={vi.fn().mockResolvedValue(undefined)}
        refreshInvitations={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    // Exactly one reset button (only non-owner with username).
    const resetButtons = screen.getAllByRole("button", { name: "重置密码" });
    expect(resetButtons.length).toBe(1);

    await user.click(resetButtons[0]);
    const dialog = screen.getByRole("dialog");
    const pwdInput = within(dialog).getByLabelText("新密码（8～128 位）") as HTMLInputElement;

    // 1) Too short -> client validation error, input preserved, API not called.
    await user.type(pwdInput, "short77");
    await user.click(within(dialog).getByRole("button", { name: "确认重置" }));
    expect(within(dialog).getByRole("alert").textContent).toContain("8 到 128 位");
    expect(pwdInput.value).toBe("short77");
    expect(resetSpy).not.toHaveBeenCalled();

    // 2) Valid length but backend fails -> input preserved for retry, password not echoed.
    await user.type(pwdInput, "StrongPass99");
    const secretVal = pwdInput.value;
    await user.click(within(dialog).getByRole("button", { name: "确认重置" }));
    await waitFor(() => {
      expect(within(dialog).getByRole("alert").textContent).toContain("reset rejected temporarily");
    });
    expect(within(dialog).getByRole("alert").textContent).not.toContain(secretVal);
    expect(pwdInput.value).toBe(secretVal);
    expect(consoleSpy).not.toHaveBeenCalled();

    // 3) Retry succeeds -> modal closes, password cleared, notice mentions login invalidation.
    await user.click(within(dialog).getByRole("button", { name: "确认重置" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
    expect(screen.getByRole("status").textContent).toContain("该成员已有的登录会失效");
  });

  it("gates disable member, revoke invitation, and reject application with ConfirmDialog and handles review policy + 401", async () => {
    const user = userEvent.setup();
    const api = new ApiClient("tok");
    const pendingApp: MembershipApplication = {
      id: 41,
      user_id: 88,
      user_name: "赵新人",
      username: "new_zhao",
      status: "pending",
      created_at: "2026-12-12T10:00:00Z",
      reviewed_at: null,
    };
    const appsSpy = vi.spyOn(api, "membershipApplications").mockResolvedValue([pendingApp]);
    const updateMemberSpy = vi.spyOn(api, "updateMember").mockResolvedValue(
      makeMember({ id: 2, user_id: 2, user_name: "王分析", role: "analyst", status: "disabled" }),
    );
    const revokeSpy = vi.spyOn(api, "revokeInvitation").mockResolvedValue({
      id: 7,
      max_uses: 5,
      used_count: 1,
      is_active: false,
      expires_at: null,
      created_at: "2026-12-01T00:00:00Z",
    });
    const rejectAppSpy = vi.spyOn(api, "rejectMembershipApplication").mockResolvedValue({
      ...pendingApp,
      status: "rejected",
    });
    const approveAppSpy = vi.spyOn(api, "approveMembershipApplication").mockResolvedValue({
      ...pendingApp,
      status: "approved",
    });
    const refreshMembers = vi.fn().mockResolvedValue(undefined);
    const refreshInvitations = vi.fn().mockResolvedValue(undefined);
    const createInvSpy = vi.spyOn(api, "createInvitation").mockResolvedValue({
      id: 8,
      code: "INV-ONE-TIME-CODE-XYZ",
      max_uses: 3,
      expires_at: null,
    });
    const settingsSpy = vi.spyOn(api, "updateCompanySettings").mockResolvedValue({
      review_policy: "strict",
    });

    const invitations: CompanyInvitation[] = [
      {
        id: 7,
        max_uses: 5,
        used_count: 1,
        is_active: true,
        expires_at: null,
        created_at: "2026-12-01T00:00:00Z",
      },
    ];
    const members: CompanyMember[] = [
      makeMember({ id: 1, user_id: 1, user_name: "张老板", role: "owner" }),
      makeMember({ id: 2, user_id: 2, user_name: "王分析", username: "analyst_wang", role: "analyst" }),
    ];

    render(
      <CompanyMembersPage
        api={api}
        user={makeUser()}
        members={members}
        invitations={invitations}
        refreshUser={vi.fn().mockResolvedValue(undefined)}
        refreshMembers={refreshMembers}
        refreshInvitations={refreshInvitations}
      />,
    );

    // 1) Disable member uses ConfirmDialog
    await user.click(screen.getByRole("button", { name: "禁用" }));
    const disableDialog = screen.getByRole("dialog");
    expect(disableDialog.textContent).toContain("王分析（@analyst_wang）");
    await user.click(within(disableDialog).getByRole("button", { name: "确认禁用" }));
    await waitFor(() => {
      expect(updateMemberSpy).toHaveBeenCalledWith(2, { status: "disabled" });
    });

    // 2) Switch to onboarding tab: create invitation (one-time code), revoke invitation, filter & reject application
    await user.click(screen.getByRole("tab", { name: "邀请码与入职申请" }));
    await user.clear(screen.getByLabelText("最大使用次数"));
    await user.type(screen.getByLabelText("最大使用次数"), "3");
    await user.click(screen.getByRole("button", { name: "创建邀请码" }));
    await waitFor(() => {
      expect(createInvSpy).toHaveBeenCalledWith({ max_uses: 3 });
      expect(screen.getByText("INV-ONE-TIME-CODE-XYZ")).toBeTruthy();
    });
    await user.click(screen.getByRole("button", { name: "隐藏明文" }));
    expect(screen.queryByText("INV-ONE-TIME-CODE-XYZ")).toBeNull();

    // Revoke invitation via ConfirmDialog
    await user.click(screen.getByRole("button", { name: "撤销" }));
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "确认撤销" }));
    await waitFor(() => {
      expect(revokeSpy).toHaveBeenCalledWith(7);
    });

    // Approve pending application calls API and refreshes members + invitations
    await user.click(screen.getByRole("button", { name: "批准" }));
    await waitFor(() => {
      expect(approveAppSpy).toHaveBeenCalledWith(41);
      expect(refreshMembers).toHaveBeenCalled();
      expect(refreshInvitations).toHaveBeenCalled();
    });

    // Reject pending application via ConfirmDialog
    await user.click(screen.getByRole("button", { name: "拒绝" }));
    const rejectDialog = screen.getByRole("dialog");
    expect(rejectDialog.textContent).toContain("赵新人（@new_zhao）");
    await user.click(within(rejectDialog).getByRole("button", { name: "确认拒绝" }));
    await waitFor(() => {
      expect(rejectAppSpy).toHaveBeenCalledWith(41);
    });

    // Filter applications -> approved
    await user.click(screen.getByRole("button", { name: "已批准" }));
    await waitFor(() => {
      expect(appsSpy).toHaveBeenCalledWith("approved");
    });

    // 3) Settings tab: update review policy
    await user.click(screen.getByRole("tab", { name: "公司概览与审核策略" }));
    await user.selectOptions(screen.getByLabelText("报告发布前审核规则"), "strict");
    await user.click(screen.getByRole("button", { name: "保存审核策略" }));
    await waitFor(() => {
      expect(settingsSpy).toHaveBeenCalledWith("strict");
    });

    // 4) 401 triggers onUnauthorized
    cleanup();
    const api401 = new ApiClient("tok");
    vi.spyOn(api401, "membershipApplications").mockRejectedValue(new ApiError(401, "expired"));
    const onUnauthorized = vi.fn();
    render(
      <CompanyMembersPage
        api={api401}
        user={makeUser()}
        members={members}
        invitations={[]}
        refreshUser={vi.fn().mockResolvedValue(undefined)}
        refreshMembers={refreshMembers}
        refreshInvitations={refreshInvitations}
        onUnauthorized={onUnauthorized}
      />,
    );
    await waitFor(() => {
      expect(onUnauthorized).toHaveBeenCalledTimes(1);
    });
  });
});
