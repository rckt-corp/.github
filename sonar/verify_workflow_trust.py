"""Validate an approval against the signed history of shared CI."""

import hashlib
import json
from pathlib import Path
import re
import subprocess

PROFILES = {
    "analysis-main": (".github/workflows/sonar-analysis.yml", frozenset({"analyze"})),
    "analysis-pr": (".github/workflows/sonar-analysis.yml", frozenset({"analyze", "pr-gate"})),
    "main-health": (".github/workflows/sonar-main-health.yml", frozenset({"main-health"})),
}
MAX_BYTES = 32768
# This already-approved main-only scanner predates the current main history.
LEGACY_MAIN = "5c35630325f1534105fd44fb5505a33800922782"


def unique_keys(items):
    ordered = dict(items)
    if len(ordered) != len(items):
        raise ValueError("Duplicate workflow approval")
    return ordered


def main():
    path = Path(__file__).with_name("workflow-trust.json")
    raw = path.read_bytes()
    if len(raw) > MAX_BYTES:
        raise ValueError("SonarQube workflow approvals exceed the consumer limit")
    profiles = json.loads(raw, object_pairs_hook=unique_keys)
    if not isinstance(profiles, dict) or profiles.keys() != PROFILES.keys():
        raise ValueError("Unexpected SonarQube workflow approval profiles")
    verified = set()
    for profile, approvals in profiles.items():
        if not isinstance(approvals, dict) or not approvals:
            raise ValueError(f"No approvals for {profile}")
        workflow, expected_jobs = PROFILES[profile]
        for sha, digest in approvals.items():
            if not re.fullmatch(r"[0-9a-f]{40}", sha) or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ValueError(f"Invalid SHA or workflow digest for {profile}")
            legacy = profile == "analysis-main" and sha == LEGACY_MAIN
            if not legacy:
                subprocess.run(["git", "merge-base", "--is-ancestor", sha, "refs/remotes/origin/main"], check=True)
            if sha not in verified:
                verified_value = subprocess.check_output([
                    "gh", "api", f"repos/rckt-corp/.github/commits/{sha}",
                    "--jq", ".commit.verification.verified",
                ], text=True).strip()
                if verified_value != "true":
                    raise ValueError(f"SonarQube workflow commit {sha} is unsigned")
                verified.add(sha)
            if legacy:
                source = subprocess.check_output([
                    "gh", "api", "-H", "Accept: application/vnd.github.raw+json",
                    f"repos/rckt-corp/.github/contents/{workflow}?ref={sha}",
                ])
            else:
                source = subprocess.check_output(["git", "show", f"{sha}:{workflow}"])
            if hashlib.sha256(source).hexdigest() != digest:
                raise ValueError(f"Workflow digest does not match {sha}:{workflow}")
            jobs = set(re.findall(rb"(?m)^  ([a-z][a-z0-9-]*):\s*$", source.split(b"\njobs:\n", 1)[-1]))
            if jobs != {job.encode() for job in expected_jobs}:
                raise ValueError(f"{sha}:{workflow} has the wrong jobs for {profile}")
    if profiles["analysis-main"].keys() & profiles["analysis-pr"].keys():
        raise ValueError("An analysis revision may use only one profile")
    print(f"Verified {len(verified)} signed SonarQube workflow revisions on main.")


if __name__ == "__main__":
    main()
