import pytest
from django.urls import reverse

from apps.address_book.models import Channel, Contact, Route, SourceRecord
from apps.address_book.services import options
from ..contact_history import fingerprint
from . import one_case as case, one_invoice as invoice
from .book_rules import resolve
from .test_addresses import group, reviewer
from .test_invoice_list import signed_payment
from .test_observer import (
    MONTH,
    User,
    OutboundEmail,
    PaymentSchedule,
    detail,
    local,
    make_email,
    make_payment,
    read_only,
)

pytestmark = pytest.mark.django_db


def route(p, *keys, purpose="request", payment=None, version=1):
    insurer = p.policy.insurer_id if purpose == "request" else None
    branch = p.policy.branch_id
    pool = options(purpose, insurer, branch)
    return Route.objects.create(
        scope=f"{purpose}:{insurer}:{branch}:{payment}",
        purpose=purpose,
        insurer_id=insurer,
        branch_id=branch,
        payment_id=payment,
        version=version,
        author_id=1,
        status="active",
        targets=[
            dict(role="cc" if n else "to", key=k, stamp=pool[k]["stamp"])
            for n, k in enumerate(keys)
        ],
    )


def pair(p):
    insurer = p.policy.insurer
    insurer.email_primary = "one@example.org"
    insurer.email_secondary = "two@example.org"
    insurer.save()
    return insurer


def test_list_card_overrides_and_copy(reviewer, monkeypatch):
    p, q = make_payment("A"), make_payment("B")
    i = pair(p)
    route(p, "email_primary")
    route(q, "email_secondary", payment=q.pk)
    with read_only(monkeypatch):
        items = group(reviewer)["items"]
        assert {t["pk"]: t["project"]["to"] for t in items} == {
            p.pk: [i.email_primary],
            q.pk: [i.email_secondary],
        }
        card = reviewer.get(detail(q), MONTH, secure=True).content.decode()
        assert "Кому · two@example.org" in card and "Исключение для взноса" in card
        assert "Без отправки писем" in card and "вне Flow" in card
    route(p, "email_primary", "email_secondary", version=2)
    pending = next(x for x in group(reviewer)["items"] if x["pk"] == p.pk)
    assert pending["rule"]["ready"] and not pending["manual_reply"]
    assert pending["project"]["to"] == [i.email_primary]
    assert pending["project"]["cc"] == [i.email_secondary]
    card = reviewer.get(detail(p), MONTH, secure=True)
    assert card.context["row"].destinations["request"]
    assert "Копия · two@example.org" in card.content.decode()
    assert "request_rule" not in card.context["row"].question_reasons
    assert not OutboundEmail.objects.exists()


def test_missing_payment_date_does_not_require_another_address(reviewer, monkeypatch):
    p = make_payment()
    pair(p)
    route(p, "email_primary", "email_secondary")
    PaymentSchedule.objects.filter(pk=p.pk).update(alliance_paid=True)
    with read_only(monkeypatch):
        for enabled in ("1", "0"):
            monkeypatch.setenv("BILLY_ADDRESS_REVIEW", enabled)
            card = reviewer.get(detail(p), MONTH, secure=True)
            row = card.context["row"]
            assert row.destinations["request"]
            assert "payment" in row.question_reasons
            assert "request_rule" not in row.question_reasons
            if enabled == "1":
                item = card.context["address_groups"][0]["items"][0]
                assert item["book"]["cc"] == ["two@example.org"]
                assert not item["rule"]["ready"] and not item["project"]["to"]
            else:
                assert "two@example.org" not in card.content.decode()
    assert not OutboundEmail.objects.exists()


def test_manual_decision_stale_form_conflict_exclusion_and_revocation(reviewer):
    p, q = make_payment("A"), make_payment("B")
    i = pair(p)
    old = group(reviewer)
    assert all(not x["project"]["to"] for x in old["items"])
    url = reverse("digital_employees:addresses")
    data = dict(
        action="confirm", token=old["token"], address=i.email_secondary, members=[p.pk]
    )
    route(p, "email_primary")
    assert reviewer.post(url, data, secure=True).status_code == 409
    data["token"] = group(reviewer)["token"]
    assert reviewer.post(url, data, secure=True).status_code == 302
    g = group(reviewer)
    items = {x["pk"]: x for x in g["items"]}
    assert items[p.pk]["address"] == i.email_secondary
    assert "отличается" in items[p.pk]["rule"]["reason"]
    assert items[q.pk]["excluded"] and "исключён" in items[q.pk]["rule"]["reason"]
    assert all(not x["project"]["to"] for x in g["items"])
    assert (
        reviewer.post(
            url, dict(action="revoke", token=g["token"]), secure=True
        ).status_code
        == 302
    )
    assert all("отозвано" in x["rule"]["reason"] for x in group(reviewer)["items"])


def test_sent_keeps_actual_to(reviewer):
    p = make_payment("A", status="requested")
    c = Contact.objects.create(status="active", insurer=p.policy.insurer)
    ch = Channel.objects.create(
        contact=c, kind="email", status="active", value="new@example.org"
    )
    route(p, f"channel:{ch.pk}")
    make_email(p, "sent", attempts=("sent",), address="old@example.org")
    card = reviewer.get(detail(p), MONTH, secure=True)
    item = card.context["address_groups"][0]["items"][0]
    assert item["used"] == "old@example.org" and not item["project"]
    assert "new@example.org" not in card.content.decode()


def test_forward_requires_current_branch_rule(client, monkeypatch, tmp_path):
    ledger = str(tmp_path.resolve())
    monkeypatch.setenv(case.ENV, "synthetic")
    monkeypatch.setattr(invoice, "LEDGER", ledger)
    user = User.objects.create_superuser("observer-owner")
    client.force_login(user)
    signed_payment(user, "first", ledger)
    p = PaymentSchedule.objects.get()

    def show():
        with read_only(monkeypatch):
            return client.get(detail(p), MONTH, secure=True).context["handover"]

    assert not show()["to"]
    c = Contact.objects.create(status="active", branch=p.policy.branch)
    a, b = [
        Channel.objects.create(
            contact=c, kind="email", status="active", value=f"{n}@example.org"
        )
        for n in ("to", "copy")
    ]
    route(p, f"channel:{a.pk}", f"channel:{b.pk}", purpose="forward")
    draft = show()
    assert draft["to"] == a.value and draft["cc"] == b.value
    b.private = True
    b.save()
    draft = show()
    assert not draft["to"] and not draft["cc"] and not draft["rule"]["ready"]


def history_rule(p):
    i, b = p.policy.insurer_id, p.policy.branch_id
    email = "request@example.org"
    c = Contact.objects.create(insurer_id=i, branch_id=b)
    c.branches.add(b)
    ch = Channel.objects.create(contact=c, kind="email", value=" REQUEST@example.org ")
    source = SourceRecord.objects.create(
        source="history",
        status="accepted",
        key="history:" + fingerprint(["request", "to", email]),
        data=dict(
            purpose="request",
            role="to",
            email=email,
            insurer_id=i,
            approved_branch_ids=[b],
        ),
    )
    key = f"history:{source.pk}"
    assert key not in options("request", i, b)
    stamp = [email, source.pk, i, b, [[ch.pk, 1, c.pk, 1]]]
    r = Route.objects.create(
        scope=f"request:{i}:{b}:None",
        purpose="request",
        insurer_id=i,
        branch_id=b,
        version=1,
        author_id=1,
        status="active",
        targets=[dict(role="to", key=key, stamp=stamp)],
    )
    return source, c, ch, r


def test_history_only_for_approved_request_and_current_rule(reviewer, monkeypatch):
    p = make_payment()
    source, c, ch, r = history_rule(p)
    i, b = r.insurer_id, r.branch_id
    key = r.targets[0]["key"]
    with read_only(monkeypatch):
        assert options("request", i, b)[key]["title"] == "По истории запросов счетов"
        assert key not in options("quote", i, b)
        assert key not in options("request", i, b + 1)
        assert key not in options("request", i, None)
        assert group(reviewer)["items"][0]["project"]["to"] == ["request@example.org"]
    c.refresh_from_db()
    ch.refresh_from_db()
    assert c.status == ch.status == "review"
    r.pk = None
    r.version = 2
    r.status = "revoked"
    r.save()
    assert key not in options("request", i, b)
    assert not resolve(p, "request")["ready"]


@pytest.mark.parametrize(
    "change",
    [
        "private",
        "archived",
        "flag",
        "branch",
        "source",
        "role",
        "insurer",
        "key",
        "version",
        "expired",
        "extra",
    ],
)
def test_history_stops_on_change(change):
    p = make_payment()
    source, c, ch, r = history_rule(p)
    if change == "private":
        ch.private = True
    if change == "archived":
        c.status = "archived"
    if change == "flag":
        c.flags = ["Уточнить замещение"]
    if change == "branch":
        source.data["approved_branch_ids"] = [str(r.branch_id)]
    if change == "source":
        source.status = "review"
    if change == "role":
        source.data["role"] = "cc"
    if change == "insurer":
        source.data["insurer_id"] += 1
    if change == "key":
        source.key = "history:other"
    if change == "version":
        ch.version += 1
    if change == "expired":
        from datetime import date

        r.until = date(2000, 1, 1)
        r.save()
    if change == "extra":
        Channel.objects.create(contact=c, kind="email", value=ch.value)
    source.save()
    ch.save()
    c.save()
    assert r.targets[0]["key"] not in options("request", r.insurer_id, r.branch_id)
    assert not resolve(p, "request")["to"]


def test_group_isolates_exception_and_uses_one_common_lookup(reviewer, monkeypatch):
    from . import book_rules
    from unittest.mock import patch

    p = make_payment("A")
    pair(p)
    route(p, "email_primary")
    route(p, "email_secondary", payment=p.pk)
    make_payment("B")
    last = make_payment("C")
    with read_only(monkeypatch), patch.object(
        book_rules.services, "suggest", wraps=book_rules.services.suggest
    ) as calls:
        g = group(reviewer)
        assert calls.call_count == 2
        card = reviewer.get(detail(last), MONTH, secure=True)
        detail_group = card.context["address_groups"][0]
        assert detail_group["items"][0]["pk"] == last.pk
        assert detail_group["form_revision"] == g["form_revision"]
        assert [x["rule"]["to"][0] for x in g["items"]] == [
            "two@example.org",
            "one@example.org",
            "one@example.org",
        ]


def test_history_all_matching_channels_and_branch_membership(reviewer):
    p = make_payment()
    source, c, ch, r = history_rule(p)
    c.branch = None
    c.save()
    other = Contact.objects.create(
        branch=p.policy.branch, insurer=p.policy.insurer, status="active"
    )
    extra = Channel.objects.create(contact=other, kind="email", value=ch.value)
    r.targets[0]["stamp"][-1].append([extra.pk, extra.version, other.pk, other.version])
    r.save()
    assert resolve(p, "request")["ready"]
    other.private = True
    other.save()
    assert not resolve(p, "request")["ready"]
