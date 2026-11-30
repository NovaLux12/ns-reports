# ns-reports

[![CI](https://github.com/NovaLux12/ns-reports/actions/workflows/ci.yml/badge.svg)](https://github.com/NovaLux12/ns-reports/actions/workflows/ci.yml) [![Release](https://github.com/NovaLux12/ns-reports/actions/workflows/release.yml/badge.svg)](https://github.com/NovaLux12/ns-reports/actions/workflows/release.yml) [![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue)](https://www.python.org/) [![Python 3.9-3.13](https://img.shields.io/badge/tested-3.9%E2%80%933.13-green)](https://github.com/NovaLux12/ns-reports/actions/workflows/ci.yml) [![Runtime deps](https://img.shields.io/badge/runtime%20deps-none-success)](pyproject.toml) [![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

> **Part of [Loopwise Health](https://loopwise.uk)** — open diabetes infrastructure (CareLink bridge, Nightscout MCP, reporting toolkit) plus a Claude-powered layer for briefs, reports, and triage.

A weekly report from your Nightscout: average glucose, GMI, time in range, lows
and highs, insulin and carbs, and a per-day table. **One file. No dependencies.
Python standard library only.**

> [!IMPORTANT]
> **Not a medical device.** No regulatory body has approved this tool. It
> reports what your Nightscout holds; it does not recommend, calculate or adjust
> any insulin dose, and it never will.
>
> **Do not rely on it as your only way of knowing your glucose.** It reads data
> someone else's software wrote, and that software can be late, wrong or absent.
> Keep a CGM receiver, a meter and strips.
>
> **Talk to your clinical team** about your diabetes management. A number in this
> report is a description of the past, not a plan.
>
> Provided without warranty or support of any kind. Not affiliated with or
> endorsed by Medtronic, Dexcom, Abbott or Nightscout.

```bash
python3 ns-reports.py --days 7
```

```text
Nightscout report: 2026-11-23 → 2026-11-30 (7 days, Europe/London)
  Readings: 2007
  Average:  11.2 mmol/L
  GMI: 8.1%
  Std dev:  3.8 mmol/L
  CV: 34%
  Time in range (4–10 mmol/L): 34%
  Lows (<4): 31 readings in 11 episodes
  Highs (>10): 1288 readings in 30 episodes
  Carbs: 1097 g (meal bolus 895 · carb correction 202)
  Total bolus: 173.2 U (meal bolus 131.3 · correction bolus 41.9)
  Total basal: not recorded (pump rate 28.8 U/day → 201.6 U scheduled)
```

*Illustrative figures — yours will differ.*

---

## Why this exists

Nightscout is a **mixed-vintage database**. Its `treatments` collection holds
records written by four different eras of tooling, and a report that knows only
one of them does not fail loudly. It reports zeros.

```mermaid
flowchart LR
    subgraph writers["Who writes"]
        MDI["ns-log-insulin<br/>household MDI scripts"]
        BRIDGE["carelink-bridge<br/>Medtronic pump upload"]
        LOOP["Loop / AAPS<br/>closed loop"]
        PORTAL["Nightscout Care Portal<br/>and the web form"]
    end

    subgraph events["What lands in treatments.eventType"]
        E1["Insulin · Bolus"]
        E2["Meal Bolus<br/>Correction Bolus<br/>Combo Bolus"]
        E3["Temp Basal"]
        E4["Carb Correction<br/>Snack Bolus<br/>Note · BG Check"]
    end

    MDI --> E1
    MDI --> E3
    BRIDGE --> E2
    LOOP --> E2
    LOOP --> E3
    PORTAL --> E4
```

A build that recognised only `Insulin`/`Bolus` reported **0.0 U of insulin for a
week containing 125 boluses**. That is the bug this tool is now built around.

Two more traps it absorbs:

```mermaid
flowchart TB
    A["Read treatments<br/>for a week"] --> B{"Any Sleep rows?"}
    B -->|"yes — a 23,646-row<br/>health import"| C["They fill the page budget<br/>and the boluses behind<br/>them are never fetched"]
    B -->|"filtered at the server:<br/>eventType $ne Sleep"| D["Real treatments returned"]

    D --> E{"Same eventType,<br/>same insulin,<br/>same carbs,<br/>within 120 s?"}
    E -->|"no"| F["One row per event"]
    E -->|"yes"| G["One event recorded<br/>several times<br/>by its sender"]
    G --> H["Collapse to the earliest<br/>and report the count"]
    F --> I["Totals"]
    H --> I
```

---

## Install

```bash
# clone and run directly — no install
git clone https://github.com/NovaLux12/ns-reports.git
cd ns-reports
python3 ns-reports.py --help

# isolated CLI via pipx
pipx install git+https://github.com/NovaLux12/ns-reports.git
ns-reports --help

# pip in a venv
pip install .
```

Python **3.9+**, tested on **3.9 through 3.13** on every commit. No runtime
dependencies, ever — [CONTRIBUTING.md](CONTRIBUTING.md) explains why that is not
negotiable.

---

## Usage

```bash
python3 ns-reports.py                    # last 7 days, text
python3 ns-reports.py --days 14          # a fortnight
python3 ns-reports.py --days 7 --json    # one JSON object
python3 ns-reports.py --days 30 --tz Europe/London
python3 ns-reports.py --url https://ns.example.com --days 30
```

| Flag | Default | What it does |
|---|---|---|
| `--url` | `NS_URL`, else `http://127.0.0.1:1337` | Nightscout base URL |
| `--days` | `7` | Lookback window |
| `--json` | off | One JSON object instead of text |
| `--tz` | profile timezone, else UTC | IANA name for day boundaries |
| `--timeout` | `30` | Per-request timeout, seconds |
| `--version` | — | Print the version and exit |

`NS_ENV` points at a file containing `API_SECRET=` — for example
`/path/to/nightscout.env`.

### How a run works

```mermaid
sequenceDiagram
    autonumber
    participant CLI as ns-reports
    participant NS as Nightscout /api/v1
    participant Calc as build_report

    CLI->>NS: entries.json (find date gte, count 10000)
    NS-->>CLI: SGV readings, newest first
    CLI->>CLI: page back on find date lt = oldest seen

    CLI->>NS: treatments.json (created_at gte, eventType ne Sleep)
    NS-->>CLI: boluses, carbs, notes

    CLI->>NS: profile.json
    NS-->>CLI: target range, timezone, basal schedule
    Note over CLI,NS: optional — falls back<br/>to 3.9–10.0 and UTC

    CLI->>NS: devicestatus.json
    NS-->>CLI: reservoir, IOB, SmartGuard state
    Note over CLI,NS: optional — a CGM-only<br/>instance has none

    CLI->>Calc: entries + treatments + profile + devicestatus
    Calc->>Calc: dedupe timestamps,<br/>collapse re-sent treatments,<br/>window, bucket, aggregate
    Calc-->>CLI: report dict
    CLI-->>CLI: text table or JSON
```

> **`skip` does not work on this API.** Measured 2026-11-30 against Nightscout
> v15.0.9: `count=5&skip=0` and `count=5&skip=100` returned an *identical* first
> page. Paging walks a **time cursor** — `find[date][$lt]` from the oldest row
> already seen — which the API does honour.

---

## Where each number comes from

Every field traces to a specific collection and field. Nothing is inferred, and
nothing is invented when the data is absent.

```mermaid
erDiagram
    ENTRIES ||--o{ REPORT : feeds
    TREATMENTS ||--o{ REPORT : feeds
    PROFILE ||--o{ REPORT : feeds
    DEVICESTATUS ||--o| REPORT : "feeds (optional)"

    ENTRIES {
        int date "epoch ms - the key"
        int sgv "mg/dL, divide by 18"
        string direction "trend arrow"
        string device "which uploader"
        int srvModified "dedupe tiebreak"
    }
    TREATMENTS {
        string eventType "the vocabulary problem"
        float insulin "units"
        float carbs "grams"
        string created_at "ISO-8601, not date"
        string identifier "sender-supplied"
    }
    PROFILE {
        string defaultProfile "which store entry"
        string target_low "scalar or schedule"
        string target_high "scalar or schedule"
        string timezone "IANA"
        array basal "rate schedule"
    }
    DEVICESTATUS {
        int mills "epoch ms"
        float reservoir "units"
        object iob "insulin on board"
        string shieldState "SmartGuard mode"
        string created_at "ISO-8601"
    }
    REPORT {
        float avg_bg_mmol
        float gmi_percent
        float time_in_range_percent
        int hypo_episodes
        float bolus_units
        float carbs_grams
    }
```

| Report field | Source | Notes |
|---|---|---|
| `avg_bg_mmol`, `std_dev_mmol`, `cv_percent` | `entries.sgv` ÷ 18 | Duplicate timestamps collapsed first |
| `gmi_percent` | mean mg/dL | `3.31 + 0.02392 × mean` — ADA 2018 |
| `time_in_range_percent` | readings vs **profile** range | `target_source` says which range was used |
| `lows`, `highs` | readings past the threshold | **Readings**, not events |
| `hypo_episodes`, `hyper_episodes` | runs of consecutive readings | A gap over 30 min ends a run |
| `bolus_units`, `bolus_by_type` | bolus event types | `Combo Bolus` counted from its **total** |
| `carbs_grams`, `carbs_by_type` | `treatments.carbs` | Once per record |
| `basal_units` | `Temp Basal` / `Basal` treatments | 0.0 on a pump |
| `basal_scheduled_units` | `profile.basal` × days | **Scheduled, not delivered** |
| `pump.*` | `devicestatus.pump` | Time-weighted, not row-counted |

### Basal on a pump

A pump records **no basal treatments** — CareLink does not expose basal delivery
at all. So `basal_units` stays 0.0 and `basal_source` reports
`profile_schedule`, quoting what the profile *asks for*. The two are never added
together.

```mermaid
flowchart LR
    A{"Temp Basal or Basal<br/>treatments present?"}
    A -->|yes| B["basal_units<br/>basal_source = treatments"]
    A -->|no| C{"Profile has a<br/>basal schedule?"}
    C -->|yes| D["basal_scheduled_units<br/>basal_source = profile_schedule"]
    C -->|no| E["basal_source = none"]
```

---

## JSON output

`--json` prints one object. Every key is present on every run, so a filter never
has to guess whether a field exists.

```json
{
  "window_days": 7, "start_date": "2026-08-11", "end_date": "2026-08-18",
  "readings": 2009, "avg_bg_mmol": 8.7, "std_dev_mmol": 3.2,
  "gmi_percent": 7.2, "cv_percent": 36, "time_in_range_percent": 65,
  "lows": 96, "highs": 610,
  "target_low": 3.9, "target_high": 10.0, "target_source": "default",
  "timezone": "UTC", "duplicates_removed": 0,
  "duplicate_treatments_collapsed": 2,
  "hypo_episodes": 21, "hyper_episodes": 34,
  "carbs_grams": 1140,
  "carbs_by_type": {"meal bolus": 895, "carb correction": 202, "meal": 43},
  "basal_units": 0.0, "basal_source": "profile_schedule",
  "basal_scheduled_units": 201.6,
  "bolus_units": 120.5,
  "bolus_by_type": {"meal bolus": 88.2, "correction bolus": 32.3},
  "daily": [{"date": "2026-08-11", "readings": 287, "avg_bg_mmol": 8.1,
             "tir_percent": 62, "lows": 12, "highs": 84}],
  "pump": null
}
```

```bash
python3 ns-reports.py --json | jq '.bolus_by_type'
python3 ns-reports.py --json | jq '.pump.smartguard_active_percent'
```

`pump` is `null` on a CGM-only instance. Every key is present on every run.

---

## Documentation

| | |
|---|---|
| [USER-GUIDE.md](USER-GUIDE.md) | Every field explained, troubleshooting, FAQ |
| [CHANGELOG.md](CHANGELOG.md) | What changed, and the measurements behind it |
| [CONTRIBUTING.md](CONTRIBUTING.md) | The two rules that are not negotiable |
| [SECURITY.md](SECURITY.md) | The private channel — never a public issue |
| [.github/REPO-SETTINGS.md](.github/REPO-SETTINGS.md) | The settings that are not in git |

---

## Development

```bash
python -m pytest -q                        # what CI runs
python3 -m unittest test_ns_reports.py -v  # same, stdlib runner
python -m py_compile ns_reports.py ns-reports.py
pip install build && python -m build
```

Stdlib only — `pytest` and `build` are the only dev extras.

CI runs **3.9, 3.10, 3.11, 3.12 and 3.13**: the floor is the floor actually
tested, not merely declared. A nightly [live smoke
test](.github/workflows/live-smoke.yml) runs against a real Nightscout and
asserts *invariants only* — no clinical value is ever logged.

---

## License

MIT — see [LICENSE](LICENSE).

---

*Part of [Loopwise Health](https://loopwise.uk) — research and educational tooling only. See the disclaimer at the top of this file.*
