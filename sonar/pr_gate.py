"""Prepare `sonarqube / pr-gate`: decide whether a pull request is scanned, and with which settings.

Standard library only. sonar-analysis.yml runs this file from its own revision
of rckt-corp/.github. The pull request's tree is attacker-controlled data: this
script reads it with git plumbing only (hooks, external diff and textconv off)
and never executes or imports anything from it. Every error fails the check.

Modes:
  prepare  (default) re-check the event, cross-check the PR against the OIDC
           claims, apply the docs-only scope rule to the PR's diff against its own
           base branch, and build the scanner settings from MAIN's
           sonar-project.properties, narrowed to the files the pull request
           changed. The base can be any branch, such as the layer below in a
           stack. Main keeps full scans.
  place    copy downloaded coverage artifacts into the checkout without
           following links or writing into .git.
"""
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import NamedTuple

TITLE = "sonarqube / pr-gate"
SWITCH = "SONAR_PR_GATE"
AUDIENCE = "rckt-sonar-ci"
ANALYSIS = "rckt-corp/.github/.github/workflows/sonar-analysis.yml@"
# The only branch whose files are reviewed, so the only one the scanner settings may come from.
MAIN = "main"
# Where the checkout keeps the fetched branches, and where the scanner looks for sonar.pullrequest.base.
ORIGIN = "refs/remotes/origin/"
# Other places the scanner looks for that name. A branch foo would answer for a base called origin/foo.
ALIASES = ("refs/heads/", "refs/remotes/", "refs/remotes/upstream/")
PULL_REQUEST = "pull_request"
SHA = re.compile(r"[0-9a-f]{40}")
PULL_REF = re.compile(r"refs/pull/(\d{1,10})/merge")
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
PROPERTIES = "sonar-project.properties"
TIMEOUT = 20
# Must match the docs-only rule in sonar-analysis.yml's analyze job (test_pr_gate checks it).
DOCS = re.compile(rb"(?i)(?:docs/.*[.](?:md|rst|txt)|(?:changelog|contributing|code_of_conduct|security)[.]md|license(?:[.](?:md|txt))?)")
TESTS = "sonar.tests"
INCLUSIONS = "sonar.inclusions"
TEST_INCLUSIONS = "sonar.test.inclusions"
# Must match the defaults analyze writes when a repository has no sonar-project.properties.
DEFAULTS = {
    "sonar.sources": ".",
    "sonar.exclusions": "**/.git/**,**/node_modules/**,**/.venv/**,**/.terraform/**,**/.dart_tool/**,"
                        "**/.build/**,**/DerivedData/**,**/dist/**,**/coverage/**,**/vendor/**,**/*.p12,"
                        "**/*.cer,**/*.mobileprovision,**/*.provisionprofile,**/*.key,**/*.pem,**/*.p8,"
                        "**/*.jks,**/*.keystore,**/certs/**,**/profiles/**,**/*.pfx,**/*.der,**/*.pkcs12,"
                        "**/*.asc,**/*.gpg,**/*.kdbx,**/*.tfstate,**/.env*",
}
# Keys copied from main's sonar-project.properties. They choose what
# is analysed and where coverage reports are; none of them names a host, a
# token, a project, an executable or a scanner switch. Every other key is
# dropped and logged (for example sonar.projectKey, sonar.host.url,
# sonar.scm.disabled, sonar.typescript.node, sonar.qualitygate.*).
ALLOWED = frozenset({
    "sonar.sources",
    TESTS,
    INCLUSIONS,
    "sonar.exclusions",
    TEST_INCLUSIONS,
    "sonar.test.exclusions",
    "sonar.coverage.exclusions",
    "sonar.cpd.exclusions",
    "sonar.sourceEncoding",
    "sonar.python.version",
    "sonar.typescript.tsconfigPath",
    "sonar.typescript.tsconfigPaths",
    "sonar.go.coverage.reportPaths",
    "sonar.javascript.lcov.reportPaths",
    "sonar.typescript.lcov.reportPaths",
    "sonar.python.coverage.reportPaths",
    "sonar.coverage.jacoco.xmlReportPaths",
    "sonar.dart.lcov.reportPaths",
})
WHITESPACE = " \t\f"
UNESCAPES = {"t": "\t", "n": "\n", "r": "\r", "f": "\f"}
ESCAPES = {"\\": "\\\\", "\t": "\\t", "\n": "\\n", "\r": "\\r", "\f": "\\f"}
GIT = ("git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")
ARTIFACTS = 4
UTF8 = "utf-8"
ASCII = "ascii"
UTF16 = "utf-16-le"
SURROGATES = "surrogatepass"
# The workflow's decision step prints this same message (test_pr_gate checks it).
FORK = ("Pull requests from forks can't be analysed: they get no OIDC token. A maintainer must push "
        "the commit to a branch in this repository and open the pull request from there.")
# An artifact may not create these anywhere: they change what git or the scanner reads.
PROTECTED = frozenset({".gitignore", ".gitattributes", PROPERTIES})
SYMLINK = b"120000"
# The only names passed to the scanner as exact patterns: ASCII letters, digits and this punctuation, without
# "/" , "=", "&", "#", "'" or a space in front. The scanner gives other names a meaning of their own (file:x, {b64}x)
# or matches them with nothing (:x, 1:x, and non-ASCII names when the runner sets no UTF-8 locale), and a file it
# doesn't match is silently left out of the scan.
EXACT = re.compile(r"[\w.()\[\]@+-](?:[\w.()\[\]@+/=&#' -]*[\w.()\[\]@+/=&#'-])?", re.ASCII)
UNREADABLE = re.compile(r"[\"\\$\x00-\x1f\x7f]")
WILDCARDS = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}
# An inclusion that matches no file, for a PR that changes only the other kind.
NOTHING = "no-changed-file-of-this-kind"
# The scanner finds a Go file's import path, which Go coverage uses, only through an indexed go.mod.
GO_MODULES = "**/go.mod"
# The encoded settings travel in one environment variable, which Linux limits to 128 KiB.
MAX_ENCODED = 120_000
# Base branch names the scanner is sure to read as we do. When it can't find the branch it only warns, reports no
# line as new and the quality gate passes, so a name it could mangle (non-ASCII, ${...}) must fail here instead.
BRANCH = re.compile(r"[\w./@+#=,-]+", re.ASCII)
GIT_DIR = ".git"


class Closed(Exception):
    """The state could not be established, so the check fails closed."""


class PullRequest(NamedTuple):
    number: int
    branch: str
    base: str
    base_sha: str
    head: str


# Event, kill switch and fork decision ------------------------------------------------------------

def decide(switch, event_name, event, repository):
    """Return (action, message). action is off, queue or scan; everything else fails closed.

    The workflow makes the same decision before any network call, checkout or
    token request. This re-check runs after the script is loaded and must agree.
    """
    if (switch or "").lower() == "off":
        return "off", (f"SonarQube PR gate is disabled by the org variable {SWITCH}=off. "
                       "Passing without analysis.")
    if event_name == "merge_group":
        return "queue", ("The PR-level gate ran on the pull request; sonarqube / main-health "
                         "guards the merge queue. Passing without analysis.")
    if event_name != PULL_REQUEST:
        raise Closed(f"pr-gate only checks pull requests and merge groups, not {event_name or 'unknown'} events")
    pull = event.get(PULL_REQUEST) or {}
    if ((pull.get("head") or {}).get("repo") or {}).get("full_name") != repository:
        raise Closed(FORK)
    return "scan", "Analysing the pull request."


# Docs-only scope rule ----------------------------------------------------------------------------

def functional(path, include_readme):
    """True when a changed path (bytes) can change analysis results."""
    if path.lower() == b"readme.md":
        return include_readme
    return not DOCS.fullmatch(path)


def needs_scan(stdout, include_readme):
    """Apply the docs-only rule to `git diff --name-only -z` output."""
    return any(functional(path, include_readme) for path in stdout.split(b"\0") if path)


def git_env():
    """Environment for git over the PR tree: no system or global config, no prompts."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0"})
    return env


def ascii_text(data):
    return data.decode(ASCII, "replace").strip()


def run_git(args, cwd):
    return subprocess.run([*GIT, *args], cwd=cwd, env=git_env(), stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)


def contains(workspace, commit, ancestor, git):
    """True when ancestor is in commit's history. False when it isn't, or isn't in the checkout."""
    return git(["merge-base", "--is-ancestor", ancestor, commit], workspace).returncode == 0


def starting_commit(workspace, pr, git=run_git):
    """Return the commit the PR's own changes start from: the merge base of its head and its base branch.

    The base branch is read as fetched now, as the scanner does, so a rerun sees
    where it is today. In a stack it is the layer below, which can be rebased,
    merged or deleted at any time. Anything but one clear starting commit fails.
    """
    if git(["rev-parse", "--verify", "--quiet", f"{ORIGIN}{pr.base}^{{commit}}"], workspace).returncode != 0:
        raise Closed(f"the base branch {pr.base} no longer exists. It was probably merged or deleted. "
                     "Point the pull request at an existing branch, then push to it")
    if any(git(["show-ref", "--verify", "--quiet", other + pr.base], workspace).returncode == 0 for other in ALIASES):
        raise Closed(f"the base branch name {pr.base} also names another branch in the checkout, so the scanner "
                     "could compare with the wrong one. Rename the base branch")
    found = ascii_text(git(["merge-base", "--all", f"{ORIGIN}{pr.base}", pr.head], workspace).stdout)
    if not SHA.fullmatch(found):
        raise Closed(f"the pull request and its base branch {pr.base} have no single common commit. "
                     f"Rebase the pull request on {pr.base}, then push")
    if found == pr.head:
        raise Closed(f"the base branch {pr.base} already contains the pull request's head, so its own changes "
                     "are unknown. Push a new commit, or point the pull request at another branch and push")
    if contains(workspace, pr.head, pr.base_sha, git) and not contains(workspace, found, pr.base_sha, git):
        # The PR was built on a commit its base branch has since dropped: the diff would include the layer below.
        raise Closed(f"the base branch {pr.base} was rewritten after this pull request was built on it. "
                     f"Rebase the pull request on {pr.base}, then push")
    return found


def pull_request_diff(workspace, start, head, git, *options):
    """Return the `-z` path list of the PR's own changes."""
    diff = git(["diff", "--no-ext-diff", "--no-textconv", "--name-only", "--no-renames", "-z", *options,
                start, head, "--"], workspace)
    if diff.returncode != 0:
        raise Closed(f"cannot compare the pull request head with {start}. Rerun the check")
    return diff.stdout


def scope(workspace, start, head, include_readme, git=run_git):
    """Return True when the PR diff needs a scan."""
    return needs_scan(pull_request_diff(workspace, start, head, git), include_readme)


# Changed files only --------------------------------------------------------------------------------

def changed_files(workspace, start, head, git=run_git):
    """Return the files the PR adds or changes, or None when they can't be listed as exact scanner patterns."""
    stdout = pull_request_diff(workspace, start, head, git, "--diff-filter=d")
    try:
        names = [raw.decode(UTF8) for raw in stdout.split(b"\0") if raw]
    except UnicodeDecodeError:
        return None
    return names if all(EXACT.fullmatch(name) for name in names) else None


def tree_entries(workspace, revision, git):
    """Read tracked paths and modes without following links."""
    result = git(["ls-tree", "-r", "-z", revision], workspace)
    if result.returncode:
        return None
    try:
        return {raw.decode(UTF8): metadata.split()[0]
                for entry in result.stdout.split(b"\0") if entry
                for metadata, raw in [entry.split(b"\t", 1)]}
    except (ValueError, IndexError):
        return None


def helm_context(workspace, start, head, names, git=run_git):
    """Include tracked chart context for changed paths, or fall back to a full scan."""
    try:
        paths = [p.decode(UTF8) for p in pull_request_diff(workspace, start, head, git).split(b"\0") if p]
    except UnicodeDecodeError:
        return None
    if not all(EXACT.fullmatch(p) for p in paths):
        return None
    trees = [tree_entries(workspace, revision, git) for revision in (start, head)]
    if any(tree is None for tree in trees):
        return None
    charts = {p.rpartition("/")[0] for tree in trees for p in tree
              if p == "Chart.yaml" or p.endswith("/Chart.yaml")}
    impacted = {root for root in charts for path in paths if not root or path.startswith(root + "/")}
    sources = set(names)
    for path, mode in trees[1].items():
        if any(not root or path.startswith(root + "/") for root in impacted):
            if mode not in (b"100644", b"100755") or not EXACT.fullmatch(path):
                return None
            sources.add(path)
    return sorted(sources)


def pattern_regex(pattern):
    """Translate a scanner path pattern: ** crosses directories, * and ? stay inside one."""
    out = []
    for token in re.findall(r"\*\*/|\*\*|\*|\?|[^*?]+", pattern.lstrip("/")):
        out.append(WILDCARDS.get(token) or re.escape(token))
    return re.compile("".join(out), re.DOTALL)


def matching(names, patterns):
    """Return the names any of the comma-separated patterns match, or None when they can't be read safely."""
    found = [pattern.strip() for pattern in patterns.split(",")]
    if any(not pattern or pattern.endswith("/") or UNREADABLE.search(pattern) or pattern.startswith("{")
           or pattern.lower().startswith("file:") for pattern in found):
        return None
    regexes = [pattern_regex(pattern) for pattern in found]
    return [name for name in names if any(regex.fullmatch(name) for regex in regexes)]


def below(names, roots):
    """Return the names in any of the comma-separated directories (or files), or None when they can't be read."""
    found = [root.strip().removeprefix("./").rstrip("/") for root in roots.split(",")]
    if any(not root or not EXACT.fullmatch(root) or ".." in root.split("/") for root in found):
        return None
    return [name for name in names if any(root in (".", name) or name.startswith(root + "/") for root in found)]


def source_context(settings, names, source_names):
    """Exclude unchanged test files from expanded source context."""
    if source_names == names or not (TESTS in settings or TEST_INCLUSIONS in settings):
        return source_names
    extra_tests = below(sorted(set(source_names) - set(names)), settings.get(TESTS, "."))
    if extra_tests is not None and TEST_INCLUSIONS in settings:
        extra_tests = matching(extra_tests, settings[TEST_INCLUSIONS])
    if extra_tests is None:
        return None
    extra_tests = set(extra_tests)
    return [name for name in source_names if name not in extra_tests]


def narrow(settings, names, source_names=None):
    """Return settings that index only the named files, or None to scan the whole tree.

    Main's own inclusions still apply: a file must be named and match
    them. Exclusions are separate settings and still win.

    The scanner also treats every test inclusion as an exclusion for sources, so
    a changed source file named there would not be analysed at all. Only files
    that are tests by main's settings may be listed as test inclusions.
    """
    narrowed = dict(settings)
    source_names = source_context(settings, names, names if source_names is None else source_names)
    if source_names is None:
        return None
    if INCLUSIONS in settings:
        sources = matching(source_names, settings[INCLUSIONS])
    else:
        sources = source_names + [GO_MODULES] * any(name.endswith(".go") for name in source_names)
    if sources is None:
        return None
    narrowed[INCLUSIONS] = ",".join(sources) or NOTHING
    if TESTS in settings or TEST_INCLUSIONS in settings:
        tests = below(names, settings.get(TESTS, "."))
        if tests is not None and TEST_INCLUSIONS in settings:
            tests = matching(tests, settings[TEST_INCLUSIONS])
        if tests is None:
            return None
        narrowed[TEST_INCLUSIONS] = ",".join(tests) or NOTHING
    return narrowed if len(encoded(narrowed)) <= MAX_ENCODED else None


# sonar-project.properties ------------------------------------------------------------------------

def continues(line):
    """True when a natural line ends in an odd number of backslashes."""
    return (len(line) - len(line.rstrip("\\"))) % 2 == 1


def logical_lines(text):
    """Yield the logical lines of a .properties file, as java.util.Properties reads them.

    Comment and blank lines are skipped. A line ending in an odd number of
    backslashes continues on the next line, whose leading whitespace is dropped.
    """
    pending = None
    for natural in re.split(r"\r\n|\r|\n", text):
        stripped = natural.lstrip(WHITESPACE)
        if pending is None and (not stripped or stripped[0] in "#!"):
            continue
        line = stripped if pending is None else pending + stripped
        if continues(line):
            pending = line[:-1]
        else:
            pending = None
            yield line
    if pending is not None:
        yield pending


def unescape(text):
    """Resolve .properties escapes: \\t \\n \\r \\f, \\uXXXX, and \\x for any other x."""
    out, index = [], 0
    while index < len(text):
        char = text[index]
        index += 1
        if char != "\\":
            out.append(char)
            continue
        if index == len(text):
            break
        char = text[index]
        index += 1
        if char == "u":
            digits = text[index:index + 4]
            if not re.fullmatch(r"[0-9a-fA-F]{4}", digits):
                raise Closed(f"{PROPERTIES} has a malformed \\uxxxx escape")
            out.append(chr(int(digits, 16)))
            index += 4
        else:
            out.append(UNESCAPES.get(char, char))
    # Java strings are UTF-16: an escaped surrogate pair is one character.
    return "".join(out).encode(UTF16, SURROGATES).decode(UTF16, SURROGATES)


def split_entry(line):
    """Split a logical line into (key, value). The key ends at an unescaped =, : or whitespace."""
    index, escaped = 0, False
    while index < len(line):
        char = line[index]
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char in "=:" or char in WHITESPACE:
            break
        index += 1
    rest = line[index:].lstrip(WHITESPACE)
    if rest[:1] in ("=", ":"):
        rest = rest[1:].lstrip(WHITESPACE)
    return unescape(line[:index]), unescape(rest)


def parse_properties(text):
    """Return {key: value}. A repeated key keeps its last value, as Java does."""
    return dict(map(split_entry, logical_lines(text)))


def allowlisted(properties):
    """Return (kept settings, sorted dropped keys)."""
    kept = {key: value for key, value in properties.items() if key in ALLOWED}
    return kept, sorted(key for key in properties if key not in ALLOWED)


def surrogates(char):
    data = char.encode("utf-16-be", SURROGATES)
    return "".join(f"\\u{int.from_bytes(data[i:i + 2], 'big'):04X}" for i in range(0, len(data), 2))


def escape(text, key):
    """Escape a key or value for a .properties file, in ASCII so its encoding can't matter."""
    out = []
    for index, char in enumerate(text):
        if char == " ":
            out.append("\\ " if key or index == 0 else " ")
        elif char in ESCAPES:
            out.append(ESCAPES[char])
        elif char in "=:#!":
            out.append("\\" + char)
        elif " " < char < "\x7f":
            out.append(char)
        else:
            out.append(surrogates(char))
    return "".join(out)


def encoded(settings):
    """Return the settings as the base64 text the scan step decodes."""
    return base64.b64encode(render(settings).encode(ASCII)).decode(ASCII)


def render(settings):
    lines = ["# Generated by sonar-analysis.yml pr-gate from main. The PR's copy is ignored."]
    lines.extend(escape(key, True) + "=" + escape(settings[key], False) for key in sorted(settings))
    return "\n".join(lines) + "\n"


def main_properties(workspace, git=run_git):
    """Return the text of sonar-project.properties at main's tip, or None when main has none.

    Never from the PR's base branch: in a stack that is the layer below, which
    nobody has reviewed. The tip rather than the merge base with main, because
    the author picks the merge base and could pick one with looser settings.
    """
    tip = ORIGIN + MAIN
    listing = git(["ls-tree", "-z", tip, "--", PROPERTIES], workspace)
    if listing.returncode != 0:
        raise Closed(f"{MAIN} is not in the checkout")
    entry = listing.stdout.rstrip(b"\0")
    if not entry:
        return None
    if not re.match(rb"100(?:644|755) blob ", entry):
        raise Closed(f"{PROPERTIES} on {MAIN} is not a regular file")
    blob = git(["cat-file", "blob", f"{tip}:{PROPERTIES}"], workspace)
    if blob.returncode != 0:
        raise Closed(f"cannot read {PROPERTIES} on {MAIN}")
    return blob.stdout.decode(UTF8, "replace")


def scanner_settings(text):
    """Return (settings for the scanner, dropped keys): the analyze defaults plus main's allowlisted keys."""
    kept, dropped = allowlisted(parse_properties(text)) if text is not None else ({}, [])
    return {**DEFAULTS, **kept}, dropped


# Pull request parameters -------------------------------------------------------------------------

def check_identity(claims, repository):
    workflow, revision = claims.get("job_workflow_ref") or "", claims.get("job_workflow_sha") or ""
    if not workflow.startswith(ANALYSIS) or not SHA.fullmatch(revision):
        raise Closed(f"unexpected workflow identity {workflow!r}")
    if claims.get("repository") != repository:
        raise Closed("OIDC repository claim does not match GITHUB_REPOSITORY")


def check_base(pull, claims, env):
    """Return (base branch, base sha) from the event, cross-checked with the OIDC claims and the runner.

    GitHub runs the workflows of a stacked PR as if it targeted the stack's
    base, and doesn't say which of the two branches base_ref names there.
    Either is accepted; the event's own base is the one compared with.
    """
    base = pull.get("base") or {}
    branch = base.get("ref") or ""
    known = {branch, ((pull.get("stack") or {}).get("base") or {}).get("ref")} - {"", None}
    if not known.issuperset((env.get("GITHUB_BASE_REF"), claims.get("base_ref"))):
        raise Closed("the pull request's base branch differs between the event, the OIDC claims and GITHUB_BASE_REF")
    if not BRANCH.fullmatch(branch):
        raise Closed(f"the base branch name {branch!r} has characters the scanner may misread; rename the branch")
    if not SHA.fullmatch(base.get("sha") or ""):
        raise Closed("pull request event has no valid base sha")
    return branch, base["sha"]


def check_head(pull, env):
    head = pull.get("head") or {}
    branch = env.get("GITHUB_HEAD_REF") or ""
    if not branch or branch != head.get("ref") or CONTROL.search(branch):
        raise Closed("GITHUB_HEAD_REF is missing or does not match the event's head ref")
    if "${" in branch:
        # The scanner expands ${...} placeholders; a branch name must not read other settings.
        raise Closed("branch names containing ${ are not supported; rename the branch")
    if not SHA.fullmatch(head.get("sha") or ""):
        raise Closed("pull request event has no valid head sha")
    return branch, head["sha"]


def pull_request_parameters(event, claims, env):
    """Return the sonar.pullrequest.* inputs, cross-checked between the event, OIDC and the runner."""
    pull = event.get(PULL_REQUEST) or {}
    number = pull.get("number")
    if type(number) is not int or number <= 0:
        raise Closed("pull request event has no number")
    ref = claims.get("ref") or ""
    match = PULL_REF.fullmatch(ref)
    if claims.get("event_name") != PULL_REQUEST or not match or int(match[1]) != number:
        raise Closed(f"OIDC ref {ref!r} is not refs/pull/{number}/merge")
    base, base_sha = check_base(pull, claims, env)
    branch, head = check_head(pull, env)
    return PullRequest(number, branch, base, base_sha, head)


def oidc_claims(env, fetch=None):
    """Request an OIDC token for the broker audience and return its (unverified) claims."""
    try:
        request = urllib.request.Request(env["ACTIONS_ID_TOKEN_REQUEST_URL"] + "&audience=" + AUDIENCE,
                                         headers={"Authorization": "Bearer " + env["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]})
    except KeyError as exc:
        raise Closed("no OIDC token: the caller must grant id-token: write") from exc
    try:
        jwt = ((fetch or fetch_json)(request) or {}).get("value")
        print("::add-mask::" + jwt)
        part = jwt.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (OSError, ValueError, TypeError, AttributeError, IndexError) as exc:
        raise Closed(f"cannot read the OIDC token: {type(exc).__name__}") from exc


def fetch_json(request):
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return json.loads(response.read())


# Coverage artifacts ------------------------------------------------------------------------------

def safe_parts(text):
    """Return the parts of a relative path inside the workspace, refusing .., absolute paths and .git."""
    if not text or "\0" in text or "\\" in text or text.startswith("/"):
        raise Closed(f"artifact path {text!r} must be a relative path inside the workspace")
    parts = tuple(part for part in text.split("/") if part not in ("", "."))
    if any(part == ".." or part.lower() == GIT_DIR for part in parts):
        raise Closed(f"artifact path {text!r} must stay inside the workspace and outside .git")
    return parts


def artifact_inputs(env):
    """Return [(index, artifact name, path parts)] for every configured artifact."""
    found = []
    for index in range(1, ARTIFACTS + 1):
        name = env.get(f"ARTIFACT{index}") or ""
        if name:
            found.append((index, name, safe_parts(env.get(f"PATH{index}") or ".")))
    return found


def directory(root, parts):
    """Create root/parts one level at a time, refusing links and .git, and return it."""
    current = root
    for part in parts:
        if part.lower() == GIT_DIR:
            raise Closed("artifact would write into .git")
        current = current / part
        if current.is_symlink() or (current.exists() and not current.is_dir()):
            raise Closed(f"artifact destination {current} is not a plain directory")
        if not current.exists():
            current.mkdir()
    return current


def check_destination(parts, tracked):
    """Refuse an artifact file at a protected name, under .git, or at or under a path tracked at the PR head."""
    name = "/".join(parts)
    if parts[-1].lower() in PROTECTED or any(part.lower() == GIT_DIR for part in parts):
        raise Closed(f"artifact file {name!r} has a name that changes what git or the scanner reads")
    if any("/".join(parts[:end]) in tracked for end in range(1, len(parts) + 1)):
        raise Closed(f"artifact file {name!r} would replace a file tracked by the pull request")


def copy_file(source, destination):
    """Create destination as a new file. An existing file or link there fails closed."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    try:
        descriptor = os.open(destination, flags, 0o644)
    except FileExistsError as exc:
        raise Closed(f"artifact destination {destination} already exists") from exc
    with open(source, "rb") as reader, os.fdopen(descriptor, "wb") as writer:
        shutil.copyfileobj(reader, writer)


def place(source, root, parts, tracked):
    """Copy regular files under source into root/parts. Links in the artifact are skipped. Returns a count."""
    copied = 0
    for current, subdirs, files in os.walk(source):
        relative = Path(current).relative_to(source).parts
        subdirs[:] = [name for name in subdirs if not os.path.islink(os.path.join(current, name))]
        for name in files:
            path = os.path.join(current, name)
            if os.path.islink(path):
                print(f"Skipping {json.dumps(os.path.relpath(path, source))} in the artifact: not a plain file.")
                continue
            check_destination((*parts, *relative, name), tracked)
            copy_file(path, directory(root, (*parts, *relative)) / name)
            copied += 1
    return copied


def index_entries(root, git=run_git):
    """Return {path: mode} for every file tracked at the PR head (the checkout's index)."""
    listing = git(["ls-files", "--stage", "-z"], root)
    if listing.returncode != 0:
        raise Closed("cannot list the files tracked by the pull request")
    entries = {}
    for record in listing.stdout.split(b"\0"):
        meta, _, path = record.partition(b"\t")
        if path:
            entries[os.fsdecode(path)] = meta.split(b" ")[0]
    return entries


def check_tracked_tree(root, entries, git=run_git):
    """Fail closed unless the only change to tracked files is the deletion of tracked symbolic links.

    Compares contents, not cached file metadata, so a rewritten but identical file is not a change.
    """
    diff = git(["diff", "--name-status", "-z", "--no-renames", "--no-ext-diff", "--no-textconv",
                "--ignore-submodules=all"], root)
    if diff.returncode != 0:
        raise Closed("cannot compare the checkout with the pull request head")
    fields = diff.stdout.split(b"\0")
    changed = []
    for state, raw in zip(fields[0::2], fields[1::2]):
        path = os.fsdecode(raw)
        if state != b"D" or entries.get(path) != SYMLINK:
            changed.append(path)
    if changed:
        raise Closed(f"tracked files changed after checkout: {', '.join(sorted(changed)[:5])}")


REGULAR_MODES = frozenset({b"100644", b"100755"})
SHA256_HEX = 64
NEUTRAL_ATTRIBUTES = "* -text -ident -filter !working-tree-encoding !eol\n"


def raw_checkout(workspace, git=run_git):
    """Rewrite every tracked file as its committed bytes, whatever the PR's .gitattributes say.

    A PR's attributes decide how checkout writes files (working-tree-encoding, ident, eol, filters),
    so the scanned bytes could differ from the reviewed blobs. info/attributes takes precedence over
    every .gitattributes file. read-tree drops the index's cached file metadata, so checkout-index
    rewrites every entry rather than skipping the ones that look unchanged. Each regular file is
    then hashed and compared with its blob, failing closed on any difference.
    """
    located = git(["rev-parse", "--git-path", "info/attributes"], workspace)
    if located.returncode != 0:
        raise Closed("cannot locate the checkout's attributes file")
    target = Path(workspace, os.fsdecode(located.stdout.strip()))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(NEUTRAL_ATTRIBUTES, encoding=ASCII)
    if git(["read-tree", "HEAD"], workspace).returncode != 0:
        raise Closed("cannot reset the index to the pull request head")
    if git(["checkout-index", "-f", "-a"], workspace).returncode != 0:
        raise Closed("cannot rewrite the pull request tree from its committed contents")
    check_committed_bytes(workspace, git)


def blob_id(data, length):
    """Return the git blob id of data for a repository whose object ids have this many hex digits."""
    blob = b"blob %d\0" % len(data) + data
    if length == SHA256_HEX:
        return hashlib.sha256(blob).hexdigest()
    # git object ids are SHA-1 here: this names a blob, it does not protect anything.
    return hashlib.sha1(blob, usedforsecurity=False).hexdigest()


def check_committed_bytes(workspace, git=run_git):
    """Fail closed unless every tracked regular file holds exactly its committed blob."""
    listing = git(["ls-files", "--stage", "-z"], workspace)
    if listing.returncode != 0:
        raise Closed("cannot list the files tracked by the pull request")
    differing = []
    for record in filter(None, listing.stdout.split(b"\0")):
        meta, _, raw = record.partition(b"\t")
        mode, blob = meta.split(b" ")[:2]
        if mode not in REGULAR_MODES:
            continue
        path = Path(workspace, os.fsdecode(raw))
        expected = blob.decode(ASCII)
        if path.is_symlink() or not path.is_file() or blob_id(path.read_bytes(), len(expected)) != expected:
            differing.append(os.fsdecode(raw))
    if differing:
        raise Closed(f"checked-out bytes differ from the committed blobs: {', '.join(sorted(differing)[:5])}")


def remove_symlinks(workspace):
    """Delete every symbolic link in the PR tree so neither the scanner nor artifacts follow one."""
    removed = 0
    for current, subdirs, files in os.walk(workspace):
        if os.path.samefile(current, workspace):
            subdirs[:] = [name for name in subdirs if name != GIT_DIR]
        for name in [*subdirs, *files]:
            path = os.path.join(current, name)
            if os.path.islink(path):
                os.unlink(path)
                removed += 1
        subdirs[:] = [name for name in subdirs if os.path.isdir(os.path.join(current, name))]
    return removed


# Entry points ------------------------------------------------------------------------------------

def output(env, **values):
    with open(env["GITHUB_OUTPUT"], "a", encoding=UTF8) as out:
        for key, value in values.items():
            out.write(f"{key}={value}\n")


def summary(env, text):
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a", encoding=UTF8) as handle:
            handle.write("### SonarQube pull request gate\n\n" + text + "\n")


def checked_out(workspace, head, git):
    result = git(["rev-parse", "--verify", "HEAD^{commit}"], workspace)
    if result.returncode != 0 or ascii_text(result.stdout) != head:
        raise Closed(f"the checkout is not the pull request head {head}")


def skip(env, pr, message):
    print(f"::notice title={TITLE}::{message}")
    summary(env, f"Pull request #{pr.number} at {pr.head}: {message}")
    return {"scan": "false"}


def prepare(env, event, claims, git=run_git):
    """Return the step outputs for a pull request that the workflow decided to scan."""
    repository = env.get("GITHUB_REPOSITORY", "")
    action, _ = decide(env.get(SWITCH), env.get("GITHUB_EVENT_NAME", ""), event, repository)
    if action != "scan":
        raise Closed(f"the workflow decided to scan but the re-check says {action}")
    check_identity(claims, repository)
    pr = pull_request_parameters(event, claims, env)
    artifact_inputs(env)
    workspace = env["GITHUB_WORKSPACE"]
    checked_out(workspace, pr.head, git)
    start = starting_commit(workspace, pr, git)
    if not scope(workspace, start, pr.head, env.get("INCLUDE_README") == "true", git):
        return skip(env, pr, "Documentation only or unchanged tree. Skipping SonarQube.")
    names = changed_files(workspace, start, pr.head, git)
    context = None if names is None else helm_context(workspace, start, pr.head, names, git)
    if names == [] and context == []:
        return skip(env, pr, "The pull request only deletes files, so it has no code to analyse. Skipping SonarQube.")
    settings, dropped = scanner_settings(main_properties(workspace, git))
    narrowed = None if context is None else narrow(settings, names, context)
    if narrowed is None:
        print("The changed files can't be passed to the scanner as exact paths. Scanning the whole tree.")
    else:
        settings = narrowed
        print(f"Scanning only the {len(names)} file(s) this pull request adds or changes.")
    for key in dropped:
        print(f"Dropping {json.dumps(key)} from main's {PROPERTIES}: not in the pr-gate allowlist.")
    raw_checkout(workspace, git)
    removed = remove_symlinks(workspace)
    if removed:
        print(f"Removed {removed} symbolic link(s) from the pull request tree before analysis.")
    return {"scan": "true", "pr": str(pr.number), "base": pr.base, "head": pr.head, "properties": encoded(settings)}


def place_artifacts(env, git=run_git):
    """Copy each downloaded artifact from its staging directory into the workspace, then check the tree."""
    root, staging = Path(env["GITHUB_WORKSPACE"]), Path(env["STAGING"])
    entries = index_entries(root, git)
    tracked = frozenset(entries)
    for index, name, parts in artifact_inputs(env):
        source = staging / str(index)
        if not source.is_dir():
            if env.get("OPTIONAL") == "true":
                print(f"Coverage artifact {json.dumps(name)} was not downloaded; it is optional.")
                continue
            raise Closed(f"coverage artifact {name!r} was not downloaded")
        count = place(source, root, parts, tracked)
        print(f"Placed {count} file(s) from coverage artifact {json.dumps(name)}.")
    check_tracked_tree(root, entries, git)


def run(mode, env):
    if mode == "place":
        place_artifacts(env)
        return
    with open(env["GITHUB_EVENT_PATH"], encoding=UTF8) as handle:
        event = json.load(handle)
    output(env, **prepare(env, event, oidc_claims(env)))


def main(argv=None, env=None):
    env = os.environ if env is None else env
    argv = sys.argv if argv is None else argv
    mode = argv[1] if len(argv) > 1 else "prepare"
    try:
        run(mode, env)
    except (Closed, KeyError, OSError, ValueError) as exc:
        detail = str(exc) if isinstance(exc, Closed) else f"{type(exc).__name__}: {exc}"
        print(f"::error title={TITLE}::SonarQube PR gate failed closed: " + detail.replace("\n", " "))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
