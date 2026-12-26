/** Requests for a budget segment over a member's monthly cap; admins and owners answer (#341). */

import { useCallback, useEffect, useState } from "react";
import { ApiClient, ApiError } from "../api";
import type { BudgetApproval } from "../types";
import { ConfirmDialog } from "./ConfirmDialog";

const timeFormat = new Intl.DateTimeFormat("zh-CN", {
  dateStyle: "medium",
  timeStyle: "short",
});

export function BudgetApprovals({
  api,
  onUnauthorized,
}: {
  api: ApiClient;
  onUnauthorized?: () => void;
}) {
  const [requests, setRequests] = useState<BudgetApproval[] | null>(null);
  const [rejectTarget, setRejectTarget] = useState<BudgetApproval | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const fail = useCallback(
    (reason: unknown) => {
      if (reason instanceof ApiError && reason.status === 401) onUnauthorized?.();
      else setError(reason instanceof Error ? reason.message : "操作失败，请稍后重试。");
    },
    [onUnauthorized],
  );
  const load = useCallback(async () => {
    try {
      setRequests(await api.budgetApprovals());
    } catch (reason) {
      fail(reason);
    }
  }, [api, fail]);

  useEffect(() => {
    void load();
  }, [load]);

  async function answer(request: BudgetApproval, approve: boolean) {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await (approve ? api.approveBudget(request.id) : api.rejectBudget(request.id));
      setNotice(
        approve
          ? `已批准申请 #${request.id}，任务 #${request.task_id} 会接着分析。`
          : `已拒绝申请 #${request.id}，任务 #${request.task_id} 按未完成结束。`,
      );
    } catch (reason) {
      fail(reason);
    } finally {
      setRejectTarget(null);
      setBusy(false);
    }
    // Also after a refusal: someone else may have answered it.
    await load();
  }

  return (
    <section className="v3-ws-stack" aria-label="待批准的追加预算申请">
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
      {requests?.map((request) => (
        <article key={request.id} className="v3-ws-card">
          <header className="v3-ws-head">
            <div>
              <p className="v3-eyebrow-dark" style={{ marginBottom: 4 }}>
                申请 #{request.id} · 任务 #{request.task_id}
              </p>
              <h3>{request.user_name} 申请再用一份预算，最多 ${request.amount}</h3>
              <small className="v3-ws-muted">
                提交于 {timeFormat.format(new Date(request.requested_at))} ·{" "}
                {timeFormat.format(new Date(request.expires_at))} 前有效
              </small>
            </div>
            <span className="v3-status-badge v3-tone-warning">等待批准</span>
          </header>
          <p>
            这份预算超过了申请人本月的额度。批准只对这一次有效，费用记在申请人名下，不会超过公司的上限。
          </p>
          <div className="v3-cta-row" style={{ marginTop: 14 }}>
            <button
              type="button"
              className="v3-btn-primary"
              disabled={busy}
              onClick={() => void answer(request, true)}
            >
              批准追加
            </button>
            <button
              type="button"
              className="v3-btn-secondary"
              disabled={busy}
              onClick={() => setRejectTarget(request)}
            >
              拒绝追加
            </button>
          </div>
        </article>
      ))}
      {requests?.length === 0 && (
        <section className="v3-ws-card">
          <p className="v3-ws-empty">当前没有需要你处理的追加预算申请。</p>
        </section>
      )}
      <ConfirmDialog
        open={rejectTarget !== null}
        title="确认拒绝追加预算"
        targetLabel={
          rejectTarget ? `申请 #${rejectTarget.id}（任务 #${rejectTarget.task_id}）` : ""
        }
        description="拒绝后这次分析按未完成结束，不能再继续。"
        confirmLabel="确认拒绝"
        busy={busy}
        onConfirm={() => (rejectTarget ? answer(rejectTarget, false) : undefined)}
        onCancel={() => setRejectTarget(null)}
      />
    </section>
  );
}
