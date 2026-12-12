"""Update scraper v2 (docs/design-v2.md): DB as state, one browser session per run.

A run: VPN check → one stealth browser context → claim a vehicle from scrape_target → crawl it
(categories → diagrams → part pages, through webcache/imgcache, permits from request-auth) → write it in
one transaction → pause → next, until the deadline, the queue is empty, or a stop condition.

Stop conditions raise RunStopped with an exit code for scrape-job-manager:
  75 transient — site unavailable (maintenance / challenge that doesn't clear / several pages in a row
     timing out or 5xx after retries), VPN down
  65 blocked/broken — 403/429, the site moved, or the site changed (markup or URLs)
Trouble met on one vehicle's pages, and streaks of failed / gone / empty vehicles, first check the site
against its homepage and a vehicle known to have parts (_site_check): if those read normally the rows are
the problem, so they are recorded and the run goes on; only a site that fails the check stops the run.
"""
from __future__ import annotations

import io
import mimetypes
import os
import random
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Optional
from urllib.parse import urlparse

import blake3
import psycopg2
import requests
from bootstrap import ensure_singlethreaded_src_path
from bs4 import BeautifulSoup

ensure_singlethreaded_src_path()

from cache_client import WebCacheClient  # noqa: E402
from request_auth_client import RequestAuthClient  # noqa: E402
from utils.CachedParser import CachedParser  # noqa: E402
from utils.Configs import Configs  # noqa: E402
from utils.Constants import PageType  # noqa: E402
from utils.Exceptions import (  # noqa: E402
    Browser403Error, Browser429Error, InternetDownError, PageRetrievalError, SiteUnavailableError,
)

import vpn  # noqa: E402
import work_queue as q  # noqa: E402
from writer import ScrapedVehicle, Target, write_vehicle  # noqa: E402

if TYPE_CHECKING:
    from playwright.sync_api import BrowserContext, Page

# Streaks of vehicles since the last one written with parts, by what happened to them (FailureStreaks).
# Reaching one checks the site (_site_check); passing doubles that streak's limit for the rest of the run.
MAX_CONSECUTIVE_FAILURES = 5
# Gone vehicles (page gone or leading elsewhere) have a longer streak: a stale batch of renamed slugs is
# normal queue debris (17 in one Volvo run, 2026-12-10), while dozens in a row may mean the site changed.
MAX_CONSECUTIVE_GONE = 25
# Vehicles with nothing to sell (no catalogue, or written without parts): the newest model year often has
# dozens in a row (GM's 2027s), but so would a markup change, which would otherwise write off the queue
# silently now that nothing is refreshed.
MAX_CONSECUTIVE_EMPTY = 10
MAX_SITE_CHECKS = 10  # per run; past that the run stops as transient (75) instead of checking again
REFERENCE_VEHICLES = 3  # a site check passes if any of these (different models) still reads normally
# On every vehicle page, also one with nothing to sell (it lists accessories only; GM 2027 Enclave, Audi
# 2026 Q5, checked 2026-12-10). A page without it isn't an empty vehicle; it's a page we can't read.
CATEGORY_SIDEBAR = "div.oem-sidebar-categories"
# A vehicle survives a few dead category links (MAX_DEAD_CATEGORY_SHARE of its categories); more than
# that and the crawl would store a car with a hole in it, so the vehicle fails instead.
MAX_DEAD_CATEGORY_SHARE = 0.1
CHALLENGE_WAIT_S = 45
MAX_RECONNECTS = 3  # browser losses per run before stopping (exit 75)
# A tab's renderer grows for as long as it lives: one reused for a whole run reached 6.8 GB in 46 min
# (2026-10-13), slowing every page until navigations timed out, then crashing. A new tab in the same
# context frees that memory and keeps the context's Cloudflare clearance.
PAGE_RECYCLE_EVERY = 100  # live navigations per tab
MAX_PAGE_CRASHES = 5  # renderer crashes per run before stopping (exit 75)
CONTENT_ATTEMPTS = 3  # page.content() reads while a self-started navigation settles
NAV_SETTLE_TIMEOUT_MS = 30_000
IMAGE_WORKERS = 8  # background image downloads per run
PROXY_ERRORS = ("ERR_PROXY_CONNECTION_FAILED", "ERR_TUNNEL_CONNECTION_FAILED", "ERR_PROXY_AUTH",
                "ERR_NO_SUPPORTED_PROXIES", "ERR_MANDATORY_PROXY_CONFIGURATION_FAILED")
DISCOVERY_RESERVE_S = 30 * 60  # discovery stops listing with less than this left, so the queue gets worked
# Vehicles keep starting until this close to the deadline (no average-vehicle estimate): one cut off by
# the deadline is released and its next run re-reads the fetched pages from webcache, whereas waiting
# for "time for an average vehicle" left 30-45% of the 3 h window idle where one new vehicle takes
# 1.5-2 h (Honda 58 min, Mercedes 83 min on 2026-10-15).
MIN_START_S = 5 * 60
# One page that times out or answers 5xx (Cloudflare's 520 on a single part) is not the site being down:
# until 2026-10-24 it stopped the whole run, so runs died at their first flaky page out of thousands and
# five sites ended up suspended. Retry it after these pauses, then skip it like a 404, as the original
# scraper did. Only a streak of pages failing that way stops the run.
FETCH_RETRY_WAITS_S = (30, 120)
MAX_FAILED_FETCHES_IN_ROW = 5
# The homepage at session start can land on a VPN exit rotation too (Honda, VW 2026-10-25): try again
# after SESSION_START_WAIT_S before calling the site unavailable.
SESSION_START_ATTEMPTS = 3
SESSION_START_WAIT_S = 60


# The image CDNs are Cloudflare in front of these origins, which serve the same files (byte-identical,
# checked 2026-10-30) without Cloudflare. Image downloads were most of the traffic and came from a non-browser
# client; on Ford and Subaru the CDN's 403s came just before the exit IP was banned from every site.
IMAGE_ORIGINS = {
    "cdn-product-images.revolutionparts.io": "https://s3.amazonaws.com/rp-part-images",
    "cdn-illustrations.revolutionparts.io": "https://dz310nzuyimx0.cloudfront.net",
}


def image_origin_url(url: str) -> Optional[str]:
    """The same image from its origin, bypassing Cloudflare; None for hosts without a known origin."""
    parts = urlparse(url)
    origin = IMAGE_ORIGINS.get(parts.netloc)
    return f"{origin}{parts.path}" if origin else None


def canonical_part_url(url: str) -> str:
    """Part links carry a per-vehicle context query (?c=<base64 of category/vehicle/position>), so one
    part has a different URL on every diagram. The page is the same without it — the 2024 scrape
    fetched and cached part pages bare — so fetch and cache on the bare URL. Never compare parts by URL:
    see _known_parts."""
    return url.split("?", 1)[0]


class ImageQueue:
    """Run-wide background image downloads (design-v2 §3.8b).

    Pages submit image URLs as they are parsed and the browser moves straight on; 8 workers download
    alongside the crawl. De-duplicated per run, so an image shared by many cars downloads once. A
    vehicle is written with whatever has finished (saved=uploaded=true) and the rest as saved=false;
    flush_updates() later flips the ones that completed after their vehicle was written.

    download(url, name) returns the image's BLAKE3 hash when it stored the bytes, True when the object
    was already in the bucket (hash not re-read), or False on failure."""

    def __init__(self, download, workers: int):
        from concurrent.futures import ThreadPoolExecutor
        self._download = download
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="img")
        self._futures: dict[str, object] = {}
        self._written_unsaved: set[str] = set()   # written as saved=false, outcome pending
        self.saved = self.failed = 0

    def submit(self, name: str, url: str) -> None:
        if name not in self._futures:
            self._futures[name] = self._pool.submit(self._download, url, name)

    def status(self, name: str) -> bool:
        """saved-so-far for a vehicle write; remembers the ones still pending."""
        f = self._futures.get(name)
        if f is not None and f.done() and not f.cancelled() and f.exception() is None and f.result():
            return True
        if f is not None and not f.done():
            self._written_unsaved.add(name)
        return False

    def content_hash(self, name: str) -> Optional[str]:
        """The hash recorded for a finished download, if this run computed one."""
        f = self._futures.get(name)
        if f is not None and f.done() and not f.cancelled() and f.exception() is None:
            r = f.result()
            return r if isinstance(r, str) else None
        return None

    def pending(self) -> int:
        return sum(1 for f in self._futures.values() if not f.done())

    def flush_updates(self, conn, mfr_id: int) -> int:
        done_ok = [n for n in self._written_unsaved
                   if self._futures[n].done() and not self._futures[n].cancelled()
                   and self._futures[n].exception() is None and self._futures[n].result()]
        finished = [n for n in self._written_unsaved if self._futures[n].done()]
        if done_ok:
            hashes = [self.content_hash(n) or "" for n in done_ok]
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE image AS i SET saved = true, uploaded = true,"
                    " content_hash = COALESCE(NULLIF(v.h, ''), i.content_hash)"
                    " FROM unnest(%s::text[], %s::text[]) AS v(name, h)"
                    " WHERE i.manufacturer_id = %s AND i.name = v.name",
                    (done_ok, hashes, mfr_id))
            conn.commit()
        self._written_unsaved.difference_update(finished)
        return len(done_ok)

    def drain(self, conn, mfr_id: int, deadline: Optional[datetime]) -> None:
        """Wait for outstanding downloads until the deadline, then record what finished."""
        while self.pending():
            if deadline and datetime.now(timezone.utc).replace(tzinfo=None) >= deadline:
                break
            time.sleep(2)
        self.flush_updates(conn, mfr_id)

    def close(self, cancel: bool) -> None:
        self._pool.shutdown(wait=not cancel, cancel_futures=cancel)
        for f in self._futures.values():
            if f.done() and not f.cancelled() and f.exception() is None:
                if f.result():
                    self.saved += 1
                else:
                    self.failed += 1


def part_image_urls(data: dict) -> list[tuple[str, bool]]:
    """(url, keep) for each size of each picture on a part page, main → preview → thumb. Only main is kept
    (downloaded to the bucket; design-v2 §3.8b): the others are its downscales, recorded by URL because
    gyopart-api reads a part's pictures as large → medium → small rows in id order, and the sizes' file names
    are unrelated hashes, so they can't be derived from main's."""
    out = []
    for entry in data.get("images", []) or []:
        if not isinstance(entry, dict):
            continue
        for key in ("main", "preview", "thumb"):
            obj = entry.get(key)
            if isinstance(obj, dict) and obj.get("url"):
                out.append((obj["url"], key == "main"))
    return out


def record_image(images: dict, queue, url: str, name: str, alt, keep: bool) -> None:
    """Add an image to a vehicle's rows, in first-seen order (the image ids gyopart-api groups by). A kept
    image is queued for download; one that isn't is written by URL only, with no bucket_path. A name seen
    both ways is kept, and downloaded once."""
    if not name:
        return
    entry = images.get(name)
    if entry is None:
        full = url if url.startswith("https") else "https:" + url
        images[name] = entry = {"url": full, "alt": alt, "saved": False, "keep": keep}
        if keep:
            queue.submit(name, full)  # downloads in the background while the crawl goes on
    elif keep and not entry["keep"]:
        entry["keep"] = True
        queue.submit(name, entry["url"])


def _path(url: str) -> str:
    return urlparse(url or "").path.rstrip("/")


def _is_model_page(final: str, wanted: str) -> bool:
    """final (a path) is the model page of the vehicle page wanted: where the site sends a vehicle it no
    longer lists. Volvo answers with the year's model page (/v-2023-volvo-xc40 for
    /v-2023-volvo-xc40--b4-…), Mazda with the model's year picker (/v-mazda-mx-30-ev for
    /v-2024-mazda-mx-30-ev--base--electric, 2026-12-10)."""
    model = wanted.split("--", 1)[0]
    if not final or model == wanted:
        return False
    return final in (model, re.sub(r"^/v-\d{4}-", "/v-", model))


def _on_site(url: str, base_url: str) -> str:
    """url on base_url's host. Queue rows seeded from the 2024 scrape can keep a site's old domain, and
    discovery rewrites only the vehicles it lists: Mazda's moved from www.mazdapartsdirect.com (Cloudflare
    never clears it from the VPN) to www.mazdapartdirect.com on 2026-10-16, and its first old-domain
    vehicle stopped every run at a challenge page from 2026-12-01. Both are RevolutionParts stores with
    the same /v-… slugs; a vehicle the new store lacks ends as VehicleGone."""
    u, b = urlparse(url or ""), urlparse(base_url)
    if not u.netloc or u.netloc == b.netloc:
        return url
    return u._replace(scheme=b.scheme, netloc=b.netloc).geturl()


def _no_categories(page: str, wanted: str) -> Exception:
    """What a vehicle page without categories means (wanted: the path asked for). The site answers a
    trim/engine slug it no longer has with the model's "Trims & Engines" picker at the same URL, its
    canonical link naming the model page (Subaru 2023 Solterra, Infiniti 2022 Q50: recorded as no
    catalogue until 2026-12-10): gone. A real vehicle with nothing to sell keeps the category sidebar, with
    accessories only, and has no canonical link: no catalogue. Neither: a page we can't read."""
    soup = BeautifulSoup(page, "html.parser")
    canonical = soup.select_one('link[rel="canonical"]')
    if canonical is not None and _is_model_page(_path(canonical.get("href")), wanted):
        return VehicleGone(f"shows its model's trims page ({canonical.get('href')})")
    if soup.select_one(CATEGORY_SIDEBAR) is not None:
        return NoCatalog()
    return UnrecognisedPage("vehicle page has no category list (markup changed?)")


_DEFAULT = object()  # get_page: the run's cache age limit


class RunStopped(Exception):
    def __init__(self, exit_code: int, reason: str):
        super().__init__(reason)
        self.exit_code = exit_code
        self.reason = reason


class PageCrashed(Exception):
    """The tab's renderer died (Playwright "Page crashed" / "Target crashed"); the browser is fine."""


class PageFetchError(SiteUnavailableError):
    """One navigation timed out or answered 5xx. get_page retries it and then skips the page; where a
    single page decides the run (session start, discovery) it stays a SiteUnavailableError."""


class SiteMoved(Exception):
    """The site redirects to another domain (Audi → audi.oempartsonline.com, found 2026-10-11): its
    config and targets need updating, so the run stops as broken (65) instead of misreading pages."""


class VehicleMoved(Exception):
    """The vehicle's URL leads to another vehicle page on the site (slugs changed: Mercedes' renamed trims
    redirect to the new trim's page): recorded as gone (q.mark_gone) like VehicleGone, never 'no
    catalogue'. A redirect off the vehicle pages altogether is RedirectedAway."""


class RedirectedAway(Exception):
    """The vehicle's URL led off the vehicle pages (homepage, a login or region page): more likely a site
    hiccup than a vehicle the site dropped, so the vehicle fails and is retried with backoff instead of
    being recorded as gone, which is final."""


class VehicleGone(VehicleMoved):
    """The vehicle's page no longer exists: it redirects to its own model page (_is_model_page), or the
    site answers 'Page Not Found'. The site renamed the trim/engine slug and discovery queued the new URL (Volvo 2023:
    …--2-0l-l4-mild-hybrid-ev-gas-mhev became …--2-0l-l4-electric-gas). Failed like any move, but counted
    on its own streak (MAX_CONSECUTIVE_GONE): five stale ones in a row ended every Volvo run within
    minutes, Nov-Dec 2026."""


class PageNotFound(PageRetrievalError):
    """The site answered and the page doesn't exist (404, or its 'Page Not Found' page): a dead link, not
    an outage."""


class UnrecognisedPage(Exception):
    """A page that should hold the catalogue doesn't look like one: the vehicle page has no category list
    at all, or none of its category pages could be read. Markup drift, not an empty vehicle: the vehicle
    fails (and counts toward a site check), and is never recorded as having nothing to sell."""


class FailureStreaks:
    """What the run has met since its last vehicle written with parts, by kind: "failed", "gone" (page
    gone or leading elsewhere) and "empty" (no catalogue, or written without parts). A streak reaching its
    limit is either a batch of bad rows or a changed site, and the run checks the site to tell which; if
    the site is fine, that streak starts over with twice the limit."""

    LIMITS = {"failed": MAX_CONSECUTIVE_FAILURES, "gone": MAX_CONSECUTIVE_GONE, "empty": MAX_CONSECUTIVE_EMPTY}
    WHAT = {"failed": "vehicles failed", "gone": "vehicles gone from the site", "empty": "vehicles with nothing to sell"}

    def __init__(self) -> None:
        self.limit = dict(self.LIMITS)
        self.ids: dict[str, list[int]] = {k: [] for k in self.LIMITS}
        self.last: dict[str, str] = {}

    def ok(self) -> None:
        for ids in self.ids.values():
            ids.clear()

    def record(self, kind: str, target_id: int, what: str) -> bool:
        """Count one vehicle; True when its streak has reached the limit."""
        self.ids[kind].append(target_id)
        self.last[kind] = what
        return len(self.ids[kind]) >= self.limit[kind]

    def passed(self, kind: str) -> None:
        """The site checked out: these were bad rows. Start over, and ask for twice as many next time."""
        self.ids[kind].clear()
        self.limit[kind] *= 2

    def describe(self, kind: str) -> str:
        return f"{len(self.ids[kind])} {self.WHAT[kind]} in a row; last: {self.last.get(kind)}"

    def final_rows(self) -> list[int]:
        """Rows recorded gone or empty since the last vehicle with parts (those are never claimed again):
        what a changed site may have misread, put back when the run stops on a failed site check."""
        return self.ids["gone"] + self.ids["empty"]


class NoCatalog(Exception):
    """The vehicle's page is real but lists no categories."""


class DeadlineReached(Exception):
    """SCRAPE_DEADLINE passed mid-vehicle. One vehicle can take over an hour (BMW: ~1,000 part pages at
    ~4.5 s), and checking only between vehicles let a run overrun into the Job's hard kill (2026-10-13).
    The vehicle is released, not failed: its pages are in webcache, so the next run re-reads them fast."""


class NotOem(NoCatalog):
    """The site sells only aftermarket parts for this vehicle (it redirects to `?brandType=aftermarket`):
    another brand on a multi-make picker (Mopar lists 78 makes, the Toyota dealer 18; found 2026-10-13).
    Recorded like no catalogue, never as a failure."""


@dataclass
class RunStats:
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    vehicles_done: int = 0
    no_catalog: int = 0
    failed: int = 0
    gone: int = 0
    cars_created: int = 0
    parts_new: int = 0
    parts_updated: int = 0
    stop_reason: str = ""

    def payload(self) -> dict:
        return {
            "items": self.vehicles_done + self.no_catalog,
            "new": self.cars_created,
            "updated": self.vehicles_done - self.cars_created,
            "no_catalog": self.no_catalog,
            "failed": self.failed,
            "gone": self.gone,
            "parts_new": self.parts_new,
            "stop": self.stop_reason,
        }


class UpdaterV2:
    def __init__(
        self,
        config_name: str,
        database_url: str,
        deadline: Optional[datetime] = None,
        refresh_after_days: Optional[int] = 180,  # None = no stale refresh
        max_cache_age_days: Optional[int] = None,  # None: a cached page is used however old
        spacing_s: tuple[float, float] = (20.0, 60.0),
        max_vehicles: Optional[int] = None,
        discovery: str = "auto",  # auto (when due) | force | skip
        discovery_interval_days: int = 90,
        discovery_years: int = 7,  # model years discovery lists, back from the current one
        recheck_days: Optional[int] = q.RECHECK_DAYS,  # empty vehicles of the newest years: looked at again after
        recheck_years: int = q.RECHECK_YEARS,  # … this many newest model years (0: no recheck)
    ):
        cfg = Configs.get(config_name)
        self.config_name = config_name
        self.base_url = cfg["base_url"]
        self.database_url = database_url
        self.deadline = deadline
        self.refresh_after_days = refresh_after_days
        # A page read once is never read live again while webcache holds it, as in the 2024 scrape's
        # local cache. With a 30-day limit, every page of a vehicle cut off at the deadline would go live
        # again once its job had been down for a month. Discovery doesn't read through the cache, so new
        # vehicles are still found.
        self.max_cache_age_s = None if max_cache_age_days is None else max_cache_age_days * 86400
        self.spacing_s = spacing_s
        self.max_vehicles = max_vehicles
        self.discovery = discovery
        self.discovery_interval_days = discovery_interval_days
        self.discovery_years = discovery_years
        self.recheck_days = recheck_days
        self.recheck_years = recheck_years
        self.recent_from_year: Optional[int] = None  # set by run(): first model year rechecked
        self._site_checks = 0
        self.stats = RunStats()

        self.web_cache = WebCacheClient(os.environ["WEBCACHE_URL"])
        # Images go straight to the part-images bucket (AIStor), the permanent, backed-up store; imgcache
        # is not in the image path (design-v2.md §3.8b).
        from minio import Minio
        self.bucket = Minio(os.environ["PART_IMAGES_ENDPOINT"], access_key=os.environ["PART_IMAGES_ACCESS_KEY"],
                            secret_key=os.environ["PART_IMAGES_SECRET_KEY"],
                            secure=os.environ.get("PART_IMAGES_SECURE", "false").lower() == "true")
        self.bucket_name = os.environ.get("PART_IMAGES_BUCKET", "part-images")
        self.request_auth = RequestAuthClient(os.environ["REQUEST_AUTH_URL"])
        self.parser = CachedParser(self.base_url)
        self._pw = None
        self._browser = None
        self._context: "BrowserContext | None" = None
        self._reconnects = 0
        self.last_final_url = ""
        self._page: "Page | None" = None
        self._page_navigations = 0
        self._page_crashes = 0
        self._failed_fetches_in_row = 0

    # ── session ────────────────────────────────────────────────────────────────────────────────

    def _connect_browser(self) -> None:
        # Headed Chromium: Cloudflare blocks headless (both the headless shell and new-headless)
        # from the VPN, while a headed browser passes (2026-10-11). In the cluster that browser is
        # scrape-stack's browserless (v1 runs headed sessions on its own display; verified through
        # the VPN 2026-10-11), with the VPN proxy passed per session. Locally, a headed launch.
        proxy = vpn.proxy_url()
        browserless = os.environ.get("BROWSERLESS_URL")
        if browserless:
            browser_proxy = os.environ.get("BROWSER_PROXY_URL") or proxy  # as the browserless pod sees it
            # browserless closes a session after its CONNECTION_TIMEOUT (1h in scrape-stack); one session
            # lasts the whole run here, so ask for one that outlives the deadline.
            left = (self.deadline - datetime.now(timezone.utc).replace(tzinfo=None)).total_seconds() \
                if self.deadline else 18 * 3600
            # Browserless v2: launch options go as one JSON `launch` parameter (v1's per-flag query
            # parameters are rejected with a 400).
            launch = {"headless": False,
                      "args": ["--window-size=1400,1000", "--disable-blink-features=AutomationControlled"]}
            if browser_proxy:
                launch["args"].append(f"--proxy-server={browser_proxy}")
            import json
            from urllib.parse import urlencode
            query = urlencode({"launch": json.dumps(launch), "timeout": int((max(left, 0) + 30 * 60) * 1000)})
            self._browser = self._pw.chromium.connect_over_cdp(
                browserless + ("&" if "?" in browserless else "?") + query, timeout=60_000)
        else:
            self._browser = self._pw.chromium.launch(
                channel="chromium",
                headless=os.environ.get("BROWSER_HEADLESS") == "1",
                args=["--disable-blink-features=AutomationControlled", "--window-size=1400,1000"],
                proxy={"server": proxy} if proxy else None,
            )
        self._context = None

    def _browser_gone(self, ex: Exception) -> bool:
        return "has been closed" in str(ex) or not self._browser.is_connected()

    def _reconnect(self) -> None:
        """The browser went away mid-run (browserless restart or session timeout): start over with a new
        one rather than failing every remaining vehicle against a dead page."""
        self._reconnects += 1
        if self._reconnects > MAX_RECONNECTS:
            raise RunStopped(75, f"browser lost {self._reconnects} times this run")
        try:
            self._browser.close()
        except Exception:  # noqa: BLE001 — already gone
            pass
        # A restarting browserless takes a while to come back: keep trying for ~2.5 minutes.
        for attempt, wait in enumerate((5, 15, 30, 45, 60), 1):
            time.sleep(wait)
            try:
                self._connect_browser()
                self._open_session()
                break
            except RunStopped:
                raise
            except Exception as ex:  # noqa: BLE001
                print(f"  reconnect attempt {attempt} failed: {type(ex).__name__}: {str(ex)[:120]}", flush=True)
                last = ex
        else:
            raise RunStopped(75, f"could not reconnect the browser: {type(last).__name__}: {last}") from last
        print(f"  browser reconnected ({self._reconnects}/{MAX_RECONNECTS})", flush=True)

    def _open_session(self) -> None:
        if self._context:
            self._context.close()
        # The browser's own, consistent identity. v1 spoofed a Chrome 121 / Windows UA and applied stealth
        # patches; on a current Chromium that mismatch is what got challenged (2026-10-11), while the
        # unmodified headed browser passed.
        self._context = self._browser.new_context(viewport=None, locale="en-US")
        self._page = None
        self._new_page()
        # Homepage first: clears Cloudflare once for the whole session.
        self._navigate(self.base_url)

    def _new_page(self) -> None:
        """Replace the tab, keeping the context (and its cookies). Closing a crashed tab may fail."""
        if self._page is not None:
            try:
                self._page.close()
            except Exception:  # noqa: BLE001 — already gone
                pass
        self._page = self._context.new_page()
        self._page_navigations = 0

    def _navigate(self, url: str):
        """One navigation; a proxy drop (the VPN exit rotating) is waited out and the page tried again.
        Still down after vpn.RECOVER_WAIT_S raises VpnUnavailable, which stops the run."""
        try:
            return self._navigate_in_tab(url)
        except vpn.VpnUnavailable as ex:
            print(f"  {ex}; waiting for the VPN proxy to come back", flush=True)
            print(f"  VPN back (exit ip {vpn.wait_until_up()}), retrying: {url}", flush=True)
            return self._navigate_in_tab(url)

    def _navigate_in_tab(self, url: str):
        if self._page_navigations >= PAGE_RECYCLE_EVERY:
            self._new_page()
        try:
            return self._navigate_once(url)
        except PageCrashed as ex:
            self._page_crashes += 1
            if self._page_crashes > MAX_PAGE_CRASHES:
                raise RunStopped(75, f"browser tab crashed {self._page_crashes} times this run") from ex
            print(f"  tab crashed ({self._page_crashes}/{MAX_PAGE_CRASHES}), retrying in a new tab: {url}", flush=True)
            self._new_page()
            return self._navigate_once(url)

    def _navigate_once(self, url: str):
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import TimeoutError as PlaywrightTimeout
        domain = urlparse(url).netloc
        with self.request_auth.acquire(domain) as permit:
            self._page_navigations += 1
            try:
                # "load", not "networkidle": the site's background traffic means the network may never go
                # quiet, so networkidle waits out the timeout on perfectly good pages.
                resp = self._page.goto(url, wait_until="load", timeout=60_000)
                self._page.wait_for_timeout(1500)
                # Cloudflare's interstitial can take 15-20 s to clear from the VPN (Ford, 2026-10-11);
                # give it up to CHALLENGE_WAIT_S before check_page calls it unavailable.
                waited = 0
                while waited < CHALLENGE_WAIT_S and self._page.title().startswith("Just a moment"):
                    self._page.wait_for_timeout(3000)
                    waited += 3
                    resp = None  # the response we hold is the challenge's; the page has moved on
            except PlaywrightTimeout as ex:
                # A challenge that never settles looks like this; so does a slow tunnel. Transient.
                permit.set_status(0)
                raise PageFetchError(f"navigation timed out: {url}") from ex
            except PlaywrightError as ex:
                permit.set_status(0)
                if "crashed" in str(ex).lower():
                    raise PageCrashed(str(ex).splitlines()[0]) from ex
                if any(code in str(ex) for code in PROXY_ERRORS):
                    # The proxy itself is unreachable: stop the run, don't fail vehicle after vehicle.
                    raise vpn.VpnUnavailable(f"browser can't reach the VPN proxy: {str(ex)[:120]}") from ex
                if "net::ERR_" in str(ex):
                    # A dropped or reset connection on one page (Mopar's net::ERR_TIMED_OUT, 2026-11) is a
                    # flaky page like a timeout: retried, then skipped. It used to fail the whole vehicle.
                    raise PageFetchError(f"{str(ex).splitlines()[0][:160]}") from ex
                raise
            permit.set_status(resp.status if resp else 200)
        final = urlparse(self._page.url).netloc
        if final and final != domain:
            raise SiteMoved(f"{domain} redirects to {final}")
        if resp is not None and resp.status >= 500:
            raise PageFetchError(f"HTTP {resp.status} for {url}")
        return resp

    # ── pages ──────────────────────────────────────────────────────────────────────────────────

    # What Playwright says when the page navigates on its own (a script redirect after load) while it
    # is being read: content() refuses outright; evaluate() loses its document mid-call.
    SELF_NAVIGATION = ("is navigating", "Execution context was destroyed")

    def _read(self, fn):
        """Run a page read, riding out a navigation the page starts on its own after load: wait for the
        new document and read that instead. Nissan's pages do this; it lost a vehicle (content(),
        2026-10-13) and then a whole discovery pass (the CSRF-token evaluate(), 2026-10-14)."""
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import TimeoutError as PlaywrightTimeout
        for attempt in range(1, CONTENT_ATTEMPTS + 1):
            try:
                return fn()
            except PlaywrightError as ex:
                if not any(m in str(ex) for m in self.SELF_NAVIGATION) or attempt == CONTENT_ATTEMPTS:
                    raise
                try:
                    self._page.wait_for_load_state("load", timeout=NAV_SETTLE_TIMEOUT_MS)
                except PlaywrightTimeout:
                    pass

    def _content(self) -> str:
        return self._read(lambda: self._page.content())

    def get_page(self, url: str, max_age=_DEFAULT, live: bool = False) -> str:
        """Rendered HTML for url, from webcache when fresh and valid; maintenance/challenge pages raise
        SiteUnavailableError and are never cached. max_age (seconds, None = any age) overrides the run's
        limit; live skips the cache read (the page is still stored)."""
        # The cache is an optimisation: a webcache error is a miss / a skipped store, never a failed
        # vehicle (a dropped connection lost a 100-category crawl in the first live run, 2026-10-11).
        cached = None
        if not live:
            try:
                cached = self.web_cache.get(url, max_age=self.max_cache_age_s if max_age is _DEFAULT else max_age)
            except Exception as ex:  # noqa: BLE001
                print(f"webcache get failed ({type(ex).__name__}), fetching live: {url}")
        if cached:
            if self.parser.check_cached_page(cached["content"]):
                self.last_final_url = url
                return cached["content"]
            try:
                self.web_cache.delete(cached["content_hash"])
            except Exception as ex:  # noqa: BLE001
                print(f"webcache delete failed ({type(ex).__name__})")

        for attempt in (1, 2):
            resp = self._navigate_retrying(url)
            self.last_final_url = self._page.url
            if resp is not None and resp.status == 404:
                raise PageNotFound(f"404: {url}")
            content = self._content()
            self.last_final_url = self._page.url  # a script redirect may have moved it since goto
            try:
                ok = self.parser.check_page(content)
                break
            except SiteUnavailableError:
                if attempt == 2:
                    raise
                # One fresh session in case it was a challenge tied to the old one.
                self._open_session()
        if not ok:
            raise PageNotFound(f"page not found: {url}")
        try:
            self.web_cache.store(url, content, client_name=f"parts-direct-{self.config_name}")
        except Exception as ex:  # noqa: BLE001
            print(f"webcache store failed ({type(ex).__name__}), continuing: {url}")
        return content

    def _navigate_retrying(self, url: str):
        """_navigate, retrying a timeout/5xx after FETCH_RETRY_WAITS_S pauses. A page that still fails is
        skipped (PageRetrievalError: a part is recorded as skipped, a category page fails its vehicle);
        MAX_FAILED_FETCHES_IN_ROW such pages in a row mean the site or tunnel really is down."""
        for wait in (*FETCH_RETRY_WAITS_S, None):
            try:
                resp = self._navigate(url)
            except PageFetchError as ex:
                if wait is not None:
                    print(f"  {ex}; retrying in {wait}s", flush=True)
                    time.sleep(wait)
                    continue
                self._failed_fetches_in_row += 1
                if self._failed_fetches_in_row >= MAX_FAILED_FETCHES_IN_ROW:
                    raise SiteUnavailableError(
                        f"{self._failed_fetches_in_row} pages in a row failed; last: {ex}") from ex
                print(f"  skipping page after {len(FETCH_RETRY_WAITS_S) + 1} tries: {ex}", flush=True)
                raise PageRetrievalError(str(ex)) from ex
            self._failed_fetches_in_row = 0
            return resp

    def _with_retries(self, what: str, fn, attempts: int = 3):
        """Retry transient connection trouble: Privoxy's intermittent CONNECT 500s, and imgcache
        connections refused or dropped (in the first parallel run, 2,448 of 10,203 images were lost to a
        local imgcache port-forward restarting under load). Anything else fails straight away."""
        import httpx
        import urllib3
        transient = (requests.exceptions.ProxyError, requests.exceptions.ConnectionError,
                     httpx.ConnectError, httpx.RemoteProtocolError, httpx.ReadError, ConnectionError,
                     urllib3.exceptions.MaxRetryError, urllib3.exceptions.ProtocolError)
        for attempt in range(1, attempts + 1):
            try:
                return fn()
            except transient as ex:
                if attempt == attempts:
                    raise
                time.sleep(2 * attempt)
                print(f"retrying {what} after {type(ex).__name__} ({attempt}/{attempts - 1})", flush=True)

    def _fetch_image(self, url: str, proxies) -> bytes:
        # From the origin when there is one (IMAGE_ORIGINS); the CDN URL only if the origin doesn't have it.
        origin = image_origin_url(url)
        if origin:
            resp = self._get_image(origin, proxies)
            if resp.ok:
                return resp.content
            print(f"image origin {resp.status_code}, trying the CDN: {url}")
        resp = self._get_image(url, proxies)
        resp.raise_for_status()
        return resp.content

    def _get_image(self, url: str, proxies):
        # Through request-auth like every page fetch, so image traffic is paced, backed off and visible
        # in its admin panel. The image domains get a larger pool there (docs/design-v2.md §3.8b); with the
        # default pool of 1 the parallel downloads would serialise again.
        with self.request_auth.acquire(urlparse(url).netloc) as permit:
            resp = requests.get(url, timeout=30, proxies=proxies)
            permit.set_status(resp.status_code)
        return resp

    def _stored_hash(self, key: str):
        """None if the object isn't in the bucket; else its BLAKE3 hash from the object metadata, or True for
        objects stored without one (the original scraper's uploads)."""
        from minio.error import S3Error
        try:
            st = self.bucket.stat_object(self.bucket_name, key)
        except S3Error as ex:
            if ex.code in ("NoSuchKey", "NoSuchObject", "NotFound"):
                return None
            raise
        meta = {k.lower(): v for k, v in (st.metadata or {}).items()}
        return meta.get("x-amz-meta-blake3") or True

    def save_image(self, url: str, name: str):
        """Store one image in the part-images bucket at the key its image row's bucket_path names.
        Returns its BLAKE3 hash (also when it was already there and stored with one, e.g. by an earlier run cut off
        before its vehicle was written), True if it was already there without a hash, False on failure."""
        key = f"{self.config_name}/images/{name}"
        try:
            stored = self._with_retries("bucket stat", lambda: self._stored_hash(key))
            if stored is not None:
                return stored
            proxy = vpn.proxy_url()
            proxies = {"http": proxy, "https": proxy} if proxy else None
            content = self._with_retries("image download", lambda: self._fetch_image(url, proxies))
            digest = blake3.blake3(content).hexdigest()
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            self._with_retries("bucket put", lambda: self.bucket.put_object(
                self.bucket_name, key, io.BytesIO(content), len(content), content_type=ctype,
                metadata={"blake3": digest}))
            return digest
        except Exception as ex:  # noqa: BLE001 — an image failure never fails the vehicle
            print(f"image failed {url}: {ex}")
            return False

    # ── one vehicle ────────────────────────────────────────────────────────────────────────────

    def _known_parts(self, mfr_id: int, numbers: list[str]) -> set[str]:
        """Part numbers already stored with a title for this manufacturer: their page has been read, and
        a part's page is read at most once. Matched on (manufacturer, part number), the part table's key
        (uq_part_manufacturer_number) — never on the URL. Comparing URLs re-read ~70% of 260k part pages
        in Nov-Dec 2026: sites rename parts (Nissan 27510-1PA0B: nissan-dash-control-unit-… became
        nissan-hvac-temperature-control-panel-…), and moved stores (Audi, Porsche, Acura, Mazda) changed
        every stored URL's host."""
        if not numbers:
            return set()
        with psycopg2.connect(self.database_url) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT part_number FROM part WHERE manufacturer_id = %s "
                "AND part_number = ANY(%s) AND coalesce(title, '') <> ''",
                (mfr_id, numbers),
            )
            return {pn for (pn,) in cur.fetchall()}

    def crawl(self, t: Target) -> ScrapedVehicle:
        images: dict[str, dict] = {}

        def img(url: str, name: str, alt, keep: bool = True):
            record_image(images, self.images, url, name, alt, keep)

        on_site = _on_site(t.page_url, self.base_url)
        if on_site != t.page_url:
            print(f"  queued on another domain; using {on_site}", flush=True)
            t.page_url = on_site  # the car row is written with the URL actually scraped
        age = self._page_age(t)
        try:
            page = self.get_page(t.page_url, max_age=age)
        except PageNotFound as ex:
            raise VehicleGone(str(ex)) from ex
        # Before the moved check: the aftermarket redirect also changes the path (…/categories?brandType=…).
        if "brandtype=aftermarket" in urlparse(self.last_final_url).query.lower():
            raise NotOem()
        final, wanted = _path(self.last_final_url), _path(t.page_url)
        if final != wanted:
            if _is_model_page(final, wanted):
                raise VehicleGone(f"redirected to its model page {self.last_final_url}")
            if not final.startswith("/v-"):
                raise RedirectedAway(f"redirected off the vehicle pages to {self.last_final_url}")
            raise VehicleMoved(f"redirected to {self.last_final_url}")
        categories = self.parser.parse_cached_page(page, PageType.CATEGORIES)
        if not categories:
            raise _no_categories(page, wanted)  # no catalogue, gone, or a page we can't read

        diagrams, part_urls, dead, unreadable = [], {}, [], 0
        for cat in categories:
            self._check_deadline()
            try:
                src = self.get_page(cat["url"], max_age=age)  # any other failed category page fails the vehicle
            except PageNotFound:
                # The site links categories that don't exist: 2026 Silverado 1500 trims list dead
                # electrical--fuse-relay (next to the working electrical--fuse-and-relay),
                # automatic-transaxle--case-related-parts and body--glass-side-door (2026-12-01). One dead
                # link used to fail the vehicle after ~17 min of fetching; five such ended every GM run.
                dead.append(cat["url"])
                if len(dead) > MAX_DEAD_CATEGORY_SHARE * len(categories):
                    raise PageNotFound(f"{len(dead)} of {len(categories)} category pages not found; "
                                       f"last: {cat['url']}")
                continue
            diag, plist = self.parser.parse_cached_page(
                src, PageType.DIAGRAMS, {"base_car_url": t.page_url, "category_page_url": cat["url"]})
            unreadable += bool(diag.get("skipped"))  # no category name on the page: not one we can read
            for d in diag["diagrams"]:
                img(d.get("img_url") or "", d.get("img") or "", d.get("alt_text"))
            diagrams.append(diag)
            for pn, url in plist.items():
                part_urls.setdefault(pn, canonical_part_url(url))

        if dead:
            print(f"  skipped {len(dead)} dead category link(s): "
                  + ", ".join(_path(u).rsplit("/", 1)[-1] for u in dead), flush=True)
        read = len(categories) - len(dead)
        if read and unreadable == read:
            # Every category page parsed as "skipped": the vehicle would be written with no parts and marked
            # done, and with refresh off never looked at again.
            raise UnrecognisedPage(f"none of {read} category pages could be read (markup changed?)")
        known = self._known_parts(t.manufacturer_id, list(part_urls))
        todo = [pn for pn in part_urls if pn not in known]
        print(f"  {len(part_urls)} parts: {len(part_urls) - len(todo)} already stored, {len(todo)} pages to fetch", flush=True)
        parts: dict[str, dict] = {}
        t_parts = time.monotonic()
        for i, pn in enumerate(todo, 1):
            self._check_deadline()
            url = part_urls[pn]
            if i % 25 == 0:
                rate = (time.monotonic() - t_parts) / i
                print(f"  part pages {i}/{len(todo)} ({rate:.1f}s each, ~{rate * (len(todo) - i) / 60:.0f} min left)", flush=True)
            try:
                data = self.parser.parse_cached_page(self.get_page(url), PageType.PART)
            except PageRetrievalError:
                data = None
            if not isinstance(data, dict):  # not fetched, or not a product page we can read
                parts[pn] = {"url": url, "skipped": True}
                continue
            data["url"] = url
            parts[pn] = data
            for image_url, keep in part_image_urls(data):
                img(image_url, image_url.split("/")[-1], None, keep)
        return ScrapedVehicle(diagrams=diagrams, part_numbers=list(part_urls), parts=parts, images=images)

    def _page_age(self, t: Target):
        """Cache age for a vehicle's own pages (vehicle and category pages). The newest model years fill in
        on the site over months (user, 2026-12-10), so for them a page older than the recheck interval is
        read again; any other page is used from the cache however old. Part pages always are."""
        first, days = getattr(self, "recent_from_year", None), getattr(self, "recheck_days", None)
        if first is None or not days or not str(t.year).isdigit() or int(t.year) < first:
            return _DEFAULT
        return days * 86400

    # ── is it the site, or the rows? ───────────────────────────────────────────────────────────

    def _site_check(self, conn, mfr_id: int, exclude_id: int, unchecked: Optional[int]) -> Optional[RunStopped]:
        """Read the homepage and vehicles known to have parts, live. None when the site reads normally: the
        trouble is in the rows the run met, which are recorded and the run goes on. Otherwise the stop to
        make, with what failed. Until 2026-12-10 one vehicle's challenge page (Mazda's old domain) or five
        stale rows in a row stopped the run outright, and a vehicle handed back by a stop was claimed first
        by the next run, which stopped on it again.

        unchecked: the exit code to stop with when there is no vehicle with parts to compare with yet (a
        new site), as before the check existed; None to carry on once the homepage reads."""
        self._site_checks += 1
        if self._site_checks > MAX_SITE_CHECKS:
            return RunStopped(75, f"site already checked {MAX_SITE_CHECKS} times this run")
        print(f"  site check {self._site_checks}/{MAX_SITE_CHECKS}: homepage and vehicles known to have parts",
              flush=True)
        problems = []
        try:
            self._navigate_retrying(self.base_url)
            self.parser.check_page(self._content())
            with conn.cursor() as cur:
                refs = q.reference_vehicles(cur, mfr_id, exclude_id, REFERENCE_VEHICLES)
            conn.commit()
            if not refs:
                if unchecked is None:
                    print("  homepage reads normally; no vehicle with parts to compare with yet: carrying on",
                          flush=True)
                    return None
                return RunStopped(unchecked, "site check: no vehicle known to have parts to check against")
            for ref in refs:  # one renamed reference must not read as a changed site
                problems.append(self._reference_problem(_on_site(ref, self.base_url)))
                if problems[-1] is None:
                    break
        except (SiteUnavailableError, InternetDownError, vpn.VpnUnavailable) as ex:
            return RunStopped(75, f"site check: site unavailable: {ex}")
        except (Browser403Error, Browser429Error) as ex:
            return RunStopped(65, f"site check: blocked: {type(ex).__name__}")
        except SiteMoved as ex:
            return RunStopped(65, f"site check: site moved: {ex}")
        except RunStopped as ex:
            return ex
        except Exception as ex:  # noqa: BLE001 — can't tell: stop as transient, as before the check existed
            return RunStopped(75, f"site check failed: {type(ex).__name__}: {str(ex)[:200]}")
        if problems[-1] is not None:
            more = f" (and {len(problems) - 1} more vehicle(s) known to have parts)" if len(problems) > 1 else ""
            return RunStopped(65, f"site check: {problems[0]}{more}")
        print("  site reads normally: the trouble is in these rows; carrying on", flush=True)
        return None

    def _reference_problem(self, url: str) -> Optional[str]:
        """What is wrong with a vehicle known to have parts, read live; None if it still reads as one: its
        page lists categories, and one of its first category pages lists parts."""
        try:
            page = self.get_page(url, live=True)
        except PageRetrievalError as ex:
            return f"a vehicle known to have parts can't be read ({ex})"
        if _path(self.last_final_url) != _path(url):
            return f"a vehicle known to have parts ({url}) leads to {self.last_final_url}"
        categories = self.parser.parse_cached_page(page, PageType.CATEGORIES)
        if not categories:
            return f"a vehicle known to have parts shows no categories (markup changed?): {url}"
        for cat in categories[:3]:
            try:
                src = self.get_page(cat["url"], live=True)
            except PageRetrievalError:
                continue
            _diag, plist = self.parser.parse_cached_page(
                src, PageType.DIAGRAMS, {"base_car_url": url, "category_page_url": cat["url"]})
            if plist:
                return None
        return f"no parts on the first category pages of a vehicle known to have parts (markup changed?): {url}"

    # ── the run ────────────────────────────────────────────────────────────────────────────────

    def _discovery_due(self, conn) -> bool:
        from discovery import due
        if self.discovery == "skip":
            return False
        if self.discovery == "force":
            return True
        with conn.cursor() as cur:
            is_due = due(cur, self.config_name, self.discovery_interval_days)
        conn.commit()
        return is_due

    def _discover(self, conn, mfr_id: int) -> None:
        """New vehicles first (user, 2026-10-11): when due, list the site's vehicles before working the
        queue, so unknown ones are queued as pending ahead of every stale refresh."""
        from discovery import Discovery
        if self.discovery == "skip":
            return
        if self.discovery == "auto" and not self._discovery_due(conn):
            return
        print(f"discovery: listing {self.config_name} vehicles ({'forced' if self.discovery == 'force' else 'due'})",
              flush=True)
        out_of_time = lambda: bool(self.deadline) and \
            datetime.now(timezone.utc).replace(tzinfo=None) + _seconds(DISCOVERY_RESERVE_S) > self.deadline
        try:
            Discovery(self, conn, mfr_id, out_of_time).run()
        except (SiteUnavailableError, InternetDownError, vpn.VpnUnavailable) as ex:
            conn.rollback()
            raise RunStopped(75, f"site unavailable during discovery: {ex}") from ex
        except (Browser403Error, Browser429Error) as ex:
            # Blocked: every page on the queue would be refused too, until the proxy rotates (2026-12-01).
            conn.rollback()
            raise RunStopped(65, f"blocked during discovery: {ex}") from ex
        except Exception as ex:  # noqa: BLE001 — the queue can still be worked; next run tries again
            conn.rollback()
            print(f"discovery failed, working the queue anyway: {type(ex).__name__}: {str(ex)[:300]}", flush=True)
        try:
            self._navigate(self.base_url)  # back to a normal page for the crawl
        except (SiteUnavailableError, InternetDownError, vpn.VpnUnavailable) as ex:
            # Unguarded until 2026-10-18: a VPN drop here exited 1 (Exit1) instead of 75, so the operator
            # treated an outage as an unknown crash.
            raise RunStopped(75, f"site unavailable after discovery: {ex}") from ex

    def _check_deadline(self) -> None:
        if self.deadline and datetime.now(timezone.utc).replace(tzinfo=None) >= self.deadline:
            raise DeadlineReached()

    def _time_left_for_another(self) -> bool:
        done = self.stats.vehicles_done + self.stats.no_catalog + self.stats.failed + self.stats.gone
        if self.max_vehicles is not None and done >= self.max_vehicles:
            self.stats.stop_reason = "max_vehicles"
            return False
        if not self.deadline:
            return True
        if datetime.now(timezone.utc).replace(tzinfo=None) + _seconds(MIN_START_S) > self.deadline:
            self.stats.stop_reason = "deadline"
            return False
        return True

    def _start_session(self) -> None:
        """Open the session on the homepage and check it (challenge/block/maintenance?), retrying a
        timeout, 5xx or uncleared challenge SESSION_START_ATTEMPTS times."""
        for attempt in range(1, SESSION_START_ATTEMPTS + 1):
            try:
                self._open_session()
                self.parser.check_page(self._content())
                return
            except (SiteUnavailableError, vpn.VpnUnavailable) as ex:
                if attempt == SESSION_START_ATTEMPTS:
                    raise
                print(f"session start failed ({ex}); trying again in {SESSION_START_WAIT_S}s", flush=True)
                time.sleep(SESSION_START_WAIT_S)

    def run(self) -> RunStats:
        try:
            print(f"VPN ok, exit ip {vpn.wait_until_up()}")
        except vpn.VpnUnavailable as ex:
            raise RunStopped(75, str(ex)) from ex

        conn = psycopg2.connect(self.database_url)
        conn.autocommit = False
        with conn.cursor() as cur:
            mfr_id = q.manufacturer_id(cur, self.config_name)
            counts = q.queue_counts(cur, mfr_id, self.refresh_after_days, self.recheck_days, self.recheck_years)
            newest = q.newest_year(cur, mfr_id)
            if newest and self.recheck_days and self.recheck_years > 0:
                self.recent_from_year = newest - self.recheck_years + 1
            print("queue:", counts, "| refresh", "off" if self.refresh_after_days is None
                  else f"after {self.refresh_after_days} days",
                  "| recheck", f"empty {self.recent_from_year}-{newest} after {self.recheck_days} days"
                  if self.recent_from_year else "off")
        conn.commit()
        # Nothing to scrape and discovery not due: stop before touching the site at all, so a daily
        # schedule costs nothing on the days there is no work.
        if not q.anything_due(counts) and not self._discovery_due(conn):
            print("nothing due: no pending vehicles, discovery not due", flush=True)
            self.stats.stop_reason = "nothing_due"
            conn.close()
            self.request_auth.close()
            return self.stats

        from playwright.sync_api import sync_playwright
        streaks = FailureStreaks()
        self.images = ImageQueue(self.save_image, IMAGE_WORKERS)
        stopped = False
        # Started by hand rather than as a context manager: once the remote browser is gone (the VPN proxy
        # died mid-run, 2026-10-18) closing it or stopping Playwright can block forever. close() does that
        # after run_v2.py has reported the result, under a watchdog.
        proxy = vpn.proxy_url()
        self._pw = sync_playwright().start()
        self._connect_browser()
        try:
            try:
                self._start_session()
            except (SiteUnavailableError, vpn.VpnUnavailable) as ex:
                raise RunStopped(75, f"site unavailable at session start: {ex}") from ex
            except (Browser403Error, Browser429Error) as ex:
                raise RunStopped(65, f"blocked at session start: {ex}") from ex
            except SiteMoved as ex:
                raise RunStopped(65, f"site moved: {ex}") from ex
            self._discover(conn, mfr_id)
            while self._time_left_for_another():
                if (self.stats.vehicles_done + self.stats.no_catalog) % vpn.CHECK_EVERY == 0 and self.stats.vehicles_done:
                    try:
                        vpn.wait_until_up()
                    except vpn.VpnUnavailable as ex:
                        raise RunStopped(75, str(ex)) from ex
                with conn.cursor() as cur:
                    t = q.claim_next(cur, mfr_id, self.refresh_after_days,
                                     recheck_days=self.recheck_days, recheck_years=self.recheck_years)
                conn.commit()
                if t is None:
                    self.stats.stop_reason = "queue_empty"
                    break
                print(f"vehicle {t.id}: {t.year} {t.make} {t.model} {t.trim} {t.engine}")
                outcome = self._work_one(conn, mfr_id, t, streaks)
                if outcome == "deadline":
                    break
                if outcome == "again":  # the browser was replaced: no pause owed to the site
                    continue
                pause = random.uniform(*self.spacing_s)
                time.sleep(pause)
            # Let queued images finish (within the deadline) and record them.
            print(f"draining {self.images.pending()} queued images", flush=True)
            self.images.drain(conn, mfr_id, self.deadline)
        except RunStopped as stop:
            self.stats.stop_reason = stop.reason  # before the finally records the run
            stopped = True
            raise
        finally:
            # On a stop (VPN/site down) pending downloads would fail anyway: cancel them; their
            # rows stay saved=false for the image sweep.
            self.images.close(cancel=stopped or sys.exc_info()[0] is not None)
            try:
                self.images.flush_updates(conn, mfr_id)
            except Exception as ex:  # noqa: BLE001
                print(f"could not record late image saves: {ex}")
                conn.rollback()
            print(f"images this run: {self.images.saved} saved, {self.images.failed} failed", flush=True)
            try:
                self._record_run(conn)
            finally:
                conn.close()
                self.request_auth.close()
        return self.stats

    # Met on one vehicle's pages: the site, or just this vehicle? A 429 is about the run's request rate,
    # never one vehicle: it stops at once, without sending a site check more requests.
    SITE_ERRORS = (SiteUnavailableError, Browser403Error, SiteMoved)

    def _work_one(self, conn, mfr_id: int, t: Target, streaks: FailureStreaks) -> str:
        """Crawl and record one claimed vehicle: "next", "again" (browser replaced; no pause owed) or
        "deadline". Raises RunStopped to end the run, handing the vehicle back first."""
        kind = what = None
        try:
            scraped = self.crawl(t)
            for name, meta in scraped.images.items():
                if not meta.get("keep", True):
                    continue  # URL only: never downloaded, so never saved
                meta["saved"] = meta["uploaded"] = self.images.status(name)
                meta["content_hash"] = self.images.content_hash(name)
            ws = write_vehicle(conn, self.config_name, t, scraped)
            conn.commit()
            late = self.images.flush_updates(conn, mfr_id)
            self.stats.vehicles_done += 1
            self.stats.cars_created += ws.car_created
            self.stats.parts_new += ws.parts_new
            self.stats.parts_updated += ws.parts_updated
            if ws.car_parts:
                streaks.ok()
            else:  # categories but no parts: real on the newest years (rechecked), or unreadable diagrams
                kind, what = "empty", f"vehicle {t.id} written without parts"
            print(f"  done: car {ws.car_id} {'(new)' if ws.car_created else ''} parts={ws.car_parts} "
                  f"diagrams={ws.diagrams} new_parts={ws.parts_new} | images queued={self.images.pending()} "
                  f"late-saved={late}", flush=True)
        except RunStopped:
            self._hand_back(conn, t)  # stopped mid-vehicle (e.g. repeated tab crashes): it goes again
            raise
        except DeadlineReached:
            self._hand_back(conn, t)
            self.stats.stop_reason = "deadline"
            print("  deadline reached mid-vehicle: released, it goes again next run", flush=True)
            return "deadline"
        except NoCatalog as ex:
            conn.rollback()
            with conn.cursor() as cur:
                q.mark_no_catalog(cur, t.id)
            conn.commit()
            self.stats.no_catalog += 1
            what = "not sold by this site (aftermarket only)" if isinstance(ex, NotOem) else "no catalogue"
            kind, what = "empty", f"vehicle {t.id}: {what}"
            print(f"  {what.split(': ', 1)[1]}")
        except VehicleMoved as ex:  # and VehicleGone: the URL no longer serves this vehicle
            conn.rollback()
            with conn.cursor() as cur:
                q.mark_gone(cur, t.id, f"{type(ex).__name__}: {ex}")
            conn.commit()
            self.stats.gone += 1
            kind, what = "gone", str(ex)
            print(f"  gone: {type(ex).__name__}: {ex}")
        except (InternetDownError, vpn.VpnUnavailable) as ex:
            self._hand_back(conn, t)
            raise RunStopped(75, f"site unavailable: {ex}") from ex
        except Browser429Error as ex:
            self._hand_back(conn, t)
            raise RunStopped(65, _site_error(ex)) from ex
        except self.SITE_ERRORS as ex:
            conn.rollback()
            # Without a vehicle to compare with, the stop it always was: unavailable 75, blocked / moved 65.
            stop = self._site_check(conn, mfr_id, t.id, 75 if isinstance(ex, SiteUnavailableError) else 65)
            if stop is not None:
                self._hand_back(conn, t)
                self._reopen(conn, streaks.final_rows())
                raise RunStopped(stop.exit_code, f"{_site_error(ex)}; {stop.reason}") from ex
            kind, what = "failed", self._fail(conn, t, ex)
        except Exception as ex:  # noqa: BLE001 — one vehicle's failure is recorded, run goes on
            if self._browser_gone(ex):
                self._hand_back(conn, t)  # not the vehicle's fault: it goes again
                print(f"  browser lost: {type(ex).__name__}", flush=True)
                self._reconnect()
                return "again"
            kind, what = "failed", self._fail(conn, t, ex)
        if kind and streaks.record(kind, t.id, what):
            # Without a vehicle to compare with: failed and gone streaks stop as they always did; a new
            # site's newest years can all be empty, so that streak carries on once the homepage reads.
            stop = self._site_check(conn, mfr_id, t.id, None if kind == "empty" else 65)
            if stop is not None:
                self._reopen(conn, streaks.final_rows())
                raise RunStopped(stop.exit_code, f"{streaks.describe(kind)}; {stop.reason}")
            streaks.passed(kind)
        return "next"

    def _reopen(self, conn, target_ids: list[int]) -> None:
        """Gone and empty rows are final: undo what a changed site may have made of them."""
        if not target_ids:
            return
        with conn.cursor() as cur:
            q.reopen(cur, target_ids)
        conn.commit()
        print(f"  put {len(target_ids)} vehicle(s) recorded gone or empty back in the queue", flush=True)

    def _hand_back(self, conn, t: Target) -> None:
        conn.rollback()
        with conn.cursor() as cur:
            q.release(cur, t.id)
        conn.commit()

    def _fail(self, conn, t: Target, ex: BaseException) -> str:
        conn.rollback()
        with conn.cursor() as cur:
            q.mark_failed(cur, t.id, f"{type(ex).__name__}: {ex}")
        conn.commit()
        self.stats.failed += 1
        print(f"  failed: {type(ex).__name__}: {ex}")
        return f"{type(ex).__name__}: {ex}"

    def close(self) -> None:
        """Release the browser and Playwright. Runs after the result is reported because, with the remote
        browser gone, each of these can block forever; the caller bounds it (run_v2.close_within)."""
        for step in (lambda: self._context and self._context.close(),
                     lambda: self._browser and self._browser.close(),
                     lambda: self._pw and self._pw.stop()):
            try:
                step()
            except Exception:  # noqa: BLE001 — already gone; the rest must still close
                pass

    def _record_run(self, conn) -> None:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO scrape_run (manufacturer, started_at, completed_at, cars_processed, new_parts, "
                    "updated_parts, success, error_message) VALUES (%s, %s, now() AT TIME ZONE 'utc', %s, %s, %s, %s, %s)",
                    (self.config_name, self.stats.started_at, self.stats.vehicles_done + self.stats.no_catalog,
                     self.stats.parts_new, self.stats.parts_updated, self.stats.stop_reason in ("deadline", "queue_empty", "max_vehicles"),
                     self.stats.stop_reason[:1000] or None),
                )
            conn.commit()
        except Exception as ex:  # noqa: BLE001
            print(f"could not record scrape_run: {ex}")
            conn.rollback()


def _site_error(ex: BaseException) -> str:
    if isinstance(ex, (Browser403Error, Browser429Error)):
        return f"blocked: {type(ex).__name__}"
    if isinstance(ex, SiteMoved):
        return f"site moved: {ex}"
    return f"site unavailable: {ex}"


def _seconds(s: float):
    from datetime import timedelta
    return timedelta(seconds=s)
