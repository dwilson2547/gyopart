# Prod audi and mini scraped no vehicles for weeks: discovery never finished, and prod ran a stale image

**Date:** 2026-12-01 · **Status:** fixed in prod (image `3e9ee234`, gyopart `f7805fb`); live verification below

## Symptom

Every prod `parts-direct-audi` and `parts-direct-mini` run from 11-17 to 12-01 recorded 0 vehicles, while
their queues held work (pending: audi 880, mini 44). The jobs stayed Healthy because `minItems` is 0.

- Audi started at 13:29 UTC every day and ran about 140 min (11-30 failed after 75 min), all in discovery: on 12-01 it listed 2027 down to 2022
  and part of 2021, 583 vehicles, none new, then stopped at the deadline. A complete pass was never recorded
  (no `audi:discovery` row in `scrape_run`, ever). So it was on the RevolutionParts picker through
  Cloudflare for the whole run, every day, and fetched nothing.
- Mini started at 03:30 UTC every day (22:30 New York, 30 min before the pool window closes), stopped after
  under a minute: `discovery: out of time in 2026; 3 listed`. Its last complete pass was 10-12.

## Cause

1. **Prod ran an image from 10-30.** Prod was pinned to `982d4779`, which used one 30-min estimate
   (`INITIAL_VEHICLE_ESTIMATE_S`) both as discovery's cut-off and as the gate for starting the first vehicle.
   Discovery ran until 30 min were left, then the gate saw less than 30 min and started nothing. Mini had only
   30 min to begin with. Dev had split the two (`DISCOVERY_RESERVE_S`, `MIN_START_S` of 5 min) in the
   `cdefa1a` image of 11-08, but that image was never promoted to prod.
2. **Discovery restarted at the newest year every run.** Only a complete pass was recorded, and Audi's pass
   needs more than a run: 25 s for 2027, 14 min for 2026, 26 to 28 min for each year from 2025 to 2022 (12-01 log),
   8 years against about 2h20m. Each run re-listed the same years and never got further than 2021.
3. **The picker retried Cloudflare's block page.** A non-200 picker response was retried like any error,
   5 times per request, for the rest of the run. A hard block ("Attention Required!") does not clear until
   the proxy rotates. This did not happen on 12-01: its 33 picker 403s were all "Just a moment..."
   challenges, which cleared on retry. Page fetches already stopped on a block (exit 65); the picker did not.

## Fix

- gyopart `48a8757` (dev) / `1659426` (main), update-scraper:
  - `discovery.py`: each finished model year records a `scrape_run` row `<config>:discovery:<year>`; a run
    skips the years recorded since the last complete pass (or within `discovery_interval_days` when there
    is none). The complete-pass row and `due()` are unchanged.
  - `recent_tree_builder.py`: a picker 403 whose body is the block page raises `Browser403Error` without
    retrying; `scraper_v2._discover` turns that (and a 429) into exit 65, "blocked during discovery". The
    job is Degraded and runs again in its next window, the same as for a blocked page fetch. Challenge bodies
    are still retried.
- gyopart `f7805fb` (main) / `c438ac7` (dev): image `3e9ee234`, built from `1659426` in a clean clone,
  pinned in `values-prod.yaml` and `values-dev.yaml`. Prod now also gets `scraping.partImages`, which the
  newer code requires: prod images go to the shared `part-images` bucket instead of imgcache. Prod and dev
  `parts_interchange` schemas were compared first (identical, 106 columns), and the prod
  `part-images-credentials` secret has the keys the chart reads.

## Verification

- Unit tests (`tests/test_batch_fixes.py`): per-year rows, resume, a year cut off mid-way not recorded, a
  pass whose years are all done recorded without touching the site, the picker stopping on a block and
  retrying a challenge, `_discover` exiting 65. The 9 new tests fail on the old code. The suite: 54 passed, 6 skipped
  (the work-queue tests need a database).
- Argo `gyopart` synced `f7805fb`; the prod `parts-direct` Scraper CR has `3e9ee234` and the four
  `PART_IMAGES_*` variables (2026-12-01 16:41 UTC).
- Live runs, prod, 2026-12-01 (run-now, image `3e9ee234`):
  - `parts-direct-mini`, started 17:35 UTC: discovery listed 2027 to 2020 in 4.5 min, a
    `mini:discovery:<year>` row per year, then the complete-pass row (85 vehicles, 0 new). Its picker 403s were
    all challenges and cleared on retry. First vehicle (2024 Cooper Clubman JCW ALL4) written 18:14: car
    49013, 1,662 parts, 319 diagrams, 645 image rows with `saved`, `uploaded` and `content_hash` set, no
    `imgcache_bucket`; two of them checked in the `part-images` bucket from the pod (`stat_object`).
  - `parts-direct-audi`, started 16:43 UTC: starts at 2027 again (no year rows yet); rows for 2027, 2026
    and 2025 by 17:23, 24 challenges and no block in the log by then. Its next scheduled run should resume
    where this one stops, complete the pass and reach the queue: the check that audi is fixed.

## Open

- Mini's scheduled slot is 22:30 New York, 30 min before the window closes, which is exactly
  `DISCOVERY_RESERVE_S`. On the new image it works its queue for about 25 min, but its discovery will not run
  in that slot. It needs an earlier slot, or a run-now when it is due.
- A single model year that takes longer than a run's window would still never finish (none does today).
- GM, Toyota and Volvo are suspended for other reasons. GM's retest started at 16:41 UTC when the digest
  changed; that was not checked for Toyota or Volvo.
