from django.urls import path

from .views import observer
from . import one_reply

app_name = "digital_employees"
urlpatterns = [
    path("", observer, name="index"),
    path("billy/<int:payment_id>/one-reply/", one_reply.start, name="one-start"),
    path("billy/one-reply/callback/", one_reply.callback, name="one-callback"),
    path("billy/<int:payment_id>/", observer, name="payment"),
]
