"""Every error is answered as JSON: {"success": false, "error": "what went wrong"}."""
import logging

from django.http import JsonResponse
from rest_framework.response import Response
from rest_framework.views import exception_handler

UNEXPECTED = "Something went wrong on the server. Try again."
log = logging.getLogger("nexus")


def in_words(data):
    """The first message of a DRF error, with the name of the field."""
    if isinstance(data, dict) and data:
        name, value = next(iter(data.items()))
        text = in_words(value)
        return text if name in ("detail", "non_field_errors") else f"{name}: {text}"
    if isinstance(data, list) and data:
        return in_words(data[0])
    return str(data)


def as_json(error, context):
    response = exception_handler(error, context)
    if response is None:
        log.error("Unexpected error", exc_info=error)
        return Response({"success": False, "error": UNEXPECTED}, status=500)
    fields = response.data if isinstance(response.data, dict) else {}
    response.data = {"success": False, "error": in_words(response.data), **fields}
    return response


def not_found(request, exception=None):
    return JsonResponse({"success": False, "error": "There is no such address."}, status=404)


def server_error(request):
    return JsonResponse({"success": False, "error": UNEXPECTED}, status=500)
