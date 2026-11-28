#!/bin/bash
# Выполняется НА СЕРВЕРЕ из workflow «Domain». Аргументы: домен, имена через пробел.
# Порядок важен:
#   1) временный HTTP-конфиг (только ACME + прокси), чтобы certbot мог пройти
#      проверку, даже если сертификата ещё нет — с несуществующим ssl_certificate
#      nginx не стартует;
#   2) сертификат через webroot (certbot не трогает конфиги nginx);
#   3) итоговый конфиг из шаблона с 443 и редиректом 80 → https.
# Рабочий конфиг заменяется только после nginx -t, иначе ошибка уронила бы
# все сайты сервера при reload.
set -euo pipefail

DOMAIN="$1"
NAMES="$2"
DIR="$(cd "$(dirname "$0")" && pwd)"
TARGET="/etc/nginx/conf.d/00-$DOMAIN.conf"

SUDO=""
[ "$(id -u)" -eq 0 ] || SUDO="sudo"
export DEBIAN_FRONTEND=noninteractive

if ! command -v nginx >/dev/null 2>&1; then
  $SUDO apt-get update -qq && $SUDO apt-get install -y -qq nginx
fi
if ! command -v certbot >/dev/null 2>&1; then
  $SUDO apt-get update -qq && $SUDO apt-get install -y -qq certbot
fi

echo "=== Где ещё упоминается $DOMAIN в nginx (для справки) ==="
$SUDO grep -rln "$DOMAIN" /etc/nginx 2>/dev/null | grep -v "$TARGET" || echo "нигде"

install_conf() {
  # $1 — файл-кандидат. Ставит его, проверяет nginx -t, при ошибке откатывает.
  local backup=""
  if [ -f "$TARGET" ]; then
    backup="$(mktemp)"
    $SUDO cp "$TARGET" "$backup"
  fi
  $SUDO cp "$1" "$TARGET"
  if ! $SUDO nginx -t; then
    echo "::error::nginx -t не прошёл — возвращаю прежний конфиг"
    if [ -n "$backup" ]; then $SUDO cp "$backup" "$TARGET"; else $SUDO rm -f "$TARGET"; fi
    exit 1
  fi
  $SUDO systemctl reload nginx 2>/dev/null || $SUDO nginx -s reload
}

$SUDO mkdir -p /var/www/certbot

CERT="/etc/letsencrypt/live/$DOMAIN/fullchain.pem"

# 1) Временный HTTP-конфиг — только если сертификата ещё нет.
if ! $SUDO test -f "$CERT"; then
  BOOT="$(mktemp)"
  cat > "$BOOT" <<CONF
server {
    listen 80;
    listen [::]:80;
    server_name $NAMES;
    location /.well-known/acme-challenge/ { root /var/www/certbot; }
    location / { proxy_pass http://127.0.0.1:8002; proxy_set_header Host \$host; }
}
CONF
  install_conf "$BOOT"
fi

# 2) Сертификат. --keep-until-expiring: живой не перевыпускается (лимиты LE),
#    --expand: добавит www к уже существующему сертификату без него.
CERT_ARGS=""
for n in $NAMES; do CERT_ARGS="$CERT_ARGS -d $n"; done
$SUDO certbot certonly --webroot -w /var/www/certbot \
  --cert-name "$DOMAIN" $CERT_ARGS \
  --non-interactive --agree-tos --register-unsafely-without-email \
  --keep-until-expiring --expand \
  --deploy-hook "systemctl reload nginx"

# 3) Итоговый конфиг.
install_conf "$DIR/site.conf"
echo "nginx: $TARGET установлен и перезагружен"
