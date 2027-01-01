/** Batch 3: v3 Assistant workspace with backoff polling, AbortController race-guard, visibility pause, and strict draft isolation. */

import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { ApiClient, ApiError } from "../api";
import { ModuleBanner } from "../components/AppShell";
import { useTaskEventStream } from "../hooks/useTaskEventStream";
import {
  ReportView,
  type ReportFeedbackSubmission,
  TASK_STATUS_META,
  TaskStatusBadge,
  budgetWaitLabel,
  isWaitingForUser,
} from "../components/ReportPanel";
import { navigate } from "../router";
import type {
  AssistantDataSource,
  Conversation,
  ConversationMessage,
  CurrentUser,
  DocumentItem,
  Task,
} from "../types";

export const POLL_BACKOFF_MS = [2000, 4000, 8000, 10000] as const;
export const REVIEW_POLL_MS = 30000;
export const MAX_POLL_ERRORS = 3;

// Same number as the API (conversations/schemas.py MAX_QUESTION_CHARS).
const MAX_QUESTION_CHARS = 1000;
const MEDIUM_QUESTION_CHARS = 400;
const NEAR_MAX_QUESTION_CHARS = 900;

const POLL_STOP_STATUSES = new Set([
  "completed",
  "partial",
  "incomplete",
  "failed",
  "cancelled",
  "needs_clarification",
  "waiting_user",
]);
/** A person has to answer first: a reviewer, or an admin asked for more budget. */
function waitsForApproval(task: Task): boolean {
  return (
    task.status === "awaiting_review" ||
    Boolean(task.budget_wait?.approval_expires_at)
  );
}

function pollingEnds(task: Task): boolean {
  return POLL_STOP_STATUSES.has(task.status) && !waitsForApproval(task);
}

const CANCELLABLE_STATUSES = new Set(["queued", "running", "retrying"]);
const RETRYABLE_STATUSES = new Set(["failed", "cancelled"]);

function isAbortError(reason: unknown): boolean {
  return reason instanceof DOMException && reason.name === "AbortError";
}

function errorMessage(reason: unknown): string {
  return reason instanceof Error ? reason.message : "操作失败，请稍后重试。";
}

function formatTime(value?: string | null): string {
  return value
    ? new Intl.DateTimeFormat("zh-CN", {
        dateStyle: "medium",
        timeStyle: "short",
      }).format(new Date(value))
    : "未记录";
}

export function AssistantWorkspacePage({
  api,
  user,
  sources,
  documents,
  conversations,
  routeConversationId,
  refreshConversations,
  refreshDocuments,
  onUnauthorized,
}: {
  api: ApiClient;
  user: CurrentUser;
  sources: AssistantDataSource[];
  documents: DocumentItem[];
  conversations: Conversation[];
  routeConversationId?: number;
  refreshConversations: () => Promise<void>;
  refreshDocuments?: () => Promise<void>;
  onUnauthorized?: () => void;
}) {
  const canAnalyze = user.role !== "viewer";
  const readySources = useMemo(
    () =>
      sources.filter(
        (s) => s.status === "ready" && s.active_schema_snapshot_id !== null,
      ),
    [sources],
  );

  const [sourceId, setSourceId] = useState<number | null>(
    readySources[0]?.id ?? null,
  );
  const [documentIds, setDocumentIds] = useState<number[]>(() =>
    documents.filter((d) => d.status === "completed").map((d) => d.id),
  );
  // N-4 (option A): until the user changes the selection, the server decides
  // the scope from what is searchable now, so a stale list cannot fail a send.
  const [documentsTouched, setDocumentsTouched] = useState(false);
  const [documentNotice, setDocumentNotice] = useState("");
  useEffect(() => {
    const searchable = documents.filter((d) => d.status === "completed").map((d) => d.id);
    // A touched selection keeps the user's choice but drops ids that left the
    // list (review #2097); a hidden id would otherwise fail every later send.
    setDocumentIds((prev) =>
      documentsTouched ? prev.filter((id) => searchable.includes(id)) : searchable,
    );
  }, [documents, documentsTouched]);
  useEffect(() => {
    void refreshDocuments?.().catch(() => undefined);
  }, [refreshDocuments]);
  const [conversation, setConversation] = useState<Conversation | null>(null);
  const [draftMode, setDraftMode] = useState(false);
  const [messages, setMessages] = useState<ConversationMessage[]>([]);
  const [task, setTask] = useState<Task | null>(null);
  const [question, setQuestion] = useState("");
  // Stays on after sending, so the answer to a clarification keeps it.
  const [deepAnalysis, setDeepAnalysis] = useState(false);
  const [loadingConv, setLoadingConv] = useState(false);
  const [sending, setSending] = useState(false);
  const [actionBusy, setActionBusy] = useState(false);
  const [retryBlockedTaskId, setRetryBlockedTaskId] = useState<number | null>(null);
  const [cancelBlockedTaskId, setCancelBlockedTaskId] = useState<number | null>(null);
  const [pollInterrupted, setPollInterrupted] = useState(false);
  const [pollRetryNonce, setPollRetryNonce] = useState(0);
  const [feedbackByTaskId, setFeedbackByTaskId] = useState<
    Record<number, ReportFeedbackSubmission>
  >({});
  const [error, setError] = useState("");

  const handlePossibleAuthError = useCallback(
    (reason: unknown): boolean => {
      if (reason instanceof ApiError && reason.status === 401) {
        onUnauthorized?.();
        return true;
      }
      return false;
    },
    [onUnauthorized],
  );

  const loadAbortRef = useRef<AbortController | null>(null);
  const activeConvIdRef = useRef<number | null>(null);
  const activeTaskIdRef = useRef<number | null>(null);
  const pendingIdempotencyRef = useRef<{ signature: string; key: string } | null>(null);

  activeConvIdRef.current = conversation?.id ?? null;
  activeTaskIdRef.current = task?.id ?? null;

  const selectedSource = sources.find((s) => s.id === sourceId) ?? null;

  useEffect(() => {
    if (
      canAnalyze &&
      !conversation &&
      (!selectedSource ||
        selectedSource.status !== "ready" ||
        selectedSource.active_schema_snapshot_id === null)
    ) {
      setSourceId(readySources[0]?.id ?? null);
    }
  }, [canAnalyze, conversation, readySources, selectedSource]);

  const loadConversation = useCallback(
    async (item: Conversation, syncHash = true) => {
      loadAbortRef.current?.abort();
      const controller = new AbortController();
      loadAbortRef.current = controller;

      activeConvIdRef.current = item.id;
      activeTaskIdRef.current = null;
      setDraftMode(false);
      setConversation(item);
      setDeepAnalysis(false);
      setMessages([]);
      setTask(null);
      setError("");
      setLoadingConv(true);
      setRetryBlockedTaskId(null);
      setCancelBlockedTaskId(null);
      setPollInterrupted(false);
      if (item.data_source_id !== null) setSourceId(item.data_source_id);
      if (syncHash) navigate(`#/chat/${item.id}`);

      try {
        const loadedMessages = await api.messages(item.id, controller.signal);
        if (controller.signal.aborted || activeConvIdRef.current !== item.id) return;
        setMessages(loadedMessages);

        const latestTaskId = [...loadedMessages]
          .reverse()
          .find((m) => m.analysis_task_id)?.analysis_task_id;
        if (latestTaskId) {
          const latestTask = await api.task(item.id, latestTaskId, controller.signal);
          if (controller.signal.aborted || activeConvIdRef.current !== item.id) return;
          if (
            latestTask.conversation_id !== null &&
            latestTask.conversation_id !== item.id
          ) {
            return;
          }
          setTask(latestTask);
        }
      } catch (reason) {
        if (isAbortError(reason) || activeConvIdRef.current !== item.id) return;
        if (handlePossibleAuthError(reason)) return;
        setError(errorMessage(reason));
      } finally {
        if (activeConvIdRef.current === item.id) setLoadingConv(false);
      }
    },
    [api, handlePossibleAuthError],
  );

  // Clean up in-flight load on unmount.
  useEffect(() => () => loadAbortRef.current?.abort(), []);

  // Sync with route `#/chat/:id` or auto-open first conversation.
  useEffect(() => {
    if (routeConversationId) {
      if (conversation?.id === routeConversationId) return;
      const found = conversations.find((c) => c.id === routeConversationId);
      if (found) {
        void loadConversation(found, false);
      }
      return;
    }
    if (!draftMode && !conversation && conversations[0]) {
      void loadConversation(conversations[0], false);
    }
  }, [routeConversationId, conversations, conversation, draftMode, loadConversation]);

  // Backoff polling (2s->4s->8s->10s; 30s while a person has to approve), retry up to 3 consecutive errors, visibility pause, 401 redirect.
  // D3-1: the SSE stream only adds progress text. Polling stays on, so status never depends on the stream.
  const pollingConvId = conversation?.id ?? null;
  const pollingTaskId = task?.id ?? null;
  const pollingStatus = task?.status ?? null;
  const pollingStopped = !task || pollingEnds(task);
  const pollingSlowly = task !== null && waitsForApproval(task);
  const sseEnabled = Boolean(
    pollingConvId && pollingTaskId && !pollingStopped && !pollingSlowly,
  );

  const refreshTaskAfterStreamDone = useCallback(async () => {
    if (!pollingConvId || !pollingTaskId) return;
    try {
      const latest = await api.task(pollingConvId, pollingTaskId);
      if (
        activeConvIdRef.current !== pollingConvId ||
        activeTaskIdRef.current !== pollingTaskId
      ) {
        return;
      }
      if (
        latest.conversation_id !== null &&
        latest.conversation_id !== pollingConvId
      ) {
        return;
      }
      setTask(latest);
      const freshMessages = await api.messages(pollingConvId);
      if (activeConvIdRef.current === pollingConvId) {
        setMessages(freshMessages);
      }
    } catch (reason) {
      if (isAbortError(reason)) return;
      if (handlePossibleAuthError(reason)) return;
      setError(errorMessage(reason));
    }
  }, [api, pollingConvId, pollingTaskId, handlePossibleAuthError]);

  const sseStream = useTaskEventStream({
    api,
    conversationId: pollingConvId,
    taskId: pollingTaskId,
    enabled: sseEnabled,
    onDone: () => {
      void refreshTaskAfterStreamDone();
    },
    onUnauthorized,
  });

  const shouldPoll = Boolean(
    pollingConvId && pollingTaskId && !pollingStopped && pollingStatus,
  );

  useEffect(() => {
    if (!shouldPoll || !pollingConvId || !pollingTaskId) return;

    let cancelled = false;
    let attemptIndex = 0;
    let consecutiveErrors = 0;
    let slowly = pollingSlowly;
    let timerId: number | null = null;
    let pollController: AbortController | null = null;

    const clearTimer = () => {
      if (timerId !== null) {
        window.clearTimeout(timerId);
        timerId = null;
      }
    };

    const scheduleNext = () => {
      if (cancelled) return;
      if (document.visibilityState === "hidden") return;
      const delay =
        slowly
          ? REVIEW_POLL_MS
          : POLL_BACKOFF_MS[Math.min(attemptIndex, POLL_BACKOFF_MS.length - 1)];
      clearTimer();
      timerId = window.setTimeout(() => {
        void runPoll();
      }, delay);
    };

    const runPoll = async () => {
      if (cancelled || document.visibilityState === "hidden") return;
      pollController?.abort();
      const controller = new AbortController();
      pollController = controller;
      try {
        const latest = await api.task(
          pollingConvId,
          pollingTaskId,
          controller.signal,
        );
        if (
          cancelled ||
          controller.signal.aborted ||
          activeConvIdRef.current !== pollingConvId ||
          activeTaskIdRef.current !== pollingTaskId
        ) {
          return;
        }
        if (
          latest.conversation_id !== null &&
          latest.conversation_id !== pollingConvId
        ) {
          return;
        }
        consecutiveErrors = 0;
        setPollInterrupted(false);
        setError("");
        slowly = waitsForApproval(latest);
        setTask(latest);
        if (pollingEnds(latest)) {
          const freshMessages = await api.messages(
            pollingConvId,
            controller.signal,
          );
          if (
            cancelled ||
            controller.signal.aborted ||
            activeConvIdRef.current !== pollingConvId
          ) {
            return;
          }
          setMessages(freshMessages);
          return;
        }
        if (!slowly) {
          attemptIndex += 1;
        }
        scheduleNext();
      } catch (reason) {
        if (cancelled || isAbortError(reason)) return;
        if (handlePossibleAuthError(reason)) return;
        consecutiveErrors += 1;
        if (consecutiveErrors >= MAX_POLL_ERRORS) {
          setPollInterrupted(true);
          return;
        }
        attemptIndex += 1;
        scheduleNext();
      }
    };

    const handleVisibility = () => {
      if (document.visibilityState === "hidden") {
        clearTimer();
        pollController?.abort();
      } else {
        clearTimer();
        void runPoll();
      }
    };

    document.addEventListener("visibilitychange", handleVisibility);
    scheduleNext();

    return () => {
      cancelled = true;
      clearTimer();
      pollController?.abort();
      document.removeEventListener("visibilitychange", handleVisibility);
    };
  }, [
    api,
    shouldPoll,
    pollingConvId,
    pollingTaskId,
    pollingSlowly,
    pollRetryNonce,
    handlePossibleAuthError,
  ]);

  // Counted like the API does: by character, so an emoji is one.
  const questionLength = [...question.trim()].length;
  const questionMedium =
    questionLength >= MEDIUM_QUESTION_CHARS && questionLength <= MAX_QUESTION_CHARS;
  const questionNearMax =
    questionLength >= NEAR_MAX_QUESTION_CHARS && questionLength <= MAX_QUESTION_CHARS;
  const questionTooLong = questionLength > MAX_QUESTION_CHARS;

  async function handleSend(event: FormEvent) {
    event.preventDefault();
    const trimmedQuestion = question.trim();
    if (!canAnalyze || !trimmedQuestion || !sourceId || questionTooLong) return;
    setSending(true);
    setError("");
    setDocumentNotice("");
    try {
      let current = conversation;
      if (!current || current.data_source_id !== sourceId) {
        current = await api.createConversation(
          sourceId,
          trimmedQuestion.slice(0, 36),
        );
        activeConvIdRef.current = current.id;
        setDraftMode(false);
        setConversation(current);
        navigate(`#/chat/${current.id}`);
        await refreshConversations();
      }
      const docScopeKey = documentsTouched
        ? [...new Set(documentIds)].sort((a, b) => a - b).join(",")
        : "auto";
      const signature = JSON.stringify([
        current.id,
        trimmedQuestion,
        docScopeKey,
        deepAnalysis ? "diagnostic" : "point",
      ]);
      const idempotencyKey =
        pendingIdempotencyRef.current?.signature === signature
          ? pendingIdempotencyRef.current.key
          : crypto.randomUUID();
      pendingIdempotencyRef.current = { signature, key: idempotencyKey };
      const accepted = await api.sendMessage(
        current.id,
        trimmedQuestion,
        documentsTouched ? documentIds : undefined,
        deepAnalysis ? "diagnostic" : undefined,
        idempotencyKey,
      );
      pendingIdempotencyRef.current = null;
      if (activeConvIdRef.current !== current.id) {
        // The user moved to another conversation while this one was sending:
        // its task and the cleared question belong to the one they left.
        void refreshConversations().catch(() => undefined);
        return;
      }
      const excluded = accepted.excluded_documents ?? [];
      if (excluded.length) {
        setDocumentNotice(`以下资料已停用，本次未使用：${excluded.map((d) => d.name).join("、")}`);
        setDocumentIds((prev) => prev.filter((id) => !excluded.some((d) => d.id === id)));
        void refreshDocuments?.().catch(() => undefined);
      }
      setQuestion("");
      setRetryBlockedTaskId(null);
      setCancelBlockedTaskId(null);
      setTask({
        id: accepted.task_id,
        conversation_id: current.id,
        status: "queued",
        stage: "queued",
        attempt_count: 0,
        duration_ms: null,
        error_type: null,
        error_message: null,
        result_summary: null,
        assistant_message_id: accepted.assistant_message.id,
        assistant_content: null,
        report: null,
        report_draft: null,
        review: null,
        observability: null,
        created_at: null,
        updated_at: null,
      });
      const freshMessages = await api.messages(current.id);
      if (activeConvIdRef.current === current.id) setMessages(freshMessages);
    } catch (reason) {
      if (reason instanceof ApiError && (reason.status === 409 || reason.status === 422)) {
        pendingIdempotencyRef.current = null;
      }
      if (handlePossibleAuthError(reason)) return;
      setError(errorMessage(reason));
      // N-4: a send refused over the document scope may come from a stale list.
      void refreshDocuments?.().catch(() => undefined);
    } finally {
      setSending(false);
    }
  }

  async function handleCancel() {
    if (!canAnalyze || !conversation || !task) return;
    setActionBusy(true);
    setError("");
    try {
      const cancelled = await api.cancelTask(conversation.id, task.id);
      const updated = await api.task(conversation.id, cancelled.id);
      if (activeConvIdRef.current !== conversation.id) return;
      setTask(updated);
      setMessages(await api.messages(conversation.id));
    } catch (reason) {
      if (handlePossibleAuthError(reason)) return;
      if (reason instanceof ApiError && reason.status === 409) {
        setCancelBlockedTaskId(task.id);
      }
      setError(errorMessage(reason));
    } finally {
      setActionBusy(false);
    }
  }

  async function handleRetry() {
    if (!canAnalyze || !conversation || !task) return;
    setActionBusy(true);
    setError("");
    try {
      const accepted = await api.retryTask(conversation.id, task.id);
      const nextTask = await api.task(conversation.id, accepted.task_id);
      if (activeConvIdRef.current !== conversation.id) return;
      setRetryBlockedTaskId(null);
      setPollInterrupted(false);
      setTask(nextTask);
      setMessages(await api.messages(conversation.id));
    } catch (reason) {
      if (handlePossibleAuthError(reason)) return;
      if (reason instanceof ApiError && reason.status === 409) {
        setRetryBlockedTaskId(task.id);
      }
      setError(errorMessage(reason));
    } finally {
      setActionBusy(false);
    }
  }

  async function handleBudgetChoice(
    choose: ApiClient["extendTaskBudget"],
  ) {
    if (!canAnalyze || !conversation || !task) return;
    setActionBusy(true);
    setError("");
    try {
      const queued = await choose(conversation.id, task.id);
      if (activeConvIdRef.current !== conversation.id) return;
      setPollInterrupted(false);
      setTask(queued);
      setMessages(await api.messages(conversation.id));
    } catch (reason) {
      if (handlePossibleAuthError(reason)) return;
      setError(errorMessage(reason));
      // Another tab may have chosen already: show what the task does now.
      const latest = await api.task(conversation.id, task.id).catch(() => null);
      if (latest && activeTaskIdRef.current === latest.id) setTask(latest);
    } finally {
      setActionBusy(false);
    }
  }

  function startNewConversation() {
    loadAbortRef.current?.abort();
    activeConvIdRef.current = null;
    activeTaskIdRef.current = null;
    setDraftMode(true);
    setConversation(null);
    setDeepAnalysis(false);
    setMessages([]);
    setTask(null);
    setError("");
    navigate("#/chat");
  }

  async function handleReportFeedback(payload: ReportFeedbackSubmission) {
    if (!conversation || !task) return;
    const targetTaskId = task.id;
    try {
      const saved = await api.submitTaskFeedback(
        conversation.id,
        targetTaskId,
        payload,
      );
      setFeedbackByTaskId((prev) => ({
        ...prev,
        [targetTaskId]: { kind: saved.kind, comment: saved.comment },
      }));
    } catch (reason) {
      if (handlePossibleAuthError(reason)) return;
      throw reason;
    }
  }

  const showCancel =
    canAnalyze && Boolean(task && CANCELLABLE_STATUSES.has(task.status));
  const showRetry =
    canAnalyze &&
    Boolean(
      task &&
        (typeof task.can_retry === "boolean"
          ? task.can_retry
          : RETRYABLE_STATUSES.has(task.status)),
    );
  const budgetWait = task?.budget_wait;
  const needsClarification = isWaitingForUser(task?.status) && !budgetWait;
  const clarificationPrompt =
    task?.assistant_content ||
    [...messages].reverse().find((m) => m.role === "assistant" && m.content)
      ?.content ||
    "请补充更具体的时间范围、指标口径或对象条件。";

  return (
    <main>
      <ModuleBanner
        eyebrow="工作区"
        title="经营助手"
        subtitle={
          canAnalyze
            ? `${user.company_name} · 只读经营数据库与授权文档协同分析`
            : `${user.company_name} · 只读查看者模式，可查阅历史会话与已发布报告`
        }
      />

      <div className="v3-chat-shell">
        <aside className="v3-chat-rail" aria-label="会话列表">
          <div className="v3-chat-rail-head">
            <h2>分析会话</h2>
            {canAnalyze && (
              <button
                type="button"
                className="v3-btn-secondary"
                style={{ padding: "6px 14px", fontSize: 13 }}
                onClick={startNewConversation}
              >
                新建
              </button>
            )}
          </div>
          {conversations.length ? (
            <div className="v3-chat-conv-list">
              {conversations.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  className={`v3-chat-conv-btn${item.id === conversation?.id ? " v3-active" : ""}`}
                  onClick={() => void loadConversation(item)}
                >
                  <strong>{item.title || "未命名经营分析"}</strong>
                  <small>{formatTime(item.updated_at)}</small>
                </button>
              ))}
            </div>
          ) : (
            <p style={{ fontSize: 13, color: "var(--v3-muted)", margin: 0 }}>
              {canAnalyze
                ? "尚无历史会话。在右侧选定数据源后即可发起首条经营分析。"
                : "当前公司尚无历史分析会话。"}
            </p>
          )}
        </aside>

        <section className="v3-chat-main" aria-label="对话与结果">
          <header className="v3-chat-main-head">
            <div>
              <p className="v3-eyebrow-dark" style={{ marginBottom: 4 }}>
                当前会话
              </p>
              <h2>{conversation?.title || "开始一项经营分析"}</h2>
            </div>
            <div className="v3-chat-actions">
              {showCancel && (
                <button
                  type="button"
                  className="v3-btn-secondary"
                  disabled={actionBusy || cancelBlockedTaskId === task?.id}
                  onClick={() => void handleCancel()}
                >
                  {actionBusy ? "处理中…" : "取消分析"}
                </button>
              )}
              {showRetry && (
                <button
                  type="button"
                  className="v3-btn-secondary"
                  disabled={actionBusy || retryBlockedTaskId === task?.id}
                  onClick={() => void handleRetry()}
                >
                  {actionBusy ? "处理中…" : "重新发起"}
                </button>
              )}
            </div>
          </header>

          {error && (
            <p className="v3-alert-error" role="alert">
              {error}
            </p>
          )}
          {documentNotice && (
            <p className="notice" role="status">
              {documentNotice}
            </p>
          )}

          {pollInterrupted && (
            <div className="v3-alert-error" role="alert" style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 12 }}>
              <span>连接中断，未能刷新任务状态。</span>
              <button
                type="button"
                className="v3-btn-secondary"
                style={{ padding: "6px 14px", fontSize: 13 }}
                onClick={() => {
                  setPollInterrupted(false);
                  setPollRetryNonce((n) => n + 1);
                }}
              >
                点击重试
              </button>
            </div>
          )}

          {loadingConv && (
            <p style={{ margin: 0, fontSize: 14, color: "var(--v3-muted)" }} aria-busy="true">
              正在加载会话记录…
            </p>
          )}

          {task && (
            <section className="v3-chat-meta-strip" aria-label="当前任务状态">
              <div>
                <span>状态</span>
                <TaskStatusBadge
                  status={task.status}
                  label={budgetWaitLabel(task)}
                />
              </div>
              <div>
                <span>当前阶段</span>
                <strong>
                  {budgetWaitLabel(task) ??
                    TASK_STATUS_META[task.stage as keyof typeof TASK_STATUS_META]
                      ?.label ??
                    task.stage}
                </strong>
              </div>
              <div>
                <span>尝试次数</span>
                <strong className="v3-tabular">{task.attempt_count}</strong>
              </div>
              <div>
                <span>模型用量</span>
                <strong className="v3-tabular">
                  {task.observability
                    ? `${task.observability.model_usage.calls} 次 · ${task.observability.model_usage.cost}`
                    : "尚未统计"}
                </strong>
              </div>
            </section>
          )}

          {task && !pollingStopped && sseStream.steps.length > 0 && (
            <section
              className="v3-scope-box"
              aria-label="实时分析进度"
              aria-live="polite"
            >
              <span>实时分析进度</span>
              <ol style={{ margin: "6px 0 0", paddingLeft: 20, fontSize: 13 }}>
                {sseStream.steps.map((step) => (
                  <li key={step.event_id}>{step.message}</li>
                ))}
              </ol>
            </section>
          )}

          <div className="v3-chat-messages" aria-live="polite">
            {messages.length ? (
              messages.map((msg) => (
                <article
                  key={msg.id}
                  className={`v3-chat-msg${msg.role === "user" ? " v3-msg-user" : ""}`}
                >
                  <div className="v3-chat-msg-head">
                    <strong>{msg.role === "user" ? "你" : "系统"}</strong>
                    <time dateTime={msg.created_at}>
                      {formatTime(msg.created_at)}
                    </time>
                  </div>
                  <p>
                    {msg.content ||
                      TASK_STATUS_META[msg.status]?.label ||
                      msg.status}
                  </p>
                  {msg.analysis_task_id && (
                    <small style={{ display: "block", marginTop: 6, color: "var(--v3-muted)" }}>
                      任务 #{msg.analysis_task_id} ·{" "}
                      {TASK_STATUS_META[msg.status]?.label ?? msg.status}
                    </small>
                  )}
                </article>
              ))
            ) : !loadingConv ? (
              <p style={{ margin: 0, fontSize: 14, color: "var(--v3-muted)" }}>
                {canAnalyze
                  ? "输入你的经营问题，系统将结合已选数据源与授权文档给出带证据的结论。"
                  : "请选择左侧会话查看历史问答与已发布报告。"}
              </p>
            ) : null}
          </div>

          {needsClarification && (
            <div className="v3-chat-clarify-box" role="status">
              <strong>系统需要你补充以下信息：</strong>
              <p>{clarificationPrompt}</p>
            </div>
          )}

          {budgetWait && (
            <div className="v3-chat-clarify-box" role="status">
              <strong>本次分析的预算已用完，已查到的内容都保存了。</strong>
              <p>
                {budgetWait.approval_expires_at
                  ? `再用一份预算会超过你本月的额度，已向公司管理员申请，${formatTime(budgetWait.approval_expires_at)} 前有效。获批后自动接着分析；没有获批，或到期没人处理，这次分析就按未完成结束，不再给出已有结果。想要已有结果，请现在选“先看已有结果”，申请会一起撤回。`
                  : budgetWait.can_extend
                  ? `可以再用一份预算继续尝试（还剩 ${budgetWait.remaining} 次机会），也可以先看已有结果。看了已有结果，这次分析就结束了。`
                  : "现在不能再追加预算，可以先看已有结果。"}
              </p>
              {canAnalyze && (
                <div style={{ display: "flex", gap: 10, marginTop: 10, flexWrap: "wrap" }}>
                  {budgetWait.can_extend && (
                    <button
                      type="button"
                      className="v3-btn-primary"
                      disabled={actionBusy}
                      onClick={() => void handleBudgetChoice(api.extendTaskBudget)}
                    >
                      继续尝试
                    </button>
                  )}
                  <button
                    type="button"
                    className="v3-btn-secondary"
                    disabled={actionBusy}
                    onClick={() => void handleBudgetChoice(api.declineTaskBudget)}
                  >
                    先看已有结果
                  </button>
                </div>
              )}
            </div>
          )}

          {/* Security invariant: NEVER pass task.report_draft in the chat page. */}
          <ReportView
            key={task?.id ?? "none"}
            task={task}
            report={task?.report ?? null}
            submittedFeedback={task ? (feedbackByTaskId[task.id] ?? null) : null}
            onSubmitFeedback={conversation && task ? handleReportFeedback : undefined}
          />

          {canAnalyze ? (
            <form className="v3-chat-composer" onSubmit={handleSend}>
              <textarea
                className="v3-chat-textarea"
                aria-label="经营问题"
                aria-invalid={questionTooLong || undefined}
                value={question}
                onChange={(e) => setQuestion(e.target.value)}
                placeholder={
                  needsClarification
                    ? "补充回答上面的问题…"
                    : "例如：华东区 6 月销售额较 5 月下降，哪些数据事实与文档资料能够说明情况？"
                }
                disabled={sending}
              />
              {questionMedium && (
                <p className="v3-alert-warning" role="status">
                  {questionNearMax
                    ? `问题较长且接近上限（当前 ${questionLength}/${MAX_QUESTION_CHARS} 字，还可输入 ${MAX_QUESTION_CHARS - questionLength} 字），建议拆成多个问题以获得更准确的分析。`
                    : `问题较长（当前 ${questionLength}/${MAX_QUESTION_CHARS} 字），建议拆成多个问题以获得更准确的分析。`}
                </p>
              )}
              {questionTooLong && (
                <p className="v3-alert-error" role="alert">
                  {`一次最多 ${MAX_QUESTION_CHARS} 字，现在 ${questionLength} 字（已超出 ${questionLength - MAX_QUESTION_CHARS} 字）。请精简，或分几次问。`}
                </p>
              )}
              <div className="v3-chat-composer-foot">
                <span>
                  {selectedSource
                    ? `数据源：${selectedSource.name}`
                    : "请先在右侧选择可运行的数据源"}
                </span>
                <label>
                  <input
                    type="checkbox"
                    checked={deepAnalysis}
                    onChange={(e) => setDeepAnalysis(e.target.checked)}
                    disabled={sending}
                  />{" "}
                  深度分析（出完整报告）
                </label>
                <button
                  type="submit"
                  className="v3-btn-primary"
                  disabled={sending || !sourceId || !question.trim() || questionTooLong}
                >
                  {sending ? "正在提交…" : needsClarification ? "补充并继续" : "发起分析"}
                </button>
              </div>
            </form>
          ) : (
            <p className="v3-chat-readonly-note">
              当前账户为只读查看者（viewer），可查阅历史会话与已发布报告，不能发起新分析、取消或重试任务。
            </p>
          )}
        </section>

        <aside className="v3-chat-aside" aria-label="本次分析范围">
          <div>
            <p className="v3-eyebrow-dark" style={{ marginBottom: 4 }}>
              证据边界
            </p>
            <h3>本次分析范围</h3>
          </div>

          {canAnalyze ? (
            <>
              <label className="v3-field">
                <span>经营数据源</span>
                <select
                  className="v3-select"
                  value={sourceId ?? ""}
                  onChange={(e) => {
                    // Another source means another conversation: leave the open
                    // one, or the route effect loads it back with its own source.
                    startNewConversation();
                    setSourceId(Number(e.target.value));
                  }}
                >
                  <option value="" disabled>
                    选择数据源
                  </option>
                  {sources.map((s) => (
                    <option
                      key={s.id}
                      value={s.id}
                      disabled={
                        s.status !== "ready" || s.active_schema_snapshot_id === null
                      }
                    >
                      {s.name}
                      {s.status !== "ready" || s.active_schema_snapshot_id === null
                        ? "（暂不可运行）"
                        : ""}
                    </option>
                  ))}
                </select>
              </label>

              {!readySources.length && (
                <p className="v3-alert-error" role="alert">
                  当前没有可运行的数据源。请由管理员在“数据源与契约”中发现并启用契约快照后再发起分析。
                </p>
              )}

              <div className="v3-scope-box">
                <span>运行契约快照</span>
                <strong>
                  {selectedSource?.active_schema_snapshot_id
                    ? `版本 #${selectedSource.active_schema_snapshot_id}`
                    : "尚未选择"}
                </strong>
                <span>查询仅限于当前启用快照内的表、字段与指标口径。</span>
              </div>
            </>
          ) : (
            <div className="v3-scope-box">
              <span>当前权限</span>
              <strong>只读查看者（viewer）</strong>
              <span>不请求可运行数据源配置，仅展示历史会话与已授权文档范围。</span>
            </div>
          )}

          <fieldset className="v3-doc-checklist">
            <legend>文档检索范围</legend>
            {documents.length ? (
              documents.map((doc) => (
                <label className="v3-doc-check" key={doc.id}>
                  <input
                    type="checkbox"
                    checked={documentIds.includes(doc.id)}
                    disabled={!canAnalyze || doc.status !== "completed"}
                    onChange={() => {
                      setDocumentsTouched(true);
                      setDocumentIds((prev) =>
                        prev.includes(doc.id)
                          ? prev.filter((id) => id !== doc.id)
                          : [...prev, doc.id],
                      );
                    }}
                  />
                  <span>
                    {doc.name}
                    <small>
                      {doc.status === "completed" ? "可检索" : "处理中/暂不可检索"}
                    </small>
                  </span>
                </label>
              ))
            ) : (
              <p style={{ fontSize: 13, color: "var(--v3-muted)", margin: 0 }}>
                当前没有可选择的已处理文档。
              </p>
            )}
          </fieldset>
        </aside>
      </div>
    </main>
  );
}
