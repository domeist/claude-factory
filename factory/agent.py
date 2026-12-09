"""Running an agent in its sandbox, and running the project's checks."""
import sys
import shlex
import json
import os
import re
import subprocess
import time
from pathlib import Path
from string import Template

import common
import shell
import stages
import macsandbox


# ---------- running an agent ----------

def prompt(name, **values):
    rules = "\n\n".join(f"## {f}\n{(common.PROJECT / f).read_text()}" for f in ("CLAUDE.md", "AGENTS.md")
                        if (common.PROJECT / f).exists()) or "(none)"
    return Template((common.HERE / "prompts" / f"{name}.md").read_text()).safe_substitute(project_rules=rules, **values)


def run_cost(job, session, total):
    """What this run cost: for a resumed session Claude reports the running total of the whole session."""
    before = [s.get("session_total_usd", s.get("cost_usd", 0)) for s in job["stages"]
              if session and s.get("session_id") == session and s.get("outcome") != "usage limit"]
    return round(total - before[-1], 7) if before and total >= before[-1] else total


def claude(job, stage, text, *, cwd, tools, schema, model, limits, settings=None, add_dirs=(), resume=None,
           job_budget=True, env=None):
    """One sandboxed, capped `claude -p` run. Returns its structured answer, or None on failure."""
    if job_budget and job["cost_usd"] >= common.CFG["job_budget_usd"]:
        job["reason"] = f"Job budget of ${common.CFG['job_budget_usd']} used up."
        return None
    cmd = [common.exe("claude"), "-p", text, "--restricted", "--strict-mcp-config", "--tools", ",".join(tools),
           "--model", model, "--output-format", "json", "--permission-prompts", "none",
           "--max-turns", str(limits["max_turns"]), "--max-budget-usd", str(limits["budget_usd"]),
           "--json-schema", json.dumps(schema), "--settings", json.dumps(settings or {})]
    for d in add_dirs:
        cmd += ["--add-dir", str(d)]
    if resume:
        cmd += ["--resume", resume]
    started = common.now()
    try:
        out = json.loads(shell.sh(cmd, cwd=cwd, check=False, timeout=common.CFG["stage_timeout_min"] * 60,
                            env={**os.environ, **env} if env else None) or "{}")
    except subprocess.TimeoutExpired:
        out = {"subtype": "timeout"}
    except json.JSONDecodeError:
        out = {"subtype": "unreadable output"}
    answer = out.get("structured_output")
    ok = out.get("subtype") == "success" and answer is not None
    limited = not ok and re.search(r"usage limit|hit your .{0,20}limit|out of usage|rate.?limit", str(out.get("result")), re.I)
    # A run stopped by the usage limit did no work; its reported cost can be the resumed session's old total.
    total = out.get("total_cost_usd", 0)
    job.log(stage, started, "ok" if ok else "usage limit" if limited else out.get("subtype", "error"), model=model,
            cost_usd=0 if limited else run_cost(job, out.get("session_id"), total), session_total_usd=total, turns=out.get("num_turns"), session_id=out.get("session_id"),
            cwd=str(cwd), denials=len(out.get("permission_denials") or []))
    if limited:
        raise common.UsageLimit(out.get("result"))
    if not ok:
        job["reason"] = f"The {stage} stage stopped without an answer ({out.get('subtype', 'error')})."
        return None
    return answer, out.get("session_id")


def secret_files():
    return [f for pat in common.CFG["secret_files"] for f in common.PROJECT.glob(pat) if f.is_file()]


def stop_hook_settings(issue):
    """Runs when the builder tries to finish, which is when it submits its answer. Not a Stop hook: that one
    fires too late to send back a run with a structured answer (tested). Hooks run outside the sandbox, so
    this one only runs the checks, locked down (see run_checks)."""
    command = shlex.join([sys.executable, str(common.HERE / "factory.py"), "stop-hook", str(issue)])
    return {"PreToolUse": [{"matcher": "StructuredOutput", "hooks": [
        {"type": "command", "command": command, "timeout": common.CFG["checks_timeout_min"] * 60 + 60}]}]}


def builder_settings(wt, shots=None, issue=None):
    home = Path.home()
    b = common.CFG["browser"] or {}
    deny = [f"Edit(./{p})" for p in common.CFG["protected"]]
    settings = {
        **({"hooks": stop_hook_settings(issue)} if issue else {}),
        "permissions": {"allow": ["Bash", "Edit", "Write"], "deny": deny},
        "sandbox": {"enabled": True, "failIfUnavailable": True, "autoAllowBashIfSandboxed": True,
                    "allowUnsandboxedCommands": False,
                    "network": {"allowedDomains": common.CFG["network_allow"] + (b.get("allow", []) if shots else [])},
                    # The project's .git is denied too: Claude's sandbox otherwise lets a worktree write
                    # its refs and objects there (tested), and the script does all commits itself.
                    "filesystem": {"denyRead": [str(home / s) for s in common.SECRETS] + [str(f) for f in secret_files()],
                                   "allowWrite": [str(shots)] if shots else [],
                                   "denyWrite": [str(common.PROJECT / ".git")] + [
                                       str(Path(wt) / p.rstrip("/*")) for p in common.CFG["protected"]
                                       if "*" not in p.rstrip("/*")]}},
    }
    if common.is_windows():
        # No sandbox on plain Windows. These rules only ask Claude to stay away from credentials and pushing:
        # they are a speed bump, not a wall (a shell command can get round them).
        settings["sandbox"] = {"enabled": False}
        settings["permissions"]["deny"] += windows_deny()
    return settings


def windows_deny():
    rules = ["Bash(gh *)", "Bash(git push*)"]
    for s in common.SECRETS:  # a folder needs the /** form, a single file the plain one
        rules += [f"{tool}(~/{s})" for tool in ("Read", "Edit", "Write")] + [f"{tool}(~/{s}/**)" for tool in ("Read", "Edit", "Write")]
    return rules + [f"{tool}({f})" for f in secret_files() for tool in ("Read", "Edit", "Write")]


def reviewer_settings(wt, shots):
    """The builder's sandbox, but the job's copy is read-only: a screen reviewer writes only in its shots folder."""
    s = builder_settings(wt, shots)
    s["permissions"] = {"allow": ["Bash", "Edit", "Write"], "deny": ["Edit(./**)"] + (windows_deny() if common.is_windows() else [])}
    if "filesystem" in s["sandbox"]:  # not on plain Windows, which has no sandbox
        s["sandbox"]["filesystem"]["denyWrite"].append(str(wt))
    return s


ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(\x07|\x1b\\)")
PROGRESS = re.compile(r"[\u2580-\u259f\u2800-\u28ff]")  # loading-bar blocks and spinner dots
CHECKS_TAIL = 80


def clean_output(text):
    """Only meaningful lines: no colour codes, redrawn lines, loading bars or runs of blank lines."""
    lines = [x.rstrip("\r").rsplit("\r", 1)[-1].rstrip() for x in ANSI.sub("", text).split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(x for x in lines if not PROGRESS.search(x))).strip()


def save_checks(job, result):
    """checks.json (the readable result) and checks.log (all the output); a retry keeps the earlier pair."""
    tries = len(list(job.dir.glob(job.round_file("checks-try*.json")))) + 1
    for ext in ("json", "log"):
        if (old := job.dir / job.round_file(f"checks.{ext}")).exists():
            old.rename(job.dir / job.round_file(f"checks-try{tries}.{ext}"))
    full = result.pop("full", result["output"])
    job.write(job.round_file("checks.log"), full)
    job.write(job.round_file("checks.json"), result)


def run_checks(job, early=False):
    """The project's checks, from the main checkout's copy the job cannot edit, run with no
    network and no credentials (they execute code the agent wrote)."""
    wt, home = job["worktree"], Path.home()
    cmd = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
           "--bind", wt, wt, "--unshare-net", "--die-with-parent", "--new-session", "--chdir", wt]
    for s in common.SECRETS:
        p = home / s
        if p.is_dir():
            cmd += ["--tmpfs", str(p)]
        elif p.exists():
            cmd += ["--ro-bind", "/dev/null", str(p)]
    for f in secret_files():
        cmd += ["--ro-bind", "/dev/null", str(f)]
    env = None
    if early:  # run while the builder is still working, and it sees the output: give it nothing its sandbox doesn't
        for p in common.CFG["protected"]:
            path = Path(wt) / p.rstrip("/*")
            if "*" not in p.rstrip("/*") and path.exists():
                cmd += ["--ro-bind", str(path), str(path)]
        cmd += ["--unshare-pid"]  # no looking into the builder's or the factory's processes
        env = {k: os.environ[k] for k in ("PATH", "HOME", "USER", "LANG", "LC_ALL") if k in os.environ}
    cmd += ["bash", str(common.PROJECT / common.CFG["checks"])]
    where = None
    if common.is_windows():  # no safety box on plain Windows; the user accepted that (see platform_guard.py)
        cmd, where = [common.bash(), str(common.PROJECT / common.CFG["checks"])], wt
    commit_id, uncommitted = shell.git(job, "rev-parse", "HEAD").strip(), len(stages.changed_files(job))
    started, clock = common.now(), time.monotonic()
    try:
        # One pipe for both streams, so errors stay next to the lines that caused them.
        if sys.platform == "darwin":  # the same box, built with macOS's own sandbox (see macsandbox.py)
            protected_ro = [Path(wt) / p.rstrip("/*") for p in common.CFG["protected"]
                            if early and "*" not in p.rstrip("/*") and (Path(wt) / p.rstrip("/*")).exists()]
            r = macsandbox.run(["bash", str(common.PROJECT / common.CFG["checks"])], wt,
                               [home / s for s in common.SECRETS if (home / s).is_dir()],
                               [home / s for s in common.SECRETS if (home / s).is_file()] + secret_files(),
                               protected_ro, early, env, common.CFG["checks_timeout_min"] * 60)
        else:
            r = shell.run_with_timeout(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                                       stdin=subprocess.DEVNULL, timeout=common.CFG["checks_timeout_min"] * 60, env=env, cwd=where)
        passed, raw = r.returncode == 0, r.stdout
    except subprocess.TimeoutExpired as e:
        so_far = e.stdout or ""
        so_far = so_far.decode(errors="replace") if isinstance(so_far, bytes) else so_far
        passed, raw = False, so_far + "\nChecks timed out."
    seconds = round(time.monotonic() - clock)
    protected = [f for f in stages.changed_files(job) if shell.matches(f, common.CFG["protected"])]  # the checks run the agent's code
    passed = passed and not protected
    if not early:  # the hook is its own process: writing job.json would race the run that owns it
        job.log("checks", started, "pass" if passed else "fail")
    full = clean_output(raw)
    output = "\n".join(full.splitlines()[-CHECKS_TAIL:])[-8000:]
    if protected:
        output += f"\nProtected files were changed: {', '.join(protected)}"
    return {"passed": passed, "commit": commit_id, "uncommitted": uncommitted, "seconds": seconds,
            "protected": protected, "output": output, "full": full}
