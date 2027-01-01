# 生产上线、告警值守与密钥轮换手册

> 本手册补齐上线前检查、安全回滚、密钥轮换与紧急止血流程。单机拓扑、备份命令与逐条告警处置请直接查阅 [单机运行 Runbook](../operations/single_node_runbook.md) 与 [告警处理手册](../operations/alert_runbook.md)，避免重复维护。

## 一、上线前检查清单

0. **生产模式和密钥（先做）**：仓库是公开的，代码里的开发默认密钥谁都看得到。
   - `APP_ENV=production` 设在部署机的 shell 或根目录 `.env`。写进 `backend/.env` 无效，会被 `docker-compose.yml` 的默认值 `development` 覆盖；而开发模式用默认签名密钥只打警告、照样启动。
   - 在 `backend/.env` 把 `JWT_SECRET` 和 `TOOL_CONTEXT_SIGNING_KEY` 换成两个不同的长随机值。
   - 在根目录 `.env` 换掉 `ANALYSIS_TASK_CAPACITY_SIGNAL_TOKEN`。

1. **反向代理与安全头自检**：基于 [Nginx 模板](../../ops/deploy/nginx.conf.template) 填入域名与证书路径后，执行：
   ```text
   python backend/scripts/ops/check_nginx_config.py --config ops/deploy/nginx.conf.template
   nginx -t
   ```
   模板只能放在 Nginx 的 `http` 块里（如 `conf.d/`），需要 1.25.1 以上。仓库没有现成的生产前端和 Nginx 容器：前端要先 `npm run build`，把 `dist/` 放到模板里的静态目录；Nginx 要能按服务名访问 `api:8000`。另在 `backend/.env` 的 `TRUSTED_PROXY_CIDRS` 填 Nginx 所在网段，必须写成 JSON 数组，如 `TRUSTED_PROXY_CIDRS=["172.18.0.0/16"]`（网段换成实际值；只填裸网段后端会起不来）。不填限流会把所有用户算成同一个来源。
   确认强制 HTTPS（301）、仅 TLS 1.2/1.3、隐藏版本、`img-src 'self' data:`（防外域图片外泄）、`X-Content-Type-Options: nosniff` 均已就绪。
2. **数据库迁移检查**：确认 Alembic 只有一个 `head`；只执行向前兼容的迁移（先加列/表、再切代码、下个版本再清理旧列）。
3. **备份与恢复演练**：上线前确认已完成最新备份，并可用演练脚本离线校验清单与哈希：
   ```powershell
   $restorePassword = Read-Host "agent_restore password" -AsSecureString
   .\scripts\ops\restore-drill.ps1 -BackupPath "<dump path>" -DatabasePassword $restorePassword -DryRun
   ```
   真实隔离库恢复演练步骤见 [单机运行 Runbook](../operations/single_node_runbook.md)。
4. **容量基线**：在测试/预发环境用 `backend/scripts/ops/load_test_capacity.py` 对 `/health/ready` 等只读接口执行并发压测，记录 P50/P95/P99 与错误率基线（`--mock` 只输出编造的样例数字，用来检查脚本本身，不能当基线）。

## 二、代码回滚（手动，绝不执行 `alembic downgrade`）

应用镜像没有版本号，都是从当前检出目录现场构建的，所以回滚 = 切到旧提交再重新构建。只能在启动这组容器的目录里做，并要先获得值班负责人同意。本节在旧提交里可能不存在，开始前先另存一份。

1. **检查（只读）**：`<target>` 换成上一个正常版本的提交号或标签。
   ```powershell
   git status --porcelain                                  # 必须没有任何输出，有就停下，不要丢弃改动
   git rev-parse HEAD                                      # 记下当前版本，用来切回
   git diff --stat <target> HEAD -- backend/migrations docker-compose.yml backend/.env.example
   ```
   有新迁移时，先确认旧代码能读新表结构。新版本才有的配置名要先从 `backend/.env` 去掉，否则旧代码可能拒绝启动。
2. **切换并构建**：这一步还不会替换正在运行的后端容器；`frontend` 直接读目录里的源码，切换后就变了。
   ```powershell
   git switch --detach <target>
   docker compose build capacity-signal api tools worker report-worker beat metrics-exporter
   ```
   任何一条失败就停下，用 `git switch -` 切回原分支。
3. **替换容器**：`--no-deps` 不能省，否则会运行旧代码的 `migrate`，它认不出数据库里较新的版本号而失败。
   ```powershell
   docker compose up -d --no-deps capacity-signal api tools worker report-worker beat metrics-exporter
   docker compose restart frontend
   ```
4. **确认**：`git rev-parse HEAD` 与 `git rev-parse "<target>^{commit}"` 相同；`.\scripts\ops\status.ps1`（旧版本的这个脚本可能不检查 `tools`）和 `docker compose ps` 里各服务正常。
5. **切回新版本**：`git switch <原分支>`，重复第 2 步的构建和第 3 步。
6. **若迁移本身导致异常**：不要回滚迁移。先 `docker compose stop worker report-worker beat`，再决定前滚修复还是走隔离恢复（[单机运行 Runbook](../operations/single_node_runbook.md)）。

## 三、告警值守速查

告警规则位于 [alerts.yml](../../ops/observability/alerts.yml)，逐条现象与第一步操作统一见 [告警处理手册](../operations/alert_runbook.md)：
- 优先处理 `exporter-down`（否则可能误报 `worker-down`）。
- `unknown-cost-spike` 出现时先查近 1 小时模型超时与租约过期。
- `database-disk-low` 出现时只读排查卷占用，**禁止** `docker ... prune` 或删卷。

## 四、密钥轮换检查步骤

以下键名以 `backend/app/core/config/` 实际声明为准。轮换前先确认回退方案，严禁在日志、PR 或工单中粘贴明文密钥。

改完配置后 `docker compose restart` 不会重新读取，要用 `docker compose up -d --no-deps --force-recreate <服务>`。下表的“后端服务”指 `api tools worker report-worker beat metrics-exporter`。

| 密钥类别 | 配置键名 | 改哪里、重建什么 | 轮换后验证 |
| --- | --- | --- | --- |
| 模型 Provider API Key | `DEEPSEEK_API_KEY`、`MINIMAX_API_KEY`、`OPENAI_API_KEY`、`LITELLM_API_KEY`（只改实际在用的） | `backend/.env`；重建后端服务。新 Key 确认可用后再吊销旧 Key。 | `/health/ready` 不检查模型 Key，需做一次低成本模型调用（会计费，先获批）。 |
| 平台库密码 | `DATABASE_PASSWORD` | 本仓库写死在 `docker-compose.yml`，改 `.env` 无效；数据库里改密码和改 compose 要在同一维护窗口，再重建 `migrate` 之外的后端服务。 | `/health/ready` 返回 200。 |
| 经营库密码 | `BUSINESS_DATABASE_PASSWORD` | 数据库里改密码（账号保持只读）后改 `backend/.env`；重建后端服务。 | `verify-business-readonly.ps1` 通过。 |
| Redis 密码 | `REDIS_PASSWORD` | 根目录 `.env`（只用字母和数字）；重建 `redis` 和后端服务。 | `/health/ready` 返回 200。 |
| 容量信号令牌 | `ANALYSIS_TASK_CAPACITY_SIGNAL_TOKEN` | 根目录 `.env`；重建 `capacity-signal` 和后端服务。 | `agent_db_volume_up` 为 1。 |
| 对象存储凭据 | `INPUT_ARTIFACT_OBJECT_STORAGE_ACCESS_KEY_ID`、`INPUT_ARTIFACT_OBJECT_STORAGE_SECRET_ACCESS_KEY` | 先在对象存储颁发新凭据；改根目录 `.env`；重建后端服务。本地 LocalStack 的凭据写死在 compose 里。 | `/health/ready` 返回 200。 |
| 签名密钥 | `JWT_SECRET`、`TOOL_CONTEXT_SIGNING_KEY` | `backend/.env`；重建后端服务（`worker` 签名、`tools` 验签，必须一起换）。目前只支持单键，需短维护窗口，用户要重新登录。 | 新登录可访问受保护接口，旧令牌失效。 |

### 目标双键平滑轮换流程（供后续支持双键后执行）
1. 签发仍用旧键，验签列表中加入新键（滚动发布）。
2. 确认所有实例加载新键后，将签发键切换为新键，保留旧键继续验签。
3. 等待最长有效期（例如 `jwt_access_token_minutes` / `tool_context_ttl_seconds`）过后，从验签列表移除旧键并重启。

## 五、紧急止血步骤

当出现异常费用飙升、持续 5xx、疑似越权或上游故障时，按顺序止血：
1. **保现场**：不删容器、不删卷、不改经营库数据；记录异常时间窗口、`request_id` 与任务 ID。
2. **控入队**：要立刻停止模型花费：`docker compose stop worker report-worker beat`（已在途的调用可能仍计费）。只想限流：在 `backend/.env` 下调 `ANALYSIS_TASK_GLOBAL_INFLIGHT_LIMIT`，再重建 `api`。
3. **只读保留**：优先保证 `/health/live`、已发布报告读取和审计查询可用。
4. **止损回滚**：若确认由本次发布引入，按本手册第二节执行代码回滚。
5. **复盘与轮换**：若怀疑密钥泄露，立即按第四节轮换对应密钥并在控制台吊销旧凭据。
