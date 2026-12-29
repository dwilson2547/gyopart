"""Needs a throwaway Postgres with pg_trgm: UPDATER_TEST_DATABASE_URL (schema is created from the 0.3.0 models).

  docker run -d --rm --name updater-test-pg -e POSTGRES_HOST_AUTH_METHOD=trust -p 15499:5432 postgres:16
  docker exec updater-test-pg psql -U postgres -c "create extension pg_trgm"
  UPDATER_TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:15499/postgres pytest tests/test_work_queue.py
"""
import os
import sys
from datetime import datetime, timedelta

import psycopg2
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import work_queue as q  # noqa: E402

URL = os.environ.get("UPDATER_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="UPDATER_TEST_DATABASE_URL not set")


@pytest.fixture
def cur():
    from sqlalchemy import create_engine
    from parts_interchange_common.models import Base
    eng = create_engine(URL.replace("postgresql://", "postgresql+psycopg2://"))
    Base.metadata.drop_all(eng)
    Base.metadata.create_all(eng)
    eng.dispose()
    conn = psycopg2.connect(URL)
    conn.autocommit = True
    c = conn.cursor()
    c.execute("INSERT INTO manufacturer (id, name) VALUES (1, 'Fiat'), (2, 'Toyota')")
    yield c
    conn.close()


def add(cur, model, status, mfr=1, last=None, nxt=None, url="https://x/v", year="2015", car_id=None):
    cur.execute(
        "INSERT INTO scrape_target (manufacturer_id, year, make, model, trim, engine, page_url, status, "
        "last_scraped_at, next_attempt_at, attempts, created_at, car_id) "
        "VALUES (%s,%s,'jeep',%s,'base','v6',%s,%s,%s,%s,0,now(),%s) RETURNING id",
        (mfr, year, model, url, status, last, nxt, car_id),
    )
    return cur.fetchone()[0]


def test_claim_order_pending_then_failed_then_stale(cur):
    now = datetime.utcnow()
    add(cur, "fresh", "done", last=now - timedelta(days=10))
    stale = add(cur, "stale", "done", last=now - timedelta(days=200))
    failed = add(cur, "failed", "failed")
    pending = add(cur, "pending", "pending")
    add(cur, "other-mfr", "pending", mfr=2)
    order = [q.claim_next(cur, 1, 180).id for _ in range(3)]
    assert order == [pending, failed, stale]
    assert q.claim_next(cur, 1, 180) is None  # fresh one isn't due; leased ones are skipped


def test_a_claimed_vehicle_says_what_its_status_was(cur):
    add(cur, "a", "failed")
    add(cur, "b", "pending")
    assert [q.claim_next(cur, 1, 180).status for _ in range(2)] == ["pending", "failed"]


@pytest.mark.parametrize("column", ["trim", "engine"])
@pytest.mark.parametrize("value", [None, ""])
def test_a_row_without_a_trim_or_engine_is_never_claimed_or_used_as_a_reference(cur, column, value):
    # It can't be selected on the site, so it would fail on every claim.
    pending = add(cur, "a", "pending")
    done = add(cur, "b", "done", last=datetime.utcnow(), car_id=car(cur, parts=2))
    cur.execute(f"UPDATE scrape_target SET {column} = %s WHERE id IN (%s, %s)", (value, pending, done))
    assert q.claim_next(cur, 1, 180) is None
    assert q.queue_counts(cur, 1, 180)["pending"] == {"due": 0, "total": 1}
    assert q.reference_vehicles(cur, 1, 0, 3) == []


def test_lease_hides_a_claimed_vehicle_and_release_returns_it(cur):
    t = add(cur, "a", "pending")
    assert q.claim_next(cur, 1, 180).id == t
    assert q.claim_next(cur, 1, 180) is None
    q.release(cur, t)
    assert q.claim_next(cur, 1, 180).id == t


def test_failed_backs_off_and_counts_attempts(cur):
    t = add(cur, "a", "pending")
    q.claim_next(cur, 1, 180)
    q.mark_failed(cur, t, "boom")
    cur.execute("SELECT status, attempts, next_attempt_at > now() AT TIME ZONE 'utc' FROM scrape_target WHERE id=%s", (t,))
    assert cur.fetchone() == ("failed", 1, True)
    assert q.claim_next(cur, 1, 180) is None


def test_no_catalog_is_rechecked_only_after_refresh(cur):
    t = add(cur, "a", "pending")
    q.claim_next(cur, 1, 180)
    q.mark_no_catalog(cur, t)
    assert q.claim_next(cur, 1, 180) is None
    cur.execute("UPDATE scrape_target SET last_scraped_at = now() - interval '181 days' WHERE id=%s", (t,))
    assert q.claim_next(cur, 1, 180).id == t


def test_discovery_inserts_once_and_refreshes_url(cur):
    assert q.upsert_discovered(cur, 1, "2025", "jeep", "wrangler", "x", "y", "https://a") is True
    assert q.upsert_discovered(cur, 1, "2025", "jeep", "wrangler", "x", "y", "https://b") is False
    cur.execute("SELECT count(*), max(page_url) FROM scrape_target")
    assert cur.fetchone() == (1, "https://b")


def test_refresh_off_takes_only_new_and_failed(cur):
    stale = add(cur, "stale", "done", last=None)  # bulk-loaded: never scraped by the updater
    add(cur, "old", "no_catalog", last=datetime.utcnow() - timedelta(days=400))
    pending = add(cur, "pending", "pending", year="2024")  # 2015 is outside the newest years' recheck
    assert q.claim_next(cur, 1, None).id == pending
    assert q.claim_next(cur, 1, None) is None
    counts = q.queue_counts(cur, 1, None)
    assert not q.anything_due(counts)          # → the run exits before opening a browser
    assert q.claim_next(cur, 1, 180).id == stale  # refresh on: the stale one is due again


# ── 2026-12-10: gone vehicles, the newest years' recheck, site-check helpers ─────────────────


def car(cur, parts=0):
    """A car row (lookups and all) with `parts` linked parts; returns its id."""
    cur.execute("INSERT INTO year (name) VALUES ('2027') ON CONFLICT DO NOTHING")
    cur.execute("SELECT id FROM year WHERE name = '2027'")
    year_id = cur.fetchone()[0]
    cur.execute("SELECT count(*) FROM make")
    n = cur.fetchone()[0]
    cur.execute("INSERT INTO make (name, select_value) VALUES (%s, %s) RETURNING id", (f"Make {n}", f"make-{n}"))
    make_id = cur.fetchone()[0]
    cur.execute("INSERT INTO model (name, select_value, make_id) VALUES ('M', %s, %s) RETURNING id",
                (f"m{make_id}", make_id))
    model_id = cur.fetchone()[0]
    cur.execute("INSERT INTO car (year_id, make_id, model_id, manufacturer_id) VALUES (%s,%s,%s,1) RETURNING id",
                (year_id, make_id, model_id))
    car_id = cur.fetchone()[0]
    for i in range(parts):
        cur.execute("INSERT INTO part (part_number, manufacturer_id, title) VALUES (%s, 1, 't') RETURNING id",
                    (f"P{car_id}-{i}",))
        cur.execute("INSERT INTO car_parts (car_id, part_id) VALUES (%s, %s)", (car_id, cur.fetchone()[0]))
    return car_id


def status_of(cur, tid):
    cur.execute("SELECT status FROM scrape_target WHERE id = %s", (tid,))
    return cur.fetchone()[0]


def test_gone_is_never_claimed_and_discovery_listing_it_reopens_it(cur):
    t = add(cur, "wrangler", "pending", year="2025")
    q.claim_next(cur, 1, None)
    q.mark_gone(cur, t, "VehicleGone: redirected to its model page")
    assert status_of(cur, t) == "gone"
    assert q.claim_next(cur, 1, 180) is None  # not even with refresh on
    assert not q.anything_due(q.queue_counts(cur, 1, 180))
    cur.execute("SELECT year, make, model, trim, engine FROM scrape_target WHERE id = %s", (t,))
    y, mk, md, tr, en = cur.fetchone()
    assert q.upsert_discovered(cur, 1, y, mk, md, tr, en, "https://x/v2") is False
    assert status_of(cur, t) == "pending"
    assert q.claim_next(cur, 1, None).id == t


def test_discovery_leaves_other_statuses_alone(cur):
    t = add(cur, "wrangler", "no_catalog", year="2025", last=datetime.utcnow())
    q.upsert_discovered(cur, 1, "2025", "jeep", "wrangler", "base", "v6", "https://x/v2")
    assert status_of(cur, t) == "no_catalog"


def test_newest_years_empty_vehicles_are_rechecked_after_the_interval_with_refresh_off(cur):
    now = datetime.utcnow()
    nocat_recent = add(cur, "a", "no_catalog", year="2026", last=now - timedelta(days=31))
    add(cur, "b", "no_catalog", year="2026", last=now - timedelta(days=10))        # looked at lately
    add(cur, "c", "no_catalog", year="2025", last=now - timedelta(days=400))       # outside 2026-2027
    empty_car = add(cur, "d", "done", year="2027", last=now - timedelta(days=40), car_id=car(cur, parts=0))
    add(cur, "e", "done", year="2027", last=now - timedelta(days=40), car_id=car(cur, parts=3))  # has parts
    failed = add(cur, "f", "failed", year="2020")
    order = [q.claim_next(cur, 1, None).id for _ in range(3)]
    assert order[0] == failed  # failed before rechecks
    assert sorted(order[1:]) == sorted([nocat_recent, empty_car])
    assert q.claim_next(cur, 1, None) is None


def test_recheck_can_be_turned_off(cur):
    add(cur, "a", "no_catalog", year="2026", last=datetime.utcnow() - timedelta(days=31))
    assert q.claim_next(cur, 1, None, recheck_days=None) is None
    assert q.claim_next(cur, 1, None, recheck_years=0) is None
    assert not q.anything_due(q.queue_counts(cur, 1, None, None, 2))
    assert q.anything_due(q.queue_counts(cur, 1, None))


def test_newest_year_ignores_odd_years(cur):
    add(cur, "a", "pending", year="2026")
    add(cur, "b", "pending", year="unknown")
    assert q.newest_year(cur, 1) == 2026
    assert q.newest_year(cur, 2) is None


def test_reopen_puts_rows_back_to_pending(cur):
    a = add(cur, "a", "gone")
    b = add(cur, "b", "no_catalog", last=datetime.utcnow())
    q.reopen(cur, [a, b])
    assert status_of(cur, a) == status_of(cur, b) == "pending"
    q.reopen(cur, [])  # nothing to do


def test_reference_vehicles_are_the_latest_with_parts_one_per_model(cur):
    now = datetime.utcnow()
    add(cur, "old", "done", last=now - timedelta(days=9), car_id=car(cur, parts=2), url="https://x/old")
    add(cur, "empty", "done", last=now, car_id=car(cur, parts=0), url="https://x/empty")
    latest = add(cur, "new", "done", last=now - timedelta(days=1), car_id=car(cur, parts=2), url="https://x/new")
    add(cur, "new", "done", last=now - timedelta(days=2), car_id=car(cur, parts=2), url="https://x/new-2016",
        year="2016")  # same model: only its latest counts
    add(cur, "other", "done", mfr=2, last=now, car_id=car(cur, parts=2), url="https://x/other-mfr")
    def refs(mfr=1, **kw):  # what the site check needs to select each: the vehicle, not a URL
        return [(t.year, t.make, t.model, t.trim, t.engine) for t in q.reference_vehicles(cur, mfr, **kw)]
    new, new_2016, old = [(y, "jeep", m, "base", "v6") for y, m in (("2015", "new"), ("2016", "new"), ("2015", "old"))]
    assert refs(exclude_id=0) == [new, old]
    assert refs(exclude_id=latest) == [new_2016, old]
    assert refs(exclude_id=0, limit=1) == [new]
    assert refs(mfr=3, exclude_id=0) == []
    assert q.reference_vehicles(cur, 1, exclude_id=0)[0].id == latest
