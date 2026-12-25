# Windows 版上线冒烟检查（等价于 scripts/smoke.sh）
#
# 用法：
#   powershell -ExecutionPolicy Bypass -File scripts\smoke.ps1
#   powershell ... -File scripts\smoke.ps1 -BaseUrl https://localhost:8443 -AdminUser admin
#
# 默认访问 https://localhost:8443（自签证书，脚本用 curl -k 跳过校验）；
# 管理员口令从 .env.production 的 SEED_ADMIN_PASSWORD 读取，也可用 -AdminPassword 覆盖。

param(
    [string]$BaseUrl = "https://localhost:8443",
    [string]$AdminUser = "admin",
    [string]$AdminPassword = "",
    [string]$EnvFile = ".env.production"
)

$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)

function Get-EnvValue([string]$key) {
    if (-not (Test-Path $EnvFile)) { return "" }
    $line = Get-Content $EnvFile | Where-Object { $_ -match "^$key=" } | Select-Object -First 1
    if (-not $line) { return "" }
    return ($line -replace "^$key=", "").Trim()
}

if (-not $AdminPassword) { $AdminPassword = Get-EnvValue "SEED_ADMIN_PASSWORD" }
if (-not $AdminPassword) { throw "未提供管理员口令：用 -AdminPassword 传入，或在 $EnvFile 中设置 SEED_ADMIN_PASSWORD" }

function Ok([string]$msg) { Write-Host "[OK]   $msg" -ForegroundColor Green }
function Fail([string]$msg) { Write-Host "[FAIL] $msg" -ForegroundColor Red; exit 1 }

Write-Host "== 冒烟检查 $BaseUrl =="

# 1) 探活
$live = (curl.exe -s -k --max-time 10 "$BaseUrl/health/live") -join ""
if ($LASTEXITCODE -ne 0 -or $live -notmatch '"status":\s*"alive"') { Fail "/health/live 异常：$live" }
Ok "/health/live"

$ready = (curl.exe -s -k --max-time 20 "$BaseUrl/health/ready") -join ""
if ($LASTEXITCODE -ne 0 -or $ready -notmatch '"status":\s*"ready"') { Fail "/health/ready 未就绪：$ready" }
Ok "/health/ready 依赖全部正常"

# 2) 首页（同域反代与静态托管）
$page = (curl.exe -s -k --max-time 10 "$BaseUrl/") -join ""
if ($LASTEXITCODE -ne 0 -or $page -notmatch 'id="root"') { Fail "前端首页异常" }
Ok "前端首页可访问"

# 3) 登录
$loginBody = Join-Path $env:TEMP "multirag-smoke-login.json"
[IO.File]::WriteAllText($loginBody, (@{ username = $AdminUser; password = $AdminPassword } | ConvertTo-Json), (New-Object System.Text.UTF8Encoding($false)))
$login = curl.exe -s -k --max-time 15 -X POST "$BaseUrl/api/auth/login" -H "Content-Type: application/json" --data-binary "@$loginBody"
if ($LASTEXITCODE -ne 0 -or $login -notmatch '"token"') { Fail "登录失败：$login" }
$token = ([regex]::Match($login, '"token":"([^"]+)"')).Groups[1].Value
Ok "管理员登录成功"

# 4) 鉴权接口
$docs = (curl.exe -s -k --max-time 15 -H "Authorization: Bearer $token" "$BaseUrl/api/documents") -join ""
if ($LASTEXITCODE -ne 0 -or $docs -notmatch '^\s*\[') { Fail "文档列表异常：$docs" }
Ok "文档列表接口正常"

# 5) 指标（设了 METRICS_TOKEN 时 401 属预期）
$metricsCode = curl.exe -s -k -o NUL -w "%{http_code}" --max-time 10 "$BaseUrl/metrics"
switch ($metricsCode) {
    "200" { Ok "/metrics 可访问" }
    "401" { Ok "/metrics 已启用 METRICS_TOKEN 保护（401 符合预期）" }
    default { Fail "/metrics 返回 $metricsCode" }
}

Write-Host "== 冒烟通过 ==" -ForegroundColor Green
