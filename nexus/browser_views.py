import re
from functools import wraps
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from drf_spectacular.utils import OpenApiExample, OpenApiTypes, extend_schema
from rest_framework import serializers
from rest_framework.decorators import api_view, parser_classes
from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from .browser import BrowserError, manager

# The website used when a request has no url. Change it here for another site.
SITE = "https://videodownloader.site"


class TokenField(serializers.CharField):
    """Optional bearer token, with or without the word Bearer in front."""

    def to_internal_value(self, data):
        token = super().to_internal_value(data)
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        if not re.fullmatch(r"[\x21-\x7e]*", token):
            raise serializers.ValidationError("The token may not contain spaces.")
        return token


class ClickField(serializers.Field):
    """What to click or type."""

    def to_internal_value(self, data):
        if isinstance(data, str) and data.strip():
            return data
        if isinstance(data, int) and not isinstance(data, bool) and data > 0:
            return data
        if isinstance(data, dict) and set(data) <= {"type", "into"} \
                and isinstance(data.get("type"), str) and isinstance(data.get("into", ""), str):
            return data
        raise serializers.ValidationError(
            'Use the text on the button, or {"type": "words", "into": "name of the box"}.')


class OpenSerializer(serializers.Serializer):
    url = serializers.CharField(
        required=False, default=SITE, help_text="Page to open.")
    bearer_token = TokenField(
        required=False, default="", allow_blank=True, write_only=True,
        help_text="Optional. Sent only to the site in url.")


class ProductsSerializer(OpenSerializer):
    search = serializers.CharField(
        required=False, default="", allow_blank=True,
        help_text="Words to search for. Added to the url as ?q=.")
    clicks = serializers.ListField(
        child=ClickField(), required=False, default=list, max_length=10,
        help_text="What to click before the products show, in order.")
    page = serializers.IntegerField(required=False, default=1, min_value=1)


class RunSerializer(OpenSerializer):
    clicks = serializers.ListField(
        child=ClickField(), required=False, default=list, max_length=10,
        help_text="What to click or type, in order.")
    filter = serializers.CharField(
        required=False, default="", allow_blank=True,
        help_text="Only requests whose address contains this.")


class LoginSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=[
        "start", "finish", "status", "send", "forget", "receive"])
    url = serializers.CharField(
        required=False, default=SITE, help_text="The website to sign in to.")
    login = serializers.JSONField(
        required=False, write_only=True, help_text="Only for receive, which send uses.")

    def validate(self, data):
        if data["action"] == "receive" and not isinstance(data.get("login"), dict):
            raise serializers.ValidationError({"login": "receive needs a login."})
        return data


def with_search(url, words):
    """The url with ?q=words, which is how most sites open a search."""
    if not words.strip():
        return url
    parts = urlsplit(url)
    query = {**dict(parse_qsl(parts.query, keep_blank_values=True)), "q": words.strip()}
    return urlunsplit(parts._replace(path=parts.path or "/", query=urlencode(query)))


def browser_api(serializer_class, description, examples):
    """A POST API that checks its data and answers browser errors as JSON."""
    def decorate(view):
        @wraps(view)
        def wrapper(request):
            serializer = serializer_class(data=request.data)
            serializer.is_valid(raise_exception=True)
            try:
                return Response({"success": True, **view(serializer.validated_data)})
            except BrowserError as e:
                return Response({"success": False, "error": str(e)}, status=e.status)

        return extend_schema(
            request={"application/json": serializer_class}, responses=OpenApiTypes.OBJECT,
            description=description,
            examples=[OpenApiExample(name, value=value, request_only=True)
                      for name, value in examples.items()],
        )(api_view(["POST"])(parser_classes([JSONParser])(wrapper)))
    return decorate


@browser_api(
    ProductsSerializer,
    "List only the products of a page. Each has open_details: the ready-made "
    "request for run/.",
    {"Search": {"url": SITE, "search": "from", "page": 1}})
def browser_products(data):
    url = with_search(data["url"], data["search"])
    result, login = manager.run(manager.with_login(url, lambda: manager.products(
        url, data["clicks"], data["page"], data["bearer_token"])))
    return {**login, **result}


@browser_api(
    RunSerializer,
    "Open a page, click and type, and return the network responses of the last "
    "step, and the pop-up if one is open.",
    {"Pop-up": {"url": SITE + "/?q=from", "clicks": ["From S1-S4"], "filter": "detail"},
     "Type in a box": {"url": SITE,
                       "clicks": [{"type": "hope", "into": "search"}],
                       "filter": "subject/search"}})
def browser_run(data):
    (page, calls), login = manager.run(manager.with_login(
        data["url"], lambda: manager.open_and_click(
            data["url"], data["clicks"], data["filter"], data["bearer_token"])))
    return {**login, "url": page["url"], "title": page["title"], "network_count": len(calls),
            "network": calls, "popup": page["popup"]}


@browser_api(
    OpenSerializer,
    "Show the text of a page and everything that can be clicked, to find the "
    "words for clicks.",
    {"Page": {"url": SITE}})
def browser_open(data):
    page, login = manager.run(manager.with_login(
        data["url"], lambda: manager.open(data["url"], data["bearer_token"])))
    return {**login, "url": page["url"], "title": page["title"], "elements": page["elements"],
            "text": page["text"]}


@browser_api(
    LoginSerializer,
    "Save your login of a website. start opens a Chrome window to sign in, finish "
    "saves the login, status checks whether you are still signed in, send copies the login to your server, forget "
    "deletes it. On a server, only status and forget are for you.",
    {name.capitalize(): {"action": name, "url": SITE}
     for name in ("start", "finish", "status", "send", "forget")})
def browser_login(data):
    return manager.run(manager.login(data["action"], data["url"], data.get("login")))
