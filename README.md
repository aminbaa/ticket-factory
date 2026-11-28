# ticket-factory

A software factory that takes Linear tickets to pull requests on
[aminbaa/software-factory](https://github.com/aminbaa/software-factory)
(a copy of the Sagard take-home starter). For each ticket it decides to build,
ask a clarifying question, escalate to a person, or refuse, and posts the
decision back to Linear. People are involved only for escalations and for
merging the release PR into `main`.

**Status: work in progress.** The decision core, git operations, simulator and
tests are here; the Modal Worker is being built.

## Layout

| Path | What |
|---|---|
| `factory/core.py` | ticket + PR state → next action; keyword rules; the decision (AI proposes, code proposes, code decides) |
| `factory/gitops.py` | git steps: branch, apply Claude's patch, push, land one at a time, revert, sync with `main` |
| `factory/linear_import.py` | imports the starter's `tickets/tickets.csv` into a Linear team (safe to re-run) |
| `sim/` | fault-injecting simulator of the whole design (lost and duplicate webhooks, crashes, races) |
| `smoke/` | checks of the Modal assumptions against the real service |
| `tests/` | unit, real-git and simulation tests |

See [TESTING.md](TESTING.md) to run everything locally.
