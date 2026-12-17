from django.urls import path

from .views import observer

app_name = "digital_employees"
urlpatterns = [
    path("", observer, name="index"),
    path("billy/<int:payment_id>/", observer, name="payment"),
]
