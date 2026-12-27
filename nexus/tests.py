import asyncio
import base64
import json
import tempfile
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase, override_settings

from playwright.async_api import Error as PlaywrightError

from . import browser, logins, product_list
from .browser import (
    SIGN_IN, BrowserManager, Memory, Visit, downloads_blocked, hide_file_links, hide_login_secrets, is_download_button, same_site, url_allowed,
)
from .browser_views import ProductSerializer, manager, with_search


class BrowserRuleTests(SimpleTestCase):
    def test_private_addresses_are_refused(self):
        for url in ("http://127.0.0.1:22/", "http://192.168.1.1/", "http://169.254.169.254/",
                    "http://[::1]/", "file:///etc/passwd", "nonsense"):
            self.assertFalse(asyncio.run(url_allowed(url)), url)
        self.assertTrue(asyncio.run(url_allowed("http://127.0.0.1:8020/")))

    def test_download_buttons_blocked_only_on_listed_sites(self):
        self.assertTrue(downloads_blocked("https://videodownloader.site/?q=x"))
        self.assertTrue(downloads_blocked("http://127.0.0.1:8020/"))
        self.assertFalse(downloads_blocked("https://xn--ador-yva.com/"))
        for text in ("Download", "From S1-S4 Drama Download", "720P"):
            self.assertTrue(is_download_button(text), text)
        for text in ("Downloaders", "Download App", "Search", "Season 1", "Episode 1"):
            self.assertFalse(is_download_button(text), text)

    def test_card_button_opens_popup_but_file_buttons_stay_blocked(self):
        self.assertFalse(is_download_button("From S1-S4 Drama Download", popup_open=False))
        self.assertTrue(is_download_button("720P MP4", popup_open=False))
        self.assertTrue(is_download_button("Download", popup_open=True))

    def test_file_links_are_hidden(self):
        self.assertEqual(
            hide_file_links({"a": ["https://x.com/f.mp4?sign=1", "https://x.com/f.jpg"], "n": 1}),
            {"a": ["[file link hidden]", "https://x.com/f.jpg"], "n": 1},
        )

    def test_file_answers_keep_sizes_but_no_links_or_keys(self):
        answer = {"resolution": 720, "size": "5", "url": "https://x.com/a?k=1", "signCookie": "z"}
        self.assertEqual(hide_file_links(answer, every_link=True), {
            "resolution": 720, "size": "5",
            "url": "[file link hidden]", "signCookie": "[file link hidden]",
        })

    def test_token_belongs_to_one_site(self):
        self.assertTrue(same_site("https://a.com/api", "https://a.com/shop"))
        for url in ("https://b.com/", "http://a.com/", "https://a.com:8443/", "https://a.com.b.com/"):
            self.assertFalse(same_site(url, "https://a.com/shop"), url)

    def test_run_refuses_bad_data(self):
        for data in ({"url": "https://x.com", "clicks": [True]},
                     {"url": "https://x.com", "clicks": [""]},
                     {"url": "https://x.com", "clicks": [{"typo": "x"}]},
                     {"url": "https://x.com", "bearer_token": "two words"}):
            response = self.client.post(
                "/api/nexus/run/", data, content_type="application/json"
            )
            self.assertEqual(response.status_code, 400, data)


class ProductListTests(SimpleTestCase):
    def call(self, items, **extra):
        return {"step": 1, "url": "https://a.com/api/products?page=1",
                "response": {"items": items, "total": 30, "hasMore": True}, **extra}

    def item(self, number):
        return {"id": f"p{number}", "name": f"Shirt {number}", "image": "/a.jpg", "note": None}

    def test_products_are_picked_and_banners_are_not(self):
        banners = {"step": 1, "url": "https://a.com/api/config", "response": {
            "slides": [{"id": n, "title": "Sale", "image": "/b.jpg"} for n in range(9)]}}
        call = self.call([self.item(1)])
        self.assertIs(product_list.pick_call([banners, call]), call)
        self.assertIsNone(product_list.pick_call([banners]))

    def test_tidy_gives_link_also_for_other_pages(self):
        page = {"url": "https://a.com/shop", "elements": [
            {"type": "link", "text": "Shirt 1", "href": "https://a.com/product/p1"}]}
        links = []
        shirt = product_list.tidy([self.item(1)], page, page["url"], [], links)[0]
        self.assertEqual(shirt["image"], "https://a.com/a.jpg")
        self.assertEqual(shirt["details"], {"id": "p1", "image": "/a.jpg"})
        other = product_list.tidy([self.item(2)], page, page["url"], [], links)[0]
        self.assertEqual(other["open_details"],
                         {"url": "https://a.com/product/p2", "filter": "p2"})

    def test_one_product_is_found_in_its_answer(self):
        item = self.item(1)
        self.assertIs(product_list.one_product({"data": {"subject": item, "stars": []}}), item)
        self.assertIsNone(product_list.one_product({"data": {"subject": None}}))

    def test_exact_card_comes_first(self):
        page = {"elements": [
            {"id": 1, "type": "clickable", "text": "MOVIE Hope: Again 2020-01-01"},
            {"id": 2, "type": "clickable", "text": "MOVIE Hope 2019-01-01 Drama"},
            {"id": 3, "type": "button", "text": "Request Hope"},
            {"id": 4, "type": "clickable", "text": "Other"}]}
        self.assertEqual([c["id"] for c in product_list.cards_named(page, "Hope")], [2, 1])

    def test_product_refuses_bad_data(self):
        for bad in ("", "subjectId=a/b", "subjectId=27&ep=2", "subjectId=27&se=-1"):
            self.assertEqual(self.client.get(f"/api/nexus/product/?{bad}").status_code, 400, bad)

    def test_season_and_episode_are_picked(self):
        details = {"resource": {"seasons": [{"se": 2, "maxEp": 13, "resolutions": [
            {"resolution": 480, "epNum": 13}, {"resolution": 720, "epNum": 10}]}]}}
        pick = product_list.pick_episode
        self.assertEqual(pick(details, 2)["season_qualities"], [480, 720])
        self.assertEqual(pick(details, 2, 12),
                         {"season": 2, "episodes": 13, "episode": 12, "season_qualities": [480, 720]})
        self.assertIsNone(pick(details, 3))
        self.assertIsNone(pick(details, 2, 14))
        self.assertIsNone(pick({}, 1))

    def test_next_page_request(self):
        self.assertEqual(
            product_list.for_page("https://a.com/x?page=1&q=b", None, 2),
            ("https://a.com/x?page=2&q=b", None))
        self.assertEqual(
            product_list.for_page("https://a.com/x", {"page": "1"}, 2),
            ("https://a.com/x", {"page": "2"}))

    def test_total_is_found_in_nested_answers(self):
        answer = {"data": {"pager": {"totalCount": 193, "hasMore": True}}}
        self.assertEqual(product_list.paging_value(answer, product_list.TOTAL_KEYS), 193)

    def test_empty_product_list_is_recognised(self):
        self.assertTrue(product_list.shows_no_products([self.call([])]))
        self.assertFalse(product_list.shows_no_products([self.call([self.item(1)])]))


class SearchTests(SimpleTestCase):
    def test_search_words_go_into_the_url(self):
        self.assertEqual(with_search("https://a.com", "the hope"), "https://a.com/?q=the+hope")
        self.assertEqual(with_search("https://a.com/shop?x=1&q=old", "new"),
                         "https://a.com/shop?x=1&q=new")
        self.assertEqual(with_search("https://a.com/?q=old", " "), "https://a.com/?q=old")

    def test_seasons_are_left_out_of_the_search(self):
        for name, words in (("From S1-S4", "From"), ("Breaking Bad S5", "Breaking Bad"),
                            ("Avatar", "Avatar"), ("Miss S", "Miss S"), ("S1", "S1")):
            self.assertEqual(product_list.search_words(name), words)


class ClickProductTests(SimpleTestCase):
    def open(self, answers):
        """The cards that were clicked, when each click brings the next answer."""
        page = {"elements": [{"id": i, "type": "clickable", "text": "Hope"} for i in (1, 2)]}
        visit = mock.MagicMock(url="https://a.com")
        visit.read = visit.settle = visit.page.goto = mock.AsyncMock()
        visit.click = mock.AsyncMock()
        visit.close_notice = mock.AsyncMock(return_value=page)
        visit.calls = lambda: answers[visit.click.await_count - 1]
        asyncio.run(manager.click_product(visit, {"id": "27", "name": "Hope"}))
        return [c.args[0] for c in visit.click.await_args_list]

    def answer(self, number):
        return [{"response": {"data": {"subject": {
            "subjectId": number, "title": "Hope", "cover": {"url": "https://a.com/x.jpg"}}}}}]

    def test_another_product_with_the_same_name_is_skipped(self):
        self.assertEqual(self.open([self.answer("5"), self.answer("27")]), [1, 2])

    def test_a_slow_answer_is_tried_again_on_the_same_card(self):
        self.assertEqual(self.open([[], self.answer("27")]), [1, 1])

    def test_a_card_that_never_answers_is_passed(self):
        self.assertEqual(self.open([[], [], self.answer("27")]), [1, 1, 2])


class ReadyPageTests(SimpleTestCase):
    def used(self, **changes):
        """Whether the ready page is used for a search."""
        browsers = BrowserManager()
        visit = mock.MagicMock(url="https://a.com/?q=a", generation=0, made=browser.time.monotonic())
        visit.type = mock.AsyncMock(side_effect=changes.pop("error", None))
        for name, value in changes.items():
            setattr(visit, name, value)
        return asyncio.run(browsers.typed(visit, "https://a.com/?q=hope", "hope", "27"))

    def test_only_a_good_ready_page_is_used(self):
        self.assertTrue(self.used())
        self.assertFalse(self.used(url="https://b.com"))
        self.assertFalse(self.used(generation=-1))  # From before a new login.
        self.assertFalse(self.used(made=browser.time.monotonic() - browser.READY_SECONDS - 1))
        self.assertFalse(self.used(error=PlaywrightError("The browser is gone")))


class NextEpisodeTests(SimpleTestCase):
    def next(self, product_id="27", generation=0, error=None):
        """The answer from the open page, and whether that page is still kept."""
        browsers = BrowserManager()
        visit = mock.MagicMock(url="https://a.com", generation=generation, made=browser.time.monotonic())
        visit.page.context.close = mock.AsyncMock()

        async def work():
            browsers.free = asyncio.Semaphore(1)
            browsers.series = ("27", visit)
            with mock.patch.object(browsers, "choose_episode", mock.AsyncMock(side_effect=error)), \
                    mock.patch.object(browsers, "popup_of", mock.AsyncMock(return_value={"popup": "P"})):
                return await browsers.another_episode("https://a.com", {"id": product_id}, 1, 2)
        return asyncio.run(work()), browsers.series is not None

    def test_the_open_page_is_used_for_the_same_series_only(self):
        self.assertEqual(self.next(), ({"popup": "P"}, True))
        self.assertEqual(self.next(product_id="5"), (None, True))

    def test_a_bad_page_is_closed_and_not_used(self):
        self.assertEqual(self.next(generation=-1), (None, False))
        self.assertEqual(self.next(error=PlaywrightError("gone")), (None, False))


class OtherWordsTests(SimpleTestCase):
    def test_a_search_is_reused_for_other_words(self):
        swap = product_list.for_words
        self.assertEqual(swap("https://a.com/s", {"keyword": "love", "page": 1}, "love", "hope"),
                         ("https://a.com/s", {"keyword": "hope", "page": 1}))
        self.assertEqual(swap("https://a.com/s?k=love&n=9", None, "love", "the hope"),
                         ("https://a.com/s?k=the+hope&n=9", None))
        self.assertIsNone(swap("https://a.com/s?n=9", {"page": 1}, "love", "hope"))

    def test_details_only_does_not_open_the_popup(self):
        product = {"id": "27", "detail_path": "a", "name": "N", "image": None, "details": {"x": 1}}
        with mock.patch.object(manager, "with_login", lambda url, work: work()), \
                mock.patch.object(manager, "run", lambda c: (asyncio.run(c), {})), \
                mock.patch.object(manager, "product", mock.AsyncMock(return_value=product)), \
                mock.patch.object(manager, "open_product", mock.AsyncMock()) as clicked:
            answer = self.client.get("/api/nexus/product/?subjectId=27&details_only=true").json()
        self.assertEqual((answer["details"], "popup" in answer, clicked.await_count), ({"x": 1}, False, 0))


class FindTests(SimpleTestCase):
    def test_a_card_per_season_is_found_after_the_full_name(self):
        page = {"elements": [
            {"id": i, "type": "clickable", "text": text}
            for i, text in enumerate(("From 2020", "From S1-S4 2022", "Other"))]}
        self.assertEqual([c["id"] for c in product_list.cards_of(page, "From S1-S4")], [1, 0])
        page["elements"][1]["text"] = "From S2 2022"
        self.assertEqual([c["id"] for c in product_list.cards_of(page, "From S1-S4")], [0, 1])

    def test_whole_text_wins_over_part(self):
        page = {"elements": [{"id": 1, "text": "Women"}, {"id": 2, "text": "Men"}]}
        self.assertEqual(Visit.find(page, "men")["id"], 2)
        self.assertEqual(Visit.find(page, "wom")["id"], 1)
        self.assertIsNone(Visit.find(page, "Kids"))

    def test_memory_forgets(self):
        memory = Memory(seconds=60, limit=1)
        memory.set("a", 1)
        memory.set("b", 2)
        self.assertEqual((memory.get("a"), memory.get("b")), (None, 2))
        memory.seconds = -1
        self.assertIsNone(memory.get("b"))


class RouteTests(SimpleTestCase):
    def test_only_browser_apis_are_left(self):
        for path in ("products", "run", "open", "login"):
            self.assertEqual(self.client.get(f"/api/nexus/{path}/").status_code, 405)
        for path in ("ping/", "echo/", "search/", "practice/", "browser/run/", "nexus/product-page/"):
            self.assertEqual(self.client.get(f"/api/{path}").status_code, 404)


class LoginTests(SimpleTestCase):
    def test_secrets_are_hidden_but_data_is_not(self):
        answer = {"accessToken": "abc", "user": {"name": "Ada", "refresh_token": "x"},
                  "nextPageToken": "2", "tokens": 5}
        self.assertEqual(hide_login_secrets(answer), {
            "accessToken": "[login secret hidden]",
            "user": {"name": "Ada", "refresh_token": "[login secret hidden]"},
            "nextPageToken": "2", "tokens": 5})

    def test_google_login_is_not_copied(self):
        state = {"cookies": [{"domain": ".google.com"}, {"domain": "accounts.google.co.uk"},
                             {"domain": "shop.com"}, {"domain": "notgoogle.com"}],
                 "origins": [{"origin": "https://accounts.google.com"},
                             {"origin": "https://shop.com"}]}
        kept = logins.only_website(state)
        self.assertEqual([c["domain"] for c in kept["cookies"]], ["shop.com", "notgoogle.com"])
        self.assertEqual(kept["origins"], [{"origin": "https://shop.com"}])

    def test_only_the_site_itself_is_sent(self):
        state = {"cookies": [{"domain": d} for d in (
                     "shop.com", ".shop.com", "api.shop.com", "ads.net", "notshop.com")],
                 "origins": [{"origin": "https://shop.com"}, {"origin": "https://ads.net"}]}
        kept = logins.only_site(state, "https://www.shop.com/x")
        self.assertEqual([c["domain"] for c in kept["cookies"]],
                         ["shop.com", ".shop.com", "api.shop.com"])
        self.assertEqual(kept["origins"], [{"origin": "https://shop.com"}])

    def test_expiry_is_read_from_the_token(self):
        part = base64.urlsafe_b64encode(json.dumps({"exp": 1800000000}).encode()).decode().strip("=")
        state = {"cookies": [{"domain": "a.com", "name": "auth_token",
                              "value": f"eyJhbGciOiJ9.{part}.sig"}], "origins": []}
        with mock.patch.object(logins, "load", return_value=state):
            self.assertEqual(logins.expires("https://a.com"), "2027-01-15")
        with mock.patch.object(logins, "load", return_value=None):
            self.assertIsNone(logins.expires("https://a.com"))

    def test_server_and_key_come_from_env_file(self):
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(logins, "ENV_FILE", Path(folder) / ".env"):
            self.assertIsNone(logins.server())
            logins.ENV_FILE.write_text("# note\nNEXUS_SERVER=https://a.com\nNEXUS_API_KEY=k1\n")
            self.assertEqual(logins.server(), {"address": "https://a.com", "key": "k1"})
            logins.ENV_FILE.write_text("NEXUS_SERVER=http://a.com\nNEXUS_API_KEY=k1\n")
            self.assertIsNone(logins.server())

    def test_receive_needs_a_login(self):
        for data in ({"action": "receive"}, {"action": "receive", "login": "x"}):
            self.assertEqual(self.client.post(
                "/api/nexus/login/", data, content_type="application/json").status_code, 400)

    def test_each_site_has_its_own_folder(self):
        self.assertNotEqual(logins.site_folder("https://a.com"), logins.site_folder("https://b.com"))
        for url in ("https://../x", "https://a.com/../../x"):
            self.assertEqual(logins.site_folder(url).parent, logins.FOLDER)

    def test_sign_in_buttons_are_recognised(self):
        for text in ("Log in with Google", "Sign in", "LOGIN"):
            self.assertTrue(SIGN_IN.search(text), text)
        for text in ("Account", "Sign up", "Blogging", "Design inside"):
            self.assertFalse(SIGN_IN.search(text), text)


class AccessKeyTests(SimpleTestCase):
    def send(self, **headers):
        return self.client.post("/api/nexus/run/", {"clicks": [True]},
                                content_type="application/json", headers=headers).status_code

    @override_settings(NEXUS_API_KEY="right", NEXUS_LOCAL=False)
    def test_key_is_needed_on_a_server(self):
        self.assertEqual(self.send(), 403)
        self.assertEqual(self.send(**{"X-API-Key": "wrong"}), 403)
        self.assertEqual(self.send(**{"X-API-Key": "right"}), 400)  # Let in; the data is bad.
        self.assertEqual(self.client.get("/api/docs/").status_code, 200)

    @override_settings(NEXUS_API_KEY="", NEXUS_LOCAL=False)
    def test_server_without_key_refuses_everyone(self):
        self.assertEqual(self.send(), 403)


class ProductInputTests(SimpleTestCase):
    def read(self, **data):
        serializer = ProductSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data

    def test_all_spellings_mean_the_same(self):
        wanted = {"subjectId": "27", "detailPath": "a-b", "se": 2, "ep": 3, "details_only": False}
        self.assertEqual(self.read(subjectId="27", detailPath="a-b", se="2", ep="3"), wanted)
        self.assertEqual(self.read(id="27", detail_path="a-b", season=2, episode=3), wanted)

    def test_film_has_season_zero(self):
        self.assertEqual(self.read(subjectId="27", se="0", ep="0", detailPath=""),
                         {"subjectId": "27", "details_only": False})

    def test_codecs_are_accepted(self):
        self.assertEqual(self.read(**{"subjectId": "27", "supportCodecs[h264]": "1"})["subjectId"], "27")

    def get(self, **clicked):
        product = {"id": "27", "detail_path": "a", "name": "N", "image": None, "details": {"x": 1}}
        with mock.patch.object(manager, "with_login", lambda url, work: work()), \
                mock.patch.object(manager, "run", lambda c: (asyncio.run(c), {})), \
                mock.patch.object(manager, "product", mock.AsyncMock(return_value=product)), \
                mock.patch.object(manager, "open_product", mock.AsyncMock(**clicked)):
            return self.client.get("/api/nexus/product/?subjectId=27")

    def test_everything_comes_in_one_answer(self):
        answer = self.get(return_value={"popup": "P"}).json()
        self.assertEqual((answer["name"], answer["details"], answer["popup"]), ("N", {"x": 1}, "P"))
        self.assertEqual(self.client.post("/api/nexus/product/").status_code, 405)

    def test_details_are_kept_when_the_popup_fails(self):
        for error in (browser.BrowserError("Not shown", 404), browser.PlaywrightTimeout("x"), TimeoutError()):
            answer = self.get(side_effect=error)
            self.assertEqual((answer.status_code, answer.json()["details"], answer.json()["popup"]),
                             (200, {"x": 1}, None))
            self.assertTrue(answer.json()["popup_error"])


class ErrorTests(SimpleTestCase):
    def check(self, answer, status):
        self.assertEqual(answer.status_code, status)
        self.assertIs(answer.json()["success"], False)
        self.assertTrue(answer.json()["error"])

    def test_every_error_is_json(self):
        self.check(self.client.get("/api/nexus/product/"), 400)
        self.check(self.client.get("/api/nexus/nothing/"), 404)
        self.check(self.client.get("/api/nexus/run/"), 405)
        self.check(self.client.post("/api/nexus/run/", "{bad", content_type="application/json"), 400)

    def test_unexpected_error_does_not_crash(self):
        def broken(coroutine):
            coroutine.close()
            raise RuntimeError("secret detail")
        with mock.patch.object(manager, "run", broken), self.assertLogs("nexus", "ERROR"):
            answer = self.client.get("/api/nexus/product/?subjectId=27")
        self.check(answer, 500)
        self.assertNotIn("secret", answer.content.decode())

    def test_slow_site_is_given_up(self):
        with mock.patch.object(browser, "MAX_SECONDS", 0.05), \
                self.assertRaises(browser.BrowserError) as caught:
            BrowserManager().run(asyncio.sleep(5))
        self.assertEqual(caught.exception.status, 504)

    def test_work_is_repeated_once_when_the_browser_stops(self):
        work = mock.AsyncMock(side_effect=[PlaywrightError("Browser has been closed"), "ok"])
        self.assertEqual(asyncio.run(BrowserManager.steady(work)), "ok")
        work = mock.AsyncMock(side_effect=PlaywrightError("something else"))
        with self.assertRaises(PlaywrightError):
            asyncio.run(BrowserManager.steady(work))
        self.assertEqual(work.await_count, 1)
