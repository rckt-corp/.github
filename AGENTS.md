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
