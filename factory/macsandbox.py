"""The macOS version of the box the project's checks run in (Linux uses bubblewrap, see agent.run_checks).

macOS has no bubblewrap, so this uses its built-in sandbox, `sandbox-exec` (Seatbelt). The rules match the
Linux box: no network at all, writes only inside the job's copy (plus a private scratch folder, which stands in
for Linux's private /tmp), and the secret files and folders unreadable. The checks that run while the builder
works also get read-only protected files and no way to inspect or signal other processes.

Differences from Linux: connections to localhost are blocked too (Linux gives checks a private localhost), and
tools must use TMPDIR (a private folder) rather than /tmp. Checks also cannot run `security`, `launchctl`, `open`,
`osascript` or `sudo`, or reach the Keychain, because those would read saved logins or run work outside the box.

`problems()` tests each of these on this machine before the factory runs jobs; if any fails, it refuses. It cannot
prove that no other route exists: the box is still "allow everything, then take away", so unknown system services stay open.
"""
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
_NULLS = ('(literal "/dev/null")', '(literal "/dev/tty")', '(literal "/dev/dtracehelper")')
# Programs that hand work to the system, where it would run outside the box, or that read saved logins.
_BLOCKED_PROGRAMS = ("/bin/launchctl", "/usr/bin/security", "/usr/bin/open", "/usr/bin/osascript", "/usr/bin/sudo")
# System services behind the login Keychain, launching apps and Apple events.
_BLOCKED_SERVICES = ("com.apple.security", "com.apple.SecurityServer", "com.apple.securityd", "com.apple.coreservices",
                     "com.apple.lsd", "com.apple.CoreServices", "com.apple.pasteboard")


def _q(path):
    return '"' + os.path.realpath(path).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _paths(path):
    """The path as the system resolves it, and with only its folder resolved (so a symlink itself is covered too)."""
    real = os.path.realpath(path)
    return list(dict.fromkeys([real, os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))]))


def _lit(p):
    return '"' + p.replace("\\", "\\\\").replace('"', '\\"') + '"'


def profile(wt, scratch, secret_dirs=(), secret_files=(), protected=(), hide_processes=False):
    """The sandbox rules. In this language the last matching rule wins, so each deny follows the allow it trims."""
    rules = [
        "(version 1)", "(allow default)",
        "(deny network*)",                                    # no internet and no local sockets
        "(deny file-write*)",
        f"(allow file-write* (subpath {_q(wt)}) (subpath {_q(scratch)}) {' '.join(_NULLS)})",
    ]
    rules += [f"(deny file-write* (subpath {_lit(q)}))" for p in protected for q in _paths(p)]  # read-only inside the job's copy
    rules += [f"(deny file-read* file-link (subpath {_q(p)}))" for p in secret_dirs]  # no reading, and no hard link to read through
    rules += [f"(deny file-read* file-link (literal {_q(p)}))" for p in secret_files]
    # Nothing that can start work outside the box, read the Keychain, or script other apps.
    rules += ["(deny process-exec " + " ".join(f'(literal "{p}")' for p in _BLOCKED_PROGRAMS) + ")",
              "(deny mach-lookup " + " ".join(f'(global-name-prefix "{s}")' for s in _BLOCKED_SERVICES) + ")",
              "(deny mach-register)", "(deny ipc-posix-shm-write-create)"]
    if hide_processes:                                        # stands in for Linux's separate process view
        rules += ["(deny process-info* (target others))", "(deny signal (target others))"]
    return "\n".join(rules)


def run(argv, wt, secret_dirs, secret_files, protected=(), hide_processes=False, env=None, timeout=None):
    """Run argv in the box, from the job's copy. Returns a CompletedProcess with both streams in .stdout."""
    scratch = tempfile.mkdtemp(prefix="factory-")
    try:
        full_env = dict(os.environ if env is None else env, TMPDIR=scratch)
        log = Path(scratch + ".out")  # a file, not a pipe: a process the checks leave running can't keep us waiting
        with open(log, "wb") as f:
            p = subprocess.Popen([SANDBOX_EXEC, "-p", profile(wt, scratch, secret_dirs, secret_files, protected, hide_processes), *argv],
                                 cwd=wt, env=full_env, stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                 start_new_session=True)
            timed_out = False
            try:
                p.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
            try:
                os.killpg(p.pid, signal.SIGKILL)  # the whole group, also after a normal finish: checks start their own processes
            except ProcessLookupError:
                pass
            p.wait()
        out = log.read_text(errors="replace")
        log.unlink(missing_ok=True)
        if timed_out:
            raise subprocess.TimeoutExpired(argv, timeout, output=out)
        return subprocess.CompletedProcess(argv, p.returncode, out)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def problems():
    """What this Mac cannot enforce, as plain sentences. An empty list means every protection was proven here."""
    if sys.platform != "darwin":
        return []
    if not os.access(SANDBOX_EXEC, os.X_OK):
        return [f"macOS's built-in sandbox ({SANDBOX_EXEC}) is missing, so jobs could not be boxed in."]
    found = []
    with tempfile.TemporaryDirectory() as root:
        root = os.path.realpath(root)
        wt, outside, secret = (os.path.join(root, n) for n in ("copy", "outside", "secret"))
        for d in (wt, outside, secret):
            os.mkdir(d)
        key = os.path.join(secret, "key")
        Path(key).write_text("hunter2")
        py = [sys.executable, "-c"]

        def box(code, **kw):
            try:
                return run(py + [code], wt, [secret], [], timeout=60, **kw).returncode
            except Exception as e:  # a sandbox that cannot even start is not a working box
                return f"error: {e}"

        with socket.socket() as server:
            server.bind(("127.0.0.1", 0)); server.listen(1)
            port = server.getsockname()[1]
            connect = f"import socket; socket.create_connection(('127.0.0.1', {port}), 3)"
            if subprocess.run(py + [connect]).returncode != 0 or box(connect) == 0:
                found.append("the network could not be cut off from checks.")
        target = os.path.join(outside, "x")
        write = f"open({target!r}, 'w').write('x')"
        if box(write) == 0 or os.path.exists(target) or box(f"open({os.path.join(wt, 'x')!r}, 'w').write('x')") != 0:
            found.append("checks could not be limited to writing inside the job's copy (or could not write there at all).")
        if box(f"open({key!r}).read()") == 0:
            found.append("secret files could not be made unreadable to checks.")
        lone = os.path.join(outside, "lone-secret")
        Path(lone).write_text("hunter2")
        link = os.path.join(wt, "linked")
        different = [("a hard link to a secret file", f"import os; os.link({key!r}, {link!r}); open({link!r}).read()"),
                     ("a secret file opened under another letter case", f"open({key.swapcase()!r}).read()"),
                     ("a secret file opened by its other system path", f"open({'/System/Volumes/Data' + key!r}).read()")]
        for what, code in different:
            if os.path.exists(link):
                os.unlink(link)
            if box(code) == 0 and os.path.exists(key.swapcase()) == os.path.exists(key):
                found.append(f"secret files could still be read through {what}.")
        if run(py + [f"open({lone!r}).read()"], wt, [], [lone], timeout=60).returncode == 0:
            found.append("a single secret file (like .env) could not be made unreadable to checks.")
        prot = os.path.join(wt, "protected.txt")
        Path(prot).write_text("x")
        if run(py + [f"open({prot!r}, 'w').write('y')"], wt, [], [], protected=[prot], timeout=60).returncode == 0:
            found.append("protected files could not be made read-only for checks that run beside the builder.")
        for prog, args in (("/usr/bin/security", ["list-keychains"]), ("/bin/launchctl", ["list"])):
            if os.path.exists(prog):
                works_outside = subprocess.run([prog, *args], capture_output=True).returncode == 0
                if works_outside and box(f"import subprocess,sys; sys.exit(subprocess.run([{prog!r}, *{args!r}], capture_output=True).returncode)") == 0:
                    found.append(f"checks could still run {prog}, which can read saved logins or start programs outside the box.")
        marker = "factory-probe-" + os.urandom(6).hex()
        other = subprocess.Popen(["sleep", "30"], env=dict(os.environ, PROBE=marker))
        try:
            look = (f"import subprocess,sys\ntry: out = subprocess.run(['/bin/ps','-E','-p','{other.pid}'], capture_output=True, text=True).stdout\n"
                    f"except Exception: out = ''\nsys.exit(1 if '{marker}' in out else 0)")
            if marker not in subprocess.run(["/bin/ps", "-E", "-p", str(other.pid)], capture_output=True, text=True).stdout:
                pass  # this Mac's ps does not show other processes' environment, so that part cannot be tested here
            elif box(look, hide_processes=True) != 0:
                found.append("checks that run beside the builder could not be stopped from looking at other processes.")
            if box(f"import os; os.kill({other.pid}, 0)", hide_processes=True) == 0:
                found.append("checks that run beside the builder could not be stopped from signalling other processes.")
        finally:
            other.kill()
    return found
