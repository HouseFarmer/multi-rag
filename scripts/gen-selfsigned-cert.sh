#!/usr/bin/env bash
# 生成自签证书（仅内网/临时使用；公网请换成域名 + Let's Encrypt 签发的证书）
#
# 用法：
#   ./scripts/gen-selfsigned-cert.sh                 # SAN 含 localhost / 127.0.0.1
#   HOST_IP=203.0.113.10 DOMAIN=rag.example.com ./scripts/gen-selfsigned-cert.sh
#
# 产物：data/certs/server.crt、data/certs/server.key（已被 .gitignore 覆盖，不会入库）
set -euo pipefail

cd "$(dirname "$0")/.."

CERT_DIR=${CERT_DIR:-./data/certs}
HOST_IP=${HOST_IP:-127.0.0.1}
DOMAIN=${DOMAIN:-localhost}
DAYS=${DAYS:-825}

mkdir -p "$CERT_DIR"

if [ -f "$CERT_DIR/server.crt" ] && [ "${FORCE:-0}" != "1" ]; then
  echo "证书已存在：$CERT_DIR/server.crt（要重新生成用 FORCE=1）" >&2
  exit 0
fi

docker run --rm -v "$(pwd)/$CERT_DIR":/certs alpine/openssl req -x509 -nodes -newkey rsa:2048 \
  -keyout /certs/server.key -out /certs/server.crt -days "$DAYS" \
  -subj "/CN=$DOMAIN" \
  -addext "subjectAltName=DNS:$DOMAIN,DNS:localhost,IP:127.0.0.1,IP:$HOST_IP"

chmod 600 "$CERT_DIR/server.key" 2>/dev/null || true

echo "已生成自签证书："
echo "  $CERT_DIR/server.crt   (有效 $DAYS 天，SAN: $DOMAIN / localhost / 127.0.0.1 / $HOST_IP)"
echo "  $CERT_DIR/server.key"
echo
echo "浏览器会提示证书不受信任，属正常现象（自签）。"
echo "换成正式证书：把签发的 fullchain.crt 与 privkey.key 覆盖这两个文件后重启 frontend 即可。"
