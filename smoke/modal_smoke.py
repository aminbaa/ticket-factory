"""Smoke-test the Modal assumptions the design rests on. Costs a few cents.

    ~/.local/share/uv/tools/modal/bin/python smoke/modal_smoke.py

1. A sandbox name is a lock: a second live sandbox with the same name is refused.
2. The name is free again once the sandbox stops.
3. The Worker can read Claude's work out of a running sandbox as a git patch.
"""

import time

import modal

APP = "factory-smoke"
NAME = "smoke-ENG-1"


def run(sb, *cmd):
    p = sb.exec(*cmd)
    out, err = p.stdout.read(), p.stderr.read()
    p.wait()
    return p.returncode, out, err


def main():
    app = modal.App.lookup(APP, create_if_missing=True)
    image = modal.Image.debian_slim().apt_install("git")
    results = {}

    sb1 = modal.Sandbox.create("sleep", "600", app=app, image=image, name=NAME, timeout=600)
    print("sandbox 1 started:", sb1.object_id)
    try:
        # 1. same name while live
        try:
            sb2 = modal.Sandbox.create("sleep", "60", app=app, image=image, name=NAME, timeout=60)
            results["second sandbox with same name refused"] = False
            sb2.terminate()
        except Exception as e:  # expected: AlreadyExistsError
            results["second sandbox with same name refused"] = type(e).__name__
        # 3. git work inside, patch read out
        script = (
            "set -e; mkdir -p /w && cd /w && git init -q -b main && "
            "git config user.email c@x && git config user.name claude && "
            "echo 'def split(a, n): return a // n' > money.py && git add -A && git commit -qm base && "
            "git checkout -qb factory/ENG-1 && echo 'def split(a, n): return round(a / n)' > money.py && "
            "git commit -qam 'ENG-1: fix split' && git format-patch --stdout main..HEAD"
        )
        code, out, err = run(sb1, "bash", "-c", script)
        results["patch read out via exec stdout"] = code == 0 and "ENG-1: fix split" in out
        print("patch bytes:", len(out), "| stderr:", err.strip()[:200])
        # git history is there for Claude to read
        code, out, _ = run(sb1, "bash", "-c", "cd /w && git log --oneline | wc -l")
        results["git history readable inside"] = code == 0 and out.strip() == "2"
    finally:
        sb1.terminate()
        sb1.wait(raise_on_termination=False)
    # 2. name free again after stop
    time.sleep(2)
    try:
        sb3 = modal.Sandbox.create("sleep", "30", app=app, image=image, name=NAME, timeout=30)
        results["name free again after terminate"] = True
        sb3.terminate()
    except Exception as e:
        results["name free again after terminate"] = f"no: {type(e).__name__}: {e}"

    print()
    for k, v in results.items():
        print(f"{'PASS' if v else 'FAIL'}  {k}: {v}")


if __name__ == "__main__":
    main()
