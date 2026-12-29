"""scrape_target as a work queue (design-v2 §3.3).

Claim order for one manufacturer:
  1. pending (never scraped, or reset after an outage)
  2. failed whose backoff has passed
  3. recheck: the site's newest `recheck_years` model years, where catalogues fill in over months (user,
     2026-12-10): no_catalog rows, and done rows whose car has no parts, last scraped more than
     `recheck_days` ago. Runs with refresh off too.
  4. done / no_catalog last scraped more than `refresh_after_days` ago (NULL = unknown = oldest);
     refresh_after_days=None turns refresh off (off for every site since 2026-12-10: fill the dataset,
     don't re-scrape what we have)
`gone` rows (the site's picker no longer lists the vehicle) are never claimed; discovery listing the
same vehicle again puts it back to pending (upsert_discovered).
A vehicle is addressed by its year, make, model, trim and engine (storefront.py); page_url is its model
year's page on the site, kept for the car row and for reading the queue, not for scraping. A row without a
trim or engine can't be selected on the site and is never claimed (none in prod or dev, 2026-12-29).
A claim leases the row (next_attempt_at = now + LEASE) under FOR UPDATE SKIP LOCKED, so concurrent runs
for the same manufacturer never take the same vehicle, and no transaction stays open during a crawl.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Optional

from writer import Target

LEASE = timedelta(hours=12)  # longer than the slowest vehicle crawl
FAILED_BACKOFF = [timedelta(hours=6), timedelta(days=1), timedelta(days=3), timedelta(days=7)]
RECHECK_DAYS = 30
RECHECK_YEARS = 2

# A 4-digit model year as an int, else NULL. CASE, not `year ~ … AND year::int`: Postgres doesn't
# promise to evaluate AND left to right, and one odd year would fail the cast for the whole query.
_YEAR = "CASE WHEN {a}year ~ '^[0-9]{{4}}$' THEN {a}year::int END"

# Due for a recheck: empty, in the newest model years, and not looked at for recheck_days.
_RECHECK = f"""(%(recheck)s
    AND st.last_scraped_at < (now() AT TIME ZONE 'utc') - make_interval(days => %(recheck_days)s)
    AND {_YEAR.format(a="st.")} > (SELECT max({_YEAR.format(a="")}) FROM scrape_target
                                   WHERE manufacturer_id = %(m)s) - %(recheck_years)s
    AND (st.status = 'no_catalog'
         OR (st.status = 'done' AND st.car_id IS NOT NULL
             AND NOT EXISTS (SELECT 1 FROM car_parts cp WHERE cp.car_id = st.car_id))))"""

# Claimable now: not leased by another run, and pending, failed past its backoff, due a recheck, or (refresh
# on) stale. claim_next and queue_counts share it, so "anything due?" and "what's next?" never disagree.
_DUE = f"""st.trim <> '' AND st.engine <> ''
    AND (st.next_attempt_at IS NULL OR st.next_attempt_at <= now() AT TIME ZONE 'utc')
    AND (st.status IN ('pending', 'failed')
         OR {_RECHECK}
         OR (%(refresh)s AND st.status IN ('done', 'no_catalog')
             AND (st.last_scraped_at IS NULL
                  OR st.last_scraped_at < (now() AT TIME ZONE 'utc') - make_interval(days => %(r)s))))"""


def _params(mfr_id: int, refresh_after_days: Optional[int], recheck_days: Optional[int],
            recheck_years: int) -> dict:
    return {"m": mfr_id, "r": refresh_after_days or 0, "refresh": refresh_after_days is not None,
            "recheck": bool(recheck_days) and recheck_years > 0, "recheck_days": recheck_days or 0,
            "recheck_years": recheck_years}


def manufacturer_id(cur, config_name: str) -> int:
    cur.execute("SELECT id FROM manufacturer WHERE lower(name) = %s", (config_name.lower(),))
    row = cur.fetchone()
    if not row:
        raise LookupError(f"no manufacturer named {config_name!r}")
    return row[0]


def claim_next(cur, mfr_id: int, refresh_after_days: Optional[int], lease: timedelta = LEASE,
               recheck_days: Optional[int] = RECHECK_DAYS, recheck_years: int = RECHECK_YEARS) -> Optional[Target]:
    """Lease the next due vehicle and return it. The caller commits right away; the crawl runs outside
    any transaction, and the lease (next_attempt_at) keeps other runs off it until it expires — so a run
    that dies mid-vehicle just lets the lease lapse."""
    cur.execute(
        f"""
        UPDATE scrape_target SET next_attempt_at = (now() AT TIME ZONE 'utc') + %(lease)s
        WHERE id = (
            SELECT st.id FROM scrape_target st
            WHERE st.manufacturer_id = %(m)s AND {_DUE}
            ORDER BY CASE WHEN st.status = 'pending' THEN 0 WHEN st.status = 'failed' THEN 1
                          WHEN {_RECHECK} THEN 2 ELSE 3 END,
                     st.last_scraped_at NULLS FIRST, st.year DESC, st.id
            LIMIT 1
            FOR UPDATE SKIP LOCKED
        )
        RETURNING id, manufacturer_id, year, make, model, trim, engine, page_url, status
        """,
        {**_params(mfr_id, refresh_after_days, recheck_days, recheck_years), "lease": lease},
    )
    row = cur.fetchone()
    return Target(*row) if row else None


def release(cur, target_id: int) -> None:
    """Give a leased vehicle back untouched (run stopping on an outage before scraping it)."""
    cur.execute("UPDATE scrape_target SET next_attempt_at = NULL WHERE id = %s", (target_id,))


def queue_counts(cur, mfr_id: int, refresh_after_days: Optional[int],
                 recheck_days: Optional[int] = RECHECK_DAYS, recheck_years: int = RECHECK_YEARS) -> dict:
    cur.execute(
        f"""
        SELECT st.status, count(*) FILTER (WHERE {_DUE}) AS due, count(*)
        FROM scrape_target st WHERE st.manufacturer_id = %(m)s GROUP BY st.status
        """,
        _params(mfr_id, refresh_after_days, recheck_days, recheck_years),
    )
    return {status: {"due": due, "total": total} for status, due, total in cur.fetchall()}


def newest_year(cur, mfr_id: int) -> Optional[int]:
    """The newest model year queued for this manufacturer: where the recheck window ends."""
    cur.execute(f"SELECT max({_YEAR.format(a='')}) FROM scrape_target WHERE manufacturer_id = %s", (mfr_id,))
    row = cur.fetchone()
    return row[0] if row else None


def anything_due(counts: dict) -> bool:
    return any(c["due"] for c in counts.values())


def mark_no_catalog(cur, target_id: int) -> None:
    """A real page with no categories: nothing to sell for this vehicle. Read again on refresh, and in the
    newest model years every RECHECK_DAYS even with refresh off (_RECHECK)."""
    cur.execute(
        "UPDATE scrape_target SET status = 'no_catalog', last_scraped_at = now() AT TIME ZONE 'utc', "
        "attempts = 0, last_error = NULL, next_attempt_at = NULL WHERE id = %s",
        (target_id,),
    )


def mark_gone(cur, target_id: int, reason: str) -> None:
    """The site's picker no longer lists this vehicle (stale slugs after a rename, Volvo 2023 / Mercedes /
    Subaru). Never claimed again; until 2026-12-10 these were `failed` and came back every 7 days, back to
    back, until a streak of them stopped the run. Discovery listing the vehicle again reopens it."""
    cur.execute(
        "UPDATE scrape_target SET status = 'gone', last_scraped_at = now() AT TIME ZONE 'utc', attempts = 0, "
        "last_error = %s, next_attempt_at = NULL WHERE id = %s",
        (reason[:1000], target_id),
    )


def reopen(cur, target_ids: list[int]) -> None:
    """Put rows back to pending: the ones a run recorded as failed, gone or empty before a site check
    showed the site itself had changed, so they weren't the rows' fault. Claimable at once: a failed
    row's backoff goes too."""
    if target_ids:
        cur.execute("UPDATE scrape_target SET status = 'pending', next_attempt_at = NULL WHERE id = ANY(%s)",
                    (list(target_ids),))


def reference_vehicles(cur, mfr_id: int, exclude_id: int, limit: int = 3) -> list[Target]:
    """The most recently scraped vehicles that have parts (not exclude_id), one per model: what a site
    check reads to tell a changed site from bad rows. More than one, so that a single renamed reference
    doesn't read as a changed site."""
    cur.execute(
        """
        SELECT id, manufacturer_id, year, make, model, trim, engine, page_url FROM (
            SELECT DISTINCT ON (st.model) st.*
            FROM scrape_target st
            WHERE st.manufacturer_id = %s AND st.status = 'done' AND st.id <> %s
              AND st.trim <> '' AND st.engine <> ''
              AND st.car_id IS NOT NULL AND EXISTS (SELECT 1 FROM car_parts cp WHERE cp.car_id = st.car_id)
            ORDER BY st.model, st.last_scraped_at DESC NULLS LAST, st.id DESC
        ) latest_per_model
        ORDER BY last_scraped_at DESC NULLS LAST, id DESC
        LIMIT %s
        """,
        (mfr_id, exclude_id, limit),
    )
    return [Target(*row) for row in cur.fetchall()]


def mark_failed(cur, target_id: int, error: str) -> None:
    cur.execute("SELECT attempts FROM scrape_target WHERE id = %s", (target_id,))
    attempts = (cur.fetchone() or [0])[0] + 1
    backoff = FAILED_BACKOFF[min(attempts, len(FAILED_BACKOFF)) - 1]
    cur.execute(
        "UPDATE scrape_target SET status = 'failed', attempts = %s, last_error = %s, "
        "next_attempt_at = (now() AT TIME ZONE 'utc') + %s WHERE id = %s",
        (attempts, error[:1000], backoff, target_id),
    )


def upsert_discovered(cur, mfr_id: int, year: str, make: str, model: str, trim: Optional[str],
                      engine: Optional[str], page_url: str) -> bool:
    """Queue a vehicle found by discovery. True if new. Known vehicles get their URL refreshed, and a
    `gone` one is pending again: the site lists it, so it can be selected."""
    cur.execute(
        """
        INSERT INTO scrape_target (manufacturer_id, year, make, model, trim, engine, page_url, status,
                                   attempts, created_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, 'pending', 0, now() AT TIME ZONE 'utc')
        ON CONFLICT ON CONSTRAINT uq_scrape_target_vehicle DO UPDATE SET
          page_url = EXCLUDED.page_url,
          status = CASE WHEN scrape_target.status = 'gone' THEN 'pending' ELSE scrape_target.status END,
          next_attempt_at = CASE WHEN scrape_target.status = 'gone' THEN NULL
                                 ELSE scrape_target.next_attempt_at END
        RETURNING (xmax = 0)
        """,
        (mfr_id, year, make, model, trim, engine, page_url),
    )
    return cur.fetchone()[0]
