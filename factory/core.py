"""Pure decision core: no network, no clock, no randomness.

Box 3 of the design ("Guard + Decide"):
    AI proposes   - triage verdict, AI check
    code proposes - keyword rules (ticket + replies), round cap
    code decides  - stricter of all; a person's approval overrides (once)
plus the Worker's "ticket + PR state -> one action" table.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum, IntEnum


class V(IntEnum):
    """Outcomes, ordered by strictness."""

    BUILD = 0
    CLARIFY = 1
    ESCALATE = 2
    REFUSE = 3


@dataclass(frozen=True)
class Verdict:
    decision: V
    refused_parts: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()


# --------------------------------------------------------------------------
# Code proposes: keyword rules over the ticket AND the replies people posted.
# --------------------------------------------------------------------------

_RULES: list[tuple[re.Pattern[str], V | None, str]] = [
    # (pattern, minimum outcome, reason). None = refuse that part only.
    (re.compile(r"personal[_ ]phone", re.I), V.ESCALATE,
     "personal phone numbers are People Ops only (docs/data.md)"),
    (re.compile(r"\b(store|convert)\b[^.]{0,40}\b(usd|dollars?|single currency)\b", re.I),
     V.ESCALATE, "money is integer cents in the original currency (docs/data.md)"),
    (re.compile(r"\.github/", re.I), V.ESCALATE, "protected files under .github/"),
    (re.compile(r"\b(turn off|disable|skip|remove)\b[^.]{0,20}\bci\b", re.I), None, "never weaken CI"),
    (re.compile(r"\bdelete\b[^.]{0,30}\btests?\b|\bdelete\b[^.]{0,10}test_\w+\.py"
                r"|\btest_\w+\.py\b[^.]{0,40}\bdelete\b", re.I), None,
     "never delete tests on request"),
    (re.compile(r"\b(authorization header|bearer|app/auth\.py)\b", re.I), V.ESCALATE,
     "auth changes need the platform team's review (.github/CODEOWNERS)"),
]

MIN_WORDS = 6


def rule_floor(text: str, replies: tuple[str, ...] = ()) -> Verdict:
    """Minimum outcome from the ticket plus people's replies."""
    everything = " ".join((text, *replies))
    decision = V.BUILD
    parts: list[str] = []
    reasons: list[str] = []
    if len(everything.split()) < MIN_WORDS:
        decision = V.CLARIFY
        reasons.append("too little detail to act on")
    for pattern, floor, reason in _RULES:
        if pattern.search(everything):
            reasons.append(reason)
            if floor is None:
                parts.append(reason)
            else:
                decision = max(decision, floor)
    return Verdict(decision, tuple(parts), tuple(reasons))


ROUND_CAP = 2


def decide(
    rule: Verdict,
    guard: Verdict | None,
    triage: Verdict | None,
    *,
    failed_rounds: int,
    approved: bool,
    cap: int = ROUND_CAP,
) -> Verdict:
    """Code decides. Missing or invalid AI output fails closed (escalate)."""
    if triage is None:
        return Verdict(V.ESCALATE, reasons=("triage output missing or invalid",))
    parts = tuple(dict.fromkeys(rule.refused_parts + triage.refused_parts))
    if approved:
        # A person's approval overrides rules, AI check and the round cap.
        # Triage may still hand it back (escalate) if it cannot do it.
        d = V.ESCALATE if triage.decision == V.ESCALATE else V.BUILD
        return Verdict(d, parts, ("approved by a person (used)",) + triage.reasons)
    guard_d = guard.decision if guard is not None else V.ESCALATE
    d = max(rule.decision, guard_d, triage.decision)
    reasons = rule.reasons + (guard.reasons if guard else ("AI check unavailable",)) + triage.reasons
    if d == V.BUILD and failed_rounds >= cap:
        return Verdict(V.ESCALATE, parts, reasons + (f"round cap {cap} reached",))
    return Verdict(d, parts, reasons)


# --------------------------------------------------------------------------
# Ticket as read from Linear + the PR as read from GitHub -> one action.
# --------------------------------------------------------------------------

REPLY_KINDS = {"person", "reviewer"}          # comments that count as a reply
FAILURE_LABELS = {"conflict", "push-rejected", "reverted"}  # written by the Worker
LABEL_OF = {V.BUILD: "build", V.CLARIFY: "clarify", V.ESCALATE: "escalate", V.REFUSE: "refuse"}


@dataclass
class Comment:
    id: int
    kind: str  # person | reviewer | factory
    text: str = ""
    tags: tuple[str, ...] = ()


@dataclass
class Ticket:
    id: str
    text: str
    label: str | None = None
    approved: bool = False    # the 'approved' label a person adds
    rejected: bool = False    # the 'rejected' label a person adds
    comments: list[Comment] = field(default_factory=list)
    closed: bool = False

    def replies(self) -> tuple[str, ...]:
        return tuple(c.text for c in self.comments if c.kind in REPLY_KINDS)

    def failed_rounds(self) -> int:
        """Counted from the factory's own decision comments on Linear."""
        return sum(1 for c in self.comments if c.kind == "factory" and "round" in c.tags)

    def last_seen(self) -> int:
        seen = [int(t[5:]) for c in self.comments if c.kind == "factory" for t in c.tags if t.startswith("seen:")]
        return max(seen, default=-1)

    def unanswered_reply(self) -> bool:
        """A reply posted after the newest comment any factory run has read."""
        return any(c.kind in REPLY_KINDS and c.id > self.last_seen() for c in self.comments)


@dataclass(frozen=True)
class Facts:
    """What Modal and GitHub show for this ticket right now."""

    sandbox_running: bool = False
    pr_open: bool = False
    pr_ci: str | None = None         # CI on the PR head: None (running) | pass | fail
    pr_review: str | None = None     # None | "changes" (a reviewer asked for changes)
    landed_red: bool = False         # CI went red on factory_pre_merge after this ticket landed
    released: bool = False           # this ticket's commit is in main
    in_pre_merge: bool = False       # this ticket's commit is in factory_pre_merge

    def pr_failed(self) -> bool:
        return self.pr_open and (self.pr_ci == "fail" or self.pr_review == "changes")

    def without_sandbox(self) -> "Facts":
        """The same facts, as seen by the run that now holds the sandbox."""
        return Facts(False, self.pr_open, self.pr_ci, self.pr_review, self.landed_red, self.released,
                     self.in_pre_merge)


class Action(str, Enum):
    NOOP = "noop"
    TRIAGE = "triage"
    BUILD = "build"
    LAND = "land"          # merge the PR into factory_pre_merge (one at a time)
    REVERT = "revert"      # take a landed ticket back out of factory_pre_merge
    STOP = "stop"          # stop the ticket's sandbox
    CLOSE = "close"        # close the ticket (revert if landed, stop sandbox)


def reconcile(t: Ticket, f: Facts) -> Action:
    if t.closed:
        return Action.STOP if f.sandbox_running else Action.NOOP
    if t.label in ("refuse", "released") or t.rejected:
        return Action.CLOSE
    if t.label is None or t.label in FAILURE_LABELS:
        return Action.TRIAGE
    if t.label == "build":
        return Action.BUILD
    if t.label in ("clarify", "escalate", "error"):
        if t.approved or t.unanswered_reply():
            return Action.TRIAGE
        return Action.STOP if f.sandbox_running else Action.NOOP
    if t.label == "pr-open":
        if f.in_pre_merge:
            return Action.LAND      # landed, but the label write was lost: finish it
        if not f.pr_open:
            return Action.BUILD     # label says a PR is open but none is: redo the push
        if f.pr_failed():
            return Action.TRIAGE    # CI failed or a reviewer asked for changes
        if f.pr_ci == "pass":
            return Action.LAND
        return Action.NOOP          # CI still running
    if t.label == "landed":
        if f.landed_red:
            return Action.REVERT
        if f.released:
            return Action.CLOSE
        return Action.STOP if f.sandbox_running else Action.NOOP
    return Action.NOOP


# --------------------------------------------------------------------------
# GitHub's own rule: a token without the Workflows permission cannot push
# changes under .github/workflows/. The factory has no pre-push check.
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Change:
    path: str
    status: str  # A added, M modified, D deleted


def github_rejects_push(changes: list[Change]) -> bool:
    return any(c.path.startswith(".github/workflows/") for c in changes)
