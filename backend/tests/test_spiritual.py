"""Spiritual log: reference parsing, plan pacing, finish-date parsing."""

from datetime import date

import pytest
from fastapi import HTTPException

from app.routers import spiritual as sp


def test_book_of_mormon_has_239_chapters():
    assert len(sp.BOM_CHAPTERS) == 239
    assert sp.BOM_CHAPTERS[0] == "1 Nephi 1" and sp.BOM_CHAPTERS[-1] == "Moroni 10"


@pytest.mark.parametrize("text, expected", [
    ("Alma 32", ["Alma 32"]),
    ("alma 32-34", ["Alma 32", "Alma 33", "Alma 34"]),
    ("Alma 32 to 34", ["Alma 32", "Alma 33", "Alma 34"]),
    ("Helaman 5:12", ["Helaman 5"]),
    ("Alma 32:21-33:5", ["Alma 32", "Alma 33"]),
    ("Mosiah 4 and 5", ["Mosiah 4", "Mosiah 5"]),
    ("Alma 5, 7-8", ["Alma 5", "Alma 7", "Alma 8"]),
    ("1 Ne 3 and 2 Nephi 2", ["1 Nephi 3", "2 Nephi 2"]),
    ("read Enos and Jarom tonight", ["Enos 1", "Jarom 1"]),
    ("Words of Mormon", ["Words of Mormon 1"]),
    ("Mormon 9", ["Mormon 9"]),
    ("Alma 70", []),                      # out of range
    ("studied faith in the Book of Mormon", []),  # bare multi-chapter book
    ("Ether 15, Moroni 1", ["Ether 15", "Moroni 1"]),
])
def test_parse_references(text, expected):
    assert sp.parse_references(text) == expected


def test_compress():
    assert sp.compress(["Alma 32", "Alma 33", "Alma 34", "Ether 1"]) == "Alma 32–34, Ether 1"
    assert sp.compress([]) == ""


def test_parse_finish():
    today = date(2026, 11, 29)
    assert sp.parse_finish("90", today) == date(2027, 2, 26)        # 90 days incl. today
    assert sp.parse_finish("30 days", today) == date(2026, 12, 28)
    assert sp.parse_finish("Dec 31", today) == date(2026, 12, 31)
    assert sp.parse_finish("Mar 1", today) == date(2027, 3, 1)      # rolls to next year
    assert sp.parse_finish("2027-06-01", today) == date(2027, 6, 1)
    assert sp.parse_finish("12/31/2026", today) == date(2026, 12, 31)
    for bad in ("someday", "0", "2025-01-01"):
        with pytest.raises(HTTPException):
            sp.parse_finish(bad, today)


def test_plan_progress_pacing():
    ch = sp.BOM_CHAPTERS
    start, end = date(2026, 11, 29), date(2027, 2, 26)            # 90 days -> 2.66/day
    p = sp.plan_progress(ch, set(), start, end, start)
    assert p["expected"] == 3 and p["behind"] == 3
    assert p["next"] == ["1 Nephi 1", "1 Nephi 2", "1 Nephi 3"]
    # read 5 on day 1 -> 2 ahead, next shows a day's worth from where you are
    p = sp.plan_progress(ch, set(ch[:5]), start, end, start)
    assert p["ahead"] == 2 and p["next"] == ["1 Nephi 6", "1 Nephi 7", "1 Nephi 8"]
    # day 10 with nothing read -> 27 behind
    p = sp.plan_progress(ch, set(), start, end, date(2026, 12, 8))
    assert p["behind"] == 27 and len(p["next"]) == 27
    done = sp.plan_progress(ch, set(ch), start, end, end)
    assert "all 239 chapters" in sp.progress_line("Book of Mormon", done, end)
