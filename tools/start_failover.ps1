# RoboCraft integrated application in failover mode (Batch 4D architecture, Batch 4E budget profiles). PowerShell 5.1.
#
# Gemini 3.5 Flash-Lite (free primary), then GPT-5.4 mini (first paid fallback), then GPT-OSS 120B (secondary backup);
# at most one automatic transition per task. Running this script can spend OpenRouter credit up to the ledger's cap.
#
# Budget profiles (owner-approved, 11 December 2026); each uses its own OpenRouter key and its own ledger:
#   qualification  key OPENROUTER_API_KEY,             ledger private\openrouter-spend\ledger.json,      at most 1.50 USD
#   competition    key OPENROUTER_COMPETITION_API_KEY, ledger private\openrouter-spend\competition.json, at most 3.00 USD
# The competition profile is for the judges' demonstration only, after the owner's go-ahead. A ledger is bound to its
# profile and its caps when it is created; a later launch with another profile or other caps is refused.
#
# Examples:
#   powershell -NoProfile -ExecutionPolicy Bypass -File tools\start_failover.ps1 -New -Profile competition `
#       -SpendCapUsd 3.00 -RequestCap 500 -PaidUsageApproved
#   powershell -NoProfile -ExecutionPolicy Bypass -File tools\start_failover.ps1 -Reopen private\app-workspaces\<folder> `
#       -Profile competition -SpendCapUsd 3.00 -RequestCap 500 -PaidUsageApproved
#
# The keys:
# - The script asks for the Gemini key (free project, no billing) and for the profile's OpenRouter key, each with hidden
#   input (paste with a right-click, then Enter). Never paste a key into Claude, ChatGPT, a file or a command line.
# - Only their form is checked here; nothing is sent to check them. A refused form is described by its kind only.
# - The keys exist only in this PowerShell process and in the application it starts. They are never printed or
#   written, and they are removed from this window when the application stops, also after Ctrl+C or an error.
#
# Supplier offers and dispatch stay simulated on this computer in this mode: no Google Sheets, no Gmail.
param(
    [switch]$New,
    [string]$Reopen = "",
    [Parameter(Mandatory = $true)][ValidateSet("qualification", "competition")][string]$Profile,
    [Parameter(Mandatory = $true)][string]$SpendCapUsd,
    [Parameter(Mandatory = $true)][int]$RequestCap,
    [string]$Ledger = "",
    [ValidateSet("offers", "opening-cash", "stress")][string]$Case = "offers",
    [int]$Port = 8766,
    [switch]$PaidUsageApproved
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) { throw "Python environment not found: $python" }
if ($New.IsPresent -eq [bool]$Reopen) { Write-Host "Choose -New or -Reopen <workspace>, one of the two."; exit 2 }
if (-not $PaidUsageApproved) {
    Write-Host "Paid fallback usage needs -PaidUsageApproved (the owner's authorization). Nothing was started."
    exit 2
}
$keyVar = @{ "qualification" = "OPENROUTER_API_KEY"; "competition" = "OPENROUTER_COMPETITION_API_KEY" }[$Profile]
$otherVar = @{ "qualification" = "OPENROUTER_COMPETITION_API_KEY"; "competition" = "OPENROUTER_API_KEY" }[$Profile]

function Get-OpenRouterKeyProblem([string]$k) {
    # Names only the kind of problem; never a character of the key.
    if ($k.Length -eq 0) { return "empty" }
    if (-not $k.StartsWith("sk-or-v1-")) { return "length $($k.Length); it does not start with the OpenRouter key prefix" }
    $rest = $k.Substring(9)
    if ($rest.Length -ne 64) { return "length $($k.Length); expected 73 characters in all" }
    if ($rest -cnotmatch '^[0-9a-f]{64}$') { return "length $($k.Length); characters after the prefix are not all lowercase hexadecimal" }
    return $null
}

function Get-GeminiKeyProblem([string]$k) {
    if ($k.Length -eq 0) { return "empty" }
    if ($k.Length -gt 512) { return "length $($k.Length); longer than 512 characters" }
    if ($k -cnotmatch '^[A-Za-z0-9._-]+$') { return "length $($k.Length); it contains characters a Gemini key does not have" }
    return $null
}

function Read-Key([string]$prompt, [string]$var, $check) {
    for ($try = 1; $try -le 3; $try++) {
        $secure = Read-Host -AsSecureString $prompt
        $value = [System.Net.NetworkCredential]::new("", $secure).Password.Trim()
        Remove-Variable secure
        $problem = & $check $value
        if (-not $problem) {
            Set-Item -Path "Env:$var" -Value $value
            Remove-Variable value
            Write-Host "Key form accepted locally (nothing was sent)."
            return $true
        }
        Remove-Variable value
        Write-Host "Key form refused locally, nothing was sent: $problem. Try again ($try of 3)."
    }
    return $false
}

$arguments = @("-B", (Join-Path $root "tools\run_app.py"), "--live", "--live-approved", "--free-project-confirmed",
               "--failover", "--openrouter-approved", "--budget-profile", $Profile, "--spend-cap-usd", $SpendCapUsd,
               "--request-cap", $RequestCap, "--port", $Port)
if ($Ledger) { $arguments += @("--spend-ledger", $Ledger) }
if ($New) { $arguments += @("--new", "--case", $Case) }
else {
    $arguments += @("--reopen", $Reopen)
    if ($PSBoundParameters.ContainsKey("Case")) { $arguments += @("--case", $Case) }  # must match the workspace
}

try {
    Remove-Item "Env:$otherVar" -ErrorAction SilentlyContinue  # the other profile's key is never passed on
    $code = 2
    if (-not (Read-Key "Gemini API key, free project (input is hidden; paste with a right-click, then Enter)" "GEMINI_API_KEY" ${function:Get-GeminiKeyProblem})) {
        Write-Host "No valid Gemini key entered. Nothing was started or sent."
    } elseif (-not (Read-Key "OpenRouter $Profile API key (input is hidden; paste with a right-click, then Enter)" $keyVar ${function:Get-OpenRouterKeyProblem})) {
        Write-Host "No valid OpenRouter key entered. Nothing was started or sent."
    } else {
        & $python @arguments
        $code = $LASTEXITCODE
    }
}
finally {
    Remove-Item Env:GEMINI_API_KEY -ErrorAction SilentlyContinue
    Remove-Item "Env:$keyVar" -ErrorAction SilentlyContinue
    Write-Host "The keys have been removed from this window."
}
exit $code
