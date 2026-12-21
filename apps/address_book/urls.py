from django.urls import path
from . import views, review_contacts, removal

app_name = "address_book"
urlpatterns = [
    path("", views.index, name="index"),
    path("removed/", removal.removed, name="removed"),
    path("contact/<int:pk>/remove/", removal.change, name="remove"),
    path(
        "contact/<int:pk>/restore/", removal.change, {"restore": True}, name="restore"
    ),
    path("new/", views.editor, name="new"),
    path("contact/<int:pk>/", views.editor, name="editor"),
    path("review/contact/<int:pk>/", review_contacts.decide, name="review_contact"),
    path("review/group/", views.resolve_group, name="resolve_group"),
    path("review/<int:pk>/", views.resolve, name="resolve"),
]
