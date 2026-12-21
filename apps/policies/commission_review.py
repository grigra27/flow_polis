"""Явная смена базовых ссылок в форме одного существующего полиса."""
from django import forms
from django.utils import timezone
from django.utils.crypto import salted_hmac

from apps.insurers.commissions import rate_selection
from apps.insurers.models import CommissionRate


def contract_closed(end_date, active, termination, today):
    return end_date < today or (termination <= today if termination else not active)


class CommissionReview:
    def __init__(self, policy, *, lock, can_change_payments):
        self.pair = (policy.insurer_id, policy.insurance_type_id)
        self.can_change_payments = can_change_payments
        self.today = timezone.localdate()
        self.closed = contract_closed(
            policy.end_date, policy.policy_active, policy.termination_date, self.today
        )
        self.base = policy.default_commission_rate
        self.mismatch = bool(policy.commission_rate_id and not self.base)
        rows = policy.payment_schedule.order_by("year_number", "installment_number")
        if lock:
            # В транзакции админки полис уже заблокирован. Не блокируем
            # nullable JOIN со справочником на PostgreSQL.
            rows = rows.select_for_update(of=("self",))
        self.rows = list(rows.select_related("commission_rate"))
        snapshot = [
            policy.pk,
            policy.updated_at,
            self.pair,
            policy.start_date,
            policy.commission_rate_id,
            policy.commission_rate_origin,
            self.closed,
        ]
        for row in self.rows:
            rate = row.commission_rate
            row.rate_pair = (rate.insurer_id, rate.insurance_type_id) if rate else None
            row.protected = bool(
                self.closed or row.paid_date or row.insurer_date or row.alliance_paid
            )
            if (
                rate
                and row.rate_pair != self.pair
                and (not row.protected or not self.base)
            ):
                self.mismatch = True
            snapshot.append(
                (
                    row.pk,
                    row.updated_at,
                    row.year_number,
                    row.installment_number,
                    row.due_date,
                    row.amount,
                    row.kv_rub,
                    row.commission_rate_id,
                    row.paid_date,
                    row.insurer_date,
                    row.alliance_paid,
                )
            )
        self.mismatch = self.mismatch and not self.closed
        self.snapshot = salted_hmac(
            "policies.commission-review", repr(snapshot)
        ).hexdigest()

    def targets(self, pair):
        return [
            row
            for row in self.rows
            if not row.protected
            and row.rate_pair != pair
            and (row.rate_pair or pair != self.pair)
        ]


class CommissionReviewMixin:
    """Одна проверка для обычного полиса и прокси ОСАГО."""

    can_change_payments = False
    review = None
    decision = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk and "commission_rate" in self.fields:
            self.review = CommissionReview(
                self.instance,
                lock=self.is_bound,
                can_change_payments=self.can_change_payments,
            )
            if self.is_bound and "commission_rate" not in self.data:
                # Отключённый select не передаётся браузером. В отсутствие
                # ручного выбора поля не должны очищаться даже после ошибки.
                self.data = self.data.copy()
                self.data["commission_rate"] = self.instance.commission_rate_id or ""
            # После ошибки нельзя выдать устаревшим полям графика свежий снимок.
            self.review_stamp = self.data.get("_rate_snapshot", self.review.snapshot)

    def clean(self):
        data = super().clean()
        if not self.review or self.errors:
            return data
        review = self.review
        pair = (data["insurer"].pk, data["insurance_type"].pk)
        changed = pair != review.pair
        choice = self.data.get("_rate_choice")
        if self.review_stamp != review.snapshot:
            raise forms.ValidationError(
                "Полис или график уже изменился. Заново откройте полис и проверьте взносы."
            )
        if not changed and not choice:
            return data
        if choice not in ("apply", "keep") or "_rate_snapshot" not in self.data:
            raise forms.ValidationError(
                "Проверьте предложение по КВ и выберите, обновить ли ставку."
            )
        if not changed and not review.mismatch:
            raise forms.ValidationError(
                "Расхождения по КВ больше нет. Заново откройте полис."
            )
        rate = (
            CommissionRate.objects.for_policy(*pair, data["start_date"])
            .select_for_update()
            .first()
        )
        if self.data.get("_rate_offer") != rate_selection(
            *pair, data["start_date"], rate
        ):
            raise forms.ValidationError(
                "Предложение по КВ устарело. Проверьте ставку и выберите ещё раз."
            )
        self.decision = choice
        if choice == "keep":
            data["commission_rate"] = self.instance.commission_rate
            return data
        if (
            not rate
            or review.closed
            or contract_closed(
                data["end_date"],
                data["policy_active"],
                data["termination_date"],
                review.today,
            )
        ):
            raise forms.ValidationError(
                "Для этих условий обновление ставки недоступно."
            )
        if not review.can_change_payments:
            raise forms.ValidationError(
                "Для обновления графика нужны права на изменение платежей."
            )
        data["commission_rate"] = rate
        self.rate_targets = review.targets(pair)
        self.instance._reviewing_commission = True
        return data
