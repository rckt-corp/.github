"""Decide `sonarqube / main-health`: freeze merges while main's quality gate is not OK.

Standard library only. sonar-main-health.yml runs this file from its own
revision of rckt-corp/.github. Every error fails the check: nothing here may
turn an unknown state into a pass.
"""
import base64
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

LABEL = "sonar-main-fix"
REMY = "rckt-remy[bot]"
MAINTAINER_ROLES = frozenset({"admin", "maintain"})
# The broker's main-scope SonarQube login. The broker already sets `reason` for
# any other submitter; checking both means neither check alone can be skipped.
MAIN_LOGIN = "sonar-ci-main"
PUBLIC_SCANNER = "protected SonarQube main workflow"
PUBLIC_REPOSITORIES = frozenset({"rckt-corp/.github", "rckt-corp/offtime-releases"})
PUBLIC_WORKFLOW = ".github/workflows/sonar-main.yml"
PUBLIC_STEP = "Publish this commit and wait for its quality gate"
DASHBOARD = "https://sonarqube.rckt.tech/dashboard?id="
BROKER = "https://sonar-ci.sonarqube.svc.cluster.local:8443/gate"
AUDIENCE = "rckt-sonar-ci"
SHA = re.compile(r"[0-9a-f]{40}")
QUEUE_REF = re.compile(r"refs/heads/gh-readonly-queue/main/pr-(\d{1,10})-[0-9a-f]{40}")
BEARER = "Bearer "
TIMEOUT = 20
MAX_PAGES = 30
QUEUE_QUERY = """query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    mergeQueue(branch: "main") {
      entries(first: 100) { nodes { position headCommit { oid } pullRequest { number headRefOid } } }
    }
  }
}"""


class Closed(Exception):
    """The state could not be established, so the check fails closed."""


def fetch(request, context=None):
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT, context=context) as response:
            payload = response.read()
        return json.loads(payload) if payload else None
    except (OSError, ValueError) as exc:
        # HTTPError and URLError are OSErrors; JSON errors are ValueErrors.
        raise Closed(f"{request.get_method()} {request.full_url.split('?')[0]} failed: {exc}") from exc


def broker_gate(env):
    """Return the broker's `gate` result for this repository's main branch."""
    try:
        oidc = urllib.request.Request(
            env["ACTIONS_ID_TOKEN_REQUEST_URL"] + "&audience=" + AUDIENCE,
            headers={"Authorization": BEARER + env["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]},
        )
        ca = base64.b64decode(env["SONAR_CI_CA"], validate=True).decode()
        context = ssl.create_default_context(cadata=ca)
    except (KeyError, ValueError, ssl.SSLError) as exc:
        raise Closed(f"missing OIDC permission or SONAR_CI_CA: {type(exc).__name__}") from exc
    token = (fetch(oidc) or {}).get("value")
    if not isinstance(token, str) or not token:
        raise Closed("GitHub returned no OIDC token")
    print("::add-mask::" + token)
    request = urllib.request.Request(BROKER, data=b"{}", headers={"Authorization": BEARER + token})
    gate = fetch(request, context)
    if not isinstance(gate, dict):
        raise Closed("broker returned no gate result")
    return gate


class GitHub:
    def __init__(self, repository, token, api, graphql):
        self.repository = repository
        self.headers = {
            "Authorization": BEARER + token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "rckt-sonar-main-health",
        }
        self.api = api.rstrip("/")
        self.graphql = graphql

    def get(self, path, **query):
        url = f"{self.api}/repos/{self.repository}/{path}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        return fetch(urllib.request.Request(url, headers=self.headers))

    def public_gate(self):
        if self.repository not in PUBLIC_REPOSITORIES:
            raise Closed("repository is outside the public Sonar policy")
        payload = self.get("actions/workflows/sonar-main.yml/runs", per_page=1,
                           branch="main", event="push", status="completed")
        runs = (payload or {}).get("workflow_runs")
        if not isinstance(runs, list) or not runs or not isinstance(runs[0], dict):
            raise Closed("no completed SonarQube main workflow")
        run = runs[0]
        revision, run_id = main_scan_identity(run, self.repository)
        passed = run.get("conclusion") == "success" and self.public_scan_passed(run_id)
        return {"status": "OK" if passed else "ERROR", "revision": revision,
                "submitter": PUBLIC_SCANNER, "reason": None}

    def public_scan_passed(self, run_id):
        payload = self.get(f"actions/runs/{run_id}/jobs", per_page=100) or {}
        jobs = payload.get("jobs")
        if not isinstance(jobs, list) or len(jobs) != payload.get("total_count"):
            raise Closed("public SonarQube workflow job list is incomplete")
        scans = [job for job in jobs if job.get("name") == "sonar / analyze"]
        if len(scans) != 1 or scans[0].get("conclusion") != "success":
            return False
        steps = scans[0].get("steps") or []
        return any(step.get("name") == PUBLIC_STEP and step.get("conclusion") == "success" for step in steps)

    def reachable(self, revision):
        """True when revision is main's head or one of its ancestors."""
        compare = self.get(f"compare/{revision}...main", per_page=1)
        return isinstance(compare, dict) and compare.get("status") in ("ahead", "identical")

    def labels(self, number):
        issue = self.get(f"issues/{number}") or {}
        return {label.get("name") for label in issue.get("labels") or [] if isinstance(label, dict)}

    def pages(self, path, what):
        found = []
        for page in range(1, MAX_PAGES + 1):
            batch = self.get(path, per_page=100, page=page)
            if not isinstance(batch, list):
                raise Closed(f"{what} are malformed")
            found.extend(batch)
            if len(batch) < 100:
                return found
        raise Closed(f"there are more than {MAX_PAGES * 100} {what}")

    def events(self, number):
        return self.pages(f"issues/{number}/events", f"issue events for #{number}")

    def pull(self, number):
        """Return (head sha, author login) for a pull request."""
        pull = self.get(f"pulls/{number}") or {}
        head = (pull.get("head") or {}).get("sha")
        author = (pull.get("user") or {}).get("login")
        if not isinstance(head, str) or not SHA.fullmatch(head) or not isinstance(author, str) or not author:
            raise Closed(f"#{number} has no head commit or author")
        return head, author

    def reviews(self, number):
        return self.pages(f"pulls/{number}/reviews", f"reviews for #{number}")

    def role(self, login):
        permission = self.get(f"collaborators/{urllib.parse.quote(login, safe='')}/permission") or {}
        return permission.get("role_name")

    def queue(self):
        owner, _, name = self.repository.partition("/")
        body = json.dumps({"query": QUEUE_QUERY, "variables": {"owner": owner, "name": name}}).encode()
        result = fetch(urllib.request.Request(self.graphql, data=body, headers=self.headers)) or {}
        if result.get("errors"):
            raise Closed("merge queue query failed: " + json.dumps(result["errors"])[:300])
        try:
            return result["data"]["repository"]["mergeQueue"]["entries"]["nodes"]
        except (KeyError, TypeError) as exc:
            raise Closed("merge queue query returned no entries") from exc


def main_scan_identity(run, repository):
    expected = {"event": "push", "head_branch": "main", "status": "completed", "path": PUBLIC_WORKFLOW}
    if any(run.get(key) != value for key, value in expected.items()):
        raise Closed("main analysis workflow has unexpected provenance")
    if (run.get("head_repository") or {}).get("full_name") != repository:
        raise Closed("main analysis workflow has an unexpected repository")
    revision, run_id = run.get("head_sha"), run.get("id")
    if not isinstance(revision, str) or not SHA.fullmatch(revision) or type(run_id) is not int or run_id < 1:
        raise Closed("main analysis workflow has no valid revision or run ID")
    return revision, run_id


def gate_problem(gate, reachable, expected_submitter=MAIN_LOGIN):
    """Return why the gate result does not prove main is green, or None when it does."""
    status = gate.get("status")
    if status != "OK":
        return f"status is {status or 'missing'}"
    if gate.get("reason") is not None:
        return f"broker distrusts the analysis: {gate['reason']}"
    if gate.get("submitter") != expected_submitter:
        return f"analysis was submitted by {gate.get('submitter') or 'an unknown login'}, not {expected_submitter}"
    revision = gate.get("revision")
    if not isinstance(revision, str) or not SHA.fullmatch(revision):
        return "analysis has no commit revision"
    if not reachable(revision):
        return f"analysed revision {revision} is not reachable from main's head"
    return None


def queue_prs(entries, head_sha, head_pr):
    """Return {PR number: PR head sha} for every PR the merge group commit carries.

    The queue is linear: each entry's commit is built on the entries ahead of
    it, so the group under test holds its own PR and every PR ahead of it.
    """
    matches = [e for e in entries if isinstance(e, dict) and (e.get("headCommit") or {}).get("oid") == head_sha]
    if len(matches) != 1:
        raise Closed(f"merge group {head_sha} is not in main's merge queue")
    entry = matches[0]
    if (entry.get("pullRequest") or {}).get("number") != head_pr:
        raise Closed(f"merge group {head_sha} does not belong to #{head_pr}")
    position = entry.get("position")
    if not isinstance(position, int):
        raise Closed("merge queue entry has no position")
    prs = {}
    for e in entries:
        if isinstance(e, dict) and isinstance(e.get("position"), int) and e["position"] <= position:
            pull = e.get("pullRequest") or {}
            number, head = pull.get("number"), pull.get("headRefOid")
            if not isinstance(number, int) or not isinstance(head, str) or not SHA.fullmatch(head):
                raise Closed("merge queue entry has no pull request head")
            prs[number] = head
    return dict(sorted(prs.items()))


def maintainer(actor, github):
    """Return (True, login) for a repository admin or maintainer or the Remy app, else (False, why)."""
    login = actor.get("login")
    if login == REMY and actor.get("type") == "Bot":
        return True, login
    if not isinstance(login, str) or not login:
        return False, "an unknown actor"
    role = github.role(login)
    if role in MAINTAINER_ROLES:
        return True, login
    return False, f"{login} (role {role or 'none'})"


def latest_decisions(reviews):
    """Return {login: review} holding each reviewer's latest decisive review.

    Decisive means APPROVED, CHANGES_REQUESTED or DISMISSED; comments and
    pending reviews don't change a decision.
    """
    latest = {}
    for review in sorted((r for r in reviews if isinstance(r, dict)),
                         key=lambda r: (r.get("submitted_at") or "", r.get("id") or 0)):
        login = (review.get("user") or {}).get("login")
        if isinstance(login, str) and review.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest[login] = review
    return latest


def marker(head):
    """Exact review body a maintainer author records to authorize head."""
    return f"{LABEL} {head}"


def author_comment(reviews, author, head, github):
    """True when the maintainer author recorded a COMMENTED marker for head.

    The review body must be exactly `sonar-main-fix <head>` and GitHub's
    commit_id must be head. CHANGES_REQUESTED, DISMISSED and APPROVED reviews
    never authorize this path. A later decisive CHANGES_REQUESTED or DISMISSED
    by the author withdraws an earlier marker.
    """
    latest = latest_decisions(reviews).get(author)
    if latest and latest.get("state") in ("CHANGES_REQUESTED", "DISMISSED"):
        return False
    expected = marker(head)
    for review in reviews:
        if not isinstance(review, dict) or review.get("state") != "COMMENTED":
            continue
        user = review.get("user") or {}
        if user.get("login") != author or review.get("commit_id") != head:
            continue
        body = review.get("body")
        if not isinstance(body, str) or body.strip() != expected:
            continue
        ok, _who = maintainer(user, github)
        if ok:
            return True
    return False


def approval(number, head, github):
    """Return None when head is authorized, else why not.

    An eligible independent maintainer approval still counts. A maintainer
    author may instead record a COMMENTED review with the exact head marker.
    Each reviewer's latest decisive review counts. Authorization must name
    head in GitHub's server-recorded commit_id.
    """
    pull_head, author = github.pull(number)
    if pull_head != head:
        raise Closed(f"#{number} head moved from {head} to {pull_head}")
    reviews = github.reviews(number)
    refused = []
    for login, review in latest_decisions(reviews).items():
        if review["state"] != "APPROVED" or review.get("commit_id") != head:
            continue
        if login == author:
            refused.append(f"{login} (the author)")
            continue
        ok, who = maintainer(review.get("user") or {}, github)
        if ok:
            return None
        refused.append(who)
    if author_comment(reviews, author, head, github):
        return None
    detail = f" (approved by {', '.join(refused)})" if refused else ""
    return f"#{number} has no maintainer authorization of its head {head}{detail}"


def exemption(number, head, github):
    """Return None when the PR is validly exempt, else why it is not."""
    if LABEL not in github.labels(number):
        return f"#{number} is not labelled {LABEL}"
    changes = [e for e in github.events(number)
               if isinstance(e, dict) and e.get("event") in ("labeled", "unlabeled")
               and (e.get("label") or {}).get("name") == LABEL]
    changes.sort(key=lambda e: (e.get("created_at") or "", e.get("id") or 0))
    if not changes or changes[-1]["event"] != "labeled":
        return f"#{number} has no current {LABEL} labelled event"
    ok, who = maintainer(changes[-1].get("actor") or {}, github)
    if not ok:
        return f"{LABEL} on #{number} was last applied by {who}, not a maintainer or Remy"
    return approval(number, head, github)


def pull_request_target(event):
    """Return (None, PR number, PR head sha) for a pull_request event into main, or fail closed."""
    pull = event.get("pull_request") or {}
    if (pull.get("base") or {}).get("ref") != "main" or not isinstance(pull.get("number"), int):
        raise Closed("main-health only checks pull requests into main")
    sha = (pull.get("head") or {}).get("sha")
    if not SHA.fullmatch(sha or ""):
        raise Closed("pull request event has no valid head sha")
    return None, pull["number"], sha


def merge_group_target(event):
    """Return (merge-group head sha, head PR, None) for a merge group into main, or fail closed."""
    group = event.get("merge_group") or {}
    match = QUEUE_REF.fullmatch(group.get("head_ref") or "")
    head = group.get("head_sha")
    if group.get("base_ref") != "refs/heads/main" or not match or not SHA.fullmatch(head or ""):
        raise Closed("main-health only checks merge groups for main")
    return head, int(match[1]), None


def target(event_name, event, public=False):
    """Return (merge-group head sha or None, head PR, PR head sha or None), or fail closed.

    For a pull_request event the PR head is the commit this check is reported on,
    taken from the event, so the exemption is judged for that commit only.
    """
    private = (event.get("repository") or {}).get("private")
    if public and private is not False:
        raise Closed("public main-health needs a public repository")
    if not public and private is not True:
        raise Closed("main-health needs a private repository: the broker serves only private repositories")
    if event_name == "pull_request":
        return pull_request_target(event)
    if event_name == "merge_group":
        return merge_group_target(event)
    raise Closed(f"main-health does not support the {event_name} event")


def evaluate(event_name, event, github, gate, tracking="", public=False):
    """Return (passed, message lines)."""
    key = "rckt-corp_" + github.repository.partition("/")[2]
    try:
        head, number, pr_head = target(event_name, event, public)
        result = gate()
    except Closed as exc:
        return False, [f"SonarQube main-health failed closed: {exc}.", f"Dashboard: {DASHBOARD}{key}"]
    url = DASHBOARD + str(result.get("project") or key)
    try:
        problem = gate_problem(result, github.reachable, PUBLIC_SCANNER if public else MAIN_LOGIN)
        if problem is None:
            return True, [f"main quality gate is OK at {result['revision']} ({url})."]
        prs = {number: pr_head} if head is None else queue_prs(github.queue(), head, number)
        reasons = [reason for reason in (exemption(pr, sha, github) for pr, sha in prs.items()) if reason]
    except Closed as exc:
        return False, [f"SonarQube main-health failed closed: {exc}.", f"Dashboard: {url}"]
    shown = result.get("status") if result.get("status") != "OK" else "UNTRUSTED"
    since = result.get("revision") or "no analysed revision"
    message = f"main quality gate is {shown or 'missing'} since {since} ({url})."
    if tracking:
        message += f" Tracking: {tracking}."
    message += f" Fix PRs need a maintainer to apply the {LABEL} label and authorize the PR's current head."
    if not reasons:
        exempt = ", ".join(f"#{pr}" for pr in prs)
        return True, [message, f"Passing because {exempt} validly carry {LABEL} with a maintainer"
                               f" authorization of the head ({problem})."]
    return False, [message, f"Detail: {problem}.", *reasons]


def escape(text):
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def main(env=os.environ):
    tracking = env.get("TRACKING_URL", "").strip()
    if tracking and not re.fullmatch(r"https://[^\s]+", tracking):
        print("::warning::Ignoring tracking_url: it must be one https URL.")
        tracking = ""
    try:
        with open(env["GITHUB_EVENT_PATH"], encoding="utf-8") as handle:
            event = json.load(handle)
        github = GitHub(env["GITHUB_REPOSITORY"], env["GH_TOKEN"],
                        env.get("GITHUB_API_URL", "https://api.github.com"),
                        env.get("GITHUB_GRAPHQL_URL", "https://api.github.com/graphql"))
    except (KeyError, OSError, ValueError) as exc:
        print(f"::error title=sonarqube / main-health::Missing workflow context: {type(exc).__name__}")
        return 1
    public = env.get("SONAR_HEALTH_SOURCE") == "public-main-workflow"
    gate = github.public_gate if public else lambda: broker_gate(env)
    passed, lines = evaluate(env.get("GITHUB_EVENT_NAME", ""), event, github, gate, tracking, public)
    if not passed:
        kind = "error"
    elif len(lines) == 1:
        kind = "notice"
    else:
        kind = "warning"
    print(f"::{kind} title=sonarqube / main-health::" + escape("\n".join(lines)))
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            summary.write("### SonarQube main health\n\n" + "\n\n".join(lines) + "\n")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
