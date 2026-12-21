/** Batch 5: v3 Company Data Sources & Schema Snapshots page (#/company/data, owner/admin). */

import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type FormEvent,
} from "react";
import { ApiClient, ApiError } from "../api";
import { ModuleBanner } from "../components/AppShell";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { SafeJsonBlock } from "./ApprovalsCenterPage";
import type { DataConnection, DataSource, Snapshot } from "../types";

export interface CatalogColumn {
  name: string;
  type: string;
  nullable: boolean;
  /** N-13: open for analysis; a column without the flag (older snapshot) is open. */
  exposed: boolean;
}

export interface CatalogTableSummary {
  name: string;
  columns: CatalogColumn[];
}

export interface CatalogSummary {
  schema: string | null;
  dialect: string | null;
  tableCount: number;
  columnCount: number;
  joinsCount: number;
  tables: CatalogTableSummary[];
}

function errMsg(reason: unknown): string {
  return reason instanceof Error ? reason.message : "操作失败，请稍后重试。";
}

function isAbortError(reason: unknown): boolean {
  return (
    (reason instanceof DOMException && reason.name === "AbortError") ||
    (reason instanceof Error && reason.name === "AbortError")
  );
}

function fmtTime(value?: string | null): string {
  return value
    ? new Intl.DateTimeFormat("zh-CN", {
        dateStyle: "medium",
        timeStyle: "short",
      }).format(new Date(value))
    : "未记录";
}

function sourceStatusText(status: string): string {
  return (
    (
      {
        ready: "可用",
        pending: "待发现",
        discovery_failed: "发现失败",
      } as Record<string, string>
    )[status] ?? status
  );
}

function sourceBadgeClass(status: string): string {
  if (status === "ready") return "v3-ws-badge v3-ws-badge-ok";
  if (status === "discovery_failed") return "v3-ws-badge v3-ws-badge-err";
  return "v3-ws-badge v3-ws-badge-warn";
}

export function formatSnapshotTarget(
  snapshot: Snapshot,
  sourceName: string,
): string {
  return `快照 #${snapshot.id} · 指纹 ${snapshot.fingerprint.slice(0, 12)} · ${fmtTime(snapshot.created_at)} · ${sourceName}`;
}

/** Parse catalog object into table/column counts and per-table column metadata. */
export function parseCatalogSummary(
  catalog: Record<string, unknown> | null | undefined,
): CatalogSummary {
  if (!catalog || typeof catalog !== "object" || Array.isArray(catalog)) {
    return {
      schema: null,
      dialect: null,
      tableCount: 0,
      columnCount: 0,
      joinsCount: 0,
      tables: [],
    };
  }
  const schema = typeof catalog.schema === "string" ? catalog.schema : null;
  const dialect = typeof catalog.dialect === "string" ? catalog.dialect : null;
  const joinsCount = Array.isArray(catalog.joins) ? catalog.joins.length : 0;
  const rawTables = catalog.tables;
  const tables: CatalogTableSummary[] = [];

  if (rawTables && typeof rawTables === "object" && !Array.isArray(rawTables)) {
    for (const [tableName, rawCols] of Object.entries(
      rawTables as Record<string, unknown>,
    ).sort(([a], [b]) => a.localeCompare(b))) {
      const columns: CatalogColumn[] = [];
      if (Array.isArray(rawCols)) {
        for (const item of rawCols) {
          if (item && typeof item === "object") {
            const col = item as Record<string, unknown>;
            columns.push({
              name: typeof col.name === "string" ? col.name : String(col.name ?? ""),
              type: typeof col.type === "string" ? col.type : "unknown",
              nullable: Boolean(col.nullable),
              exposed: col.exposed !== false,
            });
          }
        }
      }
      tables.push({ name: tableName, columns });
    }
  }

  const columnCount = tables.reduce((sum, t) => sum + t.columns.length, 0);
  return {
    schema,
    dialect,
    tableCount: tables.length,
    columnCount,
    joinsCount,
    tables,
  };
}

export function DataSourcesPage({
  api,
  sources,
  refresh,
  onUnauthorized,
}: {
  api: ApiClient;
  sources: DataSource[];
  refresh: () => Promise<void>;
  onUnauthorized?: () => void;
}) {
  const [selectedId, setSelectedId] = useState<number | null>(
    sources[0]?.id ?? null,
  );
  const [snapshots, setSnapshots] = useState<Snapshot[]>([]);
  const [snapshotsLoading, setSnapshotsLoading] = useState(false);
  const [inspectedSnapshotId, setInspectedSnapshotId] = useState<number | null>(
    null,
  );
  const [expandedTables, setExpandedTables] = useState<Set<string>>(
    () => new Set(),
  );

  const [discovering, setDiscovering] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const [confirmActivate, setConfirmActivate] = useState<Snapshot | null>(null);

  const [showCreate, setShowCreate] = useState(false);
  const [connections, setConnections] = useState<DataConnection[]>([]);
  const [connectionsLoading, setConnectionsLoading] = useState(false);
  const [createName, setCreateName] = useState("");
  const [createConnectionId, setCreateConnectionId] = useState("");
  const [createError, setCreateError] = useState("");

  const discoverAbortRef = useRef<AbortController | null>(null);
  const snapshotsAbortRef = useRef<AbortController | null>(null);
  const createModalRef = useRef<HTMLFormElement | null>(null);
  const createTriggerRef = useRef<HTMLElement | null>(null);

  const selected = useMemo(
    () => sources.find((s) => s.id === selectedId) ?? sources[0] ?? null,
    [sources, selectedId],
  );

  useEffect(() => {
    if (selected && selected.id !== selectedId) {
      setSelectedId(selected.id);
    } else if (!selected && selectedId !== null) {
      setSelectedId(null);
    }
  }, [selected, selectedId]);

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

  const loadSnapshots = useCallback(
    async (sourceId: number, preferSnapshotId?: number | null) => {
      snapshotsAbortRef.current?.abort();
      const controller = new AbortController();
      snapshotsAbortRef.current = controller;
      setSnapshotsLoading(true);
      try {
        const list = await api.snapshots(sourceId, controller.signal);
        if (controller.signal.aborted) return;
        setSnapshots(list);
        setInspectedSnapshotId((current) => {
          if (preferSnapshotId && list.some((s) => s.id === preferSnapshotId)) {
            return preferSnapshotId;
          }
          if (current && list.some((s) => s.id === current)) {
            return current;
          }
          return list[0]?.id ?? null;
        });
      } catch (reason) {
        if (controller.signal.aborted || isAbortError(reason)) return;
        if (handleAuth(reason)) return;
        setError(errMsg(reason));
      } finally {
        if (snapshotsAbortRef.current === controller) {
          setSnapshotsLoading(false);
        }
      }
    },
    [api, handleAuth],
  );

  // Abort in-flight discovery & snapshot requests when switching data sources or unmounting.
  useEffect(() => {
    discoverAbortRef.current?.abort();
    discoverAbortRef.current = null;
    setDiscovering(false);
    setExpandedTables(new Set());
    if (!selected) {
      setSnapshots([]);
      setInspectedSnapshotId(null);
      return;
    }
    void loadSnapshots(selected.id, selected.active_schema_snapshot_id);
    return () => {
      discoverAbortRef.current?.abort();
      discoverAbortRef.current = null;
      snapshotsAbortRef.current?.abort();
      snapshotsAbortRef.current = null;
    };
  }, [selected?.id, loadSnapshots]);

  // Load platform connections and manage focus when opening the create dialog.
  useEffect(() => {
    if (!showCreate) return;
    createTriggerRef.current = document.activeElement as HTMLElement | null;
    createModalRef.current?.querySelector<HTMLElement>("input, button")?.focus();
    const controller = new AbortController();
    setConnectionsLoading(true);
    setCreateError("");
    void api
      .dataConnections(controller.signal)
      .then((list) => {
        if (!controller.signal.aborted) setConnections(list);
      })
      .catch((reason) => {
        if (controller.signal.aborted || isAbortError(reason)) return;
        if (handleAuth(reason)) return;
        setCreateError(errMsg(reason));
      })
      .finally(() => {
        if (!controller.signal.aborted) setConnectionsLoading(false);
      });

    return () => {
      controller.abort();
      createTriggerRef.current?.focus?.();
    };
  }, [showCreate, api, handleAuth]);

  useEffect(() => {
    if (!showCreate) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !busy) {
        event.preventDefault();
        setShowCreate(false);
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [showCreate, busy]);

  const activeConnections = useMemo(
    () => connections.filter((c) => c.status === "active"),
    [connections],
  );

  const inspectedSnapshot = useMemo(
    () =>
      snapshots.find((s) => s.id === inspectedSnapshotId) ??
      snapshots.find((s) => s.id === selected?.active_schema_snapshot_id) ??
      snapshots[0] ??
      null,
    [snapshots, inspectedSnapshotId, selected?.active_schema_snapshot_id],
  );

  const catalogSummary = useMemo(
    () => parseCatalogSummary(inspectedSnapshot?.catalog),
    [inspectedSnapshot],
  );
  // N-13: unsaved "open for analysis" changes, keyed "table.column".
  const [exposureEdits, setExposureEdits] = useState<Map<string, boolean>>(
    () => new Map(),
  );
  useEffect(() => setExposureEdits(new Map()), [inspectedSnapshot?.id]);
  const isExposed = (table: string, col: CatalogColumn) =>
    exposureEdits.get(`${table}.${col.name}`) ?? col.exposed;

  async function handleSaveExposure() {
    if (!selected || !inspectedSnapshot || busy) return;
    const open: Record<string, string[]> = {};
    for (const table of catalogSummary.tables) {
      const names = table.columns.filter((c) => isExposed(table.name, c)).map((c) => c.name);
      if (names.length) open[table.name] = names;
    }
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const saved = await api.setSnapshotExposure(selected.id, inspectedSnapshot.id, open);
      setSnapshots((prev) => prev.map((s) => (s.id === saved.id ? saved : s)));
      setExposureEdits(new Map());
      setNotice(`快照 #${saved.id} 的开放设置已保存，未开放的列不能再被分析查询。`);
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  function selectSource(source: DataSource) {
    if (source.id === selected?.id) return;
    discoverAbortRef.current?.abort();
    discoverAbortRef.current = null;
    setDiscovering(false);
    setError("");
    setNotice("");
    setInspectedSnapshotId(source.active_schema_snapshot_id);
    setSelectedId(source.id);
  }

  function toggleTable(tableName: string) {
    setExpandedTables((prev) => {
      const next = new Set(prev);
      if (next.has(tableName)) next.delete(tableName);
      else next.add(tableName);
      return next;
    });
  }

  async function handleDiscover() {
    if (!selected || discovering || busy) return;
    discoverAbortRef.current?.abort();
    const controller = new AbortController();
    discoverAbortRef.current = controller;
    setDiscovering(true);
    setError("");
    setNotice("");
    try {
      const created = await api.discover(selected.id, controller.signal);
      if (controller.signal.aborted) return;
      await refresh();
      if (controller.signal.aborted) return;
      await loadSnapshots(selected.id, created.id);
      setExpandedTables(new Set());
      setNotice(`已发现并启用快照 #${created.id}。`);
    } catch (reason) {
      if (controller.signal.aborted || isAbortError(reason)) return;
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
      void refresh().catch((refreshReason) => {
        handleAuth(refreshReason);
      });
    } finally {
      if (discoverAbortRef.current === controller) {
        discoverAbortRef.current = null;
        setDiscovering(false);
      }
    }
  }

  async function handleConfirmActivate() {
    if (!selected || !confirmActivate) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const activated = await api.activateSnapshot(
        selected.id,
        confirmActivate.id,
      );
      setConfirmActivate(null);
      await refresh();
      await loadSnapshots(selected.id, activated.id);
      setNotice(`已将快照 #${activated.id} 设为当前启用契约。`);
    } catch (reason) {
      if (handleAuth(reason)) return;
      setError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  async function handleCreateSource(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const trimmedName = createName.trim();
    if (!trimmedName || !createConnectionId) {
      setCreateError("请填写数据源名称并选择可用的平台连接。");
      return;
    }
    setBusy(true);
    setCreateError("");
    setError("");
    setNotice("");
    try {
      const created = await api.createDataSource({
        name: trimmedName,
        connection_id: Number(createConnectionId),
      });
      setShowCreate(false);
      setCreateName("");
      setCreateConnectionId("");
      await refresh();
      setSelectedId(created.id);
      setNotice(`已添加只读数据源“${created.name}”，请点击“发现新快照”同步表结构。`);
    } catch (reason) {
      if (handleAuth(reason)) return;
      setCreateError(errMsg(reason));
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <ModuleBanner
        eyebrow="公司治理"
        title="数据源与契约"
        subtitle="管理只读经营数据库连接与已启用表结构契约快照。"
        action={
          <button
            type="button"
            className="v3-btn-white"
            disabled={busy || discovering}
            onClick={() => {
              setCreateName("");
              setCreateConnectionId("");
              setCreateError("");
              setShowCreate(true);
            }}
          >
            添加只读数据源
            <span className="v3-btn-white-arrow" aria-hidden="true">
              +
            </span>
          </button>
        }
      />

      <main className="v3-ws-container">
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

        <div className="v3-ws-split">
          <section className="v3-ws-card" aria-label="数据源列表">
            <div className="v3-ws-head">
              <h3>当前公司的数据源</h3>
              <span className="v3-ws-muted v3-tabular">共 {sources.length} 个</span>
            </div>
            {sources.length > 0 ? (
              <div className="v3-ws-list">
                {sources.map((source) => (
                  <article
                    key={source.id}
                    className={
                      source.id === selected?.id
                        ? "v3-ws-item v3-active"
                        : "v3-ws-item"
                    }
                  >
                    <button
                      type="button"
                      className="v3-ws-item-main"
                      onClick={() => selectSource(source)}
                    >
                      <div className="v3-ws-head" style={{ width: "100%", marginBottom: 0 }}>
                        <strong>{source.name}</strong>
                        <span className={sourceBadgeClass(source.status)}>
                          {sourceStatusText(source.status)}
                        </span>
                      </div>
                      <small>
                        {source.dialect} · {source.connection_name ?? "未绑定平台连接"}
                      </small>
                      {source.active_schema_snapshot_id !== null && (
                        <small className="v3-tabular">
                          当前启用：快照 #{source.active_schema_snapshot_id}
                        </small>
                      )}
                    </button>
                  </article>
                ))}
              </div>
            ) : (
              <p className="v3-ws-empty">
                尚未配置数据源。点击右上角“添加只读数据源”，从平台已登记的连接中选择绑定。
              </p>
            )}
          </section>

          <section className="v3-ws-stack" aria-label="数据源详情与契约快照">
            {selected ? (
              <>
                <article className="v3-ws-card">
                  <div className="v3-ws-head">
                    <div>
                      <p className="v3-eyebrow-dark" style={{ marginBottom: 4 }}>
                        数据源 #{selected.id}
                      </p>
                      <h3>{selected.name}</h3>
                    </div>
                    <span className={sourceBadgeClass(selected.status)}>
                      {sourceStatusText(selected.status)}
                    </span>
                  </div>

                  <dl className="v3-dl" style={{ marginTop: 14 }}>
                    <div>
                      <dt>数据库方言</dt>
                      <dd>{selected.dialect}</dd>
                    </div>
                    <div>
                      <dt>平台连接</dt>
                      <dd>{selected.connection_name ?? "未绑定平台连接"}</dd>
                    </div>
                    <div>
                      <dt>当前启用快照</dt>
                      <dd className="v3-tabular">
                        {selected.active_schema_snapshot_id !== null
                          ? `快照 #${selected.active_schema_snapshot_id}`
                          : "尚未启用快照"}
                      </dd>
                    </div>
                    <div>
                      <dt>连接权限</dt>
                      <dd>仅只读查询</dd>
                    </div>
                  </dl>

                  {selected.last_error && (
                    <p
                      className="v3-alert-error"
                      role="alert"
                      style={{ marginTop: 14 }}
                    >
                      最近一次发现失败：{selected.last_error}
                    </p>
                  )}
                </article>

                <article className="v3-ws-card">
                  <div className="v3-ws-head">
                    <div>
                      <h3>契约快照</h3>
                      <p className="v3-ws-muted" style={{ margin: "4px 0 0" }}>
                        系统仅允许在已启用的快照表结构范围内生成与执行只读查询。
                      </p>
                    </div>
                    <button
                      type="button"
                      className="v3-btn-primary"
                      disabled={discovering || busy}
                      onClick={() => void handleDiscover()}
                    >
                      {discovering ? "正在连接数据源…" : "发现新快照"}
                    </button>
                  </div>

                  {snapshotsLoading ? (
                    <p className="v3-ws-empty">正在加载契约快照…</p>
                  ) : snapshots.length > 0 ? (
                    <div className="v3-ws-list">
                      {snapshots.map((snapshot) => {
                        const isActive =
                          snapshot.id === selected.active_schema_snapshot_id;
                        const isInspected = snapshot.id === inspectedSnapshot?.id;
                        return (
                          <article
                            key={snapshot.id}
                            className={
                              isInspected ? "v3-ws-item v3-active" : "v3-ws-item"
                            }
                          >
                            <div className="v3-ws-head" style={{ marginBottom: 6 }}>
                              <div>
                                <strong className="v3-tabular">
                                  快照 #{snapshot.id}
                                </strong>{" "}
                                {isActive && (
                                  <span className="v3-ws-badge v3-ws-badge-ok">
                                    当前启用
                                  </span>
                                )}
                              </div>
                              <div className="v3-cta-row">
                                <button
                                  type="button"
                                  className="v3-btn-secondary"
                                  style={{ padding: "6px 14px", fontSize: 13 }}
                                  onClick={() => {
                                    setInspectedSnapshotId(snapshot.id);
                                    setExpandedTables(new Set());
                                  }}
                                >
                                  {isInspected ? "正在查看" : "查看表结构"}
                                </button>
                                <button
                                  type="button"
                                  className="v3-btn-primary"
                                  style={{ padding: "6px 14px", fontSize: 13 }}
                                  disabled={isActive || busy || discovering}
                                  onClick={() => setConfirmActivate(snapshot)}
                                >
                                  {isActive ? "已启用" : "设为启用快照"}
                                </button>
                              </div>
                            </div>
                            <p className="v3-ws-muted v3-tabular" style={{ margin: 0 }}>
                              指纹{" "}
                              <code className="v3-mono">
                                {snapshot.fingerprint.slice(0, 12)}
                              </code>{" "}
                              · 发现于 {fmtTime(snapshot.created_at)} · 发现人 #
                              {snapshot.discovered_by_user_id}
                            </p>
                          </article>
                        );
                      })}
                    </div>
                  ) : (
                    <p className="v3-ws-empty">
                      当前数据源还没有契约快照。请点击“发现新快照”连接只读库读取表结构。
                    </p>
                  )}
                </article>

                {inspectedSnapshot && (
                  <article className="v3-ws-card" aria-label="契约表结构摘要">
                    <div className="v3-ws-head">
                      <div>
                        <h3 className="v3-tabular">
                          快照 #{inspectedSnapshot.id} 表结构摘要
                        </h3>
                        <p className="v3-ws-muted v3-tabular" style={{ margin: "4px 0 0" }}>
                          共 {catalogSummary.tableCount} 张表 ·{" "}
                          {catalogSummary.columnCount} 列
                          {catalogSummary.schema
                            ? ` · Schema: ${catalogSummary.schema}`
                            : ""}
                          {catalogSummary.joinsCount > 0
                            ? ` · 外键关联 ${catalogSummary.joinsCount} 条`
                            : ""}
                        </p>
                      </div>
                      <span className="v3-ws-muted v3-mono">
                        指纹 {inspectedSnapshot.fingerprint.slice(0, 12)}
                      </span>
                    </div>

                    {catalogSummary.tables.length > 0 && (
                      <p className="v3-ws-muted" style={{ margin: "8px 0" }}>
                        只有勾选“开放给分析”的列能被问答查询；个人信息和账号凭据列默认不开放，凭据列不能开放。
                        {exposureEdits.size > 0 && (
                          <button
                            type="button"
                            className="v3-btn-primary"
                            style={{ marginLeft: 12 }}
                            disabled={busy}
                            onClick={() => void handleSaveExposure()}
                          >
                            保存开放设置
                          </button>
                        )}
                      </p>
                    )}
                    {catalogSummary.tables.length > 0 ? (
                      <div className="v3-ws-list">
                        {catalogSummary.tables.map((table) => {
                          const isOpen = expandedTables.has(table.name);
                          return (
                            <div
                              key={table.name}
                              className="v3-ws-catalog-table"
                            >
                              <button
                                type="button"
                                className="v3-ws-catalog-toggle"
                                aria-expanded={isOpen}
                                onClick={() => toggleTable(table.name)}
                              >
                                <strong className="v3-mono">{table.name}</strong>
                                <span className="v3-ws-muted v3-tabular">
                                  {table.columns.length} 列 · 开放{" "}
                                  {table.columns.filter((c) => isExposed(table.name, c)).length}{" "}
                                  · {isOpen ? "收起" : "展开列"}
                                </span>
                              </button>
                              {isOpen && (
                                <ul className="v3-ws-catalog-cols">
                                  {table.columns.map((col) => (
                                    <li
                                      key={col.name}
                                      className="v3-ws-catalog-col"
                                    >
                                      <code className="v3-mono">{col.name}</code>
                                      <span className="v3-ws-muted">
                                        {col.type} ·{" "}
                                        {col.nullable ? "可空" : "非空"}
                                      </span>
                                      <label className="v3-ws-muted">
                                        <input
                                          type="checkbox"
                                          aria-label={`开放给分析：${table.name}.${col.name}`}
                                          checked={isExposed(table.name, col)}
                                          disabled={busy}
                                          onChange={(event) => {
                                            const key = `${table.name}.${col.name}`;
                                            const checked = event.target.checked;
                                            setExposureEdits((prev) => new Map(prev).set(key, checked));
                                          }}
                                        />{" "}
                                        开放给分析
                                      </label>
                                    </li>
                                  ))}
                                </ul>
                              )}
                            </div>
                          );
                        })}
                      </div>
                    ) : (
                      <p className="v3-ws-empty">
                        该快照中暂无可展示的数据表目录。
                      </p>
                    )}

                    <details className="v3-details">
                      <summary>查看原始契约 JSON</summary>
                      <div style={{ marginTop: 12 }}>
                        <SafeJsonBlock
                          label={`快照 #${inspectedSnapshot.id} 原始 catalog`}
                          value={inspectedSnapshot.catalog}
                        />
                      </div>
                    </details>
                  </article>
                )}
              </>
            ) : (
              <article className="v3-ws-card">
                <p className="v3-ws-empty">
                  请从左侧选择一个数据源，查看其平台连接与表结构契约快照。
                </p>
              </article>
            )}
          </section>
        </div>
      </main>

      <ConfirmDialog
        open={confirmActivate !== null && selected !== null}
        title="确认切换启用快照"
        targetLabel={
          confirmActivate && selected
            ? formatSnapshotTarget(confirmActivate, selected.name)
            : ""
        }
        description="启用后，本公司基于该数据源的新分析任务将以此快照的表结构作为查询边界。"
        confirmLabel="确认启用"
        danger={false}
        busy={busy}
        onConfirm={() => void handleConfirmActivate()}
        onCancel={() => setConfirmActivate(null)}
      />

      {showCreate && (
        <div
          className="v3-modal-backdrop"
          onClick={(e) => {
            if (e.target === e.currentTarget && !busy) setShowCreate(false);
          }}
        >
          <form
            ref={createModalRef}
            className="v3-modal-card v3-form"
            role="dialog"
            aria-modal="true"
            aria-labelledby="v3-create-ds-title"
            onSubmit={(e) => void handleCreateSource(e)}
          >
            <div className="v3-ws-head" style={{ marginBottom: 0 }}>
              <div>
                <p className="v3-eyebrow-dark" style={{ marginBottom: 4 }}>
                  管理员操作
                </p>
                <h3 id="v3-create-ds-title" className="v3-modal-title" style={{ margin: 0 }}>
                  添加只读数据源
                </h3>
              </div>
              <button
                type="button"
                className="v3-btn-secondary"
                disabled={busy}
                onClick={() => setShowCreate(false)}
              >
                关闭
              </button>
            </div>

            <p className="v3-ws-muted" style={{ margin: 0 }}>
              数据库连接地址与凭证由平台运维统一登记管理，此处仅能从本公司已启用的平台连接中选择绑定。
            </p>

            {createError && (
              <p className="v3-alert-error" role="alert">
                {createError}
              </p>
            )}

            <label className="v3-field">
              数据源名称
              <input
                className="v3-input"
                required
                maxLength={255}
                disabled={busy}
                placeholder="例如：华东销售只读库"
                value={createName}
                onChange={(e) => setCreateName(e.target.value)}
              />
            </label>

            <label className="v3-field">
              平台连接
              <select
                className="v3-select"
                required
                disabled={busy || connectionsLoading || activeConnections.length === 0}
                value={createConnectionId}
                onChange={(e) => setCreateConnectionId(e.target.value)}
              >
                <option value="">
                  {connectionsLoading ? "正在读取平台连接…" : "请选择可用连接"}
                </option>
                {activeConnections.map((conn) => (
                  <option key={conn.id} value={conn.id}>
                    {conn.name}
                  </option>
                ))}
              </select>
            </label>

            {!connectionsLoading && activeConnections.length === 0 && (
              <p className="v3-ws-empty">
                本公司当前没有可用的平台连接，请联系平台运维登记并启用后再添加数据源。
              </p>
            )}

            <div className="v3-modal-actions">
              <button
                type="button"
                className="v3-btn-secondary"
                disabled={busy}
                onClick={() => setShowCreate(false)}
              >
                取消
              </button>
              <button
                type="submit"
                className="v3-btn-primary"
                disabled={busy || connectionsLoading || activeConnections.length === 0}
              >
                {busy ? "正在创建…" : "创建数据源"}
              </button>
            </div>
          </form>
        </div>
      )}
    </>
  );
}
