# Агент обновлений (app/cbmail/fleet_agent.py, см. app/docs/FLEET.md).
#
# Отдельный образ, а не образ приложения: агент обновляет приложение и не
# должен пересобираться и ломаться вместе с ним. Внутри только Python, git и
# клиент docker с плагином compose; сам демон — хостовый, через сокет.
FROM docker:27-cli AS docker

FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends git openssh-client ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    # Каталог деплоя принадлежит пользователю хоста — без этого git откажется
    # с ним работать («dubious ownership»).
    && git config --system --add safe.directory '*'

COPY --from=docker /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker /usr/local/libexec/docker/cli-plugins/docker-compose /usr/local/libexec/docker/cli-plugins/docker-compose

RUN pip install --no-cache-dir "cryptography==44.0.0"

COPY app/cbmail/fleet_agent.py /agent/fleet_agent.py
WORKDIR /agent
CMD ["python", "/agent/fleet_agent.py"]
