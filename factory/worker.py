"""The Worker: one Modal container per webhook event.

    modal deploy factory/worker.py                 # webhook endpoint + functions
    uv run python -m factory.kick AMI-8            # kick one ticket by hand (or --all)

Each run reads the ticket (Linear) and its PR (GitHub), turns that state into one action
(factory.core.reconcile), does it, then re-reads and repeats until nothing is left.
Triage and build take the ticket's sandbox name as the lock; land / revert / close run
one at a time across all tickets (a Modal function with max_containers=1).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
import subprocess
import tempfile
import time
import traceback
from pathlib import Path

import modal

try:
    from fastapi import Request
except ImportError:          # only present in the Worker image
    Request = object

from factory import gh, linear, sandbox
from factory.core import (FAILURE_LABELS, LABEL_OF, Action, Facts, V, Verdict, decide, reconcile,
                          rule_floor)
from factory.messages import (GUARD_SCHEMA, TRIAGE_SCHEMA, build_message, guard_message, schema_arg,
                              triage_message)

TEAM = os.environ.get("FACTORY_TEAM", "AMI")
WAIT_STEP, WAIT_MAX = 20, 15 * 60

worker_image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("git")
    .pip_install("fastapi[standard]")
    .env({"FACTORY_REPO": gh.REPO, "FACTORY_TEAM": TEAM, "FACTORY_APP": sandbox.APP,
          "FACTORY_MODEL": sandbox.MODEL})
    .add_local_python_source("factory")
)
app = modal.App(sandbox.APP)
SECRETS = [modal.Secret.from_name("factory-linear"), modal.Secret.from_name("factory-github")]


def log(ticket: str, msg: str) -> None:
    print(f"[{ticket}] {msg}", flush=True)


# ------------------------------------------------------------------ git (Worker side)

def git(repo: Path, *args: str, check: bool = True, **kw) -> str:
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, **kw)
    if check and p.returncode:
        raise RuntimeError(f"git {args[0]}: {(p.stderr or p.stdout).strip().replace(gh.token(), '***')}")
    return p.stdout.strip()


def fresh_clone() -> Path:
    """A bare clone whose refs/heads mirror the remote's branches."""
    d = Path(tempfile.mkdtemp(prefix="worker-")) / "repo.git"
    subprocess.run(["git", "clone", "-q", "--bare", gh.clone_url(), str(d)], check=True, capture_output=True)
    git(d, "config", "user.name", "factory")
    git(d, "config", "user.email", "factory@users.noreply.github.com")
    return d


def fetch(repo: Path) -> None:
    git(repo, "fetch", "-q", "--prune", "origin", "+refs/heads/*:refs/heads/*")


def landed_commit(repo: Path, ticket: str) -> str | None:
    """The ticket's squash commit on factory_pre_merge, unless a later commit reverted it."""
    if not git(repo, "rev-parse", "--verify", "-q", gh.PRE_MERGE, check=False):
        return None
    for line in git(repo, "log", "--format=%H\t%s", gh.PRE_MERGE, "-300").splitlines():
        sha, subject = line.split("\t", 1)
        if subject.startswith(f'Revert "{ticket}: land'):
            return None
        if subject.startswith(f"{ticket}: land"):
            return sha
    return None


# ------------------------------------------------------------------ facts

def facts(ticket: str, repo: Path) -> tuple[Facts, dict | None, list[str]]:
    pr = gh.pr_for(ticket)
    ci = review = None
    problems: list[str] = []
    if pr:
        ci, p1 = gh.ci_state(pr["head"]["sha"])
        review, p2 = gh.review_state(pr["number"], pr["head"]["sha"])
        problems = p1 + p2
    land = landed_commit(repo, ticket)
    released = bool(land) and subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", land, gh.MAIN]).returncode == 0
    red = False
    if land and not released:
        rel = gh.release_pr()
        tip = git(repo, "rev-parse", gh.PRE_MERGE)
        if rel and rel["head"]["sha"] == tip and git(repo, "log", "-1", "--format=%H", gh.PRE_MERGE) == land:
            red = gh.ci_state(tip)[0] == "fail"
    f = Facts(sandbox_running=sandbox.running(ticket), pr_open=bool(pr), pr_ci=ci, pr_review=review,
              landed_red=red, released=released, in_pre_merge=bool(land))
    return f, pr, problems


# ------------------------------------------------------------------ Linear writes

def factory_write(r: linear.Read, **kw) -> bool:
    """Re-read just before writing; skip if anyone changed the ticket since our read."""
    if linear.updated_at(r.issue_id) != r.updated_at:
        log(r.ticket.id, "ticket changed since read -> skip write, re-check")
        return False
    if kw.get("label") is not None and r.ticket.approved:
        kw["drop_approved"] = True     # an approval is used once
    linear.write(r, **kw)
    return True


OWNERS = [("personal phone", "People Operations"), ("money is", "the Finance lead"),
          ("auth changes", "the platform team (owners of app/auth.py in CODEOWNERS)")]


def decision_comment(v: Verdict, tri: dict | None, rule: Verdict, guard: Verdict | None, triage: Verdict | None,
                     round_no: int, failure: bool) -> str:
    """What a person reads on Linear: the outcome, and only the reasons that set it."""
    name = v.decision.name.lower()
    lines = [f"**Factory decision: {name}**" + (f" · round {round_no} of 2" if failure else "")]
    if tri and tri.get("summary"):
        lines.append(f"> {tri['summary']}")
    if v.decision == V.BUILD and tri and tri.get("plan"):
        lines.append(f"**Plan:** {tri['plan']}")
    if v.decision == V.CLARIFY and tri and tri.get("question"):
        lines.append(f"**Question for the requester:** {tri['question']}")
    if v.decision == V.ESCALATE:
        rule_why = " ".join(rule.reasons).lower()
        who = next((o for k, o in OWNERS if k in rule_why), None) or (tri or {}).get("escalate_to") or "the Eng lead"
        lines.append(f"**Needs a decision from:** {who}. Add the `approved` label to build it, "
                     "or `rejected` to close it.")
    parts = list((tri or {}).get("refused_parts") or []) or list(v.refused_parts)
    if parts:
        lines.append("**Will not do:**\n" + "\n".join(f"- {p}" for p in parts))
    why = [r for r in v.reasons if r not in rule.reasons and (not triage or r not in triage.reasons)
           and (not guard or r not in guard.reasons)]          # code's own reasons (round cap, approval)
    why = list(rule.reasons) + why
    for src in (triage, guard):
        if src is not None and src.decision == v.decision:
            why += list(src.reasons)
            break
    if why:
        lines.append("**Why:**\n" + "\n".join(f"- {x}" for x in dict.fromkeys(why)))
    return "\n\n".join(lines)


# ------------------------------------------------------------------ triage + build (in the sandbox)

def lock_then_reread(ticket: str, want: Action, repo: Path):
    sb = sandbox.start(ticket)
    if sb is None:
        return None
    fetch(repo)
    r = linear.read(ticket)
    f, pr, problems = facts(ticket, repo)
    if reconcile(r.ticket, f.without_sandbox()) != want:
        sb.terminate()
        return "moved"
    return sb, r, f, pr, problems


def copy_in(sb, repo: Path, ticket: str) -> tuple[str, bool]:
    bundle = repo.parent / "all.bundle"
    git(repo, "bundle", "create", "-q", str(bundle), "--all")
    exists = bool(git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{gh.branch(ticket)}", check=False))
    return sandbox.copy_repo_in(sb, bundle, ticket, exists)


def do_triage(ticket: str, repo: Path) -> str:
    got = lock_then_reread(ticket, Action.TRIAGE, repo)
    if got in (None, "moved"):
        return "busy" if got is None else "moved"
    sb, r, f, pr, problems = got
    t = r.ticket
    failure = t.label in FAILURE_LABELS or f.pr_failed()
    rounds = t.failed_rounds() + (1 if failure else 0)
    tags = ("round",) if failure else ()
    if t.label in FAILURE_LABELS:
        problems = problems + [f"the last round ended with '{t.label}'"]
    try:
        copy_in(sb, repo, ticket)
        pr_info = None
        if pr:
            files = [x["filename"] for x in gh.api("GET", f"/pulls/{pr['number']}/files")]
            pr_info = {"number": pr["number"], "branch": pr["head"]["ref"], "files": files}
        tri_raw = sandbox.claude(sb, triage_message(r.raw, r.comments, pr_info, problems, max(rounds, 1)),
                                 schema=schema_arg(TRIAGE_SCHEMA))["structured_output"]
        triage = Verdict(V[tri_raw["decision"].upper()], tuple(tri_raw.get("refused_parts", [])),
                         tuple(tri_raw.get("reasons", [])))
        rules = "\n\n".join(f"{p}:\n" + sandbox.read_file(sb, f"repo/{p}")
                            for p in ("CONTRIBUTING.md", "docs/data.md", ".github/CODEOWNERS"))
        try:
            g = sandbox.claude(sb, guard_message(r.raw, r.comments, rules), schema=schema_arg(GUARD_SCHEMA),
                               model=sandbox.GUARD_MODEL, max_turns=4)["structured_output"]
            guard = Verdict(V[g["decision"].upper()], (), tuple(g.get("reasons", [])))
        except Exception as e:                      # AI check unavailable -> decide() fails closed
            log(ticket, f"AI check failed: {e}")
            guard = None
        rule = rule_floor(t.text, t.replies())
        v = decide(rule, guard, triage, failed_rounds=rounds, approved=t.approved)
        if not sandbox.alive(sb):
            return "lost"
        log(ticket, f"decision {v.decision.name} (rule/guard/ai -> code)")
        factory_write(r, label=LABEL_OF[v.decision], comment=decision_comment(v, tri_raw, rule, guard, triage, rounds, failure),
                      tags=tags)
    except Exception as e:
        log(ticket, "triage failed:\n" + traceback.format_exc())
        if sandbox.alive(sb):
            factory_write(r, label="error", comment=f"**Factory error during triage:** {str(e)[:500]}\n\n"
                          "Reply on this ticket to retry.", tags=tags)
    finally:
        sb.terminate()
    return "ok"


def last_decision(r: linear.Read) -> str:
    texts = [c["body"] for c in r.comments if c["who"] == "factory" and "Factory decision" in c["body"]]
    return texts[-1] if texts else "build"


def do_build(ticket: str, repo: Path) -> str:
    got = lock_then_reread(ticket, Action.BUILD, repo)
    if got in (None, "moved"):
        return "busy" if got is None else "moved"
    sb, r, f, pr, problems = got
    try:
        base, conflict = copy_in(sb, repo, ticket)
        res = sandbox.claude(sb, build_message(r.raw, r.comments, last_decision(r), problems, conflict), edit=True)
        log(ticket, f"build: {res.get('num_turns')} turns, ${res.get('total_cost_usd', 0):.2f}")
        out, files = sandbox.take_work_out(sb, base, repo.parent / "out.bundle")
        if not sandbox.alive(sb):
            return "lost"
        if out is None:
            factory_write(r, label="error", comment="**Factory error:** the build produced no change. "
                          "Reply on this ticket to retry.")
            return "ok"
        if not factory_write(r, label="pr-open", comment="Pushing the change and opening a pull request.\n\n"
                             "Files: " + ", ".join(f"`{x}`" for x in files)):
            return "moved"
        if not sandbox.alive(sb):
            return "lost"
        b = gh.branch(ticket)
        git(repo, "fetch", "-q", str(out), f"HEAD:refs/heads/{b}")
        p = subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", f"refs/heads/{b}:refs/heads/{b}"],
                           capture_output=True, text=True)
        if p.returncode:
            msg = p.stderr.replace(gh.token(), "***")
            log(ticket, "push rejected: " + msg)
            r2 = linear.read(ticket)
            factory_write(r2, label="push-rejected", comment=f"**GitHub rejected the push:**\n```\n{msg[-600:]}\n```")
            return "ok"
        prn = gh.open_pr(ticket, f"{ticket}: {r.title}",
                         f"Linear: {r.url}\n\n{last_decision(r)}\n\n---\nOpened by ticket-factory. "
                         "CI and review run on this PR; the factory lands it into `factory_pre_merge` when they pass.")
        log(ticket, f"pushed {b}, PR #{prn['number']}")
    except Exception as e:
        log(ticket, "build failed:\n" + traceback.format_exc())
        if sandbox.alive(sb):
            factory_write(linear.read(ticket), label="error",
                          comment=f"**Factory error during build:** {str(e)[:500]}\n\nReply on this ticket to retry.")
    finally:
        sb.terminate()
    return "ok"


# ------------------------------------------------------------------ the loop

def run_ticket(ticket: str) -> None:
    gh.ensure_pre_merge()
    repo = fresh_clone()
    waited = 0
    try:
        for _ in range(30):
            fetch(repo)
            r = linear.read(ticket)
            f, _, _ = facts(ticket, repo)
            act = reconcile(r.ticket, f)
            log(ticket, f"label={r.ticket.label} facts={f} -> {act.value}")
            if act == Action.NOOP:
                return
            if act == Action.TRIAGE:
                res = do_triage(ticket, repo)
            elif act == Action.BUILD:
                res = do_build(ticket, repo)
            elif act == Action.STOP:
                sandbox.stop(ticket)
                res = "ok"
            else:
                res = serial.remote(ticket, act.value)
            if res == "busy":
                if waited >= WAIT_MAX:
                    log(ticket, "lock still busy, giving up (the holder re-checks)")
                    return
                time.sleep(WAIT_STEP)
                waited += WAIT_STEP
            elif res == "paused":
                return
    finally:
        shutil.rmtree(repo.parent, ignore_errors=True)


@app.function(image=worker_image, secrets=SECRETS, timeout=60 * 60)
def work(ticket: str) -> None:
    run_ticket(ticket)


# ------------------------------------------------------------------ one at a time: land / revert / close

def release_body(repo: Path) -> str:
    subjects = git(repo, "log", "--format=%s", f"{gh.MAIN}..{gh.PRE_MERGE}").splitlines()
    landed = [s for s in subjects if " land (squash)" in s and not s.startswith("Revert")]
    reverted = {s.split('"')[1] for s in subjects if s.startswith('Revert "')}
    items = [s for s in landed if s not in reverted]
    return ("Tickets landed in `factory_pre_merge` since the last release:\n\n"
            + "\n".join(f"- {s}" for s in reversed(items)) + "\n\nA person merges this PR with a merge commit.")


def close_outcome(released: bool, rejected: bool = False, refused: bool = False, reverted: bool = False) -> dict:
    """How a ticket is closed: released to main -> label released, Done; otherwise Canceled, saying why."""
    if released:
        return {"label": "released", "comment": "Released to `main`. Closing.", "state_type": "completed"}
    if rejected:
        why = "**Rejected by a person.**"
    elif refused:
        why = "**Refused** (see the decision above)."
    else:
        why = "Closing this ticket."
    done = (" Its change was reverted from `factory_pre_merge`." if reverted
            else " Nothing was built." if rejected or refused else "")
    return {"comment": f"{why}{done}" + (" Closing." if rejected or refused else ""), "state_type": "canceled"}


@app.function(image=worker_image, secrets=SECRETS, timeout=20 * 60, max_containers=1)
def serial(ticket: str, action: str) -> str:
    act = Action(action)
    repo = fresh_clone()
    try:
        gh.ensure_pre_merge()
        fetch(repo)
        r = linear.read(ticket)
        f, pr, _ = facts(ticket, repo)
        if reconcile(r.ticket, f) != act:
            return "moved"
        log(ticket, f"serial {act.value}")
        if act == Action.LAND:
            if not f.in_pre_merge:
                if not sync_main(repo, r):
                    return "paused"
                try:
                    sha = gh.squash_merge(pr["number"], pr["head"]["sha"], ticket)
                except gh.GitHubError as e:
                    if e.status in (405, 409):     # not mergeable (conflict) or head moved
                        log(ticket, f"land refused: {e}")
                        gh.close_pr(pr["number"], "Could not land into `factory_pre_merge` (conflict). "
                                    "The factory will rebuild on top of it.")
                        factory_write(r, label="conflict", comment="**Landing hit a conflict** with "
                                      "`factory_pre_merge`; rebuilding on top of it.")
                        return "ok"
                    raise
                fetch(repo)
                log(ticket, f"landed as {sha[:7]}")
            factory_write(r, label="landed", comment="Landed in `factory_pre_merge`. It ships when a person "
                          "merges the release PR.")
            gh.ensure_release_pr(release_body(repo))
        elif act == Action.REVERT:
            revert(repo, ticket)
            factory_write(r, label="reverted", comment="CI went red on `factory_pre_merge` after this landed, "
                          "so it was reverted. The factory will look at it again.")
            gh.ensure_release_pr(release_body(repo))
        elif act == Action.CLOSE:
            if f.in_pre_merge and not f.released:
                revert(repo, ticket)
            if pr:
                gh.close_pr(pr["number"], "Ticket closed on Linear.")
            sandbox.stop(ticket)
            factory_write(r, **close_outcome(f.released, rejected=r.ticket.rejected,
                                             refused=r.ticket.label == "refuse",
                                             reverted=f.in_pre_merge and not f.released))
        return "ok"
    finally:
        shutil.rmtree(repo.parent, ignore_errors=True)


def worktree(repo: Path) -> Path:
    wt = repo.parent / "wt"
    if not wt.exists():
        subprocess.run(["git", "clone", "-q", str(repo), str(wt)], check=True, capture_output=True)
        git(wt, "remote", "set-url", "origin", gh.clone_url())
        git(wt, "config", "user.name", "factory")
        git(wt, "config", "user.email", "factory@users.noreply.github.com")
    git(wt, "fetch", "-q", "origin")
    git(wt, "checkout", "-q", "-B", gh.PRE_MERGE, f"origin/{gh.PRE_MERGE}")
    return wt


def sync_main(repo: Path, r: linear.Read) -> bool:
    """Merge main into factory_pre_merge. A conflict escalates and pauses landing."""
    if subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", gh.MAIN, gh.PRE_MERGE]).returncode == 0:
        return True
    wt = worktree(repo)
    if subprocess.run(["git", "-C", str(wt), "merge", "-q", "--no-edit", f"origin/{gh.MAIN}"],
                      capture_output=True).returncode:
        git(wt, "merge", "--abort", check=False)
        linear.write(r, comment="**Landing paused:** `main` conflicts with `factory_pre_merge`. "
                     "The Eng lead needs to merge `main` into `factory_pre_merge` by hand.")
        return False
    git(wt, "push", "-q", "origin", f"{gh.PRE_MERGE}:{gh.PRE_MERGE}")
    fetch(repo)
    return True


def revert(repo: Path, ticket: str) -> None:
    sha = landed_commit(repo, ticket)
    if not sha:
        return
    wt = worktree(repo)
    git(wt, "revert", "--no-edit", sha)
    git(wt, "push", "-q", "origin", f"{gh.PRE_MERGE}:{gh.PRE_MERGE}")
    fetch(repo)


# ------------------------------------------------------------------ webhooks

def _valid(secret: str, body: bytes, sig: str, prefix: str = "") -> bool:
    want = prefix + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return bool(secret) and hmac.compare_digest(want, sig or "")


def tickets_for(event: str, payload: dict) -> list[str]:
    """Which tickets a GitHub event is about. Repo-level events wake every PR'd or landed ticket."""
    ref = (payload.get("pull_request") or {}).get("head", {}).get("ref") \
        or (payload.get("workflow_run") or {}).get("head_branch") \
        or (payload.get("check_suite") or {}).get("head_branch") or ""
    if ref.startswith("factory/"):
        return [ref.split("/", 1)[1]]
    if ref == gh.PRE_MERGE or (event == "push" and payload.get("ref") == f"refs/heads/{gh.MAIN}"):
        return linear.issues_with_label(TEAM, "landed") + linear.issues_with_label(TEAM, "pr-open")
    return []


@app.function(image=worker_image, secrets=SECRETS + [modal.Secret.from_name("factory-webhooks")])
@modal.fastapi_endpoint(method="POST")
async def webhook(request: Request):
    from fastapi import HTTPException
    body = await request.body()
    h = request.headers
    if "linear-signature" in h:
        if not _valid(os.environ.get("LINEAR_WEBHOOK_SECRET", ""), body, h["linear-signature"]):
            raise HTTPException(401, "bad signature")
        p = json.loads(body)
        data = p.get("data") or {}
        ident = data.get("identifier") if p.get("type") == "Issue" else None
        if not ident and data.get("issueId"):
            ident = linear.gql("query($id: String!) { issue(id: $id) { identifier } }",
                               {"id": data["issueId"]})["issue"]["identifier"]
        tickets = [ident] if ident else []
    elif "x-github-event" in h:
        if not _valid(os.environ.get("GITHUB_WEBHOOK_SECRET", ""), body, h.get("x-hub-signature-256", ""),
                      "sha256="):
            raise HTTPException(401, "bad signature")
        tickets = tickets_for(h["x-github-event"], json.loads(body))
    else:
        raise HTTPException(400, "unknown sender")
    tickets = sorted({t for t in tickets if t and t.startswith(f"{TEAM}-")})
    for t in tickets:
        work.spawn(t)
    return {"spawned": tickets}
