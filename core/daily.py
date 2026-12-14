"""The ACS day folder: the section register, and ACS's own QC.

ACS writes <root>/<YYYYMMDD>/Daily_<van>_<YYYYMMDD>.csv with one row per
run, keyed by the run stamp in [brackets]. It is the authority on which LRS
section each run collected, which direction, the From/To chainage (km), and
the GPS point where the section start sits. That makes it the ANCHOR for
naming images by station: the filename's chainage frame is ACS's own, not one
we invent.

The same folder holds QC_Video.csv - ACS's own record of where the cameras
failed to produce an image. See read_qc_video() below.
"""
from __future__ import annotations

import csv
import math
import re
from dataclasses import dataclass
from pathlib import Path

STAMP_RE = re.compile(r"\[(\d{8}\.\d{6})\]")


# Status values in the Daily file that mean DO NOT PROCESS this run.
#
# ACS marks a run 'X' (Derek writes it lower case) when it is not a real
# collection - a false start, a section abandoned and re-driven, an alignment
# roll. 20260821 has two: [20260821.125306] on section 910001 and
# [20260821.125440] on 100130, both about 32 m long against sections of 1331 m
# and 462 m. The good runs that day are all 'C'.
#
# Derek's rule (2026-09-01): any row with an X is not processed. It is his
# call and not a judgement this app makes for itself, which is why this is a
# set of literal statuses and not a heuristic about run length.
#
# A SESSION can hold several sections, one Daily row each (Derek, 2026-12-14):
# the session is skipped only when EVERY row is X. One non-X row and the whole
# session is processed as if there were no X - Mike removes X sections
# downstream from the Dailies. Until then each row overwrote the last, the
# crew logs the X section last, and 32 sessions with 75 good sections were
# dropped (Oct 30 - Nov 24). See parse_daily / _one_entry.
EXCLUDED_STATUS = frozenset({"X"})


@dataclass
class DailyEntry:
    """One run's row: the section and where it starts."""

    run_id: str
    section: str          # HEADER column — the LRS section id
    direction: str
    from_km: float
    to_km: float
    lat_beg: float
    lon_beg: float
    status: str = ""      # Status column, verbatim: 'C' collected, 'x' excluded
    # Why this row cannot be used, when it cannot ("" = fine). The row is
    # still KEPT so the run is reported as what it is - in the Daily, not
    # readable - and never as "no row in the Daily" (2026-10-20).
    problem: str = ""
    comments: str = ""    # Comments column, verbatim
    # Sessions with several Daily rows (2026-12-14): how many rows, and the
    # sections of the X ones. One row: 1 and () - nothing changes.
    n_sections: int = 1
    x_sections: tuple = ()
    all_sections: tuple = ()

    @property
    def mixed_note(self) -> str:
        """One line for a session with more than one Daily row; "" otherwise."""
        n, xs = self.n_sections, list(self.x_sections)
        if n <= 1:
            return ""
        if xs and len(xs) == n:
            return f"all {n} sections X ({', '.join(xs)})"
        if xs:
            return (f"mixed: {len(xs)} of {n} sections X ({', '.join(xs)}) - "
                    f"processed whole, labelled section {self.section}")
        return (f"{n} sections in the Daily ({', '.join(self.all_sections)}) - "
                f"labelled section {self.section}")

    @property
    def added_by_orchestrator(self) -> bool:
        """A row the pipeline orchestrator added for a run folder the crew's
        Daily left out (Daily_FILLED_<day>.csv, 2026-11-19). Its start/end
        GPS come from the run's own nav.txt, so the Daily-start check can
        prove nothing for it and is not made."""
        return self.comments.strip().lower().startswith("added by orchestrator")

    @property
    def has_start_point(self) -> bool:
        """LatBeg/LongBeg were given. ACS leaves them blank on some rows
        (20261015.165518: blank, with CollLength 0 and Speed 0). Names count
        from the session start, so only the Daily-start CHECK needs them."""
        return math.isfinite(self.lat_beg) and math.isfinite(self.lon_beg)

    @property
    def ascending(self) -> bool:
        """True when chainage increases in the direction of travel."""
        return self.to_km >= self.from_km

    @property
    def excluded(self) -> bool:
        """ACS marked this run not-to-be-processed. Case-insensitive: the
        column holds 'x' in practice and 'X' in the spec."""
        return self.status.strip().upper() in EXCLUDED_STATUS


def list_daily_files(root: Path) -> list[Path]:
    """Every day folder's Daily file under `root`, oldest first.

    An upload can hold several collection days side by side: ten YYYYMMDD
    folders, each with its own Daily file, while Images/, GoCatorData/ and
    SBGData/ hold every day's runs together. This is how a caller finds out
    which days are there so somebody can choose one.

    The middle of the name is the van: ARAN104 writes Daily_ARAN104_<day>.csv,
    ARANSW1 writes Daily_ARANSW1_<day>.csv (20261005). Until 2026-10-06 only
    ARAN104 was looked for, so another van's day had NO Daily file: every SBG
    logger became a run, X rows were processed and nothing was renamed.
    Any van is accepted; the name must still end _<YYYYMMDD>.csv.
    """
    hits = [p for p in Path(root).glob("*/Daily_*.csv")
            if DAILY_NAME_RE.match(p.name)]
    return sorted(hits, key=lambda p: (day_of_daily_file(p), str(p)))


# Daily_<van>_<YYYYMMDD>.csv - the van is any name without an underscore.
DAILY_NAME_RE = re.compile(r"^Daily_[^_]+_\d{8}\.csv$", re.IGNORECASE)


def day_of_daily_file(path: Path) -> str:
    """The YYYYMMDD the file belongs to, taken from its own name, else from
    its folder. Empty when neither carries one - the caller shows the path."""
    path = Path(path)
    for text in (path.name, path.parent.name):
        m = re.search(r"(\d{8})", text)
        if m:
            return m.group(1)
    return ""


def daily_file_for_day(root: Path, day: str) -> Path | None:
    """The Daily file of one named day, or None when that day is not here."""
    for path in list_daily_files(root):
        if day_of_daily_file(path) == day:
            return path
    return None


def find_daily_file(root: Path, daily_path: Path | None = None) -> Path | None:
    """The Daily file to use. The day folder is named YYYYMMDD; the Daily file
    sits inside it.

    `daily_path` is the day somebody chose - the CLI's --daily/--day, or the
    viewer's day picker. Given one, it is used as given and nothing is
    globbed: choosing day three and reading day one's sections would rename
    images against the wrong chainage, which is worse than not running.

    With no choice made, the oldest is used, exactly as before multi-day
    uploads existed. That is a guess, so callers are expected to warn when
    list_daily_files() returned more than one.
    """
    if daily_path is not None:
        return Path(daily_path)
    hits = list_daily_files(root)
    return hits[0] if hits else None


def parse_daily(path: Path) -> dict[str, DailyEntry]:
    """run_id -> DailyEntry. Rows without a [stamp] are skipped (the file
    carries a blank spacer row after the header).

    Rows marked X are KEPT, with .excluded True. Dropping them here would be
    easier and worse: the run_mapping.csv row for such a run would then read
    "in the ACS Daily file but no folders on disk", which is a different and
    untrue statement. Excluding a run is a decision, and the record should say
    the decision was made.

    A stamped row is NEVER dropped (2026-10-20). Until then a row with a
    blank LatBeg/LongBeg failed float() and vanished, and its run was
    reported as "no row in the ACS Daily file": 20261015.165518 (Status C,
    all its data on disk) was silently left out of a batch that exited 0.
    A blank start point is now NaN - names count from the session start,
    only the Daily-start check needs it. Anything else unreadable keeps the
    row with `problem` set, and preflight skips the run with that reason.
    """
    rows: dict[str, list[DailyEntry]] = {}
    with open(path, newline="", encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            m = STAMP_RE.search(row.get("FILENAME") or "")
            if not m:
                continue
            problems = []

            def num(key, blank_ok=False):
                raw = row.get(key)
                text = "" if raw is None else str(raw).strip()
                if not text:
                    if not blank_ok:
                        problems.append(f"{key} is blank")
                    return float("nan")
                try:
                    return float(text)
                except ValueError:
                    problems.append(f"{key} = {text!r} is not a number")
                    return float("nan")

            section = str(row.get("HEADER") or "").strip()
            if not section:
                problems.append("HEADER (section) is blank")
            rows.setdefault(m.group(1), []).append(DailyEntry(
                run_id=m.group(1),
                section=section,
                direction=str(row.get("Direction") or "").strip(),
                from_km=num("From"),
                to_km=num("To"),
                lat_beg=num("LatBeg", blank_ok=True),
                lon_beg=num("LongBeg", blank_ok=True),
                status=str(row.get("Status") or "").strip(),
                problem="; ".join(problems),
                comments=str(row.get("Comments") or "").strip(),
            ))
    return {rid: _one_entry(es) for rid, es in rows.items()}


def _section_key(e: DailyEntry) -> tuple:
    """Lowest section NUMBER first (SummaryReport makes the same choice);
    a non-numeric or blank section after every number. The rest only breaks
    ties, so the pick never depends on the order of the rows."""
    s = e.section
    num = int(s) if s.isdigit() else None
    return (num is None, num or 0, s, repr(e.from_km), repr(e.to_km),
            e.direction, e.status, repr(e.lat_beg), repr(e.lon_beg),
            e.comments, e.problem)


def _one_entry(entries: list[DailyEntry]) -> DailyEntry:
    """One decision per session (Derek, 2026-12-14): excluded only when
    every row is X. The row kept is the lowest-numbered non-X section -
    or, when all are X, the lowest X one - so the result is the same
    whatever order the crew logged the rows in."""
    if len(entries) == 1:
        return entries[0]
    keep = [e for e in entries if not e.excluded] or entries
    chosen = min(keep, key=_section_key)
    ordered = sorted(entries, key=_section_key)
    chosen.n_sections = len(entries)
    chosen.x_sections = tuple(e.section for e in ordered if e.excluded)
    chosen.all_sections = tuple(e.section for e in ordered)
    return chosen


# ---------------------------------------------------------------------------
# QC_Video.csv - ACS's own missing-image report
# ---------------------------------------------------------------------------
#
# ACS counts the triggers it issued and the images it got back, and writes one
# row per contiguous hole per camera view:
#
#   Session Name,Error,View,First File,Last File,Begin Chainage,End Chainage,Image Count
#   [20260819.190301],Image missing,ROW,000000327000.JPG,000000331654.JPG,0.327,0.3316544,7
#   [20260819.190301],Image missing,Rear,000000327000.JPG,000000331654.JPG,0.327,0.3316544,7
#
# This is the authoritative answer to "did we lose images", and it is three
# lines to read instead of 4,334 JPEGs to open. We do not use it to PLACE
# anything - it is a witness, not a ruler.
#
# WHY IT IS ONLY A CROSS-CHECK, not the check itself:
#   - It sees the cameras and nothing else. The 4.65 m hole it reports on
#     20260819.190301 has no laser profiles either, and QC_Video.csv is silent
#     about that.
#   - It cannot see anything downstream of our own rename.
#   - It is written by the same system whose trigger we are auditing, so a
#     fault that stopped ACS counting would also stop it reporting.
# Two independent witnesses agreeing is evidence. One witness is not.
#
# Chainage is in KILOMETRES, measured from the start of the run, the same frame
# as the ORIGINAL image filenames (000000327000.JPG = 327.000 m = 0.327 km).
# It is NOT section chainage, and it is NOT the renamed frame.

QC_VIDEO_NAME = "QC_Video.csv"
ERROR_IMAGE_MISSING = "image missing"


@dataclass
class VideoGap:
    """One contiguous stretch where ACS expected images and got none."""

    run_id: str
    view: str             # camera view as ACS names it: "ROW", "Rear"
    error: str            # verbatim, e.g. "Image missing"
    first_file: str
    last_file: str
    begin_m: float        # metres into the run (converted from the file's km)
    end_m: float
    count: int            # images ACS says are missing

    @property
    def length_m(self) -> float:
        return self.end_m - self.begin_m


def find_qc_video_file(root: Path, run_id: str | None = None) -> Path | None:
    """<root>/<YYYYMMDD>/QC_Video.csv for the run's own day, or None.

    Until 2026-11-20 this took the FIRST day's file in the collection, so on a
    multi-day collection (BuggyProcessed, Oct 13-17) every day's runs were
    checked against Oct 13's QC_Video.csv. Without a run_id (old callers) the
    old behaviour stands."""
    if run_id:
        p = Path(root) / str(run_id)[:8] / QC_VIDEO_NAME
        return p if p.is_file() else None
    hits = sorted(Path(root).glob(f"*/{QC_VIDEO_NAME}"))
    return hits[0] if hits else None


def read_qc_video(path: Path) -> list[VideoGap]:
    """Every row of QC_Video.csv, oldest first.

    A header-only file is a real and common answer - it means ACS found
    nothing wrong - so it returns [], the same as a file with no rows. Callers
    that need to tell "no problems" from "no file" must check the path first
    with find_qc_video_file(); that distinction matters, because reporting
    'ACS found no missing images' when ACS never ran would be a lie.

    Malformed rows are skipped rather than raised on: this file never blocks a
    run, and one unreadable row must not cost us the others.
    """
    out: list[VideoGap] = []
    try:
        with open(path, newline="", encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                m = STAMP_RE.search(row.get("Session Name") or "")
                if not m:
                    continue
                try:
                    out.append(VideoGap(
                        run_id=m.group(1),
                        view=str(row.get("View", "")).strip(),
                        error=str(row.get("Error", "")).strip(),
                        first_file=str(row.get("First File", "")).strip(),
                        last_file=str(row.get("Last File", "")).strip(),
                        begin_m=float(row["Begin Chainage"]) * 1000.0,
                        end_m=float(row["End Chainage"]) * 1000.0,
                        count=int(float(row["Image Count"])),
                    ))
                except (KeyError, ValueError, TypeError):
                    continue
    except OSError:
        return []
    return out


def video_gaps_for_run(gaps: list[VideoGap], run_id: str) -> list[VideoGap]:
    """Just the missing-image rows for one run, in distance order."""
    return sorted(
        (g for g in gaps
         if g.run_id == run_id and g.error.lower() == ERROR_IMAGE_MISSING),
        key=lambda g: g.begin_m,
    )
