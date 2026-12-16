# RoboCraft integrated application with the paid OpenRouter planner (Batch 4C.3). Windows PowerShell 5.1.
#
# PREPARED, NOT RUN. Live OpenRouter usage needs the owner's written authorization after the independent engineering
# review of Batch 4C.3. Running this script spends OpenRouter credit, up to the spending cap given below.
#
# Start a fresh synthetic workspace:
#   powershell -NoProfile -ExecutionPolicy Bypass -File tools\start_openrouter.ps1 -New -Model openai/gpt-oss-120b `
#       -SpendCapUsd 0.30 -RequestCap 120 -Ledger private\openrouter-spend\competition.json -PaidUsageApproved
# Reopen a workspace (the model must be the one the workspace was created with):
#   powershell -NoProfile -ExecutionPolicy Bypass -File tools\start_openrouter.ps1 -Reopen private\app-workspaces\<folder> `
#       -Model openai/gpt-oss-120b -SpendCapUsd 0.30 -RequestCap 120 -Ledger private\openrouter-spend\competition.json `
#       -PaidUsageApproved
#
# The key:
# - The script asks for the OpenRouter key with hidden input (paste with a right-click, then Enter). Never paste the
#   key into Claude, ChatGPT, a file, or a command line.
# - Only its form is checked here: "sk-or-v1-" followed by 64 lowercase hexadecimal characters. When the form is
#   refused, the script names the kind of problem only, never a character of the key. Nothing is sent to check it.
# - The key exists only in this PowerShell process and in the application it starts, as OPENROUTER_API_KEY. It is never
#   printed or written. It is removed from this window when the application stops, also after Ctrl+C or an error.
#
# Spending:
# - The ledger file keeps the cumulative spend and request count across launches. Its caps are fixed when it is first
#   created: a later launch with other caps is refused (LEDGER_CAP_MISMATCH). The application cap cannot exceed 1.50 USD.
# - Before each request the application reserves a conservative upper bound and refuses the request if the cap would
#   be passed. It stops for good, with nothing more sent, on an authentication, credit, key-limit or invalid-request
#   error, or if another model answers.
# - The OpenRouter key's own limit stays a second, independent safeguard. Never top up credit from this flow.
#
# Supplier offers and dispatch stay simulated on this computer in this mode: no Google Sheets, no Gmail.
param(
    [switch]$New,
    [string]$Reopen = "",
    [Parameter(Mandatory = $true)][ValidateSet("openai/gpt-oss-120b", "openai/gpt-5.4-mini")][string]$Model,
    [Parameter(Mandatory = $true)][string]$SpendCapUsd,
    [Parameter(Mandatory = $true)][int]$RequestCap,
    [string]$Ledger = "private\openrouter-spend\ledger.json",
    [ValidateSet("offers", "opening-cash", "stress")][string]$Case = "offers",
    [string]$Workspace = "",
    [int]$Port = 8766,
    [switch]$PaidUsageApproved
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) { throw "Python environment not found: $python" }
if ($New.IsPresent -eq [bool]$Reopen) { Write-Host "Choose -New or -Reopen <workspace>, one of the two."; exit 2 }
if (-not $PaidUsageApproved) {
    Write-Host "Paid OpenRouter usage needs -PaidUsageApproved (the owner's authorization). Nothing was started."
    exit 2
}

function Get-KeyProblem([string]$k) {
    # Names only the kind of problem; never a character of the key.
    if ($k.Length -eq 0) { return "empty" }
    if (-not $k.StartsWith("sk-or-v1-")) { return "length $($k.Length); it does not start with the OpenRouter key prefix" }
    $rest = $k.Substring(9)
    if ($rest.Length -ne 64) { return "length $($k.Length); expected 73 characters in all" }
    if ($rest -cnotmatch '^[0-9a-f]{64}$') { return "length $($k.Length); characters after the prefix are not all lowercase hexadecimal" }
    return $null
}

$arguments = @("-B", (Join-Path $root "tools\run_app.py"), "--openrouter", $Model, "--openrouter-approved",
               "--spend-cap-usd", $SpendCapUsd, "--request-cap", $RequestCap, "--spend-ledger", $Ledger, "--port", $Port)
if ($New) {
    $arguments += @("--new", "--case", $Case)
    if ($Workspace) { $arguments += @("--workspace", $Workspace) }
} else {
    $arguments += @("--reopen", $Reopen)
    if ($PSBoundParameters.ContainsKey("Case")) { $arguments += @("--case", $Case) }  # must match the workspace
}

for ($try = 1; $try -le 3; $try++) {
    $secure = Read-Host -AsSecureString "OpenRouter API key (input is hidden; paste with a right-click, then Enter)"
    $env:OPENROUTER_API_KEY = [System.Net.NetworkCredential]::new("", $secure).Password.Trim()
    Remove-Variable secure
    $problem = Get-KeyProblem $env:OPENROUTER_API_KEY
    if (-not $problem) { Write-Host "Key form accepted locally (nothing was sent)."; break }
    Write-Host "Key form refused locally, nothing was sent: $problem. Try again ($try of 3)."
    Remove-Item Env:OPENROUTER_API_KEY -ErrorAction SilentlyContinue
}
try {
    if (-not $env:OPENROUTER_API_KEY) { Write-Host "No valid key entered. Nothing was started or sent."; exit 2 }
    & $python @arguments
    $code = $LASTEXITCODE
}
finally {
    Remove-Item Env:OPENROUTER_API_KEY -ErrorAction SilentlyContinue
    Write-Host "The key has been removed from this window."
}
exit $code
