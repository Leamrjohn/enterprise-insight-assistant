/** Batch 4: v3 Approvals Center (Report manual review for admins + Write operations approval). */

import { useCallback, useEffect, useState, type ReactNode } from "react";
import { ApiClient, ApiError } from "../api";
import { ModuleBanner } from "../components/AppShell";
import { BudgetApprovals } from "../components/BudgetApprovals";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { citationSource } from "../components/ReportPanel";
import type {
  CurrentUser,
  ReviewRequest,
  WriteOperation,
  WriteOperationStatus,
} from "../types";

export const JSON_TRUNCATE_LIMIT = 2000;

const WRITE_STATUS_LABELS: Record<WriteOperationStatus, string> = {
  pending_approval: "待审批",
  applied: "已执行",
  rejected: "已拒绝",
  failed: "执行失败",
  undone: "已撤销",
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

/** Plain-text JSON viewer: never uses dangerouslySetInnerHTML, truncates > 2000 chars with expand toggle. */
export function SafeJsonBlock({
  label,
  value,
}: {
  label: string;
  value: unknown;
}) {
  const [expanded, setExpanded] = useState(false);
  const serialized = JSON.stringify(value, null, 2) ?? "null";
  const tooLong = serialized.length > JSON_TRUNCATE_LIMIT;
  const shown =
    tooLong && !expanded
      ? `${serialized.slice(0, JSON_TRUNCATE_LIMIT)}\n…（已截断，共 ${serialized.length} 字符）`
      : serialized;

  return (
    <div className="v3-ws-json-box">
      <div className="v3-ws-head">
        <strong>{label}</strong>
        {tooLong && (
          <button
            type="button"
            className="v3-btn-secondary"
            style={{ padding: "4px 12px", fontSize: 12 }}
            onClick={() => setExpanded((prev) => !prev)}
          >
            {expanded ? "收起" : "展开"}
          </button>
        )}
      </div>
      <pre className="v3-ws-pre">{shown}</pre>
    </div>
  );
}

export function ApprovalsCenterPage({
  api,
  user,
  onUnauthorized,
}: {
  api: ApiClient;
  user: CurrentUser;
  onUnauthorized?: () => void;
}) {
  const isAdmin = user.role === "owner" || user.role === "admin";
  const [tab, setTab] = useState<"reviews" | "budgets" | "writes">(
    isAdmin ? "reviews" : "writes",
  );
  const [reviews, setReviews] = useState<ReviewRequest[]>([]);
  const [reviewNotes, setReviewNotes] = useState<Record<number, string>>({});
  const [rejectReviewTarget, setRejectReviewTarget] =
    useState<ReviewRequest | null>(null);

  const [writeStatus, setWriteStatus] =
    useState<WriteOperationStatus>("pending_approval");
  const [writes, setWrites] = useState<WriteOperation[]>([]);
  const [selectedWrite, setSelectedWrite] = useState<WriteOperation | null>(null);
  const [writeNotes, setWriteNotes] = useState<Record<number, string>>({});
  const [confirmWriteAction, setConfirmWriteAction] = useState<{
    kind: "reject" | "undo";
    op: WriteOperation;
  } | null>(null);

  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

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

  const loadReviews = useCallback(async () => {
    if (!isAdmin) return;
    try {
      setReviews(await api.reviewRequests());
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    }
  }, [api, isAdmin, handleAuth]);

  const loadWrites = useCallback(async () => {
    try {
      const list = await api.writeOperations(writeStatus);
      setWrites(list);
      setSelectedWrite((prev) =>
        prev ? (list.find((item) => item.id === prev.id) ?? null) : null,
      );
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    }
  }, [api, writeStatus, handleAuth]);

  useEffect(() => {
    setError("");
    setNotice("");
    if (tab === "reviews" && isAdmin) void loadReviews();
    else if (tab === "writes") void loadWrites();
  }, [tab, isAdmin, loadReviews, loadWrites]);

  async function handleApproveReview(req: ReviewRequest) {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await api.approveReview(req.id, reviewNotes[req.id] || "");
      setReviewNotes((prev) => ({ ...prev, [req.id]: "" }));
      await loadReviews();
      setNotice(`已批准审核申请 #${req.id}（任务 #${req.task_id}）。`);
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  async function handleConfirmRejectReview() {
    if (!rejectReviewTarget) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const target = rejectReviewTarget;
      await api.rejectReview(target.id, reviewNotes[target.id] || "");
      setReviewNotes((prev) => ({ ...prev, [target.id]: "" }));
      setRejectReviewTarget(null);
      await loadReviews();
      setNotice(`已驳回审核申请 #${target.id}，草稿不会向提问者展示。`);
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  async function handleInspectWrite(op: WriteOperation) {
    setError("");
    try {
      setSelectedWrite(await api.writeOperation(op.id));
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    }
  }

  async function handleApproveWrite(op: WriteOperation) {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const updated = await api.approveWriteOperation(op.id, writeNotes[op.id] || "");
      setSelectedWrite(updated);
      await loadWrites();
      setNotice(`已批准写操作 #${op.id}（${op.tool_name}）。`);
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  async function handleConfirmWriteAction() {
    if (!confirmWriteAction) return;
    const { kind, op } = confirmWriteAction;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const updated =
        kind === "reject"
          ? await api.rejectWriteOperation(op.id, writeNotes[op.id] || "")
          : await api.undoWriteOperation(op.id);
      setConfirmWriteAction(null);
      setSelectedWrite(updated);
      await loadWrites();
      setNotice(
        kind === "reject"
          ? `已拒绝写操作 #${op.id}。`
          : `已撤销写操作 #${op.id}。`,
      );
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  return (
    <main>
      <ModuleBanner
        eyebrow="治理与审批"
        title="审批中心"
        subtitle={
          isAdmin
            ? "集中处理报告人工发布审核、追加预算申请与受控写操作审批；草稿仅在审批中心对管理员可见。"
            : "查看并处理本人任务关联的受控写操作记录。"
        }
      />

      <div className="v3-ws-container">
        <div className="v3-ws-tabs" role="tablist" aria-label="审批分类">
          {isAdmin && (
            <button
              type="button"
              role="tab"
              aria-selected={tab === "reviews"}
              className={tab === "reviews" ? "v3-btn-primary" : "v3-btn-secondary"}
              onClick={() => setTab("reviews")}
            >
              报告人工审核（{reviews.length}）
            </button>
          )}
          {isAdmin && (
            <button
              type="button"
              role="tab"
              aria-selected={tab === "budgets"}
              className={tab === "budgets" ? "v3-btn-primary" : "v3-btn-secondary"}
              onClick={() => setTab("budgets")}
            >
              追加预算申请
            </button>
          )}
          <button
            type="button"
            role="tab"
            aria-selected={tab === "writes"}
            className={tab === "writes" ? "v3-btn-primary" : "v3-btn-secondary"}
            onClick={() => setTab("writes")}
          >
            写操作审批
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

        {tab === "reviews" && isAdmin && (
          <section className="v3-ws-stack" aria-label="待审核报告列表">
            {reviews.length ? (
              reviews.map((req) => (
                <article key={req.id} className="v3-ws-card">
                  <header className="v3-ws-head">
                    <div>
                      <p className="v3-eyebrow-dark" style={{ marginBottom: 4 }}>
                        审核申请 #{req.id} · 任务 #{req.task_id}
                      </p>
                      <h3>{req.task_question}</h3>
                      <small className="v3-ws-muted">
                        触发原因：{req.reason_code} · 提交于 {fmtTime(req.created_at)}
                      </small>
                    </div>
                    <span className="v3-status-badge v3-tone-warning">
                      等待人工审核
                    </span>
                  </header>

                  {req.draft_error === "missing" ? (
                    <p className="v3-alert-error" role="alert" style={{ marginTop: 14 }}>
                      草稿缺失：后端未找到该任务对应的持久化报告草稿，请先检查任务执行记录。
                    </p>
                  ) : req.draft_error === "invalid" ? (
                    <p className="v3-alert-error" role="alert" style={{ marginTop: 14 }}>
                      草稿无法解析：持久化报告草稿不符合报告契约结构。
                    </p>
                  ) : req.report_draft ? (
                    <div className="v3-ws-draft-box">
                      <p>
                        <strong>执行摘要：</strong>
                        {req.report_draft.executive_summary || "未提供摘要"}
                      </p>
                      <div className="v3-grid-2" style={{ marginTop: 12 }}>
                        <div>
                          <strong>已确认事实</strong>
                          {req.report_draft.confirmed_facts?.length ? (
                            <ul>
                              {req.report_draft.confirmed_facts.map((f, i) => (
                                <li key={i}>{f.statement}</li>
                              ))}
                            </ul>
                          ) : (
                            <p className="v3-ws-muted">无</p>
                          )}
                        </div>
                        <div>
                          <strong>可能原因</strong>
                          {req.report_draft.hypotheses?.length ? (
                            <ul>
                              {req.report_draft.hypotheses.map((h, i) => (
                                <li key={i}>
                                  {h.statement}
                                  {h.unverified && !h.statement?.includes("未核验") && "（未核验）"}
                                  {h.reasoning && `（依据：${h.reasoning}）`}
                                </li>
                              ))}
                            </ul>
                          ) : (
                            <p className="v3-ws-muted">无</p>
                          )}
                        </div>
                      </div>
                      {/* W0-2b: the reviewer sees everything that would be published. */}
                      <DraftSection title="查询数据">
                        {req.report_draft.data_evidence?.map((e) => (
                          <li key={e.evidence_id}>
                            {e.purpose}：{e.columns.join(" / ")}
                            {" → "}
                            {e.rows
                              .slice(0, 5)
                              .map((row) => row.map(String).join(" / "))
                              .join("；")}
                            {e.rows.length > 5 ? `（共 ${e.rows.length} 行，仅显示前 5 行）` : ""}
                          </li>
                        ))}
                      </DraftSection>
                      <DraftSection title="资料结论">
                        {req.report_draft.document_findings?.map((f, i) => (
                          <li key={i}>
                            {f.statement}（引用 {f.citation_chunk_ids.join("、")}）
                            {f.qualifications?.length ? (
                              <div>
                                限定：
                                {f.qualifications
                                  .map((q) => `${q.statement}（引用 ${q.citation_chunk_ids.join("、")}）`)
                                  .join("；")}
                              </div>
                            ) : null}
                          </li>
                        ))}
                      </DraftSection>
                      <DraftSection title="引用资料">
                        {req.report_draft.document_citations?.map((c) => (
                          <li key={c.chunk_id}>
                            [{c.chunk_id}] {citationSource(c)}：{c.excerpt}
                          </li>
                        ))}
                      </DraftSection>
                      <DraftSection title="建议">
                        {req.report_draft.recommendations
                          ?.filter((r) => r.kind !== "direction")
                          .map((r, i) => (
                            <li key={i}>{r.action ?? r.statement}</li>
                          ))}
                      </DraftSection>
                      <DraftSection title="待验证方向">
                        {req.report_draft.recommendations
                          ?.filter((r) => r.kind === "direction")
                          .map((r, i) => (
                            <li key={i}>
                              {r.action}（{r.rationale}；验证方法：{r.verification_metric}）
                            </li>
                          ))}
                      </DraftSection>
                      <DraftSection title="限制">
                        {req.report_draft.limitations?.map((l, i) => (
                          <li key={i}>
                            {typeof l === "string" ? l : l.message ?? l.statement}
                          </li>
                        ))}
                      </DraftSection>
                    </div>
                  ) : (
                    <p className="v3-alert-error" role="alert" style={{ marginTop: 14 }}>
                      草稿缺失：当前申请没有可展示的报告草稿。
                    </p>
                  )}

                  <label className="v3-field" style={{ marginTop: 14 }}>
                    <span>审核备注（可选）</span>
                    <textarea
                      className="v3-chat-textarea"
                      style={{ minHeight: 68 }}
                      value={reviewNotes[req.id] || ""}
                      onChange={(e) =>
                        setReviewNotes((prev) => ({
                          ...prev,
                          [req.id]: e.target.value,
                        }))
                      }
                      maxLength={2000}
                      disabled={busy}
                      placeholder="记录批准依据或驳回理由"
                    />
                  </label>

                  <div className="v3-cta-row" style={{ marginTop: 14 }}>
                    <button
                      type="button"
                      className="v3-btn-primary"
                      disabled={busy || !req.report_draft}
                      onClick={() => void handleApproveReview(req)}
                    >
                      {busy ? "处理中…" : "批准发布"}
                    </button>
                    <button
                      type="button"
                      className="v3-btn-secondary"
                      disabled={busy}
                      onClick={() => setRejectReviewTarget(req)}
                    >
                      驳回报告
                    </button>
                  </div>
                </article>
              ))
            ) : (
              <section className="v3-ws-card">
                <p className="v3-ws-empty">当前没有待人工审核的报告草稿。</p>
              </section>
            )}
          </section>
        )}

        {tab === "budgets" && isAdmin && (
          <BudgetApprovals api={api} onUnauthorized={onUnauthorized} />
        )}

        {tab === "writes" && (
          <div className="v3-ws-split">
            <section className="v3-ws-card">
              <div className="v3-ws-head">
                <h3>写操作列表（{writes.length}）</h3>
                <select
                  className="v3-select"
                  style={{ width: "auto" }}
                  aria-label="按写操作状态筛选"
                  value={writeStatus}
                  onChange={(e) =>
                    setWriteStatus(e.target.value as WriteOperationStatus)
                  }
                >
                  {(Object.keys(WRITE_STATUS_LABELS) as WriteOperationStatus[]).map(
                    (st) => (
                      <option key={st} value={st}>
                        {WRITE_STATUS_LABELS[st]}（{st}）
                      </option>
                    ),
                  )}
                </select>
              </div>
              {writes.length ? (
                <div className="v3-ws-list">
                  {writes.map((op) => (
                    <article
                      key={op.id}
                      className={`v3-ws-item${selectedWrite?.id === op.id ? " v3-active" : ""}`}
                    >
                      <button
                        type="button"
                        className="v3-ws-item-main"
                        onClick={() => void handleInspectWrite(op)}
                      >
                        <strong>
                          操作 #{op.id} · {op.tool_name}
                        </strong>
                        <small>
                          风险级别：{op.risk} · 创建于 {fmtTime(op.created_at)}
                        </small>
                        <span className="v3-status-badge v3-tone-neutral">
                          {WRITE_STATUS_LABELS[op.status as WriteOperationStatus] ??
                            op.status}
                        </span>
                      </button>
                    </article>
                  ))}
                </div>
              ) : (
                <p className="v3-ws-empty">当前状态下没有写操作记录。</p>
              )}
            </section>

            <section className="v3-ws-card">
              {selectedWrite ? (
                <div className="v3-ws-stack">
                  <header className="v3-ws-head">
                    <div>
                      <p className="v3-eyebrow-dark" style={{ marginBottom: 4 }}>
                        写操作详情 #{selectedWrite.id}
                      </p>
                      <h3>{selectedWrite.tool_name}</h3>
                    </div>
                    <span className="v3-status-badge v3-tone-info">
                      {WRITE_STATUS_LABELS[
                        selectedWrite.status as WriteOperationStatus
                      ] ?? selectedWrite.status}
                    </span>
                  </header>

                  <dl className="v3-dl">
                    <div>
                      <dt>风险级别</dt>
                      <dd>{selectedWrite.risk}</dd>
                    </div>
                    <div>
                      <dt>关联任务</dt>
                      <dd>{selectedWrite.task_id ?? "无"}</dd>
                    </div>
                    <div>
                      <dt>可撤销截止时间</dt>
                      <dd>{fmtTime(selectedWrite.undo_until)}</dd>
                    </div>
                    <div>
                      <dt>错误码</dt>
                      <dd className="v3-mono">{selectedWrite.error_code ?? "无"}</dd>
                    </div>
                  </dl>

                  <SafeJsonBlock
                    label="调用参数（arguments）"
                    value={selectedWrite.arguments}
                  />

                  {selectedWrite.result !== null && (
                    <SafeJsonBlock
                      label="执行结果（result）"
                      value={selectedWrite.result}
                    />
                  )}

                  {selectedWrite.status === "pending_approval" && (
                    <>
                      <label className="v3-field">
                        <span>审批备注（可选）</span>
                        <input
                          className="v3-input"
                          value={writeNotes[selectedWrite.id] || ""}
                          onChange={(e) =>
                            setWriteNotes((prev) => ({
                              ...prev,
                              [selectedWrite.id]: e.target.value,
                            }))
                          }
                          disabled={busy}
                        />
                      </label>
                      <div className="v3-cta-row">
                        <button
                          type="button"
                          className="v3-btn-primary"
                          disabled={busy}
                          onClick={() => void handleApproveWrite(selectedWrite)}
                        >
                          批准执行
                        </button>
                        <button
                          type="button"
                          className="v3-btn-secondary"
                          disabled={busy}
                          onClick={() =>
                            setConfirmWriteAction({
                              kind: "reject",
                              op: selectedWrite,
                            })
                          }
                        >
                          拒绝操作
                        </button>
                      </div>
                    </>
                  )}

                  {selectedWrite.status === "applied" && (
                    <div className="v3-cta-row">
                      <button
                        type="button"
                        className="v3-btn-secondary"
                        disabled={busy}
                        onClick={() =>
                          setConfirmWriteAction({
                            kind: "undo",
                            op: selectedWrite,
                          })
                        }
                      >
                        撤销该写操作
                      </button>
                    </div>
                  )}
                </div>
              ) : (
                <p className="v3-ws-empty">选择左侧一条写操作，查看纯文本参数与审批动作。</p>
              )}
            </section>
          </div>
        )}
      </div>

      <ConfirmDialog
        open={rejectReviewTarget !== null}
        title="确认驳回报告草稿"
        targetLabel={
          rejectReviewTarget
            ? `审核申请 #${rejectReviewTarget.id}（任务 #${rejectReviewTarget.task_id}）`
            : ""
        }
        description="驳回后该报告不会被发布，提问者仅能看到审核未通过状态与你填写的驳回理由。"
        confirmLabel="确认驳回"
        busy={busy}
        onConfirm={handleConfirmRejectReview}
        onCancel={() => setRejectReviewTarget(null)}
      />

      <ConfirmDialog
        open={confirmWriteAction !== null}
        title={
          confirmWriteAction?.kind === "reject"
            ? "确认拒绝写操作"
            : "确认撤销写操作"
        }
        targetLabel={
          confirmWriteAction
            ? `操作 #${confirmWriteAction.op.id}（${confirmWriteAction.op.tool_name}）`
            : ""
        }
        description={
          confirmWriteAction?.kind === "reject"
            ? "拒绝后该平台写操作将不会执行。"
            : "撤销将回滚该次已执行的平台写入（若已超出撤销窗口，后端将返回冲突提示）。"
        }
        confirmLabel={confirmWriteAction?.kind === "reject" ? "确认拒绝" : "确认撤销"}
        busy={busy}
        onConfirm={handleConfirmWriteAction}
        onCancel={() => setConfirmWriteAction(null)}
      />
    </main>
  );
}

function DraftSection({ title, children }: { title: string; children?: ReactNode[] }) {
  return (
    <div style={{ marginTop: 12 }}>
      <strong>{title}</strong>
      {children?.length ? <ul>{children}</ul> : <p className="v3-ws-muted">无</p>}
    </div>
  );
}
