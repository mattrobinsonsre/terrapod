"""The two producers of "which gate can an override release" must agree (#2277).

`gate_override_service._holding` is authoritative: it queries each per-gate
service and is what the override verb and the four HTTP routes act on.
`vcs_status_comment._gate_overridable` re-derives the same rule as a pure
function over already-collected `GateVerdict`s, because the status comment has
the verdicts in hand and must not issue a second round of queries to render a
table.

They cannot share an implementation -- one is async and DB-backed, the other is
pure -- so this is the hardest shape of the one-rule-written-twice class: there
is nothing to extract. `_gate_overridable`'s own docstring says it decides "as
`gate_override_service._holding` decides", and until this file existed that
claim was enforced by nothing.

What a divergence costs, in the direction that matters: the comment offers
`terrapod override` on a gate the verb will refuse, or stays silent about one it
would release. Either way the two surfaces describe the same run differently,
which is exactly what `GateVerdict`'s own docstring says the shared vocabulary
exists to prevent.

So the gate is an EQUALITY between the two, over scenarios that exercise every
branch each one has -- not a check that each is individually self-consistent,
which is what their own tests already do.
"""

import uuid
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from terrapod.services import (
    ai_policy_service,
    policy_set_service,
    run_task_service,
    security_scan_service,
    vcs_status_comment,
)
from terrapod.services import gate_override_service as svc


def _run():
    """A run held at its post-plan gate -- the only state either producer is about."""
    return SimpleNamespace(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        status="planning",
        plan_finished_at=object(),
        plan_only=False,
    )


def _verdict(gate, *, passed=False, pending=False, final=False, boundary=""):
    return vcs_status_comment.GateVerdict(
        gate=gate,
        name=gate,
        passed=passed,
        enforcement="mandatory",
        pending=pending,
        final=final,
        boundary=boundary,
    )


#: `(id, service answers, the equivalent verdicts)`.
#:
#: `stage` is the post-plan run-task stage's status, or None for no stage. The
#: verdicts are what the collector would build from the same world -- that
#: correspondence is the thing under test, so each pair is written out rather
#: than derived from one side.
SCENARIOS = [
    (
        "nothing holds it",
        {"stage": None, "policy": False, "scan": False, "ai": False, "evaluation": False},
        (),
    ),
    (
        "policy alone",
        {"stage": None, "policy": True, "scan": False, "ai": False, "evaluation": False},
        (_verdict("policy"),),
    ),
    (
        "scan alone",
        {"stage": None, "policy": False, "scan": True, "ai": False, "evaluation": False},
        (_verdict("security-scan"),),
    ),
    (
        "a failed post-plan run task alone",
        {"stage": "failed", "policy": False, "scan": False, "ai": False, "evaluation": False},
        (_verdict("run-task", boundary="post_plan"),),
    ),
    (
        "policy and scan together",
        {"stage": None, "policy": True, "scan": True, "ai": False, "evaluation": False},
        (_verdict("policy"), _verdict("security-scan")),
    ),
    (
        "a ruled AI gate alone",
        {"stage": None, "policy": False, "scan": False, "ai": True, "evaluation": True},
        (_verdict("ai-policy"),),
    ),
    (
        "an UNRULED AI gate alone -- the AI route releases it, so it counts",
        {"stage": None, "policy": False, "scan": False, "ai": True, "evaluation": False},
        (_verdict("ai-policy", pending=True),),
    ),
    (
        "an unruled AI gate while policy also holds -- it does NOT count",
        {"stage": None, "policy": True, "scan": False, "ai": True, "evaluation": False},
        (_verdict("policy"), _verdict("ai-policy", pending=True)),
    ),
    (
        "an unruled AI gate while a post-plan stage is unresolved -- does NOT count",
        {"stage": "pending", "policy": False, "scan": False, "ai": True, "evaluation": False},
        (
            _verdict("run-task", pending=True, boundary="post_plan"),
            _verdict("ai-policy", pending=True),
        ),
    ),
    (
        "a RULED AI gate while policy also holds -- it does count",
        {"stage": None, "policy": True, "scan": False, "ai": True, "evaluation": True},
        (_verdict("policy"), _verdict("ai-policy")),
    ),
    (
        "a passed gate is never overridable",
        {"stage": None, "policy": False, "scan": False, "ai": False, "evaluation": False},
        (_verdict("policy", passed=True), _verdict("security-scan", passed=True)),
    ),
]


async def _holding_answer(run, answers):
    """`_holding`'s overridable set, with each per-gate service mocked."""
    stage = None
    if answers["stage"] is not None:
        stage = SimpleNamespace(status=answers["stage"])
    evaluation = object() if answers["evaluation"] else None
    with ExitStack() as st:
        st.enter_context(
            patch.object(run_task_service, "_existing_stage", AsyncMock(return_value=stage))
        )
        st.enter_context(
            patch.object(
                policy_set_service,
                "run_is_policy_blocked",
                AsyncMock(return_value=answers["policy"]),
            )
        )
        st.enter_context(
            patch.object(
                security_scan_service,
                "run_is_scan_blocked",
                AsyncMock(return_value=answers["scan"]),
            )
        )
        st.enter_context(
            patch.object(
                ai_policy_service,
                "run_is_held_by_ai_policy",
                AsyncMock(return_value=answers["ai"]),
            )
        )
        st.enter_context(
            patch.object(ai_policy_service, "get_evaluation", AsyncMock(return_value=evaluation))
        )
        overridable, _final = await svc._holding(MagicMock(), run)
    return set(overridable)


def _comment_answer(verdicts):
    """`_gate_overridable`'s view of the same world."""
    return {g.gate for g in verdicts if vcs_status_comment._gate_overridable(g, verdicts)}


class TestTheTwoProducersAgree:
    @pytest.mark.parametrize(
        ("answers", "verdicts"),
        [(a, v) for _id, a, v in SCENARIOS],
        ids=[i for i, _a, _v in SCENARIOS],
    )
    async def test_the_overridable_set_is_the_same(self, answers, verdicts):
        run = _run()
        assert await _holding_answer(run, answers) == _comment_answer(verdicts)

    def test_the_scenarios_exercise_both_sides(self):
        """A control: a table where every scenario expected nothing would pass
        vacuously, whatever either producer did.

        An EQUALITY on both counts rather than a floor on one. A floor catches the
        table being gutted and is blind to it GROWING -- and a scenario added
        without a thought about which side it exercises is exactly how a table
        drifts into covering one branch eleven times. Both numbers move only
        deliberately, and the split is the point: the empty cases are what pin
        "this gate is NOT overridable", which is the half a table of failures
        would never check.
        """
        nonempty = sum(1 for _id, _answers, v in SCENARIOS if _comment_answer(v))
        assert (nonempty, len(SCENARIOS) - nonempty) == (8, 3), (
            f"{nonempty} scenarios expect an overridable gate and "
            f"{len(SCENARIOS) - nonempty} expect none; the table is written for 8 and 3. "
            "If you added a scenario, update this deliberately -- and say which side it is."
        )
