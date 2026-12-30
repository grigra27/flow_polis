from django.urls import path
from . import card_edits, flow_unlink_views, flow_views, reverse_flow_views, views
from apps.billing import views as billing_views
from apps.billing.observer import confirmation, questions, views as observer_views

app_name = "policies"

urlpatterns = [
    path(
        "<int:pk>/flow-links/<int:link_id>/unlink/",
        flow_unlink_views.unlink,
        name="unlink-flow",
    ),
    path("<int:pk>/link-zs/", reverse_flow_views.search, name="link-zs-search"),
    path(
        "<int:pk>/link-zs/<int:summary_id>/",
        reverse_flow_views.confirm,
        name="link-zs-confirm",
    ),
    path("from-zs/add/", flow_views.add, name="flow-add"),
    path(
        "by-summary/<int:summary_id>/",
        views.PoliciesBySummaryView.as_view(),
        name="by-summary",
    ),
    path("", views.PolicyListView.as_view(), name="list"),
    path("<int:pk>/", views.PolicyDetailView.as_view(), name="detail"),
    path(
        "<int:pk>/payments/<int:payment_id>/date/<str:field>/",
        card_edits.update_payment_date,
        name="update_payment_date",
    ),
    path(
        "<int:pk>/fields/<str:field>/",
        card_edits.update_policy_field,
        name="update_policy_field",
    ),
    path("payments/", views.PaymentScheduleListView.as_view(), name="payments"),
    path(
        "payments/installments/",
        observer_views.observer,
        {"installments": True},
        name="installments",
    ),
    path(
        "payments/installments/<int:payment_id>/",
        observer_views.observer,
        {"installments": True},
        name="installment",
    ),
    path(
        "payments/installments/<int:payment_id>/question/",
        questions.respond,
        {"installments": True},
        name="installment_question",
    ),
    path(
        "payments/installments/<int:payment_id>/confirm/",
        confirmation.confirm,
        name="installment_confirm",
    ),
    path(
        "payments/scheduled/",
        billing_views.BillingPeriodListView.as_view(),
        name="scheduled_payments",
    ),
    path(
        "payments/prolongation/",
        billing_views.ProlongationListView.as_view(),
        name="prolongation",
    ),
    path(
        "payments/prolongation/send-email/",
        billing_views.ProlongationSendEmailView.as_view(),
        name="prolongation_send_email",
    ),
    path(
        "payments/scheduled/tasks/<int:pk>/",
        billing_views.BillingTaskDetailView.as_view(),
        name="scheduled_payment_task",
    ),
    path(
        "payments/scheduled/tasks/<int:pk>/update/",
        billing_views.BillingTaskUpdateView.as_view(),
        name="scheduled_payment_task_update",
    ),
    path(
        "payments/scheduled/tasks/<int:pk>/send-insurer-email/",
        billing_views.BillingTaskSendInsurerEmailView.as_view(),
        name="scheduled_payment_send_insurer_email",
    ),
    path(
        "payments/scheduled/tasks/<int:pk>/send-alliance-email/",
        billing_views.BillingTaskSendAllianceEmailView.as_view(),
        name="scheduled_payment_send_alliance_email",
    ),
    path(
        "payments/scheduled/tasks/<int:pk>/retry-email/<int:email_id>/",
        billing_views.BillingTaskRetryEmailView.as_view(),
        name="scheduled_payment_retry_email",
    ),
]
