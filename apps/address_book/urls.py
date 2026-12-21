from django.urls import path
from . import views, review_contacts

app_name = "address_book"
urlpatterns = [
    path("", views.index, name="index"),
    path("new/", views.editor, name="new"),
    path("contact/<int:pk>/", views.editor, name="editor"),
    path("review/contact/<int:pk>/", review_contacts.decide, name="review_contact"),
    path("review/group/", views.resolve_group, name="resolve_group"),
    path("review/<int:pk>/", views.resolve, name="resolve"),
]
