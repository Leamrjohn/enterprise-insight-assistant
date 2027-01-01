export type Role = "owner" | "admin" | "analyst" | "viewer";
export type TaskStatus = "queued" | "running" | "retrying" | "awaiting_review" | "completed" | "partial" | "incomplete" | "failed" | "cancelled" | "needs_clarification" | "waiting_user";

export type OutputMode = "auto" | "answer" | "report";
export type ReviewPolicy = "off" | "auto" | "strict";

export interface CurrentUser {
  id: number;
  name: string;
  username: string | null;
  role: Role;
  is_active: boolean;
  created_at: string;
  company_id: number;
  company_name: string;
  default_output_mode?: OutputMode;
  company_review_policy?: ReviewPolicy;
  membership_status: string;
  is_platform_admin?: boolean;
}

export interface CurrentCompany {
  user_id: number;
  user_name: string;
  company_id: number;
  company_name: string;
  role: Role;
  membership_status: string;
}

export interface CompanyResources {
  company: { id: number; name: string };
  role: Role;
  data_sources: AssistantDataSource[];
}

export interface DataConnection {
  id: number;
  name: string;
  status: string;
}

export interface DataSource {
  id: number;
  name: string;
  dialect: string;
  connection_id: number | null;
  connection_name: string | null;
  status: string;
  last_error: string | null;
  active_schema_snapshot_id: number | null;
}

export interface AssistantDataSource {
  id: number;
  name: string;
  status: string;
  active_schema_snapshot_id: number | null;
}

export interface DocumentItem {
  id: number;
  company_id: number | null;
  uploaded_by_user_id: number;
  name: string;
  content: string | null;
  source: string;
  status: string;
  error_message: string | null;
  /** How a PDF was read; absent for text and for files indexed before it was kept. */
  parse_report?: { pages: number; empty_pages: number[] } | null;
  min_view_role: string;
  file_type: string | null;
  file_size: number | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface DocumentChunk {
  id: number;
  document_id: number;
  chunk_index: number;
  content: string;
  token_count: number;
  page_number: number | null;
  created_at: string;
}

export interface Snapshot {
  id: number;
  data_source_id: number;
  fingerprint: string;
  catalog: Record<string, unknown>;
  discovered_by_user_id: number;
  created_at: string;
}

export interface CompanyMember {
  id: number;
  user_id: number;
  user_name: string;
  username: string | null;
  is_active: boolean;
  role: Role;
  status: "approved" | "disabled" | "rejected";
  created_at: string;
}

export interface CreatedCompanyInvitation {
  id: number;
  code: string;
  max_uses: number;
  expires_at: string | null;
}

export interface CompanyInvitation {
  id: number;
  max_uses: number;
  used_count: number;
  is_active: boolean;
  expires_at: string | null;
  created_at: string;
}

export interface MembershipApplication {
  id: number;
  user_id: number;
  user_name: string | null;
  username: string | null;
  status: "pending" | "approved" | "rejected";
  created_at: string;
  reviewed_at: string | null;
}

export interface Conversation { id: number; title: string | null; data_source_id: number | null; created_at: string; updated_at: string; }
export interface ConversationMessage { id: number; role: "user" | "assistant"; content: string | null; status: TaskStatus; analysis_task_id: number | null; created_at: string; updated_at: string; }

export interface ReportItem { statement?: string; action?: string; rationale?: string; reasoning?: string | null; support_level?: string; unverified?: boolean; priority?: string; verification_metric?: string; kind?: "action" | "direction"; }
export interface DataEvidence {
  evidence_id: string;
  purpose: string;
  columns: string[];
  rows: unknown[][];
}
export interface DocumentCitation {
  chunk_id: number;
  document_id: number | null;
  excerpt: string;
  score: number | null;
  /** Where the passage stood when retrieved; absent in older reports. */
  source?: {
    document_name: string | null;
    version_number: number | null;
    page_number: number | null;
    /** The last page, its headings from the title down, and whether it was scanned. */
    page_end?: number;
    heading_path?: string[];
    ocr?: boolean;
    effective_from: string | null;
    effective_to: string | null;
  } | null;
}
export interface Report {
  executive_summary?: string;
  confirmed_facts?: ReportItem[];
  hypotheses?: ReportItem[];
  recommendations?: ReportItem[];
  data_evidence?: DataEvidence[];
  document_citations?: DocumentCitation[];
  document_findings?: Array<{
    statement: string;
    citation_chunk_ids: number[];
    qualifications?: Array<{ statement: string; citation_chunk_ids: number[] }>;
  }>;
  limitations?: Array<{ message?: string; statement?: string } | string>;
}
export interface TaskObservability {
  request_id: string | null;
  active_execution_id: string | null;
  latest_checkpoint: { completed_node: string | null; next_node: string | null; error_code: string | null; recovery_instruction: string | null; created_at: string } | null;
  model_usage: { calls: number; tokens: number; cost: string; budget: Record<string, unknown> | null; usage: Record<string, unknown> | null };
}
/** Why a task ended without finishing, in five parts (W4-4). */
export interface UnfinishedExplanation { wanted: string; done: string[]; met: string[]; stopped: string; advice: string; }
export interface Task { id: number; conversation_id: number | null; status: TaskStatus; stage: string; attempt_count: number; duration_ms: number | null; error_type: string | null; error_message: string | null; result_summary: string | null; assistant_message_id: number | null; assistant_content: string | null; report: Report | null; report_draft: Report | null; render_mode?: "answer" | "report" | null; render_reason?: string | null; answer_result?: { kind: string; reason_code: string } | null; unfinished_explanation?: UnfinishedExplanation | null; can_retry?: boolean; /** Set while the task waits for its user to add budget or end it (#341). */ budget_wait?: { can_extend: boolean; remaining: number; /** Until then an admin may answer the request for more. */ approval_expires_at?: string | null } | null; review: { id: number; status: "pending" | "approved" | "rejected"; reason_code: string; decision_note: string | null; reviewed_at: string | null } | null; trace_id?: string | null; observability: TaskObservability | null; created_at: string | null; updated_at: string | null; }
/** A member's request for a budget segment over their monthly cap (#341). */
export interface BudgetApproval { id: number; task_id: number; user_name: string; amount: string; requested_at: string; expires_at: string; }
export interface ReviewRequest {
  id: number;
  task_id: number;
  task_question: string;
  status: "pending" | "approved" | "rejected";
  reason_code: string;
  report_draft: Report | null;
  draft_error: "missing" | "invalid" | null;
  created_at: string;
}
export interface DailyTaskMetric {
  date: string;
  total_tasks: number;
  completed_tasks: number;
  partial_tasks: number;
  incomplete_tasks: number;
  failed_tasks: number;
  cancelled_tasks: number;
  completion_rate: number;
}

export interface FailureReasonCount {
  reason: string;
  count: number;
}

export interface TaskMetrics {
  total_tasks: number;
  terminal_tasks: number;
  completed_tasks: number;
  partial_tasks: number;
  incomplete_tasks: number;
  failed_tasks: number;
  cancelled_tasks: number;
  completion_rate: number;
  partial_rate: number;
  retry_count: number;
  duration_p50_ms: number | null;
  duration_p95_ms: number | null;
  model_calls: number;
  model_tokens: number;
  model_cost: string;
  rag_sufficient_rate: number | null;
  citation_failure_rate: number | null;
  daily?: DailyTaskMetric[];
  failure_reasons?: FailureReasonCount[];
}

export interface ObservabilityTaskItem {
  id: number;
  conversation_id: number | null;
  data_source_id: number | null;
  data_source_name: string | null;
  status: string;
  stage: string;
  error_type: string | null;
  attempt_count: number;
  duration_ms: number | null;
  model_calls: number;
  model_tokens: number;
  model_cost: string;
  created_at: string;
  started_at: string | null;
  completed_at: string | null;
}

export interface ObservabilityTaskList {
  items: ObservabilityTaskItem[];
  next_cursor: number | null;
  has_more: boolean;
}

export interface TaskTraceEvent {
  id: number;
  execution_attempt_id: number;
  sequence: number;
  event_type: string;
  node_name: string | null;
  tool_name: string | null;
  status: string | null;
  error_code: string | null;
  duration_ms: number | null;
  created_at: string;
}

export interface TaskTraceModelCall {
  id: number;
  execution_attempt_id: number | null;
  node_name: string;
  provider: string;
  model_name: string;
  prompt_version: string | null;
  billing_status: string;
  prompt_tokens: number;
  completion_tokens: number;
  cost: string | null;
  duration_ms: number;
  result_category: string;
  error_code: string | null;
  created_at: string;
}

export interface TaskTraceToolCall {
  id: number;
  execution_attempt_id: number | null;
  tool_name: string;
  tool_contract_version: string;
  status: string;
  error_code: string | null;
  error_class: string | null;
  attempt_no: number;
  duration_ms: number | null;
  created_at: string;
}

export interface TaskTrace {
  task: ObservabilityTaskItem;
  events: TaskTraceEvent[];
  model_calls: TaskTraceModelCall[];
  tool_calls: TaskTraceToolCall[];
  truncated: boolean;
}

export type LangfuseHealthStatus = "not_configured" | "unreachable" | "auth_error" | "ok";

export interface HeartbeatStatus {
  process: string;
  age_seconds: number | null;
  status: "ok" | "unavailable";
}

export interface PlatformOverview {
  heartbeats: HeartbeatStatus[];
  tasks_inflight: Record<string, number>;
  outbox_unclaimed: Record<string, number>;
  outbox_oldest_age_seconds: number;
  leases_expired: number;
  tasks_stranded: number;
  billing_records: Record<string, number>;
  reserved_billing_stale: number;
}

export interface PlatformCompanyMetric {
  company_id: number;
  company_name: string;
  total_tasks: number;
  completed_tasks: number;
  partial_tasks: number;
  incomplete_tasks: number;
  failed_tasks: number;
  cancelled_tasks: number;
  completion_rate: number;
  duration_p95_ms: number | null;
  model_cost: string;
}

export interface PlatformCompanies {
  days: number | null;
  items: PlatformCompanyMetric[];
}

export interface EvalGroupSummary {
  group_name: string;
  split: string;
  total_scores: number;
  passed_scores: number;
  pass_rate: number;
}

export interface EvalSplitSummary {
  split: string;
  total_scores: number;
  passed_scores: number;
  pass_rate: number;
}

export interface PlatformEvalRun {
  run_id: string;
  dataset_name: string;
  dataset_version: string;
  git_commit: string;
  git_dirty: boolean;
  status: string;
  total_cases: number;
  passed_cases: number;
  pass_rate: number;
  total_cost: string | null;
  started_at: string;
  finished_at: string | null;
  by_group: EvalGroupSummary[];
  by_split: EvalSplitSummary[];
}

export interface PlatformEvals {
  items: PlatformEvalRun[];
}

export interface LangfuseStatus {
  status: LangfuseHealthStatus;
  ui_url: string | null;
}

export interface LangfuseTraceSummary {
  id: string;
  name: string | null;
  timestamp: string | null;
  latency_ms: number | null;
  total_cost: number | null;
  total_tokens: number | null;
  level: string | null;
  ui_url: string | null;
}

export interface LangfuseTraceList {
  items: LangfuseTraceSummary[];
  page: number;
  limit: number;
  total_items: number | null;
  total_pages: number | null;
}

export interface LangfuseObservation {
  id: string;
  parent_observation_id: string | null;
  type: string | null;
  name: string | null;
  model: string | null;
  start_time: string | null;
  end_time: string | null;
  latency_ms: number | null;
  total_tokens: number | null;
  total_cost: number | null;
  level: string | null;
}

export interface LangfuseTraceDetail {
  id: string;
  name: string | null;
  timestamp: string | null;
  latency_ms: number | null;
  total_cost: number | null;
  total_tokens: number | null;
  level: string | null;
  ui_url: string | null;
  observations: LangfuseObservation[];
}

export type CoreMemoryBlockKey = "user_preferences" | "standing_constraints" | "domain_notes";

export interface CoreMemoryBlock {
  id: number;
  block_key: CoreMemoryBlockKey | string;
  content: string;
  version: number;
  updated_by: number | null;
  created_at: string;
  updated_at: string;
}

export interface MemoryItem {
  id: number;
  user_id: number;
  source_task_id: number;
  layer: string;
  status: string;
  content: Record<string, unknown>;
  confidence: number;
  importance: number;
  use_count: number;
  last_used_at: string | null;
  expires_at: string | null;
  superseded_by_id: number | null;
  created_at: string;
}

export interface MemoryAuditItem {
  original_memory_id: number;
  action: string;
  actor_kind: string;
  actor_user_id: number | null;
  reason: string | null;
  details: Record<string, unknown>;
  created_at: string;
}

export type MemoryReviewDecision = "restore" | "revoke" | "replace";

export type GlossaryKind = "metric" | "entity" | "rule";
export type GlossaryStatus = "draft" | "approved" | "retired";

export interface GlossaryTerm {
  id: number;
  term: string;
  aliases: string[];
  definition: string;
  kind: GlossaryKind | string;
  metric_definition_ref: string | null;
  status: GlossaryStatus | string;
  version: number;
  created_by: number | null;
  created_at: string;
  approved_by: number | null;
  approved_at: string | null;
  retired_by: number | null;
  retired_at: string | null;
}

export type WriteOperationStatus =
  | "pending_approval"
  | "rejected"
  | "applied"
  | "failed"
  | "undone";

export interface WriteOperation {
  id: number;
  task_id: number | null;
  tool_name: string;
  risk: string;
  arguments: Record<string, unknown>;
  status: WriteOperationStatus | string;
  result: Record<string, unknown> | null;
  error_code: string | null;
  decided_at: string | null;
  applied_at: string | null;
  undo_until: string | null;
  undone_at: string | null;
  created_at: string;
}

/** W4-3, USD this month; decimals arrive as strings. null cap: none of its own. */
export type CompanySpend = {
  spent: string;
  cap: string;
  highest_cap: string;
  own_cap: string | null;
  member_cap: string | null;
  members: { member_id: number; user_name: string; spent: string; cap: string | null }[];
};

export type ModelSpend = {
  enabled: boolean;
  spent: string;
  cap: string | null;
  company: CompanySpend | null;
};

export type FeedbackKind = "useful" | "wrong_number" | "wrong_citation" | "other";

export interface ReportFeedbackResponse {
  write_operation_id: number;
  feedback_id: number;
  task_id: number;
  kind: FeedbackKind;
  comment: string;
  status: string;
  trace_id?: string | null;
}
