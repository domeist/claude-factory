"""Progress board: a read-only local web page showing every factory job.

    python3 .factory/board.py [port]        # serve (normally started by `factory.py board`)

Only answers on 127.0.0.1, only GET, and only serves files in a job's folder, its round folders and their screenshots.
"""
import json, re, sys, threading, time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import factory as F

PAGE = Path(__file__).resolve().parent / "board.html"
try:
    REPO = F.repo()
except Exception:  # no gh login: the board still works, just without pull request links
    REPO = None


def step_started(job):
    """When the step a job is on began: its last state change or its last finished stage, whichever is later."""
    ends = [datetime.fromisoformat(s["started"]) + timedelta(seconds=s.get("seconds") or 0) for s in job["stages"]]
    times = ends + [datetime.fromisoformat(t) for t in (job.get("updated"), job.get("created")) if t]
    return max(times).isoformat(timespec="seconds") if times else None


QUEUE = {"issues": [], "error": "Not read yet.", "at": None}


def watch_queue():
    """Issues carrying the factory's label that have no job yet, read the way the factory reads its queue."""
    while True:
        try:
            listed = json.loads(F.gh("issue", "list", "--label", F.CFG["labels"]["queued"], "--state", "open",
                                     "--json", "number,title,createdAt", "--limit", "100"))
            QUEUE.update(issues=[i for i in listed if not F.load_job(i["number"])], error=None, at=F.now())
            F.settle_merged()
        except Exception as e:  # no network or gh login: say so on the board instead of showing an empty column
            QUEUE.update(error=str(e).strip().splitlines()[-1][:200] if str(e).strip() else "GitHub can't be reached.")
        time.sleep(60)


def expected_reviewers(job):
    """Who should review, as far as risk and areas tell before the changed files are known."""
    def due(rv):
        when = rv.get("when")
        return (not rv.get("screens") or F.CFG["browser"]) and (not when or job.get("risk") in when.get("risk", [])
                or bool(set(job.get("areas", [])) & set(when.get("areas", []))))
    return [n for n, rv in F.CFG["reviewers"].items() if n in job.get("reviewers", []) or due(rv)]


def summary(job):
    r = job["round"]
    reviews = job.reviews()
    checks = job.read(job.round_file("checks.json"))
    files = sorted(p.name for p in job.dir.iterdir() if p.is_file() and not p.name.startswith(".") and p.suffix != ".tmp")
    files += sorted(p.relative_to(job.dir).as_posix() for pattern in ("round-*/*", "round-*/shots*/*.png")
                    for p in job.dir.glob(pattern) if p.is_file() and not p.name.startswith("."))
    rounds = {}
    for n in range(1, r + 1):
        rv, ck = job.reviews(n), job.read(job.round_file("checks.json", n))
        if rv or ck is not None or any(st.get("round") == n for st in job["stages"]):
            rounds[n] = {"checks": None if ck is None else ck.get("passed"),
                         "reviews": {k: v.get("verdict") for k, v in rv.items()}}
    return {"issue": job["issue"], "rounds": rounds, "title": job["title"], "state": job["state"], "round": r,
            "cost_usd": job["cost_usd"], "seconds": sum(s.get("seconds") or 0 for s in job["stages"]),
            "updated": job.get("updated") or job.get("created"), "risk": job.get("risk"), "reason": job.get("reason"),
            "pr": job.get("pr"), "author": job.get("author"), "feedback": job.get("feedback_log", []), "body": job.get("body", "")[:20000], "step_started": step_started(job), "checks": None if checks is None else checks.get("passed"),
            "reviews": {n: v.get("verdict") for n, v in reviews.items()}, "files": files,
            "expected": expected_reviewers(job),
            "progress": (job.read(job.round_file("progress.json")) or {}) if job["state"] == "reviewing" else {},
            "stages": [{k: s.get(k) for k in ("stage", "round", "outcome", "model", "cost_usd", "seconds", "started")}
                       for s in job["stages"]]}


class Handler(BaseHTTPRequestHandler):
    def send(self, code, body, ctype):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                                    "script-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        # Refuse other host names, so a web page can't reach the board through DNS rebinding.
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        if host not in ("127.0.0.1", "localhost"):
            return self.send(403, "forbidden", "text/plain")
        url = urlparse(self.path)
        if url.path == "/":
            return self.send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        if url.path == "/api/jobs":
            return self.send(200, json.dumps({"repo": REPO, "jobs": [summary(j) for j in F.all_jobs()], "queue": QUEUE,
                                              "limits": {"stage_min": F.CFG["stage_timeout_min"],
                                                         "checks_min": F.CFG["checks_timeout_min"]}}),
                             "application/json")
        if url.path == "/api/file":
            q = parse_qs(url.query)
            issue, name = q.get("issue", [""])[0], q.get("name", [""])[0]
            path = F.JOBS / issue / name
            png = re.fullmatch(r"round-\d+/shots(-[\w-]+)?/\w[\w-]*\.png", name)
            if not issue.isdigit() or not (png or re.fullmatch(r"(round-\d+/)?\w[\w.-]*", name)) \
                    or path.is_symlink() or not path.is_file():
                return self.send(404, "no such file", "text/plain")
            if png:  # screenshots: served as images, whole
                return self.send(200, path.read_bytes(), "image/png")
            return self.send(200, path.read_bytes()[:2_000_000], "text/plain; charset=utf-8")
        self.send(404, "not found", "text/plain")

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else F.CFG["board_port"]
    threading.Thread(target=watch_queue, daemon=True).start()
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
