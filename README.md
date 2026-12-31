# .github

Org profile for [rckt corp.](https://github.com/rckt-corp).

[`profile/README.md`](profile/README.md) is shown on the organization page.

## Shared Renovate preset

[`default.json`](default.json) is the shareable preset for rckt-corp. A
repository opts in by extending it:

```json
{
  "$schema": "https://docs.renovatebot.com/renovate-schema.json",
  "extends": ["github>rckt-corp/.github"]
}
```

This repository does not enable Renovate. App installation, tokens, and
update pull requests stay with the later activation work.

The preset extends `config:recommended`, uses `renovate/` branches and
platform commits, writes the Remy `renovate-updates` trailer, schedules
version updates for Monday 09:00–13:00 America/Toronto, groups minor and
patch updates per manager, leaves majors on their own branches, and turns
on GitHub vulnerability alerts plus OSV.

## SonarQube PR gate (`sonarqube / pr-gate`)

[`sonar-analysis.yml`](.github/workflows/sonar-analysis.yml) has two jobs.
`analyze` publishes main after each push, unchanged. `pr-gate` analyses a pull
request's own changes as a SonarQube pull request and fails when its quality
gate fails. The base can be any branch in the repository, so every layer of a
stack is scanned for what that layer changes. Its decision and parsing logic is
in [`sonar/pr_gate.py`](sonar/pr_gate.py), which the workflow runs from its own
revision (the OIDC claim `job_workflow_sha`), as main-health does.

Callers name the job `sonarqube`, so the checks are `sonarqube / analyze` and
`sonarqube / pr-gate`:

```yaml
name: SonarQube
on:
  push:
    branches: [main]
  pull_request:
  merge_group:
    types: [checks_requested]
permissions: {}
jobs:
  sonarqube:
    permissions:
      contents: read
      actions: read
      id-token: write
    uses: rckt-corp/.github/.github/workflows/sonar-analysis.yml@<sha>
    with:
      artifact1: coverage # optional, as for analyze
    secrets:
      project_token: ${{ secrets.SONAR_MAIN_TOKEN }} # public repositories only
```

`needs` on coverage jobs is fine, with `if: always()` (or a condition that is
true for every `pull_request` and `merge_group` event) so the gate still runs
when a coverage job fails or is skipped. Set `optional: true` if an artifact may
be missing. `pr-gate` starts with `always()`, so a failed or skipped needed
job never skips it, and a cancelled run fails it; it fails closed on a missing
artifact unless `optional` is set. If the caller job itself is skipped, GitHub reports one check named after
the caller and never creates `sonarqube / pr-gate`, so the required check stays
missing and the pull request stays blocked. Don't skip the caller on pull
requests by change detection: the gate's own docs-only filter passes those.

Don't filter `pull_request` by branch. GitHub runs a `branches: [main]` workflow
for every layer of a linked stack, but not for a pull request that was opened on
another branch before its stack was linked. The `pr-gate` job itself runs for
every `pull_request` and `merge_group` event and never skips.

### What it does

| Event | Result |
| --- | --- |
| `SONAR_PR_GATE` is `off` | Passes with a warning that names the switch. Nothing else runs. |
| `merge_group` | Passes with a notice. The gate ran on the PR, and `sonarqube / main-health` guards the queue. No scan, no token. |
| `pull_request` from a fork | Fails with an error. Forks get no OIDC token, so they can't be analysed: a maintainer must push the commit to a branch in this repository and open the pull request from there. No checkout, no token. |
| `pull_request`, docs only | Passes with a notice. Same docs-only rule as `analyze` (`include_readme` applies), applied to the pull request's own changes. |
| `pull_request` into any branch | Scans the files the pull request changes. The job fails unless the PR quality gate is `OK`. |
| Any other event (for example `push`) | The job is skipped. It isn't the required check for those events. |

The kill switch, merge-group and fork decisions are made in the
job's first step, before any network call, checkout or token request.
`pr_gate.py` (`decide`) re-checks them and fails closed if it disagrees.

A merge group passes without a scan because a pull request can enter the queue
only after its own required `sonarqube / pr-gate` passed on its head, and
`sonarqube / main-health` guards the queue.

A scan passes `sonar.pullrequest.key` (the event's PR number, which must
match the OIDC `ref` `refs/pull/<n>/merge`), `sonar.pullrequest.branch`
(`github.head_ref`), `sonar.pullrequest.base` (the event's base branch, checked
against the OIDC claims and `GITHUB_BASE_REF`), `sonar.scm.revision` (the PR head),
`sonar.projectKey` and `sonar.qualitygate.wait=true` with a 900 second
timeout. Private repositories get a pr-scope project token from the broker,
revoked on exit. Public repositories use `project_token`. The step summary
links `https://sonarqube.rckt.tech/dashboard?id=<key>&pullRequest=<n>` and
shows the gate status.

### Stacked pull requests

A pull request's own changes are the diff from the merge base of its head and
its base branch to its head. In a stack the base is the layer below. The gate
never needs `github.event.pull_request.stack`: a pull request opened before its
stack was linked doesn't have it, and a rerun replays the same event.

The base branch is read as it is when the job runs, so a rerun sees where it is
now. The check fails, and says what to do, when there is no clear diff:

| The base branch | Recovery |
| --- | --- |
| No longer exists (merged or deleted) | GitHub moves the pull request to the stack's base. Push to it. |
| Was rewritten after the pull request was built on it | Rebase the pull request and push. `gh stack rebase` or **Rebase stack** does this. |
| Has no single common commit with the pull request | Rebase and push. |
| Already contains the pull request's head | Push a new commit. |

New commits on the layer below don't matter: the diff stays the same. After the
layer below merges, GitHub rebases the next one onto the stack's base. That is a
push, so it gets a fresh run against its new base.

SonarQube only ever analyses main as a branch, so it doesn't know the layer
below. Our server runs Community Build with the community branch plugin. For an
unknown base the plugin uses main as the reference branch and keeps the given
name for the git comparison. The scanner then takes the changed lines from
`git diff <merge base>`, and the server reports only issues on those lines. This
comes from reading the source (plugin 26.12.0, scanner engine 26.4, server
26.9), not from a live scan of a stack.

If the scanner can't find the base branch in git it only logs a warning, marks
no line as new, and the quality gate passes. The gate therefore checks first
that the branch exists, and refuses a base branch name with characters other
than ASCII letters, digits and `_ . / @ + # = , -`.

Known gap: changing a pull request's base doesn't rerun CI. Its result then
still describes the changes against the old base, until the next push. The full
scan of main after the merge is the backstop.

### Pull request code is data

- The PR head is checked out without credentials, LFS or submodules, with
  full history for the base comparison. git runs over it with hooks and
  fsmonitor disabled, `--no-ext-diff` and `--no-textconv`, and no global or
  system config.
- Nothing from the checkout is executed or sourced. The scanner is the
  checksum-verified binary that `analyze` uses.
- Symbolic links in the PR tree are deleted before analysis.
- Coverage artifacts (`artifactN`, `pathN`, `optional`) come from jobs that
  ran PR code, so they are untrusted too. They are downloaded to a staging
  directory, then copied in as new plain files. `pathN` must be relative,
  inside the workspace and outside `.git`. Links are never followed. Each file
  is created with `O_CREAT|O_EXCL|O_NOFOLLOW`, so an existing file fails the
  check. A file at or under a path tracked at the PR head (`git ls-files`),
  anything under `.git`, and any file named `.gitignore`, `.gitattributes` or
  `sonar-project.properties` fail the check. After placement, a content diff
  (`git diff --name-status`) must show no change to tracked files apart from
  the deleted symbolic links.
- The scanned bytes are the committed bytes. A PR's `.gitattributes` decides
  how checkout writes files (`working-tree-encoding`, `ident`, `eol`, filters),
  which could make the scanner misread or skip code. Before analysis the job
  writes `* -text -ident -filter !working-tree-encoding !eol` to
  `.git/info/attributes`, which outranks every `.gitattributes`, rebuilds the
  index from `HEAD` with `git read-tree` (dropping the cached file metadata
  that would make `checkout-index` skip files that look unchanged), rewrites
  every tracked file with `git checkout-index`, and then hashes each regular
  file and fails unless it matches its committed blob.
- SCM exclusions are off (`-Dsonar.scm.exclusions.disabled=true`). The
  scanner would otherwise skip files that `.gitignore` names, and a PR could
  add a `.gitignore` that hides its own code. Exclusions come only from main's
  `sonar.exclusions`.
- A branch name containing `${` fails the check, because the scanner expands
  placeholders.
- The scanner gets only `PATH`, locale, `JAVA_HOME`, proxy variables, its
  token and a fresh home, so no `SONAR_SCANNER_OPTS`,
  `SONARQUBE_SCANNER_PARAMS`, `sonar.*` or OIDC value reaches it. Its output
  can't issue workflow commands.

### Scanner settings come from main

The scanner gets `-Dproject.settings=<file in $RUNNER_TEMP>`, so it never
reads the PR's `sonar-project.properties`. That file holds the defaults
`analyze` writes (`sonar.sources=.` and its exclusions), overridden by these
keys from `sonar-project.properties` at main's tip:

- `sonar.sources`, `sonar.tests`, `sonar.inclusions`, `sonar.exclusions`,
  `sonar.test.inclusions`, `sonar.test.exclusions`,
  `sonar.coverage.exclusions`, `sonar.cpd.exclusions`
- `sonar.sourceEncoding`, `sonar.python.version`,
  `sonar.typescript.tsconfigPath`, `sonar.typescript.tsconfigPaths`
- `sonar.go.coverage.reportPaths`, `sonar.javascript.lcov.reportPaths`,
  `sonar.typescript.lcov.reportPaths`, `sonar.python.coverage.reportPaths`,
  `sonar.coverage.jacoco.xmlReportPaths`, `sonar.dart.lcov.reportPaths`

These keys choose what is analysed and where coverage reports are. None names
a host, token, project, executable or scanner switch. Every other key is
dropped and logged, for example `sonar.projectKey`, `sonar.host.url`,
`sonar.scm.disabled` and `sonar.typescript.node`. A PR that changes
`sonar-project.properties` therefore can't widen its own exclusions. The
change takes effect on PRs after it merges.

They never come from the base branch of a stacked pull request: the layer below
is unreviewed. They come from main's tip, not from the commit where the pull
request left main, because the author chooses that commit and could choose an
old one with looser settings.

### Failure modes (all fail closed)

- Broker or SonarQube unreachable, a scanner error, or a gate timeout: fails.
- The PR number, base or head branch disagree between the event, the OIDC
  claims and the runner: fails.
- The pull request's own changes can't be worked out (see Stacked pull
  requests), or main's `sonar-project.properties` is malformed: fails.
- A missing OIDC token (the caller didn't grant `id-token: write`): fails.
- A pull request from a fork: fails.
- A coverage artifact that would overwrite a file, create a tracked or
  protected path, or change a tracked file: fails.

### Known limits

- Changing a pull request's base doesn't rerun the scan (see Stacked pull
  requests).
- A same-repository pull request can edit its own caller workflow, for
  example to drop the `sonarqube` job or repin it. Org-level required
  workflows would close that; the decision belongs to RCK-2052.
- Dependabot pull requests get no OIDC token, so they fail closed until a
  policy for them is chosen.

### Kill switch and rollback

Set the org variable `SONAR_PR_GATE` to `off`. Every `sonarqube / pr-gate` run
then passes with a warning, before any network call, checkout or token. Any
other value, or no value, means on. To roll back further, repin callers to an
earlier revision, or remove `sonarqube / pr-gate` from the required checks
before you delete a caller.

The broker trusts only revisions in `workflow.sha`, so release a new revision
as described under main health below.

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
result with a failure. A new approval or author marker therefore doesn't
re-run the check by itself (see the exemption section).

### Pass and fail

The check passes only when all of these hold:

- the gate `status` is `OK`;
- `reason` is null and `submitter` is `sonar-ci-main` (the broker's main-scope
  login);
- `revision` is main's head or one of its ancestors (compare API).

Any other result fails the check: `ERROR`, `WARN`, `NONE`, `UNTRUSTED`, a
missing status, or a revision main can't reach. The failure reads:

`main quality gate is <status> since <sha> (https://sonarqube.rckt.tech/dashboard?id=<project>). Tracking: <tracking_url>. Fix PRs need a maintainer to apply the sonar-main-fix label and authorize the PR's current head.`

The tracking sentence appears only when `tracking_url` is set. If the gate
fails only because of trust (untrusted submitter, unreachable revision),
`<status>` reads `UNTRUSTED`.

### Exemption: `sonar-main-fix`

A PR may merge while main is red only when both of these hold:

1. **Label.** It carries `sonar-main-fix`, and the most recent `labeled` or
   `unlabeled` event for that label (issue events API) is `labeled` by a
   maintainer.
2. **Authorization of the head.** One of these reviews API records must name
   the PR's current head SHA in GitHub's `commit_id`:
   - A maintainer other than the PR author has an `APPROVED` review. Each
     reviewer's latest decisive review counts: a later `CHANGES_REQUESTED`,
     or the approval being dismissed, withdraws it. A later comment does not.
   - The PR author is a maintainer and records a `COMMENTED` review whose
     body is exactly `sonar-main-fix <full-head-sha>`. Surrounding whitespace
     is ignored. The marker SHA and `commit_id` must both be the current
     head. A `CHANGES_REQUESTED`, `DISMISSED` or `APPROVED` review never
     authorizes this path. A later decisive `CHANGES_REQUESTED` or dismissed
     review by the author withdraws an earlier marker.

`commit_id` is recorded by GitHub, so commit dates play no part.

A maintainer is a user whose role on the repository is `admin` or `maintain`,
or the Remy app, `rckt-remy[bot]` (type `Bot`). The labeller and the
authorizer may be the same maintainer, including the PR author.

The authorization binds the exemption to a revision. If the author pushes
after a maintainer labels and authorizes, the new head has no authorization
and the check fails until the current head is authorized again. A label
applied by anyone who is not a maintainer fails, and so does a label that was
removed and then re-added by someone else. An approval by the author or by a
non-maintainer, a marker from anyone other than the maintainer author, a
stale head, or a `CHANGES_REQUESTED` or dismissed review, doesn't count.

Order matters for re-runs. The check runs on `labeled`, `unlabeled` and new
pushes, but not on reviews. Authorize the head first, then apply the label,
and the `labeled` run passes. If the label is already on, re-run the failed
check after authorizing. A re-run judges the commit the check is reported on
(the event's head SHA) and fails closed if the PR's head has moved since; the
newer commit gets its own run.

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

- To unblock a single fix PR, have a maintainer authorize its current head
  and apply `sonar-main-fix`.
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
