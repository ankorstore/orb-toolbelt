import argparse
import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import check as cov

REPO = "/repo"

CLOVER = b"""<?xml version="1.0" encoding="UTF-8"?>
<coverage generated="1">
  <project timestamp="1">
    <file name="/home/circleci/project/src/Foo.php">
      <class name="Foo" namespace="App"><metrics complexity="1"/></class>
      <line num="10" type="method" name="bar" visibility="public" complexity="1" crap="1" count="2"/>
      <line num="11" type="stmt" count="2"/>
      <line num="12" type="stmt" count="0"/>
      <metrics loc="12" ncloc="12" statements="2" coveredstatements="1"/>
    </file>
    <package name="App">
      <file name="/repo/app/Bar.php">
        <line num="5" type="stmt" count="0"/>
      </file>
    </package>
  </project>
</coverage>
"""

LCOV = """TN:
SF:modules/foo.ts
DA:1,1
DA:2,0
DA:3,4
end_of_record
SF:/repo/client/modules/bar.vue
DA:7,0
end_of_record
SF:modules/foo.ts
DA:2,3
end_of_record
"""

DIFF = """diff --git a/src/Foo.php b/src/Foo.php
--- a/src/Foo.php
+++ b/src/Foo.php
@@ -11 +11,2 @@ class Foo
-    return 1;
+    $a = 1;
+++ looks like a header but is an added line
@@ -20,0 +22 @@ class Foo
+@@ -1 +1 @@ also an added line
diff --git a/old.ts b/new.ts
similarity index 90%
rename from old.ts
rename to new.ts
--- a/old.ts
+++ b/new.ts
@@ -3,2 +3,0 @@
-gone
-gone too
@@ -9 +7,3 @@
-before
+after
+after
+after
diff --git a/logo.png b/logo.png
Binary files a/logo.png and b/logo.png differ
diff --git a/With Space.php b/With Space.php
--- a/With Space.php\t
+++ b/With Space.php\t
@@ -1 +1 @@
-a
+b
diff --git "a/We\\"ird.php" "b/We\\"ird.php"
--- "a/We\\"ird.php"
+++ "b/We\\"ird.php"
@@ -1 +1 @@
-a
+b
"""


def config(**thresholds):
    return {
        "thresholds": {"changedLines": 80, "minChangedLines": 0, **thresholds},
        "reports": [
            {"name": "Backend", "path": "php.xml", "sources": ["src/**/*.php"], "minimum": None},
            {"name": "Frontend", "path": "lcov.info", "sources": ["client/**/*.ts"], "minimum": None},
        ],
        "exclude": ["**/tests/**"],
    }


class GlobTest(unittest.TestCase):
    def assertMatches(self, pattern, path, expected=True):
        self.assertIs(bool(cov.glob_to_regex(pattern).match(path)), expected, (pattern, path))

    def test_double_star_spans_zero_or_more_directories(self):
        self.assertMatches("src/**/*.php", "src/Foo.php")
        self.assertMatches("src/**/*.php", "src/A/B/Foo.php")
        self.assertMatches("**/tests/**", "tests/Unit/FooTest.php")
        self.assertMatches("**/tests/**", "client/tests/x.ts")

    def test_single_star_stays_in_one_directory(self):
        self.assertMatches("src/*.php", "src/A/Foo.php", False)
        self.assertMatches("**/*.config.*", "client/vite.config.ts")

    def test_braces_alternate(self):
        self.assertMatches("client/{a,b}/**/*.{ts,vue}", "client/b/x/y.vue")
        self.assertMatches("client/{a,b}/**/*.{ts,vue}", "client/c/y.vue", False)

    def test_trailing_slash_matches_the_directory_contents(self):
        self.assertMatches("client/**/fixtures/", "client/x/fixtures/data.ts")

    def test_anchored_at_both_ends(self):
        self.assertMatches("src/*.php", "other/src/Foo.php", False)
        self.assertMatches("src/*.php", "src/Foo.php.bak", False)

    def test_alternatives_may_hold_globs(self):
        self.assertMatches("**/{*.spec.ts,*.test.js}", "client/a/b.test.js")
        self.assertMatches("**/{*.spec.ts,*.test.js}", "client/a/b.ts", False)

    def test_regex_characters_are_literal(self):
        self.assertMatches("a+b.ts", "a+b.ts")
        self.assertMatches("a+b.ts", "aab.ts", False)


class ParseTest(unittest.TestCase):
    def test_clover_keeps_statements_only_and_relativizes_paths(self):
        files = cov.parse_clover(io.BytesIO(CLOVER), ".", REPO, ["/home/circleci/project"])
        self.assertEqual(files, {"src/Foo.php": {11: 2, 12: 0}, "app/Bar.php": {5: 0}})

    def test_relative_paths_are_normalized(self):
        files = cov.parse_lcov(["SF:../src/x.ts", "DA:1,1", "end_of_record"], "client", REPO)
        self.assertEqual(files, {"src/x.ts": {1: 1}})

    def test_clover_lines_without_a_number_are_skipped(self):
        xml = b'<coverage><project><file name="/repo/a.php"><line type="stmt" count="1"/><line num="2" type="stmt" count="1"/></file></project></coverage>'
        self.assertEqual(cov.parse_clover(io.BytesIO(xml), ".", REPO), {"a.php": {2: 1}})

    def test_unknown_absolute_paths_are_kept_as_is(self):
        files = cov.parse_clover(io.BytesIO(CLOVER), ".", REPO)
        self.assertIn("/home/circleci/project/src/Foo.php", files)

    def test_lcov_resolves_relative_paths_and_keeps_the_highest_count(self):
        files = cov.parse_lcov(LCOV.splitlines(), "client", REPO)
        self.assertEqual(
            files,
            {"client/modules/foo.ts": {1: 1, 2: 3, 3: 4}, "client/modules/bar.vue": {7: 0}},
        )

    def test_diff_collects_new_side_lines_and_follows_renames(self):
        self.assertEqual(
            cov.parse_diff(DIFF),
            {"src/Foo.php": {11, 12, 22}, "new.ts": {7, 8, 9}, "With Space.php": {1}, 'We"ird.php': {1}},
        )


class AnalyseTest(unittest.TestCase):
    reports = {
        "Backend": {"src/Foo.php": {1: 1, 2: 0, 3: 0, 4: 1}, "src/tests/T.php": {1: 0}},
        "Frontend": {"client/a.ts": {1: 1, 2: 1}},
    }

    def test_project_coverage_per_stack_ignores_excluded_files(self):
        result = cov.analyse(config(), self.reports, {})
        self.assertEqual([(s.covered, s.total) for s in result.stacks], [(2, 4), (2, 2)])
        self.assertEqual(result.failures(), [])

    def test_changed_lines_count_only_executable_ones(self):
        changed = {"src/Foo.php": {1, 2, 3, 99}, "client/a.ts": {2}, "README.md": {1}}
        result = cov.analyse(config(), self.reports, changed)
        self.assertEqual((result.changed_covered, result.changed_total), (2, 4))
        foo = result.files[1]
        self.assertEqual((foo.path, foo.uncovered, foo.file_covered, foo.file_total), ("src/Foo.php", [2, 3], 2, 4))

    def test_fails_below_the_changed_lines_threshold(self):
        result = cov.analyse(config(changedLines=60), self.reports, {"src/Foo.php": {1, 2}})
        self.assertEqual(result.failures(), ["Changed lines coverage 50.0% is below 60%"])

    def test_passes_at_exactly_the_threshold(self):
        result = cov.analyse(config(changedLines=50), self.reports, {"src/Foo.php": {1, 2}})
        self.assertEqual(result.failures(), [])

    def test_small_changes_skip_the_changed_lines_gate(self):
        result = cov.analyse(config(minChangedLines=3), self.reports, {"src/Foo.php": {2, 3}})
        self.assertFalse(result.changed_gate_applies)
        self.assertEqual(result.failures(), [])

    def test_fails_below_a_stack_minimum(self):
        conf = config()
        conf["reports"][0]["minimum"] = 50.5
        result = cov.analyse(conf, self.reports, {})
        self.assertEqual(result.failures(), ["Backend coverage 50.0% is below 50.5%"])

    def test_a_missing_report_is_skipped_when_its_stack_is_untouched(self):
        result = cov.analyse(config(), {"Backend": None, "Frontend": self.reports["Frontend"]}, {"client/a.ts": {1}})
        self.assertFalse(result.stacks[0].loaded)
        self.assertEqual(result.changed_total, 1)

    def test_a_missing_report_is_an_error_when_its_stack_is_touched(self):
        conf, reports = config(), {"Backend": None, "Frontend": {"client/a.ts": {1: 1}}}
        with self.assertRaisesRegex(cov.SetupError, "src/New.php is changed but the Backend report"):
            cov.analyse(conf, reports, {"src/New.php": {1}})

    def test_a_report_listing_none_of_its_sources_is_an_error(self):
        # e.g. an HTTP error body saved as lcov.info, or paths needing another `root`
        conf = config()
        misplaced = {"Backend": self.reports["Backend"], "Frontend": {"modules/a.ts": {1: 1}}}
        empty = {**misplaced, "Frontend": {}}
        with self.assertRaisesRegex(cov.SetupError, "Frontend report .* lists no file matching"):
            cov.analyse(conf, misplaced, {})
        with self.assertRaisesRegex(cov.SetupError, "Frontend report .* lists no file matching"):
            cov.analyse(conf, empty, {})

    def test_a_report_whose_paths_are_not_in_the_repository_is_an_error(self):
        # lcov written from the repo root, read with root "client": client/client/...
        conf = config()
        reports = {"Backend": self.reports["Backend"], "Frontend": {"client/client/a.ts": {1: 1}}}

        def exists(path):
            return not path.startswith("client/client/")

        with self.assertRaisesRegex(cov.SetupError, "Frontend report .* exists in the repository"):
            cov.analyse(conf, reports, {}, exists=exists)

    def test_a_source_missing_from_a_report_listing_all_files_is_an_error(self):
        conf = config()
        conf["reports"][0]["listsAllFiles"] = True
        with self.assertRaisesRegex(cov.SetupError, "src/New.php is changed but missing from the Backend report"):
            cov.analyse(conf, self.reports, {"src/New.php": {1}})

    def test_changed_sources_absent_from_a_report_are_listed(self):
        result = cov.analyse(config(), self.reports, {"src/New.php": {1}, "src/tests/X.php": {1}})
        self.assertEqual(result.unreported, ["src/New.php"])


class SettingsTest(unittest.TestCase):
    def args(self, *argv):
        namespace = argparse.Namespace(
            config=None, base=None, no_diff=False, changed_lines_threshold=None,
            min_changed_lines=None, markdown=None, status_file=None, json=None, blob_url=None,
            skip=None,
        )
        for key, value in zip(argv[::2], argv[1::2]):
            setattr(namespace, key, value)
        return namespace

    def test_defaults(self):
        options = cov.settings(self.args(), {}, {})
        self.assertEqual(options["base"], "origin/main")
        self.assertEqual(options["thresholds"], {"changedLines": 90, "minChangedLines": 0})

    def test_config_beats_defaults(self):
        conf = {"baseRef": "origin/develop", "thresholds": {"changedLines": 75, "minChangedLines": 5}}
        options = cov.settings(self.args(), conf, {})
        self.assertEqual(options["base"], "origin/develop")
        self.assertEqual(options["thresholds"], {"changedLines": 75, "minChangedLines": 5})

    def test_environment_beats_config_and_empty_variables_are_unset(self):
        conf = {"baseRef": "origin/develop", "thresholds": {"changedLines": 75}}
        env = {"COVERAGE_BASE": "", "COVERAGE_CHANGED_LINES_THRESHOLD": "85.5"}
        options = cov.settings(self.args(), conf, env)
        self.assertEqual(options["base"], "origin/develop")
        self.assertEqual(options["thresholds"]["changedLines"], 85.5)

    def test_flags_beat_the_environment(self):
        env = {"COVERAGE_CHANGED_LINES_THRESHOLD": "85", "COVERAGE_BASE": "origin/x"}
        options = cov.settings(self.args("changed_lines_threshold", 95.0, "base", "origin/y"), {}, env)
        self.assertEqual((options["base"], options["thresholds"]["changedLines"]), ("origin/y", 95.0))

    def test_null_in_config_disables_the_changed_lines_gate(self):
        options = cov.settings(self.args(), {"thresholds": {"changedLines": None}}, {})
        self.assertIsNone(options["thresholds"]["changedLines"])

    def test_off_disables_the_gate_from_the_environment(self):
        options = cov.settings(self.args(), {}, {"COVERAGE_CHANGED_LINES_THRESHOLD": "off"})
        self.assertIsNone(options["thresholds"]["changedLines"])

    def test_an_empty_base_flag_is_unset(self):
        options = cov.settings(self.args("base", ""), {"baseRef": "origin/develop"}, {})
        self.assertEqual(options["base"], "origin/develop")

    def test_no_diff_from_the_environment(self):
        self.assertIsNone(cov.settings(self.args(), {}, {"COVERAGE_NO_DIFF": "true"})["base"])

    def test_invalid_thresholds_are_setup_errors(self):
        for env in ({"COVERAGE_CHANGED_LINES_THRESHOLD": "high"}, {"COVERAGE_CHANGED_LINES_THRESHOLD": "120"},
                    {"COVERAGE_MIN_CHANGED_LINES": "-1"}, {"COVERAGE_MIN_CHANGED_LINES": "2.5"}):
            args = self.args()
            with self.subTest(env=env), self.assertRaises(cov.SetupError):
                cov.settings(args, {}, env)


class ValidateTest(unittest.TestCase):
    report = {"name": "Backend", "format": "clover", "path": "c.xml"}

    def test_accepts_a_minimal_config(self):
        cov.validate({"reports": [self.report]})

    def test_rejects(self):
        cases = {
            "non-empty list": {"reports": []},
            "reports\\[0\\].path": {"reports": [{**self.report, "path": ""}]},
            "format must be one of": {"reports": [{**self.report, "format": "cobertura"}]},
            "used twice": {"reports": [self.report, self.report]},
            "name 'Backend' is used twice": {"reports": [self.report, {**self.report, "minimum": 101}]},
            "reports\\[1\\] must be an object": {"reports": [self.report, "x"]},
            "config: reports\\[0\\].minimum": {"reports": [{**self.report, "minimum": 101}]},
            "minimum must be a number": {"reports": [{**self.report, "minimum": "80"}]},
            "`exclude` must be a list": {"reports": [self.report], "exclude": "**/tests/**"},
            "minChangedLines must be a whole": {"reports": [self.report], "thresholds": {"minChangedLines": True}},
            "changedLines must be a number": {"reports": [self.report], "thresholds": {"changedLines": "90"}},
            "listsAllFiles must be true or false": {"reports": [{**self.report, "listsAllFiles": "yes"}]},
        }
        for message, conf in cases.items():
            with self.subTest(message), self.assertRaisesRegex(cov.SetupError, message):
                cov.validate(conf)


class OutputTest(unittest.TestCase):
    def result(self):
        reports = {"Backend": {"src/Foo.php": {1: 1, 2: 0, 3: 0, 5: 0}}, "Frontend": None}
        return cov.analyse(config(), reports, {"src/Foo.php": {1, 2, 3, 5}})

    def test_coverage_is_rounded_down_for_display(self):
        self.assertEqual((cov.fmt(89.99), cov.fmt(90.0), cov.fmt(None)), ("89.9%", "90.0%", "n/a"))

    def test_text_report_caps_the_listed_files(self):
        lines = {1: 0}
        reports = {"Backend": {f"src/F{i}.php": lines for i in range(cov.MAX_TEXT_ROWS + 5)}, "Frontend": None}
        changed = {path: {1} for path in reports["Backend"]}
        changed.update({f"src/New{i}.php": {1} for i in range(cov.MAX_TEXT_ROWS + 2)})
        text = cov.text_report(cov.analyse(config(), reports, changed))
        self.assertEqual(text.count(".php  0.0%"), cov.MAX_TEXT_ROWS)
        self.assertIn("  ... and 5 more", text)
        self.assertIn("  ... and 2 more", text)

    def test_ranges(self):
        self.assertEqual(cov.ranges([1, 2, 3, 7, 9, 10]), [(1, 3), (7, 7), (9, 10)])

    def test_markdown_links_uncovered_ranges_and_lists_failures(self):
        markdown = cov.markdown_report(self.result(), "https://github.com/o/r/blob/abc/")
        self.assertIn("## :x: Coverage", markdown)
        self.assertIn("| Backend | 25.0% | 1 / 4 | - |", markdown)
        self.assertIn("Changed lines covered: **25.0%** (1 / 4 executable lines). Minimum: **80%**.", markdown)
        self.assertLess(markdown.index("### This PR"), markdown.index("### Whole project"))
        self.assertNotIn("**Whole project**", markdown)  # a single report needs no total
        self.assertIn("_The check fails when the changed lines are covered below 80%._", markdown)
        self.assertIn(
            "[L2-L3](https://github.com/o/r/blob/abc/src/Foo.php#L2-L3), "
            "[L5](https://github.com/o/r/blob/abc/src/Foo.php#L5)",
            markdown,
        )
        self.assertIn("- :x: Changed lines coverage 25.0% is below 80%", markdown)
        self.assertNotIn("Frontend", markdown)

    def test_markdown_caps_the_ranges_per_file(self):
        lines = dict.fromkeys(range(1, 40, 2), 0)
        result = cov.analyse(config(), {"Backend": {"src/Foo.php": lines}, "Frontend": None}, {"src/Foo.php": set(lines)})
        markdown = cov.markdown_report(result)
        self.assertIn("L13, L15 and 12 more |", markdown)

    def two_stacks(self, changed):
        reports = {
            "Backend": {"src/Foo.php": {1: 1, 2: 1, 3: 0}},
            "Frontend": {"client/modules/a.ts": {1: 1, 2: 0}},
        }
        conf = config()
        conf["reports"][1]["minimum"] = 50
        return cov.analyse(conf, reports, changed)

    def test_the_whole_project_pools_every_report(self):
        result = self.two_stacks({"src/Foo.php": {3}})
        markdown = cov.markdown_report(result)
        self.assertIn("| **Whole project** | **60.0%** | 3 / 5 | - |", markdown)
        self.assertIn("Changed lines covered: **0.0%** (0 / 1 executable line).", markdown)
        self.assertIn(
            "_The check fails when the changed lines are covered below 80% "
            "or when Frontend falls below its minimum._",
            markdown,
        )
        self.assertIn("  Whole project   60.0%  3/5 lines", cov.text_report(result))
        self.assertEqual(
            cov.status_line(result),
            "Changed lines 0.0% (min 80%), project 60.0% (Backend 66.6%, Frontend 50.0%)",
        )

    def test_a_pr_without_executable_changes_says_the_gate_does_not_apply(self):
        result = self.two_stacks({"README.md": {1}})
        self.assertIn(
            "### This PR: lines added or modified\n\n"
            "No executable line changed: the changed-lines gate does not apply.",
            cov.markdown_report(result),
        )
        self.assertTrue(cov.status_line(result).startswith("No changed executable line, project 60.0%"))

    def test_a_run_without_a_diff_shows_only_the_project(self):
        result = self.two_stacks({})
        result.diffed = False
        markdown = cov.markdown_report(result)
        self.assertNotIn("This PR", markdown)
        self.assertIn("_The check fails when Frontend falls below its minimum._", markdown)
        self.assertEqual(cov.status_line(result), "project 60.0% (Backend 66.6%, Frontend 50.0%)")

    def test_a_skipped_gate_is_stated(self):
        result = self.two_stacks({"src/Foo.php": {3}})
        result.thresholds = {"changedLines": 80, "minChangedLines": 5}
        self.assertIn("Gate skipped below 5 changed lines.", cov.markdown_report(result))
        self.assertIn("covered below 80% (when at least 5 changed)", cov.markdown_report(result))
        self.assertTrue(cov.status_line(result).startswith("Changed lines 0.0% (gate skipped)"))

    def test_a_long_report_lists_fewer_files_and_keeps_the_totals(self):
        lines = {1: 0}
        reports = {
            "Backend": {f"src/{'x' * 200}{i}.php": lines for i in range(cov.MAX_ROWS)},
            "Frontend": {"client/modules/a.ts": {1: 1}},
        }
        changed = {path: {1} for path in reports["Backend"]}
        changed.update({f"src/{'y' * 1500}{i}.php": {1} for i in range(cov.MAX_ROWS)})
        with mock.patch.object(cov, "MAX_MARKDOWN", 8000):
            markdown = cov.markdown_report(cov.analyse(config(), reports, changed), "https://github.com/o/r/blob/abc")
        self.assertLessEqual(len(markdown), 8000)
        self.assertEqual(markdown.count("<details"), markdown.count("</details>"))
        self.assertIn("more: see the job log", markdown)
        self.assertIn("| **Whole project** |", markdown)
        self.assertTrue(markdown.endswith("_The check fails when the changed lines are covered below 80%._\n"))

    def test_with_no_room_for_any_row_only_the_count_of_files_is_given(self):
        lines = {1: 0}
        reports = {"Backend": {f"src/{'x' * 300}{i}.php": lines for i in range(30)}, "Frontend": None}
        with mock.patch.object(cov, "MAX_MARKDOWN", 1000):
            markdown = cov.markdown_report(cov.analyse(config(), reports, {p: {1} for p in reports["Backend"]}))
        self.assertNotIn("<details", markdown)
        self.assertIn("_And 30 more: see the job log._", markdown)

    def test_json_holds_every_figure_and_file(self):
        reports = {"Backend": {"src/Foo.php": {1: 1, 2: 0, 3: 0, 5: 0}, "src/Ok.php": {1: 1}}, "Frontend": None}
        result = cov.analyse(config(), reports, {"src/Foo.php": {1, 2, 3, 5}, "src/Ok.php": {1}})
        document = json.loads(cov.json_report(result))
        self.assertEqual(document["version"], cov.JSON_VERSION)
        self.assertEqual(document["result"], "failed")
        self.assertEqual(document["summary"], cov.status_line(result))
        self.assertEqual(document["failures"], ["Changed lines coverage 40.0% is below 80%"])
        self.assertEqual(document["changedLines"], {"covered": 2, "total": 5, "percent": 40.0, "gateApplies": True})
        self.assertEqual(document["project"], {"covered": 2, "total": 5, "percent": 40.0})
        self.assertEqual(document["reports"], [
            {"name": "Backend", "found": True, "covered": 2, "total": 5, "percent": 40.0, "minimum": None},
            {"name": "Frontend", "found": False, "covered": 0, "total": 0, "percent": None, "minimum": None},
        ])
        # The report's order: the most uncovered changed lines first, fully covered files kept.
        self.assertEqual([f["path"] for f in document["files"]], ["src/Foo.php", "src/Ok.php"])
        self.assertEqual(document["files"][0], {
            "path": "src/Foo.php",
            "report": "Backend",
            "fileCoverage": {"covered": 1, "total": 4, "percent": 25.0},
            "changedLines": {"covered": 1, "total": 4, "percent": 25.0},
            "uncoveredLines": [2, 3, 5],
            "uncoveredRanges": [[2, 3], [5, 5]],
        })
        self.assertEqual(document["unreported"], [])

    def test_json_lists_every_file_unlike_the_comment_and_the_log(self):
        lines = {1: 0}
        reports = {"Backend": {f"src/F{i}.php": lines for i in range(cov.MAX_TEXT_ROWS + 5)}, "Frontend": None}
        result = cov.analyse(config(), reports, {path: {1} for path in reports["Backend"]})
        self.assertEqual(len(json.loads(cov.json_report(result))["files"]), cov.MAX_TEXT_ROWS + 5)

    def test_json_percentages_are_rounded_down_like_the_report(self):
        reports = {"Backend": {"src/Foo.php": {i: int(i > 1) for i in range(1, 2001)}}, "Frontend": None}
        result = cov.analyse(config(), reports, {})
        result.diffed = False
        document = json.loads(cov.json_report(result))
        self.assertEqual(document["project"]["percent"], 99.9)
        self.assertIsNone(document["changedLines"])
        self.assertEqual(document["result"], "passed")

    def json_of(self, conf, reports, changed):
        return json.loads(cov.json_report(cov.analyse(conf, reports, changed)))

    def test_json_says_when_the_changed_lines_gate_does_not_apply(self):
        reports = {"Backend": {"src/Foo.php": {1: 0, 2: 0}}, "Frontend": None}
        changed = {"src/Foo.php": {1, 2}}
        small = self.json_of(config(minChangedLines=5), reports, changed)
        self.assertEqual((small["result"], small["changedLines"]["gateApplies"]), ("passed", False))
        disabled = self.json_of(config(changedLines=None), reports, changed)
        self.assertEqual((disabled["result"], disabled["changedLines"]["gateApplies"]), ("passed", False))
        self.assertIsNone(disabled["thresholds"]["changedLines"])

    def test_json_lists_report_floor_failures_and_unreported_files(self):
        conf = config()
        conf["reports"][0]["minimum"] = 50
        reports = {"Backend": {"src/Foo.php": {1: 1, 2: 0, 3: 0}}, "Frontend": {"client/a.ts": {1: 1}}}
        document = self.json_of(conf, reports, {"client/types.ts": {1}})
        self.assertEqual(document["failures"], ["Backend coverage 33.3% is below 50%"])
        self.assertEqual(document["result"], "failed")
        self.assertEqual(document["unreported"], ["client/types.ts"])
        self.assertEqual(document["files"], [])

    def test_status_text_is_one_json_safe_line(self):
        self.assertEqual(cov.status_text('git failed:\n\tfatal: "x" \\ \'y\''), "git failed: fatal: x y")
        self.assertEqual(len(cov.status_text("x" * 300)), 140)

    def test_status_line_skips_missing_stacks(self):
        self.assertEqual(cov.status_line(self.result()), "Changed lines 25.0% (min 80%), project: Backend 25.0%")


class OrbInclusionTest(unittest.TestCase):
    """The orb inlines check.py and run.sh into its config with `<< include() >>`."""

    def test_the_scripts_hold_nothing_circleci_would_read_as_a_parameter(self):
        for name in ("check.py", "run.sh"):
            self.assertNotIn("<<", (Path(__file__).parent / name).read_text(), name)

    def test_check_py_fits_in_one_environment_variable(self):
        # run.sh receives it in COVERAGE_CHECK_PY; Linux caps one variable at 128 KiB.
        self.assertLess((Path(__file__).parent / "check.py").stat().st_size, 100_000)


class EndToEndTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.git("init", "-q", "-b", "develop")
        self.write("client/modules/a.ts", "one\ntwo\nthree\n")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.git("checkout", "-qb", "feature")
        self.write("client/modules/a.ts", "one\nTWO\nthree\nfour\n")
        self.git("commit", "-qam", "change")
        self.write("lcov.info", "SF:modules/a.ts\nDA:1,1\nDA:2,0\nDA:4,5\nend_of_record\n")
        self.write("config.json", json.dumps({
            "thresholds": {"changedLines": 60, "minChangedLines": 0},
            "reports": [
                {"name": "Backend", "format": "clover", "path": "missing.xml", "sources": ["src/**"]},
                {"name": "Frontend", "format": "lcov", "path": "lcov.info", "root": "client",
                 "sources": ["client/**/*.ts"], "minimum": 50},
            ],
            "exclude": [],
        }))

    def git(self, *args):
        # Away from the developer's config: commit signing or a global hooks path
        # would block on an agent or a prompt.
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=self.root, env=env, check=True, capture_output=True, stdin=subprocess.DEVNULL,
            timeout=30,
        )

    def write(self, path, content):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)

    def run_main(self, *args, env=None):
        out = io.StringIO()
        cwd = os.getcwd()
        os.chdir(self.root)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                code = cov.main(["--config", "config.json", *args], env=env or {})
        finally:
            os.chdir(cwd)
        return code, out.getvalue()

    def test_fails_when_changed_lines_are_under_covered(self):
        code, out = self.run_main(
            "--base", "develop", "--markdown", "out/summary.md", "--status-file", "out/status.txt"
        )
        self.assertEqual(code, 1, out)
        self.assertIn("Changed lines covered: 50.0% (1 / 2 executable lines). Minimum: 60%.", out)
        self.assertIn("client/modules/a.ts  66.6%  1/2  L2", out)
        self.assertEqual((self.root / "out/status.txt").read_text(), "Changed lines 50.0% (min 60%), project: Frontend 66.6%\n")
        self.assertIn("## :x: Coverage", (self.root / "out/summary.md").read_text())

    def test_writes_the_json_report_when_asked(self):
        code, out = self.run_main("--base", "develop", "--json", "out/report.json")
        self.assertEqual(code, 1, out)
        document = json.loads((self.root / "out/report.json").read_text())
        self.assertEqual(document["result"], "failed")
        self.assertEqual(document["files"][0]["path"], "client/modules/a.ts")
        self.assertEqual(document["files"][0]["uncoveredLines"], [2])

    def test_the_json_report_is_written_only_when_asked(self):
        code, out = self.run_main("--base", "develop", env={"COVERAGE_JSON": ""})
        self.assertEqual(code, 1, out)
        self.assertEqual(list(self.root.rglob("*.json")), [self.root / "config.json"])

    def test_project_only_run_passes_above_the_stack_minimum(self):
        code, out = self.run_main("--no-diff")
        self.assertEqual(code, 0, out)
        self.assertIn("Whole project\n  Backend       no report\n  Frontend        66.6%", out)
        self.assertNotIn("This PR", out)

    def test_everything_can_come_from_the_environment(self):
        code, out = self.run_main(env={
            "COVERAGE_BASE": "develop",
            "COVERAGE_CHANGED_LINES_THRESHOLD": "50",
            "COVERAGE_STATUS_FILE": "out/env-status.txt",
        })
        self.assertEqual(code, 0, out)
        self.assertIn("minimum 50%", out)
        self.assertTrue((self.root / "out/env-status.txt").is_file())

    def test_the_config_base_ref_is_used_when_nothing_overrides_it(self):
        conf = json.loads((self.root / "config.json").read_text())
        self.write("config.json", json.dumps({**conf, "baseRef": "develop"}))
        code, out = self.run_main()
        self.assertEqual(code, 1, out)
        self.assertIn("Changed lines covered: 50.0%", out)

    def test_outputs_outside_the_allowed_roots_are_refused_before_any_analysis(self):
        # Neither the working directory, the repository nor the temp directory.
        outside = "/coverage-check-escape.md"
        code, out = self.run_main("--no-diff", "--markdown", outside, "--status-file", "out/s.txt")
        self.assertEqual(code, 2)
        self.assertIn("is outside the working directory", out)
        self.assertNotIn("Whole project", out)
        self.assertFalse(Path(outside).exists())
        # The status still says why, for the commit status.
        self.assertIn("is outside", (self.root / "out/s.txt").read_text())

    def test_outputs_inside_the_allowed_roots_are_accepted(self):
        inside = self.root / "out/absolute.md"
        with tempfile.TemporaryDirectory() as other:
            in_temp = Path(other) / "status.txt"
            code, out = self.run_main("--no-diff", "--markdown", str(inside), "--status-file", str(in_temp))
            self.assertEqual(code, 0, out)
            self.assertTrue(in_temp.is_file())
        self.assertTrue(inside.is_file())

    def test_a_symlink_cannot_lead_an_output_outside(self):
        (self.root / "out").symlink_to("/")
        code, out = self.run_main("--no-diff", "--markdown", "out/coverage-check-escape.md")
        self.assertEqual(code, 2)
        self.assertIn("is outside", out)

    def test_a_skip_reason_reports_the_check_as_skipped_without_reading_anything(self):
        code, out = self.run_main(
            "--config", "nope.json", "--markdown", "out/summary.md", "--status-file", "out/s.txt",
            env={"COVERAGE_SKIP": "the PR has the `ci/skip-coverage` label"},
        )
        self.assertEqual(code, 0, out)
        self.assertIn("Coverage not checked: the PR has the `ci/skip-coverage` label.", out)
        self.assertIn("## :next_track_button: Coverage", (self.root / "out/summary.md").read_text())
        self.assertEqual((self.root / "out/s.txt").read_text(), "Skipped: the PR has the ci/skip-coverage label\n")

    def test_a_skipped_check_says_so_in_the_json_report(self):
        reason = "the PR has the `ci/skip-coverage` label"
        code, out = self.run_main("--json", "out/report.json", env={"COVERAGE_SKIP": reason})
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads((self.root / "out/report.json").read_text()), {
            "version": cov.JSON_VERSION,
            "result": "skipped",
            "summary": "Skipped: the PR has the ci/skip-coverage label",
            "reason": reason,
        })

    def test_a_missing_config_is_a_setup_error(self):
        code, out = self.run_main("--config", "nope.json")
        self.assertEqual(code, 2)
        self.assertIn("config file nope.json not found", out)

    def test_an_unknown_base_is_a_setup_error_and_replaces_the_summary(self):
        self.write("out/summary.md", "## :white_check_mark: Coverage")
        code, out = self.run_main("--base", "origin/nope", "--markdown", "out/summary.md", "--status-file", "out/s.txt")
        self.assertEqual(code, 2)
        self.assertIn("git merge-base origin/nope HEAD failed", out)
        self.assertIn("could not run", (self.root / "out/summary.md").read_text())
        self.assertTrue((self.root / "out/s.txt").read_text().startswith("Coverage could not be computed"))

    def test_a_setup_error_replaces_the_json_report(self):
        self.write("out/report.json", '{"result": "passed"}')
        code, out = self.run_main("--base", "origin/nope", env={"COVERAGE_JSON": "out/report.json"})
        self.assertEqual(code, 2)
        document = json.loads((self.root / "out/report.json").read_text())
        self.assertEqual(document["result"], "error")
        self.assertIn("git merge-base origin/nope HEAD failed", document["reason"])
        self.assertTrue(document["summary"].startswith("Coverage could not be computed"))

    def test_an_error_before_the_config_is_read_is_in_the_json_report(self):
        code, out = self.run_main("--config", "nope.json", "--json", "out/report.json")
        self.assertEqual(code, 2)
        document = json.loads((self.root / "out/report.json").read_text())
        self.assertEqual((document["result"], document["reason"]), ("error", "config file nope.json not found"))

    def test_a_skipped_check_refuses_a_json_output_outside_the_allowed_roots(self):
        code, out = self.run_main("--json", "/coverage-check-escape.json", env={"COVERAGE_SKIP": "a label"})
        self.assertEqual(code, 2)
        self.assertIn("is outside", out)
        self.assertFalse(Path("/coverage-check-escape.json").exists())

    def test_a_json_output_outside_the_allowed_roots_is_refused(self):
        code, out = self.run_main("--no-diff", "--json", "/coverage-check-escape.json")
        self.assertEqual(code, 2)
        self.assertIn("is outside", out)
        self.assertFalse(Path("/coverage-check-escape.json").exists())

    def test_non_utf8_content_and_diff_noprefix_do_not_break_the_diff(self):
        (self.root / "client/modules/a.ts").write_bytes(b"one\nTWO\nthree\nfour \xe9\n")
        self.git("commit", "-qam", "latin-1")
        self.git("config", "diff.noprefix", "true")
        code, out = self.run_main("--base", "develop")
        self.assertEqual(code, 1, out)
        self.assertIn("Changed lines covered: 50.0% (1 / 2 executable lines)", out)


if __name__ == "__main__":
    unittest.main()
