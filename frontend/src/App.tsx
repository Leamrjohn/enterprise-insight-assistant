import { FormEvent, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiClient, ApiError } from "./api";
import { AppShell, ForbiddenView, ModuleBanner, NotFoundView } from "./components/AppShell";
import { AccountProfilePage } from "./pages/AccountProfilePage";
import { AuthPages } from "./pages/AuthPages";
import { PublicHomePage } from "./pages/PublicHomePage";
import { buildLoginHash, navigate, useHashRoute, type ParsedRoute, type RouteName } from "./router";
import type { AssistantDataSource, OutputMode, ReviewPolicy, CompanyInvitation, CompanyMember, Conversation, ConversationMessage, CreatedCompanyInvitation, CurrentUser, DataConnection, DataSource, DocumentChunk, DocumentItem, MembershipApplication, Report, ReviewRequest, Snapshot, Task, TaskMetrics, TaskStatus } from "./types";

const TOKEN_KEY = "enterprise-insight.access-token";
const terminal = new Set<TaskStatus>(["completed", "partial", "failed", "cancelled", "needs_clarification", "awaiting_review"]);
const PUBLIC_ROUTES = new Set<RouteName>(["home", "login", "register", "reapply", "setup"]);

function toChineseError(error: unknown) {
  return error instanceof Error ? error.message : "操作失败，请稍后重试。";
}

function formatDate(value?: string | null) {
  return value ? new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "short" }).format(new Date(value)) : "未记录";
}

function statusLabel(status: string) {
  return ({ queued: "等待执行", running: "正在分析", retrying: "正在重试", awaiting_review: "等待人工审核", completed: "已完成", partial: "部分完成", failed: "处理失败", cancelled: "已取消", needs_clarification: "请补充信息", ready: "可用", pending: "等待处理", processing: "正在处理", discovery_failed: "发现失败", approved: "已启用", disabled: "已禁用", rejected: "已拒绝" } as Record<string, string>)[status] ?? status;
}

const renderReasonLabels: Record<string, string> = {
  explicit_request: "按你本次的要求",
  user_preference: "按你的默认展示偏好",
  auto_anomaly: "涉及被标记为疑似错误的数据",
  auto_diagnostic: "这是诊断类问题",
  auto_evidence_volume: "证据较多",
  auto_default_answer: "简单问题默认简答",
};
const reviewReasonNotices: Record<string, string> = {
  review_policy_strict: "公司开启了严格审核，报告尚未作为正式结论发布。管理员可在“运行与审核”处理。",
  suspected_data_formal_report: "报告用到了被标记为疑似错误的数据，尚未作为正式结论发布。管理员可在“运行与审核”处理。",
};
const defaultReviewNotice = "草稿包含需要人工确认的因果假设，尚未作为正式结论发布。管理员可在“运行与审核”处理。";

export function ReportView({ report, task }: { report: Report | null; task: Task | null }) {
  const [expanded, setExpanded] = useState(false);
  if (!task) return <section className="report-placeholder"><p className="kicker">结构化输出</p><h3>结果将在这里呈现</h3><p>每次分析会分开呈现确认事实、可能原因、建议行动和证据限制。</p></section>;
  if (!terminal.has(task.status)) return <section className="report-placeholder"><span className="loading-line" /><p className="kicker">{statusLabel(task.status)}</p><h3>正在整理证据</h3><p>系统正依照当前数据源、契约快照和文档范围执行分析。</p></section>;
  if ((task.status === "failed" || task.status === "cancelled") && !report) return <section className="report-placeholder error-state"><p className="kicker">{statusLabel(task.status)}</p><h3>{task.error_message || "本次分析没有生成报告"}</h3><p>请检查数据源快照、文档范围或稍后重新发起分析。</p></section>;
  if (task.review?.status === "rejected") return <section className="report-placeholder"><p className="kicker">审核未通过</p><h3>报告未发布</h3><p>驳回理由：{task.review.decision_note || "审核人没有填写理由。"}</p></section>;
  if (!report) return <section className="report-placeholder"><p className="kicker">{statusLabel(task.status)}</p><h3>{task.result_summary || "分析已结束"}</h3><p>后端尚未返回可展示的结构化报告。</p></section>;
  const reasonLabel = task.render_reason ? renderReasonLabels[task.render_reason] : undefined;
  // P0.5: the backend decides answer vs report; the full report stays one click away.
  if (task.render_mode === "answer" && task.status !== "awaiting_review" && !expanded) return <section className="report answer-view"><header><div><p className="kicker">{statusLabel(task.status)}</p><h3>回答</h3></div></header>
    <p className="summary">{task.assistant_content || task.result_summary || report.executive_summary}</p>
    {reasonLabel && <small className="render-reason">展示为简答：{reasonLabel}</small>}
    <button type="button" className="quiet-button" onClick={() => setExpanded(true)}>展开完整报告</button>
  </section>;
  const groups: Array<[string, string, Array<{ statement?: string; action?: string; rationale?: string; support_level?: string; priority?: string }> | undefined]> = [
    ["已确认事实", "facts", report.confirmed_facts], ["可能原因", "hypotheses", report.hypotheses], ["建议行动", "recommendations", report.recommendations],
  ];
  return <section className="report"><header><div><p className="kicker">{task.status === "awaiting_review" ? "待审核草稿" : task.status === "partial" ? "部分完成" : "已完成"}</p><h3>经营分析结果</h3></div><span className={`status status-${task.status}`}>{statusLabel(task.status)}</span></header>
    {task.status === "awaiting_review" && <p className="review-notice">{(task.review && reviewReasonNotices[task.review.reason_code]) || defaultReviewNotice}</p>}
    {task.render_mode === "report" && reasonLabel && <small className="render-reason">展示为报告：{reasonLabel}</small>}
    <p className="summary">{report.executive_summary || task.result_summary}</p>
    {groups.map(([title, key, items]) => items?.length ? <section className="report-group" key={key}><h4>{title}</h4><ol>{items.map((item, index) => <li key={`${key}-${index}`}><strong>{item.statement || item.action}</strong>{item.rationale && <span>{item.rationale}</span>}{(item.support_level || item.priority) && <em>{item.support_level ? `支持度：${item.support_level}` : `优先级：${item.priority}`}</em>}</li>)}</ol></section> : null)}
    {report.data_evidence?.length ? <section className="report-group"><h4>数据证据</h4><div className="evidence-list">{report.data_evidence.map((evidence) => <article className="data-evidence" key={evidence.evidence_id}><strong>{evidence.purpose}</strong><small>证据编号：{evidence.evidence_id}</small>{evidence.columns.length && evidence.rows.length ? <div className="evidence-table-wrap"><table><thead><tr>{evidence.columns.map((column) => <th key={column}>{column}</th>)}</tr></thead><tbody>{evidence.rows.map((row, rowIndex) => <tr key={rowIndex}>{evidence.columns.map((column, columnIndex) => <td key={`${column}-${columnIndex}`}>{String(row[columnIndex] ?? "暂无")}</td>)}</tr>)}</tbody></table></div> : <p>本项证据未返回可展示的数据行。</p>}</article>)}</div></section> : null}
    {report.document_citations?.length ? <section className="report-group"><h4>文档引用</h4><div className="citation-list">{report.document_citations.map((citation) => <article className="citation" key={citation.chunk_id}><div><strong>文档 #{citation.document_id ?? "未知"} · 分块 #{citation.chunk_id}</strong>{citation.score !== null && <small>相关度：{citation.score.toFixed(3)}</small>}</div><p>{citation.excerpt}</p></article>)}</div></section> : null}
    {report.limitations?.length ? <section className="report-group limitation"><h4>资料限制</h4><ul>{report.limitations.map((item, index) => <li key={index}>{typeof item === "string" ? item : item.message || item.statement || "资料不足"}</li>)}</ul></section> : null}
  </section>;
}

function AssistantPage({ api, sources, documents, conversations, refreshConversations }: { api: ApiClient; sources: AssistantDataSource[]; documents: DocumentItem[]; conversations: Conversation[]; refreshConversations: () => Promise<void> }) {
  const readySources = useMemo(() => sources.filter((source) => source.status === "ready" && source.active_schema_snapshot_id !== null), [sources]);
  const [sourceId, setSourceId] = useState<number | null>(readySources[0]?.id ?? null);
  const [documentIds, setDocumentIds] = useState<number[]>(documents.filter((document) => document.status === "completed").map((document) => document.id));
  const [conversation, setConversation] = useState<Conversation | null>(null);
  const [draft, setDraft] = useState(false);
  const [messages, setMessages] = useState<ConversationMessage[]>([]);
  const [question, setQuestion] = useState("");
  const [task, setTask] = useState<Task | null>(null);
  const [error, setError] = useState("");
  const [sending, setSending] = useState(false);

  const selectedSource = sources.find((source) => source.id === sourceId) ?? null;
  useEffect(() => { if (!conversation && (!selectedSource || selectedSource.status !== "ready" || selectedSource.active_schema_snapshot_id === null)) setSourceId(readySources[0]?.id ?? null); }, [conversation, readySources, selectedSource]);
  const loadConversation = useCallback(async (item: Conversation) => { setDraft(false); setConversation(item); setTask(null); setError(""); setSourceId(item.data_source_id); try { const loadedMessages = await api.messages(item.id); setMessages(loadedMessages); const latestTaskId = [...loadedMessages].reverse().find((message) => message.analysis_task_id)?.analysis_task_id; if (latestTaskId) setTask(await api.task(item.id, latestTaskId)); } catch (reason) { setError(toChineseError(reason)); } }, [api]);
  useEffect(() => { if (!draft && !conversation && conversations[0]) void loadConversation(conversations[0]); }, [conversation, conversations, draft, loadConversation]);
  useEffect(() => { if (!task || !conversation || terminal.has(task.status)) return; const timer = window.setInterval(async () => { try { const latest = await api.task(conversation.id, task.id); setTask(latest); if (terminal.has(latest.status)) setMessages(await api.messages(conversation.id)); } catch (reason) { setError(toChineseError(reason)); window.clearInterval(timer); } }, 1800); return () => window.clearInterval(timer); }, [api, conversation, task]);

  async function send(event: FormEvent) {
    event.preventDefault(); if (!question.trim() || !sourceId) return;
    setSending(true); setError("");
    try {
      let current = conversation;
      if (!current || current.data_source_id !== sourceId) { current = await api.createConversation(sourceId, question.trim().slice(0, 36)); setDraft(false); setConversation(current); await refreshConversations(); }
      const accepted = await api.sendMessage(current.id, question.trim(), documentIds); setQuestion(""); setTask({ id: accepted.task_id, conversation_id: current.id, status: "queued", stage: "queued", attempt_count: 0, duration_ms: null, error_type: null, error_message: null, result_summary: null, assistant_message_id: accepted.assistant_message.id, assistant_content: null, report: null, report_draft: null, review: null, observability: null, created_at: null, updated_at: null }); setMessages(await api.messages(current.id));
    } catch (reason) { setError(toChineseError(reason)); }
    finally { setSending(false); }
  }

  return <div className="assistant-layout"><aside className="conversation-rail"><div className="rail-header"><span>分析会话</span><button onClick={() => { setDraft(true); setConversation(null); setMessages([]); setTask(null); }}>新建</button></div><div className="conversation-list">{conversations.map((item) => <button key={item.id} className={item.id === conversation?.id ? "conversation active" : "conversation"} onClick={() => void loadConversation(item)}>{item.title || "未命名经营分析"}<small>{formatDate(item.updated_at)}</small></button>)}</div></aside>
    <main className="assistant-main"><header className="assistant-header"><div><p className="kicker">经营助手</p><h2>{conversation?.title || "开始一项经营分析"}</h2></div><div className="task-actions">{task && !terminal.has(task.status) && <button className="quiet-button" onClick={() => conversation && void api.cancelTask(conversation.id, task.id).then(async (cancelled) => { setTask(await api.task(conversation.id, cancelled.id)); setMessages(await api.messages(conversation.id)); }).catch((reason) => setError(toChineseError(reason)))}>取消分析</button>}{task && (task.status === "failed" || task.status === "cancelled") && <button className="quiet-button" onClick={() => conversation && void api.retryTask(conversation.id, task.id).then(async (accepted) => { setTask(await api.task(conversation.id, accepted.task_id)); setMessages(await api.messages(conversation.id)); }).catch((reason) => setError(toChineseError(reason)))}>重新发起</button>}</div></header>
      {task && <section className="task-context" aria-label="当前任务状态"><div><span>状态</span><strong className={`status status-${task.status}`}>{statusLabel(task.status)}</strong></div><div><span>当前阶段</span><strong>{statusLabel(task.stage)}</strong></div><div><span>尝试次数</span><strong>{task.attempt_count}</strong></div><div><span>关联请求</span><strong>{task.observability?.request_id || "尚未分配"}</strong></div></section>}
      <div className="message-list" aria-live="polite">{messages.map((message) => <article key={message.id} className={`message ${message.role}`}><span>{message.role === "user" ? "你" : "系统"} <time dateTime={message.created_at}>{formatDate(message.created_at)}</time></span><p>{message.content || statusLabel(message.status)}</p>{message.analysis_task_id && <small>任务 #{message.analysis_task_id} · {statusLabel(message.status)}</small>}</article>)}</div>
      <ReportView key={task?.id ?? "none"} task={task} report={task?.report ?? task?.report_draft ?? null} />
      {task?.observability && <section className="task-observability"><h3>执行记录</h3><div><span>模型调用 {task.observability.model_usage.calls} 次</span><span>{task.observability.model_usage.tokens} tokens</span><span>成本 {task.observability.model_usage.cost}</span></div>{task.observability.latest_checkpoint && <p>最近检查点：{task.observability.latest_checkpoint.completed_node || "未完成节点"}{task.observability.latest_checkpoint.next_node ? `，下一节点 ${task.observability.latest_checkpoint.next_node}` : ""}</p>}</section>}
      <form className="composer" onSubmit={send}><textarea value={question} onChange={(event) => setQuestion(event.target.value)} placeholder="例如：华东区 6 月销售额较 5 月下降，哪些数据事实与文档资料能够说明情况？" aria-label="经营问题" /><div className="composer-bottom"><span>{selectedSource ? `数据源：${selectedSource.name}` : "请先选择一个可运行的数据源"}</span><span className="muted">附件上传暂未开放</span><button className="primary-button" disabled={sending || !sourceId}>{sending ? "正在提交…" : "发起分析"}</button></div></form>
      {error && <p className="inline-error" role="alert">{error}</p>}
    </main>
    <aside className="evidence-inspector"><p className="kicker">本次分析范围</p><h3>证据边界</h3><label>经营数据源<select value={sourceId ?? ""} onChange={(event) => { setSourceId(Number(event.target.value)); setConversation(null); setTask(null); }}><option value="" disabled>选择数据源</option>{sources.map((source) => <option key={source.id} value={source.id} disabled={source.status !== "ready" || source.active_schema_snapshot_id === null}>{source.name}{source.status !== "ready" || source.active_schema_snapshot_id === null ? "（暂不可运行）" : ""}</option>)}</select></label>{!readySources.length && <p className="inline-error">当前没有可运行的数据源。请由管理员发现并启用契约快照后再发起分析。</p>}<div className="scope-item"><span>运行契约快照</span><strong>{selectedSource?.active_schema_snapshot_id ? `版本 #${selectedSource.active_schema_snapshot_id}` : "尚未选择"}</strong><small>当前任务将使用此版本限制可查询的表、字段和关联。</small></div><fieldset><legend>文档检索范围</legend>{documents.length ? documents.map((document) => <label className="check-row" key={document.id}><input type="checkbox" checked={documentIds.includes(document.id)} disabled={document.status !== "completed"} onChange={() => setDocumentIds((selected) => selected.includes(document.id) ? selected.filter((id) => id !== document.id) : [...selected, document.id])} /><span>{document.name}<small>{document.status === "completed" ? "可检索" : statusLabel(document.status)}</small></span></label>) : <p className="muted">当前没有可选择的已处理文档。</p>}</fieldset></aside>
  </div>;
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

function SourcePage({ api, sources, refresh, canManage }: { api: ApiClient; sources: DataSource[]; refresh: () => Promise<void>; canManage: boolean }) {
  const [selected, setSelected] = useState<DataSource | null>(sources[0] ?? null);
  const [snapshots, setSnapshots] = useState<Snapshot[]>([]);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [showCreate, setShowCreate] = useState(false);
  const [form, setForm] = useState({ name: "", connection_id: "" });
  const [connections, setConnections] = useState<DataConnection[]>([]);
  useEffect(() => { if (showCreate) void api.dataConnections().then(setConnections).catch((reason) => setError(toChineseError(reason))); }, [showCreate, api]);
  useEffect(() => { if (selected) setSelected(sources.find((source) => source.id === selected.id) ?? sources[0] ?? null); }, [sources]);

  const loadSnapshots = useCallback(async (source: DataSource) => { setSelected(source); setError(""); try { setSnapshots(await api.snapshots(source.id)); } catch (reason) { setError(toChineseError(reason)); } }, [api]);
  useEffect(() => { if (selected) void loadSnapshots(selected); }, [selected?.id]);
  async function discover() { if (!selected) return; setBusy(true); try { await api.discover(selected.id); await refresh(); await loadSnapshots(selected); } catch (reason) { setError(toChineseError(reason)); } finally { setBusy(false); } }
  async function activate(snapshot: Snapshot) { if (!selected) return; setBusy(true); try { await api.activateSnapshot(selected.id, snapshot.id); await refresh(); await loadSnapshots(selected); } catch (reason) { setError(toChineseError(reason)); } finally { setBusy(false); } }
  async function create(event: FormEvent) { event.preventDefault(); setBusy(true); try { await api.createDataSource({ name: form.name, connection_id: Number(form.connection_id) }); setShowCreate(false); setForm({ name: "", connection_id: "" }); await refresh(); } catch (reason) { setError(toChineseError(reason)); } finally { setBusy(false); } }
  return <main className="page-content"><header className="page-header"><div><p className="kicker">公司配置</p><h2>数据源管理</h2><p>数据库连接由平台登记；此处从本公司已登记的连接中选择。</p></div>{canManage && <button className="primary-button" onClick={() => setShowCreate(true)}>添加数据源</button>}</header>
    {error && <p className="inline-error" role="alert">{error}</p>}
    <div className="source-layout"><section className="source-list"><h3>当前公司的数据源</h3>{sources.length ? sources.map((source) => <button key={source.id} className={source.id === selected?.id ? "source-row active" : "source-row"} onClick={() => void loadSnapshots(source)}><span><strong>{source.name}</strong><small>{source.connection_name ?? "未绑定平台连接"}</small></span><em className={`status status-${source.status}`}>{statusLabel(source.status)}</em></button>) : <div className="empty-state">尚未配置数据源。管理员可添加只读数据库连接。</div>}</section>
      <section className="source-detail">{selected ? <><header><div><p className="kicker">数据源 #{selected.id}</p><h3>{selected.name}</h3></div><span className={`status status-${selected.status}`}>{statusLabel(selected.status)}</span></header><dl className="connection-grid"><div><dt>数据库类型</dt><dd>{selected.dialect}</dd></div><div><dt>平台连接</dt><dd>{selected.connection_name ?? "未绑定平台连接"}</dd></div></dl>{selected.last_error && <p className="inline-error">{selected.last_error}</p>}<div className="detail-toolbar"><div><h4>契约快照</h4><p>选择一个版本作为后续分析的运行边界。</p></div>{canManage && <button className="quiet-button" disabled={busy} onClick={() => void discover()}>{busy ? "正在发现…" : "发现新快照"}</button>}</div><div className="snapshot-list">{snapshots.length ? snapshots.map((snapshot) => <article key={snapshot.id} className={snapshot.id === selected.active_schema_snapshot_id ? "snapshot current" : "snapshot"}><div><strong>版本 #{snapshot.id}</strong>{snapshot.id === selected.active_schema_snapshot_id && <span>当前运行版本</span>}<small>指纹 {snapshot.fingerprint.slice(0, 14)}… · {formatDate(snapshot.created_at)}</small></div>{canManage && <button className="text-button" disabled={busy || snapshot.id === selected.active_schema_snapshot_id} onClick={() => void activate(snapshot)}>{snapshot.id === selected.active_schema_snapshot_id ? "正在使用" : "设为当前版本"}</button>}</article>) : <div className="empty-state">还没有契约快照。{canManage ? "请先执行“发现新快照”。" : "请联系管理员发现并选择运行版本。"}</div>}</div></> : <div className="empty-state">选择一个数据源以查看其数据库配置与快照。</div>}</section></div>
    {showCreate && <div className="dialog-backdrop"><form className="dialog" onSubmit={create}><header><div><p className="kicker">管理员操作</p><h3>添加只读数据源</h3></div><button type="button" className="text-button" onClick={() => setShowCreate(false)}>关闭</button></header><label>数据源名称<input required value={form.name} onChange={(event) => setForm({ ...form, name: event.target.value })} /></label><label>平台连接<select required value={form.connection_id} onChange={(event) => setForm({ ...form, connection_id: event.target.value })}><option value="">请选择</option>{connections.filter((item) => item.status === "active").map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label>{!connections.length && <p className="muted">本公司还没有平台登记的连接，请联系平台运维登记。</p>}<button className="primary-button" disabled={busy}>{busy ? "正在保存…" : "创建数据源"}</button></form></div>}
  </main>;
}

function AccountPage({ api, user, members, applications, invitations, refreshUser, refreshMembers, refreshApplications, refreshInvitations }: { api: ApiClient; user: CurrentUser; members: CompanyMember[]; applications: MembershipApplication[]; invitations: CompanyInvitation[]; refreshUser: () => Promise<void>; refreshMembers: () => Promise<void>; refreshApplications: () => Promise<void>; refreshInvitations: () => Promise<void> }) {
  const [name, setName] = useState(user.name); const [outputMode, setOutputMode] = useState<OutputMode>(user.default_output_mode ?? "auto"); const [reviewPolicy, setReviewPolicy] = useState<ReviewPolicy>(user.company_review_policy ?? "auto"); const [oldPassword, setOldPassword] = useState(""); const [newPassword, setNewPassword] = useState(""); const [invitationMaxUses, setInvitationMaxUses] = useState("1"); const [invitationExpiresAt, setInvitationExpiresAt] = useState(""); const [latestInvitation, setLatestInvitation] = useState<CreatedCompanyInvitation | null>(null); const [resettingMember, setResettingMember] = useState<CompanyMember | null>(null); const [resetPassword, setResetPassword] = useState(""); const [error, setError] = useState(""); const [notice, setNotice] = useState(""); const [saving, setSaving] = useState(false);
  const isAdmin = user.role === "owner" || user.role === "admin";
  // P0-f: mirrors backend roles.may_manage_member; the backend still decides.
  const canManage = (member: CompanyMember) => member.user_id !== user.id && (user.role === "owner" || member.role === "analyst" || member.role === "viewer");
  const canGrant = (role: CompanyMember["role"]) => user.role === "owner" || role === "analyst" || role === "viewer";
  useEffect(() => { if (isAdmin) void Promise.all([refreshApplications(), refreshInvitations()]).catch((reason) => setError(toChineseError(reason))); }, [isAdmin, refreshApplications, refreshInvitations]);
  useEffect(() => setName(user.name), [user.name]);
  useEffect(() => setOutputMode(user.default_output_mode ?? "auto"), [user.default_output_mode]);
  useEffect(() => setReviewPolicy(user.company_review_policy ?? "auto"), [user.company_review_policy]);
  async function updateProfile(event: FormEvent) { event.preventDefault(); setSaving(true); setError(""); try { await api.updateMe(name, outputMode); await refreshUser(); setNotice("个人信息已更新。"); } catch (reason) { setError(toChineseError(reason)); } finally { setSaving(false); } }
  async function updateReviewPolicy(event: FormEvent) { event.preventDefault(); setSaving(true); setError(""); try { await api.updateCompanySettings(reviewPolicy); await refreshUser(); setNotice("审核策略已更新。"); } catch (reason) { setError(toChineseError(reason)); } finally { setSaving(false); } }
  async function updatePassword(event: FormEvent) { event.preventDefault(); setSaving(true); setError(""); try { await api.changePassword(oldPassword, newPassword); setOldPassword(""); setNewPassword(""); setNotice("密码已更新，其他已登录设备将需要重新登录。"); } catch (reason) { setError(toChineseError(reason)); } finally { setSaving(false); } }
  async function updateMember(member: CompanyMember, patch: Partial<Pick<CompanyMember, "role" | "status">>) { setSaving(true); setError(""); try { await api.updateMember(member.id, patch); await refreshMembers(); setNotice("成员权限已更新。"); } catch (reason) { setError(toChineseError(reason)); } finally { setSaving(false); } }
  async function resetMemberLogin(event: FormEvent) { event.preventDefault(); if (!resettingMember) return; setSaving(true); setError(""); try { await api.resetMemberPassword(resettingMember.id, resetPassword); setResetPassword(""); setResettingMember(null); setNotice(`已重置 ${resettingMember.user_name} 的密码，其现有登录会话已失效。请通过受控渠道告知新密码。`); } catch (reason) { setError(toChineseError(reason)); } finally { setSaving(false); } }
  async function createInvitation(event: FormEvent) { event.preventDefault(); setSaving(true); setError(""); try { const expires_at = invitationExpiresAt ? new Date(invitationExpiresAt).toISOString() : undefined; const invitation = await api.createInvitation({ max_uses: Number(invitationMaxUses), ...(expires_at ? { expires_at } : {}) }); setLatestInvitation(invitation); await refreshInvitations(); setNotice("邀请码已创建。请仅通过受控渠道分享下方代码。"); } catch (reason) { setError(toChineseError(reason)); } finally { setSaving(false); } }
  async function revokeInvitation(invitation: CompanyInvitation) { if (!window.confirm("确定撤销此邀请码吗？撤销后它不能再用于提交申请。")) return; setSaving(true); setError(""); try { await api.revokeInvitation(invitation.id); await refreshInvitations(); setNotice("邀请码已撤销。"); } catch (reason) { setError(toChineseError(reason)); } finally { setSaving(false); } }
  async function reviewApplication(application: MembershipApplication, decision: "approve" | "reject") { setSaving(true); setError(""); try { if (decision === "approve") await api.approveMembershipApplication(application.id); else await api.rejectMembershipApplication(application.id); await refreshApplications(); await refreshMembers(); setNotice(decision === "approve" ? "申请已批准，用户现在可以登录。" : "申请已拒绝。"); } catch (reason) { setError(toChineseError(reason)); } finally { setSaving(false); } }
  return <main className="page-content"><header className="page-header"><div><p className="kicker">账户与权限</p><h2>用户中心</h2><p>你的账户属于 {user.company_name}；权限由后端成员关系统一校验。</p></div><span className="role-badge">{user.role === "owner" ? "所有者" : user.role === "admin" ? "管理员" : user.role === "analyst" ? "分析员" : "查看者"}</span></header>{error && <p className="inline-error" role="alert">{error}</p>}{notice && <p className="notice" role="status">{notice}</p>}
    <div className="account-grid"><section className="account-card"><h3>个人信息</h3><form onSubmit={updateProfile}><label>显示名称<input value={name} onChange={(event) => setName(event.target.value)} required /></label><label>回答默认展示<select value={outputMode} onChange={(event) => setOutputMode(event.target.value as OutputMode)}><option value="auto">自动（简单问题简答，复杂问题出报告）</option><option value="answer">总是简答</option><option value="report">总是完整报告</option></select></label><dl><div><dt>用户名</dt><dd>{user.username}</dd></div><div><dt>公司</dt><dd>{user.company_name}</dd></div><div><dt>成员状态</dt><dd>{statusLabel(user.membership_status)}</dd></div></dl><button className="primary-button" disabled={saving}>保存个人信息</button></form></section><section className="account-card"><h3>安全设置</h3><form onSubmit={updatePassword}><label>当前密码<input type="password" value={oldPassword} onChange={(event) => setOldPassword(event.target.value)} required minLength={8} /></label><label>新密码<input type="password" value={newPassword} onChange={(event) => setNewPassword(event.target.value)} required minLength={8} /></label><button className="quiet-button" disabled={saving}>更新密码</button></form></section></div>
    {isAdmin && <section className="members-section"><header><div><p className="kicker">管理员操作</p><h3>人工审核策略</h3><p>决定分析结果何时需要管理员确认后才正式发布。</p></div></header><form className="invite-form" onSubmit={updateReviewPolicy}><label>审核策略<select value={reviewPolicy} onChange={(event) => setReviewPolicy(event.target.value as ReviewPolicy)}><option value="auto">自动（仅涉及疑似错误数据的正式报告需审核）</option><option value="strict">严格（含可能原因或正式报告都需审核）</option><option value="off">关闭（全部直接发布）</option></select></label><button className="primary-button" disabled={saving}>保存审核策略</button></form></section>}
    {isAdmin && <section className="members-section"><header><div><p className="kicker">管理员操作</p><h3>邀请码与入职申请</h3><p>邀请码只在创建后显示一次；申请人必须经审核批准后才能登录。</p></div></header><div className="account-grid invite-grid"><section><form className="invite-form" onSubmit={createInvitation}><label>最大使用次数<input type="number" min="1" max="1000" value={invitationMaxUses} onChange={(event) => setInvitationMaxUses(event.target.value)} required /></label><label>过期时间（可选）<input type="datetime-local" value={invitationExpiresAt} onChange={(event) => setInvitationExpiresAt(event.target.value)} /></label><button className="primary-button" disabled={saving}>创建邀请码</button></form>{latestInvitation && <div className="invitation-code"><strong>新邀请码</strong><code>{latestInvitation.code}</code><small>最多使用 {latestInvitation.max_uses} 次{latestInvitation.expires_at ? `，截至 ${formatDate(latestInvitation.expires_at)}` : "，未设置过期时间"}。</small></div>}<div className="invitation-list"><h4>邀请码状态</h4>{invitations.length ? invitations.map((invitation) => <article key={invitation.id}><div><strong>邀请码 #{invitation.id}</strong><small>已使用 {invitation.used_count} / {invitation.max_uses} 次 · 创建于 {formatDate(invitation.created_at)}{invitation.expires_at ? ` · 截至 ${formatDate(invitation.expires_at)}` : ""}</small></div><div><span className={`status status-${invitation.is_active ? "approved" : "disabled"}`}>{invitation.is_active ? "可用" : "已撤销"}</span>{invitation.is_active && <button className="text-button reject-button" disabled={saving} onClick={() => void revokeInvitation(invitation)}>撤销</button>}</div></article>) : <p className="muted">尚未创建邀请码。</p>}</div></section><section className="application-queue"><h4>待审核申请</h4>{applications.length ? <div className="application-list">{applications.map((application) => <article key={application.id}><div><strong>{application.user_name || `用户 #${application.user_id}`}</strong><small>{application.username ? `@${application.username}` : `用户 #${application.user_id}`} · 提交于 {formatDate(application.created_at)}</small></div><div><button className="text-button" disabled={saving} onClick={() => void reviewApplication(application, "approve")}>批准</button><button className="text-button reject-button" disabled={saving} onClick={() => void reviewApplication(application, "reject")}>拒绝</button></div></article>)}</div> : <p className="muted">当前没有待审核申请。</p>}</section></div></section>}
    {isAdmin && <section className="members-section"><header><div><p className="kicker">管理员操作</p><h3>公司成员</h3><p>可以查看成员、调整角色，或禁用及恢复访问。只有所有者能为非所有者成员重置密码，且重置会使现有登录失效。</p></div></header><div className="member-table"><div className="member-head"><span>用户</span><span>角色</span><span>状态</span><span>加入时间</span><span>操作</span></div>{members.map((member) => <div className="member-row" key={member.id}><strong>{member.user_name}{member.user_id === user.id ? "（你）" : ""}<small>{member.username ? `@${member.username}` : `用户 #${member.user_id}`}</small></strong><select aria-label={`成员 ${member.user_name} 的角色`} value={member.role} disabled={saving || !canManage(member)} onChange={(event) => void updateMember(member, { role: event.target.value as CompanyMember["role"] })}><option value="owner" disabled={!canGrant("owner")}>所有者</option><option value="admin" disabled={!canGrant("admin")}>管理员</option><option value="analyst">分析员</option><option value="viewer">查看者</option></select><span className={`status status-${member.status}`}>{statusLabel(member.status)}</span><small>{formatDate(member.created_at)}</small><div className="member-actions">{user.role === "owner" && member.role !== "owner" && member.username && <button className="text-button" disabled={saving} onClick={() => { setResettingMember(member); setResetPassword(""); }}>重置密码</button>}{canManage(member) && (member.status === "disabled" ? <button className="text-button" disabled={saving} onClick={() => void updateMember(member, { status: "approved" })}>启用</button> : <button className="text-button reject-button" disabled={saving} onClick={() => void updateMember(member, { status: "disabled" })}>禁用</button>)}</div></div>)}</div></section>}
    {resettingMember && <div className="dialog-backdrop"><form className="dialog" onSubmit={resetMemberLogin}><header><div><p className="kicker">账户恢复</p><h3>重置 {resettingMember.user_name} 的密码</h3></div><button type="button" className="text-button" onClick={() => { setResettingMember(null); setResetPassword(""); }}>关闭</button></header><p className="muted">不会读取或显示旧密码。保存后该成员的现有登录令牌全部失效。</p><label>新密码<input type="password" value={resetPassword} onChange={(event) => setResetPassword(event.target.value)} required minLength={8} maxLength={128} autoComplete="new-password" /></label><button className="primary-button" disabled={saving}>{saving ? "正在重置…" : "确认重置"}</button></form></div>}
  </main>;
}

function OperationsPage({ api }: { api: ApiClient }) {
  const [metrics, setMetrics] = useState<TaskMetrics | null>(null);
  const [reviews, setReviews] = useState<ReviewRequest[]>([]);
  const [notes, setNotes] = useState<Record<number, string>>({});
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busyId, setBusyId] = useState<number | null>(null);

  const refresh = useCallback(async () => {
    const [nextMetrics, nextReviews] = await Promise.all([api.taskMetrics(), api.reviewRequests()]);
    setMetrics(nextMetrics); setReviews(nextReviews);
  }, [api]);
  useEffect(() => { void refresh().catch((reason) => setError(toChineseError(reason))); }, [refresh]);
  async function decide(request: ReviewRequest, decision: "approve" | "reject") {
    setBusyId(request.id); setError(""); setNotice("");
    try {
      const note = notes[request.id] || "";
      if (decision === "approve") await api.approveReview(request.id, note);
      else await api.rejectReview(request.id, note);
      setNotes((current) => ({ ...current, [request.id]: "" })); await refresh();
      setNotice(decision === "approve" ? "审核已批准，系统将发布经验证的报告。" : "审核已拒绝，任务将以部分结果保留。");
    } catch (reason) { setError(toChineseError(reason)); }
    finally { setBusyId(null); }
  }
  const metricItems = metrics ? [
    ["任务总数", String(metrics.total_tasks)], ["完成率", `${Math.round(metrics.completion_rate * 100)}%`], ["部分完成", String(metrics.partial_tasks)], ["失败或取消", String(metrics.failed_tasks + metrics.cancelled_tasks)],
  ] : [];
  return <main className="page-content operations-page"><header className="page-header"><div><p className="kicker">运行治理</p><h2>运行与审核</h2><p>仅展示当前公司的任务聚合指标和待审核报告。数字不会跨公司汇总。</p></div><button className="quiet-button" onClick={() => void refresh().catch((reason) => setError(toChineseError(reason)))}>刷新数据</button></header>{error && <p className="inline-error" role="alert">{error}</p>}{notice && <p className="notice" role="status">{notice}</p>}
    <section className="metric-grid" aria-label="任务指标">{metricItems.length ? metricItems.map(([label, value]) => <article key={label}><span>{label}</span><strong>{value}</strong></article>) : <div className="skeleton-block" />}</section>
    {metrics && <section className="operations-detail"><article><h3>执行效率</h3><dl><div><dt>P50 耗时</dt><dd>{metrics.duration_p50_ms === null ? "暂无足够数据" : `${metrics.duration_p50_ms} ms`}</dd></div><div><dt>P95 耗时</dt><dd>{metrics.duration_p95_ms === null ? "暂无足够数据" : `${metrics.duration_p95_ms} ms`}</dd></div><div><dt>重试次数</dt><dd>{metrics.retry_count}</dd></div></dl></article><article><h3>证据与模型</h3><dl><div><dt>模型调用</dt><dd>{metrics.model_calls}</dd></div><div><dt>Token 用量</dt><dd>{metrics.model_tokens}</dd></div><div><dt>模型成本</dt><dd>{metrics.model_cost}</dd></div></dl></article></section>}
    <section className="review-queue"><header><div><p className="kicker">人工关口</p><h3>待审核报告</h3><p>管理员必须先核对草稿中的事实、假设、引用与限制，再决定是否发布。批准后将重新入队，拒绝后保留部分结果。</p></div></header>{reviews.length ? <div className="review-list">{reviews.map((request) => {
      const draft = request.report_draft;
      return <article key={request.id} className="review-card"><header><div><strong>任务 #{request.task_id}</strong><h4>{request.task_question}</h4><p>原因：{request.reason_code}</p><small>创建于 {formatDate(request.created_at)}</small></div><span className="status status-awaiting_review">等待人工审核</span></header>
        {draft ? <div className="review-draft"><section><h5>执行摘要</h5><p>{draft.executive_summary || "未提供摘要"}</p></section><div className="review-draft-grid"><section><h5>确认事实</h5>{draft.confirmed_facts?.length ? <ul>{draft.confirmed_facts.map((item, index) => <li key={index}>{item.statement}</li>)}</ul> : <p>无确认事实</p>}</section><section><h5>原因假设</h5>{draft.hypotheses?.length ? <ul>{draft.hypotheses.map((item, index) => <li key={index}>{item.statement}<small>支持度：{item.support_level || "未标注"}</small></li>)}</ul> : <p>无原因假设</p>}</section><section><h5>文档引用</h5>{draft.document_citations?.length ? <ul>{draft.document_citations.map((citation) => <li key={citation.chunk_id}>Chunk #{citation.chunk_id}：{citation.excerpt}</li>)}</ul> : <p>无文档引用</p>}</section><section><h5>限制</h5>{draft.limitations?.length ? <ul>{draft.limitations.map((item, index) => <li key={index}>{typeof item === "string" ? item : item.message || item.statement}</li>)}</ul> : <p>未声明限制</p>}</section></div></div> : <p className="inline-error" role="alert">草稿{request.draft_error === "invalid" ? "不符合报告契约" : "缺失"}，不能批准发布。请先检查任务日志和持久化结果。</p>}
        <label>本任务审核备注（可选）<textarea value={notes[request.id] || ""} onChange={(event) => setNotes((current) => ({ ...current, [request.id]: event.target.value }))} placeholder="记录核验依据或拒绝原因" maxLength={2000} /></label><div className="review-actions"><button className="quiet-button" disabled={busyId !== null} onClick={() => void decide(request, "reject")}>拒绝</button><button className="primary-button" disabled={busyId !== null || !draft} onClick={() => void decide(request, "approve")}>{busyId === request.id ? "正在提交…" : "批准发布"}</button></div>
      </article>;
    })}</div> : <div className="empty-state">当前没有待审核报告。包含事实、引用和限制的已发布结果会在各自会话中查看。</div>}</section>
  </main>;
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
  const [applications, setApplications] = useState<MembershipApplication[]>([]);
  const [invitations, setInvitations] = useState<CompanyInvitation[]>([]);
  const [error, setError] = useState("");
  const [forbidden, setForbidden] = useState(false);
  const [loading, setLoading] = useState(true);
  const routeHashRef = useRef(route.rawHash);
  routeHashRef.current = route.rawHash;

  const refreshUser = useCallback(async () => setUser(await api.me()), [api]);
  const refreshSources = useCallback(async () => setSources(await api.dataSources()), [api]);
  const refreshDocuments = useCallback(async () => setDocuments(await api.documents()), [api]);
  const refreshConversations = useCallback(async () => setConversations(await api.conversations()), [api]);
  const refreshMembers = useCallback(async () => setMembers(await api.members()), [api]);
  const refreshApplications = useCallback(async () => setApplications(await api.membershipApplications("pending")), [api]);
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
        const [nextSources, nextMembers, nextApplications, nextInvitations] = await Promise.all([
          api.dataSources(),
          api.members(),
          api.membershipApplications("pending"),
          api.invitations(),
        ]);
        setSources(nextSources);
        setMembers(nextMembers);
        setApplications(nextApplications);
        setInvitations(nextInvitations);
      } else {
        setSources([]);
        setMembers([]);
        setApplications([]);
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
      return (
        <>
          <ModuleBanner
            eyebrow="工作区"
            title="经营助手"
            subtitle={user!.role === "viewer" ? "当前为只读查看者身份，可浏览历史会话与报告。" : `${user!.company_name} · 数据与文档协同分析`}
          />
          <div className="v3-legacy-host">
            <div className="v3-legacy-card">
              <AssistantPage
                api={api}
                sources={assistantSources}
                documents={documents}
                conversations={conversations}
                refreshConversations={refreshConversations}
              />
            </div>
          </div>
        </>
      );
    }
    if (route.name === "documents") {
      return (
        <>
          <ModuleBanner
            eyebrow="工作区"
            title="文档知识库"
            subtitle="按文档可见角色分级检索；上传入口已按安全策略默认关闭。"
          />
          <div className="v3-legacy-host">
            <div className="v3-legacy-card">
              <DocumentPage api={api} user={user!} documents={documents} refreshDocuments={refreshDocuments} />
            </div>
          </div>
        </>
      );
    }
    if (route.name === "memory") {
      return (
        <>
          <ModuleBanner eyebrow="工作区" title="记忆与术语" subtitle="个人核心记忆块、公司记忆与术语词表（第 4 批上线完整交互）。" />
          <main className="v3-container">
            <section className="v3-state-box">
              <p className="v3-eyebrow-dark">即将升级</p>
              <h2 className="v3-section-title v3-serif">记忆与术语</h2>
              <p>记忆块与术语表界面将在第 4 批接入，现有分析与文档功能均正常可用。</p>
            </section>
          </main>
        </>
      );
    }
    if (route.name === "approvals") {
      if (!isAdmin) {
        return (
          <>
            <ModuleBanner eyebrow="工作区" title="审批中心" subtitle="写操作审批界面将在第 4 批开放；报告人工审核需管理员权限。" />
            <main className="v3-container">
              <section className="v3-state-box">
                <p className="v3-eyebrow-dark">即将升级</p>
                <h2 className="v3-section-title v3-serif">审批中心</h2>
                <p>当前账号可在此查看个人相关的写操作审批（第 4 批上线）；报告发布人工审核仅管理员可见。</p>
              </section>
            </main>
          </>
        );
      }
      return (
        <>
          <ModuleBanner eyebrow="公司治理" title="审批中心" subtitle="人工发布审核队列（第 4 批将整合写操作审批标签页）。" />
          <div className="v3-legacy-host">
            <div className="v3-legacy-card">
              <OperationsPage api={api} />
            </div>
          </div>
        </>
      );
    }
    if (route.name === "company-data") {
      if (!isAdmin) return <ForbiddenView />;
      return (
        <>
          <ModuleBanner eyebrow="公司治理" title="数据源与契约" subtitle="管理只读经营数据库连接与已启用表结构契约快照。" />
          <div className="v3-legacy-host">
            <div className="v3-legacy-card">
              <SourcePage api={api} sources={sources} refresh={refreshSources} canManage={isAdmin} />
            </div>
          </div>
        </>
      );
    }
    if (route.name === "company-members") {
      if (!isAdmin) return <ForbiddenView />;
      return (
        <>
          <ModuleBanner eyebrow="公司治理" title="成员与设置" subtitle="成员角色、邀请码、入职审批与公司审核策略。" />
          <div className="v3-legacy-host">
            <div className="v3-legacy-card">
              <AccountPage
                api={api}
                user={user!}
                members={members}
                applications={applications}
                invitations={invitations}
                refreshUser={refreshUser}
                refreshMembers={refreshMembers}
                refreshApplications={refreshApplications}
                refreshInvitations={refreshInvitations}
              />
            </div>
          </div>
        </>
      );
    }
    if (route.name === "company-observability") {
      if (!isAdmin) return <ForbiddenView />;
      return (
        <>
          <ModuleBanner
            eyebrow="运行观测"
            title="公司观测"
            subtitle="本公司任务指标汇总（第 6 批将接入按天趋势图表、跨会话任务列表与单任务追踪）。"
            variant="observability"
          />
          <div className="v3-legacy-host">
            <div className="v3-legacy-card">
              <OperationsPage api={api} />
            </div>
          </div>
        </>
      );
    }
    if (route.name === "platform") {
      if (!isPlatformAdmin) return <ForbiddenView />;
      return (
        <>
          <ModuleBanner
            eyebrow="平台运维"
            title="平台观测"
            subtitle="全局运行健康、公司聚合对比、离线评测趋势与脱敏 Langfuse 追踪（第 6 批上线）。"
            variant="observability"
          />
          <main className="v3-container">
            <section className="v3-state-box">
              <p className="v3-eyebrow-dark">即将升级</p>
              <h2 className="v3-section-title v3-serif">平台观测</h2>
              <p>后端 6 个平台观测只读接口与 Langfuse 脱敏代理已就绪，完整可视化看板将在第 6 批接入。</p>
            </section>
          </main>
        </>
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
