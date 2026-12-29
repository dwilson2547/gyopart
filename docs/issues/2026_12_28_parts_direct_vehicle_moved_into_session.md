# parts-direct: the storefront moved the vehicle into the session, and every site stopped

**Date:** 2026-12-28 · **Status:** the storefront change is fixed and in prod since 2026-12-29 (the ten vehicles are re-queued), and prod has written vehicles again (49 by 18:39 UTC that day). **Prod is not healthy:** Cloudflare's "Verify you are human" challenge on the VPN exits stopped 37 of 41 run attempts, and ten of the thirteen jobs it had stopped are Suspended again. That is open (see *Prod, 2026-12-29*)

## Symptom

On 2026-12-28 none of the 21 prod parts-direct jobs was scraping (`kubectl get scrapejobs -n gyopart`, run logs):

| State | Jobs | What the last run said |
|---|---|---|
| Suspended (13) | audi, bmw, ford, gm, hyundai, jaguar, kia, mazda, mopar, nissan, porsche, toyota, vw | DataError (65), suspended between 12-18 and 12-21: "`RedirectedAway` … redirected off the vehicle pages to `https://<site>/v/<year>/<make>/<model>`; site check: a vehicle known to have parts … leads to …" |
| Healthy, 0 items (8) | acura, honda, infiniti, mercedes, mini, mitsubishi, subaru, volvo | "nothing due: no pending vehicles, discovery not due", exit 0 before opening a browser |

Two of the "healthy" ones were not:

- **volvo, 12-28.** Attempt 1: three "session start failed (Just a moment...)", exit 75. Attempt 2: its two
  queued vehicles both failed as `UnrecognisedPage`, the result read `items 0, failed 2, stop queue_empty`, and
  the run was recorded Succeeded.
- **mercedes.** 12-27: DataError, job Degraded. 12-28: "nothing due", exit 0, and the operator mailed that the
  job had recovered. Its 6 failed vehicles were waiting out their retry backoff (`next_attempt_at`
  2026-12-28 21:24 in `scrape_target`).

## Root cause

All 21 sites are one platform (the RevolutionParts webstore), and its release `v0.466.2-rc.2026-12-17`
changed how a vehicle is addressed. Cached pages show the release reaching the sites on 2026-12-18 and
2026-12-19 (UTC), old and new pages alternating for some hours on the same site.

- **Before:** every vehicle had its own URL, `/v-{year}-{make}-{model}--{trim}--{engine}`, stored in
  `scrape_target.page_url`, with its categories under it.
- **After:** a model year has one set of pages, `/v/{year}/{make}/{model}` (parts page at `…/auto-parts`,
  a category at `…/{category}`). Trim and engine are chosen with `POST /ajax/vehicle-picker/select` and kept
  in the session's cookies. The same category URL lists different parts for each selection, and **every
  trim and engine of the model when nothing is selected**. Old URLs redirect to the model's page.

So the scraper's stored URLs led to a page that was not the vehicle's, which it read as "redirected off the
vehicle pages"; five in a row plus a failed site check stopped each run, and three stopped runs suspended
the job. That part worked as designed. Four things did not, the fourth found while testing the fix:

1. **Wrong parts were written during the changeover.** A vehicle part-way through its categories kept
   following its (cached) category links, which now redirected to the model's pages with no vehicle selected.
   Those pages parsed cleanly and were stored as the vehicle's. See "Data written during the changeover".
2. **A short queue could not trip the site check.** The check ran after 5 failed vehicles in a row; volvo
   had 2. The run ended "queue empty" with exit 0.
3. **A stop left failed rows in backoff**, so the next run found nothing due and reported success, which
   the operator reads as recovery (mercedes).
4. **The site check passes when the fault is deep in a vehicle.** It reads a known-good vehicle's first
   three category pages. In the first dev run of the fix every vehicle failed on one stale category page
   among ~340, the check passed each time ("the trouble is in these rows; carrying on"), and the run would
   have ended at its deadline as a success with 0 items.

## What the new storefront does (measured 2026-12-28 and 12-29)

From a browser on the home connection (a few dozen requests) and from the scraper's own code (below):

- **Select:** form fields `year, make, model, trim, engine, page=oem-catalog, path=/v/{year}/{make}/{model}`,
  headers `X-CSRF-TOKEN` and `X-Requested-With: XMLHttpRequest`. Success is JSON
  `{"status": "success", "vehicle": {…}}` carrying the slugs and their display names (`ui_year`, `ui_make`,
  `ui_model`, `ui_trim`, `ui_engine`). A trim or engine the site doesn't have answers **HTTP 200 with an
  HTML page**.
- **The token must come from `/ajax/csrf/token`, not from the page, and only once a new session's first
  page has been answered** (2026-12-29). Pages are served from the edge cache with an empty
  `<meta name="csrf-token">`; the page's script fills it in from that endpoint and keeps its token for
  five minutes (`lib/csrf/token-fetcher.js` in the site's own bundle). A token is good only with the
  session cookie it was issued under, and a new session does not have one cookie at first: the first
  page makes its start-up requests at once, none with a session cookie yet, the site answers each with a
  different cookie, and the browser keeps whichever answer lands last.
  - Measured over 8 fresh Volvo sessions, recording the cookie each answer set: 2 or 3 different session
    cookies per session, alternating for half a second and more. The page's token was refused (HTTP 403, empty
    body) in exactly the 2 sessions where the token answer's cookie was not the one kept, 5 s later and
    after reloading as well, and accepted in the other 6. Tokens fetched afterwards were accepted in all
    8, and name another `session_scope` than the page's in exactly those 2.
  - Over four sites the page's token was refused in 10 of 40 fresh sessions (Volvo 6 of 19, Ford 2 of 8,
    Hyundai 1 of 1, Kia 1 of 1, ten other sites 0 of 11). GM, BMW and Ford set several cookies the same
    way; Acura and Audi set one.
  - A made-up token is answered the same 403 (GM).
  - Of 65 fresh sessions selecting with a fetched token, one (Volvo) refused two in a row. ⚠ Not
    explained. Hypothesis: the same cause in a slow session, a first-page answer landing after the
    scraper had its token. For it: that run also met two 502s from the site. Against it: in every session
    recorded since, the first page had been answered before the scraper asked, and the two refusals were
    seconds apart. The session was not recorded with its cookies, so nothing settles it.
  - The picker's lists (`/ajax/vehicle-picker/next`) take no token: Volvo gave the same answer with none
    and with a bogus one.
- ❌ **Wrong in this document until 2026-12-29:** "Volvo, BMW, Mercedes and Subaru answer the select with
  HTTP 403 until the session has navigated once to `/ajax/vehicle-picker/makes/all`". That came from one
  pass without that navigation (4 of 9 sites refused) and one with it (0 of 8). The refusals were the
  page's token. Volvo accepted 3 of 5 fresh sessions without the navigation, and the other 2 stayed
  refused after it.
- **Every vehicle page says which vehicle it shows:** `p.selected-vehicle-name` ("2026 GMC Sierra 1500") and
  `p.selected-vehicle-detail` ("SLE 5.3L V8 - Gas"), the same display names as the select answer. With
  nothing selected the detail is empty. GM 2026 Sierra 1500: 340 categories for the SLE 5.3L V8, 345 for
  the Denali diesel, 374 with nothing selected; the thermostat category lists 10 parts for the SLE and 1
  for the Denali diesel.
- **Cloudflare caches the model page and the parts page by URL** (`s-maxage=86400`), holding whichever
  session rendered them: after an unselected read, a session with the SLE selected got the unselected page
  back (`cf-cache-status: HIT`, age 817 s). Any query string makes it a different cache entry.
- **A category page is cached the same way when a session with no vehicle selected loads it**, and that
  copy is then served to every session for a day. For a session with a vehicle selected the same page is
  `cache-control: no-store`. Mazda 2025 CX-5 `body--interior-trim-roof`, 2026-12-29: the plain URL came
  back `cf-cache-status: HIT`, 73,972 s old, with an empty tile and 841 sidebar links; with `?_=<ms>` it
  was `BYPASS`, `no-store`, tile "2.5 Carbon Turbo 2.5L L4 - Gas", 831 links.
- **Cloudflare sometimes challenges the select request itself** (HTTP 403, "Just a moment..."): once in the
  first dev run, and the next vehicle's selection went through.
- **A vehicle with nothing to sell** (GM 2027 Sierra 1500 AT4 diesel; its picker entry has
  `has_parts: "0"`): the parts page redirects to `/v/2027/gmc/sierra-1500/categories?brandType=aftermarket`.
  Mopar (2023 Fiat 500X Sport, Durango Pursuit 5.7) and Mazda (2026 Mazda 3 2.5 S) do the same; Toyota's
  2023 bZ4X XLE stays on its parts page, which has the category sidebar and no part categories.
- The picker's lists (`/ajax/vehicle-picker/next`), part pages (`script#product_data`) and every selector
  the parser uses are unchanged.
- In prod, all 55,717 `scrape_target` rows had a `page_url` equal to the old form built from the row's own
  year, make, model, trim and engine, so addressing vehicles from those fields loses nothing.

## Fix

gyopart `8308ef3` to `c3fe258`, and `2ec277c` after the first prod runs (`parts-interchange/parts-direct/update-scraper/`; design in its
`docs/design-v2.md` §3.4 and §3.6):

- **`storefront.py` (new): how the site addresses a vehicle.** The crawl selects the vehicle in its session
  the way the site's picker does, with a token fetched from the site's token endpoint for each selection,
  and accepts the answer only if it names the vehicle asked for.
- **A new session is used only once the site has answered every request of its first page**, so its
  cookie is the one it keeps before a token is asked for.
- **A refused token or select request** gets a new token five seconds later, then a new session, then
  fails the vehicle. After two new sessions that did not cure a refusal the run opens no more for this.
- **A site check the deadline cuts short decides nothing:** the vehicle that caused it is handed back, and
  the gone and empty rows it was checking go back to `pending` rather than staying final. Failed rows keep
  their backoff.
- **Every vehicle page is checked before it is parsed or cached:** its tile must name the selected
  vehicle. Otherwise the vehicle is selected again and the page read once more; still wrong fails the
  vehicle (`WrongVehicle`). This is what stops model-wide pages being stored as one vehicle's, and it is
  what caught the edge-cached category page in dev.
- **Pages are cached per vehicle** (`{url}#{trim}--{engine}`), and every vehicle page is fetched with a
  throwaway query so Cloudflare cannot serve another session's copy.
- **Gone is decided by the picker:** a vehicle the site won't select is `gone` if the picker no longer
  lists that engine under that trim, `failed` if it does. This replaces reading where the vehicle's URL
  redirected.
- **No catalogue:** the redirect to the aftermarket categories, or a parts page with the sidebar and no
  part categories. An aftermarket page that names no vehicle is believed only after selecting again.
- **A select request that is challenged, answers a server error or doesn't answer** is retried after 30 s
  and 2 min, and then counts as the site's trouble (a site check; 75 if the site is down), not the vehicle's.
- **A run checks the site before it reports success** when the queue runs out with vehicles failed, gone or
  empty since the last one written with parts (hole 2).
- **A stop after a failed site check puts the failed rows back to `pending`** as well as the gone and empty
  ones, so the next run meets the site again (hole 3).
- **A run in which 3 or more vehicles failed for the first time and none was read stops as broken (65)**,
  whatever the site check said (hole 4). The rows stay `failed`. A `failed` row failing again is not
  counted. This is a new rule nobody asked for: it can raise one false alarm when three new rows really
  cannot be read and nothing else is due.
- **A page's text is read without what the site's ad script adds** (`2ec277c`, found in prod: see *Prod,
  2026-12-29*).
- Removed with it: the canonical-link and trims-page logic, `VehicleMoved`, `NotOem`, the offline replay
  `tests/crawl_check.py` and the two fixtures of the old vehicle pages.

Request volume is about two more requests per vehicle (the token and the select).
The backlog is about 6,900 vehicles in prod (6,522 pending, 369 failed on 2026-12-28), each a parts page and
300 to 390 category pages plus the part pages not yet known, through the VPN proxy pool as before.

## Data written during the changeover

Checked against the prod page cache (webcache keeps every page the scraper stored), with no site traffic.
308 vehicles were marked `done` in prod from 2026-12-17 until the jobs were suspended.

**Ten vehicles were written at least partly from pages that named no vehicle** (every category page each
was built from, classified by storefront version and by what the tile says):

| `scrape_target` | Vehicle | Finished (UTC) | Parts held | Category pages | Old storefront | New, naming the vehicle | New, naming no vehicle |
|---|---|---|---|---|---|---|---|
| 2026 | BMW 2002 X5 4.6is | 12-19 06:35 | 1,435 | 374 | 163 | 0 | **211** |
| 10932 | Ford 2024 F-150 Lightning Pro | 12-19 11:23 | 2,064 | 280 | 18 | 1 | **261** |
| 29894 | Land Rover 2021 Defender 90 First Edition | 12-19 03:43 | 2,751 | 397 | 97 | 0 | **300** |
| 63768 | Nissan 2026 Leaf S Plus | 12-19 01:28 | 1,170 | 121 | 0 | 0 | **121** |
| 63770 | Nissan 2026 Leaf SV Plus | 12-19 01:39 | 1,170 | 121 | 0 | 0 | **121** |
| 55522 | GMC 2026 Sierra 1500 Pro 2.7L L4 | 12-18 21:39 | 2,274 | 326 | 269 | 2 | **55** |
| 63784 | Nissan 2026 Pathfinder Platinum | 12-19 02:04 | 1,570 | 347 | 332 | 0 | 15 |
| 2018 | BMW 2002 530i Base 3.0L | 12-18 17:56 | 1,681 | 358 | 255 | 95 | 8 |
| 62828 | Toyota 2023 Highlander Hybrid Platinum | 12-19 00:23 | 2,129 | 371 | 37 | 330 | 4 |
| 55527 | GMC 2026 Sierra 1500 SLE 5.3L V8 | 12-19 00:22 | 2,258 | 340 | 17 | 321 | 2 |

What that did to the data, as far as it was measured:

- The two 2026 Leaf trims, read entirely with no vehicle selected, hold the **same 1,170 parts** (1,170 in
  common, `car_parts`).
- The F-150 Lightning Pro holds 2,064 parts; its Lariat and Platinum siblings, read before the change,
  hold 1,921 and 1,925.
- The Sierra 1500 Pro 2.7L holds 2,274 parts; the Elevation and SLE with the same engine, read from the
  old storefront the same day, hold 2,190 and 2,174.
- The last three rows are a handful of pages each: the session had the vehicle selected (its old URL set
  it), and the few unnamed pages are the edge-cached copies described above.

**Repair (✅ re-queued 2026-12-29 07:36 UTC, owner's go-ahead; ⬜ 2 of 10 re-scraped by 18:39 UTC):** the ten rows were
set back to `pending`. The two BMWs were written again that day: the 530i holds 1,688 parts (1,681 before)
and the X5 4.6is 1,251 (1,435 before, 211 of its 374 pages having named no vehicle). The other eight are
`pending` under jobs that are Suspended again (see *Prod, 2026-12-29*). Writing a vehicle
replaces its part links and diagrams in one transaction (`writer.write_vehicle`: `DELETE FROM car_parts WHERE
car_id = …`, then the scrape's parts), and the new crawl reads under new cache keys, so none of the pages
above is used again. Part rows first created from those pages stay; they are real parts of the make, only
linked to a car they may not fit until the re-scrape.

**Vehicles marked gone around the changeover are gone** (checked 2026-12-29). The old code called a vehicle
gone when its URL led to the model page, which is what the new storefront does to every old URL, and a gone
row is never claimed again. 35 prod rows were marked gone from 2026-12-17 on (Mopar 16, Nissan 12, Jaguar 3,
Toyota 3, BMW 1). Asked one by one, each site's picker lists none of the 35 today; the same request lists
three vehicles known to exist (Toyota, Mopar, Jaguar). Nothing to repair there.

**How the ten were found.** A first pass classified the last two category pages of each of the 308
vehicles and flagged nine. Because old and new pages alternated for hours on a site, a second pass then
classified every category page stored from 2026-12-18 12:00 UTC for the 53 unflagged vehicles finished
after that time (14,123 pages): 48 were read from the old storefront only, 3 had all their category pages
stored before that time, one (BMW 2002 X5 4.4i) has a single new page and it names the vehicle, and one is
the Sierra 1500 Pro above. Of those 53, every vehicle finished between 12:04 and 18:26 was read from the
old storefront only; the nine of the first pass finished from 17:56 on. The vehicles finished before 12:00
that day were sampled by the first pass only.

## Verification

- **Unit tests** (python 3.12, the scraper's requirements, a throwaway Postgres 16): 248 pass. 4 fail, and
  fail the same way on the commit this work started from: `tests/test_image_sizes.py` (3) and
  `tests/test_writer_limits.py` (1) write `image.content_hash`, which the test schema from the pinned
  `dwilson-parts-interchange-common==0.3.0` lacks. Not part of this change.
- **Fixtures** are GM pages saved 2026-12-28: a parts page with a vehicle selected (340 categories) and
  with none (374), a category page (1 diagram, 10 parts), and a vehicle with nothing to sell.
- **Live from a local browser**, home connection, through dev webcache and dev request-auth (a scratch
  script calling the crawl's own methods; about 130 requests over ten sites):
  - GM, 2026-12-28: the SLE 5.3L V8 selects and lists 340 categories; a category page comes back from
    webcache under its `#sle--5-3l-v8-gas` key with no navigation, and nothing is stored under the bare
    URL; the Denali diesel reads 345 categories and other parts at the same URL; a page showing the
    Denali is refused for the SLE, the SLE selected again and the page read; an engine the trim lacks and
    a trim the model lacks both end `VehicleGone` (the picker answered a list without that engine, and
    `[]`); the 2027 AT4 diesel ends `NoCatalog`; the site check's reference read passes.
  - 2026-12-28, Honda, Audi, Mopar, Volvo, Toyota, BMW, Mercedes, Subaru, one vehicle known to have parts
    each: the first pass selected five and got HTTP 403 on four; a second pass selected all eight. (The
    difference was read as a picker warm-up, wrongly: see the token finding above.)
  - 2026-12-29: Mazda's stale category page reads with the right trim (38 parts). Mopar 2023 Fiat 500X
    Sport and Durango Pursuit 5.7 and Mazda 2026 Mazda 3 2.5 S end `NoCatalog` on the aftermarket
    redirect, Toyota 2023 bZ4X XLE on its sidebar.
  - 2026-12-29, token from the token endpoint, before the wait for the first page: one vehicle known to
    have parts on each of the 21 prod sites and on the two dev-only ones (alfa, suzuki), a fresh session
    each: all 23 select and list their categories (87 to 389), and on each a made-up engine ends
    `VehicleGone`.
  - 2026-12-29, the session start and selection as finally built: a fresh session and one vehicle known
    to have parts on each of the 23 sites, then three more sessions each on Volvo, Ford, Hyundai and Kia
    (35 sessions). Every selection went through at the first try. 29 of the 35 sessions were set two or
    three different session cookies during the first page; in none did the cookie change after the wait.
    The first page was already answered in 34 of them and took 3 s more once (Mercedes).
  - GM, two made-up tokens forced in front of a real one: 403, 403 five seconds later, a new session
    opened, selected in it. Repeated after each of the two review rounds that changed this path, with a
    fresh session on six to eight sites each time (all selected at the first try).
- **In the dev cluster** (`gyopart-dev`, the dev Scraper's image, through the VPN proxy pool, each a manual
  run launched by the operator):
  - Mazda, 2026-12-29 04:59 UTC, image `0a2c52cd…` (`5d3f3a0`): the first vehicle (2025 CX-50 Hybrid
    Premium Plus) selected, read its categories past the page that failed the run before, and found
    "2102 parts: 455 already stored, 1647 pages to fetch". It was on part page 350 at about 5 s a page
    when I interrupted it at 05:52 to free the scraper for the next image; the row went back to `pending`.
  - Alfa, 05:52 UTC, image `a8eb0d21…` (`97cad65`, token from the token endpoint): the one vehicle queued
    for it (2026 Tonale Veloce, set back to `pending` in the dev database for this) was written: car 46315,
    1,242 parts, 120 diagrams, 24 new part pages, 137 images. Result `items 1, failed 0, stop queue_empty`,
    exit 0, recorded Succeeded with 1 item. In the dev database the row is `done` with
    `last_scraped_at` 2026-12-29 06:01 and 1,242 `car_parts` (1,253 from the old storefront in October;
    its two sibling trims hold 1,248 and 1,253).
  - Suzuki, 06:20 UTC, image `6ba805b8…` (`f4fa6f5`, the wait for the first page): **discovery ran**, for
    the first time on the new storefront. It listed 27 vehicles (2013: 11, 2012: 16, the same counts the
    dev database holds), none new. Seven of its picker requests were answered by Cloudflare's challenge
    page from that VPN exit and went through on the retry. Then the one vehicle queued for it (2013 SX4
    Sport SE, set back to `pending` for this) was written: 1,498 parts, 312 diagrams, 34 new part pages,
    177 images; exit 0, recorded Succeeded with 1 item. The row held 1,591 parts and 276 diagrams from
    the static import; its three sibling trims hold 1,601 to 1,635.
  - Alfa, 06:47 UTC, image `f1567049…` (`3919c84`): one more vehicle set back to `pending` (2026 Tonale
    Sprint) was written with 1,242 parts and 120 diagrams; exit 0, recorded Succeeded with 1 item.
  - Alfa, 07:18 UTC, image `35397230…` (`c3fe258`, the code as it stands): the third Tonale trim (Sport
    Speciale) was written with 1,241 parts and 120 diagrams; exit 0, recorded Succeeded with 1 item.
  - The pages of the first three vehicles name their own vehicle: a sample of 13 of each one's 121 to 343
    pages in the dev page cache shows "Veloce 2.0L L4 - Gas", "Sprint 2.0L L4 - Gas" and "Sport SE 2.0L L4
    - Gas". The selection changes what is read: the Sprint and the Veloce hold the same 1,242 parts (they
    held 1,253 each from the old storefront), and the Sport Speciale's 1,241 share 1,110 with them.
  - Not run in the cluster: a vehicle with nothing to sell, a gone vehicle, and a run that fails its
    site check. Those were exercised from the local browser and in unit tests.
- **Reviews:** five correctness passes and a quality pass over the branch; what they changed is in the
  commit messages of `239e128`, `d1b4db1`, `5d3f3a0`, `f4fa6f5`, `3919c84` and `c3fe258`. The second pass
  found eight problems, the third five, the fourth six and the fifth four, most of them in what was added
  after the pass before. The last two changes (`c3fe258`, `2ec277c`) have had no review of their own. One finding of the first pass was left: a picker answer that is not
  a list fails the vehicle rather than calling it gone (seen live on GM only: a missing trim answers `[]`).

## Prod, 2026-12-29

Promoted with the owner's go-ahead: `dev` merged into `main` (`ca6ff7b`), image `35397230…` pinned in
`values-prod.yaml` (`e5734a4`), applied by Argo at 07:36 UTC; the ten rows re-queued at the same time. The
image change gave the 13 Suspended jobs a probe run each, five at a time.

**What the first hour showed** (07:36 to 08:31 UTC, 16 runs started):

- **The new storefront is read.** In their first 17 minutes the runs stored 100 (Audi), 159 (GM), 78 (BMW)
  and 76 (Hyundai) pages under per-vehicle keys, each stored only after its tile named the vehicle.
- **Two vehicles written**, both by the Jaguar run and both new: 2021 F-Pace R-Dynamic S (2,058 parts, 180
  diagrams) and 2021 F-Pace S (2,052 parts, 180 diagrams), about 16 minutes each.
- **11 of the 16 runs ended with exit 75** on Cloudflare challenge pages (BMW, Ford twice, GM, Hyundai,
  Kia, Mazda, Mopar, Nissan, Porsche, Toyota), after anything from no page (Kia) to 18 minutes of reading
  (GM). Five were still running at 08:31 (Audi, BMW, GM, Jaguar, VW). Exit 75 is retried by the operator,
  three attempts to a run, and the pages read stay cached under the vehicle's key. (What the third failed
  attempt does was left out here until 18:39 UTC: *The rest of the day*, below.)
- **Ford pages were rejected as another vehicle's**: "page shows '2024 Ford Maverick Ford Parts Online XL
  2.5L L4 - Electric/Gas'". Ford's store runs Google's ad script (AdSense "ad intents"), which rewrites the
  rendered page: it turns words of the page's own text into links (`a.google-anno`, the word kept in
  `span.google-anno-t`) and hangs chips with text of its own next to them (`.google-anno-sc`, "Ford Parts
  Online"). A chip landed inside the tile. The markup was captured from the heading of the one Ford page
  the run stored; the rejected pages themselves are never stored. Of the pages those runs stored, only
  Ford's carried additions (1 of 1; none of 25 each on Audi, GM and BMW). Fixed in `2ec277c`
  (`without_ad_annotations`, used by the tile reader and the diagram-page parser), unit tested with the
  captured markup, run in dev (Alfa Veloce written with the same 1,242 parts and 120 diagrams, exit 0), and
  promoted with the owner's go-ahead (`259e666`, pin `50c4250`, image `aad84c1a…`, applied by 08:12 UTC).
  ⬜ Not yet seen working on Ford in prod: no Ford run on that image had got past a challenge by 08:31. Not
  reproduced from a local browser either: Ford's pages carried no chip there.

**The challenge is on the exit, not the browser** (measured once, one site, one exit):

| Kia, 2023 Sorento Hybrid SX Prestige, same local browser and code, minutes apart | through `nordvpn-proxy-0` (exit 66.45.113.30) | no proxy |
|---|---|---|
| page navigations that met the challenge page | 2 (the 3rd and the 16th) | 0 of 32 |
| token requests answered 403 with the challenge page | 2 of 3 probes | 0 of 4 |
| select requests answered 403 | 3 in a row (one vehicle page failed) | 0 |
| category pages read | about 20 in 15 minutes (my time limit) | 30 of 30 in under 10 |

The page is Cloudflare's managed challenge with a "Verify you are human" checkbox (Turnstile). It did not
clear by itself in 105 s either time, so the crawl's 45 s wait for an interstitial cannot help. The crawl
does not click it, and nothing was built to.

What that does to a run: a challenged page costs a new session and a new selection; a challenged token or
select request is retried after 30 s and 2 min, which mostly fails again (Ford 6 of 6, Kia, Jaguar), then
the vehicle fails as the site's trouble, the site check meets the same page, and the run exits 75.

⚠ Hypothesis, not measured: a challenged token request passes after a page load rather than after a wait.
For: both times the probe above was challenged, the token request after one homepage load answered 200.
Against: two cases, and the challenge may simply come and go per request. The check: on a challenged exit,
alternate "wait 30 s" and "load the homepage" before the retry over a few dozen challenged requests.

⚠ Not known: whether the exits were challenged like this before 2026-12-17 (the old image's runs since
then never got far enough to tell: yesterday's 7 runs that reported success found nothing due and made no
request), and whether five runs at once make it worse.

**The rest of the day** (07:36 to 18:39 UTC; every run pod's log, the jobs' status events and
`scrape_target`, read at 18:39):

- **Ten of the thirteen jobs are Suspended again**, since 10:09 to 12:39 UTC: Ford, GM, Hyundai, Jaguar,
  Kia, Mazda, Mopar, Nissan, Porsche, Toyota. The run each got from the image change was a probe run. All
  three of its attempts ended 75 on the challenge, and a failed probe puts the job back to Suspended (the
  jobs' events read `Degraded → Suspended, TempFail`; scrape-job-manager `docs/design.md` §5.7). A
  Suspended job runs again only on a `scrape.danwils.com/resume` annotation or an image change.
  ❌ Until 18:39 UTC this document, and the report made at 08:39, said only that exit 75 is retried, which
  reads as if those jobs carry on. They do not.
- **41 attempts had work to do, and 37 ended 75 on a challenge page.** 26 of the 37 ended within 12
  minutes of starting, 15 of them without a first page ("site unavailable at session start"). Two attempts
  ran to their 8 h deadline and exited 0 (Audi, 6 vehicles; VW, 9), with no line of their logs naming the
  challenge page. Two were still running (BMW's third attempt, 7 h in; Audi's third, 2 h in).
- **49 vehicles written:** BMW 17, Audi 11, VW 10, Jaguar 5, GM 4, Hyundai 2. 15 of them came from five
  attempts that were then stopped by a challenge and counted as failed (Jaguar's first wrote five; its next
  two never got a first page, and the job was Suspended).
- **The exit is not the whole of it.** Each attempt logs its exit address.
  - `216.203.56.66` was challenged on Kia (08:00), Ford (08:05) and Porsche (08:11), each within five
    minutes, and from 08:16 read VW for 7 h 50 min.
  - `66.179.141.21`: Ford was challenged after 8 minutes (07:40), Jaguar read five vehicles in 95 minutes
    (07:48).
  - `95.173.220.136` was challenged at the first page on six sites of six (Ford, Jaguar, Kia, Mopar,
    Nissan, Porsche; 10:04 to 11:38), `45.144.113.8` on four of four (09:23 to 09:47).

  ⚠ Hypothesis: the challenge is decided per site and exit address, and some addresses are refused by every
  site. For: the four addresses above. Against: nothing separates "per site" from "per moment" here, since
  no site was asked from two addresses at the same time. The check: one first-page load of every site from
  each of the five exits, at the same time, a few times over a day.
- **Ford on the image with the ad-script fix:** one attempt (10:04; its first two ran the image before it,
  by their pods' image), stopped at the first page. ⬜ Still not seen working on Ford in prod.
- **Failures that were not the challenge**, in the five longest runs' logs: one Audi vehicle failed on
  another Cloudflare page ("Attention Required! … Sorry, you have been blocked", once), one BMW vehicle on
  an HTTP 502. The other attempts' logs were read for their exit address, their result line and their
  challenge lines only.
- **A run's item count includes vehicles it then puts back.** Hyundai's third attempt reported `items: 5`:
  two written and three found with no catalogue, and the failed site check put those three back to
  `pending`. The operator shows 5 for it. Not fixed.

## Not done

- **Cloudflare's challenge on the VPN exits has no fix.** Most attempts stop with 75 within minutes, a few
  read for hours, and a job whose probe run fails three times is Suspended again: ten are, and stay so
  until resumed or until the image changes. 49 vehicles were written in the first 11 hours, with about
  6,850 queued. Options not tried: an egress Cloudflare trusts more than these VPN addresses, fewer runs at
  once, a slower pace per exit.
  **Owner's decision, 2026-12-29:** the ten stay Suspended while the owner looks into other ways past the
  challenge. Do not resume them before that is settled.
- **A run that writes vehicles and is then stopped by a challenge counts as a failed attempt**, the same as
  one that read nothing. With challenges this frequent that suspends jobs that are making progress.
  Whether such a run should end as a success is not decided.
- **The ad-script fix is not seen working on Ford in prod** (above).
- **Eight of the ten re-queued vehicles are not re-scraped** (`pending` at 18:39 UTC, their jobs Suspended).
- **A run's item count includes the vehicles a failed site check puts back** (above).
- **The one refusal of fetched tokens is not explained** and was not caught again (1 of 65 sessions
  before the wait for the first page existed). The wait guards against the measured cause; whether it
  covers that case is a hypothesis. If a refusal happens anyway the crawl takes a new token, then a new
  session: run live only with made-up tokens.
- **lexus** has a site config and no job in either environment, and was not probed.
- **v1 of the update scraper** (`updater.py`, `run.py`, `tree_merge.py`, `versioned_browser_cache.py` and
  their tests, plus `_build_car_url` and `ALL_MAKES_URL` in `recent_tree_builder.py`) still builds the old
  vehicle URLs. Nothing deployed runs it; it should be deleted rather than fixed.
- **The 4 failing writer tests** predate this work: the pinned `dwilson-parts-interchange-common==0.3.0`
  has no `image.content_hash`. Either the pin or the tests' schema is behind.
- **The site check is still shallow.** It cannot see a fault past a vehicle's first three category pages;
  the rule for a run that read nothing covers that only from three new vehicles up.
- **Where a session with no selection is sent from a parts page** is not measured on any site but GM, so
  the aftermarket page with no tile is handled by selecting again, not from evidence.

## Lessons

- A page that parses is not a page of the thing asked for. The category pages read with no vehicle selected
  were well-formed and full of parts; only the tile said they were the wrong pages. Check identity on the
  page, not just shape.
- "Zero items, exit 0" must mean "nothing to do", never "everything failed". A guard that needs N failures
  in a row does nothing for a queue shorter than N.
- Anything a stop puts aside (a backoff, a "gone") turns the next run into "nothing due". After a stop
  blamed on the site, give the rows back.
- The first audit sampled each vehicle's last two pages, and the storefront flipped back and forth while it
  rolled out; a sample at one end of a run says little about the middle.
- One pass before and one after is not a finding when the behaviour is intermittent. "The picker warm-up
  cures the 403" was built, documented and deployed to dev on that, and was wrong: the refusal comes and
  goes per session. Measure the rate on both arms over fresh sessions before naming a cause.
- The site's own script says how the site does it. Reading its bundle showed where the token comes from
  in minutes, after an hour of guessing from the outside.
- A check on ten sites says nothing about the eleventh. Three of the eleven sites not yet read live were
  the ones that failed.
- Counting refusals named no cause in five passes. Recording what the refusal could depend on (which
  cookie each answer set, which the browser kept, which scope each token named) named it in one pass of
  eight sessions.
- Two small sites in dev did not show what prod's sites do. Ford's ad script and the challenge rate on
  the exits both appeared in the first ten minutes of prod. Before promoting a change to how pages are
  read, run it once on a large site through the prod egress, or expect the first prod hour to be the test.
- What a rendered page holds is not only what the site wrote. Third-party scripts edit the DOM, and the
  stored page is the edited one.
- "Retried" has an end. Exit 75 gets three attempts, and on a probe run the third failure suspends the job
  again. The first hour after the promotion showed runs retrying; the jobs were Suspended two to four hours
  later, and nobody looked until ten hours on. After a fix goes to Suspended jobs, read their phase again
  once the retries have had time to run out.
- A fake that accepts anything proves nothing about the library behind it. The wait for the first page
  passed its unit tests and failed its first live run: Playwright sets an attribute on its event
  handlers, and one of them was a built-in method.
