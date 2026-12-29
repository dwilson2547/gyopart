"""Dead category links (GM 2026 Silverado) and the run's failure streaks. No browser, network or database.
Cases from the prod runs of 2026-12-01 (gm, volvo)."""
import pytest
from fake_site import GM, fake_site, parts_page, target

from scraper_v2 import (
    MAX_CONSECUTIVE_FAILURES, MAX_CONSECUTIVE_GONE, FailureStreaks, PageNotFound, VehicleGone,
)
from utils.Constants import PageType
from utils.Exceptions import PageRetrievalError

SILVERADO = GM + "/v/2026/chevrolet/silverado-1500"
PARTS = parts_page(GM, target())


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


def updater(pages, categories=(), final_urls=None):
    return fake_site(GM, pages, FakeParser(list(categories)), final_urls=final_urls)


def test_a_dead_category_link_is_skipped_not_the_vehicle():
    cats = [f"{SILVERADO}/cat-{i}" for i in range(20)]
    dead = f"{SILVERADO}/electrical--fuse-relay"
    pages = {PARTS: "vehicle", dead: PageNotFound(f"page not found: {dead}"), **{c: c[-5:] for c in cats}}
    u = updater(pages, categories=cats[:10] + [dead] + cats[10:])
    v = u.crawl(target())
    assert len(v.diagrams) == 20 and len(v.part_numbers) == 20


def test_a_category_link_that_leads_elsewhere_is_a_dead_link_and_its_page_is_not_read():
    # The page it lands on (the parts page, another category) lists parts too: they aren't this category's.
    cats = [f"{SILVERADO}/cat-{i}" for i in range(20)]
    moved = f"{SILVERADO}/body--glass-side-door"
    pages = {PARTS: "vehicle", moved: "other", **{c: c[-5:] for c in cats}}
    u = updater(pages, categories=cats + [moved], final_urls={moved: PARTS})
    v = u.crawl(target())
    assert len(v.diagrams) == 20 and "PN-other" not in v.part_numbers


def test_too_many_dead_categories_fail_the_vehicle():
    cats = [f"{SILVERADO}/cat-{i}" for i in range(10)]
    pages = {PARTS: "vehicle", **{c: PageNotFound(c) for c in cats[:2]}, **{c: "ok" for c in cats[2:]}}
    u = updater(pages, categories=cats)
    with pytest.raises(PageNotFound, match="2 of 10 category pages not found"):
        u.crawl(target())
    assert not isinstance(PageNotFound("x"), VehicleGone)  # a normal failure, on the normal streak


def test_a_category_fetch_failure_still_fails_the_vehicle():
    # Timeouts/5xx after retries are not dead links: the vehicle fails and goes again later.
    cat = f"{SILVERADO}/body"
    u = updater({PARTS: "vehicle", cat: PageRetrievalError("timed out")}, categories=[cat])
    with pytest.raises(PageRetrievalError) as info:
        u.crawl(target())
    assert not isinstance(info.value, PageNotFound)


def test_the_car_row_gets_the_model_years_page():
    t = target()
    updater({PARTS: "vehicle"}, categories=[f"{SILVERADO}/body"]).crawl(t)
    assert t.page_url == SILVERADO


def test_failure_streak_reaches_its_limit_at_five():
    s = FailureStreaks()
    hits = [s.record("failed", i, f"page not found {i}") for i in range(MAX_CONSECUTIVE_FAILURES)]
    assert hits == [False] * (MAX_CONSECUTIVE_FAILURES - 1) + [True]
    assert s.describe("failed").startswith(f"{MAX_CONSECUTIVE_FAILURES} vehicles failed in a row; last: ")


def test_gone_vehicles_have_their_own_longer_streak():
    s = FailureStreaks()
    for i in range(MAX_CONSECUTIVE_GONE - 1):
        assert s.record("gone", i, "no longer listed") is False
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
    assert s.ids == {"failed": [], "gone": [], "empty": []} and s.open_kinds() == []


def test_a_passed_site_check_doubles_the_limit():
    s = FailureStreaks()
    for i in range(MAX_CONSECUTIVE_FAILURES):
        s.record("failed", i, "x")
    s.passed("failed")
    assert s.ids["failed"] == []
    assert [s.record("failed", 10 + i, "x") for i in range(2 * MAX_CONSECUTIVE_FAILURES)][-2:] == [False, True]
