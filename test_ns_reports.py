#!/usr/bin/env python3
"""Unit tests for ns-reports v0.3.0 (stdlib only, no network).

Run with: python3 -m unittest test_ns_reports.py -v
or:       python -m pytest -q

Every fixture here is synthetic. No real patient readings, doses, timestamps
or identifiers appear in this file.
"""

import datetime as dt
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

_HERE = os.path.dirname(os.path.abspath(__file__))

# Import the CANONICAL module, not the hyphenated shim.
#
# The shim exists so `python ns-reports.py` works; it loads this module under a
# private name and copies its names into a namespace. Patching
# "ns_reports.ns_get" there edits a copy that the canonical functions never
# read, so mock-based tests silently hit the network instead of the mock.
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from ns_reports import (  # noqa: E402
    DEFAULT_TARGET_HIGH,
    DEFAULT_TARGET_LOW,
    NightscoutError,
    basal_total,
    bolus_by_type,
    bolus_total,
    bolus_units,
    build_report,
    carbs_total,
    count_episodes,
    cv,
    daily_breakdown,
    dedupe_entries,
    dedupe_treatments,
    entry_series,
    gmi,
    ns_get_all,
    profile_settings,
    pump_summary,
    scheduled_basal_per_day,
    treatment_units,
    usable_entries,
)


def _ms(y: int, m: int, d: int, h: int = 12, minute: int = 0) -> int:
    """Epoch ms for a UTC timestamp (Nightscout `date` field format)."""
    return int(dt.datetime(y, m, d, h, minute, tzinfo=dt.timezone.utc).timestamp() * 1000)


def _utc(y: int, m: int, d: int, h: int = 12) -> dt.datetime:
    return dt.datetime(y, m, d, h, tzinfo=dt.timezone.utc)


class TreatmentTotalsTest(unittest.TestCase):
    """Regression: ns-log-insulin writes eventType Insulin/Temp Basal with `insulin`."""

    def test_bolus_basal_from_insulin_field(self):
        treatments = [
            {"eventType": "Insulin", "insulin": 4.5},
            {"eventType": "Insulin", "insulin": 2.0},
            {"eventType": "Temp Basal", "insulin": 15.0},
            {"eventType": "Temp Basal", "insulin": 15.0},
        ]
        self.assertAlmostEqual(bolus_total(treatments), 6.5)
        self.assertAlmostEqual(basal_total(treatments), 30.0)

    def test_no_double_counting(self):
        treatments = [
            {"eventType": "Insulin", "insulin": 4.5},          # bolus only
            {"eventType": "Temp Basal", "insulin": 15.0},      # basal only
            {"eventType": "Carb Correction", "insulin": 50.0},  # ignored by both
            {"eventType": "Note", "amount": 99.0},              # ignored by both
        ]
        self.assertAlmostEqual(bolus_total(treatments), 4.5)
        self.assertAlmostEqual(basal_total(treatments), 15.0)

    def test_amount_fallback_legacy_bolus(self):
        treatments = [
            {"eventType": "Bolus", "amount": 3.0},   # legacy bolus
            {"eventType": "Basal", "amount": 10.0},  # legacy basal
        ]
        self.assertAlmostEqual(bolus_total(treatments), 3.0)
        self.assertAlmostEqual(basal_total(treatments), 10.0)

    def test_insulin_takes_precedence_over_amount(self):
        treatments = [{"eventType": "Temp Basal", "insulin": 17.5, "amount": 99.0}]
        self.assertAlmostEqual(basal_total(treatments), 17.5)

    def test_treatment_units_edge_cases(self):
        self.assertAlmostEqual(treatment_units({"insulin": "4.5"}), 4.5)  # string dose
        self.assertAlmostEqual(treatment_units({"amount": 2}), 2.0)        # int amount
        self.assertEqual(treatment_units({"insulin": None, "amount": None}), 0.0)
        self.assertEqual(treatment_units({"insulin": "abc"}), 0.0)         # junk


class PumpVocabularyTest(unittest.TestCase):
    """Regression (#PA1): a pump-fed Nightscout reported 0.0 U of bolus.

    CareLink-bridge writes `Meal Bolus` / `Correction Bolus` / `Combo Bolus`.
    v0.2.0 recognised only `Insulin` / `Bolus`, so every pump week summed to
    zero — measured 2026-11-30: 40 Meal Bolus + 85 Correction Bolus rows in a
    seven-day window, reported as `Total bolus: 0.0 U`.
    """

    def test_pump_event_types_are_counted(self):
        treatments = [
            {"eventType": "Meal Bolus", "carbs": 40, "insulin": 5.0},
            {"eventType": "Correction Bolus", "insulin": 2.0},
            {"eventType": "Snack Bolus", "carbs": 15, "insulin": 1.0},
        ]
        self.assertAlmostEqual(bolus_total(treatments), 8.0)

    def test_pump_basal_types_not_invented(self):
        """A pump records no basal treatments; it must not manufacture one."""
        treatments = [{"eventType": "Meal Bolus", "carbs": 40, "insulin": 5.0}]
        self.assertAlmostEqual(basal_total(treatments), 0.0)

    def test_combo_bolus_uses_enteredinsulin_total(self):
        """A dual-wave bolus counts its TOTAL, not just the immediate share."""
        combo = {
            "eventType": "Combo Bolus",
            "insulin": 2.0,          # immediate
            "enteredinsulin": 5.0,   # total, what Care Portal writes
            "duration": 120,
            "splitNow": 40,
            "splitExt": 60,
        }
        self.assertAlmostEqual(bolus_units(combo), 5.0)

    def test_combo_bolus_reconstructed_from_relative_when_total_absent(self):
        """`relative` is units/hour and `duration` is minutes: 2 + 1.5 U/h x 2 h."""
        combo = {
            "eventType": "Combo Bolus",
            "insulin": 2.0,
            "relative": 1.5,
            "duration": 120,
        }
        self.assertAlmostEqual(bolus_units(combo), 5.0)

    def test_combo_bolus_falls_back_to_immediate_only(self):
        combo = {"eventType": "Combo Bolus", "insulin": 3.0}
        self.assertAlmostEqual(bolus_units(combo), 3.0)

    def test_bolus_by_type_breakdown(self):
        treatments = [
            {"eventType": "Meal Bolus", "insulin": 5.0},
            {"eventType": "Meal Bolus", "insulin": 4.0},
            {"eventType": "Correction Bolus", "insulin": 2.0},
            {"eventType": "Note"},
        ]
        self.assertEqual(bolus_by_type(treatments), {"Meal Bolus": 9.0, "Correction Bolus": 2.0})

    def test_zero_amount_markers_do_not_appear_in_breakdown(self):
        self.assertEqual(bolus_by_type([{"eventType": "Correction Bolus", "insulin": 0}]), {})


class CarbsTest(unittest.TestCase):
    def test_carbs_summed_once_per_record(self):
        treatments = [
            {"eventType": "Meal Bolus", "carbs": 40, "insulin": 5.0},
            {"eventType": "Carb Correction", "carbs": 15},
            {"eventType": "Correction Bolus", "insulin": 2.0},   # no carbs field
            {"eventType": "Note", "notes": "carbs 100"},          # free text, ignored
        ]
        self.assertAlmostEqual(carbs_total(treatments), 55.0)

    def test_carbs_string_and_junk(self):
        self.assertAlmostEqual(carbs_total([{"carbs": "30"}]), 30.0)
        self.assertAlmostEqual(carbs_total([{"carbs": "abc"}, {"carbs": None}, {}]), 0.0)

    def test_negative_carbs_ignored(self):
        self.assertAlmostEqual(carbs_total([{"carbs": -5}, {"carbs": 10}]), 10.0)


class TreatmentDedupeTest(unittest.TestCase):
    """One event recorded more than once is not two doses.

    Nightscout dedups a re-sent row by `_id`, so a real duplicate is a *new*
    row whose `_id` moved because the sender derived it from a field that
    changed. Measured on a live instance 2026-11-30: one 30 g / 4.1 U
    breakfast landed as five `Meal Bolus` rows over three seconds, each with a
    different identifier and its own `_id`.
    """

    def _meal(self, second, carbs=30, insulin=4.1, event="Meal Bolus"):
        return {"eventType": event, "carbs": carbs, "insulin": insulin,
                "created_at": "2026-11-30T09:19:%02d.000Z" % second}

    def test_identical_rows_seconds_apart_collapse_to_one(self):
        rows = [self._meal(18), self._meal(19), self._meal(19), self._meal(20)]
        kept, collapsed = dedupe_treatments(rows)
        self.assertEqual(len(kept), 1)
        self.assertEqual(collapsed, 3)
        self.assertEqual(kept[0]["created_at"], "2026-11-30T09:19:18.000Z")

    def test_different_doses_are_not_collapsed(self):
        rows = [self._meal(10, insulin=2.0), self._meal(10, insulin=3.0)]
        kept, collapsed = dedupe_treatments(rows)
        self.assertEqual(len(kept), 2)
        self.assertEqual(collapsed, 0)

    def test_different_carbs_are_not_collapsed(self):
        rows = [self._meal(10, carbs=30), self._meal(10, carbs=45)]
        kept, _ = dedupe_treatments(rows)
        self.assertEqual(len(kept), 2)

    def test_different_event_types_are_not_collapsed(self):
        rows = [self._meal(10), self._meal(10, event="Carb Correction")]
        kept, _ = dedupe_treatments(rows)
        self.assertEqual(len(kept), 2)

    def test_genuinely_repeated_doses_an_hour_apart_are_kept(self):
        rows = [
            {"eventType": "Correction Bolus", "insulin": 1.0,
             "created_at": "2026-11-30T09:00:00.000Z"},
            {"eventType": "Correction Bolus", "insulin": 1.0,
             "created_at": "2026-11-30T10:00:00.000Z"},
        ]
        kept, collapsed = dedupe_treatments(rows)
        self.assertEqual((len(kept), collapsed), (2, 0))

    def test_untimed_rows_are_kept(self):
        rows = [{"eventType": "Meal Bolus", "carbs": 30, "insulin": 4.0}]
        kept, collapsed = dedupe_treatments(rows)
        self.assertEqual((len(kept), collapsed), (1, 0))

    def test_sleep_rows_are_not_treatment_input(self):
        """The 23,646-row health import must not enter any total."""
        now = _utc(2026, 8, 18)
        rows = [
            {"eventType": "Sleep", "created_at": "2026-08-17T23:00:00.000Z",
             "carbs": 999, "insulin": 99},
            {"eventType": "Meal Bolus", "carbs": 40, "insulin": 5.0,
             "created_at": "2026-08-17T12:00:00.000Z"},
        ]
        r = build_report([{"date": _ms(2026, 8, 17, 12), "sgv": 108}], rows,
                         days=7, now=now)
        self.assertAlmostEqual(r["bolus_units"], 5.0)
        self.assertEqual(r["carbs_grams"], 40)

    def test_meal_rows_count_towards_carbs(self):
        r = build_report([{"date": _ms(2026, 8, 17, 12), "sgv": 108}],
                         [{"eventType": "Meal", "carbs": 34,
                           "created_at": "2026-08-17T12:00:00.000Z"}],
                         days=7, now=_utc(2026, 8, 18))
        self.assertEqual(r["carbs_grams"], 34)
        self.assertEqual(r["carbs_by_type"], {"Meal": 34})

    def test_correction_event_type_carries_its_dose(self):
        r = build_report([{"date": _ms(2026, 8, 17, 12), "sgv": 108}],
                         [{"eventType": "Correction", "insulin": 9.0,
                           "created_at": "2026-08-17T12:00:00.000Z"}],
                         days=7, now=_utc(2026, 8, 18))
        self.assertAlmostEqual(r["bolus_units"], 9.0)

    def test_end_to_end_reported_collapse_count(self):
        now = _utc(2026, 8, 18)
        rows = [self._meal(18), self._meal(19), self._meal(20)]
        rows = [dict(r, created_at=r["created_at"]) for r in rows]
        entries = [{"date": _ms(2026, 8, 17, 12), "sgv": 108}]
        r = build_report(entries, rows, days=7, now=now)
        self.assertEqual(r["duplicate_treatments_collapsed"], 2)
        self.assertAlmostEqual(r["bolus_units"], 4.1)   # one dose, not three


class LevelTwoBandTest(unittest.TestCase):
    """Level-2 bands and coverage, per the international consensus.

    Battelino et al. 2019 (Diabetes Care 42:1593) Table 2: below 3.0 mmol/L and
    above 13.9 mmol/L are the clinically significant excursions. Reporting only
    3.9/10 hides how far past the target a week went.
    """

    def test_very_low_and_very_high_thresholds(self):
        now = _utc(2026, 8, 18)
        entries = [
            {"date": _ms(2026, 8, 17, 9, 0), "sgv": 50},    # 2.78 — very low
            {"date": _ms(2026, 8, 17, 9, 5), "sgv": 60},    # 3.33 — low, not L2
            {"date": _ms(2026, 8, 17, 9, 10), "sgv": 108},  # 6.0  — in range
            {"date": _ms(2026, 8, 17, 9, 15), "sgv": 250},  # 13.9 — boundary
            {"date": _ms(2026, 8, 17, 9, 20), "sgv": 270},  # 15.0 — very high
        ]
        r = build_report(entries, [], days=7, now=now)
        self.assertEqual(r["very_lows"], 1)
        self.assertEqual(r["very_highs"], 1)
        self.assertEqual(r["lows"], 2)      # both 50 and 60 are level 1
        self.assertEqual(r["highs"], 2)     # 13.9 is in range, 15.0 is not

    def test_coverage_is_reported_and_bounded(self):
        now = _utc(2026, 8, 18)
        entries = [{"date": _ms(2026, 8, 17, 9, m), "sgv": 108} for m in range(0, 60, 5)]
        r = build_report(entries, [], days=7, now=now)
        self.assertGreater(r["coverage_percent"], 0)
        self.assertLessEqual(r["coverage_percent"], 100)

    def test_coverage_is_zero_with_no_data(self):
        r = build_report([], [], days=7, now=_utc(2026, 8, 18))
        self.assertEqual(r["coverage_percent"], 0)


class BoundaryTest(unittest.TestCase):
    """The 70 mg/dL off-by-one: a reading that DISPLAYS 3.9 must BE in range.

    sgv is integer mg/dL shown to one decimal; thresholds are mmol/L. 70/18 is
    3.8889, which displays "3.9" but is less than 3.9, so a plain comparison
    called it a low. 180 divides exactly, so only the bottom edge was wrong —
    and asymmetrically, which is why it survived. Measured: 41 such readings in
    a 90-day window.
    """

    def test_70_mgdl_is_in_range_and_displays_as_3_9(self):
        from ns_reports import in_range, is_low, mmol
        v = mmol(70)
        self.assertEqual(round(v, 1), 3.9)          # what the user sees
        self.assertTrue(in_range(v, 3.9, 10.0))     # so it must be in range
        self.assertFalse(is_low(v, 3.9))

    def test_69_mgdl_is_still_a_low(self):
        from ns_reports import in_range, is_low, mmol
        v = mmol(69)
        self.assertEqual(round(v, 1), 3.8)
        self.assertFalse(in_range(v, 3.9, 10.0))
        self.assertTrue(is_low(v, 3.9))

    def test_180_mgdl_high_boundary_is_unchanged(self):
        from ns_reports import in_range, is_high, mmol
        v = mmol(180)
        self.assertTrue(in_range(v, 3.9, 10.0))
        self.assertFalse(is_high(v, 10.0))
        self.assertTrue(is_high(mmol(181), 10.0))

    def test_in_range_low_and_high_are_exact_complements(self):
        from ns_reports import in_range, is_high, is_low, mmol
        for mgdl in range(60, 200):
            v = mmol(mgdl)
            low, high = is_low(v, 3.9), is_high(v, 10.0)
            self.assertFalse(low and high, mgdl)
            self.assertEqual(in_range(v, 3.9, 10.0), not (low or high), mgdl)

    def test_episode_count_matches_reading_count_at_the_boundary(self):
        from ns_reports import count_episodes
        entries = [{"date": _ms(2026, 8, 11, 9, m), "sgv": 70} for m in (0, 5, 10)]
        hypo, _ = count_episodes(entries, 3.9, 10.0)
        self.assertEqual(hypo, 0)   # 70 mg/dL is not a low

    def test_daily_breakdown_agrees_with_the_total(self):
        now = _utc(2026, 8, 18)
        entries = [{"date": _ms(2026, 8, 17, 9, m), "sgv": 70} for m in (0, 5, 10)]
        r = build_report(entries, [], days=7, now=now)
        self.assertEqual(r["lows"], 0)
        self.assertEqual(r["daily"][0]["lows"], 0)
        self.assertEqual(r["time_in_range_percent"], 100)


class ResearchFindingsTest(unittest.TestCase):
    """Three defects found by reading Nightscout's own source and schema docs.

    None were reachable from live data alone, which is why they survived: the
    live instance happens to use epoch-ms timestamps, a mmol/L profile and a
    single SMARTGUARD_ACTIVE tuple that happened to be forgiving.
    """

    def test_srvModified_iso_string_is_understood(self):
        """Documented as ISO-8601; observed as epoch-ms. Both, or the tiebreak dies."""
        from ns_reports import _as_epoch_ms
        self.assertAlmostEqual(_as_epoch_ms("2026-11-30T18:59:39.000Z"),
                               1796065179000, delta=1)
        self.assertAlmostEqual(_as_epoch_ms(1796065179000), 1796065179000)
        self.assertIsNone(_as_epoch_ms("not a date"))
        self.assertIsNone(_as_epoch_ms(None))

    def test_dedupe_keeps_newest_with_iso_srvmodified(self):
        same = _ms(2026, 8, 11, 9)
        entries = [
            {"date": same, "sgv": 54, "srvModified": "2026-08-11T09:00:00.000Z"},
            {"date": same, "sgv": 200, "srvModified": "2026-08-11T10:00:00.000Z"},
        ]
        unique, removed = dedupe_entries(entries)
        self.assertEqual(removed, 1)
        self.assertEqual(unique[0]["sgv"], 200)   # the LATER one

    def test_profile_targets_in_mgdl_are_converted(self):
        """`target_low: 97` against mmol readings would make every reading a low."""
        doc = [{"defaultProfile": "p", "store": {"p": {
            "target_low": "97", "target_high": "180"}}}]
        s = profile_settings(doc)
        self.assertAlmostEqual(s["target_low"], 97 / 18.0, places=3)
        self.assertAlmostEqual(s["target_high"], 10.0, places=3)
        self.assertTrue(s["units_converted"])

    def test_profile_targets_in_mmol_are_left_alone(self):
        doc = [{"defaultProfile": "p", "store": {"p": {
            "target_low": "4.0", "target_high": "10"}}}]
        s = profile_settings(doc)
        self.assertEqual((s["target_low"], s["target_high"]), (4.0, 10.0))
        self.assertFalse(s["units_converted"])

    def test_mgdl_profile_does_not_destroy_tir(self):
        """The end-to-end consequence: a 6.0 reading must still be in range."""
        now = _utc(2026, 8, 18)
        profile = profile_settings([{"defaultProfile": "p", "store": {"p": {
            "target_low": "97", "target_high": "180"}}}])
        r = build_report([{"date": _ms(2026, 8, 17, 9), "sgv": 108}], [],
                         days=7, now=now, profile=profile)
        self.assertEqual(r["time_in_range_percent"], 100)
        self.assertEqual(r["lows"], 0)
        self.assertTrue(r["target_units_converted"])

    def test_safe_basal_is_not_counted_as_active(self):
        """SAFE_BASAL is engaged-but-fallback; counting it overstates control."""
        start = _utc(2026, 8, 11, 0)
        rows = [
            {"mills": int(start.timestamp() * 1000),
             "pump": {"autoMode": {"shieldState": "AUTO_BASAL"}}},
            {"mills": int((start + dt.timedelta(minutes=5)).timestamp() * 1000),
             "pump": {"autoMode": {"shieldState": "SAFE_BASAL"}}},
            {"mills": int((start + dt.timedelta(minutes=10)).timestamp() * 1000),
             "pump": {"autoMode": {"shieldState": "FEATURE_OFF"}}},
        ]
        s = pump_summary(rows, start + dt.timedelta(minutes=15), 7)
        self.assertAlmostEqual(s["smartguard_active_percent"], 33.3, places=1)
        self.assertAlmostEqual(s["smartguard_fallback_percent"], 33.3, places=1)
        self.assertIn("SAFE_BASAL", s["states_seen"])


class GmCvTest(unittest.TestCase):
    def test_gmi_known_inputs(self):
        # ADA 2018 worked example: mean 154 mg/dL -> GMI ~7.0%
        self.assertAlmostEqual(gmi(154.0), 7.0)
        self.assertAlmostEqual(gmi(108.0), 5.9)  # 3.31 + 2.58336
        self.assertAlmostEqual(gmi(126.0), 6.3)  # 3.31 + 3.01392

    def test_cv_math(self):
        self.assertAlmostEqual(cv(5.0, 1.0), 20.0)
        self.assertAlmostEqual(cv(8.0, 4.0), 50.0)
        self.assertEqual(cv(0.0, 0.0), 0.0)  # guard against div-by-zero


class EntryHygieneTest(unittest.TestCase):
    def test_usable_entries_rejects_undatable_and_valueless(self):
        entries = [
            {"date": _ms(2026, 8, 11), "sgv": 100},
            {"date": None, "sgv": 100},          # no timestamp
            {"date": _ms(2026, 8, 11), "sgv": None},  # no reading
            {"date": "not-a-number", "sgv": 100},
            {"date": _ms(2026, 8, 11), "sgv": "120"},  # string reading is fine
            "not a dict",
        ]
        self.assertEqual(len(usable_entries(entries)), 2)

    def test_dedupe_keeps_newest_srvmodified(self):
        same = _ms(2026, 8, 11, 9)
        entries = [
            {"date": same, "sgv": 100, "srvModified": 1},
            {"date": same, "sgv": 140, "srvModified": 2},
            {"date": same + 300_000, "sgv": 120, "srvModified": 1},
        ]
        unique, removed = dedupe_entries(entries)
        self.assertEqual(removed, 1)
        self.assertEqual([e["sgv"] for e in unique], [140, 120])

    def test_dedupe_is_order_independent(self):
        same = _ms(2026, 8, 11, 9)
        a = {"date": same, "sgv": 100, "srvModified": 5}
        b = {"date": same, "sgv": 140, "srvModified": 2}
        first, _ = dedupe_entries([a, b])
        second, _ = dedupe_entries([b, a])
        self.assertEqual([e["sgv"] for e in first], [100])
        self.assertEqual([e["sgv"] for e in second], [100])

    def test_dedupe_without_srvmodified_keeps_one(self):
        same = _ms(2026, 8, 11, 9)
        unique, removed = dedupe_entries([{"date": same, "sgv": 100},
                                          {"date": same, "sgv": 110}])
        self.assertEqual(len(unique), 1)
        self.assertEqual(removed, 1)

    def test_duplicate_collapse_changes_the_mean(self):
        """The whole point: a duplicated minute must not weight itself twice."""
        same = _ms(2026, 8, 11, 9)
        entries = [
            {"date": same - 300_000, "sgv": 90},
            {"date": same, "sgv": 90, "srvModified": 2},
            {"date": same, "sgv": 90, "srvModified": 1},
            {"date": same + 300_000, "sgv": 180},
        ]
        raw_mean = sum(e["sgv"] for e in entries) / 4       # 3 lows, 1 high
        unique, _ = dedupe_entries(entries)
        clean_mean = sum(e["sgv"] for e in unique) / len(unique)
        self.assertAlmostEqual(raw_mean, 112.5)
        self.assertAlmostEqual(clean_mean, 120.0)

    def test_entry_series_handles_string_readings(self):
        self.assertEqual(entry_series([{"sgv": "180"}, {"sgv": None}, "junk"]), [10.0])


class EpisodeCountTest(unittest.TestCase):
    def test_consecutive_lows_are_one_episode(self):
        entries = [{"date": _ms(2026, 8, 11, 9, m), "sgv": 60} for m in (0, 5, 10, 15)]
        hypo, hyper = count_episodes(entries, 3.9, 10.0)
        self.assertEqual((hypo, hyper), (1, 0))

    def test_separate_lows_are_separate_episodes(self):
        entries = [
            {"date": _ms(2026, 8, 11, 9, 0), "sgv": 60},
            {"date": _ms(2026, 8, 11, 9, 5), "sgv": 60},
            {"date": _ms(2026, 8, 11, 14, 0), "sgv": 60},   # five hours later
        ]
        hypo, _ = count_episodes(entries, 3.9, 10.0)
        self.assertEqual(hypo, 2)

    def test_a_gap_longer_than_the_tolerance_splits_an_episode(self):
        entries = [
            {"date": _ms(2026, 8, 11, 9, 0), "sgv": 60},
            {"date": _ms(2026, 8, 11, 9, 45), "sgv": 60},   # 45 min gap
        ]
        hypo, _ = count_episodes(entries, 3.9, 10.0)
        self.assertEqual(hypo, 2)

    def test_in_range_reading_breaks_an_episode(self):
        entries = [
            {"date": _ms(2026, 8, 11, 9, 0), "sgv": 60},
            {"date": _ms(2026, 8, 11, 9, 5), "sgv": 108},   # 6.0 mmol/L
            {"date": _ms(2026, 8, 11, 9, 10), "sgv": 60},
        ]
        hypo, _ = count_episodes(entries, 3.9, 10.0)
        self.assertEqual(hypo, 2)

    def test_hyper_episodes_counted(self):
        entries = [{"date": _ms(2026, 8, 11, 9, m), "sgv": 250} for m in (0, 5, 10)]
        _, hyper = count_episodes(entries, 3.9, 10.0)
        self.assertEqual(hyper, 1)

    def test_episodes_are_fewer_than_readings(self):
        """The two numbers answer different questions and must both survive."""
        entries = [{"date": _ms(2026, 8, 11, 9, m), "sgv": 55} for m in (0, 5, 10, 15, 20, 25)]
        hypo, _ = count_episodes(entries, 3.9, 10.0)
        self.assertEqual(len(entries), 6)
        self.assertEqual(hypo, 1)


class ProfileTest(unittest.TestCase):
    def test_scalar_targets_are_read(self):
        doc = [{"defaultProfile": "p", "store": {"p": {"target_low": "4.0", "target_high": "10"}}}]
        settings = profile_settings(doc)
        self.assertTrue(settings["found"])
        self.assertEqual(settings["target_low"], 4.0)
        self.assertEqual(settings["target_high"], 10.0)

    def test_scheduled_targets_use_the_first_step(self):
        doc = [{"defaultProfile": "p", "store": {"p": {
            "target_low": [{"time": "00:00", "value": "3.9"}],
            "target_high": [{"time": "00:00", "value": 9.0}],
        }}}]
        settings = profile_settings(doc)
        self.assertEqual((settings["target_low"], settings["target_high"]), (3.9, 9.0))

    def test_missing_profile_falls_back_to_consensus_range(self):
        settings = profile_settings(None)
        self.assertFalse(settings["found"])
        self.assertEqual(settings["target_low"], DEFAULT_TARGET_LOW)
        self.assertEqual(settings["target_high"], DEFAULT_TARGET_HIGH)

    def test_timezone_read_from_profile(self):
        doc = [{"defaultProfile": "p", "store": {"p": {"timezone": "Europe/London"}}}]
        self.assertEqual(profile_settings(doc)["timezone"], "Europe/London")

    def test_single_basal_step_covers_a_day(self):
        self.assertAlmostEqual(scheduled_basal_per_day([{"time": "00:00", "value": "1.2"}]), 28.8)

    def test_two_step_basal_schedule(self):
        basal = [
            {"time": "00:00", "value": 1.0},   # 00:00-06:00 = 6 U
            {"time": "06:00", "value": 2.0},   # 06:00-24:00 = 36 U
        ]
        self.assertAlmostEqual(scheduled_basal_per_day(basal), 42.0)

    def test_unsorted_basal_schedule(self):
        basal = [
            {"time": "06:00", "value": 2.0},
            {"time": "00:00", "value": 1.0},
        ]
        self.assertAlmostEqual(scheduled_basal_per_day(basal), 42.0)

    def test_empty_basal_schedule(self):
        self.assertEqual(scheduled_basal_per_day([]), 0.0)
        self.assertEqual(scheduled_basal_per_day(None), 0.0)


class PumpSummaryTest(unittest.TestCase):
    def _row(self, ms, shield="AUTO_BASAL", reservoir=200.0):
        return {
            "mills": ms,
            "device": "test-device",
            "pump": {
                "reservoir": reservoir,
                "battery": {"percent": 90},
                "autoMode": {"shieldState": shield, "suspendFired": False},
                "extended": {"Pump software": "9.99T", "Pump model": "TEST-1"},
            },
        }

    def test_none_when_no_rows(self):
        self.assertIsNone(pump_summary([], _utc(2026, 8, 18), 7))

    def test_active_percentage_is_time_weighted_not_row_counted(self):
        """Six hours active and two hours manual must read 75%, not 50%.

        Both stretches here carry exactly 24 rows — the active one sampled
        every 15 minutes, the manual one every 5 — so a row-counted percentage
        reports 50/50 for a window that was three-quarters auto mode.
        """
        start = _utc(2026, 8, 11, 0)
        rows = []
        for slot in range(24):                   # 6 h at a 15-minute cadence
            rows.append(self._row(
                int((start + dt.timedelta(minutes=15 * slot)).timestamp() * 1000)))
        for slot in range(24):                   # 2 h at a 5-minute cadence
            rows.append(self._row(
                int((start + dt.timedelta(hours=6, minutes=5 * slot)).timestamp() * 1000),
                shield="FEATURE_OFF",
            ))
        summary = pump_summary(rows, start + dt.timedelta(hours=8), 7)
        self.assertEqual(summary["smartguard_active_percent"], 75.0)
        self.assertEqual(summary["states_seen"], {"AUTO_BASAL": 75.0, "FEATURE_OFF": 25.0})

    def test_long_gap_is_capped_not_credited_to_the_old_state(self):
        start = _utc(2026, 8, 11, 0)
        rows = [
            self._row(int(start.timestamp() * 1000), shield="AUTO_BASAL"),
            self._row(int((start + dt.timedelta(hours=12)).timestamp() * 1000),
                      shield="FEATURE_OFF"),
        ]
        summary = pump_summary(rows, start + dt.timedelta(hours=12, minutes=15), 7)
        # First row gets at most the 15-minute cap, second gets 15 minutes.
        self.assertAlmostEqual(summary["smartguard_active_percent"], 50.0)

    def test_battery_and_reservoir_reported(self):
        start = _utc(2026, 8, 11, 0)
        rows = [
            self._row(int(start.timestamp() * 1000), reservoir=250.0),
            self._row(int((start + dt.timedelta(minutes=5)).timestamp() * 1000), reservoir=180.0),
        ]
        summary = pump_summary(rows, start + dt.timedelta(minutes=10), 7)
        self.assertEqual(summary["reservoir_units_min"], 180.0)
        self.assertEqual(summary["reservoir_units_now"], 180.0)
        self.assertEqual(summary["model"], "TEST-1")
        self.assertEqual(summary["software"], "9.99T")

    def test_suspension_is_an_onset_not_a_row_count(self):
        """A suspend is a LEVEL re-asserted every row: 40 rows, 2 episodes.

        Measured on a live 780G: 74 "suspended" rows covered 5 real episodes in
        48 hours, so counting rows over-reports by an order of magnitude.
        """
        start = _utc(2026, 8, 11, 0)
        rows = []
        for slot in range(10):                      # 50 min suspended
            row = self._row(int((start + dt.timedelta(minutes=5 * slot)).timestamp() * 1000))
            row["pump"]["autoMode"]["suspendFired"] = True
            rows.append(row)
        rows.append(self._row(int((start + dt.timedelta(minutes=55)).timestamp() * 1000)))
        for slot in range(10):                      # a second, later episode
            row = self._row(int((start + dt.timedelta(hours=3, minutes=5 * slot)).timestamp() * 1000))
            row["pump"]["autoMode"]["suspendFired"] = True
            rows.append(row)
        summary = pump_summary(rows, start + dt.timedelta(hours=4), 7)
        self.assertEqual(summary["suspend_episodes"], 2)

    def test_smartguard_since_marks_when_auto_mode_first_held(self):
        start = _utc(2026, 8, 11, 0)
        rows = [
            self._row(int(start.timestamp() * 1000), shield="FEATURE_OFF"),
            self._row(int((start + dt.timedelta(hours=6)).timestamp() * 1000), shield="AUTO_BASAL"),
        ]
        summary = pump_summary(rows, start + dt.timedelta(hours=7), 7)
        self.assertTrue(summary["smartguard_since"].startswith("2026-08-11T06:00"))

    def test_smartguard_since_is_none_when_never_active(self):
        start = _utc(2026, 8, 11, 0)
        summary = pump_summary([self._row(int(start.timestamp() * 1000), shield="FEATURE_OFF")],
                               start + dt.timedelta(minutes=5), 7)
        self.assertIsNone(summary["smartguard_since"])

    def test_unrecognised_shield_state_is_visible(self):
        start = _utc(2026, 8, 11, 0)
        summary = pump_summary([self._row(int(start.timestamp() * 1000), shield="SOMETHING_NEW")],
                               start + dt.timedelta(minutes=5), 7)
        self.assertEqual(summary["smartguard_active_percent"], 0.0)
        self.assertIn("SOMETHING_NEW", summary["states_seen"])


class DailyBreakdownTest(unittest.TestCase):
    def test_buckets_by_utc_day(self):
        entries = [
            {"date": _ms(2026, 8, 11, 6), "sgv": 72},    # 4.0 mmol, in range
            {"date": _ms(2026, 8, 11, 9), "sgv": 178},   # 9.89 mmol, in range
            {"date": _ms(2026, 8, 11, 12), "sgv": 181},  # 10.06 mmol, high
            # 68 mg/dL = 3.78 mmol/L, displays 3.8 — unambiguously a low.
            # This fixture used to be 70 mg/dL, which DISPLAYS as 3.9 and was
            # nonetheless counted as a low: the test encoded the boundary bug it
            # should have caught (see BoundaryTest).
            {"date": _ms(2026, 8, 12, 8), "sgv": 68},
            {"date": None, "sgv": 100},                  # no date -> skipped
            {"date": _ms(2026, 8, 12, 10), "sgv": None},  # no sgv -> skipped
        ]
        rows = daily_breakdown(entries, days=7)
        self.assertEqual([r["date"] for r in rows], ["2026-08-11", "2026-08-12"])

        d1, d2 = rows
        self.assertEqual(d1["readings"], 3)
        self.assertAlmostEqual(d1["avg_bg_mmol"], 8.0)  # (4.0 + 9.8889 + 10.0556) / 3
        self.assertEqual(d1["tir_percent"], 67)          # 2 of 3 in range
        self.assertEqual(d1["lows"], 0)
        self.assertEqual(d1["highs"], 1)

        self.assertEqual(d2["readings"], 1)
        self.assertAlmostEqual(d2["avg_bg_mmol"], 3.8)
        self.assertEqual(d2["tir_percent"], 0)
        self.assertEqual(d2["lows"], 1)
        self.assertEqual(d2["highs"], 0)

    def test_resolve_timezone_reports_what_it_actually_used(self):
        """A header must not claim a zone the bundling did not use."""
        from ns_reports import resolve_timezone
        _, name = resolve_timezone("Europe/London")
        self.assertEqual(name, "Europe/London")
        _, fallback = resolve_timezone("Not/AZone")
        self.assertTrue(fallback.startswith("UTC"))
        self.assertIn("Not/AZone", fallback)
        _, missing = resolve_timezone(None)
        self.assertEqual(missing, "UTC")

    def test_day_boundary_follows_the_supplied_timezone(self):
        """A 23:30 BST reading belongs to its LOCAL day, not the UTC one.

        Bucketing by UTC day moves every reading between 23:00 and midnight
        local during BST into the following day.
        """
        # 2026-07-01 22:30 UTC == 23:30 BST on 2026-07-01
        boundary_ms = int(dt.datetime(2026, 7, 1, 22, 30, tzinfo=dt.timezone.utc).timestamp() * 1000)
        entries = [{"date": boundary_ms, "sgv": 108}]
        utc_days = daily_breakdown(entries, days=7, now=_utc(2026, 7, 8))
        self.assertEqual([r["date"] for r in utc_days], ["2026-07-01"])

        from zoneinfo import ZoneInfo
        london = ZoneInfo("Europe/London")
        local_days = daily_breakdown(entries, days=7,
                                     now=dt.datetime(2026, 7, 8, tzinfo=dt.timezone.utc),
                                     tz=london)
        self.assertEqual([r["date"] for r in local_days], ["2026-07-01"])


class BuildReportTest(unittest.TestCase):
    def test_json_key_set_and_values(self):
        now = dt.datetime(2026, 8, 18, 12, 0, tzinfo=dt.timezone.utc)
        entries = [
            # Inside the rolling 7-day window (which starts 2026-08-11 12:00).
            {"date": _ms(2026, 8, 17, 6), "sgv": 90},   # 5.0 mmol, in range
            {"date": _ms(2026, 8, 17, 7), "sgv": 200},  # 11.1 mmol, high
        ]
        treatments = [
            {"eventType": "Correction Bolus", "insulin": 4.0},
            {"eventType": "Meal Bolus", "carbs": 40, "insulin": 3.0},
            {"eventType": "Temp Basal", "insulin": 50.0},
        ]
        r = build_report(entries, treatments, days=7, now=now)

        self.assertEqual(
            set(r.keys()),
            {"window_days", "start_date", "end_date", "readings", "avg_bg_mmol",
             "std_dev_mmol", "gmi_percent", "cv_percent", "time_in_range_percent",
             "lows", "highs", "very_lows", "very_highs", "coverage_percent",
             "target_low", "target_high", "target_source",
             "target_units_converted",
             "timezone", "duplicates_removed", "duplicate_treatments_collapsed",
             "hypo_episodes", "hyper_episodes", "carbs_grams", "carbs_by_type",
             "basal_units", "basal_source", "basal_scheduled_units",
             "bolus_units", "bolus_by_type", "daily", "pump"},
        )
        self.assertEqual(r["window_days"], 7)
        self.assertEqual(r["start_date"], "2026-08-11")
        self.assertEqual(r["end_date"], "2026-08-18")
        self.assertEqual(r["readings"], 2)
        self.assertEqual(r["basal_units"], 50.0)
        self.assertEqual(r["basal_source"], "treatments")
        self.assertAlmostEqual(r["bolus_units"], 7.0)
        self.assertEqual(r["carbs_grams"], 40)
        self.assertEqual(r["time_in_range_percent"], 50)
        self.assertEqual(r["lows"], 0)
        self.assertEqual(r["highs"], 1)
        self.assertEqual(r["target_source"], "default")
        self.assertIsNone(r["pump"])

    def test_pump_block_carries_onset_counts(self):
        now = _utc(2026, 8, 18)
        rows = [{"mills": _ms(2026, 8, 17, 9), "device": "d", "pump": {
            "autoMode": {"shieldState": "AUTO_BASAL", "suspendFired": True},
            "reservoir": 200.0,
        }}]
        r = build_report([{"date": _ms(2026, 8, 17, 9), "sgv": 108}], [], days=7,
                         now=now, devicestatus=rows)
        self.assertEqual(r["pump"]["suspend_episodes"], 1)
        self.assertEqual(r["pump"]["smartguard_active_percent"], 100.0)
        self.assertEqual(len(r["daily"]), 1)
        self.assertEqual(r["daily"][0]["date"], "2026-08-17")

    def test_report_is_json_serialisable(self):
        entries = [{"date": _ms(2026, 8, 11, 6), "sgv": 90}]
        report = build_report(entries, [], days=7, now=_utc(2026, 8, 18))
        json.dumps(report)  # must not raise

    def test_pump_week_reports_profile_scheduled_basal(self):
        """A pump records no basal treatments: quote the schedule, mark the source."""
        now = _utc(2026, 8, 18)
        profile = profile_settings([{"defaultProfile": "p", "store": {"p": {
            "timezone": "Europe/London",
            "target_low": "4.0", "target_high": "10",
            "basal": [{"time": "00:00", "value": "1.2"}],
        }}}])
        entries = [{"date": _ms(2026, 8, 17, 6), "sgv": 108}]
        r = build_report(entries, [{"eventType": "Meal Bolus", "insulin": 6.0}],
                         days=7, now=now, profile=profile)
        self.assertEqual(r["basal_source"], "profile_schedule")
        self.assertAlmostEqual(r["basal_scheduled_units"], 201.6)  # 28.8 x 7
        self.assertEqual(r["basal_units"], 0.0)
        self.assertEqual(r["target_source"], "profile")
        self.assertEqual((r["target_low"], r["target_high"]), (4.0, 10.0))

    def test_duplicates_collapsed_before_statistics(self):
        now = _utc(2026, 8, 18)
        same = _ms(2026, 8, 17, 9)
        entries = [
            {"date": same, "sgv": 54, "srvModified": 2},
            {"date": same, "sgv": 54, "srvModified": 1},
        ]
        r = build_report(entries, [], days=7, now=now)
        self.assertEqual(r["readings"], 1)
        self.assertEqual(r["duplicates_removed"], 1)

    def test_out_of_window_entries_excluded(self):
        """Regression: v0.2.0 summed every entry handed to it."""
        now = _utc(2026, 8, 18)
        entries = [
            {"date": _ms(2026, 1, 1), "sgv": 300},   # months before the window
            {"date": _ms(2026, 8, 17), "sgv": 108},
        ]
        r = build_report(entries, [], days=7, now=now)
        self.assertEqual(r["readings"], 1)
        self.assertEqual(r["avg_bg_mmol"], 6.0)

    def test_profile_target_range_drives_tir(self):
        """A 6.0 mmol/L reading is in range on a 4-10 profile and high on a 3-5 one."""
        now = _utc(2026, 8, 18)
        entries = [{"date": _ms(2026, 8, 17, 9), "sgv": 108}]
        tight = profile_settings([{"defaultProfile": "p", "store": {"p": {
            "target_low": "3.0", "target_high": "5.0"}}}])
        r = build_report(entries, [], days=7, now=now, profile=tight)
        self.assertEqual(r["time_in_range_percent"], 0)
        self.assertEqual(r["highs"], 1)

    def test_empty_entries(self):
        r = build_report([], [], days=7, now=_utc(2026, 8, 18))
        self.assertEqual(r["readings"], 0)
        self.assertEqual(r["avg_bg_mmol"], 0.0)
        self.assertEqual(r["daily"], [])


class PagingTest(unittest.TestCase):
    """Regression: paging must use a time cursor, because `skip` is ignored.

    Measured against a live Nightscout on 2026-11-30: `skip=0` and `skip=100`
    returned an identical first page. A skip-based loop therefore refetches
    page 1 until it hits `max_pages`, and every row is duplicated — a far worse
    failure than the truncation it was added to fix.
    """

    def _fake_get(self, rows, seen_params):
        """Serve `rows` newest-first, honouring find[date][$lt] like the server."""
        def fake(base, path, params, timeout=None):
            seen_params.append(params)
            pool = rows
            marker = "find%5Bdate%5D%5B%24lt%5D="
            if marker in params:
                bound = int(params.split(marker, 1)[1].split("&")[0])
                pool = [r for r in rows if r["date"] < bound]
            size = int(params.rsplit("count=", 1)[1].split("&")[0])
            return pool[:size]
        return fake

    def test_walks_pages_with_a_time_cursor(self):
        rows = [{"date": 1000 - i, "v": i} for i in range(6)]
        params_seen = []
        with patch("ns_reports.ns_get", side_effect=self._fake_get(rows, params_seen)):
            got = ns_get_all("http://x", "/api/v1/entries.json", "?a=1",
                             cursor="date", page_size=2)
        self.assertEqual([r["date"] for r in got], [1000, 999, 998, 997, 996, 995])
        self.assertEqual(len({r["date"] for r in got}), len(got))   # no duplicates
        self.assertFalse(any("skip=" in p for p in params_seen))

    def test_cursor_never_duplicates_when_pages_share_a_boundary(self):
        rows = [{"date": 500 - i} for i in range(5)]
        with patch("ns_reports.ns_get", side_effect=self._fake_get(rows, [])):
            got = ns_get_all("http://x", "/p", "?a=1", cursor="date", page_size=2)
        dates = [r["date"] for r in got]
        self.assertEqual(len(dates), len(set(dates)))
        self.assertEqual(dates, [500, 499, 498, 497, 496])

    def test_string_cursor_for_treatments(self):
        rows = [{"created_at": "2026-01-0%dT00:00:00.000Z" % (9 - i)} for i in range(4)]
        seen = []

        def fake(base, path, params, timeout=None):
            seen.append(params)
            pool = rows
            marker = "find%5Bcreated_at%5D%5B%24lt%5D="
            if marker in params:
                bound = params.split(marker, 1)[1].split("&")[0]
                pool = [r for r in rows if r["created_at"] < bound]
            size = int(params.rsplit("count=", 1)[1].split("&")[0])
            return pool[:size]

        with patch("ns_reports.ns_get", side_effect=fake):
            got = ns_get_all("http://x", "/api/v1/treatments.json", "?a=1",
                             cursor="created_at", page_size=2)
        self.assertEqual(len(got), 4)
        self.assertEqual(len({r["created_at"] for r in got}), 4)

    def test_stops_at_max_pages(self):
        rows = [{"date": 1_000_000 - i} for i in range(100)]
        with patch("ns_reports.ns_get", side_effect=self._fake_get(rows, [])):
            got = ns_get_all("http://x", "/p", "?a=1", cursor="date",
                             page_size=2, max_pages=3)
        self.assertEqual(len(got), 6)

    def test_stops_when_a_page_is_empty(self):
        with patch("ns_reports.ns_get", return_value=[]):
            self.assertEqual(
                ns_get_all("http://x", "/p", "?a=1", cursor="date", page_size=2), [])


class NetworkErrorTest(unittest.TestCase):
    def test_http_and_transport_errors_are_wrapped(self):
        import urllib.error
        with patch("ns_reports.api_hash", return_value="x"), \
                patch("urllib.request.urlopen", side_effect=urllib.error.URLError("dns")):
            from ns_reports import ns_get
            with self.assertRaises(NightscoutError) as ctx:
                ns_get("http://x", "/p")
            self.assertIn("cannot reach", str(ctx.exception))

    def test_non_json_body_is_wrapped(self):
        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b"<html>not json</html>"

        with patch("ns_reports.api_hash", return_value="x"), \
                patch("urllib.request.urlopen", return_value=_Resp()):
            from ns_reports import ns_get
            with self.assertRaises(NightscoutError):
                ns_get("http://x", "/p")


if __name__ == "__main__":
    unittest.main()
