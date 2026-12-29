"""Which vehicle a page shows (storefront.py), selecting one (UpdaterV2._select) and what get_page keeps.
No browser, network or database. The pages in fixtures/ and SELECT_OK are the site's own answers for one
vehicle, GM's 2026 Sierra 1500 SLE 5.3L V8, saved 2026-12-28."""
import contextlib
import json
import os
from datetime import datetime

import pytest
from bs4 import BeautifulSoup
from fake_site import GM
from playwright.sync_api import Error as PlaywrightError

import scraper_v2
import storefront
from scraper_v2 import (
    DeadlineReached, PageCrashed, SelectionFailed, UnrecognisedPage, UpdaterV2, VehicleGone, WrongVehicle,
)
from utils.CachedParser import CachedParser, without_ad_annotations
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


# What Google's ad script adds to a rendered page, as captured in the heading of a Ford page on 2026-12-29
# (styles and icon paths cut short). In the tile it made the page read "2024 Ford Maverick Ford Parts
# Online XL 2.5L L4 - Electric/Gas" (prod Ford run of that day; that page was rejected, so not stored).
ICON = '<svg viewBox="0 -960 960 960" width="18px"><path d="M168-144q-29.7 0-50.85-21.15Z"></path></svg>'
CHIP = ('<div class="google-anno-skip google-anno-sc" tabindex="0" role="link" aria-label="Ford Parts Online" '
        f'data-google-vignette="false"><span><span>{ICON}</span><span>Ford</span></span><span>Parts Online</span></div>')


def ad_link(word):
    return ('<a href="#" class="google-anno" data-google-vignette="false" style="zoom: initial !important;">'
            f'{ICON}&nbsp;<span class="google-anno-t">{word}</span></a>')


def tile(name, detail):
    return ('<div class="selected-vehicle-info"><div><p class="selected-vehicle-name">' + name + '</p> '
            '<p class="selected-vehicle-detail">' + detail + '</p></div></div>')


@pytest.mark.parametrize("name,detail,shown", [
    (f"2024 {ad_link('Ford')} Maverick {CHIP}", "XL 2.5L L4 - Electric/Gas", "2024 Ford Maverick XL 2.5L L4 - Electric/Gas"),
    ("2024 Ford Maverick", f"XL 2.5L L4 - Electric/Gas {CHIP}", "2024 Ford Maverick XL 2.5L L4 - Electric/Gas"),
    (f"2024 Ford F-{ad_link('150')} Lightning", f"{ad_link('Pro')} Electric", "2024 Ford F-150 Lightning Pro Electric"),
])
def test_what_the_ad_script_adds_to_a_page_is_not_part_of_the_vehicle(name, detail, shown):
    assert storefront.shown_vehicle(tile(name, detail)) == shown


def test_a_page_reads_as_the_site_wrote_it_under_the_ad_scripts_additions():
    panel = ('<div class="google-anno-sa google-anno-skip"><span class="google-anno-sa-qtx google-anno-skip">'
             'Ford Parts Online</span><span class="google-anno-sa-glow"></span></div>')
    page = BeautifulSoup(f'<table><tr><td class="reference-code-col">1{CHIP}</td>'
                         f'<td>{ad_link("Brake")} Pad Set{panel}</td></tr></table>', "html.parser")
    assert [cell.text for cell in without_ad_annotations(page).find_all("td")] == ["1", "Brake Pad Set"]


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
    """The tab, on a page of the site. Token requests are answered from `tokens` in turn (a token, or a
    whole answer; the last one repeats), select requests from `answers`."""

    def __init__(self, answers, tokens=("token",), url=GM + "/oem-parts/gm-control-valve-12745931"):
        self.answers, self.tokens, self.url = list(answers), list(tokens), url
        self.posts, self.token_requests = [], []

    def inner_text(self, _selector):
        return '[{"ui": "GMC", "url": "gmc"}]'

    def evaluate(self, js, arg=None):
        if js == storefront.TOKEN_JS:
            self.token_requests.append(arg)
            token = self.tokens.pop(0) if len(self.tokens) > 1 else self.tokens[0]
            return token if isinstance(token, dict) else answer(200, json.dumps({"token": token, "session_scope": "s"}))
        assert js == storefront.SELECT_JS
        self.posts.append(arg)
        return self.answers.pop(0)


def answer(status, body=""):
    return {"status": status, "body": body}


MAKES = GM + "/ajax/vehicle-picker/makes/all"


def selector(monkeypatch, answers, listed=None, **page):
    """An UpdaterV2 on a Page; the site's picker lists `listed` as the trim's engines."""
    u = object.__new__(UpdaterV2)
    u.base_url = GM
    u.parser = CachedParser(GM)
    u.request_auth = Auth()
    u._page = Page(answers, **page)
    u.deadline, u._uncured_sessions = None, 0
    u.navigated, u.slept, u.picker_asked, u.sessions_opened = [], [], [], []
    u._navigate_retrying = lambda url: u.navigated.append(url)
    u._start_session = lambda: u.sessions_opened.append(len(u._page.posts))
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
    assert u.request_auth.statuses == [200, 200]  # the token request and the selection, a permit each
    assert u.navigated == [] and u.picker_asked == []


def test_the_token_is_fetched_from_the_sites_token_endpoint_for_each_selection(monkeypatch):
    # Not read from the page: the token a page held was refused in 2 of 6 fresh Volvo sessions, and one
    # fetched from the endpoint accepted in both (2026-12-29).
    u = selector(monkeypatch, [answer(200, SELECT_OK), answer(200, SELECT_OK)], tokens=("first", "second"))
    assert u._select(SLE) == SHOWN and u._select(SLE) == SHOWN
    assert u._page.token_requests == ["/ajax/csrf/token"] * 2
    assert [post[2] for post in u._page.posts] == ["first", "second"] and u.navigated == []


@pytest.mark.parametrize("body,token", [
    ('{"session_scope":"scope-1","token":"made-up"}', "made-up"),
    ('{"session_scope":"scope-1"}', None), ('{"token":""}', None), ('{"token":5}', None), ("[]", None),
    ("<html>Just a moment...</html>", None), ("", None),
])
def test_the_token_in_the_token_endpoints_answer(body, token):
    assert storefront.token(body) == token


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


def test_the_makes_list_is_a_navigation_to_the_makes_endpoint_and_back_home(monkeypatch):
    u = selector(monkeypatch, [])
    assert u._makes() == '[{"ui": "GMC", "url": "gmc"}]' and u.navigated == [MAKES, GM]


def test_a_refused_selection_is_tried_once_more_with_a_new_token(monkeypatch):
    # A token issued under a session cookie the session then lost is answered 403 with an empty body
    # (Volvo, 2026-12-29); Laravel answers an expired token 419.
    for refusal in (419, 403):
        u = selector(monkeypatch, [answer(refusal), answer(200, SELECT_OK)], tokens=("old", "new"))
        assert u._select(SLE) == SHOWN
        assert [post[2] for post in u._page.posts] == ["old", "new"] and u.navigated == []
        assert u.slept == [scraper_v2.REFUSED_WAIT_S] and u.sessions_opened == []


def test_a_refused_token_request_is_a_refusal_like_the_select_requests(monkeypatch):
    u = selector(monkeypatch, [answer(200, SELECT_OK)], tokens=(answer(403), "token"))
    assert u._select(SLE) == SHOWN and u.sessions_opened == [] and len(u._page.posts) == 1
    refused = selector(monkeypatch, [], tokens=(answer(403),))
    with pytest.raises(SelectionFailed, match="the token request answered HTTP 403"):
        refused._select(SLE)
    assert refused._page.posts == [] and refused.sessions_opened == [0] and len(refused._page.token_requests) == 3


def test_a_selection_refused_with_two_tokens_gets_a_new_session(monkeypatch):
    u = selector(monkeypatch, [answer(403), answer(403), answer(200, SELECT_OK)], tokens=("a", "b", "c"))
    assert u._select(SLE) == SHOWN
    assert u.sessions_opened == [2] and [post[2] for post in u._page.posts] == ["a", "b", "c"]


def test_new_sessions_that_cure_a_refusal_are_not_counted(monkeypatch):
    more = scraper_v2.MAX_UNCURED_SESSIONS + 1
    u = selector(monkeypatch, [answer(403), answer(403), answer(200, SELECT_OK)] * more)
    for _vehicle in range(more):
        assert u._select(SLE) == SHOWN
    assert len(u.sessions_opened) == more and u._uncured_sessions == 0


def test_after_new_sessions_that_did_not_cure_a_refusal_the_run_opens_no_more(monkeypatch):
    # A refusal that a new session does not cure is not the session's. Without this every such row threw
    # away the session and its Cloudflare clearance.
    tries = 3 * scraper_v2.MAX_UNCURED_SESSIONS + 2
    u = selector(monkeypatch, [answer(419, "Page Expired")] * tries)
    for _vehicle in range(scraper_v2.MAX_UNCURED_SESSIONS):
        with pytest.raises(SelectionFailed, match="the select request answered HTTP 419"):
            u._select(SLE)
    assert len(u.sessions_opened) == scraper_v2.MAX_UNCURED_SESSIONS and u.picker_asked == []  # never asked whether it is gone
    with pytest.raises(SelectionFailed, match="HTTP 419"):
        u._select(SLE)
    assert len(u._page.posts) == tries and len(u.sessions_opened) == scraper_v2.MAX_UNCURED_SESSIONS


def test_a_new_session_that_cannot_be_opened_is_the_sites_trouble_and_is_not_counted(monkeypatch):
    u = selector(monkeypatch, [answer(403), answer(403)])

    def unavailable():
        raise SiteUnavailableError("navigation timed out")
    u._start_session = unavailable
    with pytest.raises(SiteUnavailableError, match="navigation timed out"):
        u._select(SLE)
    assert u._uncured_sessions == 0


def test_a_refused_selection_past_the_deadline_stops_instead_of_waiting(monkeypatch):
    u = selector(monkeypatch, [answer(403), answer(200, SELECT_OK)])
    u.deadline = datetime(2000, 1, 1)
    with pytest.raises(DeadlineReached):
        u._select(SLE)
    assert u.slept == [] and len(u._page.posts) == 1
    flaky = selector(monkeypatch, [answer(502), answer(200, SELECT_OK)])
    flaky.deadline = datetime(2000, 1, 1)
    with pytest.raises(DeadlineReached):
        flaky._select(SLE)
    assert flaky.slept == []


# ── a new session's first page ────────────────────────────────────────


class Request:
    def __init__(self, url):
        self.url = url


class Context:
    def __init__(self):
        self.handlers = {}

    def on(self, event, handler):
        handler.listening = True  # as Playwright marks its handlers: a built-in method can't be one
        self.handlers.setdefault(event, []).append(handler)

    def remove_listener(self, event, handler):
        self.handlers[event].remove(handler)

    def emit(self, event, subject):
        for handler in list(self.handlers.get(event, [])):
            handler(subject)


class Tab:
    """A tab whose waits pass the time and deliver the next scripted batch of the context's events, as
    Playwright's do."""

    def __init__(self, context, clock, script):
        self.context, self.clock, self.script, self.waited_ms = context, clock, list(script), 0

    def wait_for_timeout(self, ms):
        self.waited_ms += ms
        self.clock[0] += ms / 1000
        batch = self.script.pop(0) if self.script else ()
        if isinstance(batch, Exception):
            raise batch
        for event, subject in batch:
            self.context.emit(event, subject)


def session(monkeypatch, script=()):
    clock = [100.0]
    monkeypatch.setattr(scraper_v2.time, "monotonic", lambda: clock[0])
    u = object.__new__(UpdaterV2)
    u.base_url, u._context = GM, Context()
    u._page = Tab(u._context, clock, script)
    return u


QUIET_MS = scraper_v2.SESSION_SETTLE_QUIET_S * 1000


def test_a_new_session_waits_until_the_site_has_answered_its_first_pages_requests(monkeypatch):
    # Each answer to a request sent without a session cookie sets a new one, and the browser keeps the
    # last: a token fetched before the last answer belongs to a session that is then dropped.
    cart, garage, beacon = Request(GM + "/ajax/cart"), Request(GM + "/ajax/vehicle-picker/get-garage"), \
        Request("https://analytics.example/collect")
    u = session(monkeypatch, [[("request", garage)], [("requestfinished", cart)], [], [("requestfailed", garage)]])
    with u._site_requests() as seen:
        for request in (cart, beacon):  # asked during the navigation; another host's never counts
            u._context.emit("request", request)
        assert set(seen.unanswered) == {cart}
        u._settle(seen)
        assert not seen.unanswered
    assert u._page.waited_ms == 4 * 250 + QUIET_MS  # until the last answer, then the quiet period
    assert not any(u._context.handlers.values())  # nothing left listening


def test_a_first_page_answered_long_ago_gets_one_look_for_events_not_yet_delivered(monkeypatch):
    # Playwright hands over request events only while one of its calls waits: deciding before any wait
    # would decide on what was known when the navigation returned.
    late = Request(GM + "/ajax/consent/buyer-region")
    for script, waits in (([], 1), ([[("request", late)], [("requestfinished", late)]], 2 + QUIET_MS / 250)):
        u = session(monkeypatch, script)
        with u._site_requests() as seen:
            cart = Request(GM + "/ajax/cart")
            u._context.emit("request", cart)
            u._context.emit("requestfinished", cart)
            u._page.clock[0] += 1.5  # the navigation's own wait after the page's load
            u._settle(seen)
        assert u._page.waited_ms == waits * 250


def test_a_request_asked_and_answered_between_two_looks_still_restarts_the_quiet_period(monkeypatch):
    late = Request(GM + "/ajax/consent/buyer-region")
    u = session(monkeypatch, [[], [("request", late), ("requestfinished", late)]])
    with u._site_requests() as seen:
        u._settle(seen)
    assert u._page.waited_ms == 2 * 250 + QUIET_MS


def test_a_first_page_that_never_goes_quiet_does_not_hold_the_session_for_ever(monkeypatch, capsys):
    u = session(monkeypatch)
    with u._site_requests() as seen:
        u._context.emit("request", Request(GM + "/ajax/long-poll"))
        u._settle(seen)
    assert u._page.waited_ms == scraper_v2.SESSION_SETTLE_MAX_S * 1000
    assert "still making requests after 20s (1 unanswered)" in capsys.readouterr().out


def test_a_replaced_tab_takes_its_unanswered_requests_with_it(monkeypatch):
    u = session(monkeypatch)
    with u._site_requests() as seen:
        u._context.emit("request", Request(GM + "/ajax/cart"))  # the crashed tab's: never answered
        u._page = Tab(u._context, u._page.clock, [])  # _navigate_in_tab replaced it
        u._context.emit("request", popup := Request(GM + "/ajax/chat"))  # any other tab's still counts
        u._context.emit("requestfinished", popup)
        u._settle(seen)
    assert u._page.waited_ms == QUIET_MS  # the quiet period since the last request, and no longer


def test_a_tab_that_crashes_while_the_first_page_is_awaited_is_a_crashed_tab(monkeypatch):
    u = session(monkeypatch, [PlaywrightError("Page.wait_for_timeout: Target crashed")])
    with pytest.raises(PageCrashed), u._site_requests() as seen:
        u._context.emit("request", Request(GM + "/ajax/cart"))
        u._settle(seen)
    assert not any(u._context.handlers.values())


def test_a_row_without_a_trim_or_engine_fails_and_is_never_called_gone(monkeypatch):
    for trim, engine in ((None, "5-3l-v8-gas"), ("sle", None), ("", "")):
        u = selector(monkeypatch, [])
        with pytest.raises(SelectionFailed, match="no trim or engine"):
            u._select(Target(1, 1, "2026", "gmc", "sierra-1500", trim, engine, None))
        assert u._page.posts == [] and u._page.token_requests == [] and u.picker_asked == []


def test_a_flaky_select_request_is_retried_like_a_flaky_page(monkeypatch):
    u = selector(monkeypatch, [answer(0, "TypeError: Failed to fetch"), answer(502), answer(200, SELECT_OK)])
    assert u._select(SLE) == SHOWN
    assert u.slept == list(scraper_v2.FETCH_RETRY_WAITS_S)


CHALLENGE = '<!DOCTYPE html><html lang="en-US"><head><title>Just a moment...</title></head><body></body></html>'


def test_a_challenged_selection_is_tried_again_and_goes_through(monkeypatch):
    # Dev mazda run, 2026-12-29: one selection answered Cloudflare's challenge page, the next vehicle's
    # went through.
    u = selector(monkeypatch, [answer(403, CHALLENGE), answer(200, SELECT_OK)])
    assert u._select(SLE) == SHOWN
    assert u.slept == list(scraper_v2.FETCH_RETRY_WAITS_S[:1]) and len(u._page.token_requests) == 1


def test_a_challenge_that_does_not_clear_is_the_sites_trouble_not_the_vehicles(monkeypatch):
    u = selector(monkeypatch, [answer(403, CHALLENGE)] * 3)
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
    u = selector(monkeypatch, [forbidden] * 3)
    with pytest.raises(SelectionFailed, match="HTTP 403"):
        u._select(SLE)
    assert u.slept == [scraper_v2.REFUSED_WAIT_S]  # a refusal's pause, not a flaky page's


def test_a_block_or_a_429_on_the_select_request_is_the_runs_not_the_vehicles(monkeypatch):
    blocked = selector(monkeypatch, [answer(403, "<title>Attention Required! | Cloudflare</title>")])
    with pytest.raises(Browser403Error):
        blocked._select(SLE)
    with pytest.raises(Browser429Error):
        selector(monkeypatch, [answer(429)])._select(SLE)


def test_the_requests_are_made_from_the_homepage_when_the_tab_is_elsewhere(monkeypatch):
    u = selector(monkeypatch, [answer(200, SELECT_OK)], url="about:blank")
    u._navigate_retrying = lambda url: u.navigated.append(url) or setattr(u._page, "url", url)
    assert u._select(SLE) == SHOWN and u.navigated == [GM]


@pytest.mark.parametrize("said", [answer(200, '{"session_scope":"s"}'), answer(404, "Not Found")])
def test_a_token_endpoint_that_gives_no_token_is_a_site_we_cannot_read(monkeypatch, said):
    u = selector(monkeypatch, [], tokens=(said,))
    with pytest.raises(UnrecognisedPage, match="token endpoint answered HTTP"):
        u._select(SLE)
    assert u._page.posts == []


def test_a_token_request_is_retried_and_classified_like_the_selection(monkeypatch):
    u = selector(monkeypatch, [answer(200, SELECT_OK)], tokens=(answer(403, CHALLENGE), answer(0, "TypeError"), "token"))
    assert u._select(SLE) == SHOWN and u.slept == list(scraper_v2.FETCH_RETRY_WAITS_S)
    down = selector(monkeypatch, [], tokens=(answer(503),))
    with pytest.raises(SiteUnavailableError, match="the token request answered HTTP 503"):
        down._select(SLE)
    blocked = selector(monkeypatch, [], tokens=(answer(403, "<title>Attention Required! | Cloudflare</title>"),))
    with pytest.raises(Browser403Error):
        blocked._select(SLE)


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
