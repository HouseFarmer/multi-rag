#!/usr/bin/env bash
# 上线后冒烟检查：探活 -> 登录 -> 文档列表 -> 指标
# 用法：BASE_URL=http://1.2.3.4 ADMIN_PASSWORD=xxx ./scripts/smoke.sh
set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost}"
ADMIN_USER="${ADMIN_USER:-admin}"
if [ -z "${ADMIN_PASSWORD:-}" ]; then
  echo "请通过 ADMIN_PASSWORD 传入管理员口令（.env 里的 SEED_ADMIN_PASSWORD）" >&2
  exit 1
fi

fail() { echo "✗ $1" >&2; exit 1; }
ok() { echo "✓ $1"; }

echo "== 冒烟检查 $BASE_URL =="

curl -fsS "$BASE_URL/health/live" > /dev/null || fail "/health/live 不通"
ok "/health/live"

ready="$(curl -fsS "$BASE_URL/health/ready" || true)"
echo "$ready" | grep -q '"status":"ready"' || fail "/health/ready 未就绪：$ready"
ok "/health/ready 全部依赖正常"

curl -fsS "$BASE_URL/" | grep -qi "<div id=\"root\"" || fail "前端首页异常"
ok "前端首页可访问"

login="$(curl -fsS -X POST "$BASE_URL/api/auth/login" \
  -H 'Content-Type: application/json' \
  -d "{\"username\":\"$ADMIN_USER\",\"password\":\"$ADMIN_PASSWORD\"}")" || fail "登录失败"
echo "$login" | grep -q '"token"' || fail "登录未返回 token：$login"
ok "管理员登录成功"

token="$(printf '%s' "$login" | sed -n 's/.*"token":"\([^"]*\)".*/\1/p')"
curl -fsS "$BASE_URL/api/documents" -H "Authorization: Bearer $token" > /dev/null || fail "文档列表接口异常"
ok "文档列表接口正常"

metrics_code="$(curl -s -o /dev/null -w '%{http_code}' "$BASE_URL/metrics")"
case "$metrics_code" in
  200) ok "/metrics 可访问" ;;
  401) ok "/metrics 已启用 METRICS_TOKEN 保护（401 符合预期）" ;;
  *)   fail "/metrics 返回 $metrics_code" ;;
esac

echo "== 冒烟通过 =="
