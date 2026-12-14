"""A session with several Daily rows (Derek, 2026-12-14).

The session is skipped only when EVERY row is X. If one row is not X, the
whole session is processed as if there were no X, labelled with the lowest
non-X section number (SummaryReport makes the same choice). The answer must
not depend on the row order: until now the last row won, the crew logs the
X section last, and 32 sessions with 75 good sections were dropped
(Oct 30 - Nov 24). The four Batch007 sessions below are the real cases.
"""
from __future__ import annotations

import csv
import itertools

import pytest

from core import discovery as disc
from core.batch import MAPPING_COLUMNS, process_collection, write_run_mapping_csv
from core.daily import parse_daily
from core.discovery import OverrideStore

HEADER = "FILENAME,HEADER,Direction,From,To,LatBeg,LongBeg,Status\n"

# Batch007, the X row last in all four, as logged
BATCH007 = {
    "20261030.111135": [("317250", "C"), ("317300", "C"), ("312430", "X")],
    "20261103.113641": [("311390", "C"), ("311420", "C"), ("311400", "C"), ("311410", "X")],
    "20261103.145751": [("311580", "C"), ("311650", "X")],
    "20261103.152704": [("311490", "C"), ("311460", "C"), ("311500", "X")],
}
LOWEST_GOOD = {"20261030.111135": "317250", "20261103.113641": "311390",
               "20261103.145751": "311580", "20261103.152704": "311460"}


def row(run_id, section, status, n=0):
    # each section gets its own From/To/start so the kept row can be checked
    return (f"[{run_id}],{section},East,{n}.000,{n}.250,"
            f"34.0{n}000000,-80.9{n}000000,{status}\n")


def write(tmp_path, lines, day="20261103"):
    d = tmp_path / day
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"Daily_ARAN01_{day}.csv"
    p.write_text(HEADER + "".join(lines), encoding="utf-8-sig")
    return p


def lines_for(run_id, rows):
    return [row(run_id, s, st, n) for n, (s, st) in enumerate(rows, 1)]


@pytest.mark.parametrize("run_id", list(BATCH007))
def test_batch007_sessions_are_processable_in_every_row_order(tmp_path, run_id):
    rows = lines_for(run_id, BATCH007[run_id])
    seen = set()
    for k, order in enumerate(itertools.permutations(rows)):
        e = parse_daily(write(tmp_path / str(k), list(order)))[run_id]
        assert e.excluded is False
        assert e.section == LOWEST_GOOD[run_id]
        assert e.status == "C"
        x = [s for s, st in BATCH007[run_id] if st == "X"]
        assert list(e.x_sections) == x
        assert e.n_sections == len(rows)
        assert e.mixed_note.startswith(f"mixed: 1 of {len(rows)} sections X ({x[0]})")
        # the whole kept row comes from the chosen section, not a mix of rows
        seen.add((e.section, e.from_km, e.to_km, e.lat_beg, e.lon_beg, e.mixed_note))
    assert len(seen) == 1, "the result changed with the row order"


def test_the_kept_row_is_the_chosen_sections_own(tmp_path):
    rows = lines_for("20261103.152704", BATCH007["20261103.152704"])
    e = parse_daily(write(tmp_path, rows))["20261103.152704"]
    # 311460 was logged second -> From 2.000, To 2.250, LatBeg 34.02
    assert (e.section, e.from_km, e.to_km) == ("311460", 2.0, 2.25)
    assert e.lat_beg == pytest.approx(34.02)


def test_every_row_x_is_still_not_processed(tmp_path):
    rows = [row("20261103.120000", "311700", "X", 1), row("20261103.120000", "311690", "x", 2)]
    for k, order in enumerate(itertools.permutations(rows)):
        p = write(tmp_path / str(k), list(order))
        e = parse_daily(p)["20261103.120000"]
        assert e.excluded is True
        assert e.section == "311690"
        assert e.mixed_note == "all 2 sections X (311690, 311700)"


def test_discovery_follows_the_session_rule(tmp_path):
    lines = (lines_for("20261103.145751", BATCH007["20261103.145751"])
             + [row("20261103.120000", "311700", "X", 1), row("20261103.120000", "311690", "X", 2)])
    write(tmp_path, lines)
    assert disc.daily_stamps(tmp_path) == {"20261103.145751"}
    assert disc.excluded_stamps(tmp_path) == {"20261103.120000"}


def test_one_row_per_session_is_unchanged(tmp_path):
    p = write(tmp_path, [row("20261103.100000", "311000", "C", 1),
                         row("20261103.110000", "311100", "X", 2)])
    d = parse_daily(p)
    assert d["20261103.100000"].excluded is False and d["20261103.100000"].section == "311000"
    assert d["20261103.110000"].excluded is True
    for e in d.values():
        assert e.n_sections == 1 and e.x_sections == () and e.mixed_note == ""


def test_several_sections_none_x_labelled_with_the_lowest(tmp_path):
    rows = [row("20261103.130000", "311900", "C", 1), row("20261103.130000", "311800", "C", 2)]
    e = parse_daily(write(tmp_path, rows))["20261103.130000"]
    assert e.excluded is False and e.section == "311800"
    assert e.mixed_note == "2 sections in the Daily (311800, 311900) - labelled section 311800"


class TestBatch:
    """End to end on the synthetic run: a mixed session is processed and
    run_mapping.csv says it is mixed; an all-X one stays not_processed."""

    def daily_for(self, root, statuses):
        day = root / "20260816"
        day.mkdir(exist_ok=True)
        body = "".join(
            f"Video [20260816.150000] run,{sec},North,0.000,0.700,43.436345,-80.315200,{st}\n"
            for sec, st in statuses)
        (day / "Daily_ARAN104_20260816.csv").write_text(
            "FILENAME,HEADER,Direction,From,To,LatBeg,LongBeg,Status\n" + body,
            encoding="utf-8-sig")
        return root

    def run(self, root, synth_cal_dir, tmp_path):
        return process_collection(root, calibrations_dir=synth_cal_dir,
                                  overrides=OverrideStore(tmp_path / "ov.json"))

    def mapping(self, r, tmp_path):
        out = write_run_mapping_csv(r, tmp_path / "run_mapping.csv")
        return list(csv.DictReader(open(out, newline="", encoding="utf-8")))

    def test_x_row_last_is_processed(self, synth_run_root, synth_cal_dir, tmp_path):
        root = self.daily_for(synth_run_root, [("200180", "C"), ("200190", "X")])
        r = self.run(root, synth_cal_dir, tmp_path)
        assert [o.run_id for o in r.outcomes] == ["20260816.150000"]
        assert r.excluded == []
        rows = self.mapping(r, tmp_path)
        assert len(rows) == 1 and set(rows[0]) == set(MAPPING_COLUMNS)
        assert rows[0]["status"] != "not_processed"
        assert rows[0]["section"] == "200180"
        assert "mixed: 1 of 2 sections X (200190)" in rows[0]["note"]

    def test_all_x_is_not_processed(self, synth_run_root, synth_cal_dir, tmp_path):
        root = self.daily_for(synth_run_root, [("200180", "X"), ("200190", "x")])
        r = self.run(root, synth_cal_dir, tmp_path)
        assert r.outcomes == [] and r.excluded == ["20260816.150000"]
        rows = self.mapping(r, tmp_path)
        assert rows[0]["status"] == "not_processed"
        assert "all 2 sections X" in rows[0]["note"]
