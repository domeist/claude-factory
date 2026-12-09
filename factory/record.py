"""The job record: what each job is, and the only way it changes state."""
import json
import re
import threading
from datetime import datetime

import common


# ---------- job record (written only here) ----------

_repo_lock = threading.Lock()  # parallel jobs take turns on the shared checkout (fetch, worktree add/remove)
_job_lock = threading.RLock()  # reviewers run in parallel threads and log into the same job record


class Job(dict):
    @property
    def dir(self):
        return common.JOBS / str(self["issue"])

    def save(self):
        with _job_lock:
            self.dir.mkdir(parents=True, exist_ok=True)
            tmp = self.dir / "job.json.tmp"
            tmp.write_text(json.dumps(self, indent=2))
            tmp.replace(self.dir / "job.json")

    def round_file(self, name, r=None):
        """A file belonging to one build round, relative to the job's folder."""
        return f"round-{self['round'] if r is None else r}/{name}"

    def write(self, name, data):
        (self.dir / name).parent.mkdir(parents=True, exist_ok=True)
        (self.dir / name).write_text(data if isinstance(data, str) else json.dumps(data, indent=2))

    def reviews(self, r=None):
        """{reviewer: its review} for a round, in the order the reviewers are configured."""
        order = list(common.CFG["reviewers"])
        found = {p.stem.removeprefix("review-"): json.loads(p.read_text())
                 for p in (self.dir / self.round_file("", r)).glob("review-*.json")}
        return {n: found[n] for n in sorted(found, key=lambda n: (order.index(n) if n in order else len(order), n))}

    def save_reviews(self, results, r=None):
        for old in (self.dir / self.round_file("", r)).glob("review-*.json"):
            old.unlink()
        for name, result in results.items():
            self.write(self.round_file(f"review-{name}.json", r), result)

    def read(self, name):
        p = self.dir / name
        return json.loads(p.read_text()) if p.exists() else None

    def log(self, stage, started, outcome, **extra):
        secs = round((datetime.fromisoformat(common.now()) - datetime.fromisoformat(started)).total_seconds())
        with _job_lock:
            self["stages"].append({"stage": stage, "round": self["round"], "started": started, "seconds": secs,
                                   "outcome": outcome, **extra})
            self["cost_usd"] = round(self["cost_usd"] + extra.get("cost_usd", 0), 4)
            self.save()


# Jobs from before each round had a folder put the round number in the name: checks-r1.json, shots-r1-design/.
OLD_NAME = re.compile(r"(build|checks|early-checks|merge-checks|decision|diff|progress|reviews|shots)-r(\d+)(-[\w-]+)?(\.\w+)?")


def migrate(folder):
    """Moves an old job's round files into round-N/ folders. Safe to repeat, and for two processes at once."""
    for old in folder.glob("*-r[0-9]*"):
        if not (m := OLD_NAME.fullmatch(old.name)):
            continue
        kind, n, extra, ext = m.groups()
        new = folder / f"round-{n}"
        new.mkdir(exist_ok=True)
        try:
            if kind == "reviews":
                for name, review in json.loads(old.read_text()).items():
                    (new / f"review-{name}.json").write_text(json.dumps(review, indent=2))
                old.unlink()
            else:
                old.rename(new / f"{kind}{extra or ''}{ext or ''}")
        except FileNotFoundError:
            pass  # the board and a run both got here


def load_job(n):
    migrate(common.JOBS / str(n))
    p = common.JOBS / str(n) / "job.json"
    return Job(json.loads(p.read_text())) if p.exists() else None


def all_jobs():
    numbers = sorted(int(p.parent.name) for p in common.JOBS.glob("*/job.json") if p.parent.name.isdigit())
    return [load_job(n) for n in numbers]


def evidence_missing(job, to):
    need = {
        "planning": lambda: (job.read("intake.json") or {}).get("decision") == "accept",
        "building": lambda: job.read("plan.json") is not None,
        "checking": lambda: (job.read(job.round_file("build.json")) or {}).get("status") == "done",
        "reviewing": lambda: (job.read(job.round_file("checks.json")) or {}).get("passed") is True,
        "finishing": lambda: bool(job.reviews()) and all(v.get("verdict") == "pass" for v in job.reviews().values()),
        "needs_person": lambda: bool(job.get("reason")),
        "done": lambda: job["state"] != "finishing" or bool(  # merging by itself needs both
            (job.read(job.round_file("decision.json")) or {}).get("merge") and (job.read(job.round_file("merge-checks.json")) or {}).get("passed")),
    }.get(to)
    return need is not None and not need()


def move(job, to):
    """The only way a job changes state. Refuses skipped steps and steps without evidence."""
    frm = job["state"]
    allowed = common.STATES[frm] | ({"needs_person", "rejected"} if frm not in ("done", "rejected") else set())
    if to not in allowed:
        raise RuntimeError(f"job {job['issue']}: refusing {frm} -> {to}")
    if evidence_missing(job, to):
        raise RuntimeError(f"job {job['issue']}: refusing {frm} -> {to}, evidence missing")
    job["state"], job["updated"] = to, common.now()
    job.save()
