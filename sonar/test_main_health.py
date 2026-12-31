"""Unit tests for the main-health decision. No network: GitHub and the broker are fakes."""
import base64
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import call, patch
import urllib.error

import main_health as mh

MAIN = "a" * 40
HEAD = "b" * 40
TIP = "e" * 40
OLD = "f" * 40
REPO = {"private": True}
PULL = {"repository": REPO, "pull_request": {"number": 7, "base": {"ref": "main"}, "head": {"sha": TIP}}}


def green(**changes):
    gate = {"project": "rckt-corp_app", "status": "OK", "revision": MAIN, "analysis": "AX",
            "date": "2026-12-26T10:00:00+0000", "submitter": mh.MAIN_LOGIN, "reason": None}
    gate.update(changes)
    return gate


def labelled(login, kind="User", event="labeled", ident=1, name=mh.LABEL):
    return {"id": ident, "event": event, "created_at": f"2026-12-26T10:00:{ident:02d}Z",
            "actor": {"login": login, "type": kind}, "label": {"name": name}}


def reviewed(login, state="APPROVED", commit=TIP, ident=1, kind="User", body=None):
    review = {"id": ident, "state": state, "commit_id": commit, "submitted_at": f"2026-12-26T11:00:{ident:02d}Z",
              "user": {"login": login, "type": kind}}
    if body is not None:
        review["body"] = body
    return review


def marker(head=TIP):
    return f"{mh.LABEL} {head}"


class FakeGitHub:
    repository = "rckt-corp/app"

    def __init__(self, ancestors=(MAIN,), labels=None, events=None, roles=None, queue=None, broken=False,
                 pulls=None, reviews=None):
        self.ancestors = set(ancestors)
        self.label_map = labels or {}
        self.event_map = events or {}
        self.roles = roles or {}
        self.entries = queue or []
        self.broken = broken
        self.pull_map = pulls or {}
        self.review_map = reviews or {}

    def reachable(self, revision):
        if self.broken:
            raise mh.Closed("GET compare failed: HTTP Error 502")
        return revision in self.ancestors

    def labels(self, number):
        return set(self.label_map.get(number, ()))

    def events(self, number):
        return list(self.event_map.get(number, ()))

    def role(self, login):
        return self.roles.get(login, "write")

    def pull(self, number):
        return self.pull_map.get(number, (TIP, "author"))

    def reviews(self, number):
        return list(self.review_map.get(number, ()))

    def queue(self):
        return self.entries


def run(gate, github=None, event=PULL, name="pull_request", tracking=""):
    def broker():
        if isinstance(gate, Exception):
            raise gate
        return gate
    return mh.evaluate(name, event, github or FakeGitHub(), broker, tracking)


class Gate(unittest.TestCase):
    def test_ok_passes(self):
        passed, lines = run(green())
        self.assertTrue(passed)
        self.assertIn("OK at " + MAIN, lines[0])

    def test_other_statuses_fail(self):
        for status in ("ERROR", "WARN", "NONE", "UNTRUSTED", None):
            with self.subTest(status=status):
                gate = green(status=status)
                if status is None:
                    del gate["status"]
                passed, lines = run(gate)
                self.assertFalse(passed)
                self.assertIn(f"main quality gate is {status or 'missing'} since {MAIN}", lines[0])

    def test_message_format(self):
        passed, lines = run(green(status="ERROR"), tracking="https://linear.app/rckt/issue/RCK-1")
        self.assertFalse(passed)
        self.assertEqual(lines[0], (
            f"main quality gate is ERROR since {MAIN} (https://sonarqube.rckt.tech/dashboard?id=rckt-corp_app)."
            " Tracking: https://linear.app/rckt/issue/RCK-1."
            " Fix PRs need a maintainer to apply the sonar-main-fix label and authorize the PR's current head."))
        _, lines = run(green(status="NONE", revision=""))
        self.assertNotIn("Tracking", lines[0])
        self.assertIn("since no analysed revision", lines[0])

    def test_unreachable_revision_fails(self):
        passed, lines = run(green(), FakeGitHub(ancestors=()))
        self.assertFalse(passed)
        self.assertIn("main quality gate is UNTRUSTED", lines[0])
        self.assertIn("not reachable from main's head", lines[1])
        self.assertFalse(run(green(revision="not-a-sha"))[0])

    def test_untrusted_submitter_or_reason_fails(self):
        self.assertFalse(run(green(submitter="sonar-ci-pr"))[0])
        self.assertFalse(run(green(submitter=None))[0])
        passed, lines = run(green(reason="analysis not submitted by the main login"))
        self.assertFalse(passed)
        self.assertIn("broker distrusts", lines[1])

    def test_broker_error_fails_closed(self):
        passed, lines = run(mh.Closed("POST https://sonar-ci/gate failed: HTTP Error 502"))
        self.assertFalse(passed)
        self.assertIn("failed closed", lines[0])
        # A maintainer label never overrides an unknown gate.
        github = FakeGitHub(labels={7: [mh.LABEL]}, events={7: [labelled("boss")]}, roles={"boss": "admin"})
        self.assertFalse(run(mh.Closed("timeout"), github)[0])

    def test_github_error_fails_closed(self):
        passed, lines = run(green(), FakeGitHub(broken=True))
        self.assertFalse(passed)
        self.assertIn("failed closed", lines[0])

    def test_unsupported_contexts_fail(self):
        self.assertFalse(run(green(), event={**PULL, "repository": {"private": False}})[0])
        other = {"repository": REPO, "pull_request": {"number": 7, "base": {"ref": "release"}, "head": {"sha": TIP}}}
        self.assertFalse(run(green(), event=other)[0])
        self.assertFalse(run(green(), event=PULL, name="push")[0])
        bad_queue = {"repository": REPO, "merge_group": {"head_ref": "refs/heads/main", "head_sha": HEAD,
                                                         "base_ref": "refs/heads/main"}}
        self.assertFalse(run(green(), event=bad_queue, name="merge_group")[0])

    def test_target_rejections(self):
        ref = f"refs/heads/gh-readonly-queue/main/pr-9-{MAIN}"
        group = {"head_ref": ref, "head_sha": HEAD, "base_ref": "refs/heads/main"}
        rejected = (
            ("pull_request", {"pull_request": PULL["pull_request"]}, "needs a private repository"),
            ("pull_request", {"repository": {"private": "true"}, "pull_request": PULL["pull_request"]},
             "needs a private repository"),
            ("pull_request", {"repository": REPO}, "only checks pull requests into main"),
            ("pull_request", {"repository": REPO, "pull_request": {"number": "7", "base": {"ref": "main"},
                                                                   "head": {"sha": TIP}}},
             "only checks pull requests into main"),
            ("pull_request", {"repository": REPO, "pull_request": {"number": 7, "base": {"ref": "main"},
                                                                   "head": {"sha": "short"}}},
             "no valid head sha"),
            ("merge_group", {"repository": REPO}, "only checks merge groups for main"),
            ("merge_group", {"repository": REPO, "merge_group": {**group, "base_ref": "refs/heads/release"}},
             "only checks merge groups for main"),
            ("merge_group", {"repository": REPO, "merge_group": {**group, "head_sha": "short"}},
             "only checks merge groups for main"),
            ("merge_group", {"repository": REPO, "merge_group": {**group, "head_sha": None}},
             "only checks merge groups for main"),
            ("push", {"repository": REPO}, "does not support the push event"),
        )
        for name, event, why in rejected:
            with self.subTest(name=name, event=event):
                with self.assertRaises(mh.Closed) as raised:
                    mh.target(name, event)
                self.assertIn(why, str(raised.exception))
        self.assertEqual(mh.target("pull_request", PULL), (None, 7, TIP))
        self.assertEqual(mh.target("merge_group", {"repository": REPO, "merge_group": group}), (HEAD, 9, None))


class PublicGate(unittest.TestCase):
    repo = "rckt-corp/offtime-releases"
    event = {**PULL, "repository": {"private": False}}

    def setUp(self):
        self.github = mh.GitHub(self.repo, "test-token", "https://api.github.test", "https://api.github.test/graphql")
        self.scan = {"event": "push", "head_branch": "main", "status": "completed",
                     "path": mh.PUBLIC_WORKFLOW, "head_repository": {"full_name": self.repo},
                     "head_sha": MAIN, "id": 42, "conclusion": "success"}
        self.job = {"name": "sonar / analyze", "conclusion": "success",
                    "steps": [{"name": mh.PUBLIC_STEP, "conclusion": "success"}]}

    def test_green_requires_main_scan_job_and_step(self):
        for jobs, status in (([self.job], "OK"), ([], "ERROR"), ([self.job, self.job], "ERROR"),
                             ([{**self.job, "conclusion": "skipped"}], "ERROR"),
                             ([{**self.job, "steps": []}], "ERROR")):
            with self.subTest(status=status, jobs=jobs), \
                    patch.object(self.github, "get", side_effect=[
                        {"workflow_runs": [self.scan]}, {"jobs": jobs, "total_count": len(jobs)},
                    ]) as requests:
                gate = self.github.public_gate()
                self.assertEqual(gate["status"], status)
                self.assertEqual(gate["revision"], MAIN)
                self.assertEqual(requests.call_args_list, [
                    call("actions/workflows/sonar-main.yml/runs",
                         per_page=1, branch="main", event="push", status="completed"),
                    call("actions/runs/42/jobs", per_page=100),
                ])

    def test_failed_run_does_not_use_an_older_green_run(self):
        with patch.object(self.github, "get", return_value={"workflow_runs": [
            {**self.scan, "conclusion": "failure"}, self.scan,
        ]}) as requests:
            self.assertEqual(self.github.public_gate()["status"], "ERROR")
        self.assertEqual(requests.call_count, 1)

    def test_truncated_job_list_fails_closed(self):
        with patch.object(self.github, "get", return_value={"jobs": [self.job], "total_count": 175}):
            with self.assertRaises(mh.Closed):
                self.github.public_scan_passed(42)

    def test_missing_or_wrong_workflow_is_untrusted(self):
        for runs in ([], [{**self.scan, "head_sha": "invalid"}], [{**self.scan, "event": "pull_request"}],
                     [{**self.scan, "head_repository": {"full_name": "example/fork"}}]):
            with self.subTest(runs=runs), patch.object(self.github, "get", return_value={"workflow_runs": runs}):
                with self.assertRaises(mh.Closed):
                    self.github.public_gate()
        self.github.repository = "rckt-corp/app"
        with self.assertRaises(mh.Closed):
            self.github.public_gate()

    def test_public_evaluator_requires_public_event_and_workflow_provenance(self):
        github = FakeGitHub()
        gate = lambda: green(submitter=mh.PUBLIC_SCANNER)
        self.assertTrue(mh.evaluate("pull_request", self.event, github, gate, public=True)[0])
        self.assertFalse(mh.evaluate("pull_request", PULL, github, gate, public=True)[0])
        self.assertFalse(mh.evaluate("pull_request", self.event, github, green, public=True)[0])


class Exemption(unittest.TestCase):
    def check(self, events, roles=None, labels=(mh.LABEL,), reviews=None, pull=(TIP, "author")):
        reviews = [reviewed("boss")] if reviews is None else reviews
        github = FakeGitHub(labels={7: labels}, events={7: events}, roles=roles or {},
                            pulls={7: pull}, reviews={7: reviews})
        return run(green(status="ERROR"), github)

    def test_label_and_head_approval_passes(self):
        passed, lines = self.check([labelled("boss")], {"boss": "maintain"})
        self.assertTrue(passed)
        self.assertIn("maintainer authorization of the head", lines[1])
        # The approver need not be the labeller; Remy may approve.
        self.assertTrue(self.check([labelled("boss")], {"boss": "admin", "lead": "admin"},
                                   reviews=[reviewed("lead")])[0])
        self.assertTrue(self.check([labelled("boss")], {"boss": "admin"},
                                   reviews=[reviewed(mh.REMY, kind="Bot")])[0])

    def test_event_head_behind_live_head_fails_closed(self):
        # The check is reported on the event's commit; a newer live head (even an
        # approved one) must not exempt it.
        passed, lines = self.check([labelled("boss")], {"boss": "admin"}, pull=(OLD, "author"))
        self.assertFalse(passed)
        self.assertIn("failed closed", lines[0])
        self.assertIn(f"head moved from {TIP} to {OLD}", lines[0])

    def test_pull_request_event_without_head_sha_fails_closed(self):
        github = FakeGitHub(labels={7: (mh.LABEL,)}, events={7: [labelled("boss")]}, roles={"boss": "admin"},
                            reviews={7: [reviewed("boss")]})
        event = {"repository": REPO, "pull_request": {"number": 7, "base": {"ref": "main"}}}
        passed, lines = run(green(status="ERROR"), github, event=event)
        self.assertFalse(passed)
        self.assertIn("no valid head sha", lines[0])

    def test_label_without_approval_fails(self):
        passed, lines = self.check([labelled("boss")], {"boss": "admin"}, reviews=[])
        self.assertFalse(passed)
        self.assertIn(f"#7 has no maintainer authorization of its head {TIP}", lines[-1])
        commented = [reviewed("boss", state="COMMENTED")]
        self.assertFalse(self.check([labelled("boss")], {"boss": "admin"}, reviews=commented)[0])

    def test_approval_of_older_commit_fails(self):
        passed, lines = self.check([labelled("boss")], {"boss": "admin"}, reviews=[reviewed("boss", commit=OLD)])
        self.assertFalse(passed)
        self.assertIn("no maintainer authorization of its head", lines[-1])

    def test_approval_by_author_fails(self):
        passed, lines = self.check([labelled("boss")], {"boss": "admin", "author": "admin"},
                                   reviews=[reviewed("author")])
        self.assertFalse(passed)
        self.assertIn("author (the author)", lines[-1])

    def test_approval_by_non_maintainer_fails(self):
        for role in ("write", "triage", "read", None):
            passed, lines = self.check([labelled("boss")], {"boss": "admin", "dev": role},
                                       reviews=[reviewed("dev")])
            self.assertFalse(passed, role)
            self.assertIn(f"dev (role {role or 'none'})", lines[-1])
        self.assertFalse(self.check([labelled("boss")], {"boss": "admin"},
                                    reviews=[reviewed(mh.REMY, kind="User")])[0])

    def test_approval_later_withdrawn_fails(self):
        for state in ("DISMISSED", "CHANGES_REQUESTED"):
            reviews = [reviewed("boss", ident=1), reviewed("boss", state=state, ident=2)]
            self.assertFalse(self.check([labelled("boss")], {"boss": "admin"}, reviews=list(reversed(reviews)))[0])
        # A dismissed approval is itself reported with state DISMISSED.
        self.assertFalse(self.check([labelled("boss")], {"boss": "admin"},
                                    reviews=[reviewed("boss", state="DISMISSED")])[0])
        # A later comment does not withdraw an approval; a later approval of the head restores it.
        later = [reviewed("boss", ident=1), reviewed("boss", state="COMMENTED", commit=OLD, ident=2)]
        self.assertTrue(self.check([labelled("boss")], {"boss": "admin"}, reviews=later)[0])
        again = [reviewed("boss", state="CHANGES_REQUESTED", ident=1), reviewed("boss", ident=2)]
        self.assertTrue(self.check([labelled("boss")], {"boss": "admin"}, reviews=again)[0])

    def test_approval_review_filtering_and_order(self):
        # Malformed reviews and reviews without a login are ignored.
        junk = ["x", None, {"state": "APPROVED", "commit_id": TIP, "user": {"login": None}},
                {"state": "APPROVED", "commit_id": TIP}]
        passed, lines = self.check([labelled("boss")], {"boss": "admin"}, reviews=junk)
        self.assertFalse(passed)
        self.assertTrue(lines[-1].endswith(f"#7 has no maintainer authorization of its head {TIP}"))
        self.assertTrue(self.check([labelled("boss")], {"boss": "admin"}, reviews=[*junk, reviewed("boss")])[0])
        # Same timestamp: the higher id is the later decision.
        tied = [{**reviewed("boss", ident=2), "submitted_at": "t"},
                {**reviewed("boss", state="CHANGES_REQUESTED", ident=1), "submitted_at": "t"}]
        self.assertTrue(self.check([labelled("boss")], {"boss": "admin"}, reviews=tied)[0])
        tied[0]["id"], tied[1]["id"] = 1, 2
        self.assertFalse(self.check([labelled("boss")], {"boss": "admin"}, reviews=tied)[0])
        # A review with no submitted_at sorts first, so a later decision overrides it.
        unsent = [reviewed("boss", state="CHANGES_REQUESTED", ident=2), {**reviewed("boss", ident=3),
                                                                         "submitted_at": None}]
        self.assertFalse(self.check([labelled("boss")], {"boss": "admin"}, reviews=unsent)[0])
        # Every refused approver is listed, in review order.
        many = [reviewed("author", ident=1), reviewed("dev", ident=2), reviewed("ops", commit=OLD, ident=3)]
        passed, lines = self.check([labelled("boss")], {"boss": "admin", "dev": "write"}, reviews=many)
        self.assertFalse(passed)
        self.assertEqual(lines[-1], f"#7 has no maintainer authorization of its head {TIP}"
                                    " (approved by author (the author), dev (role write))")
        # One maintainer approval suffices after refused ones.
        self.assertTrue(self.check([labelled("boss")], {"boss": "admin", "dev": "write"},
                                   reviews=[*many, reviewed("boss", ident=4)])[0])

    def test_maintainer_label_passes_while_red(self):
        for role in ("admin", "maintain"):
            passed, lines = self.check([labelled("boss")], {"boss": role})
            self.assertTrue(passed, role)
            self.assertIn("#7 validly carry", lines[1])

    def test_author_label_fails(self):
        for role in ("write", "triage", "read", None):
            passed, lines = self.check([labelled("author")], {"author": role})
            self.assertFalse(passed, role)
            self.assertIn("last applied by author", lines[-1])
        self.assertFalse(self.check([{"id": 1, "event": "labeled", "label": {"name": mh.LABEL},
                                      "actor": {"login": ""}}])[0])

    def test_remy_label_passes(self):
        self.assertTrue(self.check([labelled(mh.REMY, "Bot")], {"boss": "admin"})[0])
        # Only the app itself counts, never a user with a look-alike login.
        self.assertFalse(self.check([labelled(mh.REMY, "User")], {"boss": "admin"})[0])

    def test_readded_by_author_fails(self):
        events = [labelled("boss", ident=1), labelled("boss", event="unlabeled", ident=2),
                  labelled("author", ident=3), labelled("other", name="bug", ident=4)]
        self.assertFalse(self.check(list(reversed(events)), {"boss": "admin"})[0])

    def test_missing_or_removed_label_fails(self):
        self.assertFalse(self.check([labelled("boss")], {"boss": "admin"}, labels=())[0])
        removed = [labelled("boss", ident=1), labelled("boss", event="unlabeled", ident=2)]
        self.assertFalse(self.check(removed, {"boss": "admin"})[0])
        self.assertFalse(self.check([], {"boss": "admin"})[0])
        self.assertFalse(self.check([{"id": 1, "event": "labeled", "label": {"name": mh.LABEL}}])[0])

    def author_comment(self, **changes):
        review = reviewed("author", state="COMMENTED", body=marker())
        review.update(changes)
        return review

    def test_maintainer_author_comment_marker_passes(self):
        passed, lines = self.check([labelled("author")], {"author": "maintain"},
                                   reviews=[self.author_comment()])
        self.assertTrue(passed)
        self.assertIn("maintainer authorization of the head", lines[1])
        self.assertTrue(self.check([labelled("boss")], {"boss": "admin", "author": "admin"},
                                   reviews=[self.author_comment()])[0])
        # Surrounding whitespace on the exact marker is ignored.
        self.assertTrue(self.check([labelled("author")], {"author": "admin"},
                                   reviews=[self.author_comment(body=f"  {marker()}\n")])[0])
        # A later unrelated comment does not withdraw the marker.
        later = [self.author_comment(ident=1),
                 reviewed("author", state="COMMENTED", ident=2, body="still looking")]
        self.assertTrue(self.check([labelled("author")], {"author": "admin"}, reviews=later)[0])
        # Remy may authorize its own pull request the same way.
        self.assertTrue(self.check([labelled(mh.REMY, "Bot")], {}, pull=(TIP, mh.REMY),
                                   reviews=[reviewed(mh.REMY, state="COMMENTED", kind="Bot",
                                                     body=marker())])[0])

    def test_author_comment_does_not_replace_label_or_independent_approval(self):
        # Independent maintainer approval still authorizes without a marker.
        self.assertTrue(self.check([labelled("boss")], {"boss": "admin"})[0])
        # The comment path still needs a maintainer-applied label.
        self.assertFalse(self.check([labelled("author")], {"author": "write"},
                                    reviews=[self.author_comment()])[0])

    def test_author_comment_marker_rejections(self):
        roles = {"author": "admin", "boss": "admin", "dev": "write"}
        rejected = (
            [reviewed("author", state="COMMENTED")],
            [self.author_comment(body=f"{mh.LABEL} {OLD}")],
            [self.author_comment(body=f"{mh.LABEL} {TIP[:12]}")],
            [self.author_comment(body=f"{mh.LABEL} {TIP} please")],
            [self.author_comment(body=f" {mh.LABEL}  {TIP}")],
            [self.author_comment(commit_id=OLD)],
            [self.author_comment(commit_id=OLD, body=marker())],
            [reviewed("boss", state="COMMENTED", body=marker())],
            [reviewed("dev", state="COMMENTED", body=marker())],
            [reviewed("author", state="APPROVED", body=marker())],
            [reviewed("author", state="CHANGES_REQUESTED", body=marker())],
            [reviewed("author", state="DISMISSED", body=marker())],
            [reviewed(mh.REMY, state="COMMENTED", kind="User", body=marker())],
        )
        for reviews in rejected:
            with self.subTest(reviews=reviews):
                self.assertFalse(self.check([labelled("boss")], roles, reviews=reviews)[0])
        # A non-maintainer author cannot authorize with the marker.
        self.assertFalse(self.check([labelled("boss")], {"boss": "admin", "author": "write"},
                                    reviews=[self.author_comment()])[0])
        # A later decisive CHANGES_REQUESTED or DISMISSED by the author withdraws it.
        for state in ("CHANGES_REQUESTED", "DISMISSED"):
            reviews = [self.author_comment(ident=1), reviewed("author", state=state, ident=2)]
            self.assertFalse(self.check([labelled("author")], {"author": "admin"}, reviews=reviews)[0], state)


class MergeGroup(unittest.TestCase):
    def event(self, pr=9):
        return {"repository": REPO, "merge_group": {
            "head_sha": HEAD, "base_ref": "refs/heads/main",
            "head_ref": f"refs/heads/gh-readonly-queue/main/pr-{pr}-{MAIN}"}}

    heads = {8: "8" * 40, 9: "9" * 40, 10: "0" * 40}

    def queue(self):
        return [{"position": 1, "headCommit": {"oid": "c" * 40}, "pullRequest": {"number": 8, "headRefOid": "8" * 40}},
                {"position": 2, "headCommit": {"oid": HEAD}, "pullRequest": {"number": 9, "headRefOid": "9" * 40}},
                {"position": 3, "headCommit": {"oid": "d" * 40}, "pullRequest": {"number": 10, "headRefOid": "0" * 40}}]

    def run_group(self, exempt, gate=None, pr=9, queue=None, approved=None, pulls=None):
        approved = self.heads if approved is None else approved
        github = FakeGitHub(labels={n: [mh.LABEL] for n in exempt},
                            events={n: [labelled("boss")] for n in exempt},
                            roles={"boss": "maintain"}, queue=self.queue() if queue is None else queue,
                            pulls=pulls or {n: (sha, "author") for n, sha in self.heads.items()},
                            reviews={n: [reviewed("boss", commit=sha)] for n, sha in approved.items()})
        return mh.evaluate("merge_group", self.event(pr), github, lambda: gate or green(status="ERROR"))

    def test_green_main_passes(self):
        self.assertTrue(self.run_group([], gate=green())[0])

    def test_all_exempt_passes(self):
        passed, lines = self.run_group([8, 9])
        self.assertTrue(passed)
        self.assertIn("#8, #9", lines[1])

    def test_author_comment_marker_in_group_passes(self):
        github = FakeGitHub(labels={n: [mh.LABEL] for n in (8, 9)},
                            events={n: [labelled("author")] for n in (8, 9)},
                            roles={"author": "maintain"}, queue=self.queue(),
                            pulls={n: (sha, "author") for n, sha in self.heads.items()},
                            reviews={n: [reviewed("author", state="COMMENTED", commit=sha, body=marker(sha))]
                                     for n, sha in self.heads.items()})
        passed, lines = mh.evaluate("merge_group", self.event(), github, lambda: green(status="ERROR"))
        self.assertTrue(passed)
        self.assertIn("#8, #9", lines[1])

    def test_stale_author_comment_in_group_fails(self):
        github = FakeGitHub(labels={n: [mh.LABEL] for n in (8, 9)},
                            events={n: [labelled("author")] for n in (8, 9)},
                            roles={"author": "maintain"}, queue=self.queue(),
                            pulls={n: (sha, "author") for n, sha in self.heads.items()},
                            reviews={8: [reviewed("author", state="COMMENTED", commit=OLD, body=marker(OLD))],
                                     9: [reviewed("author", state="COMMENTED", commit=self.heads[9],
                                                  body=marker(self.heads[9]))]})
        passed, lines = mh.evaluate("merge_group", self.event(), github, lambda: green(status="ERROR"))
        self.assertFalse(passed)
        self.assertIn("#8 has no maintainer authorization of its head " + self.heads[8], lines[-1])

    def test_mixed_fails(self):
        passed, lines = self.run_group([9])
        self.assertFalse(passed)
        self.assertIn("#8 is not labelled", lines[-1])

    def test_stale_approval_in_group_fails(self):
        passed, lines = self.run_group([8, 9], approved={8: OLD, 9: self.heads[9]})
        self.assertFalse(passed)
        self.assertIn("#8 has no maintainer authorization of its head " + self.heads[8], lines[-1])

    def test_head_moved_since_queued_fails(self):
        passed, lines = self.run_group([8, 9], pulls={8: (TIP, "author"), 9: (self.heads[9], "author")})
        self.assertFalse(passed)
        self.assertIn("failed closed: #8 head moved", lines[0])

    def test_unknown_group_fails(self):
        self.assertFalse(self.run_group([8, 9], queue=[])[0])
        self.assertFalse(self.run_group([8, 9], pr=10)[0])
        broken = [{"position": None, "headCommit": {"oid": HEAD}, "pullRequest": {"number": 9}}]
        self.assertFalse(self.run_group([9], queue=broken)[0])
        orphan = [{"position": 1, "headCommit": {"oid": "c" * 40}}, *self.queue()[1:]]
        self.assertFalse(self.run_group([9], queue=orphan)[0])
        headless = [{"position": 1, "headCommit": {"oid": "c" * 40}, "pullRequest": {"number": 8}},
                    *self.queue()[1:]]
        self.assertFalse(self.run_group([8, 9], queue=headless)[0])

    def test_queue_prs(self):
        self.assertEqual(mh.queue_prs(self.queue(), HEAD, 9), {8: "8" * 40, 9: "9" * 40})


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def respond(*bodies):
    replies = iter(bodies)

    def urlopen(request, timeout, context=None):
        body = next(replies)
        if isinstance(body, Exception):
            raise body
        urlopen.requests.append(request)
        return Response(json.dumps(body).encode() if body is not None else b"")
    urlopen.requests = []
    return patch("urllib.request.urlopen", side_effect=urlopen), urlopen


class Http(unittest.TestCase):
    github = mh.GitHub("rckt-corp/app", "t", "https://api.test/", "https://api.test/graphql")

    def test_github_calls(self):
        events = [labelled("x", ident=i) for i in range(100)]
        mock, seen = respond({"status": "ahead"}, {"status": "diverged"}, {"labels": [{"name": mh.LABEL}]},
                             events, [labelled("y")], {"role_name": "maintain"},
                             {"data": {"repository": {"mergeQueue": {"entries": {"nodes": [1]}}}}},
                             {"head": {"sha": TIP}, "user": {"login": "author"}}, [reviewed("boss")])
        with mock:
            self.assertTrue(self.github.reachable(MAIN))
            self.assertFalse(self.github.reachable(MAIN))
            self.assertEqual(self.github.labels(7), {mh.LABEL})
            self.assertEqual(len(self.github.events(7)), 101)
            self.assertEqual(self.github.role("a[bot]"), "maintain")
            self.assertEqual(self.github.queue(), [1])
            self.assertEqual(self.github.pull(7), (TIP, "author"))
            self.assertEqual(self.github.reviews(7), [reviewed("boss")])
        urls = [r.full_url for r in seen.requests]
        self.assertEqual(urls[0], f"https://api.test/repos/rckt-corp/app/compare/{MAIN}...main?per_page=1")
        self.assertIn("issues/7/events?per_page=100&page=2", urls[4])
        self.assertTrue(urls[5].endswith("collaborators/a%5Bbot%5D/permission"))
        self.assertEqual(json.loads(seen.requests[6].data)["variables"], {"owner": "rckt-corp", "name": "app"})
        self.assertIn("headRefOid", json.loads(seen.requests[6].data)["query"])
        self.assertTrue(urls[7].endswith("/repos/rckt-corp/app/pulls/7"))
        self.assertTrue(urls[8].endswith("pulls/7/reviews?per_page=100&page=1"))

    def test_github_failures(self):
        error = urllib.error.HTTPError("u", 404, "Not Found", {}, None)
        for bodies, call in ((error, lambda: self.github.reachable(MAIN)),
                             ({"message": "x"}, lambda: self.github.events(7)),
                             ({"errors": [{"message": "no"}]}, self.github.queue),
                             ({"data": None}, self.github.queue),
                             ({"head": {"sha": "short"}, "user": {"login": "a"}}, lambda: self.github.pull(7)),
                             ({"head": {"sha": TIP}}, lambda: self.github.pull(7)),
                             ({"message": "x"}, lambda: self.github.reviews(7))):
            with self.subTest(call=call), respond(bodies)[0], self.assertRaises(mh.Closed):
                call()
        with patch.object(mh, "MAX_PAGES", 1), respond([{}] * 100)[0], self.assertRaises(mh.Closed):
            self.github.events(7)

    def env(self):
        ca = base64.b64encode(b"-----BEGIN CERTIFICATE-----\nx\n-----END CERTIFICATE-----\n").decode()
        return {"ACTIONS_ID_TOKEN_REQUEST_URL": "https://oidc.test/?x=1", "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "r",
                "SONAR_CI_CA": ca}

    def test_broker(self):
        mock, seen = respond({"value": "jwt"}, green())
        with mock, patch("ssl.create_default_context") as tls, contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(mh.broker_gate(self.env()), green())
        self.assertIn("::add-mask::jwt", out.getvalue())
        self.assertIn("-----BEGIN CERTIFICATE-----", tls.call_args.kwargs["cadata"])
        self.assertEqual(seen.requests[0].full_url, "https://oidc.test/?x=1&audience=rckt-sonar-ci")
        self.assertEqual((seen.requests[1].full_url, seen.requests[1].data), (mh.BROKER, b"{}"))
        self.assertEqual(seen.requests[1].get_header("Authorization"), "Bearer jwt")

    def test_broker_failures(self):
        with self.assertRaises(mh.Closed):
            mh.broker_gate({})
        env = self.env()
        for bodies in (({},), ({"value": "jwt"}, urllib.error.URLError("refused")), ({"value": "jwt"}, None)):
            with self.subTest(bodies=bodies), respond(*bodies)[0], patch("ssl.create_default_context"), \
                    contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(mh.Closed):
                    mh.broker_gate(env)


class Main(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "event.json").write_text(json.dumps(PULL))
        self.env = {"GITHUB_EVENT_PATH": str(self.root / "event.json"), "GITHUB_REPOSITORY": "rckt-corp/app",
                    "GH_TOKEN": "t", "GITHUB_EVENT_NAME": "pull_request",
                    "GITHUB_STEP_SUMMARY": str(self.root / "summary.md")}

    def main(self, gate, **env):
        with patch.object(mh, "broker_gate", return_value=gate), \
                patch.object(mh.GitHub, "reachable", return_value=True), \
                patch.object(mh.GitHub, "labels", return_value=set()), \
                patch.object(mh.GitHub, "pull", return_value=(TIP, "author")), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = mh.main({**self.env, **env})
        return code, out.getvalue()

    def test_pass_and_fail(self):
        code, out = self.main(green())
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("::notice title=sonarqube / main-health::main quality gate is OK"))
        code, out = self.main(green(status="ERROR"), TRACKING_URL="javascript:alert(1)")
        self.assertEqual(code, 1)
        self.assertIn("::warning::Ignoring tracking_url", out)
        self.assertIn("::error title=sonarqube / main-health::", out)
        self.assertIn("%0A", out)
        self.assertNotIn("Tracking", out)
        self.assertIn("main quality gate is ERROR", (self.root / "summary.md").read_text())

    def test_annotation_kind(self):
        for passed, lines, kind, code in ((True, ["a"], "notice", 0), (True, ["a", "b"], "warning", 0),
                                          (False, ["a"], "error", 1), (False, ["a", "b"], "error", 1)):
            with self.subTest(kind=kind, lines=lines), \
                    patch.object(mh, "evaluate", return_value=(passed, lines)), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(mh.main(self.env), code)
            self.assertTrue(out.getvalue().startswith(f"::{kind} title=sonarqube / main-health::a"))

    def test_missing_context_fails(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(mh.main({}), 1)
        self.assertIn("Missing workflow context", out.getvalue())


class Workflow(unittest.TestCase):
    text = (Path(__file__).resolve().parents[1] / ".github/workflows/sonar-main-health.yml").read_text()

    def test_contract(self):
        for line in ("  main-health:\n", "    timeout-minutes: 2\n", "  contents: read\n",
                     "  pull-requests: read\n", "  issues: read\n", "  id-token: write\n"):
            self.assertIn(line, self.text)
        self.assertNotIn("    if:", self.text)
        self.assertIn("/sonar/main_health.py", self.text)


if __name__ == "__main__":
    unittest.main()
