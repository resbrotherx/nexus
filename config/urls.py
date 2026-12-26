"""URL configuration for Nexus."""
from django.conf import settings
from django.contrib import admin
from django.urls import path, include
from django.views.generic import RedirectView
from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularSwaggerView,
    SpectacularRedocView,
)

handler404 = "nexus.errors.not_found"
handler500 = "nexus.errors.server_error"

urlpatterns = [
    path("api/nexus/", include("nexus.urls")),
    # OpenAPI schema (JSON) + Swagger UI + ReDoc
    path("api/schema/", SpectacularAPIView.as_view(), name="schema"),
    path("api/docs/", SpectacularSwaggerView.as_view(url_name="schema"), name="swagger-ui"),
    path("api/redoc/", SpectacularRedocView.as_view(url_name="schema"), name="redoc"),
    # Open the root straight into Swagger.
    path("", RedirectView.as_view(url="/api/docs/", permanent=False)),
]

if settings.NEXUS_LOCAL:
    urlpatterns.append(path("admin/", admin.site.urls))
