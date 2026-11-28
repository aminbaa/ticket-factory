"""Wake the deployed Worker for one ticket or all of them (what a webhook does).

    uv run python -m factory.kick AMI-8 [AMI-9 ...]
    uv run python -m factory.kick --all
"""

import os
import sys

import modal

from factory.linear_import import gql
from factory.sandbox import APP

TEAM = os.environ.get("FACTORY_TEAM", "AMI")


def main() -> None:
    args = sys.argv[1:]
    if args == ["--all"]:
        nodes = gql("""query($k: String!) { issues(filter: { team: { key: { eq: $k } } }, first: 100) {
            nodes { identifier } } }""", {"k": TEAM})["issues"]["nodes"]
        args = sorted((n["identifier"] for n in nodes), key=lambda s: int(s.split("-")[1]))
    work = modal.Function.from_name(APP, "work")
    for t in args:
        call = work.spawn(t)
        print(f"spawned {t}: {call.object_id}")


if __name__ == "__main__":
    main()
