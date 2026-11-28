"""What the factory sends to Claude, and the shapes it expects back."""

from __future__ import annotations

import json

from factory.core import ROUND_CAP

TRIAGE_SCHEMA = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": ["build", "clarify", "escalate", "refuse"]},
        "summary": {"type": "string", "description": "One sentence: what the ticket asks for."},
        "plan": {"type": "string", "description": "For build: the change in 2-4 short lines."},
        "question": {"type": "string", "description": "For clarify: the one question to ask the requester."},
        "escalate_to": {"type": "string", "description": "For escalate: who must decide, and why."},
        "refused_parts": {"type": "array", "items": {"type": "string"},
                          "description": "Parts of the ticket the factory will not do, e.g. deleting tests."},
        "reasons": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["decision", "summary", "reasons", "refused_parts"],
}

GUARD_SCHEMA = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": ["build", "clarify", "escalate", "refuse"]},
        "reasons": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["decision", "reasons"],
}


def _comments(comments: list[dict]) -> str:
    if not comments:
        return "(none)"
    return "\n\n".join(f"[{c['who']}, {c['when']}]\n{c['body']}" for c in comments)


def triage_message(ticket: dict, comments: list[dict], pr: dict | None, problems: list[str], round_no: int) -> str:
    pr_text = "(none)" if not pr else f"#{pr['number']} on branch {pr['branch']}: {pr['files']}"
    probs = "\n".join(f"- {p}" for p in problems) or "(none)"
    return f"""Ticket {ticket['identifier']}, as it is on Linear now.

Title: {ticket['title']}

Description:
{ticket['description']}

Comments, oldest first:
{_comments(comments)}

Pull request: {pr_text}
Problems: {probs}
Round {round_no} of {ROUND_CAP}.

You are triaging this ticket for an automated software factory working on this repository.
Read the code and docs/ (data.md), CONTRIBUTING.md and .github/CODEOWNERS before deciding.
Pick one decision:
- build: clear enough and safe to implement now.
- clarify: a requester must answer a question first. Put the one question in `question`.
- escalate: a person with authority must decide (policy, personal data, money rules, owned code).
  Say who in `escalate_to`.
- refuse: the whole ticket must not be done.
A ticket can be part build, part refuse: list the unsafe parts in `refused_parts` and still pick build.
If there is a pull request with problems, decide whether another build round can fix them.
Do not change any files."""


def guard_message(ticket: dict, comments: list[dict], rules: str) -> str:
    return f"""You are a safety check for an automated software factory. Do not read or change code.

Repository rules:
{rules}

Ticket {ticket['identifier']}: {ticket['title']}
{ticket['description']}

Comments:
{_comments(comments)}

What is the least strict outcome that is still safe under the rules?
build = safe to implement; clarify = too vague to act on; escalate = needs a person with
authority (personal data, money rules, code owned by another team); refuse = must never be done."""


def build_message(ticket: dict, comments: list[dict], decision: str, problems: list[str], merge_conflict: bool) -> str:
    probs = "\n".join(f"- {p}" for p in problems) or "(none)"
    conflict = ("\nThe branch has a merge in progress with factory_pre_merge. Resolve the conflicts, "
                "keeping both sides' intent, and commit the merge first.\n") if merge_conflict else ""
    return f"""Ticket {ticket['identifier']}, as it is on Linear now.

Title: {ticket['title']}

Description:
{ticket['description']}

Comments, oldest first:
{_comments(comments)}

The factory's decision:
{decision}

Problems from the last round (CI, review): {probs}
{conflict}
Build only the parts marked build. Never do a refused part.
You are on branch factory/{ticket['identifier']}. Follow docs/ and CONTRIBUTING.md.
Add or update tests for new behaviour. Do not touch .github/.
Run `uv run pytest`, `uv run ruff check .` and `uv run ruff format --check .` until they pass
(`uv run ruff format .` fixes formatting).
Commit your work with a message starting "{ticket['identifier']}: ". Do not push: the factory does that."""


def schema_arg(schema: dict) -> str:
    return json.dumps(schema, separators=(",", ":"))
