/** Page 10 (`#/me`): personal profile, default output mode, password update, logout. */

import { useEffect, useState, type FormEvent } from "react";
import type { ApiClient } from "../api";
import { ModuleBanner } from "../components/AppShell";
import { MySpendCard } from "../components/ModelSpendCards";
import type { CurrentUser, OutputMode } from "../types";

const ROLE_LABELS: Record<CurrentUser["role"], string> = {
  owner: "所有者",
  admin: "管理员",
  analyst: "分析员",
  viewer: "查看者",
};

export function AccountProfilePage({
  api,
  user,
  refreshUser,
  onLogout,
}: {
  api: ApiClient;
  user: CurrentUser;
  refreshUser: () => Promise<void>;
  onLogout: () => void;
}) {
  const [name, setName] = useState(user.name);
  const [outputMode, setOutputMode] = useState<OutputMode>(
    user.default_output_mode ?? "auto",
  );
  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [savingProfile, setSavingProfile] = useState(false);
  const [savingPassword, setSavingPassword] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    setName(user.name);
    setOutputMode(user.default_output_mode ?? "auto");
  }, [user.name, user.default_output_mode]);

  async function saveProfile(event: FormEvent) {
    event.preventDefault();
    setSavingProfile(true);
    setError("");
    setNotice("");
    try {
      await api.updateMe(name.trim(), outputMode);
      await refreshUser();
      setNotice("个人信息已更新。");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "保存失败，请稍后重试。");
    } finally {
      setSavingProfile(false);
    }
  }

  async function savePassword(event: FormEvent) {
    event.preventDefault();
    setSavingPassword(true);
    setError("");
    setNotice("");
    try {
      await api.changePassword(currentPassword, newPassword);
      setCurrentPassword("");
      setNewPassword("");
      setNotice("密码已更新，其他已登录设备将需要重新登录。");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "修改密码失败，请重试。");
    } finally {
      setSavingPassword(false);
    }
  }

  return (
    <main>
      <ModuleBanner
        eyebrow="个人账户"
        title="个人设置"
        subtitle={`${user.company_name} · ${ROLE_LABELS[user.role]}${user.is_platform_admin ? " · 平台管理员" : ""}`}
        action={
          <button
            type="button"
            className="v3-btn-white"
            onClick={() => void api.logout().catch(() => undefined).finally(onLogout)}
          >
            <span>退出登录</span>
            <span className="v3-btn-white-arrow" aria-hidden="true">
              →
            </span>
          </button>
        }
      />

      <section className="v3-section" style={{ marginTop: 28 }}>
        {error && (
          <p className="v3-alert-error" role="alert" style={{ marginBottom: 16 }}>
            {error}
          </p>
        )}
        {notice && (
          <p className="v3-alert-success" role="status" style={{ marginBottom: 16 }}>
            {notice}
          </p>
        )}

        <div className="v3-grid-2">
          <article className="v3-card">
            <h3>基本信息与偏好</h3>
            <dl className="v3-dl" style={{ margin: "14px 0 20px" }}>
              <div>
                <dt>用户名</dt>
                <dd>{user.username ?? "未设置"}</dd>
              </div>
              <div>
                <dt>所属公司</dt>
                <dd>{user.company_name}</dd>
              </div>
              <div>
                <dt>公司角色</dt>
                <dd>{ROLE_LABELS[user.role]}</dd>
              </div>
              <div>
                <dt>平台运维权限</dt>
                <dd>{user.is_platform_admin ? "已授权" : "未授权"}</dd>
              </div>
            </dl>
            <form className="v3-form" onSubmit={saveProfile}>
              <label className="v3-field">
                <span>显示名称</span>
                <input
                  className="v3-input"
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  required
                  maxLength={100}
                />
              </label>
              <label className="v3-field">
                <span>回答默认展示</span>
                <select
                  className="v3-select"
                  value={outputMode}
                  onChange={(e) => setOutputMode(e.target.value as OutputMode)}
                >
                  <option value="auto">自动（简单问题简答，复杂问题出报告）</option>
                  <option value="answer">总是简答</option>
                  <option value="report">总是完整报告</option>
                </select>
              </label>
              <button
                type="submit"
                className="v3-btn-primary"
                disabled={savingProfile}
              >
                {savingProfile ? "正在保存…" : "保存个人信息"}
              </button>
            </form>
          </article>

          <article className="v3-card">
            <h3>修改登录密码</h3>
            <p style={{ margin: "6px 0 18px" }}>
              修改密码后，当前账号在其他设备上的登录令牌将立即失效。
            </p>
            <form className="v3-form" onSubmit={savePassword}>
              <label className="v3-field">
                <span>当前密码</span>
                <input
                  className="v3-input"
                  type="password"
                  value={currentPassword}
                  onChange={(e) => setCurrentPassword(e.target.value)}
                  required
                  minLength={8}
                  autoComplete="current-password"
                />
              </label>
              <label className="v3-field">
                <span>新密码（至少 8 位）</span>
                <input
                  className="v3-input"
                  type="password"
                  value={newPassword}
                  onChange={(e) => setNewPassword(e.target.value)}
                  required
                  minLength={8}
                  maxLength={128}
                  autoComplete="new-password"
                />
              </label>
              <button
                type="submit"
                className="v3-btn-secondary"
                disabled={savingPassword}
              >
                {savingPassword ? "正在更新…" : "更新密码"}
              </button>
            </form>
          </article>
          <MySpendCard api={api} />
        </div>
      </section>
    </main>
  );
}
