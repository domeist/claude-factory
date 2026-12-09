"""The final decision, merging, the pull request and handing a job to a person."""
import json
import threading
import time
from pathlib import Path

import common
import record
import shell
import agent
import stages


_merge_lock = threading.Lock()  # one merge at a time, so each is tested against the last one

DECIDE_SCHEMA = {"type": "object", "required": ["merge", "why", "criteria", "for_you"],
                 "properties": {"merge": {"type": "boolean"}, "why": {"type": "string"},
                                "criteria": {"type": "array", "items": {"type": "object", "required": ["id", "met", "how"],
                                             "properties": {"id": {"type": "string"}, "met": {"type": "boolean"},
                                                            "how": {"type": "string"}}}},
                                "for_you": {"type": "array", "maxItems": 3, "items": {"type": "string"}}}}


def by_hand(job):
    return (job.read("plan.json") or {}).get("manual_checks", []) + unverified(job.read(job.round_file("build.json")) or {})


def by_hand_reason(job):
    return "There are things for you to check by hand:" + "".join(f"\n  - {x}" for x in by_hand(job))


def merge_blockers(job):
    """The script's own reasons a person must merge. The AI decision can add to these, never remove them."""
    rule = common.CFG["always_person"]
    build, plan = job.read(job.round_file("build.json")) or {}, job.read("plan.json") or {}
    reviews = job.reviews()
    # --no-renames: moving a protected file away must still list its old path.
    changed = [f.lower() for f in shell.git(job, "diff", "--no-renames", "--name-only", f"{job['base']}..HEAD").split("\n") if f]
    why = []
    if job.get("risk") == "high":
        why.append("It was rated high risk.")
    if areas := sorted(set(job.get("areas", [])) & set(rule["areas"])):
        why.append(f"It touches: {', '.join(areas)}.")
    if files := [f for f in changed if shell.matches(f, rule["paths"])]:
        why.append(f"It changes sensitive files: {', '.join(files[:5])}.")
    if not build.get("criteria") or any(state_of(c) != "met" for c in build["criteria"]):
        why.append("Not every done criterion was fully checked.")
    # With screenshots from a screen reviewer, the AI step judges whether they settle these; without, a person does.
    if by_hand(job) and not any(common.CFG["reviewers"].get(n, {}).get("screens") for n in reviews):
        why.append(by_hand_reason(job))
    if plan.get("questions"):
        why.append("The plan has a question for you.")
    if job.get("warnings"):
        why.append("The factory's scans raised a warning.")
    if list(job.dir.glob("feedback-*.md")):
        why.append("You sent feedback on this job.")
    if not reviews or any(v.get("verdict") != "pass" for v in reviews.values()):
        why.append("Not every reviewer passed it.")
    if any(shell.matches(f, common.SCREEN_PATHS) for f in changed) and not any(
            common.CFG["reviewers"].get(n, {}).get("screens") for n in reviews):
        why.append("A screen changed and no reviewer looked at it in a browser.")
    return why


def decide(job):
    """The final verdict. The rules decide what a person must merge; the AI step can only add to that,
    and explains the outcome either way."""
    s = common.CFG["stages"]["decide"]
    held, plan = merge_blockers(job), job.read("plan.json") or {}
    ans = agent.claude(job, "decide", agent.prompt(
                           "decide", issue=stages.issue_text(job), round=job["round"], job_dir=str(job.dir),
                           by_hand=shell.untrusted("by-hand", "\n".join(by_hand(job)) or "(nothing)"),
                           held=shell.untrusted("held-back", "\n".join(f"- {x}" for x in held) or "(nothing)")),
                       cwd=job["worktree"], tools=common.READ_ONLY, schema=DECIDE_SCHEMA, model=s["model"], limits=s,
                       add_dirs=[job.dir])
    job.pop("reason", None)
    ans = ans[0] if ans else None
    built = {c["id"]: c for c in (job.read(job.round_file("build.json")) or {}).get("criteria", [])}
    judged = {c["id"]: c for c in ans["criteria"]} if ans else {}
    criteria = []
    for c in plan.get("criteria", []):
        j, b = judged.get(c["id"]), built.get(c["id"], {})
        criteria.append({"id": c["id"], "text": c.get("text", ""),
                         "met": j["met"] if j else bool(b) and state_of(b) == "met",
                         "how": j["how"] if j else f"Only the builder's word: {b.get('evidence') or 'no evidence'}"})
    merge_ok = bool(ans) and not held and ans["merge"] and not ans["for_you"] and all(c["met"] for c in criteria)
    d = {"merge": merge_ok, "auto_merge": common.CFG["auto_merge"], "held_by_rules": held, "criteria": criteria,
         "why": ans["why"] if ans else "The final decision step did not finish.",
         "for_you": [] if merge_ok else (ans and ans["for_you"]) or plan.get("questions", []) + by_hand(job)
                    or ["Look over the pull request and merge it if you are happy."]}
    job.write(job.round_file("decision.json"), d)
    return d


def merge(job):
    """Update from the main branch, run the checks again, merge exactly what passed.
    Returns None once merged, otherwise why not."""
    main = common.CFG["main_branch"]

    def tip():
        with record._repo_lock:
            shell.git(job, "fetch", "origin", main)
            return shell.git(job, "rev-parse", f"refs/remotes/origin/{main}").strip()

    with _merge_lock:
        for _ in range(3):  # again if the main branch moves while we test
            base, before = tip(), shell.git(job, "rev-parse", "HEAD").strip()
            try:
                shell.git(job, "merge", "--no-edit", base)
            except RuntimeError:
                shell.git(job, "merge", "--abort", check=False)
                return "It conflicts with newer work on the main branch."
            head = shell.git(job, "rev-parse", "HEAD").strip()
            if head != before and common.CFG["setup"]:  # the job itself can't have changed dependencies (merge_blockers)
                shell.sh([common.bash(), "-c", common.CFG["setup"]], cwd=job["worktree"], timeout=common.CFG["checks_timeout_min"] * 60)
            result = agent.run_checks(job)
            job.write(job.round_file("merge-checks.log"), result.pop("full", result["output"]))
            job.write(job.round_file("merge-checks.json"), {**result, "updated": head != before})
            if not result["passed"]:
                return "The checks failed on top of the latest main branch."
            if tip() != base:
                continue
            shell.git(job, "push", "origin", f"HEAD:refs/heads/{job['branch']}")
            for attempt in range(3):  # GitHub needs a moment to notice a push
                try:
                    shell.gh("pr", "merge", str(job["pr"]), f"--{common.CFG['merge_method']}", "--match-head-commit", head)
                    return None
                except RuntimeError as e:
                    error = str(e)
                    time.sleep(5 * (attempt + 1))
            return f"GitHub refused the merge: {error[-300:]}"
        return "The main branch kept changing while it was being checked."


def merged(job, by="by the factory "):
    shell.set_label(job["issue"], remove=[common.CFG["labels"]["queued"], common.CFG["labels"]["needs_person"]])
    # "Closes #n" only works for the repository's default branch, so close it here.
    shell.sh(["gh", "issue", "close", str(job["issue"]), "--comment", f"Merged {by}in #{job['pr']}.\n\n{common.MARK}"],
       check=False)
    job["reason"] = None
    record.move(job, "done")
    cleanup(job)


def stage_finish(job):
    if job.get("pr") and json.loads(shell.gh("pr", "view", str(job["pr"]), "--json", "state"))["state"] == "MERGED":
        return merged(job)  # merged, then the run stopped before recording it
    d = decide(job)
    publish(job, draft=False)
    problem = None
    if d["merge"] and d["auto_merge"]:
        if not (problem := merge(job)):
            return merged(job)
        d["for_you"] = [f"Not merged: {problem} Sort that out, then merge or send feedback."]
    elif d["merge"]:
        d["for_you"] = ["Automatic merging is off: merge the pull request if you are happy."]
    job.write(job.round_file("decision.json"), d)
    to_person(job, short_reason(d, problem), already_published=True)


def short_reason(d, problem=None):
    """What the person sees first: only what is theirs to do. The full verdict is the job's decision."""
    lines = ["All checks and reviews passed. For you to check or decide:", *(f"- {x}" for x in d["for_you"])]
    if d["held_by_rules"] and not problem:  # first lines only: the details are in the decision
        lines.append("Why it's yours: " + " ".join(x.splitlines()[0].rstrip(":.") + "." for x in d["held_by_rules"]))
    return "\n".join(lines)


def publish(job, draft):
    if not job.get("worktree") or not shell.git(job, "rev-list", f"{job['base']}..HEAD").strip():
        return False
    shell.git(job, "push", "origin", f"HEAD:refs/heads/{job['branch']}")
    body = pr_body(job)
    if job.get("pr"):
        # REST, not `gh pr edit`: that one fails on repos touched by the retired classic Projects API.
        shell.gh("api", "-X", "PATCH", f"repos/{shell.repo()}/pulls/{job['pr']}", "--input", "-", input=json.dumps({"body": body}))
        if not draft:
            shell.sh(["gh", "pr", "ready", str(job["pr"])], check=False)
    else:
        url = shell.gh("pr", "create", "--head", job["branch"], "--base", common.CFG["main_branch"],
                 "--title", job["title"], "--body-file", "-", *(["--draft"] if draft else []), input=body).strip()
        job["pr"] = int(url.rstrip("/").rsplit("/", 1)[-1])
    job.save()
    return True


def bullets(summary):
    """A summary as a list: jobs from before it was one saved a single paragraph."""
    return summary if isinstance(summary, list) else [summary] if summary else []


def state_of(c):
    """met, partly or not_met; reports from before the three states only said met true or false."""
    return c.get("state") or ("met" if c.get("met") else "not_met")


def unverified(build):
    """Everything the builder says it could not check, for the reviewers and the person."""
    return ([f"{c['id']} partly met. Not verified: {c.get('not_verified', '')}"
             for c in build.get("criteria", []) if state_of(c) == "partly"]
            + [f"{x['what']}: {x['why']}" for x in build.get("not_checked", [])]
            + build.get("not_checked_on_screen", []))


def pr_body(job):
    r = job["round"]
    build, plan = job.read(job.round_file("build.json")) or {}, job.read("plan.json") or {}
    checks, reviews = job.read(job.round_file("checks.json")), job.reviews()
    crit = {c["id"]: c for c in build.get("criteria", [])}
    lines = [f"Closes #{job['issue']}", "", *(f"- {x}" for x in bullets(build.get("summary"))),
             f"- Checks: {'passed' if checks and checks['passed'] else 'not passed'}",
             f"- Reviews: {', '.join(f'{n}: {v['verdict']}' for n, v in reviews.items()) or 'not run'}",
             f"- Rounds: {r}, estimated cost ${job['cost_usd']:.2f}", "", "### Done criteria", ""]
    for c in plan.get("criteria", []):
        a = crit.get(c["id"])
        mark = {"met": "✅", "partly": "⚠️ partly met:", "not_met": "❌"}[state_of(a) if a else "not_met"]
        gap = f" **Not verified:** {a['not_verified']}" if a and state_of(a) == "partly" and a.get("not_verified") else ""
        lines.append(f"- {mark} **{c['id']}** {c['text']} — {a['evidence'] if a else 'no evidence'}{gap}")
    by_hand = (plan.get("manual_checks", []) + [f"Not checked by the builder: {m}" for m in unverified(build)]
               + [f"Not checked by the {n} reviewer: {x['what']}: {x['why']}"
                  for n, v in reviews.items() for x in v.get("not_checked", [])])
    if plan.get("questions"):
        lines += ["", "### Questions for you", ""] + [f"- {q}" for q in plan["questions"]]
    if by_hand:
        lines += ["", "### For you to check by hand", ""] + [f"- [ ] {m}" for m in by_hand]
    elif build.get("not_checked") == []:
        lines += ["", "The builder says nothing was left unchecked."]
    if shots := sorted((job.dir / job.round_file("shots")).glob("*.png")):
        lines += ["", f"Screenshots: {len(shots)} taken by the builder, on the factory board."]
    if job.get("warnings"):
        lines += ["", "### Warnings", ""] + [f"- {w}" for w in job["warnings"]]
    notes = [f"[{n}] {x}" for n, v in reviews.items() for x in v.get("notes", [])]
    if notes:
        lines += ["", "### Review notes", ""] + [f"- {x}" for x in notes]
    lines += ["", f"Tests changed: {build.get('tests_changed', 'unknown')}", "", common.MARK]
    return "\n".join(lines)


def to_person(job, reason, already_published=False):
    job["reason"] = reason
    if not already_published and job["state"] not in ("intake", "waiting_author"):
        try:
            publish(job, draft=True)
        except RuntimeError as e:
            reason += f"\n\n(Could not push the work: {e})"
    shell.comment(job, f"**Needs a person.** {reason}\n\nReply here, or use `/factory feedback {job['issue']} …` or "
                 f"`/factory reject {job['issue']} …`.", pr=bool(job.get("pr")))
    shell.set_label(job["issue"], add=common.CFG["labels"]["needs_person"], remove=[common.CFG["labels"]["queued"]])
    job["waiting_since"] = common.now()
    record.move(job, "needs_person")


def cleanup(job):
    with record._repo_lock:
        if job.get("worktree") and Path(job["worktree"]).exists():
            shell.sh(["git", "worktree", "remove", "--force", job["worktree"]], check=False)
        if job.get("branch"):
            shell.sh(["git", "branch", "-D", job["branch"]], check=False)
        shell.sh(["git", "worktree", "prune"], check=False)
    # On GitHub too, once the job is over: only ever this job's own branch. Already gone or refused is fine.
    own = f"factory/issue-{job['issue']}"
    if job["state"] in ("done", "rejected") and job.get("branch") == own:
        shell.sh(["git", "push", "origin", "--delete", f"refs/heads/{own}"], check=False)
