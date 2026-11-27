from django.urls import path

from flow_mcp.backend import endpoint

from .queries import query

urlpatterns = [path("<slug:operation>/", endpoint("polis", query))]
