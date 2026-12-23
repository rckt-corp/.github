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

    def test_missing_instructions_and_sonar_error(self):
        self.git("rm", "-q", "AGENTS.md")
        self.git("commit", "-qm", "missing docs", ok=False)
        self.git("restore", "--source=HEAD", "--staged", "--worktree", "AGENTS.md")
        self.write("app.py", "# fixture-risk\n")
        self.git("add", "app.py")
        self.git("commit", "-qm", "sonar rejection", ok=False)


if __name__ == "__main__":
    unittest.main()
