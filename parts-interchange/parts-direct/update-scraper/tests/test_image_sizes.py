"""Only a part image's largest size is downloaded (design-v2 §3.8b). The preview and thumb are still recorded,
by URL, with no bucket_path: gyopart-api reads a part's pictures as large → medium → small rows in id order,
and the sizes' file names are unrelated hashes, so the smaller URLs can't be derived from the main one.

The database tests need the throwaway Postgres described in test_work_queue.py (UPDATER_TEST_DATABASE_URL)."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("WEBCACHE_URL", "http://unused")
os.environ.setdefault("IMGCACHE_URL", "http://unused")
os.environ.setdefault("REQUEST_AUTH_URL", "unused:9000")
from scraper_v2 import part_image_urls, record_image  # noqa: E402
from writer import ScrapedVehicle, Target, write_vehicle  # noqa: E402

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


class FakeQueue:
    def __init__(self):
        self.submitted: list[tuple[str, str]] = []

    def submit(self, name, url):
        self.submitted.append((name, url))


def _parsed_2026_part_page():
    from bootstrap import ensure_singlethreaded_src_path
    ensure_singlethreaded_src_path()
    from utils.CachedParser import CachedParser
    from utils.Constants import PageType
    with open(os.path.join(FIXTURES, "part_page_2026.html")) as f:
        return CachedParser("https://www.moparpartsproonline.com").parse_cached_page(f.read(), PageType.PART)


def test_a_real_part_page_keeps_main_only_in_main_preview_thumb_order():
    data = _parsed_2026_part_page()
    got = part_image_urls(data)
    assert len(got) == 3 * len(data["images"]) == 24
    assert [keep for _, keep in got] == [True, False, False] * 8
    first = data["images"][0]
    assert [u for u, _ in got[:3]] == [first["main"]["url"], first["preview"]["url"], first["thumb"]["url"]]


def test_entries_that_are_not_dicts_or_lack_a_size_are_skipped():
    data = {"images": ["odd", {"main": "also odd"}, {"preview": {"url": "//cdn/p.webp"}}, {"main": {"url": ""}}]}
    assert part_image_urls(data) == [("//cdn/p.webp", False)]
    assert part_image_urls({}) == [] and part_image_urls({"images": None}) == []


def test_only_kept_images_are_downloaded_and_all_are_recorded_in_order():
    images, q = {}, FakeQueue()
    for url, keep in [("//cdn/m.webp", True), ("//cdn/p.webp", False), ("https://cdn/t.webp", False)]:
        record_image(images, q, url, url.split("/")[-1], None, keep)
    assert list(images) == ["m.webp", "p.webp", "t.webp"]  # id order gyopart-api groups by
    assert q.submitted == [("m.webp", "https://cdn/m.webp")]
    assert [images[n]["keep"] for n in images] == [True, False, False]
    assert images["p.webp"]["url"] == "https://cdn/p.webp" and images["t.webp"]["url"] == "https://cdn/t.webp"


def test_a_name_seen_unkept_then_kept_is_downloaded_once():
    images, q = {}, FakeQueue()
    record_image(images, q, "//cdn/x.webp", "x.webp", None, False)
    record_image(images, q, "//cdn/x.webp", "x.webp", "alt", True)
    record_image(images, q, "//cdn/x.webp", "x.webp", None, True)
    assert q.submitted == [("x.webp", "https://cdn/x.webp")] and images["x.webp"]["keep"] is True


def test_a_kept_name_seen_again_unkept_stays_kept():
    images, q = {}, FakeQueue()
    record_image(images, q, "//cdn/x.webp", "x.webp", "first", True)
    record_image(images, q, "//cdn/x.webp", "x.webp", "second", False)
    assert images["x.webp"] == {"url": "https://cdn/x.webp", "alt": "first", "saved": False, "keep": True}
    assert len(q.submitted) == 1


def test_an_empty_name_is_ignored():
    images, q = {}, FakeQueue()
    record_image(images, q, "//cdn/", "", None, True)
    assert images == {} and q.submitted == []


# ── written rows (Postgres) ────────────────────────────────────────────────────────────────────────

URL = os.environ.get("UPDATER_TEST_DATABASE_URL")
db = pytest.mark.skipif(not URL, reason="UPDATER_TEST_DATABASE_URL not set")

if URL:
    from test_writer_limits import conn  # noqa: E402,F401 — the schema + one queued vehicle


def _vehicle():
    sizes = {"main": {"url": "https://cdn/m.webp"}, "preview": {"url": "https://cdn/p.webp"},
             "thumb": {"url": "https://cdn/t.webp"}, "caption": None}
    return ScrapedVehicle(
        diagrams=[{"diagrams": [{"img": "d.png", "category_link": "https://x/v/engine--block",
                                 "base_car_url": "https://x/v", "parts": {"1": ["A-1"]}}]}],
        part_numbers=["A-1"],
        parts={"A-1": {"url": "https://x/oem-parts/a-1", "title": "Block", "images": [sizes]}},
        images={"d.png": {"url": "https://cdn/d.png", "saved": True, "uploaded": True, "keep": True},
                "m.webp": {"url": "https://cdn/m.webp", "saved": True, "uploaded": True, "content_hash": "h",
                           "keep": True},
                "p.webp": {"url": "https://cdn/p.webp", "saved": False, "uploaded": False, "keep": False},
                "t.webp": {"url": "https://cdn/t.webp", "saved": False, "uploaded": False, "keep": False}},
    )


def _rows(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT name, bucket_path, url, saved, uploaded FROM image ORDER BY id")
        return cur.fetchall()


@db
def test_unkept_sizes_are_written_without_a_bucket_path_and_still_linked(conn):  # noqa: F811
    write_vehicle(conn, "gm", Target(1, 1, "2026", "chevrolet", "tahoe", None, None, "https://x/v"), _vehicle())
    conn.commit()
    assert _rows(conn) == [
        ("d.png", "gm/images/d.png", "https://cdn/d.png", True, True),
        ("m.webp", "gm/images/m.webp", "https://cdn/m.webp", True, True),
        ("p.webp", None, "https://cdn/p.webp", False, False),
        ("t.webp", None, "https://cdn/t.webp", False, False),
    ]
    with conn.cursor() as cur:  # what gyopart-api reads: three rows for the part, large → medium → small
        cur.execute("SELECT i.name FROM part_images pi JOIN image i ON i.id = pi.image_id ORDER BY i.id")
        assert [n for (n,) in cur.fetchall()] == ["m.webp", "p.webp", "t.webp"]


@db
def test_an_existing_row_keeps_its_bucket_path_and_saved_state(conn):  # noqa: F811
    """Rows written before only the main size was kept (and the objects behind them) are left as they are."""
    with conn.cursor() as cur:
        cur.execute("INSERT INTO image (name, bucket_path, url, saved, uploaded, manufacturer_id) "
                    "VALUES ('p.webp', 'gm/images/p.webp', 'https://cdn/p.webp', true, true, 1)")
    conn.commit()
    write_vehicle(conn, "gm", Target(1, 1, "2026", "chevrolet", "tahoe", None, None, "https://x/v"), _vehicle())
    conn.commit()
    assert ("p.webp", "gm/images/p.webp", "https://cdn/p.webp", True, True) in _rows(conn)


@db
def test_a_url_only_row_gets_its_bucket_path_when_a_later_vehicle_keeps_it(conn):  # noqa: F811
    """The same name written URL-only by one vehicle and kept by another (or a later run): the row must
    end up naming the object, or the sweep would read the stored image as one we keep no copy of."""
    t = Target(1, 1, "2026", "chevrolet", "tahoe", None, None, "https://x/v")
    write_vehicle(conn, "gm", t, _vehicle())
    conn.commit()
    later = _vehicle()
    later.images["p.webp"] = {"url": "https://cdn/p.webp", "saved": True, "uploaded": True, "content_hash": "hp",
                              "keep": True}
    write_vehicle(conn, "gm", t, later)
    conn.commit()
    assert ("p.webp", "gm/images/p.webp", "https://cdn/p.webp", True, True) in _rows(conn)
