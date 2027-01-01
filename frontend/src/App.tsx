import { FormEvent, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiClient, ApiError } from "./api";
import { AppShell, ForbiddenView, NotFoundView } from "./components/AppShell";
import { ReportView } from "./components/ReportPanel";
import { AccountProfilePage } from "./pages/AccountProfilePage";
import { ApprovalsCenterPage } from "./pages/ApprovalsCenterPage";
import { AssistantWorkspacePage } from "./pages/AssistantWorkspacePage";
import { AuthPages } from "./pages/AuthPages";
import { CompanyMembersPage } from "./pages/CompanyMembersPage";
import { CompanyObservabilityPage } from "./pages/CompanyObservabilityPage";
import { DataSourcesPage } from "./pages/DataSourcesPage";
import { DocumentsWorkspacePage } from "./pages/DocumentsWorkspacePage";
import { MemoryGlossaryPage } from "./pages/MemoryGlossaryPage";
import { PlatformObservabilityPage } from "./pages/PlatformObservabilityPage";
import { PublicHomePage } from "./pages/PublicHomePage";
import { buildLoginHash, navigate, useHashRoute, type ParsedRoute, type RouteName } from "./router";
import type { AssistantDataSource, CompanyInvitation, CompanyMember, Conversation, CurrentUser, DataSource, DocumentChunk, DocumentItem } from "./types";

export { ReportView };

const TOKEN_KEY = "enterprise-insight.access-token";
const PUBLIC_ROUTES = new Set<RouteName>(["home", "login", "register", "reapply", "setup"]);

function toChineseError(error: unknown) {
  return error instanceof Error ? error.message : "操作失败，请稍后重试。";
}

function formatDate(value?: string | null) {
  return value ? new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "short" }).format(new Date(value)) : "未记录";
}

function statusLabel(status: string) {
  return ({ queued: "等待执行", running: "正在分析", retrying: "正在重试", awaiting_review: "等待人工审核", completed: "已完成", partial: "部分完成", incomplete: "未完成", failed: "处理失败", cancelled: "已取消", needs_clarification: "请补充信息", waiting_user: "请补充信息", ready: "可用", pending: "等待处理", processing: "正在处理", discovery_failed: "发现失败", approved: "已启用", disabled: "已禁用", rejected: "已拒绝" } as Record<string, string>)[status] ?? status;
}

export function DocumentPage({ api, user, documents, refreshDocuments }: { api: ApiClient; user: CurrentUser; documents: DocumentItem[]; refreshDocuments: () => Promise<void> }) {
  const [selectedId, setSelectedId] = useState<number | null>(null); const [chunks, setChunks] = useState<DocumentChunk[]>([]); const [error, setError] = useState(""); const [busy, setBusy] = useState(false); const [showDraftForm, setShowDraftForm] = useState(false); const [editing, setEditing] = useState<DocumentItem | null>(null);
  const selected = documents.find((document) => document.id === selectedId) ?? null;
  const canCreate = user.role !== "viewer";
  const canMutate = (document: DocumentItem) => user.role === "owner" || user.role === "admin" || document.uploaded_by_user_id === user.id;
  const hasPendingDocuments = documents.some((document) => document.status === "pending" || document.status === "processing");
  useEffect(() => { if (!hasPendingDocuments) return; const timer = window.setInterval(() => { void refreshDocuments().catch((reason) => setError(toChineseError(reason))); }, 2500); return () => window.clearInterval(timer); }, [hasPendingDocuments, refreshDocuments]);
  useEffect(() => { if (!selected || selected.status !== "completed") { setChunks([]); return; } void api.documentChunks(selected.id).then(setChunks).catch((reason) => setError(toChineseError(reason))); }, [api, selected?.id, selected?.status]);
  function selectDocument(document: DocumentItem) { setSelectedId(document.id); setChunks([]); setEditing(null); setError(""); }
  async function saveDraft(event: FormEvent<HTMLFormElement>) { event.preventDefault(); const formElement = event.currentTarget; const form = new FormData(formElement); const payload = { name: String(form.get("name") ?? "").trim(), source: String(form.get("source") ?? "").trim(), content: String(form.get("content") ?? "").trim(), min_view_role: String(form.get("min_view_role") ?? "any") as "any" | "admin" | "owner" }; if (!payload.name || !payload.source || !payload.content) { setError("资料名称、来源和正文都不能为空。"); return; } setBusy(true); setError(""); try { const created = await api.createDocument(payload); formElement.reset(); setShowDraftForm(false); setSelectedId(created.id); await refreshDocuments(); } catch (reason) { setError(toChineseError(reason)); } finally { setBusy(false); } }
  async function beginEdit() { if (!selected) return; setBusy(true); setError(""); try { const document = await api.document(selected.id); if (document.file_type || !document.content) { setError("上传文件的正文不能直接编辑；文件上传当前未开放，请保留原文件。"); return; } setEditing(document); } catch (reason) { setError(toChineseError(reason)); } finally { setBusy(false); } }
  async function saveEdit(event: FormEvent<HTMLFormElement>) { event.preventDefault(); if (!editing) return; const form = new FormData(event.currentTarget); const payload = { name: String(form.get("name") ?? "").trim(), source: String(form.get("source") ?? "").trim(), content: String(form.get("content") ?? "").trim(), min_view_role: String(form.get("min_view_role") ?? "any") as "any" | "admin" | "owner" }; if (!payload.name || !payload.source || !payload.content) { setError("资料名称、来源和正文都不能为空。"); return; } setBusy(true); setError(""); try { await api.updateDocument(editing.id, payload); setEditing(null); await refreshDocuments(); } catch (reason) { setError(toChineseError(reason)); } finally { setBusy(false); } }
  async function remove(document: DocumentItem) { if (!window.confirm(`确定删除“${document.name}”吗？删除后该文档不能再作为分析证据。`)) return; setBusy(true); setError(""); try { await api.deleteDocument(document.id); if (selectedId === document.id) { setSelectedId(null); setChunks([]); setEditing(null); } await refreshDocuments(); } catch (reason) { setError(toChineseError(reason)); } finally { setBusy(false); } }
  const documentForm = (mode: "create" | "edit") => <form className="document-draft-form" onSubmit={mode === "create" ? saveDraft : saveEdit}><div className="document-form-grid"><label>资料名称<input name="name" defaultValue={mode === "edit" ? editing?.name : ""} required disabled={busy} placeholder="例如：华东区 7 月客户回访纪要" /></label><label>来源<input name="source" defaultValue={mode === "edit" ? editing?.source : "手工录入"} required disabled={busy} placeholder="例如：经营例会" /></label><label>最小可见范围<select name="min_view_role" defaultValue={mode === "edit" ? editing?.min_view_role : "any"} disabled={busy}><option value="any">所有公司成员</option>{(user.role === "admin" || user.role === "owner") && <option value="admin">仅管理员及所有者</option>}{user.role === "owner" && <option value="owner">仅公司所有者</option>}</select></label></div><label>正文<textarea name="content" defaultValue={mode === "edit" ? editing?.content ?? "" : ""} required disabled={busy} placeholder="粘贴已确认的业务资料；请标明事实来源和时间范围。" /></label><div className="document-form-actions"><button className="primary-button" disabled={busy}>{busy ? "正在保存…" : mode === "create" ? "保存资料草稿" : "保存修改"}</button><button className="secondary-button" type="button" disabled={busy} onClick={() => mode === "create" ? setShowDraftForm(false) : setEditing(null)}>取消</button></div></form>;
  return <main className="page-content"><header className="page-header"><div><p className="kicker">公司资料</p><h2>文档知识库</h2><p>文件上传暂未开放；手工文本仍可建立可引用分块，只有处理完成的资料才能进入分析证据范围。</p></div></header>{error && <p className="inline-error" role="alert">{error}</p>}{canCreate ? <section className="document-inputs"><section className="document-draft"><div><p className="kicker">文本资料</p><h3>录入并建立索引</h3><p>适合会议纪要或经营说明；保存后会异步分块和向量化。</p></div><button className="secondary-button" onClick={() => { setShowDraftForm((value) => !value); setEditing(null); }} disabled={busy}>{showDraftForm ? "收起录入" : "录入文本"}</button>{showDraftForm && documentForm("create")}</section></section> : <p className="notice">查看者可以检索已授权资料，但不能新增、修改或删除资料。</p>}<div className="document-layout"><section className="document-list"><h3>当前公司资料</h3>{documents.length ? documents.map((document) => <article key={document.id} className={selected?.id === document.id ? "document-row active" : "document-row"}><button onClick={() => void selectDocument(document)}><strong>{document.name}</strong><small>{document.file_type || document.source} · {formatDate(document.created_at)}</small><span className={`status status-${document.status}`}>{statusLabel(document.status)}</span></button>{document.error_message && <p className="inline-error">{document.error_message}</p>}{canMutate(document) && <button className="text-button reject-button" disabled={busy} onClick={() => void remove(document)}>删除</button>}</article>) : <div className="empty-state">尚无资料。录入文本后，系统会建立可引用的证据索引。</div>}</section><section className="chunk-detail">{selected ? <><header><div><p className="kicker">资料详情</p><h3>{selected.name}</h3><p>{chunks.length ? `${chunks.length} 个可引用分块` : "等待建立可引用分块"}</p></div><div className="document-detail-actions"><span className={`status status-${selected.status}`}>{statusLabel(selected.status)}</span>{canMutate(selected) && selected.content && !selected.file_type && <button className="text-button" disabled={busy} onClick={() => void beginEdit()}>编辑资料</button>}</div></header>{editing ? documentForm("edit") : selected.status !== "completed" ? <div className="empty-state">该资料仍在处理，页面会自动刷新状态。</div> : chunks.length ? <div className="chunk-list">{chunks.map((chunk) => <article key={chunk.id}><strong>分块 #{chunk.chunk_index + 1}</strong><small>{chunk.token_count} tokens{chunk.page_number ? ` · 第 ${chunk.page_number} 页` : ""}</small><p>{chunk.content}</p></article>)}</div> : <div className="empty-state">资料处理完成，但当前没有可展示的分块。</div>}</> : <div className="empty-state">选择一条资料，查看它的可引用证据分块。</div>}</section></div></main>;
}

function Workspace({
  token,
  route,
  onLogout,
}: {
  token: string;
  route: ParsedRoute;
  onLogout: (redirectHash?: string) => void;
}) {
  const api = useMemo(() => new ApiClient(token), [token]);
  const [user, setUser] = useState<CurrentUser | null>(null);
  const [sources, setSources] = useState<DataSource[]>([]);
  const [assistantSources, setAssistantSources] = useState<AssistantDataSource[]>([]);
  const [documents, setDocuments] = useState<DocumentItem[]>([]);
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [members, setMembers] = useState<CompanyMember[]>([]);
  const [invitations, setInvitations] = useState<CompanyInvitation[]>([]);
  const [error, setError] = useState("");
  const [forbidden, setForbidden] = useState(false);
  const [loading, setLoading] = useState(true);
  const routeHashRef = useRef(route.rawHash);
  routeHashRef.current = route.rawHash;

  const refreshUser = useCallback(async () => setUser(await api.me()), [api]);
  // Only owners and admins open the data source page, and both may analyze: a
  // snapshot enabled there must also reach the chat page's list.
  const refreshSources = useCallback(async () => {
    const [nextSources, nextAssistantSources] = await Promise.all([
      api.dataSources(),
      api.assistantDataSources(),
    ]);
    setSources(nextSources);
    setAssistantSources(nextAssistantSources);
  }, [api]);
  const refreshDocuments = useCallback(
    async (signal?: AbortSignal) => setDocuments(await api.documents(signal)),
    [api],
  );
  const refreshConversations = useCallback(async () => setConversations(await api.conversations()), [api]);
  const refreshMembers = useCallback(async () => setMembers(await api.members()), [api]);
  const refreshInvitations = useCallback(async () => setInvitations(await api.invitations()), [api]);

  const refreshAll = useCallback(async () => {
    setForbidden(false);
    setError("");
    try {
      const current = await api.me();
      setUser(current);
      const canAnalyze = current.role === "owner" || current.role === "admin" || current.role === "analyst";
      const [nextAssistantSources, nextDocuments, nextConversations] = await Promise.all([
        canAnalyze ? api.assistantDataSources() : Promise.resolve([]),
        api.documents(),
        api.conversations(),
      ]);
      setAssistantSources(nextAssistantSources);
      setDocuments(nextDocuments);
      setConversations(nextConversations);
      if (current.role === "owner" || current.role === "admin") {
        const [nextSources, nextMembers, nextInvitations] = await Promise.all([
          api.dataSources(),
          api.members(),
          api.invitations(),
        ]);
        setSources(nextSources);
        setMembers(nextMembers);
        setInvitations(nextInvitations);
      } else {
        setSources([]);
        setMembers([]);
        setInvitations([]);
      }
    } catch (reason) {
      if (reason instanceof ApiError && reason.status === 401) {
        onLogout(buildLoginHash(routeHashRef.current));
        return;
      }
      if (reason instanceof ApiError && reason.status === 403) {
        setForbidden(true);
        return;
      }
      setError(toChineseError(reason));
    } finally {
      setLoading(false);
    }
  }, [api, onLogout]);

  useEffect(() => {
    void refreshAll();
  }, [refreshAll]);

  useEffect(() => {
    if (user && (route.name === "login" || route.name === "register" || route.name === "reapply" || route.name === "setup")) {
      navigate("#/chat");
    }
  }, [user, route.name]);

  const handleLogout = useCallback(() => {
    void api.logout().catch(() => undefined).finally(() => onLogout("#/login"));
  }, [api, onLogout]);

  if (loading) {
    return (
      <AppShell user={null} route={route}>
        <main className="v3-container">
          <section className="v3-state-box" aria-busy="true">
            <p className="v3-eyebrow-dark">加载中</p>
            <h1 className="v3-section-title v3-serif">企业经营洞察</h1>
            <p>正在加载当前公司工作台…</p>
          </section>
        </main>
      </AppShell>
    );
  }

  if (forbidden) {
    return (
      <AppShell user={user} route={route} onLogout={handleLogout}>
        <ForbiddenView />
      </AppShell>
    );
  }

  if (!user) {
    return (
      <AppShell user={null} route={route}>
        <main className="v3-container">
          <section className="v3-state-box" role="alert">
            <p className="v3-alert-error">{error || "无法读取当前账户信息。"}</p>
            <div className="v3-cta-row" style={{ marginTop: 20 }}>
              <button type="button" className="v3-btn-primary" onClick={() => void refreshAll()}>
                重试
              </button>
              <button type="button" className="v3-btn-secondary" onClick={() => onLogout("#/login")}>
                返回登录
              </button>
            </div>
          </section>
        </main>
      </AppShell>
    );
  }

  const isAdmin = user.role === "owner" || user.role === "admin";
  const isPlatformAdmin = Boolean(user.is_platform_admin);

  function renderBody() {
    if (route.name === "home") return <PublicHomePage loggedIn />;
    if (route.name === "me") {
      return (
        <AccountProfilePage
          api={api}
          user={user!}
          refreshUser={refreshUser}
          onLogout={() => onLogout("#/login")}
        />
      );
    }
    if (route.name === "chat") {
      const routeConvId = route.params.id ? Number(route.params.id) : undefined;
      return (
        <AssistantWorkspacePage
          api={api}
          user={user!}
          sources={assistantSources}
          documents={documents}
          conversations={conversations}
          routeConversationId={routeConvId}
          refreshConversations={refreshConversations}
          refreshDocuments={refreshDocuments}
          onUnauthorized={() => onLogout(buildLoginHash(routeHashRef.current))}
        />
      );
    }
    if (route.name === "documents") {
      return (
        <DocumentsWorkspacePage
          api={api}
          user={user!}
          documents={documents}
          refreshDocuments={refreshDocuments}
          onUnauthorized={() => onLogout(buildLoginHash(routeHashRef.current))}
        />
      );
    }
    if (route.name === "memory") {
      return (
        <MemoryGlossaryPage
          api={api}
          user={user!}
          onUnauthorized={() => onLogout(buildLoginHash(routeHashRef.current))}
        />
      );
    }
    if (route.name === "approvals") {
      return (
        <ApprovalsCenterPage
          api={api}
          user={user!}
          onUnauthorized={() => onLogout(buildLoginHash(routeHashRef.current))}
        />
      );
    }
    if (route.name === "company-data") {
      if (!isAdmin) return <ForbiddenView />;
      return (
        <DataSourcesPage
          api={api}
          sources={sources}
          refresh={refreshSources}
          onUnauthorized={() => onLogout(buildLoginHash(routeHashRef.current))}
        />
      );
    }
    if (route.name === "company-members") {
      if (!isAdmin) return <ForbiddenView />;
      return (
        <CompanyMembersPage
          api={api}
          user={user!}
          members={members}
          invitations={invitations}
          refreshUser={refreshUser}
          refreshMembers={refreshMembers}
          refreshInvitations={refreshInvitations}
          onUnauthorized={() => onLogout(buildLoginHash(routeHashRef.current))}
        />
      );
    }
    if (route.name === "company-observability") {
      if (!isAdmin) return <ForbiddenView />;
      return (
        <CompanyObservabilityPage
          api={api}
          sources={sources}
          onUnauthorized={() => onLogout(buildLoginHash(routeHashRef.current))}
        />
      );
    }
    if (route.name === "platform") {
      if (!isPlatformAdmin) return <ForbiddenView />;
      return (
        <PlatformObservabilityPage
          api={api}
          route={route}
          onUnauthorized={() => onLogout(buildLoginHash(routeHashRef.current))}
        />
      );
    }
    return <NotFoundView loggedIn />;
  }

  return (
    <AppShell user={user} route={route} onLogout={handleLogout}>
      {error && (
        <div className="v3-container" style={{ marginTop: 16 }}>
          <p className="v3-alert-error" role="alert">
            {error}
          </p>
        </div>
      )}
      {renderBody()}
    </AppShell>
  );
}

export default function App() {
  const [token, setToken] = useState(() => sessionStorage.getItem(TOKEN_KEY));
  const route = useHashRoute();

  const handleLogout = useCallback((redirectHash?: string) => {
    sessionStorage.removeItem(TOKEN_KEY);
    setToken(null);
    if (redirectHash) {
      navigate(redirectHash);
    }
  }, []);

  const handleLoggedIn = useCallback((nextToken: string) => {
    sessionStorage.setItem(TOKEN_KEY, nextToken);
    setToken(nextToken);
  }, []);

  useEffect(() => {
    if (!token && !PUBLIC_ROUTES.has(route.name)) {
      navigate(buildLoginHash(route.rawHash));
    }
  }, [token, route.name, route.rawHash]);

  if (token) {
    return <Workspace token={token} route={route} onLogout={handleLogout} />;
  }

  if (route.name === "home") {
    return (
      <AppShell user={null} route={route}>
        <PublicHomePage loggedIn={false} />
      </AppShell>
    );
  }

  if (route.name === "login" || route.name === "register" || route.name === "reapply" || route.name === "setup") {
    return (
      <AppShell user={null} route={route}>
        <AuthPages mode={route.name} route={route} onLoggedIn={handleLoggedIn} />
      </AppShell>
    );
  }

  return (
    <AppShell user={null} route={route}>
      <AuthPages mode="login" route={route} onLoggedIn={handleLoggedIn} />
    </AppShell>
  );
}
