"""Combine live Flow records and book entries without copying staff directories."""
import re
from django.db.models import Prefetch

from apps.insurers.models import Branch, LeasingManager
from .contact_profile import comment_text, is_alliance, job_text, serves_all
from .models import Channel, Contact
from .services import branch_mail

KINDS = {
    "person": "Сотрудник СК",
    "department": "Отдел СК",
    "mailbox": "Общий ящик СК",
    "manager": "Менеджер лизинга",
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


def profile_fields(contact, channels):
    """Use only channels visible to the current reader when choosing a group."""
    alliance = is_alliance(contact, channels)
    return dict(
        alliance=alliance,
        organization="Альянс Лизинг"
        if alliance
        else str(contact.insurer or "Без страховщика"),
        job=job_text(contact),
        comment=comment_text(contact),
        all_branches=serves_all(contact),
    )


def matches(item, text):
    terms = normalize(text)
    if not terms:
        return True
    record = item["record"]
    fields = [
        item["name"],
        item["organization"],
        item["comment"],
        item["kind_label"],
        item["job"],
        "Все филиалы" if item["all_branches"] else "",
        *(str(b) for b in item["branches"]),
    ]
    if record:
        fields.extend(
            [
                record.organization,
                record.department,
                record.position,
                record.workplace,
                *record.roles,
                *record.territories,
            ]
        )
    for ch in item["channels"]:
        fields.extend([ch.value, ch.label, ch.extension])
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
        if manager and (not person or person.pk != manager):
            return
        if kind and category != kind:
            return
        channels = list(channels)
        if record:
            profile = profile_fields(record, channels)
            branches = list(served)
        else:
            # Live leasing managers and branch mailboxes are maintained in Flow.
            profile = dict(
                alliance=True,
                organization="Альянс Лизинг",
                job="",
                comment="",
                all_branches=False,
            )
            branches = [home] if home else []
        if (
            branch
            and not profile["all_branches"]
            and all(b.pk != branch for b in branches)
        ):
            return
        for ch in channels:
            ch.tel = ("+" if ch.value.strip().startswith("+") else "") + digits(
                ch.value
            )
            if ch.extension:
                ch.tel += ";ext=" + digits(ch.extension)
        state = record.status if record else "flow"
        item = dict(
            key=str(key),
            name=name or "Без имени",
            kind=category,
            kind_label=KINDS.get(category, category),
            channels=channels,
            insurer=company,
            branch=home,
            manager=person,
            branches=branches,
            **profile,
            record=record,
            state=state,
            state_label=STATES.get(state, state),
        )
        if matches(item, query):
            rows.append(item)

    def live(kind, value, label):
        return Channel(
            kind=kind, value=value, label=label, status="flow", source="Flow"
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
    people = Contact.objects.select_related("insurer", "branch", "manager__branch")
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
            c.name or c.department or "Без имени",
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
