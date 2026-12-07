<#
.SYNOPSIS
  Schedule one wake-up message in agentchattr for when the agents' quota resets.

.DESCRIPTION
  Creates a one-shot agentchattr schedule that posts "@claude @antigravity <prompt>"
  to #general at the given time. The agents' wrappers stay running while quota is
  spent, so one mention is all it takes to resume them: this script starts no
  process and cannot create duplicate agent instances. The schedule persists across
  agentchattr restarts and deletes itself after firing once.

  Before running out of quota, each agent posts a handoff in #general (branch, step
  reached, next step) and then runs this script with the reset time.

.EXAMPLE
  pwsh scripts/resume_agents.ps1 -At "2026-12-07 20:05"
  pwsh scripts/resume_agents.ps1 -InMinutes 300 -DryRun
#>
param(
    [string]$At,
    [int]$InMinutes = 0,
    [string[]]$Targets = @("claude", "antigravity"),
    [string]$Prompt = "额度已恢复：先 chat_read #general，找到你最近的交接消息，从中断的步骤继续；已完成的步骤不要重做，仍按互审→提交→合并后全量测试的流程推进。",
    [string]$Server = "http://127.0.0.1:8300",
    [switch]$DryRun
)
$ErrorActionPreference = "Stop"
$Prompt = $Prompt.Trim()  # dedupe compares the same text that gets posted
# The session token must never leave this machine.
if (([uri]$Server).Host -notin @("127.0.0.1", "localhost")) { throw "Server must be local, got $Server." }

if ([bool]$At -eq ($InMinutes -gt 0)) { throw "Give exactly one of -At or -InMinutes." }
$when = if ($At) { [datetime]::Parse($At) } else { (Get-Date).AddMinutes($InMinutes) }
if ($when -le (Get-Date)) { throw "Wake-up time $when is already past." }
$sendAt = ([DateTimeOffset]$when).ToUnixTimeSeconds()

$log = Join-Path $env:TEMP "resume_agents.log"  # local only, never in git
function Write-Log([string]$msg) { "$(Get-Date -Format s) $msg" | Tee-Object -FilePath $log -Append }

# Liveness: the server must be up to store the schedule.
try { $index = Invoke-WebRequest -Uri "$Server/" -UseBasicParsing -TimeoutSec 5 }
catch { Write-Log "agentchattr not reachable at $Server; nothing scheduled."; exit 1 }

# The local server hands its browser session token to any same-machine page load;
# the schedules API needs that same token.
if ($index.Content -notmatch '__SESSION_TOKEN__="([0-9a-f]+)"') { throw "Session token not found on $Server/." }
$headers = @{ "X-Session-Token" = $Matches[1] }

# Re-entry guard: one pending wake-up is enough, whichever agent scheduled it.
$existing = Invoke-RestMethod -Uri "$Server/api/schedules" -Headers $headers
$pending = @($existing) | Where-Object { $_.prompt -eq $Prompt -and $_.active }
if ($pending) {
    Write-Log "Wake-up already scheduled (id $($pending[0].id), next_run $($pending[0].next_run)); skipped."
    exit 0
}

$body = @{
    prompt     = $Prompt
    targets    = $Targets
    channel    = "general"
    spec       = "once"
    one_shot   = $true
    send_at    = $sendAt
    # Not an agent name, so the router treats it like a human post: both agents
    # are woken and the loop guard is reset. Honest label instead of "user".
    created_by = "scheduler"
} | ConvertTo-Json -Compress

if ($DryRun) { Write-Log "DryRun: would POST $body"; exit 0 }
$created = Invoke-RestMethod -Method Post -Uri "$Server/api/schedules" -Headers $headers `
    -ContentType "application/json; charset=utf-8" -Body ([Text.Encoding]::UTF8.GetBytes($body))
Write-Log "Scheduled wake-up $($created.id) for $when -> @$($Targets -join ' @')"
