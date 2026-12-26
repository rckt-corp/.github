# .github

Org profile for [rckt corp.](https://github.com/rckt-corp).

[`profile/README.md`](profile/README.md) is shown on the organization page.

## SonarQube main health (`sonarqube / main-health`)

[`sonar-main-health.yml`](.github/workflows/sonar-main-health.yml) freezes
merges while a repository's main quality gate is not green. Its job
`main-health` asks the SonarQube broker's `gate` action for main's latest
analysis. The decision logic is in
[`sonar/main_health.py`](sonar/main_health.py). The workflow runs that script
from its own revision, taken from the OIDC claim `job_workflow_sha`.

Callers use this exact job. Name it `sonarqube` so the check is
`sonarqube / main-health`:

```yaml
name: SonarQube main health
on:
  pull_request:
    branches: [main]
    types: [opened, synchronize, reopened, labeled, unlabeled]
  merge_group:
    types: [checks_requested]
permissions: {}
jobs:
  sonarqube:
    permissions:
      contents: read
      pull-requests: read
      issues: read
      id-token: write
    uses: rckt-corp/.github/.github/workflows/sonar-main-health.yml@<sha>
    with:
      tracking_url: https://linear.app/rckt/issue/RCK-XXXX # optional
```

Don't add `if` or `needs`. GitHub counts a skipped required check as passing.

`pull-requests: read` covers the pull request and reviews APIs the exemption
reads; `issues: read` covers labels and issue events.

Don't add `pull_request_review`. The broker grants the `gate` scope only to
`pull_request` runs (ref `refs/pull/<n>/merge`, base `main`) and `merge_group`
runs, so a review-triggered run would always fail closed and replace the PR's
result with a failure. A new approval therefore doesn't re-run the check by
itself (see the exemption section).

### Pass and fail

The check passes only when all of these hold:

- the gate `status` is `OK`;
- `reason` is null and `submitter` is `sonar-ci-main` (the broker's main-scope
  login);
- `revision` is main's head or one of its ancestors (compare API).

Any other result fails the check: `ERROR`, `WARN`, `NONE`, `UNTRUSTED`, a
missing status, or a revision main can't reach. The failure reads:

`main quality gate is <status> since <sha> (https://sonarqube.rckt.tech/dashboard?id=<project>). Tracking: <tracking_url>. Fix PRs need a maintainer to apply the sonar-main-fix label and approve the PR's current head.`

The tracking sentence appears only when `tracking_url` is set. If the gate
fails only because of trust (untrusted submitter, unreachable revision),
`<status>` reads `UNTRUSTED`.

### Exemption: `sonar-main-fix`

A PR may merge while main is red only when both of these hold:

1. **Label.** It carries `sonar-main-fix`, and the most recent `labeled` or
   `unlabeled` event for that label (issue events API) is `labeled` by a
   maintainer.
2. **Approval of the head.** A maintainer other than the PR author has an
   `APPROVED` review whose `commit_id` is the PR's current head SHA (reviews
   API). Each reviewer's latest decisive review counts: a later
   `CHANGES_REQUESTED`, or the approval being dismissed, withdraws it. A later
   comment does not. `commit_id` is recorded by GitHub, so commit dates play no
   part.

A maintainer is a user whose role on the repository is `admin` or `maintain`,
or the Remy app, `rckt-remy[bot]` (type `Bot`). The labeller and the approver
may be the same maintainer.

The approval binds the exemption to a revision. If the author pushes after a
maintainer labels and approves, the new head has no approval and the check
fails until a maintainer approves it. A label applied by anyone else fails,
including the author, and so does a label that was removed and then re-added
by someone else. An approval by the author or by a non-maintainer, or of an
older commit, doesn't count.

Order matters for re-runs. The check runs on `labeled`, `unlabeled` and new
pushes, but not on reviews. Approve the head first, then apply the label, and
the `labeled` run passes. If the label is already on, re-run the failed check
after approving. A re-run judges the commit the check is reported on (the
event's head SHA) and fails closed if the PR's head has moved since; the newer
commit gets its own run.

A merge group passes while main is red only if every PR it contains is validly
exempt, each against its own head (the `headRefOid` in its merge queue entry,
which must equal the PR's current head). The group's PRs are its head PR,
taken from `gh-readonly-queue/main/pr-<n>-<sha>`, plus every entry ahead of it
in main's merge queue (GraphQL `mergeQueue.entries`). Those are the PRs whose
changes the group commit carries.

The exemption covers a red or untrusted gate. It never covers an error: if
the state is unknown, the check fails.

### Failure modes (all fail closed)

- Broker unreachable, slow, 403 or 502: fails. The job times out after 2
  minutes.
- GitHub API errors (compare, issue events, pull request, reviews, permission,
  merge queue): fails.
- Public repositories: fails. The broker serves only private repositories on
  ARC runners, so public callers aren't supported yet.
- Unsupported events (anything other than a PR into main or a main merge
  group): fails.
- After main recovers, re-run the failed check on open PRs or push to them. A
  stale failure stays until then.

### Rollback and kill switch

- To unblock a single fix PR, have a maintainer approve its current head and
  apply `sonar-main-fix`.
- To lift the freeze, remove `sonarqube / main-health` from the repository's
  required checks (terraform ruleset, RCK-2046). Do that before you delete a
  caller. A required check that never reports also blocks merges.
- Withdrawing the broker's `gate` scope, or dropping this revision from the
  broker's `workflow.sha`, does not lift the freeze: the check fails closed.
- To roll back the workflow, repin callers to an earlier revision. The broker
  trusts only revisions in `workflow.sha`, so that revision must still be
  trusted.

### Releasing a new revision

The broker accepts calls only from revisions listed in `workflow.sha`
(rckt-corp/github-actions `sonarqube/`). After a change merges, follow the
broker README's workflow update: verify the signed commit, update
`workflow.sha`, run `PREVIOUS_SHA=<old-pin> ./apply.sh`, repin callers, then
rerun `./apply.sh` without `PREVIOUS_SHA`.
