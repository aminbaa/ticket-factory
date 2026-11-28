"""Linear as the factory's source of truth: label = state, comments = history.

The API key acts as a person, so factory comments are told apart by a marker
line at the end of the body: `ticket-factory · seen:<ms> · round`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

from factory.core import Comment, Ticket
from factory.linear_import import gql

GROUP = "factory"   # label group: Linear allows one label per group, so one state at a time
STATES = ["build", "clarify", "escalate", "refuse", "error", "pr-open", "landed", "released",
          "conflict", "push-rejected", "reverted"]
PERSON_LABELS = ["approved", "rejected"]
MARKER = re.compile(r"`ticket-factory((?: · [^`]+)*)`\s*$")

ISSUE_FIELDS = """
  id identifier title description updatedAt url
  state { type name }
  team { id key }
  labels { nodes { id name parent { name } } }
  comments(first: 100) { nodes { id body createdAt user { name } botActor { name } } }
"""


def _ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


@dataclass
class Read:
    """One read of an issue: the core's view plus what writes need."""

    ticket: Ticket
    issue_id: str
    team_id: str
    updated_at: str
    url: str
    title: str
    description: str
    label_ids: dict[str, str]        # label name -> id, for labels on the issue now
    comments: list[dict]             # for messages to Claude: who, when, body

    @property
    def raw(self) -> dict:
        return {"identifier": self.ticket.id, "title": self.title, "description": self.description}


def read(identifier: str) -> Read:
    i = gql(f"query($id: String!) {{ issue(id: $id) {{ {ISSUE_FIELDS} }} }}", {"id": identifier})["issue"]
    labels = i["labels"]["nodes"]
    state = next((lb["name"] for lb in labels if (lb.get("parent") or {}).get("name") == GROUP), None)
    names = {lb["name"] for lb in labels}
    comments, for_claude = [], []
    for c in sorted(i["comments"]["nodes"], key=lambda c: c["createdAt"]):
        body = c["body"] or ""
        m = MARKER.search(body)
        cid = _ms(c["createdAt"])
        if m:
            tags = tuple(t.strip() for t in m.group(1).split("·") if t.strip())
            comments.append(Comment(cid, "factory", body, tags))
            who = "factory"
        elif c.get("botActor"):
            continue   # integrations (GitHub etc.) are not replies
        else:
            comments.append(Comment(cid, "person", body))
            who = (c.get("user") or {}).get("name") or "person"
        for_claude.append({"who": who, "when": c["createdAt"][:16], "body": MARKER.sub("", body).strip()})
    t = Ticket(
        id=i["identifier"],
        text=f"{i['title']}\n{i['description'] or ''}",
        label=state,
        approved="approved" in names,
        rejected="rejected" in names,
        comments=comments,
        closed=i["state"]["type"] in ("completed", "canceled"),
    )
    return Read(t, i["id"], i["team"]["id"], i["updatedAt"], i["url"], i["title"], i["description"] or "",
                {lb["name"]: lb["id"] for lb in labels}, for_claude)


def updated_at(issue_id: str) -> str:
    return gql("query($id: String!) { issue(id: $id) { updatedAt } }", {"id": issue_id})["issue"]["updatedAt"]


_label_cache: dict[str, dict[str, str]] = {}


def ensure_labels(team_id: str) -> dict[str, str]:
    """Create the factory label group and person labels once; return name -> id."""
    if team_id in _label_cache:
        return _label_cache[team_id]
    nodes = gql("""query($t: String!) { team(id: $t) { labels(first: 250) {
        nodes { id name isGroup parent { name } } } } }""", {"t": team_id})["team"]["labels"]["nodes"]
    group = next((n for n in nodes if n["name"] == GROUP and n["isGroup"]), None)
    if group is None:
        group = gql("""mutation($t: String!, $n: String!) { issueLabelCreate(input: {teamId: $t, name: $n,
            isGroup: true}) { issueLabel { id name } } }""", {"t": team_id, "n": GROUP})["issueLabelCreate"]["issueLabel"]
    have = {n["name"]: n["id"] for n in nodes if (n.get("parent") or {}).get("name") == GROUP}
    for name in STATES:
        if name not in have:
            have[name] = gql("""mutation($t: String!, $n: String!, $p: String!) { issueLabelCreate(input: {
                teamId: $t, name: $n, parentId: $p}) { issueLabel { id } } }""",
                             {"t": team_id, "n": name, "p": group["id"]})["issueLabelCreate"]["issueLabel"]["id"]
    plain = {n["name"]: n["id"] for n in nodes if not n.get("parent") and not n["isGroup"]}
    for name in PERSON_LABELS:
        if name not in plain:
            plain[name] = gql("""mutation($t: String!, $n: String!) { issueLabelCreate(input: {teamId: $t,
                name: $n}) { issueLabel { id } } }""", {"t": team_id, "n": name})["issueLabelCreate"]["issueLabel"]["id"]
        have[name] = plain[name]
    _label_cache[team_id] = have
    return have


def marker(*tags: str) -> str:
    return "`ticket-factory · " + " · ".join(tags) + "`"


def write(r: Read, *, label: str | None = None, drop_approved: bool = False, comment: str | None = None,
          tags: tuple[str, ...] = (), state_type: str | None = None) -> None:
    """Change the factory label (other labels untouched), post a marked comment, maybe close."""
    ids = ensure_labels(r.team_id)
    added, removed = [], []
    if label is not None:
        added.append(ids[label])
        removed += [lid for name, lid in r.label_ids.items() if name in STATES and name != label]
    if drop_approved and "approved" in r.label_ids:
        removed.append(r.label_ids["approved"])
    inp: dict = {}
    if added:
        inp["addedLabelIds"] = added
    if removed:
        inp["removedLabelIds"] = removed
    if state_type:
        states = gql("query($t: String!) { team(id: $t) { states { nodes { id type name } } } }",
                     {"t": r.team_id})["team"]["states"]["nodes"]
        inp["stateId"] = next(s["id"] for s in states if s["type"] == state_type)
    if inp:
        gql("mutation($id: String!, $i: IssueUpdateInput!) { issueUpdate(id: $id, input: $i) { success } }",
            {"id": r.issue_id, "i": inp})
    if comment is not None:
        seen = max((c.id for c in r.ticket.comments), default=0)
        body = f"{comment}\n\n{marker(f'seen:{seen}', *tags)}"
        gql("mutation($i: CommentCreateInput!) { commentCreate(input: $i) { success } }",
            {"i": {"issueId": r.issue_id, "body": body}})


def issues_with_label(team_key: str, label: str) -> list[str]:
    nodes = gql("""query($k: String!, $l: String!) { issues(filter: { team: { key: { eq: $k } },
        labels: { name: { eq: $l } } }, first: 100) { nodes { identifier } } }""",
                {"k": team_key, "l": label})["issues"]["nodes"]
    return [n["identifier"] for n in nodes]
