#!/bin/bash
# Выполняется НА СЕРВЕРЕ из workflow «Domain».
# Аргументы: фаза (http | tls), домен, имена через пробел, [токен проверки].
#   http — конфиг, который отвечает на 80-м порту, и файл-метка: workflow
#          забирает её по http://домен/ и так убеждается, что домен приходит
#          именно на этот сервер (IP из SSH_HOST для этого не годится: у VPS
#          Jino SSH идёт через другой адрес и порт);
#   tls  — сертификат и итоговый конфиг.
# Порядок важен:
#   1) временный HTTP-конфиг (только ACME + прокси), чтобы certbot мог пройти
#      проверку, даже если сертификата ещё нет — с несуществующим ssl_certificate
#      nginx не стартует;
#   2) сертификат через webroot (certbot не трогает конфиги nginx);
#   3) итоговый конфиг из шаблона с 443 и редиректом 80 → https.
# Рабочий конфиг заменяется только после nginx -t, иначе ошибка уронила бы
# все сайты сервера при reload.
set -euo pipefail

PHASE="$1"
DOMAIN="$2"
NAMES="$3"
TOKEN="${4:-}"
DIR="$(cd "$(dirname "$0")" && pwd)"
TARGET="/etc/nginx/conf.d/00-$DOMAIN.conf"

SUDO=""
[ "$(id -u)" -eq 0 ] || SUDO="sudo"
export DEBIAN_FRONTEND=noninteractive

# Место на диске. На этом сервере диск забивался кэшем сборки Docker до нуля,
# и apt не мог даже обновить списки пакетов. Чистим только то, что пересоздаётся
# само: кэш сборки, «висячие» образы без тега, кэш apt, старые журналы. Тома с
# данными и образы работающих контейнеров не трогаются.
free_mb() { df -Pm / | awk 'NR==2 {print $4}'; }
echo "Свободно на /: $(free_mb) МБ"
if [ "$(free_mb)" -lt 2048 ]; then
  # Не чистим кэш сборки под идущим деплоем — подождём его (до 15 минут).
  for i in $(seq 1 90); do
    pgrep -f "docker-compose.cbmail.yaml build" >/dev/null 2>&1 || break
    [ "$i" = 1 ] && echo "Идёт сборка образа — жду её завершения"
    sleep 10
  done
  echo "Места мало — чищу кэш сборки Docker, висячие образы, кэш apt и журналы"
  if command -v docker >/dev/null 2>&1; then
    $SUDO docker builder prune -af >/dev/null 2>&1 || true
    $SUDO docker image prune -f >/dev/null 2>&1 || true
  fi
  $SUDO apt-get clean || true
  $SUDO journalctl --vacuum-size=200M >/dev/null 2>&1 || true
  echo "Свободно на / после очистки: $(free_mb) МБ"
  echo "Крупнейшее на диске:"
  $SUDO du -xh --max-depth=2 / 2>/dev/null | sort -rh | head -12 || true
fi

if ! command -v nginx >/dev/null 2>&1; then
  # update может вернуть ошибку из-за чужого репозитория (например, у
  # nginx.org просрочен ключ) — основные списки при этом обновляются.
  $SUDO apt-get update -qq || true
  $SUDO apt-get install -y -qq nginx
fi
if ! command -v certbot >/dev/null 2>&1; then
  # update может вернуть ошибку из-за чужого репозитория (например, у
  # nginx.org просрочен ключ) — основные списки при этом обновляются.
  $SUDO apt-get update -qq || true
  $SUDO apt-get install -y -qq certbot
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


diagnose() {
  echo "=== Диагностика ==="
  echo "--- кто слушает 80/443 ---"
  $SUDO ss -ltnp 2>/dev/null | grep -E ':(80|443)\s' || true
  echo "--- docker-контейнеры с портами 80/443 ---"
  $SUDO docker ps --format '{{.Names}} {{.Ports}}' 2>/dev/null | grep -E ':(80|443)->' || echo "нет"
  echo "--- nginx -T: listen / server_name / ssl_certificate / include ---"
  $SUDO nginx -T 2>/dev/null | grep -nE '^# configuration file|listen|server_name|ssl_certificate |include' | head -80 || true
  echo "--- локально: http и https с Host: $DOMAIN ---"
  curl -s -o /dev/null -w 'http://127.0.0.1 → %{http_code} %{redirect_url}\n' -H "Host: $DOMAIN" http://127.0.0.1/ || true
  curl -sk -o /tmp/diag443.html -w 'https://127.0.0.1 → %{http_code} %{redirect_url}\n' --resolve "$DOMAIN:443:127.0.0.1" "https://$DOMAIN/" || true
  grep -o '<title>[^<]*' /tmp/diag443.html 2>/dev/null || true
  echo | openssl s_client -servername "$DOMAIN" -connect 127.0.0.1:443 2>/dev/null | openssl x509 -noout -subject -dates 2>/dev/null || echo "на 127.0.0.1:443 TLS не отвечает"
  $SUDO ls -la /etc/letsencrypt/live/ 2>/dev/null || true
}

$SUDO mkdir -p /var/www/certbot/.well-known/acme-challenge
CERT="/etc/letsencrypt/live/$DOMAIN/fullchain.pem"

if [ "$PHASE" = "http" ]; then
  if $SUDO test -f "$CERT"; then
    # Сертификат уже есть — сразу итоговый конфиг.
    install_conf "$DIR/site.conf"
  else
    # Временный HTTP-конфиг: с несуществующим ssl_certificate nginx не стартует.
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
  if [ -n "$TOKEN" ]; then
    printf '%s' "$TOKEN" | $SUDO tee "/var/www/certbot/.well-known/acme-challenge/ci-$TOKEN" >/dev/null
  fi
  echo "nginx: HTTP-часть готова"
  diagnose
  exit 0
fi

# Фаза tls. Метки прошлых проверок больше не нужны.
$SUDO find /var/www/certbot/.well-known/acme-challenge -name 'ci-*' -delete 2>/dev/null || true

# --keep-until-expiring: живой не перевыпускается (лимиты LE),
# --expand: добавит www к уже существующему сертификату без него.
CERT_ARGS=""
for n in $NAMES; do CERT_ARGS="$CERT_ARGS -d $n"; done
$SUDO certbot certonly --webroot -w /var/www/certbot \
  --cert-name "$DOMAIN" $CERT_ARGS \
  --non-interactive --agree-tos --register-unsafely-without-email \
  --keep-until-expiring --expand \
  --deploy-hook "systemctl reload nginx"

install_conf "$DIR/site.conf"
echo "nginx: $TARGET установлен и перезагружен"
