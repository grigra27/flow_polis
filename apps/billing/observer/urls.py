from django.urls import path

from .views import observer
from . import one_reply, addresses, questions

app_name = "digital_employees"
urlpatterns = [
    path("billy/addresses/", addresses.decide, name="addresses"),
    path("", observer, name="index"),
    path("billy/readiness/", observer, {"readiness_page": True}, name="readiness"),
    path("billy/<int:payment_id>/question/", questions.respond, name="question"),
    path("billy/<int:payment_id>/one-reply/", one_reply.start, name="one-start"),
    path("billy/one-reply/callback/", one_reply.callback, name="one-callback"),
    path("billy/<int:payment_id>/", observer, name="payment"),
]
