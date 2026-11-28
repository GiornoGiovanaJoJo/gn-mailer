#!/usr/bin/env bash
# Подключение агента обновлений к Gravity RPA — запускает деплой после health.
#
# Ничего не нужно вводить на сервере руками: секрет подключения деплой кладёт
# в .fleet/enroll.secret из секретов репозитория, скрипт обменивает его в
# Gravity на токен агента и удаляет. Повторно подключение не делается, пока в
# .fleet/agent.env есть токен, — иначе каждая выкатка перевыпускала бы его.
#
#   DEPLOY_PATH=/opt/rassilka bash _config/fleet/connect.sh \
#       <compose-файл> <имя узла> <тип: 42k|gn-mailer> <владелец/репо> <контейнер агента>
set -uo pipefail

COMPOSE_FILE_NAME="$1"
NODE_NAME="$2"
NODE_KIND="$3"
REPO="$4"
CONTAINER="$5"
FLEET_URL="${FLEET_URL:-https://crm.gravityrpa.ru}"

cd "$DEPLOY_PATH" || exit 1
mkdir -p .fleet/backups
chmod 700 .fleet
SECRET_FILE=.fleet/enroll.secret
# Секрет нужен только на время обмена — на диске он не остаётся ни при каком исходе.
trap 'rm -f "$SECRET_FILE"' EXIT
[ -s .fleet/deploy_key ] && chmod 600 .fleet/deploy_key

if ! grep -qE '^FLEET_TOKEN=mft_' .fleet/agent.env 2>/dev/null; then
  if [ ! -s "$SECRET_FILE" ]; then
    echo "Секрета подключения нет — агент обновлений не подключается."
    exit 0
  fi
  # printf — встроенная команда bash: секрет не попадает в список процессов,
  # а curl читает тело из stdin.
  if ! response=$(printf '{"secret":"%s","name":"%s","kind":"%s","repo":"%s","hostname":"%s","clean_paths":["%s"]}' \
      "$(cat "$SECRET_FILE")" "$NODE_NAME" "$NODE_KIND" "$REPO" "$(hostname)" "$DEPLOY_PATH/.fleet/backups" \
    | curl -fsS --max-time 30 -X POST -H 'Content-Type: application/json' --data-binary @- \
      "$FLEET_URL/api/mailer-fleet/agent/enroll?format=env"); then
    echo "Gravity не подключила агента (см. ответ выше) — попробуем на следующем деплое."
    exit 1
  fi
  {
    printf '%s\n' "$response"
    echo "FLEET_ENABLED=1"
    echo "FLEET_URL=$FLEET_URL"
    echo "FLEET_CLEAN_PATHS=$DEPLOY_PATH/.fleet/backups"
    [ -s .fleet/deploy_key ] && echo "FLEET_GIT_URL=git@github.com:$REPO.git"
  } > .fleet/agent.env.new
  chmod 600 .fleet/agent.env.new
  mv .fleet/agent.env.new .fleet/agent.env
  echo "Агент подключён к Gravity как «$NODE_NAME»."
elif [ -s .fleet/deploy_key ] && ! grep -q '^FLEET_GIT_URL=' .fleet/agent.env; then
  # Ключ развёртывания появился после подключения — сообщаем агенту, откуда брать код.
  echo "FLEET_GIT_URL=git@github.com:$REPO.git" >> .fleet/agent.env
fi

docker compose -f "$COMPOSE_FILE_NAME" --profile fleet up -d --build fleet-agent || exit 1
sleep 10
# «Запущен» мало: контейнер с restart: unless-stopped падает и встаёт снова и
# между падениями тоже выглядит запущенным. Перезапуск за 10 секунд — это сбой.
if [ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null)" != "true" ]   || [ "$(docker inspect -f '{{.RestartCount}}' "$CONTAINER" 2>/dev/null)" != "0" ]; then
  echo "Агент не запустился:"
  docker logs --tail 30 "$CONTAINER" 2>&1
  exit 1
fi
echo "Агент работает:"
docker logs --tail 10 "$CONTAINER" 2>&1
