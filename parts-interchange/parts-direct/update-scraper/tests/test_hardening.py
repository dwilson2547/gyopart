"""Hardening of 2026-12-10: tell a changed site from bad rows (site check), gone vehicles, empty or unreadable
pages, flaky connections, odd page rows. No browser, network or database; the pages in fixtures/ are real
(GM 2027 Enclave: a vehicle with nothing to sell; Subaru 2023 Solterra under a stale engine slug: the
model's trims picker)."""
import contextlib
import os
import sys

import pytest
from playwright.sync_api import Error as PlaywrightError

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import scraper_v2  # noqa: E402
import vpn  # noqa: E402
import work_queue  # noqa: E402
from scraper_v2 import (  # noqa: E402
    MAX_CONSECUTIVE_EMPTY, MAX_CONSECUTIVE_FAILURES, MAX_CONSECUTIVE_GONE, MAX_SITE_CHECKS, DeadlineReached,
    REFERENCE_VEHICLES, FailureStreaks, NoCatalog, PageFetchError, RedirectedAway, RunStats, RunStopped, SiteMoved,
    UnrecognisedPage, UpdaterV2, VehicleGone, VehicleMoved, _no_categories,
)
from utils.CachedParser import CachedParser  # noqa: E402
from utils.Constants import PageType  # noqa: E402
from utils.Exceptions import Browser403Error, Browser429Error, PageRetrievalError, SiteUnavailableError  # noqa: E402
from writer import ScrapedVehicle, Target, WriteStats, as_number, cut  # noqa: E402

FIX = os.path.join(os.path.dirname(__file__), "fixtures")
GM = "https://www.gmpartsdirect.com"
ENCLAVE = GM + "/v-2027-buick-enclave--avenir--2-5l-l4-gas"
SUBARU = "https://www.subarudirectwholesale.com"
SOLTERRA = SUBARU + "/v-2023-subaru-solterra--limited--battery-ev-ev-bev"


def fixture(name):
    return open(os.path.join(FIX, name), encoding="utf-8", errors="ignore").read()


def target(url=ENCLAVE, year="2027", tid=1):
    return Target(tid, 1, year, "buick", "enclave", "avenir", "2-5l-l4-gas", url)


# ── what a vehicle page without categories means ──────────────────────────────────────────────


def test_vehicle_with_nothing_to_sell_is_no_catalogue():
    ex = _no_categories(fixture("no_catalogue_page.html"), "/v-2027-buick-enclave--avenir--2-5l-l4-gas")
    assert type(ex) is NoCatalog


def test_stale_slug_showing_the_models_trims_page_is_gone():
    # Recorded as "no catalogue" until 2026-12-10, which with refresh off is final.
    ex = _no_categories(fixture("trims_page.html"), "/v-2023-subaru-solterra--limited--battery-ev-ev-bev")
    assert isinstance(ex, VehicleGone) and "/v-2023-subaru-solterra" in str(ex)


def test_page_without_a_category_list_is_unrecognised_not_empty():
    ex = _no_categories("<html><head><title>Parts</title></head><body><div class='main'></div></body></html>",
                        "/v-2027-buick-enclave--avenir--2-5l-l4-gas")
    assert isinstance(ex, UnrecognisedPage)


def crawler(base, pages, parser=None, final_urls=None):
    """An UpdaterV2 whose get_page serves `pages` (url → html or exception) and records each call's kwargs."""
    u = object.__new__(UpdaterV2)  # skip __init__: it needs real service URLs
    u.base_url = base
    u.parser = parser or CachedParser(base)
    u.calls = []
    final_urls = final_urls or {}

    def get_page(url, **kw):
        u.calls.append((url, kw))
        u.last_final_url = final_urls.get(url, url)
        result = pages[url] if url in pages else pages.get("*part*", "part")
        if isinstance(result, Exception):
            raise result
        return result
    u.get_page = get_page
    u._check_deadline = lambda: None
    u._known_parts = lambda mfr, numbers: set()
    return u


def test_crawl_records_a_real_empty_vehicle_as_no_catalogue():
    u = crawler(GM, {ENCLAVE: fixture("no_catalogue_page.html")})
    with pytest.raises(NoCatalog):
        u.crawl(target())


def test_crawl_of_a_stale_slug_is_gone():
    u = crawler(SUBARU, {SOLTERRA: fixture("trims_page.html")})
    with pytest.raises(VehicleGone):
        u.crawl(target(SOLTERRA, "2023"))


@pytest.mark.parametrize("final", ["/", "/login", "/region-select?next=/v-2027-buick"])
def test_a_redirect_off_the_vehicle_pages_is_a_retried_failure_not_gone(final):
    # A hiccup that sends a vehicle to the homepage must not drop it from the queue for good.
    u = crawler(GM, {ENCLAVE: "x"}, final_urls={ENCLAVE: GM + final})
    with pytest.raises(RedirectedAway):
        u.crawl(target())


def test_a_redirect_to_another_vehicle_page_is_still_a_move():
    u = crawler(GM, {ENCLAVE: "x"}, final_urls={ENCLAVE: GM + "/v-2027-buick-enclave--avenir--2-5l-l4-turbo"})
    with pytest.raises(VehicleMoved):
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
    cats = [f"{ENCLAVE}/c{i}" for i in range(4)]
    u = crawler(GM, {ENCLAVE: "vehicle", **{c: f"unreadable{i}" for i, c in enumerate(cats)}}, Parser(cats))
    with pytest.raises(UnrecognisedPage, match="none of 4 category pages"):
        u.crawl(target())


def test_one_unreadable_category_page_among_good_ones_is_fine():
    cats = [f"{ENCLAVE}/c{i}" for i in range(4)]
    pages = {ENCLAVE: "vehicle", cats[0]: "unreadable0", **{c: f"ok{i}" for i, c in enumerate(cats[1:], 1)}}
    v = crawler(GM, pages, Parser(cats)).crawl(target())
    assert len(v.part_numbers) == 3


@pytest.mark.parametrize("part", [["not", "a", "dict"], {"title": "x", "images": ["odd", {"main": "also odd"}]}])
def test_an_odd_part_page_is_skipped_or_read_not_a_failed_vehicle(part):
    cats = [f"{ENCLAVE}/c0"]
    u = crawler(GM, {ENCLAVE: "vehicle", cats[0]: "ok"}, Parser(cats, part=part))
    u.images = type("Images", (), {"submit": lambda *a: None})()
    v = u.crawl(target())
    assert list(v.parts) == ["PN-ok"]


def test_newest_years_read_their_vehicle_and_category_pages_again_after_the_recheck_interval():
    cats = [f"{ENCLAVE}/c0"]
    u = crawler(GM, {ENCLAVE: "vehicle", cats[0]: "ok"}, Parser(cats))
    u.recent_from_year, u.recheck_days = 2026, 30
    u.crawl(target(year="2027"))
    ages = {url: kw.get("max_age", "run default") for url, kw in u.calls}
    assert ages[ENCLAVE] == ages[cats[0]] == 30 * 86400
    assert ages[f"{GM}/oem-parts/pn-ok"] == "run default"  # part pages: read once, kept forever


def test_older_years_use_the_cache_however_old():
    cats = [f"{ENCLAVE}/c0"]
    u = crawler(GM, {ENCLAVE: "vehicle", cats[0]: "ok"}, Parser(cats))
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


@pytest.mark.parametrize("ex", [SiteMoved("www.a.com redirects to www.b.com"), Browser403Error("x")])
def test_other_site_level_errors_on_one_vehicle_are_checked_too(monkeypatch, queue, ex):
    u = worker(monkeypatch, raising(ex))
    assert u._work_one(Conn(), 1, target(tid=9), FailureStreaks()) == "next"
    assert queue == [("mark_failed", 9)]


@pytest.mark.parametrize("ex", [VehicleGone("redirected to its model page"),
                                VehicleMoved("redirected to /v-2022-mercedes-benz-eqs-580--4matic--electric")])
def test_gone_and_moved_vehicles_are_recorded_as_gone_not_failed(monkeypatch, queue, ex):
    u = worker(monkeypatch, raising(ex))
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
    changed = RunStopped(65, "site check: a vehicle known to have parts leads to /v-2024-x")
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


def test_a_failed_streak_on_a_broken_site_stops_without_reopening(monkeypatch, queue):
    broken = RunStopped(65, "site check: x")
    u = worker(monkeypatch, raising(PageRetrievalError("timed out")), site_check=broken)
    s = FailureStreaks()
    for tid in range(MAX_CONSECUTIVE_FAILURES - 1):
        u._work_one(Conn(), 1, target(tid=tid), s)
    with pytest.raises(RunStopped, match=f"^{MAX_CONSECUTIVE_FAILURES} vehicles failed in a row"):
        u._work_one(Conn(), 1, target(tid=99), s)
    assert not any(c[0] == "reopen" for c in queue)  # failed rows retry on their own backoff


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


def test_a_failed_check_puts_back_every_row_recorded_gone_or_empty_since_the_last_good_vehicle(monkeypatch, queue):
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
    assert queue[-1] == ("reopen", [1, 2, 3])


def test_a_challenge_on_a_changed_site_puts_back_rows_recorded_gone_or_empty(monkeypatch, queue):
    s = FailureStreaks()
    worker(monkeypatch, raising(NoCatalog()))._work_one(Conn(), 1, target(tid=2), s)
    down = worker(monkeypatch, raising(Browser403Error("x")), site_check=RunStopped(65, "site check: x"))
    with pytest.raises(RunStopped):
        down._work_one(Conn(), 1, target(tid=5), s)
    assert queue[-2:] == [("release", 5), ("reopen", [2])]


def test_a_redirect_off_the_vehicle_pages_fails_the_vehicle(monkeypatch, queue):
    u = worker(monkeypatch, raising(RedirectedAway("redirected off the vehicle pages to https://x/")))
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


# ── the site check itself ──────────────────────────────────────────────────────────────────


def checker(monkeypatch, ref, pages, homepage="<html>home</html>", final_urls=None):
    u = object.__new__(UpdaterV2)
    u.base_url = GM
    u._site_checks = 0
    u.parser = Parser([f"{ref}/c0", f"{ref}/c1"]) if ref else None
    u.navigated = []
    u._navigate_retrying = lambda url: u.navigated.append(url)
    u._content = lambda: homepage
    u.calls = []
    final_urls = final_urls or {}

    def get_page(url, **kw):
        u.calls.append((url, kw))
        u.last_final_url = final_urls.get(url, url)
        result = pages.get(url, "ok")
        if isinstance(result, Exception):
            raise result
        return result
    u.get_page = get_page
    refs = [ref] if isinstance(ref, str) else list(ref or [])
    monkeypatch.setattr(work_queue, "reference_vehicles", lambda cur, mfr, exclude, limit: refs[:limit])
    return u


class HomeParser(Parser):
    def __init__(self, categories, challenge=False):
        super().__init__(categories)
        self.challenge = challenge

    def check_page(self, _html):
        if self.challenge:
            raise SiteUnavailableError("Just a moment...")
        return True


REF = GM + "/v-2025-chevrolet-tahoe--lt--5-3l-v8-gas"


def test_site_check_passes_when_a_vehicle_known_to_have_parts_still_reads(monkeypatch):
    u = checker(monkeypatch, REF, {REF: "vehicle"})
    u.parser = HomeParser([f"{REF}/c0"])
    assert u._site_check(Conn(), 1, 99, 65) is None
    assert u.navigated == [GM]
    assert all(kw == {"live": True} for _url, kw in u.calls)  # never trust the cache for this


def test_site_check_fails_when_the_reference_vehicle_shows_no_categories(monkeypatch):
    u = checker(monkeypatch, REF, {REF: "vehicle"})
    u.parser = HomeParser([])
    stop = u._site_check(Conn(), 1, 99, 65)
    assert stop.exit_code == 65 and "markup changed" in stop.reason


def test_site_check_fails_when_the_reference_vehicle_shows_no_parts(monkeypatch):
    u = checker(monkeypatch, REF, {REF: "vehicle", f"{REF}/c0": "unreadable", f"{REF}/c1": "unreadable"})
    u.parser = HomeParser([f"{REF}/c0", f"{REF}/c1"])
    assert "no parts on the first category pages" in u._site_check(Conn(), 1, 99, 65).reason


def test_site_check_fails_when_the_reference_vehicle_leads_elsewhere(monkeypatch):
    u = checker(monkeypatch, REF, {REF: "vehicle"}, final_urls={REF: GM + "/v-2025-chevrolet-tahoe"})
    u.parser = HomeParser([f"{REF}/c0"])
    stop = u._site_check(Conn(), 1, 99, 65)
    assert stop.exit_code == 65 and "leads to" in stop.reason


def test_site_check_without_a_reference_vehicle_stops_as_the_caller_says(monkeypatch):
    for unchecked in (65, 75):
        u = checker(monkeypatch, None, {})
        u.parser = HomeParser([])
        assert u._site_check(Conn(), 1, 99, unchecked).exit_code == unchecked
    u = checker(monkeypatch, None, {})
    u.parser = HomeParser([])
    assert u._site_check(Conn(), 1, 99, None) is None and u.navigated == [GM]


REF2, REF3 = GM + "/v-2025-gmc-sierra-1500--slt--5-3l-v8-gas", GM + "/v-2024-cadillac-xt5--luxury--3-6l-v6-gas"


def test_one_renamed_reference_vehicle_does_not_read_as_a_changed_site(monkeypatch):
    u = checker(monkeypatch, [REF, REF2, REF3], {}, final_urls={REF: GM + "/v-2025-chevrolet-tahoe"})
    u.parser = HomeParser([f"{REF}/c0"])
    assert u._site_check(Conn(), 1, 99, 65) is None
    assert [url for url, _kw in u.calls if url in (REF, REF2, REF3)] == [REF, REF2]  # stops at the first good one


def test_every_reference_vehicle_failing_is_a_changed_site(monkeypatch):
    u = checker(monkeypatch, [REF, REF2, REF3], {})
    u.parser = HomeParser([])
    stop = u._site_check(Conn(), 1, 99, 65)
    assert stop.exit_code == 65 and REF in stop.reason and "and 2 more" in stop.reason
    assert REFERENCE_VEHICLES == 3


def test_site_check_on_a_challenged_homepage_stops_as_transient(monkeypatch):
    u = checker(monkeypatch, REF, {REF: "vehicle"})
    u.parser = HomeParser([f"{REF}/c0"], challenge=True)
    stop = u._site_check(Conn(), 1, 99, 65)
    assert stop.exit_code == 75 and "site unavailable" in stop.reason


def test_site_checks_are_capped_per_run(monkeypatch):
    u = checker(monkeypatch, REF, {REF: "vehicle"})
    u.parser = HomeParser([f"{REF}/c0"])
    for _ in range(MAX_SITE_CHECKS):
        assert u._site_check(Conn(), 1, 99, 65) is None
    stop = u._site_check(Conn(), 1, 99, 65)
    assert stop.exit_code == 75 and u.navigated == [GM] * MAX_SITE_CHECKS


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
        DIAGRAM_PAGE, PageType.DIAGRAMS, {"base_car_url": ENCLAVE, "category_page_url": ENCLAVE + "/fuse"})
    assert parts == {"A-1": GM + "/oem-parts/a-1", "B-2": GM + "/oem-parts/b-2"}
    d = diag["diagrams"][0]
    assert d["img"] == "diagram-1.png" and d["alt_text"] == "" and d["parts"] == {"1": ["A-1"], "": ["B-2"]}


def test_category_links_without_href_or_absolute_are_handled():
    html = """<div class="oem-sidebar-categories"><div class="category-parts"><div class="card parts">
      <a>no href</a><a href="#top">anchor</a><a href="/v-x/engine">rel</a>
      <a href="https://www.gmpartsdirect.com/v-x/body">abs</a></div></div></div>"""
    cats = CachedParser(GM).parse_cached_page(html, PageType.CATEGORIES)
    assert [c["url"] for c in cats] == [GM + "/v-x/engine", GM + "/v-x/body"]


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
