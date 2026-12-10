"""A value longer than its column, or a price that isn't a number, must not fail the car's write: the same
part sits on every trim of a model, so it would fail them all on every retry. Needs the throwaway Postgres
described in test_work_queue.py (UPDATER_TEST_DATABASE_URL)."""
import os
import sys

import psycopg2
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from writer import IMAGE_NAME_MAX, PART_NUMBER_MAX, ScrapedVehicle, Target, write_vehicle  # noqa: E402

URL = os.environ.get("UPDATER_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="UPDATER_TEST_DATABASE_URL not set")


# The repo's schema package, not the 0.3.0 release requirements.txt pins: the writer sets image.content_hash
# (migration 0003), which 0.3.0's models predate.
SCHEMA_SRC = os.path.join(os.path.dirname(__file__), "..", "..", "..")


@pytest.fixture
def conn():
    from sqlalchemy import create_engine
    sys.path.insert(0, SCHEMA_SRC)
    sys.modules.pop("parts_interchange_common.models", None)
    sys.modules.pop("parts_interchange_common", None)
    from parts_interchange_common.models import Base
    eng = create_engine(URL.replace("postgresql://", "postgresql+psycopg2://"))
    Base.metadata.drop_all(eng)
    Base.metadata.create_all(eng)
    eng.dispose()
    c = psycopg2.connect(URL)
    with c.cursor() as cur:
        cur.execute("INSERT INTO manufacturer (id, name) VALUES (1, 'GM')")
        cur.execute("INSERT INTO year (name) VALUES ('2026')")
        cur.execute("INSERT INTO make (name, select_value) VALUES ('Chevrolet', 'chevrolet') RETURNING id")
        cur.execute("INSERT INTO model (name, select_value, make_id) VALUES ('Tahoe', 'tahoe', %s)", (cur.fetchone()[0],))
        cur.execute("INSERT INTO scrape_target (id, manufacturer_id, year, make, model, page_url, status, attempts, "
                    "created_at) VALUES (1, 1, '2026', 'chevrolet', 'tahoe', 'https://x/v', 'pending', 0, now())")
    c.commit()
    yield c
    c.close()


def test_over_long_values_are_cut_or_dropped_and_the_car_is_written(conn):
    long_name = "d" * (IMAGE_NAME_MAX + 50) + ".png"
    long_pn = "9" * (PART_NUMBER_MAX + 50)
    v = ScrapedVehicle(
        diagrams=[{"diagrams": [{"img": long_name, "category_link": "https://x/v/engine--block",
                                 "base_car_url": "https://x/v", "parts": {"1": ["A-1", long_pn]}}]}],
        part_numbers=["A-1", long_pn],
        parts={"A-1": {"url": "https://x/oem-parts/" + "a" * 600, "title": "Block - A-1 - x", "msrp": "$1,234.50",
                       "images": [{"main": {"url": "https://cdn/p.png"}, "caption": "c" * 600}]},
               long_pn: {"url": "https://x/oem-parts/long", "title": "t"}},
        images={long_name: {"url": "https://cdn/" + long_name}, "p.png": {"url": "https://cdn/p.png", "alt": "a" * 600}},
    )
    ws = write_vehicle(conn, "gm", Target(1, 1, "2026", "chevrolet", "tahoe", None, None, "https://x/v"), v)
    conn.commit()
    assert ws.car_parts == 1 and ws.diagrams == 1
    with conn.cursor() as cur:
        cur.execute("SELECT length(url), msrp FROM part WHERE part_number = 'A-1'")
        assert cur.fetchone() == (500, 1234.5)
        cur.execute("SELECT name, length(alt_text) FROM image")
        assert cur.fetchall() == [("p.png", 500)]  # the over-long name is left out, not the car
        cur.execute("SELECT length(part_image_text) FROM part_images")
        assert cur.fetchone() == (500,)
        cur.execute("SELECT status FROM scrape_target WHERE id = 1")
        assert cur.fetchone() == ("done",)
