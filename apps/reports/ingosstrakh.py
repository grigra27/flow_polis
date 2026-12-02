"""Фиксированные правила выборки для сверки с Ингосстрахом.

Страховщик и нижняя граница даты начала страхования заданы здесь и не
принимаются из параметров запроса. Сравнение названия регистронезависимое
и точное: похожие компании вроде «Ингосстрах-Жизнь» не подходят.
Сравнение делается в Python, потому что UPPER()/iexact не складывает
кириллицу одинаково в SQLite и в PostgreSQL с collation C.
"""

from datetime import date, timedelta

from apps.insurers.models import Insurer
from apps.policies.models import PaymentSchedule

INGOSSTRAKH_INSURER_NAME = "Ингосстрах"
MIN_POLICY_START = date(2026, 10, 1)

MONTH_NAMES = (
    "",
    "январь",
    "февраль",
    "март",
    "апрель",
    "май",
    "июнь",
    "июль",
    "август",
    "сентябрь",
    "октябрь",
    "ноябрь",
    "декабрь",
)

MONTH_NAMES_TITLE = (
    "",
    "ЯНВАРЬ",
    "ФЕВРАЛЬ",
    "МАРТ",
    "АПРЕЛЬ",
    "МАЙ",
    "ИЮНЬ",
    "ИЮЛЬ",
    "АВГУСТ",
    "СЕНТЯБРЬ",
    "ОКТЯБРЬ",
    "НОЯБРЬ",
    "ДЕКАБРЬ",
)


def last_completed_month(today):
    """Последний полностью завершённый календарный месяц."""
    previous = today.replace(day=1) - timedelta(days=1)
    return previous.month, previous.year


def month_bounds(year, month):
    """Полуоткрытый интервал [month_start, next_month_start)."""
    start = date(year, month, 1)
    if month == 12:
        end = date(year + 1, 1, 1)
    else:
        end = date(year, month + 1, 1)
    return start, end


def reconciliation_year_choices(today):
    """Годы фактических оплат, текущий год и год периода по умолчанию."""
    default_month, default_year = last_completed_month(today)
    paid_years = {
        paid.year
        for paid in PaymentSchedule.objects.filter(paid_date__isnull=False).dates(
            "paid_date", "year"
        )
    }
    years = paid_years | {today.year, default_year}
    return sorted(years, reverse=True)


def resolve_ingosstrakh():
    """Вернуть единственную запись Ингосстраха либо причину отказа.

    Возвращает (insurer, reason, match_ids). reason — None, "missing" или
    "ambiguous". match_ids — идентификаторы найденных записей, без названий.
    """
    target = INGOSSTRAKH_INSURER_NAME.casefold()
    matches = [
        insurer
        for insurer in Insurer.objects.all().only("id", "insurer_name")
        if (insurer.insurer_name or "").casefold() == target
    ]
    match_ids = [insurer.id for insurer in matches]
    if len(matches) == 1:
        return matches[0], None, match_ids
    if not matches:
        return None, "missing", match_ids
    return None, "ambiguous", match_ids


def reconciliation_payments(insurer, month_start, next_month_start):
    """Оплаченные взносы Ингосстраха для одного календарного месяца.

    Дата согласования со страховой не фильтруется. ОСАГО, неактивный полис
    и закрытый ДФА остаются в выборке. Каждый взнос — отдельная строка.
    """
    return (
        PaymentSchedule.objects.select_related(
            "policy",
            "policy__policyholder",
            "policy__branch",
        )
        .filter(
            policy__insurer_id=insurer.id,
            policy__start_date__gte=MIN_POLICY_START,
            paid_date__gte=month_start,
            paid_date__lt=next_month_start,
            kv_rub__gt=0,
        )
        .order_by("paid_date", "policy__policy_number")
    )
