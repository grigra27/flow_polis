"""Взносы месяца платежа после проверки адресов, ответов и решений сотрудников."""

from .questions import OPEN

LABELS = {
    "month_all": "Все взносы",
    "month_decision": "Требуют решения",
    "month_billy": "В работе Билли",
    "month_sent": "Счёт передан",
}


def groups(rows):
    """Use each observation exactly once, including claims hidden from the viewer."""
    result = {key: (label, []) for key, label in LABELS.items()}
    for row in rows:
        if row._open_question or row.attention in OPEN:
            key = "month_decision"
        elif row.state == "forwarded":
            key = "month_sent"
        elif (
            row._delivery_blocked
            or not row.proposal
            or not row.payment.policy.dfa_active
            or row.payment.alliance_paid
        ):
            key = "month_decision"
        else:
            key = "month_billy"
        result["month_all"][1].append(row)
        result[key][1].append(row)
    return result
