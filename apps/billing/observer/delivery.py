"""Читаем результат отдельно от статуса письма. Тексты исключений не разбираем."""
from dataclasses import dataclass
from datetime import datetime
from smtplib import SMTPDataError

from apps.communications.models import (
    EmailDeliveryAttempt as Attempt,
    MailAccount,
    OutboundEmail as Email,
)


SMTP_ACCEPTED = "принято SMTP"
PROVIDER_SUCCESS = "Успех провайдера без подтверждения SMTP"
UNKNOWN = "итог неизвестен"
REFUSED = "подтверждённый отказ SMTP"
PREPARATION = "Сбой подготовки до начала отправки"


@dataclass(frozen=True)
class AttemptFact:
    attempt_number: int
    started_at: datetime | None
    finished_at: datetime | None
    outcome: str

    @property
    def label(self):
        return {
            SMTP_ACCEPTED: "письмо отправлено",
            PROVIDER_SUCCESS: "есть отметка об успехе, отправка не подтверждена",
            REFUSED: "почтовая служба отклонила письмо",
        }.get(self.outcome, self.outcome)


@dataclass
class Letter:
    email: Email
    attempts: list[AttemptFact]
    accepted: bool
    uncertain: bool
    preparation: bool
    discrepancies: list[str]

    @property
    def refused(self):
        return any(a.outcome == REFUSED for a in self.attempts)


def attempt_outcome(attempt, provider, *, data_error: SMTPDataError | None = None):
    """Для отказа нужен именно ответ на DATA, а не строка с похожим кодом.

    Текущий outbox теряет тип исключения. Для чтения БД data_error всегда None.
    Типизированный ответ доступен только в отдельном синтетическом сценарии.
    """
    if not attempt.finished_at:
        return UNKNOWN
    smtp = provider == MailAccount.PROVIDER_SMTP
    if attempt.status == Attempt.STATUS_SENT:
        # SmtpEmailProvider.send возвращает счётчик одного сообщения, не адресатов.
        if smtp and attempt.smtp_success:
            return SMTP_ACCEPTED
        return PROVIDER_SUCCESS
    if (
        attempt.status == Attempt.STATUS_FAILED
        and smtp
        and isinstance(data_error, SMTPDataError)
        and 500 <= data_error.smtp_code < 600
    ):
        return REFUSED
    return UNKNOWN


def classify(email):
    facts = []
    problems = []
    for attempt in email.attempts:
        outcome = attempt_outcome(attempt, email.account.provider)
        facts.append(
            AttemptFact(
                attempt.attempt_number, attempt.started_at, attempt.finished_at, outcome
            )
        )
        if not attempt.started_at:
            problems.append("нет времени начала попытки")
        if not attempt.finished_at:
            problems.append("нет времени завершения попытки")
        elif attempt.started_at and attempt.finished_at < attempt.started_at:
            problems.append("завершение раньше начала попытки")
    successes = [a for a in facts if a.outcome in (SMTP_ACCEPTED, PROVIDER_SUCCESS)]
    accepted = any(a.outcome == SMTP_ACCEPTED for a in facts)
    if len(successes) > 1:
        problems.append("несколько успешных попыток одного письма")
    if facts:
        if not email.sending_started_at:
            problems.append("нет времени начала отправки в письме")
        elif email.sending_started_at != facts[-1].started_at:
            problems.append("время начала расходится с последней попыткой")
    elif email.sending_started_at:
        problems.append("есть начало отправки без попытки")
    if email.status == Email.STATUS_SENT:
        if not successes:
            problems.append("нет завершённой попытки с успехом")
        if not email.sent_at:
            problems.append("нет даты отправки")
        elif successes and email.sent_at != successes[-1].finished_at:
            problems.append("время отправки расходится с попыткой")
        if successes and facts[-1] != successes[-1]:
            problems.append("последняя попытка не подтверждает статус письма")
    elif successes or email.sent_at:
        problems.append("статус расходится с отметкой отправки")
    preparation = (
        email.status == Email.STATUS_FAILED
        and email.failed_at is not None
        and not facts
        and not email.sending_started_at
        and not email.sent_at
    )
    if email.status == Email.STATUS_FAILED:
        if not email.failed_at:
            problems.append("нет даты ошибки")
        elif facts and email.failed_at != facts[-1].finished_at:
            problems.append("время ошибки расходится с попыткой")
    elif email.failed_at:
        problems.append("статус расходится с датой ошибки")
    uncertain = (
        email.status == Email.STATUS_SENDING
        or email.status not in dict(Email.STATUS_CHOICES)
        or any(a.outcome in (UNKNOWN, PROVIDER_SUCCESS) for a in facts)
        or (email.status == Email.STATUS_FAILED and not preparation and not facts)
        or (email.status == Email.STATUS_SENT and not accepted)
        or (
            not accepted and (email.sent_at or (email.sending_started_at and not facts))
        )
    )
    return Letter(
        email,
        facts,
        accepted,
        bool(uncertain),
        preparation,
        list(dict.fromkeys(problems)),
    )
