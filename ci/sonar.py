"""Compare two Git revisions in a fresh local SonarQube Community Build."""

import base64
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request

URL = "http://127.0.0.1:19000"
PROJECT = "public-check"
GATE = "Changed code"
# The fresh upstream container requires its default login as the initial
# password. Change it to a fresh random value before analyzing source.
INITIAL_LOGIN = "admin"
password = INITIAL_LOGIN


def api(route, *, post=False, **fields):
    data = urllib.parse.urlencode(fields)
    url = URL + "/api/" + route
    auth = base64.b64encode((INITIAL_LOGIN + ":" + password).encode()).decode()
    req = urllib.request.Request(
        url if post else url + "?" + data,
        data=data.encode() if post else None,
        headers={"Authorization": "Basic " + auth},
    )
    with urllib.request.urlopen(req, timeout=20) as res:
        return json.loads(res.read() or "{}")


def setup():
    global password
    for _ in range(120):
        try:
            if api("system/status")["status"] == "UP":
                break
        except OSError:
            pass
        time.sleep(2)
    else:
        raise RuntimeError("SonarQube did not start")
    new = "Ci-9!" + secrets.token_urlsafe(32)
    api(
        "users/change_password",
        post=True,
        login=INITIAL_LOGIN,
        previousPassword=password,
        password=new,
    )
    password = new
    api(
        "projects/create",
        post=True,
        name=PROJECT,
        project=PROJECT,
        mainBranch="main",
        visibility="private",
    )
    api("qualitygates/create", post=True, name=GATE)
    for condition in api("qualitygates/show", name=GATE)["conditions"]:
        api("qualitygates/delete_condition", post=True, id=condition["id"])
    for metric, op, error in [
        ("new_violations", "GT", 0),
        ("new_duplicated_lines_density", "GT", 3),
        ("new_security_hotspots_reviewed", "LT", 100),
    ]:
        api(
            "qualitygates/create_condition",
            post=True,
            gateName=GATE,
            metric=metric,
            op=op,
            error=error,
        )
    api("qualitygates/select", post=True, gateName=GATE, projectKey=PROJECT)
    return api(
        "user_tokens/generate",
        post=True,
        name="scan",
        projectKey=PROJECT,
        type="PROJECT_ANALYSIS_TOKEN",
    )["token"]


def snapshot(collection, **params):
    items = {}
    page = 1
    while True:
        res = api(collection + "/search", p=page, ps=100, **params)
        total = res["paging"]["total"]
        for item in res[collection]:
            items[item["key"]] = item
        if len(items) == total:
            return items
        if not res[collection] or page >= 100:
            raise RuntimeError("Incomplete findings")
        page += 1


def scan(sha, token, workspace):
    subprocess.run(["git", "checkout", "--detach", sha], check=True)
    settings = workspace / "scanner.properties"
    settings.write_text(
        "sonar.sources=.\nsonar.exclusions=**/.git/**,**/node_modules/**\n"
    )
    report = workspace / "report"
    report.unlink(missing_ok=True)
    subprocess.run(
        [
            os.environ["SCANNER"],
            f"-Dproject.settings={settings}",
            f"-Dsonar.host.url={URL}",
            f"-Dsonar.projectKey={PROJECT}",
            f"-Dsonar.scm.revision={sha}",
            f"-Dsonar.working.directory={workspace}/work",
            f"-Dsonar.scanner.metadataFilePath={report}",
            "-Dsonar.qualitygate.ignoreSmallChanges=false",
        ],
        check=True,
        timeout=600,
        env={"PATH": os.environ["PATH"], "HOME": str(workspace), "SONAR_TOKEN": token},
    )
    job = {
        key: value
        for key, value in (
            line.split("=", 1) for line in report.read_text().splitlines()
        )
    }["ceTaskId"]
    for _ in range(100):
        task = api("ce/task", id=job)["task"]
        if task["status"] == "SUCCESS":
            break
        if task["status"] not in ("PENDING", "IN_PROGRESS"):
            raise RuntimeError("Failed analysis")
        time.sleep(3)
    analysis = api("project_analyses/search", project=PROJECT, ps=1)["analyses"][0]
    if task.get("analysisId") != analysis["key"] or analysis.get("revision") != sha:
        raise RuntimeError("Analysis mismatch")
    measures = api(
        "measures/component", component=PROJECT, metricKeys="duplicated_lines"
    )["component"]["measures"]
    return (
        analysis["key"],
        snapshot("issues", componentKeys=PROJECT, resolved="false"),
        snapshot("hotspots", projectKey=PROJECT, status="TO_REVIEW"),
        int(measures[0]["value"]) if measures else 0,
    )


def main():
    token = setup()
    base = os.environ["BASE"]
    head = os.environ["GITHUB_SHA"]
    subprocess.run(["git", "merge-base", "--is-ancestor", base, head], check=True)
    with tempfile.TemporaryDirectory() as tmp:
        previous, before, reviewed, original = scan(base, token, Path(tmp))
        api(
            "new_code_periods/set",
            post=True,
            project=PROJECT,
            branch="main",
            type="SPECIFIC_ANALYSIS",
            value=previous,
        )
        current, after, hotspots, duplicates = scan(head, token, Path(tmp))
    status = api("qualitygates/project_status", analysisId=current)["projectStatus"]
    issues = after.keys() - before.keys()
    review = hotspots.keys() - reviewed.keys()
    passed = (
        status["status"] == "OK"
        and not issues
        and not review
        and duplicates <= original
    )
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
        print(
            f"### SonarQube {'PASS' if passed else 'FAIL'}\n\n{base} → {head}\n",
            file=out,
        )
        print(
            f"{len(issues)} new issues, {len(review)} unreviewed hotspots, {duplicates - original:+d} duplicated lines. Native gate {status['status']}.\n",
            file=out,
        )
        for items, keys in [(after, issues), (hotspots, review)]:
            for key in sorted(keys)[:50]:
                print(
                    "    "
                    + json.dumps(
                        {
                            k: items[key].get(k)
                            for k in ["component", "line", "rule", "message"]
                        }
                    ),
                    file=out,
                )
    if not passed:
        raise SystemExit("Quality gate failed. See summary.")


if __name__ == "__main__":
    main()
