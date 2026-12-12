"""Dead category links (GM 2026 Silverado), vehicles gone from the site (Volvo 2023 renamed engine slugs),
queue rows on an old domain (Mazda) and the run's failure streaks. No browser, network or database.
Cases from the prod runs of 2026-12-01 (gm, volvo) and 2026-12-03 (mazda)."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import scraper_v2  # noqa: E402
from scraper_v2 import (  # noqa: E402
    MAX_CONSECUTIVE_FAILURES, MAX_CONSECUTIVE_GONE, FailureStreaks, PageNotFound, UpdaterV2, VehicleGone,
    VehicleMoved, _on_site,
)
from utils.Constants import PageType  # noqa: E402
from utils.Exceptions import PageRetrievalError  # noqa: E402
from writer import Target  # noqa: E402

GM = "https://www.gmpartsdirect.com"
SILVERADO = GM + "/v-2026-chevrolet-silverado-1500--lt--2-7l-l4-gas"


class FakeParser:
    def __init__(self, categories):
        self.categories = categories

    def parse_cached_page(self, page, page_type, extra=None):
        if page_type == PageType.CATEGORIES:
            return [{"url": u} for u in self.categories]
        if page_type == PageType.DIAGRAMS:
            return {"diagrams": []}, {f"PN-{page}": f"{GM}/oem-parts/pn-{page}"}
        if page_type == PageType.PART:
            return {"images": []}
        raise AssertionError(page_type)


def updater(base_url, pages, categories=(), final_urls=None):
    """An UpdaterV2 whose get_page serves `pages` (url → html, or an exception to raise) and reports
    `final_urls[url]` (default: url) as where the browser ended up."""
    u = object.__new__(UpdaterV2)  # skip __init__: it needs real service URLs
    u.base_url = base_url
    u.parser = FakeParser(list(categories))
    u.fetched = []
    final_urls = final_urls or {}

    def get_page(url, **_kw):
        u.fetched.append(url)
        u.last_final_url = final_urls.get(url, url)
        result = "part" if "/oem-parts/" in url else pages[url]
        if isinstance(result, Exception):
            raise result
        return result
    u.get_page = get_page
    u._check_deadline = lambda: None
    u._known_parts = lambda mfr, numbers: set()
    return u


def target(url):
    return Target(1, 1, "2026", "chevrolet", "silverado-1500", "lt", "2-7l-l4-gas", url)


def test_a_dead_category_link_is_skipped_not_the_vehicle():
    cats = [f"{SILVERADO}/cat-{i}" for i in range(20)]
    dead = f"{SILVERADO}/electrical--fuse-relay"
    pages = {SILVERADO: "vehicle", dead: PageNotFound(f"page not found: {dead}"), **{c: c[-5:] for c in cats}}
    u = updater(GM, pages, categories=cats[:10] + [dead] + cats[10:])
    v = u.crawl(target(SILVERADO))
    assert len(v.diagrams) == 20 and len(v.part_numbers) == 20


def test_too_many_dead_categories_fail_the_vehicle():
    cats = [f"{SILVERADO}/cat-{i}" for i in range(10)]
    pages = {SILVERADO: "vehicle", **{c: PageNotFound(c) for c in cats[:2]}, **{c: "ok" for c in cats[2:]}}
    u = updater(GM, pages, categories=cats)
    with pytest.raises(PageNotFound, match="2 of 10 category pages not found"):
        u.crawl(target(SILVERADO))
    assert not isinstance(PageNotFound("x"), VehicleGone)  # a normal failure, on the normal streak


def test_a_category_fetch_failure_still_fails_the_vehicle():
    # Timeouts/5xx after retries are not dead links: the vehicle fails and goes again later.
    cat = f"{SILVERADO}/body"
    u = updater(GM, {SILVERADO: "vehicle", cat: PageRetrievalError("timed out")}, categories=[cat])
    with pytest.raises(PageRetrievalError) as info:
        u.crawl(target(SILVERADO))
    assert not isinstance(info.value, PageNotFound)


VOLVO = "https://www.volvocarsoempartsdirect.com"


def test_redirect_to_its_own_model_page_is_gone():
    url = VOLVO + "/v-2023-volvo-xc40--b4-ultimate--2-0l-l4-mild-hybrid-ev-gas-mhev"
    u = updater(VOLVO, {url: "model page"}, final_urls={url: VOLVO + "/v-2023-volvo-xc40"})
    with pytest.raises(VehicleGone):
        u.crawl(target(url))


def test_recharge_model_page_is_gone_too():
    url = VOLVO + "/v-2023-volvo-xc40-recharge--core--battery-ev-ev-bev"
    u = updater(VOLVO, {url: "model page"}, final_urls={url: VOLVO + "/v-2023-volvo-xc40-recharge"})
    with pytest.raises(VehicleGone):
        u.crawl(target(url))


def test_redirect_to_the_model_year_picker_is_gone():
    # Prod's 2024 MX-30 EV row, moved onto the new store, lands on the model's years page (2026-12-10).
    url = MAZDA + "/v-2024-mazda-mx-30-ev--base--electric"
    u = updater(MAZDA, {url: "years page"}, final_urls={url: MAZDA + "/v-mazda-mx-30-ev"})
    with pytest.raises(VehicleGone):
        u.crawl(target(url))


@pytest.mark.parametrize("final,wanted,gone", [
    ("/v-2023-volvo-xc40", "/v-2023-volvo-xc40--b4-ultimate--2-0l-l4-mild-hybrid-ev-gas-mhev", True),
    ("/v-mazda-mx-30-ev", "/v-2024-mazda-mx-30-ev--base--electric", True),
    ("/v-mazda-mx-30", "/v-2024-mazda-mx-30-ev--base--electric", False),   # another model
    ("/v-2024-mazda-mx-30-ev", "/v-2024-mazda-mx-30-ev", False),           # not a vehicle page
    ("", "/v-2024-mazda-mx-30-ev--base--electric", False),                 # homepage
    ("/v-2023-volvo-xc40-recharge", "/v-2023-volvo-xc40--core--x", False),  # a longer model name
])
def test_is_model_page(final, wanted, gone):
    assert scraper_v2._is_model_page(final, wanted) is gone


def test_redirect_elsewhere_is_still_a_plain_move():
    url = VOLVO + "/v-2023-volvo-xc40--b4-ultimate--2-0l-l4-mild-hybrid-ev-gas-mhev"
    u = updater(VOLVO, {url: "x"}, final_urls={url: VOLVO + "/v-2023-volvo-xc4"})  # a prefix, not the model
    with pytest.raises(VehicleMoved) as info:
        u.crawl(target(url))
    assert not isinstance(info.value, VehicleGone)


def test_vehicle_page_not_found_is_gone():
    url = VOLVO + "/v-2023-volvo-s60--b5-plus--2-0l-l4-mild-hybrid-ev-gas-mhev"
    u = updater(VOLVO, {url: PageNotFound(f"page not found: {url}")})
    with pytest.raises(VehicleGone):
        u.crawl(target(url))


MAZDA = "https://www.mazdapartdirect.com"


def test_old_domain_queue_row_is_fetched_on_the_config_domain():
    old = "https://www.mazdapartsdirect.com/v-2024-mazda-mx-30-ev--base--electric"
    new = MAZDA + "/v-2024-mazda-mx-30-ev--base--electric"
    u = updater(MAZDA, {new: f'<div class="{scraper_v2.CATEGORY_SIDEBAR.split(".", 1)[1]}"></div>'}, categories=[])
    t = target(old)
    with pytest.raises(scraper_v2.NoCatalog):  # an empty category list: enough to see the fetch
        u.crawl(t)
    assert u.fetched == [new] and t.page_url == new


@pytest.mark.parametrize("url,expected", [
    ("https://www.mazdapartsdirect.com/v-2024-x?a=1", MAZDA + "/v-2024-x?a=1"),
    (MAZDA + "/v-2024-x", MAZDA + "/v-2024-x"),
    (None, None),
])
def test_on_site(url, expected):
    assert _on_site(url, MAZDA) == expected


def test_failure_streak_reaches_its_limit_at_five():
    s = FailureStreaks()
    hits = [s.record("failed", i, f"page not found {i}") for i in range(MAX_CONSECUTIVE_FAILURES)]
    assert hits == [False] * (MAX_CONSECUTIVE_FAILURES - 1) + [True]
    assert s.describe("failed").startswith(f"{MAX_CONSECUTIVE_FAILURES} vehicles failed in a row; last: ")


def test_gone_vehicles_have_their_own_longer_streak():
    s = FailureStreaks()
    for i in range(MAX_CONSECUTIVE_GONE - 1):
        assert s.record("gone", i, "redirected to its model page") is False
    assert s.record("failed", 99, "x") is False  # neither streak resets the other
    assert s.record("gone", 100, "again") is True
    assert s.describe("gone").startswith(f"{MAX_CONSECUTIVE_GONE} vehicles gone from the site in a row")


def test_a_vehicle_with_parts_resets_every_streak():
    s = FailureStreaks()
    for i in range(MAX_CONSECUTIVE_FAILURES - 1):
        s.record("failed", i, "x")
    s.record("gone", 50, "y")
    s.record("empty", 51, "z")
    s.ok()
    assert s.ids == {"failed": [], "gone": [], "empty": []}


def test_a_passed_site_check_doubles_the_limit():
    s = FailureStreaks()
    for i in range(MAX_CONSECUTIVE_FAILURES):
        s.record("failed", i, "x")
    s.passed("failed")
    assert s.ids["failed"] == []
    assert [s.record("failed", 10 + i, "x") for i in range(2 * MAX_CONSECUTIVE_FAILURES)][-2:] == [False, True]
