"""Import the starter's tickets/tickets.csv into a Linear team. Safe to re-run.

    uv run python -m factory.linear_import path/to/tickets.csv [--team KEY]

Reads LINEAR_API_KEY from the environment or ./.env. Skips tickets whose title
already exists in the team, creates missing labels, maps Priority and Status.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import urllib.request
from pathlib import Path

API = "https://api.linear.app/graphql"
PRIORITY = {"urgent": 1, "high": 2, "medium": 3, "low": 4, "none": 0, "": 0}


def api_key() -> str:
    if os.environ.get("LINEAR_API_KEY"):
        return os.environ["LINEAR_API_KEY"]
    env = Path(".env")
    if env.exists():
        for line in env.read_text().splitlines():
            if line.startswith("LINEAR_API_KEY="):
                return line.split("=", 1)[1].strip()
    raise SystemExit("LINEAR_API_KEY not set (environment or .env)")


def gql(query: str, variables: dict | None = None) -> dict:
    req = urllib.request.Request(
        API, data=json.dumps({"query": query, "variables": variables or {}}).encode(),
        headers={"Content-Type": "application/json", "Authorization": api_key()},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        out = json.load(r)
    if out.get("errors"):
        raise RuntimeError(out["errors"])
    return out["data"]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("csv")
    ap.add_argument("--team", help="team key; defaults to the only team")
    a = ap.parse_args()

    teams = gql("{ teams { nodes { id key name } } }")["teams"]["nodes"]
    team = next(t for t in teams if t["key"] == a.team) if a.team else teams[0]
    if not a.team and len(teams) > 1:
        raise SystemExit(f"several teams, pass --team one of {[t['key'] for t in teams]}")
    data = gql("""query($id: String!) { team(id: $id) {
        states { nodes { id name } }
        labels(first: 250) { nodes { id name } }
        issues(first: 250) { nodes { title } } } }""", {"id": team["id"]})["team"]
    states = {s["name"].lower(): s["id"] for s in data["states"]["nodes"]}
    labels = {lb["name"].lower(): lb["id"] for lb in data["labels"]["nodes"]}
    existing = {i["title"] for i in data["issues"]["nodes"]}

    created = skipped = 0
    for row in csv.DictReader(open(a.csv, newline="", encoding="utf-8")):
        title = row["Title"].strip()
        if title in existing:
            skipped += 1
            continue
        label_ids = []
        for name in filter(None, (x.strip() for x in row.get("Labels", "").split(","))):
            if name.lower() not in labels:
                lab = gql("""mutation($t: String!, $n: String!) {
                    issueLabelCreate(input: {teamId: $t, name: $n}) { issueLabel { id } } }""",
                          {"t": team["id"], "n": name})
                labels[name.lower()] = lab["issueLabelCreate"]["issueLabel"]["id"]
            label_ids.append(labels[name.lower()])
        inp = {"teamId": team["id"], "title": title, "description": row.get("Description", ""),
               "priority": PRIORITY.get(row.get("Priority", "").strip().lower(), 0), "labelIds": label_ids}
        state = states.get(row.get("Status", "").strip().lower())
        if state:
            inp["stateId"] = state
        out = gql("""mutation($i: IssueCreateInput!) {
            issueCreate(input: $i) { issue { identifier title } } }""", {"i": inp})
        issue = out["issueCreate"]["issue"]
        print(f"created {issue['identifier']}: {issue['title']}")
        created += 1
    print(f"team {team['key']} ({team['name']}): {created} created, {skipped} already there")


if __name__ == "__main__":
    main()
