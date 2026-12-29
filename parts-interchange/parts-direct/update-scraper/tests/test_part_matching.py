"""A part's page is read at most once: known parts are matched on (manufacturer, part number), never URL,
and a cached page is used however old. No browser, network or database."""
import inspect

from fake_site import fake_site, parts_page, target

from scraper_v2 import UpdaterV2
from utils.Constants import PageType

NISSAN = "https://www.nissanwholesaledirect.com"
Z = target(year="2023", make="nissan", model="z", trim="sport", engine="3-0l-v6-gas")
CATEGORY = NISSAN + "/v/2023/nissan/z/hvac"
# Diagram links as the site has them now. 27510-1PA0B is stored from the 2024 scrape as
# …/oem-parts/nissan-dash-control-unit-275101pa0b?c=…: same part, renamed page.
RENAMED = NISSAN + "/oem-parts/nissan-hvac-temperature-control-panel-275101pa0b"
NEW = NISSAN + "/oem-parts/nissan-interior-wall-panel-rear-side-rear-right-hand-769051pf2a"


class Parser:
    def parse_cached_page(self, page, page_type, extra=None):
        if page_type == PageType.CATEGORIES:
            return [{"url": CATEGORY}]
        if page_type == PageType.DIAGRAMS:
            return {"diagrams": []}, {"27510-1PA0B": RENAMED + "?c=abc", "76905-1PF2A": NEW + "?c=def"}
        if page_type == PageType.PART:
            return {"title": "panel", "images": []}
        raise AssertionError(page_type)


def updater(known):
    u = fake_site(NISSAN, {parts_page(NISSAN, Z): "html", CATEGORY: "html"}, Parser())
    asked = []
    u._known_parts = lambda mfr, numbers: asked.append(sorted(numbers)) or set(known)
    u.asked = asked
    return u


def test_a_stored_part_is_not_read_again_under_a_new_url():
    u = updater(known={"27510-1PA0B"})
    v = u.crawl(Z)
    fetched = [url for url, _kw in u.calls]
    assert u.asked == [["27510-1PA0B", "76905-1PF2A"]]
    assert RENAMED not in fetched and NEW in fetched
    assert sorted(v.part_numbers) == ["27510-1PA0B", "76905-1PF2A"]  # still linked to the car
    assert list(v.parts) == ["76905-1PF2A"]  # the writer links the known one without touching its row


def test_cache_has_no_age_limit_by_default():
    assert inspect.signature(UpdaterV2.__init__).parameters["max_cache_age_days"].default is None


def test_get_page_reads_the_cache_without_an_age_limit():
    class WebCache:
        def __init__(self):
            self.calls = []

        def get(self, url, max_age=None):
            self.calls.append((url, max_age))
            return {"content": "<html>cached in 2024</html>", "content_hash": "h"}

    class PageCheck:
        def check_cached_page(self, content):
            return True

    u = object.__new__(UpdaterV2)
    u.web_cache = WebCache()
    u.parser = PageCheck()
    u.max_cache_age_s = None
    u._navigate_retrying = lambda url: (_ for _ in ()).throw(AssertionError("went live"))
    assert u.get_page(NEW) == "<html>cached in 2024</html>"
    assert u.web_cache.calls == [(NEW, None)]
