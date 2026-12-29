"""Which vehicle a page shows (storefront.py), selecting one (UpdaterV2._select) and what get_page keeps.
No browser, network or database. The pages in fixtures/ and SELECT_OK are the site's own answers for one
vehicle, GM's 2026 Sierra 1500 SLE 5.3L V8, saved 2026-12-28."""
import contextlib
import os

import pytest
from fake_site import GM

import scraper_v2
import storefront
from scraper_v2 import SelectionFailed, UnrecognisedPage, UpdaterV2, VehicleGone, WrongVehicle
from utils.CachedParser import CachedParser
from utils.Exceptions import Browser403Error, Browser429Error, SiteUnavailableError
from writer import Target

FIX = os.path.join(os.path.dirname(__file__), "fixtures")
SLE = Target(1, 1, "2026", "gmc", "sierra-1500", "sle", "5-3l-v8-gas", None)
SHOWN = "2026 GMC Sierra 1500 SLE 5.3L V8 - Gas"
SELECT_OK = (
    '{"message":"Vehicle selected successfully.","redirect":"","redirect_url":null,"status":"success","vehicle":'
    '{"base_vehicle_id":"182482","car_confirmed":null,"engine":"5-3l-v8-gas","engine_base_id":null,"fuel_id":null,'
    '"has_accessories":false,"has_parts":false,"hash":"f6d55b27e1fd9b5f3d7fb4af37d4408d","id":null,"make":"gmc",'
    '"model":"sierra-1500","rp_car_id":"9b93bb47989ad072d357a37c33bc81ae","saved_date":null,"submodel_id":null,'
    '"trim":"sle","ui_engine":"5.3L V8 - Gas","ui_make":"GMC","ui_model":"Sierra 1500","ui_trim":"SLE",'
    '"ui_year":2026,"vin":"","year":2026}}')
NOT_A_VEHICLE = "<!DOCTYPE html><html><head><title>GM Parts</title></head><body>…</body></html>"  # status 200


def fixture(name):
    return open(os.path.join(FIX, name), encoding="utf-8", errors="ignore").read()


def selected(body, t=SLE):
    return storefront.selected(body, t.year, t.make, t.model, t.trim, t.engine)


# ── what a page shows ─────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("page,shown", [
    ("parts_page_selected.html", SHOWN),
    ("category_page_selected.html", SHOWN),
    ("parts_page_unselected.html", "2026 GMC Sierra 1500"),  # nothing selected: the whole model's parts
    ("no_parts_page.html", "2027 GMC Sierra 1500 AT4 3.0L L6 - Diesel"),
    ("maintenance_page.html", ""),
])
def test_the_vehicle_a_page_shows(page, shown):
    assert storefront.shown_vehicle(fixture(page)) == shown


def test_the_select_answer_says_what_the_vehicles_pages_will_show():
    assert selected(SELECT_OK) == SHOWN
    assert storefront.same_vehicle(selected(SELECT_OK), storefront.shown_vehicle(fixture("parts_page_selected.html")))
    assert not storefront.same_vehicle(SHOWN, storefront.shown_vehicle(fixture("parts_page_unselected.html")))


@pytest.mark.parametrize("body", [
    NOT_A_VEHICLE,  # a trim or engine the site doesn't have
    SELECT_OK.replace('"status":"success"', '"status":"error"'),
    SELECT_OK.replace('"trim":"sle"', '"trim":"slt"'),  # it selected something else
    SELECT_OK.replace('"ui_trim":"SLE"', '"ui_trim":""'),  # nothing to compare its pages with
    '{"status":"success"}', "[]", "",
])
def test_any_other_answer_is_not_a_selection(body):
    assert selected(body) is None


def test_addresses():
    assert storefront.model_url(GM, "2026", "gmc", "sierra-1500") == GM + "/v/2026/gmc/sierra-1500"
    parts = storefront.parts_url(GM, "2026", "gmc", "sierra-1500")
    assert parts == GM + "/v/2026/gmc/sierra-1500/auto-parts"
    assert storefront.uncached(parts).startswith(parts + "?_=") and storefront.uncached(parts) != parts
    assert storefront.page_key(parts, "sle", "5-3l-v8-gas") == parts + "#sle--5-3l-v8-gas"
    assert storefront.select_form("2026", "gmc", "sierra-1500", "sle", "5-3l-v8-gas") == {
        "year": "2026", "make": "gmc", "model": "sierra-1500", "trim": "sle", "engine": "5-3l-v8-gas",
        "page": "oem-catalog", "path": "/v/2026/gmc/sierra-1500"}


# ── selecting a vehicle ───────────────────────────────────────────────────────────────────────


class Permit:
    def __init__(self, statuses):
        self.statuses = statuses

    def set_status(self, status):
        self.statuses.append(status)


class Auth:
    def __init__(self):
        self.statuses = []

    @contextlib.contextmanager
    def acquire(self, _domain):
        yield Permit(self.statuses)


class Page:
    """The tab: on the site, with a CSRF token, answering select requests from `answers` in turn."""

    def __init__(self, answers, tokens=("token",), url=GM + "/oem-parts/gm-control-valve-12745931"):
        self.answers, self.tokens, self.url = list(answers), list(tokens), url
        self.posts = []

    def inner_text(self, _selector):
        return '[{"ui": "GMC", "url": "gmc"}]'

    def evaluate(self, js, arg=None):
        if js == storefront.CSRF_JS:
            return self.tokens.pop(0) if len(self.tokens) > 1 else self.tokens[0]
        assert js == storefront.SELECT_JS
        self.posts.append(arg)
        return self.answers.pop(0)


def answer(status, body=""):
    return {"status": status, "body": body}


MAKES = GM + "/ajax/vehicle-picker/makes/all"


def selector(monkeypatch, answers, listed=None, picker_open=True, **page):
    """An UpdaterV2 on a Page, in a session that has opened the picker unless told otherwise; the site's
    picker lists `listed` as the trim's engines."""
    u = object.__new__(UpdaterV2)
    u.base_url = GM
    u.parser = CachedParser(GM)
    u.request_auth = Auth()
    u._picker_open = picker_open
    u._page = Page(answers, **page)
    u.navigated, u.slept, u.picker_asked = [], [], []
    u._navigate_retrying = lambda url: u.navigated.append(url)
    monkeypatch.setattr(scraper_v2.time, "sleep", u.slept.append)

    class Picker:
        def __init__(self, *_a, **_k):
            pass

        def _build_params(self, *args):
            return args

        def _fetch_options(self, params, page=None):
            u.picker_asked.append(params)
            return listed
    monkeypatch.setattr(scraper_v2, "RecentTreeBuilder", Picker)
    return u


def test_selecting_a_vehicle_posts_it_as_the_sites_picker_does(monkeypatch):
    u = selector(monkeypatch, [answer(200, SELECT_OK)])
    assert u._select(SLE) == SHOWN
    path, form, token = u._page.posts[0]
    assert path == "/ajax/vehicle-picker/select" and token == "token"
    assert form["trim"] == "sle" and form["engine"] == "5-3l-v8-gas" and form["path"] == "/v/2026/gmc/sierra-1500"
    assert u.request_auth.statuses == [200] and u.navigated == [] and u.picker_asked == []


def test_a_vehicle_the_picker_no_longer_lists_is_gone(monkeypatch):
    u = selector(monkeypatch, [answer(200, NOT_A_VEHICLE)], listed=[{"ui": "6.2L V8 - Gas", "url": "6-2l-v8-gas"}])
    with pytest.raises(VehicleGone):
        u._select(SLE)
    assert u.picker_asked == [("engine", "2026", "gmc", "sierra-1500", "sle")]


def test_a_trim_the_picker_no_longer_has_is_gone(monkeypatch):
    u = selector(monkeypatch, [answer(200, NOT_A_VEHICLE)], listed=[])
    with pytest.raises(VehicleGone):
        u._select(SLE)


def test_a_listed_vehicle_that_would_not_select_fails_and_is_not_gone(monkeypatch):
    u = selector(monkeypatch, [answer(200, NOT_A_VEHICLE)], listed=[{"ui": "5.3L V8 - Gas", "url": "5-3l-v8-gas"}])
    with pytest.raises(SelectionFailed, match="the picker lists the vehicle"):
        u._select(SLE)


def test_a_picker_that_answers_nonsense_decides_nothing(monkeypatch):
    u = selector(monkeypatch, [answer(200, NOT_A_VEHICLE)], listed={"error": "x"})
    with pytest.raises(SelectionFailed, match="the vehicle picker answered"):
        u._select(SLE)


def test_a_new_session_opens_the_picker_before_its_first_selection(monkeypatch):
    # Volvo, BMW, Mercedes and Subaru answered the selection 403 without it (2026-12-28).
    u = selector(monkeypatch, [answer(200, SELECT_OK), answer(200, SELECT_OK)], picker_open=False)
    assert u._select(SLE) == SHOWN and u.navigated == [MAKES, GM]
    assert u._select(SLE) == SHOWN and u.navigated == [MAKES, GM]  # once a session


def test_opening_the_picker_returns_the_sites_makes(monkeypatch):
    u = selector(monkeypatch, [], picker_open=False)
    assert u._open_picker() == '[{"ui": "GMC", "url": "gmc"}]' and u._picker_open


def test_a_refused_selection_opens_the_picker_again_once(monkeypatch):
    # An expired token or session (Laravel answers 419), or a picker the session may no longer use (403).
    for refusal in (419, 403):
        u = selector(monkeypatch, [answer(refusal, "Page Expired"), answer(200, SELECT_OK)], tokens=("old", "new"))
        assert u._select(SLE) == SHOWN
        assert u.navigated == [MAKES, GM] and [post[2] for post in u._page.posts] == ["old", "new"]


def test_a_selection_refused_twice_fails_the_vehicle(monkeypatch):
    u = selector(monkeypatch, [answer(419, "Page Expired"), answer(419, "Page Expired")])
    with pytest.raises(SelectionFailed, match="HTTP 419"):
        u._select(SLE)
    assert u.navigated == [MAKES, GM] and u.picker_asked == []  # never asked whether it is gone


def test_a_row_without_a_trim_or_engine_fails_and_is_never_called_gone(monkeypatch):
    for trim, engine in ((None, "5-3l-v8-gas"), ("sle", None), ("", "")):
        u = selector(monkeypatch, [])
        with pytest.raises(SelectionFailed, match="no trim or engine"):
            u._select(Target(1, 1, "2026", "gmc", "sierra-1500", trim, engine, None))
        assert u._page.posts == [] and u.picker_asked == []


def test_a_flaky_select_request_is_retried_like_a_flaky_page(monkeypatch):
    u = selector(monkeypatch, [answer(0, "TypeError: Failed to fetch"), answer(502), answer(200, SELECT_OK)])
    assert u._select(SLE) == SHOWN
    assert u.slept == list(scraper_v2.FETCH_RETRY_WAITS_S)


CHALLENGE = '<!DOCTYPE html><html lang="en-US"><head><title>Just a moment...</title></head><body></body></html>'


def test_a_challenged_selection_is_tried_again_and_goes_through(monkeypatch):
    # Dev mazda run, 2026-12-29: one selection answered Cloudflare's challenge page, the next vehicle's
    # went through. The first refusal opens the picker again; after that it is a flaky request.
    u = selector(monkeypatch, [answer(403, CHALLENGE), answer(403, CHALLENGE), answer(200, SELECT_OK)])
    assert u._select(SLE) == SHOWN
    assert u.navigated == [MAKES, GM] and u.slept == list(scraper_v2.FETCH_RETRY_WAITS_S[:1])


def test_a_challenge_that_does_not_clear_is_the_sites_trouble_not_the_vehicles(monkeypatch):
    u = selector(monkeypatch, [answer(403, CHALLENGE)] * 4)
    with pytest.raises(SiteUnavailableError, match="Just a moment"):
        u._select(SLE)
    assert u.slept == list(scraper_v2.FETCH_RETRY_WAITS_S) and u.picker_asked == []


def test_a_select_request_that_keeps_failing_is_the_sites_trouble_not_the_vehicles(monkeypatch):
    for status in (502, 0):  # a server error, or no answer at all
        u = selector(monkeypatch, [answer(status)] * 3)
        with pytest.raises(SiteUnavailableError, match=f"HTTP {status}"):
            u._select(SLE)
        assert u.slept == list(scraper_v2.FETCH_RETRY_WAITS_S)


def test_a_plain_refusal_page_fails_the_vehicle_and_is_not_raised_as_a_block(monkeypatch):
    # check_page reads "403 Forbidden" in a title as a block and raises: that would cost a site check a
    # vehicle. Cloudflare's own block page is caught before it (the next test).
    forbidden = answer(403, "<html><head><title>403 Forbidden</title></head><body><h1>403 Forbidden</h1></body></html>")
    u = selector(monkeypatch, [forbidden, forbidden])
    with pytest.raises(SelectionFailed, match="HTTP 403"):
        u._select(SLE)
    assert u.slept == []


def test_a_block_or_a_429_on_the_select_request_is_the_runs_not_the_vehicles(monkeypatch):
    blocked = selector(monkeypatch, [answer(403, "<title>Attention Required! | Cloudflare</title>")])
    with pytest.raises(Browser403Error):
        blocked._select(SLE)
    with pytest.raises(Browser429Error):
        selector(monkeypatch, [answer(429)])._select(SLE)


def test_the_token_comes_from_the_homepage_when_the_tab_is_elsewhere(monkeypatch):
    u = selector(monkeypatch, [answer(200, SELECT_OK)], url="about:blank")
    u._navigate_retrying = lambda url: u.navigated.append(url) or setattr(u._page, "url", url)
    assert u._select(SLE) == SHOWN and u.navigated == [GM]


def test_a_site_without_a_csrf_token_is_a_page_we_cannot_read(monkeypatch):
    u = selector(monkeypatch, [], tokens=(None,))
    with pytest.raises(UnrecognisedPage, match="no CSRF token"):
        u._select(SLE)


# ── what get_page keeps ───────────────────────────────────────────────────────────────────────


class WebCache:
    def __init__(self, cached=None):
        self.cached, self.calls = cached, []

    def get(self, url, max_age=None):
        self.calls.append(("get", url))
        return {"content": self.cached, "content_hash": "h"} if self.cached else None

    def store(self, url, content, client_name=None):
        self.calls.append(("store", url, content))

    def delete(self, content_hash):
        self.calls.append(("delete", content_hash))


class Checks:
    def check_cached_page(self, _content):
        return True

    def check_page(self, _content):
        return True


def reader(cached=None, live="live page", final=None):
    u = object.__new__(UpdaterV2)
    u.config_name, u.max_cache_age_s = "gm", None
    u.web_cache, u.parser = WebCache(cached), Checks()
    u.navigated = []
    u._page = type("P", (), {"url": final})()

    def navigate(url):
        u.navigated.append(url)
        u._page.url = final or url
    u._navigate_retrying = navigate
    u._content = lambda: live
    return u


URL = GM + "/v/2026/gmc/sierra-1500/belts-and-cooling--thermostat-and-housing"
KEY = URL + "#sle--5-3l-v8-gas"


def names(vehicle):
    return lambda content, final: None if vehicle in content else WrongVehicle(f"page shows {content!r}")


def test_a_vehicles_page_is_read_and_stored_under_its_own_key():
    u = reader(live="SLE page")
    assert u.get_page(URL, key=KEY, accept=names("SLE")) == "SLE page"
    assert u.navigated == [URL]
    assert u.web_cache.calls == [("get", KEY), ("store", KEY, "SLE page")]


def test_a_cached_copy_that_names_the_vehicle_is_used_without_going_to_the_site():
    u = reader(cached="SLE page, cached")
    assert u.get_page(URL, key=KEY, accept=names("SLE")) == "SLE page, cached"
    assert u.navigated == []


def test_a_cached_copy_that_names_another_vehicle_is_dropped_and_the_page_read_live():
    u = reader(cached="Denali page", live="SLE page")
    assert u.get_page(URL, key=KEY, accept=names("SLE")) == "SLE page"
    assert u.web_cache.calls == [("get", KEY), ("delete", "h"), ("store", KEY, "SLE page")]


def test_a_live_page_that_names_another_vehicle_is_raised_and_never_cached():
    u = reader(live="2026 GMC Sierra 1500")  # no trim or engine: the session has nothing selected
    with pytest.raises(WrongVehicle):
        u.get_page(URL, key=KEY, accept=names("SLE"))
    assert u.web_cache.calls == [("get", KEY)]


def test_accept_is_told_where_the_read_ended_up():
    seen = []
    u = reader(final=GM + "/v/2026/gmc/sierra-1500/auto-parts")
    u.get_page(URL, key=KEY, accept=lambda content, final: seen.append(final))
    assert seen == [GM + "/v/2026/gmc/sierra-1500/auto-parts"]
