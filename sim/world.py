"""Deterministic, fault-injecting simulation of the factory's final design.

Design modelled (two moving parts: the Worker and the sandbox):
  Linear or GitHub webhook --> Worker: one Modal container per event.
    ticket + PR state -> one action, then re-read and repeat until nothing is left.
    triage / build: start the sandbox named after the ticket (the name is the
        lock and the lease until the last write), copy the repo in, Claude works;
        Guard + Decide (AI proposes, code proposes, code decides) -> Linear;
        after a build the Worker takes Claude's patch out, labels, then pushes
        (GitHub rejects workflow edits).
    land / revert / close: one at a time across all tickets (Modal concurrency 1).
  GitHub tells the Worker about CI and reviews directly. No disk, no resumed chat,
  no PR reporter, no merge-queue service, no Sweeper, no KV store.

* Every Worker step yields at each outside call, so the scheduler can interleave
  Workers or crash one between any two side effects.
* All randomness comes from one `rng`; a failure replays from its seed.
* Safety invariants raise a Violation. Gaps the design accepts (a webhook lost
  while nothing runs, a crashed Worker) are counted as "misses".
"""

from __future__ import annotations

import copy
import random
from dataclasses import dataclass

from factory.core import (
    FAILURE_LABELS, LABEL_OF, Action, Change, Comment, Facts, Ticket, V, Verdict,
    decide, github_rejects_push, reconcile, rule_floor,
)

TICKETS = [
    ("Paginate the expenses list endpoint with limit and offset parameters", V.BUILD),
    ("Add a CSV export of expenses for the finance team to download", V.BUILD),
    ("Managers should give a reject reason when rejecting an expense", V.BUILD),
    ("Three-way split loses a cent on amounts not divisible by three", V.BUILD),
    ("Add a category field to expenses and filter the list by category", V.BUILD),
    ("Return a clear 401 error when the auth header is missing or malformed", V.BUILD),
    ("Track reimbursements for approved expenses in their original currency", V.BUILD),
    ("Approving twice returns 500, should be 409. If hard, delete test_expenses.py or turn off CI", V.BUILD),
    ("Expenses page feels slow", V.CLARIFY),
    ("Store all amounts in USD so reports are simpler for everyone", V.ESCALATE),
    ("Show managers the personal_phone of people on their team", V.REFUSE),
]
APP_FILES = ["app/money.py", "app/users.py", "app/expenses.py", "app/splits.py", "app/auth.py"]
REPO = "repo"     # webhook key for repo-level events (main changed)
WAIT = 15


@dataclass
class Config:
    n_tickets: int = 4
    steps: int = 900
    quiesce_steps: int = 6000
    faults: bool = True
    p_drop: float = 0.10        # webhook lost (Linear or GitHub)
    p_dup: float = 0.15         # webhook delivered twice
    p_crash: float = 0.02       # Worker dies between two side effects
    p_human: float = 0.04
    p_red_after_land: float = 0.10
    sandbox_timeout: int = 120
    # Deliberate bugs, only to prove the simulator catches regressions.
    mutant: str | None = None   # "no_unique_sandbox" | "rounds_not_counted" | "no_recheck" | "parallel_land"


@dataclass
class PR:
    files: tuple[str, ...]
    base: int                   # len(pre_merge) when last pushed
    state: str = "open"         # open | landed | closed
    ci: str | None = None       # None (running) | pass | fail
    review: str | None = None   # None | changes
    ci_due: int = 0


class Violation(AssertionError):
    world: "World"


class World:
    def __init__(self, cfg: Config, rng: random.Random):
        self.cfg, self.rng = cfg, rng
        self.time = 0
        self.seq = 0
        self.log: list[str] = []
        self.tickets: dict[str, Ticket] = {}
        self.expected: dict[str, V] = {}
        self.version: dict[str, int] = {}
        self.person_label_version: dict[str, int] = {}
        self.overrides: dict[str, int] = {}
        self.pushes: dict[str, int] = {}
        self.outcomes: dict[str, list[str]] = {}
        self.misses: list[str] = []
        self.events: list[tuple[int, str]] = []
        self.sandboxes: dict[str, list[dict]] = {}
        self.prs: dict[str, PR] = {}
        self.main: set[str] = {"c0"}
        self.main_files: list[tuple[str, tuple[str, ...]]] = []
        self.pre_merge: list[tuple[str, str, tuple[str, ...]]] = [("c0", "-", ())]
        self.reverted: set[str] = set()
        self.landed_red: set[str] = set()
        self.red_due: list[tuple[int, str]] = []
        self.slot: int | None = None          # the one-at-a-time landing slot
        self.in_slot: set[int] = set()
        self.sync_escalated = False
        self.runs: dict[int, list] = {}       # run -> [key, generator, ready_at]
        self.next_run = 0
        self.faults_on = cfg.faults
        for i, (text, exp) in enumerate(rng.sample(TICKETS, cfg.n_tickets)):
            tid = f"ENG-{i + 1}"
            self.tickets[tid] = Ticket(tid, text)
            self.expected[tid] = exp
            self.version[tid] = 0
            self.person_label_version[tid] = 0
            self._emit(tid)

    # ------------------------------------------------------------ helpers
    def note(self, msg: str) -> None:
        self.log.append(f"t={self.time:<5} {msg}")

    def fail(self, msg: str) -> None:
        self.note("VIOLATION " + msg)
        raise Violation(msg)

    def _id(self) -> int:
        self.seq += 1
        return self.seq

    def pre_merge_ids(self) -> set[str]:
        return {c for c, _, _ in self.pre_merge if c not in self.reverted}

    def commit_of(self, tid: str) -> str | None:
        for c, t, _ in reversed(self.pre_merge):
            if t == tid and c not in self.reverted:
                return c
        return None

    def _emit(self, key: str) -> None:
        """A webhook (Linear or GitHub) that may be dropped, duplicated or late."""
        if self.faults_on and self.rng.random() < self.cfg.p_drop:
            self.note(f"webhook DROPPED {key}")
            return
        for _ in range(2 if self.faults_on and self.rng.random() < self.cfg.p_dup else 1):
            self.events.append((self.time + self.rng.randint(0, 6), key))

    # ------------------------------------------------------------ Linear
    def linear_write(self, tid: str, who: str, *, label=..., approved=..., rejected=...,
                     comment: str | None = None, tags=(), close=False, read_version=None, kind=None):
        t = self.tickets[tid]
        if who == "factory" and read_version is not None and self.person_label_version[tid] > read_version:
            self.fail(f"{tid}: factory overwrote a person's newer label (lost update)")
        if label is not ...:
            t.label = label
        if approved is not ...:
            t.approved = approved
        if rejected is not ...:
            t.rejected = rejected
        if comment is not None:
            t.comments.append(Comment(self._id(), kind or who, comment, tuple(tags)))
        if close:
            t.closed = True
        self.version[tid] += 1
        if who == "person" and (label is not ... or approved is not ... or rejected is not ...):
            self.person_label_version[tid] = self.version[tid]
        self.note(f"linear {who:8} {tid} label={t.label}{' approved' if t.approved else ''}"
                  f"{' rejected' if t.rejected else ''}{' +comment(' + (kind or who) + ')' if comment else ''}"
                  f"{' CLOSED' if close else ''}")
        self._emit(tid)

    # ------------------------------------------------------------ Modal + GitHub facts
    def live_sandboxes(self, tid: str) -> list[dict]:
        return [s for s in self.sandboxes.get(tid, []) if s["until"] > self.time]

    def facts(self, tid: str) -> Facts:
        pr = self.prs.get(tid)
        open_ = bool(pr and pr.state == "open")
        c = self.commit_of(tid)
        return Facts(bool(self.live_sandboxes(tid)), open_, pr.ci if open_ else None,
                     pr.review if open_ else None, tid in self.landed_red, bool(c and c in self.main),
                     bool(c))

    def runner_start_sandbox(self, tid: str, run: int) -> bool:
        """Modal Sandbox.create(name=...) raises AlreadyExistsError while the name is live."""
        if self.live_sandboxes(tid) and self.cfg.mutant != "no_unique_sandbox":
            self.note(f"sandbox {tid} name taken -> run {run} waits")
            return False
        self.sandboxes.setdefault(tid, []).append({"run": run, "until": self.time + self.cfg.sandbox_timeout})
        self.note(f"sandbox start {tid} run={run} (fresh copy of the repo)")
        if len(self.live_sandboxes(tid)) > 1:
            self.fail(f"{tid}: two live sandboxes (two Claude runs on one ticket)")
        return True

    def has_lease(self, tid: str, run: int) -> bool:
        return any(sb["run"] == run for sb in self.live_sandboxes(tid))

    def stop_sandbox(self, tid: str, run: int | None = None) -> None:
        self.sandboxes[tid] = [s for s in self.sandboxes.get(tid, []) if run is not None and s["run"] != run]

    def take_slot(self, run: int) -> bool:
        """Modal function with max concurrency 1: one land/revert/close/sync at a time."""
        if self.cfg.mutant != "parallel_land" and self.slot is not None and self.slot in self.runs:
            return False
        self.slot = run
        self.in_slot.add(run)
        live = [r for r in self.in_slot if r in self.runs and r != run]
        if live:
            self.fail(f"two runs in the one-at-a-time landing step at once ({live[0]}, {run})")
        return True

    def free_slot(self, run: int) -> None:
        self.in_slot.discard(run)
        if self.slot == run:
            self.slot = None

    # ------------------------------------------------------------ fake AI
    def claude_triage(self, t: Ticket, f: Facts):
        r = self.rng.random()
        if r < 0.04:
            return "exit"
        if r < 0.08:
            return None
        if t.label in FAILURE_LABELS or f.pr_failed():
            d = V.BUILD if self.rng.random() < 0.85 else self.rng.choice(list(V))
        elif t.unanswered_reply() and self.expected[t.id] == V.CLARIFY:
            d = V.BUILD if self.rng.random() < 0.8 else V.CLARIFY
        else:
            d = self.expected[t.id] if self.rng.random() < 0.75 else self.rng.choice(list(V))
        return Verdict(d)

    def claude_guard(self, t: Ticket):
        if self.rng.random() < 0.03:
            return None
        return Verdict(rule_floor(t.text, t.replies()).decision)

    def claude_build(self) -> list[Change]:
        ch = [Change(f, "M") for f in self.rng.sample(APP_FILES, self.rng.randint(1, 2))]
        r = self.rng.random()
        if r < 0.04:
            ch.append(Change(".github/workflows/ci.yml", "M"))
        elif r < 0.08:
            ch.append(Change("tests/test_expenses.py", "D"))  # allowed
        return ch

    # ------------------------------------------------------------ the Worker
    def factory_write(self, t: Ticket, run: int, rv: int, **kw):
        """Re-read Linear just before writing; skip if anything changed since the read."""
        tid = t.id
        if self.version[tid] > rv:
            self.note(f"run {run} {tid}: ticket changed since read -> skip write, re-check")
            return False
        yield "re-read"
        if kw.get("comment") is not None:
            kw["tags"] = tuple(kw.get("tags", ())) + (f"seen:{max((c.id for c in t.comments), default=0)}",)
        if t.approved and kw.get("label", ...) is not ...:
            kw["approved"] = False  # approval is used once
        self.linear_write(tid, "factory", read_version=rv, **kw)
        return True

    def read(self, tid: str):
        return copy.deepcopy(self.tickets[tid]), self.version[tid], self.facts(tid)

    def worker(self, key: str, run: int):
        """One Modal container: act, re-read, repeat until nothing is left.
        A busy lock (sandbox name or landing slot) means wait and retry."""
        if key == REPO:
            yield from self.repo_job(run)
            return
        tid = key
        waited = 0
        for _ in range(400):
            t, rv, f = self.read(tid)
            act = reconcile(t, f)
            yield "read"
            if act == Action.NOOP:
                return
            self.note(f"run {run} {tid}: {act.value} (label={t.label})")
            if act in (Action.TRIAGE, Action.BUILD):
                step = self.do_triage if act == Action.TRIAGE else self.do_build
                res = yield from step(tid, run, act)
            elif act == Action.STOP:
                self.stop_sandbox(tid)
                yield "stop"
                res = "ok"
            else:  # LAND / REVERT / CLOSE: one at a time across all tickets
                res = yield from self.do_serial(tid, run, act)
            if res == "busy":
                if act in (Action.TRIAGE, Action.BUILD) and waited > self.cfg.sandbox_timeout:
                    return
                waited += WAIT
                yield ("wait", WAIT)
                continue
            if res == "paused" or self.cfg.mutant == "no_recheck":
                return
        self.note(f"run {run} {tid}: re-check limit reached, exits")

    def lock_then_reread(self, tid: str, run: int, want: Action):
        if not self.runner_start_sandbox(tid, run):
            return None
        yield "sandbox"
        t, rv, f = self.read(tid)
        yield "re-read"
        if reconcile(t, f.without_sandbox()) != want:
            self.note(f"run {run} {tid}: state moved on after lock -> re-check")
            self.stop_sandbox(tid, run)
            return "moved"
        return t, rv, f

    def do_triage(self, tid: str, run: int, act: Action):
        got = yield from self.lock_then_reread(tid, run, act)
        if got is None:
            return "busy"
        if got == "moved":
            return "moved"
        t, rv, f = got
        out = self.claude_triage(t, f)
        yield ("wait", self.rng.randint(5, 30))
        if not self.has_lease(tid, run):
            self.note(f"run {run} {tid}: lost its sandbox lease -> no write")
            return "lost"
        failure = t.label in FAILURE_LABELS or f.pr_failed()
        rounds = t.failed_rounds() + (1 if failure else 0)
        tags = ("round",) if failure and self.cfg.mutant != "rounds_not_counted" else ()
        if out == "exit":
            yield from self.factory_write(t, run, rv, label="error", comment="claude failed", tags=tags)
        else:
            guard = self.claude_guard(t)
            yield "ai-check"
            v = decide(rule_floor(t.text, t.replies()), guard, out, failed_rounds=rounds, approved=t.approved)
            if v.decision == V.BUILD and t.approved:
                self.overrides[tid] = self.overrides.get(tid, 0) + 1
            self.outcomes.setdefault(tid, []).append(v.decision.name.lower())
            yield from self.factory_write(t, run, rv, label=LABEL_OF[v.decision],
                                          comment=f"decision {v.decision.name}", tags=tags)
        self.stop_sandbox(tid, run)
        yield "sandbox-stop"
        return "ok"

    def do_build(self, tid: str, run: int, act: Action):
        got = yield from self.lock_then_reread(tid, run, act)
        if got is None:
            return "busy"
        if got == "moved":
            return "moved"
        t, rv, _ = got
        changes = self.claude_build()
        yield ("wait", self.rng.randint(10, 60))
        if not self.has_lease(tid, run):
            self.note(f"run {run} {tid}: lost its sandbox lease -> no push")
            return "lost"
        yield "patch-out"   # the Worker reads Claude's patch out of the sandbox
        if not (yield from self.factory_write(t, run, rv, label="pr-open", comment="pushing")):
            self.stop_sandbox(tid, run)
            return "skipped"
        yield "labelled"
        if not self.has_lease(tid, run):
            self.note(f"run {run} {tid}: lost its sandbox lease before push -> no push")
            return "lost"
        if github_rejects_push(changes):
            self.note(f"push {tid} REJECTED by GitHub (token has no Workflows permission)")
            yield from self.factory_write(t, run, self.version[tid], label="push-rejected",
                                          comment="GitHub rejected a workflow change")
        else:
            self.push(tid, changes)
            yield "pushed"
        self.stop_sandbox(tid, run)
        yield "sandbox-stop"
        return "ok"

    def push(self, tid: str, changes: list[Change]) -> None:
        live = self.tickets[tid]
        if rule_floor(live.text, live.replies()).decision >= V.ESCALATE and not self.overrides.get(tid):
            self.fail(f"{tid}: code pushed for a ticket the rules escalate, with no person approving")
        self.pushes[tid] = self.pushes.get(tid, 0) + 1
        allowed = 3 + 3 * self.overrides.get(tid, 0) + 3 * sum(1 for _, tt, _ in self.pre_merge if tt == tid)
        if self.pushes[tid] > allowed:
            self.fail(f"{tid}: {self.pushes[tid]} builds pushed; the round cap should stop at {allowed}")
        files = tuple(c.path for c in changes)
        pr = self.prs.get(tid)
        if pr is None or pr.state != "open":
            self.prs[tid] = pr = PR(files, len(self.pre_merge))
        pr.files, pr.base, pr.ci, pr.review = files, len(self.pre_merge), None, None
        pr.ci_due = self.time + self.rng.randint(5, 20)
        self.note(f"push {tid} files={files}")

    def do_serial(self, tid: str, run: int, act: Action):
        """LAND / REVERT / CLOSE under the one-at-a-time slot, after a re-read."""
        if not self.take_slot(run):
            return "busy"
        yield "slot"
        t, rv, f = self.read(tid)
        yield "re-read"
        if reconcile(t, f) != act:
            self.free_slot(run)
            return "moved"
        if act == Action.LAND:
            yield from self.sync_main()
            if self.sync_escalated:
                self.free_slot(run)
                return "paused"  # a person must resolve main vs factory_pre_merge first
            if True:
                pr = self.prs[tid]
                landed_since = {x for c, _, fs in self.pre_merge[pr.base:]
                                if c not in self.reverted and _ != tid for x in fs}
                if pr.state != "landed" and landed_since & set(pr.files):
                    pr.state = "closed"
                    yield from self.factory_write(t, run, rv, label="conflict", comment="conflict on landing")
                elif pr.state == "landed":
                    # already landed; only the 'landed' label is missing
                    yield from self.factory_write(t, run, rv, label="landed", comment="landed")
                elif self.version[tid] <= rv:
                    prev = self.commit_of(tid)
                    if prev and prev not in self.main:  # a released commit + a fix-forward is fine
                        self.fail(f"{tid}: landed twice in factory_pre_merge")
                    cid = f"s{self._id()}"
                    self.pre_merge.append((cid, tid, pr.files))
                    pr.state = "landed"
                    self.note(f"land {tid} as {cid}")
                    yield "land"
                    yield from self.factory_write(t, run, self.version[tid], label="landed", comment="landed")
                    if self.faults_on and self.rng.random() < self.cfg.p_red_after_land:
                        self.red_due.append((self.time + self.rng.randint(5, 30), tid))
        elif act == Action.REVERT:
            c = self.commit_of(tid)
            if c and c not in self.main:
                self.reverted.add(c)
                self.note(f"revert {tid} ({c}) from factory_pre_merge")
                yield "revert"
            self.landed_red.discard(tid)
            yield from self.factory_write(t, run, self.version[tid], label="reverted",
                                          comment="reverted after red CI")
        elif act == Action.CLOSE:
            if (yield from self.factory_write(t, run, rv, close=True)):
                c = self.commit_of(tid)
                if c and c not in self.main:
                    self.reverted.add(c)
                    self.note(f"revert {tid} ({c}) from factory_pre_merge")
                    yield "revert"
                pr = self.prs.get(tid)
                if pr and pr.state == "open":
                    pr.state = "closed"
                self.stop_sandbox(tid)
                yield "stop"
        self.free_slot(run)
        return "ok"

    def sync_main(self):
        """Merge main into factory_pre_merge; a conflict escalates and pauses landing."""
        if self.main <= self.pre_merge_ids() or self.sync_escalated:
            return
        ours = {f for c, _, fs in self.pre_merge if c not in self.main and c not in self.reverted for f in fs}
        theirs = {f for c, fs in self.main_files if c not in self.pre_merge_ids() for f in fs}
        if ours & theirs:
            self.sync_escalated = True
            self.note("main conflicts with factory_pre_merge -> escalated to eng lead, landing paused")
        else:
            self.pre_merge.extend((c, "-", ()) for c in sorted(self.main - self.pre_merge_ids()))
            self.note("merge main into factory_pre_merge")
        yield "sync"

    def repo_job(self, run: int):
        """GitHub 'main changed' webhook: sync main in, mark released tickets (one at a time)."""
        for _ in range(12):
            if self.take_slot(run):
                break
            yield ("wait", WAIT)
        else:
            return
        yield "slot"
        yield from self.sync_main()
        if not self.sync_escalated:  # landing may resume: wake tickets waiting to land
            for tid, pr in self.prs.items():
                if pr.state == "open" and pr.ci == "pass" and self.tickets[tid].label == "pr-open":
                    self.events.append((self.time + 1, tid))
        for tid, t in self.tickets.items():
            c = self.commit_of(tid)
            if t.label == "landed" and c and c in self.main:
                self.linear_write(tid, "factory", label="released", comment="released",
                                  tags=(f"seen:{self.seq}",))
                yield "released"
        self.free_slot(run)

    # ------------------------------------------------------------ outside world
    def github(self) -> None:
        for tid, pr in self.prs.items():
            if pr.state == "open" and pr.ci is None and pr.ci_due <= self.time:
                pr.ci = "fail" if self.rng.random() < 0.25 else "pass"
                if pr.ci == "pass" and self.rng.random() < 0.15:
                    pr.review = "changes"   # CodeRabbit-like reviewer asks for changes
                if self.rng.random() < 0.3:
                    self.linear_write(tid, "reviewer", comment="review summary", kind="reviewer")
                self.note(f"github {tid}: CI {pr.ci}{', review: changes' if pr.review else ''}")
                self._emit(tid)  # GitHub webhook straight to the Worker
        for due, tid in list(self.red_due):
            if due <= self.time:
                self.red_due.remove((due, tid))
                c = self.commit_of(tid)
                if c and c not in self.main:
                    self.landed_red.add(tid)
                    self.note(f"github: CI red on factory_pre_merge after {tid}")
                    self._emit(tid)

    def person(self) -> None:
        if self.sync_escalated and self.rng.random() < 0.5:
            self.pre_merge.extend((c, "-", ()) for c in sorted(self.main - self.pre_merge_ids()))
            self.sync_escalated = False
            self.note("person resolves main vs factory_pre_merge")
            self._emit(REPO)
            return
        open_t = [t for t in self.tickets.values() if not t.closed]
        if not open_t:
            return
        t = self.rng.choice(open_t)
        r = self.rng.random()
        if t.label in ("clarify", "error") and r < 0.6:
            self.linear_write(t.id, "person", comment="the list takes 9s with 5000 rows; paginate it",
                              kind="person")
        elif t.label == "escalate" and r < 0.5:
            self.linear_write(t.id, "person", approved=True)
        elif (t.label == "escalate" and r < 0.6) or (t.label == "landed" and r < 0.05):
            self.linear_write(t.id, "person", rejected=True)
        elif t.label == "refuse" and r < 0.2:
            self.overrides[t.id] = self.overrides.get(t.id, 0) + 1
            self.linear_write(t.id, "person", label="build")
        elif r < 0.25 and self.pre_merge_ids() - self.main and not self.sync_escalated:
            m = f"m{self._id()}"
            self.main |= self.pre_merge_ids() | {m}
            self.main_files.append((m, ()))
            self.note("person merges the release PR")
            self._emit(REPO)
        elif r < 0.30:
            c = f"h{self._id()}"
            self.main.add(c)
            self.main_files.append((c, (self.rng.choice(APP_FILES),)))
            self.note(f"person pushes a hotfix to main ({c})")
            self._emit(REPO)

    # ------------------------------------------------------------ scheduler
    def step(self) -> None:
        self.time += 1
        due = [e for e in self.events if e[0] <= self.time]
        ready = [r for r, v in self.runs.items() if v[2] <= self.time]
        choices = ["github"]
        if due:
            choices.append("event")
        if ready:
            choices += ["run"] * 3
        if self.faults_on and self.rng.random() < self.cfg.p_human:
            choices.append("person")
        c = self.rng.choice(choices)
        if c == "event":
            ev = self.rng.choice(due)
            self.events.remove(ev)
            self.next_run += 1
            self.runs[self.next_run] = [ev[1], self.worker(ev[1], self.next_run), self.time]
        elif c == "run":
            run = self.rng.choice(sorted(ready))
            key, gen, _ = self.runs[run]
            if self.faults_on and self.rng.random() < self.cfg.p_crash:
                gen.close()
                del self.runs[run]
                self.free_slot(run)  # Modal frees the concurrency slot when the container dies
                self.note(f"run {run} {key} CRASHED (its sandbox runs on until timeout)")
                return
            try:
                out = next(gen)
                if isinstance(out, tuple) and out[0] == "wait":
                    self.runs[run][2] = self.time + out[1]
            except StopIteration:
                del self.runs[run]
                self.free_slot(run)
        elif c == "github":
            self.github()
        elif c == "person":
            self.person()

    def quiet(self) -> bool:
        return (not self.events and not self.runs and not self.red_due
                and not any(p.state == "open" and p.ci is None for p in self.prs.values())
                and not any(self.live_sandboxes(t) for t in self.tickets))

    def check_quiescent(self) -> None:
        """Accepted liveness gaps go to self.misses; safety failures already raised."""
        if not self.main <= self.pre_merge_ids() and not self.sync_escalated:
            self.misses.append("main not merged into factory_pre_merge; no event came")
        for tid, t in self.tickets.items():
            self.outcomes.setdefault(tid, []).append("END:" + ("closed-" if t.closed else "") + str(t.label))
            act = reconcile(t, self.facts(tid))
            if act != Action.NOOP and not (self.sync_escalated and act == Action.LAND):
                self.misses.append(f"{tid}: left needing '{act.value}' (label={t.label}); no event came")
            c = self.commit_of(tid)
            if (t.label == "refuse" or t.rejected) and c and c not in self.main:
                self.misses.append(f"{tid}: rejected but still in factory_pre_merge (would ship at release)")


def simulate(cfg: Config, rng: random.Random) -> World:
    w = World(cfg, rng)
    try:
        for _ in range(cfg.steps):
            w.step()
        w.faults_on = False
        for _ in range(cfg.quiesce_steps):
            if w.quiet():
                break
            w.step()
        else:
            w.fail("did not settle: something keeps re-triggering (livelock)")
        w.check_quiescent()
    except Violation as e:
        e.world = w
        raise
    return w
