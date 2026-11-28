"""Git operations the factory runs (in factory code, never in the sandbox).

All functions are safe to repeat. They shell out to real git so the tests
exercise real merge behaviour against a local bare "origin".
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from factory.core import Change

PRE_MERGE = "factory_pre_merge"
MAIN = "main"


class GitError(RuntimeError):
    pass


class Conflict(GitError):
    pass


def git(repo: Path, *args: str, check: bool = True) -> str:
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and p.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {p.stderr.strip() or p.stdout.strip()}")
    return p.stdout.strip()


def _ident(repo: Path) -> None:
    git(repo, "config", "user.email", "factory@example.invalid")
    git(repo, "config", "user.name", "factory")


def branch_of(ticket: str) -> str:
    return f"factory/{ticket}"


def ensure_repo(origin: str, workspace: Path) -> Path:
    """Clone if the disk is empty, otherwise fetch."""
    if not (workspace / ".git").exists():
        workspace.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "-q", origin, str(workspace)], check=True, capture_output=True)
        _ident(workspace)
    git(workspace, "fetch", "-q", "--prune", "origin")
    return workspace


def ensure_branch(workspace: Path, ticket: str) -> str:
    """Check out factory/<ticket>: reuse the remote branch, else start from pre_merge."""
    b = branch_of(ticket)
    local = git(workspace, "branch", "--list", b)
    remote = git(workspace, "branch", "-r", "--list", f"origin/{b}")
    if local:
        git(workspace, "checkout", "-q", b)
        if remote:
            git(workspace, "merge", "-q", "--ff-only", f"origin/{b}", check=False)
    elif remote:
        git(workspace, "checkout", "-q", "-b", b, f"origin/{b}")
    else:
        git(workspace, "checkout", "-q", "-b", b, f"origin/{PRE_MERGE}")
    return b


def merge_base_in(workspace: Path) -> None:
    """Bring origin/factory_pre_merge into the ticket branch (merge, no rebase)."""
    out = subprocess.run(
        ["git", "-C", str(workspace), "merge", "-q", "--no-edit", f"origin/{PRE_MERGE}"],
        capture_output=True, text=True,
    )
    if out.returncode != 0:
        files = git(workspace, "diff", "--name-only", "--diff-filter=U", check=False)
        git(workspace, "merge", "--abort", check=False)
        raise Conflict(f"conflict merging {PRE_MERGE}: {files}")


def changes_vs_base(workspace: Path) -> list[Change]:
    out = git(workspace, "diff", "--name-status", f"origin/{PRE_MERGE}...HEAD")
    changes = []
    for line in out.splitlines():
        status, path = line.split("\t")[0][0], line.split("\t")[-1]
        changes.append(Change(path, status))
    return changes


def commit_all(workspace: Path, message: str) -> bool:
    git(workspace, "add", "-A")
    if not git(workspace, "status", "--porcelain"):
        return False
    git(workspace, "commit", "-q", "-m", message)
    return True


def push_branch(workspace: Path, ticket: str) -> None:
    """Plain push: never --force. Repeating it is a no-op."""
    git(workspace, "push", "-q", "origin", f"HEAD:refs/heads/{branch_of(ticket)}")


# --------------------------------------------------------------------------
# Merge queue and release (run in a factory-owned clone).
# --------------------------------------------------------------------------

def land(queue_clone: Path, ticket: str) -> str:
    """Squash one ticket branch onto factory_pre_merge as a single commit."""
    git(queue_clone, "fetch", "-q", "origin")
    git(queue_clone, "checkout", "-q", "-B", PRE_MERGE, f"origin/{PRE_MERGE}")
    p = subprocess.run(
        ["git", "-C", str(queue_clone), "merge", "--squash", f"origin/{branch_of(ticket)}"],
        capture_output=True, text=True,
    )
    if p.returncode != 0:
        files = git(queue_clone, "diff", "--name-only", "--diff-filter=U", check=False)
        git(queue_clone, "reset", "-q", "--hard", f"origin/{PRE_MERGE}")
        raise Conflict(f"conflict landing {ticket}: {files}")
    if not git(queue_clone, "status", "--porcelain"):
        return git(queue_clone, "rev-parse", "HEAD")  # already landed: no-op
    git(queue_clone, "commit", "-q", "-m", f"{ticket}: land (squash)")
    git(queue_clone, "push", "-q", "origin", f"{PRE_MERGE}:{PRE_MERGE}")
    return git(queue_clone, "rev-parse", "HEAD")


def revert_ticket(queue_clone: Path, ticket: str) -> str | None:
    git(queue_clone, "fetch", "-q", "origin")
    git(queue_clone, "checkout", "-q", "-B", PRE_MERGE, f"origin/{PRE_MERGE}")
    sha = git(queue_clone, "log", "--format=%H", "-1", f"--grep=^{ticket}: land", PRE_MERGE)
    if not sha:
        return None
    git(queue_clone, "revert", "--no-edit", sha)
    git(queue_clone, "push", "-q", "origin", f"{PRE_MERGE}:{PRE_MERGE}")
    return git(queue_clone, "rev-parse", "HEAD")


def sync_with_main(queue_clone: Path) -> None:
    """Keep factory_pre_merge containing main (merge main in; ff when possible)."""
    git(queue_clone, "fetch", "-q", "origin")
    git(queue_clone, "checkout", "-q", "-B", PRE_MERGE, f"origin/{PRE_MERGE}")
    p = subprocess.run(
        ["git", "-C", str(queue_clone), "merge", "-q", "--no-edit", f"origin/{MAIN}"],
        capture_output=True, text=True,
    )
    if p.returncode != 0:
        git(queue_clone, "merge", "--abort", check=False)
        raise Conflict("main conflicts with factory_pre_merge")
    git(queue_clone, "push", "-q", "origin", f"{PRE_MERGE}:{PRE_MERGE}")


def release(human_clone: Path) -> None:
    """What the human's 'merge' button does: merge commit pre_merge -> main."""
    git(human_clone, "fetch", "-q", "origin")
    git(human_clone, "checkout", "-q", "-B", MAIN, f"origin/{MAIN}")
    git(human_clone, "merge", "-q", "--no-ff", "--no-edit", f"origin/{PRE_MERGE}")
    git(human_clone, "push", "-q", "origin", f"{MAIN}:{MAIN}")


def is_ancestor(repo: Path, a: str, b: str) -> bool:
    return subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", a, b]).returncode == 0


# --------------------------------------------------------------------------
# No shared disk: the sandbox works on its own copy; the Worker takes the
# result out as a patch and pushes it from its own clone.
# --------------------------------------------------------------------------

def export_patch(sandbox_copy: Path) -> str:
    """Inside the sandbox: Claude's commits on top of the branch, as an mbox patch."""
    base = git(sandbox_copy, "merge-base", "HEAD", f"origin/{PRE_MERGE}")
    return git(sandbox_copy, "format-patch", "--stdout", f"{base}..HEAD")


def apply_patch(workspace: Path, patch: str) -> None:
    """In the Worker: apply the sandbox's patch to the ticket branch, keeping authorship."""
    if not patch.strip():
        return
    p = subprocess.run(["git", "-C", str(workspace), "am", "-q", "--3way"],
                       input=patch + "\n", capture_output=True, text=True)
    if p.returncode != 0:
        git(workspace, "am", "--abort", check=False)
        raise Conflict(f"patch does not apply: {p.stderr.strip()}")
