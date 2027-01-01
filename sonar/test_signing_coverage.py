"""Synthetic tests for `.github/workflows/require-sonar-pr.yml` coverage jobs."""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/require-sonar-pr.yml"
CHECKOUT = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
SETUP_PYTHON = "actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0"
SETUP_NODE = "actions/setup-node@8fccf151e3ba8038c300f83b40c8fd1e94f9c5ce"
UPLOAD = "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9"
RUBY = "ruby/setup-ruby@34b365e1e32b15356c6b9ac5c747c8bcfc9ffd5b"
SONAR_PIN = (
    "rckt-corp/.github/.github/workflows/sonar-analysis.yml@"
    "bc12dc1b7735f7bdc72c2265be3b2cf9dde134bb"
)


def job_block(text: str, name: str) -> str:
    marker = f"\n  {name}:\n"
    start = text.index(marker) + len(marker)
    depth = 2
    lines = []
    for line in text[start:].splitlines():
        if line and not line.startswith(" " * (depth + 1)) and line.startswith("  ") and line.endswith(":"):
            break
        lines.append(line)
    return "\n".join(lines)


def apple_probe_script(text: str) -> str:
    block = job_block(text, "apple-maintenance-coverage")
    anchor = block.split("id: probe", 1)[1]
    body = anchor.split("run: |\n", 1)[1]
    body = body.split("\n      - ", 1)[0]
    return textwrap.dedent(body)


def run_apple_probe(fixture: Path, text: str) -> tuple[int, str, str]:
    output = fixture / "github_output"
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", apple_probe_script(text)],
        cwd=fixture,
        env={
            **os.environ,
            "PATH": "/usr/bin:/bin",
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
    )
    written = output.read_text(encoding="utf-8") if output.exists() else ""
    return result.returncode, written, result.stderr


class RequireSonarPrWorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.text = WORKFLOW.read_text(encoding="utf-8")

    def test_clirelay_coverage_job_unchanged_scope(self) -> None:
        block = job_block(self.text, "clirelay-coverage")
        condition = re.search(r"if: >-\n(?:      .+\n)+", block).group(0)
        self.assertIn("rckt-corp/clirelay", condition)
        self.assertIn("pull_request", condition)
        self.assertIn("head.repo.full_name == github.repository", condition)
        self.assertIn("private", condition)
        self.assertNotIn("merge_group", condition)

    def test_clirelay_coverage_pins_and_upload(self) -> None:
        block = job_block(self.text, "clirelay-coverage")
        self.assertIn(CHECKOUT, block)
        self.assertIn(SETUP_PYTHON, block)
        self.assertIn(UPLOAD, block)
        self.assertIn("python-coverage", block)
        self.assertIn("coverage==7.13.1", block)
        self.assertIn("if-no-files-found: error", block)
        self.assertNotIn("secrets:", block)

    def test_clirelay_extension_coverage_is_conditional_and_uploaded(self) -> None:
        block = job_block(self.text, "clirelay-coverage")
        condition = "if: ${{ hashFiles('mac-billing/test_extension.cjs') != '' }}"
        setup = block.split(SETUP_NODE, 1)[1].split("- name: Run CliRelay coverage", 1)[0]
        coverage = block.split("- name: Run billing extension coverage", 1)[1].split(UPLOAD, 1)[0]
        self.assertIn(condition, setup)
        self.assertIn("node-version: '24'", setup)
        self.assertIn(condition, coverage)
        self.assertIn("--test-coverage-include='mac-billing/extension/*.js'", coverage)
        self.assertIn("--test-reporter=lcov --test-reporter-destination=lcov.info", coverage)
        self.assertIn("--test mac-billing/test_extension.cjs", coverage)
        self.assertIn("coverage run --append -m unittest discover -s deploy/puddles/clirelay/agy-acp-adapter", block)
        for source in ("server.mjs", "worker.mjs"):
            self.assertIn(f"--test-coverage-include='deploy/puddles/clirelay/composer-adapter/{source}'", coverage)
        self.assertIn("deploy/puddles/clirelay/composer-adapter/*.test.mjs", coverage)
        self.assertIn("test -s lcov.info", coverage)
        self.assertIn("test -s coverage.xml", block)
        self.assertIn("path: |\n            coverage.xml\n            lcov.info", block)

    def test_apple_maintenance_job_is_pull_request_same_repo_only(self) -> None:
        block = job_block(self.text, "apple-maintenance-coverage")
        condition = re.search(r"if: >-\n(?:      .+\n)+", block).group(0)
        self.assertIn("rckt-corp/apple-signing", condition)
        self.assertIn("pull_request", condition)
        self.assertIn("head.repo.full_name == github.repository", condition)
        self.assertNotIn("merge_group", condition)

    def test_apple_maintenance_sparse_unprivileged_checkout(self) -> None:
        block = job_block(self.text, "apple-maintenance-coverage")
        self.assertEqual(block.count("contents: read"), 1)
        self.assertIn("sparse-checkout:", block)
        self.assertIn("/scripts/", block)
        self.assertIn("/tests/", block)
        self.assertIn("sparse-checkout-cone-mode: false", block)
        self.assertIn("persist-credentials: false", block)
        self.assertIn(CHECKOUT, block)

    def test_apple_maintenance_probe_and_coverage_command(self) -> None:
        block = job_block(self.text, "apple-maintenance-coverage")
        self.assertIn("scripts/maintenance_paths.py", block)
        self.assertIn(SETUP_PYTHON, block)
        self.assertIn(RUBY, block)
        self.assertNotIn("uvx", block)
        self.assertIn("coverage==7.10.7", block)
        self.assertIn("test_maintenance*.py", block)
        self.assertIn("--fail-under=80", block)
        self.assertIn("PYTHONPATH: scripts", block)
        self.assertIn(UPLOAD, block)
        setup_idx = block.index(SETUP_PYTHON)
        setup_section = block[setup_idx : setup_idx + 120]
        self.assertIn("steps.probe.outputs.ready == 'true'", setup_section)

    def test_apple_upload_only_after_successful_coverage(self) -> None:
        block = job_block(self.text, "apple-maintenance-coverage")
        upload_idx = block.index(UPLOAD)
        upload_section = block[upload_idx : upload_idx + 220]
        self.assertIn("steps.coverage.outcome == 'success'", upload_section)
        self.assertIn("steps.probe.outputs.ready == 'true'", upload_section)

    def test_apple_records_artifact_when_coverage_fails_closed(self) -> None:
        """Maintenance PRs must still name the run artifact when coverage fails or is cancelled."""
        block = job_block(self.text, "apple-maintenance-coverage")
        record = block.split("Record coverage artifact name", 1)[1]
        self.assertIn("always()", record)
        self.assertIn("steps.probe.outputs.ready == 'true'", record)
        self.assertIn("steps.probe.outcome == 'success'", record)
        self.assertNotIn("steps.coverage.outcome == 'success'", record)
        self.assertIn("sonar-coverage-${{ github.run_id }}", record)

    def test_apple_absent_maintenance_skips_artifact_name(self) -> None:
        block = job_block(self.text, "apple-maintenance-coverage")
        probe = block.split("Skip when maintenance tree is absent", 1)[1].split(SETUP_PYTHON, 1)[0]
        self.assertIn('ready=false', probe)
        self.assertIn("-L", probe)
        record = block.split("Record coverage artifact name", 1)[1]
        self.assertIn("steps.probe.outputs.ready == 'true'", record)

    def test_apple_probe_skips_when_maintenance_absent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory)
            (fixture / "scripts").mkdir()
            (fixture / "tests").mkdir()
            code, output, _stderr = run_apple_probe(fixture, self.text)
            self.assertEqual(code, 0)
            self.assertIn("ready=false", output)

    def test_apple_probe_ready_when_marker_present(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory)
            scripts = fixture / "scripts"
            scripts.mkdir()
            (fixture / "tests").mkdir()
            (scripts / "maintenance_paths.py").write_text("# marker\n", encoding="utf-8")
            code, output, _stderr = run_apple_probe(fixture, self.text)
            self.assertEqual(code, 0)
            self.assertIn("ready=true", output)

    def test_apple_probe_fails_when_maintenance_present_without_marker(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory)
            scripts = fixture / "scripts"
            tests = fixture / "tests"
            scripts.mkdir()
            tests.mkdir()
            (scripts / "helper.py").write_text("x = 1\n", encoding="utf-8")
            code, output, _stderr = run_apple_probe(fixture, self.text)
            self.assertEqual(code, 1)
            self.assertNotIn("ready=true", output)
            self.assertNotIn("ready=false", output)

    def test_sonarqube_needs_both_coverage_jobs_and_always_runs(self) -> None:
        block = job_block(self.text, "sonarqube")
        self.assertIn("needs: [clirelay-coverage, apple-maintenance-coverage]", block)
        self.assertIn("if: ${{ always()", block)
        self.assertIn("terraform-infrastructure", block)
        self.assertIn(SONAR_PIN, block)
        self.assertIn("path1: ${{ github.repository == 'rckt-corp/clirelay' && 'coverage' || '.' }}", block)
        self.assertIn("python-coverage", block)
        self.assertIn("needs.apple-maintenance-coverage.outputs.artifact", block)

    def test_coverage_failure_still_runs_sonarqube_for_fail_closed_gate(self) -> None:
        """The gate must run after a failed coverage job so a missing artifact fails closed."""
        block = job_block(self.text, "sonarqube")
        sonar_if = block.split("with:", 1)[0]
        self.assertNotIn("needs.clirelay-coverage.result", sonar_if)
        self.assertNotIn("needs.apple-maintenance-coverage.result", sonar_if)
        self.assertNotIn("optional: true", block)

    def test_artifact1_requires_missing_name_when_apple_coverage_job_fails(self) -> None:
        """Checkout or probe failure must not yield an empty artifact1 on apple-signing PRs."""
        block = job_block(self.text, "sonarqube")
        artifact = re.search(r"artifact1: >-\n(?:        .+\n)+", block).group(0)
        self.assertIn("needs.apple-maintenance-coverage.result == 'failure'", artifact)
        self.assertIn("needs.apple-maintenance-coverage.result == 'cancelled'", artifact)
        self.assertIn("format('failed-apple-maintenance-{0}', github.run_id)", artifact)
        clirelay_end = artifact.index("'python-coverage'")
        outputs_idx = artifact.index("needs.apple-maintenance-coverage.outputs.artifact")
        failure_idx = artifact.index("failed-apple-maintenance")
        self.assertLess(clirelay_end, failure_idx)
        self.assertLess(failure_idx, outputs_idx)

    def test_merge_group_and_other_repos_keep_optional_empty_artifact(self) -> None:
        block = job_block(self.text, "sonarqube")
        artifact = re.search(r"artifact1: >-\n(?:        .+\n)+", block).group(0)
        self.assertIn("|| '' }}", artifact)

    def test_path1_unchanged_except_clirelay_coverage_subdirectory(self) -> None:
        block = job_block(self.text, "sonarqube")
        self.assertEqual(
            block.count("path1: ${{ github.repository == 'rckt-corp/clirelay' && 'coverage' || '.' }}"),
            1,
        )
        self.assertNotIn("apple-signing", block.split("path1:", 1)[1])


if __name__ == "__main__":
    unittest.main()
