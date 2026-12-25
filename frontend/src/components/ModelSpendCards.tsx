/** W4-3: monthly model spend. Both cards stay hidden while the backend switch is off. */

import { useEffect, useState, type FormEvent } from "react";
import type { ApiClient } from "../api";
import type { CompanySpend, ModelSpend } from "../types";

const usd = (value: string) => `$${Number(value).toFixed(2)}`;

/** What a cap's box holds; "20" and "20.000000" are the same cap. */
const boxValue = (cap: string | null) => (cap === null ? "" : Number(cap));

function used(spent: string, cap: string | null): string {
  if (cap === null) return `${usd(spent)}（没有单独限额）`;
  if (Number(cap) === 0) return `${usd(spent)}（不许用）`;
  const near = Number(spent) >= Number(cap) * 0.8;
  return `${usd(spent)} / ${usd(cap)}${near ? "，已用到八成以上" : ""}`;
}

export function MySpendCard({ api }: { api: ApiClient }) {
  const [spend, setSpend] = useState<ModelSpend | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    api.modelSpend().then(setSpend, () => setFailed(true));
  }, [api]);

  if (failed) return <p className="v3-ws-muted">本月模型用量读取失败，请稍后刷新。</p>;
  if (!spend?.enabled) return null;
  return (
    <article className="v3-card">
      <h3>本月模型用量</h3>
      <p>{used(spend.spent, spend.cap)}</p>
    </article>
  );
}

export function CompanySpendCard({
  api,
  onUnauthorized,
}: {
  api: ApiClient;
  onUnauthorized: (reason: unknown) => boolean;
}) {
  const [company, setCompany] = useState<CompanySpend | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  function fail(reason: unknown) {
    if (onUnauthorized(reason)) return;
    setError(reason instanceof Error ? reason.message : "操作失败，请稍后重试。");
  }

  useEffect(() => {
    api.modelSpend().then((spend) => setCompany(spend.company), fail);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [api]);

  /** Sends only the boxes changed here: this page may be older than the caps. */
  async function save(
    event: FormEvent<HTMLFormElement>,
    send: (changed: Record<string, string | null>) => Promise<ModelSpend>,
  ) {
    event.preventDefault();
    const changed = Object.fromEntries(
      [...event.currentTarget.querySelectorAll("input")]
        .filter((box) => box.value !== box.defaultValue)
        .map((box) => [box.name, box.value || null]), // an empty box: no cap
    );
    setError("");
    setNotice("");
    if (Object.keys(changed).length === 0) {
      setNotice("没有改动。");
      return;
    }
    setBusy(true);
    try {
      setCompany((await send(changed)).company);
      setNotice("模型额度已保存。");
    } catch (reason) {
      fail(reason);
    } finally {
      setBusy(false);
    }
  }

  if (!company && !error) return null;
  return (
    <section className="v3-ws-card" aria-label="模型额度">
      <div className="v3-ws-head">
        <div>
          <h3>模型额度（每月，美元）</h3>
          <p className="v3-ws-muted" style={{ margin: "4px 0 0" }}>
            用到上限后，新的模型调用会停下，下个月恢复。留空表示不另设限额，填 0 表示不许用。
          </p>
        </div>
      </div>
      {error && <p className="v3-alert-error" role="alert">{error}</p>}
      {notice && <p className="v3-alert-success" role="status">{notice}</p>}
      {company && (
        <>
          <p>公司本月：{used(company.spent, company.cap)}</p>
          <form
            className="v3-form"
            onSubmit={(event) => void save(event, api.updateCompanyCaps)}
          >
            <label className="v3-field">
              公司上限（最高 {usd(company.highest_cap)}）
              <input
                key={boxValue(company.own_cap)} // a loaded cap replaces what the box showed
                className="v3-input"
                name="company"
                type="number"
                min="0"
                max={company.highest_cap}
                step="0.01"
                disabled={busy}
                defaultValue={boxValue(company.own_cap)}
              />
            </label>
            <label className="v3-field">
              每个成员的默认上限
              <input
                key={boxValue(company.member_cap)}
                className="v3-input"
                name="member"
                type="number"
                min="0"
                step="0.01"
                disabled={busy}
                defaultValue={boxValue(company.member_cap)}
              />
            </label>
            <div>
              <button type="submit" className="v3-btn-primary" disabled={busy}>
                保存公司额度
              </button>
            </div>
          </form>
          <div className="v3-table-wrap">
            <table className="v3-table">
              <thead>
                <tr>
                  <th>成员</th>
                  <th>本月用量</th>
                  <th>单独上限（留空用默认）</th>
                </tr>
              </thead>
              <tbody>
                {company.members.map((member) => (
                  <tr key={member.member_id}>
                    <td>{member.user_name}</td>
                    <td className="v3-tabular">{used(member.spent, member.cap ?? company.member_cap)}</td>
                    <td>
                      <form
                        onSubmit={(event) =>
                          void save(event, ({ cap }) => api.updateMemberCap(member.member_id, cap))
                        }
                      >
                        <input
                          key={boxValue(member.cap)}
                          className="v3-input"
                          name="cap"
                          type="number"
                          min="0"
                          max={company.cap}
                          step="0.01"
                          disabled={busy}
                          aria-label={`${member.user_name} 的单独上限`}
                          defaultValue={boxValue(member.cap)}
                        />
                        <button
                          type="submit"
                          className="v3-btn-secondary"
                          disabled={busy}
                          aria-label={`保存 ${member.user_name} 的上限`}
                        >
                          保存
                        </button>
                      </form>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
    </section>
  );
}
