"""Сверка с Ингосстрахом: доступ, выборка, Excel и прежний отчёт по КВ."""

import io
import logging
from datetime import date, datetime
from decimal import Decimal

import pytest
from django.contrib.auth.models import Group, Permission
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from apps.clients.models import Client
from apps.insurers.models import Branch, InsuranceType, Insurer
from apps.policies.models import PaymentSchedule, Policy
from apps.reports.ingosstrakh import last_completed_month, month_bounds
from apps.reports.permissions import can_export_ingosstrakh_reconciliation

pytestmark = pytest.mark.django_db

NOVEMBER = {"ingos_month": 11, "ingos_year": 2026}
EXPORT_URL = reverse("reports:export_ingosstrakh_reconciliation")
INDEX_URL = reverse("reports:index")
COMMISSION_URL = reverse("reports:export_commission_report")


def permission():
    return Permission.objects.get(
        codename="export_ingosstrakh_reconciliation",
        content_type__app_label="reports",
    )


def make_user(django_user_model, username, **flags):
    return django_user_model.objects.create_user(
        username, password="test-pass", **flags
    )


def grant(user, via_group=False):
    perm = permission()
    if via_group:
        group = Group.objects.create(name=f"Сверка {user.username}")
        group.permissions.add(perm)
        user.groups.add(group)
    else:
        user.user_permissions.add(perm)
    return perm


@pytest.fixture
def catalog():
    insurer = Insurer.objects.create(insurer_name="Ингосстрах")
    other = Insurer.objects.create(insurer_name="Другая СК")
    branch = Branch.objects.create(branch_name="Филиал Север")
    other_branch = Branch.objects.create(branch_name="Филиал Юг")
    client = Client.objects.create(client_name="Лизингополучатель")
    holder = Client.objects.create(client_name="СтраховательСекретный")
    kasko = InsuranceType.objects.create(name="КАСКО тест")
    osago = InsuranceType.objects.create(name="ОСАГО тест", is_osago=True)
    return {
        "insurer": insurer,
        "other": other,
        "branch": branch,
        "other_branch": other_branch,
        "client": client,
        "holder": holder,
        "kasko": kasko,
        "osago": osago,
    }


def add_payment(
    catalog,
    number,
    *,
    insurer=None,
    branch=None,
    insurance_type=None,
    start=date(2026, 10, 1),
    end=None,
    paid=date(2026, 11, 15),
    due=None,
    insurer_date=None,
    kv=Decimal("1000.00"),
    amount=Decimal("10000.00"),
    insurance_sum=Decimal("500000.00"),
    policy_active=True,
    dfa_active=True,
    dfa=None,
    holder=None,
    description="Объект страхования",
    installment=1,
    policy=None,
):
    if policy is None:
        policy = Policy.objects.create(
            policy_number=number,
            dfa_number="" if dfa is None else dfa,
            client=catalog["client"],
            policyholder=catalog["holder"] if holder is None else holder,
            insurer=catalog["insurer"] if insurer is None else insurer,
            branch=catalog["branch"] if branch is None else branch,
            insurance_type=catalog["kasko"]
            if insurance_type is None
            else insurance_type,
            property_description=description,
            start_date=start,
            end_date=end or date(start.year + 1, start.month, start.day),
            policy_active=policy_active,
            dfa_active=dfa_active,
        )
    PaymentSchedule.objects.create(
        policy=policy,
        year_number=1,
        installment_number=installment,
        due_date=due or paid or start,
        amount=amount,
        insurance_sum=insurance_sum,
        kv_rub=kv,
        paid_date=paid,
        insurer_date=insurer_date,
    )
    return policy


def workbook(response):
    assert response.status_code == 200, getattr(response, "url", response.status_code)
    assert response["Content-Type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    return load_workbook(io.BytesIO(response.content))


def cell_date(value):
    if isinstance(value, datetime):
        return value.date()
    return value


def numbers_in(response, column=2):
    sheet = workbook(response).active
    return [
        sheet.cell(row=row, column=column).value
        for row in range(5, sheet.max_row + 1)
        if sheet.cell(row=row, column=column).value
    ]


def export(client, params=None, **extra):
    query = dict(NOVEMBER)
    if params:
        query.update(params)
    query.update(extra)
    return client.get(EXPORT_URL, query)


class TestExportPageLayout:
    def test_csv_export_is_gone_and_reconciliation_takes_its_place(
        self, client, django_user_model
    ):
        user = make_user(django_user_model, "layout-super", is_superuser=True)
        client.force_login(user)
        body = client.get(INDEX_URL).content.decode()
        assert "Экспорт CSV" not in body
        assert "csvExportFaqModal" not in body
        assert "export/policies-csv" not in body
        assert body.count('class="exp-card-title">Сверка с Ингосстрахом') == 1
        order = [
            body.index("Отчет по КВ по конкретной компании"),
            body.index("Отчет по 3%"),
            body.index("КВ за месяц по всему портфелю"),
            body.index('class="exp-card-title">Сверка с Ингосстрахом'),
        ]
        assert order == sorted(order)

        removed = client.get(
            "/reports/export/policies-csv/",
            {"start_date": "2026-10-01", "end_date": "2026-11-01"},
        )
        assert removed.status_code == 404
        assert "text/csv" not in removed.get("Content-Type", "")
        client.logout()
        anonymous = client.get("/reports/export/policies-csv/")
        assert anonymous.status_code == 404

    def test_csv_and_reconciliation_cards_stay_hidden_without_permission(
        self, client, django_user_model
    ):
        for username, flags in (
            ("layout-staff", {"is_staff": True}),
            ("layout-user", {}),
        ):
            user = make_user(django_user_model, username, **flags)
            client.force_login(user)
            body = client.get(INDEX_URL).content.decode()
            assert "Экспорт CSV" not in body
            assert "csvExportFaqModal" not in body
            assert 'class="exp-card-title">Сверка с Ингосстрахом' not in body
            assert "ingos_month" not in body


class TestMonthBounds:
    def test_last_completed_month_crosses_year(self):
        assert last_completed_month(date(2026, 12, 2)) == (11, 2026)
        assert last_completed_month(date(2027, 1, 1)) == (12, 2026)

    def test_bounds_cover_month_lengths_and_leap_day(self):
        assert month_bounds(2026, 11) == (date(2026, 11, 1), date(2026, 12, 1))
        assert month_bounds(2026, 12) == (date(2026, 12, 1), date(2027, 1, 1))
        assert month_bounds(2028, 2) == (date(2028, 2, 1), date(2028, 3, 1))
        start, end = month_bounds(2028, 2)
        assert date(2028, 2, 29) >= start
        assert date(2028, 2, 29) < end


class TestAccess:
    def test_permission_exists_and_does_not_grant_edits(self, django_user_model):
        perm = permission()
        assert perm.name == "Может формировать отчёт „Сверка с Ингосстрахом“"
        assert perm.content_type.app_label == "reports"
        user = make_user(django_user_model, "only-export", is_staff=True)
        grant(user)
        user = type(user).objects.get(pk=user.pk)
        assert user.has_perm("reports.export_ingosstrakh_reconciliation")
        assert not user.has_perm("policies.change_policy")
        assert not user.has_perm("policies.change_paymentschedule")
        assert not user.has_perm("insurers.change_insurer")
        assert not user.has_perm("reports.change_customexporttemplate")

    @pytest.mark.parametrize(
        "username, flags, allowed",
        [
            ("super", {"is_superuser": True, "is_staff": True}, True),
            ("super-no-staff", {"is_superuser": True, "is_staff": False}, True),
            ("staff-direct", {"is_staff": True}, True),
            ("staff-group", {"is_staff": True}, True),
            ("staff-none", {"is_staff": True}, False),
            ("regular", {}, False),
            ("regular-with-perm", {}, False),
        ],
    )
    def test_card_and_file_follow_the_same_rule(
        self, client, django_user_model, catalog, username, flags, allowed
    ):
        user = make_user(django_user_model, username, **flags)
        if username == "staff-direct":
            grant(user)
        elif username == "staff-group":
            grant(user, via_group=True)
        elif username == "regular-with-perm":
            grant(user)
        add_payment(catalog, "IN-ALLOW", dfa="DFA-1")
        client.force_login(user)

        page = client.get(INDEX_URL)
        body = page.content.decode()
        file_response = export(client)

        if allowed:
            assert "Сверка с Ингосстрахом" in body
            assert "ingosstrakhReconciliationFaqModal" in body
            assert "IN-ALLOW" in numbers_in(file_response)
        else:
            assert "Сверка с Ингосстрахом" not in body
            assert "ingosstrakhReconciliationFaqModal" not in body
            assert file_response.status_code == 302
            assert file_response.url.endswith("/accounts/access-denied/")

    def test_inactive_user_is_denied_even_with_permission(
        self, client, django_user_model, catalog
    ):
        user = make_user(
            django_user_model, "inactive-admin", is_staff=True, is_active=False
        )
        grant(user)
        assert can_export_ingosstrakh_reconciliation(user) is False
        add_payment(catalog, "IN-INACTIVE")
        client.force_login(user)
        # Auth backend не поднимает неактивную сессию, поэтому файл недоступен.
        response = export(client)
        assert response.status_code == 302
        assert "/accounts/login/" in response.url
        assert "spreadsheet" not in response.get("Content-Type", "")

    def test_inactive_superuser_is_denied(self, client, django_user_model):
        user = make_user(
            django_user_model,
            "inactive-super",
            is_superuser=True,
            is_staff=True,
            is_active=False,
        )
        assert can_export_ingosstrakh_reconciliation(user) is False
        client.force_login(user)
        response = client.get(EXPORT_URL, NOVEMBER)
        assert response.status_code == 302
        assert "/accounts/login/" in response.url
        assert "spreadsheet" not in response.get("Content-Type", "")

    def test_anonymous_is_sent_to_login(self, client):
        response = client.get(EXPORT_URL, NOVEMBER)
        assert response.status_code == 302
        assert "/accounts/login/" in response.url

    def test_revoked_permission_closes_the_export(
        self, client, django_user_model, catalog
    ):
        user = make_user(django_user_model, "revoked", is_staff=True)
        perm = grant(user)
        add_payment(catalog, "IN-REVOKE")
        client.force_login(user)
        assert export(client).status_code == 200

        user.user_permissions.remove(perm)
        response = export(client)
        assert response.status_code == 302
        assert response.url.endswith("/accounts/access-denied/")
        assert "Сверка с Ингосстрахом" not in client.get(INDEX_URL).content.decode()


class TestSelection:
    def test_november_2026_matrix(self, client, django_user_model, catalog):
        user = make_user(django_user_model, "matrix", is_superuser=True)
        client.force_login(user)
        add_payment(
            catalog, "BEFORE-START", start=date(2026, 9, 30), paid=date(2026, 11, 15)
        )
        add_payment(catalog, "CUTOFF", start=date(2026, 10, 1), paid=date(2026, 11, 1))
        add_payment(
            catalog,
            "APPROVED",
            start=date(2026, 10, 1),
            paid=date(2026, 11, 15),
            insurer_date=date(2026, 11, 20),
        )
        add_payment(
            catalog,
            "APPROVED-LATER",
            start=date(2026, 10, 10),
            paid=date(2026, 11, 30),
            insurer_date=date(2026, 12, 1),
        )
        add_payment(
            catalog, "PREV-MONTH", start=date(2026, 10, 1), paid=date(2026, 10, 31)
        )
        add_payment(
            catalog, "NEXT-MONTH", start=date(2026, 10, 1), paid=date(2026, 12, 1)
        )
        add_payment(
            catalog, "UNPAID", start=date(2026, 11, 1), paid=None, due=date(2026, 11, 1)
        )
        add_payment(
            catalog,
            "OTHER-INSURER",
            insurer=catalog["other"],
            start=date(2026, 10, 1),
            paid=date(2026, 11, 15),
        )
        add_payment(catalog, "ZERO-KV", kv=Decimal("0.00"))
        add_payment(catalog, "NEGATIVE-KV", kv=Decimal("-10.00"))
        add_payment(
            catalog,
            "OSAGO-IN",
            insurance_type=catalog["osago"],
            insurance_sum=None,
            end=date(2027, 9, 30),
        )
        add_payment(catalog, "INACTIVE", policy_active=False)
        add_payment(catalog, "DFA-CLOSED", dfa_active=False)
        add_payment(catalog, "SOUTH", branch=catalog["other_branch"])

        selected = set(numbers_in(export(client)))
        assert selected == {
            "CUTOFF",
            "APPROVED",
            "APPROVED-LATER",
            "OSAGO-IN",
            "INACTIVE",
            "DFA-CLOSED",
            "SOUTH",
        }

    def test_several_payments_of_one_policy_stay_separate(
        self, client, django_user_model, catalog
    ):
        user = make_user(django_user_model, "multi", is_superuser=True)
        client.force_login(user)
        policy = add_payment(
            catalog,
            "MULTI",
            dfa="0099",
            paid=date(2026, 11, 5),
            due=date(2026, 11, 1),
            installment=1,
        )
        add_payment(
            catalog,
            "MULTI",
            policy=policy,
            paid=date(2026, 11, 20),
            due=date(2026, 11, 10),
            installment=2,
        )
        assert numbers_in(export(client)) == ["MULTI", "MULTI"]

    def test_paid_date_edges_december_january_and_leap_day(
        self, client, django_user_model, catalog
    ):
        user = make_user(django_user_model, "edges", is_superuser=True)
        client.force_login(user)
        add_payment(catalog, "DEC-31", paid=date(2026, 12, 31))
        add_payment(catalog, "JAN-01", paid=date(2027, 1, 1))
        add_payment(catalog, "FEB-29", paid=date(2028, 2, 29))
        add_payment(catalog, "MAR-01", paid=date(2028, 3, 1))

        december = set(
            numbers_in(export(client, {"ingos_month": 12, "ingos_year": 2026}))
        )
        january = set(
            numbers_in(export(client, {"ingos_month": 1, "ingos_year": 2027}))
        )
        february = set(
            numbers_in(export(client, {"ingos_month": 2, "ingos_year": 2028}))
        )
        march = set(numbers_in(export(client, {"ingos_month": 3, "ingos_year": 2028})))
        assert december == {"DEC-31"}
        assert january == {"JAN-01"}
        assert february == {"FEB-29"}
        assert march == {"MAR-01"}

    def test_request_cannot_replace_insurer_or_start_date(
        self, client, django_user_model, catalog
    ):
        user = make_user(django_user_model, "tamper", is_superuser=True)
        client.force_login(user)
        add_payment(catalog, "OURS", start=date(2026, 10, 1))
        add_payment(
            catalog,
            "THEIRS",
            insurer=catalog["other"],
            start=date(2026, 10, 1),
        )
        add_payment(catalog, "TOO-EARLY", start=date(2026, 9, 1))
        response = client.get(
            EXPORT_URL,
            {
                **NOVEMBER,
                "insurer": catalog["other"].id,
                "min_start": "2000-01-01",
                "start_date": "2000-01-01",
            },
        )
        selected = set(numbers_in(response))
        assert selected == {"OURS"}

    def test_missing_and_ambiguous_insurer_do_not_build_a_file(
        self, client, django_user_model, caplog
    ):
        user = make_user(django_user_model, "resolver", is_superuser=True)
        client.force_login(user)
        caplog.set_level(logging.ERROR)

        missing = client.get(EXPORT_URL, NOVEMBER, follow=True)
        assert missing.status_code == 200
        assert "нет записи «Ингосстрах»" in missing.content.decode()
        assert "resolution=missing" in caplog.text

        Insurer.objects.create(insurer_name="Ингосстрах")
        Insurer.objects.create(insurer_name="ИНГОССТРАХ")
        ambiguous = client.get(EXPORT_URL, NOVEMBER, follow=True)
        assert "несколько записей «Ингосстрах»" in ambiguous.content.decode()
        assert "resolution=ambiguous" in caplog.text
        assert "Страхователь" not in caplog.text

    def test_empty_period_keeps_the_selection(self, client, django_user_model, catalog):
        user = make_user(django_user_model, "empty", is_superuser=True)
        client.force_login(user)
        response = client.get(EXPORT_URL, NOVEMBER, follow=True)
        body = response.content.decode()
        assert "Нет данных для сверки с Ингосстрахом за 11.2026." in body
        assert 'value="11" selected' in body
        assert 'value="2026" selected' in body

    @pytest.mark.parametrize(
        "slug, params",
        [
            ("empty", {}),
            ("month-zero", {"ingos_month": 0, "ingos_year": 2026}),
            ("month-13", {"ingos_month": 13, "ingos_year": 2026}),
            ("month-text", {"ingos_month": "ноябрь", "ingos_year": 2026}),
            ("year-old", {"ingos_month": 11, "ingos_year": 1999}),
            ("year-text", {"ingos_month": 11, "ingos_year": "год"}),
        ],
    )
    def test_invalid_period_does_not_create_a_file(
        self, client, django_user_model, catalog, slug, params
    ):
        user = make_user(django_user_model, f"bad-{slug}", is_superuser=True)
        client.force_login(user)
        add_payment(catalog, "SHOULD-NOT-LEAK")
        response = client.get(EXPORT_URL, params)
        assert response.status_code == 302
        assert "spreadsheet" not in response.get("Content-Type", "")

    def test_export_query_count_does_not_grow_with_rows(
        self, client, django_user_model, catalog
    ):
        user = make_user(django_user_model, "queries", is_superuser=True)
        client.force_login(user)
        add_payment(catalog, "Q-1")
        export(client)

        def payment_selects():
            with CaptureQueriesContext(connection) as captured:
                response = export(client)
            assert response.status_code == 200
            return [
                query["sql"]
                for query in captured.captured_queries
                if "policies_paymentschedule" in query["sql"].lower()
            ]

        before = payment_selects()
        add_payment(catalog, "Q-2", paid=date(2026, 11, 16))
        add_payment(catalog, "Q-3", paid=date(2026, 11, 17))
        after = payment_selects()
        assert len(after) == len(before)
        assert len(before) <= 2


class TestExcel:
    def test_workbook_layout_values_and_filename(
        self, client, django_user_model, catalog, monkeypatch
    ):
        monkeypatch.setattr(timezone, "localdate", lambda: date(2026, 12, 2))
        user = make_user(django_user_model, "excel", is_superuser=True)
        client.force_login(user)
        first = add_payment(
            catalog,
            "00099",
            dfa="00123",
            start=date(2026, 10, 1),
            end=date(2027, 9, 30),
            paid=date(2026, 11, 2),
            due=date(2026, 11, 1),
            amount=Decimal("10000.00"),
            kv=Decimal("1500.00"),
            insurance_sum=Decimal("250000.50"),
            description="=1+1",
            branch=catalog["branch"],
        )
        add_payment(
            catalog,
            "00050",
            dfa="00050",
            paid=date(2026, 11, 2),
            policy=None,
        )
        add_payment(
            catalog,
            "00100",
            dfa="00100",
            paid=date(2026, 11, 1),
        )
        # The second call above created its own policy. Reorder expectation:
        # 00100 on 1 Nov, then 00050 and 00099 on 2 Nov.
        del first

        response = export(client)
        assert (
            response["Content-Disposition"]
            == 'attachment; filename="ingosstrakh_reconciliation_2026_11.xlsx"'
        )
        assert "no-store" in response["Cache-Control"]
        book = workbook(response)
        assert book.sheetnames == [book.sheetnames[0]]
        assert len(book.sheetnames) == 1
        sheet = book.active
        assert sheet.max_column == 13
        assert [cell.value for cell in sheet[3]] == [
            "Номер ДФА",
            "Номер полиса",
            "Страхователь",
            "Дата начала страхования",
            "Дата оконч. страхования",
            "Объект страхования",
            "Страховая сумма",
            "Очередной взнос",
            "КВ %",
            "КВ руб",
            "Дата платежа по договору",
            "Дата факт. оплаты",
            "Филиал",
        ]
        assert sheet.freeze_panes == "A5"
        assert str(next(iter(sheet.merged_cells.ranges))) == "A1:M1"
        assert sheet.auto_filter.ref == f"A3:M{sheet.max_row}"
        assert sheet.max_row == 7
        title = sheet.cell(row=1, column=1).value
        assert "СВЕРКА С ИНГОССТРАХОМ — НОЯБРЬ 2026 — НА 02.12.2026" == title
        assert sheet.cell(row=5, column=2).value == "00100"
        assert [
            sheet.cell(row=6, column=2).value,
            sheet.cell(row=7, column=2).value,
        ] == [
            "00050",
            "00099",
        ]

        row = 7
        assert sheet.cell(row=row, column=1).value == "00123"
        assert sheet.cell(row=row, column=1).data_type == "s"
        assert sheet.cell(row=row, column=1).number_format == "@"
        assert sheet.cell(row=row, column=2).value == "00099"
        assert sheet.cell(row=row, column=2).data_type == "s"
        assert sheet.cell(row=row, column=2).number_format == "@"
        assert sheet.cell(row=row, column=3).value == "СтраховательСекретный"
        assert cell_date(sheet.cell(row=row, column=4).value) == date(2026, 10, 1)
        assert cell_date(sheet.cell(row=row, column=5).value) == date(2027, 9, 30)
        assert sheet.cell(row=row, column=6).value == "=1+1"
        assert sheet.cell(row=row, column=6).data_type == "s"
        assert sheet.cell(row=row, column=7).value == 250000.50
        assert sheet.cell(row=row, column=8).value == 10000
        assert sheet.cell(row=row, column=9).value == 15
        assert sheet.cell(row=row, column=10).value == 1500
        assert cell_date(sheet.cell(row=row, column=11).value) == date(2026, 11, 1)
        assert cell_date(sheet.cell(row=row, column=12).value) == date(2026, 11, 2)
        assert sheet.cell(row=row, column=13).value == "Филиал Север"
        for column in (7, 8, 10):
            assert sheet.cell(row=row, column=column).number_format == "#,##0.00"
        for column in (4, 5, 11, 12):
            assert sheet.cell(row=row, column=column).number_format == "DD.MM.YYYY"
        assert "Итого" not in " ".join(
            str(cell.value) for cell in sheet[sheet.max_row] if cell.value
        )

    def test_success_log_has_no_personal_or_financial_payload(
        self, client, django_user_model, catalog, caplog
    ):
        user = make_user(django_user_model, "logger", is_superuser=True)
        client.force_login(user)
        add_payment(catalog, "LOG-1", kv=Decimal("1500.55"))
        caplog.set_level(logging.INFO)
        assert export(client).status_code == 200
        assert "exported ingosstrakh reconciliation" in caplog.text
        assert "logger" in caplog.text
        assert "11.2026" in caplog.text
        assert "count: 1" in caplog.text
        assert "СтраховательСекретный" not in caplog.text
        assert "1500.55" not in caplog.text


class TestPeriodDefaults:
    def test_december_defaults_to_previous_month(
        self, client, django_user_model, catalog, monkeypatch
    ):
        monkeypatch.setattr(timezone, "localdate", lambda: date(2026, 12, 2))
        user = make_user(django_user_model, "december", is_superuser=True)
        client.force_login(user)
        add_payment(catalog, "OLD-YEAR", paid=date(2024, 5, 1), start=date(2024, 1, 1))
        body = client.get(INDEX_URL).content.decode()
        assert 'value="11" selected' in body
        assert 'value="2026" selected' in body
        assert 'value="12"' in body
        assert 'value="2024"' in body
        assert 'value="2027"' not in body

    def test_january_defaults_to_december_of_previous_year(
        self, client, django_user_model, monkeypatch
    ):
        monkeypatch.setattr(timezone, "localdate", lambda: date(2027, 1, 15))
        Insurer.objects.create(insurer_name="Ингосстрах")
        user = make_user(django_user_model, "january", is_superuser=True)
        client.force_login(user)
        body = client.get(INDEX_URL).content.decode()
        assert 'value="12" selected' in body
        assert 'value="2026" selected' in body
        assert 'value="2027"' in body


class TestCommissionReportRegression:
    def test_existing_commission_report_is_unchanged(
        self, client, django_user_model, catalog
    ):
        user = make_user(django_user_model, "kv-staff", is_staff=True)
        client.force_login(user)
        add_payment(
            catalog,
            "KV-OLD-START",
            start=date(2026, 9, 30),
            paid=date(2026, 5, 4),
            due=date(2026, 5, 1),
            insurer_date=None,
        )
        add_payment(
            catalog,
            "KV-APPROVED",
            paid=date(2026, 11, 15),
            insurer_date=date(2026, 11, 20),
        )
        add_payment(
            catalog,
            "KV-OTHER",
            insurer=catalog["other"],
            start=date(2025, 1, 1),
            paid=date(2025, 3, 2),
        )

        ingos = client.get(COMMISSION_URL, {"insurer": catalog["insurer"].id})
        book = workbook(ingos)
        sheet = book.active
        headers = [cell.value for cell in sheet[3]]
        assert len(headers) == 12
        assert headers[0] == "Номер полиса"
        assert "Номер ДФА" not in headers
        assert sheet.max_column == 12
        assert str(next(iter(sheet.merged_cells.ranges))) == "A1:L1"
        assert sheet.auto_filter.ref.startswith("A3:L")
        assert sheet.freeze_panes == "A5"
        assert "commission_report_kv_" in ingos["Content-Disposition"]
        assert "ОТЧЕТ ПО КВ" in sheet.cell(row=1, column=1).value
        assert "ИНГОССТРАХ" in sheet.cell(row=1, column=1).value
        included = [
            sheet.cell(row=row, column=1).value
            for row in range(5, sheet.max_row + 1)
            if sheet.cell(row=row, column=1).value
        ]
        assert included == ["KV-OLD-START"]
        assert sheet.cell(row=5, column=6).number_format == "#,##0.00"
        assert sheet.cell(row=5, column=7).number_format == "#,##0.00"
        assert sheet.cell(row=5, column=9).number_format == "#,##0.00"

        other = client.get(COMMISSION_URL, {"insurer": catalog["other"].id})
        other_numbers = [
            workbook(other).active.cell(row=row, column=1).value
            for row in range(5, workbook(other).active.max_row + 1)
        ]
        assert "KV-OTHER" in other_numbers
        assert "KV-OLD-START" not in other_numbers
