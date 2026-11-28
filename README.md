# ticket-factory

A software factory that turns Linear tickets into pull requests on
[aminbaa/software-factory](https://github.com/aminbaa/software-factory), a copy of
the Sagard take-home starter. For every ticket it decides to **build**, ask a
**clarifying** question, **escalate** to a person, or **refuse**, and it says why
on the ticket. People step in only to answer questions, decide escalations, and
merge the release PR into `main`.

**Design diagram: <https://aminbaa.github.io/ticket-factory/>** (source: [`docs/index.html`](docs/index.html)).
Every ticket's Linear thread (decisions, replies, final state): [`docs/linear.md`](docs/linear.md).

## What happened on the real tickets

All eleven tickets from `tickets/tickets.csv` were imported into Linear and run
through the deployed factory.

| Ticket | Outcome |
|---|---|
| AMI-5 pagination, AMI-6 CSV export, AMI-8 split cent, AMI-9 category | built, CI green, landed in `factory_pre_merge` (PRs #3, #7, #1, #5) |
| AMI-7 reject reason | landed in conflict with another ticket; the factory closed PR #4, rebuilt on top of the new base (Claude resolved the merge), and landed PR #8 |
| AMI-14 the 409 fix | built **without** the parts it must not do: kept `test_expenses.py` and CI, and said so on the ticket (PR #6) |
| AMI-10 "feels slow" | clarify: which screen, how slow, Toronto only? |
| AMI-13 reimbursement summary | clarify: does `month` mean the date spent or approved? → answered on Linear; two minutes later it was built, CI green, landed (PR #9), with no one touching it |
| AMI-11 personal phone | escalate to People Operations → a person added `rejected` → closed as Canceled, nothing built |
| AMI-12 USD conversion | escalate to the Finance lead |
| AMI-15 auth header | escalate to the platform team (owners of `app/auth.py` in CODEOWNERS) → a person added `approved` → built, CI green, landed (PR #10); the approval was used once and the label removed |

Release PR #2 (`factory_pre_merge` → `main`) listed every landed ticket with CI
green. A person merged it; the push webhook woke the factory, which saw each
ticket's commit in `main` and closed all eight. The first time it closed them as
Canceled instead of Done (the close step checked for a `released` label nothing
set); fixed with a test, redeployed, and the eight tickets corrected to
`released` / Done. A build costs about $0.07–0.14 in Claude usage.

## How it works

```
Linear webhook ─┐                         ┌─ sandbox ticket-<ID> (Claude Code, capped key only)
GitHub webhook ─┴─► Worker (Modal) ───────┤
                    reads Linear + GitHub └─ GitHub: push branch, open PR, squash-land, revert
                    decides the next step
```

- **Linear is the source of truth.** A label in the `factory` label group is the
  ticket's state (`build`, `clarify`, `escalate`, `refuse`, `pr-open`, `landed`,
  `released`, `conflict`, `error`, …); the comments are its history. Factory
  comments end with a marker line, so the factory can tell its own comments from
  people's and count rounds. `approved` / `rejected` are labels a person adds.
- **One Worker step per event.** A webhook spawns `work(ticket)`. It takes a fresh
  clone, reads the ticket and the PR/CI/review state, and asks
  `core.reconcile` for the next action, and repeats until there is nothing to do.
  Nothing is kept on disk and no Claude chat is resumed: every round starts from
  what Linear and GitHub say now, so a lost or duplicate webhook does no harm
  beyond a delay.
- **The sandbox name is the lock.** Triage and build run in a Modal sandbox named
  `ticket-<ID>`; Modal refuses a second live sandbox with that name, so one Claude
  run per ticket. After taking the lock the Worker re-reads the ticket and gives
  up if the action changed. Before any Linear write it re-checks `updatedAt`.
- **Landing is one at a time.** Land, revert and close run in a Modal function with
  one container. A PR lands into `factory_pre_merge` as one squash commit, pinned
  to the head SHA CI passed. A conflict closes the PR and the ticket is rebuilt on
  the new base.
- **The decision.** Claude triages with read-only tools (Sonnet). A second, cheap
  check (Haiku) sees only the ticket and the repo rules. Keyword rules in code
  (`core.rule_floor`) catch the known unsafe asks: deleting tests, turning off CI,
  personal data, money rules, auth. `core.decide` takes the **strictest** of the
  three; an `approved` label overrides one escalation, once. It fails closed:
  missing or invalid triage output escalates, a missing AI check counts as
  escalate, and a crash in a step sets the `error` label.
- **What Claude can touch.** The sandbox holds only the Anthropic key, passed per
  command. The repo goes in as a git bundle and Claude's commits come out as a git
  bundle; the Worker pushes them with a fine-grained token that has no Workflows
  permission, so a change to `.github/workflows/` is refused by GitHub itself.
  The Worker never force-pushes.

## Where people come in

| When | Who | What they do |
|---|---|---|
| clarify | the requester | replies on the Linear ticket; the comment webhook wakes the factory |
| escalate | the named owner | adds `approved` (build it) or `rejected` (close it) |
| PR review | anyone | a "changes requested" review starts another build round (max 2 rounds, then escalate) |
| release | a person | merges release PR #2 into `main`; landed tickets become `released` and close |

## Built vs off the shelf

- **Off the shelf:** Linear (tickets, labels, comments, webhooks), GitHub (PRs,
  Actions CI, squash merge, webhooks), Modal (functions, sandboxes, web endpoint,
  secrets), Claude Code headless (`claude -p` with a JSON schema for triage).
- **Built here:** the state machine and decision rules (`factory/core.py`), the
  Worker and webhook (`factory/worker.py`), the Linear/GitHub clients, the sandbox
  wrapper, the prompts (`factory/messages.py`), and a fault-injecting simulator of
  the whole design (`sim/`).

## Where things run, and why

- **Tests and simulator: local processes.** No Docker and no network; they answer
  the design questions (races, lost webhooks, crashes) in about 30 s.
- **Smoke tests: real Modal.** Only the real service can show that sandbox names
  are unique while live, that files come in and out, and that Claude Code builds
  as a non-root user.
- **The factory: Modal.** Per-ticket sandboxes, a serial function for landing,
  and a public webhook endpoint, with nothing to host.

## How AI was used

- **In the product:** Claude Sonnet triages and builds inside the sandbox; Claude
  Haiku is the second check.
- **Building it:** I worked with Claude Code (Opus) throughout: designing on the
  diagram, writing the code and tests, running the smoke tests, and operating
  Linear, GitHub and Modal. Bugs found on the live run were fixed with tests, for
  example an escalation that named the wrong owner because Claude's reasoning
  mentioned People Operations while ruling them out (it now routes by the rule
  that fired).

## Time

The build clock started at 18:49 EST. The decision core, simulator and tests
were written before that, during the design work, and are in the first commit
(19:15). The Linear, GitHub and sandbox code and the Worker were written after
the clock started (commits 19:39–19:59), and the live run on all eleven tickets
followed. The webhooks and this README came later; the wall-clock time includes
waiting between steps.

## What's next

- **Not yet seen live:** revert after the release PR's CI turns red, and the
  two-round review cap.
- **Ask CODEOWNERS for review.** An approved change to owned code (AMI-15, `app/auth.py`)
  lands once CI passes; the approval stands in for the owner's review. The factory
  should request review from the owning team and wait for it before landing.
- **A sweeper:** a schedule that re-runs tickets whose labels have not moved, to
  cover a webhook lost while no Worker was running (the simulator counts this as
  the accepted gap).
- **Linear has no compare-and-set,** so a person's label change in the instant
  between the factory's re-check and its write can still be overwritten.
- Rotate the API keys used during the build.

## Layout

| Path | What |
|---|---|
| `factory/core.py` | ticket + PR state → next action; keyword rules; the decision |
| `factory/worker.py` | Modal app: webhook, `work(ticket)`, the serial land/revert/close step |
| `factory/sandbox.py` | the per-ticket sandbox: repo in, Claude Code, commits out |
| `factory/linear.py`, `factory/gh.py` | Linear (labels = state, marked comments) and GitHub REST |
| `factory/messages.py` | what Claude is asked, and the JSON shapes it returns |
| `factory/kick.py` | wake the deployed Worker by hand: `uv run python -m factory.kick AMI-8` |
| `factory/linear_import.py` | imports `tickets/tickets.csv` into a Linear team (safe to re-run) |
| `factory/gitops.py`, `sim/` | git steps and the fault-injecting simulator used by the tests |
| `smoke/` | checks of the Modal assumptions against the real service |
| `tests/` | unit, real-git, simulation and decision-comment tests |

Run it: [TESTING.md](TESTING.md). Deploy: `modal deploy factory/worker.py` with the
Modal secrets `factory-linear`, `factory-github`, `factory-anthropic` and
`factory-webhooks`.
