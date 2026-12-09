"""Shell, git and GitHub helpers."""
import json
import shlex
import subprocess
from pathlib import PurePosixPath

import common


# ---------- shell helpers ----------

def run_with_timeout(cmd, timeout=None, **kw):
    """subprocess.run, but on Windows a timeout stops the whole tree: killing only bash would leave npm and servers
    holding the output open, and the wait would never end. (Linux and Mac get this from their sandbox and process groups.)"""
    if not (common.is_windows() and timeout):
        return subprocess.run(cmd, timeout=timeout, **kw)
    input_ = kw.pop("input", None)
    capture = kw.pop("capture_output", False)
    if capture:
        kw["stdout"] = kw["stderr"] = subprocess.PIPE
    with subprocess.Popen(cmd, stdin=subprocess.PIPE if input_ is not None else kw.pop("stdin", None), **kw) as p:
        try:
            out, err = p.communicate(input_, timeout=timeout)
        except subprocess.TimeoutExpired:
            subprocess.run(["taskkill", "/pid", str(p.pid), "/T", "/F"], capture_output=True)
            out, err = p.communicate()
            raise subprocess.TimeoutExpired(cmd, timeout, output=out, stderr=err)
        return subprocess.CompletedProcess(cmd, p.returncode, out, err)


def sh(cmd, cwd=common.PROJECT, check=True, input=None, timeout=None, env=None):
    r = run_with_timeout(cmd, cwd=cwd, input=input, capture_output=True, text=True, timeout=timeout,
                         env=env, stdin=None if input is not None else subprocess.DEVNULL)
    if check and r.returncode:
        raise RuntimeError(f"{shlex.join(map(str, cmd))} failed (exit {r.returncode}):\n{r.stderr.strip() or r.stdout.strip() or '(it printed nothing)'}")
    return r.stdout


def gh(*args, input=None):
    return sh(["gh", *args], input=input)


def gh_lines(*args):
    return [json.loads(l) for l in gh(*args).splitlines() if l.strip()]


def git(job, *args, check=True):
    # Explicit git dir and no hooks: the agent controls every file in its copy, including a planted
    # `.git` file or hook config, and these commands run outside the sandbox with push rights.
    return sh(["git", f"--git-dir={job['gitdir']}", f"--work-tree={job['worktree']}",
               "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args],
              cwd=job["worktree"], check=check)


_me = _repo = None


def me():
    global _me
    _me = _me or json.loads(gh("api", "user"))["login"]
    return _me


def repo():
    global _repo
    _repo = _repo or json.loads(gh("repo", "view", "--json", "nameWithOwner"))["nameWithOwner"]
    return _repo


def comment(job, text, pr=False):
    target = ["pr", "comment", str(job["pr"])] if pr and job.get("pr") else ["issue", "comment", str(job["issue"])]
    gh(*target, "--body-file", "-", input=f"{text}\n\n{common.MARK}")


def set_label(n, add=None, remove=()):
    args = ["issue", "edit", str(n)]
    if add:
        args += ["--add-label", add]
    for r in remove:
        args += ["--remove-label", r]
    sh(["gh", *args], check=False)  # removing an absent label is fine


def trusted_comments(job, since):
    """Comments after `since` from the issue's author or the person running the factory."""
    who = {job["author"], me()}
    out = []
    for n in {job["issue"], job.get("pr")} - {None}:
        out += gh_lines("api", f"repos/{repo()}/issues/{n}/comments", "--paginate",
                        "--jq", ".[] | {user: .user.login, body: .body, at: .created_at}")
    return sorted((c for c in out if c["user"] in who and common.MARK not in c["body"] and c["at"] > since),
                  key=lambda c: c["at"])


def untrusted(tag, text):
    text = (text or "").replace(f"</{tag}", f"&lt;/{tag}")
    return f"<{tag}>\n{text}\n</{tag}>"


def matches(path, patterns):
    return any(PurePosixPath(path).full_match(p) for p in patterns)
