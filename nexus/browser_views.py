import asyncio
import contextlib
import re
import threading
from functools import wraps
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from drf_spectacular.utils import OpenApiExample, OpenApiTypes, extend_schema
from playwright.async_api import TimeoutError as PlaywrightTimeout
from rest_framework import serializers
from rest_framework.decorators import api_view, parser_classes
from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from . import product_list
from .browser import BrowserError, manager

# The website used when a request has no url. Change it here for another site.
SITE = "https://videodownloader.site"
# How long to try for the pop-up of a product, before answering without it.
CLICK_SECONDS = 60
# Where that website gets one product. Change it together with SITE.
PRODUCT_BY = {
    "subjectId": "https://h5-api.aoneroom.com/wefeed-h5api-bff/detail?subjectId={id}",
    "detailPath": "https://h5-api.aoneroom.com/wefeed-h5api-bff/detail?detailPath={id}",
}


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


class IdField(serializers.CharField):
    """An id in quotes. JavaScript rounds long numbers, which would change the id."""

    def to_internal_value(self, data):
        if not isinstance(data, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", data.strip()):
            raise serializers.ValidationError('Put the id in quotes, such as "2718124161808976184".')
        return data.strip()


class ProductSerializer(serializers.Serializer):
    """The names are those of the website. Other spellings are accepted too."""

    OTHER_NAMES = {"subject_id": "subjectId", "id": "subjectId", "detail_path": "detailPath",
                   "season": "se", "episode": "ep"}

    subjectId = IdField(
        required=False, help_text="The id of a product, from products. In quotes.")
    detailPath = serializers.CharField(
        required=False, max_length=300,
        help_text="The detail_path of a product, from products. Send this, the id, or both.")
    se = serializers.IntegerField(
        required=False, min_value=0, help_text="Season. Optional. 0 for a film.")
    ep = serializers.IntegerField(
        required=False, min_value=0, help_text="Episode. Optional. 0 for a film.")
    details_only = serializers.BooleanField(
        required=False, default=False,
        help_text="true: only the details, which is very fast. Without it, also the pop-up, "
                  "file sizes and subtitles.")

    def to_internal_value(self, data):
        if isinstance(data, dict):
            data = {self.OTHER_NAMES.get(k, k): v for k, v in data.items() if v != ""}
        return super().to_internal_value(data)

    def validate(self, data):
        data = {k: v for k, v in data.items() if not (k in ("se", "ep") and v == 0)}
        if "subjectId" not in data and "detailPath" not in data:
            raise serializers.ValidationError("Send subjectId, detailPath, or both.")
        if "ep" in data and "se" not in data:
            raise serializers.ValidationError({"se": "Send the season of this episode too."})
        return data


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


def browser_api(serializer_class, description, examples=None, method="POST"):
    """A JSON API that checks its data and answers every error as JSON.

    With GET, the fields are in the address. With POST, they are a JSON body.
    """
    def decorate(view):
        @wraps(view)
        def wrapper(request):
            data = request.query_params.dict() if method == "GET" else request.data
            serializer = serializer_class(data=data)
            serializer.is_valid(raise_exception=True)
            try:
                return Response({"success": True, **view(serializer.validated_data)})
            except BrowserError as e:
                return Response({"success": False, "error": str(e)}, status=e.status)

        fields = {"parameters": [serializer_class]} if method == "GET" else {
            "request": {"application/json": serializer_class},
            "examples": [OpenApiExample(name, value=value, request_only=True)
                         for name, value in (examples or {}).items()]}
        return extend_schema(
            responses=OpenApiTypes.OBJECT, description=description, **fields,
        )(api_view([method])(parser_classes([JSONParser])(wrapper)))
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


def warm_up():
    """Start the browser and learn how to ask the site, before anyone waits for it."""
    def work():
        with contextlib.suppress(Exception):  # The first request simply does it then.
            manager.run(manager.sender(with_search(SITE, "a"), PRODUCT_BY["subjectId"]))
            manager.run(manager.prepare(with_search(SITE, "a")))
            manager.run(manager.products(with_search(SITE, "love"), [], 1))

    threading.Thread(target=work, daemon=True).start()


async def find_product(data):
    """The product with this subjectId or detailPath, and its chosen episode."""
    by = "subjectId" if "subjectId" in data else "detailPath"
    product = await manager.product(with_search(SITE, "a"), PRODUCT_BY[by], data[by])
    if data.get("detailPath", product["detail_path"]) != product["detail_path"]:
        raise BrowserError("This subjectId and detailPath belong to different products.", 400)
    selected = None
    if "se" in data:
        selected = product_list.pick_episode(product["details"], data["se"], data.get("ep"))
        if selected is None:
            raise BrowserError("This product does not have that season or episode.", 404)
    return product, selected


@browser_api(
    ProductSerializer,
    "Get one product by its subjectId, its detailPath, or both, with its pop-up, file "
    "sizes and subtitles. Each item in products shows them. Takes a few seconds the first "
    "time, as Nexus clicks through the real site. For example: "
    "?subjectId=2718124161808976184&se=2&ep=12",
    method="GET")
def browser_product(data):
    async def work():
        product, selected = await find_product(data)
        # Without other people's posts.
        details = {k: v for k, v in product["details"].items() if k != "postList"}
        answer = {**product, **({"selected": selected} if selected else {}), "details": details}
        if data["details_only"]:
            return answer
        se = data.get("se")
        words = product_list.search_words(product["name"])
        try:
            async with asyncio.timeout(CLICK_SECONDS):
                answer |= await manager.open_product(
                    with_search(SITE, words), words, product, se, data.get("ep", 1) if se else None)
        except (BrowserError, PlaywrightTimeout, TimeoutError) as e:
            # The details are still good without the pop-up.
            answer |= {"popup": None, "network_count": 0, "network": [], "popup_error":
                       str(e) if isinstance(e, BrowserError) else
                       "The site took too long to open the pop-up. Try again."}
        return answer

    result, login = manager.run(manager.with_login(SITE, work))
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
