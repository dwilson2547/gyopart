"""Hardening of 2026-12-10: tell a changed site from bad rows (site check), gone vehicles, empty or unreadable
pages, flaky connections, odd page rows. No browser, network or database; the pages in fixtures/ are real
(GM 2026 Sierra 1500 SLE 5.3L V8: its parts page; GM 2027 Sierra 1500 AT4 diesel: a vehicle with nothing
to sell; both saved 2026-12-28)."""
import contextlib
import os
import sys
from datetime import datetime, timezone

import pytest
from playwright.sync_api import Error as PlaywrightError

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import scraper_v2  # noqa: E402
import vpn  # noqa: E402
import work_queue  # noqa: E402
from fake_site import SHOWN, fake_site, parts_page  # noqa: E402
from fake_site import target as vehicle  # noqa: E402
from scraper_v2 import (  # noqa: E402
    MAX_CONSECUTIVE_EMPTY, MAX_CONSECUTIVE_FAILURES, MAX_CONSECUTIVE_GONE, MAX_SITE_CHECKS,
    MIN_UNREAD_RUN_FAILURES, REFERENCE_VEHICLES, DeadlineReached, FailureStreaks, NoCatalog, PageFetchError,
    RedirectedAway, RunStats, RunStopped, SelectionFailed, SiteMoved, UnrecognisedPage, UpdaterV2, VehicleGone,
    WrongVehicle, _no_categories,
)
from utils.CachedParser import CachedParser  # noqa: E402
from utils.Constants import PageType  # noqa: E402
from utils.Exceptions import Browser403Error, Browser429Error, PageRetrievalError, SiteUnavailableError  # noqa: E402
from writer import ScrapedVehicle, Target, WriteStats, as_number, cut  # noqa: E402

FIX = os.path.join(os.path.dirname(__file__), "fixtures")
GM = "https://www.gmpartsdirect.com"
SIERRA = GM + "/v/2026/gmc/sierra-1500"
SLE = "2026 GMC Sierra 1500 SLE 5.3L V8 - Gas"  # what parts_page_selected.html shows
AT4 = "2027 GMC Sierra 1500 AT4 3.0L L6 - Diesel"  # what no_parts_page.html shows


def fixture(name):
    return open(os.path.join(FIX, name), encoding="utf-8", errors="ignore").read()


def target(tid=1, year="2026", trim="sle", engine="5-3l-v8-gas"):
    return vehicle(tid, year=year, make="gmc", model="sierra-1500", trim=trim, engine=engine)


PARTS = parts_page(GM, target())


# ── what a parts page without categories means ────────────────────────────────────────────────


def test_vehicle_with_nothing_to_sell_is_no_catalogue():
    assert type(_no_categories(fixture("no_parts_page.html"))) is NoCatalog


def test_page_without_a_category_list_is_unrecognised_not_empty():
    ex = _no_categories("<html><head><title>Parts</title></head><body><div class='main'></div></body></html>")
    assert isinstance(ex, UnrecognisedPage)


def crawler(pages, parser=None, final_urls=None, shows=None, shown=SLE):
    return fake_site(GM, pages, parser or CachedParser(GM), final_urls=final_urls, shows=shows, shown=shown)


def test_crawl_reads_the_categories_of_the_selected_vehicle():
    u = crawler({PARTS: fixture("parts_page_selected.html")})
    assert len(u._categories(target(), SLE)) == 340


AFTERMARKET = GM + "/v/2027/gmc/sierra-1500/categories?brandType=aftermarket"


def test_crawl_records_a_real_empty_vehicle_as_no_catalogue():
    # Its parts page leads to the aftermarket categories, still naming the vehicle.
    parts_2027 = parts_page(GM, target(year="2027"))
    u = crawler({parts_2027: fixture("no_parts_page.html")}, shown=AT4, final_urls={parts_2027: AFTERMARKET})
    with pytest.raises(NoCatalog):
        u.crawl(target(year="2027", trim="at4", engine="3-0l-l6-diesel"))


def test_an_aftermarket_page_naming_no_vehicle_is_believed_once_the_vehicle_is_selected_again():
    # Only GM's aftermarket page has been seen (2026-12-28): another store's may carry no tile or sidebar.
    # A session that lost its selection is sent there too, so the vehicle is selected again first: a
    # vehicle written off as having no catalogue is not read again once it is older than the newest years.
    parts_2027 = parts_page(GM, target(year="2027"))
    u = crawler({parts_2027: "<html>aftermarket</html>"}, shown=AT4, final_urls={parts_2027: AFTERMARKET},
                shows={parts_2027: ""})
    with pytest.raises(NoCatalog):
        u.crawl(target(year="2027", trim="at4", engine="3-0l-l6-diesel"))
    assert u.selected == [1, 1]


def test_an_aftermarket_page_naming_another_vehicle_is_not_this_ones_answer():
    parts_2027 = parts_page(GM, target(year="2027"))
    u = crawler({parts_2027: "<html>aftermarket</html>"}, shown=AT4, final_urls={parts_2027: AFTERMARKET},
                shows={parts_2027: "2027 GMC Sierra 1500 Denali 6.2L V8 - Gas"})
    with pytest.raises(WrongVehicle):
        u.crawl(target(year="2027", trim="at4", engine="3-0l-l6-diesel"))


def test_a_parts_page_with_the_sidebar_and_no_part_categories_is_no_catalogue_too():
    parts_2027 = parts_page(GM, target(year="2027"))  # no redirect: the page itself says so
    u = crawler({parts_2027: fixture("no_parts_page.html")}, shown=AT4)
    with pytest.raises(NoCatalog):
        u.crawl(target(year="2027", trim="at4", engine="3-0l-l6-diesel"))


def test_a_parts_page_with_no_vehicle_selected_is_never_read_as_the_vehicles():
    # The same URL in a session that lost its selection lists the whole model: 374 categories, not 340.
    u = crawler({PARTS: fixture("parts_page_unselected.html")})
    with pytest.raises(WrongVehicle, match="page shows '2026 GMC Sierra 1500', not"):
        u.crawl(target())
    assert u.selected == [1, 1]  # selected again once, then the vehicle fails
    assert [kw["live"] for _url, kw in u.calls] == [False, True]


def test_a_page_showing_another_trim_is_read_again_after_selecting_the_vehicle():
    cats = [f"{SIERRA}/c0", f"{SIERRA}/c1"]
    u = crawler({PARTS: "vehicle", cats[0]: "ok0", cats[1]: "ok1"}, Parser(cats),
                shows={cats[1]: ["2026 GMC Sierra 1500 Denali 3.0L L6 - Diesel", SLE]})
    v = u.crawl(target())
    assert sorted(v.part_numbers) == ["PN-ok0", "PN-ok1"]
    assert u.selected == [1, 1] and [url for url, _kw in u.calls].count(cats[1]) == 2


def test_every_page_of_a_vehicle_is_cached_under_its_trim_and_engine():
    cats = [f"{SIERRA}/c0"]
    u = crawler({PARTS: "vehicle", cats[0]: "ok"}, Parser(cats))
    u.crawl(target())
    keys = {url: kw.get("key") for url, kw in u.calls}
    assert keys[PARTS] == PARTS + "#sle--5-3l-v8-gas" and keys[cats[0]] == cats[0] + "#sle--5-3l-v8-gas"
    assert keys[f"{GM}/oem-parts/pn-ok"] is None  # a part's page is the same for every vehicle


def test_every_page_of_a_vehicle_is_fetched_past_the_edge_cache():
    # Mazda dev run, 2026-12-29: one category page in ~340 came back from Cloudflare as a 20-hour-old
    # copy naming no vehicle, and failed every vehicle of the model.
    cats = [f"{SIERRA}/c0"]
    u = crawler({PARTS: "vehicle", cats[0]: "ok"}, Parser(cats))
    u.crawl(target())
    assert [url.split("?_=")[0] for url in u.fetched] == [PARTS, cats[0], f"{GM}/oem-parts/pn-ok"]
    assert ["?_=" in url for url in u.fetched] == [True, True, False]


def test_a_redirected_category_page_naming_no_trim_is_not_yet_a_dead_link():
    # The session lost its selection: select again first, and only then believe where the link leads.
    cat = f"{SIERRA}/c0"
    u = crawler({cat: "x"}, final_urls={cat: SIERRA}, shows={cat: ["2026 GMC Sierra 1500", SLE]})
    with pytest.raises(PageRetrievalError, match="category link leads to"):
        u._vehicle_page(target(), SLE, cat)
    assert u.selected == [1] and len(u.calls) == 2


def test_a_dead_category_link_is_one_whatever_vehicle_the_page_it_leads_to_names():
    # It leads to the vehicle's parts page, which the edge serves from another session's copy: selecting
    # again changes nothing there, and the link is skipped like any dead one instead of failing the vehicle.
    cat = f"{SIERRA}/c0"
    u = crawler({cat: "x"}, final_urls={cat: PARTS}, shows={cat: "2026 GMC Sierra 1500 Denali 6.2L V8 - Gas"})
    with pytest.raises(PageRetrievalError, match="category link leads to"):
        u._vehicle_page(target(), SLE, cat)
    assert u.selected == [1] and len(u.calls) == 2


@pytest.mark.parametrize("final", ["/", "/login", "/v/2026/gmc/sierra-1500"])
def test_a_parts_page_that_leads_elsewhere_is_a_retried_failure_not_gone(final):
    # A hiccup that sends a vehicle to the homepage must not drop it from the queue for good.
    u = crawler({PARTS: "x"}, final_urls={PARTS: GM + final})
    with pytest.raises(RedirectedAway):
        u.crawl(target())


class Parser:
    """categories → category pages; a category page named 'unreadable…' parses as skipped (no breadcrumb)."""

    def __init__(self, categories, part=None):
        self.categories = categories
        self.part = part if part is not None else {"title": "x", "images": []}

    def parse_cached_page(self, page, page_type, extra=None):
        if page_type == PageType.CATEGORIES:
            return [{"url": u} for u in self.categories]
        if page_type == PageType.DIAGRAMS:
            if page.startswith("unreadable"):
                return {"diagrams": [], "skipped": True}, {}
            return {"diagrams": []}, {f"PN-{page}": f"{GM}/oem-parts/pn-{page}"}
        if page_type == PageType.PART:
            return self.part
        raise AssertionError(page_type)


def test_every_category_page_unreadable_fails_the_vehicle_instead_of_writing_it_empty():
    cats = [f"{SIERRA}/c{i}" for i in range(4)]
    u = crawler({PARTS: "vehicle", **{c: f"unreadable{i}" for i, c in enumerate(cats)}}, Parser(cats))
    with pytest.raises(UnrecognisedPage, match="none of 4 category pages"):
        u.crawl(target())


def test_one_unreadable_category_page_among_good_ones_is_fine():
    cats = [f"{SIERRA}/c{i}" for i in range(4)]
    pages = {PARTS: "vehicle", cats[0]: "unreadable0", **{c: f"ok{i}" for i, c in enumerate(cats[1:], 1)}}
    v = crawler(pages, Parser(cats)).crawl(target())
    assert len(v.part_numbers) == 3


@pytest.mark.parametrize("part", [["not", "a", "dict"], {"title": "x", "images": ["odd", {"main": "also odd"}]}])
def test_an_odd_part_page_is_skipped_or_read_not_a_failed_vehicle(part):
    cats = [f"{SIERRA}/c0"]
    u = crawler({PARTS: "vehicle", cats[0]: "ok"}, Parser(cats, part=part))
    u.images = type("Images", (), {"submit": lambda *a: None})()
    v = u.crawl(target())
    assert list(v.parts) == ["PN-ok"]


def test_newest_years_read_their_parts_and_category_pages_again_after_the_recheck_interval():
    cats = [f"{SIERRA}/c0"]
    u = crawler({cats[0]: "ok"}, Parser(cats))
    u.recent_from_year, u.recheck_days = 2026, 30
    u.crawl(target(year="2027"))
    ages = {url: kw.get("max_age", "run default") for url, kw in u.calls}
    assert ages[parts_page(GM, target(year="2027"))] == ages[cats[0]] == 30 * 86400
    assert ages[f"{GM}/oem-parts/pn-ok"] == "run default"  # part pages: read once, kept forever


def test_older_years_use_the_cache_however_old():
    cats = [f"{SIERRA}/c0"]
    u = crawler({cats[0]: "ok"}, Parser(cats))
    u.recent_from_year, u.recheck_days = 2026, 30
    u.crawl(target(year="2024"))
    assert all(kw.get("max_age", scraper_v2._DEFAULT) is scraper_v2._DEFAULT for _url, kw in u.calls)


# ── a flaky connection on one page ──────────────────────────────────────────────────────────


class Permit:
    def set_status(self, _status):
        pass


class Auth:
    @contextlib.contextmanager
    def acquire(self, _domain):
        yield Permit()


class ErrorPage:
    def __init__(self, message):
        self.message = message
        self.url = "https://example.test/"

    def goto(self, url, **_):
        raise PlaywrightError(self.message)


def navigating(message):
    u = object.__new__(UpdaterV2)
    u.request_auth = Auth()
    u._page = ErrorPage(message)
    u._page_navigations = 0
    return u


def test_a_reset_connection_is_a_flaky_page_not_a_failed_vehicle():
    u = navigating("Page.goto: net::ERR_CONNECTION_RESET at https://example.test/oem-parts/x")
    with pytest.raises(PageFetchError, match="ERR_CONNECTION_RESET"):
        u._navigate_once("https://example.test/oem-parts/x")


def test_an_unreachable_proxy_is_still_the_vpn():
    u = navigating("Page.goto: net::ERR_PROXY_CONNECTION_FAILED at https://example.test/")
    with pytest.raises(vpn.VpnUnavailable):
        u._navigate_once("https://example.test/")


def test_other_browser_errors_are_left_alone():
    u = navigating("Page.goto: Target page, context or browser has been closed")
    with pytest.raises(PlaywrightError):
        u._navigate_once("https://example.test/")


# ── one vehicle at a time: what the run records, and when it stops ─────────────────────────


class Conn:
    def __init__(self):
        self.commits = self.rollbacks = 0

    @contextlib.contextmanager
    def cursor(self):
        yield None

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class Images:
    def status(self, _name):
        return False

    def content_hash(self, _name):
        return None

    def flush_updates(self, _conn, _mfr):
        return 0

    def pending(self):
        return 0


@pytest.fixture
def queue(monkeypatch):
    """Record the queue writes the run makes."""
    calls = []
    for name in ("release", "mark_failed", "mark_gone", "mark_no_catalog"):
        monkeypatch.setattr(work_queue, name, lambda cur, tid, *a, _n=name: calls.append((_n, tid)))
    monkeypatch.setattr(work_queue, "reopen", lambda cur, ids: calls.append(("reopen", sorted(ids))))
    return calls


def worker(monkeypatch, crawl, site_check=None, car_parts=10):
    """An UpdaterV2 whose crawl() is `crawl(t)` and whose site check answers `site_check` (None = fine)."""
    u = object.__new__(UpdaterV2)
    u.config_name = "gm"
    u.stats = RunStats()
    u.images = Images()
    u.crawl = crawl
    u.deadline = None
    u.checks, u.unchecked = [], []
    u._site_check = lambda conn, mfr, tid, unchecked: u.checks.append(tid) or u.unchecked.append(unchecked) or site_check
    u._browser = type("B", (), {"is_connected": lambda self: True})()
    monkeypatch.setattr(scraper_v2, "write_vehicle", lambda *a: WriteStats(car_id=7, car_parts=car_parts))
    return u


def raising(ex):
    def crawl(t):
        raise ex
    return crawl


def written(t):
    return ScrapedVehicle(diagrams=[], part_numbers=[], parts={})


def test_a_challenge_on_one_vehicle_with_a_healthy_site_fails_that_vehicle_and_goes_on(monkeypatch, queue):
    u = worker(monkeypatch, raising(SiteUnavailableError("Just a moment... www.mazdapartsdirect.com")))
    s = FailureStreaks()
    assert u._work_one(Conn(), 1, target(tid=31946), s) == "next"
    assert queue == [("mark_failed", 31946)]  # not handed back: it would be claimed first again
    assert u.checks == [31946] and s.ids["failed"] == [31946]


def test_a_challenge_with_the_site_down_hands_the_vehicle_back_and_stops(monkeypatch, queue):
    down = RunStopped(75, "site check: site unavailable: Just a moment... homepage")
    u = worker(monkeypatch, raising(SiteUnavailableError("Just a moment... vehicle")), site_check=down)
    with pytest.raises(RunStopped) as stop:
        u._work_one(Conn(), 1, target(tid=5), FailureStreaks())
    assert stop.value.exit_code == 75
    assert stop.value.reason.startswith("site unavailable: Just a moment... vehicle; site check: ")
    assert queue == [("release", 5)]


def test_a_block_that_is_site_wide_stops_as_blocked(monkeypatch, queue):
    blocked = RunStopped(65, "site check: blocked: Browser403Error")
    u = worker(monkeypatch, raising(Browser403Error("Attention Required!")), site_check=blocked)
    with pytest.raises(RunStopped) as stop:
        u._work_one(Conn(), 1, target(tid=5), FailureStreaks())
    assert stop.value.exit_code == 65 and stop.value.reason.startswith("blocked: Browser403Error; ")
    assert queue == [("release", 5)]


@pytest.mark.parametrize("ex", [SelectionFailed("the picker lists the vehicle but selecting it answered ''"),
                                WrongVehicle("page shows 'no vehicle', not 'x'")])
def test_a_vehicle_the_site_would_not_show_fails_and_is_retried(monkeypatch, queue, ex):
    # Never gone (final) and never read: its pages without the selection list the whole model's parts.
    u = worker(monkeypatch, raising(ex))
    s = FailureStreaks()
    assert u._work_one(Conn(), 1, target(tid=8), s) == "next"
    assert queue == [("mark_failed", 8)] and s.ids["failed"] == [8] and u.checks == []


@pytest.mark.parametrize("ex", [SiteMoved("www.a.com redirects to www.b.com"), Browser403Error("x")])
def test_other_site_level_errors_on_one_vehicle_are_checked_too(monkeypatch, queue, ex):
    u = worker(monkeypatch, raising(ex))
    assert u._work_one(Conn(), 1, target(tid=9), FailureStreaks()) == "next"
    assert queue == [("mark_failed", 9)]


def test_a_vehicle_the_site_no_longer_lists_is_recorded_as_gone_not_failed(monkeypatch, queue):
    u = worker(monkeypatch, raising(VehicleGone("the site's vehicle picker no longer lists this trim and engine")))
    s = FailureStreaks()
    assert u._work_one(Conn(), 1, target(tid=3), s) == "next"
    assert queue == [("mark_gone", 3)] and u.stats.gone == 1 and s.ids["gone"] == [3]
    assert u.checks == []  # one gone vehicle is no reason to check the site


def test_a_streak_of_gone_vehicles_checks_the_site_and_goes_on_when_it_reads_normally(monkeypatch, queue):
    u = worker(monkeypatch, raising(VehicleGone("model page")))
    s = FailureStreaks()
    for tid in range(MAX_CONSECUTIVE_GONE):
        assert u._work_one(Conn(), 1, target(tid=tid), s) == "next"
    assert u.checks == [MAX_CONSECUTIVE_GONE - 1]
    assert s.limit["gone"] == 2 * MAX_CONSECUTIVE_GONE and s.ids["gone"] == []


def test_a_streak_of_gone_vehicles_on_a_changed_site_stops_and_puts_them_back(monkeypatch, queue):
    changed = RunStopped(65, "site check: a vehicle known to have parts is no longer listed by the site's picker")
    u = worker(monkeypatch, raising(VehicleGone("model page")), site_check=changed)
    s = FailureStreaks()
    for tid in range(MAX_CONSECUTIVE_GONE - 1):
        u._work_one(Conn(), 1, target(tid=tid), s)
    with pytest.raises(RunStopped) as stop:
        u._work_one(Conn(), 1, target(tid=MAX_CONSECUTIVE_GONE - 1), s)
    assert stop.value.exit_code == 65
    assert stop.value.reason.startswith(f"{MAX_CONSECUTIVE_GONE} vehicles gone from the site in a row")
    assert queue[-1] == ("reopen", list(range(MAX_CONSECUTIVE_GONE)))


def test_a_markup_change_reading_as_no_catalogue_stops_after_a_failed_check(monkeypatch, queue):
    changed = RunStopped(65, "site check: a vehicle known to have parts shows no categories (markup changed?)")
    u = worker(monkeypatch, raising(NoCatalog()), site_check=changed)
    s = FailureStreaks()
    for tid in range(MAX_CONSECUTIVE_EMPTY - 1):
        u._work_one(Conn(), 1, target(tid=tid), s)
    with pytest.raises(RunStopped, match="markup changed"):
        u._work_one(Conn(), 1, target(tid=MAX_CONSECUTIVE_EMPTY - 1), s)
    assert queue[-1] == ("reopen", list(range(MAX_CONSECUTIVE_EMPTY)))


def test_a_newest_year_full_of_empty_vehicles_goes_on_after_the_check(monkeypatch, queue):
    u = worker(monkeypatch, raising(NoCatalog()))
    s = FailureStreaks()
    for tid in range(3 * MAX_CONSECUTIVE_EMPTY):
        assert u._work_one(Conn(), 1, target(tid=tid), s) == "next"
    assert len(u.checks) == 2  # at 10, then 20 more (limit doubled): not one check per ten
    assert u.stats.no_catalog == 3 * MAX_CONSECUTIVE_EMPTY


def test_a_vehicle_written_without_parts_counts_as_empty_and_one_with_parts_resets(monkeypatch, queue):
    s = FailureStreaks()
    worker(monkeypatch, written, car_parts=0)._work_one(Conn(), 1, target(tid=1), s)
    assert s.ids["empty"] == [1]
    worker(monkeypatch, written, car_parts=12)._work_one(Conn(), 1, target(tid=2), s)
    assert s.ids == {"failed": [], "gone": [], "empty": []}


def test_a_failed_streak_on_a_broken_site_stops_and_puts_the_vehicles_back(monkeypatch, queue):
    # Left on their backoff, the next run found nothing due and reported success: Mercedes was mailed as
    # "recovered" on 2026-12-28, a day after "site changed", without having read a page.
    broken = RunStopped(65, "site check: x")
    u = worker(monkeypatch, raising(PageRetrievalError("timed out")), site_check=broken)
    s = FailureStreaks()
    for tid in range(MAX_CONSECUTIVE_FAILURES - 1):
        u._work_one(Conn(), 1, target(tid=tid), s)
    with pytest.raises(RunStopped, match=f"^{MAX_CONSECUTIVE_FAILURES} vehicles failed in a row"):
        u._work_one(Conn(), 1, target(tid=99), s)
    assert queue[-1] == ("reopen", [0, 1, 2, 3, 99])


def test_a_429_stops_at_once_without_probing_the_site(monkeypatch, queue):
    u = worker(monkeypatch, raising(Browser429Error("Too Many Requests")))
    with pytest.raises(RunStopped) as stop:
        u._work_one(Conn(), 1, target(tid=4), FailureStreaks())
    assert stop.value.exit_code == 65 and u.checks == [] and queue == [("release", 4)]


def test_without_a_vehicle_to_compare_with_each_trigger_stops_as_it_used_to(monkeypatch, queue):
    for ex, code in [(SiteUnavailableError("Just a moment..."), 75), (Browser403Error("x"), 65),
                     (SiteMoved("www.a.com redirects to www.b.com"), 65)]:
        u = worker(monkeypatch, raising(ex))
        u._work_one(Conn(), 1, target(tid=1), FailureStreaks())
        assert u.unchecked == [code]
    for ex, kind, n in [(PageRetrievalError("x"), "failed", MAX_CONSECUTIVE_FAILURES),
                        (VehicleGone("x"), "gone", MAX_CONSECUTIVE_GONE),
                        (NoCatalog(), "empty", MAX_CONSECUTIVE_EMPTY)]:
        u = worker(monkeypatch, raising(ex))
        s = FailureStreaks()
        for tid in range(n):
            u._work_one(Conn(), 1, target(tid=tid), s)
        # a new site's newest years can all be empty: that streak carries on once the homepage reads
        assert u.unchecked == [None if kind == "empty" else 65], kind


def test_a_failed_check_puts_back_every_row_recorded_since_the_last_good_vehicle(monkeypatch, queue):
    # A markup change can read as a mix: some vehicles empty, some gone, some failed.
    s = FailureStreaks()
    worker(monkeypatch, raising(VehicleGone("x")))._work_one(Conn(), 1, target(tid=1), s)
    worker(monkeypatch, raising(NoCatalog()))._work_one(Conn(), 1, target(tid=2), s)
    worker(monkeypatch, raising(NoCatalog()))._work_one(Conn(), 1, target(tid=3), s)
    broken = worker(monkeypatch, raising(PageRetrievalError("x")), site_check=RunStopped(65, "site check: x"))
    for tid in range(10, 10 + MAX_CONSECUTIVE_FAILURES - 1):
        broken._work_one(Conn(), 1, target(tid=tid), s)
    with pytest.raises(RunStopped, match="vehicles failed in a row"):
        broken._work_one(Conn(), 1, target(tid=99), s)
    assert queue[-1] == ("reopen", [1, 2, 3, 10, 11, 12, 13, 99])


def test_a_challenge_on_a_changed_site_puts_back_rows_recorded_gone_or_empty(monkeypatch, queue):
    s = FailureStreaks()
    worker(monkeypatch, raising(NoCatalog()))._work_one(Conn(), 1, target(tid=2), s)
    down = worker(monkeypatch, raising(Browser403Error("x")), site_check=RunStopped(65, "site check: x"))
    with pytest.raises(RunStopped):
        down._work_one(Conn(), 1, target(tid=5), s)
    assert queue[-2:] == [("release", 5), ("reopen", [2])]


def test_a_parts_page_leading_elsewhere_fails_the_vehicle(monkeypatch, queue):
    u = worker(monkeypatch, raising(RedirectedAway("the vehicle's parts page led to https://x/")))
    assert u._work_one(Conn(), 1, target(tid=6), FailureStreaks()) == "next"
    assert queue == [("mark_failed", 6)]


def test_vpn_down_stops_without_a_site_check(monkeypatch, queue):
    u = worker(monkeypatch, raising(vpn.VpnUnavailable("no exit IP")))
    with pytest.raises(RunStopped) as stop:
        u._work_one(Conn(), 1, target(tid=4), FailureStreaks())
    assert stop.value.exit_code == 75 and u.checks == [] and queue == [("release", 4)]


def test_deadline_mid_vehicle_hands_it_back(monkeypatch, queue):
    u = worker(monkeypatch, raising(DeadlineReached()))
    assert u._work_one(Conn(), 1, target(tid=4), FailureStreaks()) == "deadline"
    assert queue == [("release", 4)]


def out_of_time(*_a):
    raise DeadlineReached()


def test_deadline_during_the_site_check_for_a_vehicle_hands_the_vehicle_back(monkeypatch, queue):
    # The check did not say the site reads normally: the vehicle is not recorded failed on that.
    u = worker(monkeypatch, raising(SiteUnavailableError("the select request answered HTTP 502: ''")))
    u._site_check = out_of_time
    s = FailureStreaks()
    assert u._work_one(Conn(), 1, target(tid=4), s) == "deadline"
    assert queue == [("release", 4)] and u.stats.stop_reason == "deadline" and s.ids["failed"] == []


def test_deadline_during_the_site_check_for_a_streak_puts_the_streak_back(monkeypatch, queue):
    # Gone rows are never claimed again: a streak nothing confirmed must not stay gone.
    u = worker(monkeypatch, raising(VehicleGone("model page")))
    s = FailureStreaks()
    for tid in range(MAX_CONSECUTIVE_GONE - 1):
        assert u._work_one(Conn(), 1, target(tid=tid), s) == "next"
    u._site_check = out_of_time
    assert u._work_one(Conn(), 1, target(tid=MAX_CONSECUTIVE_GONE - 1), s) == "deadline"
    assert queue[-1] == ("reopen", list(range(MAX_CONSECUTIVE_GONE)))
    assert s.limit["gone"] == MAX_CONSECUTIVE_GONE and u.stats.stop_reason == "deadline"  # not passed


def test_deadline_during_the_site_check_for_a_failed_streak_leaves_the_rows_failed(monkeypatch, queue):
    # Failed rows come back by themselves when their backoff lapses; nothing says the fault is the site's.
    u = worker(monkeypatch, raising(SelectionFailed("the select request answered HTTP 403: ''")))
    s = FailureStreaks()
    for tid in range(MAX_CONSECUTIVE_FAILURES - 1):
        assert u._work_one(Conn(), 1, target(tid=tid), s) == "next"
    u._site_check = out_of_time
    assert u._work_one(Conn(), 1, target(tid=MAX_CONSECUTIVE_FAILURES - 1), s) == "deadline"
    assert queue == [("mark_failed", tid) for tid in range(MAX_CONSECUTIVE_FAILURES)]


def test_deadline_during_the_end_check_puts_back_what_would_stay_final(monkeypatch, queue):
    # The queue ran out, so the next run would find nothing due: two gone rows on a changed site
    # (Volvo, 2026-12-28) must not stay gone because the check ran out of time.
    u = ending(monkeypatch)
    u._site_check = out_of_time
    s = FailureStreaks()
    s.record("failed", 41, "UnrecognisedPage: the vehicle's parts page has no category list")
    s.record("gone", 42, "the site's vehicle picker no longer lists this trim and engine")
    s.record("empty", 43, "vehicle 43: no catalogue")
    u._check_before_reporting(Conn(), 1, s)
    assert queue == [("reopen", [42, 43])]


# ── the site check itself ──────────────────────────────────────────────────────────────────


TAHOE = vehicle(11, year="2025", model="tahoe", trim="lt", engine="5-3l-v8-gas")
SIERRA_SLT = vehicle(12, year="2025", make="gmc", model="sierra-1500", trim="slt", engine="5-3l-v8-gas")
XT5 = vehicle(13, year="2024", make="cadillac", model="xt5", trim="luxury", engine="3-6l-v6-gas")
TAHOE_PARTS = parts_page(GM, TAHOE)
TAHOE_CATS = [GM + "/v/2025/chevrolet/tahoe/c0", GM + "/v/2025/chevrolet/tahoe/c1"]


class HomeParser(Parser):
    def __init__(self, categories, challenge=False):
        super().__init__(categories)
        self.challenge = challenge

    def check_page(self, _html):
        if self.challenge:
            raise SiteUnavailableError("Just a moment...")
        return True


def checker(monkeypatch, refs, pages=None, categories=TAHOE_CATS, final_urls=None, challenge=False, select=None):
    """An UpdaterV2 whose site check finds `refs` as its vehicles known to have parts."""
    u = fake_site(GM, pages or {}, HomeParser(list(categories), challenge), final_urls=final_urls)
    u._site_checks = 0
    u.navigated = []
    u._navigate_retrying = lambda url: u.navigated.append(url)
    u._content = lambda: "<html>home</html>"
    if select:
        u._select = select
    refs = [refs] if isinstance(refs, Target) else list(refs or [])
    monkeypatch.setattr(work_queue, "reference_vehicles", lambda cur, mfr, exclude, limit: refs[:limit])
    return u


def test_site_check_passes_when_a_vehicle_known_to_have_parts_still_reads(monkeypatch):
    u = checker(monkeypatch, TAHOE)
    assert u._site_check(Conn(), 1, 99, 65) is None
    assert u.navigated == [GM] and u.selected == [TAHOE.id]
    assert [url for url, _kw in u.calls] == [TAHOE_PARTS, TAHOE_CATS[0]]
    assert all(kw["live"] is True for _url, kw in u.calls)  # never trust the cache for this


def test_site_check_fails_when_the_reference_vehicle_shows_no_categories(monkeypatch):
    u = checker(monkeypatch, TAHOE, categories=[])
    stop = u._site_check(Conn(), 1, 99, 65)
    assert stop.exit_code == 65 and "markup changed" in stop.reason


def test_site_check_fails_when_the_reference_vehicle_has_nothing_to_sell_any_more(monkeypatch):
    u = checker(monkeypatch, TAHOE, {TAHOE_PARTS: '<div class="oem-sidebar-categories"></div>'}, categories=[])
    assert "shows no part categories" in u._site_check(Conn(), 1, 99, 65).reason


def test_site_check_fails_when_the_reference_vehicle_shows_no_parts(monkeypatch):
    u = checker(monkeypatch, TAHOE, {TAHOE_CATS[0]: "unreadable", TAHOE_CATS[1]: "unreadable"})
    assert "no parts on the first category pages" in u._site_check(Conn(), 1, 99, 65).reason


def test_site_check_reads_past_a_reference_page_whose_vehicle_would_not_select_again(monkeypatch):
    u = checker(monkeypatch, TAHOE, {TAHOE_CATS[0]: SelectionFailed("the picker lists the vehicle but ...")})
    assert u._site_check(Conn(), 1, 99, 65) is None
    assert [url for url, _kw in u.calls] == [TAHOE_PARTS, *TAHOE_CATS]


def test_site_check_says_so_when_no_page_of_the_reference_vehicle_could_be_read(monkeypatch):
    refused = WrongVehicle("page shows no vehicle, not '2025 Chevrolet Tahoe LT 5.3L V8 - Gas'")
    u = checker(monkeypatch, TAHOE, {url: refused for url in TAHOE_CATS})
    stop = u._site_check(Conn(), 1, 99, 65)
    assert stop.exit_code == 65 and "can't be read" in stop.reason and "WrongVehicle" in stop.reason
    assert "no parts" not in stop.reason


def test_site_check_with_the_select_request_down_is_an_outage_not_a_changed_site(monkeypatch):
    down = SiteUnavailableError("the select request answered HTTP 502: ''")
    u = checker(monkeypatch, TAHOE, {TAHOE_CATS[0]: down})  # raised by selecting again for that page
    stop = u._site_check(Conn(), 1, 99, 65)
    assert stop.exit_code == 75 and "HTTP 502" in stop.reason


def test_site_check_cut_short_by_the_deadline_says_so_and_decides_nothing(monkeypatch):
    def out_of_time(_t):
        raise DeadlineReached()
    u = checker(monkeypatch, TAHOE, select=out_of_time)
    with pytest.raises(DeadlineReached):  # not None: that would read as a site that reads normally
        u._site_check(Conn(), 1, 99, 65)


def test_site_check_fails_when_the_reference_vehicles_parts_page_leads_elsewhere(monkeypatch):
    u = checker(monkeypatch, TAHOE, final_urls={TAHOE_PARTS: GM + "/v/2025/chevrolet/tahoe"})
    stop = u._site_check(Conn(), 1, 99, 65)
    assert stop.exit_code == 65 and "RedirectedAway" in stop.reason and "2025 chevrolet tahoe lt" in stop.reason


def test_site_check_fails_when_the_reference_vehicle_shows_no_selected_vehicle(monkeypatch):
    # What the release of 2026-12-17 would have looked like to this check: the pages are there, and
    # name no trim or engine.
    u = fake_site(GM, {}, HomeParser(TAHOE_CATS), shows={TAHOE_PARTS: "2025 Chevrolet Tahoe"})
    u._site_checks, u._navigate_retrying, u._content = 0, lambda url: None, lambda: "<html>home</html>"
    monkeypatch.setattr(work_queue, "reference_vehicles", lambda cur, mfr, exclude, limit: [TAHOE])
    stop = u._site_check(Conn(), 1, 99, 65)
    assert stop.exit_code == 65 and "WrongVehicle" in stop.reason


def test_site_check_without_a_reference_vehicle_stops_as_the_caller_says(monkeypatch):
    for unchecked in (65, 75):
        assert checker(monkeypatch, None)._site_check(Conn(), 1, 99, unchecked).exit_code == unchecked
    u = checker(monkeypatch, None)
    assert u._site_check(Conn(), 1, 99, None) is None and u.navigated == [GM]


def test_one_renamed_reference_vehicle_does_not_read_as_a_changed_site(monkeypatch):
    selected = []

    def select(t):
        selected.append(t.id)
        if t is TAHOE:
            raise VehicleGone("the site's vehicle picker no longer lists this trim and engine")
        return SHOWN
    u = checker(monkeypatch, [TAHOE, SIERRA_SLT, XT5], select=select)
    assert u._site_check(Conn(), 1, 99, 65) is None and selected == [TAHOE.id, SIERRA_SLT.id]


def test_the_check_stops_at_the_first_reference_vehicle_that_reads(monkeypatch):
    u = checker(monkeypatch, [TAHOE, SIERRA_SLT, XT5])
    assert u._site_check(Conn(), 1, 99, 65) is None and u.selected == [TAHOE.id]


def test_every_reference_vehicle_failing_is_a_changed_site(monkeypatch):
    u = checker(monkeypatch, [TAHOE, SIERRA_SLT, XT5], categories=[])
    stop = u._site_check(Conn(), 1, 99, 65)
    assert stop.exit_code == 65 and "2025 chevrolet tahoe lt 5-3l-v8-gas" in stop.reason and "and 2 more" in stop.reason
    assert u.selected == [11, 12, 13] and REFERENCE_VEHICLES == 3


def test_site_check_on_a_challenged_homepage_stops_as_transient(monkeypatch):
    stop = checker(monkeypatch, TAHOE, challenge=True)._site_check(Conn(), 1, 99, 65)
    assert stop.exit_code == 75 and "site unavailable" in stop.reason


def test_site_checks_are_capped_per_run(monkeypatch):
    u = checker(monkeypatch, TAHOE)
    for _ in range(MAX_SITE_CHECKS):
        assert u._site_check(Conn(), 1, 99, 65) is None
    stop = u._site_check(Conn(), 1, 99, 65)
    assert stop.exit_code == 75 and u.navigated == [GM] * MAX_SITE_CHECKS


# ── a run that ends on trouble it never explained ──────────────────────────────────────────


def ending(monkeypatch, site_check=None, checks_made=0):
    u = worker(monkeypatch, written, site_check=site_check)
    u._site_checks = checks_made
    return u


def test_a_run_ending_on_failed_vehicles_checks_the_site_before_reporting_success(monkeypatch, queue):
    # Volvo 2026-12-28: both vehicles in the queue failed on the changed site, too few for a streak; the
    # run ended "queue empty" and was recorded Succeeded with 0 items.
    changed = RunStopped(65, "site check: a vehicle known to have parts can't be read")
    u = ending(monkeypatch, site_check=changed)
    s = FailureStreaks()
    s.record("failed", 41, "UnrecognisedPage: the vehicle's parts page has no category list")
    s.record("failed", 42, "UnrecognisedPage: the vehicle's parts page has no category list")
    with pytest.raises(RunStopped) as stop:
        u._check_before_reporting(Conn(), 1, s)
    assert stop.value.exit_code == 65 and stop.value.reason.startswith("2 vehicles failed in a row; last: ")
    assert queue == [("reopen", [41, 42])]


def test_the_end_check_on_a_site_with_no_vehicle_to_compare_with_carries_on(monkeypatch, queue):
    # One stale row on a new site must not stop every run: the rule for a run that read nothing covers it.
    for kind in ("failed", "gone", "empty"):
        u = ending(monkeypatch)
        s = FailureStreaks()
        s.record(kind, 41, "x")
        u._check_before_reporting(Conn(), 1, s)
        assert u.unchecked == [None] and queue == []


def test_a_run_in_which_every_vehicle_failed_is_not_a_success_though_the_site_reads(monkeypatch, queue):
    # Dev Mazda run, 2026-12-29: each vehicle failed some ten minutes in on one stale category page, the
    # site check (a reference vehicle's first category pages) passed, and the run would have ended at its
    # deadline as a success with 0 items.
    u = ending(monkeypatch)
    s = FailureStreaks()
    for tid in range(41, 46):
        s.record("failed", tid, "WrongVehicle: page shows '2025 Mazda CX-5'")
    s.passed("failed")  # the streak's own site check passed mid-run
    s.record("failed", 46, "WrongVehicle: page shows '2025 Mazda CX-5'")
    with pytest.raises(RunStopped) as stop:
        u._check_before_reporting(Conn(), 1, s)
    assert stop.value.exit_code == 65
    assert stop.value.reason.startswith("6 vehicles failed for the first time and none was read")
    assert queue == []  # the rows stay failed: nothing shows the fault isn't theirs


def test_a_few_first_failures_in_a_run_that_read_nothing_are_enough(monkeypatch, queue):
    # A fault at the end of a vehicle's pages takes a vehicle's time to show: a run meets only a few.
    for failures, stops in ((MIN_UNREAD_RUN_FAILURES - 1, False), (MIN_UNREAD_RUN_FAILURES, True)):
        u = ending(monkeypatch)
        s = FailureStreaks()
        for tid in range(failures):
            s.record("failed", tid, "x")
        if stops:
            with pytest.raises(RunStopped):
                u._check_before_reporting(Conn(), 1, s)
        else:
            u._check_before_reporting(Conn(), 1, s)


def test_rows_that_had_failed_before_and_fail_again_are_no_news(monkeypatch, queue):
    # A caught-up site: its few unreadable vehicles come back when their backoff lapses, with nothing else due.
    u = ending(monkeypatch)
    s = FailureStreaks()
    for tid in range(41, 47):
        s.record("failed", tid, "PageRetrievalError: too many dead category links", retry=True)
    u._check_before_reporting(Conn(), 1, s)
    assert s.new_failures == [] and queue == []


def test_a_row_claimed_as_failed_counts_as_a_retry(monkeypatch, queue):
    u = worker(monkeypatch, raising(WrongVehicle("x")))
    s = FailureStreaks()
    again, first = target(tid=8), target(tid=9)
    again.status, first.status = "failed", "pending"
    u._work_one(Conn(), 1, again, s)
    u._work_one(Conn(), 1, first, s)
    assert s.ids["failed"] == [8, 9] and s.new_failures == [9]


def test_a_run_the_deadline_ended_reads_no_more_pages_and_still_must_have_read_a_vehicle(monkeypatch, queue):
    # No time is left for a site check: the Job is killed soon after the deadline, with nothing recorded.
    u = ending(monkeypatch)
    u.deadline = datetime.now(timezone.utc).replace(tzinfo=None)
    s = FailureStreaks()
    s.record("failed", 41, "x")
    u._check_before_reporting(Conn(), 1, s)
    assert u.checks == []
    s.record("failed", 42, "x")
    s.record("failed", 43, "x")
    with pytest.raises(RunStopped) as stop:
        u._check_before_reporting(Conn(), 1, s)
    assert stop.value.exit_code == 65 and u.checks == []


def test_failed_vehicles_among_ones_that_read_are_bad_rows_and_the_run_a_success(monkeypatch, queue):
    u = ending(monkeypatch)
    s = FailureStreaks()
    s.ok()
    for tid in range(41, 47):
        s.record("failed", tid, "x")
    s.passed("failed")
    u._check_before_reporting(Conn(), 1, s)
    assert queue == [] and u.checks == []


def test_a_run_ending_on_failed_vehicles_with_a_healthy_site_is_a_success(monkeypatch, queue):
    u = ending(monkeypatch)
    s = FailureStreaks()
    s.record("failed", 41, "x")
    u._check_before_reporting(Conn(), 1, s)
    assert len(u.checks) == 1 and queue == []


def test_a_run_whose_last_vehicle_had_parts_does_not_check_the_site(monkeypatch, queue):
    u = ending(monkeypatch)
    s = FailureStreaks()
    s.record("gone", 41, "x")
    s.ok()
    u._check_before_reporting(Conn(), 1, s)
    assert u.checks == []


def test_a_run_that_used_up_its_site_checks_does_not_end_on_one_more(monkeypatch, queue):
    u = ending(monkeypatch, checks_made=MAX_SITE_CHECKS)  # they all passed, or the run would have stopped
    s = FailureStreaks()
    s.record("empty", 41, "x")
    u._check_before_reporting(Conn(), 1, s)
    assert u.checks == []


# ── odd rows in real page markup ───────────────────────────────────────────────────────────


DIAGRAM_PAGE = """
<div class="page-bread-crumbs"><a>Home</a><a>Vehicle</a><a>Fuse Box</a></div>
<div class="part-group-container">
  <img class="parts-diagram" data-src="https://cdn.example/diagram-1.png">
  <div class="all-parts-table-container">
    <div class="catalog-product"><div class="reference-code-col">1</div>
      <div class="product-details-col"><div class="product-partnum"><a href="/oem-parts/a-1">A-1</a></div></div></div>
    <div class="catalog-product"><div class="reference-code-col">2</div>
      <div class="product-details-col"><div class="product-partnum">no longer sold</div></div></div>
    <div class="catalog-product">
      <div class="product-details-col"><div class="product-partnum"><a href="/oem-parts/b-2">B-2</a></div></div></div>
  </div>
</div>"""


def test_diagram_rows_without_a_part_link_are_skipped_and_the_rest_read():
    diag, parts = CachedParser(GM).parse_cached_page(
        DIAGRAM_PAGE, PageType.DIAGRAMS, {"base_car_url": SIERRA, "category_page_url": SIERRA + "/fuse"})
    assert parts == {"A-1": GM + "/oem-parts/a-1", "B-2": GM + "/oem-parts/b-2"}
    d = diag["diagrams"][0]
    assert d["img"] == "diagram-1.png" and d["alt_text"] == "" and d["parts"] == {"1": ["A-1"], "": ["B-2"]}


def test_category_links_without_href_or_absolute_are_handled():
    html = """<div class="oem-sidebar-categories"><div class="category-parts"><div class="card parts">
      <a>no href</a><a href="#top">anchor</a><a href="/v/2026/x/y/engine">rel</a>
      <a href="https://www.gmpartsdirect.com/v/2026/x/y/body">abs</a></div></div></div>"""
    cats = CachedParser(GM).parse_cached_page(html, PageType.CATEGORIES)
    assert [c["url"] for c in cats] == [GM + "/v/2026/x/y/engine", GM + "/v/2026/x/y/body"]


def test_malformed_product_data_is_a_skipped_part():
    html = '<script id="product_data">{"title": "x", </script>'
    assert CachedParser(GM).parse_cached_page(html, PageType.PART)["skipped"] is True


# ── values that don't fit their columns ────────────────────────────────────────────────────


@pytest.mark.parametrize("raw,value", [(12.5, 12.5), (3, 3.0), ("1,234.50", 1234.5), ("$12.00", 12.0),
                                       ("call for price", None), ("", None), (None, None), (True, None)])
def test_prices_are_numbers_or_nothing(raw, value):
    assert as_number(raw) == value


def test_cut_trims_text_and_leaves_the_rest():
    assert cut("x" * 600, 500) == "x" * 500 and cut(None, 5) is None and cut(7, 5) == 7


# ── the VPN check doesn't hang on one outside service ──────────────────────────────────────


def ip_services(monkeypatch, answers):
    """answers[(url, proxied)] → ip, or an exception to raise."""
    monkeypatch.setattr(vpn, "proxy_url", lambda: "http://proxy:8118")
    asked = []

    def fake_ip(_session, url, proxies, _timeout):
        asked.append((url, proxies is not None))
        a = answers.get((url, proxies is not None), ConnectionError("down"))
        if isinstance(a, Exception):
            raise vpn.requests.ConnectionError(str(a))
        return a
    monkeypatch.setattr(vpn, "_ip", fake_ip)
    return asked


def test_vpn_check_falls_back_to_the_next_ip_service(monkeypatch):
    amazon = vpn.IP_URLS[1]
    asked = ip_services(monkeypatch, {(amazon, True): "203.0.113.7", (amazon, False): "198.51.100.1"})
    assert vpn.check() == "203.0.113.7"
    assert asked == [(vpn.IP_URLS[0], True), (amazon, True), (amazon, False)]  # same service for both probes


def test_vpn_check_still_catches_a_leak(monkeypatch):
    first = vpn.IP_URLS[0]
    ip_services(monkeypatch, {(first, True): "198.51.100.1", (first, False): "198.51.100.1"})
    with pytest.raises(vpn.VpnUnavailable, match="home IP"):
        vpn.check()


def test_vpn_check_with_every_service_down_is_unavailable(monkeypatch):
    ip_services(monkeypatch, {})
    with pytest.raises(vpn.VpnUnavailable) as ex:
        vpn.check()
    assert all(url in str(ex.value) for url in vpn.IP_URLS)
