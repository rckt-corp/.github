from pathlib import Path
from unittest.mock import patch
import hashlib
import json
import unittest

import verify_workflow_trust as trust

MANIFEST = Path(__file__).with_name("workflow-trust.json")
MAIN = "e" * 40


class Verify(unittest.TestCase):
    def test_manifest_and_invalid_inputs(self):
        config = trust.parse(MANIFEST.read_bytes())
        for raw in (
            b" " * (trust.MAX_BYTES + 1),
            b'{"analysis-main":{},"analysis-main":{}}',
            b"[]",
            json.dumps(config | {"analysis-pr": {}}).encode(),
            json.dumps(config | {"analysis-pr": {"main": "e" * 64}}).encode(),
            json.dumps(config | {"analysis-pr": config["analysis-main"]}).encode(),
        ):
            with self.subTest(raw=raw[:30]), self.assertRaises(ValueError):
                trust.parse(raw)

    @patch("verify_workflow_trust.subprocess.check_output", side_effect=["true\n", "false\n"])
    def test_signatures_must_be_verified(self, output):
        trust.verify_signature(MAIN)
        self.assertIn(f"repos/rckt-corp/.github/commits/{MAIN}", output.call_args.args[0])
        with self.assertRaisesRegex(ValueError, "unsigned"):
            trust.verify_signature(MAIN)

    @patch("verify_workflow_trust.subprocess.run")
    @patch("verify_workflow_trust.subprocess.check_output", return_value=b"workflow")
    def test_only_legacy_may_be_off_main(self, output, run):
        path = ".github/workflows/sonar-analysis.yml"
        self.assertEqual(trust.workflow_bytes("analysis-main", trust.LEGACY_MAIN, path), b"workflow")
        run.assert_not_called()
        self.assertEqual(trust.workflow_bytes("analysis-pr", MAIN, path), b"workflow")
        run.assert_called_once_with(["git", "merge-base", "--is-ancestor", MAIN, "refs/remotes/origin/main"], check=True)
        self.assertEqual(output.call_args.args[0], ["git", "show", f"{MAIN}:{path}"])

    def test_digest_and_profile_are_bound_to_workflow_file(self):
        workflow = b"name: SonarQube\njobs:\n  analyze:\n    if: true\n  pr-gate:\n    if: true\n"
        digest = hashlib.sha256(workflow).hexdigest()
        with patch("verify_workflow_trust.workflow_bytes", return_value=workflow):
            trust.verify_file("analysis-pr", MAIN, digest)
            with self.assertRaisesRegex(ValueError, "digest"):
                trust.verify_file("analysis-pr", MAIN, "0" * 64)
            with self.assertRaisesRegex(ValueError, "wrong jobs"):
                trust.verify_file("analysis-main", MAIN, digest)

    @patch("verify_workflow_trust.verify_file")
    @patch("verify_workflow_trust.verify_signature")
    def test_all_profiles_are_checked(self, signature, verify):
        trust.main()
        config = trust.parse(MANIFEST.read_bytes())
        self.assertEqual(signature.call_count, len({sha for entries in config.values() for sha in entries}))
        self.assertEqual(verify.call_count, sum(map(len, config.values())))
