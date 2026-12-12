# parts-direct re-read part pages it already had: known parts were matched by URL

**Date:** 2026-12-10 · **Status:** fixed in gyopart `596a002` (image `92614e66beb4`); proven in dev;
in prod since main `16715a7` (2026-12-10), first prod run on it pending

## Symptom

Two months into the v2 update scraper, the catalogue fill was crawling: ~8,500 vehicles still pending
across 18 manufacturers, ~1.5 vehicles per run-hour, Audi at 0.24. Over 2026-11-10 → 2026-12-10 the
prod runs queued **260,725 part pages and created 76,750 parts**. The design says a part shared across a
manufacturer's cars is read once; it wasn't.

| Manufacturer | Part pages queued | New parts |
|---|---|---|
| porsche | 49,587 | 4,132 |
| nissan | 16,834 | 1,364 |
| honda | 14,984 | 1,677 |
| audi | 13,579 | 2,287 |

A 2025 Mazda CX-30 in dev listed 2,170 parts, of which 72 counted as stored and 2,098 were queued.

## Root cause

`UpdaterV2.crawl` skipped a part only when its stored URL equalled the URL on the diagram page
(`known.get(pn) != url`). The part table is keyed on (manufacturer, part number), but the skip compared
URLs, and URLs change:

- **Sites rename parts.** The page slug carries the name: Nissan `27510-1PA0B` is stored as
  `…/oem-parts/nissan-dash-control-unit-275101pa0b`, and the site now links
  `…/oem-parts/nissan-hvac-temperature-control-panel-275101pa0b`. Of 5 Nissan parts prod queued for reading (from its
  log), 4 were already stored with a title in the dev database, which holds the same 2024 data.
- **Stores move domain.** Audi, Porsche and Acura moved to `*.oempartsonline.com` and Mazda to
  `www.mazdapartdirect.com` (with `/parts/` instead of `/oem-parts/`) on 2026-10-16. Every part stored
  from the 2024 scrape carries the old host, so none counted as known.

Second, webcache was read with a 30-day max age, so a page older than that was fetched live again.
Renamed parts never hit the cache either way (their new URL was never cached). The limit would cost
re-fetches for a vehicle cut off at the deadline whose job then stayed down past 30 days (⚠ unverified:
not measured in any run).

## Fix

`parts-interchange/parts-direct/update-scraper/scraper_v2.py`:

- `_known_parts` returns the part numbers the manufacturer already has with a title, and `crawl` reads
  only the pages of the others. Known parts are still linked to the car; their rows are left as they are.
- `max_cache_age_days` defaults to no limit. Discovery reads the site directly, not through the cache,
  so new vehicles are still found.

Tests: `update-scraper/tests/test_part_matching.py`. Design: `update-scraper/docs/design-v2.md` §3.3,
§4.

## Verification

- Dev, the same CX-30 (2025 CX-30 2.5 Carbon Turbo, run `20261210040008`): 2,170 parts, 1,718 already
  stored, 452 page reads, 451 new parts (before the fix: 72 stored, 2,098 page reads). The next two
  CX-30 trims: 2,180 parts with 42 reads and 42 new; 2,174 parts with 3 reads and 3 new. Page reads now
  match new parts.
- Prod on the old image, same day, for comparison: the volvo retest's 2023 C40 Recharge had 1,122 parts,
  310 stored, 812 page reads and 43 new parts.
- Prod on the new image: ⚠ pending (promoted at main `16715a7`; runs then in progress kept the old image).

## Lessons

- Match on the key the data is stored under. A URL is where a thing was found, not what it is.
- The run log showed this from the first week ("pages to fetch" per vehicle against "parts_new" per
  run), but nothing compared the two. A fill report per manufacturer would have.
