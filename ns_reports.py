#!/usr/bin/env python3
"""Weekly Nightscout report generator (v0.3.0).

Fetches the last N days of BG entries and treatments from Nightscout, plus
the active profile and (when present) pump devicestatus, then prints a
compact text report: average BG, GMI, time-in-range, standard deviation,
CV, hypo/hyper reading and episode counts, carbs, insulin totals with a
bolus breakdown, and a per-day table.  A --json flag switches to a single
JSON object.

Nightscout stores SGV in mg/dL by default. This script converts to mmol/L
(÷18) for display and range checks.

UNITS
-----
Nightscout is a mixed-vintage database. The same collection holds records
written by three different eras of tooling, and a report that only knows
one of them silently reports zeros:

  * The household MDI scripts (`ns-log-insulin`): `Insulin` / `Bolus` for
    bolus, `Temp Basal` / `Basal` for basal, dose in `insulin` with legacy
    fallback `amount`.
  * CareLink-bridge pump uploads: `Meal Bolus` (carbs + insulin),
    `Correction Bolus` (insulin), `Combo Bolus` (dual-wave: `insulin` is
    the immediate part, `enteredinsulin` the total, `relative` units/hour,
    `duration` minutes), plus `Carb Correction`, `BG Check`, `Note`.
  * Loop / AAPS: `Temp Basal` rows with `absolute`, and `Combo Bolus` in
    the same Care Portal shape.

Before v0.3.0 only the first era was recognised, so a pump-fed Nightscout
reported `Total bolus: 0.0 U` for a week containing 40 meal boluses and 85
corrections.  Both vocabularies are now summed, and a `Combo Bolus` is
counted from its TOTAL (`enteredinsulin`) rather than its immediate share,
so an extended bolus is not under-counted by its tail.

TARGET RANGE AND UNITS
----------------------
`target_low: 4.0` and `target_low: 97` are the same clinical setting in
different units, and nothing inside `profile.store` reliably distinguishes them
(`units` is usually absent). A target above 30 can only be mg/dL — 30 mmol/L is
540 mg/dL, which no upper target reaches, and no lower target in mg/dL is below
70 — so such a value is converted and `target_units_converted` records it.
Without that guard a mg/dL profile would set a 97-180 range against mmol/L
readings and report every reading as a severe low.

BASAL
-----
A pump does not record basal deliveries as treatments, and CareLink does
not expose them at all. `basal_units` therefore stays "basal treatments in
the window" and is 0.0 on a pump; when that is the case the report says so
and quotes the profile's SCHEDULED basal instead (`basal_scheduled_units`),
derived from the profile's rate schedule. Scheduled is not delivered, and
the two are never added together.

TARGET RANGE
------------
TIR and the low/high counts use the active profile's `target_low` /
`target_high` when the instance supplies them, falling back to the
international consensus 3.9-10.0 mmol/L. Which one was used is printed and
is in the JSON as `target_source`.

DUPLICATES
----------
Two uploaders or a device handover can land two readings on the same
timestamp. Those rows weight that minute twice in every average, so they
are collapsed (newest `srvModified` wins) before any arithmetic, and the
number collapsed is reported.

Usage:
    python3 ns-reports.py [--url http://127.0.0.1:1337] [--days 7] [--json]
    NS_ENV=/path/to/nightscout.env python3 ns-reports.py

Reads NS_URL from env (default http://127.0.0.1:1337) and NS_ENV for
the Nightscout .env path (e.g. /path/to/nightscout.env).
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import statistics
import sys
import urllib.error
import urllib.parse
import urllib.request

__version__ = "0.3.0"

MGDL_TO_MMOL = 18.0

# International consensus range, used when the profile does not carry one.
DEFAULT_TARGET_LOW = 3.9
DEFAULT_TARGET_HIGH = 10.0

# Level-2 bands, from the same consensus (Battelino et al. 2019, Diabetes Care
# 42:1593, Table 2). Level 1 is the target range above; level 2 is the clinically
# significant excursion: below 3.0 mmol/L ("clinically significant hypoglycaemia")
# and above 13.9 mmol/L. Reported because they are the thresholds a clinician
# acts on, and a weekly report that only shows 3.9/10 hides how far past them a
# week went.
LEVEL2_LOW = 3.0
LEVEL2_HIGH = 13.9

# The consensus also sets a variability target, and printing the number without
# the expectation beside it invites the wrong conclusion.
CV_TARGET = 36.0

# A gap longer than this between readings ends an episode. 30 minutes is two
# missed 5-minute slots: long enough that a single dropped packet does not
# split one hypo into two, short enough that two genuinely separate events an
# hour apart are not merged.
EPISODE_GAP_MINUTES = 30

# Event types that carry an insulin DOSE, across every writer in the database.
# Measured by `distinct(eventType)` on a live instance, 2026-11-30 — this is the
# whole vocabulary that exists, not a guess at it:
#
#   ns-log-insulin  Insulin (805)            MDI bolus, dose in `insulin`
#   ns-log-basal    Temp Basal (4)           Tresiba 50 U, dose in `insulin`
#                   Temp Basal Start (1)     RATE + duration, no dose field
#   CareLink bridge Meal Bolus (84)          carbs + insulin
#                   Correction Bolus (87)    insulin
#   Nova            Correction (1)           9 U in `insulin`
#   Care Portal     Snack Bolus (1)          carbs
#   Sleep import    Sleep (23,646)           not a treatment; excluded at fetch
BOLUS_TYPES = (
    "Insulin",
    "Bolus",
    "Correction",
    "Meal Bolus",
    "Correction Bolus",
    "Snack Bolus",
    "Combo Bolus",
)
BASAL_TYPES = ("Temp Basal", "Basal")

# Event types whose records are not part of a diabetes history at all. `Sleep`
# is a 23,646-row health import that shares the collection and would otherwise
# consume the entire page budget on any long window, hiding the real treatments
# behind it. Measured 2026-11-30: 400-day query returns 6,359 rows unfiltered
# (5,835 of them Sleep) and 524 with the filter.
NON_TREATMENT_TYPES = ("Sleep",)

# Two treatments with the same type, the same insulin AND the same carbs, less
# than this many seconds apart, are one event recorded more than once. See
# `dedupe_treatments()` for why this is not the same thing as a real pair.
DUPLICATE_TREATMENT_SECONDS = 120

# CareLink `shieldState`, from Medtronic's therapyAlgorithmState.autoModeShieldState
# (carelink-python-client doc): FEATURE_OFF, AUTO_BASAL, SAFE_BASAL.
#
#   AUTO_BASAL  closed loop running.
#   SAFE_BASAL  engaged but delivering a safe fallback — Medtronic ties it to
#               "waiting for calibration". Counting it as full auto-basal
#               overstates control, so it is reported as its own figure.
#   FEATURE_OFF manual / scheduled basal.
#
# The field is bridge-defined, so a firmware update can add a value without
# notice. Anything unrecognised is counted as inactive and surfaced by name in
# `states_seen`, never silently folded into either bucket.
SMARTGUARD_ACTIVE = ("AUTO_BASAL",)
SMARTGUARD_FALLBACK = ("SAFE_BASAL",)

DEFAULT_TIMEOUT = 30


# ---------------------------------------------------------------------------
# Pure helpers (network-free, unit-testable)
# ---------------------------------------------------------------------------

def _as_float(value):
    """Float value of a JSON scalar, or None. Nightscout sends numbers as strings."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_epoch_ms(value):
    """Epoch milliseconds from a field that may be a number OR an ISO-8601 string.

    `srvModified`/`srvCreated` are documented as ISO-8601 strings and observed as
    epoch-ms integers, and they are absent altogether on roughly a quarter of
    rows. Treating an ISO string with `_as_float` yields None, which makes the
    dedupe tiebreak silently 0 and turns "newest wins" into "first wins" — a
    duplicate would then keep the stale copy instead of the current one.
    """
    number = _as_float(value)
    if number is not None:
        return number
    if isinstance(value, str):
        try:
            return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000
        except ValueError:
            return None
    return None


def treatment_units(t: dict) -> float:
    """Dose units from one treatment: `insulin` field, falling back to `amount`."""
    raw = t.get("insulin")
    if raw is None:
        raw = t.get("amount", 0)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 0.0


def bolus_units(t: dict) -> float:
    """Units delivered by ONE bolus treatment, across every schema in the DB.

    A `Combo Bolus` (dual-wave) is counted from its TOTAL, not its immediate
    share:

      * `enteredinsulin` when present. Note this field is NOT in Nightscout's
        documented v1 treatment schema — it is a Care Portal *form field* name
        that some writers emit. Use it if it is there, never depend on it.
      * Otherwise reconstruct `insulin` (immediate) + `relative` × duration,
        because `relative` is units per hour and `duration` is minutes.
      * Failing both, fall back to `insulin` alone.

    Counting only `insulin` would report a 5 U combo (2 U now, 3 U over 2 h)
    as 2 U — under-counting the dose by its entire extended tail.
    """
    if t.get("eventType") not in BOLUS_TYPES:
        return 0.0
    if t.get("eventType") == "Combo Bolus":
        total = _as_float(t.get("enteredinsulin"))
        if total is not None:
            return total
        immediate = _as_float(t.get("insulin")) or 0.0
        rate = _as_float(t.get("relative")) or 0.0
        minutes = _as_float(t.get("duration")) or 0.0
        if rate or minutes:
            return immediate + rate * minutes / 60.0
        return immediate
    units = _as_float(t.get("insulin"))
    if units is not None:
        return units
    return _as_float(t.get("amount")) or 0.0


def bolus_total(treatments: list) -> float:
    """Sum of bolus doses across MDI and pump event types."""
    return sum(bolus_units(t) for t in treatments)


def basal_total(treatments: list) -> float:
    """Sum of basal doses (eventType Temp Basal|Basal) using the insulin field."""
    return sum(treatment_units(t) for t in treatments if t.get("eventType") in BASAL_TYPES)


def bolus_by_type(treatments: list) -> dict:
    """Bolus units grouped by eventType, largest first, zero entries dropped.

    The meal:correction ratio is the cheapest read on whether the day was
    driven by food or by basal drift, and it is invisible in a single total.
    """
    totals: dict = {}
    for t in treatments:
        units = bolus_units(t)
        if units:
            key = str(t.get("eventType"))
            totals[key] = totals.get(key, 0.0) + units
    return dict(sorted(totals.items(), key=lambda kv: -kv[1]))


def carbs_by_type(treatments: list) -> dict:
    """Carb grams grouped by eventType, largest first, zero entries dropped."""
    totals: dict = {}
    for t in treatments:
        grams = _as_float(t.get("carbs"))
        if grams and grams > 0:
            key = str(t.get("eventType"))
            totals[key] = totals.get(key, 0.0) + grams
    return dict(sorted(totals.items(), key=lambda kv: -kv[1]))


def carbs_total(treatments: list) -> float:
    """Total carbohydrate grams recorded in the window.

    Every Nightscout treatment is one document, so a `carbs` field is summed
    once per record. Rows that carry no carbs (notes, BG checks, basal)
    contribute nothing.

    `Meal` counts: it is the household food log (`ns-log-meal`, 111 rows) and
    it is the ONLY row some meals have — a carb entry logged without a bolus
    is a real intake. Its overlap with a paired `Meal Bolus` is one row in 111
    (measured 2026-11-30), and pass records are collapsed by
    `dedupe_treatments()` before this is called.
    """
    total = 0.0
    for t in treatments:
        grams = _as_float(t.get("carbs"))
        if grams is not None and grams > 0:
            total += grams
    return total


def treatment_epoch(t: dict):
    """Unix seconds for a treatment, or None.

    `created_at` is the field every writer in this database sets; `date` (epoch
    ms) is set by some and `timestamp` by others. Falling through all three
    means a record from any era can be ordered against the others.
    """
    created = t.get("created_at")
    if isinstance(created, str):
        try:
            return dt.datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    for key, scale in (("date", 1000.0), ("mills", 1000.0), ("timestamp", None)):
        value = t.get(key)
        if value is None:
            continue
        if scale is None and isinstance(value, str):
            try:
                return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
        number = _as_float(value)
        if number is not None:
            return number / 1000.0 if scale else number
    return None


def dedupe_treatments(treatments: list,
                      window_seconds: int = DUPLICATE_TREATMENT_SECONDS) -> tuple:
    """Collapse treatments that describe ONE event, recorded more than once.

    A re-sent treatment is not a duplicate row in the database — Nightscout
    dedups those — it is a *different* row with a different `_id`, because the
    sender derived that id from a field that moved. Measured on a live instance,
    2026-11-30: a single 30 g / 4.1 U breakfast landed as five `Meal Bolus`
    rows across three `created_at` seconds, each with its own `identifier`, all
    from one bridge.

    The test is deliberately narrow: **same eventType, same insulin AND same
    carbs** (all three, compared as values) within `window_seconds`. That
    excludes what it must exclude:

      * Two different boluses are two different insulin values.
      * A pump's 2 U up-front plus 3 U extended over two hours is one
        `Combo Bolus` row, not two rows.
      * A carb log beside its bolus differs in eventType or in carbs.

    It cannot distinguish two genuinely identical doses given seconds apart —
    nothing in the record can, because the record IS identical. That limitation
    is stated in the report rather than papered over, and the count of collapsed
    rows is always reported so a suspicious number is visible.

    Returns `(treatments, collapsed_count)` and keeps the EARLIEST of a cluster,
    which is when the event actually happened.
    """
    kept: list = []
    collapsed = 0
    # Bucket by the identity tuple so the comparison is O(n), not O(n^2).
    by_identity: dict = {}
    for t in treatments:
        if not isinstance(t, dict):
            continue
        key = (
            t.get("eventType"),
            _as_float(t.get("insulin")),
            _as_float(t.get("carbs")),
        )
        epoch = treatment_epoch(t)
        by_identity.setdefault(key, []).append((epoch, t))

    for key, items in by_identity.items():
        timed = [item for item in items if item[0] is not None]
        untimed = [item[1] for item in items if item[0] is None]
        timed.sort(key=lambda pair: pair[0])
        cluster: list = []
        for epoch, t in timed:
            if cluster and epoch - cluster[-1][0] <= window_seconds:
                cluster.append((epoch, t))
                continue
            # Close the cluster: keep its FIRST member, count the rest as
            # collapsed. Extending with every member was the bug that made this
            # function a no-op while reporting collapses it had not done.
            if cluster:
                kept.append(cluster[0][1])
                collapsed += len(cluster) - 1
            cluster = [(epoch, t)]
        if cluster:
            kept.append(cluster[0][1])
            collapsed += len(cluster) - 1
        kept.extend(untimed)   # cannot be placed in time, so cannot be collapsed

    return kept, collapsed


def gmi(mean_mgdl: float) -> float:
    """Glucose Management Indicator (ADA 2018): 3.31 + 0.02392 * mean_mgdl, 1 dp."""
    return round(3.31 + 0.02392 * mean_mgdl, 1)


def cv(mean: float, std: float) -> float:
    """Coefficient of variation: std / mean * 100 (0.0 when mean is 0)."""
    if mean == 0:
        return 0.0
    return std / mean * 100.0


def mmol(bg_mgdl: float) -> float:
    return bg_mgdl / MGDL_TO_MMOL


# Readings are stored as INTEGER mg/dL and displayed at one decimal place, but
# the thresholds are mmol/L. The two do not line up: 70 mg/dL is 3.8889 mmol/L
# and DISPLAYS as "3.9", while a plain `v < 3.9` test calls it a low. 180 divides
# exactly, so only the bottom edge is wrong — and asymmetrically, which is why it
# survived. Measured: 41 such readings in 90 days.
#
# The fix is to compare with a half-display-step tolerance, so anything that
# DISPLAYS as the boundary is treated as the boundary. 0.05 is half of the one
# decimal place the report prints; `low - EPSILON` is the largest value that
# still rounds to `low`.
DISPLAY_STEP = 0.1
EPSILON = DISPLAY_STEP / 2.0


def in_range(bg_mmol: float, low: float = DEFAULT_TARGET_LOW,
             high: float = DEFAULT_TARGET_HIGH) -> bool:
    """Target-range test, inclusive at both ends and consistent with the display.

    A reading is in range when it ROUNDS to a value inside `[low, high]`, not
    only when the unrounded figure does. Without that, a value displaying `3.9`
    could be classified low, and the number on the axis would contradict the
    colour of the trace.
    """
    return (low - EPSILON) <= bg_mmol <= (high + EPSILON)


def is_low(bg_mmol: float, low: float = DEFAULT_TARGET_LOW) -> bool:
    """Below range, using the same tolerance as `in_range` — the exact complement."""
    return bg_mmol < (low - EPSILON)


def is_high(bg_mmol: float, high: float = DEFAULT_TARGET_HIGH) -> bool:
    """Above range, using the same tolerance as `in_range` — the exact complement."""
    return bg_mmol > (high + EPSILON)


# ---------------------------------------------------------------------------
# Entry hygiene
# ---------------------------------------------------------------------------

def _ms_to_dt(ms, tz: dt.tzinfo = dt.timezone.utc) -> dt.datetime:
    return dt.datetime.fromtimestamp(ms / 1000.0, tz=tz)


def usable_entries(entries: list) -> list:
    """Entries that can be placed in time: a numeric `sgv` and a numeric `date`.

    A reading with no timestamp cannot be assigned to a day or a window, so
    counting it in a windowed report would inflate `readings` against a
    `start_date`/`end_date` that cannot contain it.
    """
    out = []
    for e in entries or []:
        if not isinstance(e, dict):
            continue
        sgv = _as_float(e.get("sgv"))
        ms = _as_float(e.get("date"))
        if sgv is None or ms is None:
            continue
        out.append(e)
    return out


def dedupe_entries(entries: list) -> tuple:
    """Collapse readings sharing an epoch millisecond.

    Returns `(entries, removed)`. When two uploaders write the same minute
    (a bridge handover, a re-uploaded batch) the newest `srvModified` wins —
    it is the one the instance itself considers current.

    Without this, a duplicated minute weights that five-minute period twice
    in every mean, TIR percentage and low count, and no arithmetic afterwards
    can undo the skew.
    """
    best: dict = {}
    for e in entries:
        key = _as_float(e.get("date"))
        current = best.get(key)
        if current is None:
            best[key] = e
            continue
        if (_as_epoch_ms(e.get("srvModified")) or 0) >= (_as_epoch_ms(current.get("srvModified")) or 0):
            best[key] = e
    ordered = [best[k] for k in sorted(best)]
    return ordered, max(0, len(entries) - len(ordered))


def entries_in_window(entries: list, start: dt.datetime, end: dt.datetime) -> list:
    """Readings whose timestamp falls inside `[start, end]`.

    Entries with no numeric timestamp are excluded rather than compared: they
    cannot be placed in the window, and letting `None <= ms` raise would turn a
    single malformed row into a failed run.
    """
    start_ms = int(start.timestamp() * 1000)
    end_ms = int(end.timestamp() * 1000)
    out = []
    for e in entries or []:
        ms = _as_float(e.get("date")) if isinstance(e, dict) else None
        if ms is not None and start_ms <= ms <= end_ms:
            out.append(e)
    return out


def count_episodes(entries: list, low: float, high: float,
                   gap_minutes: int = EPISODE_GAP_MINUTES) -> tuple:
    """Count low and high EPISODES, as opposed to readings.

    An episode is a run of consecutive readings past a threshold, where "a run"
    tolerates a gap of up to `gap_minutes` between readings. Counting readings
    instead — which `lows`/`highs` still do — makes one long hypo look like six
    separate events, so the two numbers answer different questions and both are
    reported.

    Returns `(hypo_episodes, hyper_episodes)`.
    """
    timed = []
    for e in entries or []:
        if not isinstance(e, dict):
            continue
        ms = _as_float(e.get("date"))
        sgv = _as_float(e.get("sgv"))
        if ms is None or sgv is None:
            continue
        timed.append((ms, mmol(sgv)))
    timed.sort()
    hypo = hyper = 0
    in_hypo = in_hyper = False
    prev_ms = None
    gap_ms = gap_minutes * 60 * 1000
    for ms, bg in timed:
        broken = prev_ms is not None and ms - prev_ms > gap_ms
        if broken:
            in_hypo = in_hyper = False
        if is_low(bg, low):
            if not in_hypo:
                hypo += 1
                in_hypo = True
            in_hyper = False
        elif is_high(bg, high):
            if not in_hyper:
                hyper += 1
                in_hyper = True
            in_hypo = False
        else:
            in_hypo = in_hyper = False
        prev_ms = ms
    return hypo, hyper


# ---------------------------------------------------------------------------
# Profile
# ---------------------------------------------------------------------------

def _step_value(value, default=None):
    """First value of a profile setting that may be a scalar or a time schedule.

    Nightscout stores `target_low` as a scalar string on the common single-target
    profile and as a `[{time, value}]` list when targets vary through the day.
    Per-time targets are not modelled here; the 00:00 value is used, which is
    the whole schedule for the scalar case and the start of day otherwise.
    """
    if isinstance(value, list):
        if not value:
            return default
        first = value[0]
        if isinstance(first, dict):
            return _as_float(first.get("value")) or default
        return _as_float(first) or default
    parsed = _as_float(value)
    return parsed if parsed is not None else default


def _minutes_of_day(stamp) -> int:
    """Minutes since midnight for a `HH:MM` (or `HH:MM:SS`) schedule key."""
    try:
        parts = str(stamp).split(":")
        return int(parts[0]) * 60 + int(parts[1])
    except (IndexError, TypeError, ValueError):
        return 0


def scheduled_basal_per_day(basal) -> float:
    """Units/day implied by a profile basal schedule.

    The schedule is a step function: each entry's rate applies until the next
    entry's start time, wrapping at midnight. A single `00:00` step of 1.2 U/h
    therefore yields 28.8 U/day.

    This is SCHEDULED, not delivered. On a pump it is what the profile asks
    for, and nothing in this report should be read as delivery.
    """
    if not isinstance(basal, list) or not basal:
        return 0.0
    steps = []
    for entry in basal:
        if not isinstance(entry, dict):
            continue
        rate = _as_float(entry.get("value"))
        if rate is None:
            continue
        steps.append((_minutes_of_day(entry.get("time", "00:00")), rate))
    if not steps:
        return 0.0
    steps.sort()
    total = 0.0
    for i, (start, rate) in enumerate(steps):
        end = steps[i + 1][0] if i + 1 < len(steps) else 24 * 60
        span = end - start
        if span < 0:      # wrapped past midnight on an unsorted writer
            span += 24 * 60
        total += rate * span / 60.0
    return total


def profile_settings(doc) -> dict:
    """Active profile settings from an `/api/v1/profile.json` document.

    Returns a dict with `target_low`, `target_high`, `timezone`,
    `basal_scheduled_per_day` and `name`. Every field is optional: an instance
    with no profile (or one this function does not recognise) returns the
    consensus defaults rather than failing the run, because the glucose half of
    the report does not depend on it.
    """
    settings = {
        "name": None,
        "target_low": DEFAULT_TARGET_LOW,
        "target_high": DEFAULT_TARGET_HIGH,
        "timezone": None,
        "basal_scheduled_per_day": 0.0,
        "found": False,
    }
    if not isinstance(doc, list) or not doc or not isinstance(doc[0], dict):
        return settings
    root = doc[0]
    store = root.get("store")
    if not isinstance(store, dict) or not store:
        return settings
    name = root.get("defaultProfile")
    active = store.get(name) if name in store else None
    if not isinstance(active, dict):
        active = next((v for v in store.values() if isinstance(v, dict)), None)
    if not isinstance(active, dict):
        return settings

    settings["found"] = True
    settings["name"] = name or next(iter(store), None)
    low = _step_value(active.get("target_low"), DEFAULT_TARGET_LOW)
    high = _step_value(active.get("target_high"), DEFAULT_TARGET_HIGH)

    # UNIT GUARD. `target_low: 4.0` and `target_low: 97` are the same clinical
    # setting in different units, and nothing inside `profile.store` reliably
    # distinguishes them — `units` is usually absent. Taking 97 at face value
    # against a mmol/L reading makes every reading a near-fatal low and TIR
    # collapse to 0%, so a target above 30 can only be mg/dL and is converted.
    # 30 mmol/L = 540 mg/dL: no upper target is ever that high in mmol/L, and no
    # lower target is ever that low in mg/dL (70 mg/dL is 3.9 mmol/L).
    if low and low > 30.0:
        low = low / MGDL_TO_MMOL
    if high and high > 30.0:
        high = high / MGDL_TO_MMOL
    settings["target_low"] = low
    settings["target_high"] = high
    tz_name = active.get("timezone")
    if isinstance(tz_name, str) and tz_name:
        settings["timezone"] = tz_name
    settings["basal_scheduled_per_day"] = scheduled_basal_per_day(active.get("basal"))
    raw_low = _as_float(active.get("target_low")) if not isinstance(
        active.get("target_low"), list) else None
    settings["units_converted"] = bool(raw_low and raw_low > 30.0)
    return settings


def resolve_timezone(name):
    """`(tzinfo, effective_name)` for a timezone name, falling back to UTC.

    The second element is the name that will ACTUALLY be used — not the one that
    was asked for. Callers print it, and a report whose header says
    `Europe/London` while its days are bucketed in UTC is worse than one that
    admits it fell back: the reader would trust the wrong boundary.

    tzdata is not always installed, and a report must not fail because of it —
    a UTC day boundary is off by an hour in BST but is still a report.
    """
    if not name:
        return dt.timezone.utc, "UTC"
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name), name
    except Exception:
        return dt.timezone.utc, f"UTC (could not resolve {name!r})"


# ---------------------------------------------------------------------------
# Pump state (devicestatus)
# ---------------------------------------------------------------------------

def _ds_time_ms(row: dict):
    """Epoch ms for a devicestatus row: `mills` when present, else `created_at`."""
    ms = _as_float(row.get("mills"))
    if ms is not None:
        return ms
    created = row.get("created_at")
    if not isinstance(created, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(created.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.timestamp() * 1000


def _deep(row: dict, path: str):
    node = row
    for part in path.split("."):
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    return node


def _hours_from_label(label):
    """`278 h` -> 278.0. CareLink renders durations as a string."""
    if not isinstance(label, str):
        return None
    try:
        return float(label.strip().split()[0])
    except (IndexError, ValueError):
        return None


def pump_summary(devicestatus: list, now: dt.datetime, days: int) -> "dict | None":
    """Time-weighted pump state over the window, from devicestatus rows.

    Every percentage here is weighted by MINUTES, not by row count. A pump
    uploads roughly one devicestatus document per CGM slot, so a window that
    is half in auto mode and half manually run can otherwise be counted as
    whichever state happened to upload more often — and a fetch gap makes that
    skew worse, not better. Each row is credited with the interval up to the
    next row, capped at `MAX_WEIGHT_MINUTES` so a twelve-hour gap cannot be
    attributed to the state that preceded it.

    Returns None when there are no usable rows.
    """
    rows = [r for r in (devicestatus or []) if isinstance(r, dict)]
    timed = []
    for row in rows:
        ms = _ds_time_ms(row)
        if ms is not None:
            timed.append((ms, row))
    if not timed:
        return None
    timed.sort(key=lambda pair: pair[0])

    max_weight = 15 * 60 * 1000
    end_ms = now.timestamp() * 1000
    weighted = []
    for i, (ms, row) in enumerate(timed):
        nxt = timed[i + 1][0] if i + 1 < len(timed) else min(end_ms, ms + max_weight)
        weighted.append((min(max(nxt - ms, 0), max_weight), (ms, row)))

    total_weight = sum(w for w, _ in weighted) or 1
    active_weight = 0
    fallback_weight = 0
    states: dict = {}
    reservoir_values = []
    battery_values = []
    uploader_battery = []
    software = None
    model = None
    sensor_hours = None
    first_active_ms = None
    suspend_episodes = 0
    prev_suspend = False
    prev_ms = None
    gap_ms = EPISODE_GAP_MINUTES * 60 * 1000

    for weight, (ms, row) in weighted:
        shield = _deep(row, "pump.autoMode.shieldState")
        label = "UNKNOWN" if shield is None else str(shield)
        states[label] = states.get(label, 0) + weight
        if label in SMARTGUARD_ACTIVE:
            active_weight += weight
            if first_active_ms is None or ms < first_active_ms:
                first_active_ms = ms
        elif label in SMARTGUARD_FALLBACK:
            fallback_weight += weight

        # A suspension is a LEVEL re-asserted on every row inside the episode,
        # not an edge: counting rows reports one suspend as dozens. Measured on
        # a live 780G, 74 "suspended" rows covered 5 real episodes in 48 h. So
        # count ONSETS, with the same gap tolerance the glucose episodes use.
        suspended = _deep(row, "pump.autoMode.suspendFired") is True
        resumed = prev_ms is None or ms - prev_ms > gap_ms
        if suspended and (not prev_suspend or resumed):
            suspend_episodes += 1
        prev_suspend = suspended
        prev_ms = ms
        reservoir = _as_float(_deep(row, "pump.reservoir"))
        if reservoir is not None:
            reservoir_values.append(reservoir)
        battery = _as_float(_deep(row, "pump.battery.percent"))
        if battery is not None:
            battery_values.append(battery)
        phone = _as_float(_deep(row, "uploader.battery"))
        if phone is not None:
            uploader_battery.append(phone)
        software = _deep(row, "pump.extended.Pump software") or software
        model = _deep(row, "pump.extended.Pump model") or model
        label = _deep(row, "pump.extended.Sensor remaining")
        if label is not None:
            sensor_hours = _hours_from_label(label) or sensor_hours

    def pct(weight):
        return round(100.0 * weight / total_weight, 1)

    return {
        "device": str(timed[-1][1].get("device")) if timed[-1][1].get("device") else None,
        "model": model,
        "software": software,
        "smartguard_active_percent": pct(active_weight),
        # Engaged but in Medtronic's safe fallback (typically waiting for a
        # calibration). Reported apart from active, because adding it would
        # claim more closed-loop time than the pump actually provided.
        "smartguard_fallback_percent": pct(fallback_weight),
        "states_seen": {k: pct(v) for k, v in sorted(states.items(), key=lambda kv: -kv[1])},
        "reservoir_units_now": round(reservoir_values[-1], 1) if reservoir_values else None,
        "reservoir_units_min": round(min(reservoir_values), 1) if reservoir_values else None,
        "reservoir_units_mean": round(statistics.mean(reservoir_values), 1) if reservoir_values else None,
        "battery_percent_now": round(battery_values[-1]) if battery_values else None,
        "battery_percent_min": round(min(battery_values)) if battery_values else None,
        "uploader_battery_percent_min": round(min(uploader_battery)) if uploader_battery else None,
        "sensor_remaining_hours": sensor_hours,
        # When SmartGuard FIRST held a row in the active state. A percentage over
        # a window that mostly predates switch-on reads as poor control when it
        # means "not started yet"; the timestamp lets the reader see which.
        "smartguard_since": (
            dt.datetime.fromtimestamp(first_active_ms / 1000.0, tz=dt.timezone.utc).isoformat()
            if first_active_ms is not None else None
        ),
        "suspend_episodes": suspend_episodes,
        "rows": len(timed),
    }


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------

def _bucket_sgv_entries(entries: list, tz: dt.tzinfo = dt.timezone.utc) -> dict:
    """Group SGV values by calendar day in `tz` (UTC unless told otherwise)."""
    by_day: dict = {}
    for e in entries:
        sgv = _as_float(e.get("sgv"))
        ms = _as_float(e.get("date"))
        if sgv is None or ms is None:
            continue
        day = _ms_to_dt(ms, tz).date()
        by_day.setdefault(day, []).append(sgv)
    return by_day


def _daily_rows_from_buckets(by_day: dict, low: float = DEFAULT_TARGET_LOW,
                             high: float = DEFAULT_TARGET_HIGH) -> list:
    """Convert bucketed SGV into the report row format."""
    rows: list = []
    for day in sorted(by_day):
        vals = [mmol(s) for s in by_day[day]]
        tir = sum(1 for b in vals if in_range(b, low, high)) / len(vals) * 100
        rows.append({
            "date": day.isoformat(),
            "readings": len(vals),
            "avg_bg_mmol": round(statistics.mean(vals), 1),
            "tir_percent": round(tir),
            "lows": sum(1 for b in vals if is_low(b, low)),
            "highs": sum(1 for b in vals if is_high(b, high)),
        })
    return rows


def daily_breakdown(entries: list, days: int,
                    now: "dt.datetime | None" = None,
                    tz: dt.tzinfo = dt.timezone.utc,
                    low: float = DEFAULT_TARGET_LOW,
                    high: float = DEFAULT_TARGET_HIGH) -> list:
    """Bucket SGV entries by calendar day, clamped to the report window.

    Returns one row per in-window day that has >=1 reading, sorted ascending:
    date, readings, avg_bg_mmol, tir_percent, lows (<low), highs (>high).

    The window is `[start, end]` with `end` = `now`'s date in `tz` (a plain
    date is used as-is) and `start = end - days`, matching build_report's
    `start_date`/`end_date`. When `now` is omitted the window anchors at the
    latest entry day, so ad-hoc calls over fixed data still honor `days`.

    `tz` matters for anyone not on UTC: bucketing a UK summer week by UTC day
    moves every reading between 23:00 and 00:00 local into the wrong day.
    """
    by_day = _bucket_sgv_entries(entries, tz)
    if not by_day:
        return []
    if now is None:
        end = max(by_day)
    elif isinstance(now, dt.datetime):
        end = now.astimezone(tz).date() if now.tzinfo else now.date()
    else:
        end = now
    start = end - dt.timedelta(days=days)
    windowed = {day: vals for day, vals in by_day.items() if start <= day <= end}
    return _daily_rows_from_buckets(windowed, low, high)


def _bg_stats(bgs_mmol: list, low: float, high: float) -> dict:
    """Mean/std/TIR plus hypo/hyper counts for a window."""
    if bgs_mmol:
        avg = statistics.mean(bgs_mmol)
        std = statistics.pstdev(bgs_mmol)
        tir = sum(1 for b in bgs_mmol if in_range(b, low, high)) / len(bgs_mmol) * 100
    else:
        avg = std = tir = 0.0
    return {
        "avg": avg,
        "std": std,
        "tir": tir,
        "lows": sum(1 for b in bgs_mmol if is_low(b, low)),
        "highs": sum(1 for b in bgs_mmol if is_high(b, high)),
        "very_lows": sum(1 for b in bgs_mmol if b < (LEVEL2_LOW - EPSILON)),
        "very_highs": sum(1 for b in bgs_mmol if b > (LEVEL2_HIGH + EPSILON)),
        # Share of the window that actually carries data. The consensus asks for
        # 14 days at >=70% sensor active before a TIR is read as representative;
        # a 7-day window systematically under-samples hypoglycaemia, which is
        # episodic. Printing TIR without this invites over-reading it.
        "coverage_percent": 0.0,
    }


def build_report(entries: list, treatments: list, days: int,
                 now: "dt.datetime | None" = None,
                 profile: "dict | None" = None,
                 devicestatus: "list | None" = None,
                 tz: dt.tzinfo = dt.timezone.utc,
                 timezone_name: "str | None" = None) -> dict:
    """Aggregate everything into the report dict (the --json key set).

    `profile` is the `profile_settings()` dict; when omitted the consensus
    target range and no scheduled basal are used. `devicestatus` adds the pump
    block; when absent (or empty) `pump` is null.
    """
    now = now or dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    start_dt = now - dt.timedelta(days=days)

    profile = profile or profile_settings(None)
    low = profile.get("target_low", DEFAULT_TARGET_LOW)
    high = profile.get("target_high", DEFAULT_TARGET_HIGH)

    usable = usable_entries(entries)
    unique, duplicates = dedupe_entries(usable)
    windowed = entries_in_window(unique, start_dt, now)

    treatments = [t for t in (treatments or [])
                  if isinstance(t, dict) and t.get("eventType") not in NON_TREATMENT_TYPES]
    treatments, treatments_collapsed = dedupe_treatments(treatments)

    bgs_mmol = entry_series(windowed)
    stats = _bg_stats(bgs_mmol, low, high)

    # Coverage: how much of the requested window actually carries readings.
    # Expected slots assume a 5-minute sensor; a coarser one is not wrong, it is
    # just a different device, so this is a floor rather than a verdict.
    expected_slots = max(days * 24 * 60 / 5.0, 1.0)
    coverage = round(min(100.0, len(bgs_mmol) / expected_slots * 100.0), 0)
    hypo_episodes, hyper_episodes = count_episodes(windowed, low, high)

    delivered_basal = basal_total(treatments)
    scheduled_per_day = profile.get("basal_scheduled_per_day") or 0.0
    if delivered_basal:
        basal_source = "treatments"
    elif scheduled_per_day:
        basal_source = "profile_schedule"
    else:
        basal_source = "none"

    report = {
        "window_days": days,
        "start_date": start_dt.astimezone(tz).date().isoformat(),
        "end_date": now.astimezone(tz).date().isoformat(),
        "readings": len(bgs_mmol),
        "avg_bg_mmol": round(stats["avg"], 1),
        "std_dev_mmol": round(stats["std"], 1),
        "gmi_percent": gmi(stats["avg"] * MGDL_TO_MMOL),
        "cv_percent": round(cv(stats["avg"], stats["std"])),
        "time_in_range_percent": round(stats["tir"]),
        "lows": stats["lows"],
        "highs": stats["highs"],
        "very_lows": stats["very_lows"],
        "very_highs": stats["very_highs"],
        "coverage_percent": coverage,
        "target_low": low,
        "target_high": high,
        "target_source": "profile" if profile.get("found") else "default",
        # True when the profile's targets arrived in mg/dL and were converted.
        "target_units_converted": bool(profile.get("units_converted")),
        "timezone": timezone_name or profile.get("timezone") or "UTC",
        "duplicates_removed": duplicates,
        "duplicate_treatments_collapsed": treatments_collapsed,
        "hypo_episodes": hypo_episodes,
        "hyper_episodes": hyper_episodes,
        "carbs_grams": round(carbs_total(treatments)),
        "carbs_by_type": {k: round(v) for k, v in carbs_by_type(treatments).items()},
        "basal_units": float(round(delivered_basal, 1)),
        "basal_source": basal_source,
        "basal_scheduled_units": float(round(scheduled_per_day * days, 1)),
        "bolus_units": float(round(bolus_total(treatments), 1)),
        "bolus_by_type": {k: round(v, 1) for k, v in bolus_by_type(treatments).items()},
        "daily": daily_breakdown(windowed, days, now=now, tz=tz, low=low, high=high),
        "pump": pump_summary(devicestatus, now, days) if devicestatus else None,
    }
    return report


def render_daily_table(rows: list) -> list:
    """Fixed-width text table for the daily breakdown section."""
    widths = (11, 10, 7, 7, 6)

    def fmt_row(cells) -> str:
        return "".join(str(c).ljust(w) for c, w in zip(cells, widths)) + str(cells[-1])

    lines = [fmt_row(["Day", "Readings", "Avg", "TIR%", "Lows", "Highs"])]
    for r in rows:
        lines.append(fmt_row([
            r["date"],
            r["readings"],
            f"{r['avg_bg_mmol']:.1f}",
            f"{r['tir_percent']}%",
            r["lows"],
            r["highs"],
        ]))
    return lines


def _plural(count: int, singular: str, plural: str = None) -> str:
    return singular if count == 1 else (plural or singular + "s")


def _render_text_report(report: dict, bgs_mmol: list,
                        tz: dt.tzinfo = dt.timezone.utc) -> str:
    """Format the text report body (header, totals, pump, extremes, daily table)."""
    low = report["target_low"]
    high = report["target_high"]
    low_label = f"<{low:g}"
    high_label = f">{high:g}"

    header = (
        f"Nightscout report: {report['start_date']} → {report['end_date']} "
        f"({report['window_days']} {_plural(report['window_days'], 'day')}, "
        f"{report['timezone']})"
    )
    readings = (f"  Readings: {report['readings']} "
                f"({report['coverage_percent']:.0f}% of expected)")
    if report["duplicates_removed"]:
        readings += f" ({report['duplicates_removed']} duplicate timestamps collapsed)"

    summary = (
        f"  {report['avg_bg_mmol']:.1f} mmol/L avg · "
        f"TIR {report['time_in_range_percent']}% · "
        f"CV {report['cv_percent']}% · "
        f"GMI {report['gmi_percent']}%"
    )
    lines = [
        header,
        summary,
        readings,
        f"  Average:  {report['avg_bg_mmol']:.1f} mmol/L",
        f"  GMI: {report['gmi_percent']}%",
        f"  Std dev:  {report['std_dev_mmol']:.1f} mmol/L",
        f"  CV: {report['cv_percent']}% (consensus target <={CV_TARGET:g}%)",
        f"  Time in range ({low:g}–{high:g} mmol/L): {report['time_in_range_percent']}%",
        f"  Lows ({low_label}): {report['lows']} readings in "
        f"{report['hypo_episodes']} {_plural(report['hypo_episodes'], 'episode')}",
        f"  Highs ({high_label}): {report['highs']} readings in "
        f"{report['hyper_episodes']} {_plural(report['hyper_episodes'], 'episode')}",
        f"  Level 2 (<{LEVEL2_LOW:g} / >{LEVEL2_HIGH:g}): "
        f"{report['very_lows']} very low, {report['very_highs']} very high",
        f"  Carbs: {report['carbs_grams']} g"
        + (
            " (" + " · ".join(f"{k.lower()} {v}" for k, v in report["carbs_by_type"].items()) + ")"
            if report["carbs_by_type"] else ""
        ),
    ]

    bolus_line = f"  Total bolus: {report['bolus_units']:.1f} U"
    if report["bolus_by_type"]:
        parts = " · ".join(f"{k.lower()} {v:.1f}" for k, v in report["bolus_by_type"].items())
        bolus_line += f" ({parts})"
    if report["duplicate_treatments_collapsed"]:
        bolus_line += (
            f" — {report['duplicate_treatments_collapsed']} re-sent "
            f"{_plural(report['duplicate_treatments_collapsed'], 'record')} collapsed"
        )
    lines.append(bolus_line)

    if report["basal_source"] == "treatments":
        lines.append(f"  Total basal: {report['basal_units']:.1f} U")
    elif report["basal_source"] == "profile_schedule":
        per_day = report["basal_scheduled_units"] / report["window_days"]
        lines.append(
            f"  Total basal: not recorded "
            f"(pump rate {per_day:.1f} U/day → {report['basal_scheduled_units']:.1f} U scheduled)"
        )
    else:
        lines.append("  Total basal: 0.0 U (no basal entries or profile schedule)")

    pump = report.get("pump")
    if pump:
        name = " ".join(x for x in (pump.get("model"), pump.get("software")) if x) or "pump"
        lines.append("")
        since = ""
        if pump.get("smartguard_since"):
            started = dt.datetime.fromisoformat(pump["smartguard_since"]).astimezone(tz)
            since = f", first seen {started:%Y-%m-%d %H:%M}"
        lines.append(
            f"  Pump ({name}): SmartGuard active {pump['smartguard_active_percent']}% "
            f"of the window{since}"
        )
        details = []
        if pump.get("reservoir_units_now") is not None:
            details.append(
                f"reservoir {pump['reservoir_units_now']:.1f} U "
                f"(min {pump['reservoir_units_min']:.1f} U)"
            )
        if pump.get("battery_percent_now") is not None:
            details.append(f"battery {pump['battery_percent_now']}%")
        if pump.get("sensor_remaining_hours") is not None:
            details.append(f"sensor {pump['sensor_remaining_hours']:.0f} h left")
        if details:
            lines.append("    " + " · ".join(details))

    lines.extend(_render_extremes(bgs_mmol, low, high))
    lines.append("")
    if report["daily"]:
        lines.extend(render_daily_table(report["daily"]))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Network layer
# ---------------------------------------------------------------------------

def _env_path() -> str:
    path = os.environ.get("NS_ENV")
    if not path:
        raise RuntimeError("NS_ENV must point to your Nightscout .env file")
    return path


def api_hash() -> str:
    path = _env_path()
    with open(path) as f:
        for line in f:
            if line.startswith("API_SECRET="):
                secret = line.split("=", 1)[1].strip()
                return hashlib.sha1(secret.encode()).hexdigest()
    raise RuntimeError("API_SECRET not found in " + path)


class NightscoutError(RuntimeError):
    """A Nightscout request could not be completed."""


def ns_get(base: str, path: str, params: str = "",
           timeout: int = DEFAULT_TIMEOUT) -> list:
    """GET `path` and return the decoded JSON.

    HTTP errors and transport failures both surface as `NightscoutError` with
    the URL in the message: a refused connection or DNS failure used to emerge
    as a bare traceback that said nothing about which request died.
    """
    url = f"{base}{path}{params}"
    req = urllib.request.Request(url, headers={"API-SECRET": api_hash()})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            payload = r.read().decode()
    except urllib.error.HTTPError as e:
        raise NightscoutError(f"HTTP {e.code} from {url}: {e.reason}") from None
    except urllib.error.URLError as e:
        raise NightscoutError(f"cannot reach {url}: {e.reason}") from None
    if not payload.strip():
        return []
    try:
        return json.loads(payload)
    except ValueError:
        raise NightscoutError(f"response from {url} is not JSON") from None


def ns_get_all(base: str, path: str, params: str, cursor: str,
               page_size: int = 10000, max_pages: int = 80,
               timeout: int = DEFAULT_TIMEOUT) -> list:
    """GET every page of a collection query, walking a TIME CURSOR backwards.

    Nightscout returns the newest row first and applies `count` as a hard limit,
    so a window holding more than one page's worth of rows loses the remainder
    silently — the totals then look low for no visible reason. It has to be
    paged, and the obvious `skip` is the wrong lever: **this API ignores
    `skip`**, measured 2026-11-30 (`skip=0` and `skip=100` returned an identical
    first page), so a skip-based loop would fetch page 1 forever and duplicate
    every row.

    It does honour a `find[...]` window, so the cursor is the oldest timestamp
    already seen: each subsequent request bounds the query with
    `<cursor_field> < that value` and takes the next page down. No overlap, no
    duplicates, and it terminates on a short page.

    `cursor` is the dotted field the window is expressed in — `date` for entries
    (epoch milliseconds) and `created_at` for treatments (ISO-8601 string) —
    because a treatment document carries no `date` at all.
    """
    from urllib.parse import quote

    compare = "find[%s][$lt]" % cursor
    field = cursor.split(".")[-1]
    out: list = []
    bound = None
    for _ in range(max_pages):
        sep = "&" if "?" in params else "?"
        query = f"{params}{sep}count={page_size}"
        if bound is not None:
            query += f"&{quote(compare)}={quote(str(bound), safe='')}"
        chunk = ns_get(base, path, query, timeout=timeout)
        if not isinstance(chunk, list) or not chunk:
            break
        out.extend(chunk)
        if len(chunk) < page_size:
            break
        # The server's own ordering is newest-first; take the minimum as the
        # cursor rather than assuming the last element, so an instance that
        # reverses the order cannot make the loop re-fetch the same page.
        values = []
        for row in chunk:
            value = row.get(field) if isinstance(row, dict) else None
            if value is not None:
                values.append(value)
        if not values:
            break
        bound = min(values) if isinstance(values[0], (int, float)) else min(str(v) for v in values)
    return out


def _iso_z(moment: dt.datetime) -> str:
    return moment.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def fetch_entries(base: str, days: int, timeout: int = DEFAULT_TIMEOUT) -> list:
    since = int((dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).timestamp() * 1000)
    return ns_get_all(base, "/api/v1/entries.json",
                      f"?find[date][$gte]={since}", cursor="date",
                      timeout=timeout) or []


def fetch_treatments(base: str, days: int, timeout: int = DEFAULT_TIMEOUT) -> list:
    # The household logging scripts (ns-log-insulin / ns-log-meal) never set
    # the `date` epoch field — only `created_at` (ISO-8601 UTC). Querying
    # find[date] silently matches nothing and every total reads 0.0 U, so
    # filter on created_at instead. Verified 2026-08-18 against live NS.
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    # Exclude the health-import types AT THE SERVER, not after download. `Sleep`
    # alone is 23,646 rows and shares the collection with the treatments; on a
    # long window it fills every page before a single bolus is returned.
    # Measured 2026-11-30 on a 400-day window: 6,359 rows unfiltered vs 524
    # filtered, and the unfiltered page budget stopped before reaching the
    # boluses. `find[eventType][$ne]=Sleep` is honoured by the API.
    params = f"?find[created_at][$gte]={_iso_z(since)}"
    for excluded in NON_TREATMENT_TYPES:
        params += f"&find%5BeventType%5D%5B%24ne%5D={excluded}"
    return ns_get_all(base, "/api/v1/treatments.json", params,
                      cursor="created_at", timeout=timeout) or []


def fetch_profile(base: str, timeout: int = DEFAULT_TIMEOUT) -> dict:
    """Active profile settings. A missing or unreadable profile is not fatal."""
    try:
        doc = ns_get(base, "/api/v1/profile.json", "", timeout=timeout)
    except NightscoutError as e:
        print(f"warning: profile unavailable ({e}); using default target range",
              file=sys.stderr)
        return profile_settings(None)
    return profile_settings(doc)


def fetch_devicestatus(base: str, days: int, timeout: int = DEFAULT_TIMEOUT) -> list:
    """Pump devicestatus rows for the window. Absent on a CGM-only instance."""
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    try:
        rows = ns_get_all(base, "/api/v1/devicestatus.json",
                          f"?find[created_at][$gte]={_iso_z(since)}",
                          cursor="created_at", timeout=timeout)
    except NightscoutError as e:
        print(f"warning: devicestatus unavailable ({e}); pump block omitted",
              file=sys.stderr)
        return []
    return rows or []


def fmt_bg(bg_mmol: float) -> str:
    return f"{bg_mmol:.1f} mmol/L"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def entry_series(entries: list) -> list:
    """SGV readings as mmol/L, skipping anything without a usable sgv."""
    out = []
    for e in entries or []:
        if not isinstance(e, dict):
            continue
        sgv = _as_float(e.get("sgv"))
        if sgv is not None:
            out.append(mmol(sgv))
    return out


def _render_extremes(bgs_mmol: list, low: float = DEFAULT_TARGET_LOW,
                     high: float = DEFAULT_TARGET_HIGH) -> list:
    """Lowest/highest reading blocks for the text report."""
    lows = sorted(b for b in bgs_mmol if is_low(b, low))
    highs = sorted((b for b in bgs_mmol if is_high(b, high)), reverse=True)
    lines: list = []
    if lows:
        lines.append("")
        lines.append("  Lowest 5 readings:")
        for b in lows[:5]:
            lines.append(f"    {fmt_bg(b)}")
    if highs:
        lines.append("")
        lines.append("  Highest 5 readings:")
        for b in highs[:5]:
            lines.append(f"    {fmt_bg(b)}")
    return lines


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Weekly Nightscout report")
    p.add_argument("--url", help="Nightscout base URL (default: NS_URL env or http://127.0.0.1:1337)")
    p.add_argument("--days", type=int, default=7, help="Lookback window (default: 7)")
    p.add_argument("--json", action="store_true", help="Emit a single JSON object instead of text")
    p.add_argument("--tz", help="IANA timezone for day boundaries (default: the profile's, else UTC)")
    p.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT,
                   help=f"Per-request timeout in seconds (default: {DEFAULT_TIMEOUT})")
    p.add_argument("--version", action="version", version=f"ns-reports {__version__}")
    args = p.parse_args(argv)

    if args.days < 1:
        print("--days must be at least 1", file=sys.stderr)
        return 2

    base = (args.url or os.environ.get("NS_URL") or "http://127.0.0.1:1337").rstrip("/")

    try:
        entries = fetch_entries(base, args.days, timeout=args.timeout)
        if not entries:
            print("No entries found.")
            return 0
        treatments = fetch_treatments(base, args.days, timeout=args.timeout)
        profile = fetch_profile(base, timeout=args.timeout)
        devicestatus = fetch_devicestatus(base, args.days, timeout=args.timeout)
    except NightscoutError as e:
        print(str(e), file=sys.stderr)
        return 2

    tz, tz_name = resolve_timezone(args.tz or profile.get("timezone"))
    # One clock for the whole run: build_report and the extremes block must
    # bucket and window against the same instant, or a reading can appear in the
    # statistics and not the extremes (or vice versa) purely from the clock
    # moving between the two calls.
    now = dt.datetime.now(dt.timezone.utc)
    report = build_report(entries, treatments, args.days, now=now, profile=profile,
                          devicestatus=devicestatus, tz=tz, timezone_name=tz_name)

    if args.json:
        print(json.dumps(report))
        return 0

    # Re-derive the same series the report used: deduped and windowed, so the
    # extremes block cannot quote a reading the statistics excluded.
    unique, _ = dedupe_entries(usable_entries(entries))
    windowed = entries_in_window(unique, now - dt.timedelta(days=args.days), now)
    bgs_mmol = entry_series(windowed)

    if not bgs_mmol:
        print("No SGV values found.")
        return 0

    print(_render_text_report(report, bgs_mmol, tz=tz))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
