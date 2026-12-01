"""Предупреждения при привязке существующего полиса к своду ЗС.

Правила намеренно консервативные: расхождение дат само по себе не ошибка
и не запрещает связь. Обязательное подтверждение требуется только для
перечисленных ниже случаев.

- Дата акцепта неизвестна — предупреждения о периоде не формируются.
- Досрочное расторжение раньше даты акцепта — даже если плановое окончание
  ещё не наступило.
- Окончание полиса раньше даты акцепта — возможный полис предыдущего периода.
- Начало страхования раньше даты акцепта более чем на 90 дней, при этом
  полис ещё не завершился и не был расторгнут до акцепта. Порог в 90 дней
  не отмечает обычную задержку внесения акцепта.
- Полис уже связан с другим сводом — дополнительная привязка возможна,
  но её нужно подтвердить. Текущий свод в это предупреждение не входит.
- Даты лизинга не сравниваются с датами страхования и не считаются ошибкой.
"""
import hashlib
import json
from datetime import date, datetime, timedelta

from django.conf import settings
from django.core import signing
from django.utils import timezone

REVIEW_SALT = "policies.flow-link-warnings.v1"
EARLY_START_DAYS = 90
REASON_LIMIT = 1000

TERMINATED_BEFORE_ACCEPTANCE = (
    "Полис был досрочно расторгнут до даты акцепта свода. "
    "Возможно, выбран договор другого периода. Проверьте соответствие документов."
)
ENDED_BEFORE_ACCEPTANCE = (
    "Период действия выбранного полиса завершился до даты акцепта свода. "
    "Возможно, выбран полис предыдущего страхового периода. "
    "Проверьте соответствие документов."
)
EARLY_START = (
    "Дата начала страхования заметно раньше даты акцепта свода. "
    "Проверьте, что выбран полис текущего периода, а не предыдущего."
)
OTHER_SUMMARY = (
    "Этот полис уже связан с другим сводом ЗС. "
    "Убедитесь, что дополнительная привязка необходима."
)


class LinkAssessment:
    def __init__(self, *, warnings, codes, others, coverage, mark):
        self.warnings = warnings
        self.codes = codes
        self.others = others
        self.coverage = coverage
        self.mark = mark

    @property
    def significant(self):
        return bool(self.warnings)


def summary_url(summary_id):
    return f"{settings.FLOW_ZS_BASE_URL.rstrip('/')}/summaries/{summary_id}/"


def acceptance_date(value):
    """Локальная календарная дата акцепта. None, если дата неизвестна или неразборчива."""
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if timezone.is_aware(parsed):
        parsed = timezone.localtime(parsed)
    return parsed.date()


def acceptance_label(value):
    parsed = acceptance_date(value)
    return parsed.strftime("%d.%m.%Y") if parsed else "—"


def lease_label(snapshot):
    """Срок лизинга из свода, если он передан. Это не срок страхования."""
    start = _plain_date(snapshot.get("lease_start_date"))
    end = _plain_date(snapshot.get("lease_end_date"))
    if not start and not end:
        return ""
    return f"{start or '—'} — {end or '—'}"


def coverage_label(policy):
    """Статус на сегодня по тем же правилам, что Policy.is_in_force."""
    today = timezone.localdate()
    if policy.is_in_force:
        return "Действует"
    if policy.termination_date is not None and policy.termination_date <= today:
        return "Расторгнут"
    if policy.start_date > today:
        return "Срок ещё не начался"
    if policy.end_date < today:
        return "Срок завершён"
    if not policy.policy_active:
        return "Закрыт"
    return "Вне срока или закрыт"


def other_links(policy, exclude_summary_id):
    rows = []
    for link in policy.flow_links.all():
        if link.source_id == exclude_summary_id:
            continue
        rows.append(
            {
                "summary_id": link.source_id,
                "slot": link.slot,
                "url": summary_url(link.source_id),
                "label": link.source_label,
            }
        )
    rows.sort(key=lambda row: (row["summary_id"], row["slot"]))
    return rows


def assess(policy, snapshot):
    accepted = acceptance_date(snapshot.get("accepted_at"))
    summary_id = snapshot.get("summary_id")
    others = other_links(policy, summary_id)
    warnings = []
    codes = []
    if (
        accepted is not None
        and policy.termination_date is not None
        and policy.termination_date < accepted
    ):
        warnings.append(TERMINATED_BEFORE_ACCEPTANCE)
        codes.append("terminated_before_acceptance")
    elif accepted is not None and policy.end_date < accepted:
        warnings.append(ENDED_BEFORE_ACCEPTANCE)
        codes.append("ended_before_acceptance")
    elif accepted is not None and policy.start_date <= accepted - timedelta(
        days=EARLY_START_DAYS
    ):
        warnings.append(EARLY_START)
        codes.append("early_start")
    if others:
        warnings.append(OTHER_SUMMARY)
        codes.append("other_summaries")
    return LinkAssessment(
        warnings=warnings,
        codes=tuple(codes),
        others=others,
        coverage=coverage_label(policy),
        mark=_mark(policy, accepted, codes, others),
    )


def combined_guard(mark, warnings):
    payload = {"mark": mark, "warnings": list(warnings)}
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()


def review_token(user_id, summary_id, revision, marks):
    return signing.dumps(
        {
            "user": user_id,
            "summary": summary_id,
            "revision": revision,
            "marks": marks,
        },
        salt=REVIEW_SALT,
        compress=True,
    )


def load_review_token(token):
    if not isinstance(token, str) or not token:
        return None
    try:
        payload = signing.loads(token, salt=REVIEW_SALT, max_age=900)
    except signing.BadSignature:
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def _mark(policy, accepted, codes, others):
    """Версия сверки. Любое изменение этих реквизитов требует нового подтверждения."""
    payload = {
        "dfa": policy.dfa_number,
        "client": policy.client_id,
        "insurer": policy.insurer_id,
        "insurance_type": policy.insurance_type_id,
        "start": policy.start_date.isoformat(),
        "end": policy.end_date.isoformat(),
        "terminated": (
            policy.termination_date.isoformat() if policy.termination_date else ""
        ),
        "accepted": accepted.isoformat() if accepted else "",
        "codes": list(codes),
        "others": [[row["summary_id"], row["slot"]] for row in others],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _plain_date(value):
    if isinstance(value, date) and not isinstance(value, datetime):
        return value.strftime("%d.%m.%Y")
    if not isinstance(value, str) or not value:
        return ""
    try:
        return date.fromisoformat(value[:10]).strftime("%d.%m.%Y")
    except ValueError:
        return ""
