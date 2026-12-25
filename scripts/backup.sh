#!/usr/bin/env bash
# 备份 PG / 上传文件 / Qdrant / ES 数据卷，保留最近 14 天
# 用法：
#   ./scripts/backup.sh                # 备份到 ./backups
#   BACKUP_DIR=/mnt/backup ./scripts/backup.sh
# crontab 示例（每天 03:30）：
#   30 3 * * * cd /opt/multi-rag && ./scripts/backup.sh >> /var/log/multirag-backup.log 2>&1
set -euo pipefail

cd "$(dirname "$0")/.."

ENV_FILE="${ENV_FILE:-.env.production}"
if [ ! -f "$ENV_FILE" ]; then
  echo "缺少 $ENV_FILE，请先按 .env.production.example 配置" >&2
  exit 1
fi
# 读取 POSTGRES_USER / POSTGRES_DB
set -a
. "./$ENV_FILE"
set +a

COMPOSE="docker compose --env-file $ENV_FILE -f docker-compose.prod.yml"
BACKUP_DIR="${BACKUP_DIR:-./backups}"
STAMP="$(date +%Y%m%d-%H%M%S)"
mkdir -p "$BACKUP_DIR"

echo "[backup] 导出 PostgreSQL ..."
$COMPOSE exec -T postgres \
  pg_dump -U "${POSTGRES_USER:-multirag}" -d "${POSTGRES_DB:-multirag}" -Fc \
  | gzip > "$BACKUP_DIR/pg-$STAMP.dump.gz"

echo "[backup] 打包上传文件 ..."
tar czf "$BACKUP_DIR/uploads-$STAMP.tar.gz" -C data uploads 2>/dev/null || echo "[backup] 跳过：data/uploads 不存在"

echo "[backup] 打包 Qdrant 数据卷 ..."
docker run --rm \
  -v multirag_qdrantdata:/src:ro \
  -v "$(pwd)/$BACKUP_DIR":/backup \
  alpine tar czf "/backup/qdrant-$STAMP.tar.gz" -C /src .

echo "[backup] 打包 Elasticsearch 数据卷 ..."
docker run --rm \
  -v multirag_esdata:/src:ro \
  -v "$(pwd)/$BACKUP_DIR":/backup \
  alpine tar czf "/backup/es-$STAMP.tar.gz" -C /src .

echo "[backup] 清理 14 天前的备份 ..."
find "$BACKUP_DIR" -type f -mtime +14 -delete

echo "[backup] 完成，文件在 $BACKUP_DIR："
ls -lh "$BACKUP_DIR" | tail -n 10
