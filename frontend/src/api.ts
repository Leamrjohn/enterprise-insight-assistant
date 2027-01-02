import type { AssistantDataSource, BudgetApproval, OutputMode, ReviewPolicy, CompanyInvitation, CompanyMember, CompanyResources, Conversation, ConversationMessage, CoreMemoryBlock, CoreMemoryBlockKey, CreatedCompanyInvitation, CurrentCompany, CurrentUser, DataConnection, DataSource, DocumentChunk, DocumentItem, FeedbackKind, GlossaryKind, GlossaryStatus, GlossaryTerm, LangfuseStatus, LangfuseTraceDetail, LangfuseTraceList, MembershipApplication, MemoryAuditItem, MemoryItem, MemoryReviewDecision, ModelSpend, ObservabilityTaskList, PlatformCompanies, PlatformEvals, PlatformOverview, ReportFeedbackResponse, ReviewRequest, Snapshot, Task, TaskMetrics, TaskStatus, TaskTrace, WriteOperation, WriteOperationStatus } from "./types";

const API_BASE = import.meta.env.VITE_API_BASE_URL ?? "/api";

const messageMap: Record<string, string> = {
  "invalid or missing API key": "API Key 无效或未提供。",
  "account is inactive": "当前账户已被禁用。",
  "administrator permission required": "此操作需要管理员权限。",
  "model cap exceeds the one above it": "额度不能超过上一层的上限。",
  "model spend caps are switched off": "模型额度功能还没有启用。",
  "analysis permission required": "当前用户没有发起经营分析的权限。",
  "data source not found": "未找到数据源。",
  "schema snapshot not found": "未找到契约快照。",
  "conversation not found": "未找到会话。",
  "task not found": "未找到分析任务。",
  "account already has an application": "该账户已有待处理或历史申请，请勿重复提交。",
  "application is not pending": "该申请已被处理，请刷新列表后重试。",
  "platform already has a company": "平台已完成首个公司初始化，请使用邀请码申请加入。",
  "application cannot be resubmitted with this invitation": "无法使用该邀请码重新提交申请；请确认邀请码属于原公司且仍可使用。",
  "invitation code is invalid or unavailable": "邀请码无效、已过期或使用次数已耗尽。",
  "report is not ready for feedback": "当前报告尚未完成发布，暂不能提交反馈。",
  "report feedback is not permitted": "当前无权对该报告提交反馈。",
  "feedback could not be recorded": "反馈未能保存，请稍后重试。",
  "analysis task admission limit reached": "当前排队的分析较多，请稍后再试。",
  "analysis task capacity is unavailable": "分析服务暂时容量不足，请稍后再试。",
  "actor may not decide this write operation": "你没有权限审批这项写操作。",
  "task does not have a reusable execution scope": "这个任务不能原样重新发起，请重新提问。",
};

/** 429/503: how long the server asks to wait, said in the message. */
function withRetryAfter(message: string, response: Response): string {
  if (response.status !== 429 && response.status !== 503) return message;
  const seconds = Number(response.headers.get("Retry-After"));
  if (!Number.isFinite(seconds) || seconds <= 0) return message;
  return `${message}（约 ${Math.ceil(seconds)} 秒后可以再试）`;
}

export class ApiError extends Error { constructor(public status: number, message: string) { super(message); } }

export interface DirectUploadForm {
  method: "POST";
  url: string;
  fields: Record<string, string>;
  expires_at: string;
}

export interface AttachmentUploadSession {
  upload_session_id: string;
  upload_status: "awaiting_upload" | "finalizing" | "completed" | "rejected" | "expired" | "failed";
  upload: DirectUploadForm | null;
  artifact_version: { version_id: number; status: "received" | "scanning" | "parsing" | "ready" | "rejected" | "failed" } | null;
  error_code: string | null;
}

async function sha256Hex(file: File): Promise<string> {
  if (!globalThis.crypto?.subtle) throw new Error("当前浏览器不支持安全文件校验，请更换现代浏览器后重试。");
  const digest = await globalThis.crypto.subtle.digest("SHA-256", await file.arrayBuffer());
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

export class ApiClient {
  constructor(private readonly accessToken: string) {}

  private async request<T>(path: string, init: RequestInit = {}): Promise<T> {
    const response = await fetch(`${API_BASE}${path}`, {
      ...init,
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${this.accessToken}`, ...init.headers },
    });
    if (!response.ok) {
      const payload = await response.json().catch(() => ({}));
      const message = payload.message ?? payload.detail ?? "请求失败，请稍后重试。";
      throw new ApiError(response.status, withRetryAfter(messageMap[message] ?? message, response));
    }
    if (response.status === 204) return undefined as T;
    const text = await response.text();
    return (text ? JSON.parse(text) : undefined) as T;
  }

  me = () => this.request<CurrentUser>("/auth/me");
  updateMe = (name: string, default_output_mode?: OutputMode) => this.request<CurrentUser>("/auth/me", { method: "PATCH", body: JSON.stringify({ name, ...(default_output_mode ? { default_output_mode } : {}) }) });
  updateCompanySettings = (review_policy: ReviewPolicy) => this.request<{ review_policy: ReviewPolicy }>("/company/settings", { method: "PATCH", body: JSON.stringify({ review_policy }) });
  modelSpend = () => this.request<ModelSpend>("/company/model-spend");
  updateCompanyCaps = (caps: { company?: string | null; member?: string | null }) => this.request<ModelSpend>("/company/model-caps", { method: "PATCH", body: JSON.stringify(caps) });
  updateMemberCap = (memberId: number, cap: string | null) => this.request<ModelSpend>(`/company/members/${memberId}/model-cap`, { method: "PUT", body: JSON.stringify({ cap }) });
  changePassword = (current_password: string, new_password: string) => this.request<void>("/auth/me/password", { method: "POST", body: JSON.stringify({ current_password, new_password }) });
  logout = () => this.request<void>("/auth/logout", { method: "POST" });
  myCompany = () => this.request<CurrentCompany>("/me/company");
  companyResources = () => this.request<CompanyResources>("/company/resources");
  dataSources = () => this.request<DataSource[]>("/company/data-sources");
  dataSource = (sourceId: number, signal?: AbortSignal) => this.request<DataSource>(`/company/data-sources/${sourceId}`, signal ? { signal } : {});
  dataConnections = (signal?: AbortSignal) => this.request<DataConnection[]>("/company/data-connections", signal ? { signal } : {});
  assistantDataSources = () => this.request<AssistantDataSource[]>("/company/assistant-data-sources");
  documents = (signal?: AbortSignal) => this.request<DocumentItem[]>("/documents", signal ? { signal } : {});
  document = (documentId: number, signal?: AbortSignal) => this.request<DocumentItem>(`/documents/${documentId}`, signal ? { signal } : {});
  createDocument = (payload: { name: string; content: string; source: string; min_view_role: "any" | "admin" | "owner" }) => this.request<DocumentItem>("/documents", { method: "POST", body: JSON.stringify(payload) });
  updateDocument = (documentId: number, payload: { name: string; content: string; source: string; min_view_role: "any" | "admin" | "owner" }) => this.request<DocumentItem>(`/documents/${documentId}`, { method: "PUT", body: JSON.stringify(payload) });
  documentChunks = (documentId: number, signal?: AbortSignal) => this.request<DocumentChunk[]>(`/documents/${documentId}/chunks`, signal ? { signal } : {});
  // N-4: retire / restore propose a write an admin approves (/write-operations).
  retiredDocuments = () => this.request<DocumentItem[]>("/documents?retired=true");
  retireDocument = (documentId: number, reason: string) => this.request<{ id: number; status: string }>(`/documents/${documentId}/retire`, { method: "POST", body: JSON.stringify({ reason }) });
  restoreDocument = (documentId: number, reason: string) => this.request<{ id: number; status: string }>(`/documents/${documentId}/restore`, { method: "POST", body: JSON.stringify({ reason }) });
  deleteDocument = (documentId: number) => this.request<DocumentItem>(`/documents/${documentId}`, { method: "DELETE" });
  /** @internal 冻结：UI 不得调用（后端上传路由未挂载，仅保留契约测试）。 */
  async uploadDocument(file: File): Promise<DocumentItem> {
    const formData = new FormData();
    formData.append("file", file);
    const response = await fetch(`${API_BASE}/documents/upload`, { method: "POST", headers: { Authorization: `Bearer ${this.accessToken}` }, body: formData });
    if (!response.ok) {
      const payload = await response.json().catch(() => ({}));
      const message = payload.message ?? payload.detail ?? "文档上传失败，请稍后重试。";
      throw new ApiError(response.status, messageMap[message] ?? message);
    }
    return response.json() as Promise<DocumentItem>;
  }
  /** @internal 冻结：UI 不得调用（后端上传路由未挂载，仅保留契约测试）。 */
  initiateConversationAttachmentUpload = async (conversationId: number, file: File, idempotencyKey: string): Promise<AttachmentUploadSession> => {
    const sha256 = await sha256Hex(file);
    return this.request<AttachmentUploadSession>(`/conversations/${conversationId}/attachment-upload-sessions`, {
      method: "POST",
      headers: { "Idempotency-Key": idempotencyKey },
      body: JSON.stringify({ filename: file.name, byte_size: file.size, mime_type: file.type || null, sha256 }),
    });
  };
  async uploadAttachmentToQuarantine(upload: DirectUploadForm, file: File): Promise<void> {
    const formData = new FormData();
    for (const [name, value] of Object.entries(upload.fields)) formData.append(name, value);
    formData.append("file", file);
    const response = await fetch(upload.url, { method: upload.method, body: formData });
    if (!response.ok) throw new Error("文件未能上传到隔离存储，请重新选择文件后重试。");
  }
  completeConversationAttachmentUpload = (conversationId: number, uploadSessionId: string) => this.request<AttachmentUploadSession>(`/conversations/${conversationId}/attachment-upload-sessions/${uploadSessionId}/complete`, { method: "POST" });
  /** @internal 冻结：UI 不得调用（后端上传路由未挂载，仅保留契约测试）。 */
  async uploadConversationAttachment(conversationId: number, file: File): Promise<AttachmentUploadSession> {
    const idempotencyKey = crypto.randomUUID();
    const session = await this.initiateConversationAttachmentUpload(conversationId, file, idempotencyKey);
    if (!session.upload || session.upload_status !== "awaiting_upload") throw new Error("文件上传会话未进入可上传状态，请重新选择文件后重试。");
    await this.uploadAttachmentToQuarantine(session.upload, file);
    return this.completeConversationAttachmentUpload(conversationId, session.upload_session_id);
  }
  conversations = (signal?: AbortSignal) => this.request<Conversation[]>("/conversations", signal ? { signal } : {});
  createConversation = (data_source_id: number, title?: string) => this.request<Conversation>("/conversations", { method: "POST", body: JSON.stringify({ data_source_id, title }) });
  messages = (conversationId: number, signal?: AbortSignal) => this.request<ConversationMessage[]>(`/conversations/${conversationId}/messages`, signal ? { signal } : {});
  // N-4: document_ids undefined = "whatever I may search now" (the user never changed the selection).
  sendMessage = (
    conversationId: number,
    content: string,
    document_ids?: number[],
    analysis_depth?: "diagnostic",
    idempotencyKey: string = crypto.randomUUID(),
  ) =>
    this.request<{ task_id: number; status: "queued"; user_message: ConversationMessage; assistant_message: ConversationMessage; excluded_documents?: { id: number; name: string }[] }>(`/conversations/${conversationId}/messages`, {
      method: "POST",
      headers: { "Idempotency-Key": idempotencyKey },
      body: JSON.stringify({ content, document_ids, analysis_depth }),
    });
  task = (conversationId: number, taskId: number, signal?: AbortSignal) => this.request<Task>(`/conversations/${conversationId}/tasks/${taskId}`, signal ? { signal } : {});
  streamTaskEvents = (
    conversationId: number,
    taskId: number,
    options?: { lastEventId?: number | null; signal?: AbortSignal },
  ): Promise<Response> => {
    const headers: Record<string, string> = {
      Accept: "text/event-stream",
      Authorization: `Bearer ${this.accessToken}`,
    };
    if (options?.lastEventId != null && options.lastEventId > 0) {
      headers["Last-Event-ID"] = String(options.lastEventId);
    }
    return fetch(
      `${API_BASE}/conversations/${conversationId}/tasks/${taskId}/events`,
      {
        method: "GET",
        headers,
        signal: options?.signal,
      },
    );
  };
  cancelTask = (conversationId: number, taskId: number) => this.request<Task>(`/conversations/${conversationId}/tasks/${taskId}/cancel`, { method: "POST" });
  extendTaskBudget = (conversationId: number, taskId: number) => this.request<Task>(`/conversations/${conversationId}/tasks/${taskId}/extend-budget`, { method: "POST" });
  declineTaskBudget = (conversationId: number, taskId: number) => this.request<Task>(`/conversations/${conversationId}/tasks/${taskId}/decline-budget`, { method: "POST" });
  retryTask = (conversationId: number, taskId: number) => this.request<{ task_id: number }>(`/conversations/${conversationId}/tasks/${taskId}/retry`, { method: "POST" });
  submitTaskFeedback = (conversationId: number, taskId: number, payload: { kind: FeedbackKind; comment?: string }) =>
    this.request<ReportFeedbackResponse>(`/conversations/${conversationId}/tasks/${taskId}/feedback`, { method: "POST", body: JSON.stringify(payload) });
  budgetApprovals = () => this.request<BudgetApproval[]>("/budget-approvals");
  approveBudget = (requestId: number) => this.request<{ task_id: number; status: string }>(`/budget-approvals/${requestId}/approve`, { method: "POST" });
  rejectBudget = (requestId: number) => this.request<{ task_id: number; status: string }>(`/budget-approvals/${requestId}/reject`, { method: "POST" });
  reviewRequests = () => this.request<ReviewRequest[]>("/review-requests");
  approveReview = (requestId: number, note?: string) => this.request<{ task_id: number; status: string; review_status: string }>(`/review-requests/${requestId}/approve`, { method: "POST", body: JSON.stringify({ note: note || null }) });
  rejectReview = (requestId: number, note?: string) => this.request<{ task_id: number; status: string; review_status: string }>(`/review-requests/${requestId}/reject`, { method: "POST", body: JSON.stringify({ note: note || null }) });
  coreMemoryBlocks = () => this.request<CoreMemoryBlock[]>("/memories/core-blocks");
  coreMemoryStatus = () => this.request<{ used_for_analysis: boolean }>("/memories/core-blocks/status");
  coreMemoryBlock = (blockKey: CoreMemoryBlockKey) => this.request<CoreMemoryBlock>(`/memories/core-blocks/${encodeURIComponent(blockKey)}`);
  updateCoreMemoryBlock = (blockKey: CoreMemoryBlockKey, content: string) => this.request<CoreMemoryBlock>(`/memories/core-blocks/${encodeURIComponent(blockKey)}`, { method: "PATCH", body: JSON.stringify({ content }) });
  deleteCoreMemoryBlock = (blockKey: CoreMemoryBlockKey) => this.request<{ deleted: boolean; block_key: string }>(`/memories/core-blocks/${encodeURIComponent(blockKey)}`, { method: "DELETE" });
  memories = (params?: { status?: string; limit?: number }) => {
    const qs = new URLSearchParams();
    if (params?.status) qs.set("status", params.status);
    if (params?.limit) qs.set("limit", String(params.limit));
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return this.request<MemoryItem[]>(`/memories${suffix}`);
  };
  memoryAudit = (memoryId: number) => this.request<MemoryAuditItem[]>(`/memories/${memoryId}/audit`);
  flagMemory = (memoryId: number, reason: string) => this.request<MemoryItem>(`/memories/${memoryId}/flag`, { method: "POST", body: JSON.stringify({ reason }) });
  reviewMemory = (memoryId: number, payload: { decision: MemoryReviewDecision; reason: string; replacement_memory_id?: number | null }) => this.request<MemoryItem>(`/memories/${memoryId}/review`, { method: "POST", body: JSON.stringify(payload) });
  glossary = (status?: GlossaryStatus) => this.request<GlossaryTerm[]>(`/glossary${status ? `?status=${encodeURIComponent(status)}` : ""}`);
  createGlossaryTerm = (payload: { term: string; definition: string; kind: GlossaryKind; aliases: string[]; metric_definition_ref?: string | null }) => this.request<GlossaryTerm>("/glossary", { method: "POST", body: JSON.stringify(payload) });
  approveGlossaryTerm = (termId: number) => this.request<GlossaryTerm>(`/glossary/${termId}/approve`, { method: "POST" });
  retireGlossaryTerm = (termId: number) => this.request<GlossaryTerm>(`/glossary/${termId}/retire`, { method: "POST" });
  writeOperations = (status: WriteOperationStatus = "pending_approval") => this.request<WriteOperation[]>(`/write-operations?status=${encodeURIComponent(status)}`);
  writeOperation = (operationId: number) => this.request<WriteOperation>(`/write-operations/${operationId}`);
  approveWriteOperation = (operationId: number, note?: string) => this.request<WriteOperation>(`/write-operations/${operationId}/approve`, { method: "POST", body: JSON.stringify({ note: note || null }) });
  rejectWriteOperation = (operationId: number, note?: string) => this.request<WriteOperation>(`/write-operations/${operationId}/reject`, { method: "POST", body: JSON.stringify({ note: note || null }) });
  undoWriteOperation = (operationId: number) => this.request<WriteOperation>(`/write-operations/${operationId}/undo`, { method: "POST" });
  taskMetrics = (days?: 7 | 30, signal?: AbortSignal) => this.request<TaskMetrics>(`/observability/task-metrics${days ? `?days=${days}` : ""}`, signal ? { signal } : {});
  observabilityTasks = (params?: { status?: TaskStatus; data_source_id?: number; since?: string; until?: string; cursor?: number; limit?: number }, signal?: AbortSignal) => {
    const qs = new URLSearchParams();
    if (params?.status) qs.set("status", params.status);
    if (params?.data_source_id) qs.set("data_source_id", String(params.data_source_id));
    if (params?.since) qs.set("since", params.since);
    if (params?.until) qs.set("until", params.until);
    if (params?.cursor) qs.set("cursor", String(params.cursor));
    if (params?.limit) qs.set("limit", String(params.limit));
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return this.request<ObservabilityTaskList>(`/observability/tasks${suffix}`, signal ? { signal } : {});
  };
  observabilityTaskTrace = (taskId: number, signal?: AbortSignal) => this.request<TaskTrace>(`/observability/tasks/${taskId}/trace`, signal ? { signal } : {});
  platformOverview = (signal?: AbortSignal) => this.request<PlatformOverview>("/platform/observability/overview", signal ? { signal } : {});
  platformCompanies = (days?: 7 | 30, signal?: AbortSignal) => this.request<PlatformCompanies>(`/platform/observability/companies${days ? `?days=${days}` : ""}`, signal ? { signal } : {});
  platformEvals = (limit = 20, signal?: AbortSignal) => this.request<PlatformEvals>(`/platform/observability/evals?limit=${limit}`, signal ? { signal } : {});
  langfuseStatus = (signal?: AbortSignal) => this.request<LangfuseStatus>("/platform/observability/langfuse/status", signal ? { signal } : {});
  langfuseTraces = (params?: { page?: number; limit?: number; name?: string; fromTimestamp?: string; toTimestamp?: string }, signal?: AbortSignal) => {
    const qs = new URLSearchParams();
    if (params?.page) qs.set("page", String(params.page));
    if (params?.limit) qs.set("limit", String(params.limit));
    if (params?.name) qs.set("name", params.name);
    if (params?.fromTimestamp) qs.set("fromTimestamp", params.fromTimestamp);
    if (params?.toTimestamp) qs.set("toTimestamp", params.toTimestamp);
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return this.request<LangfuseTraceList>(`/platform/observability/langfuse/traces${suffix}`, signal ? { signal } : {});
  };
  langfuseTraceDetail = (traceId: string, signal?: AbortSignal) => this.request<LangfuseTraceDetail>(`/platform/observability/langfuse/traces/${encodeURIComponent(traceId)}`, signal ? { signal } : {});
  snapshots = (sourceId: number, signal?: AbortSignal) => this.request<Snapshot[]>(`/company/data-sources/${sourceId}/schema-snapshots`, signal ? { signal } : {});
  currentSnapshot = (sourceId: number, signal?: AbortSignal) => this.request<Snapshot>(`/company/data-sources/${sourceId}/schema-snapshots/current`, signal ? { signal } : {});
  discover = (sourceId: number, signal?: AbortSignal) => this.request<Snapshot>(`/company/data-sources/${sourceId}/discover-schema`, { method: "POST", ...(signal ? { signal } : {}) });
  // N-13: the full set of open columns per table; tables left out are closed.
  setSnapshotExposure = (sourceId: number, snapshotId: number, open_columns: Record<string, string[]>) => this.request<Snapshot>(`/company/data-sources/${sourceId}/schema-snapshots/${snapshotId}/exposure`, { method: "PUT", body: JSON.stringify({ open_columns }) });
  activateSnapshot = (sourceId: number, snapshotId: number) => this.request<Snapshot>(`/company/data-sources/${sourceId}/schema-snapshots/${snapshotId}/activate`, { method: "POST" });
  createDataSource = (payload: object) => this.request<DataSource>("/company/data-sources", { method: "POST", body: JSON.stringify(payload) });
  members = () => this.request<CompanyMember[]>("/company/members");
  updateMember = (memberId: number, payload: object) => this.request<CompanyMember>(`/company/members/${memberId}`, { method: "PATCH", body: JSON.stringify(payload) });
  resetMemberPassword = (memberId: number, new_password: string) => this.request<void>(`/company/members/${memberId}/reset-password`, { method: "POST", body: JSON.stringify({ new_password }) });
  createInvitation = (payload: { max_uses: number; expires_at?: string }) => this.request<CreatedCompanyInvitation>("/company/invitations", { method: "POST", body: JSON.stringify(payload) });
  invitations = () => this.request<CompanyInvitation[]>("/company/invitations");
  revokeInvitation = (invitationId: number) => this.request<CompanyInvitation>(`/company/invitations/${invitationId}/revoke`, { method: "POST" });
  membershipApplications = (status?: MembershipApplication["status"]) => this.request<MembershipApplication[]>(`/company/membership-applications${status ? `?status=${encodeURIComponent(status)}` : ""}`);
  approveMembershipApplication = (applicationId: number) => this.request<MembershipApplication>(`/company/membership-applications/${applicationId}/approve`, { method: "POST" });
  rejectMembershipApplication = (applicationId: number) => this.request<MembershipApplication>(`/company/membership-applications/${applicationId}/reject`, { method: "POST" });
}

export async function login(username: string, password: string): Promise<{ access_token: string; expires_in: number }> {
  const response = await fetch(`${API_BASE}/auth/login`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ username, password }),
  });
  if (!response.ok) {
    const payload = await response.json().catch(() => ({}));
    const message = payload.message ?? payload.detail ?? "登录失败，请稍后重试。";
    throw new ApiError(response.status, messageMap[message] ?? message);
  }
  return response.json() as Promise<{ access_token: string; expires_in: number }>;
}

export async function applyForMembership(payload: { name: string; username: string; password: string; invitation_code: string }): Promise<{ id: number; status: "pending"; created_at: string; reviewed_at: string | null }> {
  const response = await fetch(`${API_BASE}/auth/membership-applications`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    const responsePayload = await response.json().catch(() => ({}));
    const message = responsePayload.message ?? responsePayload.detail ?? "申请提交失败，请稍后重试。";
    throw new ApiError(response.status, messageMap[message] ?? message);
  }
  return response.json() as Promise<{ id: number; status: "pending"; created_at: string; reviewed_at: string | null }>;
}

export async function bootstrapOwner(payload: { name: string; company_name: string; username: string; password: string }): Promise<{ access_token: string; expires_in: number }> {
  const response = await fetch(`${API_BASE}/auth/bootstrap-owner`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    const responsePayload = await response.json().catch(() => ({}));
    const message = responsePayload.message ?? responsePayload.detail ?? "初始化公司失败，请稍后重试。";
    throw new ApiError(response.status, messageMap[message] ?? message);
  }
  return response.json() as Promise<{ access_token: string; expires_in: number }>;
}

export async function reapplyForMembership(payload: { username: string; password: string; invitation_code: string }): Promise<{ id: number; status: "pending"; created_at: string; reviewed_at: string | null }> {
  const response = await fetch(`${API_BASE}/auth/membership-applications/reapply`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    const responsePayload = await response.json().catch(() => ({}));
    const message = responsePayload.message ?? responsePayload.detail ?? "重新申请失败，请稍后重试。";
    throw new ApiError(response.status, messageMap[message] ?? message);
  }
  return response.json() as Promise<{ id: number; status: "pending"; created_at: string; reviewed_at: string | null }>;
}

/** One-time password setup for legacy API-key accounts; apiKey stays in caller memory only. */
export async function setupInitialPassword(
  apiKey: string,
  payload: { username: string; password: string },
): Promise<void> {
  const response = await fetch(`${API_BASE}/auth/initial-password`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-API-Key": apiKey },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    const responsePayload = await response.json().catch(() => ({}));
    const message = responsePayload.message ?? responsePayload.detail ?? "首次设置密码失败，请确认 API Key 与用户名后重试。";
    throw new ApiError(response.status, messageMap[message] ?? message);
  }
}
