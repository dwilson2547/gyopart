# parts-direct gm, volvo and mazda: stale queue rows and dead links ended every run

**Date:** 2026-12-10 · **Status:** fixed in gyopart `597dc2f` + `ce304b4` (prod image `6c9ae66fe0e6`, main
`e053a08`); proven in prod on all three sites 2026-12-10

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

- Dev (`parts-direct-mazda`, 2026-12-10): dev's queues have none of these rows (gm and volvo all `done`,
  mazda's 845 old-domain rows `done` with refresh off), so the dev run proved only that the image runs.
- Prod, gm (run `20261210024619`): four 2026 Silverado 1500 trims written (cars 49505, 49509, 49510,
  49511), skipping 1–6 dead category links each (`electrical--fuse-relay` on all four); stopped at the
  deadline with 0 failed. Job back to Healthy.
- Prod, volvo (run `20261210040211`): 17 stale 2023 rows ended as `VehicleGone` ("redirected to its model
  page `/v-2023-volvo-xc60`" etc.) without stopping the run, then 2023 C40 Recharge written (car 49512).
- Prod, mazda (run `20261210040008`): vehicle 31946 fetched on the new host ("queued on another domain;
  using https://www.mazdapartdirect.com/…"), ended as `VehicleGone` (redirect to `/v-mazda-mx-30-ev`), and
  the run went on to the 2024 Mazda 3.

## Follow-up: stale slugs filed as "no catalogue" (found 2026-12-10)

A stale trim/engine slug doesn't always redirect: some sites serve the model's "Trims & Engines" picker
at the vehicle's own URL, with `link[rel=canonical]` pointing at the model page (✅ Subaru
`/v-2023-subaru-solterra--limited--battery-ev-ev-bev`, Infiniti 2022 Q50, read from webcache). That page
has no category list, so the updater recorded it as `no_catalog`, which with refresh off is final. A
real vehicle with nothing to sell keeps its category sidebar (accessories only) and has no canonical link
(✅ GM 2027 Enclave Avenir). The updater now tells the three apart (`_no_categories`: trims page → gone,
sidebar → no catalogue, neither → unrecognised page, a failure), and rows that redirect or 404 are a
final `gone` status that discovery reopens if it lists the vehicle again. Existing misfiled rows of older
years are left alone: discovery queued each new slug as its own row; misfiled rows in the newest two model
years are read again by the 30-day recheck. Commits `f45654c`, `ee1d9b6` (dev branch); design §3.4, §3.6.

## Lessons

- A stop rule counting "N failures in a row" needs to know what a failure is: a row the site dropped
  is queue debris, not a sign the site is down.
- An image change retests every Suspended job of that Scraper at once. Don't run the same site in dev
  while promoting: dev and prod parts-direct jobs go out through the same VPN proxy
  (`nordvpn-proxy-entrypoint`).
