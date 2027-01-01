/** Batch 4: v3 Documents knowledge base with backoff polling, ConfirmDialog delete, and frozen upload gate. */

import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { ApiClient, ApiError } from "../api";
import { ModuleBanner } from "../components/AppShell";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { UPLOADS_ENABLED } from "../config/features";
import type { CurrentUser, DocumentChunk, DocumentItem } from "../types";

export const DOC_POLL_BACKOFF_MS = [2000, 4000, 8000, 10000] as const;

/**
 * Frozen upload UI: wired only behind build-time UPLOADS_ENABLED=false.
 * Must NEVER mount in default builds while backend upload routes remain unmounted.
 */
export function DocumentUploadPanel({
  busy,
  onSelectFile,
}: {
  busy: boolean;
  onSelectFile: (file: File) => void | Promise<void>;
}) {
  return (
    <section className="v3-ws-card" aria-label="文档文件上传">
      <div className="v3-ws-head">
        <div>
          <h3>上传文档文件</h3>
          <p className="v3-ws-muted">支持上传受控文件并异步建立可引用分块索引。</p>
        </div>
        {busy && <span className="v3-status-badge v3-tone-info">正在上传…</span>}
      </div>
      <label className="v3-field">
        <span>选择上传文档</span>
        <input
          className="v3-input"
          type="file"
          aria-label="选择上传文档"
          disabled={busy}
          onChange={(e) => {
            const file = e.target.files?.[0];
            e.target.value = "";
            if (file) void onSelectFile(file);
          }}
        />
      </label>
    </section>
  );
}

const DOC_STATUS_LABELS: Record<string, string> = {
  pending: "等待处理",
  processing: "正在处理",
  completed: "可检索",
  failed: "处理失败",
};

const ROLE_SCOPE_LABELS: Record<string, string> = {
  any: "所有公司成员",
  admin: "仅管理员及所有者",
  owner: "仅公司所有者",
};

function isAbortError(reason: unknown): boolean {
  return reason instanceof DOMException && reason.name === "AbortError";
}

function errMsg(reason: unknown): string {
  return reason instanceof Error ? reason.message : "操作失败，请稍后重试。";
}

function fmtTime(value?: string | null): string {
  return value
    ? new Intl.DateTimeFormat("zh-CN", {
        dateStyle: "medium",
        timeStyle: "short",
      }).format(new Date(value))
    : "未记录";
}

export function DocumentsWorkspacePage({
  api,
  user,
  documents,
  refreshDocuments,
  onUnauthorized,
}: {
  api: ApiClient;
  user: CurrentUser;
  documents: DocumentItem[];
  refreshDocuments: (signal?: AbortSignal) => Promise<void>;
  onUnauthorized?: () => void;
}) {
  const [selectedId, setSelectedId] = useState<number | null>(
    documents[0]?.id ?? null,
  );
  const [chunks, setChunks] = useState<DocumentChunk[]>([]);
  const [loadingChunks, setLoadingChunks] = useState(false);
  const [showCreateForm, setShowCreateForm] = useState(false);
  const [editing, setEditing] = useState<DocumentItem | null>(null);
  const [deletingTarget, setDeletingTarget] = useState<DocumentItem | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  // N-4: a cited document cannot be deleted; offer to retire it instead.
  const [retireCandidate, setRetireCandidate] = useState<DocumentItem | null>(null);
  const [retiredDocs, setRetiredDocs] = useState<DocumentItem[] | null>(null);

  const chunksAbortRef = useRef<AbortController | null>(null);

  const selected = documents.find((d) => d.id === selectedId) ?? null;
  const canCreate = user.role !== "viewer";
  const isManager = user.role === "owner" || user.role === "admin";
  const canMutate = (doc: DocumentItem) =>
    user.role === "owner" ||
    user.role === "admin" ||
    doc.uploaded_by_user_id === user.id;

  const handleAuth = useCallback(
    (reason: unknown): boolean => {
      if (reason instanceof ApiError && reason.status === 401) {
        onUnauthorized?.();
        return true;
      }
      return false;
    },
    [onUnauthorized],
  );

  // Backoff polling (2s->4s->8s->10s) when any document is pending/processing, paused when hidden, aborted on unmount.
  const hasPendingDocs = documents.some(
    (d) => d.status === "pending" || d.status === "processing",
  );

  useEffect(() => {
    if (!hasPendingDocs) return;
    let cancelled = false;
    let attempt = 0;
    let timerId: number | null = null;
    let pollAbort: AbortController | null = null;

    const clearTimer = () => {
      if (timerId !== null) {
        window.clearTimeout(timerId);
        timerId = null;
      }
    };

    const schedule = () => {
      if (cancelled || document.visibilityState === "hidden") return;
      const delay =
        DOC_POLL_BACKOFF_MS[Math.min(attempt, DOC_POLL_BACKOFF_MS.length - 1)];
      clearTimer();
      timerId = window.setTimeout(() => {
        void tick();
      }, delay);
    };

    const tick = async () => {
      if (cancelled || document.visibilityState === "hidden") return;
      pollAbort?.abort();
      const controller = new AbortController();
      pollAbort = controller;
      try {
        await refreshDocuments(controller.signal);
        if (cancelled || controller.signal.aborted) return;
        attempt += 1;
        schedule();
      } catch (reason) {
        if (cancelled || isAbortError(reason)) return;
        if (handleAuth(reason)) return;
        setError(errMsg(reason));
      }
    };

    const onVisibility = () => {
      if (document.visibilityState === "hidden") {
        clearTimer();
        pollAbort?.abort();
      } else {
        clearTimer();
        void tick();
      }
    };

    document.addEventListener("visibilitychange", onVisibility);
    schedule();

    return () => {
      cancelled = true;
      clearTimer();
      pollAbort?.abort();
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [hasPendingDocs, refreshDocuments, handleAuth]);

  // Load chunks with AbortController whenever selected completed document changes.
  useEffect(() => {
    chunksAbortRef.current?.abort();
    if (!selected || selected.status !== "completed") {
      setChunks([]);
      setLoadingChunks(false);
      return;
    }
    const controller = new AbortController();
    chunksAbortRef.current = controller;
    setLoadingChunks(true);
    void api
      .documentChunks(selected.id, controller.signal)
      .then((items) => {
        if (!controller.signal.aborted) setChunks(items);
      })
      .catch((reason) => {
        if (isAbortError(reason)) return;
        if (handleAuth(reason)) return;
        setError(errMsg(reason));
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoadingChunks(false);
      });
    return () => controller.abort();
  }, [api, selected?.id, selected?.status, handleAuth]);

  async function handleSaveCreate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const formEl = event.currentTarget;
    const form = new FormData(formEl);
    const payload = {
      name: String(form.get("name") ?? "").trim(),
      source: String(form.get("source") ?? "").trim(),
      content: String(form.get("content") ?? "").trim(),
      min_view_role: String(form.get("min_view_role") ?? "any") as
        | "any"
        | "admin"
        | "owner",
    };
    if (!payload.name || !payload.source || !payload.content) {
      setError("资料名称、来源和正文都不能为空。");
      return;
    }
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const created = await api.createDocument(payload);
      formEl.reset();
      setShowCreateForm(false);
      setSelectedId(created.id);
      await refreshDocuments();
      setNotice(`已录入资料“${created.name}”，正在建立可引用分块索引。`);
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  async function handleBeginEdit(doc: DocumentItem) {
    setBusy(true);
    setError("");
    try {
      const full = await api.document(doc.id);
      if (full.file_type || !full.content) {
        setError("文件类资料正文不可直接编辑；文件上传入口当前按安全策略未开放。");
        return;
      }
      setEditing(full);
      setShowCreateForm(false);
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  async function handleSaveEdit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!editing) return;
    const form = new FormData(event.currentTarget);
    const payload = {
      name: String(form.get("name") ?? "").trim(),
      source: String(form.get("source") ?? "").trim(),
      content: String(form.get("content") ?? "").trim(),
      min_view_role: String(form.get("min_view_role") ?? "any") as
        | "any"
        | "admin"
        | "owner",
    };
    if (!payload.name || !payload.source || !payload.content) {
      setError("资料名称、来源和正文都不能为空。");
      return;
    }
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await api.updateDocument(editing.id, payload);
      setEditing(null);
      await refreshDocuments();
      setNotice("资料已更新并重新排队建立索引。");
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  async function handleUploadFile(file: File) {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const uploaded = await api.uploadDocument(file);
      setSelectedId(uploaded.id);
      await refreshDocuments();
      setNotice(`已上传文件“${uploaded.name}”，正在排队解析与分块。`);
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  async function handleConfirmDelete() {
    if (!deletingTarget) return;
    setRetireCandidate(null);
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await api.deleteDocument(deletingTarget.id);
      const removedName = deletingTarget.name;
      if (selectedId === deletingTarget.id) {
        setSelectedId(null);
        setChunks([]);
        setEditing(null);
      }
      setDeletingTarget(null);
      await refreshDocuments();
      setNotice(`已删除资料“${removedName}”。`);
    } catch (reason) {
      if (handleAuth(reason)) return;
      if (reason instanceof ApiError && reason.status === 409) {
        setRetireCandidate(deletingTarget);
        setDeletingTarget(null);
      }
      setError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  async function proposeDocumentWrite(
    action: "retire" | "restore",
    doc: DocumentItem,
  ) {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const operation =
        action === "retire"
          ? await api.retireDocument(doc.id, "资料已被历史分析引用，改为停用")
          : await api.restoreDocument(doc.id, "资料页申请恢复启用");
      setRetireCandidate(null);
      setNotice(
        `已提交${action === "retire" ? "停用" : "恢复启用"}“${doc.name}”的申请（写操作 #${operation.id}），管理员批准后生效。`,
      );
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  async function toggleRetired() {
    if (retiredDocs) {
      setRetiredDocs(null);
      return;
    }
    setError("");
    try {
      setRetiredDocs(await api.retiredDocuments());
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    }
  }

  const renderForm = (mode: "create" | "edit") => (
    <form
      className="v3-form v3-ws-form-box"
      onSubmit={mode === "create" ? handleSaveCreate : handleSaveEdit}
    >
      <div className="v3-ws-form-grid">
        <label className="v3-field">
          <span>资料名称</span>
          <input
            className="v3-input"
            name="name"
            defaultValue={mode === "edit" ? editing?.name : ""}
            required
            maxLength={255}
            disabled={busy}
            placeholder="例如：华东区 Q3 客户回访纪要"
          />
        </label>
        <label className="v3-field">
          <span>资料来源</span>
          <input
            className="v3-input"
            name="source"
            defaultValue={mode === "edit" ? editing?.source : "手工录入"}
            required
            maxLength={500}
            disabled={busy}
            placeholder="例如：经营例会"
          />
        </label>
        <label className="v3-field">
          <span>最小可见范围</span>
          <select
            className="v3-select"
            name="min_view_role"
            defaultValue={mode === "edit" ? editing?.min_view_role : "any"}
            disabled={busy}
          >
            <option value="any">所有公司成员</option>
            {(user.role === "admin" || user.role === "owner") && (
              <option value="admin">仅管理员及所有者</option>
            )}
            {user.role === "owner" && (
              <option value="owner">仅公司所有者</option>
            )}
          </select>
        </label>
      </div>
      <label className="v3-field">
        <span>资料正文</span>
        <textarea
          className="v3-chat-textarea"
          name="content"
          defaultValue={mode === "edit" ? (editing?.content ?? "") : ""}
          required
          disabled={busy}
          placeholder="粘贴已核实的业务文档或会议纪要，建议标明时间范围与出处。"
        />
      </label>
      <div className="v3-cta-row">
        <button type="submit" className="v3-btn-primary" disabled={busy}>
          {busy ? "正在保存…" : mode === "create" ? "保存资料并索引" : "保存修改"}
        </button>
        <button
          type="button"
          className="v3-btn-secondary"
          disabled={busy}
          onClick={() =>
            mode === "create" ? setShowCreateForm(false) : setEditing(null)
          }
        >
          取消
        </button>
      </div>
    </form>
  );

  return (
    <main>
      <ModuleBanner
        eyebrow="工作区"
        title="文档知识库"
        subtitle="支持手工录入文本资料并自动分块建立证据索引；文件上传入口当前按规定关闭。"
        action={
          canCreate ? (
            <button
              type="button"
              className="v3-btn-white"
              disabled={busy}
              onClick={() => {
                setShowCreateForm((v) => !v);
                setEditing(null);
              }}
            >
              <span>{showCreateForm ? "收起录入" : "录入文本资料"}</span>
              <span className="v3-btn-white-arrow" aria-hidden="true">
                {showCreateForm ? "×" : "+"}
              </span>
            </button>
          ) : undefined
        }
      />

      <div className="v3-ws-container">
        {error && (
          <p className="v3-alert-error" role="alert">
            {error}
          </p>
        )}
        {notice && (
          <p className="v3-alert-success" role="status">
            {notice}
          </p>
        )}
        {retireCandidate && (
          <div className="v3-ws-item-actions">
            <button
              type="button"
              className="v3-btn-text-danger"
              disabled={busy}
              onClick={() => void proposeDocumentWrite("retire", retireCandidate)}
            >
              申请停用“{retireCandidate.name}”
            </button>
          </div>
        )}

        {!canCreate && (
          <p className="v3-chat-readonly-note">
            当前为查看者（viewer）身份，可阅读已授权文档与分块，不能新增、编辑或删除资料。
          </p>
        )}

        {UPLOADS_ENABLED && canCreate ? (
          <DocumentUploadPanel busy={busy} onSelectFile={handleUploadFile} />
        ) : null}

        {canCreate && showCreateForm && (
          <section className="v3-ws-card" aria-label="录入新文本资料">
            <h3>录入文本资料</h3>
            {renderForm("create")}
          </section>
        )}

        {isManager && (
          <section className="v3-ws-card" aria-label="已停用资料">
            <div className="v3-ws-head">
              <h3>已停用资料</h3>
              <button type="button" className="v3-btn-secondary" onClick={() => void toggleRetired()}>
                {retiredDocs ? "收起" : "查看已停用资料"}
              </button>
            </div>
            {retiredDocs &&
              (retiredDocs.length ? (
                <div className="v3-ws-list">
                  {retiredDocs.map((doc) => (
                    <article key={doc.id} className="v3-ws-item">
                      <strong>{doc.name}</strong>
                      <div className="v3-ws-item-actions">
                        <button
                          type="button"
                          className="v3-btn-secondary"
                          disabled={busy}
                          onClick={() => void proposeDocumentWrite("restore", doc)}
                        >
                          申请恢复启用
                        </button>
                      </div>
                    </article>
                  ))}
                </div>
              ) : (
                <p className="v3-ws-empty">没有已停用的资料。</p>
              ))}
          </section>
        )}

        <div className="v3-ws-split">
          <section className="v3-ws-card" aria-label="资料列表">
            <div className="v3-ws-head">
              <h3>当前公司资料（{documents.length}）</h3>
            </div>
            {documents.length ? (
              <div className="v3-ws-list">
                {documents.map((doc) => (
                  <article
                    key={doc.id}
                    className={`v3-ws-item${selected?.id === doc.id ? " v3-active" : ""}`}
                  >
                    <button
                      type="button"
                      className="v3-ws-item-main"
                      onClick={() => {
                        setSelectedId(doc.id);
                        setEditing(null);
                        setError("");
                      }}
                    >
                      <strong>{doc.name}</strong>
                      <small>
                        {doc.file_type || doc.source} ·{" "}
                        {ROLE_SCOPE_LABELS[doc.min_view_role] ?? doc.min_view_role}{" "}
                        · {fmtTime(doc.created_at)}
                      </small>
                      <span
                        className={`v3-status-badge ${
                          doc.status === "completed"
                            ? "v3-tone-success"
                            : doc.status === "failed"
                              ? "v3-tone-danger"
                              : "v3-tone-warning"
                        }`}
                      >
                        {DOC_STATUS_LABELS[doc.status] ?? doc.status}
                      </span>
                    </button>
                    {doc.error_message && (
                      <p className="v3-alert-error" style={{ marginTop: 8 }}>
                        {doc.error_message}
                      </p>
                    )}
                    {canMutate(doc) && (
                      <div className="v3-ws-item-actions">
                        <button
                          type="button"
                          className="v3-btn-text-danger"
                          disabled={busy}
                          onClick={() => setDeletingTarget(doc)}
                        >
                          删除
                        </button>
                      </div>
                    )}
                  </article>
                ))}
              </div>
            ) : (
              <p className="v3-ws-empty">
                尚无资料。{canCreate ? "点击右上角“录入文本资料”建立可引用证据索引。" : "管理员或分析员录入资料后将显示在此处。"}
              </p>
            )}
          </section>

          <section className="v3-ws-card" aria-label="资料详情与分块">
            {selected ? (
              <>
                <header className="v3-ws-head">
                  <div>
                    <p className="v3-eyebrow-dark" style={{ marginBottom: 4 }}>
                      资料详情
                    </p>
                    <h3>{selected.name}</h3>
                    <p className="v3-ws-muted">
                      {DOC_STATUS_LABELS[selected.status] ?? selected.status} ·{" "}
                      {chunks.length ? `${chunks.length} 个可引用分块` : "暂无分块"}
                    </p>
                  </div>
                  <div className="v3-cta-row">
                    {canMutate(selected) && selected.content && !selected.file_type && (
                      <button
                        type="button"
                        className="v3-btn-secondary"
                        disabled={busy}
                        onClick={() => void handleBeginEdit(selected)}
                      >
                        编辑资料
                      </button>
                    )}
                  </div>
                </header>

                {selected.status === "completed" &&
                  !!selected.parse_report?.empty_pages.length && (
                    <p role="note" style={{ color: "var(--v3-warning)" }}>
                      第 {selected.parse_report.empty_pages.join("、")} 页没有可读取的文字，或图片里的文字没能识别，这部分内容没有收录。
                    </p>
                  )}

                {editing ? (
                  renderForm("edit")
                ) : selected.status === "pending" ||
                  selected.status === "processing" ? (
                  <p className="v3-ws-empty" aria-busy="true">
                    该资料正在异步分块与向量化，页面会按退避节奏自动刷新状态。
                  </p>
                ) : selected.status === "failed" ? (
                  <p className="v3-alert-error" role="alert">
                    资料处理失败：{selected.error_message || "请检查正文格式后重新录入。"}
                  </p>
                ) : loadingChunks ? (
                  <p className="v3-ws-empty" aria-busy="true">
                    正在加载可引用分块…
                  </p>
                ) : chunks.length ? (
                  <div className="v3-ws-chunk-list">
                    {chunks.map((chunk) => (
                      <article key={chunk.id} className="v3-ws-chunk">
                        <div className="v3-ws-head">
                          <strong>分块 #{chunk.chunk_index + 1}</strong>
                          <small className="v3-tabular v3-ws-muted">
                            {chunk.token_count} tokens
                            {chunk.page_number ? ` · 第 ${chunk.page_number} 页` : ""}
                          </small>
                        </div>
                        <p>{chunk.content}</p>
                      </article>
                    ))}
                  </div>
                ) : (
                  <p className="v3-ws-empty">资料处理完成，但当前没有可展示的分块。</p>
                )}
              </>
            ) : (
              <p className="v3-ws-empty">选择左侧一条资料，查看它的正文与可引用分块。</p>
            )}
          </section>
        </div>
      </div>

      <ConfirmDialog
        open={deletingTarget !== null}
        title="确认删除文档资料"
        targetLabel={deletingTarget ? deletingTarget.name : ""}
        description="未被历史分析引用的资料会连同检索分块一并删除；已被引用的资料不能删除，只能申请停用。"
        confirmLabel="确认删除"
        busy={busy}
        onConfirm={handleConfirmDelete}
        onCancel={() => setDeletingTarget(null)}
      />
    </main>
  );
}
