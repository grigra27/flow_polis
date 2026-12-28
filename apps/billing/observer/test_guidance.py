from datetime import date
from types import SimpleNamespace

import pytest

from . import guidance, invoice_list, one_case, one_invoice
from .test_attention import totals, two_addresses
from .test_invoice_list import signed_payment
from .test_observer import (
    FORWARD,
    MONTH,
    TODAY,
    User,
    admin,
    detail,
    index,
    local,
    make_payment,
    make_email,
    read_only,
)

pytestmark = pytest.mark.django_db
DEC = {"period": "2026-12"}


def same(client, payment, params=MONTH):
    listing = client.get(index(), params | {"scope": "all"}, secure=True)
    row = next(r for r in listing.context["page"] if r.payment.pk == payment.pk)
    card = client.get(detail(payment), params, secure=True).context["row"]
    assert (row.guidance, row.attention, row.responsibility) == (
        card.guidance,
        card.attention,
        card.responsibility,
    )
    assert row.guidance.question and row.guidance.why and row.guidance.action
    assert getattr(row, "response_note", "") == getattr(card, "response_note", "")
    return row


def test_assignment_filters_before_totals(admin, monkeypatch):
    actor = User.objects.get(username="demo")
    other = User.objects.create_user("private-assignee")
    mine, away, free = [make_payment(str(n)) for n in range(3)]
    no_task = make_payment("missing", task=False)
    for payment, user in ((mine, actor), (away, other)):
        payment.billing_task.responsible = user
        payment.billing_task.save(update_fields=["responsible"])
    with read_only(monkeypatch):
        for key, expected in [
            ("mine", {mine.pk}),
            ("free", {free.pk, no_task.pk}),
            ("", {mine.pk, away.pk, free.pk, no_task.pk}),
        ]:
            page = admin.get(index(), MONTH | {"owner": key}, secure=True)
            assert {r.payment.pk for r in page.context["page"]} == expected
            assert sum(totals(page).values()) == len(expected)
            assert "private-assignee" not in page.content.decode()
        assert same(admin, mine).responsibility == "Вы отвечаете за взнос"
        assert same(admin, away).responsibility == "Другой ответственный"
        assert same(admin, free).responsibility == "Ответственный не назначен"
        assert same(admin, no_task).responsibility == "Нет задачи"


def test_overdue_with_both_routes_unresolved_and_mixed_risk(
    admin, monkeypatch, django_assert_num_queries
):
    p = make_payment(due=date(2026, 12, 22))
    two_addresses(p)
    risk = make_payment("D", status="sent_to_leasing")
    for _ in range(2):
        make_email(risk, "sent", kind=FORWARD, attempts=("sent",))
    risk.alliance_paid = True
    risk.save(update_fields=["alliance_paid"])
    with read_only(monkeypatch):
        row = same(admin, p, DEC)
        assert row.attention == "help" and row.guidance.target == "request_rule"
        assert "Срок запроса прошёл" in row.guidance.why
        assert (
            "несколько адресов" in row.guidance.why
            and "Альянсе" not in row.guidance.why
        )
        assert row.question_reasons == ["request_rule", "overdue"]
        danger = same(admin, risk)
        assert (
            danger.guidance.target == "history"
            and danger.guidance.question == "Второе письмо отправили намеренно?"
        )
        assert "Альянс — 2" in danger.guidance.why and "без даты" in danger.guidance.why
        assert not danger.can_forward_rule and len(danger.issues) >= 2
        with django_assert_num_queries(0):
            for item in (row, danger):
                guidance.annotate(item, TODAY, archived=False, viewer_id=None)
                assert item.responsibility != "Вы отвечаете за взнос"


@pytest.mark.parametrize("state", ["draft", "cancelled"])
def test_prior_letter_still_needs_attention_after_deadline(admin, state, monkeypatch):
    p = make_payment(due=date(2026, 12, 28))
    make_email(p, state)
    with read_only(monkeypatch):
        row = same(admin, p, DEC)
        assert (
            row.state == state
            and row.attention == "help"
            and row.guidance.target == "history"
        )
        assert "Срок запроса прошёл 14.12.2026" in row.guidance.why


def test_closed_and_archive_do_not_create_work(admin, monkeypatch):
    p = make_payment(status="sent_to_leasing")
    make_email(p, "sent", kind=FORWARD, attempts=("sent",))
    two_addresses(p)
    with read_only(monkeypatch):
        row = same(admin, p)
        assert row.attention == "info" and "Повторно" in row.guidance.question
        assert not row.responsibility and not row.can_request_rule
    period = p.billing_task.period
    period.status = period.STATUS_ARCHIVED
    period.save(update_fields=["status"])
    with read_only(monkeypatch):
        row = same(admin, p)
        assert "архиве" in row.guidance.question and not row.can_forward_rule


def test_invoice_category_is_scoped_on_both_pages(client, monkeypatch, tmp_path):
    folder = str(tmp_path.resolve())
    monkeypatch.setenv(one_case.ENV, "synthetic")
    monkeypatch.setattr(one_invoice, "LEDGER", folder)
    owner = User.objects.create_superuser("owner")
    client.force_login(owner)
    letter = signed_payment(owner, "match", folder)
    p = letter.content_object.payment_schedule
    with read_only(monkeypatch):
        row = same(client, p)
        assert row.attention == "addresses" and row.guidance.target == "forward_rule"
        data = client.get(index(), MONTH | {"scope": "addresses"}, secure=True).context[
            "missing_routes"
        ][0]
        assert data["request"] == 0 and data["forward"] == 1
        inbox = client.get(index(), MONTH, secure=True).content.decode()
        assert f"Передать до {row.transfer:%d.%m.%Y}" in inbox
        assert "Запросить до" not in inbox
    client.force_login(User.objects.create_user("reader", is_staff=True))
    with read_only(monkeypatch):
        row = same(client, p)
        assert row.attention == "waiting" and "сумм" not in row.guidance.why.lower()
        assert not hasattr(row, "invoice_status") and "@" not in str(row.guidance)


def test_all_visible_receipts_have_an_action(django_assert_num_queries):
    cases = {
        (s, d)
        for s, details in one_invoice.BATCH_STATUS.items()
        for d in details
        if s != "absent"
    }
    cases.update((s, None) for s in (*one_invoice.LABELS, "stale") if s != "absent")
    with django_assert_num_queries(0):
        for status, detail_code in cases:
            row = SimpleNamespace()
            invoice_list.display_result(
                row, dict(status=status, detail=detail_code, equal=status == "same")
            )
            hint = guidance._invoice(row, status, False)
            assert (
                hint.question and hint.action and hint.why and hint.target == "invoice"
            )
            assert "SMTP" not in str(hint) and "@" not in str(hint)


def test_pair_and_next_check_are_visible_only_in_context(client, monkeypatch, tmp_path):
    ledger = str(tmp_path.resolve())
    monkeypatch.setattr(one_invoice, "LEDGER", ledger)
    owner = User.objects.create_superuser("reader")
    client.force_login(owner)
    mail = signed_payment(
        owner, "PAIR", ledger, second="example@example.test", waiting=True
    )
    p = mail.content_object.payment_schedule
    monkeypatch.delenv(one_case.ENV, raising=False)
    with read_only(monkeypatch):
        before = same(client, p)
        assert "Один запрос на два адреса" in before.response_note
        assert "Следующая проверка" not in before.response_note
    monkeypatch.setenv(one_case.ENV, "synthetic")
    with read_only(monkeypatch):
        after = same(client, p)
        assert "Следующая проверка по расписанию" in after.response_note
        assert "Прямого ответа пока нет" in after.response_note
        assert "@" not in str(after.guidance)


@pytest.mark.parametrize("edit", [True, False])
def test_card_words_match_permissions(client, edit, monkeypatch):
    from .test_book_rules import pair

    user = User.objects.create_user("desk-reader", is_staff=True, is_superuser=edit)
    client.force_login(user)
    p = make_payment("rule")
    pair(p)
    paid = make_payment("paid")
    paid.alliance_paid = True
    paid.save(update_fields=["alliance_paid"])
    with read_only(monkeypatch):
        rule = client.get(detail(p), MONTH, secure=True).content.decode()
        date_card = client.get(detail(paid), MONTH, secure=True).content.decode()
    assert ("Настроить получателей" in rule) == edit
    assert ("Открыть правило" in rule) != edit
    assert 'value="check">Проверить адреса' in rule
    assert ("Указать дату оплаты" in date_card) == edit
    assert ("Открыть график" in date_card) != edit
    assert 'value="check">Проверить дату' in date_card
    assert f"#installment-{paid.pk}" in date_card
    assert 'value="take"' not in rule and 'value="take"' not in date_card
