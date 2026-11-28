"""GitHub REST calls the Worker needs, with its fine-grained token (no Workflows permission).

Every call names the target repository explicitly, so a PR can never be opened anywhere else.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

REPO = os.environ.get("FACTORY_REPO", "aminbaa/software-factory")
OWNER = REPO.split("/")[0]
PRE_MERGE = "factory_pre_merge"
MAIN = "main"


def token() -> str:
    if os.environ.get("GITHUB_TOKEN"):
        return os.environ["GITHUB_TOKEN"]
    from pathlib import Path
    for line in Path(".env").read_text().splitlines():
        if line.startswith("GITHUB_TOKEN="):
            return line.split("=", 1)[1]
    raise SystemExit("GITHUB_TOKEN not set")


class GitHubError(RuntimeError):
    def __init__(self, status: int, body: str):
        super().__init__(f"GitHub {status}: {body[:300]}")
        self.status = status


def api(method: str, path: str, body: dict | None = None) -> dict | list:
    req = urllib.request.Request(
        f"https://api.github.com/repos/{REPO}{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token()}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raise GitHubError(e.code, e.read().decode(errors="replace")) from None


def clone_url() -> str:
    return f"https://x-access-token:{token()}@github.com/{REPO}.git"


def branch(ticket: str) -> str:
    return f"factory/{ticket}"


def pr_for(ticket: str, state: str = "open") -> dict | None:
    prs = api("GET", f"/pulls?head={OWNER}:{branch(ticket)}&base={PRE_MERGE}&state={state}&per_page=10")
    return prs[0] if prs else None


def ci_state(sha: str) -> tuple[str | None, list[str]]:
    """CI on a commit: (None while running or not started | 'pass' | 'fail', failed job/step names)."""
    runs = api("GET", f"/actions/runs?head_sha={sha}&per_page=20")["workflow_runs"]
    if not runs:
        return None, []
    if any(r["status"] != "completed" for r in runs):
        return None, []
    bad = [r for r in runs if r["conclusion"] not in ("success", "skipped", "neutral")]
    if not bad:
        return "pass", []
    problems = []
    for r in bad:
        for job in api("GET", f"/actions/runs/{r['id']}/jobs")["jobs"]:
            failed = [s["name"] for s in job.get("steps", []) if s.get("conclusion") == "failure"]
            problems.append(f"CI {r['name']} / {job['name']} failed at: {', '.join(failed) or job['conclusion']}")
    return "fail", problems


def review_state(number: int, head_sha: str) -> tuple[str | None, list[str]]:
    """'changes' if a reviewer's latest review on the current head asks for changes."""
    latest: dict[str, dict] = {}
    for rv in api("GET", f"/pulls/{number}/reviews?per_page=100"):
        if rv["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest[rv["user"]["login"]] = rv
    asks = [rv for rv in latest.values() if rv["state"] == "CHANGES_REQUESTED" and rv["commit_id"] == head_sha]
    return ("changes" if asks else None), [f"review by {rv['user']['login']}: {rv['body'][:500]}" for rv in asks]


def open_pr(ticket: str, title: str, body: str) -> dict:
    existing = pr_for(ticket)
    if existing:
        return existing
    return api("POST", "/pulls", {"title": title, "head": branch(ticket), "base": PRE_MERGE, "body": body})


def squash_merge(number: int, head_sha: str, ticket: str) -> str:
    """Land a PR into factory_pre_merge as one commit, only if its head is still the one CI passed."""
    out = api("PUT", f"/pulls/{number}/merge", {
        "merge_method": "squash", "sha": head_sha,
        "commit_title": f"{ticket}: land (squash) (#{number})",
    })
    return out["sha"]


def close_pr(number: int, comment: str) -> None:
    api("POST", f"/issues/{number}/comments", {"body": comment})
    api("PATCH", f"/pulls/{number}", {"state": "closed"})


def ensure_pre_merge() -> None:
    try:
        api("GET", f"/branches/{PRE_MERGE}")
    except GitHubError as e:
        if e.status != 404:
            raise
        main_sha = api("GET", f"/git/ref/heads/{MAIN}")["object"]["sha"]
        api("POST", "/git/refs", {"ref": f"refs/heads/{PRE_MERGE}", "sha": main_sha})


def release_pr() -> dict | None:
    prs = api("GET", f"/pulls?head={OWNER}:{PRE_MERGE}&base={MAIN}&state=open")
    return prs[0] if prs else None


def ensure_release_pr(body: str) -> dict:
    pr = release_pr()
    if pr:
        if pr.get("body") != body:
            api("PATCH", f"/pulls/{pr['number']}", {"body": body})
        return pr
    return api("POST", "/pulls", {"title": "Release: factory_pre_merge → main", "head": PRE_MERGE,
                                  "base": MAIN, "body": body})
