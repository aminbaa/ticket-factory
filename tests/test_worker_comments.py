from factory.core import V, Verdict, rule_floor
from factory.worker import decision_comment

AUTH = "A header that is present but not in the form Bearer <token> returns a clearer 401."


def test_auth_escalation_names_the_platform_team_even_if_ai_mentions_people_ops():
    rule = rule_floor(AUTH)
    tri = Verdict(V.BUILD, (), ("No personal data involved, so no People Operations escalation applies.",))
    v = Verdict(V.ESCALATE, (), rule.reasons + tri.reasons)
    text = decision_comment(v, {"summary": "s"}, rule, None, tri, 1, False)
    assert "platform team" in text and "People Operations" not in text.split("**Why:**")[0]


def test_refused_parts_listed_once_and_losing_side_reasons_left_out():
    rule = Verdict(V.BUILD, ("never weaken CI",), ("never weaken CI",))
    tri = Verdict(V.BUILD, ("Turning off the CI check.",), ("Clear bug fix.",))
    guard = Verdict(V.CLARIFY, (), ("too vague",))
    v = Verdict(V.CLARIFY, rule.refused_parts + tri.refused_parts, rule.reasons + guard.reasons + tri.reasons)
    text = decision_comment(v, {"summary": "s", "refused_parts": ["Turning off the CI check."]}, rule, guard, tri, 1, False)
    assert text.count("Turning off the CI check.") == 1
    assert "too vague" in text and "Clear bug fix." not in text


def test_a_ticket_in_main_closes_as_released_and_done_not_canceled():
    # Live bug: the landed -> released close checked for a `released` label nothing ever set.
    from factory.core import Action, Facts, Ticket, reconcile
    from factory.worker import close_outcome
    t = Ticket(id="AMI-5", text="x", label="landed")
    f = Facts(sandbox_running=False, pr_open=False, pr_ci=None, pr_review=None,
              landed_red=False, released=True, in_pre_merge=True)
    assert reconcile(t, f) == Action.CLOSE
    assert close_outcome(f.released) == {"label": "released", "comment": "Released to `main`. Closing.",
                                         "state_type": "completed"}
    assert close_outcome(False)["state_type"] == "canceled" and "label" not in close_outcome(False)


def test_a_rejected_ticket_says_a_person_rejected_it():
    from factory.worker import close_outcome
    out = close_outcome(False, rejected=True)
    assert out["state_type"] == "canceled" and "label" not in out
    assert out["comment"] == "**Rejected by a person.** Nothing was built. Closing."
    assert "reverted" in close_outcome(False, rejected=True, reverted=True)["comment"]
    assert close_outcome(False, refused=True)["comment"].startswith("**Refused**")
