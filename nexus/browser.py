"""A hidden browser that opens pages, clicks in them and reads the results.

Playwright objects belong to one event loop, while Django handles each request
in its own thread. So one background loop owns the browser, and views hand work
to it through run(). Every request gets a fresh page that is closed afterwards.
"""
import asyncio
import contextlib
import hashlib
import ipaddress
import json
import re
import threading
import time
from urllib.parse import parse_qsl, quote, urlsplit

from django.conf import settings
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout
from playwright.async_api import async_playwright

from . import logins, product_list

MAX_PAGES = 5
MAX_BODY_BYTES = 1_000_000
MAX_SECONDS = 90  # For a whole request. Cloudflare gives up after 100.
BROWSER_GONE = re.compile(r"closed|crashed|disconnected|ERR_(NETWORK_CHANGED|CONNECTION_RESET)", re.I)

# Speed: what is remembered, and for how long (seconds).
ANSWER_SECONDS = 60  # The same open or run request again.
PRODUCT_SECONDS = 10 * 60  # The details and the pop-up of one product.
READY_SECONDS = 30 * 60  # How long an open page may be used.
RENEW_SECONDS = 25 * 60  # The page that is kept ready is renewed before that.
SENDER_SECONDS = 6 * 60 * 60  # How a site is asked directly.
REFRESH_SECONDS = 15 * 60  # After this, that is renewed in the background.
RECIPE_SECONDS = 6 * 60 * 60  # Where a site keeps its product list.
LIST_SECONDS = 5 * 60  # One page of a product list.
FILE_SECONDS = 60 * 60  # Scripts and styles of the sites.
DNS_SECONDS = 60
MAX_FILES_BYTES = 80_000_000

# Not needed to read data, so not loaded.
SKIPPED_TYPES = {"image", "font", "media"}
SKIPPED_HOSTS = re.compile(
    r"(^|\.)(doubleclick\.net|googlesyndication\.com|google-analytics\.com|"
    r"googletagmanager\.com|googletagservices\.com|adtrafficquality\.google|"
    r"facebook\.net|clarity\.ms|hotjar\.com)$")

# Private addresses are refused, except this local test site on your own computer.
LOCAL_SITES = {("127.0.0.1", 8020), ("localhost", 8020)} if settings.NEXUS_LOCAL else set()

# Sites that hand out films without a sign of permission: pages can be read and
# clicked, but not the buttons that lead to the files.
# NO_DOWNLOAD_HOSTS = {"videodownloader.site", "www.videodownloader.site"}
NO_DOWNLOAD_HOSTS = {"", ""}
NO_DOWNLOAD_LOCAL = {("127.0.0.1", 8020), ("localhost", 8020)}
DOWNLOAD_BUTTON = re.compile(r"(^|\s)download$|\b\d{3,4}p\b", re.I)
# On a result card, "Download" only opens the pop-up, so it is fine to click
# while no pop-up is open. Any file that starts anyway is cancelled in save().
CARD_BUTTON = re.compile(r"(^|\s)download$", re.I)

# On those sites, network answers are shown without the links to the files.
FILE_CALL = re.compile(r"download|play|stream|caption|resource", re.I)
FILE_LINK = re.compile(r"https?://\S+\.(mp4|mkv|webm|m3u8|mpd|ts|avi|mov|mp3|m4a)\b", re.I)
SECRET_KEY = re.compile(r"sign|token|cookie|auth|policy|secret", re.I)
HIDDEN = "[file link hidden]"

# Login secrets are never part of an answer, on any site.
LOGIN_KEY = re.compile(
    r"^(.*(access|refresh|id|auth|session|csrf|xsrf|bearer|custom)[_-]?token|token|jwt|"
    r"password|passwd|cookies?|set-cookie|authorization|credential|client_?secret)$", re.I)
LOGIN_HIDDEN = "[login secret hidden]"

# When a site signed you out, a login window opens by itself. Sending the request
# again saves the login, but not in the first seconds: you are still typing then.
LOGIN_WINDOW_SECONDS = 20
SIGNED_OUT = {
    "signed_in": False,
    "login_message": "The site signed you out. A Chrome window opened: sign in there, "
                     "then send this request again.",
}
SIGNED_OUT_ON_SERVER = {
    "signed_in": False,
    "login_message": "The site signed you out. Sign in again with Nexus on your own "
                     "computer (login: start, then finish). That also renews it here.",
}
SIGN_IN = re.compile(r"\b(log ?in|sign ?in)\b", re.I)

# Numbers what a visitor could click or type into, and keeps the real elements
# in window.__apiElements so that a number can be turned back into an element.
READ_PAGE = """
() => {
  const SELECTOR = 'a[href],button,input:not([type=hidden]),select,textarea,summary,' +
    '[role=button],[role=tab],[role=option],[role=menuitem],[onclick]';
  const visible = e => {
    const s = getComputedStyle(e);
    return e.getClientRects().length > 0 && s.visibility !== 'hidden';
  };
  const clean = t => (t || '').trim().replace(/\\s+/g, ' ');
  const pointer = e => getComputedStyle(e).cursor === 'pointer';
  // Many sites do not mark their pop-ups, so also look for a fixed layer that
  // lies over the middle of the screen.
  const covering = () => {
    let e = document.elementFromPoint(innerWidth / 2, innerHeight / 2);
    for (; e && e !== document.body; e = e.parentElement) {
      if (getComputedStyle(e).position === 'fixed' && clean(e.innerText) &&
          !e.querySelector('main')) return e;
    }
    return null;
  };
  const popup = [...document.querySelectorAll('dialog[open],[role=dialog],[aria-modal=true]')]
    .filter(visible).pop() || covering();
  const found = [...document.body.querySelectorAll('*')].filter(e =>
    visible(e) && (e.matches(SELECTOR) ||
      (pointer(e) && !pointer(e.parentElement) && !e.closest('label'))));
  // An open pop-up covers the page, so its buttons come first.
  if (popup) found.sort((a, b) => popup.contains(b) - popup.contains(a));
  const kept = found.slice(0, 300);
  window.__apiElements = kept;
  return {
    url: location.href,
    title: document.title,
    text: document.body.innerText.slice(0, 5000),
    popup: popup ? { text: popup.innerText.slice(0, 5000) } : null,
    elements: kept.map((e, i) => {
      const tag = e.tagName.toLowerCase();
      const item = {
        id: i + 1,
        type: tag === 'a' ? 'link' : tag === 'input' ? 'input:' + e.type :
          ['button', 'select', 'textarea'].includes(tag) ? tag : 'clickable',
        text: clean(e.innerText || e.getAttribute('aria-label') || e.title ||
          e.placeholder || e.querySelector('img')?.alt).slice(0, 150),
      };
      if (tag === 'a') item.href = e.href;
      if (e.disabled) item.disabled = true;
      if (popup) item.in_popup = popup.contains(e);
      return item;
    }),
  };
}
"""


class BrowserError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


async def sign_in_button(page, wait=0):
    """The text of the page's sign-in button, or None when signed in.

    A page can show the button for a moment before it knows who you are, so
    wait gives it some seconds to go away.
    """
    end = time.monotonic() + wait
    while True:
        elements = (await page.evaluate(READ_PAGE))["elements"]
        button = next((e["text"] for e in elements if SIGN_IN.search(e["text"])), None)
        if button is None or time.monotonic() >= end:
            return button
        await asyncio.sleep(0.3)


class Memory:
    """Remembers values for a while."""

    def __init__(self, seconds, limit=200):
        self.seconds, self.limit, self.values = seconds, limit, {}

    def get(self, key):
        saved = self.values.get(key)
        if saved is None or time.monotonic() - saved[0] > self.seconds:
            self.values.pop(key, None)
            return None
        return saved[1]

    def set(self, key, value):
        self.values.pop(key, None)
        while len(self.values) >= self.limit:
            self.values.pop(next(iter(self.values)))
        self.values[key] = (time.monotonic(), value)


known_hosts = Memory(DNS_SECONDS, limit=1000)


def site_of(url):
    parts = urlsplit(url)
    return parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)


def same_site(url, other):
    return urlsplit(url).scheme == urlsplit(other).scheme and site_of(url) == site_of(other)


def downloads_blocked(url):
    host, port = site_of(url)
    return host in NO_DOWNLOAD_HOSTS or (host, port) in NO_DOWNLOAD_LOCAL


def is_download_button(text, popup_open=True):
    if not popup_open and CARD_BUTTON.search(text):
        return False
    return bool(DOWNLOAD_BUTTON.search(text))


def hide_file_links(value, every_link=False):
    """Hide links to films. every_link also hides other links and access keys."""
    if isinstance(value, dict):
        return {
            key: HIDDEN if every_link and item and SECRET_KEY.search(key)
            else hide_file_links(item, every_link)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [hide_file_links(item, every_link) for item in value]
    if isinstance(value, str) and (
        FILE_LINK.search(value) or (every_link and "//" in value)
    ):
        return HIDDEN
    return value


def hide_login_secrets(value):
    if isinstance(value, dict):
        return {
            k: LOGIN_HIDDEN if isinstance(v, str) and v and LOGIN_KEY.match(k)
            else hide_login_secrets(v) for k, v in value.items()}
    if isinstance(value, list):
        return [hide_login_secrets(v) for v in value]
    return value


def parse_body(text):
    try:
        return json.loads(text)
    except ValueError:
        return text


async def host_is_public(host):
    known = known_hosts.get(host)
    if known is None:
        try:
            found = await asyncio.get_running_loop().getaddrinfo(host, None)
        except (OSError, UnicodeError):
            return False
        known = all(ipaddress.ip_address(i[4][0].split("%")[0]).is_global for i in found)
        known_hosts.set(host, known)
    return known


async def url_allowed(url):
    try:
        parts, site = urlsplit(url), site_of(url)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    return site in LOCAL_SITES or await host_is_public(parts.hostname)


class Visit:
    """One open page, with its network traffic."""

    card_quiet = 0.6  # How long the page must be quiet after a card is clicked.
    generation = None  # Which login it has. Only for pages that are kept open.
    kept = False

    def __init__(self, page, url, token, files):
        self.page, self.url, self.token, self.files = page, url, token, files
        self.step = 1  # Goes up with every click.
        self.network = []
        self.sent_headers = {}
        self.in_flight = set()
        self.reading = set()

    async def prepare(self):
        context = self.page.context
        await context.route("**/*", self.handle_request)
        context.on("page", self.follow)
        context.on("request", self.on_request)
        context.on("response", self.on_response)
        context.on("requestfinished", self.in_flight.discard)
        context.on("requestfailed", self.in_flight.discard)

    def follow(self, page):
        self.page = page  # A link opened in a new tab.

    # -- Requests ---------------------------------------------------------

    async def handle_request(self, route):
        request = route.request
        host = urlsplit(request.url).hostname or ""
        with contextlib.suppress(PlaywrightError):  # The page may be closed already.
            if (request.resource_type in SKIPPED_TYPES or SKIPPED_HOSTS.search(host)
                    or not await url_allowed(request.url)):
                await route.abort()
            elif request.resource_type in ("script", "stylesheet") and request.method == "GET":
                await self.send_file(route)
            elif self.token and request.resource_type in ("document", "fetch", "xhr") \
                    and same_site(request.url, self.url):
                # Signed, and only for the opened site. Follows no redirect with
                # the token: it could lead to another site.
                headers = {**request.headers, "authorization": f"Bearer {self.token}"}
                await route.fulfill(
                    response=await route.fetch(headers=headers, max_redirects=0))
            else:
                await route.continue_()

    async def send_file(self, route):
        """Scripts and styles, from memory when they were loaded before."""
        key = (site_of(self.url), route.request.url)
        saved = self.files.get(key)
        if saved is None:
            answer = await route.fetch(max_redirects=0)
            body = await answer.body()
            saved = {"status": answer.status, "headers": answer.headers, "body": body}
            size = sum(len(f["body"]) for _, f in self.files.values.values())
            fixed = re.search(r"max-age=\d{4,}|immutable", answer.headers.get("cache-control", ""))
            if answer.status == 200 and fixed and size + len(body) < MAX_FILES_BYTES:
                self.files.set(key, saved)
        await route.fulfill(**saved)

    def on_request(self, request):
        if request.resource_type in ("fetch", "xhr", "script", "document"):
            self.in_flight.add(request)

    def on_response(self, response):
        # What the Fetch/XHR filter of a browser's network tab shows.
        if response.request.resource_type not in ("fetch", "xhr"):
            return
        task = asyncio.ensure_future(self.record(response, self.step))
        self.reading.add(task)
        task.add_done_callback(self.reading.discard)

    async def record(self, response, step):
        request = response.request
        entry = {
            "step": step,
            "method": request.method,
            "url": response.url,
            "status": response.status,
            "content_type": response.headers.get("content-type", ""),
            "request_data": None,
            "response": None,
        }
        self.network.append(entry)
        self.sent_headers[response.url] = request.headers
        try:
            sent = request.post_data
        except UnicodeDecodeError:
            sent = "[binary data]"
        entry["sent"] = parse_body(sent) if sent else None
        entry["request_data"] = hide_login_secrets(entry["sent"])
        blocked = downloads_blocked(self.url) or downloads_blocked(self.page.url)
        file_call = blocked and bool(FILE_CALL.search(urlsplit(response.url).path))
        if file_call and "json" not in entry["content_type"]:
            entry["note"] = "Answer not shown: it can hold links to the files."
            return
        if not re.search(r"json|text|xml|javascript", entry["content_type"]):
            entry["note"] = "Answer not shown: it is not text."
            return
        try:
            body = await response.body()
        except PlaywrightError:
            entry["note"] = "The browser kept no answer for this request."
            return
        if len(body) > MAX_BODY_BYTES:
            entry["note"] = f"Answer not shown: too large ({len(body)} bytes)."
            return
        data = hide_login_secrets(parse_body(body.decode("utf-8", "replace")))
        entry["response"] = hide_file_links(data, every_link=file_call) if blocked else data

    # -- Waiting ----------------------------------------------------------

    def calls(self, contains="", step=None):
        return [
            c for c in self.network
            if contains.lower() in c["url"].lower() and c["step"] == (step or self.step)
        ]

    async def settle(self, quiet=0.35, limit=8, until=None):
        """Wait until the page is quiet: no open requests and no new text."""
        await asyncio.sleep(0.1)
        end, since, before = time.monotonic() + limit, time.monotonic(), None
        while time.monotonic() < end:
            if until and until():
                return
            try:
                size = await self.page.evaluate("document.body?.innerText.length ?? 0")
            except PlaywrightError:
                size = None  # Between two pages.
            busy = self.in_flight or self.reading or not size
            if busy or size != before:
                since, before = time.monotonic(), size
            elif time.monotonic() - since >= quiet:
                return
            await asyncio.sleep(0.05)
        self.in_flight.clear()  # Do not let endless requests slow every step.

    # -- Reading and clicking ----------------------------------------------

    async def read(self):
        # Redirects skip the request filter, so check where we ended up.
        if not await url_allowed(self.page.url):
            raise BrowserError("The page led to an address that is not allowed.", 403)
        page = await self.page.evaluate(READ_PAGE)
        if downloads_blocked(page["url"]):
            for item in page["elements"]:
                if is_download_button(item["text"], item.get("in_popup", False)):
                    item["blocked"] = True
            page = hide_file_links(page)
        return page

    @staticmethod
    def find(page, target):
        """The element with this number or text (the whole text, else a part)."""
        if isinstance(target, int):
            return next((e for e in page["elements"] if e["id"] == target), None)
        wanted = " ".join(target.split()).lower()
        for matches in (lambda t: t == wanted, lambda t: wanted in t):
            for item in page["elements"]:
                if matches(item["text"].lower()):
                    return item
        return None

    async def close_notice(self, page):
        """Close a notice that covers the page, such as "Got it"."""
        button = product_list.notice_button(page)
        if button is None:
            return page
        await self.press(self.find(page, button)["id"])
        await self.settle(quiet=0.15, limit=3)
        return await self.read()

    async def press(self, number):
        handle = await self.page.evaluate_handle("n => window.__apiElements[n - 1]", number)
        await handle.as_element().click(timeout=5000)

    async def click(self, target, until=None):
        """Click, and wait until the page is quiet or has brought what is needed."""
        page = await self.read()
        item = self.find(page, target)
        if item is None and not (isinstance(target, str) and product_list.CLOSE_NOTICE.match(target)):
            await self.settle(quiet=1, limit=4)  # It may still be on its way.
            page = await self.read()
            item = self.find(page, target)
        if item is None:
            if isinstance(target, str) and product_list.CLOSE_NOTICE.match(target):
                return  # The notice did not show up, so there is nothing to close.
            raise BrowserError(f'Nothing to click with the text "{target}".', 404)
        if page["popup"] and not item.get("in_popup") and isinstance(target, str):
            page = await self.close_notice(page)
            item = self.find(page, target) or item
        if item.get("blocked"):
            raise BrowserError(
                "This button leads to a file, and file buttons are blocked on this site.", 403)
        is_card = (
            downloads_blocked(page["url"]) and item["type"] == "clickable"
            and not item.get("in_popup") and bool(CARD_BUTTON.search(item["text"])))
        self.step += 1
        try:
            if is_card:
                return await self.open_card(item, target, until)
            await self.press(item["id"])
        except PlaywrightTimeout:
            raise BrowserError(await self.why_not_clicked(target), 409) from None
        await self.wait_for(until)

    async def wait_for(self, until, quiet=0.35):
        await self.settle(quiet=quiet, until=until)
        if until and until():
            await self.settle(quiet=0.1, limit=1)  # Time to show it on the page.

    async def open_card(self, item, target, until=None):
        """Clicking the card does nothing; its button opens the pop-up.

        The site can reload its results after the first click, which closes the
        pop-up again. Then the button is clicked once more.
        """
        for _ in range(3):
            number = await self.page.evaluate(
                "n => { const list = window.__apiElements;"
                " return list.indexOf(list[n - 1].querySelector('button')) + 1 }", item["id"])
            await self.press(number or item["id"])
            await self.wait_for(until, self.card_quiet)
            page = await self.read()
            if page["popup"]:
                return
            item = self.find(page, target) or item

    async def type(self, text, into, until=None):
        page = await self.close_notice(await self.read())
        boxes = [
            e for e in page["elements"]
            if e["type"] == "textarea" or re.match(
                r"input:(text|search|email|tel|url|number|password)$", e["type"])]
        box = next((e for e in boxes if into.lower() in e["text"].lower()), None)
        if box is None:
            raise BrowserError(f'No text box found{f" named {into}" if into else ""}.', 404)
        self.step += 1
        handle = await self.page.evaluate_handle("n => window.__apiElements[n - 1]", box["id"])
        await handle.as_element().fill(text, timeout=5000)
        await handle.as_element().press("Enter")
        await self.wait_for(until)

    async def why_not_clicked(self, target):
        page = await self.read()
        if page["popup"] is None:
            return f'Could not click "{target}".'
        buttons = [
            f'"{e["text"]}"' for e in page["elements"]
            if e.get("in_popup") and e["type"] == "button" and e["text"]][:5]
        return (f'A pop-up is covering "{target}". '
                f"Its buttons: {', '.join(buttons) or 'none with text'}.")

    async def do(self, clicks):
        for place, target in enumerate(clicks, 1):
            try:
                if isinstance(target, dict):
                    await self.type(target["type"], target.get("into", ""))
                else:
                    await self.click(target)
            except BrowserError as e:
                raise BrowserError(f"Click {place} ({target}): {e}", e.status) from e


class BrowserManager:
    def __init__(self):
        self.loop = None
        self.start_lock = threading.Lock()
        self.browser = self.playwright = self.launch_lock = self.free = None
        self.generation = 0
        self.signed_in = {}  # Per site: what the last opened page showed.
        self.login_lock = None
        self.answers = Memory(ANSWER_SECONDS, limit=50)
        self.recipes = Memory(RECIPE_SECONDS, limit=50)
        self.details = Memory(PRODUCT_SECONDS, limit=300)
        self.popups = Memory(PRODUCT_SECONDS, limit=100)
        self.lists = Memory(LIST_SECONDS, limit=100)
        self.looked = Memory(READY_SECONDS)  # Per site: signed in, as seen lately.
        self.ready_site = None
        self.ready = self.preparing = None  # A page of the site, open and waiting.
        self.renew_timer = None
        self.series = None  # The last series that was opened, and its page.
        self.awaited = False
        self.senders = Memory(SENDER_SECONDS, limit=20)
        self.sender_lock = self.renewal = None
        self.files = Memory(FILE_SECONDS, limit=500)

    def run(self, coroutine):
        with self.start_lock:
            if self.loop is None:
                self.loop = asyncio.new_event_loop()
                threading.Thread(target=self.loop.run_forever, daemon=True).start()
        work = asyncio.run_coroutine_threadsafe(coroutine, self.loop)
        try:
            return work.result(MAX_SECONDS)
        except (TimeoutError, PlaywrightTimeout) as e:
            work.cancel()  # Also closes its page.
            raise BrowserError("The site took too long to answer. Try again.", 504) from e
        except PlaywrightError as e:
            raise BrowserError(str(e).split("\nCall log")[0], 502) from e

    def forget_answers(self):
        for memory in (self.answers, self.recipes, self.details, self.popups,
                       self.lists, self.looked, self.senders):
            memory.values.clear()
        self.generation += 1  # The ready page still has the old login.

    @staticmethod
    def key(*parts):
        # Hashed, so that no token is kept in the memory's keys.
        return hashlib.sha256(json.dumps(parts).encode()).hexdigest()

    async def launch(self):
        self.launch_lock = self.launch_lock or asyncio.Lock()
        self.free = self.free or asyncio.Semaphore(MAX_PAGES)
        async with self.launch_lock:
            if self.browser is not None and self.browser.is_connected():
                return
            try:
                self.playwright = self.playwright or await async_playwright().start()
                self.browser = await self.playwright.chromium.launch(headless=True)
            except Exception:  # Its helper program may have stopped, so start that again.
                self.playwright = await async_playwright().start()
                self.browser = await self.playwright.chromium.launch(headless=True)

    @staticmethod
    async def steady(work):
        """Do the work, and once more if the browser stopped halfway."""
        try:
            return await work()
        except PlaywrightTimeout:
            raise
        except PlaywrightError as e:
            if not BROWSER_GONE.search(str(e)):
                raise
            return await work()

    async def check(self, url, token):
        if not await url_allowed(url):
            raise BrowserError("This address is not allowed or could not be found.")
        if token and urlsplit(url).scheme != "https" and site_of(url) not in LOCAL_SITES:
            raise BrowserError("A bearer token is only sent to https addresses.")

    @contextlib.asynccontextmanager
    async def visit(self, url, token, until=None):
        await self.check(url, token)
        await self.launch()
        async with self.free:
            login = logins.load(url)
            context = await self.browser.new_context(
                accept_downloads=False, storage_state=login)
            try:
                visit = Visit(await context.new_page(), url, token, self.files)
                await visit.prepare()
                await visit.page.goto(url, wait_until="domcontentloaded", timeout=30000)
                await visit.settle(until=until and (lambda: until(visit)))
                yield visit
                if login and logins.saved_file(url).exists():
                    with contextlib.suppress(PlaywrightError):  # Mid-navigation.
                        await self.look_after_login(url, visit.page)
            finally:
                await context.close()

    # -- A page that is kept ready -----------------------------------------

    @contextlib.asynccontextmanager
    async def search(self, url, words, product_id=None):
        """The search results at this url. Typed into the ready page if there is one,
        because loading the whole site again takes seconds."""
        if self.preparing and not self.preparing.done() and not self.awaited:
            self.awaited = True  # Only one request can use it, so the others go on.
            try:
                await asyncio.wait([self.preparing])
            finally:
                self.awaited = False
        visit, self.ready = self.ready, None
        try:
            if visit and await self.typed(visit, url, words, product_id):
                async with self.free:
                    yield visit
                    if logins.saved_file(url).exists() and visit.generation == self.generation:
                        with contextlib.suppress(PlaywrightError):
                            await self.look_after_login(url, visit.page)
            else:
                async with self.visit(url, "") as visit_now:
                    yield visit_now
        finally:
            if visit and not visit.kept:
                await self.close(visit)
            self.prepare_soon(url)

    @staticmethod
    async def close(visit):
        with contextlib.suppress(PlaywrightError):
            await visit.page.context.close()

    async def keep(self, visit, product_id):
        """Keep the page of a series open: its next episode is then one click away."""
        old, self.series = self.series, (product_id, visit)
        visit.kept = True
        if old:
            await self.close(old[1])

    async def another_episode(self, url, product, se, ep):
        """The episode from the page that is still open, or None."""
        if self.series is None or self.series[0] != product["id"]:
            return None
        (_, visit), self.series = self.series, None  # For one request at a time.
        with contextlib.suppress(BrowserError, PlaywrightError):
            if self.usable(visit, url):
                async with self.free:
                    await self.choose_episode(visit, se, ep)
                    answer = await self.popup_of(visit, product)
                if answer["popup"]:
                    await self.keep(visit, product["id"])
                    return answer
        await self.close(visit)
        return None

    def page_for(self, url, token):
        """The page at this url: quickly on the ready page when it is only a search there."""
        parts = urlsplit(url)
        query = parse_qsl(parts.query)
        if (not token and site_of(url) == self.ready_site and parts.path in ("", "/")
                and [k for k, _ in query] == ["q"] and query[0][1].strip()):
            return self.search(url, query[0][1])
        return self.visit(url, token)

    def usable(self, visit, url):
        return (visit.generation == self.generation and same_site(visit.url, url)
                and time.monotonic() - visit.made < READY_SECONDS)

    async def typed(self, visit, url, words, product_id):
        """Search on the ready page. False when it cannot be used."""
        if not self.usable(visit, url):
            return False
        visit.url = url
        try:
            await visit.type(words, "search", until=product_id and (lambda: any(
                product_id in json.dumps(c["response"]) for c in visit.calls())))
        except (BrowserError, PlaywrightError):
            return False
        return True

    async def prepare(self, url):
        """Open the site in the background, for the next request."""
        with contextlib.suppress(BrowserError, PlaywrightError):
            await self.check(url, "")
            await self.launch()
            generation = self.generation
            context = await self.browser.new_context(
                accept_downloads=False, storage_state=logins.load(url))
            try:
                visit = Visit(await context.new_page(), url, "", self.files)
                visit.generation, visit.made = generation, time.monotonic()
                visit.card_quiet = 0.3  # Everything on the page has loaded by then.
                await visit.prepare()
                await visit.page.goto(url, wait_until="domcontentloaded", timeout=30000)
                await visit.settle(quiet=1)
                if logins.saved_file(url).exists() and generation == self.generation:
                    await self.look_after_login(url, visit.page)
            except BaseException:
                await context.close()
                raise
            old, self.ready, self.ready_site = self.ready, visit, site_of(url)
            if old:
                await self.close(old)
            if self.renew_timer:
                self.renew_timer.cancel()
            self.renew_timer = asyncio.get_running_loop().call_later(
                RENEW_SECONDS, self.prepare_soon, url)

    def prepare_soon(self, url):
        if self.preparing is None or self.preparing.done():
            self.preparing = asyncio.ensure_future(self.prepare(url))

    # -- Saved logins ------------------------------------------------------

    async def login(self, action, url, state=None):
        await self.check(url, "")
        if action in ("start", "finish") and not logins.has_screen():
            raise BrowserError(
                "This server has no screen, so it cannot open a login window. "
                "Use login on your own computer.", 501)
        work = {"start": self.start_login, "finish": self.finish_login,
                "status": self.login_status, "forget": self.forget_login, "send": self.send_login}
        if action == "receive":
            return await self.receive_login(url, state)
        return await work[action](url)

    async def look_after_login(self, url, page):
        """Note whether the page is signed in, and keep the newest login."""
        signed_in = await sign_in_button(page) is None
        self.signed_in[site_of(url)] = signed_in
        self.looked.set(site_of(url), signed_in)
        if signed_in:
            logins.remember_signed_in(url)
            logins.save(url, await page.context.storage_state(indexed_db=True))

    async def start_login(self, url):
        # On a Mac, Chrome keeps running after its window is closed. So quit it and
        # start again, which always shows a window. What was signed in, stays.
        if not await asyncio.to_thread(logins.close_window, url):
            raise BrowserError("The old login window did not close. Quit it, then try again.", 409)
        await self.launch()
        program = logins.CHROME if logins.CHROME.exists() \
            else self.playwright.chromium.executable_path
        logins.open_window(url, program)
        return {"window_open": True, "next": "Sign in, in the Chrome window that opened. "
                                             "The sign-in pop-up can take 10 seconds or more. "
                                             "When you are signed in, send finish."}

    async def finish_login(self, url):
        if not logins.profile_folder(url).exists():
            raise BrowserError("There is no login window for this site. Send start first.", 409)
        if not await asyncio.to_thread(logins.close_window, url):
            raise BrowserError("The login window did not close. Quit it, then try again.", 409)
        await self.launch()
        chosen = {"executable_path": logins.CHROME} if logins.CHROME.exists() \
            else {"channel": "chromium"}
        context = await self.playwright.chromium.launch_persistent_context(
            logins.profile_folder(url), headless=True, accept_downloads=False, **chosen)
        try:
            # The page must be open for its own storage to be included.
            page = context.pages[0] if context.pages else await context.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            with contextlib.suppress(PlaywrightError):
                await page.wait_for_load_state("networkidle", timeout=6000)
            button = await sign_in_button(page, wait=6)
            logins.save(url, await context.storage_state(indexed_db=True))
        finally:
            await context.close()
        self.forget_answers()
        self.signed_in[site_of(url)] = button is None
        if button is None:
            logins.remember_signed_in(url)
        sent = {}
        if button is None and logins.server():
            sent = {"server": await asyncio.to_thread(logins.send, url)}
        return {
            **sent, "window_open": False, "login_saved": True, "looks_signed_in": button is None,
            "next": "Use products, run and open as usual: they use this login by themselves."
            if button is None else
            f'The page still shows "{button}", so you may not be signed in. Send start again.',
        }

    async def login_status(self, url):
        saved = logins.saved_file(url).exists()
        signed_in = saved and (self.looked.get(site_of(url)) or await self.still_signed_in(url))
        return {"window_open": logins.window_process(url) is not None,
                "login_saved": saved, "signed_in": signed_in,
                "login_expires": logins.expires(url)}

    async def send_login(self, url):
        """Copy the login from this computer to your server."""
        if not logins.saved_file(url).exists():
            raise BrowserError("There is no saved login for this site. Send start first.", 409)
        if not logins.server():
            raise BrowserError("Your server is not set up in the .env file. See .env.example.", 409)
        answer = await asyncio.to_thread(logins.send, url)
        if not answer.get("success"):
            raise BrowserError(f"Not sent: {answer.get('error')}", 502)
        return {"server": answer}

    async def receive_login(self, url, state):
        """Keep a login that was sent here, if the site accepts it."""
        before = logins.load(url)
        try:
            logins.save(url, logins.only_site(state, url))
            signed_in = await self.still_signed_in(url)
        except (KeyError, TypeError, AttributeError, ValueError):
            signed_in = None
        except PlaywrightError:
            signed_in = None
        if not signed_in:
            if before:
                logins.save(url, before)
            else:
                logins.forget(url)
            raise BrowserError(
                "This is not a login that can be used." if signed_in is None else
                "The site did not accept this login here, so it was not kept.", 422)
        logins.remember_signed_in(url)
        self.signed_in[site_of(url)] = True
        self.forget_answers()
        return {"login_saved": True, "signed_in": True, "login_expires": logins.expires(url)}

    async def still_signed_in(self, url):
        async with self.visit(url, "") as visit:
            return await sign_in_button(visit.page, wait=6) is None

    async def with_login(self, url, work):
        """Do the work, and look after the saved login of the site.

        Returns the result and the state of the login. Without a saved login
        nothing is checked and no window is opened.
        """
        await self.check(url, "")
        self.login_lock = self.login_lock or asyncio.Lock()
        if logins.window_process(url) and logins.was_signed_in(url):
            async with self.login_lock:
                if logins.window_process(url) and logins.window_age(url) > LOGIN_WINDOW_SECONDS:
                    # The request is sent again after signing in, so save the login.
                    await self.finish_login(url)
        result = await self.steady(work)
        if not (logins.saved_file(url).exists() and logins.was_signed_in(url)):
            return result, {}
        good = {"signed_in": True, "login_expires": logins.expires(url)}
        if self.signed_in.get(site_of(url), True):
            return result, good
        async with self.login_lock:
            if logins.window_process(url):
                return result, SIGNED_OUT
            if await self.still_signed_in(url):  # The page was only slow.
                return result, good
            if not logins.has_screen():
                return result, SIGNED_OUT_ON_SERVER
            # The login may still be good in the Chrome profile.
            renewed = (await self.finish_login(url))["looks_signed_in"]
            if not renewed:
                await self.start_login(url)
                logins.notify(f"You were signed out of {site_of(url)[0]}. "
                              "Sign in, in the window that opened.")
                self.signed_in[site_of(url)] = False
                return result, SIGNED_OUT
        return await self.steady(work), good

    async def forget_login(self, url):
        if not await asyncio.to_thread(logins.close_window, url):
            raise BrowserError("The login window did not close. Quit it, then try again.", 409)
        self.forget_answers()
        return {"window_open": False, "login_saved": False, "deleted": logins.forget(url)}

    # -- The three APIs ----------------------------------------------------

    async def open(self, url, token=""):
        """Everything on a page that can be read or clicked."""
        key = self.key("open", url, token)
        answer = self.answers.get(key)
        if answer is None:
            await self.check(url, token)
            async with self.page_for(url, token) as visit:
                answer = await visit.close_notice(await visit.read())
            self.answers.set(key, answer)
        return answer

    async def open_and_click(self, url, clicks, contains, token=""):
        """Open a page, do the clicks, return the page and its network."""
        key = self.key("run", url, clicks, contains, token)
        answer = self.answers.get(key)
        if answer is None:
            await self.check(url, token)
            # Without clicks, the requests of the loading page itself are wanted.
            opened = self.page_for(url, token) if clicks else self.visit(url, token)
            async with opened as visit:
                await visit.do(clicks)
                if contains and not visit.calls(contains):
                    await visit.settle(quiet=5, limit=5, until=lambda: visit.calls(contains))
                    await visit.settle()
                calls = [{k: v for k, v in c.items() if k != "sent"} for c in visit.calls(contains)]
                answer = (await visit.read(), calls)
            self.answers.set(key, answer)
        return answer

    async def products(self, url, clicks, number, token=""):
        """Only the products of a page, tidied up.

        The first time, the page itself shows where its product list comes from.
        After that, the list is asked for directly, which is much faster.
        """
        await self.check(url, token)
        key = self.key("products", url, clicks, token)
        page_key = self.key("list", key, number)
        result = self.lists.get(page_key)
        if result is None:
            result = await self.list_products(key, url, clicks, number, token)
            if result["products"]:
                self.lists.set(page_key, result)
        return result

    async def list_products(self, key, url, clicks, number, token):
        words = dict(parse_qsl(urlsplit(url).query)).get("q", "") if not clicks else ""
        # Every search of a site is asked for in the same way, with other words.
        search_key = self.key("search", url.split("?")[0].rstrip("/"), token)
        recipe = self.recipes.get(key)
        if recipe is None and words:
            recipe = self.other_words(self.recipes.get(search_key), words, url)
        answer = None
        if recipe:
            with contextlib.suppress(PlaywrightError, BrowserError):
                answer = await self.ask(recipe, number, url, token)
        if answer is None:
            recipe = await self.learn(url, clicks, token)
            if recipe is None:
                return {"count": 0, "page": number, "has_more": False, "products": []}
            self.recipes.set(key, recipe)
            if words:
                self.recipes.set(search_key, {**recipe, "words": words})
            answer = recipe["call"]["response"]
            if number > 1:
                answer = await self.ask(recipe, number, url, token)
        items = product_list.products_in({**recipe["call"], "response": answer})
        page = recipe["page"]
        if page is None:  # Not opened, but it shows a card with the name of each.
            page = {"url": url, "elements": [
                {"type": "clickable", "text": product_list.first(i, product_list.NAME_KEYS)}
                for i in items] if number == 1 else []}
        total = product_list.paging_value(answer, product_list.TOTAL_KEYS)
        more = product_list.paging_value(answer, product_list.MORE_KEYS)
        return {
            "count": len(items) if total is None else total,
            "page": number,
            "has_more": bool(more),
            "products": product_list.tidy(items, page, url, clicks, list(recipe["links"])),
        }

    @staticmethod
    def other_words(recipe, words, url):
        """What was learned from one search, for other words. None when that cannot be."""
        if recipe is None:
            return None
        call = recipe["call"]
        changed = product_list.for_words(call["url"], call["sent"], recipe["words"], words)
        if changed is None:
            return None
        return {**recipe, "call": {**call, "url": changed[0], "sent": changed[1]}, "page": None}

    async def product(self, url, address, value):
        """One product, asked for directly, the way the site's own page asks."""
        key = self.key("product", address, value)
        found = self.details.get(key)
        if found:
            return found
        call = {"url": address.format(id=quote(value, safe="")), "method": "GET", "sent": None}
        sender = await self.sender(url, address)
        try:
            answer = await self.ask({**sender, "call": call}, 1, url, "")
        except (BrowserError, PlaywrightError) as e:
            missing = getattr(e, "status", 502) == 404
            if missing and time.monotonic() - sender["learned"] < REFRESH_SECONDS:
                raise BrowserError(f"There is no product {value}.", 404) from e
            # The remembered headers may be too old, so learn them again.
            sender = await self.sender(url, address, renew=True)
            try:
                answer = await self.ask({**sender, "call": call}, 1, url, "")
            except BrowserError as again:
                if again.status == 404:
                    raise BrowserError(f"There is no product {value}.", 404) from again
                raise
        item = product_list.one_product(answer)
        if item is None:
            raise BrowserError("The site's answer holds no product.", 502)
        found = {
            "id": product_list.id_of(item), "detail_path": item.get("detailPath"),
            "name": product_list.first(item, product_list.NAME_KEYS),
            "image": product_list.image_of(item), "details": answer.get("data", answer)}
        self.details.set(key, found)
        return found

    async def sender(self, url, address, renew=False):
        """The headers for asking the site directly.

        Learning them takes seconds, so they are kept for hours. When they get
        older they are renewed in the background, while requests go on.
        """
        self.sender_lock = self.sender_lock or asyncio.Lock()
        key = self.key("sender", url, site_of(address))
        saved = self.senders.get(key)
        age = time.monotonic() - saved["learned"] if saved else None
        if saved and not renew:
            if age > REFRESH_SECONDS and (self.renewal is None or self.renewal.done()):
                self.renewal = asyncio.ensure_future(self.renew_quietly(url, address))
            return saved
        async with self.sender_lock:
            newer = self.senders.get(key)  # Another request may just have done it.
            if newer and newer is not saved:
                return newer
            fresh = {**await self.learn_headers(url, address), "learned": time.monotonic()}
            self.senders.set(key, fresh)
            return fresh

    async def renew_quietly(self, url, address):
        with contextlib.suppress(BrowserError, PlaywrightError):
            await self.sender(url, address, renew=True)

    async def open_product(self, url, words, product, se=None, ep=None):
        """Search, click the product with this id, and choose its episode."""
        key = self.key("open_product", url, product["id"], se, ep)
        answer = self.popups.get(key)
        if answer:
            return answer
        answer = await self.another_episode(url, product, se, ep) if se is not None else None
        if answer is None:
            async with self.search(url, words, product["id"]) as visit:
                await self.click_product(visit, product)
                if se is not None:
                    await self.choose_episode(visit, se, ep)
                answer = await self.popup_of(visit, product)
                if se is not None and answer["popup"] and visit.generation is not None:
                    await self.keep(visit, product["id"])
        if answer["popup"]:
            self.popups.set(key, answer)
        return answer

    @staticmethod
    async def popup_of(visit, product):
        page = await visit.read()
        # Of every kind of request about this product, the newest answer.
        newest = {}
        for call in visit.network:
            if product["id"] in call["url"] or BrowserManager.is_about(call, product["id"]):
                newest[urlsplit(call["url"]).path] = call
        calls = [{k: v for k, v in c.items() if k != "sent"} for c in newest.values()]
        return {"url": page["url"], "network_count": len(calls), "network": calls,
                "popup": page["popup"]}

    @staticmethod
    def is_about(call, product_id):
        item = product_list.one_product(call["response"])
        return item is not None and product_list.id_of(item) == product_id

    async def click_product(self, visit, product):
        """Names are not unique, so check the id of what opened, and else try the next."""
        def opened():
            return [c for c in visit.calls() if product_list.one_product(c["response"])]

        place, again = 0, False
        for _ in range(6):
            # On a slow moment the cards come a little after the page.
            for _ in range(20):
                page = await visit.close_notice(await visit.read())
                cards = product_list.cards_of(page, product["name"])
                if cards:
                    break
                await asyncio.sleep(0.25)
            if place >= len(cards):
                break
            await visit.click(cards[place]["id"], until=opened)
            if not opened():
                await visit.settle(quiet=2, limit=5, until=opened)
            if any(self.is_about(c, product["id"]) for c in opened()):
                return
            # No answer at all: the site was slow, so try the same card once more.
            again = not opened() and not again
            place += not again
            await visit.page.goto(visit.url, wait_until="domcontentloaded", timeout=30000)
            await visit.settle()
        raise BrowserError("The site's search does not show this product, so it cannot be "
                           "clicked. The product API can still show its details.", 404)

    @staticmethod
    async def choose_episode(visit, se, ep):
        def chosen():
            """Whether the newest request for an episode is for this one, and answered."""
            for call in reversed(visit.network):
                sent = dict(parse_qsl(urlsplit(call["url"]).query))
                if {"se", "ep"} <= sent.keys():
                    return (sent["se"], sent["ep"]) == (str(se), str(ep)) \
                        and bool(call["response"] or call.get("note"))
            return False

        page = await visit.read()
        shown = next((e["text"] for e in page["elements"] if e.get("in_popup")
                      and re.fullmatch(r"Season \d+", e["text"])), None)
        if shown and shown != f"Season {se}":
            await visit.click(shown)
            await visit.click(f"Season {se}", until=chosen)
        if not chosen():
            await visit.click(str(ep), until=chosen)
        if not chosen():
            raise BrowserError("The site did not open this episode. Try again.", 502)

    async def learn_headers(self, url, address):
        """What the site's own page sends along to the place at this address."""
        def sent(visit):
            return next((h for u, h in visit.sent_headers.items()
                         if same_site(u, address) and "cookie" not in h), None)

        async with self.visit(url, "") as visit:
            await visit.settle(quiet=10, limit=10, until=lambda: sent(visit))
            headers = sent(visit)
            if headers is None:
                raise BrowserError("The site did not load well enough. Try again.", 502)
            return {
                "headers": {k: v for k, v in headers.items()
                            if k.lower() not in ("content-length", "content-type", "host")},
                "cookies": await visit.page.context.storage_state(),
            }

    async def learn(self, url, clicks, token):
        """Open the page once to see which request brings the products."""
        def found(visit):
            return product_list.pick_call(visit.calls()) and not visit.reading

        async with self.visit(url, token, until=None if clicks else found) as visit:
            await visit.do(clicks)
            call = product_list.pick_call(visit.calls())
            if call is None and not product_list.shows_no_products(visit.calls()):
                await visit.settle(quiet=3, limit=4, until=lambda: found(visit))
                call = product_list.pick_call(visit.calls()) or product_list.pick_call(visit.network)
            if call is None:
                return None
            # The cards appear just after the data.
            name = product_list.first(product_list.products_in(call)[0], product_list.NAME_KEYS)
            for _ in range(40):
                page = await visit.read()
                if visit.find(page, name):
                    break
                await asyncio.sleep(0.05)
            links = []
            product_list.tidy(product_list.products_in(call), page, url, clicks, links)
            headers = {
                k: v for k, v in visit.sent_headers.get(call["url"], {}).items()
                if k.lower() not in ("content-length", "host", "cookie")}
            return {
                "call": call, "page": page, "links": links, "headers": headers,
                "cookies": await visit.page.context.storage_state(),
            }

    async def ask(self, recipe, number, url, token):
        """Ask the site for its product list, the way its own page asks."""
        call = recipe["call"]
        address, sent = call["url"], call["sent"]
        if number > 1:
            address, sent = product_list.for_page(address, sent, number)
        if not await url_allowed(address):
            raise BrowserError("The list is at an address that is not allowed.", 403)
        headers = dict(recipe["headers"])
        if token and same_site(address, url):
            headers["authorization"] = f"Bearer {token}"
        await self.launch()
        client = await self.playwright.request.new_context(storage_state=recipe["cookies"])
        try:
            answer = await client.fetch(
                address, method=call["method"], headers=headers,
                data=product_list.request_body(sent), max_redirects=0, timeout=20000)
            if not answer.ok:
                raise BrowserError(f"The site answered {answer.status} for page {number}.",
                                   404 if answer.status == 404 else 502)
            data = hide_login_secrets(parse_body(await answer.text()))
        finally:
            await client.dispose()
        return hide_file_links(data) if downloads_blocked(url) else data


manager = BrowserManager()
