"""The shared Renovate preset stays opt-in and matches the org update contract."""
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
PRESET = json.loads((ROOT / "default.json").read_text())
WORKFLOW = (ROOT / ".github/workflows/sonar-main.yml").read_text()
README = (ROOT / "README.md").read_text()

# Repository config filenames Renovate loads. Any of these would activate this repo.
ACTIVATION_FILES = (
    "renovate.json",
    "renovate.jsonc",
    "renovate.json5",
    ".github/renovate.json",
    ".github/renovate.jsonc",
    ".github/renovate.json5",
    ".gitlab/renovate.json",
    ".gitlab/renovate.jsonc",
    ".gitlab/renovate.json5",
    ".renovaterc",
    ".renovaterc.json",
    ".renovaterc.jsonc",
    ".renovaterc.json5",
    "renovate-config.json",
    ".github/renovate-config.json",
)

REMY_TRAILER_KEYS = (
    "renovate-updates:",
    "dependency-name:",
    "dependency-version:",
    "previous-version:",
    "update-type:",
    "manager:",
    "datasource:",
)


class SharedPreset(unittest.TestCase):
    def test_preset_matches_the_org_contract(self):
        self.assertEqual(PRESET["extends"], ["config:recommended"])
        self.assertEqual(PRESET["branchPrefix"], "renovate/")
        self.assertEqual(PRESET["platformCommit"], "enabled")
        self.assertIs(PRESET["automerge"], False)
        self.assertEqual(PRESET["timezone"], "America/Toronto")
        self.assertEqual(PRESET["schedule"], ["* 9-12 * * 1"])
        self.assertIs(PRESET["osvVulnerabilityAlerts"], True)
        self.assertEqual(PRESET["vulnerabilityAlerts"], {"enabled": True})
        self.assertEqual(PRESET["labels"], ["dependencies"])

    def test_minor_and_patch_are_grouped_and_majors_stay_separate(self):
        rules = PRESET["packageRules"]
        grouped = [rule for rule in rules if rule.get("groupName")]
        self.assertEqual(len(grouped), 1)
        self.assertEqual(grouped[0]["matchUpdateTypes"], ["minor", "patch"])
        self.assertEqual(grouped[0]["groupName"], "{{manager}} minor and patch")
        self.assertFalse(any("major" in rule.get("matchUpdateTypes", []) and rule.get("groupName")
                             for rule in rules))

    def test_commit_body_keeps_the_remy_trailer(self):
        body = PRESET["commitBody"]
        self.assertTrue(body.startswith("{{#if upgrades}}\n---\n"))
        self.assertTrue(body.endswith("{{/if}}"))
        for key in REMY_TRAILER_KEYS:
            self.assertIn(key, body)
        self.assertIn("...\n{{/if}}", body)

    def test_this_repository_does_not_activate_renovate(self):
        for name in ACTIVATION_FILES:
            self.assertFalse((ROOT / name).exists(), name)
        self.assertTrue((ROOT / "default.json").is_file())
        self.assertIn("github>rckt-corp/.github", README)
        self.assertIn("opts in by extending it", README)

    def test_ci_runs_this_contract(self):
        self.assertIn("coverage run -a -m unittest discover -s quality -p test_renovate_preset.py", WORKFLOW)


if __name__ == "__main__":
    unittest.main()
