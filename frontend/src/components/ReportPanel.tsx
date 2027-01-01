/** Structured report & evidence panel with icon+text status badges and strict draft isolation. */

import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import type { DocumentCitation, FeedbackKind, Report, Task, TaskStatus, UnfinishedExplanation } from "../types";

/** The cited document as it was when retrieved: name, version, place, validity. */
export function citationSource({ document_id, source }: DocumentCitation): string {
  const [title, ...headings] = source?.heading_path ?? [];
  // The title usually repeats the file name.
  if (title && title !== source?.document_name?.replace(/\.[^.]+$/, "")) headings.unshift(title);
  return [
    source?.document_name ?? `文档 #${document_id ?? "未知"}`,
    source?.version_number && `第 ${source.version_number} 版`,
    source?.page_number &&
      `第 ${source.page_number}${source.page_end && source.page_end !== source.page_number ? `–${source.page_end}` : ""} 页`,
    headings.join(" > "),
    source?.ocr && "扫描识别，数字请核对原件",
    (source?.effective_from || source?.effective_to) &&
      `有效期${source.effective_from ? ` ${source.effective_from} ` : ""}至${source.effective_to ? ` ${source.effective_to}` : "今"}`,
  ]
    .filter(Boolean)
    .join(" · ");
}

export interface TaskStatusMeta {
  icon: string;
  label: string;
  tone: "neutral" | "info" | "success" | "warning" | "danger";
}

export const TASK_STATUS_META: Record<TaskStatus, TaskStatusMeta> = {
  queued: { icon: "○", label: "等待执行", tone: "neutral" },
  running: { icon: "◔", label: "正在分析", tone: "info" },
  retrying: { icon: "↻", label: "正在重试", tone: "warning" },
  awaiting_review: { icon: "◐", label: "等待人工审核", tone: "warning" },
  completed: { icon: "✓", label: "已完成", tone: "success" },
  partial: { icon: "△", label: "部分完成", tone: "warning" },
  incomplete: { icon: "◌", label: "未完成", tone: "warning" },
  needs_clarification: { icon: "?", label: "请补充信息", tone: "info" },
  waiting_user: { icon: "?", label: "请补充信息", tone: "info" },
  failed: { icon: "✕", label: "处理失败", tone: "danger" },
  cancelled: { icon: "⊘", label: "已取消", tone: "neutral" },
};

export const TERMINAL_STATUSES = new Set<TaskStatus>([
  "completed",
  "partial",
  "incomplete",
  "failed",
  "cancelled",
  "needs_clarification",
  "waiting_user",
  "awaiting_review",
]);

/** needs_clarification is waiting_user in tasks from before that status. */
export function isWaitingForUser(status?: TaskStatus): boolean {
  return status === "waiting_user" || status === "needs_clarification";
}

/** The task waits for its user to add budget or end it, not for an answer (#341). */
export function budgetWaitLabel(task: Task): string | undefined {
  if (!task.budget_wait) return undefined;
  return task.budget_wait.approval_expires_at ? "等待批准" : "等你决定";
}

export function TaskStatusBadge({
  status,
  label,
}: {
  status: TaskStatus;
  label?: string;
}) {
  const meta = TASK_STATUS_META[status] ?? {
    icon: "•",
    label: status,
    tone: "neutral" as const,
  };
  return (
    <span className={`v3-status-badge v3-tone-${meta.tone}`}>
      <span aria-hidden="true">{meta.icon}</span>
      <span>{label ?? meta.label}</span>
    </span>
  );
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
  review_policy_strict:
    "公司开启了严格审核，报告尚未作为正式结论发布。管理员可在“审批中心”处理。",
  suspected_data_formal_report:
    "报告用到了被标记为疑似错误的数据，尚未作为正式结论发布。管理员可在“审批中心”处理。",
};

const defaultReviewNotice =
  "草稿包含需要人工确认的因果假设，尚未作为正式结论发布。管理员可在“审批中心”处理。";

// Keep it outside role="alert" / "status": a screen reader reads those in one go (#325).
function UnfinishedNote({ note }: { note?: UnfinishedExplanation | null }) {
  if (!note) return null;
  const parts: Array<[string, string[]]> = [
    ["想做什么", [note.wanted]],
    ["做了什么", note.done],
    ["遇到什么", note.met],
    ["为什么停", [note.stopped]],
    ["建议", [note.advice]],
  ];
  return (
    <dl className="v3-unfinished-note" aria-label="未完成说明">
      {parts.map(([title, lines]) => (
        <div key={title}>
          <dt>{title}</dt>
          {lines.map((line) => (
            <dd key={line}>{line}</dd>
          ))}
        </div>
      ))}
    </dl>
  );
}

const MAX_FEEDBACK_COMMENT_CHARS = 500;

const FEEDBACK_ISSUE_OPTIONS: Array<{ value: Exclude<FeedbackKind, "useful">; label: string }> = [
  { value: "wrong_number", label: "数字错误" },
  { value: "wrong_citation", label: "引用错误" },
  { value: "other", label: "其他问题" },
];

const FEEDBACK_KIND_LABELS: Record<FeedbackKind, string> = {
  useful: "有用",
  wrong_number: "有错 · 数字错误",
  wrong_citation: "有错 · 引用错误",
  other: "有错 · 其他问题",
};

export interface ReportFeedbackSubmission {
  kind: FeedbackKind;
  comment: string;
}

function ReportFeedbackBar({
  submittedFeedback,
  onSubmitFeedback,
}: {
  submittedFeedback?: ReportFeedbackSubmission | null;
  onSubmitFeedback: (payload: ReportFeedbackSubmission) => Promise<void>;
}) {
  const [issueOpen, setIssueOpen] = useState(false);
  const [issueKind, setIssueKind] = useState<Exclude<FeedbackKind, "useful">>("wrong_number");
  const [comment, setComment] = useState("");
  const [busy, setBusy] = useState(false);
  const [feedbackError, setFeedbackError] = useState("");
  const wrongBtnRef = useRef<HTMLButtonElement | null>(null);
  const firstOptionRef = useRef<HTMLInputElement | null>(null);
  const returnFocusRef = useRef(false);
  const formId = useId();
  const commentId = useId();
  const countId = useId();
  const errorId = useId();

  useEffect(() => {
    if (issueOpen) {
      firstOptionRef.current?.focus();
    } else if (returnFocusRef.current) {
      returnFocusRef.current = false;
      wrongBtnRef.current?.focus();
    }
  }, [issueOpen]);

  const commentLength = [...comment].length;
  const commentTooLong = [...comment.trim()].length > MAX_FEEDBACK_COMMENT_CHARS;
  const errorText = commentTooLong
    ? `原因最多 ${MAX_FEEDBACK_COMMENT_CHARS} 字，当前 ${[...comment.trim()].length} 字。`
    : feedbackError;
  const describedBy = errorText ? `${countId} ${errorId}` : countId;

  async function submit(payload: ReportFeedbackSubmission) {
    setBusy(true);
    setFeedbackError("");
    try {
      await onSubmitFeedback(payload);
      setIssueOpen(false);
      setComment("");
    } catch (reason) {
      setFeedbackError(reason instanceof Error ? reason.message : "反馈提交失败，请稍后重试。");
    } finally {
      setBusy(false);
    }
  }

  function closeIssueForm() {
    if (busy) return;
    returnFocusRef.current = true;
    setFeedbackError("");
    setIssueOpen(false);
  }

  function handleIssueSubmit(event: FormEvent) {
    event.preventDefault();
    if (busy || commentTooLong) return;
    void submit({ kind: issueKind, comment: comment.trim() });
  }

  if (submittedFeedback) {
    return (
      <section className="v3-report-feedback" aria-label="报告反馈">
        <p className="v3-feedback-done" role="status">
          {`已记录反馈：${FEEDBACK_KIND_LABELS[submittedFeedback.kind]}${submittedFeedback.comment ? `（${submittedFeedback.comment}）` : ""}`}
        </p>
      </section>
    );
  }

  return (
    <section className="v3-report-feedback" aria-label="报告反馈" aria-busy={busy}>
      <div className="v3-report-feedback-actions">
        <span className="v3-report-feedback-prompt">这份报告对你有帮助吗？</span>
        <button
          type="button"
          className="v3-btn-secondary"
          disabled={busy}
          onClick={() => void submit({ kind: "useful", comment: "" })}
        >
          有用
        </button>
        <button
          ref={wrongBtnRef}
          type="button"
          className="v3-btn-secondary"
          aria-expanded={issueOpen}
          aria-controls={issueOpen ? formId : undefined}
          disabled={busy}
          onClick={() => {
            if (issueOpen) {
              closeIssueForm();
            } else {
              setFeedbackError("");
              setIssueOpen(true);
            }
          }}
        >
          有错
        </button>
      </div>

      {issueOpen && (
        <form
          id={formId}
          className="v3-report-feedback-form"
          onSubmit={handleIssueSubmit}
          onKeyDown={(event) => {
            if (event.key === "Escape") {
              event.preventDefault();
              closeIssueForm();
            }
          }}
        >
          <fieldset className="v3-feedback-kinds" disabled={busy}>
            <legend>错误类型</legend>
            <div className="v3-feedback-kind-list">
              {FEEDBACK_ISSUE_OPTIONS.map((opt, idx) => (
                <label key={opt.value} className="v3-feedback-kind-option">
                  <input
                    ref={idx === 0 ? firstOptionRef : undefined}
                    type="radio"
                    name={`feedback-kind-${formId}`}
                    value={opt.value}
                    checked={issueKind === opt.value}
                    onChange={() => setIssueKind(opt.value)}
                  />
                  <span>{opt.label}</span>
                </label>
              ))}
            </div>
          </fieldset>

          <label className="v3-feedback-comment-label" htmlFor={commentId}>
            补充原因（可选，最多 {MAX_FEEDBACK_COMMENT_CHARS} 字）
          </label>
          <textarea
            id={commentId}
            className="v3-chat-textarea v3-feedback-textarea"
            value={comment}
            maxLength={MAX_FEEDBACK_COMMENT_CHARS}
            disabled={busy}
            aria-invalid={Boolean(errorText)}
            aria-describedby={describedBy}
            placeholder="例如：华东区 6 月销售额与台账不符，或未引用最新制度"
            onChange={(event) => {
              setComment(event.target.value);
              if (feedbackError) setFeedbackError("");
            }}
          />
          <div className="v3-feedback-form-foot">
            <small id={countId} className="v3-feedback-count">
              {commentLength} / {MAX_FEEDBACK_COMMENT_CHARS}
            </small>
            <div className="v3-feedback-form-btns">
              <button
                type="button"
                className="v3-btn-secondary"
                disabled={busy}
                onClick={closeIssueForm}
              >
                取消
              </button>
              <button
                type="submit"
                className="v3-btn-primary"
                disabled={busy || commentTooLong}
              >
                {busy ? "提交中…" : "提交反馈"}
              </button>
            </div>
          </div>
        </form>
      )}

      {errorText && (
        <p id={errorId} className="v3-alert-error" role="alert">
          {errorText}
        </p>
      )}
    </section>
  );
}

function TraceIdFooter({ traceId }: { traceId?: string | null }) {
  const [copyStatus, setCopyStatus] = useState<"" | "copied" | "failed">("");
  const timerRef = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
      }
    };
  }, []);

  if (!traceId) {
    return null;
  }

  async function handleCopy() {
    if (!traceId) return;
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
    }
    try {
      const writeText = navigator.clipboard?.writeText;
      if (typeof writeText !== "function") {
        setCopyStatus("failed");
        return;
      }
      await writeText.call(navigator.clipboard, traceId);
      setCopyStatus("copied");
      timerRef.current = window.setTimeout(() => {
        setCopyStatus("");
      }, 2000);
    } catch {
      setCopyStatus("failed");
    }
  }

  return (
    <div className="v3-report-trace">
      <span className="v3-report-trace-label">
        追踪编号：<code className="v3-mono">{traceId}</code>
      </span>
      <button
        type="button"
        className="v3-btn-secondary v3-trace-copy-btn"
        onClick={() => void handleCopy()}
      >
        复制追踪编号
      </button>
      {copyStatus === "copied" && (
        <span className="v3-trace-copy-status" role="status">
          已复制追踪编号
        </span>
      )}
      {copyStatus === "failed" && (
        <span className="v3-trace-copy-status v3-trace-copy-status-error" role="status">
          复制失败，请手动复制
        </span>
      )}
    </div>
  );
}

export function ReportView({
  report,
  task,
  submittedFeedback,
  onSubmitFeedback,
}: {
  report: Report | null;
  task: Task | null;
  submittedFeedback?: ReportFeedbackSubmission | null;
  onSubmitFeedback?: (payload: ReportFeedbackSubmission) => Promise<void>;
}) {
  const [expanded, setExpanded] = useState(false);

  if (!task) {
    return (
      <section className="v3-report-card v3-report-empty">
        <p className="v3-eyebrow-dark">结构化输出</p>
        <h3>结果将在这里呈现</h3>
        <p>每次分析会分开呈现已确认事实、可能原因、建议行动和资料限制。</p>
      </section>
    );
  }

  const meta = TASK_STATUS_META[task.status];
  // Decision 42: a partial answer is a completed task; older ones have status partial.
  const partialAnswer =
    task.status === "completed" && task.answer_result?.kind === "partial_answer";
  const endedLabel = partialAnswer ? "部分回答" : meta.label;
  const note = task.unfinished_explanation;

  if (!TERMINAL_STATUSES.has(task.status)) {
    return (
      <section className="v3-report-card v3-report-empty" aria-busy="true">
        <div className="v3-report-head">
          <p className="v3-eyebrow-dark">{meta.label}</p>
          <TaskStatusBadge status={task.status} />
        </div>
        <h3>正在整理证据</h3>
        <p>系统正依照当前数据源、契约快照和文档范围执行分析。</p>
      </section>
    );
  }

  if (task.review?.status === "rejected") {
    return (
      <section className="v3-report-card v3-report-rejected">
        <div className="v3-report-announce" role="status">
          <div className="v3-report-head">
            <p className="v3-eyebrow-dark">审核未通过</p>
            <TaskStatusBadge status={task.status} />
          </div>
          <h3>报告未发布</h3>
          <p>驳回理由：{task.review.decision_note || "审核人没有填写理由。"}</p>
        </div>
        <UnfinishedNote note={note} />
      </section>
    );
  }

  if (isWaitingForUser(task.status)) {
    const waitLabel = budgetWaitLabel(task) ?? meta.label;
    return (
      <section className="v3-report-card v3-report-clarify" role="status">
        <div className="v3-report-head">
          <p className="v3-eyebrow-dark">{waitLabel}</p>
          <TaskStatusBadge status={task.status} label={waitLabel} />
        </div>
        <h3>{task.budget_wait ? "本次分析的预算已用完" : "需要补充信息后继续分析"}</h3>
        <p>{task.assistant_content || task.result_summary || "请根据对话区提示补充条件后继续提问。"}</p>
      </section>
    );
  }

  if ((task.status === "failed" || task.status === "cancelled") && !report) {
    return (
      <section className="v3-report-card v3-report-error">
        <div className="v3-report-announce" role="alert">
          <div className="v3-report-head">
            <p className="v3-eyebrow-dark">{meta.label}</p>
            <TaskStatusBadge status={task.status} />
          </div>
          <h3>{task.error_message || "本次分析没有生成报告"}</h3>
          {!note && (
            <p>{(task.status === "failed" && task.assistant_content !== task.error_message && task.assistant_content) || "请检查数据源快照、文档范围或稍后重新发起分析。"}</p>
          )}
        </div>
        <UnfinishedNote note={note} />
      </section>
    );
  }

  if (task.status === "awaiting_review" && !report) {
    const notice =
      (task.review && reviewReasonNotices[task.review.reason_code]) ||
      defaultReviewNotice;
    return (
      <section className="v3-report-card v3-report-review" role="status">
        <div className="v3-report-head">
          <p className="v3-eyebrow-dark">等待人工审核</p>
          <TaskStatusBadge status={task.status} />
        </div>
        <h3>报告正在等待管理员审核</h3>
        <p>{notice}</p>
      </section>
    );
  }

  if (!report) {
    return (
      <section className="v3-report-card v3-report-empty">
        <div className="v3-report-head">
          <p className="v3-eyebrow-dark">{endedLabel}</p>
          <TaskStatusBadge status={task.status} />
        </div>
        <h3>{task.result_summary || "分析已结束"}</h3>
        {note ? <UnfinishedNote note={note} /> : <p>后端尚未返回可展示的结构化报告。</p>}
      </section>
    );
  }

  const reasonLabel = task.render_reason
    ? renderReasonLabels[task.render_reason]
    : undefined;
  // task.review?.status === "rejected" already returned early above.
  const canGiveFeedback =
    Boolean(onSubmitFeedback) &&
    (task.status === "completed" || task.status === "partial");

  if (
    task.render_mode === "answer" &&
    task.status !== "awaiting_review" &&
    !expanded
  ) {
    return (
      <section className="v3-report-card">
        <header className="v3-report-head">
          <div>
            <p className="v3-eyebrow-dark">{endedLabel}</p>
            <h3>回答</h3>
          </div>
          <TaskStatusBadge status={task.status} />
        </header>
        <p className="v3-report-summary">
          {task.assistant_content || task.result_summary || report.executive_summary}
        </p>
        <UnfinishedNote note={note} />
        {reasonLabel && (
          <small className="v3-report-reason">展示为简答：{reasonLabel}</small>
        )}
        <div style={{ marginTop: 14 }}>
          <button
            type="button"
            className="v3-btn-secondary"
            onClick={() => setExpanded(true)}
          >
            展开完整报告
          </button>
        </div>
        {canGiveFeedback && onSubmitFeedback && (
          <ReportFeedbackBar
            submittedFeedback={submittedFeedback}
            onSubmitFeedback={onSubmitFeedback}
          />
        )}
        <TraceIdFooter traceId={task.trace_id} />
      </section>
    );
  }

  const groups: Array<
    [
      string,
      string,
      Array<{
        statement?: string;
        action?: string;
        rationale?: string;
        reasoning?: string | null;
        support_level?: string;
        unverified?: boolean;
        priority?: string;
        verification_metric?: string;
      }> | undefined,
    ]
  > = [
    ["已确认事实", "facts", report.confirmed_facts],
    ["可能原因", "hypotheses", report.hypotheses],
    ["建议行动", "recommendations", report.recommendations?.filter((r) => r.kind !== "direction")],
    ["待验证方向", "directions", report.recommendations?.filter((r) => r.kind === "direction")],
  ];

  // The report is kept only for its limitations: it holds no answer.
  const unanswered = task.status === "incomplete";
  const kickerText =
    task.status === "awaiting_review"
      ? "待审核草稿"
      : task.status === "partial"
        ? "部分完成"
        : partialAnswer
          ? "部分回答"
          : unanswered
            ? "未完成"
            : "已完成";
  const limitationsFirst =
    task.status === "partial" || partialAnswer || unanswered;

  return (
    <section className="v3-report-card">
      <header className="v3-report-head">
        <div>
          <p className="v3-eyebrow-dark">{kickerText}</p>
          <h3>经营分析结果</h3>
        </div>
        <TaskStatusBadge status={task.status} />
      </header>

      {task.status === "awaiting_review" && (
        <p className="v3-report-notice">
          {(task.review && reviewReasonNotices[task.review.reason_code]) ||
            defaultReviewNotice}
        </p>
      )}

      {limitationsFirst && report.limitations?.length ? (
        <div className="v3-report-limitation-banner" role="status">
          <strong>
            {partialAnswer
              ? "本次只回答了一部分，请先留意局限："
              : unanswered
                ? "本次没有得到答案，原因如下："
                : "本次分析为部分完成，请先留意局限："}
          </strong>
          <ul>
            {report.limitations.map((item, idx) => (
              <li key={idx}>
                {typeof item === "string"
                  ? item
                  : item.message || item.statement || "资料不足"}
              </li>
            ))}
          </ul>
        </div>
      ) : null}

      {task.render_mode === "report" && reasonLabel && (
        <small className="v3-report-reason">展示为报告：{reasonLabel}</small>
      )}

      <p className="v3-report-summary">
        {report.executive_summary || task.result_summary}
      </p>

      <UnfinishedNote note={note} />

      {groups.map(([title, key, items]) =>
        items?.length ? (
          <section className="v3-report-group" key={key}>
            <h4>{title}</h4>
            <ol>
              {items.map((item, idx) => (
                <li key={`${key}-${idx}`}>
                  <strong>{item.statement || item.action}</strong>
                  {(item.rationale || item.reasoning) && (
                    <span className="v3-report-rationale">{item.rationale || item.reasoning}</span>
                  )}
                  {key === "directions" && (
                    <span className="v3-report-rationale">验证方法：{item.verification_metric}</span>
                  )}
                  {key !== "directions" && (item.support_level || item.priority) && (
                    <em className="v3-report-meta-tag">
                      {item.unverified
                        ? "未核验"
                        : item.support_level
                        ? `支持度：${item.support_level}`
                        : `优先级：${item.priority}`}
                    </em>
                  )}
                </li>
              ))}
            </ol>
          </section>
        ) : null,
      )}

      {report.data_evidence?.length ? (
        <section className="v3-report-group">
          <h4>数据证据</h4>
          <div className="v3-evidence-list">
            {report.data_evidence.map((ev) => (
              <article className="v3-evidence-item" key={ev.evidence_id}>
                <div className="v3-evidence-head">
                  <strong>{ev.purpose}</strong>
                  <small className="v3-mono">证据编号：{ev.evidence_id}</small>
                </div>
                {ev.columns.length && ev.rows.length ? (
                  <div className="v3-table-wrap">
                    <table className="v3-table v3-tabular">
                      <thead>
                        <tr>
                          {ev.columns.map((col) => (
                            <th key={col}>{col}</th>
                          ))}
                        </tr>
                      </thead>
                      <tbody>
                        {ev.rows.map((row, rIdx) => (
                          <tr key={rIdx}>
                            {ev.columns.map((col, cIdx) => (
                              <td key={`${col}-${cIdx}`}>
                                {String(row[cIdx] ?? "暂无")}
                              </td>
                            ))}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : (
                  <p>本项证据未返回可展示的数据行。</p>
                )}
              </article>
            ))}
          </div>
        </section>
      ) : null}

      {report.document_findings?.length ? (
        <section className="v3-report-group">
          <h4>资料结论</h4>
          <ol>
            {report.document_findings.map((finding, idx) => (
              <li key={idx}>
                {finding.statement}（引用 {finding.citation_chunk_ids.join("、")}）
                {finding.qualifications?.length ? (
                  <div>
                    限定：
                    {finding.qualifications
                      .map((q) => `${q.statement}（引用 ${q.citation_chunk_ids.join("、")}）`)
                      .join("；")}
                  </div>
                ) : null}
              </li>
            ))}
          </ol>
        </section>
      ) : null}

      {report.document_citations?.length ? (
        <section className="v3-report-group">
          <h4>文档引用</h4>
          <div className="v3-evidence-list">
            {report.document_citations.map((cit) => (
              <article className="v3-evidence-item" key={cit.chunk_id}>
                <div className="v3-evidence-head">
                  <strong>
                    {citationSource(cit)} · 分块 #{cit.chunk_id}
                  </strong>
                  {cit.score !== null && (
                    <small className="v3-tabular">
                      相关度：{cit.score.toFixed(3)}
                    </small>
                  )}
                </div>
                <p>{cit.excerpt}</p>
              </article>
            ))}
          </div>
        </section>
      ) : null}

      {report.limitations?.length && !limitationsFirst ? (
        <section className="v3-report-group v3-report-limitation">
          <h4>资料限制</h4>
          <ul>
            {report.limitations.map((item, idx) => (
              <li key={idx}>
                {typeof item === "string"
                  ? item
                  : item.message || item.statement || "资料不足"}
              </li>
            ))}
          </ul>
        </section>
      ) : null}

      {canGiveFeedback && onSubmitFeedback && (
        <ReportFeedbackBar
          submittedFeedback={submittedFeedback}
          onSubmitFeedback={onSubmitFeedback}
        />
      )}
      <TraceIdFooter traceId={task.trace_id} />
    </section>
  );
}
