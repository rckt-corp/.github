"""Local gates for rckt-corp. Never submit local code to a SonarQube project."""
import hashlib
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request

TOOLS = {"lefthook": "2.3.2", "gitleaks": "8.30.1"}
VERSION = "1.15.0.19232"
DIGEST = {
    "macos-arm64": "3cf43359725533fa4691f3af853db96206348253b1db488f03bdc2e7a7da4fa2",
    "linux-x86-64": "7cebae73d428e0cb6d6370e49d6cfb3be4a38c41fb8d1c5ddb3da1ccf3b3c08a",
    "linux-arm64": "ab7c58f4a089d3b3e5ac1ee830dcb173598aa7a92f0f30407088a99b4a7389ff",
}
HOOKS = ("pre-commit", "pre-push")
BIN = Path.home() / ".local/bin"


def git(*args):
    return subprocess.check_output(["git", *args]).decode().strip()


def sonar_binary():
    found = shutil.which("sonar")
    binary = Path(found) if found else BIN / "sonar"
    if not binary.is_file():
        system = {"Darwin": "macos", "Linux": "linux"}.get(platform.system())
        arch = {"aarch64": "arm64", "x86_64": "x86-64"}.get(platform.machine(), platform.machine())
        target = f"{system}-{arch}"
        if target not in DIGEST:
            sys.exit("Install SonarQube CLI for this platform first.")
        BIN.mkdir(parents=True, exist_ok=True)
        url = f"https://binaries.sonarsource.com/Distribution/sonarqube-cli/{VERSION}/{system}/sonarqube-cli-{VERSION}-{target}.bin"
        with urllib.request.urlopen(url, timeout=90) as response:
            data = response.read()
        if hashlib.sha256(data).hexdigest() != DIGEST[target]:
            sys.exit("SonarQube CLI digest mismatch")
        with tempfile.NamedTemporaryFile(dir=BIN, delete=False) as tmp:
            tmp.write(data)
        Path(tmp.name).chmod(0o755)
        os.replace(tmp.name, binary)
    return str(binary)


def tool(name):
    if shutil.which(name) and not subprocess.run(
        [name, "version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    ).returncode:
        return name
    if not shutil.which("mise"):
        sys.exit(f"Install mise or {name} and retry.")
    spec = f"{name}@{TOOLS[name]}"
    subprocess.run(["mise", "install", spec], check=True)
    binary = subprocess.check_output(["mise", "which", "--tool", spec, name], text=True).strip()
    if name == "lefthook" and not shutil.which(name):
        BIN.mkdir(parents=True, exist_ok=True)
        (BIN / name).symlink_to(binary)
    return binary


def legacy_links(hook_dir, names):
    links = {}
    for name in names:
        current = hook_dir / name
        if current.is_symlink():
            if current.resolve() != Path(".git-hooks", name).resolve():
                sys.exit(f"Preserving custom hook link {current}.")
            links[current] = os.readlink(current)
        elif current.exists() and b"lefthook" not in current.read_bytes().lower():
            sys.exit(f"Preserving existing hook {current}. Chain it before installing.")
    return links


def install():
    hook_dir = Path(git("rev-parse", "--git-path", "hooks")).resolve()
    common = Path(git("rev-parse", "--git-common-dir")).resolve()
    if hook_dir != common / "hooks":
        sys.exit("Custom hooks directory detected. Chain the quality commands there before installing.")
    hook_dir.mkdir(exist_ok=True)
    names = list(HOOKS)
    if re.search(r"^commit-msg:", Path("lefthook.yml").read_text(), re.M):
        names.append("commit-msg")
    links = legacy_links(hook_dir, names)
    try:
        for link in links:
            link.unlink()
        subprocess.run([tool("lefthook"), "install", *names], check=True)
        for name in names:
            if not os.access(hook_dir / name, os.X_OK):
                sys.exit(f"{name} is not executable")
    finally:
        for link, target in links.items():
            if not os.path.lexists(link):
                link.symlink_to(target)


def snapshot_read(snapshot, name):
    if snapshot is None:
        return Path(name).read_text()
    return subprocess.check_output(["git", "show", f"{snapshot}:{name}"]).decode()


def snapshot_exists(snapshot, name):
    # Look in the snapshot being checked: a file staged but not yet committed is not in HEAD.
    if snapshot is None:
        return Path(name).exists()
    return subprocess.run(["git", "cat-file", "-e", f"{snapshot}:{name}"],
                          capture_output=True).returncode == 0


def wiring(snapshot=None):
    def read(name):
        return snapshot_read(snapshot, name)

    docs = read("AGENTS.md")
    key = read(".rckt/project").strip()
    read(".rckt/quality.py")
    if not re.fullmatch(r"[\w.:-]+", key):
        sys.exit("Invalid project key")
    for command in ("sonar qg status -p ", "sonar list issues -p "):
        if command + key not in docs:
            sys.exit("Restore SonarQube instructions in AGENTS.md")
    props = "sonar-project.properties"
    if snapshot_exists(snapshot, props):
        keys = re.findall(r"^sonar\.projectKey\s*=\s*(\S+)", read(props), re.M)
        if keys and keys != [key]:
            sys.exit("SonarQube project key mismatch")
    config = read("lefthook.yml")
    for name in HOOKS:
        section = re.search(rf"^{name}:\n((?:[ \t].*\n|\n|#.*\n)*)", config, re.M)
        if not section or f"run: python3 .rckt/quality.py {name}\n" not in section[1]:
            sys.exit(f"Missing {name} quality gate")


def is_commit(oid):
    return subprocess.run(["git", "cat-file", "-e", f"{oid}^{{commit}}"], capture_output=True).returncode == 0


def is_ancestor(old, tip):
    return subprocess.run(["git", "merge-base", "--is-ancestor", old, tip], capture_output=True).returncode == 0


def pushed_refs(hook):
    # Only the pre-push hook gets refs on stdin. Reading it elsewhere can block forever.
    if not hook or sys.stdin.isatty():
        return []
    return [line for line in sys.stdin.read().splitlines() if line.strip()]


def ranges(hook=True):
    lines = pushed_refs(hook)
    if not lines:
        yield ["HEAD", "--not", "--remotes"]
    for line in lines:
        _, tip, _, old = line.split()
        if not all(re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid) for oid in (tip, old)):
            sys.exit("Invalid push refs")
        if not int(tip, 16):
            continue
        if int(old, 16) and is_ancestor(old, tip):
            yield [f"{old}..{tip}"]
        else:
            # A new branch, or one rewritten by a rebase: old..tip would reach every commit the new base
            # brought in. Check only what neither a remote branch nor the replaced tip already has.
            yield [tip, "--not", "--remotes=origin", *([old] if int(old, 16) and is_commit(old) else [])]


def scan(stage, hook=True):
    sonar = sonar_binary()
    leaks = tool("gitleaks")
    auth = subprocess.run([sonar, "auth", "status"], capture_output=True)
    if auth.returncode:
        if b"No saved connection" not in auth.stdout + auth.stderr or os.getenv("RCKT_REQUIRE_SONAR") == "1":
            sys.exit("Sonar authentication failed. Run sonar auth login -s https://sonarqube.rckt.tech")
        print("No Sonar login. Running mandatory offline checks only.", file=sys.stderr)
    for refs in ([[]] if stage == "pre-commit" else ranges(hook)):
        if refs:
            wiring(refs[0].split("..")[-1])
            args = ["log", "--format=", "--diff-merges=first-parent", *refs]
            options = ["--log-opts=" + " ".join(["--diff-merges=first-parent", *refs])]
        else:
            wiring("")
            args = ["diff", "--cached"]
            options = ["--staged"]
        result = subprocess.run(["git", *args, "--check", "--no-ext-diff", "--no-textconv", "--"],
                                stdout=subprocess.DEVNULL)
        if result.returncode:
            sys.exit("Git whitespace or conflict check failed. Inspect git diff --cached --check or git log --check.")
        subprocess.run([leaks, "git", "--redact", "--no-banner", *options], check=True)
        if not auth.returncode:
            scan_added(sonar, args)


def scan_added(sonar, args):
    # A distinct marker excludes +++ filename headers without dropping real
    # source lines beginning with ++. Git log also prefixes its short diff.
    patch = subprocess.check_output([
        "git", *args, "-p", "-U0", "--no-color", "--output-indicator-new=>",
        "--no-ext-diff", "--no-textconv", "--",
    ])
    added = b"\n".join(line[1:] for line in patch.splitlines() if line.startswith(b">"))
    if added and subprocess.run([sonar, "analyze", "secrets", "--stdin"],
                                input=added, capture_output=True).returncode:
        sys.exit("Sonar reported secrets or failed to scan. Review the changed files locally.")


def main():
    operation = sys.argv[1] if len(sys.argv) == 2 else "help"
    if operation not in HOOKS:
        wiring()
    if operation == "install":
        tool("lefthook")
        tool("gitleaks")
        subprocess.run([sonar_binary(), "--version"], check=True)
        install()
    elif operation in HOOKS:
        scan(operation)
    elif operation == "check":
        scan("pre-commit")
        scan("pre-push", hook=False)
    elif operation == "verify":
        print("SonarQube instructions, project mapping and hook commands verified.")
    else:
        sys.exit("Expected install, verify, check, pre-commit or pre-push")


if __name__ == "__main__":
    main()

# TODO: Remove this temporary SonarQube merge queue probe.
