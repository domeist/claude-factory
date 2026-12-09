"""Paths, settings and small helpers everything else uses."""
import json
import os
import re
import shutil
import sys
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from zoneinfo import ZoneInfo
from pathlib import Path


HERE = Path(__file__).resolve().parent            # <project>/.factory
PROJECT = HERE.parent
JOBS = HERE / "jobs"
MARK = "<!-- claude-factory -->"                  # tags our own GitHub comments so we never read them as replies

SCREEN_PATHS = ["**/*.tsx", "**/*.jsx", "**/*.vue", "**/*.svelte", "**/*.html", "**/*.css", "**/*.scss"]

def is_windows():
    return sys.platform == "win32"


def bash():
    """bash to run scripts with. On Windows that is Git's bash, never the WSL launcher that sits in System32."""
    if not is_windows():
        return "bash"
    roots = []
    if git := shutil.which("git"):
        g = Path(git).resolve().parent
        roots += [g, g.parent, g.parent.parent]  # Git\\cmd, Git\\bin, Git\\mingw64\\bin
    roots += [Path(p) / "Git" for k in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA") if (p := os.environ.get(k))]
    for r in roots:
        for rel in ("bin/bash.exe", "usr/bin/bash.exe"):
            if (b := r / rel).exists():
                return str(b)
    raise SystemExit("The factory needs Git for Windows (it provides bash), and it wasn't found. Install it from https://git-scm.com and run again.")


def exe(name):
    """Full path of a tool. Windows can't start npm or claude by bare name when they are .cmd files."""
    return shutil.which(name) or name


def pid_alive(pid):
    """Is a process with this pid running? (os.kill(pid, 0) is a plain check on Linux and Mac but would signal it on Windows.)"""
    if is_windows():
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.restype = wintypes.HANDLE
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k.OpenProcess(0x1000, False, pid)  # query limited information
        if not h:
            return ctypes.get_last_error() == 5  # access denied: it exists, it just isn't ours
        code = wintypes.DWORD()
        ok = k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        return bool(ok) and code.value == 259  # 259 = still active
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


DEFAULTS = {
    "windows_no_safety_box": False,                # plain Windows has no safety box; true = you accept running without it
    "main_branch": "main",
    "max_rounds": 3,                               # build rounds per job (1 build + 2 fix rounds)
    "job_budget_usd": 10,
    "stage_timeout_min": 45,
    "checks_timeout_min": 20,
    "labels": {"queued": "factory:queued", "needs_info": "factory:needs-info",
               "needs_person": "factory:needs-person"},
    "setup": "",                                   # e.g. "npm ci": run in each job's copy before planning
    "copy_into_job": [],                           # untracked local files each job's copy needs (never committed)
    "checks": ".factory/checks.sh",
    "protected": [".factory/**", ".claude/**", ".github/**", "CLAUDE.md", "AGENTS.md", ".mcp.json",
                  ".gitignore", ".git", ".git/**"],
    "network_allow": ["registry.npmjs.org", "pypi.org", "files.pythonhosted.org"],
    # Files in the main checkout no agent or check may read (they hold real keys), as glob patterns.
    "secret_files": [".env", ".env.*"],
    # Screen checks by the builder (off when null). Example:
    # {"start": "npx expo start --web --port $PORT",    run in the job's copy; $PORT is given
    #  "env_file": ".env.local", "env": ["EXPO_PUBLIC_SUPABASE_URL", ...],   only these names are passed on
    #  "allow": ["xyz.supabase.co"],                     addresses the app may reach besides network_allow
    #  "sign_in": {"path": "/sign-in", "email": "FACTORY_TEST_EMAIL", "password": "FACTORY_TEST_PASSWORD",
    #              "email_field": "input[type=email]", "password_field": "input[type=password]",
    #              "submit": "text=Sign in"}}       names of the test account's entries in env_file
    "browser": None,
    # risky = intake rated it medium or high. A reviewer with "when" runs only if the intake's areas or the
    # changed files match it (or it ran in an earlier round, so it can check its findings were fixed).
    "reviewers": {
        "code": {"model": "sonnet", "model_risky": "opus"},
        "security": {"model": "opus", "when": {
            "areas": ["auth", "payments", "money", "permissions", "personal-data", "data", "api", "deps", "security"],
            "paths": ["**/package.json", "**/package-lock.json", "**/yarn.lock", "**/pnpm-lock.yaml",
                      "**/requirements*.txt", "**/pyproject.toml", "**/*.sql", "**/migrations/**",
                      "**/*auth*", "**/*auth*/**", "**/*session*", "**/*token*", "**/*secret*",
                      "**/*permission*", "**/*payment*", "**/middleware*", "supabase/**"]}},
        # Spot check: a fresh, independently prompted look at high-risk work, to catch a lenient reviewer.
        "second-opinion": {"model": "opus", "when": {"risk": ["high"]}},
        # "screens": gets the live browser and test account; runs only when "browser" is set up.
        **{name: {"model": "sonnet", "screens": True, "when": {"areas": ["ui"], "paths": SCREEN_PATHS}}
           for name in ("usability", "design")},
    },
    # Off: the final decision is still made and shown, but a person merges.
    "auto_merge": False,
    "merge_method": "squash",                      # squash, merge or rebase
    # A change tagged with one of these areas, or touching one of these files, is never merged by itself.
    "always_person": {
        "areas": ["auth", "payments", "money", "permissions", "personal-data", "deps", "deploy", "security"],
        "paths": ["**/package.json", "**/package-lock.json", "**/yarn.lock", "**/pnpm-lock.yaml",
                  "**/requirements*.txt", "**/pyproject.toml", "**/*.sql", "**/migrations/**", "supabase/**",
                  "**/*auth*", "**/*auth*/**", "**/*session*", "**/*token*", "**/*secret*", "**/*permission*",
                  "**/*payment*", "**/middleware*", "**/vercel.json", "**/netlify.toml", "**/dockerfile",
                  "**/docker-compose*", "**/app.json", "**/.env*"]},
    "max_parallel_jobs": 3,
    "board_port": 8765,                            # progress board at http://127.0.0.1:<port>                        # jobs worked on at once; waiting jobs don't count
    "report_every_jobs": 10,
    "wait_out_usage_limit": False,                 # true: on Claude's usage limit, sleep until it resets and carry on                       # cross-job report after this many newly finished jobs
    "stages": {
        "intake": {"model": "opus", "max_turns": 30, "budget_usd": 2},
        "plan":   {"model": "opus", "max_turns": 40, "budget_usd": 3},
        "build":  {"model": "opus", "max_turns": 150, "budget_usd": 10},
        "review": {"max_turns": 40, "budget_usd": 3},
        "decide": {"model": "opus", "max_turns": 20, "budget_usd": 2},
        "retrospective": {"model": "opus", "max_turns": 30, "budget_usd": 2},
        "report":   {"model": "opus", "max_turns": 40, "budget_usd": 3},
    },
}
# Home paths agents and checks must never read: they hold push rights and other credentials.
SECRETS = [".ssh", ".config/gh", ".claude", ".aws", ".netrc", ".git-credentials", ".npmrc", ".pypirc",
           ".docker", ".kube", ".gnupg", ".config/gcloud"]
READ_ONLY = ["Read", "Glob", "Grep"]
PLAYWRIGHT = "1.65.1"  # the browser library the screen checks use, installed once outside the project
SKIPPED_TEST = re.compile(r"\.(skip|only)\(|\bx(it|describe|test)\(|pytest\.mark\.(skip|xfail)|unittest\.skip"
                          r"|\bt\.Skip\(|#\[ignore\]")
STATES = {  # state = the next thing to do. Only move() changes it, and only along these arrows.
    "intake": {"planning", "waiting_author"},
    "waiting_author": {"intake"},
    "planning": {"building"},
    "building": {"checking"},
    "checking": {"building", "reviewing"},
    "reviewing": {"building", "finishing"},
    "finishing": {"needs_person", "done"},
    "needs_person": {"building", "done"},
    "done": set(), "rejected": set(),
}
ACTIVE = {"intake", "planning", "building", "checking", "reviewing", "finishing"}


class UsageLimit(Exception):
    """Claude's usage limit was hit: stop the whole run and leave jobs where they are."""


def seconds_until_reset(message, at=None):
    """From e.g. "You've hit your 5-hour limit · resets 4:20pm (Europe/London)": seconds until then, plus 2 min.
    Falls back to 30 min when no time can be read."""
    m = re.search(r"resets\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?(?:\s*\(([\w/+-]+)\))?", message, re.I)
    if not m:
        return 30 * 60
    tz = None
    if m[4]:
        try:
            tz = ZoneInfo(m[4])
        except Exception:
            pass
    at = at or datetime.now(tz or timezone.utc).astimezone(tz)
    hour = int(m[1]) % 12 + (12 if (m[3] or "").lower() == "pm" else 0) if m[3] else int(m[1])
    reset = at.replace(hour=hour, minute=int(m[2] or 0), second=0, microsecond=0)
    if reset <= at:
        reset += timedelta(days=1)
    return int((reset - at).total_seconds()) + 120


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_config():
    cfg = json.loads(json.dumps(DEFAULTS))
    path = HERE / "config.json"
    if path.exists():
        user = json.loads(path.read_text(encoding="utf-8-sig"))  # utf-8-sig: Notepad adds a byte order mark
        for k, v in user.items():
            cfg[k] = {**cfg[k], **v} if isinstance(v, dict) and isinstance(cfg.get(k), dict) else v
    return cfg


CFG = load_config()
