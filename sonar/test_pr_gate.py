"""Unit tests for the PR-gate decision, scope rule, properties handling and artifact placement.

No network: the OIDC endpoint is a fake. Scope and base-settings tests use a
real temporary git repository.
"""
import base64
import contextlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest

import pr_gate as pg

REPO = "rckt-corp/app"
ORIGINAL = "def ok():\n    return 1\n"
WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "sonar-analysis.yml"


def event(number=7, base="main", head_repo=REPO, head_ref="feature/x", head_sha="b" * 40, base_sha="a" * 40):
    return {"pull_request": {"number": number,
                             "base": {"ref": base, "sha": base_sha},
                             "head": {"ref": head_ref, "sha": head_sha, "repo": {"full_name": head_repo}}}}


def claims(number=7, **changes):
    found = {"job_workflow_ref": pg.ANALYSIS + "refs/heads/main", "job_workflow_sha": "c" * 40,
             "repository": REPO, "ref": f"refs/pull/{number}/merge", "event_name": "pull_request",
             "base_ref": "main"}
    found.update(changes)
    return found


def runner_env(**changes):
    found = {"GITHUB_REPOSITORY": REPO, "GITHUB_EVENT_NAME": "pull_request", "GITHUB_BASE_REF": "main",
             "GITHUB_HEAD_REF": "feature/x"}
    found.update(changes)
    return found


def jwt(payload):
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"header.{body}.signature"


def git(cwd, *args):
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    result = subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@example.com",
                             "-c", "commit.gpgsign=false", *args],
                            cwd=cwd, env=env, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return result.stdout.decode().strip()


class Repository:
    """A temporary repository with a base commit on main and a PR head commit on a branch."""

    def __init__(self, base_files, head_files):
        self.temp = tempfile.TemporaryDirectory()
        self.path = self.temp.name
        git(self.path, "init", "-q", "-b", "local")  # the real checkout has no local branches
        self.write(base_files)
        git(self.path, "add", "-A")
        git(self.path, "commit", "-q", "--allow-empty", "-m", "base")
        self.base = git(self.path, "rev-parse", "HEAD")
        self.fetched(self.base)
        git(self.path, "checkout", "-q", "-b", "feature/x")
        self.write(head_files)
        git(self.path, "add", "-A")
        git(self.path, "commit", "-q", "--allow-empty", "-m", "head")
        self.head = git(self.path, "rev-parse", "HEAD")

    def fetched(self, commit, branch="main"):
        """Set what the checkout fetched as a branch."""
        git(self.path, "update-ref", f"refs/remotes/origin/{branch}", commit)

    def commit(self, files, message="change"):
        """Commit files on the current branch and return the commit."""
        self.write(files)
        git(self.path, "add", "-A")
        git(self.path, "commit", "-q", "--allow-empty", "-m", message)
        return git(self.path, "rev-parse", "HEAD")

    def start(self, head=None, base="main", base_sha=None):
        """Return the commit the pull request's own changes start from."""
        return pg.starting_commit(self.path, pg.PullRequest(7, "feature/x", base, base_sha or self.base, head or self.head))

    def write(self, files):
        for name, content in files.items():
            path = Path(self.path, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)

    def close(self):
        self.temp.cleanup()


class Decide(unittest.TestCase):
    def test_kill_switch_wins_over_everything(self):
        for value in ("off", "OFF", "Off"):
            action, message = pg.decide(value, "pull_request", event(head_repo="evil/app"), REPO)
            self.assertEqual(action, "off")
            self.assertIn("SONAR_PR_GATE=off", message)
        self.assertEqual(pg.decide("off", "push", {}, REPO)[0], "off")

    def test_any_other_switch_value_means_on(self):
        for value in (None, "", "on", "false", " off", "disabled"):
            self.assertEqual(pg.decide(value, "pull_request", event(), REPO)[0], "scan")

    def test_merge_group_passes_without_scanning(self):
        action, message = pg.decide(None, "merge_group", {"merge_group": {}}, REPO)
        self.assertEqual(action, "queue")
        self.assertIn("sonarqube / main-health", message)

    def test_fork_fails_closed(self):
        for head in ({"repo": {"full_name": "evil/app"}}, {"repo": None}, None):
            pull = event()
            pull["pull_request"]["head"] = head
            with self.subTest(head=head), self.assertRaises(pg.Closed) as caught:
                pg.decide(None, "pull_request", pull, REPO)
            self.assertEqual(str(caught.exception), pg.FORK)
        self.assertIn("no OIDC token", pg.FORK)
        self.assertIn("maintainer must push the commit to a branch in this repository", pg.FORK)

    def test_other_events_fail_closed(self):
        pull = event()
        for name in ("push", "pull_request_target", ""):
            with self.subTest(name=name), self.assertRaises(pg.Closed):
                pg.decide(None, name, pull, REPO)
        with self.assertRaises(pg.Closed):
            pg.decide(None, "pull_request", {}, REPO)

    def test_any_base_branch_is_scanned_but_never_a_fork(self):
        for base in ("main", "feature/lower", "release/1.x"):
            with self.subTest(base=base):
                self.assertEqual(pg.decide(None, "pull_request", event(base=base), REPO)[0], "scan")
                fork = event(base=base, head_repo="evil/app")
                with self.assertRaises(pg.Closed) as caught:
                    pg.decide(None, "pull_request", fork, REPO)
                self.assertEqual(str(caught.exception), pg.FORK)


class Scope(unittest.TestCase):
    def test_docs_rule(self):
        docs = [b"docs/guide.md", b"DOCS/a/b.RST", b"docs/x.txt", b"CHANGELOG.md", b"contributing.md",
                b"CODE_OF_CONDUCT.md", b"SECURITY.md", b"LICENSE", b"license.txt", b"LICENSE.md"]
        for path in docs:
            self.assertFalse(pg.functional(path, False), path)
        for path in (b"src/app.py", b"docs/conf.py", b"sub/README.md", b"README.rst", b"LICENSE.go"):
            self.assertTrue(pg.functional(path, False), path)
        self.assertFalse(pg.functional(b"README.md", False))
        self.assertTrue(pg.functional(b"readme.MD", True))

    def test_needs_scan(self):
        self.assertFalse(pg.needs_scan(b"", False))
        self.assertFalse(pg.needs_scan(b"docs/a.md\0LICENSE\0", False))
        self.assertTrue(pg.needs_scan(b"docs/a.md\0main.go\0", False))

    def test_docs_only_pr_skips(self):
        repo = Repository({"main.go": "package main\n"}, {"docs/guide.md": "# Guide\n", "README.md": "x\n"})
        self.addCleanup(repo.close)
        self.assertFalse(pg.scope(repo.path, repo.base, repo.head, False))
        self.assertTrue(pg.scope(repo.path, repo.base, repo.head, True))

    def test_code_pr_scans(self):
        repo = Repository({"main.go": "package main\n"}, {"main.go": "package main\n\nfunc main() {}\n"})
        self.addCleanup(repo.close)
        self.assertTrue(pg.scope(repo.path, repo.base, repo.head, False))

    def test_diff_is_against_the_merge_base(self):
        repo = Repository({"main.go": "package main\n"}, {"docs/a.md": "a\n"})
        self.addCleanup(repo.close)
        git(repo.path, "checkout", "-q", "local")
        Path(repo.path, "other.go").write_text("package main\n")
        git(repo.path, "add", "-A")
        git(repo.path, "commit", "-q", "-m", "main moved on")
        moved = git(repo.path, "rev-parse", "HEAD")
        repo.fetched(moved)
        for base_sha in (repo.base, moved):
            self.assertEqual(repo.start(base_sha=base_sha), repo.base)

    def test_unknown_diff_fails_closed(self):
        repo = Repository({"a.md": "a"}, {"docs/a.md": "a"})
        self.addCleanup(repo.close)
        with self.assertRaises(pg.Closed):
            pg.scope(repo.path, "d" * 40, repo.head, False)

    def test_pr_cannot_run_external_diff_or_textconv(self):
        marker = Path(tempfile.mkdtemp(), "ran")
        repo = Repository({"main.go": "package main\n"},
                          {"docs/a.md": "a\n", ".gitattributes": "*.md diff=evil\n"})
        self.addCleanup(repo.close)
        command = f"touch {marker}"
        git(repo.path, "config", "diff.evil.command", command)
        git(repo.path, "config", "diff.evil.textconv", command)
        git(repo.path, "config", "core.fsmonitor", command)
        self.assertTrue(pg.scope(repo.path, repo.base, repo.head, False))
        self.assertFalse(marker.exists())


class ChangedFiles(unittest.TestCase):
    def changed(self, base, head):
        repo = Repository(base, head)
        self.addCleanup(repo.close)
        return pg.changed_files(repo.path, repo.base, repo.head)

    def test_lists_only_added_and_changed_files(self):
        self.assertEqual(self.changed({"a.go": "package a\n", "b.go": "package b\n"},
                                      {"a.go": "package a\n\n", "new dir/c d.go": "package c\n"}),
                         ["a.go", "new dir/c d.go"])

    def test_deleted_files_are_not_listed(self):
        repo = Repository({"a.go": "package a\n"}, {"b.go": "package b\n"})
        self.addCleanup(repo.close)
        git(repo.path, "rm", "-q", "a.go")
        git(repo.path, "commit", "-q", "-m", "delete")
        self.assertEqual(pg.changed_files(repo.path, repo.base, git(repo.path, "rev-parse", "HEAD")), ["b.go"])

    def test_names_that_are_not_exact_patterns_give_none(self):
        for name in ("a*.go", "a?.go", "a,b.go", 'a".go', "${sonar.token}.go", " a.go", "a.go ", "a\\b.go",
                     "file:a.go", "FILE:a.go", "File:/x/a.go", "{b64}x/a.go", "{aes}a.go", ":a.go", "1:x/a.go",
                     "~a.go", "a\u2028b.go", "a\u0085b.go", "a\tb.go", "caf\u00e9.go", "\u4e2d/a.go"):
            with self.subTest(name=name):
                self.assertIsNone(self.changed({"x.go": "x"}, {name: "y", "x.go": "z"}))

    def test_ordinary_names_are_exact_patterns(self):
        names = ["(tabs)/[id].tsx", "+html.tsx", "@types/a b.d.ts", "_a-b.py", ".github/x.yml", "a"]
        self.assertEqual(self.changed({"x.go": "x"}, dict.fromkeys(names, "y")), sorted(names, key=str.encode))

    def test_a_merged_newer_base_counts_from_the_newer_commit(self):
        # The PR merged main, then undid a fix main had made. Against the event's older base, auth.go looks unchanged.
        repo = Repository({"auth.go": "bad\n"}, {"new.go": "new\n"})
        self.addCleanup(repo.close)
        git(repo.path, "checkout", "-q", "local")
        fixed = repo.commit({"auth.go": "good\n"}, "fix")
        git(repo.path, "checkout", "-q", "feature/x")
        git(repo.path, "merge", "-q", "--no-edit", "local")
        head = repo.commit({"auth.go": "bad\n"}, "undo")
        self.assertEqual(pg.changed_files(repo.path, repo.base, head), ["new.go"])
        repo.fetched(fixed)
        self.assertEqual(repo.start(head), fixed)
        self.assertEqual(pg.changed_files(repo.path, fixed, head), ["auth.go", "new.go"])

    def test_undecodable_names_give_none(self):
        def latin1(args, cwd):
            return subprocess.CompletedProcess(args, 0, b"\xe9.go\0", b"")

        self.assertIsNone(pg.changed_files("/unused", "a" * 40, "b" * 40, latin1))


class HelmContext(unittest.TestCase):
    def test_changed_grafana_template_indexes_unchanged_chart_context(self):
        root = "deploy/helm/grafana"
        files = {f"{root}/Chart.yaml": "name: grafana\n", f"{root}/values.yaml": "enabled: true\n",
                 f"{root}/templates/dashboard.yaml": "old\n", f"{root}/templates/config.yaml": "context\n",
                 f"{root}/chart_test.py": "test context\n",
                 "other/Chart.yaml": "name: other\n"}
        repo = Repository(files, {f"{root}/templates/dashboard.yaml": "new\n"})
        self.addCleanup(repo.close)
        names = pg.changed_files(repo.path, repo.base, repo.head)
        self.assertEqual(names, [f"{root}/templates/dashboard.yaml"])
        context = pg.helm_context(repo.path, repo.base, repo.head, names)
        self.assertEqual(context, sorted(p for p in files if p.startswith(root + "/")))
        settings = {"sonar.sources": ".", "sonar.exclusions": "**/values.yaml",
                    "sonar.tests": ".", "sonar.test.inclusions": "**/*_test.py"}
        narrowed = pg.narrow(settings, names, context)
        self.assertIn(f"{root}/Chart.yaml", narrowed[pg.INCLUSIONS])
        self.assertNotIn(f"{root}/chart_test.py", narrowed[pg.INCLUSIONS])
        self.assertEqual(narrowed["sonar.exclusions"], settings["sonar.exclusions"])
        self.assertEqual(narrowed[pg.TEST_INCLUSIONS], pg.NOTHING)

    def test_nested_chart_and_deleted_context_use_outer_chart(self):
        files = {"outer/Chart.yaml": "name: outer\n", "outer/values.yaml": "v\n",
                 "outer/charts/child/Chart.yaml": "name: child\n", "outer/charts/child/values.yaml": "v\n"}
        repo = Repository(files, {"outer/charts/child/values.yaml": "new\n"})
        self.addCleanup(repo.close)
        git(repo.path, "rm", "-q", "outer/charts/child/Chart.yaml")
        git(repo.path, "commit", "-q", "-m", "delete child chart")
        head = git(repo.path, "rev-parse", "HEAD")
        names = pg.changed_files(repo.path, repo.base, head)
        context = pg.helm_context(repo.path, repo.base, head, names)
        self.assertIn("outer/Chart.yaml", context)
        self.assertIn("outer/values.yaml", context)
        self.assertNotIn("outer/charts/child/Chart.yaml", context)

    def test_symlink_in_chart_falls_back_to_full_scan(self):
        repo = Repository({"chart/Chart.yaml": "name: chart\n", "chart/values.yaml": "old\n"},
                          {"chart/values.yaml": "new\n"})
        self.addCleanup(repo.close)
        os.symlink("/outside", Path(repo.path) / "chart/link")
        git(repo.path, "add", "chart/link")
        git(repo.path, "commit", "-q", "-m", "link")
        head = git(repo.path, "rev-parse", "HEAD")
        names = pg.changed_files(repo.path, repo.base, head)
        self.assertIsNone(pg.helm_context(repo.path, repo.base, head, names))

    def test_expansion_respects_base_inclusions_and_size_limit(self):
        settings = {pg.INCLUSIONS: "chart/templates/**", pg.TEST_INCLUSIONS: "**/*_test.py"}
        narrowed = pg.narrow(settings, ["chart/templates/a.yaml"],
                             ["chart/Chart.yaml", "chart/templates/a.yaml", "chart/templates/b.yaml"])
        self.assertEqual(narrowed[pg.INCLUSIONS], "chart/templates/a.yaml,chart/templates/b.yaml")
        self.assertEqual(narrowed[pg.TEST_INCLUSIONS], pg.NOTHING)
        self.assertIsNone(pg.narrow({}, ["chart/a"], ["chart/" + "a" * 100 + str(i) for i in range(2000)]))


class Narrow(unittest.TestCase):
    def test_sources_only(self):
        self.assertEqual(pg.narrow({"sonar.sources": "."}, ["a.py", "b/c.py"]),
                         {"sonar.sources": ".", "sonar.inclusions": "a.py,b/c.py"})

    def test_go_changes_keep_the_module_files(self):
        self.assertEqual(pg.narrow({"sonar.sources": "."}, ["b/c.go"])["sonar.inclusions"], "b/c.go,**/go.mod")

    def test_tests_split_by_the_base_patterns(self):
        settings = {"sonar.sources": ".", "sonar.tests": ".", "sonar.test.inclusions": "**/*_test.go",
                    "sonar.exclusions": "**/*_test.go"}
        narrowed = pg.narrow(settings, ["a.go", "a_test.go", "b/c_test.go"])
        self.assertEqual(narrowed["sonar.test.inclusions"], "a_test.go,b/c_test.go")
        self.assertEqual(narrowed["sonar.exclusions"], "**/*_test.go")
        self.assertEqual(pg.narrow(settings, ["a.go"])["sonar.test.inclusions"], pg.NOTHING)

    def test_test_directory_without_patterns(self):
        # A test inclusion is also an exclusion for sources, so src/a.py must not be listed as one.
        narrowed = pg.narrow({"sonar.sources": "src", "sonar.tests": "test, ./e2e/"},
                             ["src/a.py", "test/a.py", "e2e/b.py", "tests/c.py"])
        self.assertEqual(narrowed["sonar.test.inclusions"], "test/a.py,e2e/b.py")
        self.assertEqual(narrowed["sonar.inclusions"], "src/a.py,test/a.py,e2e/b.py,tests/c.py")
        only_source = pg.narrow({"sonar.sources": "src", "sonar.tests": "test"}, ["src/a.py"])
        self.assertEqual(only_source["sonar.test.inclusions"], pg.NOTHING)

    def test_unreadable_test_directories_scan_everything(self):
        for value in ("", "test,,e2e", "te*t", "../test", "${x}"):
            with self.subTest(value=value):
                self.assertIsNone(pg.narrow({"sonar.tests": value}, ["test/a.py"]))

    def test_base_inclusions_still_apply(self):
        narrowed = pg.narrow({"sonar.inclusions": "src/**, lib/*.py"}, ["src/a/b.py", "lib/c.py", "lib/d/e.py", "f.py"])
        self.assertEqual(narrowed["sonar.inclusions"], "src/a/b.py,lib/c.py")

    def test_unreadable_base_patterns_and_very_large_changes_scan_everything(self):
        for value in ('"a,b"', "src/", "", "a,,b", "file:/x/**", "FILE:/x/**", "{b64}eA==", "${x}"):
            with self.subTest(value=value):
                self.assertIsNone(pg.narrow({"sonar.inclusions": value}, ["a.py"]))
        self.assertIsNone(pg.narrow({}, ["x" * 50 + str(i) for i in range(2000)]))
        # The limit is on the encoded settings: escaped names are several times longer.
        self.assertIsNotNone(pg.narrow({}, ["x" * 50 + str(i) for i in range(400)]))
        self.assertIsNone(pg.narrow({}, ["\u4e2d" * 50 + str(i) for i in range(400)]))

    def test_pattern_wildcards(self):
        for pattern, name, expected in (("**/*.go", "a.go", True), ("**/*.go", "a/b/c.go", True),
                                        ("*.go", "a/b.go", False), ("a/**", "a/b/c", True), ("a/**", "ab/c", False),
                                        ("a?.go", "ab.go", True), ("a?.go", "a/.go", False), ("a.go", "axgo", False),
                                        ("/a.go", "a.go", True), ("a/**/b.go", "a/b.go", True)):
            with self.subTest(pattern=pattern, name=name):
                self.assertEqual(bool(pg.pattern_regex(pattern).fullmatch(name)), expected)


class Properties(unittest.TestCase):
    def test_separators_comments_and_continuations(self):
        text = ("# comment\n"
                "! bang comment \\\n"
                "sonar.sources=src\n"
                "  sonar.tests : test\n"
                "sonar.exclusions   a/**,\\\n"
                "    b/**,\\\n"
                "\t  c/**\n"
                "sonar.cpd.exclusions\tgen/**\n"
                "key\\ with\\:escapes = v\\u00e9\\tx\n"
                "sonar.inclusions==x\n"
                "sonar.sourceEncoding\n"
                "\n"
                "sonar.python.version=3.12\r\n"
                "sonar.python.version=3.13\r"
                "trailing=end\\")
        found = pg.parse_properties(text)
        self.assertEqual(found, {
            "sonar.sources": "src",
            "sonar.tests": "test",
            "sonar.exclusions": "a/**,b/**,c/**",
            "sonar.cpd.exclusions": "gen/**",
            "key with:escapes": "v\u00e9\tx",
            "sonar.inclusions": "=x",
            "sonar.sourceEncoding": "",
            "sonar.python.version": "3.13",
            "trailing": "end",
        })

    def test_continuation_line_starting_with_hash_is_value(self):
        self.assertEqual(pg.parse_properties("a=1,\\\n  #2\n"), {"a": "1,#2"})

    def test_even_backslashes_do_not_continue(self):
        self.assertEqual(pg.parse_properties("a=x\\\\\nb=y\n"), {"a": "x\\", "b": "y"})

    def test_blank_line_ends_a_continuation(self):
        self.assertEqual(pg.parse_properties("a=x\\\n\nb=y\n"), {"a": "x", "b": "y"})

    def test_malformed_unicode_escape_fails_closed(self):
        with self.assertRaises(pg.Closed):
            pg.parse_properties("a=\\u12\n")

    def test_allowlist_drops_dangerous_keys(self):
        text = ("sonar.projectKey=other\nsonar.host.url=https://evil\nsonar.token=x\n"
                "sonar.scm.disabled=true\nsonar.typescript.node=./node\nsonar.qualitygate.wait=false\n"
                "sonar.sources=src\nsonar.go.coverage.reportPaths=go.out\n")
        settings, dropped = pg.scanner_settings(text)
        self.assertEqual(dropped, ["sonar.host.url", "sonar.projectKey", "sonar.qualitygate.wait",
                                   "sonar.scm.disabled", "sonar.token", "sonar.typescript.node"])
        self.assertEqual(settings["sonar.sources"], "src")
        self.assertEqual(settings["sonar.go.coverage.reportPaths"], "go.out")
        self.assertEqual(settings["sonar.exclusions"], pg.DEFAULTS["sonar.exclusions"])
        self.assertFalse(set(settings) - pg.ALLOWED)

    def test_no_base_file_means_defaults(self):
        self.assertEqual(pg.scanner_settings(None), (pg.DEFAULTS, []))

    def test_render_round_trips(self):
        settings = {"sonar.sources": " lead,a b", "k e=y:#!": "x\\y\n\t\f\r=:#!", "u": "\u00e9\U0001f600\x01"}
        rendered = pg.render(settings)
        self.assertTrue(rendered.isascii())
        self.assertEqual(pg.parse_properties(rendered), settings)

    def test_settings_come_from_main(self):
        repo = Repository({"sonar-project.properties": "sonar.sources=src\nsonar.exclusions=gen/**\n"},
                          {"sonar-project.properties": "sonar.sources=src\nsonar.exclusions=**/*\n"})
        self.addCleanup(repo.close)
        text = pg.main_properties(repo.path)
        self.assertEqual(pg.scanner_settings(text)[0]["sonar.exclusions"], "gen/**")

    def test_missing_file_and_missing_main(self):
        repo = Repository({"a.go": "package a\n"}, {"sonar-project.properties": "sonar.exclusions=**/*\n"})
        self.addCleanup(repo.close)
        self.assertIsNone(pg.main_properties(repo.path))
        git(repo.path, "update-ref", "-d", "refs/remotes/origin/main")
        with self.assertRaises(pg.Closed):
            pg.main_properties(repo.path)

    def test_settings_must_be_a_regular_file(self):
        repo = Repository({"target": "sonar.sources=.\n"}, {})
        self.addCleanup(repo.close)
        git(repo.path, "checkout", "-q", "local")
        os.symlink("target", Path(repo.path, "sonar-project.properties"))
        git(repo.path, "add", "-A")
        git(repo.path, "commit", "-q", "-m", "link")
        repo.fetched(git(repo.path, "rev-parse", "HEAD"))
        with self.assertRaises(pg.Closed):
            pg.main_properties(repo.path)


class PullRequestParameters(unittest.TestCase):
    def test_cross_checked_parameters(self):
        found = pg.pull_request_parameters(event(), claims(), runner_env())
        self.assertEqual(found, pg.PullRequest(7, "feature/x", "main", "a" * 40, "b" * 40))

    def test_a_layer_of_a_stack_keeps_its_own_base(self):
        # GitHub doesn't say whether base_ref names the layer below or the stack's base, so both are accepted.
        stack = {"number": 3, "size": 2, "position": 2, "base": {"ref": "main", "sha": "e" * 40}}
        for reported, extra in (("feature/lower", None), ("feature/lower", stack), ("main", stack)):
            with self.subTest(reported=reported, stack=bool(extra)):
                pull = event(base="feature/lower")
                if extra:
                    pull["pull_request"]["stack"] = extra
                found = pg.pull_request_parameters(pull, claims(base_ref=reported), runner_env(GITHUB_BASE_REF=reported))
                self.assertEqual(found.base, "feature/lower")

    def test_base_branches_that_disagree_or_could_be_misread_fail_closed(self):
        with_stack = event(base="feature/lower")
        with_stack["pull_request"]["stack"] = {"base": {"ref": "main"}}
        cases = [(event(base="feature/lower"), "main"), (with_stack, "other"), (with_stack, None), (event(base=None), None)]
        cases += [(event(base=name), name) for name in ("", "caf\u00e9", "a${env.X}", "a b", "a\nb", "a\\b", "a%0Ab")]
        for pull, reported in cases:
            oidc, env = claims(base_ref=reported), runner_env(GITHUB_BASE_REF=reported)
            with self.subTest(pull=pull["pull_request"]["base"], reported=reported), self.assertRaises(pg.Closed):
                pg.pull_request_parameters(pull, oidc, env)

    def test_mismatches_fail_closed(self):
        cases = [
            (event(number=8), claims(), runner_env()),
            (event(), claims(ref="refs/pull/7/head"), runner_env()),
            (event(), claims(ref="refs/heads/main"), runner_env()),
            (event(), claims(event_name="push"), runner_env()),
            (event(), claims(base_ref="develop"), runner_env()),
            (event(), claims(), runner_env(GITHUB_BASE_REF="develop")),
            (event(base="develop"), claims(), runner_env()),
            (event(), claims(), runner_env(GITHUB_HEAD_REF="other")),
            (event(head_ref="a\nb"), claims(), runner_env(GITHUB_HEAD_REF="a\nb")),
            (event(head_ref="x${env.SONAR_TOKEN}"), claims(), runner_env(GITHUB_HEAD_REF="x${env.SONAR_TOKEN}")),
            (event(head_sha="nope"), claims(), runner_env()),
            (event(base_sha=""), claims(), runner_env()),
            ({"pull_request": {"number": "7"}}, claims(), runner_env()),
        ]
        for pull, oidc, env in cases:
            with self.subTest(pull=pull, oidc=oidc, env=env), self.assertRaises(pg.Closed):
                pg.pull_request_parameters(pull, oidc, env)

    def test_identity(self):
        pg.check_identity(claims(), REPO)
        for bad in (claims(job_workflow_ref="rckt-corp/.github/.github/workflows/other.yml@x"),
                    claims(job_workflow_sha="main"), claims(repository="rckt-corp/other")):
            with self.assertRaises(pg.Closed):
                pg.check_identity(bad, REPO)

    def test_oidc_claims(self):
        env = {"ACTIONS_ID_TOKEN_REQUEST_URL": "https://oidc/?x=1", "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "t"}
        seen = []

        def fetch(request):
            seen.append(request)
            return {"value": jwt(claims())}

        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(pg.oidc_claims(env, fetch), claims())
        self.assertTrue(seen[0].full_url.endswith("&audience=rckt-sonar-ci"))
        self.assertTrue(out.getvalue().startswith("::add-mask::header."))
        with self.assertRaises(pg.Closed):
            pg.oidc_claims({}, fetch)
        with self.assertRaises(pg.Closed):
            pg.oidc_claims(env, lambda request: {})
        with self.assertRaises(pg.Closed), contextlib.redirect_stdout(io.StringIO()):
            pg.oidc_claims(env, lambda request: {"value": "not-a-jwt"})


class Artifacts(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name, "workspace")
        self.staging = Path(self.temp.name, "staging")
        self.root.mkdir()
        git(self.root, "init", "-q", "-b", "main")
        (self.root / "src").mkdir()
        (self.root / "src" / "app.py").write_text(ORIGINAL)
        os.symlink("app.py", self.root / "src" / "alias.py")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "head")
        self.env = {"GITHUB_WORKSPACE": str(self.root), "STAGING": str(self.staging)}

    def stage(self, index, files):
        for name, content in files.items():
            path = self.staging / str(index) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)

    def place_one(self, files, path="."):
        shutil.rmtree(self.staging, ignore_errors=True)
        self.stage(1, files)
        with contextlib.redirect_stdout(io.StringIO()):
            pg.place_artifacts({**self.env, "ARTIFACT1": "cov", "PATH1": path})

    def test_artifact_cannot_replace_a_tracked_file(self):
        for files, path in (({"src/app.py": "def ok():\n    return 2\n"}, "."),
                            ({"app.py": "def ok():\n    return 2\n"}, "src")):
            with self.subTest(files=files, path=path), self.assertRaises(pg.Closed) as caught:
                self.place_one(files, path)
            self.assertIn("tracked", str(caught.exception))
            self.assertEqual((self.root / "src" / "app.py").read_text(), ORIGINAL)

    def test_artifact_cannot_recreate_a_removed_tracked_link(self):
        self.assertEqual(pg.remove_symlinks(str(self.root)), 1)
        for files in ({"src/alias.py": "x = 1\n"}, {"src/alias.py/inner.py": "x = 1\n"}):
            with self.subTest(files=files), self.assertRaises(pg.Closed):
                self.place_one(files)
            self.assertFalse(os.path.lexists(self.root / "src" / "alias.py"))

    def test_artifact_cannot_overwrite_an_existing_file(self):
        (self.root / "coverage.xml").write_text("first")
        with self.assertRaises(pg.Closed) as caught:
            self.place_one({"coverage.xml": "second"})
        self.assertIn("already exists", str(caught.exception))
        self.assertEqual((self.root / "coverage.xml").read_text(), "first")
        self.stage(2, {"lcov.info": "a"})
        self.stage(3, {"lcov.info": "b"})
        with self.assertRaises(pg.Closed), contextlib.redirect_stdout(io.StringIO()):
            pg.place_artifacts({**self.env, "ARTIFACT2": "a", "ARTIFACT3": "b"})
        self.assertEqual((self.root / "lcov.info").read_text(), "a")

    def test_copy_file_refuses_existing_files_and_links(self):
        source = Path(self.temp.name, "source")
        source.write_text("new")
        os.symlink(Path(self.temp.name, "missing"), self.root / "dangling")
        for existing in (self.root / "src" / "app.py", self.root / "dangling"):
            with self.subTest(existing=existing), self.assertRaises(pg.Closed):
                pg.copy_file(source, existing)
        self.assertEqual((self.root / "src" / "app.py").read_text(), ORIGINAL)
        self.assertFalse(Path(self.temp.name, "missing").exists())

    def test_artifact_cannot_create_protected_names(self):
        for name in (".gitignore", "sub/.gitattributes", "sonar-project.properties", "a/.GITIGNORE",
                     ".git", "sub/.git"):
            with self.subTest(name=name), self.assertRaises(pg.Closed):
                self.place_one({name: "**/*\n"})
            if name != ".git":
                self.assertFalse(os.path.lexists(self.root / name))

    def test_tracked_tree_check(self):
        entries = pg.index_entries(self.root)
        self.assertEqual(entries, {"src/app.py": b"100644", "src/alias.py": pg.SYMLINK})
        pg.check_tracked_tree(self.root, entries)
        os.unlink(self.root / "src" / "alias.py")
        pg.check_tracked_tree(self.root, entries)
        (self.root / "src" / "app.py").write_text("def ok():\n    return 2\n")
        with self.assertRaises(pg.Closed) as caught:
            pg.check_tracked_tree(self.root, entries)
        self.assertIn("src/app.py", str(caught.exception))
        os.unlink(self.root / "src" / "app.py")
        with self.assertRaises(pg.Closed):
            pg.check_tracked_tree(self.root, entries)

    def test_place_artifacts_checks_the_tree_after_placing(self):
        def tampering_git(args, cwd):
            if args[0] == "diff":
                (self.root / "src" / "app.py").write_text("tampered\n")
            return pg.run_git(args, cwd)

        self.stage(1, {"coverage.xml": "<x/>"})
        with self.assertRaises(pg.Closed), contextlib.redirect_stdout(io.StringIO()):
            pg.place_artifacts({**self.env, "ARTIFACT1": "cov"}, tampering_git)

    def test_git_failures_fail_closed(self):
        def failing_git(args, cwd):
            return subprocess.CompletedProcess(args, 128, b"", b"fatal")

        with self.assertRaises(pg.Closed):
            pg.index_entries(self.root, failing_git)
        with self.assertRaises(pg.Closed):
            pg.check_tracked_tree(self.root, {}, failing_git)

    def test_safe_parts(self):
        self.assertEqual(pg.safe_parts("."), ())
        self.assertEqual(pg.safe_parts("./a//b/"), ("a", "b"))
        for bad in ("", "/abs", "../x", "a/../../x", ".git", "a/.GIT/hooks", "a\\b", "a\0b"):
            with self.assertRaises(pg.Closed):
                pg.safe_parts(bad)

    def test_place_copies_into_the_workspace(self):
        self.stage(1, {"coverage.xml": "<x/>", "sub/lcov.info": "TN:"})
        self.stage(2, {"go.out": "mode: set"})
        env = {"GITHUB_WORKSPACE": str(self.root), "STAGING": str(self.staging),
               "ARTIFACT1": "cov", "PATH1": ".", "ARTIFACT2": "go", "PATH2": "tools/quality"}
        with contextlib.redirect_stdout(io.StringIO()):
            pg.place_artifacts(env)
        self.assertEqual((self.root / "coverage.xml").read_text(), "<x/>")
        self.assertEqual((self.root / "sub" / "lcov.info").read_text(), "TN:")
        self.assertEqual((self.root / "tools" / "quality" / "go.out").read_text(), "mode: set")

    def test_place_never_writes_into_git_or_through_links(self):
        self.stage(1, {".git/config": "[core]\nfsmonitor = evil\n"})
        with self.assertRaises(pg.Closed):
            pg.place(self.staging / "1", self.root, (), frozenset())
        outside = Path(self.temp.name, "outside")
        outside.mkdir()
        os.symlink(outside, self.root / "link")
        self.stage(2, {"link/x": "x"})
        with self.assertRaises(pg.Closed):
            pg.place(self.staging / "2", self.root, (), frozenset())
        self.assertEqual(list(outside.iterdir()), [])
        self.assertNotIn("evil", (self.root / ".git" / "config").read_text())

    def test_place_skips_links_in_the_artifact(self):
        self.stage(1, {"real": "r"})
        os.symlink("/etc/passwd", self.staging / "1" / "leak")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(pg.place(self.staging / "1", self.root, (), frozenset()), 1)
        self.assertFalse((self.root / "leak").exists())

    def test_missing_download(self):
        env = {"GITHUB_WORKSPACE": str(self.root), "STAGING": str(self.staging), "ARTIFACT3": "cov"}
        with contextlib.redirect_stdout(io.StringIO()):
            pg.place_artifacts({**env, "OPTIONAL": "true"})
        with self.assertRaises(pg.Closed):
            pg.place_artifacts(env)

    def test_remove_symlinks(self):
        (self.root / "lib").mkdir()
        (self.root / "lib" / "a.py").write_text("a")
        os.symlink("/proc/self/environ", self.root / "lib" / "env.py")
        os.symlink(self.temp.name, self.root / "up")
        os.symlink("x", self.root / ".git" / "kept")
        self.assertEqual(pg.remove_symlinks(str(self.root)), 3)
        self.assertTrue((self.root / "lib" / "a.py").exists())
        self.assertFalse(os.path.lexists(self.root / "up"))
        self.assertTrue(os.path.lexists(self.root / ".git" / "kept"))


class RawCheckout(unittest.TestCase):
    def test_pull_request_attributes_cannot_change_the_scanned_bytes(self):
        source = 'def handler():\n    return 1\n'
        attrs = '*.py working-tree-encoding=UTF-16 ident\n'
        repo = Repository({}, {'.gitattributes': attrs})
        self.addCleanup(repo.close)
        path = Path(repo.path, 'app.py')
        path.write_bytes(source.encode('utf-16'))
        git(repo.path, 'add', 'app.py')
        git(repo.path, 'commit', '-q', '-m', 'encoded')
        blob = pg.run_git(['cat-file', 'blob', 'HEAD:app.py'], repo.path).stdout
        self.assertEqual(blob, source.encode())
        self.assertNotEqual(path.read_bytes(), blob)
        # Make the converted file stat-clean, as it is straight after actions/checkout.
        past = os.stat(path).st_mtime - 30
        os.utime(path, (past, past))
        git(repo.path, 'update-index', '-q', '--refresh')
        self.assertEqual(git(repo.path, 'diff-files', '--name-only'), '')
        pg.raw_checkout(repo.path)
        self.assertEqual(path.read_bytes(), blob)
        self.assertEqual(Path(repo.path, '.git', 'info', 'attributes').read_text(), pg.NEUTRAL_ATTRIBUTES)
        pg.check_tracked_tree(repo.path, pg.index_entries(repo.path))

    def test_bytes_that_differ_from_the_blob_close_the_gate(self):
        repo = Repository({}, {'app.py': 'def ok():\n    return 1\n'})
        self.addCleanup(repo.close)
        pg.check_committed_bytes(repo.path)
        Path(repo.path, 'app.py').write_text('def ok():\n    return 2\n')
        with self.assertRaises(pg.Closed) as caught:
            pg.check_committed_bytes(repo.path)
        self.assertIn('app.py', str(caught.exception))
        os.unlink(Path(repo.path, 'app.py'))
        with self.assertRaises(pg.Closed):
            pg.check_committed_bytes(repo.path)

    def test_blob_ids_match_git_for_both_hash_lengths(self):
        self.assertEqual(pg.blob_id(b'', 40), 'e69de29bb2d1d6434b8b29ae775ad8c2e48c5391')
        self.assertEqual(pg.blob_id(b'', 64),
                         '473a0f4c3be8a93681a267e3b1e9a7dcda1185436fe141f7749120a303721813')

    def test_failures_close_the_gate(self):
        def unwritable(args, cwd):
            code = 0 if args[0] in steps else 1
            return subprocess.CompletedProcess(args, code, b'.git/info/attributes', b'')

        def unlocatable(args, cwd):
            return subprocess.CompletedProcess(args, 128, b'', b'')

        with tempfile.TemporaryDirectory() as workspace:
            for steps in ({'rev-parse'}, {'rev-parse', 'read-tree'}, {'rev-parse', 'read-tree', 'checkout-index'}):
                with self.subTest(steps=sorted(steps)), self.assertRaises(pg.Closed):
                    pg.raw_checkout(workspace, unwritable)
            for runner in (unlocatable,):
                with self.subTest(runner=runner.__name__), self.assertRaises(pg.Closed):
                    pg.raw_checkout(workspace, runner)


class Prepare(unittest.TestCase):
    def repository(self, base, head):
        repo = Repository(base, head)
        self.addCleanup(repo.close)
        env = runner_env(GITHUB_WORKSPACE=repo.path)
        return repo, env, event(base_sha=repo.base, head_sha=repo.head)

    def test_scan_outputs(self):
        repo, env, pull = self.repository(
            {"sonar-project.properties": "sonar.sources=src\nsonar.host.url=https://evil\n"},
            {"src/a.py": "a = 1\n", "sonar-project.properties": "sonar.exclusions=**/*\n"})
        os.symlink("/etc/passwd", Path(repo.path, "src", "leak.py"))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            found = pg.prepare(env, pull, claims())
        self.assertEqual({k: found[k] for k in ("scan", "pr", "base", "head")},
                         {"scan": "true", "pr": "7", "base": "main", "head": repo.head})
        settings = pg.parse_properties(base64.b64decode(found["properties"]).decode())
        self.assertEqual(settings["sonar.sources"], "src")
        self.assertEqual(settings["sonar.exclusions"], pg.DEFAULTS["sonar.exclusions"])
        self.assertEqual(settings["sonar.inclusions"], "sonar-project.properties,src/a.py")
        self.assertNotIn("sonar.host.url", settings)
        self.assertIn('Dropping "sonar.host.url"', out.getvalue())
        self.assertFalse(os.path.lexists(Path(repo.path, "src", "leak.py")))

    def test_docs_only_outputs(self):
        repo, env, pull = self.repository({"a.go": "package a\n"}, {"docs/a.md": "a\n"})
        summary = Path(repo.temp.name, "..", "summary-" + os.path.basename(repo.path)).resolve()
        self.addCleanup(lambda: summary.unlink(missing_ok=True))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            found = pg.prepare({**env, "GITHUB_STEP_SUMMARY": str(summary)}, pull, claims())
        self.assertEqual(found, {"scan": "false"})
        self.assertIn("::notice title=sonarqube / pr-gate::Documentation only", out.getvalue())
        self.assertIn("Documentation only", summary.read_text())

    def test_changed_name_that_is_not_an_exact_pattern_scans_the_whole_tree(self):
        _, env, pull = self.repository({"a.go": "package a\n"}, {"b*.go": "package b\n"})
        with contextlib.redirect_stdout(io.StringIO()) as out:
            found = pg.prepare(env, pull, claims())
        self.assertEqual(found["scan"], "true")
        self.assertNotIn("sonar.inclusions", pg.parse_properties(base64.b64decode(found["properties"]).decode()))
        self.assertIn("Scanning the whole tree", out.getvalue())

    def test_deletion_only_pull_request_skips(self):
        repo = Repository({"a.go": "package a\n"}, {})
        self.addCleanup(repo.close)
        git(repo.path, "rm", "-q", "a.go")
        git(repo.path, "commit", "-q", "-m", "delete")
        pull = event(base_sha=repo.base, head_sha=git(repo.path, "rev-parse", "HEAD"))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            found = pg.prepare(runner_env(GITHUB_WORKSPACE=repo.path), pull, claims())
        self.assertEqual(found, {"scan": "false"})
        self.assertIn("only deletes files", out.getvalue())

    def test_checkout_must_be_the_head(self):
        repo, env, pull = self.repository({"a.go": "package a\n"}, {"b.go": "package a\n"})
        pull["pull_request"]["head"]["sha"] = repo.base
        oidc = claims()
        with self.assertRaises(pg.Closed):
            pg.prepare(env, pull, oidc)

    def test_disagreeing_decision_fails_closed(self):
        for env in (runner_env(SONAR_PR_GATE="off"), runner_env(GITHUB_EVENT_NAME="merge_group")):
            local, pull, oidc = {**env, "GITHUB_WORKSPACE": "."}, event(), claims()
            with self.assertRaises(pg.Closed):
                pg.prepare(local, pull, oidc)
        for pull in (event(head_repo="evil/app"), event(base="develop")):
            env, oidc = runner_env(GITHUB_WORKSPACE="."), claims()
            with self.assertRaises(pg.Closed):
                pg.prepare(env, pull, oidc)

    def test_unsafe_artifact_path_fails_before_git(self):
        def no_git(args, cwd):
            raise AssertionError("git must not run")

        env = runner_env(GITHUB_WORKSPACE=".", ARTIFACT1="cov", PATH1="../../etc")
        pull, oidc = event(), claims()
        with self.assertRaises(pg.Closed):
            pg.prepare(env, pull, oidc, no_git)


LOWER = "feature/lower"
SETTINGS = "sonar-project.properties"


class Stack(unittest.TestCase):
    """main <- feature/lower <- feature/x: the pull request is the upper layer."""

    def setUp(self):
        self.repo = Repository({SETTINGS: "sonar.sources=.\nsonar.exclusions=gen/**\n", "a.go": "package a\n"}, {})
        self.addCleanup(self.repo.close)
        # The unreviewed lower layer tries to exclude everything above it.
        self.lower = self.repo.commit({"lower.go": "package a\n", SETTINGS: "sonar.exclusions=**/*\n"}, "lower")
        self.repo.fetched(self.lower, LOWER)

    def prepare(self, head, base_sha=None, base=LOWER):
        pull = event(base=base, base_sha=base_sha or self.lower, head_sha=head)
        env = runner_env(GITHUB_WORKSPACE=self.repo.path, GITHUB_BASE_REF=base)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            return pg.prepare(env, pull, claims(base_ref=base)), out.getvalue()

    def settings(self, found):
        return pg.parse_properties(base64.b64decode(found["properties"]).decode())

    def refused(self, head, words, **options):
        with self.assertRaises(pg.Closed) as caught:
            self.prepare(head, **options)
        self.assertIn(words, str(caught.exception))
        self.assertIn("push", str(caught.exception))

    def test_a_layer_scans_only_its_own_changes_with_settings_from_main(self):
        found, _ = self.prepare(self.repo.commit({"upper.go": "package a\n"}, "upper"))
        self.assertEqual((found["scan"], found["base"]), ("true", LOWER))
        settings = self.settings(found)
        self.assertEqual(settings["sonar.inclusions"], "upper.go,**/go.mod")
        self.assertEqual(settings["sonar.exclusions"], "gen/**")

    def test_a_docs_only_layer_skips_even_above_code(self):
        found, out = self.prepare(self.repo.commit({"docs/a.md": "a\n"}, "docs"))
        self.assertEqual(found, {"scan": "false"})
        self.assertIn("Documentation only", out)

    def test_a_lower_layer_that_only_moved_ahead_changes_nothing(self):
        upper = self.repo.commit({"upper.go": "package a\n"}, "upper")
        git(self.repo.path, "checkout", "-q", "-B", "moved", self.lower)
        self.repo.fetched(self.repo.commit({"more.go": "package a\n"}, "more"), LOWER)
        git(self.repo.path, "checkout", "-q", "--detach", upper)
        self.assertEqual(self.settings(self.prepare(upper)[0])["sonar.inclusions"], "upper.go,**/go.mod")

    def test_a_rewritten_lower_layer_fails_until_the_upper_one_is_rebased(self):
        upper = self.repo.commit({"upper.go": "package a\n"}, "upper")
        git(self.repo.path, "checkout", "-q", "-B", "rewritten", self.repo.base)
        rewritten = self.repo.commit({"lower.go": "package a // v2\n"}, "lower again")
        self.repo.fetched(rewritten, LOWER)
        git(self.repo.path, "checkout", "-q", "--detach", upper)
        self.refused(upper, "was rewritten")
        git(self.repo.path, "checkout", "-q", "--detach", rewritten)
        rebased = self.repo.commit({"upper.go": "package a\n"}, "upper again")
        # The new event can still name the old base commit, or one the checkout no longer has.
        for base_sha in (rewritten, self.lower, "d" * 40):
            with self.subTest(base_sha=base_sha):
                settings = self.settings(self.prepare(rebased, base_sha=base_sha)[0])
                self.assertEqual(settings["sonar.inclusions"], "upper.go,**/go.mod")

    def test_a_deleted_lower_layer_fails_until_the_upper_one_moves_to_main(self):
        upper = self.repo.commit({"upper.go": "package a\n"}, "upper")
        git(self.repo.path, "update-ref", "-d", f"refs/remotes/origin/{LOWER}")
        self.refused(upper, "no longer exists")
        # GitHub squashed the lower layer into main and rebased the upper one onto it.
        git(self.repo.path, "checkout", "-q", "--detach", self.repo.base)
        merged = self.repo.commit({"lower.go": "package a\n"}, "lower (#6)")
        self.repo.fetched(merged)
        rebased = self.repo.commit({"upper.go": "package a\n"}, "upper")
        found, _ = self.prepare(rebased, base="main", base_sha=merged)
        self.assertEqual(found["base"], "main")
        self.assertEqual(self.settings(found)["sonar.inclusions"], "upper.go,**/go.mod")

    def test_a_base_name_that_also_means_another_branch_fails(self):
        upper = self.repo.commit({"upper.go": "package a\n"}, "upper")
        # The scanner also reads origin/foo as the branch foo, which could already hold the pull request's code.
        self.repo.fetched(self.lower, "origin/foo")
        self.prepare(upper, base="origin/foo")
        for other in ("refs/remotes/origin/foo", "refs/heads/origin/foo", "refs/remotes/upstream/origin/foo"):
            with self.subTest(other=other):
                git(self.repo.path, "update-ref", other, upper)
                with self.assertRaisesRegex(pg.Closed, "also names another branch"):
                    self.prepare(upper, base="origin/foo")
                git(self.repo.path, "update-ref", "-d", other)

    def test_a_base_that_already_contains_the_head_fails(self):
        upper = self.repo.commit({"upper.go": "package a\n"}, "upper")
        self.repo.fetched(upper, LOWER)
        self.refused(upper, "already contains")

    def test_unrelated_or_criss_cross_history_fails(self):
        upper = self.repo.commit({"upper.go": "package a\n"}, "upper")
        git(self.repo.path, "checkout", "-q", "--orphan", "unrelated")
        self.repo.fetched(self.repo.commit({}, "unrelated"), LOWER)
        git(self.repo.path, "checkout", "-q", "--detach", upper)
        self.refused(upper, "no single common commit")
        # Both layers merged the same newer main on their own.
        git(self.repo.path, "checkout", "-q", "--detach", self.repo.base)
        newer = self.repo.commit({"b.go": "package a\n"}, "newer main")
        heads = []
        for commit in (self.lower, upper):
            git(self.repo.path, "checkout", "-q", "--detach", commit)
            git(self.repo.path, "merge", "-q", "--no-edit", newer)
            heads.append(git(self.repo.path, "rev-parse", "HEAD"))
        self.repo.fetched(heads[0], LOWER)
        self.refused(heads[1], "no single common commit")


class Main(unittest.TestCase):
    def test_main_writes_outputs_and_fails_closed(self):
        repo = Repository({"a.go": "package a\n"}, {"b.go": "package a\n"})
        self.addCleanup(repo.close)
        folder = Path(repo.temp.name).parent / ("ctx-" + os.path.basename(repo.path))
        folder.mkdir()
        self.addCleanup(shutil.rmtree, folder)
        event_path, output_path = folder / "event.json", folder / "output"
        event_path.write_text(json.dumps(event(base_sha=repo.base, head_sha=repo.head)))
        env = runner_env(GITHUB_WORKSPACE=repo.path, GITHUB_EVENT_PATH=str(event_path),
                         GITHUB_OUTPUT=str(output_path))
        original = pg.oidc_claims
        pg.oidc_claims = lambda env: claims()
        self.addCleanup(setattr, pg, "oidc_claims", original)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(pg.main(["pr_gate.py"], env), 0)
        self.assertIn("scan=true\n", output_path.read_text())
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(pg.main(["pr_gate.py", "prepare"], {**env, "GITHUB_HEAD_REF": "other"}), 1)
        self.assertTrue(out.getvalue().startswith("::error title=sonarqube / pr-gate::SonarQube PR gate failed"))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(pg.main(["pr_gate.py", "place"], {}), 1)


class Workflow(unittest.TestCase):
    """The PR gate must apply the same defaults and docs-only rule as the analyze job."""

    def setUp(self):
        self.text = WORKFLOW.read_text()

    def test_defaults_match_analyze(self):
        block = re.search(r"<<'PROPERTIES'\n(.*?)\n\s*PROPERTIES\n", self.text, re.S)[1]
        parsed = pg.parse_properties("\n".join(line.strip() for line in block.splitlines()))
        self.assertEqual(parsed, pg.DEFAULTS)

    def test_docs_rule_matches_analyze(self):
        pattern = re.search(r'return not re\.fullmatch\(rb"(.*?)", path\)', self.text)[1]
        self.assertEqual(pattern.encode(), pg.DOCS.pattern)

    def pr_gate(self):
        return self.text[self.text.index("\n  pr-gate:\n"):]

    def decision_step(self):
        job = self.pr_gate()
        return job[:job.index("      - name: Check out the pull request as data")]

    def test_pr_gate_runs_for_every_pull_request_and_merge_group(self):
        condition = re.search(r"\n    if: (.*)\n", self.pr_gate())[1]
        self.assertEqual(condition, "${{ always() && github.repository_owner_id == '166522482' && "
                                    "(github.event_name == 'merge_group' || github.event_name == 'pull_request') }}")

    def decision(self, **changes):
        """Run the decision step and return (exit code, step outputs, log)."""
        step = self.decision_step()
        script = textwrap.dedent(step[step.index("        run: |\n", step.index("id: decide")) + len("        run: |\n"):])
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory, "output")
            env = {"PATH": "/usr/bin:/bin", "GATE_OFF": "false", "EVENT_NAME": "pull_request", "HEAD_REPO": REPO,
                   "GITHUB_REPOSITORY": REPO, "GITHUB_OUTPUT": str(output),
                   "GITHUB_STEP_SUMMARY": str(Path(directory, "summary")), **changes}
            result = subprocess.run(["bash", "-e", "-c", script], env=env, capture_output=True, text=True)
            return result.returncode, output.read_text(), result.stdout

    def test_decision_step_scans_any_base_and_fails_forks(self):
        for base in ("main", "feature/lower"):
            self.assertEqual(self.decision(BASE_REF=base, GITHUB_BASE_REF=base)[:2], (0, "scan=true\n"))
        self.assertEqual(self.decision(EVENT_NAME="merge_group")[:2], (0, "scan=false\n"))
        self.assertEqual(self.decision(EVENT_NAME="push")[:2], (1, "scan=false\n"))
        code, output, log = self.decision(HEAD_REPO="evil/app", GITHUB_BASE_REF="feature/lower")
        self.assertEqual((code, output), (1, "scan=false\n"))
        self.assertIn(pg.FORK, log)

    def test_decision_step_uses_no_network_token_or_stack_field(self):
        step = self.decision_step()
        self.assertNotIn("pull_request.stack", self.pr_gate())
        self.assertNotIn("curl", step)
        self.assertNotIn("ACTIONS_ID_TOKEN", step)

    def test_scanner_ignores_scm_exclusions(self):
        job = self.pr_gate()
        start = job.index("args=(")
        self.assertIn("-Dsonar.scm.exclusions.disabled=true", job[start:job.index(")", start)].split())

    def test_no_step_reads_the_pull_requests_mise_config(self):
        job = self.pr_gate()
        settings = job[:job.index("\n    steps:\n")]
        self.assertIn("\n    env:\n", settings)
        self.assertIn("\n      MISE_IGNORED_CONFIG_PATHS: ${{ github.workspace }}", settings)
        # A step may not take the setting back, and Python never comes from PATH.
        self.assertEqual(job.count("MISE_"), 2)
        self.assertEqual(len(re.findall(r"(?m)^ +/usr/bin/python3 -I ", job)), 2)
        self.assertIsNone(re.search(r"(?m)(?<!/usr/bin/)python3 ", job))

    def test_the_scanner_gets_only_the_named_variables(self):
        job = self.pr_gate()
        start = job.index("          (\n            # Only these variables reach the scanner")
        block = job[start:job.index("          scanned=$?", start)]
        with tempfile.TemporaryDirectory() as directory:
            script = "set -uo pipefail\nwork=/work scanner=/usr/bin/env sonar_token=t checkout=$GITHUB_WORKSPACE args=(-u UNUSED)\n"
            result = subprocess.run(
                ["bash", "-c", script + block], capture_output=True, text=True, check=True,
                env={"PATH": "/usr/bin:/bin", "GITHUB_WORKSPACE": directory, "CI": "true", "SONAR_SCANNER_OPTS": "-Dx=y"})
        seen = dict(line.split("=", 1) for line in result.stdout.splitlines())
        self.assertEqual(seen["MISE_IGNORED_CONFIG_PATHS"], directory)
        self.assertEqual(seen["SONAR_TOKEN"], "t")
        for name in ("CI", "GITHUB_WORKSPACE", "SONAR_SCANNER_OPTS"):
            self.assertNotIn(name, seen)

    def test_node_is_found_outside_the_checkout(self):
        job = self.pr_gate()
        start = job.index('node="$(')
        step = job[start:job.index("\n", job.index("args+=(", start))]
        with tempfile.TemporaryDirectory() as directory:
            checkout, tools = Path(directory, "checkout"), Path(directory, "tools")
            checkout.mkdir()
            tools.mkdir()
            shim = tools / "node"
            # Like mise's shim: it refuses to run below an untrusted config.
            for name in (checkout / "node", tools / "real"):
                name.write_text("#!/bin/sh\n")
                name.chmod(0o755)
            real = tools / "real"
            for answer, found in ((f'[ "$PWD" = / ] && echo {real}', True), ("exit 1", False), ("echo node", False),
                                  (f"echo {tools}/missing", False), (f"echo {checkout}/node", False)):
                shim.write_text(f"#!/bin/sh\n{answer}\n")
                shim.chmod(0o755)
                with self.subTest(answer=answer):
                    result = subprocess.run(
                        ["bash", "-c", f"set -euo pipefail\nargs=()\n{step}\necho \"${{args[*]-}}\""],
                        cwd=checkout, env={"PATH": f"{tools}:/usr/bin:/bin", "GITHUB_WORKSPACE": str(checkout)},
                        capture_output=True, text=True)
                    if found:
                        self.assertEqual((result.returncode, result.stdout), (0, f"-Dsonar.nodejs.executable={real}\n"))
                    else:
                        self.assertEqual(result.returncode, 1)
                        self.assertNotIn("sonar.nodejs.executable", result.stdout)


if __name__ == "__main__":
    unittest.main()
