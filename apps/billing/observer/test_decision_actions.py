"""Проверяем решения на карточке и ту же очередь без отправки писем."""
from datetime import timedelta
from django.test import Client
from django.utils import timezone
import pytest
from . import decisions, followup_drafts
from .test_observer import (
    MONTH,
    TODAY,
    FORWARD,
    User,
    admin,
    detail,
    index,
    local,
    make_email,
    make_payment,
    OutboundEmail,
)
from .test_questions import question, post
from .test_book_rules import route, pair
from .test_route_status import forward_rule
from ..models import BillyQuestionEvent as Event

pytestmark = pytest.mark.django_db


def screen(client, p):
    return client.get(detail(p), MONTH, secure=True).content.decode()


def choose(client, p, choice, **kw):
    q = question(client, p)
    assert q.direct and 'value="take"' not in screen(client, p)
    return post(client, p, q.direct, "decide", choice=choice, **kw)


def inbox(client):
    return [
        r.payment.pk for r in client.get(index(), MONTH, secure=True).context["page"]
    ]


def double():
    p = make_payment(status="sent_to_leasing")
    for i in range(2):
        make_email(p, "sent", attempts=("sent",), kind=FORWARD)
    return p


@pytest.mark.parametrize("choice", ["intentional", "duplicate"])
def test_decision_scoped_to_same_letters(admin, choice):
    p = double()
    initial = question(admin, p)
    assert initial.mode == "duplicate" and p.pk in inbox(admin)
    assert choose(admin, p, choice).status_code == 302
    assert post(admin, p, initial.direct, "decide", choice=choice).status_code == 409
    assert question(admin, p).state == "done" and p.pk not in inbox(admin)
    assert decisions.delivery_blocked(Event.objects.get()) == (choice == "duplicate")
    assert OutboundEmail.objects.count() == 2
    make_email(p, "sent", attempts=("sent",), kind=FORWARD)
    assert p.pk in inbox(admin) and question(admin, p).mode == "duplicate"


def test_change_between_view_and_post(admin):
    p = double()
    q = question(admin, p)
    p.alliance_paid = True
    p.save(update_fields=["alliance_paid"])
    assert post(admin, p, q.direct, "decide", choice="duplicate").status_code == 409
    assert choose(admin, p, "intentional").status_code == 302
    assert question(admin, p).mode == "payment" and p.pk in inbox(admin)


def test_release_and_comment_free_check_for_complex(admin):
    p = make_payment(status="requested")  # отметка без исходящего
    assert 'value="take"' in screen(admin, p)
    assert post(admin, p, question(admin, p).token).status_code == 302
    assert 'value="take"' not in screen(admin, p)
    assert post(admin, p, question(admin, p).token, "return").status_code == 302
    other = Client()
    other.force_login(User.objects.create_user("other", is_staff=True))
    token = question(admin, p).direct
    assert post(other, p, token, "decide", choice="release").status_code == 403
    assert choose(admin, p, "release").status_code == 302
    assert (
        question(other, p).state == "free" and not Event.objects.latest("version").open
    )


def test_payment_field_and_race(admin):
    p = make_payment()
    p.alliance_paid = True
    p.save(update_fields=["alliance_paid"])
    html = screen(admin, p)
    assert f"#installment-{p.pk}" in html and 'value="take"' not in html
    assert choose(admin, p, "check").status_code == 302
    q = question(admin, p)
    assert q.state == "free" and p.pk in inbox(admin)
    p.paid_date = TODAY
    p.save(update_fields=["paid_date"])
    assert post(admin, p, q.direct, "decide", choice="check").status_code == 302
    assert p.pk not in inbox(admin)
    assert not Event.objects.filter(open=True).exists()


def test_rules_and_other_cases(admin):
    p = make_payment()
    pair(p)
    assert "Проверить адреса" in screen(admin, p)
    q = question(admin, p)
    assert choose(admin, p, "duplicate").status_code == 400
    assert not Event.objects.exists()
    route(p, "email_primary")
    assert post(admin, p, q.direct, "decide", choice="check").status_code == 302
    assert question(admin, p).mode == "forward_rule"
    q = question(admin, p)
    forward_rule(p)
    assert post(admin, p, q.direct, "decide", choice="check").status_code == 302
    assert question(admin, p).state == "done" and p.pk not in inbox(admin)


def test_duplicate_only_accepts_a_verdict(admin):
    p = double()
    html = screen(admin, p)
    for choice in ("intentional", "duplicate"):
        assert f'value="{choice}"' in html
    assert 'value="later"' not in html and 'value="wait"' not in html
    assert "Разобраться завтра" not in html
    assert choose(admin, p, "later").status_code == 400
    assert (
        choose(
            admin, p, "wait", until=(TODAY + timedelta(days=1)).isoformat()
        ).status_code
        == 400
    )
    assert p.pk in inbox(admin) and not Event.objects.exists()


def previously_deferred(client, p):
    # До изменения интерфейса сотрудник уже мог отложить проверку повтора.
    row = client.get(detail(p), MONTH, secure=True).context["row"]
    Event.objects.create(
        payment_id=p.pk,
        period_code="2027-01",
        version=1,
        reason="duplicate",
        title=row.guidance.question,
        owner_id=int(client.session["_auth_user_id"]),
        owner_name="Сотрудник",
        since=timezone.now(),
        checked_at=timezone.now(),
        open=False,
        private=False,
        decision_data=dict(
            action="later",
            key=decisions.stamp(row),
            mode="duplicate",
            reasons=row.question_reasons,
            until=(TODAY + timedelta(days=1)).isoformat(),
        ),
    )


def test_previously_deferred_still_visible_on_due_date(admin, monkeypatch):
    p = double()
    previously_deferred(admin, p)
    assert p.pk not in inbox(admin)
    day = timezone.now() + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: day)
    assert p.pk in inbox(admin)


def test_waiting_and_received(admin, monkeypatch):
    p = make_payment(status="requested")
    make_email(p, "sent", attempts=("sent",))
    day = timezone.now() + timedelta(days=4)
    monkeypatch.setattr(timezone, "now", lambda: day)
    assert question(admin, p).mode == "waiting"
    assert choose(admin, p, "wait", until="").status_code == 400
    assert choose(admin, p, "wait", until=TODAY.isoformat()).status_code == 400
    assert (
        choose(
            admin, p, "wait", until=(TODAY + timedelta(days=6)).isoformat()
        ).status_code
        == 302
    )
    assert p.pk not in inbox(admin)
    assert choose(admin, p, "resume").status_code == 302
    assert choose(admin, p, "received").status_code == 302
    assert "Счёт уже получен" in screen(admin, p)
    assert question(admin, p).state == "mine"
    assert OutboundEmail.objects.count() == 1
    assert choose(admin, p, "release").status_code == 302
    again = question(admin, p)
    assert again.state == "free"
    assert "Продолжить ручную проверку" in screen(admin, p)
    assert post(admin, p, again.token).status_code == 302
    assert question(admin, p).state == "mine"


def test_new_payment_issue_wakes_deferred_duplicate(admin):
    p = double()
    previously_deferred(admin, p)
    assert p.pk not in inbox(admin)
    p.alliance_paid = True
    p.save(update_fields=["alliance_paid"])
    assert p.pk in inbox(admin)
    assert choose(admin, p, "duplicate").status_code == 302
    assert question(admin, p).mode == "payment"


def test_double_in_both_operations_disclosed(admin):
    p = double()
    for i in range(2):
        make_email(p, "sent", attempts=("sent",))
    assert "Проверьте обе группы писем" in screen(admin, p)
    assert choose(admin, p, "intentional").status_code == 302
    assert p.pk not in inbox(admin)


def test_higher_priority_after_claim(admin):
    p = make_payment(status="sent_to_leasing")
    make_email(p, "sent", attempts=("sent",), kind=FORWARD)
    p.alliance_paid = True
    p.save(update_fields=["alliance_paid"])
    assert post(admin, p, question(admin, p).token).status_code == 302
    make_email(p, "sent", attempts=("sent",), kind=FORWARD)
    assert question(admin, p).mode == "duplicate"
    assert choose(admin, p, "intentional").status_code == 302
    assert question(admin, p).mode == "payment"
