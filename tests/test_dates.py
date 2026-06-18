"""
Spec-based adversarial tests for shoot-date inference.

The reorganizer routes confidently-detected camera cards into
``{job}/{YYYYMMDD}/Videos/{model}/{cardfolder}``. A wrong {YYYYMMDD} segment
silently files a card under the wrong shoot day. These tests pin the DESIRED
date-inference behavior described in the date SPEC, independent of whatever the
engine currently does.

DATE SPEC (asserted here):
  * A date is valid only if it is a real calendar date AND its year is in
    [2000, current_year + 1]. Invalid / out-of-window candidates are ignored.
  * 8-digit YYYYMMDD / YYYY_MM_DD tokens match only at non-digit boundaries; an
    8-digit run inside a longer digit string is NOT a date.
  * 6-digit YYMMDD embedded in clip filenames -> 20YY, then validated.
  * Per-card priority:
      (a) earliest VALID clip-filename date after dropping outliers
          (> 3 days from the median),
      (b) else a valid ancestor-folder date,
      (c) else the earliest file mtime across ALL of the card's files.
  * A card's report move uses the same date as its video move.

Only CONFIDENTLY-detected cards produce an executable move; uncertain cards are
gated to needs_review and have no move. All scenarios are therefore built on
confident Canon CRM cards (which route to a concrete model folder), with the
date signals (clip-filename dates, ancestor folder names, file mtimes) varied
around them. We then assert the {YYYYMMDD} segment of the card's video (and,
for S9, report) move destination.

Current year for the window check is 2026 (the suite's "now").

Every test builds a fake card tree of tiny stub files in a tempfile.mkdtemp()
tree and removes it in tearDown. No real media, no live Resolve.
"""

import os
import shutil
import tempfile
import unittest
from datetime import datetime

import tests  # noqa: F401  — bootstraps sys.path to the PythonBridge dir
from resolve_proxy_transcode import scan_input_folder, build_reorganize_plan
from tests import fixtures as fx


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _plan_dict(plan):
    return plan.to_dict() if hasattr(plan, "to_dict") else plan


def _video_moves(plan):
    """Executable video moves, normalized to dicts (excludes report folders)."""
    out = []
    for m in _plan_dict(plan).get("moves", []) or []:
        d = m if isinstance(m, dict) else {
            "source": m.source,
            "destination": m.destination,
            "media_type": m.media_type,
            "camera_model": m.camera_model,
            "date": m.date,
        }
        if d.get("media_type") == "video":
            out.append(d)
    return out


def _is_report_move(move):
    dest = os.path.normpath(move["destination"])
    return os.path.basename(dest).endswith("_Reports")


def _date_segment(move):
    """The {YYYYMMDD} folder segment of a move destination.

    Destination is .../{job}/{date}/Videos/{model}/{cardfolder}[ _Reports].
    Walk up from the leaf: for a video card move the date is 3 levels up
    (cardfolder / model / Videos / date); same for a report move. We locate the
    'Videos' (or 'Audio'/'Photos') component and take the segment before it.
    """
    comps = os.path.normpath(move["destination"]).split(os.sep)
    for i, c in enumerate(comps):
        if c in ("Videos", "Audio", "Photos") and i > 0:
            return comps[i - 1]
    # Fallback: the move also carries an explicit date field.
    return None


def _primary_video_move(plan):
    """The single non-report video move (the scenarios build exactly one card)."""
    moves = [m for m in _video_moves(plan) if not _is_report_move(m)]
    assert len(moves) == 1, (
        f"expected exactly one confident video move, got {len(moves)}: "
        f"{[m['destination'] for m in moves]}"
    )
    return moves[0]


def _report_video_move(plan):
    moves = [m for m in _video_moves(plan) if _is_report_move(m)]
    return moves[0] if moves else None


class _DateScenarioBase(unittest.TestCase):
    """Shared temp-dir setup with a job folder that carries no stray date."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_dates_")
        # Job name has no 20\\d{6} run, so it never injects a phantom date.
        self.job = os.path.join(self.root, "ado_5950_paypal-webinar")
        os.makedirs(self.job)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _build_and_get_date(self, card_folder_under=None):
        """Scan + plan the job, assert the card is confident, return its date.

        Returns (move_date_field, dest_date_segment) for the single video move.
        """
        scan_target = card_folder_under or self.job
        cards = scan_input_folder(scan_target)
        self.assertTrue(cards, "card must be detected (confident)")
        self.assertFalse(
            getattr(cards[0], "needs_review", False),
            "card must be confident (not gated to review) to produce a move")
        plan = build_reorganize_plan(scan_target, cards)
        move = _primary_video_move(plan)
        return move["date"], _date_segment(move), plan


# ===========================================================================
# S1 — plain embedded YYMMDD in clip filenames
# ===========================================================================

class S1_PlainClipDate(_DateScenarioBase):
    def test_clip_filename_date_260203(self):
        # A001C001_260203R1.CRM (style) -> 20260203.
        fx.make_canon_crm_multiclip_card(
            self.job, reel="A001", model="C400", folder_name="CanonA001",
            clips=[("C001", "260203"), ("C002", "260203")])
        date_field, dest_seg, _ = self._build_and_get_date()
        self.assertEqual(dest_seg, "20260203",
                         "destination date segment must be 20260203")
        self.assertEqual(date_field, "20260203")


# ===========================================================================
# S2 — one mis-clocked outlier clip is dropped (median +/- 3 days)
# ===========================================================================

class S2_OutlierDropped(_DateScenarioBase):
    def test_misclocked_clip_does_not_win(self):
        # Mostly 260203, one clip mis-clocked to 000101 (camera RTC reset).
        # SPEC: outlier (> 3 days from median) is dropped -> 20260203, NOT
        # 20000101. Naive min() would pick 20000101.
        fx.make_canon_crm_multiclip_card(
            self.job, reel="A001", model="C400", folder_name="CanonA001",
            clips=[("C001", "260203"), ("C002", "260203"),
                   ("C003", "260203"), ("C004", "000101")])
        date_field, dest_seg, _ = self._build_and_get_date()
        self.assertEqual(dest_seg, "20260203",
                         "mis-clocked 000101 outlier must be dropped")
        self.assertNotEqual(dest_seg, "20000101")
        self.assertEqual(date_field, "20260203")


# ===========================================================================
# S3 — misleading ancestor folder number is ignored in favor of clip date
# ===========================================================================

class S3_AncestorNumberIgnored(_DateScenarioBase):
    def test_invalid_ancestor_number_loses_to_clip_date(self):
        # Ancestor folder literally named "Order_20255512" (an order number,
        # not a date: month 55) -- it matches a naive 20\\d{6} grab but is not a
        # valid calendar date. Clips embed real 260203. SPEC priority puts the
        # valid clip date first AND rejects the invalid ancestor number.
        ancestor = os.path.join(self.job, "Order_20255512")
        os.makedirs(ancestor)
        fx.make_canon_crm_multiclip_card(
            ancestor, reel="A001", model="C400", folder_name="CanonA001",
            clips=[("C001", "260203"), ("C002", "260203")])
        date_field, dest_seg, _ = self._build_and_get_date()
        self.assertEqual(dest_seg, "20260203",
                         "Order_20255512 folder number must be ignored")
        self.assertNotEqual(dest_seg, "20255512")
        self.assertEqual(date_field, "20260203")


# ===========================================================================
# S4 — ancestor-folder date used when clips carry no date
# ===========================================================================

class S4_AncestorDateFallback(_DateScenarioBase):
    def test_ancestor_date_used_when_no_clip_date(self):
        # No embeddable date in clip filenames; ancestor folder is "2026_02_03".
        # SPEC: fall through to the valid ancestor-folder date -> 20260203.
        ancestor = os.path.join(self.job, "2026_02_03")
        os.makedirs(ancestor)
        fx.make_canon_crm_multiclip_card(
            ancestor, reel="A001", model="C400", folder_name="CanonA001",
            clips=[("C001", None), ("C002", None)])
        date_field, dest_seg, _ = self._build_and_get_date()
        self.assertEqual(dest_seg, "20260203",
                         "ancestor folder 2026_02_03 must supply the date")
        self.assertEqual(date_field, "20260203")


# ===========================================================================
# S5 — mtime fallback uses the EARLIEST file across all card files
# ===========================================================================

class S5_EarliestMtime(_DateScenarioBase):
    def test_earliest_file_mtime_wins(self):
        # No clip date, no ancestor date. Two files with different mtimes.
        # The EARLIEST file (here the second-sorted clip, C002) carries
        # 2026-02-03; the first-sorted clip (C001) carries the later
        # 2026-05-20. SPEC: earliest mtime across ALL files -> 20260203, NOT
        # whatever clips[0] happens to be (20260520).
        _card, paths = fx.make_canon_crm_multiclip_card(
            self.job, reel="A001", model="C400", folder_name="CanonA001",
            clips=[("C001", None), ("C002", None)])
        # paths[0] == C001, paths[1] == C002 (creation order).
        later = datetime(2026, 5, 20, 12, 0, 0).timestamp()
        earlier = datetime(2026, 2, 3, 12, 0, 0).timestamp()
        os.utime(paths[0], (later, later))    # C001 -> later
        os.utime(paths[1], (earlier, earlier))  # C002 -> earliest
        date_field, dest_seg, _ = self._build_and_get_date()
        self.assertEqual(dest_seg, "20260203",
                         "earliest file mtime (on C002) must win, not clips[0]")
        self.assertNotEqual(dest_seg, "20260520")
        self.assertEqual(date_field, "20260203")


# ===========================================================================
# S6 — resolution / dimension tokens are not parsed as dates
# ===========================================================================

class S6_ResolutionNotADate(_DateScenarioBase):
    def test_resolution_tokens_ignored_clip_date_used(self):
        # Ancestor names contain resolution-like tokens ("UHD_3840x2160" and a
        # bare "19201080" run). Neither is a valid date; clips embed real
        # 260203. Result must be the clip date.
        ancestor = os.path.join(self.job, "UHD_3840x2160", "ProRes_19201080")
        os.makedirs(ancestor)
        fx.make_canon_crm_multiclip_card(
            ancestor, reel="A001", model="C400", folder_name="CanonA001",
            clips=[("C001", "260203"), ("C002", "260203")])
        date_field, dest_seg, _ = self._build_and_get_date()
        self.assertEqual(dest_seg, "20260203",
                         "resolution tokens must not be parsed as a date")
        self.assertEqual(date_field, "20260203")


# ===========================================================================
# S7 — an invalid 6-digit token is ignored, not treated as an outlier crash
# ===========================================================================

class S7_InvalidTokenIgnored(_DateScenarioBase):
    def test_invalid_clip_token_ignored(self):
        # One clip's trailing 6 digits are not a valid date ("123119" -> month
        # 31). It must be ignored (not parsed, not crashed on), leaving the
        # valid 260203 clips to decide -> 20260203.
        fx.make_canon_crm_multiclip_card(
            self.job, reel="A001", model="C400", folder_name="CanonA001",
            clips=[("C001", "260203"), ("C002", "260203"),
                   ("C003", "123119")])
        date_field, dest_seg, _ = self._build_and_get_date()
        self.assertEqual(dest_seg, "20260203",
                         "invalid 123119 token must be ignored, not used")
        self.assertEqual(date_field, "20260203")


# ===========================================================================
# S8 — a future-year clip date (beyond now+1) is rejected
# ===========================================================================

class S8_FutureDateRejected(_DateScenarioBase):
    def test_future_year_clip_date_rejected(self):
        # One clip embeds "301231" -> 2030, beyond now+1 (2027); it must be
        # rejected by the year window. The 260203 clips decide -> 20260203.
        fx.make_canon_crm_multiclip_card(
            self.job, reel="A001", model="C400", folder_name="CanonA001",
            clips=[("C001", "260203"), ("C002", "260203"),
                   ("C003", "301231")])
        date_field, dest_seg, _ = self._build_and_get_date()
        self.assertEqual(dest_seg, "20260203",
                         "future-year (2030) token must be rejected")
        self.assertNotEqual(dest_seg, "20301231")
        self.assertEqual(date_field, "20260203")


# ===========================================================================
# S-boundary — an 8-digit run inside a longer digit string is not a date
# ===========================================================================

class SBoundary_LongDigitRunNotADate(_DateScenarioBase):
    def test_8digit_run_inside_longer_number_ignored(self):
        # Ancestor folder name embeds an 8-digit '20260203' INSIDE a longer
        # digit run ("DRIVE_S2026020399887766" — a serial). Per SPEC the
        # 8-digit token only matches at non-digit boundaries, so this is NOT a
        # date. Clips embed a *different* real date (260510) which must win, so
        # we can prove the long run was not silently parsed as 20260203.
        ancestor = os.path.join(self.job, "DRIVE_S2026020399887766")
        os.makedirs(ancestor)
        fx.make_canon_crm_multiclip_card(
            ancestor, reel="A001", model="C400", folder_name="CanonA001",
            clips=[("C001", "260510"), ("C002", "260510")])
        date_field, dest_seg, _ = self._build_and_get_date()
        self.assertEqual(dest_seg, "20260510",
                         "8-digit run inside a longer number must not be a date")
        self.assertNotEqual(dest_seg, "20260203")
        self.assertEqual(date_field, "20260510")


# ===========================================================================
# S9 — a card's report move uses the same date as its video move
# ===========================================================================

class S9_ReportSharesVideoDate(_DateScenarioBase):
    def test_report_date_matches_video_date(self):
        # Confident card with a sibling card-level *_Reports folder. The report
        # move must land under the SAME {YYYYMMDD} as the video move.
        fx.make_canon_crm_multiclip_card(
            self.job, reel="A001", model="C400", folder_name="CanonA001",
            clips=[("C001", "260203"), ("C002", "260203")])
        reports = os.path.join(self.job, "CanonA001_Reports")
        os.makedirs(reports)
        with open(os.path.join(reports, "shotput.csv"), "w") as f:
            f.write("clip,duration\n")

        cards = scan_input_folder(self.job)
        self.assertTrue(cards)
        self.assertFalse(getattr(cards[0], "needs_review", False))
        plan = build_reorganize_plan(self.job, cards)

        video = _primary_video_move(plan)
        report = _report_video_move(plan)
        self.assertIsNotNone(
            report, "the sibling *_Reports folder must produce a report move")
        self.assertEqual(_date_segment(video), "20260203")
        self.assertEqual(
            _date_segment(report), _date_segment(video),
            "report move date must match the video move date")
        self.assertEqual(report["date"], video["date"])


if __name__ == "__main__":
    unittest.main()
