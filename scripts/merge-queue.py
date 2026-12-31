#!/usr/bin/env python3
"""Keeps the merge queue moving when a build in it fails (merge-queue.yml runs this).

    python3 -I scripts/merge-queue.py             # does what's needed, and says what
    python3 -I scripts/merge-queue.py --dry-run   # only says it
    python3 -I scripts/merge-queue.py --selftest

Each build in the queue holds its own pull request and everything ahead of it, and a build that passes lands them all. ci.yml
tests one queue build at a time, and of those waiting GitHub keeps only the newest. So finished pull requests land together on
one Mac run, and usually this has nothing to do (#433).

When a build fails, one of the changes in it may be at fault, or it was chance, or something outside the queue broke. This
tries the failed jobs once more. If they fail again it tests the build halfway to the failure, and so on, until the first build
that fails has nothing untested ahead of it. That pull request leaves the queue once its own build has failed twice and CI has
passed without it since the first failure (it runs CI on main to find out, if nothing else has). GitHub drops a failed build
from the front by itself, sometimes before its second try, so this also puts those back once.

It only ever starts CI's own runs, so every result is a real one, and it keeps no notes: it reads the runs, the queue and each
pull request's history afresh every time.
"""
import calendar
import json
import os
import subprocess
import sys
import time

WORKFLOW = "ci.yml"
TRIES = 2
# A run this new can belong to a build the queue doesn't list yet.
SETTLED = 5 * 60
# How long after CI failed on main itself to try again: main has to be fixed, or an outage has to end.
BROKEN = 60 * 60


def seconds(stamp):
    return calendar.timegm(time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ"))


def verdict(failures, since, on_main, now):
    """What a build with nothing untested ahead of it needs: retry, control (run CI on main), blame, or None to wait.

    since: when its first failed run began. on_main: CI's runs without it, each with a state, when it ended and whether it was
    asked for by this script."""
    if failures < TRIES:
        return "retry"
    later = [r for r in on_main if r["state"] == "going" or r["ended"] > since]
    if any(r["state"] == "passed" for r in later):
        return "blame"
    asked = [r for r in later if r["asked"]]
    if any(r["state"] == "going" for r in asked):
        return None
    failed = max((r["ended"] for r in asked if r["state"] == "failed"), default=None)
    if failed is None:
        return "control"
    return "retry" if now - failed > BROKEN else None


def decide(builds, judge):
    """What to do next, as (action, place) or None. builds, front first: `state` is passed, failed, going or none (its run
    was replaced before it started), and `failures` is how often it failed. judge(build) is its verdict.

    The newest one waiting is replaced when a run is started again, which is what makes room for the one that's asked for."""
    good = max((i for i, b in enumerate(builds) if b["state"] == "passed"), default=-1)
    after = range(good + 1, len(builds))
    bad = next((i for i in after if builds[i]["state"] == "failed"), None)
    if bad is None:
        # GitHub starts the newest by itself. This is for when its run was lost.
        return None if not after or any(builds[i]["state"] == "going" for i in after) else ("test", after[-1])
    ahead, behind = range(good + 1, bad), builds[bad + 1:]
    if any(builds[i]["state"] == "going" for i in ahead):
        return None
    elsewhere = sum(b["failures"] for b in behind)
    if not elsewhere and any(b["state"] == "going" for b in behind):
        # It holds the same change, so it's a second try, and if it passes they all land.
        return None
    if ahead:
        return ("test", ahead[(len(ahead) - 1) // 2]) if builds[bad]["failures"] + elsewhere >= TRIES else ("retry", bad)
    said = judge(builds[bad])
    return said and ({"blame": "remove"}.get(said, said), bad)


def gh(*args):
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def api(path, *more):
    return json.loads(gh("api", path, *more) or "null")


REPO = os.environ.get("GITHUB_REPOSITORY", "")
QUEUE = """query($owner:String!,$name:String!){repository(owner:$owner,name:$name){
  defaultBranchRef{target{... on Commit{history(first:50){nodes{oid}}}}}
  mergeQueue{entries(first:50){nodes{position headCommit{oid} pullRequest{id number}}}}
  pullRequests(states:OPEN,first:100,orderBy:{field:UPDATED_AT,direction:DESC}){nodes{id number isDraft isInMergeQueue headRefOid
    comments(last:20){nodes{createdAt body author{login}}}
    timelineItems(last:30,itemTypes:[ADDED_TO_MERGE_QUEUE_EVENT,REMOVED_FROM_MERGE_QUEUE_EVENT,PULL_REQUEST_COMMIT,HEAD_REF_FORCE_PUSHED_EVENT]){nodes{
      __typename ... on RemovedFromMergeQueueEvent{createdAt reason actor{login} beforeCommit{oid}}}}}}}}"""
QUEUED = "query($id:ID!){node(id:$id){... on PullRequest{mergeQueueEntry{headCommit{oid}}}}}"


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


def removals(pull):
    """This pull request's removals from the queue since its branch last changed, and whether the newest is where it stands."""
    since = []
    for item in pull["timelineItems"]["nodes"]:
        if item["__typename"] in ("PullRequestCommit", "HeadRefForcePushedEvent"):
            since = []
        else:
            since.append(item)
    out = bool(since) and since[-1]["__typename"] == "RemovedFromMergeQueueEvent" and not pull["isInMergeQueue"]
    return [i for i in since if i["__typename"] == "RemovedFromMergeQueueEvent"], out


def record(tried, newest):
    """How often the builds made for one pull request failed, and when the first of those runs began."""
    runs = [(newest[sha], failures(newest[sha])) for sha in dict.fromkeys(tried) if sha in newest]
    return sum(n for _, n in runs), min((seconds(r["created_at"]) for r, n in runs if n), default=0)


def left_over(runs, builds, landed, now):
    """Runs of builds that left the queue, or landed with a newer one. They decide nothing any more, and would keep the next
    build waiting. main's tip stays: its run landed it, and may be a few seconds from done."""
    here = {b["commit"] for b in builds} | set(landed[:1])
    return [r for r in runs if r["status"] != "completed" and r["head_sha"] not in here and now - seconds(r["created_at"]) > SETTLED]


MARK = "<!-- ouro-merge-queue: {head} -->"
AGAIN = "Then queue it again with `gh ouro-pr merge {number}`."
NOTES = {
    "failed": """This left the merge queue because its checks fail there. They failed {failures} with this change in, and CI passed without it: [the failed run]({url}) shows what broke ({jobs}).

They may pass on this branch and fail only together with what merged since, so bring the branch up to date with `main`, then fix it. """ + AGAIN,
    "merge_conflict": """This left the merge queue because it conflicts with `main` or with a change ahead of it. The queue replays each commit by itself, so a branch can conflict here and still merge cleanly.

Bring the branch up to date with `main` and make it one commit: `git fetch origin && git merge origin/main && git reset --soft origin/main && git commit`, then push it with `--force-with-lease`. """ + AGAIN,
    "branch_protection_failure": """This left the merge queue because one of `main`'s rules refused a commit in it. The usual reason is a commit message that credits an AI (`Co-authored-by: Copilot`): the queue lands each commit with its own message.

Take that line out of the branch's commit messages and push it with `--force-with-lease`. """ + AGAIN,
}


def note(pull, head, kind, **facts):
    return NOTES[kind].format(number=pull, **facts) + "\n\nWritten by `merge-queue.yml`.\n" + MARK.format(head=head)


def told(pull, since):
    return any(c["createdAt"] >= since and MARK.format(head=pull["headRefOid"]) in c["body"] for c in pull["comments"]["nodes"])


def times(count):
    return {0: "never", 1: "once"}.get(count, f"{count} times")


def failed_jobs(run):
    """The newest failed try of this run: its page, and the names of the jobs that failed in it."""
    for attempt in range(run["run_attempt"], 0, -1):
        jobs = api(f"repos/{REPO}/actions/runs/{run['id']}/attempts/{attempt}/jobs?per_page=100")["jobs"]
        names = [j["name"] for j in jobs if j["conclusion"] in ("failure", "timed_out")]
        if names:
            return f"{run['html_url']}/attempts/{attempt}", ", ".join(names)
    return run["html_url"], "see its jobs"


class Doer:
    """Does each step, or only says it. One that fails doesn't stop the others, and turns the run red at the end."""

    def __init__(self, dry_run):
        self.dry_run, self.wrong = dry_run, False

    def __call__(self, what, *args):
        print(what)
        if self.dry_run:
            return
        try:
            gh(*args)
        except subprocess.CalledProcessError as error:
            self.wrong = True
            print(f"::error::{what}: {error.stderr.strip()}")


def main(dry_run):
    owner, name = REPO.split("/")
    # The runs first: a build that joins in between then has no run here, and never the other way round.
    runs = api(f"repos/{REPO}/actions/workflows/{WORKFLOW}/runs?event=merge_group&per_page=100")["workflow_runs"]
    main_runs = api(f"repos/{REPO}/actions/workflows/{WORKFLOW}/runs?branch=main&per_page=30")["workflow_runs"]
    found = graphql(QUEUE, owner=owner, name=name)["repository"]
    landed = [c["oid"] for c in found["defaultBranchRef"]["target"]["history"]["nodes"]]
    pulls = {p["number"]: p for p in found["pullRequests"]["nodes"]}
    newest = {}
    for run in runs:
        newest.setdefault(run["head_sha"], run)
    on_main = [{"state": state(r), "ended": seconds(r["updated_at"]), "asked": r["event"] == "workflow_dispatch"}
               for r in main_runs + [r for r in runs if r["head_sha"] in landed]]
    now, do = time.time(), Doer(dry_run)

    builds = []
    for entry in sorted((found["mergeQueue"] or {"entries": {"nodes": []}})["entries"]["nodes"], key=lambda e: e["position"]):
        if not entry["headCommit"]:
            continue
        number, commit = entry["pullRequest"]["number"], entry["headCommit"]["oid"]
        before = [r["beforeCommit"]["oid"] for r in removals(pulls[number])[0]
                  if r["reason"] == "failed_checks" and r["beforeCommit"]] if number in pulls else []
        count, since = record([*before, commit], newest)
        builds.append({"number": number, "id": entry["pullRequest"]["id"], "commit": commit, "run": newest.get(commit),
                       "state": state(newest.get(commit)), "failures": count, "since": since})
        print(f"#{number} {commit[:9]} {builds[-1]['state']}, {times(count)} failed")
    for run in left_over(runs, builds, landed, now):
        do(f"stopping {run['html_url']}: its build left the queue", "api", "-X", "POST", f"repos/{REPO}/actions/runs/{run['id']}/cancel")

    ahead_passed = [{"state": "passed", "ended": seconds(b["run"]["updated_at"]), "asked": False} for b in builds if b["state"] == "passed"]
    control = ("asking CI to run on main", "workflow", "run", WORKFLOW, "--ref", "main", "--repo", REPO)
    asked = False
    todo = decide(builds, lambda b: verdict(b["failures"], b["since"], on_main + ahead_passed, now))
    if todo:
        action, b = todo[0], builds[todo[1]]
        if action == "remove":
            entry = graphql(QUEUED, id=b["id"])["node"]["mergeQueueEntry"]
            if entry and entry["headCommit"] and entry["headCommit"]["oid"] == b["commit"]:
                do(f"removing #{b['number']}", "api", "graphql", "-f", f"id={b['id']}",
                   "-f", "query=mutation($id:ID!){dequeuePullRequest(input:{id:$id}){clientMutationId}}")
        elif action == "control":
            asked = True
            do(*control)
        elif not b["run"]:
            print(f"::warning::#{b['number']} has no run to start again yet.")
        else:
            do(f"{action} #{b['number']}", "api", "-X", "POST",
               f"repos/{REPO}/actions/runs/{b['run']['id']}/{'rerun-failed-jobs' if action == 'retry' else 'rerun'}")

    # The ones that left: put back what GitHub dropped too early, and tell the rest why they left, once.
    for number, pull in pulls.items():
        gone, out = removals(pull)
        if not out or pull["isDraft"] or told(pull, gone[-1]["createdAt"]):
            continue
        last = gone[-1]
        who, kind = (last["actor"] or {}).get("login"), last["reason"]
        ours = kind == "manual" and who in ("github-actions", "github-actions[bot]")
        tried = [r["beforeCommit"]["oid"] for r in gone if r["beforeCommit"] and r["reason"] in ("failed_checks", "manual")]
        facts = {}
        if kind == "failed_checks" or ours:
            count, since = record(tried, newest)
            said = "blame" if ours else verdict(count, since, on_main, now)
            if said == "blame":
                run = next((newest[sha] for sha in reversed(tried) if sha in newest), None)
                url, jobs = failed_jobs(run) if run else (f"https://github.com/{REPO}/actions/workflows/{WORKFLOW}", "its run is gone")
                kind, facts = "failed", {"failures": times(count), "url": url, "jobs": jobs}
        else:
            said = "retry" if kind == "checks_timed_out" else "blame" if kind in NOTES else None
        if said == "retry":
            do(f"putting #{number} back", "api", "graphql", "-f", f"id={pull['id']}", "-f", f"head={pull['headRefOid']}", "-f",
               "query=mutation($id:ID!,$head:GitObjectID!){enqueuePullRequest(input:{pullRequestId:$id,expectedHeadOid:$head}){clientMutationId}}")
        elif said == "control" and not asked:
            asked = True
            do(*control)
        elif said == "blame":
            do(f"telling #{number} why it left", "pr", "comment", str(number), "--repo", REPO,
               "--body", note(number, pull["headRefOid"], kind, **facts))
    return do.wrong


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
        ".f..F": ("test", 0), "gf..F": None, "f..p": None, "f..pf": ("retry", 4),
        "f": ("retry", 0), "F": ("remove", 0),
        "pf..F": ("retry", 1), "f...F": ("retry", 0), "F...F": ("remove", 0),  # only its own two failures count against it
        "F...g": None, "f...g": None, "F..Fg": ("remove", 0),                  # one behind it that may pass gets to finish
        "....Fg": None, "...FFg": ("test", 1),
    }
    judge = lambda b: "blame" if b["failures"] >= TRIES else "retry"
    wrong = [f"{text!r}: got {got}, want {want}" for text, want in cases.items() if (got := decide(queue(text), judge)) != want]

    def ran(state, ended, asked=True):
        return {"state": state, "ended": ended, "asked": asked}
    now = 100_000
    for what, got, want in [
        ("one failure", verdict(1, 50, [ran("passed", 60)], now), "retry"),
        ("two, and CI passed since", verdict(2, 50, [ran("passed", 60, False)], now), "blame"),
        ("two, and CI last passed before", verdict(2, 50, [ran("passed", 40, False)], now), "control"),
        ("main being tested", verdict(2, 50, [ran("going", 60)], now), None),
        ("main broken just now", verdict(2, 50, [ran("failed", now - 60)], now), None),
        ("main broken a while ago", verdict(2, 50, [ran("failed", now - BROKEN - 1)], now), "retry"),
        ("a push run's own failure", verdict(2, 50, [ran("failed", now - 60, False)], now), "control"),
    ]:
        if got != want:
            wrong.append(f"{what}: got {got}, want {want}")

    push, add = {"__typename": "PullRequestCommit"}, {"__typename": "AddedToMergeQueueEvent"}
    drop = {"__typename": "RemovedFromMergeQueueEvent", "createdAt": "2026-01-01T00:00:00Z", "reason": "failed_checks"}
    for what, items, queued, want in [
        ("dropped", [push, add, drop], False, (1, True)), ("dropped twice", [push, add, drop, add, drop], False, (2, True)),
        ("back in", [push, add, drop, add], True, (1, False)), ("pushed since", [push, add, drop, push], False, (0, False)),
        ("never queued", [push], False, (0, False)),
    ]:
        gone, out = removals({"timelineItems": {"nodes": items}, "isInMergeQueue": queued})
        if (len(gone), out) != want:
            wrong.append(f"{what}: got {(len(gone), out)}, want {want}")

    old, new = "2026-01-01T00:00:00Z", "2026-01-01T00:59:00Z"
    runs = [{"head_sha": sha, "status": status, "created_at": at} for sha, status, at in
            [("queued", "in_progress", old), ("tip", "in_progress", old), ("landed", "in_progress", old),
             ("gone", "completed", old), ("gone", "pending", old), ("joining", "queued", new)]]
    stopped = left_over(runs, [{"commit": "queued"}], ["tip", "landed"], seconds("2026-01-01T01:00:00Z"))
    if stopped != [runs[2], runs[4]]:
        wrong.append(f"would stop {stopped}")
    print("\n".join(wrong) or "merge-queue selftest ok")
    return bool(wrong)


if __name__ == "__main__":
    sys.exit(selftest() if "--selftest" in sys.argv else main("--dry-run" in sys.argv))
