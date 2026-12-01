"""Тесты отправки кампании — самая ответственная часть системы.

SMTP подменяется заглушкой: проверяется логика отправки, а не работа сети.
Каждый тест с меткой ``regression`` воспроизводит дефект Django-версии,
приводивший к неотправленной или, что хуже, дважды отправленной рассылке.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from cbmail.db.models import Campaign, CampaignLog
from cbmail.services import campaign_sender
from cbmail.services.campaign_sender import (
    CampaignNotSendable,
    find_due_campaigns,
    recover_stuck_campaigns,
    send_campaign,
)
from cbmail.smtp.sender import SmtpConnectionError, SmtpRecipientError

UTC = timezone.utc
NOW = datetime(2026, 7, 31, 12, 0, tzinfo=UTC)


class FakeSmtp:
    """Заглушка SMTP-сессии: запоминает адреса и умеет падать по сценарию."""

    def __init__(self, fail_for: dict[str, Exception] | None = None) -> None:
        self.sent: list[str] = []
        self.fail_for = fail_for or {}
        self.connections = 0

    def __call__(self, credentials: object) -> FakeSmtp:
        self.connections += 1
        return self

    def __enter__(self) -> FakeSmtp:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None

    def send(self, message: object, to: str) -> None:
        if to in self.fail_for:
            raise self.fail_for[to]
        self.sent.append(to)


@pytest.fixture
def smtp(monkeypatch: pytest.MonkeyPatch) -> FakeSmtp:
    fake = FakeSmtp()
    monkeypatch.setattr(campaign_sender, "SmtpSession", fake)
    return fake


def _now() -> datetime:
    return NOW


def _no_sleep(_: float) -> None:
    return None


def _send(db: Session, campaign_id: int, **kwargs: object):
    return send_campaign(
        db, campaign_id, sleep=_no_sleep, now=_now, **kwargs  # type: ignore[arg-type]
    )


class TestHappyPath:
    def test_sends_to_all_recipients(self, db: Session, make_campaign, smtp: FakeSmtp) -> None:
        campaign = make_campaign(recipient_emails="a@x.ru, b@x.ru, c@x.ru")

        result = _send(db, campaign.id)

        assert smtp.sent == ["a@x.ru", "b@x.ru", "c@x.ru"]
        assert result.sent == 3
        assert result.failed == 0

    def test_marks_campaign_sent(self, db: Session, make_campaign, smtp: FakeSmtp) -> None:
        campaign = make_campaign()
        _send(db, campaign.id)

        db.expire_all()
        refreshed = db.get(Campaign, campaign.id)
        assert refreshed is not None
        assert refreshed.status == "sent"
        assert refreshed.sent_at is not None

    def test_writes_log_per_recipient(self, db: Session, make_campaign, smtp: FakeSmtp) -> None:
        campaign = make_campaign(recipient_emails="a@x.ru, b@x.ru")
        _send(db, campaign.id)

        logs = db.execute(
            select(CampaignLog).where(CampaignLog.campaign_id == campaign.id)
        ).scalars().all()
        assert {log.email for log in logs} == {"a@x.ru", "b@x.ru"}
        assert all(log.status == "sent" for log in logs)

    @pytest.mark.regression
    def test_uses_single_connection_per_batch(
        self, db: Session, make_campaign, smtp: FakeSmtp
    ) -> None:
        """Раньше на каждое письмо приходилось по два подключения с авторизацией.

        Провайдеры блокировали такую активность как подозрительную, а скорость
        рассылки падала вдвое.
        """
        campaign = make_campaign(recipient_emails="a@x.ru, b@x.ru, c@x.ru", message_count=50)
        _send(db, campaign.id)

        assert smtp.connections == 1

    def test_counters_are_updated(self, db: Session, make_campaign, smtp: FakeSmtp) -> None:
        campaign = make_campaign(recipient_emails="a@x.ru, b@x.ru")
        _send(db, campaign.id)

        db.expire_all()
        refreshed = db.get(Campaign, campaign.id)
        assert refreshed is not None
        assert refreshed.sent_count == 2
        assert refreshed.total_recipients == 2


class TestDoubleSendProtection:
    @pytest.mark.regression
    def test_second_concurrent_run_is_rejected(
        self, db: Session, make_campaign, smtp: FakeSmtp
    ) -> None:
        """Кампания в статусе «Отправляется» не может быть запущена второй раз.

        Проверка статуса и его установка выполнялись раздельно, поэтому двойной
        клик или повторная доставка задачи Celery запускали ДВЕ параллельные
        отправки с первого получателя — пользователи получали письма дважды.
        """
        campaign = make_campaign(status="sending")

        with pytest.raises(CampaignNotSendable, match="уже выполняется"):
            _send(db, campaign.id, force=True)

        assert smtp.sent == []

    @pytest.mark.regression
    def test_force_does_not_resend_already_sent_campaign(
        self, db: Session, make_campaign, smtp: FakeSmtp
    ) -> None:
        """``force`` не должен обходить защиту от повторной отправки.

        Кнопка «Отправить сейчас» ставит задачу в очередь. Если за время
        ожидания расписание отправило кампанию само, форс-запуск рассылал всё
        повторно по всей базе.
        """
        campaign = make_campaign(status="sent")

        with pytest.raises(CampaignNotSendable, match="уже отправлена"):
            _send(db, campaign.id, force=True)

        assert smtp.sent == []

    @pytest.mark.regression
    def test_resume_skips_already_delivered(
        self, db: Session, make_campaign, smtp: FakeSmtp
    ) -> None:
        """Возобновление отменённой кампании не шлёт повторно тем, кто получил."""
        campaign = make_campaign(recipient_emails="a@x.ru, b@x.ru, c@x.ru", status="cancelled")
        db.add(CampaignLog(campaign_id=campaign.id, email="a@x.ru", status="sent"))
        db.commit()

        result = _send(db, campaign.id, force=True)

        assert smtp.sent == ["b@x.ru", "c@x.ru"]
        assert result.sent == 2

    @pytest.mark.regression
    def test_resume_matches_already_sent_case_insensitively(
        self, db: Session, make_campaign, smtp: FakeSmtp
    ) -> None:
        """Лог сравнивался точным совпадением, а стоп-лист — нет.

        Адрес, записанный в логе в другом регистре, получал письмо повторно.
        """
        campaign = make_campaign(recipient_emails="Ivan@Mail.ru, b@x.ru", status="cancelled")
        db.add(CampaignLog(campaign_id=campaign.id, email="ivan@mail.ru", status="sent"))
        db.commit()

        _send(db, campaign.id, force=True)

        assert smtp.sent == ["b@x.ru"]

    def test_fully_delivered_campaign_completes_without_error(
        self, db: Session, make_campaign, smtp: FakeSmtp
    ) -> None:
        campaign = make_campaign(recipient_emails="a@x.ru", status="cancelled")
        db.add(CampaignLog(campaign_id=campaign.id, email="a@x.ru", status="sent"))
        db.commit()

        result = _send(db, campaign.id, force=True)

        assert result.already_complete
        db.expire_all()
        assert db.get(Campaign, campaign.id).status == "sent"  # type: ignore[union-attr]


class TestStopList:
    def test_global_stoplist_blocks_recipient(
        self, db: Session, make_campaign, smtp: FakeSmtp, stoplist
    ) -> None:
        stoplist.list = "b@x.ru"
        db.commit()
        campaign = make_campaign(recipient_emails="a@x.ru, b@x.ru")

        _send(db, campaign.id)

        assert smtp.sent == ["a@x.ru"]

    @pytest.mark.regression
    def test_stoplist_is_case_insensitive(
        self, db: Session, make_campaign, smtp: FakeSmtp, stoplist
    ) -> None:
        stoplist.list = "IVAN@MAIL.RU"
        db.commit()
        campaign = make_campaign(recipient_emails="ivan@mail.ru, b@x.ru")

        _send(db, campaign.id)

        assert smtp.sent == ["b@x.ru"]

    def test_campaign_stoplist_blocks_recipient(
        self, db: Session, make_campaign, smtp: FakeSmtp
    ) -> None:
        campaign = make_campaign(recipient_emails="a@x.ru, b@x.ru", stop_list="a@x.ru")

        _send(db, campaign.id)

        assert smtp.sent == ["b@x.ru"]

    def test_unsubscribe_is_scoped_to_sender_domain(
        self, db: Session, make_campaign, smtp: FakeSmtp
    ) -> None:
        """Отписка от одного отправителя не блокирует письма другого.

        Отправитель кампании — ``sender@example.com`` (домен ``example.com``).
        Адрес, отписавшийся от домена ``other.ru``, должен получить письмо;
        отписавшийся от ``example.com`` — нет.
        """
        from cbmail.db.models import Unsubscribe

        db.add(Unsubscribe(email="a@x.ru", scope="other.ru"))     # другой отправитель
        db.add(Unsubscribe(email="b@x.ru", scope="example.com"))  # этот отправитель
        db.commit()

        campaign = make_campaign(recipient_emails="a@x.ru, b@x.ru")
        _send(db, campaign.id)

        assert smtp.sent == ["a@x.ru"]

    def test_global_unsubscribe_blocks_every_sender(
        self, db: Session, make_campaign, smtp: FakeSmtp
    ) -> None:
        """Отписка без области (старые письма) действует на всех отправителей."""
        from cbmail.db.models import Unsubscribe

        db.add(Unsubscribe(email="b@x.ru", scope=""))
        db.commit()

        campaign = make_campaign(recipient_emails="a@x.ru, b@x.ru")
        _send(db, campaign.id)

        assert smtp.sent == ["a@x.ru"]

    @pytest.mark.regression
    def test_duplicate_recipients_get_one_email(
        self, db: Session, make_campaign, smtp: FakeSmtp
    ) -> None:
        """Список получателей не дедуплицировался — дубли получали два письма."""
        campaign = make_campaign(recipient_emails="a@x.ru, a@x.ru, A@X.RU")

        _send(db, campaign.id)

        assert smtp.sent == ["a@x.ru"]


class TestFailures:
    def test_permanent_failure_is_logged_and_send_continues(
        self, db: Session, make_campaign, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeSmtp(
            fail_for={"bad@x.ru": SmtpRecipientError("Адрес не существует", permanent=True)}
        )
        monkeypatch.setattr(campaign_sender, "SmtpSession", fake)
        campaign = make_campaign(recipient_emails="a@x.ru, bad@x.ru, c@x.ru")

        result = _send(db, campaign.id)

        assert fake.sent == ["a@x.ru", "c@x.ru"]
        assert result.sent == 2
        assert result.failed == 1

    @pytest.mark.regression
    def test_connection_loss_reconnects_and_continues(
        self, db: Session, make_campaign, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Обрыв соединения на одном адресе не должен «съедать» идущих за ним.

        Провайдеры (в частности mail.ru) периодически рвут соединение на
        очередном письме. Раньше все адреса ПОСЛЕ оборвавшегося молча
        пропускались, а кампания помечалась «Отправлена» — эти люди не получали
        письмо никогда. Теперь соединение переоткрывается и отправка
        продолжается со следующего адреса.
        """
        fake = FakeSmtp(fail_for={"b@x.ru": SmtpConnectionError("Соединение разорвано")})
        monkeypatch.setattr(campaign_sender, "SmtpSession", fake)
        campaign = make_campaign(recipient_emails="a@x.ru, b@x.ru, c@x.ru, d@x.ru")

        result = _send(db, campaign.id)

        failed = db.execute(
            select(CampaignLog.email).where(
                CampaignLog.campaign_id == campaign.id, CampaignLog.status == "failed"
            )
        ).scalars().all()
        # Неудачным помечен только тот адрес, на котором реально оборвалось.
        assert failed == ["b@x.ru"]
        # Идущие ПОСЛЕ обрыва адреса отправлены (соединение переоткрылось).
        sent = db.execute(
            select(CampaignLog.email).where(
                CampaignLog.campaign_id == campaign.id, CampaignLog.status == "sent"
            )
        ).scalars().all()
        assert set(sent) == {"a@x.ru", "c@x.ru", "d@x.ru"}
        assert result.sent == 3
        assert result.failed == 1
        # Все адреса обработаны за один заход — кампания завершена.
        db.expire_all()
        assert db.get(Campaign, campaign.id).status == "sent"  # type: ignore[union-attr]

    @pytest.mark.regression
    def test_server_unreachable_aborts_without_looping(
        self, db: Session, make_campaign, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Если SMTP-сервер вообще не открывается — кампания не зацикливается.

        Ни одного письма не ушло → возврат в «Черновик» с понятной причиной,
        а не бесконечные повторы.
        """

        class DeadSmtp:
            def __call__(self, creds: object) -> DeadSmtp:
                return self

            def __enter__(self) -> DeadSmtp:
                raise SmtpConnectionError("сервер недоступен")

            def __exit__(self, *exc: object) -> None:
                return None

            def send(self, *a: object) -> None:
                raise SmtpConnectionError("сервер недоступен")

        monkeypatch.setattr(campaign_sender, "SmtpSession", DeadSmtp())
        campaign = make_campaign(recipient_emails="a@x.ru, b@x.ru")

        result = _send(db, campaign.id)

        assert result.interrupted
        assert result.sent == 0
        db.expire_all()
        assert db.get(Campaign, campaign.id).status == "draft"  # type: ignore[union-attr]

    @pytest.mark.regression
    def test_campaign_without_recipients_returns_to_draft_keeping_schedule(
        self, db: Session, make_campaign, smtp: FakeSmtp
    ) -> None:
        """Расписание не должно стираться при ошибке подготовки.

        Старый код обнулял ``scheduled_time``, и пользователь молча терял
        назначенное им время отправки.
        """
        scheduled = NOW + timedelta(hours=5)
        campaign = make_campaign(recipient_emails="", scheduled_time=scheduled)

        with pytest.raises(CampaignNotSendable, match="Нет получателей"):
            _send(db, campaign.id)

        db.expire_all()
        refreshed = db.get(Campaign, campaign.id)
        assert refreshed is not None
        assert refreshed.status == "draft"
        assert refreshed.scheduled_time is not None

    @pytest.mark.regression
    def test_crash_does_not_leave_campaign_sending(
        self, db: Session, make_campaign, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Падение посреди отправки не должно «подвешивать» кампанию навсегда."""

        def explode(_: object) -> None:
            raise RuntimeError("неожиданный сбой")

        monkeypatch.setattr(campaign_sender, "SmtpSession", explode)
        campaign = make_campaign()

        with pytest.raises(RuntimeError):
            _send(db, campaign.id)

        db.expire_all()
        refreshed = db.get(Campaign, campaign.id)
        assert refreshed is not None
        assert refreshed.status == "draft"


class TestCancellation:
    def test_cancel_before_batch_stops_send(
        self, db: Session, make_campaign, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeSmtp()
        monkeypatch.setattr(campaign_sender, "SmtpSession", fake)
        campaign = make_campaign(recipient_emails="a@x.ru, b@x.ru, c@x.ru, d@x.ru", message_count=1)

        original = campaign_sender._must_stop
        calls = {"n": 0}

        def cancel_after_two(session: Session, campaign_id: int, run_token: str | None) -> bool:
            calls["n"] += 1
            # Отменяем после того, как ушли первые письма.
            if calls["n"] > 3:
                return True
            return original(session, campaign_id, run_token)

        monkeypatch.setattr(campaign_sender, "_must_stop", cancel_after_two)

        result = _send(db, campaign.id)

        assert result.stopped_by_user
        assert len(fake.sent) < 4
        db.expire_all()
        assert db.get(Campaign, campaign.id).status == "cancelled"  # type: ignore[union-attr]


class TestIntervalPacing:
    """Интервал между письмами соблюдается на всех путях (в т.ч. при обрывах)."""

    def test_interval_applied_between_all_recipients(
        self, db: Session, make_campaign, smtp: FakeSmtp
    ) -> None:
        slept: list[float] = []
        campaign = make_campaign(
            recipient_emails="a@x.ru, b@x.ru, c@x.ru", message_interval=600
        )

        campaign_sender.send_campaign(db, campaign.id, sleep=slept.append, now=_now)

        # Пауза перед 2-м и 3-м письмом (перед первым — не нужна). Спится она
        # кусками, чтобы «Стоп» замечался сразу, но в сумме — ровно интервал.
        assert sum(slept) == 1200
        assert max(slept) <= campaign_sender.STOP_POLL_SECONDS
        assert smtp.sent == ["a@x.ru", "b@x.ru", "c@x.ru"]

    @pytest.mark.regression
    def test_stop_during_long_pause_is_noticed_without_waiting_it_out(
        self, db: Session, make_campaign, smtp: FakeSmtp
    ) -> None:
        """«Стоп» посреди десятиминутной паузы срабатывает на ближайшей проверке.

        Претензия: остановленная кампания висит, а следующие стоят
        «Запланирована». Пауза спалась целиком, и всё это время рассылка
        держала место воркера.
        """
        campaign = make_campaign(recipient_emails="a@x.ru, b@x.ru, c@x.ru", message_interval=600)
        slept: list[float] = []

        def sleep_and_stop(seconds: float) -> None:
            slept.append(seconds)
            if len(slept) == 1:
                db.execute(
                    update(Campaign).where(Campaign.id == campaign.id).values(status="cancelled")
                )
                db.commit()

        campaign_sender.send_campaign(db, campaign.id, sleep=sleep_and_stop, now=_now)

        assert smtp.sent == ["a@x.ru"]
        assert slept == [campaign_sender.STOP_POLL_SECONDS]

    @pytest.mark.regression
    def test_paced_send_opens_fresh_connection_each_time(
        self, db: Session, make_campaign, smtp: FakeSmtp
    ) -> None:
        """При интервале соединение открывается заново перед каждым письмом.

        Претензия «Connection unexpectedly closed» на 2-м и 3-м письме при
        интервале 300 сек: почтовые серверы рвут простаивающую сессию, и
        отправка по старому сокету после паузы падала. Теперь на паузу
        соединение закрывается, а перед письмом открывается свежее.
        """
        campaign = make_campaign(
            recipient_emails="a@x.ru, b@x.ru, c@x.ru", message_interval=600
        )

        campaign_sender.send_campaign(db, campaign.id, sleep=lambda _s: None, now=_now)

        assert smtp.sent == ["a@x.ru", "b@x.ru", "c@x.ru"]
        # Свежее соединение перед каждым письмом (а не одно на всю пачку).
        assert smtp.connections == 3

    @pytest.mark.regression
    def test_interval_preserved_across_connection_drop(
        self, db: Session, make_campaign, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Пауза не должна теряться из-за обрыва соединения.

        Претензия «письма пришли все сразу, хотя выставлен интервал 600 сек»:
        раньше пауза стояла ПОСЛЕ письма и пропускалась при обрыве/переподключении,
        поэтому при частых обрывах письма уходили подряд. Теперь пауза — ПЕРЕД
        каждым письмом и соблюдается независимо от сбоев.
        """
        slept: list[float] = []
        fake = FakeSmtp(fail_for={"b@x.ru": SmtpConnectionError("обрыв")})
        monkeypatch.setattr(campaign_sender, "SmtpSession", fake)
        campaign = make_campaign(
            recipient_emails="a@x.ru, b@x.ru, c@x.ru", message_interval=600
        )

        campaign_sender.send_campaign(db, campaign.id, sleep=slept.append, now=_now)

        # Обрыв на b не съедает паузу перед c: две паузы по 600 сек.
        assert sum(slept) == 1200
        sent = db.execute(
            select(CampaignLog.email).where(
                CampaignLog.campaign_id == campaign.id, CampaignLog.status == "sent"
            )
        ).scalars().all()
        assert set(sent) == {"a@x.ru", "c@x.ru"}


class TestDailyLimit:
    """Суточный лимит писем на ящик — только явно включённый отправителем."""

    def test_no_limit_sends_all(self, db: Session, make_campaign, smtp: FakeSmtp, smtp_profile) -> None:
        smtp_profile.daily_limit = 0
        db.commit()
        campaign = make_campaign(recipient_emails="a@x.ru, b@x.ru, c@x.ru")

        result = _send(db, campaign.id)

        assert smtp.sent == ["a@x.ru", "b@x.ru", "c@x.ru"]
        assert not result.deferred

    def test_limit_caps_run_and_defers_remainder(
        self, db: Session, make_campaign, smtp: FakeSmtp, smtp_profile
    ) -> None:
        smtp_profile.send_limit_enabled = True
        smtp_profile.daily_limit = 2
        db.commit()
        campaign = make_campaign(recipient_emails="a@x.ru, b@x.ru, c@x.ru")

        result = _send(db, campaign.id)

        # За этот заход ушло только 2 адреса из 3.
        assert smtp.sent == ["a@x.ru", "b@x.ru"]
        assert result.deferred
        db.expire_all()
        refreshed = db.get(Campaign, campaign.id)
        assert refreshed is not None
        # Кампания не «Отправлена», а перенесена на следующие сутки.
        assert refreshed.status == "scheduled"
        assert refreshed.scheduled_time is not None
        # SQLite возвращает время без tz — сравниваем с наивным NOW.
        assert refreshed.scheduled_time.replace(tzinfo=None) > NOW.replace(tzinfo=None)
        # Записан системный лог о переносе.
        deferred = db.execute(
            select(CampaignLog).where(
                CampaignLog.campaign_id == campaign.id, CampaignLog.status == "deferred"
            )
        ).scalars().all()
        assert len(deferred) == 1

    def test_limit_exhausted_defers_without_sending(
        self, db: Session, make_campaign, smtp: FakeSmtp, smtp_profile
    ) -> None:
        smtp_profile.send_limit_enabled = True
        smtp_profile.daily_limit = 2
        db.commit()
        campaign = make_campaign(recipient_emails="a@x.ru, b@x.ru, c@x.ru")
        # Сегодня с этого ящика уже ушло 2 письма (в пределах суток NOW).
        for addr in ("old1@x.ru", "old2@x.ru"):
            db.add(CampaignLog(campaign_id=campaign.id, email=addr, status="sent", created_at=NOW))
        db.commit()

        result = _send(db, campaign.id)

        assert smtp.sent == []
        assert result.deferred
        db.expire_all()
        assert db.get(Campaign, campaign.id).status == "scheduled"  # type: ignore[union-attr]

    def test_yesterday_sends_do_not_count(
        self, db: Session, make_campaign, smtp: FakeSmtp, smtp_profile
    ) -> None:
        smtp_profile.send_limit_enabled = True
        smtp_profile.daily_limit = 2
        db.commit()
        campaign = make_campaign(recipient_emails="a@x.ru, b@x.ru")
        # Письмо, отправленное вчера, не должно занимать сегодняшний лимит.
        db.add(CampaignLog(
            campaign_id=campaign.id, email="yst@x.ru", status="sent",
            created_at=NOW - timedelta(days=1),
        ))
        db.commit()

        result = _send(db, campaign.id)

        # Лимит 2, вчерашнее не считается — сегодня уходят оба адреса.
        assert smtp.sent == ["a@x.ru", "b@x.ru"]
        assert not result.deferred


class TestScheduling:
    def test_due_campaign_is_found(self, db: Session, make_campaign) -> None:
        make_campaign(status="scheduled", scheduled_time=NOW - timedelta(minutes=1))
        assert len(find_due_campaigns(db, NOW)) == 1

    def test_future_campaign_is_not_found(self, db: Session, make_campaign) -> None:
        make_campaign(status="scheduled", scheduled_time=NOW + timedelta(hours=1))
        assert find_due_campaigns(db, NOW) == []

    @pytest.mark.regression
    def test_campaign_without_time_is_never_due(self, db: Session, make_campaign) -> None:
        """``scheduled_time IS NULL`` раньше означало «отправить немедленно».

        Пустое поле времени в форме приводило к мгновенной рассылке.
        """
        make_campaign(status="scheduled", scheduled_time=None)
        assert find_due_campaigns(db, NOW) == []

    def test_draft_is_never_due(self, db: Session, make_campaign) -> None:
        make_campaign(status="draft", scheduled_time=NOW - timedelta(hours=1))
        assert find_due_campaigns(db, NOW) == []

    def test_due_campaign_is_marked_queued(self, db: Session, make_campaign) -> None:
        campaign = make_campaign(status="scheduled", scheduled_time=NOW - timedelta(minutes=1))
        find_due_campaigns(db, NOW)
        db.expire_all()
        assert db.get(Campaign, campaign.id).status == "queued"  # type: ignore[union-attr]

    @pytest.mark.regression
    def test_campaign_is_not_queued_twice(self, db: Session, make_campaign) -> None:
        """Повторный тик не кладёт в очередь вторую копию той же кампании.

        Пока все места воркера заняты, тик идёт каждую минуту. Раньше он только
        читал список, и за час простоя в очереди накапливались десятки копий
        одной задачи. Очередь разбирается по порядку, поэтому освободившееся
        место доставало самую старую копию, а кампания, которую человек
        остановил и запустил заново, стояла в хвосте за ними и не стартовала.
        """
        make_campaign(status="scheduled", scheduled_time=NOW - timedelta(minutes=1))
        assert len(find_due_campaigns(db, NOW)) == 1
        assert find_due_campaigns(db, NOW) == []


class TestRunOwnership:
    """Итог отправки записывает только тот запуск, который её ведёт.

    Пауза между письмами длится минутами, и за это время кампанию успевают
    остановить и запустить заново. Раньше проснувшийся старый поток дописывал
    свой итог поверх: нажатый «Стоп» превращался обратно в «Отправлена», а
    поставленная в очередь кампания — в «Черновик», которого расписание не
    видит. Снаружи это и выглядело как «кампания больше не запускается».
    """

    @staticmethod
    def _steal(db: Session, campaign_id: int, owner: str = "другой-запуск") -> None:
        """Перехватить кампанию другим запуском — как делает повторный пуск.

        Пишем запросом, а не через объект: объект принадлежит старому запуску,
        и именно его метку проверяет защита.
        """
        db.execute(update(Campaign).where(Campaign.id == campaign_id).values(run_token=owner))
        db.commit()

    @pytest.mark.regression
    def test_old_run_does_not_overwrite_new_status(
        self, db: Session, make_campaign
    ) -> None:
        campaign = make_campaign(status="scheduled", scheduled_time=NOW)
        acquired = campaign_sender._acquire(db, campaign.id, force=False, now=lambda: NOW)
        token = acquired.run_token
        assert token

        # Человек остановил рассылку и тут же запустил её заново.
        self._steal(db, campaign.id)
        acquired.run_token = token

        campaign_sender._finish(db, acquired, campaign_sender.CampaignStatus.SENT, now=lambda: NOW)

        db.expire_all()
        refreshed = db.get(Campaign, campaign.id)
        assert refreshed is not None
        assert refreshed.status == "sending", "старый запуск не вправе объявлять кампанию отправленной"

    @pytest.mark.regression
    def test_old_run_does_not_demote_to_draft(self, db: Session, make_campaign) -> None:
        campaign = make_campaign(status="scheduled", scheduled_time=NOW)
        acquired = campaign_sender._acquire(db, campaign.id, force=False, now=lambda: NOW)
        token = acquired.run_token

        self._steal(db, campaign.id)
        acquired.run_token = token

        campaign_sender._abort(db, acquired, "сбой старого запуска", now=lambda: NOW)

        db.expire_all()
        assert db.get(Campaign, campaign.id).status == "sending"  # type: ignore[union-attr]
        # Но след об ошибке остаётся: разбираться с ней всё равно придётся.
        logged = db.execute(
            select(CampaignLog).where(CampaignLog.campaign_id == campaign.id)
        ).scalars().all()
        assert any("сбой старого запуска" in (entry.error_message or "") for entry in logged)

    def test_running_campaign_stops_when_ownership_changes(
        self, db: Session, make_campaign
    ) -> None:
        campaign = make_campaign(status="scheduled", scheduled_time=NOW)
        acquired = campaign_sender._acquire(db, campaign.id, force=False, now=lambda: NOW)
        token = acquired.run_token

        assert not campaign_sender._must_stop(db, campaign.id, token)

        self._steal(db, campaign.id)
        assert campaign_sender._must_stop(db, campaign.id, token)

    def test_queued_campaign_can_be_acquired(self, db: Session, make_campaign) -> None:
        """Тик помечает кампанию «В очереди» — захват обязан это принимать."""
        campaign = make_campaign(status="queued", scheduled_time=NOW)
        acquired = campaign_sender._acquire(db, campaign.id, force=False, now=lambda: NOW)
        assert acquired.status == "sending"


class TestGracefulShutdown:
    """Выкатка не должна рвать рассылку на полуслове."""

    @pytest.fixture(autouse=True)
    def _reset(self):
        campaign_sender.cancel_shutdown()
        yield
        campaign_sender.cancel_shutdown()

    @pytest.mark.regression
    def test_campaign_returns_to_schedule_on_shutdown(
        self, db: Session, make_campaign, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Остановка воркера возвращает кампанию в расписание, а не бросает.

        Каждый пуш в main пересоздавал контейнер воркера. Кампания оставалась
        «Отправляется» с половиной разосланных писем и ждала сборщика зависших
        четверть часа — а при занятом планировщике не возобновлялась вовсе.
        """
        fake = FakeSmtp()
        monkeypatch.setattr(campaign_sender, "SmtpSession", fake)
        campaign = make_campaign(recipient_emails="a@x.ru, b@x.ru, c@x.ru", message_count=1)

        original = campaign_sender._must_stop
        calls = {"n": 0}

        def shutdown_after_one(session: Session, campaign_id: int, run_token: str | None) -> bool:
            calls["n"] += 1
            if calls["n"] > 1:
                campaign_sender.request_shutdown()
            return original(session, campaign_id, run_token)

        monkeypatch.setattr(campaign_sender, "_must_stop", shutdown_after_one)

        result = _send(db, campaign.id)

        assert result.shutting_down
        db.expire_all()
        refreshed = db.get(Campaign, campaign.id)
        assert refreshed is not None
        assert refreshed.status == "scheduled", "остаток должен уйти сам после перезапуска"
        assert refreshed.scheduled_time is not None
        # Отправленные адреса зафиксированы — при повторе они отсеются.
        assert len(fake.sent) < 3


class TestZombieRecovery:
    def test_stuck_campaign_returns_to_schedule(self, db: Session, make_campaign) -> None:
        """Брошенная кампания возвращается в расписание, а не в черновик.

        Черновик расписание не видит. Кампания, прерванная выкаткой посреди
        рассылки, оставалась лежать с половиной разосланных писем и ждала,
        пока человек заметит её и запустит руками — а замечали обычно по
        жалобе получателей, которым письмо не пришло.
        """
        campaign = make_campaign(
            status="sending", message_interval=0, updated_at=NOW - timedelta(hours=2)
        )
        recovered = recover_stuck_campaigns(db, NOW)

        assert recovered == [campaign.id]
        db.expire_all()
        refreshed = db.get(Campaign, campaign.id)
        assert refreshed is not None
        assert refreshed.status == "scheduled"
        # Время — «сейчас», иначе ближайший тик её не подберёт.
        assert refreshed.scheduled_time is not None

    def test_campaign_stuck_in_queue_returns_to_schedule(
        self, db: Session, make_campaign
    ) -> None:
        """Задача могла не доехать до воркера — кампания не должна зависнуть.

        Перезапуск брокера теряет поставленные сообщения. Без этого возврата
        кампания осталась бы «В очереди» навсегда: тик такие не выбирает.
        """
        campaign = make_campaign(status="queued", updated_at=NOW - timedelta(hours=1))
        assert recover_stuck_campaigns(db, NOW) == [campaign.id]
        db.expire_all()
        assert db.get(Campaign, campaign.id).status == "scheduled"  # type: ignore[union-attr]

    def test_freshly_queued_campaign_is_left_alone(self, db: Session, make_campaign) -> None:
        make_campaign(status="queued", updated_at=NOW - timedelta(minutes=1))
        assert recover_stuck_campaigns(db, NOW) == []

    @pytest.mark.regression
    def test_active_campaign_with_long_interval_is_not_reset(
        self, db: Session, make_campaign
    ) -> None:
        """Порог должен учитывать настроенный интервал между письмами.

        При фиксированном пороге кампания с паузой в 10 минут выглядела
        зависшей и сбрасывалась в черновик прямо посреди рассылки — именно это
        пользователи видели как «рассылка перезапускается сама».
        """
        campaign = make_campaign(
            status="sending",
            message_interval=1800,  # 30 минут между письмами
            updated_at=NOW - timedelta(minutes=20),
        )
        assert recover_stuck_campaigns(db, NOW) == []
        db.expire_all()
        assert db.get(Campaign, campaign.id).status == "sending"  # type: ignore[union-attr]

    def test_recently_active_campaign_is_not_reset(self, db: Session, make_campaign) -> None:
        make_campaign(status="sending", message_interval=0, updated_at=NOW - timedelta(minutes=1))
        assert recover_stuck_campaigns(db, NOW) == []


class TestOptionalSendLimit:
    """Лимит отправки необязателен: по умолчанию его нет, включает отправитель.

    На ящиках стоял лимит в 100 писем в сутки, и рассылки на тысячи адресов
    вставали на частичном прогрессе.
    """

    def test_числа_без_включённого_лимита_не_ограничивают(
        self, db: Session, make_campaign, smtp: FakeSmtp, smtp_profile
    ) -> None:
        smtp_profile.daily_limit = 2  # как 100 на проде — но лимит не включён
        smtp_profile.hourly_limit = 1
        db.commit()
        campaign = make_campaign(recipient_emails="a@x.ru, b@x.ru, c@x.ru")

        result = _send(db, campaign.id)

        assert smtp.sent == ["a@x.ru", "b@x.ru", "c@x.ru"]
        assert not result.deferred

    def test_новый_ящик_без_лимита(self, db: Session, smtp_profile) -> None:
        db.refresh(smtp_profile)
        assert smtp_profile.send_limit_enabled is False
        assert smtp_profile.hourly_limit == 0

    def test_часовой_лимит_ждёт_час_а_не_до_завтра(
        self, db: Session, make_campaign, smtp: FakeSmtp, smtp_profile
    ) -> None:
        smtp_profile.send_limit_enabled = True
        smtp_profile.hourly_limit = 2
        db.commit()
        campaign = make_campaign(recipient_emails="a@x.ru, b@x.ru, c@x.ru")

        result = _send(db, campaign.id)

        assert smtp.sent == ["a@x.ru", "b@x.ru"]
        assert result.deferred
        db.expire_all()
        when = db.get(Campaign, campaign.id).scheduled_time.replace(tzinfo=None)  # type: ignore[union-attr]
        naive = NOW.replace(tzinfo=None)
        assert naive < when <= naive + timedelta(hours=1, minutes=2)

    def test_выше_лимита_нет_потолков(
        self, db: Session, make_campaign, smtp: FakeSmtp, smtp_profile
    ) -> None:
        smtp_profile.send_limit_enabled = True
        smtp_profile.daily_limit = 1_000_000
        db.commit()
        campaign = make_campaign(recipient_emails=", ".join(f"u{i}@x.ru" for i in range(150)))

        result = _send(db, campaign.id)

        assert len(smtp.sent) == 150
        assert not result.deferred


class TestResumeLimitDeferred:
    """При старте отложенные из-за лимита рассылки встают на отправку сейчас."""

    def _deferred(self, db: Session, make_campaign, reason: str) -> Campaign:
        campaign = make_campaign(
            status="scheduled", scheduled_time=NOW + timedelta(hours=10),
            recipient_emails="a@x.ru, b@x.ru, c@x.ru",
        )
        db.add(CampaignLog(campaign_id=campaign.id, email="system", status="deferred",
                           error_message=reason, created_at=NOW))
        db.commit()
        return campaign

    def test_возвращает_только_отложенные_из_за_лимита(self, db: Session, make_campaign) -> None:
        old = self._deferred(db, make_campaign, "Достигнут суточный лимит ящика — остаток перенесён. Перенесено на …")
        all_boxes = self._deferred(
            db, make_campaign, "Суточный лимит исчерпан у всех ящиков рассылки (2). Перенесено на …"
        )
        network = self._deferred(db, make_campaign, "SMTP-соединение прерывалось — остаток будет дослан")
        planned = make_campaign(status="scheduled", scheduled_time=NOW + timedelta(days=3))
        stopped = make_campaign(status="cancelled")

        resumed = campaign_sender.resume_limit_deferred(db, NOW)

        assert sorted(resumed) == sorted([old.id, all_boxes.id])
        db.expire_all()
        naive = NOW.replace(tzinfo=None)
        assert db.get(Campaign, old.id).scheduled_time.replace(tzinfo=None) == naive  # type: ignore[union-attr]
        assert db.get(Campaign, network.id).scheduled_time.replace(tzinfo=None) > naive  # type: ignore[union-attr]
        assert db.get(Campaign, planned.id).scheduled_time.replace(tzinfo=None) > naive  # type: ignore[union-attr]
        assert db.get(Campaign, stopped.id).status == "cancelled"  # type: ignore[union-attr]
        # Второй старт ничего не трогает повторно.
        assert campaign_sender.resume_limit_deferred(db, NOW) == []

    def test_после_возобновления_дублей_нет(
        self, db: Session, make_campaign, smtp: FakeSmtp
    ) -> None:
        campaign = self._deferred(db, make_campaign, "Суточный лимит ящика исчерпан. Перенесено на …")
        db.add(CampaignLog(campaign_id=campaign.id, email="a@x.ru", status="sent", created_at=NOW))
        db.commit()

        assert campaign_sender.resume_limit_deferred(db, NOW) == [campaign.id]
        assert find_due_campaigns(db, NOW) == [campaign.id]
        _send(db, campaign.id)

        assert smtp.sent == ["b@x.ru", "c@x.ru"], "уже получившему письмо — второй раз не шлём"
