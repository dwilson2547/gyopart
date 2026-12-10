#!/usr/bin/env python3
# Site:     Arizona Auto Parts (https://arizonaautoparts.com)
# Platform: Shopify storefront (since ~2026-12; was URG IIS Pro v2 until then)
# Strategy: static-html — GET /blogs/latest-arrivals?page=N, parse article.az-arr cards, follow rel=next
# Dedup key: VIN (stored as source_key)
# Locations: 2 yards (Phoenix, Tucson) on one site; inferred from the stock number's letter suffix
# Source identifier: "arizona_auto_parts"
# Last recon: 2026-12-09 — robots.txt allows /blogs/ for *; 24 cards a page, 5 pages (~120 vehicles,
#   about two weeks of arrivals). The old /parts/makes/ full inventory is gone and /products.json
#   answers 429, so the yard's whole stock can no longer be listed: runs are additive, nothing is
#   deactivated (vehicles from the old full crawls stay as they were).

import logging
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from junkyard_common.models import Location, ScrapeRun, Vehicle
from junkyard_common.db import get_engine
from cache_client import WebCacheClient
from request_auth_client import RequestAuthClient

# scrape_contract.py lives one level up in the repo and next to scraper.py in the image.
sys.path.append(str(Path(__file__).resolve().parent.parent))
from scrape_contract import Broken, run  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

BASE_URL                = "https://arizonaautoparts.com/"
ARRIVALS_URL            = BASE_URL + "blogs/latest-arrivals"
DOMAIN                  = "arizonaautoparts.com"
SOURCE                  = "arizona_auto_parts"
CLIENT_NAME             = "arizona_auto_parts"
MAX_PAGES               = 20  # 5 in practice; a cap in case rel=next ever loops

WEBCACHE_URL            = os.environ.get("WEBCACHE_URL", "http://webcache.scrapestack.local")
WEBCACHE_TIMEOUT        = float(os.environ.get("WEBCACHE_TIMEOUT", "30.0"))
REQUEST_AUTH_SERVER_URL = os.environ.get("REQUEST_AUTH_SERVER_URL", "request-auth-server.scrapestack.local:9000")
CACHE_MAX_AGE_SECONDS   = int(os.environ.get("CACHE_MAX_AGE_SECONDS", str(23 * 3600)))

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.5",
}

# Theme markup (Shopify theme "az"). Only this block should need changing on a redesign.
SELECTORS = {
    "card":     "article.az-arr",
    "stock":    "p.az-card__tag b.az-id",
    "title":    "h2.az-arr__title",          # "2017 Ford Explorer"
    "facts":    "dl.az-arr__facts > div",    # <dt>VIN|Miles|Arrived</dt><dd>…</dd>
    "image":    "a.az-arr__img img",         # absent when the car has no photo yet
    "next":     "nav.az-pages a[rel=next]",
}

# Makes of more than one word, as they appear in card titles. Everything else is one word.
MULTI_WORD_MAKES = ("ALFA ROMEO", "ASTON MARTIN", "LAND ROVER", "ROLLS ROYCE", "ROLLS-ROYCE")

# Stock suffix → location metadata.  "U" = unclassified; address unknown. The new site also shows
# H and U suffixes (2026-12); both go to U.
_LOCATION_DEFS = {
    "A": {
        "source_location_id": "A",
        "name":     "Arizona Auto Parts — Phoenix",
        "address":  "2021 W Buckeye Rd, Phoenix, AZ 85009",
        "city":     "Phoenix",
        "state":    "AZ",
        "zip_code": "85009",
        "phone":    "+1 602 253 5111",
    },
    "B": {
        "source_location_id": "B",
        "name":     "Arizona Auto Parts — Tucson",
        "address":  "6671 E Littletown Rd, Tucson, AZ 85756",
        "city":     "Tucson",
        "state":    "AZ",
        "zip_code": "85756",
        "phone":    "+1 520 479 1500",
    },
    "U": {
        "source_location_id": "U",
        "name":     "Arizona Auto Parts — Unknown Location",
        "address":  None,
        "city":     None,
        "state":    "AZ",
        "zip_code": None,
        "phone":    None,
    },
}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _fetch(
    http: requests.Session,
    web_cache: WebCacheClient,
    request_auth: RequestAuthClient,
    url: str,
) -> str:
    entry = web_cache.get(url, max_age=CACHE_MAX_AGE_SECONDS)
    if entry:
        return entry["content"]

    logger.info("GET %s", url)
    with request_auth.acquire(DOMAIN) as permit:
        resp = http.get(url, headers=HEADERS, timeout=60)
        permit.set_status(resp.status_code)
        if resp.status_code == 429:
            logger.error("429 received — aborting run")
            raise Broken(f"429 rate limited by {SOURCE}")
        resp.raise_for_status()

    web_cache.store(url, resp.text, CLIENT_NAME)
    return resp.text


def _parse_mileage(raw: str | None) -> int | None:
    digits = re.sub(r"[^\d]", "", raw or "")
    return int(digits) if digits else None


def _parse_arrival_date(raw: str | None) -> datetime | None:
    if not raw:
        return None
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(raw.strip(), fmt)
        except ValueError:
            continue
    return None


def _stock_suffix(stock: str) -> str:
    """Return the trailing alpha suffix from a stock number, defaulting to 'U'."""
    if stock and stock[-1].isalpha():
        suffix = stock[-1].upper()
        return suffix if suffix in _LOCATION_DEFS else "U"
    return "U"


def _split_title(title: str) -> tuple[int | None, str | None, str | None]:
    """'2014 Land Rover Range Rover Sport' → (2014, 'LAND ROVER', 'RANGE ROVER SPORT'). Upper case, as
    the old site gave make/model and as existing rows (and yard rules) hold them."""
    words = title.upper().split()
    year = int(words[0]) if words and re.fullmatch(r"\d{4}", words[0]) else None
    rest = " ".join(words[1:] if year else words)
    for make in MULTI_WORD_MAKES:
        if rest == make or rest.startswith(make + " "):
            return year, make, rest[len(make):].strip() or None
    make, _, model = rest.partition(" ")
    return year, make or None, model or None


def _parse_card(card) -> dict | None:
    """One article.az-arr card. None when the stock number or a 17-character VIN is missing."""
    stock_el = card.select_one(SELECTORS["stock"])
    stock = stock_el.get_text(strip=True) if stock_el else ""
    facts = {}
    for row in card.select(SELECTORS["facts"]):
        dt, dd = row.find("dt"), row.find("dd")
        if dt and dd:
            facts[dt.get_text(strip=True).lower()] = dd.get_text(strip=True)
    vin = facts.get("vin", "").upper()
    if not stock or len(vin) != 17:
        return None

    title_el = card.select_one(SELECTORS["title"])
    year, make, model = _split_title(title_el.get_text(" ", strip=True) if title_el else "")

    img = card.select_one(SELECTORS["image"])
    preview = img.get("src") if img else None
    if preview and preview.startswith("//"):
        preview = "https:" + preview

    return {
        "stock":             stock,
        "suffix":            _stock_suffix(stock),
        "vin":               vin,
        "year":              year,
        "make":              make,
        "model":             model,
        "mileage":           _parse_mileage(facts.get("miles")),
        "arrival_date":      _parse_arrival_date(facts.get("arrived")),
        "preview_image_url": preview,
    }


def _parse_page(html: str) -> tuple[list[dict], str | None]:
    """Cards on one listing page, and the absolute URL of the next page (None on the last)."""
    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select(SELECTORS["card"])
    vehicles = [v for v in (_parse_card(c) for c in cards) if v]
    if len(vehicles) < len(cards):
        logger.info("Skipped %d cards without stock number or VIN", len(cards) - len(vehicles))
    nxt = soup.select_one(SELECTORS["next"])
    return vehicles, (urljoin(BASE_URL, nxt["href"]) if nxt and nxt.get("href") else None)


def _crawl_arrivals(
    http: requests.Session,
    web_cache: WebCacheClient,
    request_auth: RequestAuthClient,
) -> list[dict]:
    vehicles: dict[str, dict] = {}
    url, pages = ARRIVALS_URL, 0
    while url and pages < MAX_PAGES:
        found, url = _parse_page(_fetch(http, web_cache, request_auth, url))
        pages += 1
        if pages == 1 and not found:
            raise Broken("0 vehicles on the first latest-arrivals page — possible layout change")
        for v in found:
            vehicles.setdefault(v["vin"], v)
        logger.info("Page %d: %d vehicles (%d so far)", pages, len(found), len(vehicles))
    return list(vehicles.values())


def _ensure_locations(db: Session, now: datetime) -> dict[str, int]:
    """Seed all location rows and return {suffix: location_id}."""
    location_ids = {}
    for suffix, defn in _LOCATION_DEFS.items():
        obj = db.query(Location).filter_by(source=SOURCE, source_location_id=suffix).first()
        if obj is None:
            obj = Location(
                source=SOURCE,
                is_active=True,
                first_seen_at=now,
                last_seen_at=now,
                **defn,
            )
            db.add(obj)
            db.commit()
            db.refresh(obj)
        location_ids[suffix] = obj.id
    return location_ids


def _upsert_vehicles(
    db: Session,
    location_ids: dict[str, int],
    vehicles: list[dict],
    now: datetime,
) -> tuple[int, int]:
    """Insert or refresh each listed vehicle, one statement per row. Additive: the listing shows
    recent arrivals only, so a vehicle missing from it is no evidence it left the yard."""
    current_vins = {v["vin"] for v in vehicles}
    existing_vins: set[str] = {
        row[0]
        for row in db.query(Vehicle.source_key)
        .filter(Vehicle.source == SOURCE, Vehicle.source_key.in_(current_vins))
        .all()
    }

    new_count = updated_count = 0
    for data in vehicles:
        vin = data["vin"]
        location_id = location_ids.get(data["suffix"], location_ids["U"])
        fields = {
            "location_id":       location_id,
            "year":              data.get("year"),
            "make":              data.get("make"),
            "model":             data.get("model"),
            "mileage":           data.get("mileage"),
            "arrival_date":      data.get("arrival_date"),
            "preview_image_url": data.get("preview_image_url"),
        }
        stmt = (
            pg_insert(Vehicle)
            .values(source=SOURCE, source_key=vin, vin=vin, is_active=True,
                    first_seen_at=now, last_seen_at=now, **fields)
            .on_conflict_do_update(
                constraint="uq_vehicle_source",
                set_={**fields, "last_seen_at": now, "is_active": True},
            )
        )
        db.execute(stmt)
        db.commit()
        if vin in existing_vins:
            updated_count += 1
        else:
            new_count += 1
    return new_count, updated_count


def main() -> dict:
    request_auth = RequestAuthClient(REQUEST_AUTH_SERVER_URL)
    engine = get_engine()
    now = _utcnow()

    with Session(engine) as db:
        location_ids = _ensure_locations(db, now)
        run = ScrapeRun(source=SOURCE, location_id=None, started_at=now)
        db.add(run)
        db.commit()
        db.refresh(run)
        run_id = run.id

    try:
        with WebCacheClient(WEBCACHE_URL, timeout=WEBCACHE_TIMEOUT) as web_cache:
            vehicles = _crawl_arrivals(requests.Session(), web_cache, request_auth)

        with Session(engine) as db:
            new_c, updated_c = _upsert_vehicles(db, location_ids, vehicles, now)

        logger.info("Run complete — listed=%d  new=%d  updated=%d", len(vehicles), new_c, updated_c)

        with Session(engine) as db:
            run = db.get(ScrapeRun, run_id)
            run.completed_at = _utcnow()
            run.total_in_feed = len(vehicles)
            run.new_vehicles = new_c
            run.updated_vehicles = updated_c
            run.removed_vehicles = 0
            run.success = True
            db.commit()

        return {"items": len(vehicles), "new": new_c, "updated": updated_c, "removed": 0}

    except Exception as exc:
        if not isinstance(exc, Broken):
            logger.exception("Scraper failed: %s", exc)
        with Session(engine) as db:
            run = db.get(ScrapeRun, run_id)
            run.completed_at = _utcnow()
            run.error_message = str(exc)[:1000]
            run.success = False
            db.commit()
        raise

    finally:
        request_auth.close()


if __name__ == "__main__":
    run(main)
