"""Looking back: retrospectives, the cross-job report and its suggestions."""
import json
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

import common
import record
import agent


# ---------- looking back ----------

RETROSPECTIVE_SCHEMA = {"type": "object", "required": ["bullets", "problems", "report_gaps", "reviewer_concerns",
                                                  "cost_and_time", "suggestions"],
                   "properties": {
                       "bullets": {"type": "array", "items": {"type": "string"}},
                       "problems": {"type": "array", "items": {"type": "object", "required": ["stage", "what", "evidence"],
                                    "properties": {"stage": {"type": "string"}, "what": {"type": "string"},
                                                   "evidence": {"type": "string"}}}},
                       "report_gaps": {"type": "array", "items": {"type": "string"}},
                       "reviewer_concerns": {"type": "array", "items": {"type": "string"}},
                       "cost_and_time": {"type": "string"},
                       "suggestions": {"type": "array", "items": {"type": "object", "required": ["change", "why", "scope"],
                                       "properties": {"change": {"type": "string"}, "why": {"type": "string"},
                                                      "scope": {"enum": ["this job", "all jobs"]}}}}}}
REPORT_SCHEMA = {"type": "object", "required": ["bullets", "suggestions"],
                 "properties": {
                     "bullets": {"type": "array", "items": {"type": "string"}},
                     "suggestions": {"type": "array", "items": {"type": "object",
                                     "required": ["area", "change", "why", "jobs", "try_first"],
                                     "properties": {"area": {"enum": ["cost", "models", "limits", "instructions",
                                                                      "reviewers", "process", "other"]},
                                                    "change": {"type": "string"}, "why": {"type": "string"},
                                                    "jobs": {"type": "array", "items": {"type": "integer"}},
                                                    "try_first": {"type": "boolean"}}}}}}
# Bash failures piped through `tail` etc. exit 0, so failure is also read from the output itself.
FAILED_OUTPUT = re.compile(r"Traceback \(most recent|\bTests?:.*\d+ failed|\berror TS\d+|\brc=[1-9]|exit code [1-9]"
                           r"|^FAIL\b|npm ERR!|command not found|No such file or directory|SyntaxError", re.M)
TESTISH = re.compile(r"\b(jest|vitest|pytest|mocha|tsc|checks\.sh|npm (run )?test|go test|cargo test|unittest)\b")


def record_path(session_id):
    found = list((Path.home() / ".claude" / "projects").glob(f"*/{session_id}.jsonl"))
    return found[0] if found else None


def record_facts(path, since=None):
    """What an agent actually did, from Claude Code's own record of the run (not the agent's report).
    `since`: only entries from that time on, as a resumed session's record also holds earlier rounds."""
    uses, failed, edits, commands, tests = {}, [], {}, 0, 0
    since = since and datetime.fromisoformat(since)
    for line in path.read_text().splitlines():
        try:
            entry = json.loads(line)
            if since and entry.get("timestamp") and datetime.fromisoformat(entry["timestamp"]) < since:
                continue
            m = entry.get("message") or {}
        except (json.JSONDecodeError, ValueError):
            continue
        for b in m.get("content") if isinstance(m.get("content"), list) else []:
            if b.get("type") == "tool_use":
                inp = b.get("input") or {}
                uses[b["id"]] = (b["name"], inp.get("command") or inp.get("file_path") or inp.get("pattern") or "")
                if b["name"] == "Bash":
                    commands += 1
                    tests += bool(TESTISH.search(inp.get("command", "")))
                if b["name"] in ("Edit", "Write", "MultiEdit"):
                    edits[inp.get("file_path", "?")] = edits.get(inp.get("file_path", "?"), 0) + 1
            elif b.get("type") == "tool_result" and b.get("tool_use_id") in uses:
                out = b.get("content")
                out = out if isinstance(out, str) else json.dumps(out)
                if b.get("is_error") or FAILED_OUTPUT.search(out):
                    name, what = uses[b["tool_use_id"]]
                    failed.append({"tool": name, "what": what[:200], "output": out[-400:]})
    return {"commands": commands, "test_runs": tests, "failed": failed, "edits_per_file": edits,
            "files_edited_3_plus_times": [f for f, n in edits.items() if n >= 3]}


def agent_stages(job):
    return [s for s in job["stages"] if s["stage"] not in ("retrospective",)]


def retrospective(job):
    """Once a job is over (done or rejected): facts from the records, then an Opus retrospective."""
    n = len(agent_stages(job))
    if job["state"] not in ("done", "rejected") or job.get("retrospected", 0) >= n:
        return
    (job.dir / "records").mkdir(exist_ok=True)
    facts = []
    for i, st in enumerate(job["stages"]):
        rec = st.get("session_id") and record_path(st["session_id"])
        if not rec or st["stage"] == "retrospective":
            continue
        dest = job.dir / "records" / f"{i:02d}-{st['stage']}-r{st['round']}.jsonl"
        shutil.copyfile(rec, dest)  # Claude Code deletes its records after about 30 days
        facts.append({"stage": st["stage"], "round": st["round"], "record": f"records/{dest.name}",
                      **record_facts(rec, st.get("started"))})
    job.write("facts.json", facts)
    ans = agent.claude(job, "retrospective", agent.prompt("retrospective", rules_dir=str(common.HERE / "prompts")), cwd=job.dir, tools=common.READ_ONLY,
                 schema=RETROSPECTIVE_SCHEMA, model=common.CFG["stages"]["retrospective"]["model"], limits=common.CFG["stages"]["retrospective"],
                 add_dirs=[common.HERE / "prompts"], job_budget=False)
    if ans:
        job.write(f"retrospective-{n}.json", ans[0])
        job.write(f"retrospective-{n}.md", render_retrospective(job, ans[0]))
    job["retrospected"] = n
    job.save()


def render_retrospective(job, a):
    out = [f"# Retrospective: #{job['issue']} {job['title']}", "", *[f"- {b}" for b in a["bullets"]], "",
           "## Cost and time", "", a["cost_and_time"]]  # below the summary, which stays short and plain
    for title, items in (("Problems", [f"[{p['stage']}] {p['what']} — {p['evidence']}" for p in a["problems"]]),
                         ("Left out of the agents' reports", a["report_gaps"]),
                         ("Reviewer concerns", a["reviewer_concerns"]),
                         ("Suggestions", [f"({s['scope']}) {s['change']} — {s['why']}" for s in a["suggestions"]])):
        if items:
            out += ["", f"## {title}", "", *[f"- {x}" for x in items]]
    return "\n".join(out) + "\n"


def suggestions():
    """Every suggestion from cross-job reports, with the report file it lives in."""
    out = []
    for f in sorted((common.JOBS / "reports").glob("*.json")):
        if f.name not in ("reported.json", "jobs.json", "job.json"):
            out += [(f, s) for s in json.loads(f.read_text()).get("suggestions", [])]
    return out


def cmd_suggestions(args):
    pending = [s for _, s in suggestions() if not s.get("decision")]
    for s in pending:
        print(f"{s['id']}  [{s['area']}] {s['change']}{'  (try on a few jobs first)' if s['try_first'] else ''}\n"
              f"    why: {s['why']} (jobs {', '.join(f'#{n}' for n in s['jobs'])})")
    print(f"{len(pending)} suggestion(s) waiting for a decision." if pending else "No suggestions waiting.")


def cmd_decide(args):
    for f, s in suggestions():
        if s["id"] == args.id:
            data = json.loads(f.read_text())
            for x in data["suggestions"]:
                if x["id"] == args.id:
                    x.update(decision=args.decision, decided=common.now(), note=args.note or "")
            f.write_text(json.dumps(data, indent=2))
            return print(f"{args.id}: {args.decision}")
    sys.exit(f"No suggestion {args.id}.")


class ReportRun(record.Job):
    @property
    def dir(self):
        return common.JOBS / "reports"


def report(force=False):
    """Cross-job report: patterns that apply to every run. Suggests only; changes nothing."""
    reports = common.JOBS / "reports"
    seen = json.loads((reports / "reported.json").read_text()) if (reports / "reported.json").exists() else []
    ready = [j for j in record.all_jobs() if j.get("retrospected")]
    new = [j for j in ready if j["issue"] not in seen]
    if not force and len(new) < common.CFG["report_every_jobs"]:
        return None
    if len(ready) < 5:
        print(f"Only {len(ready)} finished jobs: too few to see patterns (need 5).")
        return None
    table = []
    for j in ready:
        table.append({"issue": j["issue"], "title": j["title"], "state": j["state"], "risk": j.get("risk"),
                      "areas": j.get("areas"), "rounds": j["round"], "cost_usd": j["cost_usd"],
                      "feedback_after_pass": j.get("feedback_after_pass", 0), "new_since_last_report": j in new,
                      "reviewers": j.get("reviewers"), "reason": j.get("reason"),
                      "stages": [{k: s.get(k) for k in ("stage", "round", "model", "outcome", "cost_usd", "turns",
                                                         "seconds", "denials")} for s in j["stages"]]})
    run = ReportRun(issue="reports", round=0, cost_usd=0.0, stages=[])
    run.dir.mkdir(parents=True, exist_ok=True)
    run.write("jobs.json", table)
    ans = agent.claude(run, "report", agent.prompt("report", config=json.dumps({k: common.CFG[k] for k in ("stages", "reviewers",
                 "max_rounds", "job_budget_usd")}, indent=2)), cwd=common.JOBS, tools=common.READ_ONLY, schema=REPORT_SCHEMA,
                 model=common.CFG["stages"]["report"]["model"], limits=common.CFG["stages"]["report"], add_dirs=[common.HERE / "prompts"])
    if not ans:
        print("Cross-job report failed:", run.get("reason"))
        return None
    a = ans[0]
    lines = [f"# Factory report {common.now()[:10]} ({len(ready)} jobs, {len(new)} new)", "", *[f"- {b}" for b in a["bullets"]],
             "", "## Suggestions", ""]
    lines += [f"- **{s['area']}**: {s['change']}{' *(try on a few jobs first)*' if s['try_first'] else ''}  \n"
              f"  {s['why']} (jobs {', '.join(f'#{n}' for n in s['jobs'])})" for s in a["suggestions"]]
    path = reports / f"{common.now()[:19].replace(':', '')}.md"
    for i, sug in enumerate(a["suggestions"], 1):
        sug.update(id=f"{path.stem}-{i}", decision=None)
    path.with_suffix(".json").write_text(json.dumps(a, indent=2))
    path.write_text("\n".join(lines) + f"\n\nCost of this report: ${run['cost_usd']:.2f}\n")
    (reports / "reported.json").write_text(json.dumps(sorted({j['issue'] for j in ready})))
    return path
