# 生产上线、告警值守与密钥轮换手册

> 本手册补齐上线前检查、安全回滚、密钥轮换与紧急止血流程。单机拓扑、备份命令与逐条告警处置请直接查阅 [单机运行 Runbook](../operations/single_node_runbook.md) 与 [告警处理手册](../operations/alert_runbook.md)，避免重复维护。

## 一、上线前检查清单

1. **反向代理与安全头自检**：基于 [Nginx 模板](../../ops/deploy/nginx.conf.template) 填入域名与证书路径后，执行：
   ```text
   python backend/scripts/ops/check_nginx_config.py --config ops/deploy/nginx.conf.template
   nginx -t
   ```
   确认强制 HTTPS（301）、仅 TLS 1.2/1.3、隐藏版本、`img-src 'self' data:`（防外域图片外泄）、`X-Content-Type-Options: nosniff` 和 SSE `X-Accel-Buffering: no` 均已就绪。
2. **数据库迁移检查**：确认 Alembic 只有一个 `head`；只执行向前兼容的迁移（先加列/表、再切代码、下个版本再清理旧列）。
3. **备份与恢复演练**：上线前确认已完成最新备份，并可用演练脚本离线校验清单与哈希：
   ```powershell
   .\scripts\ops\restore-drill.ps1 -BackupPath "<dump path>" -DatabasePassword $restorePassword -DryRun
   ```
   真实隔离库恢复演练步骤见 [单机运行 Runbook](../operations/single_node_runbook.md)。
4. **容量基线**：在测试/预发环境用 `backend/scripts/ops/load_test_capacity.py` 对 `/health/ready` 等只读接口执行并发压测，记录 P50/P95/P99 与错误率基线（默认压测前可用 `--mock` 验证脚本输出）。

## 二、安全回滚流程（绝不自动执行有损 `alembic downgrade`）

1. **先演练**：确认目标镜像/Git Tag 后先跑干跑计划：
   ```text
   python backend/scripts/ops/rollback_release.py --target-tag <previous-tag> --dry-run
   ```
   脚本会拒绝包含 `downgrade`、`volume rm`、`dropdb` 等危险动作，也拒绝将 `postgres`、`redis` 等有状态服务纳入重启清单。
2. **获批后执行**：在值班负责人确认数据库表结构与旧代码兼容后，再显式传 `--execute` 切换应用服务（`api`、`worker`、`report-worker`、`beat`、`frontend`），并自动轮询 `/health/ready` 确认返回 HTTP 200 且 `status == "ok"`。
3. **若数据库迁移本身导致异常**：不要自动回滚迁移。先停止 `worker`/`beat` 防止继续写入，根据评估决定是“前滚修复迁移”还是走隔离恢复流程（[单机运行 Runbook](../operations/single_node_runbook.md)）。

## 三、告警值守速查

告警规则位于 [alerts.yml](../../ops/observability/alerts.yml)，逐条现象与第一步操作统一见 [告警处理手册](../operations/alert_runbook.md)：
- 优先处理 `exporter-down`（否则可能误报 `worker-down`）。
- `unknown-cost-spike` 出现时先查近 1 小时模型超时与租约过期。
- `database-disk-low` 出现时只读排查卷占用，**禁止** `docker ... prune` 或删卷。

## 四、密钥轮换检查步骤

以下键名以 `backend/app/core/config/` 实际声明为准。轮换前先确认回退方案，严禁在日志、PR 或工单中粘贴明文密钥。

| 密钥类别 | 配置键名 | 建议轮换方式 | 轮换后验证 |
| --- | --- | --- | --- |
| 模型 Provider API Key | `DEEPSEEK_API_KEY`、`MINIMAX_API_KEY` | 在 Provider 控制台生成新 Key → 更新部署密钥并重启 `api`/`worker`/`report-worker` → 观察调用正常后吊销旧 Key（支持短暂双 Key 并存）。 | 执行一次健康检查与低成本连通性确认，无 401/403 告警。 |
| 平台库 / 经营库密码 | `DATABASE_PASSWORD`、`BUSINESS_DATABASE_PASSWORD` | 在数据库创建/更新新密码（经营库保持只读）→ 滚动更新连接配置与重启服务 → 确认无认证失败后失效旧密码。 | `/health/ready` 返回 200，只读账号校验通过（`verify-business-readonly.ps1`）。 |
| Redis / 容量信号令牌 | `REDIS_PASSWORD`、`ANALYSIS_TASK_CAPACITY_SIGNAL_TOKEN` | 低峰期同步更新服务端与客户端密钥（`capacity-signal` 与 `api`/`worker`），重启受影响容器。 | `/health/ready` 返回 200，`agent_db_volume_up` 为 1。 |
| 对象存储凭据 | `INPUT_ARTIFACT_OBJECT_STORAGE_ACCESS_KEY_ID`、`INPUT_ARTIFACT_OBJECT_STORAGE_SECRET_ACCESS_KEY` | 在对象存储先颁发新凭据 → 更新服务密钥并重启 → 确认读写正常后撤销旧凭据。 | `/health/ready` 返回 200。 |
| 签名密钥（JWT / 工具上下文） | `JWT_SECRET`、`TOOL_CONTEXT_SIGNING_KEY` | **现状说明**：当前代码（`backend/app/core/config/security.py`）仅支持**单键**，尚未内置“新键签发 + 新旧双键验签”逻辑。若需零中断平滑轮换，须先在应用层补充双键验签列表；在单键现状下，应安排短维护窗口轮换并通知用户重新登录（同时等待在途工具上下文过期，默认 `tool_context_ttl_seconds=60`）。 | 新签发 JWT 可正常访问受保护接口，旧会话按预期失效。 |

### 目标双键平滑轮换流程（供后续支持双键后执行）
1. 签发仍用旧键，验签列表中加入新键（滚动发布）。
2. 确认所有实例加载新键后，将签发键切换为新键，保留旧键继续验签。
3. 等待最长有效期（例如 `jwt_access_token_minutes` / `tool_context_ttl_seconds`）过后，从验签列表移除旧键并重启。

## 五、紧急止血步骤

当出现异常费用飙升、持续 5xx、疑似越权或上游故障时，按顺序止血：
1. **保现场**：不删容器、不删卷、不改经营库数据；记录异常时间窗口、`request_id` 与任务 ID。
2. **控入队**：收紧准入限额（如将 `ANALYSIS_TASK_GLOBAL_INFLIGHT_LIMIT` 下调或临时停止 `beat` / 新分析提交），避免队列和模型账单继续放大。
3. **只读保留**：优先保证 `/health/live`、已发布报告读取和审计查询可用。
4. **止损回滚**：若确认由本次发布引入，按本手册第二节执行代码回滚（`rollback_release.py`）。
5. **复盘与轮换**：若怀疑密钥泄露，立即按第四节轮换对应密钥并在控制台吊销旧凭据。
