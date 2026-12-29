from django.urls import path
from . import views, removal

app_name = "address_book"
urlpatterns = [
    path("", views.index, name="index"),
    path("contact/<int:pk>/remove/", removal.change, name="remove"),
    path("new/", views.editor, name="new"),
    path("contact/<int:pk>/", views.editor, name="editor"),
    path("review/contact/<int:pk>/", views.retired_review, name="review_contact"),
    path("review/group/", views.retired_review, name="resolve_group"),
    path("review/<int:pk>/", views.retired_review, name="resolve"),
]
