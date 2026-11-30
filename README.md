# ns-reports

[![CI](https://github.com/NovaLux12/ns-reports/actions/workflows/ci.yml/badge.svg)](https://github.com/NovaLux12/ns-reports/actions/workflows/ci.yml) [![Release](https://github.com/NovaLux12/ns-reports/actions/workflows/release.yml/badge.svg)](https://github.com/NovaLux12/ns-reports/actions/workflows/release.yml) [![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue)](https://www.python.org/) [![Python 3.11-3.13](https://img.shields.io/badge/tested-3.11%E2%80%933.13-green)](https://github.com/NovaLux12/ns-reports/actions/workflows/ci.yml) [![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

> **Part of [Loopwise Health](https://loopwise.uk)** — open diabetes infrastructure (CareLink bridge, Nightscout MCP, reporting toolkit) plus a Claude-powered layer for briefs, reports, and triage.

Weekly Nightscout report generator (v0.3.0). Fetches the last N days of BG entries, treatments and pump state, then prints a compact text report. Zero dependencies — Python stdlib only.

## Install

```bash
# clone and run directly (no install)
git clone https://github.com/NovaLux12/ns-reports.git
cd ns-reports
python3 ns-reports.py --help

# isolated CLI via pipx
pipx install git+https://github.com/NovaLux12/ns-reports.git
ns-reports --help

# pip in a venv
pip install .
```

Requires Python 3.9+ (tested on 3.11–3.13). No third-party deps.

## Usage

```bash
python3 ns-reports.py [--url http://127.0.0.1:1337] [--days 7] [--json]
ns-reports --days 7 --json > report.json
python3 ns-reports.py --url https://your-ns.example.com --days 14
python3 ns-reports.py --days 30 --tz Europe/London
```

Reads `NS_URL` from env (default `http://127.0.0.1:1337`) and `NS_ENV` for the path to your Nightscout `.env` file (e.g. `~/.nightscout.env` containing `API_SECRET`).

```
$ python3 ns-reports.py --help
usage: ns-reports.py [-h] [--url URL] [--days DAYS] [--json] [--tz TZ]
                     [--timeout TIMEOUT] [--version]

  --url URL            Nightscout base URL (default: NS_URL env or http://127.0.0.1:1337)
  --days DAYS          Lookback window (default: 7)
  --json               Emit a single JSON object instead of text
  --tz TZ              IANA timezone for day boundaries (default: the profile's, else UTC)
  --timeout TIMEOUT    Per-request timeout in seconds (default: 30)
  --version            Print the version and exit
```

`--json` prints a single JSON object instead of text:

```json
{
  "window_days": 7,
  "start_date": "2026-08-11",
  "end_date": "2026-08-18",
  "readings": 2009,
  "avg_bg_mmol": 8.7,
  "std_dev_mmol": 3.2,
  "gmi_percent": 7.2,
  "cv_percent": 36,
  "time_in_range_percent": 65,
  "lows": 96,
  "highs": 610,
  "target_low": 3.9,
  "target_high": 10.0,
  "target_source": "default",
  "timezone": "UTC",
  "duplicates_removed": 0,
  "duplicate_treatments_collapsed": 2,
  "hypo_episodes": 21,
  "hyper_episodes": 34,
  "carbs_grams": 1140,
  "carbs_by_type": {"meal bolus": 895, "carb correction": 202, "meal": 43},
  "basal_units": 0.0,
  "basal_source": "profile_schedule",
  "basal_scheduled_units": 201.6,
  "bolus_units": 120.5,
  "bolus_by_type": {"meal bolus": 88.2, "correction bolus": 32.3},
  "daily": [
    {"date": "2026-08-11", "readings": 287, "avg_bg_mmol": 8.1, "tir_percent": 62, "lows": 12, "highs": 84}
  ],
  "pump": {
    "device": "connect-ngp",
    "model": "MMT-1885",
    "software": "6.63V",
    "smartguard_active_percent": 74.0,
    "states_seen": {"AUTO_BASAL": 74.0, "FEATURE_OFF": 26.0},
    "reservoir_units_now": 142.5,
    "reservoir_units_min": 84.5,
    "reservoir_units_mean": 168.2,
    "battery_percent_now": 100,
    "battery_percent_min": 100,
    "uploader_battery_percent_min": 10,
    "sensor_remaining_hours": 278.0,
    "smartguard_since": "2026-08-11T06:59:42+00:00",
    "suspend_episodes": 2,
    "rows": 1174
  }
}
```

`pump` is `null` on a CGM-only instance, and the whole block is omitted when
devicestatus is unavailable. Every key is present on every run, so a `jq`
filter never has to guess whether a field exists.

## Output

- Average BG, GMI (ADA 2018), standard deviation, CV%
- Time in range, using the active profile's target range when the instance has
  one, else the consensus 3.9–10.0 mmol/L
- Low/high **readings** and **episodes** — a six-reading hypo is six readings
  and one episode
- Carbs with a per-type breakdown, total bolus with a per-type breakdown, and basal
- Re-sent treatments collapsed, with the count shown
- Pump state when devicestatus exists: SmartGuard time, reservoir, battery,
  sensor hours, suspend episodes
- Daily breakdown (readings, avg, TIR%, lows, highs) on **local** days, not UTC
- Duplicate-timestamp readings collapsed before any arithmetic, and counted

### Treatment schemas understood

Nightscout is a mixed-vintage database — the same collection holds records from
several eras of tooling, and a report that knows only one of them reports zeros:

| Era | Bolus types | Basal types | Notes |
|---|---|---|---|
| Household MDI scripts (`ns-log-insulin`) | `Insulin`, `Bolus` | `Temp Basal`, `Basal` | Dose in `insulin`, legacy fallback `amount` |
| CareLink-bridge (pump) | `Meal Bolus`, `Correction Bolus`, `Snack Bolus`, `Combo Bolus` | — | Carbs + insulin on `Meal Bolus` |
| Loop / AAPS | `Combo Bolus` | `Temp Basal` | Care Portal shape: `duration`, `splitNow`, `splitExt` |

A `Combo Bolus` is counted from its **total**, not its immediate share:
`enteredinsulin` when present, else `insulin` + `relative × duration ÷ 60`. Counting
`insulin` alone silently drops the entire extended tail of a dual-wave dose.

**A pump records no basal treatments** — CareLink does not expose basal delivery at
all. `basal_units` therefore stays 0.0 on a pump and `basal_source` says
`profile_schedule`, with `basal_scheduled_units` quoting what the profile's rate
schedule *asks for* over the window. Scheduled is not delivered; the two are never
added together.

No entry is counted in both totals, and every treatment document is summed once.

## Development

```bash
python -m pytest -q
python3 -m unittest test_ns_reports.py -v
python -m py_compile ns_reports.py
pip install build && python -m build
```

Stdlib only — `pytest` and `build` are the only dev extras (CI installs `pytest`).

## License

MIT — see [LICENSE](LICENSE).

---
*Part of [Loopwise Health](https://loopwise.uk) — research and educational tooling only. Not a medical device, not FDA approved, does not recommend insulin doses. Not affiliated with or endorsed by Medtronic.*
