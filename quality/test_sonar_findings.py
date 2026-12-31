"""Exercise the shared scan step without credentials or network access."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

WORKFLOW = Path(".github/workflows/sonar-analysis.yml")
SHA = "a" * 40

CURL = r'''
import json, os, sys
args = sys.argv[1:]
url = args[-1]
if "--config" in args:
    config = sys.stdin.read()
    if not config.startswith('header = "Authorization: Bearer ') or "fixture" in " ".join(args):
        sys.exit(1)
elif "fixture" in " ".join(args):
    sys.exit(1)
if url.endswith("/revoke"):
    with open(os.environ["CALLS"], "a") as f:
        f.write("revoke\n")
    if os.environ.get("FAIL_REVOKE"):
        sys.exit(22)
if "audience=" in url:
    print(json.dumps({"value": "fixture"}))
elif url.endswith("/issue"):
    print(json.dumps({"token": "fixture", "project": "rckt-corp_example"}))
elif url.endswith("/revoke"):
    print("{}")
elif "/api/ce/task?" in url:
    if os.environ.get("CE_FAIL"):
        print(json.dumps({"task": {"status": "FAILED"}}))
    else:
        task = {"id": "task_12345678", "componentKey": "rckt-corp_example",
                "status": "SUCCESS", "analysisId": "analysis_12345678"}
        if os.environ.get("CE_MISMATCH"):
            task[os.environ["CE_MISMATCH"]] = "wrong"
        print(json.dumps({"task": task}))
elif url.endswith("/findings"):
    if os.environ.get("BROKER_FAIL"):
        sys.exit(22)
    print(os.environ["RESULT"])
elif "api.github.com" in url:
    print(json.dumps({"object": {"sha": os.environ["HEAD_SHA"]}}))
else:
    sys.exit(1)
'''

JQ = r'''
import json, sys
args = sys.argv[1:]
if "-nc" in args:
    print(json.dumps({"task_id": args[args.index("--arg") + 2]}))
else:
    data = json.load(sys.stdin)
    for key in args[-1].strip(".").split("."):
        data = data[key]
    print(data)
'''

REMOVE = r'''
import os, sys
with open(os.environ["CALLS"], "a") as f:
    f.write("remove\n")
if os.environ.get("FAIL_RM"):
    sys.exit(1)
os.execv("/bin/rm", ["/bin/rm", *sys.argv[1:]])
'''

SCANNER = r'''
import os, pathlib, sys
folder = pathlib.Path(next(arg.split("=", 1)[1] for arg in sys.argv
                            if arg.startswith("-Dsonar.working.directory=")))
if os.environ.get("REPORT_FIFO"):
    os.mkfifo(folder / "report-task.txt")
elif not os.environ.get("NO_REPORT"):
    project = os.environ.get("REPORT_PROJECT", "rckt-corp_example")
    (folder / "report-task.txt").write_text(
        "projectKey=" + project + "\nserverUrl=https://sonarqube.rckt.tech\nceTaskId=task_12345678\n")
sys.exit(int(os.environ["SCAN_STATUS"]))
'''


class WorkflowDiagnostics(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name, body in (("curl", CURL), ("jq", JQ), ("scanner", SCANNER), ("rm", REMOVE)):
            executable = self.root / name
            executable.write_text("#!" + sys.executable + "\n" + body)
            executable.chmod(0o755)
        workflow = WORKFLOW.read_text()
        step = workflow.split("      - name: Publish this commit and wait for its quality gate", 1)[1]
        script = step.split("        run: |\n", 1)[1].split("\n  pr-gate:", 1)[0]
        self.script = textwrap.dedent(script)
        self.env = dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"],
                        PRIVATE="true", CA="Y2E=", SCANNER=str(self.root / "scanner"),
                        RUNNER_TEMP=str(self.root), GITHUB_WORKSPACE=str(self.root),
                        CALLS=str(self.root / "calls"),
                        GITHUB_REPOSITORY="rckt-corp/example", GITHUB_SHA=SHA,
                        GITHUB_STEP_SUMMARY=str(self.root / "summary"), HEAD_SHA=SHA,
                        PROJECT_TOKEN="", GITHUB_TOKEN="fixture", RELEASE_VERSION="false",
                        SONAR_HOST_URL="https://sonarqube.rckt.tech",
                        ACTIONS_ID_TOKEN_REQUEST_TOKEN="fixture", ACTIONS_ID_TOKEN_REQUEST_URL="https://example.test/?x=1",
                        SCAN_STATUS="3", RESULT=json.dumps({
                            "project": "rckt-corp_example", "revision": SHA, "gate": "ERROR",
                            "task_id": "task_12345678", "analysis_id": "analysis_12345678",
                            "conditions": [{"metric": "new_bugs", "status": "ERROR", "actual": "2"}],
                            "findings": [{"rule": "go:S1234", "path": "src/main.go", "line": 9},
                                         {"rule": "go:S1234", "path": "bad\n::error::", "line": 1}],
                        }))

    def run_step(self, **overrides):
        return subprocess.run(["bash", "-c", self.script], cwd=self.root,
                              env=self.env | overrides, capture_output=True, text=True, timeout=20)

    def test_reports_sanitized_findings_and_preserves_failure(self):
        result = self.run_step()
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("Sonar gate: new_bugs 2 ERROR", result.stdout)
        self.assertIn("Sonar finding: go:S1234 src/main.go:9", result.stdout)
        self.assertNotIn("::error::", result.stdout)

    def test_failures_never_hide_scanner_status(self):
        for override in ({"HEAD_SHA": "b" * 40}, {"NO_REPORT": "1"},
                         {"REPORT_PROJECT": "other"}, {"BROKER_FAIL": "1"}, {"CE_FAIL": "1"},
                         {"CE_MISMATCH": "id"}, {"CE_MISMATCH": "componentKey"},
                         {"CE_MISMATCH": "analysisId"}):
            with self.subTest(override=override):
                result = self.run_step(**override)
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertNotIn("Sonar finding:", result.stdout)
                self.assertIn("diagnostics unavailable", result.stdout)
        self.assertEqual(self.run_step(SCAN_STATUS="1").returncode, 1)
        self.assertEqual(self.run_step(SCAN_STATUS="0").returncode, 0)

    def test_cleanup_revoke_first_and_preserves_status_on_errors(self):
        result = self.run_step(FAIL_RM="1", FAIL_REVOKE="1")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual((self.root / "calls").read_text().splitlines(), ["revoke", "remove"])
        self.assertIn("Sonar finding:", result.stdout)
        (self.root / "calls").unlink()
        result = self.run_step(SCAN_STATUS="0", FAIL_RM="1", FAIL_REVOKE="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "calls").read_text().splitlines(), ["revoke", "remove"])

    def test_fifo_report_fails_without_blocking(self):
        result = self.run_step(REPORT_FIFO="1")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("diagnostics unavailable", result.stdout)

    def test_rejects_wrong_revision_response(self):
        data = json.loads(self.env["RESULT"])
        data["revision"] = "b" * 40
        result = self.run_step(RESULT=json.dumps(data))
        self.assertEqual(result.returncode, 3)
        self.assertNotIn("Sonar finding:", result.stdout)


if __name__ == "__main__":
    unittest.main()
