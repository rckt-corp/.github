## Local quality and SonarQube

Run `python3 .rckt/quality.py install` after cloning. It installs Git hooks
and provisions missing Lefthook and Gitleaks via mise, plus the SonarQube CLI
(`sonar`). Include `~/.local/bin` in PATH. Run `python3 .rckt/quality.py check`
before handing off changes. Pre-commit checks the index. Pre-push checks outgoing
commits. Fix failures before retrying.

Sign in once with `sonar auth login -s https://sonarqube.rckt.tech`.
Use `sonar analyze secrets --stdin` for local input. The hooks require offline
checks and add Sonar secrets analysis when signed in. Set `RCKT_REQUIRE_SONAR=1`
to require authentication. Never put credentials in the repo.

- Read the permanent gate with `sonar qg status -p rckt-corp_.github`.
- Review findings with `sonar list issues -p rckt-corp_.github`.

These results describe the latest analyzed main revision. Only CI publishes
functional changes on main. Never create per-branch projects or publish a local
checkout to this project.

A pull request that changes more than Markdown runs `sonarqube / pr-gate`. It
scans only the changed files, with coverage from the tests that pull request
already ran. `tests` fails when that scan fails, is cancelled or is skipped.
Markdown pull requests run no tests and no scan. The merge queue runs the tests
and no scan. Pushes to main keep the full scan. Never make `sonarqube / pr-gate` a
required check: `tests` covers it. The org variable `SONAR_PR_GATE=off` is the
kill switch: the gate then passes without analysis. Changing a pull request's base
does not rerun CI, so its result still describes the old base until the next push.

## SonarQube workflow approval

`sonar/workflow-trust.json` is the approval list consumed by runner admission
and the private SonarQube broker. Merge a workflow change through the existing
checks, then review a change to the approval list with the signed, full commit
SHA and the SHA-256 of the exact workflow file at that commit. A workflow uses
the `analysis-main`, `analysis-pr`, or `main-health` profile that matches its
jobs. Keep existing approvals until all callers have moved. Once the approval
is on protected main, update callers to the approved commit. Organization
gate entry points for the private repositories live here alongside the public
entry points. Changes to the gate scope and enforcement remain in Terraform.
