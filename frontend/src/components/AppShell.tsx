import { useEffect, useState, type ReactNode } from "react";
import type { CurrentUser } from "../types";
import type { ParsedRoute, RouteName } from "../router";
import { navigate } from "../router";

interface NavItem {
  route: RouteName;
  hash: string;
  label: string;
}

export function ModuleBanner({
  eyebrow,
  title,
  subtitle,
  variant = "module",
  action,
}: {
  eyebrow: string;
  title: string;
  subtitle?: string;
  variant?: "module" | "observability";
  action?: ReactNode;
}) {
  return (
    <div className="v3-container">
      <header
        className={`v3-banner-frame${variant === "observability" ? " v3-banner-obs" : ""}`}
      >
        <div>
          <p className="v3-eyebrow">{eyebrow}</p>
          <h1 className="v3-banner-title v3-serif">{title}</h1>
          {subtitle && <p className="v3-banner-sub">{subtitle}</p>}
        </div>
        {action && <div>{action}</div>}
      </header>
    </div>
  );
}

export function ForbiddenView({ onBack }: { onBack?: () => void }) {
  return (
    <main className="v3-container">
      <section className="v3-state-box" role="alert">
        <p className="v3-eyebrow-dark">403 · 权限受限</p>
        <h1 className="v3-section-title v3-serif">无权限访问</h1>
        <p>
          当前账号身份无权访问此页面。页面可见性与后端权限校验保持一致；如需开通，请联系公司所有者或平台管理员。
        </p>
        <div className="v3-cta-row" style={{ marginTop: 24 }}>
          <button
            type="button"
            className="v3-btn-primary"
            onClick={() => (onBack ? onBack() : navigate("#/chat"))}
          >
            返回工作台
          </button>
          <a className="v3-btn-secondary" href="#/">
            回到首页
          </a>
        </div>
      </section>
    </main>
  );
}

export function NotFoundView({ loggedIn }: { loggedIn: boolean }) {
  return (
    <main className="v3-container">
      <section className="v3-state-box">
        <p className="v3-eyebrow-dark">404</p>
        <h1 className="v3-section-title v3-serif">页面未找到</h1>
        <p>访问的地址不存在或已迁移。</p>
        <div className="v3-cta-row" style={{ marginTop: 24 }}>
          <a className="v3-btn-primary" href={loggedIn ? "#/chat" : "#/"}>
            {loggedIn ? "返回工作台" : "回到首页"}
          </a>
        </div>
      </section>
    </main>
  );
}

function buildNavItems(user: CurrentUser | null): NavItem[] {
  if (!user) {
    return [{ route: "home", hash: "#/", label: "首页" }];
  }
  const isAdmin = user.role === "owner" || user.role === "admin";
  const items: NavItem[] = [
    { route: "chat", hash: "#/chat", label: "经营助手" },
    { route: "documents", hash: "#/documents", label: "文档知识库" },
    { route: "memory", hash: "#/memory", label: "记忆与术语" },
    { route: "approvals", hash: "#/approvals", label: "审批中心" },
  ];
  if (isAdmin) {
    items.push(
      { route: "company-data", hash: "#/company/data", label: "数据源与契约" },
      { route: "company-members", hash: "#/company/members", label: "成员与设置" },
      { route: "company-observability", hash: "#/company/observability", label: "公司观测" },
    );
  }
  if (user.is_platform_admin) {
    items.push({ route: "platform", hash: "#/platform", label: "平台观测" });
  }
  return items;
}

export function AppShell({
  user,
  route,
  onLogout,
  children,
}: {
  user: CurrentUser | null;
  route: ParsedRoute;
  onLogout?: () => void;
  children: ReactNode;
}) {
  const [scrolled, setScrolled] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);

  useEffect(() => {
    const onScroll = () => setScrolled(window.scrollY > 48);
    onScroll();
    window.addEventListener("scroll", onScroll, { passive: true });
    return () => window.removeEventListener("scroll", onScroll);
  }, []);

  useEffect(() => {
    setMenuOpen(false);
  }, [route.rawHash]);

  const navItems = buildNavItems(user);

  return (
    <div className="v3-root">
      <div className={`v3-nav-wrap${scrolled ? " v3-nav-scrolled" : ""}`}>
        <nav className="v3-nav" aria-label="主导航">
          <a className="v3-brand" href="#/">
            <span className="v3-brand-mark" aria-hidden="true">
              EI
            </span>
            <span>企业经营洞察</span>
            {user && <span className="v3-brand-company">{user.company_name}</span>}
          </a>

          <button
            type="button"
            className="v3-menu-toggle"
            aria-expanded={menuOpen}
            aria-label="切换导航菜单"
            onClick={() => setMenuOpen((prev) => !prev)}
          >
            {menuOpen ? "收起菜单" : "菜单"}
          </button>

          <div className={`v3-nav-links${menuOpen ? " v3-open" : ""}`}>
            {navItems.map((item) => (
              <a
                key={item.hash}
                href={item.hash}
                className={`v3-nav-link${route.name === item.route ? " v3-active" : ""}`}
                aria-current={route.name === item.route ? "page" : undefined}
              >
                {item.label}
              </a>
            ))}
          </div>

          <div className="v3-nav-actions">
            {user ? (
              <>
                <a
                  href="#/me"
                  className={`v3-glass-pill${route.name === "me" ? " v3-active" : ""}`}
                >
                  <span>{user.name}</span>
                </a>
                {onLogout && (
                  <button type="button" className="v3-glass-pill" onClick={onLogout}>
                    退出
                  </button>
                )}
              </>
            ) : (
              <>
                <a href="#/login" className="v3-nav-link">
                  登录
                </a>
                <a href="#/register" className="v3-glass-pill">
                  申请加入
                </a>
              </>
            )}
          </div>
        </nav>
      </div>

      {children}

      <footer className="v3-footer">
        <span>企业经营洞察助手 · 只读经营库 · 证据可溯 · 权限隔离</span>
        <span>
          {user ? (
            <a href="#/me" style={{ color: "inherit" }}>
              个人设置
            </a>
          ) : (
            <a href="#/login" style={{ color: "inherit" }}>
              登录工作台
            </a>
          )}
        </span>
      </footer>
    </div>
  );
}
