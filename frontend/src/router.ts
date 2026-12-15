/** Minimal zero-dependency hash router with open-redirect protection. */

import { useEffect, useState } from "react";

export type RouteName =
  | "home"
  | "login"
  | "register"
  | "reapply"
  | "setup"
  | "chat"
  | "documents"
  | "memory"
  | "approvals"
  | "company-data"
  | "company-members"
  | "company-observability"
  | "platform"
  | "me"
  | "not-found";

export interface ParsedRoute {
  name: RouteName;
  rawHash: string;
  path: string;
  params: Record<string, string>;
  query: URLSearchParams;
}

/** Accept only safe in-app `#/` hashes; discard protocol-relative or external URLs. */
export function sanitizeNextHash(candidate: string | null | undefined): string {
  if (!candidate) return "#/chat";
  const trimmed = candidate.trim();
  if (!trimmed.startsWith("#/")) return "#/";
  const rest = trimmed.slice(1); // starts with "/"
  if (rest.startsWith("//") || rest.includes("\\") || /[\r\n]/.test(rest)) return "#/";
  if (/^\/[a-z][a-z0-9+.-]*:/i.test(rest)) return "#/";
  return trimmed;
}

export function parseHash(raw: string): ParsedRoute {
  const normalized = raw.startsWith("#") ? raw.slice(1) : raw;
  const [pathPart, queryPart = ""] = (normalized || "/").split("?");
  const path = pathPart.startsWith("/") ? pathPart : `/${pathPart}`;
  const cleanPath = path.length > 1 ? path.replace(/\/+$/, "") : path;
  const query = new URLSearchParams(queryPart);
  const rawHash = `#${cleanPath}${queryPart ? `?${queryPart}` : ""}`;

  const chatMatch = /^\/chat\/(\d+)$/.exec(cleanPath);
  if (chatMatch) {
    return { name: "chat", rawHash, path: cleanPath, params: { id: chatMatch[1] }, query };
  }
  const exact: Record<string, RouteName> = {
    "/": "home",
    "/login": "login",
    "/register": "register",
    "/reapply": "reapply",
    "/setup": "setup",
    "/chat": "chat",
    "/documents": "documents",
    "/memory": "memory",
    "/approvals": "approvals",
    "/company/data": "company-data",
    "/company/members": "company-members",
    "/company/observability": "company-observability",
    "/platform": "platform",
    "/me": "me",
  };
  const name = exact[cleanPath] ?? (cleanPath.startsWith("/platform/") ? "platform" : "not-found");
  return { name, rawHash, path: cleanPath, params: {}, query };
}

export function navigate(targetHash: string): void {
  const safe = targetHash.startsWith("#/") ? targetHash : `#/${targetHash.replace(/^\/+/, "")}`;
  window.location.hash = safe;
}

export function buildLoginHash(nextHash?: string): string {
  const safe = sanitizeNextHash(nextHash);
  if (safe === "#/" || safe.startsWith("#/login")) return "#/login";
  return `#/login?next=${encodeURIComponent(safe)}`;
}

export function useHashRoute(): ParsedRoute {
  const [route, setRoute] = useState<ParsedRoute>(() => parseHash(window.location.hash));
  useEffect(() => {
    const onHashChange = () => setRoute(parseHash(window.location.hash));
    window.addEventListener("hashchange", onHashChange);
    return () => window.removeEventListener("hashchange", onHashChange);
  }, []);
  return route;
}
