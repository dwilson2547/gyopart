# Junkyard scrapers: a silent zero, a stale crawl delay and two site moves

**Date:** 2026-12-09 · **Status:** arizona, speedway, las-parts and stricker fixed in gyopart `1e4c64c`
(proven in dev 2026-12-10); ryans-pic-a-part parked

## Symptom

On 2026-12-09, four prod yard jobs were down and one looked healthy but wasn't:

| Job | State | Since |
|---|---|---|
| `stricker-auto-parts` | Suspended, never succeeded in prod | 2026-10-22 |
| `ryans-pic-a-part` | Suspended, `No vehicles collected` | 2026-11-06 |
| `arizona-auto-parts` | Degraded, `0 vehicles parsed — possible layout change` | 2026-12-07 |
| `speedway-ap` | **Healthy**, 0 items on each of its last 5 runs | ~2026-11-03 |

## Causes

**speedway-ap — silent zero.** The incremental run reads `/latest-arrivals/` (60 cards, newest first)
and stopped at the first VIN it already held. The yard entered one car (a 2017 Chevrolet Express) with
purchase date 2027-05-01, so it sorted to the top. It was known, so every run stopped on card 1 and
reported 0 new. The real arrivals below it were never read. Health checks are off for incremental
jobs (`minItems: 0, maxDropPct: 100`), because 0 new is normal for them, so nothing flagged it.
stricker and las-parts had the same code (and arizona did, before its rewrite).

**stricker-auto-parts — stale 60 s crawl delay.** robots.txt sets `Crawl-delay: 60` for GPTBot and
other AI bots only; `*` has none. Before scrape-stack `98c0ced` (2026-10-23), request-auth took a
Crawl-delay from any group, so prod paced the site at one request per 60 s. The site closes a
kept-alive connection after about 60 s idle, so the next request on the pooled connection failed:
`ConnectionError: RemoteDisconnected('Remote end closed connection without response')`. Three
attempts on 2026-10-22 failed this way, and the job suspended a day before the parser fix. The
stored 60 000 ms stayed: request-auth re-reads robots.txt only when a server process first sees a
domain, and nothing has asked for this one since.

**arizona-auto-parts — site moved to Shopify** (~2026-12-07). `/parts/makes/` and `/latest-arrivals/`
are gone. Recent arrivals are now at `/blogs/latest-arrivals` (24 cards a page, 5 pages). The yard's
full stock can no longer be listed: `/products.json` (the parts catalogue) answered 429 at recon.

**ryans-pic-a-part — feed moved.** The old app.autorecycler.io elasticsearch feed is gone. The yard is
now on `ario.autorecycler.io/yard/…`: a Supabase-backed app behind a Vercel bot checkpoint. Its
robots.txt disallows `/yard/` for every user agent.

## Fix

- Latest-arrivals runs (speedway, stricker, las-parts) skip known cards instead of stopping at the
  first one. They fall back to a full crawl when none of the page's 10 oldest cards is known: then the
  page doesn't reach back to what we hold, and arrivals may have dropped off it.
- arizona rewritten to read every `/blogs/latest-arrivals` page. Runs are additive (nothing
  deactivated), because the listing shows only recent arrivals.
- ryans parked (robots.txt). Prod job left suspended.
- stricker needs no code change for the pacing: on its next prod run, request-auth re-reads robots.txt
  and drops to the 5 s default.

## Verified

- Offline: the new latest-arrivals logic against the cached 2026-12-08 speedway page (known top card
  plus known older cards: 39 new, incremental; only the top card known: full crawl).
- Dev, 2026-12-10: arizona read 5 pages and stored 103 vehicles. las-parts finished a full crawl (373
  pages, 15 min: 3,514 vehicles, 359 new, 471 deactivated). speedway also fell back to
  full crawls (the dev DB was 57 days stale) and parsed vehicles.
- Dev request-auth defaults to 1 s per request, not prod's 5 s. stricker got a 429 after 8 requests at
  1 s, so its dev domain was set to `base_delay_ms=5000` before re-running. At 5 s it ran three
  minutes (00:33–00:36 UTC) and parsed vehicles. Then the operator's image retest started the prod job
  at 00:35, not in the next pool window, and both runs got 429 at 00:36: two crawlers on one IP. The
  prod run's first request still waited the stale 60 s; the following ones were 5 s apart. stricker is
  suspended again, and still unproven in prod.

## Lessons

- An incremental scraper whose health checks are off needs its own guard: here, the overlap check
  that falls back to a full crawl. A run that stops on the first known record trusts the site's sort
  order, and the yard types that order in by hand.
- After a request-auth parsing fix, stored values from the old parser stay until the domain is next
  requested. A suspended job never requests it.
