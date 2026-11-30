# Repository settings that are NOT in git, recorded so they can be re-applied.
#
# `gh` cannot currently set all of these; this file is the written-down intent
# so a rebuild is a checklist rather than an archaeology exercise.

## What this repo is

A single-file, zero-dependency reporting tool. It reads; it never writes. Its
output is numbers a person acts on, so *being wrong quietly* is the failure
mode to guard against, not *being unavailable*.

## Branch protection — main

Deliberately NOT enabled, and why:

- Weekly Dependabot PRs and small agent-authored fixes would each need a second
  human. There is one maintainer.
- CI is the real gate. It runs 3.9-3.13 and is required before a release is
  cut by hand.

If that changes, the settings to apply are:

```bash
gh api -X PUT repos/NovaLux12/ns-reports/branches/main/protection --input - <<'JSON'
{
  "required_status_checks": {"strict": true, "contexts": ["ci (3.9)", "ci (3.10)",
    "ci (3.11)", "ci (3.12)", "ci (3.13)"]},
  "enforce_admins": false,
  "required_pull_request_reviews": null,
  "restrictions": null
}
JSON
```

`strict: true` matters more than reviews here: it stops a branch merging that
was green against a stale `main`.

## Merge policy

- **Squash only.** The findings are the artefact, not the commit archaeology;
  one commit per PR keeps `main` readable and bisectable.
- Delete the branch on merge.
- No merge commits, no rebase merges — both would put intermediate states on
  `main` that CI never saw as a unit.

Set in the UI: Settings -> General -> Pull Requests -> *Allow squash merging*
only, with *Automatically delete head branches* on.

## Labels

Managed by `gh label create --force` from a fixed list, identical across
`ns-reports` and `ns-cgm-graph` so a cross-repo filter works:

- `area:*` — where in the program. One per issue, drives triage.
- `upstream:*` — the root cause is not in this repo. A bug filed here whose
  answer is "CareLink does that" is still worth a row, but it must say so.
- `data-quality` — a plausible-looking wrong number. The worst class.
- `regression` — worked before, broken now. Always a release-blocker.
- `verified-live` — reproduced against a real instance, not just reported.
- `needs-reproduction` — the default state of a new bug until someone runs it.
- `release-blocker` — must be closed before the next tag.

## Releases

Tags are `vX.Y.Z`. `.github/workflows/release.yml` builds an sdist and a wheel
and takes the release body from the matching `CHANGELOG.md` section, so the
notes cannot drift from the changelog. A tag with no `## vX.Y.Z` section fails
the release with a clear message rather than shipping empty notes.

**Cut a release only when CI on `main` is green.** The workflow does not check
this itself (it triggers on a tag push, which can point at any commit).
