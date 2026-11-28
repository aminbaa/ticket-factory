"""The ticket's sandbox: the only place AI-written code runs. It holds a capped Claude key only.

The sandbox name `ticket-<ID>` is the lock: Modal refuses a second live sandbox with the
same name, so one Claude run per ticket. Nothing is kept between runs: the Worker copies
the repo in as a git bundle and takes Claude's commits out as a git bundle.
"""

from __future__ import annotations

import json
import os
import shlex
import time
from pathlib import Path

import modal

APP = os.environ.get("FACTORY_APP", "ticket-factory")
MODEL = os.environ.get("FACTORY_MODEL", "claude-sonnet-5-5")
GUARD_MODEL = os.environ.get("FACTORY_GUARD_MODEL", "claude-haiku-5-5")
TIMEOUT = 45 * 60
HOME = "/home/claude"

image = (
    modal.Image.from_registry("node:22-bookworm-slim")
    .apt_install("git", "ca-certificates", "curl")
    .run_commands(
        "npm install -g @anthropic-ai/claude-code@2.1.332",
        "curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh",
        "useradd -m -s /bin/bash claude",
        "su claude -c 'git config --global user.name factory && "
        "git config --global user.email factory@users.noreply.github.com'",
    )
)


def name_of(ticket: str) -> str:
    return f"ticket-{ticket}"


def start(ticket: str) -> modal.Sandbox | None:
    """Take the ticket's lock by starting its sandbox. None if another run holds it."""
    try:
        return modal.Sandbox.create("sleep", str(TIMEOUT), app=modal.App.lookup(APP, create_if_missing=True),
                                    image=image, name=name_of(ticket), timeout=TIMEOUT)
    except modal.exception.AlreadyExistsError:
        return None


def running(ticket: str) -> bool:
    try:
        return modal.Sandbox.from_name(APP, name_of(ticket)).poll() is None
    except modal.exception.NotFoundError:
        return False


def stop(ticket: str) -> None:
    try:
        modal.Sandbox.from_name(APP, name_of(ticket)).terminate()
    except modal.exception.NotFoundError:
        pass


def alive(sb: modal.Sandbox) -> bool:
    """The lease: the run may write only while its own sandbox is still up."""
    return sb.poll() is None


def sh(sb: modal.Sandbox, cmd: str, *, secrets=(), timeout: int = 600, root: bool = False) -> tuple[int, str, str]:
    argv = ["bash", "-lc", cmd] if root else ["runuser", "-u", "claude", "--", "bash", "-lc", cmd]
    p = sb.exec(*argv, secrets=list(secrets), timeout=timeout, workdir=HOME)
    out, err = p.stdout.read(), p.stderr.read()
    p.wait()
    return p.returncode, out, err


def copy_repo_in(sb: modal.Sandbox, bundle: Path, ticket: str, branch_exists: bool) -> tuple[str, bool]:
    """Clone the Worker's bundle; check out the ticket branch. Returns (base commit, merge conflict?)."""
    sb.filesystem.copy_from_local(str(bundle), "/tmp/repo.bundle")
    sh(sb, "chmod 644 /tmp/repo.bundle", root=True)
    b = f"factory/{ticket}"
    start_ref = f"origin/{b}" if branch_exists else "origin/factory_pre_merge"
    code, _, err = sh(sb, f"git clone -q /tmp/repo.bundle repo && cd repo && git checkout -q -B {b} {start_ref}")
    if code:
        raise RuntimeError(f"copy repo in: {err.strip()}")
    _, base, _ = sh(sb, "cd repo && git rev-parse HEAD")
    conflict = False
    if branch_exists:   # bring factory_pre_merge in; Claude resolves a conflict if there is one
        code, _, _ = sh(sb, "cd repo && git merge -q --no-edit origin/factory_pre_merge")
        conflict = code != 0
    sh(sb, "cd repo && uv sync -q", timeout=300)
    return base.strip(), conflict


def claude(sb: modal.Sandbox, message: str, *, schema: str | None = None, model: str = MODEL,
           edit: bool = False, max_turns: int = 60, timeout: int = 30 * 60) -> dict:
    """Headless Claude Code in the repo copy. Returns its JSON result (raises on failure)."""
    path = f"{HOME}/message-{int(time.time() * 1000)}.txt"
    sb.filesystem.write_bytes(message.encode(), path)
    sh(sb, f"chmod 644 {path}", root=True)
    if edit:
        tools = "--permission-mode acceptEdits --allowedTools 'Bash(uv run *)' 'Bash(uv sync*)' 'Bash(git *)'"
    else:
        tools = "--allowedTools Read Grep Glob 'Bash(git log*)' 'Bash(git show*)' --disallowedTools Edit Write"
    cmd = (f"cd repo && claude -p \"$(cat {path})\" --model {model} {tools} --max-turns {max_turns} "
           "--output-format json")
    if schema:
        cmd += f" --json-schema {shlex.quote(schema)}"
    code, out, err = sh(sb, cmd + " < /dev/null", secrets=[modal.Secret.from_name("factory-anthropic")],
                        timeout=timeout)
    try:
        result = json.loads(out.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        raise RuntimeError(f"claude exit {code}, no JSON: {err.strip()[-400:]}") from None
    if code or result.get("is_error"):
        raise RuntimeError(f"claude exit {code}: {str(result.get('result'))[:400]}")
    return result


def read_file(sb: modal.Sandbox, path: str) -> str:
    code, out, _ = sh(sb, f"cat {shlex.quote(path)}")
    return out if code == 0 else ""


def take_work_out(sb: modal.Sandbox, base: str, local: Path) -> tuple[Path | None, list[str]]:
    """Commit leftovers, bundle base..HEAD, copy it out. Returns (bundle or None, changed paths)."""
    sh(sb, "cd repo && git add -A && (git diff --cached --quiet || git commit -qm 'factory: uncommitted changes')")
    _, head, _ = sh(sb, "cd repo && git rev-parse HEAD")
    if head.strip() == base:
        return None, []
    _, files, _ = sh(sb, f"cd repo && git diff --name-only {base} HEAD")
    code, _, err = sh(sb, f"cd repo && git bundle create -q /tmp/out.bundle {base}..HEAD")
    if code:
        raise RuntimeError(f"bundle out: {err.strip()}")
    sb.filesystem.copy_to_local("/tmp/out.bundle", str(local))
    return local, files.split()
