"""The access key that every API request must carry on a server."""
from django.conf import settings
from django.utils.crypto import constant_time_compare
from rest_framework.permissions import BasePermission


class HasAccessKey(BasePermission):
    message = "Send your access key in the X-API-Key header."

    def has_permission(self, request, view):
        if not settings.NEXUS_API_KEY:
            return settings.NEXUS_LOCAL
        return constant_time_compare(
            request.headers.get("X-API-Key", ""), settings.NEXUS_API_KEY)
