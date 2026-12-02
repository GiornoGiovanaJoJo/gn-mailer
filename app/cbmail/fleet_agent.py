"""Агент обновлений рассыльщика: забирает задания из Gravity и выполняет их.

Схема — pull, а не push. Gravity не ходит на серверы рассыльщиков и не держит
у себя SSH-доступ к ним: агент сам раз в минуту спрашивает, нет ли для него
работы. Так у сервера рассыльщика не появляется открытого наружу порта, а
утечка базы Gravity не даёт входа на серверы.

Чего агент не умеет — намеренно:

* выполнять произвольные команды. Действий ровно пять (``ACTIONS``), у каждого
  свои проверенные параметры; задание с незнакомым действием отклоняется;
* чистить что попало. ``clean_path`` принимает только путь из списка
  ``FLEET_CLEAN_PATHS``, заданного на самом сервере, — Gravity его расширить
  не может;
* верить заданию на слово. Каждое подписано ключом Ed25519 сервера Gravity,
  привязано к узлу (``node_id``), живёт ограниченное время (``expires_at``) и
  выполняется один раз (``nonce``). Перехваченное или подсмотренное задание
  нельзя ни подделать, ни повторить, ни отправить на другой узел.

Модуль самодостаточен: стандартная библиотека и ``cryptography``. Он не
импортирует остальной cbmail — агент обновляет приложение и не должен
ломаться вместе с ним.

Запуск: ``python -m cbmail.fleet_agent`` (сервис ``fleet-agent`` в
docker-compose, профиль ``fleet``). Выключен, пока не задано ``FLEET_ENABLED=1``.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger("fleet_agent")

ACTIONS = frozenset({"update", "restart", "rollback", "clean_path", "diagnostics"})

#: Задание дольше этого срока не принимаем, даже если сервер выписал его на
#: больший: длинный срок превращает перехваченное задание в отложенную атаку.
MAX_JOB_LIFETIME_SECONDS = 3600

#: Ссылка на версию: ветка, тег или коммит. Без пробелов и без ведущего «-»,
#: чтобы её нельзя было принять за ключ git или tar.
_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")

_TRUE = frozenset({"1", "true", "yes", "on", "да"})

#: Сколько вывода команды держать (хвост). Хватает на трассировку и отчёт приложения.
RUN_OUTPUT_LIMIT = 20000

#: Предел журнала в отчёте Gravity. Старый сервер Gravity принимал до 10 000
#: символов — на его отказ отвечаем повтором с ``REPORT_LOG_FALLBACK``.
REPORT_LOG_LIMIT = 60000
REPORT_LOG_FALLBACK = 9500

#: Строки лога контейнера, похожие на ошибку.
_ERROR_LINE_RE = re.compile(
    r"Traceback|Error\b|Exception\b|CRITICAL|FATAL|\bERROR\b|refused|timed out|denied|No module named", re.IGNORECASE
)

#: Контейнер, запущенный меньше этого срока назад и уже перезапускавшийся, — в цикле падений.
_FRESH_START_SECONDS = 15 * 60


class JobRejected(Exception):
    """Задание не прошло проверку — выполнять его нельзя."""


# --- Настройки -------------------------------------------------------------------


@dataclass(frozen=True)
class AgentConfig:
    enabled: bool
    url: str
    token: str
    public_key: bytes
    node_id: str
    deploy_path: Path
    compose_file: str
    services: tuple[str, ...]
    clean_paths: tuple[Path, ...]
    health_url: str
    interval: int
    state_dir: Path
    repo: str
    github_token: str
    deploy_items: tuple[str, ...]
    git_url: str = ""
    deploy_key: Path | None = None
    #: Сервис, внутри которого запускать отчёт приложения (по умолчанию первый из FLEET_SERVICES).
    diag_service: str = ""
    #: Команда отчёта приложения; пусто — не запускать.
    diag_command: tuple[str, ...] = ()

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> AgentConfig:
        env = dict(os.environ if env is None else env)
        deploy_path = Path(env.get("DEPLOY_PATH") or "/opt/app")
        # Подключение (токен, id узла, ключ) деплой кладёт в .fleet/agent.env
        # каталога деплоя, а не в .env приложения: у 42k .env пересобирается
        # из секрета на каждой выкатке и стёр бы его. Окружение контейнера
        # главнее файла — им удобно переопределить значение для отладки.
        env_file = Path(env.get("FLEET_ENV_FILE") or deploy_path / ".fleet" / "agent.env")
        for key, value in read_env_file(env_file).items():
            if not env.get(key):
                env[key] = value
        state_dir = Path(env.get("FLEET_STATE_DIR") or deploy_path / ".fleet")
        key_path = Path(env.get("FLEET_DEPLOY_KEY") or state_dir / "deploy_key")
        key_hex = (env.get("FLEET_PUBKEY") or "").strip()
        try:
            public_key = bytes.fromhex(key_hex) if key_hex else b""
        except ValueError:
            public_key = b""
        return cls(
            enabled=(env.get("FLEET_ENABLED") or "").strip().lower() in _TRUE,
            url=(env.get("FLEET_URL") or "").rstrip("/"),
            token=env.get("FLEET_TOKEN") or "",
            public_key=public_key,
            node_id=(env.get("FLEET_NODE_ID") or "").strip(),
            deploy_path=deploy_path,
            compose_file=env.get("FLEET_COMPOSE_FILE") or "docker-compose.yaml",
            services=tuple((env.get("FLEET_SERVICES") or "").split()),
            clean_paths=tuple(Path(p.strip()) for p in (env.get("FLEET_CLEAN_PATHS") or "").split(",") if p.strip()),
            health_url=env.get("FLEET_HEALTH_URL") or "http://127.0.0.1:8002/health",
            interval=max(15, int(env.get("FLEET_INTERVAL") or 60)),
            state_dir=state_dir,
            repo=env.get("FLEET_REPO") or "",
            github_token=env.get("FLEET_GITHUB_TOKEN") or "",
            deploy_items=tuple((env.get("FLEET_DEPLOY_ITEMS") or "app _config _static docker-compose.yaml").split()),
            git_url=env.get("FLEET_GIT_URL") or "",
            deploy_key=key_path if key_path.is_file() else None,
            diag_service=(env.get("FLEET_DIAG_SERVICE") or "").strip(),
            diag_command=tuple((env.get("FLEET_DIAG_COMMAND") or "").split()),
        )

    def problems(self) -> list[str]:
        """Чего не хватает для работы — текстом для журнала контейнера."""
        out = []
        if not self.url.startswith("https://") and not self.url.startswith("http://127.0.0.1"):
            out.append("FLEET_URL должен быть https:// — токен агента нельзя слать открытым текстом")
        if not self.token:
            out.append("не задан FLEET_TOKEN")
        if len(self.public_key) != 32:
            out.append("FLEET_PUBKEY — 64 шестнадцатеричных символа открытого ключа Ed25519")
        if not self.node_id:
            out.append("не задан FLEET_NODE_ID")
        if not self.services:
            out.append("не задан FLEET_SERVICES — какие сервисы compose перезапускать")
        return out


def read_env_file(path: Path) -> dict[str, str]:
    """Строки KEY=VALUE; пустые, комментарии и мусор пропускаются."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
            out[key] = value.strip().strip('"').strip("'")
    return out


# --- Проверка задания ---------------------------------------------------------------


@dataclass(frozen=True)
class Job:
    id: str
    action: str
    params: dict
    nonce: str
    expires_at: float


def verify_job(
    envelope: dict,
    *,
    public_key: bytes,
    node_id: str,
    seen_nonces: set[str],
    now: float | None = None,
) -> Job:
    """Проверить подпись, адресата, срок и одноразовость задания.

    Подпись проверяется над байтами ``payload`` ровно в том виде, в каком их
    подписал сервер: разбирать JSON до проверки подписи нельзя, иначе разница
    в сериализации открыла бы место для подмены.
    """
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    now = time.time() if now is None else now
    payload = envelope.get("payload")
    signature = envelope.get("signature")
    if not isinstance(payload, str) or not isinstance(signature, str):
        raise JobRejected("в задании нет подписи")
    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(
            base64.b64decode(signature, validate=True), payload.encode("utf-8")
        )
    except (InvalidSignature, ValueError) as exc:
        raise JobRejected("подпись задания не сходится") from exc

    try:
        data = json.loads(payload)
    except ValueError as exc:
        raise JobRejected("задание не разбирается") from exc
    if not isinstance(data, dict):
        raise JobRejected("задание не разбирается")

    if data.get("node_id") != node_id:
        raise JobRejected("задание выписано другому узлу")
    try:
        expires_at = _timestamp(data.get("expires_at"))
        issued_at = _timestamp(data.get("issued_at"))
    except (TypeError, ValueError) as exc:
        raise JobRejected("у задания нет срока жизни") from exc
    if expires_at <= now:
        raise JobRejected("срок задания истёк")
    if expires_at - issued_at > MAX_JOB_LIFETIME_SECONDS or issued_at > now + 300:
        raise JobRejected("у задания неправдоподобный срок жизни")

    nonce = data.get("nonce")
    if not isinstance(nonce, str) or len(nonce) < 16:
        raise JobRejected("у задания нет одноразовой метки")
    if nonce in seen_nonces:
        raise JobRejected("задание уже выполнялось — повтор отклонён")

    action = data.get("action")
    if action not in ACTIONS:
        raise JobRejected(f"неизвестное действие: {action!r}")
    params = data.get("params") or {}
    if not isinstance(params, dict):
        raise JobRejected("параметры задания не разбираются")
    return Job(id=str(data.get("id") or ""), action=action, params=params, nonce=nonce, expires_at=expires_at)


def _timestamp(value: object) -> float:
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    raise TypeError("нет даты")


def validate_ref(ref: object) -> str:
    if not isinstance(ref, str) or not _REF_RE.match(ref) or ".." in ref:
        raise JobRejected("версия задана неверно: ожидается ветка, тег или коммит")
    return ref


def resolve_clean_path(requested: object, allowed: Sequence[Path], deploy_path: Path) -> Path:
    """Путь для очистки — только из списка, заданного на самом сервере.

    Сравниваются реальные пути после раскрытия ссылок: иначе ``media/../..``
    или символическая ссылка внутри разрешённого каталога вывели бы за его
    пределы.
    """
    if not isinstance(requested, str) or not requested.strip():
        raise JobRejected("не указан путь для очистки")
    target = Path(requested).resolve()
    for root in allowed:
        if root.resolve() == target:
            protected = {Path("/").resolve(), deploy_path.resolve(), Path.home().resolve()}
            if target in protected:
                raise JobRejected("этот каталог чистить нельзя")
            return target
    raise JobRejected("путь не входит в список FLEET_CLEAN_PATHS этого сервера")


# --- Хранилище состояния -----------------------------------------------------------


@dataclass
class AgentState:
    """Что агент помнит между перезапусками: выполненные задания и версии."""

    path: Path
    nonces: dict[str, float] = field(default_factory=dict)
    current: str = ""
    previous: str = ""

    @classmethod
    def load(cls, state_dir: Path) -> AgentState:
        path = state_dir / "state.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls(path=path)
        return cls(
            path=path,
            nonces={k: float(v) for k, v in (data.get("nonces") or {}).items()},
            current=str(data.get("current") or ""),
            previous=str(data.get("previous") or ""),
        )

    def remember(self, nonce: str, expires_at: float) -> None:
        # Метку держим до конца срока задания: позже оно и так будет отклонено
        # по сроку, а список не растёт бесконечно.
        now = time.time()
        self.nonces = {k: v for k, v in self.nonces.items() if v > now}
        self.nonces[nonce] = expires_at
        self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"nonces": self.nonces, "current": self.current, "previous": self.previous}),
            encoding="utf-8",
        )
        tmp.replace(self.path)


# --- Выполнение -------------------------------------------------------------------

Runner = Callable[[Sequence[str], Path], tuple[int, str]]


def run_command(args: Sequence[str], cwd: Path) -> tuple[int, str]:
    """Запустить команду списком аргументов — без оболочки и подстановок."""
    proc = subprocess.run(list(args), cwd=cwd, capture_output=True, text=True, timeout=1800, check=False)
    return proc.returncode, (proc.stdout + proc.stderr)[-RUN_OUTPUT_LIMIT:]


class Executor:
    def __init__(
        self,
        config: AgentConfig,
        state: AgentState,
        runner: Runner = run_command,
        health: Callable[[], bool] | None = None,
    ) -> None:
        self.config = config
        self.state = state
        self.run = runner
        self.health = health or self._health
        self.log: list[str] = []

    # --- общие шаги ---

    def _say(self, text: str) -> None:
        logger.info(text)
        self.log.append(text)

    def _cmd(self, *args: str) -> None:
        code, out = self.run(args, self.config.deploy_path)
        self._say(f"$ {' '.join(args)} → {code}")
        if out.strip():
            self.log.append(out.strip()[-1500:])
        if code != 0:
            raise RuntimeError(f"команда завершилась с кодом {code}")

    def _compose(self, *args: str) -> None:
        self._cmd("docker", "compose", "-f", self.config.compose_file, *args)

    def _health(self) -> bool:
        for _ in range(30):
            try:
                with urllib.request.urlopen(self.config.health_url, timeout=5) as resp:
                    if resp.status == 200:
                        return True
            except (urllib.error.URLError, OSError):
                pass
            time.sleep(2)
        return False

    def _rebuild(self) -> None:
        services = self.config.services
        self._compose("build", *services)
        # Без --force-recreate: им убивало рассылку посреди отправки на каждой
        # выкатке. Compose сам пересоздаёт контейнер, если изменился образ.
        self._compose("up", "-d", *services)
        if not self.health():
            raise RuntimeError("сервис не ответил на /health после выкатки")
        self._say("health 200")

    def _is_git(self) -> bool:
        return (self.config.deploy_path / ".git").exists()

    def _git_rev(self) -> str:
        code, out = self.run(("git", "rev-parse", "HEAD"), self.config.deploy_path)
        return out.strip() if code == 0 else ""

    # --- действия ---

    def execute(self, job: Job) -> str:
        handler = getattr(self, f"_do_{job.action}")
        handler(job.params)
        return "\n".join(self.log)

    def _do_restart(self, params: dict) -> None:
        self._compose("restart", *self.config.services)
        if not self.health():
            raise RuntimeError("сервис не ответил на /health после перезапуска")
        self._say("health 200")

    def _do_diagnostics(self, params: dict) -> None:
        """Отчёт для человека: сверху «ИТОГ» с найденными проблемами, ниже подробности.

        Каждая проверка отдельно: упавшая команда попадает в отчёт и не обрывает
        остальные. Логи контейнеров — именно то, что раньше приходилось
        снимать по SSH, когда воркер падал, а web оставался зелёным.
        """
        problems: list[str] = []
        details: list[str] = []
        say = details.append

        usage = shutil.disk_usage(self.config.deploy_path)
        say(f"узел: {socket.gethostname()}, версия: {installed_version(self.config.deploy_path)}")
        say(f"диск: свободно {usage.free // 2**20} МБ из {usage.total // 2**20} МБ")
        if usage.free < 1024 * 2**20:
            problems.append(f"На диске мало места: свободно {usage.free // 2**20} МБ")

        healthy = self.health()
        say("health: " + ("200" if healthy else "нет ответа"))
        if not healthy:
            problems.append(f"Веб-интерфейс не отвечает на {self.config.health_url}")

        # Все контейнеры хоста, а не только наши: рядом живут база и Redis, и их
        # падение выглядит снаружи так же — «письма не уходят».
        code, out = self.run(
            ("docker", "ps", "-a", "--format", "table {{.Names}}\t{{.Status}}\t{{.Image}}"),
            self.config.deploy_path,
        )
        say("")
        say("=== контейнеры ===")
        say(out.strip() or f"(docker compose ps → {code})")

        running: set[str] = set()
        for service in self.config.services:
            say("")
            say(f"=== {service} ===")
            try:
                if self._diagnose_service(service, problems, say):
                    running.add(service)
            except Exception as exc:
                problems.append(f"{service}: не удалось проверить ({exc})")
                say(f"не удалось проверить: {exc}")

        app_service = self.config.diag_service or (self.config.services[0] if self.config.services else "")
        if app_service and self.config.diag_command:
            say("")
            say(f"=== отчёт приложения ({app_service}) ===")
            if app_service not in running:
                say("контейнер не запущен — отчёт приложения не собрать")
            else:
                code, out = self.run(
                    (
                        "docker", "compose", "-f", self.config.compose_file,
                        "exec", "-T", app_service, *self.config.diag_command,
                    ),
                    self.config.deploy_path,
                )
                text = out.strip()
                if code != 0 and not text.startswith("ИТОГ"):
                    say(f"отчёт приложения недоступен (код {code}): {text[-1500:]}")
                else:
                    problems.extend(_app_problems(text))
                    say(text)

        summary = ["ИТОГ"]
        if problems:
            summary += [f"  {i}. {p}" for i, p in enumerate(problems, 1)]
        else:
            summary.append("  Проблем не найдено.")
        self.log = [*summary, "", *details]
        for line in summary:
            logger.info(line)

    def _diagnose_service(self, service: str, problems: list[str], say: Callable[[str], None]) -> bool:
        """Состояние и лог одного сервиса compose. Возвращает «запущен и не падает»."""
        # По метке compose, а не «docker compose ps»: воркер и планировщик живут в
        # профиле worker, и compose без --profile их просто не видит.
        code, out = self.run(
            ("docker", "ps", "-a", "-q", "--filter", f"label=com.docker.compose.service={service}"),
            self.config.deploy_path,
        )
        container = out.strip().splitlines()[0].strip() if code == 0 and out.strip() else ""
        if not container:
            problems.append(f"Контейнера {service} нет — сервис не создан или удалён")
            say("контейнера нет")
            return False
        code, out = self.run(
            (
                "docker", "inspect", "-f",
                "{{.State.Status}}|{{.State.Restarting}}|{{.State.ExitCode}}|{{.RestartCount}}"
                "|{{.State.OOMKilled}}|{{.State.StartedAt}}|{{.State.Error}}",
                container,
            ),
            self.config.deploy_path,
        )
        fields = out.strip().split("|") if code == 0 else []
        if len(fields) < 7:
            say(f"docker inspect → {code}: {out.strip()[-500:]}")
            return False
        status, restarting, exit_code, restarts, oom, started, error = fields[:7]
        restarts_n = int(restarts) if restarts.isdigit() else 0
        uptime = _seconds_since(started)
        say(
            f"состояние: {status}, код выхода: {exit_code}, перезапусков: {restarts_n}, "
            f"запущен: {started[:19].replace('T', ' ')} UTC" + (f", ошибка docker: {error}" if error else "")
        )
        looping = restarting == "true" or (restarts_n > 0 and uptime is not None and uptime < _FRESH_START_SECONDS)
        broken = status != "running" or looping
        if looping:
            problems.append(
                f"{service} падает и перезапускается по кругу (перезапусков: {restarts_n}, код выхода {exit_code})"
            )
        elif status != "running":
            problems.append(f"{service} не запущен (состояние {status}, код выхода {exit_code})")
        if oom == "true":
            problems.append(f"{service} убит из-за нехватки памяти (OOM)")

        code, logs = self.run(("docker", "logs", "--tail", "300", container), self.config.deploy_path)
        lines = [line for line in logs.splitlines() if line.strip()]
        if broken:
            say("последние строки лога:")
            say("\n".join(lines[-60:]) or "(лог пуст)")
            reason = _last_error(lines)
            if reason:
                problems.append(f"{service}: последняя ошибка в логе — {reason}")
        else:
            errors = [line for line in lines if _ERROR_LINE_RE.search(line)]
            if errors:
                say(f"строки с ошибками в последних 300 строках лога ({len(errors)}), последние:")
                say("\n".join(errors[-15:]))
            else:
                say("в последних 300 строках лога ошибок нет")
            say("хвост лога:")
            say("\n".join(lines[-10:]) or "(лог пуст)")
        return not broken

    def _do_clean_path(self, params: dict) -> None:
        target = resolve_clean_path(params.get("path"), self.config.clean_paths, self.config.deploy_path)
        removed = freed = 0
        for entry in target.iterdir():
            # Ссылку удаляем как ссылку, не заходя внутрь: она может вести
            # куда угодно за пределы разрешённого каталога.
            if entry.is_symlink() or entry.is_file():
                freed += entry.lstat().st_size
                entry.unlink()
            else:
                freed += sum(f.lstat().st_size for f in entry.rglob("*") if f.is_file() and not f.is_symlink())
                shutil.rmtree(entry)
            removed += 1
        self._say(f"очищено {target}: удалено {removed} элементов, освобождено {freed // 1024} КБ")

    def _do_update(self, params: dict) -> None:
        ref = validate_ref(params.get("ref") or "main")
        before = self._snapshot()
        try:
            self._fetch(ref)
            self._rebuild()
        except Exception as exc:
            self._say(f"обновление не удалось ({exc}) — возвращаю предыдущую версию")
            self._restore(before)
            self._rebuild()
            raise RuntimeError(f"обновление до {ref} не удалось, узел возвращён на прежнюю версию") from exc
        self.state.previous, self.state.current = before, ref
        self.state.save()
        self._say(f"обновлено до {ref}")

    def _do_rollback(self, params: dict) -> None:
        previous = self.state.previous
        if not previous:
            raise RuntimeError("предыдущей версии нет — откатывать некуда")
        self._restore(previous)
        self._rebuild()
        self.state.previous, self.state.current = "", previous
        self.state.save()
        self._say("возвращена предыдущая версия")

    # --- версии на диске ---

    def _snapshot(self) -> str:
        """Запомнить текущую версию, чтобы было куда откатиться."""
        if self._is_git():
            rev = self._git_rev()
            if not rev:
                raise RuntimeError("не удалось узнать текущий коммит")
            return f"git:{rev}"
        backups = self.config.state_dir / "backups"
        backups.mkdir(parents=True, exist_ok=True)
        archive = backups / f"{datetime.now(timezone.utc):%Y%m%d-%H%M%S}.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            for item in self.config.deploy_items:
                path = self.config.deploy_path / item
                if path.exists():
                    tar.add(path, arcname=item, filter=_skip_secrets)
        # Держим три последние копии: больше откатываться всё равно некуда.
        for old in sorted(backups.glob("*.tar.gz"))[:-3]:
            old.unlink()
        self._say(f"резервная копия: {archive.name}")
        return f"archive:{archive}"

    def _restore(self, snapshot: str) -> None:
        kind, _, value = snapshot.partition(":")
        if kind == "git":
            self._cmd("git", "checkout", "--detach", value)
        elif kind == "archive":
            _extract(Path(value), self.config.deploy_path, self.config.deploy_items)
            self._say(f"восстановлено из {Path(value).name}")
        else:
            # Версия, установленная обновлением в git-режиме, хранится ссылкой.
            self._fetch(validate_ref(snapshot))

    def _fetch(self, ref: str) -> None:
        if self._is_git():
            self._cmd("git", "fetch", "--tags", "origin")
            target = f"origin/{ref}" if ref in ("main", "master") else ref
            self._cmd("git", "checkout", "--detach", target)
            return
        if self.config.git_url and self.config.deploy_key:
            self._fetch_mirror(ref)
            return
        if not self.config.repo or not self.config.github_token:
            raise RuntimeError(
                "для обновления без git нужен ключ развёртывания (FLEET_GIT_URL и .fleet/deploy_key) "
                "или FLEET_REPO с FLEET_GITHUB_TOKEN"
            )
        url = f"https://api.github.com/repos/{self.config.repo}/tarball/{ref}"
        request = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {self.config.github_token}", "Accept": "application/vnd.github+json"},
        )
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "release.tar.gz"
            with urllib.request.urlopen(request, timeout=300) as resp, archive.open("wb") as out:
                shutil.copyfileobj(resp, out)
            _extract(archive, self.config.deploy_path, self.config.deploy_items, strip_root=True)
        self._say(f"код версии {ref} разложен в {self.config.deploy_path}")


    def _fetch_mirror(self, ref: str) -> None:
        """Код версии через зеркало репозитория по ключу развёртывания.

        Ключ — только на чтение и только к этому репозиторию: в отличие от
        личного токена GitHub, его утечка не открывает ничего, кроме кода,
        который и так стоит на сервере. Зеркало держится в .fleet и при каждом
        обновлении лишь догружает новое.
        """
        mirror = self.config.state_dir / "mirror.git"
        known_hosts = self.config.state_dir / "known_hosts"
        ssh = (
            f"ssh -i {self.config.deploy_key} -o IdentitiesOnly=yes "
            f"-o StrictHostKeyChecking=accept-new -o UserKnownHostsFile={known_hosts}"
        )
        if not (mirror / "HEAD").exists():
            self._cmd("git", "-c", f"core.sshCommand={ssh}", "clone", "--mirror", self.config.git_url, str(mirror))
        else:
            self._cmd("git", "-c", f"core.sshCommand={ssh}", f"--git-dir={mirror}", "remote", "update", "--prune")
        code, listing = self.run(
            ("git", f"--git-dir={mirror}", "ls-tree", "--name-only", ref), self.config.deploy_path
        )
        if code != 0:
            raise RuntimeError(f"версии {ref} нет в репозитории")
        present = set(listing.split())
        items = [item for item in self.config.deploy_items if item in present]
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "release.tar.gz"
            self._cmd("git", f"--git-dir={mirror}", "archive", "--format=tar.gz", "-o", str(archive), ref, "--", *items)
            _extract(archive, self.config.deploy_path, self.config.deploy_items)
        self._say(f"код версии {ref} разложен в {self.config.deploy_path}")


_SECRET_NAMES = frozenset({".env", "license.key"})


def _skip_secrets(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
    name = Path(info.name).name
    if name in _SECRET_NAMES or name.endswith((".pem", ".sqlite3")) or "__pycache__" in info.name:
        return None
    return info


def _extract(archive: Path, dest: Path, items: Sequence[str], *, strip_root: bool = False) -> None:
    """Разложить из архива только то, что деплой и так раскладывает.

    Архив GitHub содержит весь репозиторий в каталоге ``владелец-репо-коммит/``;
    берём из него ровно ``FLEET_DEPLOY_ITEMS``. Пути со ``..``, абсолютные и
    ссылки пропускаем: архив пришёл по сети, и распаковать его поверх
    ``/etc`` не должно получиться ни при каком содержимом.
    """
    allowed = set(items)
    dest = dest.resolve()
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar.getmembers():
            parts = Path(member.name).parts
            if strip_root:
                parts = parts[1:]
            if not parts or parts[0] not in allowed:
                continue
            if member.issym() or member.islnk() or member.isdev() or ".." in parts or Path(member.name).is_absolute():
                continue
            target = dest.joinpath(*parts).resolve()
            if dest not in target.parents:
                continue
            if _skip_secrets(member) is None:
                continue
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            source = tar.extractfile(member)
            if source is None:
                continue
            with source, target.open("wb") as out:
                shutil.copyfileobj(source, out)


def _seconds_since(stamp: str) -> float | None:
    """Секунд с момента из docker inspect (``2026-12-02T11:55:50.661930211Z``)."""
    try:
        moment = datetime.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return (datetime.now(timezone.utc) - moment).total_seconds()


def _last_error(lines: Sequence[str]) -> str:
    """Самая информативная строка ошибки: последняя строка вида «XxxError: …»."""
    for line in reversed(lines):
        text = line.strip()
        if re.match(r"^[\w.]+(Error|Exception|Exit)\b.*:", text) or text.startswith(("CRITICAL", "FATAL")):
            return text[:300]
    for line in reversed(lines):
        if _ERROR_LINE_RE.search(line):
            return line.strip()[:300]
    return ""


def _app_problems(report: str) -> list[str]:
    """Пункты «ИТОГ» из отчёта приложения (cbmail.diagnostics)."""
    out = []
    for line in report.splitlines():
        if not line.strip():
            break
        match = re.match(r"^\s+\d+\.\s+(.*)$", line)
        if match:
            out.append(match.group(1))
    return out


def fit_log(text: str, limit: int) -> str:
    """Уложить журнал в предел, сохранив начало (там ИТОГ) и конец."""
    if len(text) <= limit:
        return text
    marker = "\n…[вырезано {} символов]…\n"
    keep = limit - len(marker) - 10
    head = keep * 2 // 3
    tail = keep - head
    return text[:head] + marker.format(len(text) - head - tail) + text[-tail:]


_VERSION_RE = re.compile(r'^version\s*=\s*"([^"]+)"', re.MULTILINE)


def installed_version(deploy_path: Path) -> str:
    try:
        match = _VERSION_RE.search((deploy_path / "app" / "pyproject.toml").read_text(encoding="utf-8"))
    except OSError:
        return "неизвестна"
    return match.group(1) if match else "неизвестна"


# --- Связь с Gravity -------------------------------------------------------------


def _post(config: AgentConfig, path: str, body: dict) -> dict:
    request = urllib.request.Request(
        f"{config.url}{path}",
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {config.token}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8") or "{}")


def poll_once(config: AgentConfig, state: AgentState, post: Callable[[AgentConfig, str, dict], dict] = _post) -> int:
    """Один опрос: забрать задания, выполнить, отчитаться. Возвращает их число."""
    version = installed_version(config.deploy_path)
    answer = post(
        config,
        "/api/mailer-fleet/agent/poll",
        {
            "version": version,
            "hostname": socket.gethostname(),
            # Gravity показывает эти пути в интерфейсе и не выписывает задание
            # на очистку другого каталога; агент всё равно проверяет сам.
            "clean_paths": [str(p) for p in config.clean_paths],
        },
    )
    handled = 0
    for envelope in answer.get("jobs") or []:
        handled += 1
        job_id = ""
        try:
            job = verify_job(
                envelope, public_key=config.public_key, node_id=config.node_id, seen_nonces=set(state.nonces)
            )
            job_id = job.id
            # Метку запоминаем ДО выполнения: если агент упадёт посреди
            # обновления, после перезапуска то же задание не начнётся заново.
            state.remember(job.nonce, job.expires_at)
            executor = Executor(config, state)
            try:
                log = executor.execute(job)
                status = "done"
            except Exception as exc:
                log = "\n".join([*executor.log, f"ошибка: {exc}"])
                status = "failed"
        except JobRejected as exc:
            job_id = str(_unverified_id(envelope))
            log, status = f"задание отклонено: {exc}", "rejected"
            logger.warning(log)
        report = {
            "job_id": job_id,
            "status": status,
            "log": fit_log(log, REPORT_LOG_LIMIT),
            "version": installed_version(config.deploy_path),
        }
        try:
            post(config, "/api/mailer-fleet/agent/report", report)
        except urllib.error.HTTPError as exc:
            # Gravity старой версии не принимает длинный журнал (400) — шлём
            # сокращённый, иначе задание навсегда осталось бы «в работе».
            if exc.code != 400 or len(report["log"]) <= REPORT_LOG_FALLBACK:
                raise
            report["log"] = fit_log(log, REPORT_LOG_FALLBACK)
            post(config, "/api/mailer-fleet/agent/report", report)
    return handled


def _unverified_id(envelope: dict) -> str:
    # Только чтобы сервер понял, какое задание отклонено. Ничего, кроме id, из
    # неподтверждённого задания не берём.
    try:
        return str(json.loads(envelope.get("payload") or "{}").get("id") or "")
    except (ValueError, AttributeError):
        return ""


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config = AgentConfig.from_env()
    if not config.enabled:
        logger.info("Агент выключен (FLEET_ENABLED не задан) — выходим.")
        return
    problems = config.problems()
    if problems:
        for problem in problems:
            logger.error("Агент не запущен: %s", problem)
        raise SystemExit(2)
    state = AgentState.load(config.state_dir)
    logger.info("Агент запущен: узел %s, опрос %s раз в %s с", config.node_id, config.url, config.interval)
    while True:
        try:
            poll_once(config, state)
        except Exception:
            # Gravity недоступна или ответила мусором — это не повод умирать:
            # следующий опрос через минуту.
            logger.warning("Опрос не удался", exc_info=True)
        time.sleep(config.interval)


if __name__ == "__main__":
    main()
