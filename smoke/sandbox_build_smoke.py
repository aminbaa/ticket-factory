"""Smoke-test one build in a real Modal sandbox. Pushes nothing. Costs well under $1.

    uv run --with modal python smoke/sandbox_build_smoke.py

What this machine does is what the Worker will do:
1. Clone the target repo with the GitHub token, pack it as a git bundle.
2. Start a sandbox (Claude key only, no GitHub token), copy the bundle in,
   clone it as a non-root user, install the project.
3. Run headless Claude Code on a real ticket (AMI-8, the split cent).
4. Commit whatever Claude left uncommitted, read the patch out against the
   recorded base commit, run the starter's CI checks inside the sandbox.
5. Apply the patch to the Worker's own clone (no push).
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
from pathlib import Path

import modal

REPO = "aminbaa/software-factory"
TICKET = """Ticket AMI-8: Three-way split loses a cent

Reported by: Hannah Weiss (Finance)

I split a 100.00 USD team dinner across three people and the shares came back as 33.33 each.
That adds up to 99.99 and the ledger is a cent short.

Expected: the shares always add up to the expense amount. Any leftover cents should go to the
first people in the list, one cent each."""
BUILD_MESSAGE = f"""{TICKET}

Build this ticket. Follow docs/ and CONTRIBUTING.md. Add or update tests.
Do not touch .github/. Run `uv run pytest`, `uv run ruff check .` and
`uv run ruff format --check .` until they pass. Commit your work on the current branch.
Do not push: the factory does that."""

image = (
    modal.Image.from_registry("node:22-bookworm-slim")
    .apt_install("git", "ca-certificates", "curl")
    .run_commands(
        "npm install -g @anthropic-ai/claude-code@2.1.332",
        "curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh",
        "useradd -m -s /bin/bash claude",
        "su claude -c 'git config --global user.name factory && git config --global user.email factory@example.com'",
    )
)


def env_value(name: str) -> str:
    for line in Path(".env").read_text().splitlines():
        if line.startswith(name + "="):
            return line.split("=", 1)[1]
    raise SystemExit(f"{name} missing from .env")


def run(sb, cmd: str, *, user=True, secrets=None, timeout=600):
    argv = ["runuser", "-u", "claude", "--", "bash", "-lc", cmd] if user else ["bash", "-lc", cmd]
    p = sb.exec(*argv, secrets=secrets or [], timeout=timeout, workdir="/home/claude")
    out, err = p.stdout.read(), p.stderr.read()
    p.wait()
    return p.returncode, out, err


def main() -> None:
    results: dict[str, object] = {}
    work = Path(tempfile.mkdtemp(prefix="worker-"))
    url = f"https://x-access-token:{env_value('GITHUB_TOKEN')}@github.com/{REPO}.git"
    subprocess.run(["git", "clone", "-q", url, str(work / "repo")], check=True)
    repo = work / "repo"
    subprocess.run(["git", "-C", str(repo), "remote", "set-url", "origin", f"https://github.com/{REPO}.git"], check=True)
    base = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    subprocess.run(["git", "-C", str(repo), "bundle", "create", "-q", str(work / "repo.bundle"), "--all"], check=True)

    app = modal.App.lookup("factory-smoke", create_if_missing=True)
    sb = modal.Sandbox.create("sleep", "1800", app=app, image=image, name="smoke-AMI-8", timeout=1800)
    t0 = time.time()
    try:
        sb.filesystem.copy_from_local(str(work / "repo.bundle"), "/tmp/repo.bundle")
        code, out, err = run(sb, "chmod 644 /tmp/repo.bundle", user=False)
        code, out, err = run(sb, "git clone -q /tmp/repo.bundle repo && cd repo && "
                                 "git checkout -qb factory/AMI-8 && uv sync -q && git log --oneline | wc -l")
        results["repo copied in, history readable"] = code == 0 and int(out.strip() or 0) >= 1
        code, out, _ = run(sb, "env | grep -c GITHUB_TOKEN || true; cd repo && git remote -v")
        results["no GitHub token inside"] = out.splitlines()[0].strip() == "0" and "github.com" not in out
        print("setup", round(time.time() - t0), "s |", err.strip()[-300:])

        anthropic = modal.Secret.from_name("factory-anthropic")
        prompt_file = "/home/claude/build-message.txt"
        sb.filesystem.write_bytes(BUILD_MESSAGE.encode(), prompt_file)
        run(sb, f"chmod 644 {prompt_file}", user=False)
        t1 = time.time()
        code, out, err = run(
            sb,
            f"cd repo && claude -p \"$(cat {prompt_file})\" --model claude-sonnet-5-5 "
            "--permission-mode acceptEdits --allowedTools 'Bash(uv run *)' 'Bash(git *)' "
            "--max-turns 40 --output-format json < /dev/null > /tmp/claude-out.json 2>/tmp/claude-err.txt; echo $?",
            secrets=[anthropic], timeout=1500,
        )
        results["claude -p exit code 0 as non-root"] = out.strip().endswith("0")
        print("claude", round(time.time() - t1), "s | exit", out.strip(), "|", run(sb, "tail -c 400 /tmp/claude-err.txt")[1])
        _, meta, _ = run(sb, "node -e \"const d=require('/tmp/claude-out.json');console.log(d.is_error,d.num_turns,d.total_cost_usd)\"")
        print("claude is_error / turns / cost:", meta.strip())

        # Worker: commit leftovers, run CI checks, read the patch out against the base
        run(sb, "cd repo && git add -A && (git diff --cached --quiet || git commit -qm 'AMI-8: uncommitted changes')")
        code, out, _ = run(sb, "cd repo && uv run pytest -q 2>&1 | tail -2 && uv run ruff check . && uv run ruff format --check .")
        results["starter CI checks pass in sandbox"] = code == 0
        print("CI in sandbox:", out.strip()[-300:])
        code, patch, _ = run(sb, f"cd repo && git format-patch --stdout {base}..HEAD")
        results["patch read out"] = code == 0 and "diff --git" in patch
        touched = sorted({ln.split(" b/")[-1] for ln in patch.splitlines() if ln.startswith("diff --git")})
        print("files changed:", touched)
        results["no .github/ change"] = not any(f.startswith(".github/") for f in touched)
    finally:
        sb.terminate()

    # Worker applies the patch to its own clone (it would push from here)
    p = subprocess.run(["git", "-C", str(repo), "checkout", "-qb", "factory/AMI-8"], check=True)
    p = subprocess.run(["git", "-C", str(repo), "am", "-q", "--3way"], input=patch, text=True, capture_output=True)
    results["patch applies in the Worker's clone"] = p.returncode == 0
    print(subprocess.run(["git", "-C", str(repo), "diff", "--stat", base], capture_output=True, text=True).stdout)
    (Path(__file__).parent / "last-AMI-8.patch").write_text(patch)

    print()
    for k, v in results.items():
        print(f"{'PASS' if v else 'FAIL'}  {k}")


if __name__ == "__main__":
    main()
