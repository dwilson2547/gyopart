"""Update scraper v2 (docs/design-v2.md): DB as state, one browser session per run.

A run: VPN check → one stealth browser context → claim a vehicle from scrape_target → crawl it
(select it in the session → categories → diagrams → part pages, through webcache/imgcache, permits from
request-auth) → write it in one transaction → pause → next, until the deadline, the queue is empty, or a
stop condition. How the site addresses a vehicle is in storefront.py.

Stop conditions raise RunStopped with an exit code for scrape-job-manager:
  75 transient — site unavailable (maintenance / challenge that doesn't clear / several pages in a row
     timing out or 5xx after retries), VPN down
  65 blocked/broken — 403/429, the site moved, or the site changed (markup or URLs)
Trouble met on one vehicle's pages, and streaks of failed / gone / empty vehicles, first check the site
against its homepage and a vehicle known to have parts (_site_check): if those read normally the rows are
the problem, so they are recorded and the run goes on; only a site that fails the check stops the run. A
run that ends with such vehicles still unexplained checks the site before it reports success.
"""
from __future__ import annotations

import contextlib
import io
import mimetypes
import os
import random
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

ensure_singlethreaded_src_path()

from cache_client import WebCacheClient  # noqa: E402
from request_auth_client import RequestAuthClient  # noqa: E402
from utils.CachedParser import CachedParser  # noqa: E402
from utils.Configs import Configs  # noqa: E402
from utils.Constants import PageType, Steps  # noqa: E402
from utils.Exceptions import (  # noqa: E402
    Browser403Error, Browser429Error, InternetDownError, PageRetrievalError, SiteUnavailableError,
)

import storefront  # noqa: E402
import vpn  # noqa: E402
import work_queue as q  # noqa: E402
from recent_tree_builder import RecentTreeBuilder, is_hard_block  # noqa: E402
from writer import ScrapedVehicle, Target, write_vehicle  # noqa: E402

if TYPE_CHECKING:
    from playwright.sync_api import BrowserContext, Page

# Streaks of vehicles since the last one written with parts, by what happened to them (FailureStreaks).
# Reaching one checks the site (_site_check); passing doubles that streak's limit for the rest of the run.
MAX_CONSECUTIVE_FAILURES = 5
# Gone vehicles (the site no longer lists them) have a longer streak: a stale batch of renamed slugs is
# normal queue debris (17 in one Volvo run, 2026-12-10), while dozens in a row may mean the site changed.
MAX_CONSECUTIVE_GONE = 25
# Vehicles with nothing to sell (no catalogue, or written without parts): the newest model year often has
# dozens in a row (GM's 2027s), but so would a markup change, which would otherwise write off the queue
# silently now that nothing is refreshed.
MAX_CONSECUTIVE_EMPTY = 10
MAX_SITE_CHECKS = 10  # per run; past that the run stops as transient (75) instead of checking again
# A run that read no vehicle is not a success once this many failed for the first time. Lower than the
# streak that checks the site, because a fault deep in a vehicle's pages takes most of a vehicle's time to
# show, and a two-hour run fits few of those (prod read a vehicle in 11 to 30 minutes, 2026-12-18/19).
MIN_UNREAD_RUN_FAILURES = 3
REFERENCE_VEHICLES = 3  # a site check passes if any of these (different models) still reads normally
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
# A new session's first page makes its start-up requests at once, none of them with a session cookie yet,
# and the site answers each with a different one: the browser keeps whichever answer lands last (seen in
# 8 of 8 fresh Volvo sessions, 2026-12-29). What the site issued under a cookie that lost is refused from
# then on: the page's own CSRF token was, in the 2 of those 8 sessions where its answer's cookie lost.
# So a session is used only once the site has answered every request of its first page: none unanswered
# for SESSION_SETTLE_QUIET_S, waiting no longer than SESSION_SETTLE_MAX_S.
SESSION_SETTLE_QUIET_S = 1.0
SESSION_SETTLE_MAX_S = 20
# A refused token or select request: this storefront answers 403 with an empty body (Laravel answers a
# lapsed token 419). REFUSED_WAIT_S, then once more with a new token; then a new session. One that cures
# the refusal costs nothing more; after MAX_UNCURED_SESSIONS that did not, the run opens no more for
# this: the refusals are not the session's, and each new one throws the Cloudflare clearance away.
REFUSED = (401, 403, 419)
REFUSED_WAIT_S = 5
MAX_UNCURED_SESSIONS = 2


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


def _said(body: str) -> str:
    """The start of an answer on one line, for a message."""
    return " ".join(body[:120].split())


def _no_categories(page: str) -> Exception:
    """What a parts page without OEM categories means. A vehicle with nothing to sell keeps the category
    sidebar, with accessory or aftermarket categories only: no catalogue. Without the sidebar it isn't an
    empty vehicle; it's a page we can't read."""
    if storefront.has_category_sidebar(page):
        return NoCatalog()
    return UnrecognisedPage("the vehicle's parts page has no category list (markup changed?)")


_DEFAULT = object()  # get_page: the run's cache age limit


class RunStopped(Exception):
    def __init__(self, exit_code: int, reason: str):
        super().__init__(reason)
        self.exit_code = exit_code
        self.reason = reason


@dataclass
class SiteRequests:
    """A session's requests to its site while they are watched (UpdaterV2._site_requests): those with no
    answer yet, each with the tab that was open when it was asked, and when the last one was asked or
    answered."""
    unanswered: dict = field(default_factory=dict)
    last: float = field(default_factory=lambda: time.monotonic())


class PageCrashed(Exception):
    """The tab's renderer died (Playwright "Page crashed" / "Target crashed"); the browser is fine."""


class PageFetchError(SiteUnavailableError):
    """One navigation timed out or answered 5xx. get_page retries it and then skips the page; where a
    single page decides the run (session start, discovery) it stays a SiteUnavailableError."""


class SiteMoved(Exception):
    """The site redirects to another domain (Audi → audi.oempartsonline.com, found 2026-10-11): its
    config and targets need updating, so the run stops as broken (65) instead of misreading pages."""


class RedirectedAway(Exception):
    """The vehicle's parts page led somewhere else (homepage, a login or region page): more likely a site
    hiccup than a vehicle the site dropped, so the vehicle fails and is retried with backoff instead of
    being recorded as gone, which is final."""


class VehicleGone(Exception):
    """The site's vehicle picker no longer offers this trim and engine for the model year: the site
    renamed the slug and discovery queued the new one (Volvo 2023: …--2-0l-l4-mild-hybrid-ev-gas-mhev
    became …--2-0l-l4-electric-gas). Recorded as gone (q.mark_gone), never 'no catalogue', and counted on
    its own streak (MAX_CONSECUTIVE_GONE): five stale ones in a row ended every Volvo run within minutes,
    Nov-Dec 2026."""


class SelectionFailed(Exception):
    """The picker lists the vehicle but the site would not select it. The vehicle fails and is retried;
    nothing is read for it, since pages read without the selection list the whole model's parts."""


class WrongVehicle(Exception):
    """A page's tile doesn't name the vehicle being crawled: the session lost the selection (a new
    browser context, an expired session) or the page came from a cache holding another session's copy. Its
    parts are another vehicle's or the whole model's, so it is never parsed or cached; the vehicle is
    selected again and the page read once more before the vehicle fails."""


class PageNotFound(PageRetrievalError):
    """The site answered and the page doesn't exist (404, or its 'Page Not Found' page): a dead link, not
    an outage."""


class UnrecognisedPage(Exception):
    """A page that should hold the catalogue doesn't look like one: the parts page has no category list
    at all, none of its category pages could be read, or the token endpoint gives no token. Markup
    drift, not an empty vehicle: the vehicle fails (and counts toward a site check), and is never recorded
    as having nothing to sell."""


class FailureStreaks:
    """What the run has met since its last vehicle written with parts, by kind: "failed", "gone" (no
    longer listed by the site) and "empty" (no catalogue, or written without parts). A streak reaching its
    limit is either a batch of bad rows or a changed site, and the run checks the site to tell which; if
    the site is fine, that streak starts over with twice the limit."""

    LIMITS = {"failed": MAX_CONSECUTIVE_FAILURES, "gone": MAX_CONSECUTIVE_GONE, "empty": MAX_CONSECUTIVE_EMPTY}
    WHAT = {"failed": "vehicles failed", "gone": "vehicles gone from the site", "empty": "vehicles with nothing to sell"}

    def __init__(self) -> None:
        self.limit = dict(self.LIMITS)
        self.ids: dict[str, list[int]] = {k: [] for k in self.LIMITS}
        self.last: dict[str, str] = {}
        self.read = 0  # vehicles written with parts this run
        self.new_failures: list[int] = []  # rows that failed this run and had not failed before it

    def ok(self) -> None:
        self.read += 1
        for ids in self.ids.values():
            ids.clear()

    def record(self, kind: str, target_id: int, what: str, retry: bool = False) -> bool:
        """Count one vehicle; True when its streak has reached the limit. retry: the row was already
        failed when the run claimed it, so its failing again is no news about the scraper."""
        self.ids[kind].append(target_id)
        self.last[kind] = what
        if kind == "failed" and not retry:
            self.new_failures.append(target_id)
        return len(self.ids[kind]) >= self.limit[kind]

    def passed(self, kind: str) -> None:
        """The site checked out: these were bad rows. Start over, and ask for twice as many next time."""
        self.ids[kind].clear()
        self.limit[kind] *= 2

    def describe(self, kind: str) -> str:
        return f"{len(self.ids[kind])} {self.WHAT[kind]} in a row; last: {self.last.get(kind)}"

    def open_kinds(self) -> list[str]:
        """The kinds met since the last vehicle with parts: what the run has not yet seen the site explain."""
        return [kind for kind, ids in self.ids.items() if ids]

    def rows(self) -> list[int]:
        """Every row recorded since the last vehicle with parts: what a changed site may have misread, put
        back when the run stops on a failed site check. Gone and empty rows are otherwise never claimed
        again; failed ones would sit out their backoff, and the next run, finding nothing due, would
        report a success it never earned (Mercedes, 2026-12-28: "recovered" a day after "site changed")."""
        return self.ids["failed"] + self.ids["gone"] + self.ids["empty"]

    def final_rows(self) -> list[int]:
        """The rows of rows() that are never claimed again as recorded, gone and empty: put back when the
        deadline cuts a site check short, so that nothing it could not confirm stays final and the next
        run has a reason to meet the site. Failed rows keep their backoff: they come back by themselves."""
        return self.ids["gone"] + self.ids["empty"]


class NoCatalog(Exception):
    """The site has the vehicle and no OEM parts for it: its parts page lists no part categories, or leads
    to the aftermarket categories (`…/categories?brandType=aftermarket`). That is a model year the
    catalogue hasn't reached yet (GM's 2027s) or another brand on a multi-make picker (Mopar lists 78
    makes, the Toyota dealer 18; found 2026-10-13); the page doesn't say which."""


class DeadlineReached(Exception):
    """SCRAPE_DEADLINE passed mid-vehicle. One vehicle can take over an hour (BMW: ~1,000 part pages at
    ~4.5 s), and checking only between vehicles let a run overrun into the Job's hard kill (2026-10-13).
    The vehicle is released, not failed: its pages are in webcache, so the next run re-reads them fast."""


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
        self._uncured_sessions = 0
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
        with self._site_requests() as requests_seen:
            self._navigate(self.base_url)  # homepage first: clears Cloudflare once for the whole session
            self._settle(requests_seen)

    @contextlib.contextmanager
    def _site_requests(self):
        """The session's requests to the site, watched while inside (SiteRequests). Only the site's own:
        its pages' other traffic may never go quiet (_navigate_once). The handlers are functions of ours
        because Playwright sets an attribute on its handlers, which a built-in method does not take."""
        site, seen = urlparse(self.base_url).netloc, SiteRequests()

        def asked(request):
            if urlparse(request.url).netloc == site:
                seen.unanswered[request] = self._page
                seen.last = time.monotonic()

        def answered(request):
            if seen.unanswered.pop(request, None) is not None:
                seen.last = time.monotonic()
        events = (("request", asked), ("requestfinished", answered), ("requestfailed", answered))
        for event, handler in events:
            self._context.on(event, handler)
        try:
            yield seen
        finally:
            for event, handler in events:
                self._context.remove_listener(event, handler)

    def _settle(self, seen: SiteRequests) -> None:
        """Wait until the site has answered every request of a new session's first page, so that the
        session cookie is the one the session keeps (SESSION_SETTLE_QUIET_S: why)."""
        from playwright.sync_api import Error as PlaywrightError
        started = time.monotonic()
        while True:
            try:  # first, always: Playwright delivers the request events only while one of its calls waits
                self._page.wait_for_timeout(250)
            except PlaywrightError as ex:
                if "crashed" in str(ex).lower():
                    raise PageCrashed(str(ex).splitlines()[0]) from ex
                raise
            # A tab replaced after a crash (_navigate_in_tab) left its requests behind: never answered.
            unanswered = sum(tab is self._page for tab in seen.unanswered.values())
            if not unanswered and time.monotonic() - seen.last >= SESSION_SETTLE_QUIET_S:
                return
            if time.monotonic() - started >= SESSION_SETTLE_MAX_S:
                print(f"  the session's first page was still making requests after {SESSION_SETTLE_MAX_S}s "
                      f"({unanswered} unanswered); going on", flush=True)
                return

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

    def get_page(self, url: str, max_age=_DEFAULT, live: bool = False, key: Optional[str] = None,
                 accept=None) -> str:
        """Rendered HTML for url, from webcache when fresh and valid; maintenance/challenge pages raise
        SiteUnavailableError and are never cached. max_age (seconds, None = any age) overrides the run's
        limit; live skips the cache read (the page is still stored).

        key: the webcache key, where the URL alone doesn't identify the content (_vehicle_page).
        accept(content, final_url): None, or the exception that says what is wrong with the page. A cached
        copy it rejects is dropped and the page read live; a live page it rejects is raised, not cached."""
        key = key or url
        # The cache is an optimisation: a webcache error is a miss / a skipped store, never a failed
        # vehicle (a dropped connection lost a 100-category crawl in the first live run, 2026-10-11).
        cached = None
        if not live:
            try:
                cached = self.web_cache.get(key, max_age=self.max_cache_age_s if max_age is _DEFAULT else max_age)
            except Exception as ex:  # noqa: BLE001
                print(f"webcache get failed ({type(ex).__name__}), fetching live: {url}")
        if cached:
            if self.parser.check_cached_page(cached["content"]) and not (accept and accept(cached["content"], url)):
                return cached["content"]
            try:
                self.web_cache.delete(cached["content_hash"])
            except Exception as ex:  # noqa: BLE001
                print(f"webcache delete failed ({type(ex).__name__})")

        for attempt in (1, 2):
            resp = self._navigate_retrying(url)
            if resp is not None and resp.status == 404:
                raise PageNotFound(f"404: {url}")
            content = self._content()
            final = self._page.url  # after reading: a script redirect may have moved it since goto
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
        problem = accept(content, final) if accept else None
        if problem is not None:
            raise problem
        try:
            self.web_cache.store(key, content, client_name=f"parts-direct-{self.config_name}")
        except Exception as ex:  # noqa: BLE001
            print(f"webcache store failed ({type(ex).__name__}), continuing: {url}")
        return content

    def _ajax(self, what: str, js: str, args) -> tuple[int, str]:
        """One of the site's AJAX endpoints, requested from inside a page of the site (storefront.*_JS)
        under a permit: its status and body. A Cloudflare block and a 429 are raised as the run's. A
        challenge or maintenance page, a server error or no answer at all is retried like a flaky page and
        then raised as the site's trouble, as on one of its pages. Cloudflare challenges these requests
        now and then ("Just a moment...", 403: dev mazda run, 2026-12-29; the next vehicle's went through)."""
        site = urlparse(self.base_url).netloc
        if urlparse(self._page.url).netloc != site:  # the request must come from a page of the site
            self._navigate_retrying(self.base_url)
        waits = list(FETCH_RETRY_WAITS_S)
        while True:
            with self.request_auth.acquire(site) as permit:
                answer = self._read(lambda: self._page.evaluate(js, args))
                permit.set_status(answer["status"])
            status, body = answer["status"], answer["body"]
            if is_hard_block(status, body):
                raise Browser403Error(f"{what} blocked by Cloudflare ({status})")
            if status == 429:
                raise Browser429Error(f"{what} answered 429")
            if not (status == 0 or status >= 500 or (status != 200 and self._unavailable(body))):
                return status, body
            if not waits:
                raise SiteUnavailableError(f"{what} answered HTTP {status}: {_said(body)!r}")
            wait = waits.pop(0)
            self._check_deadline()
            print(f"  {what} answered {status}; retrying in {wait}s", flush=True)
            time.sleep(wait)

    def _select_once(self, form: dict) -> tuple[str, int, str]:
        """One try at a selection: a CSRF token from the site's token endpoint (storefront.TOKEN_JS: why
        not the page's), then the select request with it. Which of the two answered, its status and body:
        the select request, unless the token request was refused."""
        what = "the token request"
        status, body = self._ajax(what, storefront.TOKEN_JS, storefront.TOKEN_PATH)
        if status in REFUSED:
            return what, status, body
        token = storefront.token(body) if status == 200 else None
        if not token:
            raise UnrecognisedPage(f"the site's token endpoint answered HTTP {status}: {_said(body)!r}")
        what = "the select request"
        return (what, *self._ajax(what, storefront.SELECT_JS, [storefront.SELECT_PATH, form, token]))

    def _makes(self) -> str:
        """The site's makes list (JSON), where discovery starts: a top-level navigation to the makes
        endpoint, then back to the homepage, from which the picker's lists are requested. On 2026-10-11
        the lists answered 403 until a session had made that navigation (⚠ not re-checked on the
        storefront of 2026-12-17: Volvo's answered without it, 2026-12-29)."""
        self._navigate_retrying(self.base_url + storefront.MAKES_PATH)
        makes = self._read(lambda: self._page.inner_text("body"))
        self._navigate_retrying(self.base_url)
        return makes

    def _select(self, t: Target) -> str:
        """Make t the session's selected vehicle, as the site's own picker does, and return what its pages
        then show in their tile (storefront.selected). Every page of a vehicle is read under its
        selection: without one the same URLs list the whole model's parts.

        Raises VehicleGone when the site's picker no longer offers the trim and engine, SelectionFailed
        when it does but the site would not select them, SiteUnavailableError when the token or select
        request is answered by a challenge or maintenance page, a server error or nothing, and that
        doesn't clear, or when a new session can't be opened."""
        if not (t.trim and t.engine):  # nothing to select with, and no reason to call the vehicle gone
            raise SelectionFailed("the queue row has no trim or engine")
        form = storefront.select_form(t.year, t.make, t.model, t.trim, t.engine)
        # A token is good only with the session cookie it was issued under, and a session's cookie can
        # still change while its first page's requests are being answered (SESSION_SETTLE_QUIET_S). So a
        # refusal gets a new token a moment later, and after that a new session (REFUSED).
        what, status, body = self._select_once(form)
        if status in REFUSED:
            print(f"  {what} answered {status}; once more with a new token in {REFUSED_WAIT_S}s", flush=True)
            self._check_deadline()
            time.sleep(REFUSED_WAIT_S)
            what, status, body = self._select_once(form)
        if status in REFUSED and self._uncured_sessions < MAX_UNCURED_SESSIONS:
            print(f"  {what} answered {status} again; once more in a new session", flush=True)
            self._check_deadline()
            self._start_session()
            what, status, body = self._select_once(form)
            if status in REFUSED:
                self._uncured_sessions += 1
        shown = storefront.selected(body, t.year, t.make, t.model, t.trim, t.engine) if status == 200 else None
        if shown:
            return shown
        if status != 200:
            raise SelectionFailed(f"{what} answered HTTP {status}: {_said(body)!r}")
        if not self._listed(t):
            raise VehicleGone("the site's vehicle picker no longer lists this trim and engine")
        raise SelectionFailed(f"the picker lists the vehicle but selecting it answered {_said(body)!r}")

    def _unavailable(self, body: str) -> bool:
        """Is this answer the site's challenge or maintenance page, as check_page reads one? Any other
        refusal page (a plain "403 Forbidden") is not: Cloudflare's block is caught by is_hard_block, and
        the rest fail the one vehicle, so a streak of them costs one site check, not one each."""
        try:
            self.parser.check_page(body)
        except SiteUnavailableError:
            return True
        except (Browser403Error, Browser429Error, InternetDownError):
            return False
        return False

    def _listed(self, t: Target) -> bool:
        """Does the site's picker still offer t's engine under its trim? What tells a vehicle the site
        dropped or renamed (final: recorded gone) from one it failed to select (retried)."""
        picker = RecentTreeBuilder(self.base_url, 1, self.request_auth)
        engines = picker._fetch_options(
            picker._build_params(Steps.ENGINE, str(t.year), t.make, t.model, t.trim), page=self._page)
        if not isinstance(engines, list):
            raise SelectionFailed(f"the vehicle picker answered {str(engines)[:120]!r}")
        return any(isinstance(e, dict) and e.get("url") == t.engine for e in engines)

    def _vehicle_page(self, t: Target, shown: str, url: str, max_age=_DEFAULT, live: bool = False,
                      parts_page: bool = False) -> str:
        """A page of the selected vehicle t (its parts page or one of its category pages), which `shown`
        says its tile must name. Cached under a key that carries the trim and engine, since the URL is the
        model's; returned, and cached, only if it is the page asked for and names t. One that names
        another vehicle or none gets the vehicle selected again and one more live read.

        Fetched past the site's edge cache (storefront.uncached): Cloudflare keeps for a day any of these
        pages that a session with no vehicle selected has loaded, and serves that copy to every session.

        Raises PageNotFound for a category link that leads elsewhere, RedirectedAway for the parts page
        doing so, NoCatalog when it leads to the model's aftermarket categories (the site has no OEM parts
        for the vehicle), WrongVehicle if the page is where it should be and its tile is still wrong after
        selecting again."""
        wanted = _path(url)

        def check(reselected: bool):
            def problem(content: str, final: str) -> Optional[Exception]:
                got = storefront.shown_vehicle(content)
                named = storefront.same_vehicle(got, shown)
                wrong = WrongVehicle(f"page shows {repr(got) if got else 'no vehicle'}, not {shown!r}: {url}")
                if not named and not reselected:
                    # Another vehicle's page, the model's, or one with no tile. The session may have lost
                    # its selection, so where the page led says nothing yet: select again first.
                    return wrong
                if _path(final) == wanted:
                    return None if named else wrong
                # The vehicle is selected (just now, if the tile disagreed), and the link leads elsewhere.
                if not parts_page:
                    # Whatever the tile there says: the edge serves that page from any session's copy.
                    return PageNotFound(f"category link leads to {final}")
                if got and not named:
                    return wrong  # another vehicle's answer is never taken as this one's
                if "brandtype=aftermarket" in urlparse(final).query.lower():
                    return NoCatalog()  # GM's names the vehicle; one with no tile is believed only here
                return RedirectedAway(f"the vehicle's parts page led to {final}")
            return problem

        key = storefront.page_key(url, t.trim, t.engine)
        for again in (False, True):
            try:
                return self.get_page(storefront.uncached(url), max_age=max_age, live=live or again, key=key,
                                     accept=check(reselected=again))
            except WrongVehicle as ex:
                if again:
                    raise
                print(f"  {ex}; selecting the vehicle again", flush=True)
                self._select(t)

    def _categories(self, t: Target, shown: str, max_age=_DEFAULT, live: bool = False) -> list[dict]:
        """The selected vehicle's part categories, from its parts page. Raises NoCatalog when the site has
        no OEM parts for it, UnrecognisedPage when the page has no category list at all."""
        page = self._vehicle_page(t, shown, storefront.parts_url(self.base_url, t.year, t.make, t.model),
                                  max_age=max_age, live=live, parts_page=True)
        categories = self.parser.parse_cached_page(page, PageType.CATEGORIES)
        if not categories:
            raise _no_categories(page)
        return categories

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

        shown = self._select(t)
        t.page_url = storefront.model_url(self.base_url, t.year, t.make, t.model)  # recorded on the car row
        age = self._page_age(t)
        categories = self._categories(t, shown, max_age=age)

        diagrams, part_urls, dead, unreadable = [], {}, [], 0
        for cat in categories:
            self._check_deadline()
            try:
                # any other failed category page fails the vehicle
                src = self._vehicle_page(t, shown, cat["url"], max_age=age)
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
        """Cache age for a vehicle's own pages (parts page and category pages). The newest model years fill in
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
        new site), as before the check existed; None to carry on once the homepage reads.

        Raises DeadlineReached when the deadline cuts it short: nothing was learned either way."""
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
                problems.append(self._reference_problem(ref))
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
        except DeadlineReached:  # nothing learned: the caller must not read that as a site that reads normally
            raise
        except Exception as ex:  # noqa: BLE001 — can't tell: stop as transient, as before the check existed
            return RunStopped(75, f"site check failed: {type(ex).__name__}: {str(ex)[:200]}")
        if problems[-1] is not None:
            more = f" (and {len(problems) - 1} more vehicle(s) known to have parts)" if len(problems) > 1 else ""
            return RunStopped(65, f"site check: {problems[0]}{more}")
        print("  site reads normally: the trouble is in these rows; carrying on", flush=True)
        return None

    def _reference_problem(self, t: Target) -> Optional[str]:
        """What is wrong with a vehicle known to have parts, read live; None if it still reads as one: the
        site selects it, its parts page lists categories, and one of its first category pages lists parts."""
        name = f"{t.year} {t.make} {t.model} {t.trim} {t.engine}"
        try:
            shown = self._select(t)
            categories = self._categories(t, shown, live=True)
        except VehicleGone:
            return f"a vehicle known to have parts is no longer listed by the site's picker: {name}"
        except NoCatalog:
            return f"a vehicle known to have parts shows no part categories: {name}"
        except (SelectionFailed, WrongVehicle, RedirectedAway, UnrecognisedPage, PageRetrievalError) as ex:
            return f"a vehicle known to have parts can't be read ({name}): {type(ex).__name__}: {ex}"
        unread = []
        for cat in categories[:3]:
            try:
                src = self._vehicle_page(t, shown, cat["url"], live=True)
            except (PageRetrievalError, WrongVehicle, SelectionFailed, VehicleGone, UnrecognisedPage) as ex:
                unread.append(f"{type(ex).__name__}: {ex}")  # the next page, then the next reference
                continue
            _diag, plist = self.parser.parse_cached_page(src, PageType.DIAGRAMS, {
                "base_car_url": storefront.model_url(self.base_url, t.year, t.make, t.model),
                "category_page_url": cat["url"]})
            if plist:
                return None
        if len(unread) == len(categories[:3]):  # none was read: that is not a page without parts
            return f"a vehicle known to have parts can't be read ({name}): {unread[-1]}"
        return f"no parts on the first category pages of a vehicle known to have parts (markup changed?): {name}"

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
        if self._deadline_near():
            self.stats.stop_reason = "deadline"
            return False
        return True

    def _deadline_near(self) -> bool:
        """Too close to the deadline to start a vehicle, or a site check."""
        return bool(self.deadline) and \
            datetime.now(timezone.utc).replace(tzinfo=None) + _seconds(MIN_START_S) > self.deadline

    def _start_session(self) -> None:
        """Open the session on the homepage and check it (challenge/block/maintenance?), retrying a
        timeout, 5xx or uncleared challenge SESSION_START_ATTEMPTS times."""
        for attempt in range(1, SESSION_START_ATTEMPTS + 1):
            try:
                self._open_session()
                self.parser.check_page(self._content())
                return
            except (SiteUnavailableError, vpn.VpnUnavailable, PageCrashed) as ex:
                if attempt == SESSION_START_ATTEMPTS:
                    raise
                self._check_deadline()  # a session is also opened mid-run, for a refused selection
                print(f"session start failed ({ex}); trying again in {SESSION_START_WAIT_S}s", flush=True)
                time.sleep(SESSION_START_WAIT_S)
                self._check_deadline()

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
            except (SiteUnavailableError, vpn.VpnUnavailable, PageCrashed, DeadlineReached) as ex:
                raise RunStopped(75, f"site unavailable at session start: {type(ex).__name__}: {ex}") from ex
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
            self._check_before_reporting(conn, mfr_id, streaks)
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
            return self._released_at_deadline(conn, t)
        except NoCatalog:
            conn.rollback()
            with conn.cursor() as cur:
                q.mark_no_catalog(cur, t.id)
            conn.commit()
            self.stats.no_catalog += 1
            kind, what = "empty", f"vehicle {t.id}: no catalogue"
            print("  no catalogue")
        except VehicleGone as ex:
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
            try:
                stop = self._site_check(conn, mfr_id, t.id, 75 if isinstance(ex, SiteUnavailableError) else 65)
            except DeadlineReached:  # the site's trouble or the row's: not known, and no time to find out
                return self._released_at_deadline(conn, t)
            if stop is not None:
                self._hand_back(conn, t)
                self._reopen(conn, streaks.rows())
                raise RunStopped(stop.exit_code, f"{_site_error(ex)}; {stop.reason}") from ex
            kind, what = "failed", self._fail(conn, t, ex)
        except Exception as ex:  # noqa: BLE001 — one vehicle's failure is recorded, run goes on
            if self._browser_gone(ex):
                self._hand_back(conn, t)  # not the vehicle's fault: it goes again
                print(f"  browser lost: {type(ex).__name__}", flush=True)
                self._reconnect()
                return "again"
            kind, what = "failed", self._fail(conn, t, ex)
        if kind and streaks.record(kind, t.id, what, retry=t.status == "failed"):
            # Without a vehicle to compare with: failed and gone streaks stop as they always did; a new
            # site's newest years can all be empty, so that streak carries on once the homepage reads.
            try:
                stop = self._site_check(conn, mfr_id, t.id, None if kind == "empty" else 65)
            except DeadlineReached:
                self._reopen(conn, streaks.final_rows())
                self.stats.stop_reason = "deadline"
                print("  deadline reached during the site check", flush=True)
                return "deadline"
            if stop is not None:
                self._reopen(conn, streaks.rows())
                raise RunStopped(stop.exit_code, f"{streaks.describe(kind)}; {stop.reason}")
            streaks.passed(kind)
        return "next"

    def _released_at_deadline(self, conn, t: Target) -> str:
        self._hand_back(conn, t)
        self.stats.stop_reason = "deadline"
        print("  deadline reached mid-vehicle: released, it goes again next run", flush=True)
        return "deadline"

    def _reopen(self, conn, target_ids: list[int]) -> None:
        """Undo what a site that failed its check may have made of these rows (FailureStreaks.rows)."""
        if not target_ids:
            return
        with conn.cursor() as cur:
            q.reopen(cur, target_ids)
        conn.commit()
        print(f"  put {len(target_ids)} vehicle(s) recorded failed, gone or empty back in the queue", flush=True)

    def _check_before_reporting(self, conn, mfr_id: int, streaks: FailureStreaks) -> None:
        """A run about to report success must have earned it. Two ways it has not:

        The queue ran out (or the vehicle limit was reached) with vehicles failed, gone or empty since
        the last one written with parts, too few to have triggered a site check, so nothing in the run
        shows that the site still reads: check now. Volvo's run of 2026-12-28 ended "Succeeded, 0 items"
        with both of its vehicles failing on a changed site. Not at a deadline: the check makes requests,
        there is no time left for them, and a run the deadline ended still has a queue to meet next time.

        MIN_UNREAD_RUN_FAILURES or more vehicles failed for the first time and not one was read, whatever
        a site check said. The check reads a reference vehicle only as far as its first category pages, so
        it cannot see a fault further in: the dev Mazda run of 2026-12-29 failed every vehicle on one
        stale category page in ~340 while the check passed. Stop as a broken scraper. The rows stay
        failed, since nothing shows the fault isn't theirs: they come back when their backoff lapses, and
        failing again then is no news and doesn't count, or a caught-up site with a few unreadable
        vehicles and nothing else due would stop like this every week. So a site with fewer new vehicles
        than the limit can still fail them all and report success."""
        kinds = streaks.open_kinds()
        if kinds and not self._deadline_near() and self._site_checks < MAX_SITE_CHECKS:
            try:
                stop = self._site_check(conn, mfr_id, 0, None)  # a new site with nothing to compare: the rule below
            except DeadlineReached:  # nothing learned, and with the queue run out the next run meets nothing
                self._reopen(conn, streaks.final_rows())
                stop = None
            if stop is not None:
                self._reopen(conn, streaks.rows())
                raise RunStopped(stop.exit_code, f"{'; '.join(streaks.describe(k) for k in kinds)}; {stop.reason}")
        if not streaks.read and len(streaks.new_failures) >= MIN_UNREAD_RUN_FAILURES:
            raise RunStopped(65, f"{len(streaks.new_failures)} vehicles failed for the first time and none was "
                                 f"read this run; last: {streaks.last.get('failed')}")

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
