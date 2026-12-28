"""Unit tests for the policy and launcher with no access to real credentials."""
import contextlib
import io
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

import check


class Policy(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.home = self.root / "bin"
        self.bin_patch = patch.object(check, "BIN", self.home)
        self.bin_patch.start()
        self.addCleanup(self.bin_patch.stop)

    def test_refs(self):
        tip = "a" * 40
        old = "b" * 40
        zero = "0" * 40
        refs = f"x {tip} y {old}\nx {tip} y {zero}\nx {zero} y {old}\n"
        with patch.object(check, "is_ancestor", return_value=True), patch("sys.stdin", io.StringIO(refs)):
            self.assertEqual(list(check.ranges()), [[old + ".." + tip], [tip, "--not", "--remotes=origin"]])
        # A rebased push: the replaced tip is not an ancestor, so only what no remote and the old tip have is checked.
        for known, excluded in [(True, [old]), (False, [])]:
            with patch.object(check, "is_ancestor", return_value=False), patch.object(check, "is_commit", return_value=known), \
                    patch("sys.stdin", io.StringIO(f"x {tip} y {old}\n")):
                self.assertEqual(list(check.ranges()), [[tip, "--not", "--remotes=origin", *excluded]])
        with patch("sys.stdin", io.StringIO("x invalid y tip")), self.assertRaises(SystemExit):
            list(check.ranges())
        with patch("sys.stdin", io.StringIO("")):
            self.assertEqual(list(check.ranges()), [["HEAD", "--not", "--remotes"]])
        # A manual check has no push refs. Never read stdin: an agent shell
        # leaves a non-TTY stdin open, and read() would block forever.
        blocked = Mock(isatty=Mock(return_value=False), read=Mock(side_effect=AssertionError("read stdin")))
        with patch("sys.stdin", blocked):
            self.assertEqual(list(check.ranges(hook=False)), [["HEAD", "--not", "--remotes"]])

    def test_install(self):
        with patch.object(check, "git", side_effect=[self.root / "hooks", self.root]), \
                patch.object(check, "tool", return_value="lefthook"), patch("subprocess.run") as run:
            with self.assertRaises(SystemExit):
                check.install()
            run.assert_called_once()
        hook = self.root / "hooks/pre-push"
        hook.write_text("user-owned")
        with self.assertRaises(SystemExit):
            check.legacy_links(hook.parent, check.HOOKS)
        self.assertEqual(hook.read_text(), "user-owned")
        with patch.object(check, "git", side_effect=[self.root, self.root]), self.assertRaises(SystemExit):
            check.install()

    def test_migrate_links(self):
        folder = self.root / "hooks"
        folder.mkdir()
        with contextlib.chdir(self.root):
            Path("lefthook.yml").write_text("commit-msg:\n")
            hook = folder / "commit-msg"
            hook.symlink_to(self.root / "custom")
            with self.assertRaises(SystemExit):
                check.legacy_links(folder, ["commit-msg"])
            hook.unlink()
            hook.symlink_to(self.root / ".git-hooks/commit-msg")
            with patch.object(check, "git", side_effect=[folder, self.root]), \
                    patch.object(check, "tool", return_value="lefthook"), \
                    patch("subprocess.run", side_effect=OSError) as run, self.assertRaises(OSError):
                check.install()
            run.assert_called_once_with(["lefthook", "install", *check.HOOKS, "commit-msg"], check=True)
            self.assertTrue(hook.is_symlink())

    def test_mise(self):
        with patch("shutil.which", return_value=None), self.assertRaises(SystemExit):
            check.tool("lefthook")
        with patch("shutil.which", side_effect=lambda name: name == "mise"), \
                patch("subprocess.run") as run, patch("subprocess.check_output", return_value="/bin/lefthook"):
            self.assertEqual(check.tool("lefthook"), "/bin/lefthook")
            self.assertTrue((self.home / "lefthook").is_symlink())
            run.assert_called_once_with(["mise", "install", "lefthook@2.3.2"], check=True)

    def test_sonar_download(self):
        with patch("shutil.which", return_value=None), patch("platform.system", return_value="Linux"), \
                patch("platform.machine", return_value="aarch64"), patch("urllib.request.urlopen") as fetch:
            fetch.return_value.__enter__.return_value.read.return_value = b"fixture"
            with self.assertRaises(SystemExit):
                check.sonar_binary()
            self.assertFalse((self.home / "sonar").exists())
            digest = check.hashlib.sha256(b"fixture").hexdigest()
            with patch.dict(check.DIGEST, {"linux-arm64": digest}):
                self.assertEqual(Path(check.sonar_binary()).read_bytes(), b"fixture")
                self.assertEqual(check.sonar_binary(), str(self.home / "sonar"))

    def test_signed_in_and_offline(self):
        ok = Mock(returncode=0)
        offline = Mock(returncode=1, stdout=b"No saved connection", stderr=b"")
        with patch.object(check, "sonar_binary", return_value="sonar"), \
                patch.object(check, "tool", return_value="gitleaks"), patch.object(check, "wiring"), \
                patch("subprocess.run") as run, patch("subprocess.check_output", return_value=b"+++ b/file\n-old\n>new\n>++counter"):
            run.side_effect = [ok, ok, ok, ok]
            check.scan("pre-commit")
            self.assertEqual(run.call_args.kwargs["input"], b"new\n++counter")
            run.side_effect = [offline, ok, ok]
            with patch.dict(os.environ, {"RCKT_REQUIRE_SONAR": "0"}), patch("sys.stdin", io.StringIO("")):
                check.scan("pre-push")
            self.assertEqual(run.call_args.args[0][0], "gitleaks")
            run.side_effect = [offline]
            with patch.dict(os.environ, {"RCKT_REQUIRE_SONAR": "1"}), self.assertRaises(SystemExit):
                check.scan("pre-commit")
            run.side_effect = [ok, ok, ok, Mock(returncode=51)]
            with self.assertRaises(SystemExit):
                check.scan("pre-commit")

    def test_wiring_and_launcher(self):
        with patch.object(sys, "argv", ["check", "verify"]):
            check.main()
            with patch.object(Path, "home", return_value=self.root), patch("urllib.request.urlopen") as fetch:
                fetch.return_value.__enter__.return_value.read.return_value = b"tampered"
                with self.assertRaises(SystemExit):
                    runpy.run_path(".rckt/quality.py")
                self.assertFalse((self.root / ".cache").exists())

    def test_commands(self):
        with patch.object(check, "tool"), patch.object(check, "sonar_binary"), \
                patch.object(check, "install") as install, patch("subprocess.run"), \
                patch.object(check, "scan") as scan:
            for operation in ("install", "check", "pre-push"):
                with patch.object(sys, "argv", ["check", operation]):
                    check.main()
            install.assert_called_once()
            self.assertEqual(scan.call_count, 3)
        with patch.object(sys, "argv", ["check"]), self.assertRaises(SystemExit):
            check.main()
        with patch("subprocess.check_output", return_value=b"test\n"):
            self.assertEqual(check.git("status"), "test")

    def _repo(self):
        def run_git(*args):
            subprocess.run(["git", *args], check=True, capture_output=True)
        run_git("init", "-q")
        run_git("config", "user.email", "test@example.com")
        run_git("config", "user.name", "test")
        run_git("config", "commit.gpgsign", "false")
        Path(".rckt").mkdir()
        Path(".rckt/project").write_text("acme_app\n")
        Path(".rckt/quality.py").write_text("")
        Path("AGENTS.md").write_text("sonar qg status -p acme_app\nsonar list issues -p acme_app\n")
        Path("lefthook.yml").write_text("".join(
            f"{name}:\n  commands:\n    q:\n      run: python3 .rckt/quality.py {name}\n" for name in check.HOOKS))
        run_git("add", ".")
        run_git("commit", "-qm", "base")
        return run_git

    def test_wiring_reads_project_properties_from_the_snapshot(self):
        with contextlib.chdir(self.root):
            run_git = self._repo()
            # Staged, not committed: HEAD has no properties file, so the HEAD check passes,
            # and the index check reads the staged file and accepts the matching key.
            Path("sonar-project.properties").write_text("sonar.projectKey=acme_app\n")
            run_git("add", "sonar-project.properties")
            check.wiring("HEAD")
            check.wiring("")
            # A staged file naming another project is rejected from the index, not from HEAD.
            Path("sonar-project.properties").write_text("sonar.projectKey=other\n")
            run_git("add", "sonar-project.properties")
            check.wiring("HEAD")
            with self.assertRaises(SystemExit) as raised:
                check.wiring("")
            self.assertEqual(raised.exception.code, "SonarQube project key mismatch")
            # Once committed, HEAD rejects it too.
            run_git("commit", "-qm", "props")
            with self.assertRaises(SystemExit) as raised:
                check.wiring("HEAD")
            self.assertEqual(raised.exception.code, "SonarQube project key mismatch")

    def test_bad_project(self):
        with patch.object(Path, "read_text", return_value="invalid project"), self.assertRaises(SystemExit):
            check.wiring()
