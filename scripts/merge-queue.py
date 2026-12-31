#!/usr/bin/env python3
"""Keeps the merge queue moving when a build in it fails (merge-queue.yml runs this).

    python3 -I scripts/merge-queue.py             # does what's needed, and says what
    python3 -I scripts/merge-queue.py --dry-run   # only says it
    python3 -I scripts/merge-queue.py --selftest

Each build in the queue holds its own pull request and everything ahead of it, and a build that passes lands them all. ci.yml
tests one queue build at a time, and of those waiting GitHub keeps only the newest. So finished pull requests land together on
one Mac run, and usually this has nothing to do (#433).

When a build fails, one of the changes in it is at fault. This tries the failed jobs once more, in case it was chance. If they
fail again it tests the build halfway to the failure, and so on, until the first build that fails has nothing untested ahead of
it. Then it takes that pull request out of the queue and says so there. It only ever starts CI's own runs, so every result
is a real one.
"""
import calendar
import json
import os
import subprocess
import sys
import time

WORKFLOW = "ci.yml"
# Two failures before anybody is looked for: the failed build's own second try, or a build that also holds what's in it.
TRIES = 2
# A run this new can belong to a build the queue doesn't list yet.
SETTLED = 5 * 60


def decide(builds):
    """What to do next, as (action, place) or None. builds, front first: `state` is passed, failed, going or none (its run
    was replaced before it started), and `failures` is how often it failed.

    The newest one waiting is replaced when a run is started again, which is what makes room for the one that's asked for."""
    good = max((i for i, b in enumerate(builds) if b["state"] == "passed"), default=-1)
    after = range(good + 1, len(builds))
    bad = next((i for i in after if builds[i]["state"] == "failed"), None)
    if bad is None:
        # GitHub starts the newest by itself. This is for when its run was lost.
        return None if not after or any(builds[i]["state"] == "going" for i in after) else ("test", after[-1])
    ahead = range(good + 1, bad)
    if any(builds[i]["state"] == "going" for i in ahead):
        return None
    if sum(builds[i]["failures"] for i in range(bad, len(builds))) < TRIES:
        # A build behind it that's going holds the same change, so that's the second try.
        return None if any(builds[i]["state"] == "going" for i in range(bad, len(builds))) else ("retry", bad)
    if ahead:
        return "test", ahead[(len(ahead) - 1) // 2]
    return "remove", bad


def gh(*args):
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def api(path, *more):
    return json.loads(gh("api", path, *more) or "null")


REPO = os.environ.get("GITHUB_REPOSITORY", "")
QUEUE = """query($owner:String!,$name:String!){repository(owner:$owner,name:$name){
  defaultBranchRef{target{... on Commit{history(first:50){nodes{oid}}}}}
  mergeQueue{entries(first:50){nodes{position headCommit{oid} pullRequest{id number}}}}}}"""


def graphql(query, **fields):
    return api("graphql", "-f", f"query={query}", *(part for k, v in fields.items() for part in ("-f", f"{k}={v}")))["data"]


def failures(run):
    """How often this build failed. A run started again keeps its number, and its earlier tries are asked for one by one."""
    count = int(run["conclusion"] in ("failure", "timed_out"))
    for attempt in range(1, run["run_attempt"]):
        count += api(f"repos/{REPO}/actions/runs/{run['id']}/attempts/{attempt}")["conclusion"] in ("failure", "timed_out")
    return count


def state(run):
    if not run:
        return "none"
    if run["status"] != "completed":
        return "going"
    return {"success": "passed", "failure": "failed", "timed_out": "failed"}.get(run["conclusion"], "none")


def read():
    owner, name = REPO.split("/")
    # The runs first: a build that joins in between then has no run here, and never the other way round.
    runs = api(f"repos/{REPO}/actions/workflows/{WORKFLOW}/runs?event=merge_group&per_page=100")["workflow_runs"]
    found = graphql(QUEUE, owner=owner, name=name)["repository"]
    newest = {}
    for run in runs:
        newest.setdefault(run["head_sha"], run)
    entries = sorted((found["mergeQueue"] or {"entries": {"nodes": []}})["entries"]["nodes"], key=lambda e: e["position"])
    builds = []
    for entry in entries:
        if not entry["headCommit"]:
            continue
        run = newest.get(entry["headCommit"]["oid"])
        builds.append({"number": entry["pullRequest"]["number"], "id": entry["pullRequest"]["id"], "commit": entry["headCommit"]["oid"],
                       "run": run, "state": state(run), "failures": failures(run) if run else 0})
    landed = {c["oid"] for c in found["defaultBranchRef"]["target"]["history"]["nodes"]}
    return builds, runs, landed


def left_over(runs, builds, landed, now):
    """Runs of builds that left the queue. They can't land any more, and would keep the next build waiting for its turn."""
    here = {b["commit"] for b in builds} | landed
    return [r for r in runs if r["status"] != "completed" and r["head_sha"] not in here
            and now - calendar.timegm(time.strptime(r["created_at"], "%Y-%m-%dT%H:%M:%SZ")) > SETTLED]


NOTE = """This left the merge queue because its checks fail there: they failed {failures}, and everything ahead of it has passed. [The failed run]({url}) says what broke.

It may pass on its own and fail together with what merged since, so bring the branch up to date with `main` first. After the fix, queue it again with `gh pr merge {number} --auto --squash`."""


def times(count):
    return "once" if count == 1 else f"{count} times"


def main(dry_run):
    builds, runs, landed = read()
    for b in builds:
        print(f"#{b['number']} {b['commit'][:9]} {b['state']}, failed {times(b['failures'])}")
    for run in left_over(runs, builds, landed, time.time()):
        print(f"stopping {run['html_url']}: its build left the queue")
        if not dry_run:
            subprocess.run(["gh", "api", "-X", "POST", f"repos/{REPO}/actions/runs/{run['id']}/cancel"], check=False)
    todo = decide(builds)
    if not todo:
        print("Nothing to do.")
        return
    action, place = todo
    b = builds[place]
    print(f"{action} #{b['number']}")
    if dry_run:
        return
    if action == "remove":
        graphql("mutation($id:ID!){dequeuePullRequest(input:{id:$id}){clientMutationId}}", id=b["id"])
        behind = sum(x["failures"] for x in builds[place + 1:])
        said = times(b["failures"]) + (f", builds on top of it failed {times(behind)}" if behind else "")
        gh("pr", "comment", str(b["number"]), "--repo", REPO, "--body", NOTE.format(failures=said, url=b["run"]["html_url"], number=b["number"]))
    elif not b["run"]:
        print("::warning::It has no run to start again yet.")
    else:
        gh("api", "-X", "POST", f"repos/{REPO}/actions/runs/{b['run']['id']}/{'rerun-failed-jobs' if action == 'retry' else 'rerun'}")


def selftest():
    def queue(text):
        """A letter a build, front first: p passed, f failed once, F failed twice, g going, r going again after a failure, . no run."""
        states = {"p": ("passed", 0), "f": ("failed", 1), "F": ("failed", 2), "g": ("going", 0), "r": ("going", 1), ".": ("none", 0)}
        return [dict(zip(("state", "failures"), states[c])) for c in text]
    cases = {
        "": None, "g": None, "g...g": None, "p": None, "..p": None,
        "....": ("test", 3), "p..": ("test", 2),      # the newest one's run was lost
        "....f": ("retry", 4), "....fg": None, "....r": None,
        "....F": ("test", 1), "....ff": ("test", 1),  # a second failure, of its own or on top of it
        ".g..F": None, ".p..F": ("test", 2), ".pp.F": ("test", 3), ".pppF": ("remove", 4),
        ".f..F": ("test", 0), "gf..F": None, "pf..F": ("remove", 1), "f...F": ("remove", 0),
        "f": ("retry", 0), "F": ("remove", 0), "f..p": None, "f..pf": ("retry", 4),
        "....Fg": ("test", 1),                        # what's behind a failure doesn't hold up the search
    }
    wrong = [f"{text!r}: got {got}, want {want}" for text, want in cases.items() if (got := decide(queue(text))) != want]
    old, new = "2026-01-01T00:00:00Z", "2026-01-01T00:59:00Z"
    runs = [{"head_sha": sha, "status": status, "created_at": at} for sha, status, at in
            [("queued", "in_progress", old), ("landed", "in_progress", old), ("gone", "completed", old), ("gone", "pending", old), ("joining", "queued", new)]]
    stopped = left_over(runs, [{"commit": "queued"}], {"landed"}, 1767229200)  # 2026-01-01T01:00:00Z
    if stopped != [runs[3]]:
        wrong.append(f"would stop {stopped}")
    print("\n".join(wrong) or "merge-queue selftest ok")
    return bool(wrong)


if __name__ == "__main__":
    sys.exit(selftest() if "--selftest" in sys.argv else main("--dry-run" in sys.argv))
