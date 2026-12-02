"""Агент обновлений: подпись, адресат, срок, повтор, белый список.

Агент выполняет на сервере рассыльщика то, что ему прислали по сети, поэтому
проверки здесь — граница безопасности, а не удобство.
"""

from __future__ import annotations

import base64
import io
import json
import tarfile
import time
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from cbmail import fleet_agent as fa

KEY = Ed25519PrivateKey.generate()
PUB = KEY.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
NODE = "node-42k"


def sign(payload: dict, key: Ed25519PrivateKey = KEY) -> dict:
    raw = json.dumps(payload, ensure_ascii=False)
    return {"payload": raw, "signature": base64.b64encode(key.sign(raw.encode("utf-8"))).decode()}


def job(**overrides) -> dict:
    now = time.time()
    data = {
        "id": "j1",
        "node_id": NODE,
        "action": "diagnostics",
        "params": {},
        "nonce": "n" * 32,
        "issued_at": now - 5,
        "expires_at": now + 600,
    }
    data.update(overrides)
    return data


def verify(envelope: dict, seen: set[str] | None = None) -> fa.Job:
    return fa.verify_job(envelope, public_key=PUB, node_id=NODE, seen_nonces=seen or set())


class TestVerifyJob:
    def test_valid_job_accepted(self) -> None:
        assert verify(sign(job())).action == "diagnostics"

    def test_iso_dates_accepted(self) -> None:
        envelope = sign(job(issued_at="2026-11-27T20:00:00Z", expires_at="2026-11-27T20:30:00Z"))
        accepted = fa.verify_job(
            envelope,
            public_key=PUB,
            node_id=NODE,
            seen_nonces=set(),
            now=datetime(2026, 11, 27, 20, 1, tzinfo=timezone.utc).timestamp(),
        )
        assert accepted.id == "j1"

    def test_tampered_payload_rejected(self) -> None:
        envelope = sign(job())
        envelope["payload"] = envelope["payload"].replace("diagnostics", "clean_path")
        with pytest.raises(fa.JobRejected, match="подпись"):
            verify(envelope)

    def test_foreign_key_rejected(self) -> None:
        with pytest.raises(fa.JobRejected, match="подпись"):
            verify(sign(job(), Ed25519PrivateKey.generate()))

    def test_missing_signature_rejected(self) -> None:
        with pytest.raises(fa.JobRejected):
            verify({"payload": json.dumps(job())})

    def test_other_node_rejected(self) -> None:
        with pytest.raises(fa.JobRejected, match="другому узлу"):
            verify(sign(job(node_id="node-gn")))

    def test_expired_rejected(self) -> None:
        with pytest.raises(fa.JobRejected, match="истёк"):
            verify(sign(job(issued_at=time.time() - 700, expires_at=time.time() - 1)))

    def test_too_long_lifetime_rejected(self) -> None:
        with pytest.raises(fa.JobRejected, match="неправдоподобный"):
            verify(sign(job(expires_at=time.time() + 7 * 86400)))

    def test_replay_rejected(self) -> None:
        with pytest.raises(fa.JobRejected, match="повтор"):
            verify(sign(job()), seen={"n" * 32})

    @pytest.mark.parametrize("action", ["shell", "exec", "", None, "update; rm -rf /"])
    def test_unknown_action_rejected(self, action) -> None:
        with pytest.raises(fa.JobRejected, match="неизвестное действие"):
            verify(sign(job(action=action)))


class TestParams:
    @pytest.mark.parametrize("ref", ["main", "v1.1.0", "release/2026-11", "a1b2c3d"])
    def test_good_refs(self, ref: str) -> None:
        assert fa.validate_ref(ref) == ref

    @pytest.mark.parametrize("ref", ["--upload-pack=x", "main; reboot", "../etc", "", "a b", None, 5])
    def test_bad_refs(self, ref) -> None:
        with pytest.raises(fa.JobRejected):
            fa.validate_ref(ref)

    def test_clean_path_only_from_whitelist(self, tmp_path: Path) -> None:
        cache = tmp_path / "cache"
        cache.mkdir()
        allowed = [cache]
        assert fa.resolve_clean_path(str(cache), allowed, tmp_path) == cache.resolve()
        with pytest.raises(fa.JobRejected, match="FLEET_CLEAN_PATHS"):
            fa.resolve_clean_path(str(tmp_path), allowed, tmp_path)
        with pytest.raises(fa.JobRejected, match="FLEET_CLEAN_PATHS"):
            fa.resolve_clean_path(str(cache / ".." / ".."), allowed, tmp_path)
        with pytest.raises(fa.JobRejected):
            fa.resolve_clean_path("", allowed, tmp_path)

    def test_deploy_root_never_cleaned(self, tmp_path: Path) -> None:
        with pytest.raises(fa.JobRejected, match="нельзя"):
            fa.resolve_clean_path(str(tmp_path), [tmp_path], tmp_path)


def _config(tmp_path: Path, **overrides) -> fa.AgentConfig:
    env = {
        "FLEET_ENABLED": "1",
        "FLEET_URL": "https://crm.example",
        "FLEET_TOKEN": "t",
        "FLEET_PUBKEY": PUB.hex(),
        "FLEET_NODE_ID": NODE,
        "DEPLOY_PATH": str(tmp_path),
        "FLEET_SERVICES": "web worker",
        "FLEET_CLEAN_PATHS": str(tmp_path / "cache"),
        "FLEET_DEPLOY_ITEMS": "app",
    }
    env.update(overrides)
    return fa.AgentConfig.from_env(env)


class FakeRunner:
    def __init__(self, fail_on: str | None = None) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.fail_on = fail_on

    def __call__(self, args, cwd):
        self.calls.append(tuple(args))
        if self.fail_on and self.fail_on in args:
            return 1, "ошибка"
        return 0, ""


class TestExecutor:
    def test_config_disabled_by_default(self) -> None:
        assert not fa.AgentConfig.from_env({}).enabled

    def test_config_problems(self, tmp_path: Path) -> None:
        assert _config(tmp_path).problems() == []
        assert _config(tmp_path, FLEET_URL="http://crm.example").problems()

    def test_clean_path_removes_contents_only(self, tmp_path: Path) -> None:
        cache = tmp_path / "cache"
        (cache / "sub").mkdir(parents=True)
        (cache / "a.log").write_text("x" * 2048)
        (cache / "sub" / "b").write_text("y")
        outside = tmp_path / "keep.txt"
        outside.write_text("важное")
        if _can_symlink(tmp_path):
            (cache / "link").symlink_to(outside)
        executor = fa.Executor(_config(tmp_path), fa.AgentState(path=tmp_path / "s.json"), FakeRunner())
        executor.execute(fa.Job("j", "clean_path", {"path": str(cache)}, "n" * 32, time.time() + 60))
        assert cache.exists() and not any(cache.iterdir())
        assert outside.read_text() == "важное"

    def test_restart_uses_configured_services(self, tmp_path: Path) -> None:
        runner = FakeRunner()
        executor = fa.Executor(_config(tmp_path), fa.AgentState(path=tmp_path / "s.json"), runner, health=lambda: True)
        executor.execute(fa.Job("j", "restart", {}, "n" * 32, time.time() + 60))
        assert runner.calls == [("docker", "compose", "-f", "docker-compose.yaml", "restart", "web", "worker")]

    def test_failed_update_rolls_back_archive(self, tmp_path: Path, monkeypatch) -> None:
        (tmp_path / "app").mkdir()
        (tmp_path / "app" / "code.py").write_text("старая версия")

        def broken_fetch(self, ref):
            (self.config.deploy_path / "app" / "code.py").write_text("новая версия")

        monkeypatch.setattr(fa.Executor, "_fetch", broken_fetch)
        health = iter([False, True])
        state = fa.AgentState(path=tmp_path / ".fleet" / "state.json")
        executor = fa.Executor(_config(tmp_path), state, FakeRunner(), health=lambda: next(health))
        with pytest.raises(RuntimeError, match="прежнюю версию"):
            executor.execute(fa.Job("j", "update", {"ref": "v1.1.0"}, "n" * 32, time.time() + 60))
        assert (tmp_path / "app" / "code.py").read_text() == "старая версия"

    def test_successful_update_allows_rollback(self, tmp_path: Path, monkeypatch) -> None:
        (tmp_path / "app").mkdir()
        (tmp_path / "app" / "code.py").write_text("1.0")
        monkeypatch.setattr(
            fa.Executor, "_fetch", lambda self, ref: (self.config.deploy_path / "app" / "code.py").write_text("1.1")
        )
        state = fa.AgentState(path=tmp_path / ".fleet" / "state.json")
        cfg = _config(tmp_path)
        fa.Executor(cfg, state, FakeRunner(), health=lambda: True).execute(
            fa.Job("j", "update", {"ref": "v1.1.0"}, "n" * 32, time.time() + 60)
        )
        assert (tmp_path / "app" / "code.py").read_text() == "1.1"
        assert state.current == "v1.1.0" and state.previous.startswith("archive:")
        fa.Executor(cfg, state, FakeRunner(), health=lambda: True).execute(
            fa.Job("j2", "rollback", {}, "m" * 32, time.time() + 60)
        )
        assert (tmp_path / "app" / "code.py").read_text() == "1.0"

    def test_rollback_without_previous_fails(self, tmp_path: Path) -> None:
        executor = fa.Executor(_config(tmp_path), fa.AgentState(path=tmp_path / "s.json"), FakeRunner())
        with pytest.raises(RuntimeError, match="некуда"):
            executor.execute(fa.Job("j", "rollback", {}, "n" * 32, time.time() + 60))


def _can_symlink(tmp_path: Path) -> bool:
    probe = tmp_path / "_probe"
    try:
        probe.symlink_to(tmp_path)
    except OSError:
        return False
    probe.unlink()
    return True


def test_extract_skips_traversal_and_secrets(tmp_path: Path) -> None:
    archive = tmp_path / "r.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for name, data in [
            ("repo-abc/app/ok.py", b"ok"),
            ("repo-abc/app/../../evil.py", b"evil"),
            ("repo-abc/app/.env", b"SECRET=1"),
            ("repo-abc/other/x.py", b"x"),
        ]:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    dest = tmp_path / "deploy"
    dest.mkdir()
    fa._extract(archive, dest, ["app"], strip_root=True)
    assert (dest / "app" / "ok.py").read_bytes() == b"ok"
    assert not (tmp_path / "evil.py").exists()
    assert not (dest / "app" / ".env").exists()
    assert not (dest / "other").exists()


def test_poll_reports_rejected_job(tmp_path: Path) -> None:
    sent: list[tuple[str, dict]] = []

    def post(config, path, body):
        sent.append((path, body))
        if path.endswith("/poll"):
            return {"jobs": [sign(job(action="shell", id="bad"))]}
        return {}

    state = fa.AgentState(path=tmp_path / "s.json")
    assert fa.poll_once(_config(tmp_path), state, post=post) == 1
    report = sent[-1][1]
    assert sent[-1][0] == "/api/mailer-fleet/agent/report"
    assert report["job_id"] == "bad" and report["status"] == "rejected"
    assert "неизвестное действие" in report["log"]


def test_signature_from_gravity_is_accepted() -> None:
    """Подпись, которую ставит Gravity (Node crypto), проверяется здесь байт в байт.

    Тот же пример — в server/tests/mailer-fleet.test.ts в gravity-rpa-crm.
    """
    payload = (
        '{"id":"job1","node_id":"node1","action":"restart","params":{},'
        '"nonce":"0123456789abcdef0123456789abcdef","issued_at":1795896000,"expires_at":1795897800}'
    )
    envelope = {
        "payload": payload,
        "signature": "hY3+GGMGnSngWzfWipFpjfjZoJuMEpfziEkJuu3LHVAlBXsakI+28UOhsUXOsEnOjTKNEYt1ZwvO72q4kOQcCA==",
    }
    accepted = fa.verify_job(
        envelope,
        public_key=bytes.fromhex("03a107bff3ce10be1d70dd18e74bc09967e4d6309ba50d5f1ddc8664125531b8"),
        node_id="node1",
        seen_nonces=set(),
        now=1795896060,
    )
    assert accepted.action == "restart"


def test_connection_read_from_fleet_env_file(tmp_path: Path) -> None:
    """Токен и ключ деплой кладёт в .fleet/agent.env — агент берёт их оттуда."""
    (tmp_path / ".fleet").mkdir()
    (tmp_path / ".fleet" / "agent.env").write_text(
        "# от деплоя\nFLEET_ENABLED=1\nFLEET_URL=https://crm.example\nFLEET_TOKEN=mft_1\n"
        f"FLEET_NODE_ID={NODE}\nFLEET_PUBKEY={PUB.hex()}\nмусор\n",
        encoding="utf-8",
    )
    (tmp_path / ".fleet" / "deploy_key").write_text("ключ")
    cfg = fa.AgentConfig.from_env({"DEPLOY_PATH": str(tmp_path), "FLEET_SERVICES": "web", "FLEET_TOKEN": ""})
    assert cfg.enabled and cfg.token == "mft_1" and cfg.node_id == NODE
    assert cfg.problems() == []
    assert cfg.deploy_key == tmp_path / ".fleet" / "deploy_key"
    # Окружение контейнера главнее файла.
    assert fa.AgentConfig.from_env({"DEPLOY_PATH": str(tmp_path), "FLEET_TOKEN": "mft_env"}).token == "mft_env"


def test_update_through_mirror_uses_deploy_key(tmp_path: Path) -> None:
    (tmp_path / ".fleet").mkdir()
    (tmp_path / ".fleet" / "deploy_key").write_text("ключ")
    cfg = _config(tmp_path, FLEET_GIT_URL="git@github.com:o/r.git")
    runner = FakeRunner()
    executor = fa.Executor(cfg, fa.AgentState(path=tmp_path / "s.json"), runner)
    # Поддельный git архива не создаёт, распаковка падает — важно лишь, какие
    # команды и с каким ключом звались.
    with pytest.raises((OSError, tarfile.TarError)):
        executor._fetch_mirror("v1.1.0")
    clone = runner.calls[0]
    assert clone[:2] == ("git", "-c") and "clone" in clone and "--mirror" in clone
    assert str(tmp_path / ".fleet" / "deploy_key") in clone[2]


# --- Диагностика ------------------------------------------------------------------

_CRASH_LOG = """Зависимости готовы
Traceback (most recent call last):
  File "/usr/local/lib/python3.12/site-packages/kombu/transport/redis.py", line 119, in <module>
    from packaging.version import Version
ModuleNotFoundError: No module named 'packaging'"""

_APP_REPORT = """ИТОГ
  1. Воркер рассылок (cbmail-worker) не отвечает — письма не отправляются.

=== База данных ===
PostgreSQL: подключение есть"""


class ScriptedRunner:
    """Отвечает на команды по подстроке: первая совпавшая пара выигрывает."""

    def __init__(self, script: list[tuple[str, tuple[int, str]]]) -> None:
        self.script = script
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, args, cwd):
        self.calls.append(tuple(args))
        joined = " ".join(args)
        for needle, answer in self.script:
            if needle in joined:
                return answer
        return 0, ""


def _diag_config(tmp_path: Path) -> fa.AgentConfig:
    return _config(
        tmp_path,
        FLEET_SERVICES="web worker",
        FLEET_DIAG_SERVICE="web",
        FLEET_DIAG_COMMAND="python -m cbmail.diagnostics",
    )


def test_diagnostics_reports_crash_loop_with_reason(tmp_path: Path) -> None:
    started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    runner = ScriptedRunner(
        [
            ("service=web", (0, "aaa\n")),
            ("service=worker", (0, "bbb\n")),
            ("}} aaa", (0, "running|false|0|0|false|2026-12-01T13:18:51Z|\n")),
            ("}} bbb", (0, f"restarting|true|1|1315|false|{started}|\n")),
            ("logs --tail 300 aaa", (0, "INFO: GET /health 200\n")),
            ("cbmail.diagnostics", (0, _APP_REPORT)),
        ]
    )
    # Логи воркера отдаём отдельно: подстрока «bbb» выше перехватила бы их.
    runner.script.insert(0, ("logs --tail 300 bbb", (0, _CRASH_LOG)))
    executor = fa.Executor(_diag_config(tmp_path), fa.AgentState(path=tmp_path / "s.json"), runner, health=lambda: True)
    log = executor.execute(fa.Job("j", "diagnostics", {}, "n" * 32, time.time() + 60))

    summary = log.split("\n\n")[0]
    assert summary.startswith("ИТОГ")
    assert "worker падает и перезапускается по кругу (перезапусков: 1315, код выхода 1)" in summary
    assert "ModuleNotFoundError: No module named 'packaging'" in summary
    assert "Воркер рассылок (cbmail-worker) не отвечает" in summary
    assert "from packaging.version import Version" in log  # хвост лога упавшего контейнера
    assert ("docker", "compose", "-f", "docker-compose.yaml", "exec", "-T", "web",
            "python", "-m", "cbmail.diagnostics") in runner.calls


def test_diagnostics_survives_failing_commands(tmp_path: Path) -> None:
    runner = FakeRunner(fail_on="docker")
    state = fa.AgentState(path=tmp_path / "s.json")
    executor = fa.Executor(_diag_config(tmp_path), state, runner, health=lambda: False)
    log = executor.execute(fa.Job("j", "diagnostics", {}, "n" * 32, time.time() + 60))
    assert log.startswith("ИТОГ")
    assert "Веб-интерфейс не отвечает" in log
    assert "Контейнера web нет" in log and "Контейнера worker нет" in log


def test_fit_log_keeps_summary_and_tail() -> None:
    text = "ИТОГ\n" + "x" * 50000 + "\nконец"
    fitted = fa.fit_log(text, 9500)
    assert len(fitted) <= 9500
    assert fitted.startswith("ИТОГ") and fitted.endswith("конец") and "вырезано" in fitted
    assert fa.fit_log("коротко", 100) == "коротко"


def test_report_retries_short_log_on_old_gravity(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path)
    state = fa.AgentState(path=tmp_path / "s.json")
    envelope = sign(job(node_id=cfg.node_id))
    monkeypatch.setattr(fa, "verify_job", lambda *a, **k: fa.Job("j", "diagnostics", {}, "n" * 32, time.time() + 60))
    monkeypatch.setattr(fa.Executor, "execute", lambda self, job: "ИТОГ\n" + "y" * 20000)
    sent: list[int] = []

    def post(config, path, body):
        if path.endswith("/poll"):
            return {"jobs": [envelope]}
        sent.append(len(body["log"]))
        if len(body["log"]) > 10000:
            raise urllib.error.HTTPError(path, 400, "too long", {}, None)
        return {"ok": True}

    fa.poll_once(cfg, state, post=post)
    assert sent[0] > 10000 and sent[1] <= fa.REPORT_LOG_FALLBACK
