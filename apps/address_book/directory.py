"""Combine live Flow records and book entries without copying staff directories."""
import re
from django.db.models import Prefetch

from apps.insurers.models import Insurer, Branch, LeasingManager
from .models import Channel, Contact
from .services import branch_mail

KINDS = {
    "person": "Сотрудник",
    "department": "Отдел",
    "mailbox": "Общий ящик",
    "manager": "Менеджер лизинга",
    "insurer": "Страховщик",
    "branch": "Филиал",
}
STATES = {
    "review": "На проверке",
    "active": "Проверен",
    "archived": "Архив",
    "flow": "Из Flow",
}


def digits(value):
    return re.sub(r"\D", "", value)


def normalize(value):
    return " ".join(value.casefold().replace("ё", "е").split())


def matches(item, text):
    terms = normalize(text)
    if not terms:
        return True
    record = item["record"]
    fields = [
        item["name"],
        item["organization"],
        item["topics"],
        item["kind_label"],
        *(str(b) for b in item["branches"]),
    ]
    if record:
        fields.extend(
            [
                record.department,
                record.position,
                record.workplace,
                record.note,
                *record.roles,
                *record.territories,
            ]
        )
    for ch in item["channels"]:
        fields.extend([ch.value, ch.label, ch.extension])
        if ch.kind == "email" and re.fullmatch(
            r"[^@\s,;<>]+@alliance-leasing\.ru", ch.value.strip().casefold()
        ):
            fields.append("Альянс Лизинг")
        if ch.kind == "phone" and digits(text) and not re.search(r"[а-яa-z]", terms):
            number = digits(text)
            phone = digits(ch.value) + digits(ch.extension)
            if number in phone or (
                len(number) >= 11 and number[0] in "78" and number[1:] in phone
            ):
                return True
    haystack = normalize(" ".join(str(x) for x in fields))
    return all(t in haystack for t in terms.split())


def directory(
    *, reviewer=False, insurer=None, branch=None, kind="", query="", manager=None
):
    rows = []

    def add(
        key,
        name,
        category,
        channels,
        company=None,
        home=None,
        person=None,
        record=None,
        served=(),
    ):
        if insurer and (not company or company.pk != insurer):
            return
        if branch and branch not in {b.pk for b in [home, *served] if b}:
            return
        if manager and (not person or person.pk != manager):
            return
        if kind and category != kind:
            return
        channels = list(channels)
        for ch in channels:
            ch.tel = ("+" if ch.value.strip().startswith("+") else "") + digits(
                ch.value
            )
            if ch.extension:
                ch.tel += ";ext=" + digits(ch.extension)
        state = record.status if record else "flow"
        organization = str(company or home or (record.organization if record else ""))
        if not company and not home and normalize(organization) == "alliance leasing":
            if name == organization:
                name = "Альянс Лизинг"
            organization = "Альянс Лизинг"
        item = dict(
            key=str(key),
            name=name or "Без имени",
            kind=category,
            kind_label=KINDS.get(category, category),
            channels=channels,
            insurer=company,
            branch=home,
            manager=person,
            branches=list(served),
            organization=organization,
            record=record,
            topics=record.topics if record else "",
            state=state,
            state_label=STATES.get(state, state),
        )
        if matches(item, query):
            rows.append(item)

    def live(kind, value, label):
        return Channel(
            kind=kind, value=value, label=label, status="flow", source="Flow"
        )

    if not manager and not branch:
        for i in Insurer.objects.all():
            add(
                f"i{i.pk}",
                i.insurer_name,
                "insurer",
                [
                    live("email", v, l)
                    for v, l in [
                        (i.email_primary, "Основной"),
                        (i.email_secondary, "Дополнительный"),
                    ]
                    if v
                ],
                company=i,
            )
    if not insurer:
        for b in Branch.objects.all():
            add(
                f"b{b.pk}",
                b.branch_name,
                "branch",
                [live("email", a, "Общий") for a in branch_mail(b.pk)],
                home=b,
            )
        for m in LeasingManager.objects.select_related("branch"):
            add(
                f"m{m.pk}",
                m.full_name or m.name,
                "manager",
                [
                    live(k, v, "Рабочий")
                    for k, v in [("phone", m.phone), ("email", m.email)]
                    if v
                ],
                home=m.branch,
                person=m,
            )
    people = Contact.objects.select_related(
        "insurer", "branch", "manager__branch"
    ).defer("flags")
    if insurer:
        people = people.filter(insurer_id=insurer)
    channels = Channel.objects.order_by("pk")
    people = people.exclude(status="archived")
    if not reviewer:
        people = people.filter(private=False)
        channels = channels.filter(private=False).exclude(status="archived")
    for c in people.prefetch_related(
        "branches", Prefetch("channels", queryset=channels)
    ):
        add(
            c.pk,
            c.name or c.department or c.organization,
            c.kind,
            c.channels.all(),
            c.insurer,
            c.manager.branch if c.manager else c.branch,
            c.manager,
            c,
            c.branches.all(),
        )
    return sorted(
        rows, key=lambda i: (i["state"] == "archived", normalize(i["name"]), i["key"])
    )
