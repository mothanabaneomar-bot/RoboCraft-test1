# RoboCraft integrated application: local start and recovery (Batch 4B.2, restart and financial-clock corrections).
#
# Start a fresh synthetic workspace (new folder under private\app-workspaces, ignored by git):
#   powershell -NoProfile -ExecutionPolicy Bypass -File tools\start_app.ps1 -New                       # offers case
#   powershell -NoProfile -ExecutionPolicy Bypass -File tools\start_app.ps1 -New -Case opening-cash
#   powershell -NoProfile -ExecutionPolicy Bypass -File tools\start_app.ps1 -New -Case offers -Faults "2,3"
#
# Reopen an existing workspace after Ctrl+C, a crash or a restart of the computer (the path is printed at each start):
#   powershell -NoProfile -ExecutionPolicy Bypass -File tools\start_app.ps1 -Reopen private\app-workspaces\<folder>
#
# Without -New or -Reopen the script starts nothing and lists the most recent workspaces.
#
# Reopening keeps the same store, inputs, tasks, order versions, approvals, audit events and dispatch states; nothing is
# copied or republished. Saved planning work is revalidated under the existing checkpoint rules. A task stopped by a
# provider outage waits for the pharmacist's "resume"; an uncertain dispatch is never re-sent, approved or retried
# automatically. The workspace is checked first (identity, configuration, store, inputs, clock) and locked against a
# second process; a rejected workspace is left unchanged and the script exits with code 2.
# The synthetic financial clock continues across restarts, time while stopped included: the fixtures' inputs expire 20
# hours after the workspace was created, and approval is then refused. Start a new workspace to continue testing.
# Each workspace keeps a durable financial-time record (financial-clock.db) and never goes back before it:
#   - WORKSPACE_CLOCK_BEHIND: the computer clock is more than a minute behind time the workspace already recorded.
#     Correct the computer clock (automatic time), or start a new workspace. Nothing in the workspace was changed.
#   - WORKSPACE_CLOCK_MISSING: the workspace was created before this record existed (before the 10 December 2026
#     clock correction) or the record was removed. Start a new workspace.
# Do not edit, copy over or delete files inside a workspace folder.
#
# Open the printed http://127.0.0.1:<port>/#token=... address in Edge or Chrome. The page removes the token from the
# address bar at once. Ctrl+C stops the application.
#
# Offline only: the controlled provider is a local test double (not Gemini) and delivery goes to the Batch 3 HTTP double,
# so nothing leaves this computer. Live mode (tools\run_app.py --live ...) needs separate owner authorization and is not
# started by this script. No credential is read or stored here.
param(
    [switch]$New,
    [string]$Reopen = "",
    [ValidateSet("offers", "opening-cash", "stress")][string]$Case = "offers",
    [string]$Faults = "",
    [int]$Port = 8766
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) { throw "Python environment not found: $python" }
if ($New -and $Reopen) { Write-Host "Choose -New or -Reopen <workspace>, not both."; exit 2 }
if (-not $New -and -not $Reopen) {
    Write-Host "Choose how to start:"
    Write-Host "  -New [-Case offers|opening-cash|stress]   fresh synthetic workspace"
    Write-Host "  -Reopen <workspace>                       reopen an existing workspace"
    $folder = Join-Path $root "private\app-workspaces"
    $recent = @()
    if (Test-Path $folder) {
        $recent = @(Get-ChildItem -LiteralPath $folder -Directory | Where-Object { Test-Path (Join-Path $_.FullName "workspace.json") } |
            Sort-Object LastWriteTime -Descending | Select-Object -First 5)
    }
    if ($recent.Count) {
        Write-Host "Most recent workspaces:"
        foreach ($w in $recent) { Write-Host ("  " + $w.FullName) }
    }
    exit 2
}
$arguments = @("-B", (Join-Path $root "tools\run_app.py"), "--controlled", "--port", $Port)
if ($New) {
    $arguments += @("--new", "--case", $Case)
} else {
    $arguments += @("--reopen", $Reopen)
    if ($PSBoundParameters.ContainsKey("Case")) { $arguments += @("--case", $Case) }  # must match the workspace
}
if ($Faults) { $arguments += @("--faults", $Faults) }
& $python @arguments
exit $LASTEXITCODE
