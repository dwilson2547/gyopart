"""Page reads during a script redirect, aftermarket-only vehicles, and discovery's make filter and
per-vehicle skip (no browser, no network, no database)."""
import os
import sys
from datetime import datetime, timedelta, timezone

import psycopg2
import pytest
from playwright.sync_api import Error as PlaywrightError

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import discovery  # noqa: E402
import scraper_v2  # noqa: E402
from scraper_v2 import CONTENT_ATTEMPTS, NotOem, RunStats, UpdaterV2  # noqa: E402
from writer import Target  # noqa: E402

NAVIGATING = "Page.content: Unable to retrieve content because the page is navigating and changing the content."


class NavigatingPage:
    def __init__(self, busy_reads):
        self.busy_reads = busy_reads
        self.waits = 0
        self.url = "https://example.test/v-2026-x/categories"

    def content(self):
        if self.busy_reads:
            self.busy_reads -= 1
            raise PlaywrightError(NAVIGATING)
        return "<html>ok</html>"

    def wait_for_load_state(self, _state, timeout=None):
        self.waits += 1


def bare_updater(page=None, base_url="https://example.test"):
    u = object.__new__(UpdaterV2)  # skip __init__: it needs real service URLs
    u._page = page
    u.base_url = base_url  # crawl() moves queue URLs onto this host
    return u


def test_content_waits_out_a_self_started_navigation():
    page = NavigatingPage(busy_reads=2)
    assert bare_updater(page)._content() == "<html>ok</html>"
    assert page.waits == 2


def test_content_gives_up_after_the_attempt_limit():
    page = NavigatingPage(busy_reads=CONTENT_ATTEMPTS)
    with pytest.raises(PlaywrightError):
        bare_updater(page)._content()


def test_read_rides_out_an_evaluate_losing_its_document():
    # Nissan's homepage redirects itself; the CSRF-token evaluate() lost its context (2026-10-14).
    page = NavigatingPage(busy_reads=0)
    calls = []

    def evaluate():
        calls.append(1)
        if len(calls) == 1:
            raise PlaywrightError("Page.evaluate: Execution context was destroyed, most likely because of a navigation")
        return "csrf-token"
    assert bare_updater(page)._read(evaluate) == "csrf-token"
    assert page.waits == 1


def test_content_does_not_retry_other_errors():
    class Broken(NavigatingPage):
        def content(self):
            raise PlaywrightError("Target page, context or browser has been closed")
    page = Broken(busy_reads=0)
    with pytest.raises(PlaywrightError):
        bare_updater(page)._content()
    assert page.waits == 0


def test_aftermarket_redirect_is_not_oem_not_a_failure():
    u = bare_updater(base_url="https://www.moparpartsproonline.com")
    url = "https://www.moparpartsproonline.com/v-2027-buick-envision--avenir--2-0l-l4-gas"

    def get_page(_url, **_kw):
        u.last_final_url = url + "/categories?brandType=aftermarket"
        return "<html></html>"
    u.get_page = get_page
    # Queue URLs have no /categories; the redirect adds it (2026-10-14: this was read as VehicleMoved).
    t = Target(1, 1, "2027", "buick", "envision", "avenir", "2-0l-l4-gas", url)
    with pytest.raises(NotOem):
        u.crawl(t)
    assert issubclass(NotOem, scraper_v2.NoCatalog)  # the run loop records it as no catalogue


MOPAR = [{"ui": "Buick", "url": "buick"}, {"ui": "Dodge", "url": "dodge", "primary_make": "1"},
         {"ui": "Ram", "url": "ram", "primary_make": "1"}]
TOYOTA = [{"ui": "Chevrolet", "url": "chevrolet"}, {"ui": "Scion", "url": "scion"},
          {"ui": "Subaru", "url": "subaru"}, {"ui": "Toyota", "url": "toyota"}]
GM = [{"ui": "Buick", "url": "buick"}, {"ui": "GMC", "url": "gmc"}]


@pytest.mark.parametrize("config,makes,expected", [
    ("fiat", MOPAR, ["dodge", "ram"]),        # flagged primary makes only
    ("toyota", TOYOTA, ["scion", "toyota"]),  # no flags: named list
    ("gm", GM, ["buick", "gmc"]),             # single-family site: everything
])
def test_oem_makes(config, makes, expected):
    assert [m["url"] for m in discovery.oem_makes(config, makes)] == expected


class FakeCursor:
    """Records SQL; raises uq_trim_name on the lookup insert for one trim; answers discovery's progress
    queries from `listed` (year row names already recorded) and `last_pass`."""

    def __init__(self, bad_trim=None, listed=(), last_pass=None):
        self.bad_trim = bad_trim
        self.listed = list(listed)
        self.last_pass = last_pass
        self.sql = []
        self.params = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, sql, params=None):
        self.sql.append(sql)
        self.params.append(params)
        if sql.startswith("INSERT INTO trim") and params[1] == self.bad_trim:
            raise psycopg2.IntegrityError('duplicate key value violates unique constraint "uq_trim_name"')

    def fetchone(self):
        last = self.sql[-1]
        if "RETURNING (xmax = 0)" in last:
            return (True,)
        if last.startswith("SELECT max(completed_at)"):
            return (self.last_pass,)
        return None  # lookups: nothing stored yet

    def fetchall(self):
        return [(name,) for name in self.listed if name in self.params[-1][0]]

    def runs_recorded(self):
        return [p[0] for sql, p in zip(self.sql, self.params) if sql.lstrip().startswith("INSERT INTO scrape_run")]


class FakeConn:
    def __init__(self, cur):
        self.cur = cur

    def cursor(self):
        return self.cur

    def commit(self):
        pass

    def rollback(self):
        pass


class FakeBuilder:
    """One make (Nissan), one model per year, two trims, one engine; records the years it was asked for."""
    ALL_MAKES_URL = "https://example.test/ajax/vehicle-picker/makes/all"
    current_year = 2026
    csrf_token = None
    years_fetched = []

    def __init__(self, *_a, years_to_refresh, **_k):
        self.minimum_year = self.current_year - years_to_refresh + 1

    def _build_params(self, step, *args):
        return (step, args)

    def _fetch_options(self, params, page=None):
        step, args = params
        if len(args) == 2:
            FakeBuilder.years_fetched.append(int(args[0]))
            return [{"ui": "Kicks", "url": "kicks"}]
        if len(args) == 3:
            return [{"ui": "Empower+", "url": "empower-plus"}, {"ui": "SV", "url": "sv"}]
        return [{"ui": "1.6L", "url": "1-6l"}]

    def _build_car_url(self, *parts):
        return "https://example.test/v-" + "-".join(map(str, parts))


class FakePage:
    def inner_text(self, _sel):
        return '[{"ui": "Nissan", "url": "nissan", "start_year": 1990, "end_year": 2027}]'

    def evaluate(self, _js):
        return None


class FakeUpdater:
    base_url = "https://example.test"
    config_name = "nissan"
    request_auth = None

    def __init__(self, discovery_years=1):
        self.discovery_years = discovery_years
        self.navigated = []
        self._page = FakePage()

    def _navigate(self, url):
        self.navigated.append(url)

    def _read(self, fn):
        return fn()


def run_discovery(monkeypatch, cur, discovery_years=1, out_of_time=lambda: False):
    FakeBuilder.years_fetched = []
    monkeypatch.setattr(discovery, "RecentTreeBuilder", FakeBuilder)
    u = FakeUpdater(discovery_years)
    d = discovery.Discovery(u, FakeConn(cur), mfr_id=1, out_of_time=out_of_time)
    return d, u, d.run()


def test_discovery_skips_a_vehicle_whose_lookups_conflict_and_carries_on(monkeypatch):
    cur = FakeCursor(bad_trim="empower-plus")
    d, _, complete = run_discovery(monkeypatch, cur)
    assert complete is True
    assert d.skipped == 2  # empower-plus in 2027 and 2026
    assert d.found == 2    # sv in both years
    assert "ROLLBACK TO SAVEPOINT vehicle" in cur.sql


def test_discovery_records_each_year_then_the_pass(monkeypatch):
    cur = FakeCursor()
    _, _, complete = run_discovery(monkeypatch, cur)
    assert complete is True
    assert cur.runs_recorded() == ["nissan:discovery:2027", "nissan:discovery:2026", "nissan:discovery"]


def test_discovery_resumes_after_the_years_an_earlier_run_listed(monkeypatch):
    # Audi needs 15-26 min per model year and ~2 h of window: every run restarted at 2027, re-listed the
    # same years through Cloudflare, and never reached the queue (2026-12-01).
    cur = FakeCursor(listed=["nissan:discovery:2027", "nissan:discovery:2026"])
    d, _, complete = run_discovery(monkeypatch, cur, discovery_years=3)  # 2027 down to 2024
    assert complete is True
    assert FakeBuilder.years_fetched == [2025, 2024]
    assert cur.runs_recorded() == ["nissan:discovery:2025", "nissan:discovery:2024", "nissan:discovery"]
    assert d.found == 4


def test_discovery_cut_off_mid_year_does_not_record_that_year(monkeypatch):
    calls = []

    def out_of_time():  # before 2027, after its model, before 2026, after its model
        calls.append(1)
        return len(calls) == 4
    cur = FakeCursor()
    _, _, complete = run_discovery(monkeypatch, cur, out_of_time=out_of_time)
    assert complete is False
    assert cur.runs_recorded() == ["nissan:discovery:2027"]  # 2026 is listed again next run


def test_discovery_with_every_year_listed_records_the_pass_without_the_site(monkeypatch):
    # A run that listed the last year but stopped before recording the pass.
    cur = FakeCursor(listed=["nissan:discovery:2027", "nissan:discovery:2026"])
    _, u, complete = run_discovery(monkeypatch, cur)
    assert complete is True
    assert u.navigated == [] and FakeBuilder.years_fetched == []
    assert cur.runs_recorded() == ["nissan:discovery"]


def test_years_listed_counts_only_rows_since_the_last_complete_pass():
    now = discovery.utcnow()
    cur = FakeCursor(last_pass=now - timedelta(days=3))
    discovery.years_listed(cur, "audi", range(2027, 2019, -1), interval_days=30)
    names, since = cur.params[-1]
    assert since == now - timedelta(days=3)
    assert names[0] == "audi:discovery:2027" and len(names) == 8


def test_years_listed_ignores_a_stale_unfinished_pass():
    cur = FakeCursor(last_pass=None)
    before = discovery.utcnow()
    discovery.years_listed(cur, "audi", range(2027, 2019, -1), interval_days=30)
    _, since = cur.params[-1]
    assert before - timedelta(days=30, seconds=5) < since <= discovery.utcnow() - timedelta(days=30)


class PickerPage:
    """Answers the picker's in-page fetch with a fixed sequence of (status, body)."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = 0

    def evaluate(self, _js, _args):
        self.calls += 1
        status, body = self.responses.pop(0)
        return {"status": status, "body": body}


class FakeRequestAuth:
    def __init__(self):
        self.statuses = []

    def acquire(self, _domain):
        auth = self

        class Permit:
            status = None

            def set_status(self, code):
                self.status = code

            def __enter__(self):
                return self

            def __exit__(self, *_):
                auth.statuses.append(self.status)
        return Permit()


BLOCK_PAGE = "<title>Attention Required! | Cloudflare</title><h1>Sorry, you have been blocked</h1>"
CHALLENGE = "<title>Just a moment...</title>"


def _picker(monkeypatch):
    import recent_tree_builder
    monkeypatch.setattr(recent_tree_builder.time, "sleep", lambda _s: None)
    auth = FakeRequestAuth()
    return recent_tree_builder.RecentTreeBuilder("https://example.test", 1, auth, current_year=2026), auth


def test_picker_stops_at_a_cloudflare_block_without_retrying(monkeypatch):
    from utils.Exceptions import Browser403Error
    builder, auth = _picker(monkeypatch)
    page = PickerPage((403, BLOCK_PAGE))
    with pytest.raises(Browser403Error):
        builder._fetch_options({"step": "model"}, page=page)
    assert page.calls == 1
    assert auth.statuses == [403]  # request-auth still backs the domain off


def test_picker_retries_a_cloudflare_challenge(monkeypatch):
    builder, auth = _picker(monkeypatch)
    page = PickerPage((403, CHALLENGE), (200, '[{"ui": "A4", "url": "a4"}]'))
    assert builder._fetch_options({"step": "model"}, page=page) == [{"ui": "A4", "url": "a4"}]
    assert page.calls == 2


@pytest.mark.parametrize("error", ["Browser403Error", "Browser429Error"])
def test_block_during_discovery_stops_the_run_as_blocked(monkeypatch, error):
    from utils import Exceptions
    from scraper_v2 import RunStopped

    class Blocked:
        def __init__(self, *_a, **_k):
            pass

        def run(self):
            raise getattr(Exceptions, error)("picker blocked by Cloudflare (403)")
    monkeypatch.setattr(discovery, "Discovery", Blocked)
    u = bare_updater()
    u.discovery = "force"
    u.config_name = "audi"
    u.deadline = None
    navigated = []
    u._navigate = navigated.append
    with pytest.raises(RunStopped) as stopped:
        u._discover(FakeConn(FakeCursor()), mfr_id=1)
    assert stopped.value.exit_code == 65
    assert navigated == []  # straight out: no more requests on a blocked exit


def test_crawl_stops_mid_vehicle_at_the_deadline():
    from datetime import datetime, timedelta, timezone
    from scraper_v2 import DeadlineReached, PageType

    u = bare_updater()
    url = "https://example.test/v-2026-bmw-x5--base--3-0l-l6-gas"
    u.deadline = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1)
    fetched = []

    def get_page(page_url, **_kw):
        fetched.append(page_url)
        u.last_final_url = page_url
        if len(fetched) == 2:  # the vehicle has started; the clock runs out
            u.deadline = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=1)
        return "<html></html>"

    class Parser:
        def parse_cached_page(self, _html, page_type, _vars=None):
            if page_type == PageType.CATEGORIES:
                return [{"url": url + "/c1"}, {"url": url + "/c2"}]
            return {"diagrams": []}, {}

    u.get_page = get_page
    u.parser = Parser()
    t = Target(1, 1, "2026", "bmw", "x5", "base", "3-0l-l6-gas", url)
    with pytest.raises(DeadlineReached):
        u.crawl(t)
    assert fetched == [url, url + "/c1"]  # stopped before the second category


def test_no_deadline_never_stops():
    u = bare_updater()
    u.deadline = None
    u._check_deadline()


def _timed_updater(minutes_left: float):
    u = bare_updater()
    u.max_vehicles = None
    u.stats = RunStats()
    u.deadline = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=minutes_left)
    return u


def test_starts_another_vehicle_with_less_left_than_a_vehicle_takes():
    # 40 min left, vehicles taking ~2 h: start anyway — if the deadline cuts it off it is released and
    # resumes from webcache next run, instead of the window sitting idle.
    u = _timed_updater(40)
    assert u._time_left_for_another()


def test_stops_starting_vehicles_in_the_last_minutes():
    u = _timed_updater(2)
    assert not u._time_left_for_another()
    assert u.stats.stop_reason == "deadline"
