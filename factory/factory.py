#!/usr/bin/env python3
"""claude-factory: turns labelled GitHub issues into reviewed pull requests.

Every stage that needs judgement is a separate, locked-down `claude -p` run.
This script owns everything that must happen the same way every time: the job
record, the order of stages, the checks, git and GitHub. Agents never push.
"""
import sys

sys.dont_write_bytecode = True  # keep the project's folder free of cache files
if __name__ == "__main__" and sys.platform == "win32" and not sys.flags.utf8_mode:
    # Windows reads and writes text in its own legacy encoding, which can't hold characters like the tick in a
    # pull request. Run again in UTF-8 mode; the variable also reaches the board and every other Python we start.
    import os
    import subprocess
    sys.exit(subprocess.run([sys.executable, "-X", "utf8", *sys.argv], env=dict(os.environ, PYTHONUTF8="1")).returncode)
import argparse
import json
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import common
import record
import shell
import agent
import stages
import reviewing
import finishing
import lookback
import macsandbox
import platform_guard
from common import CFG, JOBS, now  # noqa: F401 - these and the next two lines are what board.py uses
from record import all_jobs, load_job  # noqa: F401
from shell import gh, repo  # noqa: F401


STAGES = {"intake": stages.stage_intake, "planning": stages.stage_plan, "building": stages.stage_build,
          "checking": stages.stage_checks, "reviewing": reviewing.stage_review, "finishing": finishing.stage_finish}


# ---------- GitHub sync ----------

def sync(only=None):
    L = common.CFG["labels"]
    for it in json.loads(shell.gh("issue", "list", "--label", L["queued"], "--state", "open",
                            "--json", "number,title,body,author", "--limit", "100")):
        if (only and it["number"] != only) or record.load_job(it["number"]):
            continue
        labelers = shell.gh("api", f"repos/{shell.repo()}/issues/{it['number']}/events", "--paginate", "--jq",
                      f'.[] | select(.event=="labeled" and .label.name=="{L["queued"]}") | .actor.login').split()
        if not labelers or labelers[-1] != shell.me():
            print(f"#{it['number']}: skipped, the queue label was not added by {shell.me()}")
            continue
        record.Job(issue=it["number"], title=it["title"], body=it["body"] or "", author=it["author"]["login"],
            state="intake", created=common.now(), updated=common.now(), round=1, rounds_used=0, cost_usd=0.0,
            stages=[]).save()
        print(f"#{it['number']}: queued")
    for job in record.all_jobs():
        if only and job["issue"] != only:
            continue
        if job["state"] == "waiting_author" and shell.trusted_comments(job, job["waiting_since"]):
            shell.set_label(job["issue"], remove=[L["needs_info"]])
            record.move(job, "intake")
        elif job["state"] == "needs_person":
            if job.get("pr"):
                pr = json.loads(shell.gh("pr", "view", str(job["pr"]), "--json", "state"))
                if pr["state"] == "MERGED":
                    finishing.merged(job, by="")
                    continue
                if pr["state"] == "CLOSED":
                    reject(job, "Pull request closed without merging.")
                    continue
            replies = shell.trusted_comments(job, job["waiting_since"])
            if replies:
                feedback(job, "\n\n".join(c["body"] for c in replies), via="reply",
                         who=", ".join(sorted({c["user"] for c in replies})), at=replies[-1]["at"])


def compare_feedback(job, text):
    """Whether this note repeats or contradicts an earlier one. A failed check never stops the feedback."""
    old = sorted(job.dir.glob("feedback-*.md"), key=lambda p: p.stat().st_mtime)
    if not old:
        return "none, this is the first note"
    try:
        ans = agent.claude(job, "compare", agent.prompt("compare-feedback", new=shell.untrusted("new-note", text),
                                            earlier="\n".join(shell.untrusted("earlier-note", f"{p.name}\n{p.read_text()}") for p in old)),
                     cwd=job.dir, tools=[], schema={"type": "object", "required": ["findings"], "properties": {"findings": stages.STRINGS}},
                     model="sonnet", limits={"max_turns": 3, "budget_usd": 0.5}, job_budget=False)
    except common.UsageLimit:
        ans = None
    if not ans:
        return "not checked (the comparison did not run); compare with the earlier notes yourself"
    found = [" ".join(x.split()) for x in ans[0]["findings"]]
    return "".join(f"\n  - {x}" for x in found) or "no"


def feedback(job, text, via="command", who=None, at=None):
    if job["state"] != "needs_person" or not job.get("worktree"):
        raise SystemExit(f"#{job['issue']} is not waiting for feedback on built work (state: {job['state']}).")
    n = len(list(job.dir.glob("feedback-*.md"))) + 1  # counts older date-named files too, so numbers carry on
    while (job.dir / f"feedback-{n}.md").exists():
        n += 1
    after_pass = (job.get("reason") or "").startswith("All checks and reviews passed")
    if after_pass:
        job["feedback_after_pass"] = job.get("feedback_after_pass", 0) + 1  # reviewers passed what a person didn't
    job["round"] += 1
    overlap = compare_feedback(job, text)
    note = (f"- Feedback: {n}\n- From: {who or shell.me()}\n- Arrived: by {via}\n- When: {at or common.now()}\n"
            f"- Started round: {job['round']}\n- Repeats or contradicts earlier notes: {overlap}\n\n{text}")
    job.write(f"feedback-{n}.md", note)
    job.setdefault("feedback_log", []).append({"file": f"feedback-{n}.md", "at": common.now(), "via": via,
                                               "round": job["round"], "after_pass": after_pass})
    job["rounds_used"] = 0     # fresh round limit after a person's feedback; `round` keeps the total
    job["feedback"] = shell.untrusted("person-feedback", note)
    job["reason"] = None
    shell.set_label(job["issue"], remove=[common.CFG["labels"]["needs_person"]])
    record.move(job, "building")


def reject(job, reason):
    job["reason"] = reason
    shell.comment(job, f"**Rejected.** {reason}", pr=bool(job.get("pr")))
    if job.get("pr"):
        shell.sh(["gh", "pr", "close", str(job["pr"])], check=False)
    shell.set_label(job["issue"], remove=list(common.CFG["labels"].values()))
    record.move(job, "rejected")
    finishing.cleanup(job)


# ---------- commands ----------

class Lock:
    @property
    def path(self):
        return common.JOBS / ".lock"

    def __enter__(self):
        common.JOBS.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            pid = int(self.path.read_text() or 0)
            if common.pid_alive(pid):
                raise SystemExit(f"Another factory run is going (pid {pid}).")
            self.path.unlink()
        fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)

    def __exit__(self, *a):
        self.path.unlink(missing_ok=True)


def run_job(job, stop):
    """Moves one job along until it waits, finishes or the run stops. Runs in its own thread."""
    n = job["issue"]
    while job["state"] in common.ACTIVE and not stop.is_set():
        before = (job["state"], job["round"], len(job["stages"]))
        print(f"#{n}: {job['state']} (round {job['round']})", flush=True)
        try:
            STAGES[job["state"]](job)
        except common.UsageLimit as e:
            if not common.CFG["wait_out_usage_limit"]:
                if not stop.is_set():
                    print(f"Stopped: Claude usage limit reached ({e}). Jobs stay where they are; run again later.", flush=True)
                stop.set()  # other jobs finish the stage they're in, then stop
                return
            secs = common.seconds_until_reset(str(e))
            print(f"#{n}: Claude usage limit reached ({e}). Waiting {secs // 60} min, then carrying on.", flush=True)
            time.sleep(secs)
            job = record.load_job(n)
            continue
        except Exception as e:
            finishing.to_person(job, f"Factory error in {job['state']}: {e}")
        job = record.load_job(n)
        if (job["state"], job["round"], len(job["stages"])) == before:
            break
    if stop.is_set():
        return
    print(f"#{n}: {job['state']}" + (f" — {job['reason']}" if job.get("reason") else ""), flush=True)
    try:
        lookback.retrospective(job)
    except common.UsageLimit:
        stop.set()
        print("Stopped: Claude usage limit reached during a retrospective. Run again later.", flush=True)
    except Exception as e:  # a failed retrospective never affects the job itself
        print(f"#{n}: retrospective failed: {e}", flush=True)


def cmd_run(args):
    with Lock():
        sync(args.issue)
        jobs = [j for j in record.all_jobs() if not args.issue or j["issue"] == args.issue]
        stop = threading.Event()
        # Jobs waiting on a person or the author aren't active, so they never hold a slot.
        with ThreadPoolExecutor(max_workers=max(1, common.CFG["max_parallel_jobs"])) as pool:
            for f in [pool.submit(run_job, j, stop) for j in jobs]:
                f.result()
        if not args.issue and not stop.is_set() and (path := lookback.report()):
            print(f"Cross-job report: {path}")


def cmd_report(args):
    with Lock():
        for job in record.all_jobs():
            lookback.retrospective(job)
        path = lookback.report(force=True)
    if path:
        print(f"Cross-job report: {path}")


def settle_merged():
    """A person merged a waiting job's pull request by hand: move it to done. Skipped while a run is going."""
    try:
        with Lock():
            for job in record.all_jobs():
                if job["state"] == "needs_person" and job.get("pr") and \
                        json.loads(shell.gh("pr", "view", str(job["pr"]), "--json", "state"))["state"] == "MERGED":
                    finishing.merged(job, by="")
    except SystemExit:
        pass


def cmd_status(args):
    try:
        settle_merged()
    except Exception:  # offline: show the last known state
        pass
    for j in record.all_jobs():
        secs = sum(s["seconds"] for s in j["stages"])
        print(f"#{j['issue']:<5} {j['state']:<15} round {j['round']}  ${j['cost_usd']:.2f}  {secs // 60}m  "
              f"{j['title'][:50]}" + (f"\n       {j['reason'][:200]}" if j.get("reason") else ""))


def cmd_feedback(args):
    with Lock():
        feedback(record.load_job(args.issue) or sys.exit("No such job."), args.text)
    print(f"#{args.issue}: back to building. Run the factory to continue.")


def cmd_reject(args):
    with Lock():
        job = record.load_job(args.issue) or sys.exit("No such job.")
        if job["state"] in ("done", "rejected"):
            sys.exit(f"#{args.issue} is already {job['state']}.")
        reject(job, args.reason)
    print(f"#{args.issue}: rejected.")


def cmd_new(args):
    title, _, body = args.text.strip().partition("\n")
    url = shell.gh("issue", "create", "--title", title[:120], "--body", body or title, "--label", common.CFG["labels"]["queued"]).strip()
    print(f"Created {url}. Run the factory to start it.")


def board_pid():
    """The board server's pid if it is running, else None."""
    f = common.JOBS / ".board.pid"
    try:
        pid = int(f.read_text())
        if common.pid_alive(pid):
            return pid
        raise ValueError
    except (OSError, ValueError):
        f.unlink(missing_ok=True)
        return None


def cmd_board(args):
    url = f"http://127.0.0.1:{common.CFG['board_port']}"
    pid = board_pid()
    if args.action == "stop":
        if pid:
            os.kill(pid, 15)
            (common.JOBS / ".board.pid").unlink(missing_ok=True)
        return print("Board stopped." if pid else "Board wasn't running.")
    if pid:
        return print(f"Board already running: {url}")
    common.JOBS.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen([sys.executable, str(common.HERE / "board.py"), str(common.CFG["board_port"])], cwd=common.PROJECT,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=open(common.JOBS / "board.log", "w"), start_new_session=True)
    time.sleep(1)
    if proc.poll() is not None:
        sys.exit(f"Board failed to start; see {common.JOBS / 'board.log'}")
    (common.JOBS / ".board.pid").write_text(str(proc.pid))
    print(f"Board running: {url}  (stop it with: factory board stop)")


def cmd_init(args):
    for name in common.CFG["labels"].values():
        shell.gh("label", "create", name, "--force", "--color", "5319e7")
    gi = common.PROJECT / ".gitignore"
    for line in (".factory/jobs/", ".factory/__pycache__/"):
        if line not in (gi.read_text() if gi.exists() else ""):
            with gi.open("a") as f:
                f.write(f"\n{line}\n")
    r = subprocess.run([common.bash(), str(common.PROJECT / common.CFG["checks"])], cwd=common.PROJECT)
    print("Labels ready. Checks on the main checkout:", "PASS" if r.returncode == 0 else "FAIL (fix before running jobs)")


def cmd_stop_hook(args):
    """Called by Claude Code, not by you. Exit code 2 sends the builder back with what is printed."""
    message = stages.stop_hook(record.load_job(args.issue))
    if message:
        print(message, file=sys.stderr)
        sys.exit(2)


def main():
    p = argparse.ArgumentParser(prog="factory")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("run"); s.add_argument("issue", nargs="?", type=int); s.set_defaults(f=cmd_run)
    sub.add_parser("status").set_defaults(f=cmd_status)
    s = sub.add_parser("feedback"); s.add_argument("issue", type=int); s.add_argument("text"); s.set_defaults(f=cmd_feedback)
    s = sub.add_parser("reject"); s.add_argument("issue", type=int); s.add_argument("reason"); s.set_defaults(f=cmd_reject)
    s = sub.add_parser("new"); s.add_argument("text"); s.set_defaults(f=cmd_new)
    sub.add_parser("init").set_defaults(f=cmd_init)
    sub.add_parser("report").set_defaults(f=cmd_report)
    s = sub.add_parser("stop-hook"); s.add_argument("issue", type=int); s.set_defaults(f=cmd_stop_hook)
    s = sub.add_parser("board"); s.add_argument("action", nargs="?", choices=["start", "stop"], default="start")
    s.set_defaults(f=cmd_board)
    sub.add_parser("suggestions").set_defaults(f=lookback.cmd_suggestions)
    s = sub.add_parser("decide"); s.add_argument("id"); s.add_argument("decision", choices=["accepted", "declined"])
    s.add_argument("note", nargs="?"); s.set_defaults(f=lookback.cmd_decide)
    a = p.parse_args()
    if a.cmd in ("run", "init") and (bad := macsandbox.problems()):  # on a Mac, never run with a weaker box
        sys.exit("Not running: this Mac cannot give jobs the same protections as Linux, because:\n- " + "\n- ".join(bad))
    if a.cmd in ("run", "init", "report", "suggestions") and common.is_windows():  # no safety box here: only with the user's say-so, and said every time
        if msg := platform_guard.stop_message(True, CFG["windows_no_safety_box"] is True):
            sys.exit(msg)
        print(platform_guard.WARNING, file=sys.stderr)
    a.f(a)


if __name__ == "__main__":
    main()
