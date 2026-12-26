"""Read-only reminder based on the observed request, not a task status or mailbox."""
from dataclasses import dataclass
from datetime import date
from zoneinfo import ZoneInfo

from .service import REQUEST

MSK = ZoneInfo("Europe/Moscow")


@dataclass(frozen=True)
class Waiting:
    days: int
    deadline: date
    urgent: bool
    overdue: bool

    @property
    def remind(self):
        return self.days >= 2

    @property
    def elapsed(self):
        if not self.days:
            return "запрос отправлен сегодня"
        end = self.days % 10
        if 11 <= self.days % 100 <= 14:
            unit = "дней"
        elif end == 1:
            unit = "день"
        elif end in (2, 3, 4):
            unit = "дня"
        else:
            unit = "дней"
        return f"{self.days} {unit} с отправки"


def annotate_waiting(rows, today):
    """Only use already loaded fields. One letter may have two To addresses."""
    for row in rows:
        row.waiting = None
        if (
            row.state != "requested"
            or row.requests != 1
            or row.forwards
            or not row.source_available
            or not row.proposal
            or row.issues
            or len(row.letters) != 1
            or getattr(row, "waiting_resolved", False)
        ):
            continue
        letter = row.letters[0]
        if (
            not letter.accepted
            or letter.email.kind != REQUEST
            or not letter.email.sent_at
        ):
            continue
        sent = letter.email.sent_at.astimezone(MSK).date()
        if sent <= today:
            row.waiting = Waiting(
                days=(today - sent).days,
                deadline=row.transfer,
                urgent=today >= row.transfer,
                overdue=today > row.transfer,
            )
