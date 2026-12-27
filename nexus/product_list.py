"""Finds the products among a page's network answers and tidies them up.

It works from common field names (name/title, image/cover, id, total...), so it
is not tied to one website.
"""
import json
import re
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

NAME_KEYS = ("name", "title", "productName")
IMAGE_KEYS = ("image", "cover", "thumbnail", "thumb", "images", "photo", "poster", "picture", "img")
LIST_KEYS = ("items", "products", "results", "list")
TOTAL_KEYS = ("total", "totalCount", "totalItems", "count")
MORE_KEYS = ("hasMore", "has_more", "hasNext")
PRODUCT_URL = re.compile(r"product|search|catalog|listing|goods|subject|item", re.I)
CLOSE_NOTICE = re.compile(r"^(got it|close|accept( all)?|ok|okay|no thanks|dismiss|not now)$", re.I)


def first(item, keys):
    return next((item[k] for k in keys if item.get(k)), None)


def image_of(item):
    value = first(item, IMAGE_KEYS)
    if isinstance(value, list):
        value = value[0]
    if isinstance(value, dict):
        value = first(value, ("url", "src"))
    return value if isinstance(value, str) else None


def id_of(item):
    keys = ["id", *(k for k in item if k.endswith(("Id", "_id"))), "slug", "sku"]
    value = first(item, keys)
    return None if value is None else str(value)


def is_product(item):
    return isinstance(item, dict) and isinstance(first(item, NAME_KEYS), str) \
        and bool(image_of(item)) and id_of(item) is not None


def lists_in(value):
    if isinstance(value, dict):
        for inner in value.values():
            yield from lists_in(inner)
    elif isinstance(value, list) and value and all(map(is_product, value)):
        yield value


def products_in(call):
    """The longest list of products in one network call."""
    named = PRODUCT_URL.search(urlsplit(call["url"]).path)
    found = [
        items for items in lists_in(call["response"])
        if named or any("price" in item for item in items)
    ]
    return max(found, key=len, default=[])


def shows_no_products(calls):
    """True when the site itself answered with an empty product list."""
    return any(
        PRODUCT_URL.search(urlsplit(c["url"]).path) and isinstance(c["response"], dict)
        and any(c["response"].get(key) == [] for key in LIST_KEYS) for c in calls)


def pick_call(calls):
    """The call that holds the products: the longest list of the latest step."""
    with_products = [c for c in calls if products_in(c)]
    if not with_products:
        return None
    step = max(c["step"] for c in with_products)
    return max((c for c in with_products if c["step"] == step), key=lambda c: len(products_in(c)))


def paging_value(answer, keys):
    """Looks for a number such as the total, close to the top of the answer."""
    layers = [answer]
    for _ in range(3):
        for layer in layers:
            for key in keys:
                if isinstance(layer.get(key), (int, bool)):
                    return layer[key]
        layers = [v for layer in layers for v in layer.values() if isinstance(v, dict)]
    return None


def for_page(url, sent, page):
    """The same request, asking for another page of results."""
    if isinstance(sent, dict) and "page" in sent:
        return url, {**sent, "page": type(sent["page"])(page)}
    parts = urlsplit(url)
    query = {**dict(parse_qsl(parts.query, keep_blank_values=True)), "page": page}
    return urlunsplit(parts._replace(query=urlencode(query))), sent


def for_words(url, sent, old, new):
    """The same request, searching for other words. None when it does not hold the old ones."""
    if isinstance(sent, dict) and old in sent.values():
        return url, {k: new if v == old else v for k, v in sent.items()}
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    if not old or old not in query.values():
        return None
    query = {k: new if v == old else v for k, v in query.items()}
    return urlunsplit(parts._replace(query=urlencode(query))), sent


def notice_button(page):
    """The button that closes a notice covering the page, if there is one."""
    return next((
        e["text"] for e in page["elements"]
        if e.get("in_popup") and CLOSE_NOTICE.match(e["text"])
    ), None)


def open_details(product, page, url, clicks, links):
    """The ready-made request that opens this product with run/."""
    name, product_id = first(product, NAME_KEYS), id_of(product)
    behind = [e for e in page["elements"] if not e.get("in_popup")]
    link = next((e["href"] for e in behind if product_id in e.get("href", "")), None)
    if link is None and links:
        other_id, other_link = links[0]
        link = other_link.replace(other_id, product_id)
    if link:
        links.append((product_id, link))
        return {"url": link, "filter": product_id}

    matches = [e for e in behind if name.lower() in e["text"].lower()]
    card = next((e for e in matches if e["type"] in ("clickable", "button", "link")), None)
    if card:
        text = name if matches[0] is card else card["text"]
        return {"url": url, "clicks": [*clicks, text], "filter": product_id}
    # Not on the page now: search for it by name, when the address has a search.
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    if "q" not in query:
        return None
    url = urlunsplit(parts._replace(query=urlencode({**query, "q": search_words(name)})))
    return {"url": url, "clicks": [*clicks, name], "filter": product_id}


def tidy(items, page, url, clicks, links):
    products = []
    for number, item in enumerate(items, 1):
        details = {
            k: v for k, v in item.items()
            if v not in (None, "", [], {}) and k not in (*NAME_KEYS, "ops")
        }
        products.append({
            "number": number,
            "id": id_of(item),
            **({"detail_path": item["detailPath"]} if item.get("detailPath") else {}),
            "name": first(item, NAME_KEYS),
            "image": urljoin(page["url"], image_of(item)),
            "open_details": open_details(item, page, url, clicks, links),
            "details": details,
        })
    return products


def one_product(answer):
    """The product in the answer to a request for a single product, or None."""
    layers = [answer]
    for _ in range(3):
        for layer in layers:
            if is_product(layer):
                return layer
        layers = [v for layer in layers if isinstance(layer, dict)
                  for v in layer.values() if isinstance(v, dict)]
    return None


def search_words(name):
    """A name without its seasons: the site finds "From S1-S4" only as "From"."""
    return re.sub(r"\s+S\d+(\s*-\s*S?\d+)?\s*$", "", name) or name


def cards_named(page, name):
    """The result cards with this name, those with exactly this name first."""
    def longer(card):
        return not re.match(r"\s*(\d{4}\b|$)", card["text"].split(name, 1)[1])
    return sorted((e for e in page["elements"] if e["type"] == "clickable"
                   and not e.get("in_popup") and name in e["text"]), key=longer)


def cards_of(page, name):
    """The cards to try for a product. Some series have a card per season instead."""
    cards = cards_named(page, name)
    return cards + [c for c in cards_named(page, search_words(name)) if c not in cards]


def pick_episode(details, season, episode=None):
    """What a series has of one season, or of one episode. None when it has not."""
    seasons = (details.get("resource") or {}).get("seasons") or []
    found = next((s for s in seasons if s.get("se") == season), None)
    if found is None or (episode and episode > found.get("maxEp", 0)):
        return None
    # The site only tells the qualities of a season as a whole, not per episode.
    picked = {"season": season, "episodes": found.get("maxEp"),
              "season_qualities": [r["resolution"] for r in found.get("resolutions") or []]}
    return {**picked, "episode": episode} if episode else picked


def request_body(sent):
    return json.dumps(sent) if isinstance(sent, (dict, list)) else sent
