/** Batch 5: v3 Company Members, Onboarding & Settings page (#/company/members, owner/admin). */

import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type FormEvent,
} from "react";
import { ApiClient, ApiError } from "../api";
import { ModuleBanner } from "../components/AppShell";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { CompanySpendCard } from "../components/ModelSpendCards";
import type {
  CompanyInvitation,
  CompanyMember,
  CreatedCompanyInvitation,
  CurrentUser,
  MembershipApplication,
  ReviewPolicy,
  Role,
} from "../types";

type MembersTab = "members" | "onboarding" | "settings";
type ApplicationFilter = "pending" | "approved" | "rejected" | "all";

const ROLE_RANK: Record<Role, number> = {
  viewer: 0,
  analyst: 1,
  admin: 2,
  owner: 3,
};

const ROLE_LABELS: Record<Role, string> = {
  owner: "所有者",
  admin: "管理员",
  analyst: "分析员",
  viewer: "查看者",
};

const MEMBER_STATUS_LABELS: Record<string, string> = {
  approved: "已启用",
  disabled: "已禁用",
  rejected: "已拒绝",
  pending: "待审核",
};

/** Strictly mirrors backend backend/app/modules/organizations/roles.py:may_manage_member. */
export function mayManageMember(
  actorRole: Role,
  targetRole: Role,
  newRole: Role | null = null,
): boolean {
  if (actorRole === "owner") return true;
  const rank = ROLE_RANK[actorRole] ?? -1;
  if (rank < ROLE_RANK.admin) return false;
  return (
    (ROLE_RANK[targetRole] ?? rank) < rank &&
    (newRole === null || (ROLE_RANK[newRole] ?? rank) < rank)
  );
}

function errMsg(reason: unknown): string {
  return reason instanceof Error ? reason.message : "操作失败，请稍后重试。";
}

function fmtTime(value?: string | null): string {
  return value
    ? new Intl.DateTimeFormat("zh-CN", {
        dateStyle: "medium",
        timeStyle: "short",
      }).format(new Date(value))
    : "未记录";
}

function memberStatusClass(status: string): string {
  if (status === "approved") return "v3-ws-badge v3-ws-badge-ok";
  if (status === "disabled" || status === "rejected") {
    return "v3-ws-badge v3-ws-badge-err";
  }
  return "v3-ws-badge v3-ws-badge-warn";
}

export function CompanyMembersPage({
  api,
  user,
  members,
  invitations,
  refreshUser,
  refreshMembers,
  refreshInvitations,
  onUnauthorized,
}: {
  api: ApiClient;
  user: CurrentUser;
  members: CompanyMember[];
  invitations: CompanyInvitation[];
  refreshUser: () => Promise<void>;
  refreshMembers: () => Promise<void>;
  refreshInvitations: () => Promise<void>;
  onUnauthorized?: () => void;
}) {
  const [tab, setTab] = useState<MembersTab>("members");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  // Settings
  const [reviewPolicy, setReviewPolicy] = useState<ReviewPolicy>(
    user.company_review_policy ?? "auto",
  );
  useEffect(() => {
    setReviewPolicy(user.company_review_policy ?? "auto");
  }, [user.company_review_policy]);

  // Invitations
  const [invitationMaxUses, setInvitationMaxUses] = useState("1");
  const [invitationExpiresAt, setInvitationExpiresAt] = useState("");
  const [latestInvitation, setLatestInvitation] =
    useState<CreatedCompanyInvitation | null>(null);
  const [revokeTarget, setRevokeTarget] = useState<CompanyInvitation | null>(
    null,
  );

  // Membership applications
  const [appFilter, setAppFilter] = useState<ApplicationFilter>("pending");
  const [applications, setApplications] = useState<MembershipApplication[]>([]);
  const [appsLoading, setAppsLoading] = useState(false);
  const [rejectAppTarget, setRejectAppTarget] =
    useState<MembershipApplication | null>(null);
  const appReqSeqRef = useRef(0);

  // Member governance
  const [disableTarget, setDisableTarget] = useState<CompanyMember | null>(
    null,
  );
  const [resettingMember, setResettingMember] = useState<CompanyMember | null>(
    null,
  );
  const [resetPassword, setResetPassword] = useState("");
  const [resetError, setResetError] = useState("");
  const resetInputRef = useRef<HTMLInputElement | null>(null);
  const resetTriggerRef = useRef<HTMLElement | null>(null);

  const handleAuth = useCallback(
    (reason: unknown): boolean => {
      if (reason instanceof ApiError && reason.status === 401) {
        onUnauthorized?.();
        return true;
      }
      return false;
    },
    [onUnauthorized],
  );

  const loadApplications = useCallback(
    async (filter: ApplicationFilter) => {
      const seq = ++appReqSeqRef.current;
      setAppsLoading(true);
      try {
        const list = await api.membershipApplications(
          filter === "all" ? undefined : filter,
        );
        if (seq !== appReqSeqRef.current) return;
        setApplications(list);
      } catch (reason) {
        if (seq !== appReqSeqRef.current) return;
        if (handleAuth(reason)) return;
        setError(errMsg(reason));
      } finally {
        if (seq === appReqSeqRef.current) {
          setAppsLoading(false);
        }
      }
    },
    [api, handleAuth],
  );

  useEffect(() => {
    void loadApplications(appFilter);
  }, [appFilter, loadApplications]);

  useEffect(() => {
    if (!resettingMember) return;
    resetTriggerRef.current = document.activeElement as HTMLElement | null;
    resetInputRef.current?.focus();
    return () => {
      resetTriggerRef.current?.focus?.();
    };
  }, [resettingMember]);

  useEffect(() => {
    if (!resettingMember) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !busy) {
        event.preventDefault();
        setResetPassword("");
        setResetError("");
        setResettingMember(null);
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [resettingMember, busy]);

  function canManageRow(member: CompanyMember): boolean {
    if (member.user_id === user.id) return false;
    return mayManageMember(user.role, member.role, null);
  }

  function canResetPassword(member: CompanyMember): boolean {
    return (
      user.role === "owner" &&
      member.role !== "owner" &&
      member.user_id !== user.id &&
      Boolean(member.username)
    );
  }

  async function handleRoleChange(member: CompanyMember, nextRole: Role) {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await api.updateMember(member.id, { role: nextRole });
      await refreshMembers();
      setNotice(`已将 ${member.user_name} 的角色调整为${ROLE_LABELS[nextRole]}。`);
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  async function handleEnableMember(member: CompanyMember) {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await api.updateMember(member.id, { status: "approved" });
      await refreshMembers();
      setNotice(`已重新启用成员 ${member.user_name}。`);
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  async function handleConfirmDisableMember() {
    if (!disableTarget) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await api.updateMember(disableTarget.id, { status: "disabled" });
      const targetName = disableTarget.user_name;
      setDisableTarget(null);
      await refreshMembers();
      setNotice(`已禁用成员 ${targetName}，其访问权限已停用。`);
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  async function handleResetPasswordSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!resettingMember) return;
    if (resetPassword.length < 8 || resetPassword.length > 128) {
      setResetError("新密码长度须为 8 到 128 位。");
      return;
    }
    setBusy(true);
    setResetError("");
    setError("");
    setNotice("");
    try {
      await api.resetMemberPassword(resettingMember.id, resetPassword);
      const targetName = resettingMember.user_name;
      setResetPassword("");
      setResetError("");
      setResettingMember(null);
      setNotice(
        `已重置 ${targetName} 的密码，该成员已有的登录会失效。请通过受控渠道告知新密码。`,
      );
    } catch (reason) {
      if (handleAuth(reason)) {
        setResetPassword("");
        return;
      }
      // Keep resetPassword intact on failure so the owner can adjust and retry; never echo the password.
      setResetError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  async function handleCreateInvitation(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const maxUses = Number(invitationMaxUses);
    if (!Number.isInteger(maxUses) || maxUses < 1 || maxUses > 1000) {
      setError("最大使用次数须为 1 到 1000 之间的整数。");
      return;
    }
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const expires_at = invitationExpiresAt
        ? new Date(invitationExpiresAt).toISOString()
        : undefined;
      const created = await api.createInvitation({
        max_uses: maxUses,
        ...(expires_at ? { expires_at } : {}),
      });
      setLatestInvitation(created);
      await refreshInvitations();
      setNotice("邀请码已创建，明文仅在当前页面展示一次，请通过受控渠道分享。");
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  async function handleConfirmRevokeInvitation() {
    if (!revokeTarget) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const revokedId = revokeTarget.id;
      await api.revokeInvitation(revokedId);
      setRevokeTarget(null);
      if (latestInvitation?.id === revokedId) {
        setLatestInvitation(null);
      }
      await refreshInvitations();
      setNotice(`邀请码 #${revokedId} 已撤销。`);
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  async function handleApproveApplication(application: MembershipApplication) {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await api.approveMembershipApplication(application.id);
      await Promise.all([
        loadApplications(appFilter),
        refreshMembers(),
        refreshInvitations(),
      ]);
      setNotice("入职申请已批准，该成员现已加入公司并可登录。");
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  async function handleConfirmRejectApplication() {
    if (!rejectAppTarget) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await api.rejectMembershipApplication(rejectAppTarget.id);
      setRejectAppTarget(null);
      await loadApplications(appFilter);
      setNotice("已拒绝该入职申请。");
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  async function handleUpdateReviewPolicy(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await api.updateCompanySettings(reviewPolicy);
      await refreshUser();
      setNotice("公司人工审核策略已更新。");
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <ModuleBanner
        eyebrow="公司治理"
        title="成员与设置"
        subtitle="成员角色、邀请码、入职审批与公司审核策略。"
      />

      <main className="v3-ws-container">
        <div className="v3-ws-tabs" role="tablist" aria-label="公司治理分区">
          <button
            type="button"
            role="tab"
            aria-selected={tab === "members"}
            className={
              tab === "members" ? "v3-btn-primary" : "v3-btn-secondary"
            }
            onClick={() => setTab("members")}
          >
            成员治理（{members.length}）
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === "onboarding"}
            className={
              tab === "onboarding" ? "v3-btn-primary" : "v3-btn-secondary"
            }
            onClick={() => setTab("onboarding")}
          >
            邀请码与入职申请
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === "settings"}
            className={
              tab === "settings" ? "v3-btn-primary" : "v3-btn-secondary"
            }
            onClick={() => setTab("settings")}
          >
            公司概览与审核策略
          </button>
        </div>

        {error && (
          <p className="v3-alert-error" role="alert">
            {error}
          </p>
        )}
        {notice && (
          <p className="v3-alert-success" role="status">
            {notice}
          </p>
        )}

        {tab === "members" && (
          <section className="v3-ws-card" aria-label="公司成员列表">
            <div className="v3-ws-head">
              <div>
                <h3>公司成员</h3>
                <p className="v3-ws-muted" style={{ margin: "4px 0 0" }}>
                  所有者可管理公司内其他成员并重置非所有者密码；管理员仅可管理分析员与查看者，所有变更由后端统一鉴权。
                </p>
              </div>
              <span className="v3-ws-badge">
                你的角色：{ROLE_LABELS[user.role]}
              </span>
            </div>

            {members.length > 0 ? (
              <div className="v3-ws-list">
                {members.map((member) => {
                  const isSelf = member.user_id === user.id;
                  const manageable = canManageRow(member);
                  return (
                    <div key={member.id} className="v3-ws-member-row">
                      <div>
                        <strong>
                          {member.user_name}
                          {isSelf ? "（你）" : ""}
                        </strong>
                        <div className="v3-ws-muted">
                          {member.username
                            ? `@${member.username}`
                            : `用户 #${member.user_id}`}
                        </div>
                      </div>

                      <select
                        className="v3-select"
                        aria-label={`成员 ${member.user_name} 的角色`}
                        value={member.role}
                        disabled={busy || !manageable}
                        onChange={(e) =>
                          void handleRoleChange(
                            member,
                            e.target.value as Role,
                          )
                        }
                      >
                        <option
                          value="owner"
                          disabled={!mayManageMember(user.role, member.role, "owner")}
                        >
                          所有者
                        </option>
                        <option
                          value="admin"
                          disabled={!mayManageMember(user.role, member.role, "admin")}
                        >
                          管理员
                        </option>
                        <option
                          value="analyst"
                          disabled={
                            !mayManageMember(user.role, member.role, "analyst")
                          }
                        >
                          分析员
                        </option>
                        <option
                          value="viewer"
                          disabled={
                            !mayManageMember(user.role, member.role, "viewer")
                          }
                        >
                          查看者
                        </option>
                      </select>

                      <div>
                        <span className={memberStatusClass(member.status)}>
                          {MEMBER_STATUS_LABELS[member.status] ?? member.status}
                        </span>
                      </div>

                      <span className="v3-ws-muted v3-tabular">
                        加入于 {fmtTime(member.created_at)}
                      </span>

                      <div className="v3-ws-member-actions">
                        {canResetPassword(member) && (
                          <button
                            type="button"
                            className="v3-btn-secondary"
                            style={{ padding: "6px 12px", fontSize: 13 }}
                            disabled={busy}
                            onClick={() => {
                              setResetError("");
                              setResetPassword("");
                              setResettingMember(member);
                            }}
                          >
                            重置密码
                          </button>
                        )}
                        {manageable &&
                          (member.status === "disabled" ? (
                            <button
                              type="button"
                              className="v3-btn-secondary"
                              style={{ padding: "6px 12px", fontSize: 13 }}
                              disabled={busy}
                              onClick={() => void handleEnableMember(member)}
                            >
                              启用
                            </button>
                          ) : (
                            <button
                              type="button"
                              className="v3-btn-text-danger"
                              disabled={busy}
                              onClick={() => setDisableTarget(member)}
                            >
                              禁用
                            </button>
                          ))}
                      </div>
                    </div>
                  );
                })}
              </div>
            ) : (
              <p className="v3-ws-empty">暂无公司成员记录。</p>
            )}
          </section>
        )}

        {tab === "onboarding" && (
          <div className="v3-grid-2">
            <section className="v3-ws-card" aria-label="邀请码管理">
              <div className="v3-ws-head">
                <div>
                  <h3>邀请码管理</h3>
                  <p className="v3-ws-muted" style={{ margin: "4px 0 0" }}>
                    新邀请码明文仅在创建时显示一次，系统仅保存哈希值。
                  </p>
                </div>
              </div>

              <form
                className="v3-form"
                onSubmit={(e) => void handleCreateInvitation(e)}
              >
                <div className="v3-ws-form-grid">
                  <label className="v3-field">
                    最大使用次数
                    <input
                      className="v3-input"
                      type="number"
                      min={1}
                      max={1000}
                      required
                      disabled={busy}
                      value={invitationMaxUses}
                      onChange={(e) => setInvitationMaxUses(e.target.value)}
                    />
                  </label>
                  <label className="v3-field">
                    过期时间（可选）
                    <input
                      className="v3-input"
                      type="datetime-local"
                      disabled={busy}
                      value={invitationExpiresAt}
                      onChange={(e) => setInvitationExpiresAt(e.target.value)}
                    />
                  </label>
                </div>
                <div>
                  <button
                    type="submit"
                    className="v3-btn-primary"
                    disabled={busy}
                  >
                    {busy ? "正在创建…" : "创建邀请码"}
                  </button>
                </div>
              </form>

              {latestInvitation && (
                <div className="v3-ws-code-banner" role="status">
                  <div className="v3-ws-head" style={{ marginBottom: 0 }}>
                    <strong>新邀请码（仅展示一次）</strong>
                    <button
                      type="button"
                      className="v3-btn-secondary"
                      style={{ padding: "4px 12px", fontSize: 12 }}
                      onClick={() => setLatestInvitation(null)}
                    >
                      隐藏明文
                    </button>
                  </div>
                  <code className="v3-ws-code-value">
                    {latestInvitation.code}
                  </code>
                  <small className="v3-ws-muted">
                    最多使用 {latestInvitation.max_uses} 次
                    {latestInvitation.expires_at
                      ? `，截至 ${fmtTime(latestInvitation.expires_at)}`
                      : "，未设置过期时间"}
                    。关闭提示或刷新页面后无法再次查看明文。
                  </small>
                </div>
              )}

              <div className="v3-ws-form-box">
                <h4>邀请码列表</h4>
                {invitations.length > 0 ? (
                  <div className="v3-ws-list">
                    {invitations.map((inv) => (
                      <article key={inv.id} className="v3-ws-item">
                        <div className="v3-ws-head" style={{ marginBottom: 4 }}>
                          <strong className="v3-tabular">
                            邀请码 #{inv.id}
                          </strong>
                          <div className="v3-cta-row">
                            <span
                              className={
                                inv.is_active
                                  ? "v3-ws-badge v3-ws-badge-ok"
                                  : "v3-ws-badge v3-ws-badge-err"
                              }
                            >
                              {inv.is_active ? "可用" : "已撤销"}
                            </span>
                            {inv.is_active && (
                              <button
                                type="button"
                                className="v3-btn-text-danger"
                                disabled={busy}
                                onClick={() => setRevokeTarget(inv)}
                              >
                                撤销
                              </button>
                            )}
                          </div>
                        </div>
                        <p className="v3-ws-muted v3-tabular" style={{ margin: 0 }}>
                          已用 {inv.used_count} / {inv.max_uses} 次 · 创建于{" "}
                          {fmtTime(inv.created_at)}
                          {inv.expires_at
                            ? ` · 截至 ${fmtTime(inv.expires_at)}`
                            : ""}
                        </p>
                      </article>
                    ))}
                  </div>
                ) : (
                  <p className="v3-ws-empty">尚未创建邀请码。</p>
                )}
              </div>
            </section>

            <section className="v3-ws-card" aria-label="入职申请队列">
              <div className="v3-ws-head">
                <div>
                  <h3>入职申请队列</h3>
                  <p className="v3-ws-muted" style={{ margin: "4px 0 0" }}>
                    凭邀请码注册的新成员必须经管理员批准后方可登录工作台。
                  </p>
                </div>
              </div>

              <div className="v3-ws-tabs" style={{ marginBottom: 14 }}>
                {(
                  [
                    ["pending", "待审核"],
                    ["approved", "已批准"],
                    ["rejected", "已拒绝"],
                    ["all", "全部"],
                  ] as Array<[ApplicationFilter, string]>
                ).map(([value, label]) => (
                  <button
                    key={value}
                    type="button"
                    className={
                      appFilter === value
                        ? "v3-btn-primary"
                        : "v3-btn-secondary"
                    }
                    style={{ padding: "6px 14px", fontSize: 13 }}
                    onClick={() => setAppFilter(value)}
                  >
                    {label}
                  </button>
                ))}
              </div>

              {appsLoading ? (
                <p className="v3-ws-empty">正在加载入职申请…</p>
              ) : applications.length > 0 ? (
                <div className="v3-ws-list">
                  {applications.map((app) => (
                    <article key={app.id} className="v3-ws-item">
                      <div className="v3-ws-head" style={{ marginBottom: 4 }}>
                        <div>
                          <strong>
                            {app.user_name || `用户 #${app.user_id}`}
                          </strong>{" "}
                          <span className="v3-ws-muted">
                            {app.username
                              ? `@${app.username}`
                              : `用户 #${app.user_id}`}
                          </span>
                        </div>
                        <span className={memberStatusClass(app.status)}>
                          {MEMBER_STATUS_LABELS[app.status] ?? app.status}
                        </span>
                      </div>
                      <p className="v3-ws-muted v3-tabular" style={{ margin: 0 }}>
                        提交于 {fmtTime(app.created_at)}
                        {app.reviewed_at
                          ? ` · 审核于 ${fmtTime(app.reviewed_at)}`
                          : ""}
                      </p>
                      {app.status === "pending" && (
                        <div className="v3-ws-item-actions" style={{ gap: 8 }}>
                          <button
                            type="button"
                            className="v3-btn-primary"
                            style={{ padding: "6px 14px", fontSize: 13 }}
                            disabled={busy}
                            onClick={() => void handleApproveApplication(app)}
                          >
                            批准
                          </button>
                          <button
                            type="button"
                            className="v3-btn-text-danger"
                            disabled={busy}
                            onClick={() => setRejectAppTarget(app)}
                          >
                            拒绝
                          </button>
                        </div>
                      )}
                    </article>
                  ))}
                </div>
              ) : (
                <p className="v3-ws-empty">当前筛选条件下没有入职申请。</p>
              )}
            </section>
          </div>
        )}

        {tab === "settings" && (
          <div className="v3-grid-2">
            <section className="v3-ws-card" aria-label="公司概览">
              <div className="v3-ws-head">
                <h3>公司概览</h3>
              </div>
              <dl className="v3-dl">
                <div>
                  <dt>公司名称</dt>
                  <dd>{user.company_name}</dd>
                </div>
                <div>
                  <dt>公司编号</dt>
                  <dd className="v3-tabular">#{user.company_id}</dd>
                </div>
                <div>
                  <dt>当前账号角色</dt>
                  <dd>{ROLE_LABELS[user.role]}</dd>
                </div>
                <div>
                  <dt>已登记成员数</dt>
                  <dd className="v3-tabular">{members.length} 人</dd>
                </div>
              </dl>
            </section>

            <section className="v3-ws-card" aria-label="人工审核策略">
              <div className="v3-ws-head">
                <div>
                  <h3>人工审核策略</h3>
                  <p className="v3-ws-muted" style={{ margin: "4px 0 0" }}>
                    决定分析报告何时需要管理员人工确认后才能正式发布给分析员与查看者。
                  </p>
                </div>
              </div>
              <form
                className="v3-form"
                onSubmit={(e) => void handleUpdateReviewPolicy(e)}
              >
                <label className="v3-field">
                  报告发布前审核规则
                  <select
                    className="v3-select"
                    disabled={busy}
                    value={reviewPolicy}
                    onChange={(e) =>
                      setReviewPolicy(e.target.value as ReviewPolicy)
                    }
                  >
                    <option value="auto">
                      自动（仅涉及高风险或异常校验的正式报告需审核）
                    </option>
                    <option value="strict">
                      严格（含原因假设或正式报告一律需审核）
                    </option>
                    <option value="off">关闭（全部直接发布）</option>
                  </select>
                </label>
                <div>
                  <button
                    type="submit"
                    className="v3-btn-primary"
                    disabled={busy}
                  >
                    {busy ? "正在保存…" : "保存审核策略"}
                  </button>
                </div>
              </form>
            </section>

            {user.role === "owner" && (
              <CompanySpendCard api={api} onUnauthorized={handleAuth} />
            )}
          </div>
        )}
      </main>

      <ConfirmDialog
        open={disableTarget !== null}
        title="确认禁用成员"
        targetLabel={
          disableTarget
            ? `${disableTarget.user_name}${disableTarget.username ? `（@${disableTarget.username}）` : `（用户 #${disableTarget.user_id}）`}`
            : ""
        }
        description="禁用后该成员将立即失去登录与数据访问权限，后续可由管理员重新启用。"
        confirmLabel="确认禁用"
        danger
        busy={busy}
        onConfirm={() => void handleConfirmDisableMember()}
        onCancel={() => setDisableTarget(null)}
      />

      <ConfirmDialog
        open={revokeTarget !== null}
        title="确认撤销邀请码"
        targetLabel={
          revokeTarget
            ? `邀请码 #${revokeTarget.id}（已用 ${revokeTarget.used_count} / ${revokeTarget.max_uses} 次）`
            : ""
        }
        description="撤销后该邀请码将立即失效，不能再用于提交入职申请。"
        confirmLabel="确认撤销"
        danger
        busy={busy}
        onConfirm={() => void handleConfirmRevokeInvitation()}
        onCancel={() => setRevokeTarget(null)}
      />

      <ConfirmDialog
        open={rejectAppTarget !== null}
        title="确认拒绝入职申请"
        targetLabel={
          rejectAppTarget
            ? `${rejectAppTarget.user_name || `用户 #${rejectAppTarget.user_id}`}${rejectAppTarget.username ? `（@${rejectAppTarget.username}）` : ""}`
            : ""
        }
        description="拒绝后该申请人无法登录本公司工作台；如需重新加入，需使用有效邀请码重新提交申请。"
        confirmLabel="确认拒绝"
        danger
        busy={busy}
        onConfirm={() => void handleConfirmRejectApplication()}
        onCancel={() => setRejectAppTarget(null)}
      />

      {resettingMember && (
        <div
          className="v3-modal-backdrop"
          onClick={(e) => {
            if (e.target === e.currentTarget && !busy) {
              setResetPassword("");
              setResetError("");
              setResettingMember(null);
            }
          }}
        >
          <form
            className="v3-modal-card v3-form"
            role="dialog"
            aria-modal="true"
            aria-labelledby="v3-reset-pwd-title"
            noValidate
            onSubmit={(e) => void handleResetPasswordSubmit(e)}
          >
            <div className="v3-ws-head" style={{ marginBottom: 0 }}>
              <div>
                <p className="v3-eyebrow-dark" style={{ marginBottom: 4 }}>
                  所有者安全操作
                </p>
                <h3
                  id="v3-reset-pwd-title"
                  className="v3-modal-title"
                  style={{ margin: 0 }}
                >
                  重置 {resettingMember.user_name} 的密码
                </h3>
              </div>
              <button
                type="button"
                className="v3-btn-secondary"
                disabled={busy}
                onClick={() => {
                  setResetPassword("");
                  setResetError("");
                  setResettingMember(null);
                }}
              >
                关闭
              </button>
            </div>

            <p className="v3-ws-muted" style={{ margin: 0 }}>
              不会读取或显示旧密码。重置成功后，该成员已有的登录会失效。
            </p>

            {resetError && (
              <p className="v3-alert-error" role="alert">
                {resetError}
              </p>
            )}

            <label className="v3-field">
              新密码（8～128 位）
              <input
                ref={resetInputRef}
                className="v3-input"
                type="password"
                autoComplete="new-password"
                maxLength={128}
                disabled={busy}
                value={resetPassword}
                onChange={(e) => setResetPassword(e.target.value)}
              />
            </label>

            <div className="v3-modal-actions">
              <button
                type="button"
                className="v3-btn-secondary"
                disabled={busy}
                onClick={() => {
                  setResetPassword("");
                  setResetError("");
                  setResettingMember(null);
                }}
              >
                取消
              </button>
              <button
                type="submit"
                className="v3-btn-primary"
                disabled={busy}
              >
                {busy ? "正在重置…" : "确认重置"}
              </button>
            </div>
          </form>
        </div>
      )}
    </>
  );
}
