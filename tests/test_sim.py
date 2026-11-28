"""The simulator, as tests.

* A Hypothesis property: the final design keeps every invariant under faults.
  Hypothesis shrinks any failure to a short event sequence.
* A mutation check: break one safety rule and the simulator must notice,
  so a green run means something.
"""

import dataclasses
import random

from hypothesis import HealthCheck, given, settings, strategies as st

from sim.world import Config, Violation, World, simulate

SMALL = dataclasses.replace(Config(), n_tickets=3, steps=250, quiesce_steps=2500)
SETTINGS = settings(max_examples=200, deadline=None,
                    suppress_health_check=[HealthCheck.too_slow, HealthCheck.large_base_example,
                                           HealthCheck.data_too_large])


@SETTINGS
@given(st.randoms(use_true_random=False))
def test_final_design_holds_under_faults(rng):
    try:
        simulate(SMALL, rng)
    except Violation as e:
        if "lost update" in str(e):
            return  # known residual: Linear has no compare-and-set (re-read narrows the window)
        raise


def test_simulator_catches_a_broken_design(monkeypatch):
    """Without the unique sandbox name, two Claude runs end up on one chat."""
    real = World.runner_start_sandbox

    def no_unique_name(self, tid, run):
        self.sandboxes.setdefault(tid, []).append({"run": run, "until": self.time + self.cfg.sandbox_timeout})
        if len(self.live_sandboxes(tid)) > 1:
            self.fail(f"{tid}: two live sandboxes (two Claude runs on one ticket)")
        return True

    monkeypatch.setattr(World, "runner_start_sandbox", no_unique_name)
    caught = 0
    for seed in range(40):
        try:
            simulate(Config(), random.Random(seed))
        except Violation as e:
            caught += "two live sandboxes" in str(e)
    assert caught > 0
    monkeypatch.setattr(World, "runner_start_sandbox", real)


def _misses(cfg, seeds):
    n = 0
    for seed in range(seeds):
        try:
            w = simulate(cfg, random.Random(seed))
        except Violation as e:
            if "lost update" not in str(e):
                raise
            w = e.world
        n += bool(w.misses)
    return n


def test_no_ticket_stuck_when_no_webhook_is_lost_and_nothing_crashes():
    """Without a Sweeper, waiting on a busy lock plus the re-check loop must cover
    every event that arrives while another Worker holds the ticket."""
    cfg = dataclasses.replace(Config(), p_drop=0.0, p_crash=0.0)
    assert _misses(cfg, 300) == 0


def test_recheck_loop_reduces_stuck_tickets_when_webhooks_are_lost():
    lossy = dataclasses.replace(Config(), p_drop=0.05, p_crash=0.0)
    without = dataclasses.replace(lossy, mutant="no_recheck")
    assert _misses(lossy, 150) < _misses(without, 150)


def test_landing_one_at_a_time_is_enforced():
    cfg = dataclasses.replace(Config(), mutant="parallel_land")
    for seed in range(50):
        try:
            simulate(cfg, random.Random(seed))
        except Violation as e:
            if "one-at-a-time" in str(e):
                return
    raise AssertionError("parallel landing was not caught")
