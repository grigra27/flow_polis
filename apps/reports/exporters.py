from django.db.models import DecimalField, Subquery
from django.db.models.functions import Coalesce
from django.http import HttpResponse
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Border, Side, Alignment, NamedStyle
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import logging

from apps.policies.models import policy_premium_subquery


def _annotate_premium_db(policies_qs):
    """
    Annotate'ает queryset полисов полем premium_total_db.
    Заменяет старое БД-поле premium_total (см. миграцию 0017).
    Используется в exporters чтобы избежать N+1 при чтении premium_total.
    """
    return policies_qs.annotate(
        premium_total_db=Coalesce(
            Subquery(policy_premium_subquery(), output_field=DecimalField()),
            Decimal("0"),
        )
    )


logger = logging.getLogger(__name__)


class BaseExporter:
    """Базовый класс для всех экспортеров"""

    def __init__(self, queryset, fields):
        self.queryset = queryset
        self.fields = fields

    def export(self):
        """Генерирует Excel файл и возвращает HttpResponse"""
        wb = Workbook()

        # Создаем основной лист с данными
        ws = wb.active
        ws.title = "Данные"

        # Заголовки
        headers = self.get_headers()
        ws.append(headers)

        # Данные
        for obj in self.queryset:
            row = self.get_row_data(obj)
            ws.append(row)

        # Применяем все улучшения
        self.apply_formatting(ws)
        self.auto_adjust_columns(ws)
        self.add_autofilter(ws)
        self.freeze_panes(ws)

        # Добавляем дополнительные листы
        self.add_summary_sheet(wb)
        self.add_legend_sheet(wb)

        return self.create_response(wb)

    def get_headers(self):
        """Возвращает список заголовков"""
        raise NotImplementedError("Subclasses must implement get_headers()")

    def get_row_data(self, obj):
        """Возвращает данные строки для объекта"""
        raise NotImplementedError("Subclasses must implement get_row_data()")

    def apply_formatting(self, ws):
        """Применяет стилизацию к листу"""
        if ws.max_row < 1:
            return

        # Стиль для заголовков
        header_font = Font(bold=True, color="FFFFFF")
        header_fill = PatternFill(
            start_color="366092", end_color="366092", fill_type="solid"
        )
        header_border = Border(
            left=Side(style="thin"),
            right=Side(style="thin"),
            top=Side(style="thin"),
            bottom=Side(style="thin"),
        )
        header_alignment = Alignment(horizontal="center", vertical="center")

        # Применяем стиль к заголовкам
        for cell in ws[1]:
            cell.font = header_font
            cell.fill = header_fill
            cell.border = header_border
            cell.alignment = header_alignment

        # Стиль для данных
        data_border = Border(
            left=Side(style="thin", color="D3D3D3"),
            right=Side(style="thin", color="D3D3D3"),
            top=Side(style="thin", color="D3D3D3"),
            bottom=Side(style="thin", color="D3D3D3"),
        )

        # Чередующиеся строки (зебра-стиль)
        light_fill = PatternFill(
            start_color="F8F9FA", end_color="F8F9FA", fill_type="solid"
        )

        # Применяем стиль к данным
        for row_num in range(2, ws.max_row + 1):
            for col_num in range(1, ws.max_column + 1):
                cell = ws.cell(row=row_num, column=col_num)
                cell.border = data_border

                # Чередующиеся строки
                if row_num % 2 == 0:
                    cell.fill = light_fill

                # Форматирование по типу данных
                self.format_cell_by_type(cell)

    def format_cell_by_type(self, cell):
        """Форматирует ячейку в зависимости от типа данных"""
        value = cell.value

        if isinstance(value, date):
            # Форматирование дат
            cell.number_format = "DD.MM.YYYY"
            cell.alignment = Alignment(horizontal="center")
        elif isinstance(value, (int, float, Decimal)):
            # Форматирование чисел
            if str(value).replace(".", "").replace(",", "").isdigit() and "." in str(
                value
            ):
                # Денежные суммы
                cell.number_format = "#,##0.00"
            else:
                # Обычные числа
                cell.number_format = "#,##0"
            cell.alignment = Alignment(horizontal="right")
        elif isinstance(value, str):
            # Текстовые данные
            cell.alignment = Alignment(horizontal="left", wrap_text=True)

    def auto_adjust_columns(self, ws):
        """Автоматически настраивает ширину столбцов"""
        for column in ws.columns:
            max_length = 0
            column_letter = get_column_letter(column[0].column)

            for cell in column:
                try:
                    if cell.value:
                        # Учитываем длину текста
                        cell_length = len(str(cell.value))
                        if cell_length > max_length:
                            max_length = cell_length
                except:
                    pass

            # Устанавливаем ширину с ограничениями
            adjusted_width = min(max(max_length + 2, 10), 50)
            ws.column_dimensions[column_letter].width = adjusted_width

    def add_autofilter(self, ws):
        """Добавляет автофильтр к заголовкам"""
        if ws.max_row > 1 and ws.max_column > 0:
            ws.auto_filter.ref = f"A1:{get_column_letter(ws.max_column)}{ws.max_row}"

    def freeze_panes(self, ws):
        """Замораживает панели (заголовки и первые столбцы)"""
        if ws.max_row > 1:
            # Замораживаем первую строку (заголовки)
            ws.freeze_panes = "A2"

    def add_summary_sheet(self, wb):
        """Добавляет сводный лист с общей статистикой"""
        summary_ws = wb.create_sheet("Сводка")

        # Заголовок
        summary_ws["A1"] = "Сводная информация по экспорту"
        summary_ws["A1"].font = Font(bold=True, size=14)

        # Информация об экспорте
        row = 3
        summary_ws[f"A{row}"] = "Дата создания:"
        summary_ws[f"B{row}"] = timezone.now().strftime("%d.%m.%Y %H:%M:%S")

        row += 1
        summary_ws[f"A{row}"] = "Количество записей:"
        summary_ws[f"B{row}"] = self.get_records_count()

        row += 1
        summary_ws[f"A{row}"] = "Тип отчета:"
        summary_ws[f"B{row}"] = self.get_report_type()

        # Добавляем специфичную для отчета статистику
        self.add_custom_summary(summary_ws, row + 2)

        # Автоподбор ширины для сводки
        for column in summary_ws.columns:
            max_length = 0
            column_letter = get_column_letter(column[0].column)
            for cell in column:
                try:
                    if cell.value:
                        max_length = max(max_length, len(str(cell.value)))
                except:
                    pass
            summary_ws.column_dimensions[column_letter].width = max_length + 2

    def add_legend_sheet(self, wb):
        """Добавляет лист с легендой и расшифровками"""
        legend_ws = wb.create_sheet("Легенда")

        # Заголовок
        legend_ws["A1"] = "Легенда и расшифровки"
        legend_ws["A1"].font = Font(bold=True, size=14)

        row = 3

        # Общие расшифровки
        legend_ws[f"A{row}"] = "Общие обозначения:"
        legend_ws[f"A{row}"].font = Font(bold=True)
        row += 1

        legend_ws[f"A{row}"] = "• Да/Нет - логические значения"
        row += 1
        legend_ws[f"A{row}"] = "• Пустые ячейки - данные отсутствуют"
        row += 1
        legend_ws[f"A{row}"] = "• Даты в формате ДД.ММ.ГГГГ"
        row += 2

        # Добавляем специфичную для отчета легенду
        self.add_custom_legend(legend_ws, row)

        # Автоподбор ширины
        legend_ws.column_dimensions["A"].width = 50

    def get_report_type(self):
        """Возвращает тип отчета для сводки"""
        return "Общий отчет"

    def get_records_count(self):
        """
        Возвращает количество записей для QuerySet/списков/итераторов.
        list.count() требует аргумент, поэтому обрабатываем через try/except.
        """
        try:
            return self.queryset.count()
        except (AttributeError, TypeError):
            try:
                return len(self.queryset)
            except TypeError:
                return len(list(self.queryset))

    def add_custom_summary(self, ws, start_row):
        """Добавляет специфичную для отчета статистику (переопределяется в наследниках)"""
        pass

    def add_custom_legend(self, ws, start_row):
        """Добавляет специфичную для отчета легенду (переопределяется в наследниках)"""
        pass

    def create_response(self, wb):
        """Создает HttpResponse с Excel файлом"""
        response = HttpResponse(
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        timestamp = timezone.now().strftime("%Y%m%d_%H%M%S")
        filename = f"{self.get_filename()}_{timestamp}.xlsx"
        response["Content-Disposition"] = f"attachment; filename={filename}"
        wb.save(response)
        return response

    def get_filename(self):
        """Возвращает базовое имя файла"""
        return "report"

    def format_value(self, value):
        """Форматирует значение для Excel"""
        if isinstance(value, date):
            # Возвращаем объект date как есть, чтобы Excel распознал его как дату
            return value
        elif isinstance(value, Decimal):
            return float(value)
        elif isinstance(value, bool):
            return "Да" if value else "Нет"
        elif value is None:
            return ""
        return value


class CustomExporter(BaseExporter):
    """Экспортер для кастомного экспорта с динамическими полями"""

    # Маппинг "виртуальных" полей (которых нет в БД) на источник данных:
    # ключ = имя поля в FIELD_LABELS, значение = (атрибут на объекте, имя для annotate).
    # premium_total — @property; для экспорта читаем из аннотированного premium_total_db.
    POLICY_VIRTUAL_FIELDS = {
        "premium_total": "premium_total_db",
    }

    FIELD_LABELS = {
        "policies": {
            "policy_number": "Номер полиса",
            "dfa_number": "Номер ДФА",
            "client__client_name": "Лизингополучатель",
            "policyholder__client_name": "Страхователь",
            "insurer__insurer_name": "Страховщик",
            "insurance_type__name": "Вид страхования",
            "branch__branch_name": "Филиал",
            "start_date": "Дата начала страхования",
            "end_date": "Дата окончания страхования",
            "premium_total": "Общая премия",
            "franchise": "Франшиза",
            "policy_active": "Статус полиса",
            "termination_date": "Дата расторжения",
            "dfa_active": "Статус ДФА",
            "broker_participation": "Участие брокера",
        },
        "payments": {
            "policy__policy_number": "Номер полиса",
            "policy__dfa_number": "Номер ДФА",
            "policy__client__client_name": "Лизингополучатель",
            "policy__policyholder__client_name": "Страхователь",
            "policy__insurer__insurer_name": "Страховщик",
            "policy__insurance_type__name": "Вид страхования",
            "policy__branch__branch_name": "Филиал",
            "year_number": "Год (в связке год/платеж)",
            "installment_number": "Платеж (в связке год/платеж)",
            "due_date": "Дата платежа (по договору)",
            "amount": "Страховая премия",
            "insurance_sum": "Страховая сумма",
            "commission_rate__kv_percent": "КВ в %",
            "kv_rub": "КВ (в руб)",
            "paid_date": "Дата фактической оплаты",
            "insurer_date": "Дата согласования акта с СК",
        },
    }

    def __init__(self, queryset, fields, data_source):
        if data_source == "policies" and "premium_total" in fields:
            queryset = _annotate_premium_db(queryset)
        super().__init__(queryset, fields)
        self.data_source = data_source

    def get_headers(self):
        """Возвращает список заголовков на основе выбранных полей"""
        return [self.FIELD_LABELS[self.data_source].get(f, f) for f in self.fields]

    def get_row_data(self, obj):
        """Возвращает данные строки для объекта"""
        row = []
        for field in self.fields:
            value = self.get_field_value(obj, field)
            row.append(value)
        return row

    def get_field_value(self, obj, field):
        """Получает значение поля, поддерживая вложенные поля (через __)"""
        # Виртуальные поля (premium_total) читаем из annotate'нутого источника
        if self.data_source == "policies" and field in self.POLICY_VIRTUAL_FIELDS:
            value = getattr(obj, self.POLICY_VIRTUAL_FIELDS[field], None)
            if value is None:
                value = getattr(obj, field, None)
            return self.format_value(value)
        parts = field.split("__")
        value = obj
        for part in parts:
            if value is None:
                break
            value = getattr(value, part, None)
        return self.format_value(value)

    def get_filename(self):
        """Возвращает базовое имя файла на основе источника данных"""
        return f"custom_export_{self.data_source}"

    def get_report_type(self):
        """Возвращает тип отчета для сводки"""
        return f"Кастомный экспорт - {self.data_source}"

    def add_custom_summary(self, ws, start_row):
        """Добавляет специфичную статистику для кастомного экспорта"""
        row = start_row

        ws[f"A{row}"] = "Источник данных:"
        ws[f"B{row}"] = "Полисы" if self.data_source == "policies" else "Платежи"

        row += 1
        ws[f"A{row}"] = "Количество полей:"
        ws[f"B{row}"] = len(self.fields)

        row += 1
        ws[f"A{row}"] = "Выбранные поля:"
        row += 1

        for field in self.fields:
            ws[f"A{row}"] = f"• {self.FIELD_LABELS[self.data_source].get(field, field)}"
            row += 1

    def add_custom_legend(self, ws, start_row):
        """Добавляет специфичную легенду для кастомного экспорта"""
        row = start_row

        ws[f"A{row}"] = "Специфичные обозначения:"
        ws[f"A{row}"].font = Font(bold=True)
        row += 1

        if self.data_source == "policies":
            ws[f"A{row}"] = "• Статус полиса: Активен/Неактивен"
            row += 1
            ws[f"A{row}"] = "• Статус ДФА: Активен/Закрыт"
            row += 1
            ws[f"A{row}"] = "• Участие брокера: Да/Нет"
        else:
            ws[f"A{row}"] = "• Год - порядковый номер года в полисе"
            row += 1
            ws[f"A{row}"] = "• Платеж № - номер платежа в году"
            row += 1
            ws[f"A{row}"] = "• КВ - комиссионное вознаграждение"


class PolicyExporter(BaseExporter):
    """Экспортер для готового экспорта по полисам"""

    def __init__(self, queryset, fields=None):
        # premium_total теперь @property; для экспорта annotate'аем
        # premium_total_db, чтобы не делать +1 SQL на каждую строку.
        # hasattr-проверка нужна т.к. в части тестов передают list вместо QuerySet.
        if hasattr(queryset, "annotate"):
            queryset = _annotate_premium_db(queryset)
        super().__init__(queryset, fields)

    def get_filename(self):
        """Возвращает базовое имя файла"""
        return "policies"

    def get_headers(self):
        """Возвращает список заголовков"""
        return [
            "Номер полиса",
            "Номер ДФА",
            "Клиент",
            "Страховщик",
            "Вид страхования",
            "Филиал",
            "Дата начала",
            "Дата окончания",
            "Общая премия",
            "Франшиза",
            "Статус полиса",
            "Дата расторжения",
            "Статус ДФА",
            "Полис подгружен",
        ]

    def get_row_data(self, policy):
        """Возвращает данные строки для полиса"""
        return [
            policy.policy_number,
            policy.dfa_number,
            policy.client.client_name,
            policy.insurer.insurer_name,
            policy.insurance_type.name,
            policy.branch.branch_name,
            self.format_value(policy.start_date),
            self.format_value(policy.end_date),
            # Decimal("0") falsy, поэтому проверяем is None, а не truthy.
            self.format_value(
                policy.premium_total_db
                if getattr(policy, "premium_total_db", None) is not None
                else policy.premium_total
            ),
            self.format_value(policy.franchise),
            "Активен" if policy.policy_active else "Расторгнут",
            self.format_value(policy.termination_date),
            "Активен" if policy.dfa_active else "Закрыт",
            self.format_value(policy.policy_uploaded),
        ]


# PaymentExporter был удален - используйте ScheduledPaymentsExporter вместо него
# Создаем алиас для обратной совместимости с тестами
class PaymentExporter(BaseExporter):
    """Алиас для ScheduledPaymentsExporter для обратной совместимости с тестами"""

    def get_filename(self):
        """Возвращает базовое имя файла"""
        return "payments"

    def get_headers(self):
        """Возвращает список заголовков"""
        return [
            "Номер полиса",
            "Клиент",
            "Год",
            "Платеж №",
            "Дата платежа",
            "Сумма",
            "Страховая сумма",
            "КВ %",
            "КВ руб",
            "Дата оплаты",
            "Дата согласования акта с СК",
            "Статус",
        ]

    def get_row_data(self, payment):
        """Возвращает данные строки для платежа"""
        policy = payment.policy

        # Определяем статус платежа
        if payment.paid_date:
            status = "Оплачен"
        elif not policy.policy_active and policy.termination_date:
            status = "Отменен"
        else:
            status = "Ожидается"

        # Получаем КВ %
        kv_percent = 0
        if payment.commission_rate:
            kv_percent = float(payment.commission_rate.kv_percent)

        return [
            policy.policy_number,
            policy.client.client_name,
            payment.year_number,
            payment.installment_number,
            self.format_value(payment.due_date),
            self.format_value(payment.amount),
            self.format_value(payment.insurance_sum),
            kv_percent,
            self.format_value(payment.kv_rub),
            self.format_value(payment.paid_date),
            self.format_value(payment.insurer_date),
            status,
        ]


class ScheduledPaymentsExporter(BaseExporter):
    """Экспортер для очередных взносов с форматированием как в четверговом отчете"""

    def __init__(self, queryset, fields, date_from=None, date_to=None):
        """
        Инициализация экспортера

        Args:
            queryset: QuerySet платежей
            fields: Список полей (не используется, для совместимости)
            date_from: Дата начала периода
            date_to: Дата окончания периода
        """
        super().__init__(queryset, fields)
        self.date_from = date_from
        self.date_to = date_to

    def get_filename(self):
        """Возвращает базовое имя файла"""
        return "scheduled_payments"

    def get_headers(self):
        """Возвращает список заголовков"""
        return [
            "Номер полиса",
            "Номер ДФА",
            "Лизингополучатель",
            "Страховщик",
            "Страхователь",
            "Дата начала страхования",
            "Дата оконч. страхования",
            "Объект страхования",
            "Страховая сумма",
            "Очередной взнос",
            "Статус рассрочки",
            "Этот взнос",
            "Дата платежа по договору",
            "Участие брокера",
            "Филиал",
            "Контактное лицо",
            "Крайняя дата запроса счета",
            "Примечание",
        ]

    def export(self):
        """Генерирует Excel файл с форматированием"""
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

        wb = Workbook()
        ws = wb.active

        # Добавляем заголовок отчета с диапазоном дат
        if self.date_from and self.date_to:
            date_from_str = self.date_from.strftime("%d.%m.%Y")
            date_to_str = self.date_to.strftime("%d.%m.%Y")
            report_title = f"ОЧЕРЕДНЫЕ ВЗНОСЫ С {date_from_str} ПО {date_to_str}"
        else:
            from datetime import date

            current_date = date.today().strftime("%d.%m.%Y")
            report_title = f"ОЧЕРЕДНЫЕ ВЗНОСЫ НА {current_date}"

        ws.append([report_title])

        # Форматирование заголовка отчета
        title_cell = ws.cell(row=1, column=1)
        title_cell.font = Font(bold=True, size=14, color="000000")
        title_cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.row_dimensions[1].height = 30

        # Объединяем ячейки для заголовка отчета
        num_columns = len(self.get_headers())
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=num_columns)

        # Пустая строка после заголовка отчета
        ws.append([""])

        # Заголовки столбцов
        headers = self.get_headers()
        ws.append(headers)

        # Форматирование заголовков столбцов (теперь в строке 3)
        # Используем зеленый цвет вместо синего
        header_fill = PatternFill(
            start_color="2F855A", end_color="2F855A", fill_type="solid"
        )  # Темно-зеленый
        header_font = Font(bold=True, color="FFFFFF", size=11)
        for cell in ws[3]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(
                horizontal="center",
                vertical="center",
                wrap_text=True,  # Перенос текста в заголовках
            )

        # Увеличенная высота строки заголовков столбцов
        ws.row_dimensions[3].height = 30

        # Пустая строка после заголовков столбцов
        ws.append([""] * len(headers))

        # Группируем платежи по филиалам
        from collections import defaultdict

        payments_by_branch = defaultdict(list)
        for payment in self.queryset:
            branch_name = (
                payment.policy.branch.branch_name
                if payment.policy.branch
                else "Без филиала"
            )
            payments_by_branch[branch_name].append(payment)

        # Сортируем филиалы по алфавиту
        sorted_branches = sorted(payments_by_branch.keys())

        # Добавляем данные по филиалам
        for branch_name in sorted_branches:
            # Добавляем заголовок филиала
            ws.append([branch_name])
            branch_header_row = ws.max_row

            # Форматирование заголовка филиала (зеленая цветовая схема)
            branch_cell = ws.cell(row=branch_header_row, column=1)
            branch_cell.font = Font(bold=True, size=12, color="000000")
            branch_cell.fill = PatternFill(
                start_color="C6F6D5", end_color="C6F6D5", fill_type="solid"
            )  # Светло-зеленый фон
            branch_cell.alignment = Alignment(horizontal="left", vertical="center")

            # Добавляем границы для заголовка филиала
            thin_border = Border(
                left=Side(style="thin", color="000000"),
                right=Side(style="thin", color="000000"),
                top=Side(style="thin", color="000000"),
                bottom=Side(style="thin", color="000000"),
            )
            branch_cell.border = thin_border

            ws.row_dimensions[branch_header_row].height = 25

            # Объединяем ячейки для заголовка филиала
            ws.merge_cells(
                start_row=branch_header_row,
                start_column=1,
                end_row=branch_header_row,
                end_column=num_columns,
            )

            # Применяем границы ко всем объединенным ячейкам
            for col in range(1, num_columns + 1):
                cell = ws.cell(row=branch_header_row, column=col)
                cell.border = thin_border

            # Добавляем платежи филиала
            for payment in payments_by_branch[branch_name]:
                row = self.get_row_data(payment)
                ws.append(row)

            # Пустая строка после блока филиала
            ws.append([""] * len(headers))

        # Форматирование
        self.apply_formatting(ws)

        return self.create_response(wb)

    def get_installment_status(self, payment, payments_in_year):
        """Определяет статус рассрочки для платежа"""
        # Если номер платежа не равен 1, то это рассрочка
        if payment.installment_number != 1:
            return "рассрочка"

        # Если номер платежа равен 1, проверяем есть ли другие платежи в том же году
        if payments_in_year and payments_in_year > 1:
            return "рассрочка"
        else:
            return "годовой"

    def get_row_data(self, payment):
        """Возвращает данные строки для платежа"""
        policy = payment.policy

        # Формируем текст "X из Y" для столбца "Этот взнос"
        payments_in_year = getattr(payment, "payments_in_year", None)
        if payments_in_year:
            payment_position = f"{payment.installment_number} из {payments_in_year}"
        else:
            # Fallback на случай, если аннотация не сработала
            payment_position = str(payment.installment_number)

        # Определяем статус рассрочки
        installment_status = self.get_installment_status(payment, payments_in_year)

        # Получаем фамилию менеджера лизинговой компании
        leasing_manager_name = ""
        if policy.leasing_manager:
            # Используем поле name (Фамилия менеджера)
            leasing_manager_name = policy.leasing_manager.name

        # Рассчитываем крайнюю дату запроса счета (дата платежа минус 2 недели)
        from datetime import timedelta

        invoice_request_deadline = None
        if payment.due_date:
            invoice_request_deadline = payment.due_date - timedelta(weeks=2)

        return [
            policy.policy_number,
            policy.dfa_number,
            policy.client.client_name,
            policy.insurer.insurer_name,
            policy.policyholder.client_name if policy.policyholder else "",
            self.format_value(policy.start_date),
            self.format_value(policy.end_date),
            policy.property_description,
            self.format_value(payment.insurance_sum),  # Страховая сумма из платежа
            self.format_value(
                payment.amount
            ),  # Сумма конкретного платежа (очередной взнос)
            installment_status,  # Статус рассрочки
            payment_position,  # "1 из 2", "2 из 3" и т.д.
            self.format_value(payment.due_date),
            self.format_value(policy.broker_participation),  # Участие брокера
            policy.branch.branch_name if policy.branch else "",
            leasing_manager_name,  # Контактное лицо (менеджер лизинговой компании)
            self.format_value(invoice_request_deadline),  # Крайняя дата запроса счета
            "",  # Примечание (пустое)
        ]

    def apply_formatting(self, ws):
        """Применяет расширенное форматирование к листу"""
        from openpyxl.styles import Alignment

        # 1. Настройка ширины столбцов
        # Фиксированная ширина для столбцов с предсказуемым форматом
        column_widths = {
            "A": 15,  # Номер полиса
            "B": 15,  # Номер ДФА
            "C": None,  # Лизингополучатель - автоподгонка
            "D": None,  # Страховщик - автоподгонка
            "E": None,  # Страхователь - автоподгонка
            "F": 13,  # Дата начала страхования
            "G": 13,  # Дата окончания страхования
            "H": None,  # Объект страхования - автоподгонка с большим лимитом
            "I": 16,  # Страховая сумма
            "J": 16,  # Очередной взнос
            "K": 12,  # Статус рассрочки
            "L": 12,  # Этот взнос ("1 из 2")
            "M": 13,  # Дата платежа по договору
            "N": 12,  # Участие брокера
            "O": None,  # Филиал - автоподгонка
            "P": None,  # Контактное лицо - автоподгонка
            "Q": 18,  # Крайняя дата запроса счета
            "R": 15,  # Примечание
        }

        from openpyxl.utils import get_column_letter

        for col_idx, column_cells in enumerate(ws.columns, start=1):
            column_letter = get_column_letter(col_idx)

            # Если задана фиксированная ширина, используем её
            if (
                column_letter in column_widths
                and column_widths[column_letter] is not None
            ):
                ws.column_dimensions[column_letter].width = column_widths[column_letter]
            else:
                # Иначе автоподгонка
                max_length = 0
                for cell in column_cells:
                    # Пропускаем объединенные ячейки
                    if hasattr(cell, "value") and cell.value:
                        # Пропускаем заголовок отчета и заголовки филиалов
                        if isinstance(cell.value, str) and (
                            "ОЧЕРЕДНЫЕ ВЗНОСЫ" in cell.value
                            or (
                                col_idx == 1
                                and ws.cell(row=cell.row, column=2).value is None
                                and cell.row > 3
                            )
                        ):
                            continue
                        max_length = max(max_length, len(str(cell.value)))

                adjusted_width = max_length + 2

                if column_letter == "H":  # Объект страхования (теперь столбец H)
                    adjusted_width = min(max(adjusted_width, 12), 60)
                else:
                    adjusted_width = min(max(adjusted_width, 10), 50)

                ws.column_dimensions[column_letter].width = adjusted_width

        # 2. Перенос текста для столбца "Объект страхования" (H)
        for cell in ws["H"]:
            if (
                cell.row > 3
            ):  # Пропускаем заголовок отчета, пустую строку и заголовки столбцов
                cell.alignment = Alignment(wrap_text=True, vertical="top")

        # 3. Выравнивание и форматирование для разных типов данных
        from openpyxl.styles import PatternFill

        for row in ws.iter_rows(
            min_row=5
        ):  # Начинаем с 5 строки (первая строка данных)
            # Проверяем, является ли строка заголовком филиала
            first_cell_value = row[0].value
            is_branch_header = (
                first_cell_value
                and isinstance(first_cell_value, str)
                and ws.cell(row=row[0].row, column=2).value is None
                and row[0].row > 3
            )

            # Пропускаем форматирование заголовков филиалов (они уже отформатированы)
            if is_branch_header:
                continue

            # Проверяем значение в столбце "Участие брокера" (столбец N, индекс 14)
            broker_participation_cell = row[13] if len(row) > 13 else None
            is_no_broker_participation = (
                broker_participation_cell and broker_participation_cell.value == "Нет"
            )

            # Темно-серый фон для строк где участие брокера = "Нет"
            gray_fill = (
                PatternFill(start_color="D3D3D3", end_color="D3D3D3", fill_type="solid")
                if is_no_broker_participation
                else None
            )

            for idx, cell in enumerate(row, start=1):
                # Применяем серый фон если участие брокера = "Нет"
                if gray_fill:
                    cell.fill = gray_fill

                # Столбцы с финансовыми данными (I - Страховая сумма, J - Очередной взнос)
                if idx in [9, 10]:
                    cell.alignment = Alignment(horizontal="right", vertical="center")
                    # Применяем числовой формат с разделителями тысяч и двумя десятичными знаками
                    # Без символа валюты для совместимости с Excel на Mac
                    cell.number_format = "#,##0.00"
                # Столбцы с датами (F, G, M, Q) - по центру + форматирование дат
                elif idx in [6, 7, 13, 17]:
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                    # Применяем форматирование дат для Excel
                    from datetime import date

                    if isinstance(cell.value, date):
                        cell.number_format = "DD.MM.YYYY"
                # Столбцы "Статус рассрочки" (K), "Этот взнос" (L) и "Участие брокера" (N) - по центру
                elif idx in [11, 12, 14]:
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                # Остальные - слева
                else:
                    cell.alignment = Alignment(horizontal="left", vertical="center")

        # 4. Закрепление заголовков (заголовок отчета + пустая строка + заголовки столбцов + пустая строка)
        ws.freeze_panes = "A5"  # Закрепляем первые 4 строки

        # 5. Автофильтры на заголовки столбцов (строка 3) с данными
        # Устанавливаем автофильтр на весь диапазон данных, включая заголовки
        if ws.max_row > 3:  # Проверяем, что есть данные
            ws.auto_filter.ref = (
                f"A3:{ws.cell(row=ws.max_row, column=ws.max_column).coordinate}"
            )

        # 6. Высота строк данных (пропускаем заголовки)
        for row in range(5, ws.max_row + 1):
            ws.row_dimensions[row].height = 20


class ThursdayReportExporter(BaseExporter):
    """Экспортер для четвергового отчета - полисы с платежами, сгруппированные по городам"""

    def __init__(self, queryset, fields, payment_date=None):
        """
        Инициализация экспортера

        Args:
            queryset: QuerySet полисов (полисы без документов)
            fields: Список полей (не используется, для совместимости)
            payment_date: Дата для фильтрации платежей (неоплаченные платежи)
        """
        super().__init__(queryset, fields)
        self.payment_date = payment_date

    def get_filename(self):
        """Возвращает базовое имя файла"""
        return "thursday_report"

    def get_headers(self):
        """Возвращает список заголовков"""
        return [
            "Номер полиса",
            "Номер ДФА",
            "Лизингополучатель",
            "Страховщик",
            "Страхователь",
            "Дата начала страхования",
            "Дата оконч. страхования",
            "Объект страхования",
            "Очередной взнос",
            "Дата платежа по договору",
            "Дата факт. оплаты",
            "Причина",
            "Участие брокера",
            "Примечание",
        ]

    def export(self):
        """Генерирует Excel файл с группировкой по городам (филиалам)"""
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.cell.text import InlineFont
        from openpyxl.cell.rich_text import TextBlock, CellRichText
        from datetime import date
        from collections import defaultdict

        wb = Workbook()
        ws = wb.active

        # Заголовок: текущая дата + (опционально) дата среза, если оператор
        # выбрал в форме отличную от сегодняшней. Берём localdate() в часовом
        # поясе проекта, чтобы около полуночи совпадать с датой среза из view.
        today = timezone.localdate()
        report_title = (
            f"ПЕРЕЧЕНЬ ДФА, ПО КОТОРЫМ НЕ ХВАТАЕТ ДОКУМЕНТОВ ПО СТРАХОВАНИЮ "
            f"НА {today.strftime('%d.%m.%Y')}"
        )
        if self.payment_date and self.payment_date != today:
            report_title += f" (дата среза - {self.payment_date.strftime('%d.%m.%Y')})"
        ws.append([report_title])

        # Форматирование заголовка отчета
        title_cell = ws.cell(row=1, column=1)
        title_cell.font = Font(bold=True, size=14, color="000000")
        title_cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.row_dimensions[1].height = 30

        # Объединяем ячейки для заголовка отчета
        num_columns = len(self.get_headers())
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=num_columns)

        # Пустая строка после заголовка отчета
        ws.append([""])

        # Заголовки столбцов
        headers = self.get_headers()
        ws.append(headers)

        # Форматирование заголовков столбцов (теперь в строке 3)
        header_fill = PatternFill(
            start_color="366092", end_color="366092", fill_type="solid"
        )
        header_font = Font(bold=True, color="FFFFFF", size=11)
        for cell in ws[3]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(
                horizontal="center",
                vertical="center",
                wrap_text=True,  # Перенос текста в заголовках
            )

        # Увеличенная высота строки заголовков столбцов
        ws.row_dimensions[3].height = 30

        # Пустая строка после заголовков столбцов
        ws.append([""] * len(headers))

        # Собираем все записи (полисы без документов + платежи без оплаты)
        from apps.policies.models import PaymentSchedule

        # Платежи без даты оплаты: активный полис, действующий ДФА, без ОСАГО —
        # те же правила, что у раздела «не подгружены документы» во view.
        unpaid_payments_query = PaymentSchedule.objects.without_osago().filter(
            paid_date__isnull=True,
            policy__policy_active=True,
            policy__dfa_active=True,
        )

        # Применяем фильтр по дате, если указана
        if self.payment_date:
            unpaid_payments_query = unpaid_payments_query.filter(
                due_date__lte=self.payment_date,
                policy__start_date__lte=self.payment_date,
            )

        unpaid_payments = unpaid_payments_query.select_related(
            "policy",
            "policy__client",
            "policy__insurer",
            "policy__policyholder",
            "policy__branch",
        ).order_by("due_date", "policy__policy_number")

        # Группируем по городам и полисам.
        # На каждый неоплаченный платёж формируется отдельная строка;
        # признак not_uploaded хранится на уровне полиса и клеится только
        # к первой строке (чтобы пометка не дублировалась).
        records_by_branch = defaultdict(
            lambda: defaultdict(
                lambda: {
                    "policy": None,
                    "has_not_uploaded": False,
                    "unpaid_payments": [],
                }
            )
        )

        for policy in self.queryset:
            branch_name = policy.branch.branch_name if policy.branch else "Без филиала"
            policy_key = policy.id
            records_by_branch[branch_name][policy_key]["has_not_uploaded"] = True
            if records_by_branch[branch_name][policy_key]["policy"] is None:
                records_by_branch[branch_name][policy_key]["policy"] = policy

        for payment in unpaid_payments:
            branch_name = (
                payment.policy.branch.branch_name
                if payment.policy.branch
                else "Без филиала"
            )
            policy_key = payment.policy.id
            records_by_branch[branch_name][policy_key]["unpaid_payments"].append(
                payment
            )
            if records_by_branch[branch_name][policy_key]["policy"] is None:
                records_by_branch[branch_name][policy_key]["policy"] = payment.policy

        # Сортируем города по алфавиту
        sorted_branches = sorted(records_by_branch.keys())

        for branch_name in sorted_branches:
            self._add_section_header(ws, branch_name, len(headers))

            policies_in_branch = sorted(
                records_by_branch[branch_name].items(),
                key=lambda x: x[1]["policy"].policy_number,
            )

            for policy_id, record_info in policies_in_branch:
                policy = record_info["policy"]
                has_not_uploaded = record_info["has_not_uploaded"]
                unpaid_payments_for_policy = sorted(
                    record_info["unpaid_payments"],
                    key=lambda p: (p.year_number, p.installment_number),
                )

                if not unpaid_payments_for_policy:
                    # Только not_uploaded — одна строка с fallback-платежом
                    self._write_policy_row(
                        ws, policy, payment=None, reasons={"not_uploaded"}
                    )
                else:
                    for idx, payment in enumerate(unpaid_payments_for_policy):
                        reasons = {"not_paid"}
                        if idx == 0 and has_not_uploaded:
                            reasons.add("not_uploaded")
                        self._write_policy_row(
                            ws, policy, payment=payment, reasons=reasons
                        )

            # Пустая строка после блока города
            ws.append([])

        # Форматирование
        self.apply_formatting(ws)

        return self.create_response(wb)

    def _add_section_header(self, ws, title, num_columns):
        """Добавляет заголовок города с форматированием"""
        from openpyxl.styles import Font, PatternFill, Alignment

        # Добавляем строку с заголовком города
        ws.append([title] + [""] * (num_columns - 1))
        current_row = ws.max_row

        # Объединяем ячейки для заголовка
        ws.merge_cells(
            start_row=current_row,
            start_column=1,
            end_row=current_row,
            end_column=num_columns,
        )

        # Форматирование заголовка города (оранжевый фон как раньше для разделов)
        section_cell = ws.cell(row=current_row, column=1)
        section_cell.fill = PatternFill(
            start_color="FFC000", end_color="FFC000", fill_type="solid"
        )
        section_cell.font = Font(bold=True, size=13, color="000000")
        section_cell.alignment = Alignment(
            horizontal="left", vertical="center"
        )  # Изменено на left

        # Увеличенная высота строки заголовка города
        ws.row_dimensions[current_row].height = 25

    def get_row_data(self, policy, payment=None):
        """Возвращает данные строки для полиса.

        Если payment передан — используется он. Иначе подбирается
        первый неоплаченный платёж с учётом фильтра по дате, а при его
        отсутствии — самый ранний платёж полиса (fallback для случая,
        когда у полиса есть только пометка not_uploaded).
        """
        from apps.policies.models import PaymentSchedule

        if payment is not None:
            payment_to_show = payment
        else:
            unpaid_filter = {"policy": policy, "paid_date__isnull": True}
            if self.payment_date:
                unpaid_filter["due_date__lte"] = self.payment_date

            payment_to_show = (
                PaymentSchedule.objects.filter(**unpaid_filter)
                .order_by("year_number", "installment_number")
                .first()
            )

            if not payment_to_show:
                payment_to_show = (
                    PaymentSchedule.objects.filter(policy=policy)
                    .order_by("year_number", "installment_number")
                    .first()
                )

        # Колонка "Причина" перезаписывается в _write_policy_row на основе
        # переданного reasons-набора, поэтому здесь оставляем заглушку.
        reason = self.get_reason(policy, payment=None)

        return [
            policy.policy_number,
            policy.dfa_number,
            policy.client.client_name,
            policy.insurer.insurer_name,
            policy.policyholder.client_name if policy.policyholder else "",
            self.format_value(policy.start_date),
            self.format_value(policy.end_date),
            policy.property_description,
            self.format_value(payment_to_show.amount) if payment_to_show else "",
            self.format_value(payment_to_show.due_date) if payment_to_show else "",
            self.format_value(payment_to_show.paid_date) if payment_to_show else "",
            reason,
            self.format_value(policy.broker_participation),
            payment_to_show.payment_info if payment_to_show else "",
        ]

    def get_payment_row_data(self, payment):
        """Возвращает данные строки для платежа (раздел 2)"""
        policy = payment.policy

        # Для раздела 2 причина всегда "нет данных об оплате"
        reason = "нет данных об оплате"

        return [
            policy.policy_number,
            policy.dfa_number,
            policy.client.client_name,
            policy.insurer.insurer_name,
            policy.policyholder.client_name if policy.policyholder else "",
            self.format_value(policy.start_date),
            self.format_value(policy.end_date),
            policy.property_description,
            self.format_value(payment.amount),
            self.format_value(payment.due_date),
            self.format_value(payment.paid_date),
            reason,
            self.format_value(policy.broker_participation),
        ]

    def get_reason(self, policy, payment=None):
        """
        Определяет причину попадания записи в отчет

        Используется только для раздела 1 (полисы без документов).
        Для раздела 2 причина устанавливается напрямую в get_payment_row_data().
        """
        # Проверяем полис
        if not policy.policy_uploaded:
            return "не подгружены документы"

        # Для будущих разделов можно добавить другие проверки:
        # if payment:
        #     if not payment.is_paid:
        #         if payment.is_overdue:
        #             return 'просрочен платеж'
        #         else:
        #             return 'не оплачен платеж'
        #     if payment.is_paid and not payment.is_approved:
        #         return 'ожидается согласование СК'

        return "другая причина"

    def _format_reasons(self, reasons):
        """
        Форматирует причины для отображения в ячейке

        Args:
            reasons: set с причинами ('not_uploaded', 'not_paid')

        Returns:
            Строка с причинами, разделенными переносом строки
        """
        reason_texts = []

        if "not_uploaded" in reasons:
            reason_texts.append("• не подгружены документы")

        if "not_paid" in reasons:
            reason_texts.append("• нет данных об оплате")

        # Используем \n для универсальной совместимости с Excel на всех платформах
        return "\n".join(reason_texts)

    def _write_policy_row(self, ws, policy, payment, reasons):
        """Пишет одну строку отчёта и применяет форматирование колонки "Причина".

        reasons — set из {"not_uploaded", "not_paid"}, определяющий заливку
        и высоту строки.
        """
        from openpyxl.styles import Alignment, PatternFill

        row = self.get_row_data(policy, payment=payment)
        row[11] = self._format_reasons(reasons)

        current_row = ws.max_row + 1
        ws.append(row)

        reason_cell = ws.cell(row=current_row, column=12)
        reason_cell.alignment = Alignment(wrap_text=True, vertical="top")

        if len(reasons) > 1:
            ws.row_dimensions[current_row].height = 35
            reason_cell.fill = PatternFill(
                start_color="FFF3CD", end_color="FFF3CD", fill_type="solid"
            )
        elif "not_uploaded" in reasons:
            reason_cell.fill = PatternFill(
                start_color="FFE5E5", end_color="FFE5E5", fill_type="solid"
            )
        elif "not_paid" in reasons:
            reason_cell.fill = PatternFill(
                start_color="FFE8CC", end_color="FFE8CC", fill_type="solid"
            )

    def apply_formatting(self, ws):
        """Применяет расширенное форматирование к листу"""
        from openpyxl.styles import Alignment

        # 1. Настройка ширины столбцов
        # Фиксированная ширина для столбцов с предсказуемым форматом
        column_widths = {
            "A": 15,  # Номер полиса
            "B": 15,  # Номер ДФА
            "C": None,  # Лизингополучатель - автоподгонка
            "D": 20,  # Страховщик - фиксированная ширина
            "E": None,  # Страхователь - автоподгонка
            "F": 13,  # Дата начала страхования
            "G": 13,  # Дата окончания страхования
            "H": None,  # Объект страхования - автоподгонка с большим лимитом
            "I": 16,  # Очередной взнос
            "J": 13,  # Дата платежа по договору
            "K": 13,  # Дата фактической оплаты
            "L": 30,  # Причина - увеличена ширина
            "M": 14,  # Участие брокера
            "N": None,  # Примечание - автоподгонка с большим лимитом
        }

        from openpyxl.utils import get_column_letter

        for col_idx, column_cells in enumerate(ws.columns, start=1):
            column_letter = get_column_letter(col_idx)

            # Если задана фиксированная ширина, используем её
            if (
                column_letter in column_widths
                and column_widths[column_letter] is not None
            ):
                ws.column_dimensions[column_letter].width = column_widths[column_letter]
            else:
                # Иначе автоподгонка
                max_length = 0
                for cell in column_cells:
                    # Пропускаем объединенные ячейки
                    if hasattr(cell, "value") and cell.value:
                        # Пропускаем заголовок отчета и заголовки городов
                        if isinstance(cell.value, str) and (
                            "ПЕРЕЧЕНЬ ДФА" in cell.value
                        ):
                            continue
                        max_length = max(max_length, len(str(cell.value)))

                adjusted_width = max_length + 2

                if column_letter in ("H", "N"):  # Объект страхования / Примечание
                    adjusted_width = min(max(adjusted_width, 12), 60)
                else:
                    adjusted_width = min(max(adjusted_width, 10), 50)

                ws.column_dimensions[column_letter].width = adjusted_width

        # 2. Перенос текста для столбца "Объект страхования" (H)
        for cell in ws["H"]:
            if (
                cell.row > 3
            ):  # Пропускаем заголовок отчета, пустую строку и заголовки столбцов
                cell.alignment = Alignment(wrap_text=True, vertical="top")

        # 3. Выравнивание, числовые форматы и мягкая подсветка строк с "Участие брокера = Нет"
        from openpyxl.styles import PatternFill

        no_broker_fill = PatternFill(
            start_color="FFF8E1", end_color="FFF8E1", fill_type="solid"
        )

        for row in ws.iter_rows(
            min_row=5
        ):  # Пропускаем заголовок отчета, пустую строку, заголовки столбцов и служебную пустую строку
            is_city_header = (
                row[0].value
                and isinstance(row[0].value, str)
                and len(row) > 1
                and row[1].value is None
            )
            if is_city_header:
                continue

            # Столбец M (13) - "Участие брокера"
            broker_cell = row[12] if len(row) > 12 else None
            is_no_broker_participation = broker_cell and broker_cell.value == "Нет"

            for idx, cell in enumerate(row, start=1):
                # Не перезаписываем уже установленную цветовую индикацию в "Причина"
                if is_no_broker_participation and cell.fill.fill_type is None:
                    cell.fill = no_broker_fill

                # Столбцы с датами (F, G, J, K) - по центру + форматирование дат
                if idx in [6, 7, 10, 11]:
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                    from datetime import date

                    if isinstance(cell.value, date):
                        cell.number_format = "DD.MM.YYYY"
                # Столбец с суммой (I) - справа + денежный формат
                elif idx == 9:
                    cell.alignment = Alignment(horizontal="right", vertical="center")
                    cell.number_format = "#,##0.00"
                # Столбец "Причина" (L) - перенос строк
                elif idx == 12:
                    cell.alignment = Alignment(
                        horizontal="left", vertical="top", wrap_text=True
                    )
                # Столбец "Участие брокера" (M) - по центру
                elif idx == 13:
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                # Столбец "Примечание" (N) - перенос текста
                elif idx == 14:
                    cell.alignment = Alignment(
                        horizontal="left", vertical="top", wrap_text=True
                    )
                # Остальные - слева
                else:
                    cell.alignment = Alignment(horizontal="left", vertical="center")

        # 4. Закрепление заголовков (заголовок отчета + пустая строка + заголовки столбцов + пустая строка)
        ws.freeze_panes = "A5"  # Закрепляем первые 4 строки

        # 5. Автофильтры на заголовки столбцов (строка 3) с данными
        # Устанавливаем автофильтр на весь диапазон данных, включая заголовки
        if ws.max_row > 3:  # Проверяем, что есть данные
            ws.auto_filter.ref = (
                f"A3:{ws.cell(row=ws.max_row, column=ws.max_column).coordinate}"
            )

        # 6. Высота строк данных и форматирование столбца "Причина"
        for row in range(5, ws.max_row + 1):
            # Пропускаем заголовки городов (они уже имеют высоту 25)
            cell_value = ws.cell(row=row, column=1).value
            second_cell_value = ws.cell(row=row, column=2).value
            is_city_header = (
                cell_value and isinstance(cell_value, str) and second_cell_value is None
            )
            if is_city_header:
                continue

            # Если высота строки уже установлена (для строк с двумя причинами), пропускаем
            if ws.row_dimensions[row].height and ws.row_dimensions[row].height > 20:
                continue

            # Устанавливаем стандартную высоту для обычных строк
            ws.row_dimensions[row].height = 20


class PolicyExpirationExporter(BaseExporter):
    """Экспортер для полисов с окончанием страхования в заданном периоде"""

    def __init__(self, queryset, fields, date_from=None, date_to=None):
        """
        Инициализация экспортера

        Args:
            queryset: QuerySet полисов
            fields: Список полей (не используется, для совместимости)
            date_from: Дата начала периода
            date_to: Дата окончания периода
        """
        super().__init__(queryset, fields)
        self.date_from = date_from
        self.date_to = date_to

    def get_filename(self):
        """Возвращает базовое имя файла"""
        return "policy_expiration"

    def get_headers(self):
        """Возвращает список заголовков"""
        return [
            # Основные данные (заполняются автоматически)
            "Номер полиса",
            "Номер ДФА",
            "Лизингополучатель",
            "Страховщик",
            "Страхователь",
            "Дата окончания страхования",
            "Объект страхования",
            # Дополнительные столбцы для ручного заполнения
            "Страхователь на новый период",
            "Выгодоприобретатель",
            "№ и дата кредитного договора / кредитной линии, банк-кредитор",
            "№ и дата договора залога",
            "Идентификатор (обычно VIN)",
            "ГРН для транспортных средств и спецтехники",
            "Срок окончания ДФА (досрочного выкупа)",
            "Необходимый срок страхования",
            "Место нахождения имущества*",
            "Контактные данные для осмотра*",
            "Страховщик на новый срок",
            "Страховая сумма на новый срок",
            "Страховая премия на новый срок",
            "Условия страхования на новый срок",
            "Необходимость ПСО",
            "Дата отправки письма ЛП с предложением",
            "Ответ ЛП (дата и решение)",
            "Дата заключения договора на новый срок",
            "Инфо 4",
            "Примечания",
        ]

    def build_workbook(self):
        """Строит и возвращает openpyxl Workbook без обёртки в HttpResponse.

        Выделено из export(), чтобы ту же таблицу можно было приложить файлом
        к письму пролонгации (см. apps.billing.prolongation_services)."""
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

        wb = Workbook()
        ws = wb.active

        # Добавляем заголовок отчета с диапазоном дат
        if self.date_from and self.date_to:
            date_from_str = self.date_from.strftime("%d.%m.%Y")
            date_to_str = self.date_to.strftime("%d.%m.%Y")
            report_title = f"ДОГОВОРА СТРАХОВАНИЯ С ОКОНЧАНИЕМ СРОКА СТРАХОВАНИЯ С {date_from_str} ПО {date_to_str}"
        else:
            from datetime import date

            current_date = date.today().strftime("%d.%m.%Y")
            report_title = (
                f"ДОГОВОРА СТРАХОВАНИЯ С ОКОНЧАНИЕМ СРОКА СТРАХОВАНИЯ НА {current_date}"
            )

        ws.append([report_title])

        # Форматирование заголовка отчета
        title_cell = ws.cell(row=1, column=1)
        title_cell.font = Font(bold=True, size=14, color="000000")
        title_cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.row_dimensions[1].height = 30

        # Объединяем ячейки для заголовка отчета
        num_columns = len(self.get_headers())
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=num_columns)

        # Пустая строка после заголовка отчета
        ws.append([""])

        # Заголовки столбцов
        headers = self.get_headers()
        ws.append(headers)

        # Форматирование заголовков столбцов (теперь в строке 3)
        # Используем синий цвет как в четверговом отчете
        header_fill = PatternFill(
            start_color="366092", end_color="366092", fill_type="solid"
        )
        header_font = Font(bold=True, color="FFFFFF", size=9)  # Уменьшили с 11 до 9
        for cell in ws[3]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(
                horizontal="center",
                vertical="center",
                wrap_text=True,  # Перенос текста в заголовках
            )

        # Увеличиваем высоту строки заголовков для длинных названий столбцов
        ws.row_dimensions[3].height = 60  # Увеличили с 45 до 60 для лучшего переноса

        # Добавляем строку 4 с информацией о заполняющих
        responsibility_row = [
            "заполняет страховой брокер",  # A
            "",  # B (будет объединена с A)
            "",  # C (будет объединена с A)
            "",  # D (будет объединена с A)
            "",  # E (будет объединена с A)
            "",  # F (будет объединена с A)
            "",  # G (будет объединена с A)
            "зап. УБТиСЛО",  # H
            "заполняет финансовая дирекция",  # I
            "",  # J (будет объединена с I)
            "",  # K (будет объединена с I)
            "по данным брокера",  # L (Идентификатор VIN из карточки полиса)
            "заполняет УБТиСЛО",  # M
            "",  # N (будет объединена с M)
            "",  # O (будет объединена с M)
            "",  # P (будет объединена с M)
            "",  # Q (будет объединена с M)
            "заполняет страховой брокер",  # R
            "",  # S (будет объединена с R)
            "",  # T (будет объединена с R)
            "",  # U (будет объединена с R)
            "",  # V (будет объединена с R)
            "заполняет УБТиСЛО",  # W
            "",  # X (будет объединена с W)
            "заполн. стр. брокер",  # Y
            "заполняет страховой брокер",  # Z
            "заполняет УБТиСЛО",  # AA
        ]
        ws.append(responsibility_row)

        # Форматирование строки ответственности (строка 4)
        # Цвета для разных заполняющих (спокойные, но контрастные к синему #366092)
        broker_fill = PatternFill(
            start_color="D4F1D4", end_color="D4F1D4", fill_type="solid"
        )  # Мягкий зеленый
        ubt_fill = PatternFill(
            start_color="F0E6FF", end_color="F0E6FF", fill_type="solid"
        )  # Мягкий лавандовый
        finance_fill = PatternFill(
            start_color="FFF2E6", end_color="FFF2E6", fill_type="solid"
        )  # Мягкий кремовый

        responsibility_font = Font(bold=True, size=9, color="000000")

        # Объединяем ячейки и применяем форматирование
        # A-G: страховой брокер (зеленый)
        ws.merge_cells(start_row=4, start_column=1, end_row=4, end_column=7)
        for col in range(1, 8):
            cell = ws.cell(row=4, column=col)
            cell.fill = broker_fill
            cell.font = responsibility_font
            cell.alignment = Alignment(horizontal="center", vertical="center")

        # H: УБТиСЛО (розовый)
        cell_h = ws.cell(row=4, column=8)
        cell_h.fill = ubt_fill
        cell_h.font = responsibility_font
        cell_h.alignment = Alignment(horizontal="center", vertical="center")

        # I-K: финансовая дирекция (персиковый)
        ws.merge_cells(start_row=4, start_column=9, end_row=4, end_column=11)
        for col in range(9, 12):
            cell = ws.cell(row=4, column=col)
            cell.fill = finance_fill
            cell.font = responsibility_font
            cell.alignment = Alignment(horizontal="center", vertical="center")

        # L: страховой брокер (зеленый) — Идентификатор VIN заполняется автоматически
        cell_l = ws.cell(row=4, column=12)
        cell_l.fill = broker_fill
        cell_l.font = responsibility_font
        cell_l.alignment = Alignment(horizontal="center", vertical="center")

        # M-Q: УБТиСЛО (розовый)
        ws.merge_cells(start_row=4, start_column=13, end_row=4, end_column=17)
        for col in range(13, 18):
            cell = ws.cell(row=4, column=col)
            cell.fill = ubt_fill
            cell.font = responsibility_font
            cell.alignment = Alignment(horizontal="center", vertical="center")

        # R-V: страховой брокер (зеленый)
        ws.merge_cells(start_row=4, start_column=18, end_row=4, end_column=22)
        for col in range(18, 23):
            cell = ws.cell(row=4, column=col)
            cell.fill = broker_fill
            cell.font = responsibility_font
            cell.alignment = Alignment(horizontal="center", vertical="center")

        # W-X: УБТиСЛО (розовый)
        ws.merge_cells(start_row=4, start_column=23, end_row=4, end_column=24)
        for col in range(23, 25):
            cell = ws.cell(row=4, column=col)
            cell.fill = ubt_fill
            cell.font = responsibility_font
            cell.alignment = Alignment(horizontal="center", vertical="center")

        # Y: страховой брокер (зеленый)
        cell_y = ws.cell(row=4, column=25)
        cell_y.fill = broker_fill
        cell_y.font = responsibility_font
        cell_y.alignment = Alignment(horizontal="center", vertical="center")

        # Z: страховой брокер (зеленый)
        cell_z = ws.cell(row=4, column=26)
        cell_z.fill = broker_fill
        cell_z.font = responsibility_font
        cell_z.alignment = Alignment(horizontal="center", vertical="center")

        # AA: УБТиСЛО (розовый)
        cell_aa = ws.cell(row=4, column=27)
        cell_aa.fill = ubt_fill
        cell_aa.font = responsibility_font
        cell_aa.alignment = Alignment(horizontal="center", vertical="center")

        # Высота строки ответственности
        ws.row_dimensions[4].height = 25

        # Пустая строка после строки ответственности
        ws.append([""] * len(headers))

        # Группируем полисы по филиалам
        from collections import defaultdict

        policies_by_branch = defaultdict(list)
        for policy in self.queryset:
            branch_name = policy.branch.branch_name if policy.branch else "Без филиала"
            policies_by_branch[branch_name].append(policy)

        # Сортируем филиалы по алфавиту
        sorted_branches = sorted(policies_by_branch.keys())

        # Добавляем данные по филиалам
        for branch_name in sorted_branches:
            # Добавляем заголовок филиала
            ws.append([branch_name])
            branch_header_row = ws.max_row

            # Форматирование заголовка филиала
            branch_cell = ws.cell(row=branch_header_row, column=1)
            branch_cell.font = Font(bold=True, size=12, color="000000")
            branch_cell.fill = PatternFill(
                start_color="E3F2FD", end_color="E3F2FD", fill_type="solid"
            )  # Светло-голубой фон
            branch_cell.alignment = Alignment(horizontal="left", vertical="center")

            # Добавляем границы для заголовка филиала
            thin_border = Border(
                left=Side(style="thin", color="000000"),
                right=Side(style="thin", color="000000"),
                top=Side(style="thin", color="000000"),
                bottom=Side(style="thin", color="000000"),
            )
            branch_cell.border = thin_border

            ws.row_dimensions[branch_header_row].height = 25

            # Объединяем ячейки для заголовка филиала
            ws.merge_cells(
                start_row=branch_header_row,
                start_column=1,
                end_row=branch_header_row,
                end_column=num_columns,
            )

            # Применяем границы ко всем объединенным ячейкам
            for col in range(1, num_columns + 1):
                cell = ws.cell(row=branch_header_row, column=col)
                cell.border = thin_border

            # Добавляем полисы филиала
            for policy in policies_by_branch[branch_name]:
                row = self.get_row_data(policy)
                ws.append(row)

            # Пустая строка после блока филиала
            ws.append([""] * len(headers))

        # Форматирование
        self.apply_formatting(ws)

        return wb

    def export(self):
        """Генерирует Excel-файл и оборачивает его в HttpResponse для скачивания."""
        return self.create_response(self.build_workbook())

    def get_row_data(self, policy):
        """Возвращает данные строки для полиса"""
        notes_text = "" if policy.broker_participation else "без брокера"

        return [
            # Основные данные (заполняются автоматически)
            policy.policy_number,
            policy.dfa_number,
            policy.client.client_name,
            policy.insurer.insurer_name,
            policy.policyholder.client_name if policy.policyholder else "",
            self.format_value(policy.end_date),
            policy.property_description,
            # Дополнительные столбцы для ручного заполнения
            "",  # Страхователь на новый страховой период
            "",  # Выгодоприобретатель
            "",  # № и дата кредитного договора/кредитной линии, банк-кредитор
            "",  # № и дата договора залога
            policy.vin_number or "",  # Идентификатор (обычно VIN) - из карточки полиса
            "",  # ГРН для транспортных средств и спецтехники
            "",  # Срок окончания ДФА (досрочного выкупа)
            "",  # Необходимый срок страхования
            "",  # Место нахождения имущества*
            "",  # Контактные данные для организации осмотра*
            "",  # Страховщик на новый срок
            "",  # страховая сумма на новый срок
            "",  # страховая премия на новый срок
            "",  # условия страхования на новый срок
            "",  # Необходимость ПСО
            "",  # Дата отправки письма ЛП-лю с предложением
            "",  # Ответ ЛП-ля (дата и решение)
            "",  # Дата заключения договора страхования на новый срок
            policy.info4 or "",  # Инфо 4 (из карточки полиса)
            notes_text,  # Примечания (заполняется автоматически)
        ]

    def apply_formatting(self, ws):
        """Применяет расширенное форматирование к листу"""
        from openpyxl.styles import Alignment, Font, PatternFill

        # 1. Настройка ширины столбцов (оптимизировано для Times New Roman 9pt)
        column_widths = {
            # Основные столбцы
            "A": 12,  # Номер полиса
            "B": 12,  # Номер ДФА
            "C": None,  # Лизингополучатель - автоподгонка
            "D": None,  # Страховщик - автоподгонка
            "E": None,  # Страхователь - автоподгонка
            "F": 11,  # Дата окончания страхования
            "G": None,  # Объект страхования - автоподгонка
            # Дополнительные столбцы для ручного заполнения
            "H": 20,  # Страхователь на новый страховой период
            "I": 18,  # Выгодоприобретатель
            "J": 25,  # № и дата кредитного договора/кредитной линии, банк-кредитор
            "K": 20,  # № и дата договора залога
            "L": 18,  # Идентификатор (обычно VIN) - автозаполнение из карточки полиса
            "M": 15,  # ГРН для транспортных средств и спецтехники
            "N": 15,  # Срок окончания ДФА (досрочного выкупа)
            "O": 15,  # Необходимый срок страхования
            "P": 20,  # Место нахождения имущества*
            "Q": 25,  # Контактные данные для организации осмотра*
            "R": 15,  # Страховщик на новый срок
            "S": 15,  # страховая сумма на новый срок
            "T": 15,  # страховая премия на новый срок
            "U": 20,  # условия страхования на новый срок
            "V": 12,  # Необходимость ПСО
            "W": 18,  # Дата отправки письма ЛП-лю с предложением
            "X": 20,  # Ответ ЛП-ля (дата и решение)
            "Y": 18,  # Дата заключения договора страхования на новый срок
            "Z": 20,  # Инфо 4
            "AA": 15,  # Примечания
        }

        from openpyxl.utils import get_column_letter

        for col_idx, column_cells in enumerate(ws.columns, start=1):
            column_letter = get_column_letter(col_idx)

            # Если задана фиксированная ширина, используем её
            if (
                column_letter in column_widths
                and column_widths[column_letter] is not None
            ):
                ws.column_dimensions[column_letter].width = column_widths[column_letter]
            else:
                # Иначе автоподгонка
                max_length = 0
                for cell in column_cells:
                    # Пропускаем объединенные ячейки
                    if hasattr(cell, "value") and cell.value:
                        # Пропускаем заголовок отчета и заголовки филиалов
                        if isinstance(cell.value, str) and (
                            "ДОГОВОРА СТРАХОВАНИЯ С ОКОНЧАНИЕМ СРОКА СТРАХОВАНИЯ"
                            in cell.value
                            or (
                                col_idx == 1
                                and ws.cell(row=cell.row, column=2).value is None
                                and cell.row > 4
                            )
                        ):
                            continue
                        max_length = max(max_length, len(str(cell.value)))

                # Уменьшаем отступ для Times New Roman 9pt
                adjusted_width = max_length + 1

                if column_letter == "G":  # Объект страхования
                    adjusted_width = min(
                        max(adjusted_width, 12), 45
                    )  # Минимум 12 для описания объектов
                elif column_letter in ["C", "E"]:  # Лизингополучатель, Страхователь
                    adjusted_width = min(
                        max(adjusted_width, 15), 40
                    )  # Минимум 15 для названий компаний
                else:  # Страховщик
                    adjusted_width = min(
                        max(adjusted_width, 10), 30
                    )  # Минимум 10 для страховщиков

                ws.column_dimensions[column_letter].width = adjusted_width

        # 2. Применяем шрифт Times New Roman 9pt ко всем ячейкам кроме заголовков
        times_font = Font(name="Times New Roman", size=9)
        gray_fill = PatternFill(
            start_color="D3D3D3", end_color="D3D3D3", fill_type="solid"
        )

        # Применяем шрифт Times New Roman 9pt ко всем строкам данных
        for row_idx in range(1, ws.max_row + 1):
            # Строка 1 - заголовок отчета (оставляем существующее форматирование)
            # Строка 3 - заголовки столбцов (оставляем существующее форматирование)
            # Строка 4 - строка ответственности (оставляем существующее форматирование)
            if row_idx in [1, 3, 4]:
                continue

            # Проверяем, является ли строка заголовком филиала
            first_cell = ws.cell(row=row_idx, column=1)
            is_branch_header = (
                first_cell.value
                and isinstance(first_cell.value, str)
                and ws.cell(row=row_idx, column=2).value
                is None  # Вторая ячейка пустая (объединенная)
                and row_idx > 4
            )

            # Заголовки филиалов - оставляем существующее форматирование
            if is_branch_header:
                continue

            # Проверяем пустые строки-разделители
            row_cells = [
                ws.cell(row=row_idx, column=col) for col in range(1, ws.max_column + 1)
            ]
            is_empty_row = all(
                cell.value is None or cell.value == "" for cell in row_cells
            )
            if is_empty_row:
                continue

            # Для всех остальных строк (строки данных) применяем Times New Roman 9pt
            for col_idx in range(1, ws.max_column + 1):
                cell = ws.cell(row=row_idx, column=col_idx)
                cell.font = times_font

        # 3. Выделяем серым фоном строки, где статус участия брокера = "Нет".
        current_row = 6  # Начинаем с первой строки данных (после добавления строки ответственности)

        # Группируем полисы по филиалам (как в основном методе export)
        from collections import defaultdict

        policies_by_branch = defaultdict(list)
        for policy in self.queryset:
            branch_name = policy.branch.branch_name if policy.branch else "Без филиала"
            policies_by_branch[branch_name].append(policy)

        # Сортируем филиалы по алфавиту
        sorted_branches = sorted(policies_by_branch.keys())

        # Проходим по данным и выделяем строки
        for branch_name in sorted_branches:
            # Пропускаем заголовок филиала
            current_row += 1

            # Обрабатываем полисы филиала
            for policy in policies_by_branch[branch_name]:
                if not policy.broker_participation:
                    # Выделяем всю строку серым фоном
                    for col_idx in range(1, len(self.get_headers()) + 1):
                        cell = ws.cell(row=current_row, column=col_idx)
                        cell.fill = gray_fill
                        # Применяем шрифт Times New Roman 9pt (перезаписываем)
                        cell.font = times_font

                current_row += 1

            # Пропускаем пустую строку после блока филиала
            current_row += 1

        # 4. Перенос текста для столбцов с длинными заголовками и содержимым
        wrap_text_columns = [
            "G",
            "J",
            "P",
            "Q",
            "U",
            "Z",
        ]  # Объект страхования, кредитный договор, место нахождения, контакты, условия, Инфо 4
        for column_letter in wrap_text_columns:
            for cell in ws[column_letter]:
                if cell.row > 4:  # Пропускаем заголовки и строку ответственности
                    cell.alignment = Alignment(wrap_text=True, vertical="top")

        # Перенос текста уже применен ко всем заголовкам выше

        # 5. Выравнивание для разных типов данных
        for row in ws.iter_rows(min_row=6):
            # Проверяем, является ли строка заголовком филиала
            first_cell_value = row[0].value
            is_branch_header = (
                first_cell_value
                and isinstance(first_cell_value, str)
                and len(row) > 1
                and row[1].value is None  # Вторая ячейка пустая (объединенная)
            )

            # Пропускаем пустые строки-разделители
            is_empty_row = all(cell.value is None or cell.value == "" for cell in row)

            if is_branch_header or is_empty_row:
                continue

            for idx, cell in enumerate(row, start=1):
                # Столбец с датой (F) - по центру + форматирование дат
                if idx == 6:
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                    # Применяем форматирование дат для Excel
                    from datetime import date

                    if isinstance(cell.value, date):
                        cell.number_format = "DD.MM.YYYY"
                # Остальные - слева
                else:
                    cell.alignment = Alignment(horizontal="left", vertical="center")

        # 6. Закрепление заголовков
        ws.freeze_panes = "A6"  # Закрепляем первые 5 строк (заголовок, пустая, столбцы, ответственность, пустая)

        # 7. Автофильтры на заголовки столбцов (строка 3) с данными
        if ws.max_row > 3:  # Проверяем, что есть данные
            ws.auto_filter.ref = (
                f"A3:{ws.cell(row=ws.max_row, column=ws.max_column).coordinate}"
            )

        # 8. Высота строк данных
        for row in range(6, ws.max_row + 1):
            # Проверяем, является ли строка заголовком филиала (уже имеет высоту 25)
            cell_value = ws.cell(row=row, column=1).value
            is_branch_header = (
                cell_value
                and isinstance(cell_value, str)
                and ws.cell(row=row, column=2).value is None
            )

            if not is_branch_header:
                ws.row_dimensions[row].height = 20


class CommissionReportExporter(BaseExporter):
    """Экспортер для отчета по КВ - платежи оплаченные но не согласованные СК"""

    # Сколько дополнительных столбцов стоит перед стандартными 12.
    # Нулевое значение сохраняет прежнюю раскладку отчёта по КВ.
    leading_column_count = 0

    def __init__(self, queryset, fields, insurer_name=None):
        """
        Инициализация экспортера

        Args:
            queryset: QuerySet платежей
            fields: Список полей (не используется, для совместимости)
            insurer_name: Название страховой компании для заголовка
        """
        super().__init__(queryset, fields)
        self.insurer_name = insurer_name

    def get_filename(self):
        """Возвращает базовое имя файла"""
        return "commission_report_kv"

    def get_report_title(self):
        """Заголовок листа. Дата формирования — как в исходном отчёте по КВ."""
        current_date = date.today().strftime("%d.%m.%Y")
        if self.insurer_name:
            return f"ОТЧЕТ ПО КВ - {self.insurer_name.upper()} - НА {current_date}"
        return f"ОТЧЕТ ПО КВ - НА {current_date}"

    def write_data_row(self, ws, values):
        ws.append(values)

    def get_headers(self):
        """Возвращает список заголовков"""
        return [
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

    def export(self):
        """Генерирует Excel файл с форматированием"""
        from openpyxl.styles import Alignment, Font, PatternFill

        wb = Workbook()
        ws = wb.active

        # Добавляем заголовок отчета с названием страховой компании и датой
        report_title = self.get_report_title()

        ws.append([report_title])

        # Форматирование заголовка отчета
        title_cell = ws.cell(row=1, column=1)
        title_cell.font = Font(bold=True, size=14, color="000000")
        title_cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.row_dimensions[1].height = 30

        # Объединяем ячейки для заголовка отчета
        num_columns = len(self.get_headers())
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=num_columns)

        # Пустая строка после заголовка отчета
        ws.append([""])

        # Заголовки столбцов
        headers = self.get_headers()
        ws.append(headers)

        # Форматирование заголовков столбцов (теперь в строке 3)
        # Используем темно-коричневый цвет
        header_fill = PatternFill(
            start_color="5D4037", end_color="5D4037", fill_type="solid"
        )  # Темно-коричневый (Brown 800)
        header_font = Font(bold=True, color="FFFFFF", size=11)
        for cell in ws[3]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(
                horizontal="center",
                vertical="center",
                wrap_text=True,  # Перенос текста в заголовках
            )

        # Увеличенная высота строки заголовков столбцов
        ws.row_dimensions[3].height = 30

        # Пустая строка после заголовков столбцов
        ws.append([""] * len(headers))

        # Данные платежей
        for payment in self.queryset:
            self.write_data_row(ws, self.get_row_data(payment))

        # Форматирование
        self.apply_formatting(ws)

        return self.create_response(wb)

    def get_row_data(self, payment):
        """Возвращает данные строки для платежа"""
        policy = payment.policy

        # Получаем фактический КВ % (рассчитанный из КВ руб и премии)
        kv_percent = int(round(float(payment.kv_percent_actual)))

        return [
            policy.policy_number,
            policy.policyholder.client_name if policy.policyholder else "",
            self.format_value(policy.start_date),
            self.format_value(policy.end_date),
            policy.property_description,
            self.format_value(payment.insurance_sum),  # Страховая сумма из платежа
            self.format_value(
                payment.amount
            ),  # Сумма конкретного платежа (очередной взнос)
            kv_percent,  # КВ %
            self.format_value(payment.kv_rub),  # КВ руб
            self.format_value(payment.due_date),  # Дата платежа по договору
            self.format_value(payment.paid_date),  # Дата фактической оплаты
            policy.branch.branch_name if policy.branch else "",
        ]

    def apply_formatting(self, ws):
        """Применяет расширенное форматирование к листу.

        Индексы считаются от стандартных 12 столбцов отчёта по КВ и
        сдвигаются на leading_column_count. При нулевом сдвиге раскладка
        совпадает с прежним отчётом: деньги в F/G/I, даты в C/D/J/K,
        КВ % в H, объект страхования в E.
        """
        from openpyxl.styles import Alignment
        from openpyxl.utils import get_column_letter

        shift = self.leading_column_count
        # Позиции внутри исходных 12 столбцов.
        fixed_widths = {
            1: 15,  # Номер полиса
            3: 13,  # Дата начала страхования
            4: 13,  # Дата окончания страхования
            6: 16,  # Страховая сумма
            7: 16,  # Очередной взнос
            8: 10,  # КВ %
            9: 16,  # КВ руб
            10: 13,  # Дата платежа по договору
            11: 13,  # Дата факт. оплаты
        }
        money_columns = {6 + shift, 7 + shift, 9 + shift}
        percent_column = 8 + shift
        date_columns = {3 + shift, 4 + shift, 10 + shift, 11 + shift}
        object_column = 5 + shift

        for col_idx, column_cells in enumerate(ws.columns, start=1):
            column_letter = get_column_letter(col_idx)
            original = col_idx - shift

            if shift and col_idx <= shift:
                # Добавленный номер ДФА — та же фиксированная ширина, что у номера полиса.
                ws.column_dimensions[column_letter].width = 15
                continue

            if original in fixed_widths:
                ws.column_dimensions[column_letter].width = fixed_widths[original]
                continue

            max_length = 0
            for cell in column_cells:
                if hasattr(cell, "value") and cell.value:
                    if isinstance(cell.value, str) and "ОТЧЕТ ПО КВ" in cell.value:
                        continue
                    max_length = max(max_length, len(str(cell.value)))

            adjusted_width = max_length + 2
            if original == 5:
                adjusted_width = min(max(adjusted_width, 12), 60)
            else:
                adjusted_width = min(max(adjusted_width, 10), 50)
            ws.column_dimensions[column_letter].width = adjusted_width

        object_letter = get_column_letter(object_column)
        for cell in ws[object_letter]:
            if cell.row > 3:
                cell.alignment = Alignment(wrap_text=True, vertical="top")

        for row in ws.iter_rows(min_row=5):
            for idx, cell in enumerate(row, start=1):
                if idx in money_columns:
                    cell.alignment = Alignment(horizontal="right", vertical="center")
                    cell.number_format = "#,##0.00"
                elif idx == percent_column:
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                elif idx in date_columns:
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                    if isinstance(cell.value, date):
                        cell.number_format = "DD.MM.YYYY"
                else:
                    cell.alignment = Alignment(horizontal="left", vertical="center")

        ws.freeze_panes = "A5"
        if ws.max_row > 3:
            ws.auto_filter.ref = (
                f"A3:{ws.cell(row=ws.max_row, column=ws.max_column).coordinate}"
            )

        for row in range(5, ws.max_row + 1):
            ws.row_dimensions[row].height = 20


class IngosstrakhReconciliationExporter(CommissionReportExporter):
    """Сверка с Ингосстрахом: те же 12 столбцов отчёта по КВ и номер ДФА первым."""

    leading_column_count = 1
    # Номер ДФА, номер полиса, страхователь, объект страхования, филиал.
    TEXT_COLUMN_INDEXES = (1, 2, 3, 6, 13)
    IDENTIFIER_COLUMN_INDEXES = (1, 2)

    def __init__(self, queryset, fields, month, year):
        super().__init__(queryset, fields, insurer_name=None)
        self.month = month
        self.year = year

    def get_headers(self):
        return ["Номер ДФА", *super().get_headers()]

    def get_row_data(self, payment):
        policy = payment.policy
        return [policy.dfa_number or "", *super().get_row_data(payment)]

    def get_report_title(self):
        from .ingosstrakh import MONTH_NAMES_TITLE

        formed_on = timezone.localdate().strftime("%d.%m.%Y")
        return (
            f"СВЕРКА С ИНГОССТРАХОМ — {MONTH_NAMES_TITLE[self.month]} {self.year}"
            f" — НА {formed_on}"
        )

    def get_download_filename(self):
        return f"ingosstrakh_reconciliation_{self.year}_{self.month:02d}.xlsx"

    def write_data_row(self, ws, values):
        """Пишет строку и не даёт текстовым значениям стать формулами Excel."""
        super().write_data_row(ws, values)
        row_idx = ws.max_row
        for col in self.TEXT_COLUMN_INDEXES:
            cell = ws.cell(row=row_idx, column=col)
            if (
                isinstance(cell.value, str)
                and len(cell.value) > 1
                and cell.value.startswith("=")
            ):
                cell.data_type = "s"
        for col in self.IDENTIFIER_COLUMN_INDEXES:
            ws.cell(row=row_idx, column=col).number_format = "@"

    def apply_formatting(self, ws):
        super().apply_formatting(ws)
        # Выравнивание родителя не снимает текстовый формат идентификаторов.
        for col in self.IDENTIFIER_COLUMN_INDEXES:
            for cell in ws.iter_cols(
                min_col=col, max_col=col, min_row=5, max_row=ws.max_row
            ):
                for item in cell:
                    item.number_format = "@"

    def create_response(self, wb):
        response = HttpResponse(
            content_type=(
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            )
        )
        filename = self.get_download_filename()
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["Cache-Control"] = "private, no-store"
        response["Pragma"] = "no-cache"
        wb.save(response)
        return response


class MonthlyKVReportExporter(BaseExporter):
    """Экспортер для отчета КВ за месяц по оплаченным платежам."""

    def __init__(self, queryset, fields, month, year):
        super().__init__(queryset, fields)
        self.month = month
        self.year = year

    def get_filename(self):
        """Возвращает базовое имя файла"""
        return f"kv_for_month_{self.year}_{self.month:02d}"

    def get_headers(self):
        """Возвращает список заголовков"""
        return [
            "Страховщик",
            "Номер полиса",
            "Номер ДФА",
            "Страхователь",
            "КВ в %",
            "Страховая премия",
            "Дата фактической оплаты",
            "КВ (в руб)",
            "Филиал",
        ]

    def export(self):
        """Генерирует Excel файл с форматированием в стиле отчета по КВ"""
        from openpyxl.styles import Alignment, Font, PatternFill

        wb = Workbook()
        ws = wb.active

        report_title = f"КВ ЗА МЕСЯЦ - {self.month:02d}.{self.year}"
        ws.append([report_title])

        title_cell = ws.cell(row=1, column=1)
        title_cell.font = Font(bold=True, size=14, color="000000")
        title_cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.row_dimensions[1].height = 30

        ws.merge_cells(
            start_row=1, start_column=1, end_row=1, end_column=len(self.get_headers())
        )
        ws.append([""])

        headers = self.get_headers()
        ws.append(headers)

        header_fill = PatternFill(
            start_color="5D4037", end_color="5D4037", fill_type="solid"
        )
        header_font = Font(bold=True, color="FFFFFF", size=11)
        for cell in ws[3]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.row_dimensions[3].height = 30

        ws.append([""] * len(headers))

        for payment in self.queryset:
            ws.append(self.get_row_data(payment))

        self.apply_formatting(ws)
        return self.create_response(wb)

    def get_row_data(self, payment):
        """Возвращает данные строки для платежа"""
        policy = payment.policy
        kv_percent = round(float(payment.kv_percent_actual), 2)

        return [
            policy.insurer.insurer_name if policy.insurer else "",
            policy.policy_number,
            policy.dfa_number,
            policy.policyholder.client_name if policy.policyholder else "",
            kv_percent,
            self.format_value(payment.amount),
            self.format_value(payment.paid_date),
            self.format_value(payment.kv_rub),
            policy.branch.branch_name if policy.branch else "",
        ]

    def apply_formatting(self, ws):
        """Применяет форматирование листа"""
        from datetime import date
        from openpyxl.styles import Alignment

        column_widths = {
            "A": 24,  # Страховщик
            "B": 16,  # Номер полиса
            "C": 16,  # Номер ДФА
            "D": 26,  # Страхователь
            "E": 10,  # КВ в %
            "F": 18,  # Страховая премия
            "G": 20,  # Дата фактической оплаты
            "H": 16,  # КВ (в руб)
            "I": 20,  # Филиал
        }

        for column_letter, width in column_widths.items():
            ws.column_dimensions[column_letter].width = width

        for row in ws.iter_rows(min_row=5):
            for idx, cell in enumerate(row, start=1):
                if idx in [6, 8]:
                    cell.alignment = Alignment(horizontal="right", vertical="center")
                    cell.number_format = "#,##0.00"
                elif idx == 5:
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                    cell.number_format = "0.00"
                elif idx == 7:
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                    if isinstance(cell.value, date):
                        cell.number_format = "DD.MM.YYYY"
                else:
                    cell.alignment = Alignment(horizontal="left", vertical="center")

        ws.freeze_panes = "A5"
        if ws.max_row > 3:
            ws.auto_filter.ref = (
                f"A3:{ws.cell(row=ws.max_row, column=ws.max_column).coordinate}"
            )

        for row in range(5, ws.max_row + 1):
            ws.row_dimensions[row].height = 20


class ThreePercentReportExporter(BaseExporter):
    """Экспортер для отчета по 3% за выбранный квартал."""

    NONSTANDARD_KV_FILL_COLOR = "D9D9D9"
    NONSTANDARD_KV_FONT_COLOR = "C00000"

    QUARTER_LABELS = {
        1: "первый квартал",
        2: "второй квартал",
        3: "третий квартал",
        4: "четвертый квартал",
    }

    def __init__(self, queryset, fields, quarter, year, date_from=None, date_to=None):
        super().__init__(queryset, fields)
        self.quarter = quarter
        self.year = year
        self.date_from = date_from
        self.date_to = date_to

    def get_filename(self):
        """Возвращает базовое имя файла"""
        return f"three_percent_report_{self.year}_q{self.quarter}"

    def get_headers(self):
        """Возвращает список заголовков"""
        return [
            "Номер ДФА",
            "Номер полиса",
            "Лизингополучатель",
            "Страхователь",
            "Страховая премия",
            "Дата фактической оплаты",
            "Ставка вознаграждения в процентах",
            "Сумма вознаграждения в рублях",
            "Страховщик",
            "Филиал",
            "КВ в процентах",
            "КВ в рублях",
            "Дата согласования акта с СК",
            "Инфо 3",
            "Оплатил Альянс",
        ]

    def export(self):
        """Генерирует Excel файл с форматированием в стиле готовых отчетов"""
        from openpyxl.styles import Alignment, Font, PatternFill

        wb = Workbook()
        ws = wb.active

        quarter_label = self.QUARTER_LABELS.get(self.quarter, f"{self.quarter} квартал")
        report_title = (
            "Расчет комиссионного вознаграждения ЗАО «Альянс-Лизинг» "
            f"за {quarter_label} {self.year} года"
        )
        ws.append([report_title])

        title_cell = ws.cell(row=1, column=1)
        title_cell.font = Font(bold=True, size=14, color="000000")
        title_cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.row_dimensions[1].height = 30

        ws.merge_cells(
            start_row=1, start_column=1, end_row=1, end_column=len(self.get_headers())
        )
        ws.append([""])

        headers = self.get_headers()
        ws.append(headers)

        header_fill = PatternFill(
            start_color="6B1F2F", end_color="6B1F2F", fill_type="solid"
        )
        header_font = Font(bold=True, color="FFFFFF", size=11)
        for cell in ws[3]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(
                horizontal="center", vertical="center", wrap_text=True
            )
        ws.row_dimensions[3].height = 38

        ws.append([""] * len(headers))

        for payment in self.queryset:
            ws.append(self.get_row_data(payment))

        self.apply_formatting(ws)
        return self.create_response(wb)

    def get_row_data(self, payment):
        """Возвращает данные строки для платежа"""
        policy = payment.policy
        three_percent_amount = (
            payment.amount * Decimal("0.03") if payment.amount else Decimal("0")
        )

        return [
            policy.dfa_number,
            policy.policy_number,
            policy.client.client_name if policy.client else "",
            policy.policyholder.client_name if policy.policyholder else "",
            self.format_value(payment.amount),
            self.format_value(payment.paid_date),
            3,
            self.format_value(three_percent_amount),
            policy.insurer.insurer_name if policy.insurer else "",
            policy.branch.branch_name if policy.branch else "",
            self.format_value(payment.kv_percent_actual),
            self.format_value(payment.kv_rub),
            self.format_value(payment.insurer_date),
            policy.info3,
            "Да" if payment.alliance_paid else "Нет",
        ]

    def _is_nonstandard_kv(self, payment):
        """Общий с карточкой критерий по сумме КВ с допуском в копейку."""
        return payment.is_nonstandard_kv

    def apply_formatting(self, ws):
        """Применяет форматирование листа"""
        from datetime import date
        from openpyxl.styles import Alignment, Font, PatternFill

        nonstandard_kv_fill = PatternFill(
            start_color=self.NONSTANDARD_KV_FILL_COLOR,
            end_color=self.NONSTANDARD_KV_FILL_COLOR,
            fill_type="solid",
        )
        nonstandard_kv_font = Font(color=self.NONSTANDARD_KV_FONT_COLOR)

        column_widths = {
            "A": 16,
            "B": 16,
            "C": 26,
            "D": 26,
            "E": 18,
            "F": 18,
            "G": 24,
            "H": 24,
            "I": 24,
            "J": 20,
            "K": 16,
            "L": 16,
            "M": 22,
            "N": 36,
            "O": 16,
        }

        for column_letter, width in column_widths.items():
            ws.column_dimensions[column_letter].width = width

        for row in ws.iter_rows(min_row=5):
            for idx, cell in enumerate(row, start=1):
                if idx in [5, 8, 12]:
                    cell.alignment = Alignment(horizontal="right", vertical="center")
                    cell.number_format = "#,##0.00"
                elif idx == 7:
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                    cell.number_format = '0"%"'
                elif idx == 11:
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                    value = cell.value
                    if isinstance(value, (int, float)) and float(value).is_integer():
                        cell.number_format = '0"%"'
                    else:
                        cell.number_format = '0.##"%"'
                elif idx in [6, 13]:
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                    if isinstance(cell.value, date):
                        cell.number_format = "DD.MM.YYYY"
                elif idx == 14:
                    cell.alignment = Alignment(
                        horizontal="left", vertical="top", wrap_text=True
                    )
                elif idx == 15:
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                else:
                    cell.alignment = Alignment(horizontal="left", vertical="center")

        for row_number, payment in enumerate(self.queryset, start=5):
            if not self._is_nonstandard_kv(payment):
                continue

            for cell in ws[row_number]:
                cell.fill = nonstandard_kv_fill
                cell.font = nonstandard_kv_font

        ws.freeze_panes = "A5"
        if ws.max_row > 3:
            ws.auto_filter.ref = (
                f"A3:{ws.cell(row=ws.max_row, column=ws.max_column).coordinate}"
            )

        for row in range(5, ws.max_row + 1):
            ws.row_dimensions[row].height = 20
