# Coverage check

Used by the `check_coverage` command and the `coverage` job. Reports the project coverage and
the coverage of the lines a branch changes, from the clover and lcov reports the test jobs
already produce, and fails below the thresholds.

| File | Role |
|---|---|
| `check.py` | The check. One file, Python 3.10+ standard library only. |
| `run.sh` | What the command runs: finds the base branch, honours the skip label, runs `check.py`. |
| `test_check.py` | `python3 -m unittest -v` from this directory (run by the orb's CI). |

## What it reports

- **This PR**: the coverage of the changed executable lines, all reports together, which the
  main gate applies to; then, for every changed file, its overall coverage, how many of its
  changed lines are covered, and which are not (linked to GitHub).
  Changed lines are the new side of `git diff <merge-base of base and HEAD> HEAD`.
- **Whole project**: the line coverage of each configured report (e.g. Backend from PHPUnit,
  Frontend from Jest) and, with several, of all of them pooled.
- The rules the check fails on, from the thresholds in effect.

It fails (exit 1) when:

- the changed lines, all reports together, are covered below `thresholds.changedLines`
  (90% by default), unless fewer than `thresholds.minChangedLines` (0 by default: never)
  changed lines are executable;
- a report's project coverage is below its `minimum`, when one is set.

It errors (exit 2), replacing the Markdown, status and JSON outputs with the reason, on:

- a bad config, an unknown base branch, or an unreadable report;
- a report that lists no file matching its `sources`: an empty or broken download, or paths
  that need `root` or `pathPrefixes`;
- a changed file matching a report's `sources` while that report is missing, or absent from a
  report marked `listsAllFiles`.

Each of these would otherwise read as "nothing changed here" and pass.

## Outputs

- The job log: the report as text, up to 200 files per list.
- A Markdown summary, for the PR comment: up to 50 files, fewer if it would exceed GitHub's
  comment size limit, the rest being counted.
- A one-line summary, for the commit status.
- The full result as JSON, every file included, for tools and agents: see below.

The `coverage` job stores the Markdown summary and the JSON as artifacts, under `coverage/`.

### JSON

```jsonc
{
  "version": 1,                   // bumped when a field is removed or changes meaning
  "result": "failed",             // passed | failed | skipped | error
  "summary": "Changed lines 0.0% (min 90%), project: Backend 84.7%",  // the commit status
  "failures": ["Changed lines coverage 0.0% is below 90%"],
  "thresholds": {"changedLines": 90.0, "minChangedLines": 0},
  "changedLines": {"covered": 0, "total": 3, "percent": 0.0, "gateApplies": true},  // null without a diff
  "project": {"covered": 183632, "total": 216595, "percent": 84.7},
  "reports": [
    {"name": "Backend", "found": true, "covered": 183632, "total": 216595, "percent": 84.7, "minimum": 84}
  ],
  "files": [                      // most uncovered changed lines first, fully covered ones too
    {
      "path": "app/Helpers/SmallProbe.php",
      "report": "Backend",
      "fileCoverage": {"covered": 0, "total": 3, "percent": 0.0},
      "changedLines": {"covered": 0, "total": 3, "percent": 0.0},
      "uncoveredLines": [14, 15, 18],
      "uncoveredRanges": [[14, 15], [18, 18]]
    }
  ],
  "unreported": []                // changed sources missing from the reports, not counted
}
```

`files` holds the changed files with at least one changed executable line, like the other
outputs. `changedLines.gateApplies` is false when the changed-lines gate is disabled, or
skipped because fewer than `minChangedLines` executable lines changed. Percentages are rounded down to one decimal, and null when there is nothing to count.
A skipped check or an error only has `version`, `result`, `summary` and `reason`.

## Skipping it

A change no test can be asked of, such as a formatter upgrade reformatting the codebase,
touches untested lines everywhere and fails the changed-lines gate. Add the skip label
(`ci/skip-coverage` by default) to the PR; labels are read when the check runs, so re-run it
if it already did. The commit status then reads "Skipped: the PR has the ci/skip-coverage
label".

## Configuration

```jsonc
{
  "baseRef": "origin/main",                    // without a PR: the branch to diff against, origin/<branch>
  "thresholds": {
    "changedLines": 90,                        // minimum % of changed lines covered; null disables
    "minChangedLines": 0                       // fewer changed executable lines skip that gate
  },
  "pathPrefixes": ["/var/www/html/"],          // stripped from absolute report paths, besides the repo root:
                                               // where tests ran in a container with another checkout path
  "exclude": ["**/tests/**"],                  // left out of every figure
  "reports": [
    {
      "name": "Backend",                       // unique label
      "format": "clover",                      // clover | lcov
      "path": "build/php-coverage/coverage.xml",
      "root": ".",                             // what relative report paths resolve against
      "sources": ["src/**/*.php"],             // files this report must cover
      "listsAllFiles": true,                   // a changed source absent from it is an error
      "minimum": null                          // project coverage floor (%), or null
    },
    {
      "name": "Frontend",
      "format": "lcov",
      "path": "build/jest/lcov.info",
      "root": ".",                             // Jest's lcov paths are relative to where it ran
      "sources": ["assets/**/*.{ts,vue}"]
    }
  ]
}
```

A report whose file is missing is skipped (a branch that only runs some test jobs), unless the
branch changes one of its `sources`.

Globs: `**` spans directories, `*` and `?` do not, `{a,b}` alternates, a trailing `/` matches
everything below. Paths are relative to the repository root.

Coverage is line coverage: a line is covered when any test executed it. For clover only
`stmt` lines count.

Set `listsAllFiles` on reports that list every source file, tested or not: PHPUnit clover
with `includeUncoveredFiles`. Leave it off for lcov: even with Jest's `collectCoverageFrom`,
files without runtime code (type-only `.ts`, template-only `.vue`) are absent, and a changed
one is listed in the output but not counted. Without `collectCoverageFrom`, lcov only lists
the files some test loaded, and untested files are left out of the figures.

## Options

The command's parameters set them; each also has a CLI flag, for running `check.py` locally:

| Flag | Variable | Config | Default |
|---|---|---|---|
| `--config` | `COVERAGE_CONFIG` | | `coverage.json` |
| `--base` | `COVERAGE_BASE` | `baseRef` | `origin/main` |
| `--no-diff` | `COVERAGE_NO_DIFF=true` | | off |
| `--changed-lines-threshold` | `COVERAGE_CHANGED_LINES_THRESHOLD` (`off` disables) | `thresholds.changedLines` (`null` disables) | `90` |
| `--min-changed-lines` | `COVERAGE_MIN_CHANGED_LINES` | `thresholds.minChangedLines` | `0` |
| `--markdown` | `COVERAGE_MARKDOWN` | | none |
| `--status-file` | `COVERAGE_STATUS_FILE` | | none |
| `--json` | `COVERAGE_JSON` | | none |
| `--blob-url` | `COVERAGE_BLOB_URL` | | none |
| `--skip` | `COVERAGE_SKIP` (the reason) | | none |

An empty variable counts as unset. Output files must be inside the working directory, the
repository or the temporary directory, symlinks resolved, so that a config or variable cannot
make the check overwrite files elsewhere on the machine.

```bash
# after producing the reports the config points at
python3 check.py --config coverage.json --base origin/main --markdown /tmp/summary.md --json /tmp/report.json
```
