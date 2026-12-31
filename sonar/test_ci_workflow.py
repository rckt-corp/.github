"""The shell steps of sonar-main.yml that decide what a pull request runs and what blocks it."""
import os
from pathlib import Path
import subprocess
import tempfile
import textwrap
import unittest

WORKFLOW = (Path(__file__).resolve().parents[1] / ".github/workflows/sonar-main.yml").read_text()


def script(step):
    """Return the shell script of the named step."""
    body = WORKFLOW.split(f"      - name: {step}\n", 1)[1].split("        run: |\n", 1)[1]
    lines = []
    for line in body.splitlines():
        if line and not line.startswith(" " * 10):
            break
        lines.append(line)
    return textwrap.dedent("\n".join(lines))


def run(step, cwd=None, **env):
    # A Git hook sets GIT_DIR and similar, which would point at the wrong repository.
    clean = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    return subprocess.run(["bash", "-e", "-c", script(step)], cwd=cwd, env={**clean, **env},
                          check=False, capture_output=True, text=True)


class ChangesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        self.git("init", "-q")
        self.commit("README.md", "tool.py")

    def git(self, *args):
        clean = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        subprocess.run(["git", "-c", "user.name=CI", "-c", "user.email=ci@example.test", *args],
                       cwd=self.repo, env=clean, check=True, capture_output=True)

    def commit(self, *paths):
        for path in paths:
            target = self.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(target.read_text() + "more\n" if target.exists() else "text\n")
        self.git("add", ".")
        self.git("commit", "-q", "--allow-empty", "-m", "change")

    def code(self, event="pull_request"):
        output = self.repo / ".git/output"
        output.unlink(missing_ok=True)
        result = run("Look for changes beyond Markdown", self.repo, GITHUB_EVENT_NAME=event, GITHUB_OUTPUT=str(output))
        self.assertEqual(result.returncode, 0, result.stderr)
        return output.read_text()

    def test_only_a_markdown_pull_request_has_no_code(self):
        self.commit("README.md", "docs/guide.md")
        self.assertEqual(self.code(), "code=false\n")
        for event in ("merge_group", "push"):
            self.assertEqual(self.code(event), "code=true\n")

    def test_any_other_file_is_code(self):
        for paths in (["tool.py"], ["README.md", "tool.py"], ["notes.md.py"], ["docs/data.json"]):
            with self.subTest(paths=paths):
                self.commit(*paths)
                self.assertEqual(self.code(), "code=true\n")

    def test_renaming_code_to_markdown_is_code(self):
        self.git("mv", "tool.py", "tool.md")
        self.git("commit", "-qm", "rename")
        self.assertEqual(self.code(), "code=true\n")

    def test_an_empty_or_failed_comparison_is_code(self):
        self.commit()
        self.assertEqual(self.code(), "code=true\n")
        self.git("checkout", "-q", "--orphan", "alone")
        self.git("commit", "-qm", "no parent")
        self.assertEqual(self.code(), "code=true\n")


class RequiredCheckTest(unittest.TestCase):
    def passes(self, event, code, *results):
        return run("Require every job to succeed", GITHUB_EVENT_NAME=event, CODE=code,
                   RESULTS=" ".join(results)).returncode == 0

    def test_only_the_expected_scan_result_passes(self):
        for event, code, want in (
            ("pull_request", "true", "success"),
            ("pull_request", "false", "skipped"),
            ("merge_group", "true", "skipped"),
            ("push", "true", "skipped"),
            ("pull_request", "", None),
            ("merge_group", "false", None),
        ):
            for result in ("success", "skipped", "failure", "cancelled"):
                with self.subTest(event=event, code=code, scan=result):
                    self.assertEqual(self.passes(event, code, "success", result), result == want)

    def test_tests_that_did_not_succeed_fail(self):
        for result in ("failure", "cancelled", "skipped"):
            with self.subTest(result=result):
                self.assertFalse(self.passes("pull_request", "true", result, "success"))
                self.assertFalse(self.passes("pull_request", "false", result, "skipped"))

    def test_it_always_runs_after_the_scan(self):
        self.assertIn("    needs: [suites, sonarqube]\n    if: ${{ always() }}\n", WORKFLOW)


if __name__ == "__main__":
    unittest.main()
