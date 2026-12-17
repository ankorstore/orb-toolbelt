#!/usr/bin/env python3
"""Project and changed-line coverage, from coverage reports the test jobs already produce.

Reads clover (PHPUnit) and lcov (Jest, Vitest, c8...) reports, diffs HEAD against its
merge base with the base branch, and reports:

- the line coverage of each report (one per stack: backend, frontend...),
- the coverage of every file the branch touches, and of the lines it adds or changes.

It exits 1 when a threshold is missed, 2 on a usage or setup error. A single file with
no dependency beyond Python 3.10. The ankorstore/toolbelt orb runs it in its `check_coverage`
command and `coverage` job, every option then coming from the environment.

    check.py --config coverage.json
    check.py --config coverage.json --base origin/main --markdown build/summary.md

Options (CLI flag, else environment variable, else config file, else default):
    --config                   COVERAGE_CONFIG                   (coverage.json)
    --base                     COVERAGE_BASE         baseRef     (origin/main)
    --no-diff                  COVERAGE_NO_DIFF=true             project coverage only
    --changed-lines-threshold  COVERAGE_CHANGED_LINES_THRESHOLD  thresholds.changedLines (90)
    --min-changed-lines        COVERAGE_MIN_CHANGED_LINES        thresholds.minChangedLines (0)
    --markdown                 COVERAGE_MARKDOWN                 Markdown summary, for a PR comment
    --status-file              COVERAGE_STATUS_FILE              one-line summary, for a commit status
    --json                     COVERAGE_JSON                     full result as JSON, for tools and agents
    --blob-url                 COVERAGE_BLOB_URL                 link uncovered lines to this tree
    --skip                     COVERAGE_SKIP                     don't check, say why (e.g. a PR label)

Config file (JSON):
    baseRef                     branch to diff against, as origin/<branch> (the orb fetches it)
    thresholds.changedLines     minimum coverage (%) of the changed executable lines, all
                                reports together; null disables the gate
    thresholds.minChangedLines  below this many changed executable lines the changed-line
                                gate is not applied; 0 applies it to every change
    pathPrefixes                absolute prefixes to strip from report paths, besides the
                                repository root (e.g. where CI checked out the reports)
    exclude                     globs of files left out of every figure
    reports[].name              label, unique
    reports[].format            clover | lcov
    reports[].path              report file, relative to the repository root; a missing
                                one is skipped, unless the branch changes its `sources`
    reports[].root              directory relative report paths resolve against (.)
    reports[].sources           globs of the files the report is expected to cover
    reports[].listsAllFiles     the report lists every source file, tested or not (PHPUnit's
                                includeUncoveredFiles): a changed source absent from it is an error
    reports[].minimum           minimum project coverage (%) for the report, or null

Globs: `**` spans directories, `*` and `?` do not, `{a,b}` alternates, a trailing `/`
matches everything below. Paths are relative to the repository root.

Coverage is line coverage: a line counts once, covered when any test executed it.
"""

import argparse
import codecs
import json
import math
import os
import posixpath
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

if sys.version_info < (3, 10):
    print(f"coverage: Python 3.10 or later is needed, not {sys.version.split()[0]}", file=sys.stderr)
    sys.exit(2)
from dataclasses import dataclass, field
from pathlib import Path

DEFAULTS = {
    "config": "coverage.json",
    "baseRef": "origin/main",
    "changedLines": 90,
    "minChangedLines": 0,
}
FORMATS = ("clover", "lcov")
MAX_ROWS = 50
# Job logs: a codebase-wide reformat would otherwise print one line per file.
MAX_TEXT_ROWS = 200
MAX_SPANS = 8
# GitHub rejects comments over 65536 characters.
MAX_MARKDOWN = 60000


class SetupError(Exception):
    """A problem with the inputs rather than with the coverage."""


# --- Globs -------------------------------------------------------------------------


def glob_to_regex(pattern):
    """Compile a glob: `**` spans directories, `*` and `?` do not, `{a,b}` alternates.

    A trailing slash matches everything under the directory.
    """
    if pattern.endswith("/"):
        pattern += "**"
    return re.compile(_glob_body(pattern) + r"\Z")


def _glob_body(pattern):
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        elif pattern[i] == "{" and "}" in pattern[i:]:
            end = pattern.index("}", i)
            alternatives = pattern[i + 1 : end].split(",")
            out.append("(?:" + "|".join(_glob_body(a) for a in alternatives) + ")")
            i = end + 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return "".join(out)


class Globs:
    def __init__(self, patterns):
        self._regexes = [glob_to_regex(p) for p in patterns]

    def match(self, path):
        return any(r.match(path) for r in self._regexes)


# --- Reports -----------------------------------------------------------------------


def normalize(path, root, repo_root, prefixes=()):
    """Map a path as written in a report to a path relative to the repository."""
    if path.startswith("/"):
        for prefix in (repo_root, *prefixes):
            prefix = prefix.rstrip("/") + "/"
            if path.startswith(prefix):
                return path[len(prefix) :]
        return path
    joined = posixpath.join(root, path) if root not in ("", ".") else path
    return posixpath.normpath(joined)


def _record(files, path, line, hits):
    lines = files.setdefault(path, {})
    lines[line] = max(lines.get(line, 0), hits)


def parse_clover(source, root, repo_root, prefixes=()):
    """Executable lines and their hit counts, per file, from a PHPUnit clover report.

    Only `stmt` lines are executable; `method` lines repeat the signature's count.
    Streams the file: a large project's merged report runs to hundreds of megabytes.
    """
    files, current = {}, None
    for event, elem in ET.iterparse(source, events=("start", "end")):
        if elem.tag == "file":
            if event == "start":
                current = normalize(elem.get("name", ""), root, repo_root, prefixes)
                files.setdefault(current, {})
            else:
                current = None
                elem.clear()
        elif event == "end" and elem.tag == "line" and current is not None:
            if elem.get("type") == "stmt" and elem.get("num") is not None:
                _record(files, current, int(elem.get("num")), int(elem.get("count") or 0))
    return files


def parse_lcov(lines, root, repo_root, prefixes=()):
    """Executable lines and their hit counts, per file, from an lcov report."""
    files, current = {}, None
    for raw in lines:
        line = raw.strip()
        if line.startswith("SF:"):
            current = normalize(line[3:], root, repo_root, prefixes)
            files.setdefault(current, {})
        elif line.startswith("DA:") and current is not None:
            number, hits = line[3:].split(",")[:2]
            _record(files, current, int(number), int(float(hits)))
        elif line == "end_of_record":
            current = None
    return files


def load_report(report, repo_root, prefixes=()):
    path = Path(repo_root) / report["path"]
    root = report.get("root", ".")
    if report["format"] == "clover":
        return parse_clover(path, root, repo_root, prefixes)
    with path.open(encoding="utf-8") as handle:
        return parse_lcov(handle, root, repo_root, prefixes)


# --- Diff --------------------------------------------------------------------------

HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def diff_path(header):
    """The path in a `+++ b/<path>` header, or None for /dev/null.

    Git appends a tab to names holding a space, and C-quotes names holding a quote,
    a backslash or a control character.
    """
    name = header[4:].rstrip("\n")
    if name.endswith("\t"):
        name = name[:-1]
    if len(name) > 1 and name.startswith('"') and name.endswith('"'):
        raw = codecs.escape_decode(name[1:-1].encode("utf-8", "surrogateescape"))[0]
        name = raw.decode("utf-8", "surrogateescape")
    return name[2:] if name.startswith("b/") else None


def parse_diff(text):
    """Lines added or changed on the new side of a zero-context diff, per file.

    Each hunk's body is skipped by count, so an added line that reads like a header
    (`+++ ...`, `@@ ...`) is never taken for one.
    """
    changed, current, pending = {}, None, 0
    for line in text.split("\n"):
        if pending:
            pending -= line[:1] in ("+", "-", " ")
            continue
        if line.startswith("+++ "):
            current = diff_path(line)
            if current is not None:
                changed.setdefault(current, set())
            continue
        hunk = parse_hunk(line)
        if hunk is not None:
            pending, added = hunk
            if current is not None:
                changed[current].update(added)
    return changed


def parse_hunk(line):
    """(body length, added line numbers) of a `@@ -a,b +c,d @@` header, else None."""
    match = HUNK.match(line)
    if not match:
        return None
    removed = int(match.group(1) or 1)
    start, added = int(match.group(2)), int(match.group(3) or 1)
    return removed + added, range(start, start + added)


def git(*args, cwd):
    result = subprocess.run(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=cwd,
        capture_output=True,
        # Diffs carry file contents, in whatever encoding the files use.
        encoding="utf-8",
        errors="surrogateescape",
    )
    if result.returncode != 0:
        raise SetupError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def changed_lines(base, repo_root):
    merge_base = git("merge-base", base, "HEAD", cwd=repo_root).strip()
    diff = git(
        "diff", "--no-color", "--no-ext-diff", "-U0", "-M", "--diff-filter=d",
        # Explicit, whatever diff.noprefix or diff.mnemonicPrefix say.
        "--src-prefix=a/", "--dst-prefix=b/",
        merge_base, "HEAD", cwd=repo_root,
    )
    return parse_diff(diff)


# --- Analysis ----------------------------------------------------------------------


def percent(covered, total):
    return 100.0 * covered / total if total else None


@dataclass
class Stack:
    name: str
    minimum: float | None
    covered: int = 0
    total: int = 0
    loaded: bool = True

    @property
    def coverage(self):
        return percent(self.covered, self.total)


@dataclass
class ChangedFile:
    path: str
    stack: str
    file_covered: int
    file_total: int
    covered: int
    uncovered: list = field(default_factory=list)

    @property
    def total(self):
        return self.covered + len(self.uncovered)


@dataclass
class Result:
    stacks: list
    files: list
    unreported: list
    thresholds: dict
    diffed: bool = True  # False when run without a base: there are no changed lines to show

    @property
    def loaded_stacks(self):
        return [s for s in self.stacks if s.loaded]

    @property
    def project_covered(self):
        return sum(s.covered for s in self.loaded_stacks)

    @property
    def project_total(self):
        return sum(s.total for s in self.loaded_stacks)

    @property
    def project_coverage(self):
        return percent(self.project_covered, self.project_total)

    @property
    def changed_covered(self):
        return sum(f.covered for f in self.files)

    @property
    def changed_total(self):
        return sum(f.total for f in self.files)

    @property
    def changed_coverage(self):
        return percent(self.changed_covered, self.changed_total)

    @property
    def changed_gate_applies(self):
        return self.changed_total >= self.thresholds.get("minChangedLines", 0)

    def failures(self):
        failures = []
        for stack in self.stacks:
            if stack.loaded and stack.minimum is not None and stack.coverage is not None:
                if stack.coverage < stack.minimum:
                    failures.append(
                        f"{stack.name} coverage {fmt(stack.coverage)} is below {stack.minimum:g}%"
                    )
        minimum = self.thresholds.get("changedLines")
        if minimum is not None and self.changed_gate_applies and self.changed_coverage is not None:
            if self.changed_coverage < minimum:
                failures.append(
                    f"Changed lines coverage {fmt(self.changed_coverage)} is below {minimum:g}%"
                )
        return failures


def analyse(config, reports, changed, exists=lambda path: True):
    """Join the parsed reports with the diff.

    `reports` maps each configured report name to its parsed files, or None when its
    file was not produced. `exists` tells whether a path is a file of the repository.
    """
    exclude = Globs(config.get("exclude", []))
    stacks, owners = [], {}
    for report in config["reports"]:
        stacks.append(index_report(report, reports.get(report["name"]), exclude, owners, exists))
    unreported = sorted(
        {path for report in config["reports"]
         for path in unreported_paths(report, reports.get(report["name"]), changed, owners, exclude)}
    )
    files = [f for f in (changed_file(path, changed[path], owners) for path in sorted(changed)) if f]
    return Result(stacks, files, unreported, config.get("thresholds", {}))


def index_report(report, parsed, exclude, owners, exists):
    """Total a report into its Stack, and record which stack owns each file."""
    stack = Stack(report["name"], report.get("minimum"), loaded=parsed is not None)
    if parsed is None:
        return stack
    for path, lines in parsed.items():
        if exclude.match(path):
            continue
        owners[path] = (stack, lines)
        stack.total += len(lines)
        stack.covered += sum(1 for hits in lines.values() if hits > 0)
    # An empty or truncated download, or report paths that do not map onto the
    # repository, would otherwise read as "nothing changed here" and pass.
    sources = Globs(report.get("sources", []))
    if report.get("sources") and not any(sources.match(p) and exists(p) for p in parsed):
        raise SetupError(
            f"the {report['name']} report ({report['path']}) lists no file matching its "
            f"`sources` that exists in the repository: it is empty or corrupt, or its "
            f"paths need `root` or `pathPrefixes`"
        )
    return stack


def unreported_paths(report, parsed, changed, owners, exclude):
    """Changed sources of this report that no report lists.

    With the report missing, the figures would silently leave the stack out; with a
    report that lists every source file, an absence means it disagrees with the
    repository. Both are errors; otherwise the path is only listed.
    """
    sources = Globs(report.get("sources", []))
    candidates = [p for p in changed if p not in owners and not exclude.match(p) and sources.match(p)]
    if candidates and parsed is None:
        raise SetupError(
            f"{candidates[0]} is changed but the {report['name']} report ({report['path']}) is missing"
        )
    if candidates and report.get("listsAllFiles"):
        raise SetupError(
            f"{candidates[0]} is changed but missing from the {report['name']} report, "
            f"which should list every source file (`listsAllFiles`)"
        )
    return candidates


def changed_file(path, changed_numbers, owners):
    """The ChangedFile for a path, or None when no executable line of it changed."""
    if path not in owners:
        return None
    stack, lines = owners[path]
    executable = sorted(n for n in changed_numbers if n in lines)
    if not executable:
        return None
    return ChangedFile(
        path=path,
        stack=stack.name,
        file_covered=sum(1 for hits in lines.values() if hits > 0),
        file_total=len(lines),
        covered=sum(1 for n in executable if lines[n] > 0),
        uncovered=[n for n in executable if lines[n] == 0],
    )


# --- Output ------------------------------------------------------------------------


def rounded(value):
    """One decimal, rounded down: 89.99% must not read as 90.0% below a 90% gate."""
    return None if value is None else math.floor(value * 10) / 10


def fmt(value):
    return "n/a" if value is None else f"{rounded(value):.1f}%"


def ranges(numbers):
    """[3, 4, 5, 9] -> [(3, 5), (9, 9)]"""
    spans = []
    for n in numbers:
        if spans and n == spans[-1][1] + 1:
            spans[-1] = (spans[-1][0], n)
        else:
            spans.append((n, n))
    return spans


def span_label(start, end):
    return f"L{start}" if start == end else f"L{start}-L{end}"


def status_line(result):
    """One line for the GitHub commit status (140 characters at most)."""
    parts = []
    if result.diffed:
        if result.files:
            parts.append(f"Changed lines {fmt(result.changed_coverage)}{changed_minimum_note(result)}")
        else:
            parts.append("No changed executable line")
    stacks = ", ".join(f"{s.name} {fmt(s.coverage)}" for s in result.loaded_stacks)
    if len(result.loaded_stacks) > 1:
        parts.append(f"project {fmt(result.project_coverage)} ({stacks})")
    elif stacks:
        parts.append(f"project: {stacks}")
    return status_text(", ".join(parts) or "No coverage report")


def changed_minimum_note(result):
    minimum = result.thresholds.get("changedLines")
    if minimum is None:
        return ""
    if not result.changed_gate_applies:
        return " (gate skipped)"
    return f" (min {minimum:g}%)"


def status_text(text):
    """Single line, no quotes or backslashes: CI tools paste it into JSON unescaped."""
    return " ".join(text.translate({ord(c): None for c in "\\\"'"}).split())[:140]


def lines_label(count):
    return f"{count:,} executable line{'' if count == 1 else 's'}"


def changed_summary(result, strong=lambda text: text):
    """What the changed-lines gate saw, in one sentence; `strong` emphasises the figures."""
    if not result.files:
        return "No executable line changed: the changed-lines gate does not apply."
    summary = (
        f"Changed lines covered: {strong(fmt(result.changed_coverage))} "
        f"({result.changed_covered:,} / {lines_label(result.changed_total)})."
    )
    minimum = result.thresholds.get("changedLines")
    if minimum is None:
        return summary
    if not result.changed_gate_applies:
        return f"{summary} Gate skipped below {result.thresholds.get('minChangedLines')} changed lines."
    return f"{summary} Minimum: {strong(f'{minimum:g}%')}."


def gate_rules(result):
    """When the check fails, from the thresholds in effect, or None without any."""
    rules = []
    minimum = result.thresholds.get("changedLines")
    if result.diffed and minimum is not None:
        rule = f"the changed lines are covered below {minimum:g}%"
        floor = result.thresholds.get("minChangedLines", 0)
        if floor:
            rule += f" (when at least {floor} changed)"
        rules.append(rule)
    floored = [s.name for s in result.loaded_stacks if s.minimum is not None]
    if floored:
        names = floored[0] if len(floored) == 1 else ", ".join(floored[:-1]) + " or " + floored[-1]
        rules.append(f"{names} falls below its minimum")
    return f"The check fails when {' or when '.join(rules)}." if rules else None


def ordered_files(result):
    """Changed files, those with the most uncovered changed lines first: what needs tests."""
    return sorted(result.files, key=lambda f: (-len(f.uncovered), f.path))


def text_report(result):
    out = []
    if result.diffed:
        out.extend(["This PR: lines added or modified", f"  {changed_summary(result)}"])
        if result.files:
            out.extend(["", "Changed files (file coverage, changed lines covered, uncovered changed lines)"])
            ordered = ordered_files(result)
            for f in ordered[:MAX_TEXT_ROWS]:
                spans = ", ".join(span_label(*s) for s in ranges(f.uncovered))
                out.append(
                    f"  {f.path}  {fmt(percent(f.file_covered, f.file_total))}  "
                    f"{f.covered}/{f.total}  {spans}"
                )
            out.extend(more_line(len(ordered)))
        if result.unreported:
            out.extend(["", "Changed files missing from the coverage reports (not counted):"])
            out.extend(f"  {path}" for path in result.unreported[:MAX_TEXT_ROWS])
            out.extend(more_line(len(result.unreported)))
        out.append("")
    out.append("Whole project")
    for stack in result.stacks:
        if not stack.loaded:
            out.append(f"  {stack.name:<13} no report")
            continue
        floor = f"  (minimum {stack.minimum:g}%)" if stack.minimum is not None else ""
        out.append(
            f"  {stack.name:<13} {fmt(stack.coverage):>7}  "
            f"{stack.covered}/{stack.total} lines{floor}"
        )
    if len(result.loaded_stacks) > 1:
        out.append(
            f"  {'Whole project':<13} {fmt(result.project_coverage):>7}  "
            f"{result.project_covered}/{result.project_total} lines"
        )
    rules = gate_rules(result)
    if rules:
        out.extend(["", rules])
    return "\n".join(out)


def more_line(count):
    return [f"  ... and {count - MAX_TEXT_ROWS} more"] if count > MAX_TEXT_ROWS else []


def markdown_report(result, blob_url=None):
    failures = result.failures()
    icon = ":x:" if failures else ":white_check_mark:"
    head = [f"## {icon} Coverage", ""]
    if failures:
        head.extend([*(f"- :x: {failure}" for failure in failures), ""])
    body = markdown_changes(result, blob_url) if result.diffed else []
    tail = markdown_project(result)
    rules = gate_rules(result)
    if rules:
        tail.extend([f"_{rules}_", ""])
    head, tail = "\n".join(head), "\n".join(tail)
    budget = MAX_MARKDOWN - len(head) - len(tail)
    body = ""
    if result.diffed:
        # Only the file lists can grow long: list fewer files until they fit, cutting whole
        # rows so the table and its <details> stay well-formed, and the totals stay in.
        for rows in (MAX_ROWS, 20, 5, 0):
            body = "\n".join(markdown_changes(result, blob_url, rows))
            if len(body) <= budget:
                break
        body = body[:max(budget, 0)] + "\n"
    return head + "\n" + body + tail


def markdown_changes(result, blob_url, rows=MAX_ROWS):
    summary = changed_summary(result, lambda text: f"**{text}**")
    out = ["### This PR: lines added or modified", "", summary, ""]
    if result.files:
        out.extend(markdown_files(result, blob_url, rows))
    if result.unreported:
        out.extend([
            "Changed files missing from the coverage reports, not counted:",
            *(f"- `{path}`" for path in result.unreported[:rows]),
            *more_files(len(result.unreported) - rows),
            "",
        ])
    return out


def more_files(count):
    return [f"_And {count:,} more: see the job log._"] if count > 0 else []


def markdown_project(result):
    rows = ["### Whole project", "", "| | Coverage | Lines | Minimum |", "|---|---:|---:|---:|"]
    for stack in result.loaded_stacks:
        minimum = f"{stack.minimum:g}%" if stack.minimum is not None else "-"
        rows.append(
            f"| {stack.name} | {fmt(stack.coverage)} | {stack.covered:,} / {stack.total:,} | {minimum} |"
        )
    if len(result.loaded_stacks) > 1:
        rows.append(
            f"| **Whole project** | **{fmt(result.project_coverage)}** | "
            f"{result.project_covered:,} / {result.project_total:,} | - |"
        )
    return [*rows, ""]


def markdown_files(result, blob_url, limit=MAX_ROWS):
    ordered = ordered_files(result)
    if not limit:
        return [*more_files(len(ordered)), ""]
    rows = [
        "<details open><summary>Changed files</summary>",
        "",
        "| File | File coverage | Changed lines covered | Uncovered changed lines |",
        "|---|---:|---:|---|",
    ]
    for f in ordered[:limit]:
        spans = ranges(f.uncovered)
        shown = ", ".join(link(f.path, s, blob_url) for s in spans[:MAX_SPANS])
        if len(spans) > MAX_SPANS:
            shown += f" and {len(spans) - MAX_SPANS} more"
        rows.append(
            f"| `{f.path}` | {fmt(percent(f.file_covered, f.file_total))} | "
            f"{f.covered} / {f.total} | {shown} |"
        )
    if len(ordered) > limit:
        rows.append(f"| _and {len(ordered) - limit:,} more: see the job log_ | | | |")
    return [*rows, "", "</details>", ""]


def link(path, span, blob_url):
    label = span_label(*span)
    if not blob_url:
        return label
    return f"[{label}]({blob_url.rstrip('/')}/{path}#{label})"


# Bump on a change that breaks readers: a field removed, renamed or given another meaning.
JSON_VERSION = 1


def json_report(result):
    """The whole result, every file included, for tools and agents.

    Files come in the report's order, most uncovered changed lines first. Percentages are
    rounded down to one decimal like everywhere else, and null when there is nothing to count.
    """
    failures = result.failures()
    return json_text(
        "failed" if failures else "passed",
        status_line(result),
        failures=failures,
        thresholds=result.thresholds,
        changedLines=json_figures(
            result.changed_covered, result.changed_total,
            gateApplies=result.thresholds.get("changedLines") is not None and result.changed_gate_applies,
        ) if result.diffed else None,
        project=json_figures(result.project_covered, result.project_total),
        reports=[
            {"name": s.name, "found": s.loaded, **json_figures(s.covered, s.total), "minimum": s.minimum}
            for s in result.stacks
        ],
        files=[
            {
                "path": f.path,
                "report": f.stack,
                "fileCoverage": json_figures(f.file_covered, f.file_total),
                "changedLines": json_figures(f.covered, f.total),
                "uncoveredLines": f.uncovered,
                "uncoveredRanges": [list(span) for span in ranges(f.uncovered)],
            }
            for f in ordered_files(result)
        ],
        unreported=result.unreported,
    )


def json_figures(covered, total, **extra):
    return {"covered": covered, "total": total, "percent": rounded(percent(covered, total)), **extra}


def json_text(outcome, summary, **fields):
    """The JSON output. `outcome` is passed, failed, skipped or error; the last two carry
    only a `reason`."""
    document = {"version": JSON_VERSION, "result": outcome, "summary": summary, **fields}
    return json.dumps(document, indent=2) + "\n"


# --- Entry point -------------------------------------------------------------------


def validate(config):
    """Fail early, and clearly, on a config the analysis would trip over."""
    reports = config.get("reports")
    if not isinstance(reports, list) or not reports:
        raise SetupError("config: `reports` must be a non-empty list")
    names = set()
    for i, report in enumerate(reports):
        validate_report_identity(i, report)
        if report["name"] in names:
            raise SetupError(f"config: report name {report['name']!r} is used twice")
        names.add(report["name"])
        validate_report_options(i, report)
    for key in ("exclude", "pathPrefixes"):
        if not isinstance(config.get(key, []), list):
            raise SetupError(f"config: `{key}` must be a list")
    validate_thresholds(config.get("thresholds", {}))


def validate_report_identity(i, report):
    if not isinstance(report, dict):
        raise SetupError(f"config: reports[{i}] must be an object")
    for key in ("name", "format", "path"):
        if not isinstance(report.get(key), str) or not report[key]:
            raise SetupError(f"config: reports[{i}].{key} must be a non-empty string")
    if report["format"] not in FORMATS:
        raise SetupError(f"config: reports[{i}].format must be one of {', '.join(FORMATS)}")


def validate_report_options(i, report):
    check_percent(report.get("minimum"), f"config: reports[{i}].minimum")
    if not isinstance(report.get("listsAllFiles", False), bool):
        raise SetupError(f"config: reports[{i}].listsAllFiles must be true or false")


def validate_thresholds(thresholds):
    if not isinstance(thresholds, dict):
        raise SetupError("config: `thresholds` must be an object")
    check_percent(thresholds.get("changedLines"), "config: thresholds.changedLines")
    smallest = thresholds.get("minChangedLines", 0)
    if isinstance(smallest, bool) or not isinstance(smallest, int) or smallest < 0:
        raise SetupError("config: thresholds.minChangedLines must be a whole number, 0 or more")


def check_percent(value, label):
    if value is not None and (
        isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100
    ):
        raise SetupError(f"{label} must be a number between 0 and 100, or null")
    return value


def settings(args, config, env):
    """Resolve each option: CLI flag, else environment variable, else config, else default."""

    def pick(flag, variable, configured):
        if flag is not None and flag != "":
            return flag
        if env.get(variable, "") != "":
            return env[variable]
        return configured

    thresholds = config.get("thresholds", {})
    changed = pick(
        args.changed_lines_threshold,
        "COVERAGE_CHANGED_LINES_THRESHOLD",
        thresholds.get("changedLines", DEFAULTS["changedLines"]),
    )
    smallest = pick(
        args.min_changed_lines,
        "COVERAGE_MIN_CHANGED_LINES",
        thresholds.get("minChangedLines", DEFAULTS["minChangedLines"]),
    )
    if isinstance(changed, str) and changed.strip().lower() in ("off", "none", "null"):
        changed = None
    try:
        changed = None if changed is None else float(changed)
        smallest = int(smallest)
    except (TypeError, ValueError):
        raise SetupError("the changed-lines threshold must be a number, the minimum a whole number")
    if smallest < 0:
        raise SetupError("the minimum number of changed lines cannot be negative")
    no_diff = args.no_diff or env.get("COVERAGE_NO_DIFF", "").lower() in ("1", "true", "yes")
    return {
        "base": None if no_diff else pick(args.base, "COVERAGE_BASE", config.get("baseRef", DEFAULTS["baseRef"])),
        "thresholds": {
            "changedLines": check_percent(changed, "the changed-lines threshold"),
            "minChangedLines": smallest,
        },
        **outputs(args, env),
        "blob_url": pick(args.blob_url, "COVERAGE_BLOB_URL", None),
    }


def run(args, env):
    skip = (args.skip or env.get("COVERAGE_SKIP", "")).strip()
    if skip:
        return skipped(skip, outputs(args, env))
    config_path = args.config or env.get("COVERAGE_CONFIG") or DEFAULTS["config"]
    try:
        config = json.loads(Path(config_path).read_text())
    except FileNotFoundError:
        raise SetupError(f"config file {config_path} not found")
    except json.JSONDecodeError as error:
        raise SetupError(f"config file {config_path} is not valid JSON: {error}")
    if not isinstance(config, dict):
        raise SetupError(f"config file {config_path} must hold a JSON object")
    validate(config)
    options = settings(args, config, env)
    config = {**config, "thresholds": options["thresholds"]}
    check_outputs(outputs(args, env))

    repo_root = git("rev-parse", "--show-toplevel", cwd=Path.cwd()).strip()
    prefixes = config.get("pathPrefixes", [])
    reports = {}
    for report in config["reports"]:
        exists = (Path(repo_root) / report["path"]).is_file()
        reports[report["name"]] = load_report(report, repo_root, prefixes) if exists else None
    if all(parsed is None for parsed in reports.values()):
        raise SetupError("no coverage report found: " + ", ".join(r["path"] for r in config["reports"]))
    changed = changed_lines(options["base"], repo_root) if options["base"] else {}
    result = analyse(config, reports, changed, lambda path: (Path(repo_root) / path).is_file())
    result.diffed = bool(options["base"])

    print(text_report(result))
    if options["markdown"]:
        write(options["markdown"], markdown_report(result, options["blob_url"]))
    if options["status_file"]:
        write(options["status_file"], status_line(result) + "\n")
    if options["json"]:
        write(options["json"], json_report(result))

    failures = result.failures()
    if failures:
        print("")
        for failure in failures:
            print(f"FAILED: {failure}")
        return 1
    return 0


def outputs(args, env):
    """The output paths, from the flags or the environment (empty is unset), known before
    the config is read so that a skip or an error can still write them."""
    return {
        "markdown": args.markdown or env.get("COVERAGE_MARKDOWN"),
        "status_file": args.status_file or env.get("COVERAGE_STATUS_FILE"),
        "json": args.json or env.get("COVERAGE_JSON"),
    }


def check_outputs(paths):
    """Refuse a bad output path before any work, rather than after the analysis."""
    for path in paths.values():
        if path:
            output_path(path)


def skipped(reason, paths):
    """Report the check as skipped, without reading the config or any report."""
    check_outputs(paths)
    print(f"Coverage not checked: {reason}.")
    status = status_text(f"Skipped: {reason.replace('`', '')}")
    contents = {
        "markdown": f"## :next_track_button: Coverage\n\nNot checked: {reason}.\n",
        "status_file": status + "\n",
        "json": json_text("skipped", status, reason=reason),
    }
    for key, path in paths.items():
        if path:
            write(path, contents[key])
    return 0


def write(path, content):
    target = output_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)


def output_path(path):
    """Resolve an output path, which must stay inside the working directory, the
    repository or the temporary directory, wherever symlinks lead."""
    cwd = Path.cwd().resolve()
    target = (cwd / path).resolve()
    roots = {cwd, Path(tempfile.gettempdir()).resolve()}
    try:
        roots.add(Path(git("rev-parse", "--show-toplevel", cwd=cwd).strip()).resolve())
    except SetupError:
        pass
    if not any(target.is_relative_to(root) for root in roots):
        raise SetupError(
            f"output {path} is outside the working directory, the repository and the temporary directory"
        )
    return target


def main(argv=None, env=None):
    env = dict(os.environ) if env is None else env
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0],
        epilog="Every option can also come from the environment; see the module docstring.",
    )
    parser.add_argument("--config", help="JSON config: reports, exclusions, thresholds")
    parser.add_argument("--base", help="Ref to diff against")
    parser.add_argument("--no-diff", action="store_true", help="Project coverage only")
    parser.add_argument(
        "--changed-lines-threshold", help="Minimum %% of changed lines covered, or `off`"
    )
    parser.add_argument("--min-changed-lines", type=int, help="Changed lines below which the gate is skipped")
    parser.add_argument("--markdown", help="Write a Markdown summary, for a PR comment")
    parser.add_argument("--status-file", help="Write a one-line summary, for a commit status")
    parser.add_argument("--json", help="Write the full result as JSON, for tools and agents")
    parser.add_argument("--blob-url", help="Link uncovered lines, e.g. https://github.com/o/r/blob/<sha>")
    parser.add_argument("--skip", help="Don't check; the reason, shown in the outputs")
    args = parser.parse_args(argv)
    try:
        return run(args, env)
    except (SetupError, OSError, ET.ParseError, ValueError, KeyError, TypeError) as error:
        print(f"coverage: {error}", file=sys.stderr)
        report_error(args, env, error)
        return 2


def report_error(args, env, error):
    """Replace previous, possibly green, outputs with the reason the check failed."""
    status = status_text(f"Coverage could not be computed: {error}")
    contents = {
        "markdown": f"## :x: Coverage\n\nThe coverage check could not run:\n\n```\n{error}\n```\n",
        "status_file": status + "\n",
        "json": json_text("error", status, reason=str(error)),
    }
    for key, path in outputs(args, env).items():
        if not path:
            continue
        try:
            write(path, contents[key])
        except (OSError, SetupError):
            pass


if __name__ == "__main__":
    sys.exit(main())
