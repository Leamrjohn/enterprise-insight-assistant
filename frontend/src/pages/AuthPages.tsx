/** Page 1 (`#/login`, `#/register`, `#/reapply`, hidden `#/setup`) + collapsible legacy API-key password setup. */

import { useState, type FormEvent } from "react";
import {
  applyForMembership,
  bootstrapOwner,
  login,
  reapplyForMembership,
  setupInitialPassword,
} from "../api";
import type { ParsedRoute } from "../router";
import { navigate, sanitizeNextHash } from "../router";

type AuthMode = "login" | "register" | "reapply" | "setup";

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : "操作失败，请稍后重试。";
}

export function AuthPages({
  mode,
  route,
  onLoggedIn,
}: {
  mode: AuthMode;
  route: ParsedRoute;
  onLoggedIn: (token: string) => void;
}) {
  const [name, setName] = useState("");
  const [companyName, setCompanyName] = useState("");
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [invitationCode, setInvitationCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  // Legacy API key stays strictly in component memory and is wiped in finally.
  const [legacyApiKey, setLegacyApiKey] = useState("");
  const [legacyUsername, setLegacyUsername] = useState("");
  const [legacyPassword, setLegacyPassword] = useState("");
  const [legacyBusy, setLegacyBusy] = useState(false);
  const [legacyError, setLegacyError] = useState("");
  const [legacyNotice, setLegacyNotice] = useState("");

  const headingMap: Record<AuthMode, { eyebrow: string; title: string; lead: string }> = {
    login: {
      eyebrow: "账户认证",
      title: "登录工作台",
      lead: "登录后仅加载所属公司授权范围内的数据源、文档与对话任务。",
    },
    register: {
      eyebrow: "账户认证",
      title: "申请加入公司",
      lead: "请填写公司管理员发放的有效邀请码，经审批通过后即可登录。",
    },
    reapply: {
      eyebrow: "账户认证",
      title: "重新提交申请",
      lead: "此前申请未通过时，可使用原公司新发放的有效邀请码重新提交。",
    },
    setup: {
      eyebrow: "首次部署",
      title: "初始化首个公司",
      lead: "仅用于全新部署时创建首个公司与所有者账号，初始化完成后不可重复执行。",
    },
  };

  async function handleSubmit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError("");
    setNotice("");
    try {
      if (mode === "login") {
        const res = await login(username.trim(), password);
        onLoggedIn(res.access_token);
        const safeNext = sanitizeNextHash(route.query.get("next"));
        window.location.hash = safeNext === "#/" ? "#/chat" : safeNext;
        return;
      }
      if (mode === "setup") {
        const res = await bootstrapOwner({
          name: name.trim(),
          company_name: companyName.trim(),
          username: username.trim(),
          password,
        });
        onLoggedIn(res.access_token);
        navigate("#/chat");
        return;
      }
      if (mode === "register") {
        await applyForMembership({
          name: name.trim(),
          username: username.trim(),
          password,
          invitation_code: invitationCode.trim(),
        });
        setPassword("");
        setInvitationCode("");
        setNotice("入职申请已提交，待公司管理员批准后即可使用账号密码登录。");
        return;
      }
      await reapplyForMembership({
        username: username.trim(),
        password,
        invitation_code: invitationCode.trim(),
      });
      setPassword("");
      setInvitationCode("");
      setNotice("已重新提交加入申请，请等待公司管理员审核。");
    } catch (reason) {
      setError(errorText(reason));
    } finally {
      setBusy(false);
    }
  }

  async function handleLegacyInitialPassword(event: FormEvent) {
    event.preventDefault();
    const keySnapshot = legacyApiKey.trim();
    if (!keySnapshot) {
      setLegacyError("请填写旧账号的 API Key。");
      return;
    }
    setLegacyBusy(true);
    setLegacyError("");
    setLegacyNotice("");
    try {
      await setupInitialPassword(keySnapshot, {
        username: legacyUsername.trim(),
        password: legacyPassword,
      });
      setLegacyPassword("");
      setLegacyNotice("首次密码已设置，请使用上方用户名与密码登录。");
    } catch (reason) {
      setLegacyError(errorText(reason));
    } finally {
      // Security requirement: wipe API key from memory regardless of outcome.
      setLegacyApiKey("");
      setLegacyBusy(false);
    }
  }

  const copy = headingMap[mode];

  return (
    <main className="v3-auth-wrap">
      <section className="v3-auth-hero">
        <p className="v3-eyebrow">{copy.eyebrow}</p>
        <h1 className="v3-banner-title v3-serif">{copy.title}</h1>
        <p className="v3-banner-sub">{copy.lead}</p>
      </section>

      <section className="v3-card">
        <div className="v3-cta-row" style={{ marginBottom: 20 }}>
          <a
            href="#/login"
            className={mode === "login" ? "v3-btn-primary" : "v3-btn-secondary"}
          >
            登录
          </a>
          <a
            href="#/register"
            className={mode === "register" ? "v3-btn-primary" : "v3-btn-secondary"}
          >
            申请加入
          </a>
          <a
            href="#/reapply"
            className={mode === "reapply" ? "v3-btn-primary" : "v3-btn-secondary"}
          >
            重新申请
          </a>
        </div>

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

        <form className="v3-form" onSubmit={handleSubmit}>
          {(mode === "register" || mode === "setup") && (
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
          )}
          {mode === "setup" && (
            <label className="v3-field">
              <span>公司名称</span>
              <input
                className="v3-input"
                value={companyName}
                onChange={(e) => setCompanyName(e.target.value)}
                required
                maxLength={120}
              />
            </label>
          )}
          <label className="v3-field">
            <span>用户名</span>
            <input
              className="v3-input"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              required
              minLength={3}
              maxLength={64}
              autoComplete="username"
            />
          </label>
          <label className="v3-field">
            <span>密码</span>
            <input
              className="v3-input"
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              required
              minLength={8}
              maxLength={128}
              autoComplete={mode === "login" ? "current-password" : "new-password"}
            />
          </label>
          {(mode === "register" || mode === "reapply") && (
            <label className="v3-field">
              <span>公司邀请码</span>
              <input
                className="v3-input v3-mono"
                value={invitationCode}
                onChange={(e) => setInvitationCode(e.target.value)}
                required
              />
            </label>
          )}
          <button type="submit" className="v3-btn-primary" disabled={busy}>
            {busy ? "正在提交…" : copy.title}
          </button>
        </form>

        {mode === "login" && (
          <details className="v3-details">
            <summary>旧 API Key 账号首次设密码</summary>
            <p style={{ fontSize: 13, color: "var(--v3-muted)", margin: "10px 0 14px" }}>
              仅用于早期本地 API Key 账号的一次性密码迁移。API Key 仅在本次提交内存中使用，提交结束后立即清空，不写入浏览器存储。
            </p>
            {legacyError && (
              <p className="v3-alert-error" role="alert" style={{ marginBottom: 12 }}>
                {legacyError}
              </p>
            )}
            {legacyNotice && (
              <p className="v3-alert-success" role="status" style={{ marginBottom: 12 }}>
                {legacyNotice}
              </p>
            )}
            <form className="v3-form" onSubmit={handleLegacyInitialPassword}>
              <label className="v3-field">
                <span>旧账号 API Key</span>
                <input
                  className="v3-input v3-mono"
                  type="password"
                  value={legacyApiKey}
                  onChange={(e) => setLegacyApiKey(e.target.value)}
                  required
                  autoComplete="off"
                />
              </label>
              <label className="v3-field">
                <span>新用户名</span>
                <input
                  className="v3-input"
                  value={legacyUsername}
                  onChange={(e) => setLegacyUsername(e.target.value)}
                  required
                  minLength={3}
                  maxLength={64}
                />
              </label>
              <label className="v3-field">
                <span>新密码（至少 8 位）</span>
                <input
                  className="v3-input"
                  type="password"
                  value={legacyPassword}
                  onChange={(e) => setLegacyPassword(e.target.value)}
                  required
                  minLength={8}
                  maxLength={128}
                  autoComplete="new-password"
                />
              </label>
              <button type="submit" className="v3-btn-secondary" disabled={legacyBusy}>
                {legacyBusy ? "正在设置…" : "完成首次密码设置"}
              </button>
            </form>
          </details>
        )}
      </section>
    </main>
  );
}
