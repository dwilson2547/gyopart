# Update scraper v2 — design

Status (2026-10-11): **built and live in prod** for 16 manufacturer sites under scrape-job-manager
(§0). Design items still ⬜ are noted where they remain; facts are ✅ with where they were observed.

**2026-12-28:** the storefront took a vehicle's trim and engine out of its URL and into the session, which
stopped every site (issue `docs/issues/2026_12_28_parts_direct_vehicle_moved_into_session.md` at the gyopart
root). §3.3, §3.4 and §3.6 describe the crawl as rebuilt for that. ✅ In prod since 2026-12-29 (image
`aad84c1a…`): prod reads the new storefront and has written vehicles. ⚠ Most prod runs are stopped by
Cloudflare's "Verify you are human" challenge on the VPN exits, and ten of the thirteen jobs the storefront
change had stopped were Suspended again the same day when their probe runs failed on it; that is open (the
issue's *Prod, 2026-12-29*).
Page text is read without what a site's ad script adds to the rendered page (`without_ad_annotations` in
`utils/CachedParser.py`; Ford's store runs one, and it put its own text inside the tile).

**Goal (user, 2026-10-11):** stop maintaining `parts_interchange` through static datasets and bulk
loads. The update scraper creates and updates database rows as it scrapes, keeps every manufacturer
current, and fills the gaps the 2024 scrape left (first: 3,492 Mopar vehicles, see
`docs/issues/2026_10_11_mopar_scrape_cached_503_maintenance_pages.md` in the gyopart root).

**Approach:** evolve `update-scraper/`, not a rewrite. Keep the browser/stealth setup, the
vehicle-picker tree builder, `CachedParser`, and the webcache / imgcache / request-auth clients.
Replace the JSON state files with database writes and a work queue; add outage handling.

## 0. Rollout state (2026-10-11)

✅ Live in **gyopart prod** (Argo app `gyopart`, `main`, `values.yaml` + `values-prod.yaml`) from
2026-10-11 23:46Z; first run (Mitsubishi) started discovery as designed.

- Prod `parts_interchange` migrated to `0002_scrape_keys` and its queue seeded (43,778 cars as `done`;
  Mopar 3,493 `pending`, 2,296 `no_catalog`). Image CDN pools registered in prod request-auth (§3.8b).
- Pool `parts-direct`: daily, 06:00–23:00 America/New_York. Scraper `parts-direct`: timeout 3h
  (SCRAPE_DEADLINE ≈ 2h50m in), concurrency 4; operator `maxConcurrentRuns` 6 (prod).
  ✅ 2026-12-10 (user): round the clock, timeout 8h, concurrency still 4 — the traffic is proxied, and
  office hours come back only if blocks show up. The night window also kept runs out of the sites'
  maintenance (2024: Mopar 00:12–04:53 local); v2 stops on a maintenance page without caching it and the
  operator retries (exit 75), so the cost is night-time TempFail runs, never bad data. Watch for those.
  ✅ 2026-12-10 (user): concurrency 5, each run on its own VPN exit from scrape-job-manager's ProxyPool
  `vpn` (§3.8); operator `maxConcurrentRuns` 10.
  8h × ~18 sites with a backlog exceeds 4 × 24h, so the pool runs OverCommitted (~12 sites a day, the rest
  first the next day) until 12 or fewer sites have work.
- Jobs (smoke-tested 2026-10-11: homepage through Cloudflare, a vehicle's categories, a category's parts):

| Site config | Job params | Notes |
|---|---|---|
| bmw, ford, gm, honda, hyundai, infiniti, jaguar, kia, mercedes, mini, mitsubishi, nissan, subaru, toyota, volvo | `refresh: false`, `discovery_interval_days: 30` | new vehicles only (§3.8d); mini also checked with a full discovery + 2026 cars written |
| fiat (Mopar's full catalogue) | `discovery_interval_days: 30`, refresh on | 3,493-vehicle backlog; dev pilot ran here first |

- **New domains, prod jobs 2026-10-16** (`refresh: false`, `discovery_interval_days: 30`; image built from main
  `fda4744`). Each first ran in dev (one manual run, capped at 2 h) through the VPN:

| Site config | Domain (was) | Dev run 2026-10-16 |
|---|---|---|
| vw | `www.vwdirectparts.com` (volkswagenpartsdirect.com, now a dealer redirect) | 275 listed, 123 new; 16 cars written |
| mazda | `www.mazdapartdirect.com` (mazdapartsdirect.com: Cloudflare never cleared from the VPN) | 200 listed, 74 new; 7 cars incl. two full Mazda 3s (~2,500 parts, ~320 diagrams each) |
| audi | `audi.oempartsonline.com` (flowaudipartsdirect.com) | 676 listed, 350 new; first car (2026 A3, 1,498 part pages) cut off by the 2 h dev cap |
| acura | `acura.oempartsonline.com` (acuraoempartsdirect.com) | 79 listed, 32 new; cars written |
| porsche | `porsche.oempartsonline.com` (porscheoemwarehouse.com) | 513 listed, 248 new; 11 cars written (one transient challenge page mid-run) |

  oempartsonline is the same RevolutionParts webstore as the other sites (the 2026-10-11 note that it was a
  different platform was wrong; the redirects and picker 403 seen then no longer happen). Brand-new models
  (2026/2027) list accessories only or no catalogue, as on the other sites.
- **suzuki**: `www.suzukiautomotiveparts.com` works (dev run: 27 listed, 0 new) but has **no prod job**: the
  catalogue is complete (Suzuki left the US car market after 2013).

- The dev pilot job (`gyopart-dev/parts-direct-mopar`) is suspended so the site isn't scraped twice.

---

## 1. What exists

✅ read from the repo, 2026-10-11:

- `updater.py` — `RecentPartsDirectUpdater`. Playwright Chromium (local or browserless via CDP) with
  `playwright_stealth` and a pinned Chrome UA / `sec-ch-ua` to pass Cloudflare. Pages go through
  `WebCacheClient` (`max_cache_age_days`, default 30), images through `ImgCacheClient`, navigation
  permits through `RequestAuthClient`.
- State is three JSON files (`tree.json`, `parts.json`, `imgs.json`) loaded at start and re-saved
  during the run. **No database writes.**
- Coverage is `years_to_refresh` recent model years (default 7) from `recent_tree_builder.py`, merged
  into the existing tree by `tree_merge.py`. Older gaps (Mopar 2007, 2010–2019) are never revisited.
- `process_car_data()` opens **a new browser context per car** ("cookies isolated per car"), so every
  vehicle starts a fresh session and re-passes the Cloudflare check.
- Per car it fetches the categories page → each category's diagram page → each part page (skipped
  when `_should_refresh_part` says the part is fresh), saving diagram and part images on the way.
- `CachedParser.check_page()` rejects 403 / 429 / "No Internet" / "Page Not Found" — **not** the
  site's "503 Service Under Maintenance" page, the failure that emptied 3,492 Mopar vehicles. Its
  `search_text` line also has a precedence bug: when a `<title>` exists, the `<h1>` is never checked.
- `singlethreaded-scraper/src/utils/pg_writer.py` (May 2026 phase-2 plan) already has get-or-create
  and link helpers for every table plus `write_car_data()`. Only the old single-threaded `scraper.py`
  calls it. Its lookups are select-then-insert, cars are matched by `base_url`, parts by
  `part_number` alone.

✅ schema (`parts_interchange_common` 0.2.0 on PyPI, read 2026-10-11): unique constraints exist only
on lookup names (manufacturer, year, make, trim, engine, category). `image` has `imgcache_hash` /
`imgcache_bucket`. `scrape_run` exists. The schema is created with `create_all()`; there is no
Alembic setup for `parts_interchange`.

✅ prod data, checked 2026-10-11: no duplicates for any key proposed in §3.1. `car.car_id` (the site's
own id) has 8 duplicate groups within a manufacturer, so it is not usable as a key. One `part` row has
a NULL `part_number`.

---

## 2. Decisions

| Decision | Status |
|---|---|
| Evolve the existing updater; keep its scraping machinery | ✅ user agreed, 2026-10-11 |
| DB is the state; no JSON files, no bulk loads going forward | ✅ user, 2026-10-11 |
| One browser session per run, not per vehicle | ✅ user asked, 2026-10-11 |
| Keys are vehicle- and part-based, never site URLs/ids, so a manufacturer can move to a new site without duplicating rows | ⬜ proposed (user deferred to judgment) |
| A maintenance/5xx page stops the run as transient | ⬜ proposed (from the Mopar incident) |
| Runs scheduled by scrape-job-manager | ⬜ proposed |

---

## 3. Design

### 3.1 Keys and schema changes

Upserts need real unique keys. Added to `parts_interchange_common` (new version) and applied to prod
by migration (§3.9):

| Table | Unique key | Notes |
|---|---|---|
| `part` | `(manufacturer_id, part_number)` | OEM part numbers are site-independent. The NULL row is allowed by Postgres semantics. |
| `image` | `(manufacturer_id, name)` | |
| `car` | `(manufacturer_id, year_id, make_id, model_id, trim_id, engine_id)` | Replaces `pg_writer`'s `base_url` match. `base_url`, `car_id`, `vehicle_id` become updatable attributes. |
| `model` | `(make_id, select_value)` | Today guarded only in code. |
| `subcategory` | `(category_id, name)` | Today guarded only in code. |

New table **`scrape_target`** — the work queue and per-vehicle state, independent of `car` so a
vehicle can be known before it has data:

| Column | Purpose |
|---|---|
| `id`, `manufacturer_id` | |
| `year`, `make`, `model`, `trim`, `engine` | the site's select values (what the picker returned) |
| `page_url` | the model year's page on the current site, kept for the car row. Until 2026-12-28 the vehicle's own URL; the vehicle is now addressed by the five values above (§3.6) |
| `status` | `pending` · `done` · `no_catalog` · `failed` · `gone` (since 2026-12-10, §3.6) |
| `car_id` → `car.id` | set once a car row exists |
| `last_scraped_at`, `attempts`, `last_error` | |
| unique `(manufacturer_id, year, make, model, trim, engine)` | |

**A `car` row is only created when a scrape finds a catalogue.** The picker builds its lists from
`car` (✅ `gyopart-api/src/routers/vehicles.py`), so this keeps the rule established in the Mopar load:
no empty vehicles in the picker. A real page with no categories → `no_catalog`, no car row.

### 3.2 Seeding the queue

- **Mopar (`fiat`)** from `parts-direct-data/fiat/tree.json`: 739 vehicles → `done` and linked to their
  cars; 2,296 whose cached page is the real catalogue page with no categories → `no_catalog`; 3,492
  whose cached page is the maintenance page → `pending`.
- **Every other manufacturer:** one `done` row per existing `car`, `last_scraped_at` NULL (unknown,
  so they sort as most stale).
- **Discovery** (§3.3) adds new vehicles as `pending`.

### 3.3 The run

One run = one browser session working the queue until a time budget is spent:

0. **Check the VPN** (§3.8) — refuse to start if traffic would leave on the home IP.
1. Launch the browser and open **one** stealth context; load the homepage (passes Cloudflare). Recreate
   the context only on a challenge page, a 403, or a browser crash.
2. **Discovery**, at most once per `discovery_interval` (✅ 90 days per manufacturer, user 2026-10-11 —
   the vehicle list rarely changes): run the
   tree builder for `years_to_refresh` recent years and insert unknown vehicles as `pending`.
3. **Claim targets** in order: `pending`, then `failed` with backoff, then **recheck**, then `done` older
   than `refresh_after` (180 days) when refresh is on. A row without a trim or engine can't be selected
   on the site and is never claimed (✅ none in prod's 55,717 rows or dev's 50,523, 2026-12-29). ✅ Refresh is off for every site since 2026-12-10
   (user: fill the dataset, don't re-scrape what's stored); Mopar was the last with it on. Recheck runs
   with refresh off too: the site's newest two model years fill in over months (user, 2026-12-10), so
   their empty vehicles (`no_catalog`, or `done` with no parts) are claimed again once their last scrape
   is older than `recheck_days` (30, chosen when built; ScrapeJob params `recheck_days`, `recheck_years`),
   and their vehicle and category pages are read again from the site rather than from webcache once
   older than that. `gone` rows are never claimed.
4. **Scrape one vehicle**: select it in the session (§3.6), then the per-car crawl (categories → diagrams
   → parts, through webcache/imgcache), collecting everything in memory. Every category page must name
   the selected vehicle before it is parsed or cached. **A part's page is read at most once:** part
   numbers this manufacturer already has with a title are linked without reading their page, matched on
   (manufacturer, part number) — never on the URL, which changes when a site renames a part or moves
   domain (2026-12-10, issue `docs/issues/2026_12_10_parts_direct_part_pages_reread_url_matching.md`).
   webcache is read with no age limit, so a page read once is never fetched live again while webcache
   holds it; discovery doesn't read through the cache.
5. **Write it in one transaction** (§3.5), then mark the target. Wait `spacing + jitter` (⬜ 20–60 s)
   before the next vehicle.
6. Stop when `SCRAPE_DEADLINE` is near, the queue is empty, or a stop condition fires (§3.4). Write a
   `scrape_run` row and the scrape-job-manager result payload.

**Stopping on time.** The operator only gates when runs *start*; a running pod is killed only at the
Scraper's `timeout` (the Job's `activeDeadlineSeconds`), and a kill counts as a failed run (Timeout →
one retry → toward suspension). So the updater stops itself: before claiming each vehicle it checks
`SCRAPE_DEADLINE` (⬜ injected by scrape-job-manager — the earlier of start + timeout − margin and the end
of the pool's current active-hours window) against a running estimate of time per vehicle, and if the
next vehicle wouldn't fit it commits, writes its result and exits 0. The estimate can't see one huge
vehicle coming (BMW: ~1,000 part pages at ~4.5 s), and a BMW run overran into the kill on 2026-10-13, so
the crawl also checks `SCRAPE_DEADLINE` before every category and part page: past it, the vehicle is
released (not failed) and the run exits 0 as `deadline`; its pages are in webcache, so the next run
re-reads them quickly. The `timeout` is then only a backstop for a hung browser. A kill mid-vehicle loses that vehicle's work but nothing else (its
transaction rolls back).

### 3.4 Page validation and failure classes

`CachedParser.check_page()` / `check_cached_page()` learn the maintenance page (title "Service Under
Maintenance") and treat any 5xx response as failed; the precedence bug is fixed. A failed page is never
written to webcache, and a webcache hit that fails validation is deleted (already done today).

| Condition | Action | Exit |
|---|---|---|
| maintenance page or a Cloudflare challenge that doesn't clear, a 403, or a redirect to another domain, on one vehicle's pages | **site check** (below): the site reads normally → that vehicle `failed`, continue; it doesn't → stop, the vehicle stays `pending` | 75 unavailable, 65 blocked / moved / changed |
| 429 | stop the run at once (it is about the run's request rate, never one vehicle) | 65 |
| the same at session start, or the VPN down | stop the run | 75 (65 blocked / moved) |
| one page times out, answers 5xx or a `net::ERR_*` (since 2026-12-10) | retry after 30 s and 2 min, then skip it: a part is recorded `skipped`, a category/vehicle page fails that vehicle; continue | — |
| 5 pages in a row still failing that way | as a challenge on one vehicle: site check | 75 |
| a category page answers 404 / "Page Not Found", or leads to another page with the vehicle selected (a dead link the site lists) | skip that category; more than 10% of a vehicle's categories dead fails the vehicle (2026-12-10) | — |
| one vehicle's page fails to parse; a parts page with neither categories nor the category sidebar; every category page of a vehicle unreadable (no category name) | target `failed` + `last_error`; continue | — |
| the site's picker no longer lists the vehicle's trim and engine (§3.6) | target `gone`; continue | — |
| the picker lists the vehicle but the site won't select it; its parts page leads elsewhere; a page still names another vehicle, or none, after selecting it again (§3.6) | target `failed` (retried with backoff: a hiccup, not a dropped vehicle) | — |
| the selection request answers a challenge page, a server error or nothing at all, and again 30 s and 2 min later (since 2026-12-29) | the site's trouble, as on one vehicle's pages: site check | 75 |
| the parts page has the category sidebar but no part categories, or leads to the model's aftermarket categories (`?brandType=aftermarket`) | target `no_catalog`; continue | — |
| streaks since the last vehicle written with parts: 5 failed, 25 gone, 10 empty (`no_catalog` or written without parts) | site check: reads normally → continue, that streak's limit doubles; it doesn't → stop | 65 (75 if the site is unavailable) |
| the run ends (queue empty or vehicle limit) with such a streak still open, however short (since 2026-12-28). Not at the deadline: no time is left for requests, and the Job is killed soon after | site check: reads normally → exit 0; it doesn't → stop | 65 (75 if the site is unavailable) |
| the run ends, however it ends, with 3 or more vehicles failed for the first time and none written with parts (since 2026-12-29). A `failed` row failing again doesn't count | stop; the rows stay `failed` (first backoff 6 h) | 65 |
| the deadline is reached during a site check (since 2026-12-29) | nothing was learned: the vehicle that caused the check is handed back, the gone and empty rows it was checking go back to `pending` (failed rows keep their backoff), and the run ends on its deadline | 0 |
| a selection the site refuses (401, 403, 419) twice, and again in a new session (since 2026-12-29) | target `failed` (the picker is not asked: a refusal says nothing about the vehicle) | — |
| `SCRAPE_DEADLINE` reached / queue empty | normal stop | 0 |

This is the rule the 2024 scrape lacked: an outage page cost seconds and a real vehicle hours, so the
scraper "finished" 3,277 vehicles in under five hours during one maintenance window.

**Site check (2026-12-10).** Is it the site, or the rows? Before a stop caused by one vehicle or a streak,
the run reads the homepage and up to three recently scraped vehicles with parts (latest per model), live
(never from webcache): each is selected in the session, its parts page must name it and list categories,
and one of its first three category pages must list parts. The homepage and any one of those vehicles fine:
the trouble is in the rows (one renamed reference vehicle must not read as a changed site). Otherwise the
run stops, as it always did, and every row recorded `failed`, `gone` or empty since the last vehicle with
parts goes back to `pending`, claimable at once (a changed site can read as a mix of empty, gone and failed
vehicles). At most 10 checks a run (then it stops as 75). With no vehicle that has parts yet (a new site), a challenge or block stops as it used to (75 / 65),
and so do failed and gone streaks (65); an empty streak carries on, since a new site's newest years,
scraped first, can all be empty. The check at the end of a run carries on there whatever the streak, or one
stale row on a new site would stop every run; the rule for a run that read nothing covers it. A reference
vehicle none of whose first pages could be read is reported as unreadable with the reason, not as showing
no parts, and a selection request that is down stops the check as unavailable (75). Until then a vehicle handed back by a stop was claimed first by the next run and stopped it again
(Mazda's old-domain row: 9 runs in the 30 days to 2026-12-10), and five stale rows in a row ended 12 runs in 30 days.
The empty streak is the guard for a markup change, which would otherwise read every vehicle as having
nothing to sell, and with refresh off no `no_catalog` or `done` row is looked at again.

**Three ways a broken run read as a healthy job (closed 2026-12-28/29).** The first two were seen in prod
after the storefront change, the third in the first dev run of the fix (issue
`docs/issues/2026_12_28_parts_direct_vehicle_moved_into_session.md`):
- A queue shorter than the failed-streak limit never reached a site check, so the run ended "queue empty",
  exit 0, with every vehicle failed (Volvo: 2 vehicles, both `UnrecognisedPage`, recorded Succeeded with 0
  items). A run that ends normally with a streak open now runs the site check before it reports.
- A stop left the failed rows in their 7-day backoff, so the next run found "nothing due", exited 0 before
  opening a browser, and the operator mailed that the job had recovered (Mercedes: DataError on 12-27,
  "nothing due" on 12-28 with its 6 failed rows waiting). A stop after a failed site check now puts the
  failed rows back to `pending` too, so the next run meets the site again.
- The site check reads a reference vehicle's first three category pages, so it passes when the fault is
  further in: every Mazda CX-5 failed on one stale category page of ~340 (§3.6), the streak's check
  passed, and the run would have ended at its deadline with exit 0 and 0 items. A run in which 3 or more
  vehicles failed for the first time and none was written with parts now stops as broken. Three, not the
  streak's five, because a fault at the end of a vehicle's pages takes a vehicle's time to show (prod read
  one in 11 to 30 minutes, 2026-12-18/19) and a two-hour run meets few. The rows stay `failed`: nothing
  shows the fault isn't theirs, and put back to `pending` they would stop the next run the same way for as
  long as they were unreadable. A `failed` row that fails again is not counted, or a caught-up site would
  stop like this every time its few unreadable vehicles came due. What is left open: a false alarm, once,
  when three new rows really cannot be read and nothing else is due; and a site with fewer than three new
  vehicles, which can fail them all and still report success.

### 3.5 Writing a vehicle

One transaction per vehicle, using `pg_writer`'s helpers rewritten as `INSERT … ON CONFLICT` on the
§3.1 keys:

1. Upsert year / make / model / trim / engine, then the `car` (update `base_url`, `car_id`,
   `vehicle_id`).
2. Upsert every `part` seen (title, description, msrp, etc. updated in place). Parts are shared across
   a manufacturer's cars and are never deleted.
3. Upsert `image` rows (with `imgcache_hash` / `imgcache_bucket` from imgcache) and `part_images`.
4. **Replace the car's link sets:** `car_parts` becomes exactly the parts on this scrape. Diagrams
   belong to one car (✅ the loader assigns diagram ids per car), so delete the car's diagrams and their
   `diagram_parts`, and insert the new ones.
5. Mark the `scrape_target` `done`, set `car_id` and `last_scraped_at`.

A crash mid-vehicle rolls back to the previous state of that car; re-running a vehicle is harmless.

### 3.6 Changing a manufacturer's site

Site-specific code is the tree builder (`recent_tree_builder.py`), the page parser (`CachedParser`) and
the config (base URL). Moving a manufacturer to a new site means a parser for the new site and new
`page_url`s in `scrape_target`. Because keys are vehicle- and part-based (✅ user: the parts DB is tied
only to part number and year/make/model/trim/engine — Mopar and Volvo were scraped from more than one
site before), the new site's scrapes update the existing cars and parts in place. Select values
differing between sites (e.g. trim spelled differently) would create new lookup rows; that mapping is
the cost of a site move, handled when it happens.

Guard (built 2026-10-11, after Audi's redirect was misread as "no catalogue"): a navigation that lands
on another domain stops the run as broken (exit 65, "site moved"; since 2026-12-10 after a site check, so
one vehicle's off-site redirect fails only that vehicle), so the job degrades and emails.
Sites seen moved so far: §0.

**How a vehicle is addressed (since 2026-12-28; `storefront.py`).** Until storefront release
`v0.466.2-rc.2026-12-17` every vehicle had its own URL (`/v-{year}-{make}-{model}--{trim}--{engine}`), stored
in `page_url`. Since then a model year has one set of pages (`/v/{year}/{make}/{model}`, its parts page at
`…/auto-parts`, a category at `…/{category}`), and they list the parts of whichever vehicle the **session**
has selected, or of every trim and engine of the model when it has selected none. So:
- **Select.** The crawl posts the row's year, make, model, trim and engine to `/ajax/vehicle-picker/select`
  from inside the page, as the site's own picker does. Only a JSON answer that names that same vehicle
  counts as a selection; a trim the site doesn't have answers HTTP 200 with an HTML page.
- **Token.** The select needs a CSRF token, and a token is good only with the session cookie it was issued
  under. It is fetched for each selection from `/ajax/csrf/token`, where the site's own script gets its
  token (`lib/csrf/token-fetcher.js`). Not read from the page: pages come from the edge cache with an
  empty `<meta name="csrf-token">` that the page's script fills in, and in a new session that script's
  request is one of several made at once, none with a session cookie yet. The site answers each with a
  different cookie and the browser keeps the last (✅ 2026-12-29: 2 or 3 cookies in each of 8 fresh Volvo
  sessions; GM, BMW and Ford the same, Acura and Audi set one). The page's token was refused (HTTP 403,
  empty body) in exactly the 2 of those 8 sessions where the token answer's cookie was not the one kept,
  for as long as the page held it; over four sites it was refused in 10 of 40 fresh sessions. A made-up
  token gets the same 403 (✅ GM).
- **A session is used only once its first page has been answered.** `_open_session` waits until none of
  the first page's requests to the site is unanswered and none was asked or answered for
  `SESSION_SETTLE_QUIET_S` (requests of a tab replaced after a crash don't count), so the cookie is the
  one the session keeps before a token is asked for (✅ 2026-12-29, 35 fresh sessions over all 23 sites:
  29 were set two or three session cookies during the first page, none changed after the wait, and every
  selection went through at the first try; the first page was already answered in 34, and took 3 s more
  once, on Mercedes).
- **A refusal** (401, 403 or 419 from the token or the select request) gets a new token after
  `REFUSED_WAIT_S`, then a new session, then fails the vehicle. A new session that cures the refusal is
  not counted; after `MAX_UNCURED_SESSIONS` that did not, the run opens no more for this (✅ the path run
  live on GM with two made-up tokens: 403, 403, new session, selected). ⚠ Of 65 fresh sessions selecting with a fetched token, before
  the wait above existed, one (Volvo) refused two in a row. Not explained: the same cause in a slow
  session is a hypothesis, and that session was not recorded with its cookies.
- ❌ Wrong until 2026-12-29: "Volvo, BMW, Mercedes and Subaru refuse the selection until the session has
  navigated to the makes endpoint". That was one pass without the navigation and one with; the refusals
  were the page's token, and Volvo accepted 3 of 5 sessions without the navigation and stayed refused
  after it in the other 2. The crawl no longer makes it. The picker's lists
  (`/ajax/vehicle-picker/next`) take no token (✅ Volvo: the same answer with none and with a bogus one).
- **Check every page.** A vehicle's pages carry a tile naming the selected vehicle
  (`p.selected-vehicle-name` + `p.selected-vehicle-detail`), the same names the select answer gives. A page
  whose tile names another vehicle, or none, is never parsed or cached: the vehicle is selected again and
  the page read once more, live; still wrong fails the vehicle. Where a page led is believed only then: a
  category link that leads elsewhere with the vehicle selected is a dead link, whatever the page it leads
  to names (that page is the edge's copy, below).
- **Cache per vehicle.** The webcache key is the URL plus `#{trim}--{engine}`, since the URL alone is the
  model's.
- **Past the edge cache.** Every vehicle page is fetched with a throwaway query (`?_=<ms>`). Cloudflare
  caches these pages by URL for a day (`s-maxage=86400`) and serves the copy to every session: the parts
  page always (✅ GM: an unselected render came back to a selected session as a HIT, 2026-12-28), a
  category page whenever a session with **no** vehicle selected has loaded it; for a session with one it is
  `no-store` (✅ Mazda 2025 CX-5 `body--interior-trim-roof`, 2026-12-29: HIT, 73,972 s old, empty tile;
  with the query BYPASS and the right trim). The first dev run read only the parts page this way, and
  every CX-5 failed on that one category page of ~340. The tile check is what kept the stale page out.
- **Unanswered.** Cloudflare challenges the selection request now and then ("Just a moment...", HTTP 403:
  dev Mazda run, 2026-12-29, the next vehicle's selection went through). That, a server error or no answer
  is retried after 30 s and 2 min and then counts as the site's trouble, not the vehicle's (§3.4). A plain
  refusal that survives reopening the picker fails the vehicle.
- **Gone.** When the site won't select a vehicle, the picker's engine list for that trim decides: not
  listed → **`gone`** (never claimed again, and back to `pending` if discovery lists that same vehicle
  again), listed → `failed`. This replaces reading a vehicle URL's redirect (its model page, another
  vehicle, "Page Not Found", the trims picker), which is how renamed slugs showed until 2026-12-28.
- **Nothing to sell.** The parts page leads to the model's aftermarket categories
  (`…/categories?brandType=aftermarket`): `no_catalog` (✅ GM 2027 Sierra 1500 AT4 diesel, whose picker
  entry says `has_parts: "0"`, 2026-12-28; Mopar 2023 Fiat 500X and Durango Pursuit, Mazda 2026 Mazda 3,
  2026-12-29). GM's aftermarket page names the vehicle. One that names none is believed only after the
  vehicle has been selected again, in case the session had lost its selection (⚠ unverified: where a
  session with no selection is sent), and one that names another vehicle fails this one. So is a parts
  page that stays put with the category sidebar and no part categories (✅ Toyota 2023 bZ4X XLE,
  2026-12-29).
- `page_url`, and `car.url` after it, now hold the model year's page. Rows not scraped since the change
  keep the old address, which nothing reads: in all 55,717 prod rows it was exactly the five fields joined
  (✅ 2026-12-28), so nothing is lost by addressing vehicles from the fields.

Discovery lists only what the site lists now, so a slug rename leaves queue rows behind (2026-12-10, issue
`docs/issues/2026_12_10_parts_direct_gm_volvo_mazda_stale_queue_rows.md` at the gyopart root); those rows
are the ones the picker no longer lists, and end `gone` as above.

### 3.7 Running under scrape-job-manager

- One shared manufacturer image (✅ user: one image for all manufacturer sites), built with the repo's
  docker compose (✅ `scraper-parts-direct`), pinned by digest in `values-dev.yaml` / `values-prod.yaml`
  (never `values.yaml`: Helm merges it into every environment, which once created the prod jobs in dev).
- Params reach the container as `--<key>=<value>` args (snake_case keys, `true`/`false` booleans) and as
  `SCRAPE_PARAMS`; `run_v2.normalise_args` maps them onto the CLI (`--refresh=false` → `--no-refresh`).
  The image uses `ENTRYPOINT`, since args replace a `CMD`.
- One `ScrapeJob` per **manufacturer** (~22), never per vehicle: vehicles live in `scrape_target`, and a
  run works through as many as fit before its deadline; the next run resumes from the queue. A
  caught-up manufacturer finds nothing older than 180 days and exits in seconds with zero items.
  `params: {config: <name>}`; `SCRAPE_*` env per the operator's
  contract; result payload `{"items": vehicles_scraped, "new": …, "updated": …}`.
- **Several manufacturers at once** (✅ user ran 3–5 parts-direct scrapers concurrently in the past,
  each slow): every manufacturer is its own site, so the parts-direct `Scraper` gets
  `policy.concurrency: 5` (✅ prod since 2026-12-10; 4 before) — up to five manufacturer jobs in
  parallel, one session per site, each through its own VPN exit (§3.8). Per-site pacing stays with
  request-auth's per-domain permits. The operator's global `maxConcurrentRuns` is 10 in prod (✅,
  shared with the junkyard scrapers). Runs are capped at 8h, round the clock (§0).
- `health.minItems: 0` — a run that only refreshed nothing because the site was down exits 75 instead,
  so zero items on exit 0 means "queue empty", which is fine. A run that scraped nothing because every
  vehicle failed is not that: it checks the site before it reports (§3.4, since 2026-12-28).
- Browser (⬜ planned, branch `browserless-sidecar`; deploy 2026-10-13 off-hours): a browserless 2.57
  **sidecar per run** (`scraping.browserSidecar` in the chart, operator `Scraper.sidecars`) on
  `ws://localhost:3000/chromium`, headed, launch options as v2's JSON `launch` parameter with the VPN
  proxy as `--proxy-server`, and a session `timeout` that outlives the deadline. Replaces scrape-stack's
  shared browserless 1.61 (✅ was built): every session sat in one pod on one node, and one tab reused for
  the whole run grew to 6.8 GB in 46 min, slowing pages into "navigation timed out" stops and then
  `Page crashed` ×5 stops (2026-10-13 logs). Tabs are now replaced every `PAGE_RECYCLE_EVERY` (100) live
  navigations within the same context, which keeps its Cloudflare clearance; a renderer crash is retried
  once in a new tab and stops the run (exit 75) after `MAX_PAGE_CRASHES`. A lost browser is reconnected
  (up to 3 times per run, ~2.5 min of retries each) and the vehicle retried. The image holds only the
  Playwright client. Locally, without `BROWSERLESS_URL`, the updater launches headed Chromium.

### 3.8 Network: all site traffic through the VPN

✅ user requirement, 2026-10-11. The cluster's VPN exits are HTTP proxies in namespace `vpn`, and the
scraper reads the one to use from `VPN_PROXY_URL`.

✅ Since 2026-12-10 each run gets its own: the `parts-direct` Scraper names scrape-job-manager's
ProxyPool `vpn` (`proxy: {pool: vpn, env: [VPN_PROXY_URL]}`), and the operator writes one proxy's URL
into `VPN_PROXY_URL` per attempt, the least busy one with room. The pool
(`infra/cluster-config/vpn/proxypool.yml`) is the four NordVPN proxies
`nordvpn-proxy-N.nordvpn-proxy.vpn.svc.cluster.local:8118` (each with its own share of US cities) and
the MEGA VPN proxy, at most 2 runs per proxy (MEGA 1), counted with dev runs. A run keeps its proxy for
the whole attempt; nothing load-balances across exits, because Cloudflare's clearance cookie is tied to
the exit IP. The run's proxy is in `SCRAPE_PROXY` and in scrape-job-manager's run history. Before that,
every concurrent job shared one exit (`nordvpn-proxy-entrypoint`, still the value in the Scraper's own
env, which the pool overrides).

- **Browser:** Playwright `launch(proxy={"server": VPN_PROXY_URL})`.
  With browserless over CDP the proxy is a browser launch flag instead, so a bundled Chromium is the
  simpler fit (resolves the §3.7 browser question in its favour).
- **`requests` calls** (✅ image downloads in `save_image`, the tree builder's picker AJAX): through
  `HTTP_PROXY`/`HTTPS_PROXY` env.
- **In-cluster services must bypass it:** webcache, imgcache and request-auth (gRPC honours
  `http_proxy` too) via `NO_PROXY=.svc,.svc.cluster.local,.cluster.local,localhost,127.0.0.1`.
- **Fail closed:** ✅ observed 2026-10-11 with the tunnel down — the proxy returns 500 for everything
  (its DNS servers are NordVPN's, reachable only through the tunnel). That is one failure mode, so each
  run also checks positively: the exit IP through the proxy must be a real IP and differ from the
  direct (home) IP; repeated every 50 vehicles, and the run exits 75 if it fails. (NordVPN's
  `vpn/check/full` endpoint now only answers `{"status": "deprecated"}`, ✅ 2026-10-11.)
- **Exit rotation:** each proxy moves to a different server every 20 min (`ROTATE_CRON`, nordvpn-proxy
  `e02dd66`); since 2026-12-10 a Nord proxy picks a random US city in its share, other than the last
  (`CITIES`, nordvpn-proxy `096ff13`; NordVPN's top 20 recommendations before were all one city); a reconnect took about 5 s (✅ 56 rotations,
  2026-10-29/30). Before that the exit changed only when the tunnel died, and one IP lasted days until
  Cloudflare banned it (`docs/issues/2026_10_29_parts_direct_cloudflare_ban_one_vpn_exit.md`). A proxy error mid-run, or a failed check, polls the check every 15 s for
  up to 3 min and retries the page; only a proxy still down after that exits 75. The homepage at session
  start is tried 3 times, 60 s apart, for the same reason.
- **Stuck tunnel:** ✅ 2026-10-11 the proxy sat on a dead server for an unknown time: OpenVPN soft-restarts
  against the same server forever, and the load-check cron ignores a server whose stats are empty.
  Deleting the pod picks a fresh recommended server. Durable fix tracked separately.

### 3.8a Cloudflare (✅ observed 2026-10-11 through the VPN)

- **Headless is blocked, headed passes.** Through the same exit IP and Chromium build, headless
  (headless shell and new-headless) got Cloudflare's block page or a challenge that never settled;
  headed Chromium loaded the site normally. In the cluster the updater uses browserless headed
  sessions (✅ verified through the VPN: headless → "Attention Required", headed → the real site).
- **The vehicle-picker AJAX endpoints are stricter.** With `cf_clearance` already set, an XHR to
  `/ajax/vehicle-picker/makes/all` still got the challenge body ("Enable JavaScript and cookies to
  continue", 403). After one top-level navigation to that URL (which returned the JSON directly), the
  same XHR returned 200. Only discovery uses the picker; vehicle, category and part pages are plain page
  loads. So discovery warms up with that one navigation before its XHRs (✅ built, §3.8c).
- The interstitial can take 15–20 s to clear (Ford); a page still on "Just a moment..." is given up to
  45 s (`CHALLENGE_WAIT_S`) before it counts as unavailable. Mazda's never cleared (§0).
- A Cloudflare block page stops the run as blocked (65); a challenge that never settles as transient
  (75). The picker's XHRs too (2026-12-01): a 403 whose body is the block page ("Attention Required!",
  "Sorry, you have been blocked") raises `Browser403Error` at once and discovery stops the run with 65; a
  403 challenge body ("Just a moment...") is still retried. Before, the picker retried a block like any
  error, 5 times per request, for the rest of the run, on an exit that stays blocked until the proxy
  rotates (`docs/issues/2026_12_01_parts_direct_discovery_never_finished_audi_mini.md`).

### 3.8b Images

- A part page lists up to 8 product pictures, each in 3 sizes (✅ a 2026 page): `main`, the largest, and its
  downscales `preview` and `thumb`, whose file names are unrelated hashes. Downloaded inline and one at a time
  they left the browser idle for minutes per part, so a vehicle's images are collected during the crawl
  and fetched 8 at a time after its pages.
- Only `main` is downloaded (user, 2026-12-11; ✅ dev 2026-12-11, image `1880a8d8e1a5`: a VW run's first vehicle
  wrote 34 stored rows and 52 URL-only ones, its 16 new parts' pictures served as large/medium/small sets by
  gyopart-api; prod since 2026-12-12, main `80fefd0`, first prod run on it not yet checked): the other two
  cost a request each for pixels `main` already has. They are still written as image rows, by URL, with
  `bucket_path` NULL and `saved = false`: gyopart-api reads a part's pictures as large → medium → small rows in
  id order, and the site shows the CDN URLs (`preview` in the part page's grid, `main` in its lightbox).
  `bucket_path` NULL means we keep no copy of that image. Rows written earlier keep their `bucket_path`, and
  the preview and thumb objects already in the bucket stay (user, 2026-12-11).
- When the site serves pictures from our bucket, the smaller sizes come from a self-hosted resizing proxy in
  front of it (e.g. imgproxy) making them from `main`, not from stored copies (user, 2026-12-11; planned).
- Image downloads take request-auth permits like page fetches, so they are paced, backed off and visible
  in its panel. The image CDNs need a larger pool than the default 1, configured in request-auth
  (✅ dev and prod, 2026-10-11): `cdn-product-images.revolutionparts.io`,
  `cdn-illustrations.revolutionparts.io`, `s3.amazonaws.com`, `dz310nzuyimx0.cloudfront.net` — pool 8,
  base delay 200 ms.
- Where they come from (2026-10-30, ✅ in every image since 982d4779): the origin behind each CDN, not the CDN.
  `cdn-product-images.revolutionparts.io` and `cdn-illustrations.revolutionparts.io` are Cloudflare in front of
  `s3.amazonaws.com/rp-part-images` and `dz310nzuyimx0.cloudfront.net` (same paths, byte-identical files,
  ✅ 2026-10-30), which aren't behind Cloudflare. The CDN URL is used only when the origin doesn't have the
  file. Image downloads were most of the traffic and came from `requests`, not a browser, and on 2026-10-29 the
  CDN's 403s came just before the exit IP was banned from every RevolutionParts site
  (`docs/issues/2026_10_29_parts_direct_cloudflare_ban_one_vpn_exit.md`). The image row keeps the page's URL.
- Where they go (2026-10-17; ✅ dev since 2026-11-08, prod since 2026-12-01, image 3e9ee234): straight to the `part-images` bucket on AIStor, at the key
  the image row's `bucket_path` already names (`<config>/images/<name>`, the layout the original scraper used).
  An object already there is not downloaded again. A stored image gets `saved = uploaded = true` and its BLAKE3
  hash in `image.content_hash` (renamed from `imgcache_hash`, parts_interchange revision `0003`). Before this the
  updater stored images only in scrape-stack's imgcache, which never expires and is not backed up, and set
  `saved` without `uploaded`: those rows (~159k on dev) are moved into the bucket by a separate drain job.
  Settings: `scraping.partImages` in the Helm values (endpoint, bucket, secret `part-images-credentials`); dev
  and prod share `part-images` (same sites, same file names, only missing objects written; user, 2026-10-17).

### 3.8c Discovery (built 2026-10-11)

- `discovery.py`, run at the start of a run when the manufacturer's last complete pass is over 90 days
  old (`--discovery auto|force|skip`, or `discovery` in the ScrapeJob params). Newest model year first,
  current year + 1 down to 7 years back (`discovery_years` per site: Alfa's catalogue starts at 2017); commits as it goes, and only a complete pass (a `scrape_run`
  row `<config>:discovery`) resets the clock. Prod jobs set `discovery_interval_days: 30`.
- Resumes across runs by model year (2026-12-01): each finished year records a `scrape_run` row
  `<config>:discovery:<year>`, and a run skips the years recorded since the last complete pass (or within
  the interval, if there is none). A year cut off part-way is listed again from its start, so a site
  whose single year takes longer than a run's window would still never finish. Before this, Audi (14-28
  min per year, 8 years, ~2h20m per run) restarted at 2027 every run and never reached its queue.
- Discovery starts with one top-level navigation to `/ajax/vehicle-picker/makes/all` (its JSON is the page
  body, the site's makes), then the homepage; picker calls run inside the page (`UpdaterV2._makes`). On
  2026-10-11 the picker's lists answered 403 before that navigation (⚠ not re-checked on the storefront of
  2026-12-17, where Volvo's lists answered without it). The lists take no CSRF token (§3.6).
- Only the site's own makes (2026-10-13; checked on all 16 sites' `makes/all`): Mopar's picker lists 78
  makes and flags its own with `primary_make` (Chrysler, Dodge, Fiat, Jeep, Ram); the Toyota dealer lists
  18 with no flag, so `discovery.OEM_MAKES` names Toyota and Scion; every other site lists only its own
  family and flags none. Before this, other brands were queued and every run on those two sites stopped
  after 5 aftermarket redirects in a row.
- Creates the year/make/model/trim/engine lookup rows a new vehicle needs (picker display names), under
  an advisory lock since trims and engines are shared across manufacturers. A vehicle whose lookup rows
  can't be created is skipped (savepoint) and logged; the pass goes on. Trims and engines are unique by
  display name but resolved by slug, so a name already stored under another slug ("Empower+" on Nissan,
  2026-10-13) can't be added — those vehicles are skipped until that mapping is decided.
- Mini, 2026-10-11 (✅): 85 vehicles listed, 33 new — 2024–2026 (bulk data ends at 2023) plus 2 a year
  where the site renamed an engine slug (`electric` → `battery-ev-ev-bev`). A renamed vehicle is scraped
  as a new car; the old-name car stays until its refresh finds the old URL gone.
- Brand-new models can be sparse: the 2026 Mini Cooper lists accessories only (16 categories, 5 parts).

### 3.8d Refresh off, and runs that do nothing (2026-10-11)

- The user's call: the sites change their parts rarely, so for now only Mopar re-scrapes stale vehicles;
  every other site only takes new (discovered) and failed ones — ScrapeJob param `refresh: false`
  (`--no-refresh`). Discovery for those runs monthly (`discovery_interval_days: 30`).
- A run with nothing claimable and discovery not due exits before opening a browser ("nothing_due",
  exit 0), so the daily schedule makes no site traffic on days without work, while a backlog (the
  2024–2026 vehicles the bulk data lacks) is still worked every day rather than once a month.

### 3.9 Migrating the schema

`parts_interchange` has no migration history; prod holds real data, so changes go through Alembic
(✅ user preference for prod data). Add an Alembic environment next to `parts_interchange_common`,
stamp the current schema as the baseline, and write one revision for the §3.1 constraints and
`scrape_target`. Dev first, then prod.

---

## 4. Throughput

⚠ Estimate from the 2024 Mopar scrape: 739 vehicles took about 25 days (2024-08-22 → 2024-09-16), i.e.
roughly 50 minutes per vehicle including every part page. Later vehicles reuse part pages already
fetched (parts are shared across a manufacturer), so the real figure for the backlog should be lower —
unmeasured until the first runs.

Measured 2026-11-10 → 2026-12-10 (prod run logs): 1,581 vehicles in ~1,057 run-hours (~1.5 vehicles/h,
0.24/h for Audi to 3.4/h for Mopar); 260,725 part pages queued for 76,750 new parts. Most of the rest
were parts already stored under another URL, re-read until known parts were matched on part number
(2026-12-10).

At 50 minutes per vehicle, 3,492 vehicles ≈ 2,900 hours of scraping. Against the current
`junkyard-inventory`-style business hours (50 h/week) that is over a year. Options:

1. A **separate pool for parts-direct** with long active hours that avoid only the site's maintenance
   window (observed just after midnight, ✅ 2024 cache timestamps), e.g. 06:00–23:00 daily ≈ 119 h/week.
2. Allow concurrency 2 for this scraper (two sessions) — doubles load on the site.
3. Accept the long tail and refresh the most-searched makes first.

⬜ Recommendation: option 1 for hours, plus several manufacturers in parallel (§3.7). That doesn't speed
up one site's backlog (Mopar is one site, so one session), but it keeps the other manufacturers' 180-day
refresh moving at the same time. Measure real per-vehicle time in the first week; per-site speed is
then tuned through request-auth's permit rate for that domain rather than by adding sessions.

---

## 5. Phases

1. ✅ **Schema:** Alembic baseline + revision (keys, `scrape_target`); `parts_interchange_common` 0.3.0
   on PyPI; dev and prod migrated and seeded.
2. ✅ **Updater v2 core:** session reuse, page validation, queue claiming, transactional writer, background
   images, discovery; live-tested against dev on Mopar and Mini.
3. ✅ **Under the operator:** `SCRAPE_DEADLINE` in scrape-job-manager; image, compose service, pool and a
   gyopart-dev Mopar job (ran in-cluster; the week of watching was cut short by moving to prod).
4. ✅ **Prod:** migrated, 16 ScrapeJobs (§0), 2026-10-11.
5. ⬜ The held-back sites (§0), each its own piece of work.

## 6. Open questions

- ~~Brand-new models start sparse and, with refresh off, won't be revisited~~ — decided 2026-12-10: the
  newest two model years' empty vehicles are rechecked (§3.3 step 3).
- An image sweep job draining `image.saved = false` (images still in flight at a stop, CDN failures, the
  2024 backlog) — agreed for later (user, 2026-10-11). It skips rows with no `bucket_path` (URL-only sizes,
  §3.8b). Rows from before 2026-12-11, the 2024 bulk load included, have a `bucket_path` whatever their size;
  their previews and thumbs can be told from `main` only by position (each part's rows in threes, as
  gyopart-api reads them).
- First-run discovery on the big sites (GM, Ford) may need more than one 3h run; it resumes, but
  measure.
- Whether `CachedParser` changes need to be shared with the single-threaded scraper (currently the
  updater imports it from `singlethreaded-scraper/src`), or the updater should own a copy.
