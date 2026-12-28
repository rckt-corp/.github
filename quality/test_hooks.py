"""Integration fixtures use a fresh repository and synthetic secrets only."""
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
import unittest


class Hooks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "SONAR_", "LEFTHOOK"))}
        self.env["PATH"] = f"{tmp.name}:" + self.env["PATH"]
        self.write("sonar", """#!/bin/sh
case "$1" in
    --version) echo 1.15.0 ;;
    auth) exit 0 ;;
    analyze) grep -q 'fixture-risk' && exit 51; exit 0 ;;
    *) exit 2 ;;
esac
""")
        (self.root / "sonar").chmod(0o755)
        self.git("init", "-q", "-b", "main")
        self.git("config", "commit.gpgSign", "false")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Test")
        here = Path(__file__).resolve().parent
        for name in ("AGENTS.md", "lefthook.yml", ".rckt/project"):
            self.write(name, (here.parent / name).read_text())
        shutil.copy(here / "check.py", self.root / ".rckt/quality.py")
        self.call("python3", ".rckt/quality.py", "install")
        self.git("add", "AGENTS.md", "lefthook.yml", ".rckt")
        self.git("commit", "-qm", "clean")

    def call(self, *cmd, data="", ok=True):
        result = subprocess.run(cmd, cwd=self.root, input=data, capture_output=True, text=True, env=self.env)
        self.assertEqual(result.returncode == 0, ok, result.stderr + result.stdout)
        return result.stdout.strip()

    def git(self, *args, **kwargs):
        return self.call("git", *args, **kwargs)

    def write(self, name, body):
        dest = self.root / name
        dest.parent.mkdir(exist_ok=True)
        dest.write_text(body)

    def test_staged_state_and_full_push(self):
        base = self.git("rev-parse", "HEAD")
        self.write("app.py", "token = 'ghp_" + secrets.token_hex(18) + "'\n")
        self.git("add", "app.py")
        self.write("app.py", "clean = True\n")
        self.git("commit", "-qm", "should fail", ok=False)
        # Manufacture an invalid intermediate commit in this isolated fixture.
        self.git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "bad")
        bad = self.git("rev-parse", "HEAD")
        self.git("add", "app.py")
        self.git("commit", "-qm", "clean")
        tip = self.git("rev-parse", "HEAD")
        for old, ok in [(base, False), ("0" * 40, False), (bad, True)]:
            self.call(".git/hooks/pre-push", "origin", "example.invalid",
                      data=f"refs/heads/main {tip} refs/heads/main {old}\n", ok=ok)

    def push(self, tip, old, ok):
        self.call(".git/hooks/pre-push", "origin", "example.invalid",
                  data=f"refs/heads/feature {tip} refs/heads/feature {old}\n", ok=ok)

    def commit_unchecked(self, name, body, message):
        # Manufacture a commit the hooks would refuse, in this isolated fixture.
        self.write(name, body)
        self.git("add", name)
        self.git("-c", "core.hooksPath=/dev/null", "commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def rebased_feature(self, feature_body):
        """A feature branch pushed once, then rebased onto a main that gained a whitespace error."""
        base = self.git("rev-parse", "HEAD")
        self.git("switch", "-qc", "feature")
        old = self.commit_unchecked("feature.py", "x = 1\n", "feature")
        self.git("switch", "-q", "main")
        main = self.commit_unchecked("evidence.csv", "a,b \r\n", "evidence with CRLF")
        self.git("switch", "-q", "feature")
        self.git("-c", "core.hooksPath=/dev/null", "rebase", "-q", main)
        tip = self.commit_unchecked("feature.py", feature_body, "feature follow-up")
        return base, main, old, tip

    def test_rebased_push_checks_only_its_own_commits(self):
        _, main, old, tip = self.rebased_feature("x = 2\n")
        self.git("update-ref", "refs/remotes/origin/main", main)
        self.push(tip, old, ok=True)

    def test_rebased_push_still_rejects_its_own_whitespace_error(self):
        _, main, old, tip = self.rebased_feature("x = 2 \n")
        self.git("update-ref", "refs/remotes/origin/main", main)
        self.push(tip, old, ok=False)

    def test_rebased_push_checks_a_new_base_no_remote_has(self):
        _, _, old, tip = self.rebased_feature("x = 2\n")
        self.push(tip, old, ok=False)

    def test_rebased_push_with_an_unknown_old_tip_checks_what_no_remote_has(self):
        _, main, _, tip = self.rebased_feature("x = 2\n")
        self.git("update-ref", "refs/remotes/origin/main", main)
        self.push(tip, "1" * 40, ok=True)

    def test_fast_forward_push_still_checks_old_to_tip(self):
        base, main, _, _ = self.rebased_feature("x = 2\n")
        self.call(".git/hooks/pre-push", "origin", "example.invalid",
                  data=f"refs/heads/main {main} refs/heads/main {base}\n", ok=False)

    def test_missing_instructions_and_sonar_error(self):
        self.git("rm", "-q", "AGENTS.md")
        self.git("commit", "-qm", "missing docs", ok=False)
        self.git("restore", "--source=HEAD", "--staged", "--worktree", "AGENTS.md")
        self.write("app.py", "# fixture-risk\n")
        self.git("add", "app.py")
        self.git("commit", "-qm", "sonar rejection", ok=False)


if __name__ == "__main__":
    unittest.main()
