# Testing the factory locally

Everything runs as local processes: no Docker, no network, no Modal, no real Claude.

```bash
uv sync
uv run pytest                       # unit + real-git + simulation tests (~30 s)
uv run python -m sim.run --seeds 1000   # failures grouped by kind
uv run python -m sim.run --show 104     # replay one seed with its event log
uv run python -m sim.run --paths        # how each kind of ticket ends up
uv run python -m sim.run --mutant no_unique_sandbox   # a deliberate bug must be caught
uv run python -m sim.run --no-loss                    # no lost webhooks / crashes: nothing may get stuck
uv run python -m sim.run --p-drop 0.01 --p-crash 0.005  # how often the accepted risk bites
```

| Layer | File | What it covers |
|---|---|---|
| Decision core (pure) | `factory/core.py`, `tests/test_core.py` | keyword rules on ticket + replies, stricter-wins, fail-closed, round cap from Linear comments, approval used once, ticket-state table, what GitHub rejects |
| Git (real git, local bare origin) | `factory/gitops.py`, `tests/test_gitops.py` | clone/fetch, fixed branch, sandbox patch applied and pushed by the Worker, repeat push, landing one at a time, conflicts, release merge commit, main sync, revert + re-land |
| Simulation (final design) | `sim/world.py`, `sim/run.py`, `tests/test_sim.py` | Linear + GitHub webhooks -> Worker (one container per event: ticket + PR state -> action, re-check until nothing is left; the ticket's sandbox name is the lock; land/revert/close one at a time); sandbox gets a fresh copy, Worker pushes Claude's patch; no disk, no resumed chat, no PR reporter, no merge-queue service, no Sweeper, no KV store; every step yields at each external call; a seeded scheduler interleaves runs and injects dropped/duplicate webhooks, crashes, people acting, CI/review failures, red CI after landing, hotfixes on main; invariants checked always and at quiescence. A mutation test proves the simulator notices a broken design. |

Safety failures raise; accepted liveness gaps (a webhook lost while no Worker runs, a crashed Worker) are counted as misses, not failures.

Known residual: Linear has no compare-and-set, so a person's label change landing between the factory's re-read and its write can still be overwritten (about 1% of seeds). The real-git xfail documents a revert-and-reland hazard the final flow never triggers.

Fakes: Claude (triage verdicts incl. invalid JSON and non-zero exit, builds incl.
`.github/` edits and deleted tests), Linear, GitHub/CI/reviewer, and Modal
sandboxes (a sandbox name is unique while live, as in Modal client 1.6.4).
The keyword rules are also tested on the real ticket wording.

## Against the real services

`smoke/modal_smoke.py` (a few cents on Modal) checks that a second live sandbox
with the same name is refused, that the name frees on stop, and that a git patch
can be read out of a running sandbox. Pushing with the Worker's fine-grained
token was checked by hand: app changes are accepted, a `.github/workflows/`
change is rejected by GitHub.
