from django.urls import path
from . import api

urlpatterns = [
    path("resolve", api.resolve),
    path("uploads", api.upload),
    path("drafts", api.prepare),
    path("drafts/<uuid:group>", api.read_draft),
    path("drafts/<uuid:group>/confirm", api.confirm),
    path("drafts/<uuid:group>/cancel", api.cancel_draft),
    path("operations/<uuid:operation>", api.read_operation),
    path("operations/<uuid:operation>/cancel", api.cancel_operation),
    path("files/<uuid:upload_id>", api.download),
]
