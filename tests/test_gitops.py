"""Real git against a local bare origin. No network, no GitHub."""

import subprocess
from pathlib import Path

import pytest

from factory import gitops as g


def sh(*a, cwd=None):
    subprocess.run(a, cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def origin(tmp_path: Path) -> str:
    seed = tmp_path / "seed"
    seed.mkdir()
    sh("git", "init", "-q", "-b", "main", cwd=seed)
    g._ident(seed)
    (seed / "app").mkdir()
    (seed / "app/money.py").write_text("def split(a, n):\n    return a // n\n")
    (seed / "app/users.py").write_text("FIELDS = ['name', 'work_phone']\n")
    (seed / "tests").mkdir()
    (seed / "tests/test_money.py").write_text("def test_split():\n    assert True\n")
    (seed / ".github/workflows").mkdir(parents=True)
    (seed / ".github/workflows/ci.yml").write_text("on: pull_request\n")
    sh("git", "add", "-A", cwd=seed)
    sh("git", "commit", "-q", "-m", "init", cwd=seed)
    sh("git", "branch", g.PRE_MERGE, cwd=seed)
    bare = tmp_path / "origin.git"
    sh("git", "clone", "-q", "--bare", str(seed), str(bare))
    return str(bare)


def work(tmp_path, origin, ticket, edit):
    ws = g.ensure_repo(origin, tmp_path / f"disk-{ticket}" / "workspace")
    g.ensure_branch(ws, ticket)
    edit(ws)
    g.commit_all(ws, f"{ticket}: work")
    g.push_branch(ws, ticket)
    return ws


def queue(tmp_path, origin):
    return g.ensure_repo(origin, tmp_path / "queue")


def head(origin, ref):
    return subprocess.run(["git", "-C", origin, "rev-parse", ref], capture_output=True, text=True).stdout.strip()


def test_ensure_repo_and_branch_are_repeatable(tmp_path, origin):
    ws = g.ensure_repo(origin, tmp_path / "d" / "workspace")
    assert g.ensure_branch(ws, "ENG-1") == "factory/ENG-1"
    (ws / "app/money.py").write_text("x = 1\n")  # uncommitted work survives a re-run
    g.ensure_repo(origin, ws)
    g.ensure_branch(ws, "ENG-1")
    assert (ws / "app/money.py").read_text() == "x = 1\n"


def test_push_twice_is_noop(tmp_path, origin):
    ws = work(tmp_path, origin, "ENG-1", lambda w: (w / "app/money.py").write_text("v2\n"))
    before = head(origin, "factory/ENG-1")
    g.push_branch(ws, "ENG-1")
    assert head(origin, "factory/ENG-1") == before


def test_workflow_edit_is_what_github_would_reject(tmp_path, origin):
    """No pre-push check: GitHub refuses the push (token lacks Workflows). Deleted tests are allowed."""
    from factory.core import github_rejects_push
    ws = g.ensure_repo(origin, tmp_path / "d" / "workspace")
    g.ensure_branch(ws, "ENG-2")
    (ws / "tests/test_money.py").unlink()
    g.commit_all(ws, "remove a test")
    assert not github_rejects_push(g.changes_vs_base(ws))
    (ws / ".github/workflows/ci.yml").write_text("on: []\n")
    g.commit_all(ws, "edit CI")
    assert github_rejects_push(g.changes_vs_base(ws))


def test_land_one_at_a_time_and_conflict(tmp_path, origin):
    work(tmp_path, origin, "ENG-1", lambda w: (w / "app/money.py").write_text("A\n"))
    work(tmp_path, origin, "ENG-2", lambda w: (w / "app/money.py").write_text("B\n"))
    work(tmp_path, origin, "ENG-3", lambda w: (w / "app/users.py").write_text("C\n"))
    q = queue(tmp_path, origin)
    g.land(q, "ENG-1")
    with pytest.raises(g.Conflict):
        g.land(q, "ENG-2")              # same file as ENG-1 -> back to triage
    g.land(q, "ENG-3")                  # unrelated file lands fine
    sha = head(origin, g.PRE_MERGE)
    g.land(q, "ENG-3")                  # landing twice is a no-op
    assert head(origin, g.PRE_MERGE) == sha


def test_release_keeps_branches_in_sync(tmp_path, origin):
    work(tmp_path, origin, "ENG-1", lambda w: (w / "app/users.py").write_text("C\n"))
    q = queue(tmp_path, origin)
    g.land(q, "ENG-1")
    human = g.ensure_repo(origin, tmp_path / "human")
    g.release(human)
    # Right after the release, main has a merge commit pre_merge lacks...
    assert not g.is_ancestor(Path(origin), "main", g.PRE_MERGE)
    g.sync_with_main(q)
    # ...and the sync restores "main is contained in pre_merge".
    assert g.is_ancestor(Path(origin), "main", g.PRE_MERGE)


def test_hotfix_on_main_flows_into_pre_merge(tmp_path, origin):
    human = g.ensure_repo(origin, tmp_path / "human")
    g.git(human, "checkout", "-q", "main")
    (human / "app/users.py").write_text("HOTFIX\n")
    g.commit_all(human, "hotfix")
    g.git(human, "push", "-q", "origin", "main")
    q = queue(tmp_path, origin)
    g.sync_with_main(q)
    assert g.is_ancestor(Path(origin), "main", g.PRE_MERGE)


def test_revert_then_reland_simple(tmp_path, origin):
    work(tmp_path, origin, "ENG-1", lambda w: (w / "app/users.py").write_text("C\n"))
    q = queue(tmp_path, origin)
    g.land(q, "ENG-1")
    g.revert_ticket(q, "ENG-1")
    g.land(q, "ENG-1")                  # re-land the same branch after a revert
    g.git(q, "fetch", "-q", "origin")
    assert g.git(q, "show", f"origin/{g.PRE_MERGE}:app/users.py") == "C"


@pytest.mark.xfail(strict=True, reason="DESIGN GAP (conditional): if a landed ticket is rebuilt before its revert, re-landing drops the original change")
def test_revert_then_reland_after_branch_merged_pre_merge(tmp_path, origin):
    """The classic 'revert of a merged change' trap.

    ENG-1 lands, its branch then merges pre_merge in (merge_base_in, as the
    design says to do before every build), the landing is reverted, and the
    same branch is landed again with an extra fix.
    """
    ws = work(tmp_path, origin, "ENG-1", lambda w: (w / "app/users.py").write_text("C\n"))
    q = queue(tmp_path, origin)
    g.land(q, "ENG-1")
    g.git(ws, "fetch", "-q", "origin")
    g.merge_base_in(ws)                 # branch now contains the squash commit
    g.revert_ticket(q, "ENG-1")         # e.g. CI red on pre_merge
    g.git(ws, "fetch", "-q", "origin")
    (ws / "app/money.py").write_text("fix\n")
    g.commit_all(ws, "ENG-1: round 2 fix")
    g.push_branch(ws, "ENG-1")
    g.land(q, "ENG-1")
    g.git(q, "fetch", "-q", "origin")
    users = g.git(q, "show", f"origin/{g.PRE_MERGE}:app/users.py")
    assert users == "C", f"ENG-1's original change silently vanished on re-land (users.py={users!r})"


def test_revert_then_reland_in_normal_factory_order(tmp_path, origin):
    """land -> revert -> next round: ensure_branch + merge_base_in -> fix -> push -> land."""
    ws = work(tmp_path, origin, "ENG-1", lambda w: (w / "app/users.py").write_text("C\n"))
    q = queue(tmp_path, origin)
    g.land(q, "ENG-1")
    g.revert_ticket(q, "ENG-1")
    ws = g.ensure_repo(origin, ws)
    g.ensure_branch(ws, "ENG-1")
    g.merge_base_in(ws)                 # pulls in land + revert
    (ws / "app/money.py").write_text("fix\n")
    g.commit_all(ws, "ENG-1: round 2 fix")
    g.push_branch(ws, "ENG-1")
    g.land(q, "ENG-1")
    g.git(q, "fetch", "-q", "origin")
    assert g.git(q, "show", f"origin/{g.PRE_MERGE}:app/money.py") == "fix"
    users = g.git(q, "show", f"origin/{g.PRE_MERGE}:app/users.py")
    assert users == "C", f"normal order also drops the original change (users.py={users!r})"


def test_sandbox_patch_is_pushed_by_the_worker(tmp_path, origin):
    """Sandbox: fresh copy, Claude commits. Worker: applies the patch to its own clone, pushes."""
    sandbox = g.ensure_repo(origin, tmp_path / "sandbox")
    g.ensure_branch(sandbox, "ENG-5")
    (sandbox / "app/money.py").write_text("def split(a, n):\n    return round(a / n)\n")
    g.commit_all(sandbox, "ENG-5: fix split")
    patch = g.export_patch(sandbox)
    assert "ENG-5: fix split" in patch

    worker = g.ensure_repo(origin, tmp_path / "worker")
    g.ensure_branch(worker, "ENG-5")
    g.apply_patch(worker, patch)
    g.push_branch(worker, "ENG-5")
    assert "round(a / n)" in g.git(worker, "show", "origin/factory/ENG-5:app/money.py")
    g.apply_patch(worker, "")           # empty patch: no-op
