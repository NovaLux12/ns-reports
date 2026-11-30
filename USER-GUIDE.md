# User guide

This guide is for people who want to **use** `ns-reports` to turn their
Nightscout history into a weekly report they can read, save, or feed
into another tool. It assumes you can type a command into a terminal; it
does not assume you are a programmer. To **read or modify** the code,
start with [README.md](./README.md).

> **Not a medical device.** Research and educational tooling only. It
> does not diagnose, recommend insulin doses, or substitute for clinical
> judgement. See [SECURITY.md](./SECURITY.md).

## What this does

`ns-reports` is a single Python script. Given the URL of a Nightscout
instance it downloads the last *N* days of CGM readings (**entries**) and
insulin **treatments**, then prints a one-screen summary: average
glucose, GMI, time in range, variability, hypo / hyper counts, total
basal and bolus, and a per-day table. With `--json` it prints the same
numbers as a single JSON object instead. It runs once and exits — nothing
to leave running, and nothing to configure beyond one URL and one path to
your Nightscout `.env` file. It does not need to run on the same machine
as Nightscout; any computer that can reach the URL works.

## Is this for me?

You need all of these:

- **A Nightscout instance** with history in it — self-hosted, hosted by
  a provider, or a friend's instance you have read access to. If you
  don't have one, [nightscout.info](https://www.nightscout.info/) has
  setup instructions.
- **That instance's API secret** — the long random string set when the
  site was created. You need the value itself, not just browser access.
- **Python 3.9 or newer** (`python3 --version` to check), **`git`**, and
  read access to the data — the script only ever reads.

The packaging metadata declares `requires-python = ">=3.9"`, and the
automated test suite runs on **3.9, 3.10, 3.11, 3.12 and 3.13** (see
`.github/workflows/ci.yml`), so the declared floor is the floor actually
exercised on every commit. Standard library only: nothing else to install,
no build step.

## Install

There is no package on PyPI: `pip install ns-reports` does not work,
because nothing is published there. The supported path is clone and run:

```bash
git clone https://github.com/NovaLux12/ns-reports.git
cd ns-reports
python3 ns-reports.py --help
```

The repo does carry a `pyproject.toml`, so if you would rather have an
`ns-reports` command on your `PATH` you can install from the clone you
already have — the README shows `pipx install git+…` and `pip install .`
as the two options. Both build from the source you downloaded; neither
contacts PyPI.

## Pointing it at your Nightscout

Pass the instance address with `--url`, or export `NS_URL`. If you give
neither it defaults to `http://127.0.0.1:1337`, the address a Nightscout
running on the same machine listens on. A trailing slash is stripped for
you.

The API secret comes from a `.env`-style file whose path you put in
`NS_ENV`. The script looks for a line starting with `API_SECRET=`, strips
whitespace, and sends the **SHA-1 hash** of the value in the `API-SECRET`
header — which is what the Nightscout API expects. It reads that one line
and nothing else from the file. Create it outside the repo so you can't
commit it by accident:

```bash
echo 'API_SECRET=your-nightscout-api-secret' > "$HOME/.nightscout.env"
chmod 600 "$HOME/.nightscout.env"
export NS_ENV="$HOME/.nightscout.env"
```

`NS_ENV` is not optional. The script has no unauthenticated mode: if the
variable is unset it stops with `NS_ENV must point to your Nightscout
.env file`.

## Running it

```bash
python3 ns-reports.py                          # last 7 days, text
python3 ns-reports.py --days 14                # last fortnight
python3 ns-reports.py --days 7 --json          # one JSON object
python3 ns-reports.py --url https://ns.example.com --days 30
python3 ns-reports.py --tz Europe/London       # force a timezone for day boundaries
```

| Flag | Default | What it does |
|---|---|---|
| `--url` | `NS_URL`, else `http://127.0.0.1:1337` | Base URL of the instance |
| `--days` | `7` | Lookback window, in days |
| `--json` | off | Emit a single JSON object instead of text |
| `--tz` | the profile's timezone, else UTC | IANA name for day boundaries |
| `--timeout` | `30` | Per-request timeout, in seconds |
| `--version` | — | Print the version and exit |

Each run makes four requests — entries, treatments, profile and devicestatus —
with a 30-second timeout each. Entries and treatments are **paged**, 10 000
records at a time, until the server returns a short page; before that, a long
window on a pump silently lost the overflow. The profile and devicestatus
requests are optional: if either fails, the report prints a warning and carries
on with the defaults, because the glucose half does not depend on them. A
failure on entries or treatments ends the run with the URL in the message.

## Which number do you actually want?

Nine times out of ten one of four questions brought you here. This is the map.

```mermaid
flowchart TD
    Q{"What are you asking?"}
    Q -->|"How did the week<br/>go overall?"| A["avg_bg_mmol<br/>time_in_range_percent"]
    Q -->|"Is my control<br/>stable or erratic?"| B["cv_percent<br/>std_dev_mmol"]
    Q -->|"How much insulin<br/>did I take?"| C["bolus_units<br/>+ bolus_by_type"]
    Q -->|"How many hypos<br/>did I have?"| D["hypo_episodes<br/>NOT lows"]
    Q -->|"Was it food or<br/>basal drift?"| E["bolus_by_type ratio<br/>+ carbs_by_type"]

    A --> A1["TIR is the headline;<br/>average hides the spread"]
    B --> B1["CV under 36% is usually<br/>called stable — it is a<br/>description, not a target"]
    C --> C1["A pump reports NO basal,<br/>so bolus is not your TDD"]
    D --> D1["'lows' counts READINGS.<br/>Episodes count EVENTS."]
    E --> E1["mostly corrections =<br/>basal drift<br/>mostly meals = food-led"]
```

### Readings versus episodes

This is the distinction people trip over most, and it is the one that changes
what you do about it.

```mermaid
flowchart LR
    subgraph readings["lows = 6 readings"]
        direction LR
        R1["3.6"] --> R2["3.4"] --> R3["3.2"] --> R4["3.1"] --> R5["3.5"] --> R6["3.8"]
    end
    subgraph episodes["hypo_episodes = 1 episode"]
        direction LR
        E1["same six readings,<br/>one continuous run"]
    end
    readings -.->|"counts each<br/>reading once"| OUT1["reads as 'six hypos'<br/>if you are not careful"]
    episodes -.->|"counts the run<br/>once"| OUT2["reads as 'one hypo',<br/>which is what happened"]
```

A run ends when readings return in range **or** a gap longer than 30 minutes
appears — two missed 5-minute slots. That is long enough that one dropped packet
does not split an episode, and short enough that two hypos an hour apart are not
merged into one.

## Reading the report

A text run on a pump-fed Nightscout prints a block like this (illustrative
numbers; yours will differ):

```
Nightscout report: 2026-08-11 → 2026-08-18 (7 days, Europe/London)
  Readings: 2009 (2 duplicate timestamps collapsed)
  Average:  8.7 mmol/L
  GMI: 7.2%
  Std dev:  3.2 mmol/L
  CV: 36%
  Time in range (3.9–10 mmol/L): 65%
  Lows (<3.9): 96 readings in 21 episodes
  Highs (>10): 610 readings in 34 episodes
  Carbs: 1140 g
  Total bolus: 120.5 U (meal bolus 88.2 · correction bolus 32.3)
  Total basal: not recorded (pump rate 28.8 U/day → 201.6 U scheduled)

  Pump (MMT-1885 6.63V): SmartGuard active 74.0% of the window, first seen 2026-08-11 06:59
    reservoir 142.5 U (min 84.5 U) · battery 100% · sensor 278 h left
```

| Metric | What it means |
|---|---|
| `Readings` | Sensor values in the window, after duplicate timestamps are collapsed. Every number below comes from these, so this is your sanity check that data arrived. |
| `Average` | Mean glucose in mmol/L, one decimal place. |
| `GMI` | Glucose Management Indicator: `3.31 + 0.02392 × mean(mg/dL)`, the ADA 2018 formula. An estimate of HbA1c derived from your average glucose, not a lab result. |
| `Std dev` | Population standard deviation of the readings, in mmol/L. Some other tools average per-day standard deviations instead, which gives a different number. |
| `CV` | Coefficient of variation: std dev ÷ mean × 100, as a whole percent. The same variability idea, but relative to your average, so it compares across people and weeks. |
| `Time in range` | Percentage of readings inside the target range, inclusive. The range comes from your active Nightscout profile (`target_low`/`target_high`) when the instance has one; otherwise 3.9–10.0 mmol/L. Days are bucketed in the **profile's timezone** (UTC as a fallback, or whatever `--tz` says), oldest first; days with no data are absent rather than shown as zeros. |
| `Lows` / `Highs` | **Readings** past the threshold, and, after `in N episodes`, the number of separate runs. One long hypo that produced six readings is six readings but one episode; two hypos hours apart are two. An episode ends when readings return in range or a gap longer than 30 minutes appears. |
| `Carbs` | Total grams recorded in the window, summed once per treatment. An estimate of intake, not a measure of it. |
| `Total bolus` | Units from every bolus event type, with a per-type breakdown beside it. See below. |
| `Total basal` | Units from basal *treatments*. A pump records none — see below — so on a pump this line instead quotes the profile's scheduled rate. |

Below the totals sit the five lowest and five highest readings in the
window, in mmol/L.

`--json` prints exactly the same numbers as one JSON object on one line —
`window_days`, `start_date`, `end_date`, `readings`, `avg_bg_mmol`,
`std_dev_mmol`, `gmi_percent`, `cv_percent`, `time_in_range_percent`,
`lows`, `highs`, `target_low`, `target_high`, `target_source`, `timezone`,
`duplicates_removed`, `duplicate_treatments_collapsed`, `hypo_episodes`,
`hyper_episodes`, `carbs_grams`, `carbs_by_type`,
`basal_units`, `basal_source`, `basal_scheduled_units`, `bolus_units`,
`bolus_by_type`, `daily` (an array of `date`, `readings`, `avg_bg_mmol`,
`tir_percent`, `lows`, `highs`) and `pump` (a block, or `null`). Every key is
present on every run, so a filter never has to guess. It pipes into `jq`:

```bash
python3 ns-reports.py --json | jq '{avg: .avg_bg_mmol, tir: .time_in_range_percent}'
python3 ns-reports.py --json | jq '.bolus_by_type'
python3 ns-reports.py --json | jq '.pump.smartguard_active_percent'
```

### Insulin, and the two vocabularies

Boluses are summed across every event type Nightscout uses, because a mixed
history carries more than one:

- **`Insulin`, `Bolus`** — the household MDI scripts, dose in `insulin`.
- **`Meal Bolus`, `Correction Bolus`, `Snack Bolus`** — what CareLink-bridge
  writes from a pump. Carbs and insulin sit on the same `Meal Bolus` record.
- **`Combo Bolus`** — a dual-wave dose. Counted from its **total**
  (`enteredinsulin`, or `insulin` + `relative` × `duration` ÷ 60), because
  `insulin` alone is only the immediate share and drops the whole extended tail.

Notes, carb-only corrections and BG checks contribute no insulin and are
ignored by the totals. No entry is counted in both totals.

### Re-sent treatments

Nightscout dedups a re-posted treatment by `_id`, so a genuine duplicate is not
a duplicate row — it is a **new** row whose `_id` moved because the sender
derived that id from a field that changed. One breakfast can therefore appear
several times, each row with its own identifier, and summing them multiplies
the dose.

The report collapses two rows that share an event type, an insulin value **and**
a carb value within 120 seconds, keeps the earliest (when the event happened),
and prints how many it collapsed on the `Total bolus` line. On a pump-fed
instance that number is worth reading: re-sends are a sender problem, not a
data-entry one, and a sudden rise means the sender started churning.

The test is deliberately narrow so it cannot merge real doses: different
insulin, different carbs or a different type are never collapsed, and two
identical doses an hour apart are both kept. It cannot tell two genuinely
identical doses seconds apart from one dose recorded twice — nothing in the
record can, because the record is identical.

**Basal is different on a pump.** A pump does not record basal delivery as a
treatment, and CareLink does not expose it at all, so `Total basal` reads
`not recorded` and the line quotes the profile's scheduled rate instead. That
figure is what the profile *asks for*, over the whole window, at the current
rate; it is not what was delivered and it is not what SmartGuard actually gave.
The two are never added together — `basal_source` says which one the number is.

## Troubleshooting

Start here. Most reports of "it's wrong" are one of five things, and the answer
is usually visible in the output before you change anything.

```mermaid
flowchart TD
    S{"What went wrong?"} --> T1["A total is 0 or<br/>suspiciously low"]
    S --> T2["It says<br/>'cannot reach'"]
    S --> T3["A number looks<br/>impossible"]
    S --> T4["Data is missing<br/>from a long window"]
    S --> T5["Basal says<br/>'not recorded'"]

    T1 --> A1{"readings also 0?"}
    A1 -->|yes| B1["The query matched nothing.<br/>Check NS_ENV and the URL.<br/>Treatments filter on created_at,<br/>not the date epoch field."]
    A1 -->|no| B2["Your event types are outside<br/>the recognised set.<br/>Open an issue with the<br/>eventType values —<br/>no patient data."]

    T2 --> B3["Refused connection, DNS,<br/>or a 30s timeout.<br/>Raise --timeout or check<br/>the address. Exit code 2."]

    T3 --> B4["Check duplicate_treatments_collapsed<br/>first: a sender re-sending rows<br/>inflates every total.<br/>Then check target_units_converted."]

    T4 --> B5["Nightscout caps count silently.<br/>This tool pages on a time cursor.<br/>If a window is short, the server<br/>is returning fewer rows —<br/>verify against the web UI."]

    T5 --> B6["Expected on a pump.<br/>No basal TREATMENTS exist.<br/>The line quotes the profile's<br/>scheduled rate instead.<br/>Scheduled is not delivered."]
```


- **`NS_ENV must point to your Nightscout .env file`** — the variable is
  unset or empty.
- **`API_SECRET not found in <path>`** — the check is
  `line.startswith("API_SECRET=")`, so `export API_SECRET=…`,
  `API_SECRET = …` with spaces, or an indented or commented line will not
  match. The line must start at column zero with exactly `API_SECRET=`.
- **`HTTP 401`** — the secret is wrong, or doesn't match what Nightscout
  was configured with. The script sends the SHA-1 hash of the value in
  the file, not the value itself.
- **`HTTP 404`, or `No entries found.`** — almost always a wrong base URL: a
  missing path segment, or the site root when your instance lives under a
  sub-path. `No entries found.` specifically means the request succeeded but
  returned nothing — an empty window or the wrong instance. Open
  `/api/v1/entries.json?count=1` in a browser and confirm it returns JSON,
  then try `--days 30`.
- **Bolus `0.0 U` while the app clearly shows boluses** — check `readings`
  first: a zero bolus with zero readings means the treatments query matched
  nothing, and the query filters on `created_at`, not the `date` epoch field,
  because the household logging scripts never set `date`. If readings are
  present and bolus is still zero, your event types are outside the recognised
  set — open an issue with the `eventType` values, without patient data.
- **Basal `not recorded` on a pump** — expected. It means no basal
  *treatments* exist in the window, which is what a pump looks like; the line
  quotes the profile schedule instead, and `basal_source` is
  `profile_schedule`.
- **`cannot reach <url>: …`** — a transport failure: refused connection, DNS
  failure or a 30-second timeout. The message names the URL that failed.
  Retry, or check the address and your network. Increase `--timeout` on a slow
  link.
- **`HTTP 401` on the profile or devicestatus request only** — those two are
  optional, so the report prints a warning and continues with default targets
  and no pump block. If the warning appears on a pump-fed instance, the API
  secret is wrong and the totals will be zero as well.
- **A `pump` block that is `null`** — the instance has no devicestatus rows in
  the window (a CGM-only setup), or that request failed. The glucose half is
  unaffected.
- **The numbers look too low** — check `Readings` first. Gaps where your
  uploader was offline are not filled in, so averages describe only the
  hours actually recorded.

## FAQ

**Does it change anything in my Nightscout?** No — two GET requests,
nothing else. There is no code path that writes.

**Can I run it on a schedule?** A cron job or systemd timer works. Set
`NS_ENV` in the job's environment; it is not read from any config file:

```cron
0 8 * * 1 NS_ENV=$HOME/.nightscout.env NS_URL=https://ns.example.com \
  python3 /home/you/ns-reports/ns-reports.py --json >> /home/you/reports.jsonl
```

**Why is everything in mmol/L?** Nightscout stores mg/dL; the script
divides by 18 for display and range checks. There is no unit flag.

**Why are there two low numbers?** They answer different questions. `Lows`
counts readings, which is what a percentage or a risk score needs; `in N
episodes` counts separate events, which is what a person asking "how many
hypos did I have" means. One long low is many readings and one episode.

**Does it count duplicate readings twice?** No. Two readings on the same
timestamp are collapsed to one (the newest `srvModified`) before any
arithmetic, and `duplicates_removed` says how many were dropped. Without
that, a re-uploaded batch or a device handover weights those minutes twice in
every average.

**Is `Total bolus` my total daily insulin?** No. It is bolus only, over the
whole window. On a pump the basal is not in Nightscout at all, so there is no
total daily dose here — and this tool does not compute one.

**Is GMI the same as my HbA1c?** It is an estimate from average glucose
using the ADA 2018 formula, not a blood test. The two will not always
agree.

## Disclaimer

Research and educational purposes only. **Not a medical device**, **not
FDA approved**, does not recommend insulin doses. **Not affiliated with or
endorsed by Medtronic**, and no relationship with your Nightscout
instance beyond the read requests you ask it to make. Every treatment
decision stays with you and your diabetes team.

## License

MIT — see [LICENSE](./LICENSE). Part of
[Loopwise Health](https://loopwise.uk) — research and educational tooling
only.
