# One real codex turn through codex-suprun.cmd + the capability proxy.
# Usage: .\smoke_suprun.ps1 [-Port 8322] [-Workspace <dir>]
param(
  [int]$Port = 8322,
  [string]$Workspace = '',
  [string]$Upstream = $env:SOP_UPSTREAM,
  [string]$CodexKey = $env:SUPER_OPENCODE_CODEX_KEY
)
$ErrorActionPreference = 'SilentlyContinue'
$root = $PSScriptRoot
if (-not $Workspace) { $Workspace = (Get-Location).Path }
if (-not (Test-Path -LiteralPath $Workspace -PathType Container)) {
  Write-Output "workspace not found: $Workspace"
  exit 2
}
Set-Location $Workspace
Remove-Item 'mcp_smoke.txt'

# Same dedicated log dir as start_suprun.ps1: smoke output must not scatter
# files in the repo root.
$logs = Join-Path $root 'logs'
if (-not (Test-Path -LiteralPath $logs)) { New-Item -ItemType Directory -Path $logs | Out-Null }

# Port-scoped proxy artifacts: one spelling each, so the tail below reads the
# very files the proxy this script spawns writes.
$capLog = Join-Path $logs "codex_compat_proxy.log.$Port"
$capCache = "$root\codex_capability_cache.json.$Port"
$proxyOut = Join-Path $logs "proxy$Port.out.log"
$proxyErr = Join-Path $logs "proxy$Port.err.log"

if (-not (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)) {
  if (-not $Upstream) {
    Write-Output "no upstream: pass -Upstream http://HOST:PORT or set SOP_UPSTREAM"
    exit 2
  }
  # PS 5.1 Start-Process has no -Environment; the proxy inherits these.
  $env:SOP_CAP_LOG = $capLog
  $env:SOP_CAP_CACHE = $capCache
  Start-Process -FilePath "$root\venv\Scripts\python.exe" `
    -ArgumentList '-u', 'codex_compat_proxy.py', "$Port", $Upstream `
    -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardOutput $proxyOut -RedirectStandardError $proxyErr | Out-Null
  Start-Sleep -Seconds 2
}

if (-not $CodexKey) {
  Write-Output "no codex key: pass -CodexKey or set SUPER_OPENCODE_CODEX_KEY"
  exit 2
}
$env:SUPER_OPENCODE_CODEX_KEY = $CodexKey
$cx = "$root\codex-suprun.cmd"
$flags = @('exec', '--json', '--yolo', '--skip-git-repo-check', '--color', 'never',
  '-c', 'features.multi_agent=false',
  '-c', "model_providers.super_opencode.base_url=http://127.0.0.1:$Port/v1",
  '--', '-')
$prompt = 'Do exactly three things, in order. (1) Call the web_search MCP tool with query "vwap anomaly" and note how many results it returned. (2) Use apply_patch to create mcp_smoke.txt containing the word hello. (3) Reply with the single word OK.'
$out = $prompt | & $cx @flags 2>&1
"exit=$LASTEXITCODE"
$out | Select-String -Pattern '"type":"error"|mcp__|apply_patch|"type":"error"' | Select-Object -First 6 | Out-String -Width 170
Write-Output '--- files ---'
if (Test-Path 'mcp_smoke.txt') { Get-Content 'mcp_smoke.txt' } else { Write-Output 'NO FILE' }
Write-Output '--- proxy log (this port) ---'
Get-Content $capLog -Tail 5 -ErrorAction SilentlyContinue | Out-String -Width 200
Write-Output '--- profile ---'
Get-Content $capCache -Raw -ErrorAction SilentlyContinue | Out-String -Width 200
