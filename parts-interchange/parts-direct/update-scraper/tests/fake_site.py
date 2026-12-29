"""A stand-in for the site, for tests of the crawl: an UpdaterV2 with no browser, cache or database."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import storefront  # noqa: E402
from scraper_v2 import UpdaterV2  # noqa: E402
from writer import Target  # noqa: E402

GM = "https://www.gmpartsdirect.com"
SHOWN = "2026 Chevrolet Silverado 1500 LT 2.7L L4 - Gas"


def target(tid=1, year="2026", make="chevrolet", model="silverado-1500", trim="lt", engine="2-7l-l4-gas"):
    return Target(tid, 1, year, make, model, trim, engine, None)


def parts_page(base_url, t):
    """The URL of t's parts page: where its category list comes from."""
    return storefront.parts_url(base_url, t.year, t.make, t.model)


def tile(shown):
    return f'<p class="selected-vehicle-name">{shown}</p>'


def fake_site(base_url, pages, parser, final_urls=None, shows=None, shown=SHOWN, deadline=False):
    """An UpdaterV2 whose site is `pages`: url → html, or an exception to raise; any other URL is a part
    page. A page of the selected vehicle is checked as the real get_page checks it: `final_urls[url]` is
    where the read ended up (default: the URL), and its tile names `shows[url]` (default: the selected
    vehicle; a list gives one answer per read; "" for a page with no tile) unless the html carries a tile
    of its own. Selecting a vehicle answers `shown`. Reads are recorded in u.calls as (url, kwargs) and,
    as the URL really asked for, in u.fetched; selections in u.selected."""
    u = object.__new__(UpdaterV2)  # skip __init__: it needs real service URLs
    u.base_url = base_url
    u.parser = parser
    u.calls, u.fetched, u.selected = [], [], []
    final_urls, shows = final_urls or {}, dict(shows or {})

    def get_page(url, **kw):
        u.fetched.append(url)
        url = url.split("?_=")[0]  # a vehicle's pages are read under a throwaway query
        u.calls.append((url, kw))
        result = pages.get(url, "part")
        if isinstance(result, Exception):
            raise result
        accept = kw.get("accept")
        if accept:
            seen = shows.get(url, shown)
            if isinstance(seen, list):
                seen = seen.pop(0)
            shown_page = result if "selected-vehicle-name" in result else tile(seen) + result
            problem = accept(shown_page, final_urls.get(url, url))
            if problem is not None:
                raise problem
        return result

    u.get_page = get_page
    u._select = lambda t: u.selected.append(t.id) or shown
    u._known_parts = lambda mfr, numbers: set()
    if not deadline:
        u._check_deadline = lambda: None
    return u
