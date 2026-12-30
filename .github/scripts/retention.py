"""StreamVault Actions storage: preview by default, never delete runs or releases."""

import argparse
import json
import os
import re
import subprocess
import time
from collections import defaultdict

REPO = 823782884
NAME = "Serph91P/StreamVault"
TEST_WORKFLOW = 238197179
# docker-build, release, security-scan, test. Never include dynamic GitHub workflows.
WORKFLOWS = {114530715, 226893829, 238197180, TEST_WORKFLOW}


def positive(value):
    return type(value) is int and value > 0


def group(run):
    source = (run.get("head_repository") or {}).get("id")
    branch = run.get("head_branch")
    if (
        run["repository"]["id"] == REPO
        and run["workflow_id"] in WORKFLOWS
        and run["status"] == "completed"
        and positive(source)
        and branch
        and positive(run["run_attempt"])
        and positive(run["run_number"])
    ):
        return run["workflow_id"], source, branch


def candidates(runs, artifacts):
    # Rank distinct logical runs, not artifacts, upload times or attempts.
    by_id = {}
    groups = defaultdict(list)
    for run in runs:
        key = group(run)
        if key:
            groups[key].append(run)
            by_id[run["id"]] = run
    for rows in groups.values():
        rows.sort(key=lambda r: r["run_number"], reverse=True)
    for item in artifacts:
        link = item.get("workflow_run") or {}
        run = by_id.get(link.get("id"))
        if not run or item["expired"] is not False:
            continue
        key = group(run)
        # Rerunning only Backend Tests can reuse this upload from a completed run.
        if key[0] == TEST_WORKFLOW and item.get("name") == "backend-base-coverage":
            continue
        if (
            link.get("repository_id"),
            link.get("head_repository_id"),
            link.get("head_branch"),
        ) != (REPO, *key[1:]):
            continue
        keep = groups[key][:2]
        if (
            len(keep) == 2
            and keep[0]["run_number"] > keep[1]["run_number"] > run["run_number"]
        ):
            yield item, run, keep


def api(path, method="GET"):
    # Never follow server-supplied pagination URLs or replay a stale DELETE.
    for attempt in range(3):
        delay = 2**attempt
        try:
            reply = subprocess.run(
                [
                    "gh",
                    "api",
                    "--hostname",
                    "github.com",
                    "-i",
                    "-X",
                    method,
                    f"repos/{NAME}/{path}",
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
            headers, _, body = reply.stdout.partition("\n\n")
            match = re.match(r"HTTP/[^ ]+ (\d+)", headers)
            status = int(match[1]) if match else 0
            if not reply.returncode and status == (200 if method == "GET" else 204):
                return json.loads(body) if method == "GET" else None
            # On 403/429, stop for a fresh run rather than retry before the limit clears.
            if status not in (0, 500, 502, 503, 504):
                break
            retry = re.search(r"^retry-after: *(\d+)", headers, re.I | re.M)
            if retry:
                delay = max(delay, int(retry[1]))
            if delay > 60:
                break
        except subprocess.TimeoutExpired:
            status = 0
        if method != "GET" or attempt == 2:
            break
        time.sleep(delay)
    raise RuntimeError(f"{method} {path}: HTTP {status}; retry with a fresh inventory")


def pages(get, resource, field):
    rows = []
    total = None
    seen = set()
    while True:
        page = get(f"actions/{resource}?per_page=100&page={len(rows) // 100 + 1}")
        if total is None:
            total = page["total_count"]
        batch = page[field]
        label = f"{resource} page {len(rows) // 100 + 1}"
        if page["total_count"] != total:
            raise RuntimeError(f"Moving inventory: {label} total changed")
        expected = min(100, total - len(rows))
        if len(batch) != expected:
            raise RuntimeError(
                f"Incomplete inventory: {label}: expected {expected}, got {len(batch)}"
            )
        for item in batch:
            if not positive(item["id"]) or item["id"] in seen:
                raise RuntimeError("Invalid or duplicate ID")
            seen.add(item["id"])
        rows.extend(batch)
        if len(rows) == total:
            return rows


def closed(get, number):
    pr = get(f"pulls/{number}")
    return (
        pr["number"] == number
        and pr["base"]["repo"]["id"] == REPO
        and pr["state"] == "closed"
    )


def unchanged(get, run):
    current = get(f"actions/runs/{run['id']}")
    return group(current) == group(run) and all(
        current[field] == run[field] for field in ("id", "run_number", "run_attempt")
    )


def clean(request, apply=False):
    # Reject short artifact inventories before reading the entire run history.
    artifacts = pages(request, "artifacts", "artifacts")
    runs = pages(request, "runs", "workflow_runs")
    caches = pages(request, "caches", "actions_caches")
    old = list(candidates(runs, artifacts))
    states = {}
    stale = []
    for cache in caches:
        match = re.fullmatch(r"refs/pull/([1-9][0-9]*)/merge", cache["ref"])
        if match:
            number = int(match[1])
            if number not in states:
                states[number] = closed(request, number)
            if states[number]:
                stale.append((cache, number))
    report = dict(
        runs=len(runs),
        artifacts=len(artifacts),
        caches=len(caches),
        artifact_candidates=len(old),
        cache_candidates=len(stale),
        artifact_bytes=sum(a["size_in_bytes"] for a, _, _ in old),
        cache_bytes=sum(c["size_in_bytes"] for c, _ in stale),
        deleted=0,
        apply=apply,
    )
    if apply:
        # Bounded batches keep the hourly token and secondary write budgets in view.
        for cache, number in stale[:30]:
            if closed(request, number):
                request(f"actions/caches/{cache['id']}", "DELETE")
                report["deleted"] += 1
                time.sleep(1)
        for item, run, keep in old[:40]:
            # Recheck the artifact's run last to minimize the window for a rerun.
            if all(unchanged(request, row) for row in [*keep, run]):
                request(f"actions/artifacts/{item['id']}", "DELETE")
                report["deleted"] += 1
                time.sleep(1)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.apply and not (
        os.getenv("GITHUB_REPOSITORY") == NAME
        and os.getenv("GITHUB_REPOSITORY_ID") == str(REPO)
        and os.getenv("GITHUB_EVENT_NAME") == "schedule"
        and os.getenv("GITHUB_REF") == "refs/heads/main"
        and os.getenv("RETENTION_ENABLED") == "true"
        and os.getenv("GITHUB_RUN_ATTEMPT") == "1"
    ):
        parser.error(
            "apply requires an enabled first scheduled run on StreamVault main"
        )
    print(json.dumps(clean(api, args.apply), sort_keys=True))
