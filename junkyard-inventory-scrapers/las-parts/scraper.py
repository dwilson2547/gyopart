#!/usr/bin/env python3
# Site:     Lentini Auto Salvage (https://www.las-parts.com)
# Platform: URG IIS Pro v2 — SSR make/model crawl
# Strategy: GET /parts/makes/ → /parts/{MAKE}/ → /parts/{MAKE}/{MODEL}/ → parse .card-price divs
# Dedup key: VIN (stored as source_key)
# Locations: 3 yard IDs (NJ12, NJ29, II08) inferred from CDN image URL prefix
# Source identifier: "las_parts"

import logging
import sys
from pathlib import Path
import os
import re
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup, NavigableString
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

BASE_URL                = "https://www.las-parts.com/"
DOMAIN                  = "las-parts.com"
SOURCE                  = "las_parts"
CLIENT_NAME             = "las_parts"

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

# CDN prefix (lowercase) → source_location_id
_CDN_TO_YARD = {"nj12": "NJ12", "nj29": "NJ29", "ii08": "II08"}
_CDN_YARD_RE = re.compile(r"cloudfront\.net/([^/]+)/images/")

# UNKNOWN covers vehicles whose image is missing or uses the plugin placeholder.
_LOCATION_DEFS = {
    "NJ12": {
        "source_location_id": "NJ12",
        "name":     "Lentini Auto Salvage — Ringoes, NJ",
        "address":  "130 US-202, Ringoes, NJ 08551",
        "city":     "Ringoes",
        "state":    "NJ",
        "zip_code": "08551",
        "phone":    "800-735-8464",
    },
    "NJ29": {
        "source_location_id": "NJ29",
        "name":     "Lentini Auto Salvage — Port Murray, NJ",
        "address":  "89 Brickyard Rd., Port Murray, NJ 07865",
        "city":     "Port Murray",
        "state":    "NJ",
        "zip_code": "07865",
        "phone":    "800-735-8464",
    },
    "II08": {
        "source_location_id": "II08",
        "name":     "Lentini Auto Salvage — II08 (address unknown)",
        "address":  None,
        "city":     None,
        "state":    None,
        "zip_code": None,
        "phone":    None,
    },
    "UNKNOWN": {
        "source_location_id": "UNKNOWN",
        "name":     "Lentini Auto Salvage — Location Unknown",
        "address":  None,
        "city":     None,
        "state":    None,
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


def _labeled_text(card_soup, label: str) -> str | None:
    """Return the text immediately after <b>label:</b> (handles optional space before colon)."""
    b = card_soup.find(
        "b",
        string=re.compile(rf"^\s*{re.escape(label)}\s*:?\s*$", re.IGNORECASE),
    )
    if not b:
        return None
    sibling = b.next_sibling
    if isinstance(sibling, NavigableString):
        val = str(sibling).strip().lstrip(":").strip()
        return val or None
    return None


def _parse_year(raw: str | None) -> int | None:
    if not raw:
        return None
    try:
        return int(raw.strip())
    except ValueError:
        return None


def _parse_mileage(raw: str | None) -> int | None:
    if not raw:
        return None
    try:
        return int(raw.strip().replace(",", ""))
    except ValueError:
        return None


def _parse_arrival_date(raw: str | None) -> datetime | None:
    if not raw:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(raw.strip(), fmt)
        except ValueError:
            continue
    return None


def _extract_yard_id(card_div) -> str:
    """Derive yard ID from the CDN image URL; falls back to 'UNKNOWN'."""
    img = card_div.find("img")
    if img:
        # Images are lazy-loaded: the real URL is in data-src, src is a placeholder.
        src = img.get("data-src") or img.get("src", "")
        m = _CDN_YARD_RE.search(src)
        if m:
            cdn_prefix = m.group(1).lower()
            yard_id = _CDN_TO_YARD.get(cdn_prefix)
            if yard_id:
                return yard_id
    return "UNKNOWN"


def _parse_card(card_div) -> dict | None:
    """Parse a single .card-price vehicle card. Returns None if VIN is missing or invalid."""
    stock = card_div.get("id", "").strip()
    if not stock:
        return None

    vin_raw = _labeled_text(card_div, "Vin")
    if not vin_raw or len(vin_raw) != 17:
        return None

    make_model_raw = _labeled_text(card_div, "Make/Model")
    make, model = None, None
    if make_model_raw:
        parts = make_model_raw.split(None, 1)
        make = parts[0] if parts else None
        model = parts[1] if len(parts) > 1 else None

    img = card_div.find("img")
    preview_image_url = None
    if img:
        src = img.get("data-src") or img.get("src", "")
        if "cloudfront" in src:
            preview_image_url = src

    return {
        "stock":             stock,
        "yard_id":           _extract_yard_id(card_div),
        "vin":               vin_raw,
        "year":              _parse_year(_labeled_text(card_div, "Year")),
        "make":              make,
        "model":             model,
        "mileage":           _parse_mileage(_labeled_text(card_div, "Miles")),
        "arrival_date":      _parse_arrival_date(_labeled_text(card_div, "Enter Date")),
        "preview_image_url": preview_image_url,
    }


def _parse_vehicle_cards(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    results, skipped = [], 0
    for card in soup.find_all("div", class_="card-price"):
        parsed = _parse_card(card)
        if parsed:
            results.append(parsed)
        else:
            skipped += 1
    if skipped:
        logger.debug("Skipped %d cards (no VIN)", skipped)
    return results


def _fetch_makes(
    http: requests.Session,
    web_cache: WebCacheClient,
    request_auth: RequestAuthClient,
) -> list[str]:
    html = _fetch(http, web_cache, request_auth, BASE_URL + "parts/makes/")
    soup = BeautifulSoup(html, "html.parser")
    makes, seen = [], set()
    for a in soup.find_all("a", href=True):
        # Make links dropped their trailing slash in 2026 (/parts/ACURA); model links still have one.
        m = re.search(r"/parts/([A-Z0-9_]+)/?$", a["href"])
        if m:
            make = m.group(1)
            if make not in seen:
                makes.append(make)
                seen.add(make)
    logger.info("Found %d makes", len(makes))
    return makes


def _fetch_models(
    http: requests.Session,
    web_cache: WebCacheClient,
    request_auth: RequestAuthClient,
    make: str,
) -> list[str]:
    html = _fetch(http, web_cache, request_auth, BASE_URL + f"parts/{make}/")
    soup = BeautifulSoup(html, "html.parser")
    models, seen = [], set()
    for a in soup.find_all("a", href=True):
        m = re.search(rf"/parts/{re.escape(make)}/([^/]+)/$", a["href"])
        if m:
            model = m.group(1)
            if model not in seen:
                models.append(model)
                seen.add(model)
    return models


def _full_crawl(
    http: requests.Session,
    web_cache: WebCacheClient,
    request_auth: RequestAuthClient,
) -> list[dict]:
    vehicles: dict[str, dict] = {}
    makes = _fetch_makes(http, web_cache, request_auth)
    for make in makes:
        models = _fetch_models(http, web_cache, request_auth, make)
        for model in models:
            url = BASE_URL + f"parts/{make}/{model}/"
            html = _fetch(http, web_cache, request_auth, url)
            for card in _parse_vehicle_cards(html):
                vehicles[card["vin"]] = card
        logger.info("  %s: %d unique vehicles so far", make, len(vehicles))
    logger.info("Full crawl complete: %d unique vehicles", len(vehicles))
    return list(vehicles.values())


# The latest-arrivals page lists the newest ~60 vehicles, newest first. An incremental run trusts it
# only when its oldest cards reach back into vehicles we already hold: then everything newer is on the
# page. Known vehicles are skipped rather than ending the scan, because the order is the yard's own
# date entry: a speedwayap.com card dated 2027-05-01 sat on top for five weeks (Nov-Dec 2026) and,
# being known, stopped every run before the real arrivals below it (0 new per run).
OVERLAP_CARDS = 10


def _latest_arrivals_crawl(
    http: requests.Session,
    web_cache: WebCacheClient,
    request_auth: RequestAuthClient,
    known_vins: set[str],
) -> tuple[list[dict], bool]:
    """
    Returns (new_vehicles, need_full_crawl).
    need_full_crawl=True when none of the OVERLAP_CARDS oldest cards is a known VIN: the page doesn't
    reach back to what we hold, so arrivals may have scrolled off it since the last run.
    """
    html = _fetch(http, web_cache, request_auth, BASE_URL + "latest-arrivals/")
    cards = _parse_vehicle_cards(html)
    logger.info("Latest arrivals: %d cards", len(cards))

    if not any(card["vin"] in known_vins for card in cards[-OVERLAP_CARDS:]):
        logger.info("Oldest %d latest-arrivals cards are all new — falling back to full crawl", OVERLAP_CARDS)
        return [], True

    new_vehicles = {card["vin"]: card for card in cards if card["vin"] not in known_vins}
    logger.info("Latest arrivals: %d known, %d new", len(cards) - len(new_vehicles), len(new_vehicles))
    return list(new_vehicles.values()), False

def _ensure_locations(db: Session, now: datetime) -> dict[str, int]:
    """Seed all location rows and return {yard_id: location_id}."""
    location_ids = {}
    for yard_id, defn in _LOCATION_DEFS.items():
        obj = db.query(Location).filter_by(source=SOURCE, source_location_id=yard_id).first()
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
        location_ids[yard_id] = obj.id
    return location_ids


def _get_known_vins(db: Session) -> set[str]:
    rows = (
        db.query(Vehicle.source_key)
        .filter(Vehicle.source == SOURCE, Vehicle.is_active.is_(True))
        .all()
    )
    return {r[0] for r in rows}


def _upsert_vehicles(
    db: Session,
    location_ids: dict[str, int],
    vehicles: list[dict],
    now: datetime,
    full_crawl_mode: bool,
) -> tuple[int, int, int]:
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
        location_id = location_ids[data["yard_id"]]
        stmt = (
            pg_insert(Vehicle)
            .values(
                location_id=location_id,
                source=SOURCE,
                source_key=vin,
                vin=vin,
                year=data.get("year"),
                make=data.get("make"),
                model=data.get("model"),
                mileage=data.get("mileage"),
                arrival_date=data.get("arrival_date"),
                preview_image_url=data.get("preview_image_url"),
                is_active=True,
                first_seen_at=now,
                last_seen_at=now,
            )
            .on_conflict_do_update(
                constraint="uq_vehicle_source",
                set_={
                    "location_id":       location_id,
                    "year":              data.get("year"),
                    "make":              data.get("make"),
                    "model":             data.get("model"),
                    "mileage":           data.get("mileage"),
                    "arrival_date":      data.get("arrival_date"),
                    "preview_image_url": data.get("preview_image_url"),
                    "last_seen_at":      now,
                    "is_active":         True,
                },
            )
        )
        db.execute(stmt)
        if vin in existing_vins:
            updated_count += 1
        else:
            new_count += 1

    removed_count = 0
    if full_crawl_mode:
        removed_count = (
            db.query(Vehicle)
            .filter(
                Vehicle.source == SOURCE,
                Vehicle.is_active.is_(True),
                ~Vehicle.source_key.in_(current_vins),
            )
            .update({"is_active": False}, synchronize_session="fetch")
        )

    db.commit()
    return new_count, updated_count, removed_count


def main() -> dict:
    request_auth = RequestAuthClient(REQUEST_AUTH_SERVER_URL)
    engine = get_engine()
    now = _utcnow()

    with Session(engine) as db:
        location_ids = _ensure_locations(db, now)
        known_vins = _get_known_vins(db)
        run = ScrapeRun(source=SOURCE, location_id=None, started_at=now)
        db.add(run)
        db.commit()
        db.refresh(run)
        run_id = run.id

    full_crawl_mode = True
    try:
        with WebCacheClient(WEBCACHE_URL, timeout=WEBCACHE_TIMEOUT) as web_cache:
            http = requests.Session()

            if not known_vins:
                logger.info("First run — doing full crawl")
                vehicles = _full_crawl(http, web_cache, request_auth)
            else:
                new_vehicles, need_full = _latest_arrivals_crawl(
                    http, web_cache, request_auth, known_vins
                )
                if need_full:
                    vehicles = _full_crawl(http, web_cache, request_auth)
                else:
                    vehicles = new_vehicles
                    full_crawl_mode = False
                    logger.info("Incremental mode: %d new vehicles", len(vehicles))

        if full_crawl_mode and not vehicles:
            raise Broken("0 vehicles parsed — possible layout change")

        with Session(engine) as db:
            new_c, updated_c, removed_c = _upsert_vehicles(
                db, location_ids, vehicles, now, full_crawl_mode
            )

        logger.info(
            "Run complete — new=%d  updated=%d  removed=%d  total=%d  mode=%s",
            new_c, updated_c, removed_c, len(vehicles),
            "full_crawl" if full_crawl_mode else "incremental",
        )

        with Session(engine) as db:
            run = db.get(ScrapeRun, run_id)
            run.completed_at = _utcnow()
            run.total_in_feed = len(vehicles)
            run.new_vehicles = new_c
            run.updated_vehicles = updated_c
            run.removed_vehicles = removed_c
            run.success = True
            db.commit()

        return {"items": len(vehicles), "new": new_c, "updated": updated_c, "removed": removed_c}

    except Broken as exc:
        with Session(engine) as db:
            run = db.get(ScrapeRun, run_id)
            run.completed_at = _utcnow()
            run.error_message = str(exc)[:1000]
            run.success = False
            db.commit()
        raise

    except Exception as exc:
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
