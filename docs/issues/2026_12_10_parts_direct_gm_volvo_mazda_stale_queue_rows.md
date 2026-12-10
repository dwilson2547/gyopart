# parts-direct gm, volvo and mazda: stale queue rows and dead links ended every run

**Date:** 2026-12-10 · **Status:** fixed in gyopart `597dc2f` + `ce304b4` (dev image `6c9ae66fe0e6`);
prod retest pending

## Symptom

Three prod parts-direct jobs were Suspended, each stopping within minutes of starting:

| Job | Last success | Suspended | Stop |
|---|---|---|---|
| `parts-direct-gm` | 2026-11-11 | 2026-12-01 | DataError (65): "5 vehicles failed in a row; last: page not found: …/electrical--fuse-relay" |
| `parts-direct-volvo` | 2026-11-02 | 2026-12-01 | DataError (65): "5 vehicles failed in a row; last: redirected to …/v-2023-volvo-xc40-recharge" |
| `parts-direct-mazda` | 2026-11-30 | 2026-12-03 | TempFail (75): "site unavailable: Just a moment... www.mazdapartsdirect.com" |

## Root cause

All three are the same shape: the work queue (`scrape_target`) held rows the site no longer serves, and
one bad row (mazda) or five in a row (gm, volvo) stopped the whole run before anything good came up.

- **gm: dead category links.** 2026 Silverado 1500 trims list categories that answer "Page Not Found":
  `electrical--fuse-relay` (next to the working `electrical--fuse-and-relay`),
  `automatic-transaxle--case-related-parts`, `body--glass-side-door`. A failed category page failed the
  whole vehicle, after ~17 min of fetching its other categories, and the queue claims the newest year
  first, so five Silverados in a row ended every run.
- **volvo: renamed engine slugs.** The site renamed its 2023 slugs (`…--2-0l-l4-mild-hybrid-ev-gas-mhev`
  became `…--2-0l-l4-electric-gas`). Discovery queued the new URLs, but the old rows stayed in the queue
  and redirect to the year's model page (`/v-2023-volvo-xc40`). Five of those ended
  every run as `VehicleMoved`.
- **mazda: rows on the old domain.** The config moved from `www.mazdapartsdirect.com` (its Cloudflare
  challenge never clears from the VPN) to `www.mazdapartdirect.com` on 2026-10-16. Discovery rewrites
  `page_url` only for vehicles the new store lists. Vehicle 31946 (2024 MX-30 EV base) isn't listed, so
  its row kept the old domain, and every run since 2026-12-01 claimed it first, hit the challenge and
  stopped as "site unavailable". Its URL on the new store redirects to the model's year picker
  (`/v-mazda-mx-30-ev`).

Discovery rewriting only the vehicles a site still lists is why this recurs: every site move or slug
rename leaves rows behind.

## Fix

In `parts-interchange/parts-direct/update-scraper/scraper_v2.py`:

- A category page that answers 404 / "Page Not Found" is skipped; more than 10% of a vehicle's
  categories dead still fails the vehicle (`MAX_DEAD_CATEGORY_SHARE`).
- A vehicle whose page is gone (404 / "Page Not Found", or a redirect to its own model page in either
  form) raises `VehicleGone`: still `failed`, but counted on its own 25-in-a-row streak
  (`MAX_CONSECUTIVE_GONE`, `FailureStreaks`) instead of the 5-in-a-row one.
- A queue row on another host is fetched on the config's host, and the car is written with that URL.

Tests: `update-scraper/tests/test_dead_links.py`. Design: `update-scraper/docs/design-v2.md` §3.4, §3.6.

## Verification

- Dev (`parts-direct-mazda`, 2026-12-10): ⚠ in progress. Dev's queues have none of these rows: gm and
  volvo are all `done`, and mazda's 845 old-domain rows are `done` with refresh off. The dev run proves
  only that the image runs; the failing paths are proven by the prod retests.
- Prod retest of gm, volvo and mazda: ⚠ pending.

## Lessons

- A stop rule counting "N failures in a row" needs to know what a failure is: a row the site dropped
  is queue debris, not a sign the site is down.
- An image change retests every Suspended job of that Scraper at once. Don't run the same site in dev
  while promoting: dev and prod parts-direct jobs go out through the same VPN proxy
  (`nordvpn-proxy-entrypoint`).
