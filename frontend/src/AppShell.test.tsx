// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import { UPLOADS_ENABLED } from "./config/features";
import { sanitizeNextHash } from "./router";
import type { CurrentUser } from "./types";

const TOKEN_KEY = "enterprise-insight.access-token";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(status === 204 ? null : JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeUser(overrides: Partial<CurrentUser> = {}): CurrentUser {
  return {
    id: 1,
    name: "测试用户",
    username: "tester",
    role: "viewer",
    is_active: true,
    created_at: "2026-12-01T00:00:00Z",
    company_id: 10,
    company_name: "华东示例公司",
    membership_status: "approved",
    default_output_mode: "auto",
    company_review_policy: "auto",
    is_platform_admin: false,
    ...overrides,
  };
}

describe("frontend v3 shell, routing, auth, and security invariants", () => {
  beforeEach(() => {
    sessionStorage.clear();
    localStorage.clear();
    window.location.hash = "#/";
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("blocks open redirects in sanitizeNextHash", () => {
    expect(sanitizeNextHash("#/chat/42")).toBe("#/chat/42");
    expect(sanitizeNextHash("#/documents")).toBe("#/documents");
    expect(sanitizeNextHash("//evil.com")).toBe("#/");
    expect(sanitizeNextHash("#//evil.com/steal")).toBe("#/");
    expect(sanitizeNextHash("https://evil.com")).toBe("#/");
    expect(sanitizeNextHash("#/javascript:alert(1)")).toBe("#/");
    expect(sanitizeNextHash("#/\\evil.com")).toBe("#/");
    expect(sanitizeNextHash(null)).toBe("#/chat");
  });

  it("renders static public home for guests with zero API calls and no hidden setup link", () => {
    const fetchMock = vi.spyOn(globalThis, "fetch");
    render(<App />);

    expect(screen.getByText(/让每一份经营洞察/)).toBeTruthy();
    expect(screen.getByText("4 级")).toBeTruthy();
    expect(screen.getByText("0 次")).toBeTruthy();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(document.querySelector('a[href="#/setup"]')).toBeNull();
    expect(UPLOADS_ENABLED).toBe(false);
    expect(document.querySelectorAll('input[type="file"]').length).toBe(0);
  });

  it("redirects guests from protected route to login with encoded next hash and supports hash history", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch");
    window.location.hash = "#/company/members";
    render(<App />);

    await waitFor(() => {
      expect(window.location.hash).toBe("#/login?next=%23%2Fcompany%2Fmembers");
    });
    expect(fetchMock).not.toHaveBeenCalled();

    // Simulate browser back to public home
    window.location.hash = "#/";
    fireEvent(window, new HashChangeEvent("hashchange"));
    await waitFor(() => {
      expect(screen.getByText(/让每一份经营洞察/)).toBeTruthy();
    });
  });

  it("never calls assistant-data-sources for viewer, enforces 403 views, and renders zero file upload inputs", async () => {
    sessionStorage.setItem(TOKEN_KEY, "viewer-jwt");
    window.location.hash = "#/chat";

    const viewer = makeUser({ role: "viewer", is_platform_admin: false });
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/auth/me")) return jsonResponse(viewer);
      if (url.endsWith("/documents")) return jsonResponse([]);
      if (url.endsWith("/conversations")) return jsonResponse([]);
      throw new Error(`Unexpected request for viewer: ${url}`);
    });

    render(<App />);

    await waitFor(() => {
      expect(screen.getByText("华东示例公司")).toBeTruthy();
    });

    const calledUrls = fetchMock.mock.calls.map((c) => String(c[0]));
    expect(calledUrls.some((u) => u.includes("assistant-data-sources"))).toBe(false);
    expect(screen.queryByRole("link", { name: "成员与设置" })).toBeNull();
    expect(screen.queryByRole("link", { name: "平台观测" })).toBeNull();
    expect(document.querySelectorAll('input[type="file"]').length).toBe(0);

    // Direct navigation to admin-only & platform-only routes shows 403 view
    window.location.hash = "#/company/members";
    fireEvent(window, new HashChangeEvent("hashchange"));
    await waitFor(() => {
      expect(screen.getByText("无权限访问")).toBeTruthy();
    });

    window.location.hash = "#/platform";
    fireEvent(window, new HashChangeEvent("hashchange"));
    await waitFor(() => {
      expect(screen.getByText("无权限访问")).toBeTruthy();
    });
  });

  it("clears token and redirects to login on 401", async () => {
    sessionStorage.setItem(TOKEN_KEY, "expired-jwt");
    window.location.hash = "#/documents";

    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      jsonResponse({ detail: "登录令牌无效或已过期" }, 401),
    );

    render(<App />);

    await waitFor(() => {
      expect(sessionStorage.getItem(TOKEN_KEY)).toBeNull();
      expect(window.location.hash).toBe("#/login?next=%23%2Fdocuments");
    });
  });

  it("wipes legacy X-API-Key from memory after initial-password attempt and never stores it", async () => {
    const user = userEvent.setup();
    window.location.hash = "#/login";

    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      jsonResponse({ detail: "访问凭证无效" }, 401),
    );

    render(<App />);
    await user.click(screen.getByText("旧 API Key 账号首次设密码"));

    const keyInput = screen.getByLabelText("旧账号 API Key") as HTMLInputElement;
    await user.type(keyInput, "secret-legacy-api-key-123");
    await user.type(screen.getByLabelText("新用户名"), "migrated_user");
    await user.type(screen.getByLabelText("新密码（至少 8 位）"), "StrongPass123");
    await user.click(screen.getByRole("button", { name: "完成首次密码设置" }));

    await waitFor(() => {
      expect(screen.getByRole("alert").textContent).toContain("访问凭证无效");
    });
    expect(keyInput.value).toBe("");
    expect(sessionStorage.length).toBe(0);
    expect(localStorage.length).toBe(0);
  });

  it("shows platform nav for platform admin and renders profile page at #/me", async () => {
    sessionStorage.setItem(TOKEN_KEY, "padmin-jwt");
    window.location.hash = "#/me";

    const padmin = makeUser({ role: "viewer", is_platform_admin: true });
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/auth/me")) return jsonResponse(padmin);
      if (url.endsWith("/documents")) return jsonResponse([]);
      if (url.endsWith("/conversations")) return jsonResponse([]);
      return jsonResponse([]);
    });

    render(<App />);

    await waitFor(() => {
      expect(screen.getByRole("heading", { name: "个人设置" })).toBeTruthy();
    });
    expect(screen.getByRole("link", { name: "平台观测" })).toBeTruthy();
    expect(screen.queryByRole("link", { name: "成员与设置" })).toBeNull();
    expect(screen.getByText("已授权")).toBeTruthy();
  });
});
