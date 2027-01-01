/** Batch 4: v3 Memory & Glossary workspace (3 tabs: Core Blocks, Analysis Memories, Company Glossary). */

import { useCallback, useEffect, useState, type FormEvent } from "react";
import { ApiClient, ApiError } from "../api";
import { ModuleBanner } from "../components/AppShell";
import { ConfirmDialog } from "../components/ConfirmDialog";
import type {
  CoreMemoryBlock,
  CoreMemoryBlockKey,
  CurrentUser,
  GlossaryKind,
  GlossaryStatus,
  GlossaryTerm,
  MemoryAuditItem,
  MemoryItem,
  MemoryReviewDecision,
} from "../types";

type MemoryTab = "blocks" | "memories" | "glossary";

const CORE_BLOCK_META: Array<{
  key: CoreMemoryBlockKey;
  title: string;
  hint: string;
}> = [
  {
    key: "user_preferences",
    title: "分析偏好（user_preferences）",
    hint: "记录你的常用关注维度、展示习惯或汇报口吻（仅本人可见与编辑）。",
  },
  {
    key: "standing_constraints",
    title: "长期约束（standing_constraints）",
    hint: "记录需在日常分析中长期遵守的口径或区域过滤说明。",
  },
  {
    key: "domain_notes",
    title: "业务备忘（domain_notes）",
    hint: "记录个人整理的业务背景备忘；记忆仅作背景辅助，不替代数据证据。",
  },
];

const GLOSSARY_KIND_LABELS: Record<string, string> = {
  metric: "指标",
  entity: "实体",
  rule: "规则",
};

const GLOSSARY_STATUS_LABELS: Record<string, string> = {
  draft: "草稿",
  approved: "已批准",
  retired: "已停用",
};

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

export function MemoryGlossaryPage({
  api,
  user,
  onUnauthorized,
}: {
  api: ApiClient;
  user: CurrentUser;
  onUnauthorized?: () => void;
}) {
  const isAdmin = user.role === "owner" || user.role === "admin";
  const [tab, setTab] = useState<MemoryTab>("blocks");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);

  // Tab 1: Core memory blocks
  const [blocks, setBlocks] = useState<Record<string, CoreMemoryBlock>>({});
  const [blockDrafts, setBlockDrafts] = useState<Record<CoreMemoryBlockKey, string>>({
    user_preferences: "",
    standing_constraints: "",
    domain_notes: "",
  });
  const [coreUsed, setCoreUsed] = useState<boolean | null>(null);
  const [clearBlockTarget, setClearBlockTarget] =
    useState<CoreMemoryBlockKey | null>(null);

  // Tab 2: Analysis memories & audit
  const [memoryStatusFilter, setMemoryStatusFilter] = useState("");
  const [memories, setMemories] = useState<MemoryItem[]>([]);
  const [selectedMemoryId, setSelectedMemoryId] = useState<number | null>(null);
  const [audits, setAudits] = useState<MemoryAuditItem[]>([]);
  const [flagReason, setFlagReason] = useState("");
  const [reviewDecision, setReviewDecision] =
    useState<MemoryReviewDecision>("restore");
  const [reviewReason, setReviewReason] = useState("");
  const [replacementId, setReplacementId] = useState("");
  const [pendingRevokeMemory, setPendingRevokeMemory] =
    useState<MemoryItem | null>(null);

  // Tab 3: Company glossary
  const [glossaryFilter, setGlossaryFilter] = useState<"" | GlossaryStatus>(
    isAdmin ? "" : "approved",
  );
  const [glossary, setGlossary] = useState<GlossaryTerm[]>([]);
  const [newTerm, setNewTerm] = useState("");
  const [newKind, setNewKind] = useState<GlossaryKind>("metric");
  const [newAliases, setNewAliases] = useState("");
  const [newMetricRef, setNewMetricRef] = useState("");
  const [newDefinition, setNewDefinition] = useState("");
  const [retireTarget, setRetireTarget] = useState<GlossaryTerm | null>(null);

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

  const loadBlocks = useCallback(async () => {
    try {
      const list = await api.coreMemoryBlocks();
      const map: Record<string, CoreMemoryBlock> = {};
      const drafts: Record<CoreMemoryBlockKey, string> = {
        user_preferences: "",
        standing_constraints: "",
        domain_notes: "",
      };
      for (const b of list) {
        map[b.block_key] = b;
        if (b.block_key in drafts) {
          drafts[b.block_key as CoreMemoryBlockKey] = b.content;
        }
      }
      setBlocks(map);
      setBlockDrafts(drafts);
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    }
    // Only a confirmed "off" shows the notice; a failed lookup says nothing.
    try {
      setCoreUsed((await api.coreMemoryStatus()).used_for_analysis);
    } catch {
      setCoreUsed(null);
    }
  }, [api, handleAuth]);

  const loadMemories = useCallback(async () => {
    try {
      const list = await api.memories(
        memoryStatusFilter ? { status: memoryStatusFilter } : undefined,
      );
      setMemories(list);
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    }
  }, [api, memoryStatusFilter, handleAuth]);

  const loadGlossary = useCallback(async () => {
    try {
      const list = await api.glossary(
        isAdmin ? (glossaryFilter || undefined) : "approved",
      );
      setGlossary(list);
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    }
  }, [api, isAdmin, glossaryFilter, handleAuth]);

  useEffect(() => {
    setError("");
    setNotice("");
    if (tab === "blocks") void loadBlocks();
    else if (tab === "memories") void loadMemories();
    else void loadGlossary();
  }, [tab, loadBlocks, loadMemories, loadGlossary]);

  async function saveCoreBlock(key: CoreMemoryBlockKey) {
    const content = blockDrafts[key].trim();
    if (!content) {
      setError("核心记忆块内容不能为空；如需清空请使用“清空”按钮。");
      return;
    }
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await api.updateCoreMemoryBlock(key, content);
      await loadBlocks();
      setNotice(`已更新核心记忆块 ${key}。`);
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  async function confirmClearBlock() {
    if (!clearBlockTarget) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await api.deleteCoreMemoryBlock(clearBlockTarget);
      const clearedKey = clearBlockTarget;
      setClearBlockTarget(null);
      await loadBlocks();
      setNotice(`已清空核心记忆块 ${clearedKey}。`);
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  async function selectMemory(item: MemoryItem) {
    setSelectedMemoryId(item.id);
    setAudits([]);
    setError("");
    try {
      setAudits(await api.memoryAudit(item.id));
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    }
  }

  async function handleFlag(event: FormEvent) {
    event.preventDefault();
    if (!selectedMemoryId || !flagReason.trim()) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await api.flagMemory(selectedMemoryId, flagReason.trim());
      setFlagReason("");
      await loadMemories();
      setAudits(await api.memoryAudit(selectedMemoryId));
      setNotice(`已将记忆 #${selectedMemoryId} 标记为有疑点，等待管理员复核。`);
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  async function executeMemoryReview(memory: MemoryItem) {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await api.reviewMemory(memory.id, {
        decision: reviewDecision,
        reason: reviewReason.trim(),
        replacement_memory_id:
          reviewDecision === "replace" && replacementId.trim()
            ? Number(replacementId.trim())
            : null,
      });
      setPendingRevokeMemory(null);
      setReviewReason("");
      setReplacementId("");
      await loadMemories();
      setAudits(await api.memoryAudit(memory.id));
      setNotice(`已完成记忆 #${memory.id} 的审核（${reviewDecision}）。`);
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  function handleReviewSubmit(event: FormEvent) {
    event.preventDefault();
    const target = memories.find((m) => m.id === selectedMemoryId);
    if (!target || !reviewReason.trim()) return;
    if (reviewDecision === "revoke") {
      setPendingRevokeMemory(target);
      return;
    }
    void executeMemoryReview(target);
  }

  async function handleCreateGlossary(event: FormEvent) {
    event.preventDefault();
    if (!newTerm.trim() || !newDefinition.trim()) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const aliases = newAliases
        .split(/[,，]/)
        .map((s) => s.trim())
        .filter(Boolean);
      await api.createGlossaryTerm({
        term: newTerm.trim(),
        definition: newDefinition.trim(),
        kind: newKind,
        aliases,
        metric_definition_ref: newMetricRef.trim() || null,
      });
      setNewTerm("");
      setNewAliases("");
      setNewMetricRef("");
      setNewDefinition("");
      await loadGlossary();
      setNotice("术语草稿已创建，批准后全体公司成员可以查阅。目前术语还不会用于分析。");
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  async function handleApproveTerm(term: GlossaryTerm) {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await api.approveGlossaryTerm(term.id);
      await loadGlossary();
      setNotice(`术语“${term.term}”已批准生效。`);
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  async function confirmRetireTerm() {
    if (!retireTarget) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await api.retireGlossaryTerm(retireTarget.id);
      const name = retireTarget.term;
      setRetireTarget(null);
      await loadGlossary();
      setNotice(`术语“${name}”已停用。`);
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  const selectedMemory = memories.find((m) => m.id === selectedMemoryId) ?? null;

  return (
    <main>
      <ModuleBanner
        eyebrow="工作区"
        title="记忆与术语"
        subtitle="管理个人核心记忆块、审阅分析记忆及公司统一业务术语表。"
      />

      <div className="v3-ws-container">
        <div className="v3-ws-tabs" role="tablist" aria-label="记忆与术语分区">
          <button
            type="button"
            role="tab"
            aria-selected={tab === "blocks"}
            className={tab === "blocks" ? "v3-btn-primary" : "v3-btn-secondary"}
            onClick={() => setTab("blocks")}
          >
            个人核心记忆块
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === "memories"}
            className={tab === "memories" ? "v3-btn-primary" : "v3-btn-secondary"}
            onClick={() => setTab("memories")}
          >
            分析记忆与审计
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === "glossary"}
            className={tab === "glossary" ? "v3-btn-primary" : "v3-btn-secondary"}
            onClick={() => setTab("glossary")}
          >
            公司术语表
          </button>
        </div>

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

        {tab === "blocks" && coreUsed === false && (
          <p className="v3-ws-muted" role="note">
            核心记忆功能未启用，保存的内容不影响分析。
          </p>
        )}

        {tab === "blocks" && (
          <div className="v3-grid-3">
            {CORE_BLOCK_META.map((meta) => {
              const saved = blocks[meta.key];
              return (
                <article key={meta.key} className="v3-ws-card">
                  <h3>{meta.title}</h3>
                  <p className="v3-ws-muted" style={{ marginBottom: 12 }}>
                    {meta.hint}
                  </p>
                  {saved && (
                    <small className="v3-ws-muted" style={{ display: "block", marginBottom: 8 }}>
                      版本 v{saved.version} · 更新于 {fmtTime(saved.updated_at)}
                    </small>
                  )}
                  <textarea
                    className="v3-chat-textarea"
                    aria-label={meta.title}
                    value={blockDrafts[meta.key]}
                    onChange={(e) =>
                      setBlockDrafts((prev) => ({
                        ...prev,
                        [meta.key]: e.target.value,
                      }))
                    }
                    maxLength={4000}
                    disabled={busy}
                    placeholder="填写核心记忆内容（最多 4000 字）"
                  />
                  <div className="v3-cta-row" style={{ marginTop: 12 }}>
                    <button
                      type="button"
                      className="v3-btn-primary"
                      disabled={busy}
                      onClick={() => void saveCoreBlock(meta.key)}
                    >
                      保存
                    </button>
                    {saved && (
                      <button
                        type="button"
                        className="v3-btn-secondary"
                        disabled={busy}
                        onClick={() => setClearBlockTarget(meta.key)}
                      >
                        清空
                      </button>
                    )}
                  </div>
                </article>
              );
            })}
          </div>
        )}

        {tab === "memories" && (
          <div className="v3-ws-split">
            <section className="v3-ws-card">
              <div className="v3-ws-head">
                <h3>分析记忆（{memories.length}）</h3>
                <select
                  className="v3-select"
                  style={{ width: "auto" }}
                  aria-label="按记忆状态筛选"
                  value={memoryStatusFilter}
                  onChange={(e) => setMemoryStatusFilter(e.target.value)}
                >
                  <option value="">全部状态</option>
                  <option value="active">生效中（active）</option>
                  <option value="flagged">已标记疑点（flagged）</option>
                  <option value="revoked">已撤销（revoked）</option>
                  <option value="superseded">已替换（superseded）</option>
                </select>
              </div>
              {memories.length ? (
                <div className="v3-ws-list">
                  {memories.map((item) => (
                    <article
                      key={item.id}
                      className={`v3-ws-item${selectedMemoryId === item.id ? " v3-active" : ""}`}
                    >
                      <button
                        type="button"
                        className="v3-ws-item-main"
                        onClick={() => void selectMemory(item)}
                      >
                        <strong>
                          记忆 #{item.id} · {item.layer}
                        </strong>
                        <small>
                          任务 #{item.source_task_id} · 引用 {item.use_count} 次 ·{" "}
                          {fmtTime(item.created_at)}
                        </small>
                        <span className="v3-status-badge v3-tone-neutral">
                          {item.status}
                        </span>
                      </button>
                    </article>
                  ))}
                </div>
              ) : (
                <p className="v3-ws-empty">当前筛选条件下没有可见的分析记忆。</p>
              )}
            </section>

            <section className="v3-ws-card">
              {selectedMemory ? (
                <>
                  <header className="v3-ws-head">
                    <h3>记忆 #{selectedMemory.id}</h3>
                    <span className="v3-status-badge v3-tone-info">
                      {selectedMemory.status}
                    </span>
                  </header>
                  <pre className="v3-ws-pre">
                    {JSON.stringify(selectedMemory.content, null, 2)}
                  </pre>

                  <form className="v3-form" style={{ marginTop: 16 }} onSubmit={handleFlag}>
                    <label className="v3-field">
                      <span>标记此记忆有疑点</span>
                      <input
                        className="v3-input"
                        value={flagReason}
                        onChange={(e) => setFlagReason(e.target.value)}
                        required
                        maxLength={500}
                        disabled={busy}
                        placeholder="请说明不准确或过期的原因"
                      />
                    </label>
                    <button type="submit" className="v3-btn-secondary" disabled={busy}>
                      提交疑点标记
                    </button>
                  </form>

                  {isAdmin && (
                    <form
                      className="v3-form v3-ws-form-box"
                      style={{ marginTop: 18 }}
                      onSubmit={handleReviewSubmit}
                    >
                      <h4>管理员审核</h4>
                      <label className="v3-field">
                        <span>处理决定</span>
                        <select
                          className="v3-select"
                          value={reviewDecision}
                          onChange={(e) =>
                            setReviewDecision(e.target.value as MemoryReviewDecision)
                          }
                          disabled={busy}
                        >
                          <option value="restore">恢复生效（restore）</option>
                          <option value="revoke">撤销停用（revoke）</option>
                          <option value="replace">替换为新记忆（replace）</option>
                        </select>
                      </label>
                      {reviewDecision === "replace" && (
                        <label className="v3-field">
                          <span>替换目标记忆 ID</span>
                          <input
                            className="v3-input"
                            type="number"
                            min={1}
                            value={replacementId}
                            onChange={(e) => setReplacementId(e.target.value)}
                            required
                            disabled={busy}
                          />
                        </label>
                      )}
                      <label className="v3-field">
                        <span>审核说明</span>
                        <input
                          className="v3-input"
                          value={reviewReason}
                          onChange={(e) => setReviewReason(e.target.value)}
                          required
                          maxLength={500}
                          disabled={busy}
                        />
                      </label>
                      <button type="submit" className="v3-btn-primary" disabled={busy}>
                        提交审核决定
                      </button>
                    </form>
                  )}

                  <div style={{ marginTop: 20 }}>
                    <h4>审计历史（{audits.length}）</h4>
                    {audits.length ? (
                      <ul className="v3-ws-audit-list">
                        {audits.map((ev, idx) => (
                          <li key={idx}>
                            <strong>{ev.action}</strong>（{ev.actor_kind}）·{" "}
                            {fmtTime(ev.created_at)}
                            {ev.reason && <span> — {ev.reason}</span>}
                          </li>
                        ))}
                      </ul>
                    ) : (
                      <p className="v3-ws-muted">暂无审计记录。</p>
                    )}
                  </div>
                </>
              ) : (
                <p className="v3-ws-empty">选择左侧一条记忆，查看内容、标记疑点或查阅审计历史。</p>
              )}
            </section>
          </div>
        )}

        {tab === "glossary" && (
          <div className="v3-ws-stack">
            {isAdmin && (
              <section className="v3-ws-card">
                <h3>新增术语草稿</h3>
                <form className="v3-form" onSubmit={handleCreateGlossary}>
                  <div className="v3-ws-form-grid">
                    <label className="v3-field">
                      <span>术语名称</span>
                      <input
                        className="v3-input"
                        value={newTerm}
                        onChange={(e) => setNewTerm(e.target.value)}
                        required
                        maxLength={128}
                        disabled={busy}
                      />
                    </label>
                    <label className="v3-field">
                      <span>类别</span>
                      <select
                        className="v3-select"
                        value={newKind}
                        onChange={(e) => setNewKind(e.target.value as GlossaryKind)}
                        disabled={busy}
                      >
                        <option value="metric">指标（metric）</option>
                        <option value="entity">实体（entity）</option>
                        <option value="rule">规则（rule）</option>
                      </select>
                    </label>
                    <label className="v3-field">
                      <span>别名（逗号分隔，可选）</span>
                      <input
                        className="v3-input"
                        value={newAliases}
                        onChange={(e) => setNewAliases(e.target.value)}
                        disabled={busy}
                      />
                    </label>
                    <label className="v3-field">
                      <span>关联指标引用（可选）</span>
                      <input
                        className="v3-input v3-mono"
                        value={newMetricRef}
                        onChange={(e) => setNewMetricRef(e.target.value)}
                        maxLength={128}
                        disabled={busy}
                      />
                    </label>
                  </div>
                  <label className="v3-field">
                    <span>术语定义</span>
                    <textarea
                      className="v3-chat-textarea"
                      value={newDefinition}
                      onChange={(e) => setNewDefinition(e.target.value)}
                      required
                      maxLength={2000}
                      disabled={busy}
                    />
                  </label>
                  <button type="submit" className="v3-btn-primary" disabled={busy}>
                    创建术语草稿
                  </button>
                </form>
              </section>
            )}

            <section className="v3-ws-card">
              <p className="v3-ws-muted" role="note">
                术语表目前只供查阅，批准的术语还不会用于规划、查数或文档回答。
              </p>
              <div className="v3-ws-head">
                <h3>公司业务术语（{glossary.length}）</h3>
                {isAdmin && (
                  <select
                    className="v3-select"
                    style={{ width: "auto" }}
                    aria-label="按术语状态筛选"
                    value={glossaryFilter}
                    onChange={(e) =>
                      setGlossaryFilter(e.target.value as "" | GlossaryStatus)
                    }
                  >
                    <option value="">全部状态</option>
                    <option value="draft">草稿（draft）</option>
                    <option value="approved">已批准（approved）</option>
                    <option value="retired">已停用（retired）</option>
                  </select>
                )}
              </div>
              {glossary.length ? (
                <div className="v3-ws-list">
                  {glossary.map((item) => (
                    <article key={item.id} className="v3-ws-item">
                      <div className="v3-ws-head">
                        <div>
                          <strong>
                            {item.term}（{GLOSSARY_KIND_LABELS[item.kind] ?? item.kind} · v
                            {item.version}）
                          </strong>
                          {item.aliases.length > 0 && (
                            <small className="v3-ws-muted" style={{ marginLeft: 8 }}>
                              别名：{item.aliases.join("、")}
                            </small>
                          )}
                        </div>
                        <span
                          className={`v3-status-badge ${
                            item.status === "approved"
                              ? "v3-tone-success"
                              : item.status === "draft"
                                ? "v3-tone-warning"
                                : "v3-tone-neutral"
                          }`}
                        >
                          {GLOSSARY_STATUS_LABELS[item.status] ?? item.status}
                        </span>
                      </div>
                      <p style={{ margin: "8px 0 0" }}>{item.definition}</p>
                      {isAdmin && (
                        <div className="v3-cta-row" style={{ marginTop: 10 }}>
                          {item.status === "draft" && (
                            <button
                              type="button"
                              className="v3-btn-primary"
                              disabled={busy}
                              onClick={() => void handleApproveTerm(item)}
                            >
                              批准生效
                            </button>
                          )}
                          {item.status !== "retired" && (
                            <button
                              type="button"
                              className="v3-btn-secondary"
                              disabled={busy}
                              onClick={() => setRetireTarget(item)}
                            >
                              停用术语
                            </button>
                          )}
                        </div>
                      )}
                    </article>
                  ))}
                </div>
              ) : (
                <p className="v3-ws-empty">当前没有符合条件的公司术语。</p>
              )}
            </section>
          </div>
        )}
      </div>

      <ConfirmDialog
        open={clearBlockTarget !== null}
        title="确认清空核心记忆块"
        targetLabel={clearBlockTarget ?? ""}
        description="清空后该记忆块内容将被删除，后续对话不再带入该个人背景。"
        confirmLabel="确认清空"
        busy={busy}
        onConfirm={confirmClearBlock}
        onCancel={() => setClearBlockTarget(null)}
      />

      <ConfirmDialog
        open={pendingRevokeMemory !== null}
        title="确认撤销分析记忆"
        targetLabel={pendingRevokeMemory ? `记忆 #${pendingRevokeMemory.id}` : ""}
        description="撤销后该条记忆将立即停用，不再参与后续检索或背景提示。"
        confirmLabel="确认撤销"
        busy={busy}
        onConfirm={() => {
          if (pendingRevokeMemory) return executeMemoryReview(pendingRevokeMemory);
        }}
        onCancel={() => setPendingRevokeMemory(null)}
      />

      <ConfirmDialog
        open={retireTarget !== null}
        title="确认停用公司术语"
        targetLabel={retireTarget ? retireTarget.term : ""}
        description="停用后该术语不再作为生效口径展示给普通成员。"
        confirmLabel="确认停用"
        busy={busy}
        onConfirm={confirmRetireTerm}
        onCancel={() => setRetireTarget(null)}
      />
    </main>
  );
}
