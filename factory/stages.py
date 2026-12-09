"""The stages from intake to the checks."""
import json
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import common
import record
import shell
import agent
import finishing


# ---------- stages ----------

INTAKE_SCHEMA = {"type": "object", "required": ["decision", "summary", "reason", "message", "scope", "out_of_scope", "risk"],
                 "properties": {
                     "decision": {"enum": ["accept", "reject", "question"]},
                     "summary": {"type": "array", "items": {"type": "string"}},
                     "reason": {"type": "string"}, "message": {"type": "string"},
                     "scope": {"type": "string"}, "out_of_scope": {"type": "string"},
                     "risk": {"enum": ["low", "medium", "high"]},
                     "areas": {"type": "array", "items": {"type": "string"}}}}
STRINGS = {"type": "array", "items": {"type": "string"}}


def records(*keys, **extra):
    """A list of objects with the given text fields, all required."""
    return {"type": "array", "items": {"type": "object", "required": [*keys, *extra],
            "properties": {**{k: {"type": "string"} for k in keys}, **extra}}}


PLAN_SCHEMA = {"type": "object",
               "required": ["summary", "context", "changes", "criteria", "out_of_scope", "assumptions", "questions"],
               "properties": {
                   "summary": STRINGS, "context": STRINGS,
                   "changes": records("file", "what", requirement={"type": "boolean"}),
                   "criteria": {"type": "array", "items": {"type": "object", "required": ["id", "text", "how_to_check"],
                                "properties": {"id": {"type": "string"}, "text": {"type": "string"},
                                               "how_to_check": {"type": "string"}, "on_screen": {"type": "boolean"}}}},
                   "out_of_scope": records("item", "why"), "assumptions": records("assumption", "why"),
                   "questions": STRINGS, "manual_checks": STRINGS}}
BUILD_SCHEMA = {"type": "object",
                "required": ["status", "summary", "commit_message", "files", "criteria", "not_checked", "ran",
                             "tests_changed", "special_cased_tests", "attempts", "addressed"],
                "properties": {
                    "status": {"enum": ["done", "blocked"]}, "blocked_reason": {"type": "string"},
                    "summary": STRINGS, "commit_message": {"type": "string"},
                    "files": records("file", "what"),
                    "criteria": {"type": "array", "items": {"type": "object", "required": ["id", "state", "evidence"],
                                 "properties": {"id": {"type": "string"}, "state": {"enum": ["met", "partly", "not_met"]},
                                                "evidence": {"type": "string"}, "not_verified": {"type": "string"}}}},
                    "not_checked": records("what", "why"),
                    "ran": records("command", "detail", result={"enum": ["passed", "failed"]}),
                    "tests_changed": {"type": "string"}, "special_cased_tests": {"type": "boolean"},
                    "attempts": STRINGS, "addressed": records("finding", "how")}}
REVIEW_SCHEMA = {"type": "object", "required": ["verdict", "summary", "blocking", "checked", "notes", "not_checked"],
                 "properties": {
                     "verdict": {"enum": ["pass", "changes"]},
                     "summary": STRINGS, "blocking": STRINGS, "checked": STRINGS, "notes": STRINGS,
                     "not_checked": {"type": "array", "items": {"type": "object", "required": ["what", "why"],
                                     "properties": {"what": {"type": "string"}, "why": {"type": "string"}}}}}}


def issue_text(job):
    return shell.untrusted("issue", f"Title: {job['title']}\n\n{job['body']}")


def stage_intake(job):
    replies = shell.trusted_comments(job, job["created"]) if job.get("asked") else []
    convo = "\n\n".join(f"{c['user']} ({c['at']}): {c['body']}" for c in replies)
    ans = agent.claude(job, "intake", agent.prompt("intake", issue=issue_text(job),
                                       replies=shell.untrusted("replies", convo) if convo else "(none)"),
                 cwd=common.PROJECT, tools=common.READ_ONLY, schema=INTAKE_SCHEMA, model=common.CFG["stages"]["intake"]["model"],
                 limits=common.CFG["stages"]["intake"])
    if not ans:
        return finishing.to_person(job, job["reason"])
    ans = ans[0]
    job.write("intake.json", ans)
    job["risk"] = ans["risk"]
    job["areas"] = ans.get("areas", [])
    L = common.CFG["labels"]
    if ans["decision"] == "reject":
        shell.comment(job, f"**Not taking this one.** {ans['message']}")
        shell.set_label(job["issue"], remove=[L["queued"]])
        return record.move(job, "rejected")
    if ans["decision"] == "question":
        shell.comment(job, f"**Question before starting.** {ans['message']}")
        shell.set_label(job["issue"], add=L["needs_info"])
        job["asked"], job["waiting_since"] = True, common.now()
        return record.move(job, "waiting_author")
    shell.comment(job, f"**Taking this.** {ans['message']}\n\n**Will build:** {ans['scope']}\n\n"
                 f"**Left out:** {ans['out_of_scope'] or 'nothing'}\n\nRisk: {ans['risk']}")
    shell.set_label(job["issue"], remove=[L["needs_info"]])
    setup(job)
    record.move(job, "planning")


def setup(job):
    started = common.now()
    base_dir = Path.home() / ".cache" / "claude-factory" / shell.repo().replace("/", "--")
    wt = base_dir / str(job["issue"])
    branch = f"factory/issue-{job['issue']}"
    if not wt.exists():
        with record._repo_lock:  # fetch and worktree add change the shared checkout; jobs take turns
            shell.sh(["git", "fetch", "origin", common.CFG["main_branch"]])
            base_dir.mkdir(parents=True, exist_ok=True)
            exists = shell.sh(["git", "branch", "--list", branch]).strip()
            shell.sh(["git", "worktree", "add", *([str(wt), branch] if exists else ["-b", branch, str(wt), f"origin/{common.CFG['main_branch']}"])])
            job.setdefault("base", shell.sh(["git", "rev-parse", f"origin/{common.CFG['main_branch']}"]).strip())
        for f in common.CFG["copy_into_job"]:
            if (common.PROJECT / f).exists():
                shutil.copy2(common.PROJECT / f, wt / f)
        if common.CFG["setup"]:
            shell.sh([common.bash(), "-c", common.CFG["setup"]], cwd=wt, timeout=common.CFG["checks_timeout_min"] * 60)
    # Read before any agent has touched the copy, so a planted `.git` file can't redirect us later.
    job.setdefault("gitdir", shell.sh(["git", "rev-parse", "--absolute-git-dir"], cwd=wt).strip())
    job.setdefault("base", shell.sh(["git", "rev-parse", f"origin/{common.CFG['main_branch']}"]).strip())
    job.update(worktree=str(wt), branch=branch)
    job.log("setup", started, "ok")


PLAN_NO_SCREENS = ("The builder works in a sandbox with only a shell and the project's files: no browser, no network "
                   "beyond package registries, no changing the clock. Every criterion must be checkable there (tests, "
                   "commands). Put anything that needs a person, a browser or a real device in `manual_checks` "
                   "instead, never in `criteria`.")
PLAN_SCREENS = ("The builder works in a sandbox with a shell, the project's files and a browser: it can start the app, "
                "sign in as a test account, open screens at desktop and phone width and take screenshots. It can't "
                "change the clock, use a real phone or reach outside services. For each thing a user can see on "
                "screen, add a criterion with `on_screen: true` whose `how_to_check` says which screen to open and "
                "what must be visible at both widths; logic still gets tests. Put only what truly needs a person or a "
                "real device (real bank logins, phone-only behaviour, look and feel judgements) in `manual_checks`.")


def stage_plan(job):
    ans = agent.claude(job, "plan", agent.prompt("plan", issue=issue_text(job), intake=json.dumps(job.read("intake.json"), indent=2),
                                     screens=PLAN_SCREENS if common.CFG["browser"] else PLAN_NO_SCREENS),
                 cwd=job["worktree"], tools=common.READ_ONLY, schema=PLAN_SCHEMA, model=common.CFG["stages"]["plan"]["model"],
                 limits=common.CFG["stages"]["plan"])
    if not ans:
        return finishing.to_person(job, job["reason"])
    job.write("plan.json", ans[0])
    record.move(job, "building")


def read_env_file(path):
    vals = {}
    for line in path.read_text().splitlines() if path.is_file() else []:
        k, sep, v = line.strip().removeprefix("export ").partition("=")
        if sep and not k.startswith("#"):
            vals[k.strip()] = v.strip().strip("'\"")
    return vals


def playwright_lib():
    d = Path.home() / ".cache" / "claude-factory" / f"playwright-{common.PLAYWRIGHT}"
    lib = d / "node_modules" / "playwright-core"
    if not lib.exists():
        shell.sh([common.exe("npm"), "install", "--prefix", str(d), "--no-save", "--no-audit", "--no-fund", f"playwright-core@{common.PLAYWRIGHT}"])
    shell.sh([common.exe("node"), str(lib / "cli.js"), "install", "chromium-headless-shell"], timeout=600)  # no-op once downloaded
    return lib


def browser_env(job, shots, slot=0):
    """What the builder's screen checks get: the start command, a port, the public settings the project
    listed and the test account. Never the whole env file: it can hold admin keys."""
    b = common.CFG["browser"]
    vals = read_env_file(common.PROJECT / b.get("env_file", ".env"))
    env = {k: vals[k] for k in b.get("env", []) if k in vals}
    env.update(FACTORY_BROWSER_START=b["start"], FACTORY_BROWSER_PORT=str(20000 + slot * 10000 + job["issue"] % 10000),  # builder 0, each screen reviewer its own
               FACTORY_SHOTS=str(shots), FACTORY_PLAYWRIGHT=str(playwright_lib()),
               FACTORY_APP_DIR=str(job["worktree"]), FACTORY_BASH=common.bash())  # the app always starts here, wherever the tool is run from
    si = b.get("sign_in")
    if si and vals.get(si.get("email")) and vals.get(si.get("password")):
        env.update(FACTORY_TEST_EMAIL=vals[si["email"]], FACTORY_TEST_PASSWORD=vals[si["password"]],
                   FACTORY_SIGN_IN=json.dumps({"path": si.get("path", "/sign-in"),
                                               "email_field": si.get("email_field", "input[type=email], input[inputmode=email], input[autocomplete=email]"),
                                               "password_field": si.get("password_field", "input[type=password]"),
                                               "submit": si.get("submit", "button[type=submit]")}))
    return env


def stop_leftovers(*dirs):
    """Kill anything the builder left running (an app server, a browser) from inside these folders."""
    if common.is_windows():  # no /proc: stop anything whose command line mentions the folder (a dev server started from it)
        names = sorted({n for d in dirs for n in (str(d), str(Path(d).resolve()))})  # a temp folder may be written in its short form
        ps = ("$names = $env:FACTORY_DIRS -split '\\|'; Get-CimInstance Win32_Process | Where-Object { $c = $_.CommandLine; $c -and "
              "($names | Where-Object { $c.Contains($_) }) -and $_.ProcessId -ne $PID -and $_.ProcessId -ne " + str(os.getpid()) +
              " } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }")
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, env=dict(os.environ, FACTORY_DIRS="|".join(names)))
        return
    dirs = [str(Path(d).resolve()) for d in dirs]
    for pid, cwd in process_folders():
        if pid != os.getpid() and any(cwd == d or cwd.startswith(d + "/") for d in dirs):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def process_folders():
    """(pid, folder) for every process we can see: from /proc on Linux, from lsof on macOS."""
    if sys.platform == "darwin":
        out = subprocess.run(["lsof", "-a", "-d", "cwd", "-Fpn"], capture_output=True, text=True).stdout
        pid = None
        for line in out.splitlines():
            if line.startswith("p"):
                pid = int(line[1:])
            elif line.startswith("n") and pid is not None:
                yield pid, line[1:]
        return
    for proc in Path("/proc").iterdir():
        try:
            yield int(proc.name), os.readlink(proc / "cwd")
        except (OSError, ValueError):
            continue


def browser_note(shots, signed_in):
    if not shots:
        return ("There is no browser for this job. Check criteria with tests and commands; anything only visible "
                "on screen is for the person to check by hand.")
    return f"""You can check screens in a real browser. Write a small steps file in {shots} (not in the project), e.g. {shots}/steps.mjs:

    export default async ({{ page, shot, size, url }}) => {{
      await page.goto(url('/some-screen'));
      await page.getByText('Something you expect').waitFor();
      await shot('C2-some-screen');   // start each name with the criterion it checks
    }};

then run `node {common.HERE / 'browse.mjs'} {shots}/steps.mjs` (add `--signed-out` for screens seen before signing in). In that one command it starts the app, {"signs in as a test account, " if signed_in else ""}runs your steps at desktop (1280 wide) and phone (390 wide) size, saves screenshots as <name>-desktop.png and <name>-phone.png in {shots}, lists browser errors, and stops everything. The first run takes a minute or two while the app builds. It runs the app from this job's own copy wherever you start it. Run it in the foreground and read what it prints; it ends by itself, with "Screen check failed" if something went wrong, so never wait for screenshots in a loop. Open the screenshots with Read and look at them. {"" if signed_in else "There is no test account, so you can only see screens shown before signing in. "}The test account's data is real data on the project's backend: only look, don't create, change or delete anything unless a criterion needs it, and then undo it."""


def stage_build(job):
    s = common.CFG["stages"]["build"]
    shots = None
    if common.CFG["browser"]:
        shots = job.dir / job.round_file("shots")
        shots.mkdir(parents=True, exist_ok=True)
        benv = browser_env(job, shots)
    note = browser_note(shots, shots and "FACTORY_SIGN_IN" in benv)
    fb = job.get("feedback")  # dropped only once the builder answered, so a paused run keeps it
    if job.get("build_session") and fb:
        text = agent.prompt("build-again", feedback=fb, browser=note)
    else:
        text = agent.prompt("build", issue=issue_text(job), intake=json.dumps(job.read("intake.json"), indent=2),
                      plan=json.dumps(job.read("plan.json"), indent=2), feedback=fb or "(none)", browser=note)
    (job.dir / job.round_file("early-checks.json")).unlink(missing_ok=True)
    try:
        ans = agent.claude(job, "build", text, cwd=job["worktree"], tools=["Bash", "Read", "Edit", "Write", "Glob", "Grep"],
                     schema=BUILD_SCHEMA, model=s["model"], limits=s, settings=agent.builder_settings(job["worktree"], shots, job["issue"]),
                     resume=job.get("build_session") if fb else None, add_dirs=[shots] if shots else (),
                     env=benv if shots else None)
    finally:
        stop_leftovers(job["worktree"], *([shots] if shots else []))
    if not ans and fb and job.get("build_session"):  # the old session may be gone: start fresh once
        job["build_session"] = None
        job["feedback"] = fb
        return stage_build(job)
    if not ans:
        return finishing.to_person(job, job["reason"])
    ans, job["build_session"] = ans
    job.pop("feedback", None)
    report = job.dir / job.round_file("build.json")
    if report.exists():  # a retry inside the same round: keep the earlier report
        report.rename(job.dir / job.round_file(f"build-try{len(list(job.dir.glob(job.round_file('build-try*.json')))) + 1}.json"))
    job.write(job.round_file("build.json"), ans)

    changed = changed_files(job)
    if bad := [f for f in changed if shell.matches(f, common.CFG["protected"])]:
        why = f"The builder changed protected files: {', '.join(bad)}."
        agent.save_checks(job, {"passed": False, "protected": bad, "output": f"Checks not run. {why}"})
        return finishing.to_person(job, why)
    if ans["special_cased_tests"]:
        return finishing.to_person(job, "The builder says it special-cased tests to make them pass.")
    commit(job, ans, changed)  # before the checks below, so a stopped job still shows its work in a draft PR
    if ans["status"] == "blocked":
        return finishing.to_person(job, f"The builder could not meet the plan: {ans.get('blocked_reason') or ' '.join(finishing.bullets(ans['summary']))}")
    if not_met := sorted({c["id"] for c in ans["criteria"] if c["state"] == "not_met"}):
        return finishing.to_person(job, f"The builder says these done criteria are not met: {', '.join(not_met)}.")
    plan_ids = {c["id"] for c in job.read("plan.json")["criteria"]}
    answered = {c["id"] for c in ans["criteria"] if c["evidence"].strip()
                and (c["state"] == "met" or c.get("not_verified", "").strip())}
    if unanswered := plan_ids - answered:
        return finishing.to_person(job, f"Done criteria without evidence (or partly met without saying what wasn't verified): "
                              f"{', '.join(sorted(unanswered))}.")
    on_screen = {c["id"] for c in job.read("plan.json")["criteria"] if c.get("on_screen")}
    if shots and on_screen and not any(shots.glob("*.png")):
        return finishing.to_person(job, f"The builder says on-screen criteria ({', '.join(sorted(on_screen))}) are met, "
                              "but took no screenshots.")
    record.move(job, "checking")


def changed_files(job):
    out = shell.git(job, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    files = []
    for entry in filter(None, out.split("\0")):
        files.append(entry[3:])
    return files


def commit(job, ans, changed):
    wanted = [x["file"] for x in ans["files"] if x["file"] in changed]
    job["unlisted_changes"] = sorted(set(changed) - set(wanted))  # left uncommitted, shown to reviewer and person
    if wanted:
        shell.git(job, "add", "-A", "--", *wanted)
        msg = f"{ans['commit_message'].strip()}\n\nRefs #{job['issue']} (claude-factory round {job['round']})"
        shell.git(job, "commit", "-m", msg)
    job.save()


def stop_hook(job):
    """The builder is trying to finish. Returns what to tell it if the checks fail, once per build run."""
    name = job.round_file("early-checks.json")  # cleared when a build run starts
    if (job.read(name) or {}).get("passed") is False:
        return None  # already sent back once; the checks stage decides
    result = agent.run_checks(job, early=True)
    result.pop("full", None)
    job.write(name, result)
    if result["passed"]:
        return None
    return (f"The project's checks fail on your work, so it cannot go to review. Fix it, or report `status: blocked` "
            f"if you can't. Then give your full report again.\n\n{result['output']}")


def stage_checks(job):
    result = agent.run_checks(job)
    agent.save_checks(job, result)
    if result["passed"]:
        return record.move(job, "reviewing")
    next_round(job, f"The project's checks failed:\n{result['output']}")


def next_round(job, feedback):
    if job["rounds_used"] + 1 >= common.CFG["max_rounds"]:
        return finishing.to_person(job, f"Used all {common.CFG['max_rounds']} build rounds. Last problem:\n{feedback[-1500:]}")
    job["round"] += 1
    job["rounds_used"] += 1
    job["feedback"] = feedback
    record.move(job, "building")
