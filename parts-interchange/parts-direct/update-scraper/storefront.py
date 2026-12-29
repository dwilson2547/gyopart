"""How a RevolutionParts storefront addresses a vehicle, and how a page says which vehicle it is showing.

Until the storefront release of 2026-12-17 (webstore v0.466) every vehicle had pages of its own,
/v-{year}-{make}-{model}--{trim}--{engine} with its categories below. Since then the pages belong to the
model year (/v/{year}/{make}/{model}/…) and the trim and engine are a selection the session holds, made
with POST /ajax/vehicle-picker/select. One category URL lists different parts for different selections,
and the whole model's parts for a session with nothing selected, so the URL no longer says whose parts a
page lists: the "My Garage" tile on the page does (shown_vehicle). Recon and the incident:
docs/issues/2026_12_28_parts_direct_vehicle_moved_into_session.md.
"""
from __future__ import annotations

import json
import time
from typing import Optional

from bootstrap import ensure_singlethreaded_src_path
from bs4 import BeautifulSoup, SoupStrainer

ensure_singlethreaded_src_path()

from utils.CachedParser import without_ad_annotations  # noqa: E402

MAKES_PATH = "/ajax/vehicle-picker/makes/all"
SELECT_PATH = "/ajax/vehicle-picker/select"
TOKEN_PATH = "/ajax/csrf/token"

# The select request needs a CSRF token, and a token is good only with the session cookie it was issued
# under. The page is not where to read one. Pages come from the site's edge cache with an empty
# <meta name="csrf-token">, which the page's script fills in from TOKEN_PATH (lib/csrf/token-fetcher.js:
# GET, no-store, Accept JSON; the answer is {"token", "session_scope"}) and keeps for five minutes. In a
# new session that request is one of several the page makes at once, none with a session cookie yet; the
# site answers each with a different cookie and the browser keeps the last (scraper_v2:
# SESSION_SETTLE_QUIET_S). Measured 2026-12-29 over 8 fresh Volvo sessions: the page's token was refused
# (HTTP 403, empty body) in exactly the 2 where the token answer's cookie was not the one kept, for as
# long as the page held it, and tokens fetched afterwards were accepted in all 8. Over four sites the
# page's token was refused in 10 of 40 fresh sessions. So a token is fetched for each selection, once
# the session's first page has been answered. A made-up token is answered the same 403 (GM).
# The picker's lists (GET /ajax/vehicle-picker/next) take no token: Volvo answered the same with none
# and with a bogus one, 2026-12-29.
TOKEN_JS = """async (path) => {
    try {
        const r = await fetch(`${path}?_=${Date.now()}`, {
            credentials: 'same-origin',
            cache: 'no-store',
            headers: {'Accept': 'application/json'},
        });
        return {status: r.status, body: await r.text()};
    } catch (e) {
        return {status: 0, body: String(e)};
    }
}"""

# In-page, so the request carries the session's cookies and the browser's TLS fingerprint. A fetch that
# never gets an answer (dropped connection) comes back as status 0.
SELECT_JS = """async ([path, form, csrf]) => {
    try {
        const r = await fetch(path, {
            method: 'POST',
            credentials: 'include',
            headers: {
                'X-Requested-With': 'XMLHttpRequest',
                'X-CSRF-TOKEN': csrf,
                'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
                'Accept': 'application/json, text/javascript, */*; q=0.01',
            },
            body: new URLSearchParams(form),
        });
        return {status: r.status, body: await r.text()};
    } catch (e) {
        return {status: 0, body: String(e)};
    }
}"""

# On every vehicle's parts page, also one with nothing to sell (it lists accessory or aftermarket
# categories only; GM 2027 Sierra 1500 AT4 diesel, checked 2026-12-28).
CATEGORY_SIDEBAR = "oem-sidebar-categories"


def _only(*classes: str) -> SoupStrainer:
    """Parse just the elements carrying one of these classes: a whole page takes twice as long, and
    these are read on every page of a crawl. While parsing, a strainer sees the class attribute as the
    page wrote it ("a b c"), so a plain name would miss an element with a second class."""
    return SoupStrainer(class_=lambda value: bool(value) and not set(classes).isdisjoint(
        value.split() if isinstance(value, str) else value))


# The "My Garage" tile: the model year, and the selected trim and engine (empty with none selected).
TILE_NAME, TILE_DETAIL = "selected-vehicle-name", "selected-vehicle-detail"
_TILE = _only(TILE_NAME, TILE_DETAIL)
_SIDEBAR = _only(CATEGORY_SIDEBAR)


def model_url(base_url: str, year, make: str, model: str) -> str:
    """The model year's page, shared by all its trims and engines; year, make and model as the site's
    picker names them (scrape_target's columns)."""
    return f"{base_url}/v/{year}/{make}/{model}"


def parts_url(base_url: str, year, make: str, model: str) -> str:
    """The page listing the selected vehicle's OEM part categories. Not the model page itself: that one is
    served from Cloudflare's cache with whatever vehicle its last renderer had selected."""
    return f"{model_url(base_url, year, make, model)}/auto-parts"


def uncached(url: str) -> str:
    """url with a throwaway query, for a page whose content depends on the selected vehicle. Cloudflare
    caches such a page by URL for a day (s-maxage=86400) and serves the copy to every session: the parts
    page always, a category page whenever a session with no vehicle selected has loaded it (with one
    selected it is no-store). Mazda, 2026-12-29: a category page came back as a 20-hour-old copy naming no
    vehicle, to a session that had one selected. A query the edge hasn't seen makes the site render the
    page for this session."""
    return f"{url}?_={time.time_ns() // 1_000_000}"


def page_key(url: str, trim: str, engine: str) -> str:
    """The webcache key of a page whose content depends on the selected vehicle. A fragment, so the key
    stays the page's URL to anything that reads it as one."""
    return f"{url}#{trim}--{engine}"


def token(body: str) -> Optional[str]:
    """The CSRF token in the token endpoint's answer; None when it holds none."""
    try:
        found = json.loads(body).get("token")
    except (ValueError, AttributeError):
        return None
    return found if isinstance(found, str) and found else None


def select_form(year, make: str, model: str, trim: str, engine: str) -> dict:
    return {"year": str(year), "make": make, "model": model, "trim": trim, "engine": engine,
            "page": "oem-catalog", "path": model_url("", year, make, model)}


def _text(*parts) -> str:
    return " ".join(" ".join(str(p) for p in parts if p not in (None, "")).split())


def selected(body: str, year, make: str, model: str, trim: str, engine: str) -> Optional[str]:
    """What the pages of a vehicle just selected show in their tile ("2026 GMC Sierra 1500 SLE 5.3L V8 -
    Gas"), from the select request's answer; None when the answer doesn't say this vehicle was selected.
    The site answers a trim or engine it doesn't have with an HTML page and status 200."""
    try:
        data = json.loads(body)
    except ValueError:
        return None
    car = data.get("vehicle") if isinstance(data, dict) else None
    if not isinstance(car, dict) or data.get("status") != "success":
        return None
    asked = (str(year), make, model, trim, engine)
    if tuple(str(car.get(k)) for k in ("year", "make", "model", "trim", "engine")) != asked:
        return None
    names = [car.get(k) for k in ("ui_year", "ui_make", "ui_model", "ui_trim", "ui_engine")]
    if any(n in (None, "") for n in names):
        return None
    return _text(*names)


def shown_vehicle(html: str) -> str:
    """The vehicle a page's "My Garage" tile names: the one its categories and parts are for. With no
    vehicle selected the tile names only the model year ("2026 GMC Sierra 1500"), and the page lists the
    whole model's parts; "" for a page without the tile."""
    soup = without_ad_annotations(BeautifulSoup(html, "html.parser", parse_only=_TILE))
    name = soup.find(class_=TILE_NAME)
    detail = soup.find(class_=TILE_DETAIL)
    return _text(name.get_text(" ") if name else "", detail.get_text(" ") if detail else "")


def same_vehicle(a: str, b: str) -> bool:
    return a.casefold() == b.casefold()


def has_category_sidebar(html: str) -> bool:
    return BeautifulSoup(html, "html.parser", parse_only=_SIDEBAR).find(class_=CATEGORY_SIDEBAR) is not None
