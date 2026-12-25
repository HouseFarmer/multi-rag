# Windows 版生产备份（与 scripts/backup.sh 等价）
#
# 用法：
#   powershell -ExecutionPolicy Bypass -File scripts\backup.ps1
#   powershell ... -File scripts\backup.ps1 -BackupDir D:\backup -KeepDays 30
#
# 备份内容：PostgreSQL（pg_dump 自定义格式）、data\uploads、Qdrant 数据卷、Elasticsearch 数据卷
# 定时任务（每天 03:30）：
#   schtasks /Create /TN "multirag-backup" /TR "powershell -ExecutionPolicy Bypass -File D:\path\to\multi-rag\scripts\backup.ps1" /SC DAILY /ST 03:30 /RU SYSTEM

param(
    [string]$BackupDir = ".\backups",
    [string]$EnvFile = ".env.production",
    [int]$KeepDays = 14
)

$ErrorActionPreference = "Stop"
# 切到仓库根目录（脚本在 scripts\ 下）
Set-Location (Split-Path $PSScriptRoot -Parent)

if (-not (Test-Path $EnvFile)) {
    throw "缺少 $EnvFile，请先按 .env.production.example 配置"
}

# 读取 POSTGRES_USER / POSTGRES_DB
$cfg = @{}
Get-Content $EnvFile | Where-Object { $_ -match "^[A-Za-z_][A-Za-z0-9_]*=" } | ForEach-Object {
    $parts = $_ -split "=", 2
    $cfg[$parts[0]] = $parts[1].Trim()
}
$pgUser = if ($cfg["POSTGRES_USER"]) { $cfg["POSTGRES_USER"] } else { "multirag" }
$pgDb = if ($cfg["POSTGRES_DB"]) { $cfg["POSTGRES_DB"] } else { "multirag" }

$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
New-Item -ItemType Directory -Force $BackupDir | Out-Null

function Assert-LastExit([string]$what) {
    if ($LASTEXITCODE -ne 0) { throw "$what 失败（exit $LASTEXITCODE）" }
}

# 1) PostgreSQL：自定义格式便于 pg_restore 选择性恢复
$dumpPath = Join-Path $BackupDir "pg-$stamp.dump"
Write-Host "[backup] 导出 PostgreSQL -> $dumpPath"
# 必须用 cmd 重定向：PowerShell 的 > 会做文本编码转换，破坏二进制 dump
cmd /c "docker exec multirag-prod-postgres pg_dump -U $pgUser -d $pgDb -Fc > `"$dumpPath`""
Assert-LastExit "pg_dump"

# 2) 上传文件（bind mount 目录）
if (Test-Path ".\data\uploads") {
    $uploadsPath = Join-Path $BackupDir "uploads-$stamp.tar.gz"
    Write-Host "[backup] 打包上传文件 -> $uploadsPath"
    tar -czf $uploadsPath -C .\data uploads
    Assert-LastExit "tar uploads"
} else {
    Write-Host "[backup] 跳过：data\uploads 不存在"
}

# 3) Qdrant / Elasticsearch 数据卷（停机一致性由容器自身保证，热备份可接受）
$repoRoot = (Get-Location).Path
foreach ($vol in @(@{ Name = "multirag_qdrantdata"; Prefix = "qdrant" }, @{ Name = "multirag_esdata"; Prefix = "es" })) {
    $out = Join-Path $BackupDir "$($vol.Prefix)-$stamp.tar.gz"
    Write-Host "[backup] 打包数据卷 $($vol.Name) -> $out"
    docker run --rm -v "$($vol.Name):/src:ro" -v "${repoRoot}\${BackupDir}:/backup" alpine `
        tar czf "/backup/$($vol.Prefix)-$stamp.tar.gz" -C /src .
    Assert-LastExit "tar $($vol.Name)"
}

# 4) 清理过期备份
$expired = Get-ChildItem $BackupDir -File | Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-$KeepDays) }
if ($expired) {
    $expired | Remove-Item -Force
    Write-Host "[backup] 清理 $($expired.Count) 个超过 $KeepDays 天的备份"
}

Write-Host "[backup] 完成，本次产物："
Get-ChildItem $BackupDir -File | Where-Object { $_.Name -match $stamp } | ForEach-Object {
    "{0,-34} {1,8:N1} MB" -f $_.Name, ($_.Length / 1MB)
}
