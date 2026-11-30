## What this changes

<!-- One or two sentences. What was wrong, and what is true now? -->

## Why

Closes #

## Numbers, not adjectives

<!--
  This is a tool whose whole output is numbers, and PRs about it have to show
  their working. Delete this section only if the change touches no output.
-->

Before:

```
```

After:

```
```

If the change came from live data, say what you ran and against what, and
**redact patient values** — put the shape of the finding, not a reading.

## Checklist

- [ ] `python -m pytest -q` passes
- [ ] `python3 -m py_compile ns_reports.py ns-reports.py` is clean
- [ ] Every fixture in the tests is **synthetic** — no real readings, doses,
      timestamps or identifiers
- [ ] No new runtime dependency (`CONTRIBUTING.md`: stdlib only, always)
- [ ] No dose advice, no dose suggestion, no "you should take" — this tool
      displays, it does not recommend
- [ ] The docstring and the docs say the same thing as the code
- [ ] Behaviour change? A regression test proves it

## Version-sensitive?

<!-- Does this touch syntax, `zoneinfo`, `dict |` unions, f-strings, or
     anything else version-shaped? CI runs 3.9-3.13 and the declared floor is
     3.9. Say which versions you actually ran. -->
