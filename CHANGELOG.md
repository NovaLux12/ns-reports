# Changelog

All notable changes to `ns-reports` are documented here. The project
follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html) for the
**package** version. The `version` string inside the report's own
docstring tracks the package version.

## v0.3.1 — 2026-11-30

### Fixed

- **The 70 mg/dL low boundary was off by one.** A reading of 70 mg/dL is
  3.8889 mmol/L and *displays* as `3.9`, but a plain comparison against 3.9
  called it a low — so the number on the axis and the classification disagreed.
  180 divides exactly, which is why only the bottom edge was wrong. Measured:
  **41 such readings in a 90-day window.** Now a reading that rounds to the
  boundary IS the boundary, and `is_low`/`is_high` are exact complements of
  `in_range`, asserted over every integer 60-200 mg/dL.

  A test was also wrong: the daily-breakdown fixture used 70 mg/dL and asserted
  it was a low, encoding the bug it should have caught.

### Added

- **Level-2 bands** (Battelino 2019, Table 2): below 3.0 and above 13.9 mmol/L.
  Live 7-day run: 1 very low, 473 very high — invisible in the 3.9/10 counts.
- **Coverage** — share of expected 5-minute slots carrying readings, with the
  consensus adequacy rule (14 days at >=70%) in mind. A 7-day window
  under-samples hypoglycaemia because it is episodic.
- **CV target (<=36%)** beside the number, and a **one-line header summary**
  matching `ns-cgm-graph`.
- Metrics now cite their sources (Bergenstal 2018, Battelino 2019).

## v0.3.0 — 2026-11-30

Pump era. The tool was written for a CGM plus evening-injection history and
reported `Total bolus: 0.0 U` for a week containing 40 meal boluses and 85
corrections once the data started arriving from a pump.

Three further defects in this release were found by reading Nightscout's own
source and schema documentation rather than by running against the live
instance — none were reachable from it, which is precisely why they survived.

### Fixed

- **`srvModified` may be an ISO-8601 string.** It is *documented* as ISO-8601,
  observed as epoch-ms, and absent on roughly a quarter of rows. `_as_float()`
  returned `None` for a string, so the dedupe tiebreak silently became 0 and
  "newest wins" degenerated to "first wins" — a duplicate would keep the stale
  copy. Now read by `_as_epoch_ms()`, which accepts both.
- **`SAFE_BASAL` was counted as full closed loop.** Medtronic's
  `therapyAlgorithmState.autoModeShieldState` is `FEATURE_OFF` / `AUTO_BASAL` /
  `SAFE_BASAL`, and `SAFE_BASAL` means *engaged but delivering a safe fallback* —
  tied to "waiting for calibration". Counting it as active overstated control.
  Measured: 4 of 300 auto-mode rows on a live 780G. Now reported separately as
  `smartguard_fallback_percent`.
- **A profile in mg/dL would have made every reading a severe low.**
  `target_low: 4.0` and `target_low: 97` are the same clinical setting in
  different units, and **nothing inside `profile.store` reliably distinguishes
  them** — `units` is usually absent. Taking 97 at face value against mmol/L
  readings set a 97–180 range, every reading read as a low, and time-in-range
  collapsed to 0%. A target above 30 can only be mg/dL (30 mmol/L is 540 mg/dL,
  which no upper target reaches, and no lower target in mg/dL is below 70), so
  such values are converted and `target_units_converted` records it.

- **The docstring no longer implies `enteredinsulin` is standard.** It is not in
  Nightscout's documented v1 treatment schema — it is a Care Portal *form field*
  name that some writers emit. Used when present, never depended on.

- **Pump boluses were not counted at all.** Only `Insulin` / `Bolus` were
  recognised, which is the household MDI vocabulary. CareLink-bridge writes
  `Meal Bolus` / `Correction Bolus` / `Combo Bolus`, so every pump week summed
  to zero — measured on a live instance on 2026-11-30: 40 Meal Bolus +
  85 Correction Bolus in a seven-day window, reported as `0.0 U`. All three
  types are now summed, and `bolus_by_type` shows the split.
- **A dual-wave bolus lost its extended tail.** A `Combo Bolus` was not
  recognised, and now that it is, it is counted from its **total**
  (`enteredinsulin`, or `insulin` + `relative × duration ÷ 60`) rather than its
  immediate share. Counting `insulin` alone would report 5 U over two hours as
  2 U.
- **Duplicate timestamps weighted themselves twice.** Two uploaders, or a
  re-uploaded batch, can land two readings on one timestamp; both then counted
  in every mean, TIR percentage and low count. They are collapsed before any
  arithmetic (newest `srvModified` wins) and `duplicates_removed` says how many.
  Measured: 19 duplicate timestamps across a 90-day window on the live
  instance.
- **The daily table bucketed by UTC day, always.** A reading at 23:30 BST went
  into the next day. Days are now bucketed in the profile's timezone (falling
  back to UTC, or `--tz`).
- **`lows`/`highs` counted readings and nothing else**, so one long hypo that
  produced six readings read as six events. Both are now reported:
  `hypo_episodes` / `hyper_episodes` count runs, `lows` / `highs` keep counting
  readings, and a gap longer than 30 minutes ends a run.
- **A refused connection produced a bare traceback.** Transport failures are
  now reported as `cannot reach <url>: <reason>`, and a non-JSON body as
  `response from <url> is not JSON`. Both exit 2 rather than 1, so a wrapper
  script can tell "the data says zero" from "the request failed".
- **Long windows silently truncated.** A single request with `count=10000` drops
  the overflow, so a 30-day treatment history lost its older rows and the
  totals looked low for no visible reason. Queries are now paged until the
  server returns a short page.
- **Re-sent treatments were summed as separate doses.** Nightscout dedups a
  re-post by `_id`, so a genuine duplicate is not a duplicate row — it is a
  *new* row whose `_id` moved because the sender derived it from a field that
  changed. Measured on a live instance, 2026-11-30: one 30 g / 4.1 U breakfast
  held five `Meal Bolus` rows across three `created_at` seconds; in a single
  day, 86 bolus rows summed to 146.2 U from 23 real doses, while the pump's own
  insulin-on-board never exceeded 13.4 U. Rows with the same event type, the
  same insulin and the same carbs within 120 seconds now collapse to one, the
  earliest is kept, and `duplicate_treatments_collapsed` reports the count
  (126 in a 90-day window). The 47.8 U that survives the collapse is consistent
  with a 28.8 U/day basal and a peak IOB of 13.4 U; the 146.2 U was not.
- **`Sleep` records consumed the page budget and hid the treatments.** A health
  import left 23,646 `Sleep` rows in the treatments collection. On a 400-day
  window the API returned 6,359 rows of which 5,835 were Sleep, so paging ran
  out before reaching the boluses behind them and the totals read far too low.
  Non-treatment types are now excluded in the query, not after download
  (6,359 rows unfiltered vs 524 filtered on the same window).
- **`Meal` and `Correction` rows were invisible.** `Meal` is the household food
  log and is the only row some meals have (111 rows measured); `Correction`
  carries a dose under a name no vocabulary listed (one row, 9 U). Both are now
  read, and `carbs_by_type` shows where carb grams came from.
- **Malformed rows crashed the run.** An entry with no timestamp raised on a
  `None` comparison; unparseable `sgv`/`date`/`insulin` values are now skipped
  or read as zero rather than raising.
- **`--days` of 0 or less** is refused with exit 2 instead of producing a
  window that cannot contain the data it summarises.

### Added

- **Pump state from devicestatus** — `pump` in the JSON, a short block in the
  text report: model and software, reservoir (now, minimum, mean), pump and
  phone battery, sensor hours remaining, suspend episodes, and the percentage of
  the window SmartGuard held. That percentage is **time-weighted**, not
  row-counted: a window half in auto mode and half manual reads 51% whichever
  stretch the bridge happened to upload more densely, and a long fetch gap is
  capped at 15 minutes rather than attributed to the state before it.
  `smartguard_since` records when auto mode was first seen, because a percentage
  over a window that mostly predates switch-on reads as poor control when it
  means "not started yet". `null` on a CGM-only instance.
- **The active profile's target range.** TIR and the low/high thresholds use
  `target_low`/`target_high` when the instance supplies them, else the
  consensus 3.9–10.0 mmol/L. `target_source` says which was used, so a changed
  TIR is not mistaken for a changed week.
- **Carbs**, summed once per treatment (`carbs_grams`).
- **Scheduled basal** (`basal_scheduled_units`) from the profile's rate
  schedule, for pump users. It is what the profile *asks for*; nothing here is
  delivered basal, and the two are never added.
- **`--tz`** to set day boundaries explicitly, and **`--timeout`** for slow
  links.
- **`--version`.**
- 40 new tests (55 total): the pump vocabulary, combo-bolus totals, duplicate
  collapse, episode counting, profile parsing, timed schedules, time-weighted
  pump state, paging, and error wrapping.

### Changed

- **`daily_breakdown` gained `tz`, `low` and `high` keyword arguments.** The
  defaults reproduce the previous behaviour, so a caller that passes only
  `(entries, days)` is unaffected.
- **`build_report` gained `profile`, `devicestatus` and `tz`.** All optional;
  without them the output is what a CGM-only instance has always produced, plus
  the new keys.
- **`ns_get` raises `NightscoutError` instead of calling `sys.exit`.** A library
  function that terminates the process cannot be tested or embedded.
- **`--json` carries more keys.** Nothing was removed or renamed.

### Packaging

- **First packaging, carried over from 0.2.0-era `main`.** `pyproject.toml`
  (setuptools backend, `requires-python = ">=3.9"`), `MANIFEST.in`, and an
  importable `ns_reports` module with an `ns-reports` console script.
  `ns-reports.py` (hyphenated) is a thin shim over `ns_reports.py`, so both
  filenames work and there is one canonical implementation. `v0.2.0` was a
  script-only release, cut before any of this existed.
- Still not published to PyPI. Install from git
  (`pipx install git+https://github.com/NovaLux12/ns-reports.git`).

### Documentation

- README restructured around the actual problem — a mixed-vintage database that
  reports zeros rather than failing — with **five diagrams**: writer→eventType
  map, the `Sleep`/dedupe decision path, the fetch sequence, an ER diagram of the
  four collections, and the basal-source branch.
- **The disclaimer moved above the fold** and given the clauses the T1D projects
  actually use: regulatory status, named failure mode and fallback, no warranty,
  no affiliation. Research was blunt — Loop, AndroidAPS and Nightscout all
  headline theirs, and a small-italic footer is the first thing stripped by
  scrapers and package indexes.
- USER-GUIDE gained two diagrams a reader actually needs: **which number do you
  want** (four questions → the field that answers each) and
  **readings-versus-episodes**, the distinction people trip over.

### CI and docs

- CI runs the shared `NovaLux12/.github` reusable workflow on a
  Python **3.9–3.13** matrix, so the declared floor is the floor actually
  tested rather than merely claimed. The shared workflow's runner image had to
  be pinned to `ubuntu-24.04`: `ubuntu-latest` moved to 26.04, which publishes
  no CPython 3.9 prebuild, so the 3.9 job could not start at all.
- `USER-GUIDE.md`, `SECURITY.md`, `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`,
  `.github/CODEOWNERS`, **issue forms**, a **PR template**, a **nightly live
  smoke test** and a **stale bot** added.
- README install/usage/dev sections polished; Loopwise Health banner and
  footer added.
- The user guide no longer claims the suite only runs on 3.11–3.13, which
  stopped being true when the floor was added to the matrix.

### Note on basal

`basal_units` still means "basal treatments in the window" and is 0.0 on a pump,
because a pump records no basal treatments and CareLink does not expose basal
delivery. `basal_source` distinguishes `treatments` from `profile_schedule` from
`none`. Read a pump `Total basal` line as a rate, not a delivery.

## v0.2.0 — 2026-08-18

First tagged release. `ns-reports` fetches the last 7 days of BG entries
and treatments from a Nightscout instance and prints a compact text
report. Python 3.9+, standard library only, no dependencies.

This release predates the packaging work, so it ships as a script:
`python3 ns-reports.py`. There is no `pyproject.toml` and no importable
module in this tag.

### Added

- **The report.** Average BG, GMI (ADA 2018), standard deviation, CV%,
  time in range (3.9–10.0 mmol/L), hypo/hyper counts and extremes, total
  basal and bolus from treatments, and a per-UTC-day breakdown (readings,
  average, TIR%, lows, highs).
- **`--json` output.** A single JSON object instead of the text report.
- **CLI.** `--url` (defaults to `NS_URL`, then `http://127.0.0.1:1337`),
  `--days` (default 7) and `--json`.
- **Tests.** `test_ns_reports.py`, runnable with
  `python3 -m unittest test_ns_reports.py -v`.

### Fixed

- **Insulin and basal totals were read from the wrong schema.** Now read
  the `ns-log-insulin` shape: bolus entries are `eventType` `Insulin` /
  `Bolus`, basal entries are `Temp Basal` / `Basal`, and the dose is the
  `insulin` field (falling back to legacy `amount`). An entry is counted
  as either bolus or basal, never both.
- **Treatment lookups matched nothing.** `ns-log-insulin` only ever sets
  `created_at`, never the `date` epoch field, so `find[date][]` returned
  nothing and totals always read 0.0 U. Treatments are now queried by
  `created_at`.
- **A hardcoded home path was removed.** `NS_ENV` must now point at the
  Nightscout `.env` file explicitly — no `/home/<user>` path is baked in.

### Changed

- The `main/build_report/daily_breakdown` complexity was reduced by
  extracting helpers (`_bg_stats`, `_bucket_sgv_entries`,
  `_daily_rows_from_buckets`, `_extract_bgs`, `_render_extremes`,
  `_render_text_report`).

## Releases

GitHub releases are cut from `v`-prefixed tags (`v0.2.0`, `v0.3.0`, …) by
[`.github/workflows/release.yml`](.github/workflows/release.yml), which
builds an sdist and a wheel and attaches them.

**`v0.2.0` has no binary assets.** The tag was pushed on 2026-08-18, two
days *before* the release workflow was added (2026-08-20), so the workflow
never ran for it — and the tagged tree has no `pyproject.toml`, so it could
not have been packaged anyway. The release was therefore created directly
from the tag, with these notes as its body.
