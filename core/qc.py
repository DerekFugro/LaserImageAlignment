"""Data quality checks — Instructions "Data quality checks" section.

Three layers: presence, format, content. Results are structured so tests can
assert on them and the GUI just renders them. FAIL blocks export; WARN is
recorded in the export CSV notes column.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

import numpy as np

from . import discovery as disc
from .alignment import (
    PTP_MIN_PROFILES, PtpOffsetResult, TriggerData,
    TRIGGER_SPACING_M, gocator_distances,
)
from .formats import (
    DmiTable, GocatorIndex, ImageSet, NavTable, ParseError, UtcTable,
    IMAGE_STEP_MM,
)


class Severity(str, Enum):
    PASS = "PASS"
    WARN = "WARN"
    FAIL = "FAIL"
    INFO = "INFO"


# The things a run can produce. A failure is scoped to the ones it actually
# invalidates, so a fault in one is not charged to the others.
TARGET_IMAGES = "images"
TARGET_GOCATOR_L = "gocator_L"
TARGET_GOCATOR_R = "gocator_R"
TARGET_CSV = "csv"
TARGETS = (TARGET_IMAGES, TARGET_GOCATOR_L, TARGET_GOCATOR_R, TARGET_CSV)

# How much of a section may have images but no laser profiles before it is
# worth reporting. The lasers start recording after the run has begun — on
# 20260824 the left missed 0.64 m of every run on average and the right
# 1.16 m, and the right consistently started 1.38 s +-0.62 after the left.
# Derek set this limit at 1.0 m (2026-08-31) so that lag stays visible while
# it is being chased.
#
# 2026-09-13: Derek says that lag is settled, so this check is no longer
# exempt from the noise rule below — it still MEASURES in metres (the reason
# below stands: a startup delay is the same physical size whatever the section
# length), but a finding under both noise limits no longer reaches the human
# report. It is still written to issues.csv every time. If the lasers start
# drifting late again the defect grows past NOISE_MAX_DEFECT_M and it speaks
# up on its own.
GOCATOR_MAX_MISSING_M = 1.0

# How small a defect has to be before it is noise to a human reader.
#
# Derek, 2026-09-13: "no collection is perfect... the warnings are noise to
# humans". He is right — a batch that prints five warnings and means "0.08% of
# one run is missing its right laser" has trained its reader to skim.
#
# TWO tests, not one, and a finding has to pass BOTH to go quiet. A percentage
# on its own hides a single large hole: 1 m missing in the middle of a 447 m
# run is 0.22% and would vanish, but it is 1 m of sidewalk that somebody
# downstream will walk into. Forty scattered single profiles are the same
# 0.22% and are genuinely nothing. Same number, different problem — so the
# second test is the size of the single worst unbroken defect.
#
# These two values are judgement, not measurement. Revisit them once a few
# more collections have gone through.
NOISE_MAX_PCT = 0.5
NOISE_MAX_DEFECT_M = 0.5

# THE RULE THIS SERVES, stated so a later change cannot undo it by accident:
#
#     No data impact, no record in the human report. Not the finding, not a
#     count of findings, not a line explaining why there is no finding.
#
# Derek, 2026-09-13: "no impact no record. Humans do not need noise. what will
# happen is they will stop looking at the data if you report issue that are not
# issues. Over reporting to humans is really bad."
#
# The failure mode is not a cluttered report. It is a reader who has learned
# that this report cries wolf, and who therefore skims past the one line that
# mattered. Every non-issue printed spends a little of the attention the real
# warning will need. That cost is invisible in any single batch, which is why
# it has to be written down rather than re-derived.
#
# Two consequences that keep getting reinvented, so: do not.
#   1. A suppressed finding produces NO output a person reads — including
#      helpful-sounding summaries like "3 findings held back, see the CSV".
#      An explanation of silence is not silence.
#   2. A suppressed finding is never labelled with an impact figure. If we
#      judged it not to matter, we do not then announce it as "DATA IMPACT:
#      0.24%". See QCCheck.impact_text.
#
# None of this loses anything: issues.csv still records every finding, and
# that is what downstream tools read. The two audiences are separate on
# purpose — the machine gets everything, the person gets what they must act on.

# How far the SBG must have travelled before the run counts as under way.
# Used to skip a stall at the head of the trigger window (see below). It is
# well under one 0.750 m trigger interval, so it can never eat real travel
# that carries an image.
STALL_M = 0.10
REALTIME_VS_EXPORT_WARN_PCT = 5.0   # content.realtime_vs_export: INFO up to this
UTC_EDGE_OK_S = 2.0                 # content.utc_covers_triggers: silent up to this

# content.cart_speed (Derek, 2026-11-23). 20261013.150635 covered 800 m in
# 99 s, up to 17 m/s - the cart was on a vehicle, not on a sidewalk - and
# the report blamed the laser PTP sync: the cameras caught 502 of 1067
# triggers and the lasers, scanning flat out, covered 366 m of the 800, so
# nothing could be matched. Real runs top out near 5 m/s (10 s average;
# 305 runs of Oct 5-17: 99th percentile 5.03, 20261014.143611 fine at 5.0),
# so 6 m/s is clear of them and says it in plain words instead.
CART_SPEED_MAX_MS = 6.0
CART_SPEED_WINDOW_S = 10.0


def _fastest_stretch(dmi) -> tuple[float, int]:
    """(fastest CART_SPEED_WINDOW_S average speed in m/s, seconds of the run
    over CART_SPEED_MAX_MS) from the SBG's own distance."""
    t, x = np.asarray(dmi.epoch_s, float), np.asarray(dmi.dist_m, float)
    if len(t) < 2 or t[-1] - t[0] <= CART_SPEED_WINDOW_S:
        return 0.0, 0
    grid = np.arange(t[0], t[-1] - CART_SPEED_WINDOW_S, 1.0)
    v = (np.interp(grid + CART_SPEED_WINDOW_S, t, x) - np.interp(grid, t, x)) / CART_SPEED_WINDOW_S
    return float(v.max()), int((v > CART_SPEED_MAX_MS).sum())

# Biggest gap between consecutive triggers before it is a hole in the
# collection rather than ordinary spacing jitter. Triggers are nominally
# 0.750 m apart; measured spacing on real runs sits between 0.566 and
# 0.860 m, so 1.5 m is clear of the noise and still catches a single missed
# trigger. Named as a distance, not a ratio, on purpose - see the check.
MAX_TRIGGER_GAP_M = 1.5

# How close ACS's shortfall and our measured gap have to be before the two
# systems are describing the same loss. One trigger interval: if they agree to
# within a single image, that is agreement.
#
# There is deliberately no position tolerance to go with this. ACS's chainage
# is a count, not a place (see check_acs_qc_video), so comparing positions
# invented a 250 m disagreement on 20260819.190301 - the one run where the two
# systems actually agreed.
ACS_LENGTH_MATCH_M = TRIGGER_SPACING_M


@dataclass
class QCCheck:
    check_id: str
    name: str
    severity: Severity
    message: str
    values: dict = field(default_factory=dict)
    # Which deliverables a FAIL here stops. None = the whole run, which stays
    # the default: a check has to opt IN to being narrow, so a new check added
    # later is conservative until someone has thought about its blast radius.
    # Scoped so that one laser's clock cannot cost a run its images: the images
    # are placed from triggers + the corrected export and never touch the
    # Gocator at all (Derek, 2026-08-26 — run 20260824.101724, where 59 bad
    # profiles at the start of R blocked 76 perfectly good images).
    blocks: tuple = None
    # How much of the deliverable this finding actually costs, and how big its
    # single worst unbroken defect is. None means "this check has not worked
    # out its impact" — those are never suppressed, because silence has to be
    # earned by a measurement, not by an omission.
    impact_pct: float | None = None
    worst_defect_m: float | None = None
    # Sits in the lead-in, ahead of the section start. Trimmed downstream, so
    # it costs the client nothing whatever its size.
    lead_in: bool = False

    @property
    def is_noise(self) -> bool:
        """Too small to be worth a human's attention. Never applies to a
        FAIL — a blocked deliverable is always worth saying out loud, however
        little of the run it represents."""
        if self.severity != Severity.WARN:
            return False
        if self.lead_in:
            return True
        if self.impact_pct is None:
            return False
        if self.impact_pct > NOISE_MAX_PCT:
            return False
        # A percentage alone hides one big hole, so the worst single defect
        # has to be small too. Unmeasured defect size means not suppressed.
        if self.worst_defect_m is None:
            return self.impact_pct == 0.0
        return self.worst_defect_m <= NOISE_MAX_DEFECT_M

    def impact_text(self) -> str:
        """The first thing a reader needs: does this touch my data, and by
        how much. Everything else in the message is detail.

        THE LABEL FOLLOWS THE DECISION, NOT THE RAW NUMBER. A finding we have
        already judged to be noise does not get billed as "DATA IMPACT: 0.24%"
        — saying that in the same breath as suppressing it is a contradiction,
        and it is over-reporting of exactly the kind this whole mechanism
        exists to stop (Derek, 2026-09-13: "You are calling 0.24 percent as
        data impact you should not"). The measurement is not lost: the message
        itself still carries the figure for anyone who wants it.

        So "DATA IMPACT" appears ONLY on a finding that survived suppression.
        That is what makes those two words worth reading when they do appear.
        """
        if self.is_noise:
            return "NO DATA IMPACT"
        if self.impact_pct is None:
            return "DATA IMPACT: not measured"
        if self.impact_pct == 0.0:
            return "NO DATA IMPACT"
        extra = f", worst single defect {self.worst_defect_m:.2f} m" \
            if self.worst_defect_m else ""
        return f"DATA IMPACT: {self.impact_pct:.2f}% of the run{extra}"


@dataclass
class QCReport:
    run_id: str
    checks: list[QCCheck] = field(default_factory=list)

    def add(self, check_id: str, name: str, severity: Severity, message: str,
            blocks: tuple = None, impact_pct: float = None,
            worst_defect_m: float = None, lead_in: bool = False,
            **values) -> QCCheck:
        c = QCCheck(check_id, name, severity, message, values, blocks,
                    impact_pct, worst_defect_m, lead_in)
        self.checks.append(c)
        return c

    @property
    def failed(self) -> list[QCCheck]:
        return [c for c in self.checks if c.severity == Severity.FAIL]

    @property
    def warned(self) -> list[QCCheck]:
        """EVERY warning, noise included. This is the machine's view — it
        feeds issues.csv, and nothing is ever dropped from it."""
        return [c for c in self.checks if c.severity == Severity.WARN]

    @property
    def notable(self) -> list[QCCheck]:
        """The warnings worth a human's time. This is what the batch report
        prints. A report that stays quiet is then worth something, because it
        stayed quiet on purpose."""
        return [c for c in self.warned if not c.is_noise]

    @property
    def suppressed(self) -> list[QCCheck]:
        """Warnings held back as noise. Not discarded — issues.csv still
        carries them, flagged, so the count is always reconcilable."""
        return [c for c in self.warned if c.is_noise]

    def blocked_targets(self) -> set:
        """Which deliverables must NOT be written, given the failures."""
        out: set = set()
        for c in self.failed:
            out |= set(c.blocks) if c.blocks is not None else set(TARGETS)
        return out

    def blocked_reasons(self, target: str) -> list:
        """The checks responsible for holding `target` back."""
        return [c for c in self.failed
                if target in (set(c.blocks) if c.blocks is not None else set(TARGETS))]

    @property
    def export_blocked(self) -> bool:
        """The image->position CSV cannot be written. NOT 'the run failed' —
        a sensor-scoped failure leaves this False on purpose."""
        return TARGET_CSV in self.blocked_targets()

    def notes(self) -> str:
        """The alignment CSV's `notes` column — NOTABLE warnings only.

        This text is repeated on EVERY ROW of the export, so anything put here
        is paid for once per image. On 20260821.134240 the suppressed findings
        added ~580 bytes to each of 685 rows: 400 KB of the same two sentences,
        in the data file other processes read (found 2026-09-13).

        Size is the smaller half of it. The rule is that a finding judged to
        have no data impact produces no output a person reads, and a notes
        column on every row of the deliverable is about as read as output
        gets. Suppressed findings live in issues.csv and nowhere else.
        """
        return "; ".join(f"{c.check_id}: {c.message}" for c in self.notable)


# ---------------------------------------------------------------------------
# Layer 1 — presence
# ---------------------------------------------------------------------------

def check_presence(run: disc.RunPaths, report: QCReport) -> list[str]:
    """Returns the list of missing input keys (the GUI turns these into
    'Locate…' browse prompts — a missing input is normal, not yet a FAIL)."""
    missing = run.missing()
    for key in disc.REQUIRED_KEYS:
        if key in missing:
            severity = Severity.WARN if key in disc.OPTIONAL_KEYS else Severity.FAIL
            report.add(
                f"presence.{key}", f"Input present: {key}", severity,
                f"NOT FOUND — {disc.KEY_DESCRIPTIONS[key]}. Use Locate… to point at it.",
                key=key,
            )
        else:
            report.add(
                f"presence.{key}", f"Input present: {key}", Severity.PASS,
                str(run.get(key)), key=key,
            )
    # A run whose logs came from a differently-named folder is still a normal
    # run — the two systems just started their folders a moment apart — but the
    # user must be told which folder was used, because the alternative reading
    # (these triggers belong to a DIFFERENT run) would write wrong positions.
    # WARN, not FAIL: the trigger-count match and the PTP fit below are what
    # actually catch a wrong pairing, and they run either way.
    if run.sbg_stamp and run.sbg_skew_s:
        report.add(
            "presence.sbg_stamp_skew", "SBG log folder pairing", Severity.INFO,  # a wrong pairing fails the match/PTP checks (2026-11-20)
            f"triggers and clock came from '{run.sbg_stamp}{disc.SBG_LOGGER_SUFFIX}', "
            f"{run.sbg_skew_s:+d} s from this run's stamp {run.run_id} — the logger "
            "and the collection system start their folders independently. Paired "
            "on nearest time; confirm the image/trigger match and PTP fit below.",
            sbg_stamp=run.sbg_stamp, skew_s=run.sbg_skew_s,
        )
    return missing


# ---------------------------------------------------------------------------
# Layer 2 — format (parse everything; ParseError -> FAIL)
# ---------------------------------------------------------------------------

@dataclass
class ParsedRun:
    """Everything parsed for one run (fields None when missing/failed)."""

    run: disc.RunPaths
    images: ImageSet | None = None            # primary camera (viewer)
    cameras: dict = None                      # every camera: name -> ImageSet
    triggers_sbg_us: np.ndarray | None = None
    triggers_dropped: list | None = None      # data rows passed over (stamped backwards)
    triggers_repaired: list | None = None     # data rows timed from their echo instead
    utc: UtcTable | None = None
    dmi: DmiTable | None = None
    nav: NavTable | None = None
    events: "object | None" = None            # EventTable — whole-session triggers
    gocator_l: GocatorIndex | None = None
    gocator_r: GocatorIndex | None = None
    calibration: "object | None" = None  # CameraCalibration
    lever_arms: dict | None = None            # {name: (x, y, z)} from the lever-arm file


def _triggers_from_elsewhere(pr: "ParsedRun", run: disc.RunPaths, report: QCReport) -> None:
    """eventOutA.txt unusable: take the triggers from the echo or from
    Qinertia's Events-output.txt (core/triggersource.py). On success the
    FAIL rows for the unusable files become INFO - the data is good, so the
    run is not flagged (Derek, 2026-11-19) - and one INFO row says where the
    triggers came from. On failure the FAILs stand and a row says why."""
    from .triggersource import fallback_triggers
    ft, why = fallback_triggers(run, pr.utc)
    if ft is None:
        report.add("format.event_a.source", "Trigger source", Severity.INFO,
                   f"eventOutA.txt unusable and no other source worked: {why}")
        return
    pr.triggers_sbg_us = ft.sbg_us
    pr.triggers_dropped = list(ft.dropped)
    pr.triggers_repaired = list(ft.repaired)
    replaced = {"format.event_a": ft.note, "presence.event_a": ft.note}
    if ft.utc_made_up:
        pr.utc = ft.utc
        why_utc = "trigger times are taken straight from the UTC column of Events-output.txt"
        replaced["format.utc_time"] = replaced["presence.utc_time"] = why_utc
    for c in report.checks:
        if c.check_id in replaced and c.severity is Severity.FAIL:
            c.severity, c.blocks = Severity.INFO, None
            c.message += f" - not needed: {replaced[c.check_id]}"
    report.add("format.event_a.source", "Trigger source", Severity.INFO, ft.note,
               source=ft.source, utc_made_up=bool(ft.utc_made_up),
               n_triggers=int(len(ft.sbg_us)))


def parse_all(run: disc.RunPaths, report: QCReport) -> ParsedRun:
    from .calibration import CameraCalibration, load_lever_arms_file
    from .events import EventTable
    from .formats import parse_event_triggers

    pr = ParsedRun(run=run)
    pr.cameras = {}

    def attempt(check_id: str, name: str, key: str, fn, blocks: tuple = None):
        """`blocks` scopes a FAIL to the deliverables this file actually
        feeds. None blocks everything, which is right for the files every
        position depends on (triggers, clock, trajectory, lever arms)."""
        path = run.get(key)
        if path is None:
            return None
        try:
            value = fn(path)
            report.add(check_id, name, Severity.PASS, f"parsed OK: {Path(path).name}")
            return value
        except ParseError as exc:
            # optional inputs (DMI, calibration) never block a GPS write
            sev = Severity.WARN if key in disc.OPTIONAL_KEYS else Severity.FAIL
            suffix = ("  (optional — GPS writing does not use it; viewer features "
                      "disabled for this run)") if sev is Severity.WARN else ""
            report.add(check_id, name, sev, str(exc) + suffix,
                       blocks=blocks if sev is Severity.FAIL else None)
            return None

    pr.images = attempt("format.images", "Image folder scan", disc.KEY_IMAGES, ImageSet.scan)
    primary_dir = run.get(disc.KEY_IMAGES)
    for cam_name, cam_dir in run.cameras.items():
        try:
            # The primary camera is BOTH paths[KEY_IMAGES] and a member of
            # run.cameras, so scanning it here as well produced a second,
            # equal-but-distinct ImageSet. Every `is pr.images` guard
            # downstream then failed to fire and the primary was checked
            # twice, reporting content.image_sequence AND
            # content.image_sequence.<primary> with identical contents.
            # Reuse the object instead of comparing objects that can never
            # be the same one.
            if pr.images is not None and primary_dir is not None \
                    and Path(cam_dir) == Path(primary_dir):
                pr.cameras[cam_name] = pr.images
            else:
                pr.cameras[cam_name] = ImageSet.scan(cam_dir)
            report.add(f"format.camera.{cam_name}", f"Camera '{cam_name}' scan",
                       Severity.PASS, f"{len(pr.cameras[cam_name])} images in {cam_dir.name}")
        except ParseError as exc:
            report.add(f"format.camera.{cam_name}", f"Camera '{cam_name}' scan",
                       Severity.FAIL, str(exc))
    trig = attempt("format.event_a", "eventOutA.txt", disc.KEY_EVENT_A,
                   lambda p: parse_event_triggers(p, drop_backwards=True,
                                                  with_repaired=True))
    (pr.triggers_sbg_us, trig_wraps, trig_dropped,
     trig_repaired) = trig if trig is not None else (None, 0, [], [])
    pr.triggers_dropped = list(trig_dropped)
    pr.triggers_repaired = list(trig_repaired)
    if trig_dropped or trig_repaired:
        # Missing images mode: pulses the SBG stamped with a wrong time
        # around a standstill (see formats.BACKWARD_PULSES_MAX_FRAC)
        bad = sorted(list(trig_dropped) + list(trig_repaired))
        shown = ", ".join(str(i + 1) for i in bad[:8]) + (" ..." if len(bad) > 8 else "")
        what = []
        if trig_repaired:
            what.append(f"{len(trig_repaired)} given the time of their echo "
                        "(eventInA.txt), which is in order")
        if trig_dropped:
            what.append(f"{len(trig_dropped)} passed over (no echo to use)")
        report.add(
            "format.event_a.backwards", "Pulses stamped backwards", Severity.WARN,
            f"{len(bad)} camera pulse(s) are stamped earlier than the pulse before "
            f"them (data rows {shown}) - a wrong time in the SBG's pulse log: "
            + "; ".join(what) + ". Echo times inside a 5 ms burst are then passed "
            "over as too soon for the camera. They come with the SBG's distance "
            "trigger stalling after a standstill, so expect holes with no photos "
            "in this run",
            dropped_rows=[int(i) for i in trig_dropped],
            repaired_rows=[int(i) for i in trig_repaired])
    pr.utc = attempt("format.utc_time", "utcTime.txt", disc.KEY_UTC_TIME, UtcTable.parse)
    if pr.triggers_sbg_us is not None and pr.utc is not None:
        # each file was unwrapped from its own first row; put the triggers on
        # the clock table's count of roll-overs before anything joins them
        pr.triggers_sbg_us = np.round(pr.utc.align_wraps(pr.triggers_sbg_us)).astype(np.int64)
    if pr.triggers_sbg_us is None and (run.get(disc.KEY_EVENT_A) is not None
                                       or run.get(disc.KEY_EVENTS_EXPORT) is not None):
        _triggers_from_elsewhere(pr, run, report)
    n_wraps = max(trig_wraps, pr.utc.n_wraps if pr.utc is not None else 0)
    if n_wraps:
        report.add(
            "format.sbg_clock_wrap", "SBG clock roll-over", Severity.INFO,
            f"the SBG's 32-bit microsecond clock rolled over {n_wraps} time(s) during "
            f"this run (it does so every 71.6 min it is powered) - corrected; trigger "
            f"times are continuous", n_wraps=n_wraps)
    pr.dmi = attempt("format.dmi", "DmiStationEx CSV", disc.KEY_DMI, DmiTable.parse)
    # A laser file that will not parse holds back THAT laser only. Images are
    # placed by trigger time and need neither laser's profiles; until
    # 2026-09-24 this FAIL was unscoped, so one bad right-laser CSV
    # (20260816.122732: ptpTimestamp not strictly increasing) cost the run
    # every image, the table and the good left laser too. If neither laser
    # parses, the photos are still placed (pipeline.process_run uses the
    # nominal PTP offset for the table's PTP columns) - 2026-10-23.
    pr.gocator_l = attempt("format.gocator_l", "Gocator L CSV", disc.KEY_GOCATOR_L,
                           GocatorIndex.build, blocks=(TARGET_GOCATOR_L,))
    pr.gocator_r = attempt("format.gocator_r", "Gocator R CSV", disc.KEY_GOCATOR_R,
                           GocatorIndex.build, blocks=(TARGET_GOCATOR_R,))
    for side, goc in (("L", pr.gocator_l), ("R", pr.gocator_r)):
        step = getattr(goc, "ptp_step", None) if goc is not None else None
        suspect = getattr(goc, "ptp_suspect", None) if goc is not None else None
        if suspect:
            report.add(
                f"format.gocator_{side.lower()}_ptp_step", f"Gocator {side} PTP clock step",
                Severity.WARN,
                f"the laser's PTP time stepped {suspect['steps']} time(s) against its "
                f"own sensor clock (first at frame {suspect['first_frame']}) but was "
                f"NOT corrected: {suspect['why']}. Profile positions near those "
                "frames may be off - check this laser",
                frame=suspect["first_frame"])
        if step and step.get("method") == "sensor clock":
            # INFO, not WARN (Derek, 2026-11-20: if it does not change the data, do not flag it) - corrected
            report.add(
                f"format.gocator_{side.lower()}_ptp_step", f"Gocator {side} PTP clock step",
                Severity.INFO,
                f"{step['moved_rows']} of {step['n_rows']} profiles moved back onto the "
                f"steady clock (up to {step['max_shift_ms']:.1f} ms, ~"
                f"{step['max_shift_ms']:.0f} mm at 1 m/s) - the laser's PTP time stepped "
                f"{', '.join(f'{s:+.1f} ms' for s in step['steps_ms'])} at frames "
                f"{', '.join(str(f) for f in step['step_frames'])} "
                f"({100.0 * step['row'] / step['n_rows']:.1f}% into the run) while its "
                "own sensor clock, frames and encoder ran on unbroken. Check the "
                "Gocator shows PTP locked before a run starts",
                impact_pct=100.0 * step["moved_rows"] / step["n_rows"],
                frame=step["frame"], moved_rows=step["moved_rows"],
                max_shift_ms=step["max_shift_ms"])
        elif step:
            report.add(
                f"format.gocator_{side.lower()}_ptp_step", f"Gocator {side} PTP clock step",
                Severity.INFO,      # corrected (2026-11-20)
                f"{step['moved_rows']} of {step['n_rows']} profiles moved by "
                f"{abs(step['jump_us']) / 1000:.2f} ms (~{abs(step['jump_us']) / 1000:.0f} mm "
                f"at 1 m/s) - the laser's PTP clock stepped back "
                f"{abs(step['jump_us']) / 1000:.2f} ms at frame {step['frame']} "
                f"({100.0 * step['row'] / step['n_rows']:.1f}% into the run) while frames "
                f"and encoder ran on unbroken, so the {step['side']}-step profiles were "
                f"put on the same clock as the rest. Check the Gocator shows PTP locked "
                f"before a run starts",
                impact_pct=100.0 * step["moved_rows"] / step["n_rows"],
                frame=step["frame"], jump_us=step["jump_us"],
                moved_rows=step["moved_rows"])
    pr.calibration = attempt("format.calibration", "Calibration YAML", disc.KEY_CALIBRATION, CameraCalibration.load)
    pr.lever_arms = attempt("format.lever_arms", "Lever-arm file", disc.KEY_LEVER_ARMS,
                            load_lever_arms_file)
    if pr.utc is not None:
        pr.nav = attempt(
            "format.nav_export", "Qinertia ascii-output.txt", disc.KEY_NAV_EXPORT,
            lambda p: NavTable.parse(p, anchor_utc_date=pr.utc.utc_date),
        )
        pr.events = attempt(
            "format.events_export", "Qinertia Events-output.txt", disc.KEY_EVENTS_EXPORT,
            lambda p: EventTable.parse(p, anchor_utc_date=pr.utc.utc_date),
        )
    elif run.get(disc.KEY_NAV_EXPORT) is not None:
        report.add(
            "format.nav_export", "Qinertia ascii-output.txt", Severity.FAIL,
            "cannot parse export without utcTime.txt (needed for the UTC date anchor)",
        )
    return pr


# ---------------------------------------------------------------------------
# Layer 3 — content
# ---------------------------------------------------------------------------

def leading_recovered(report: QCReport) -> int:
    """How many pre-collection triggers were prepended to this run's train.

    process_run() recovers them from the Qinertia event export and reports the
    count on align.pre_collection_triggers BEFORE check_content runs, so the
    report is the record of what the trigger list actually contains.
    """
    for c in report.checks:
        if c.check_id == "align.pre_collection_triggers":
            return int(c.values.get("n_recovered", 0) or 0)
    return 0


def trigger_gaps(triggers: TriggerData, skip_leading: int = 0) -> list[tuple[float, float]]:
    """Every stretch of the run with no trigger, as (start_m, end_m) measured
    from the FIRST TRIGGER of the run.

    triggers.dist_m is absolute along-track distance from the start of the
    Qinertia export, which on a full-session export is thousands of metres
    before this run began. Rebasing here, once, is what stops "at 2169 m into
    the run" being printed for a 330 m run - it was reported that way before
    this function existed, and it is why both callers share it.

    `skip_leading` is the number of recovered pre-collection triggers at
    the head of the train - see the comment on the filter below.
    """
    dist = np.asarray(triggers.dist_m, dtype=np.float64)
    spacing = np.asarray(triggers.spacing_m, dtype=np.float64)
    if len(spacing) == 0 or len(dist) == 0:
        return []
    base = float(dist[0])
    over = np.where(np.isfinite(spacing) & (spacing > MAX_TRIGGER_GAP_M))[0]
    # Intervals that START inside the recovered pre-collection prefix are not
    # dropouts. Those triggers fired before ACS began logging, while the cart
    # was being lined up on the section, so the distance between the last one
    # and the first logged trigger is however far the operator rolled - not a
    # camera fault. On 20260824.101313 that interval is 2.19 m and this check
    # called it "about 2 trigger(s) never fired". ACS's own QC_Video.csv
    # listed nothing wrong with that run, which is how the false positive was
    # caught: a second witness is worth more than a tighter limit.
    over = [int(i) for i in over if i >= skip_leading]
    return [(float(dist[i] - base), float(dist[i + 1] - base)) for i in over]


def check_acs_qc_video(pr: ParsedRun, report: QCReport,
                       triggers: TriggerData | None) -> None:
    """Cross-check our trigger dropouts against ACS's own QC_Video.csv.

    Two systems watched the same cameras. ACS counted the images it asked for
    against the images it got; we measure the distance between consecutive
    triggers in the corrected export.

    COMPARE AMOUNTS, NOT PLACES. ACS names every image `ordinal x 750 mm`, so
    an image's name is how many came before it, not where it was taken. Its
    QC_Video row is arithmetic on that: Begin Chainage is (images it got) x
    750 mm and End Chainage is the Daily file's CollLength, so the row is the
    shortfall booked against the tail of the section. Worked through on
    20260819.190301, where every number lands exactly:

        images ACS got         436
        436 x 750 mm       327,000 mm   = its Begin Chainage 0.327
        CollLength         331,654 mm   = its End Chainage 0.331654491
        shortfall            4,654 mm   = 7 image slots

    and the same arithmetic explains why the three clean runs that day have no
    row at all (each within one image of its CollLength). A mid-run dropout
    pulls every later name backwards, so the deficit always surfaces at the
    end. ACS therefore knows HOW MUCH was lost and cannot know WHERE.

    We know where: the 4.798 m gap sits at 76 m into that run, in the trigger
    train and in the renamed filenames of both cameras independently. So the
    two are not rivals - ACS is the second opinion on the amount, and this app
    is the only source for the location. Comparing the positions produced a
    250 m "disagreement" on the one run where they actually agreed, which is a
    false alarm on precisely the case the check exists for.

      amounts agree     -> PASS. The hole itself is reported once, by
                           content.trigger_gap; repeating it here would be the
                           same defect counted twice.
      ACS short, we saw
      nothing           -> WARN. We are blind to something real, and ACS is the
                           system that actually asked for the picture.
      we saw a gap, ACS
      is not short      -> WARN. Either ACS cannot see it, or our gap is an
                           artefact of the corrected export.
      both, but the
      amounts differ    -> WARN. Two different defects, or one of us is
                           measuring it wrong.

    Never a FAIL, and it blocks nothing. A disagreement between two QC systems
    is a reason for a human to look, not a reason to withhold positions we have
    every other reason to believe.
    """
    from .daily import find_qc_video_file, read_qc_video, video_gaps_for_run

    cid, name = "content.acs_qc_video", "ACS QC_Video cross-check"
    path = find_qc_video_file(Path(pr.run.root), pr.run.run_id)
    if path is None:
        # NOT a pass. "ACS reports no missing images" and "ACS never told us"
        # are different statements and must not print the same.
        report.add(cid, name, Severity.INFO,
                   "no QC_Video.csv in the day folder - nothing to cross-check "
                   "against (ACS writes it beside Daily_<van>_<day>.csv)")
        return

    acs = video_gaps_for_run(read_qc_video(path), pr.run.run_id)
    if triggers is None:
        report.add(cid, name, Severity.INFO,
                   f"{len(acs)} missing-image row(s) in {path.name} for this run; "
                   "no trigger data on our side to compare them against",
                   n_acs=len(acs))
        return

    ours = trigger_gaps(triggers, leading_recovered(report))

    # ACS writes one row PER CAMERA VIEW for the same shortfall - 20260819 has
    # an identical ROW row and Rear row. Summing them raw would double the
    # loss, so divide by the number of views to get the loss per camera, which
    # is what our trigger gaps measure (one trigger, all cameras).
    views = max(1, len({g.view for g in acs}))
    acs_len = sum(g.length_m for g in acs) / views
    acs_imgs = sum(g.count for g in acs) / views
    our_len = sum(b - a for a, b in ours)
    where = ""
    if ours:
        a, b = max(ours, key=lambda g: g[1] - g[0])
        where = f" at {a:.0f} m into the run"
    vals = dict(n_acs=len(acs), n_ours=len(ours),
                acs_len_m=acs_len, our_len_m=our_len)

    if not acs and not ours:
        report.add(cid, name, Severity.PASS,
                   f"agrees with ACS: {path.name} lists no missing images for this "
                   "run, and no trigger gap was found", **vals)
    elif acs and not ours:
        g = acs[0]
        report.add(cid, name, Severity.WARN,
                   f"ACS is {acs_len:.2f} m short ({acs_imgs:.0f} image(s) per camera, "
                   f"{g.first_file} to {g.last_file}) and this app found no trigger "
                   "gap at all. ACS is the system that asked for those pictures, so "
                   "treat its count as the one to explain. Note ACS cannot say WHERE "
                   "- its chainage is a count, booked against the end of the section.",
                   **vals)
    elif ours and not acs:
        # INFO (2026-11-20): the hole itself is content.trigger_gap's WARN
        report.add(cid, name, Severity.INFO,
                   f"this app found {len(ours)} trigger gap(s) totalling "
                   f"{our_len:.2f} m{where}, and ACS reports nothing missing for this "
                   "run. Either ACS cannot see it, or the gap is an artefact of the "
                   "corrected export rather than a real dropout.", **vals)
    elif abs(acs_len - our_len) <= ACS_LENGTH_MATCH_M:
        report.add(cid, name, Severity.PASS,
                   f"agrees with ACS: {acs_len:.2f} m short by ACS's count "
                   f"({acs_imgs:.0f} image(s) per camera), found as {our_len:.2f} m "
                   f"of trigger gap{where}. ACS has the amount, this app has the "
                   "place (reported by content.trigger_gap).", **vals)
    else:
        report.add(cid, name, Severity.WARN,
                   f"ACS and this app disagree on how much is missing: ACS "
                   f"{acs_len:.2f} m ({acs_imgs:.0f} image(s) per camera), this app "
                   f"{our_len:.2f} m across {len(ours)} gap(s){where}. More than one "
                   f"image ({ACS_LENGTH_MATCH_M:.2f} m) apart, so this is not the "
                   "two systems rounding differently.", **vals)


def merge_shared_dmi(report: QCReport) -> None:
    """Both Gocators are fed the same DMI pulses off a Y-split, so one wheel
    event is reported twice — once per sensor — and reads like two faults.

    Confirmed on 20260821.130056 (Derek, 2026-09-13, "both lasers get the same
    DMI pulses it is a y connector?"): L and R both stepped -102 counts at the
    SAME encoder value 3236154, 34 microseconds apart, and across the run the
    two encoder readings never differed by more than one count at a shared
    timestamp. The two findings differed only in profile index, because the
    sensors start logging a moment apart — which is exactly what made it look
    like two problems.

    Collapse the pair into one DMI finding. If the two sides disagree about
    what happened, they are NOT merged: that would be a genuinely different
    fault (one encoder feed misbehaving on its own) and it must stay visible
    as two rows.
    """
    by_id = {c.check_id: c for c in report.checks}
    left = by_id.get("content.gocator_L_encoder")
    right = by_id.get("content.gocator_R_encoder")
    if left is None or right is None:
        return
    if left.severity is Severity.PASS or right.severity is Severity.PASS:
        return
    le, re_ = left.values.get("drop_encoders"), right.values.get("drop_encoders")
    if not le or not re_ or set(le) != set(re_):
        return          # different events per side — a real asymmetry, keep both
    if left.values.get("worst_counts") != right.values.get("worst_counts"):
        return
    merged = QCCheck(
        "content.dmi_encoder", "DMI encoder",
        left.severity,
        left.message.replace("wheel encoder", "wheel encoder (shared DMI)", 1)
        + " Seen identically on both lasers, which share the DMI feed, so this"
          " is one wheel event and not two faults.",
        dict(left.values, sides="L+R"),
        None, left.impact_pct, left.worst_defect_m, left.lead_in,
    )
    # Identity, not equality: QCCheck is a plain dataclass, so `!=` compares
    # field by field and could drop an unrelated check that happens to match.
    report.checks = [c for c in report.checks if c is not left and c is not right]
    report.checks.append(merged)


def _encoder_step(*gocs) -> float | None:
    """Median encoder tics between consecutive profiles, from the first of
    these laser files that has two or more; None when none does."""
    for g in gocs:
        if g is None or len(g) < 2:
            continue
        d = np.diff(np.asarray(g.encoder, dtype=np.float64))
        d = d[d > 0]
        if len(d):
            return float(np.median(d))
    return None


def pairing_offsets(report: QCReport) -> dict:
    """camera -> k (photo n <- trigger n+k) from the pipeline's
    align.camera.<cam>.pairing rows; empty when the pairing was not run."""
    out = {}
    for c in report.checks:
        if c.check_id.startswith("align.camera.") and c.check_id.endswith(".pairing"):
            k = (c.values or {}).get("k")
            if k is not None:
                out[c.check_id[len("align.camera."):-len(".pairing")]] = int(k)
    return out


def _passed_over(report: QCReport, cam: str, with_too_soon: bool = True) -> int:
    """How many pulses took no photo for this camera, from the pipeline's
    rows: the 0.13 s too-soon rule (align.trigger_too_soon) plus what missing
    images mode found (align.camera.<cam>.missing_images). When that camera
    set the too-soon rule aside (from_every_pulse - pipeline's guarded
    fallback, no real run since the echo fix), its
    passed_over list already counts from every pulse and holds them all."""
    mi = next((x.values for x in report.checks
               if x.check_id == f"align.camera.{cam}.missing_images"
               and "passed_over" in (x.values or {})), {})
    n = len(mi.get("passed_over", []))
    if with_too_soon and not mi.get("from_every_pulse"):
        n += sum(len(x.values.get("skipped", [])) for x in report.checks
                 if x.check_id == "align.trigger_too_soon")
    return n


def match_summary(report: QCReport, match, n_images: int) -> str:
    """The one-line pairing for a run summary. "match k=-5" was photos minus
    triggers, which read like the pairing and was not (094844: k=-5 while
    Rear was photo n = trigger n+4). Says the pairing per camera and how it
    was decided; falls back to the old count line for a camera with no
    trigger delay (no pairing row)."""
    rows = [c for c in report.checks
            if c.check_id.startswith("align.camera.") and c.check_id.endswith(".pairing")
            and (c.values or {}).get("k") is not None]
    if not rows:
        return (f"match k={match.shift_k:+d}, {match.n_matched}/{n_images} images")
    parts = []
    for c in rows:
        cam = c.check_id[len("align.camera."):-len(".pairing")]
        v = c.values
        how = {"camera log": "camera log", "camera start": "camera start",
               "assumed": "assumed"}.get(v.get("method"), v.get("method", ""))
        if v.get("method") == "camera start" and not v.get("confident"):
            how = "estimated"
        parts.append(f"{cam} n{int(v['k']):+d} ({how})")
    return ("pairing photo n = trigger " + ", ".join(parts)
            + f"; {match.n_matched}/{n_images} images matched")


def check_content(pr: ParsedRun, report: QCReport,
                  triggers: TriggerData | None = None,
                  ptp_l: PtpOffsetResult | None = None,
                  ptp_r: PtpOffsetResult | None = None) -> None:
    # The DMI calibration the van collected with, from ACS's Settings file
    # for the day. It turns Gocator encoder counts into mm for the wording of
    # the encoder check below and nothing else - no position depends on it.
    from .acs_settings import dmi_for_run
    acs_dmi, dmi_why = dmi_for_run(pr.run.root, pr.run.run_id)
    counts_per_m = acs_dmi.gocator_counts_per_m if acs_dmi else None
    report.add("content.acs_dmi", "ACS DMI calibration", Severity.INFO,
               acs_dmi.describe() if acs_dmi else
               f"{dmi_why} - encoder steps are given in counts, not mm",
               pulses_per_m=acs_dmi.pulses_per_m if acs_dmi else None,
               effective=acs_dmi.effective if acs_dmi else "",
               gocator_mm_per_tick=acs_dmi.gocator_mm_per_tick if acs_dmi else None)

    # Every camera fires on the SAME trigger, so every camera must hold the
    # same number of photographs. When they disagree, one of them has lost
    # files — and that is worth saying by name, because the alternative is
    # what actually happened on 20260824_revruns_FullProcessingRun: Rear held
    # 38 where ROW held 43, and the only thing the report said was "image/
    # trigger count difference is -5", which names neither the camera nor the
    # number it should have been.
    #
    # Counts INCLUDE BeforeCollection: those images belong to the run, they
    # are just filed away, and a camera whose footprint reaches further back
    # sets aside more of them (ROW's arm is 0.76 m longer than Rear's, so it
    # routinely sets aside one more). Comparing only what is left in the
    # camera folder would fire on that every single run.
    counts = {name: len(im) + getattr(im, "n_set_aside", 0)
              for name, im in (pr.cameras or {}).items()}
    # A camera that was ready later missed more triggers at the start, so it
    # holds fewer photos and that is not a loss. With photo n <- trigger n+k
    # (core/cameralog.py, run by the pipeline before this check), photos + k
    # is the same for every camera when the cameras stop together:
    # 20261014.094844 Rear 323 + 4 = ROW 325 + 2 (Derek, 2026-10-20).
    pairing = pairing_offsets(report)
    # Missing images mode: a camera can also have passed over pulses the
    # other one photographed (20261101.093228: Rear one more than ROW).
    # Pulses that took no photo are counted the same way for every camera
    # (too-soon rule + missing images mode), so a camera that set the too-soon
    # rule aside (pipeline's fallback) compares fairly with one that did not.
    every = any(x.values.get("from_every_pulse") for x in report.checks
                if x.check_id.endswith(".missing_images"))
    passed_cam = {c: _passed_over(report, c, with_too_soon=every) for c in counts}
    explained = (len(set(counts.values())) > 1 and set(counts) <= set(pairing)
                 and len({counts[c] + pairing[c] + passed_cam[c] for c in counts}) == 1)
    if explained:
        detail = ", ".join(f"{n}: {c} (photo n = trigger n{pairing[n]:+d}"
                           + (f", {passed_cam[n]} pulse(s) with no photo" if passed_cam[n] else "")
                           + ")" for n, c in sorted(counts.items()))
        report.add(
            "content.camera_counts", "Cameras hold the same image count",
            Severity.PASS,
            f"cameras differ ({detail}) - explained by the pairing: the camera "
            "with fewer photos was ready later and missed more triggers at the "
            "start. Nothing is missing",
            counts=counts, explained=True,
        )
    elif len(set(counts.values())) > 1:
        detail = ", ".join(f"{n}: {c}" for n, c in sorted(counts.items()))
        short = min(counts, key=counts.get)
        report.add(
            "content.camera_counts", "Cameras hold the same image count",
            Severity.WARN,
            f"cameras disagree ({detail}) — every camera fires on the same "
            f"trigger, so {short} is missing {max(counts.values()) - counts[short]} "
            "image(s). Check for files left mid-rename or a failed copy",
            counts=counts,
        )
    elif counts:
        report.add("content.camera_counts", "Cameras hold the same image count",
                   Severity.PASS,
                   f"{len(counts)} camera(s), {next(iter(counts.values()))} images each",
                   counts=counts)

    # Sequence continuity, for EVERY camera. The primary keeps the original
    # check id so existing readers still find it; the others get their own.
    # A hole here is the dangerous kind of loss: matching is tail-anchored, so
    # images missing from the START line up anyway, but a gap in the MIDDLE
    # shifts everything before it against the triggers.
    for cam_name, cam_images in sorted((pr.cameras or {}).items()):
        if pr.images is not None and cam_images is pr.images:
            continue
        gaps = cam_images.sequence_gaps(IMAGE_STEP_MM)
        report.add(
            f"content.image_sequence.{cam_name}", f"Image sequence ({cam_name})",
            Severity.WARN if gaps else Severity.PASS,
            (f"{len(gaps)} missing counter(s) in the {IMAGE_STEP_MM} mm sequence "
             f"(first few: {gaps[:5]})" if gaps else
             f"{len(cam_images)} images, continuous {IMAGE_STEP_MM} mm steps"),
            missing=gaps,
        )

    # Images: sequence continuity + first/last readable
    if pr.images is not None:
        gaps = pr.images.sequence_gaps(IMAGE_STEP_MM)
        if gaps:
            report.add(
                "content.image_sequence", "Image sequence", Severity.WARN,
                f"{len(gaps)} missing counter(s) in the {IMAGE_STEP_MM} mm sequence "
                f"(first few: {gaps[:5]})", missing=gaps,
            )
        else:
            report.add("content.image_sequence", "Image sequence", Severity.PASS,
                       f"{len(pr.images)} images, continuous {IMAGE_STEP_MM} mm steps")
        probe = [0, len(pr.images) - 1] if len(pr.images) > 1 else [0]
        unreadable = [pr.images.files[i] for i in probe if not pr.images.is_readable_jpeg(i)]
        if unreadable:
            report.add("content.image_readable", "Images readable", Severity.FAIL,
                       f"not valid JPEG: {unreadable}")
        else:
            report.add("content.image_readable", "Images readable", Severity.PASS,
                       "first/last images have valid JPEG headers")

    # Trigger count vs image count
    primary = next((n for n, im in (pr.cameras or {}).items() if im is pr.images), None)
    if (pr.images is not None and pr.triggers_sbg_us is not None
            and primary in pairing):
        # With the pairing known, the count is checked against it rather
        # than "small offsets are normal": photo n <- trigger n+k, so the
        # camera should hold n_trg - k photos (094844 Rear: 328 triggers,
        # k=+4 -> 324). A few short at the end is the cameras stopping
        # while still moving; more photos than that is not explained.
        k = pairing[primary]
        n_img = len(pr.images) + int(getattr(pr.images, "n_set_aside", 0) or 0)
        n_trg = len(pr.triggers_sbg_us)
        # pulses already shown to have taken no photo (too soon for the
        # camera, or found by missing images mode) are not "left at the end"
        passed = _passed_over(report, primary)
        n_trg -= passed
        extra = n_img - (n_trg - k)
        ok = -3 <= extra <= 0
        report.add(
            "content.trigger_count", "Trigger vs image count",
            Severity.PASS if ok else Severity.WARN,
            f"{n_trg} triggers"
            + (f" (after {passed} that took no photo)" if passed else "")
            + f", {n_img} {primary} photos, photo n = trigger n{k:+d}: "
            + ("counts fit" if extra == 0 else
               f"{-extra} trigger(s) at the end got no photo (cameras stopped "
               "while moving)" if extra < 0 else
               f"{extra} photo(s) more than the pairing explains")
            + ("" if ok else " - check this run"),
            n_triggers=n_trg, n_images=n_img, k=k, extra=extra,
        )
    elif pr.images is not None and pr.triggers_sbg_us is not None:
        n_img, n_trg = len(pr.images), len(pr.triggers_sbg_us)
        sev = Severity.PASS if abs(n_img - n_trg) <= 3 else Severity.WARN
        report.add(
            "content.trigger_count", "Trigger vs image count", sev,
            f"{n_trg} triggers vs {n_img} images (off-by-{abs(n_img - n_trg)}; "
            "small offsets are normal — the matcher resolves them)",
            n_triggers=n_trg, n_images=n_img,
        )

    # utcTime continuity + trigger coverage
    if pr.utc is not None:
        gap = pr.utc.max_gap_s
        sev = Severity.PASS if gap <= 2.0 else Severity.WARN
        report.add("content.utc_gap", "utcTime continuity", sev,
                   f"max gap {gap:.2f} s (limit 2 s)", max_gap_s=gap)
        if pr.triggers_sbg_us is not None and len(pr.triggers_sbg_us):
            lo, hi = int(pr.triggers_sbg_us[0]), int(pr.triggers_sbg_us[-1])
            past = max(0.0, (pr.utc.sbg_us[0] - lo) / 1e6, (hi - pr.utc.sbg_us[-1]) / 1e6)
            # Under a couple of seconds past the 1-per-second table is just the
            # last pulse falling between rows: the SBG clock is steady, so the
            # stretch costs microseconds. Not worth a person's time (Derek,
            # 2026-11-20 - 24 runs of BuggyProcessed, worst 0.82 s). Further
            # out means the table is cut short (e.g. zero-filled, Oct 19).
            report.add(
                "content.utc_covers_triggers", "utcTime covers triggers",
                Severity.PASS if past <= UTC_EDGE_OK_S else Severity.WARN,
                (f"trigger times inside the utcTime table (or within {past:.2f} s of "
                 "its edge)") if past <= UTC_EDGE_OK_S else
                (f"triggers run {past:.1f} s past the utcTime table's edge - the "
                 "table looks cut short; times out there are extrapolated"),
                past_edge_s=round(past, 3),
            )

    # Ruler checks (along-track distance from the CORRECTED export)
    if pr.nav is not None and triggers is not None and len(triggers.dist_m):
        expect = len(triggers.dist_m) * TRIGGER_SPACING_M
        span = float(triggers.dist_m[-1] - triggers.dist_m[0]) + TRIGGER_SPACING_M
        dev = abs(span - expect) / expect * 100 if expect else 0.0
        sev = Severity.PASS if dev <= 5.0 else Severity.WARN
        report.add("content.trigger_span", "Trigger span (export ruler)", sev,
                   f"{span:.2f} m vs {expect:.2f} m expected from trigger count ({dev:.1f}% off)",
                   span_m=span, expected_m=expect)
        # Never a WARN (Derek, 2026-11-20): the spread is the live SBG
        # distance vs the final track, a few cm a step (BuggyProcessed: median
        # 0.738-0.750 m on every run, 77-95% within 5 cm), and no photo moves
        # by it. A hole is content.trigger_gap; a wrong trigger distance is
        # content.trigger_span.
        sev = Severity.PASS
        report.add("content.trigger_spacing", "Trigger spacing", sev, triggers.message,
                   ok_frac=triggers.spacing_ok_frac)

        # The gap the FRACTION above cannot see.
        #
        # spacing_ok_frac asks "what proportion of intervals are the right
        # size", so one enormous interval is 1/435 of a run and sails past a
        # 95% limit. On 20260819.190301 the camera stopped firing for 3.456 s
        # while the cart drove on at 1.40 m/s: a 4.8 m stretch of sidewalk with
        # no photographs, and every ratio-based check in the app reported that
        # run as fine. The only thing that pointed at it was
        # align.counter_scale, and only because the flat 750 mm counter step
        # against 4797 mm of real travel wrecked a straight-line fit.
        #
        # THE LASERS ARE NOT AFFECTED, and this check must not say they are.
        # The Gocators are triggered off the wheel encoder, not off the camera
        # sync line, so a camera dropout costs images only. Measured over that
        # exact window on 2026-09-01: 205 profiles per side between 75.8 and
        # 80.7 m, 24.2 mm worst spacing, zero holes - full density straight
        # through the hole in the photographs. I had this wrong when the check
        # was written and it said "no images and no profiles"; the laser's own
        # coverage is content.gocator_*_coverage and nothing else.
        #
        # So this asks the question directly: is there a hole, and where. It
        # is the same lesson as gocator_*_coverage — a proportion hides a
        # single large defect, and the defect is the thing that matters.
        gaps = np.asarray(triggers.spacing_m, dtype=np.float64)
        gaps = gaps[np.isfinite(gaps)]
        if len(gaps):
            worst = float(np.max(gaps))
            over = trigger_gaps(triggers, leading_recovered(report))
            missed = int(round(worst / TRIGGER_SPACING_M)) - 1
            where = ""
            if over:
                biggest = max(over, key=lambda g: g[1] - g[0])
                where = f" at {biggest[0]:.0f} m into the run"
            report.add(
                "content.trigger_gap", "Trigger dropouts",
                Severity.WARN if over else Severity.PASS,
                (f"{len(over)} gap(s) over {MAX_TRIGGER_GAP_M:.1f} m; worst "
                 f"{worst:.2f} m{where} — about {missed} trigger(s) never fired, "
                 "so that stretch has no images. The lasers run off the wheel "
                 "encoder, not the camera sync, so their profiles are unaffected "
                 "- see content.gocator_*_coverage"
                 if over else
                 f"no gap over {MAX_TRIGGER_GAP_M:.1f} m (worst {worst:.2f} m)"),
                n_gaps=len(over), worst_gap_m=worst,
            )

    check_acs_qc_video(pr, report, triggers)

    # Realtime-vs-postprocessed distance cross-check.
    #
    # WHAT THESE TWO ARE (verified with Derek 2026-08-20 — do not "simplify"):
    # DmiStationEx is the SBG's own ESTIMATED travelled distance. The raw wheel
    # encoder counts are never logged: the shared encoder aids the SBG's Kalman
    # filter and fires the camera triggers, but post-processing only outputs
    # velocity. So this compares two ESTIMATES — SBG realtime vs Qinertia
    # postprocessed — not a wheel against a solution.
    #
    # WHY THE MOVING WINDOW: over the whole logged window this is dominated by
    # GNSS noise integrated while the cart sits parked. On 20260817_revrus3 the
    # export invented 10-12 m during ~37 s of parking, which read as "14% apart"
    # and looked like a hardware fault. It is not.
    #
    # The trigger window alone is not enough, because parking happens INSIDE
    # it. The SBG fires the camera every 0.750 m of realtime travel, so the
    # run's first trigger fires as the cart is manoeuvred into place and then
    # the cart can sit still for a long time before the run proper begins —
    # 156 s on 20260824.101313, during which the SBG advanced 0.01 m and the
    # export accumulated 1.50 m of wander. That single dead slice was the
    # whole of the 4.40% this check reported on that run. Skip the stall and
    # every run of 20260824 lands inside 0.7%.
    #
    # The stall is found on the SBG's own DISTANCE rather than its speed: the
    # question being asked is precisely "when did the SBG start counting
    # travel", and the trigger fires on the last moving sample before the
    # cart is set down, so a speed test can be satisfied by that one sample
    # and skip nothing.
    road_speed = False
    if pr.dmi is not None:
        fastest, secs = _fastest_stretch(pr.dmi)
        road_speed = fastest > CART_SPEED_MAX_MS
        report.add(
            "content.cart_speed", "Cart speed",
            Severity.WARN if road_speed else Severity.PASS,
            (f"the cart moved at road speed: up to {fastest:.1f} m/s "
             f"({fastest * 3.6:.0f} km/h), {secs} s above {CART_SPEED_MAX_MS:.0f} m/s. "
             "A sidewalk run tops out near 5 m/s. At this speed the cameras "
             "skip triggers and the lasers cannot keep up, so this is "
             "probably not a survey run (the cart carried on a vehicle?)"
             if road_speed else
             f"fastest {CART_SPEED_WINDOW_S:.0f} s: {fastest:.1f} m/s "
             f"(limit {CART_SPEED_MAX_MS:.0f} m/s)"),
            max_speed_ms=fastest, seconds_over=secs,
        )

    if pr.dmi is not None and pr.nav is not None:
        if triggers is not None and len(triggers.utc_s) > 1:
            a, b = float(triggers.utc_s[0]), float(triggers.utc_s[-1])
            # end of any stall at the head of the window
            win = (pr.dmi.epoch_s >= a) & (pr.dmi.epoch_s <= b)
            d0 = float(pr.dmi.dist_at(a))
            stalled = win & (pr.dmi.dist_m - d0 <= STALL_M)
            a_mov = float(pr.dmi.epoch_s[stalled][-1]) if np.any(stalled) else a
            parked_s = a_mov - a
            nav_covers = float(pr.nav.epoch_s[0]) <= a_mov and b <= float(pr.nav.epoch_s[-1])
            if b - a_mov > 5.0 and nav_covers:
                sbg = float(pr.dmi.dist_at(b) - pr.dmi.dist_at(a_mov))
                export = float(pr.nav.dist_at(b) - pr.nav.dist_at(a_mov))
                dev = abs(sbg - export) / max(abs(export), 1e-9) * 100
                # 2-5% apart is the realtime solution being the realtime
                # solution: 20 of 36 runs once the DMI file was read again
                # (2026-11-20), and nothing is placed from it. Over 5% is
                # worth a look (a wrong session or a bad export).
                sev = Severity.PASS if dev <= 2.0 else (
                    Severity.INFO if dev <= REALTIME_VS_EXPORT_WARN_PCT else Severity.WARN)
                held = (f", ignoring {parked_s:.0f} s parked at the start"
                        if parked_s > 1.0 else "")
                report.add(
                    "content.realtime_vs_export", "SBG realtime vs postprocessed distance", sev,
                    f"over the moving window: SBG {sbg:.2f} m vs export {export:.2f} m "
                    f"({dev:.2f}% apart{held}; both are estimates, placement uses "
                    "the export)",
                    sbg_m=sbg, export_m=export, dev_pct=dev, parked_s=parked_s,
                )
            # Phantom distance before collection starts: a GNSS-quality signal,
            # never a hardware fault. Reported separately so it cannot be
            # mistaken for one.
            lead_lo = max(float(pr.dmi.epoch_s[0]), float(pr.nav.epoch_s[0]))
            if a - lead_lo > 5.0:
                moved = float(pr.dmi.dist_at(a) - pr.dmi.dist_at(lead_lo))
                drifted = float(pr.nav.dist_at(a) - pr.nav.dist_at(lead_lo))
                phantom = drifted - moved
                # Not actionable, so not a warning. It is normal GNSS
                # behaviour while the cart stands still, it is entirely
                # BEFORE the first trigger, and nothing is placed from it:
                # images are positioned from absolute lat/lon at their own
                # trigger time, and the only consumer of cumulative distance
                # uses differences, which a constant offset cancels out of.
                # The one thing that used to reach back into this window —
                # the section-start anchor — no longer can (core.rename).
                sev = Severity.PASS
                report.add(
                    "content.nav_settling", "Nav solution before collection", sev,
                    f"in the {a - lead_lo:.0f} s before the first trigger the cart moved "
                    f"{moved:.2f} m but the export accumulated {drifted:.2f} m "
                    f"({phantom:+.2f} m of position noise). Harmless for placement — it is "
                    f"outside the run — but it indicates how well converged the solution was.",
                    phantom_m=phantom, moved_m=moved, lead_s=a - lead_lo,
                )

    # Gocator checks
    for side, goc, ptp in (("L", pr.gocator_l, ptp_l), ("R", pr.gocator_r, ptp_r)):
        if goc is None:
            continue
        # This laser's arm has to be IN the file. Without it the profiles
        # would be stamped at the IMU, 0.3575 m from the wheelpath - and
        # until 2026-09-02 that is exactly what an unlisted side got, as
        # zeros. When the file itself is missing, format.lever_arms has
        # already failed the whole run and this row would only repeat it.
        if pr.lever_arms is not None:
            arm = pr.lever_arms.get(side)
            report.add(
                f"content.gocator_{side}_arm", f"Gocator {side} lever arm",
                Severity.PASS if arm is not None else Severity.FAIL,
                (f"arm (X {arm[0]:+.4f}, Y {arm[1]:+.4f}, Z {arm[2]:+.4f}) m from the file"
                 if arm is not None else
                 f"no 'Gocator {'left' if side == 'L' else 'right'}' section in the "
                 "lever-arm file - this laser's GPS columns are held until it has one"),
                blocks=(f"gocator_{side}",), arm=arm,
            )
        frame_gaps = int(np.sum(np.diff(goc.frame) != 1))
        if frame_gaps:
            report.add(f"content.gocator_{side}_frames", f"Gocator {side} frame continuity",
                       Severity.WARN, f"{frame_gaps} frameIndex gap(s)", gaps=frame_gaps)
        else:
            report.add(f"content.gocator_{side}_frames", f"Gocator {side} frame continuity",
                       Severity.PASS, f"{len(goc)} frames, continuous")
        de = np.diff(goc.encoder.astype(np.int64))
        drops = np.where(de < 0)[0]
        if len(drops):
            worst = int(de.min())
            # A drop confined to the last profiles is the logger stopping, not
            # travel. Seen on 20260817.180042: one -6528-count step on the final
            # profile of BOTH sensors at once (Derek, 2026-08-20).
            terminal_only = bool(np.all(drops >= len(de) - 2))
            first, last = int(drops[0]), int(drops[-1])
            # WHERE the decreases are, not a two-way verdict about them.
            # This used to print "1 encoder decrease(s) ... spread through the
            # run", which is a contradiction: one event is somewhere, it is not
            # spread.
            #
            # And distance into the run beats a profile index every time.
            # "440 m into a 465 m run" is a place you can drive to; "profile
            # 18435 of 19479" is a number the reader has to do arithmetic on
            # (Derek, 2026-09-13: "the warnings are hard to understand").
            # Counts become metres only through the DMI calibration the van
            # collected with (ACS's Settings file for the day). Without it the
            # place is given as a share of the run - never from a built-in
            # number, which is how the old cart's scale ended up on a new van.
            # ...and only when this laser's own encoder agrees with it. The
            # Gocator counting every edge (ACS x 4) held on ARAN104 from
            # 2026-08-16 and on ARANSW1, but NOT in July / early August, when
            # the sensor was set up differently (0.64-0.66 of ACS x 4). So the
            # encoder span is checked against the distance the trajectory
            # travelled while it was logging; more than 5% apart and the mm
            # figures are left out rather than printed wrong.
            side_cpm = counts_per_m
            scale_note = ""
            if side_cpm and ptp is not None and ptp.passed and pr.nav is not None:
                dd = gocator_distances(goc, ptp, pr.nav)
                dd = dd[np.isfinite(dd)]
                travel = float(dd.max() - dd.min()) if len(dd) else 0.0
                span = float(int(goc.encoder[-1]) - int(goc.encoder[0]))
                if travel > 20.0 and span > 0:
                    seen = span / travel
                    if abs(seen / side_cpm - 1.0) > 0.05:
                        scale_note = (f" Distances left out: ACS DMI x 4 is "
                                      f"{side_cpm:.0f} counts/m but this laser's "
                                      f"encoder ran {seen:.0f} counts/m along the "
                                      f"trajectory.")
                        side_cpm = None
            n_de = max(len(de), 1)
            pct_first = 100.0 * first / n_de
            pct_last = 100.0 * last / n_de
            if side_cpm:
                span_m = float(int(goc.encoder[-1]) - int(goc.encoder[0])) / side_cpm
                at_m = span_m * first / n_de
                last_m = span_m * last / n_de
                if len(drops) > 1 and round(at_m) == round(last_m):
                    where = (f"{len(drops)} times at {at_m:.0f} m into a "
                             f"{span_m:.0f} m run ({pct_first:.0f}% through)")
                elif len(drops) == 1:
                    where = (f"at {at_m:.0f} m into a {span_m:.0f} m run "
                             f"({pct_first:.0f}% through)")
                else:
                    where = (f"{len(drops)} of them, between {at_m:.0f} m and "
                             f"{span_m * last / n_de:.0f} m into a "
                             f"{span_m:.0f} m run")
            elif len(drops) == 1:
                where = f"{pct_first:.0f}% through the run"
            else:
                where = (f"{len(drops)} of them, between {pct_first:.0f}% and "
                         f"{pct_last:.0f}% through the run")
            # One trigger interval backwards is the signature of the wheel
            # dithering across a pulse edge while the vehicle is nearly
            # stopped, not of the vehicle rolling back: a real roll-back is
            # some arbitrary distance, this is exactly one notch. Verified on
            # 20260821.130056, where the profile either side of the step was
            # 1.2 s apart against ~0.1 s everywhere else, and the same encoder
            # value appears twice (Derek + Claude, 2026-09-13).
            notch = int(round(np.median(de[de > 0]))) if np.any(de > 0) else 0
            one_notch = notch and abs(abs(worst) - notch) <= 1
            if terminal_only:
                why = "on the final profiles, so the logger stopping rather than travel"
            elif one_notch:
                why = ("exactly one trigger notch backwards, which is the wheel "
                       "dithering on a pulse edge while nearly stopped — it "
                       "leaves a duplicate scan line, not a gap")
            elif len(drops) == 1:
                why = "a single step back and nothing else, so a lost count"
            else:
                why = "spread through the run, so check for reverse travel or lost counts"
            dupes = len(drops) if one_notch else 0
            msg = (f"wheel encoder ticked backwards {where}; largest {worst} counts"
                   + (f" (~{abs(worst) / side_cpm * 1000:.0f} mm)"
                      if side_cpm else "")
                   + f" — {why}. "
                   f"Profile positions come from PTP time, not the encoder, so "
                   f"nothing moves"
                   + (f"; leaves {dupes} duplicate scan line(s) out of {len(goc)}."
                      if dupes else ".")
                   + scale_note)
            # INFO (Derek, 2026-11-20): nothing moves - encoder health is a
            # hardware question for the buggy's QC, not this report
            report.add(f"content.gocator_{side}_encoder", f"Gocator {side} encoder",
                       Severity.INFO, msg,
                       # The encoder is a health signal, not a position source.
                       # Whatever it does, the deliverable is untouched.
                       impact_pct=0.0, worst_defect_m=0.0,
                       n_drops=len(drops), worst_counts=worst,
                       terminal_only=terminal_only, one_notch=bool(one_notch),
                       # for the L/R merge: the same DMI event lands on both
                       # sensors at the same encoder value
                       drop_encoders=[int(goc.encoder[i + 1]) for i in drops[:8]])
        else:
            report.add(f"content.gocator_{side}_encoder", f"Gocator {side} encoder",
                       Severity.PASS, "encoder monotonic")
        valid_ratio = float(np.median(goc.n_valid / np.maximum(goc.n_points, 1)))
        sev = Severity.PASS if valid_ratio >= 0.5 else Severity.WARN
        report.add(f"content.gocator_{side}_valid", f"Gocator {side} valid points", sev,
                   f"median valid-point ratio {valid_ratio * 100:.0f}% (limit 50%)",
                   valid_ratio=valid_ratio)
        if ptp is not None:
            msg, pct_missing = ptp.message, None
            # An almost empty laser file is a DATA loss, not a timing fault:
            # say how much is missing, in percent (Derek, 2026-10-21, on
            # 20261015.165518: 1 and 3 profiles over a 495 m run, reported as
            # "the fit found 37.000 s ... NOT verified").
            if (int(getattr(ptp, "n_used", PTP_MIN_PROFILES)) < PTP_MIN_PROFILES
                    and triggers is not None and len(triggers.dist_m) > 1):
                travel_m = (float(triggers.dist_m[-1] - triggers.dist_m[0])
                            + TRIGGER_SPACING_M)
                # The profile spacing is MEASURED from the encoder in the files
                # themselves (this laser, else the other one): the "102 tics"
                # of the old cart is 136 on the new van (165518 R: 123648344,
                # 123648480, 123648616 - 23.5 mm, as on the day's other runs).
                ticks = _encoder_step(goc, pr.gocator_l, pr.gocator_r)
                step_m = (ticks / counts_per_m
                          if (ticks and counts_per_m) else None)
                expected = travel_m / step_m if step_m else 0.0
                msg = (f"laser {side} recorded only {len(goc)} profile(s) for a "
                       f"{travel_m:.0f} m run - no laser data to write (percent "
                       "missing unknown: "
                       + ("no ACS DMI calibration for this day" if not counts_per_m
                          else "too few profiles to measure their spacing")
                       + "). The photos do not use the lasers and are not affected")
                if expected > 0:
                    # floored, so 1 profile of 21,090 reads 99.99%, not 100.0%
                    pct_missing = max(0.0, np.floor(
                        10000.0 * (1.0 - len(goc) / expected)) / 100.0)
                    msg = (f"laser {side} recorded {len(goc)} profile(s) for a "
                           f"{travel_m:.0f} m run - {pct_missing:.2f}% of its data is "
                           f"missing (about {expected:,.0f} expected, one every "
                           f"{step_m * 1000:.2f} mm). Its CSV gets no GPS; the photos "
                           "do not use the lasers and are not affected")
            if road_speed and not ptp.passed:
                # not a clock fault: see content.cart_speed
                msg += ("; the cart was moving at road speed (content.cart_speed), "
                        "so the lasers could not keep up - this does not mean "
                        "the laser PTP clock is out")
            report.add(
                f"content.gocator_{side}_ptp", f"Gocator {side} PTP offset",
                Severity.PASS if ptp.passed else Severity.FAIL, msg,
                # only this sensor's own GPS columns depend on this solve
                blocks=(f"gocator_{side}",),
                impact_pct=pct_missing,
                offset_s=ptp.offset_s, r=ptp.r,
                fitted_offset_s=getattr(ptp, "fitted_offset_s", None),
            )
            if pr.nav is not None and ptp.passed and triggers is not None and len(triggers.dist_m):
                # Measured in METRES of section missing, not as a percentage
                # of the run. The loss is always at the START — across all 22
                # sensor-runs of 20260824 the lasers overshot the last trigger
                # every time and never fell short of it — and it is a startup
                # delay, so it is the same physical size whatever the section
                # length. As a percentage the very same 2.4 m gap reads 8% on
                # a 30 m section and 0.8% on a 300 m one, which would hide it
                # on exactly the long sections where it is easiest to miss.
                d = gocator_distances(goc, ptp, pr.nav)
                lead_m = float(np.min(d)) - float(triggers.dist_m[0])
                tail_m = float(triggers.dist_m[-1]) - float(np.max(d))
                missing = max(lead_m, 0.0) + max(tail_m, 0.0)
                sev = (Severity.PASS if missing <= GOCATOR_MAX_MISSING_M
                       else Severity.WARN)
                where = []
                if lead_m > 0.01:
                    where.append(f"{lead_m:.2f} m at the start")
                if tail_m > 0.01:
                    where.append(f"{tail_m:.2f} m at the end")
                # The percentage is for the READER's sense of scale; the metre
                # limit above is still what decides PASS/WARN, for the reason
                # argued at GOCATOR_MAX_MISSING_M. Two different jobs.
                run_m = float(triggers.dist_m[-1]) - float(triggers.dist_m[0])
                pct = 100.0 * missing / run_m if run_m > 0 else None
                # A loss entirely at the head of the run sits in the lead-in,
                # ahead of the section start, and is trimmed downstream — so it
                # costs the client nothing no matter how it measures. A loss at
                # the TAIL is inside the section and is never free.
                in_lead_in = bool(tail_m <= 0.01 and lead_m > 0.0)
                if sev is Severity.WARN and in_lead_in:
                    sev = Severity.INFO     # trimmed downstream (2026-11-20)
                report.add(
                    f"content.gocator_{side}_coverage", f"Gocator {side} section coverage", sev,
                    (f"no profiles for {' and '.join(where)} of the run "
                     f"(limit {GOCATOR_MAX_MISSING_M:.1f} m)"
                     + (f"; that is {pct:.2f}% of {run_m:.0f} m" if pct is not None else "")
                     + (" and it falls in the lead-in, ahead of the section "
                        "start, so it is trimmed downstream" if in_lead_in else "")
                     if where else "profiles span the whole run"),
                    impact_pct=pct, worst_defect_m=missing, lead_in=in_lead_in,
                    missing_m=missing, lead_m=lead_m, tail_m=tail_m,
                )

    # Nav export checks
    if pr.nav is not None:
        if pr.nav.n_dropped_nofix:
            # The count is the whole SESSION's (one export file), so it used to
            # WARN on every run of the session - 56 runs on BuggyProcessed
            # Oct 14-15 - while the rows sat at the session's start or end.
            # WARN only when one is inside this run's trigger span (Derek,
            # 2026-11-20); a gap that matters is also caught by content.nav_gap.
            when = np.asarray(getattr(pr.nav, "nofix_epoch_s", np.empty(0)), dtype=float)
            inside = np.empty(0)
            if triggers is not None and len(triggers.utc_s) and len(when):
                lo, hi = float(triggers.utc_s[0]), float(triggers.utc_s[-1])
                inside = when[(when >= lo) & (when <= hi)]
            if len(inside):
                from datetime import datetime, timezone
                shown = ", ".join(datetime.fromtimestamp(t, tz=timezone.utc).strftime("%H:%M:%S.%f")[:-4]
                                  for t in inside[:5])
                report.add("content.nav_nofix", "Nav no-fix rows", Severity.WARN,
                           f"{len(inside)} unconverged position row(s) dropped from the "
                           f"export INSIDE this run (UTC {shown}"
                           f"{' ...' if len(inside) > 5 else ''}) - the track has a "
                           "hole there; photos near it are placed across the gap",
                           n_dropped=int(len(inside)), n_session=pr.nav.n_dropped_nofix)
            else:
                report.add("content.nav_nofix", "Nav no-fix rows", Severity.INFO,
                           f"{pr.nav.n_dropped_nofix} unconverged position row(s) dropped "
                           "from the session's export, none inside this run",
                           n_dropped=0, n_session=pr.nav.n_dropped_nofix)
        gap = pr.nav.max_gap_s
        sev = Severity.PASS if gap <= 1.0 else Severity.WARN
        report.add("content.nav_gap", "Nav export continuity", sev,
                   f"max gap {gap:.2f} s (limit 1 s)", max_gap_s=gap)
        gps_utc = pr.nav.gps_minus_utc_s
        sev = Severity.PASS if abs(gps_utc - 18.0) <= 1.0 else Severity.WARN
        report.add("content.nav_gps_utc", "Nav GPS-UTC consistency", sev,
                   f"GPS - UTC = {gps_utc:.1f} s (expected 18 s leap offset)", gps_minus_utc=gps_utc)
        lat, lon = pr.nav.lat_deg, pr.nav.lon_deg
        plausible = (
            np.all(np.abs(lat) <= 90) and np.all(np.abs(lon) <= 180)
            and (np.std(lat) > 0 or np.std(lon) > 0)
        )
        report.add("content.nav_plausible", "Nav positions plausible",
                   Severity.PASS if plausible else Severity.FAIL,
                   "lat/lon in bounds and non-constant" if plausible else
                   "positions out of bounds or constant")
        if triggers is not None and len(triggers.utc_s):
            cov = pr.nav.covers(triggers.utc_s)
            n_out = int(np.sum(~cov))
            if n_out == 0:
                report.add("content.nav_covers_triggers", "Nav covers trigger times",
                           Severity.PASS, "all trigger times inside the export window")
            else:
                report.add(
                    "content.nav_covers_triggers", "Nav covers trigger times", Severity.FAIL,
                    f"{n_out}/{len(cov)} trigger times OUTSIDE the export window — "
                    "location lookup never extrapolates; is this the right export for this run?",
                    n_outside=n_out,
                )
        for side, goc, ptp in (("L", pr.gocator_l, ptp_l), ("R", pr.gocator_r, ptp_r)):
            if goc is None or ptp is None or not ptp.passed:
                continue
            utc = goc.ptp_us.astype(np.float64) / 1e6 - ptp.offset_s
            n_out = int(np.sum(~pr.nav.covers(utc)))
            sev = Severity.PASS if n_out == 0 else Severity.FAIL
            report.add(
                f"content.nav_covers_gocator_{side}", f"Nav covers Gocator {side} times", sev,
                "all profile times inside the export window" if n_out == 0 else
                f"{n_out}/{len(utc)} profile times outside the export window",
                # this laser's own columns only: the images are placed from
                # the triggers and never touch the Gocator (same scoping as
                # content.gocator_*_ptp - it was the one laser check that
                # still blocked the whole run)
                blocks=(f"gocator_{side}",),
                n_outside=n_out,
            )

    merge_shared_dmi(report)

    # Calibration sanity
    if pr.calibration is not None:
        cal = pr.calibration
        # NOTE: image-resolution vs calibration is enforced at display time —
        # Undistorter.undistort() raises on a mismatch and the GUI surfaces it.
        # Checking it here would mean decoding a JPEG header inside QC.
        # INFO, never WARN (Derek, 2026-11-20): it is one number for the whole
        # lens calibration, not something about this run, and it does not move
        # any photo - a WARN on every run only buried the real warnings.
        sev = Severity.INFO
        report.add(
            "content.calibration_rms", "Calibration RMS", sev,
            f"RMS reprojection {cal.rms_reprojection_error:.3f} px "
            f"(verdict '{cal.verdict}', serial {cal.serial_number})",
            rms=cal.rms_reprojection_error,
        )
