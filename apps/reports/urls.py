from django.urls import path
from . import views

app_name = "reports"

urlpatterns = [
    # Главная страница экспорта
    path("", views.ExportsIndexView.as_view(), name="index"),
    # Кастомный экспорт
    path("custom/", views.CustomExportView.as_view(), name="custom_export"),
    path(
        "custom/template/<int:pk>/delete/",
        views.DeleteTemplateView.as_view(),
        name="delete_template",
    ),
    # Готовые экспорты (старые функции для обратной совместимости)
    path("export/policies/", views.export_policies_excel, name="export_policies"),
    path("export/payments/", views.export_payments_excel, name="export_payments"),
    path(
        "export/thursday/", views.export_thursday_report, name="export_thursday_report"
    ),
    path(
        "export/policy-expiration/",
        views.export_policy_expiration,
        name="export_policy_expiration",
    ),
    path(
        "export/commission-report/",
        views.export_commission_report,
        name="export_commission_report",
    ),
    path(
        "export/ingosstrakh-reconciliation/",
        views.export_ingosstrakh_reconciliation,
        name="export_ingosstrakh_reconciliation",
    ),
    path(
        "export/monthly-kv-report/",
        views.export_monthly_kv_report,
        name="export_monthly_kv_report",
    ),
    path(
        "export/three-percent-report/",
        views.export_three_percent_report,
        name="export_three_percent_report",
    ),
    path(
        "export/policies-csv/",
        views.export_policies_csv,
        name="export_policies_csv",
    ),
    path(
        "property-snapshot/",
        views.property_snapshot_report,
        name="property_snapshot_report",
    ),
    path("property-report/", views.property_report, name="property_report"),
    path(
        "quarterly-presentation/",
        views.quarterly_presentation,
        name="quarterly_presentation",
    ),
    path(
        "export/backups/database/",
        views.export_database_backup,
        name="export_database_backup",
    ),
    path(
        "export/backups/media/",
        views.export_media_backup,
        name="export_media_backup",
    ),
]
