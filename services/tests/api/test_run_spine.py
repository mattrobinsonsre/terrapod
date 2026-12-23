"""The run spine for a configure operation (#1988, #1973).

A configure is a `Run` carrying `is_configure`, not its own object type (#1974,
settled 2026-10-16), so the spine is a vocabulary rather than a new lifecycle:
a flag, a `configuring` status between `applying` and `applied`, the timestamps
that make it legible, and a fold so the frozen TFE surface can still represent
a run that is in it.

**Nothing can create a configure run yet, deliberately** -- #1974 owns
triggering and #1972 owns executing -- so these tests drive the machinery
directly rather than end to end. That is the honest boundary and it is stated
here so a reader does not go looking for a dispatch test that would be lying.

The gates matter more than the behavioural tests, because the defect this
feature invites is DRIFT: four separate places independently decided what a
phase is, and a fifth derived one from two statuses. Every one of them was
correct while there were two phases.
"""

from __future__ import annotations

import ast
import pathlib
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.api.routers import runs as runs_router
from terrapod.api.routers.runs import (
    _TFE_STATUS_FOLD,
    _apply_status,
    _reported_run_status,
    _run_json,
)
from terrapod.auth.runner_tokens import RUNNER_PHASES
from terrapod.services import run_reconciler, run_service, workspace_settings
from terrapod.services.run_reconciler import _phase_of
from terrapod.services.run_service import (
    LIVE_STATES_FOR_PHASE,
    TERMINAL_STATES,
    VALID_TRANSITIONS,
    PlanOnlyConfigureConflict,
    refuse_plan_only_configure,
)
from terrapod.storage.keys import (
    apply_log_key,
    compare_log_key,
    configure_log_key,
    deploy_log_key,
    plan_log_key,
)
from tests.post_plan_stubs import stub_run_lifecycle_task_stages

NOW = datetime.now(UTC)


def _run(status="configuring", **kw):
    run = MagicMock()
    run.id = uuid.uuid4()
    run.status = status
    run.workspace_id = uuid.uuid4()
    # Every timestamp explicit: an UNSET MagicMock attribute is TRUTHY, and
    # `_apply_status` now reads `configure_started_at`, so a fixture that
    # leaves it out silently reports every errored run as "apply succeeded,
    # configure failed".
    for f in (
        "plan_started_at",
        "plan_finished_at",
        "apply_started_at",
        "apply_finished_at",
        "configure_started_at",
        "configure_finished_at",
        # The Helm pair's own clocks (#2939). Explicit for the reason the six
        # above are: an UNSET MagicMock attribute is TRUTHY, and `_phase_of`
        # now reads every `*_started_at` to resolve a cancelled run's phase --
        # so a fixture that left them out would make every such run resolve to
        # the LAST phase in its sequence.
        "compare_started_at",
        "compare_finished_at",
        "deploy_started_at",
        "deploy_finished_at",
    ):
        setattr(run, f, kw.get(f))
    # The run's own recorded shape (#2939). Explicit and defaulting to None --
    # the pre-#2939 reading -- so a fixture that says nothing gets exactly the
    # legacy behaviour `run_phase_sequence` derives from the two flags below.
    run.phase_sequence = kw.get("phase_sequence")
    run.is_configure = kw.get("is_configure", False)
    # Explicit for the same reason the timestamps above are: it is UNSET-truthy
    # otherwise, and `_reported_run_status` reads it to decide whether a `queued`
    # run folds to `plan_queued` or to `apply_queued` (#2378) -- so a fixture
    # that leaves it out makes every queued run look like a standalone configure.
    run.configure_after_apply = kw.get("configure_after_apply", False)
    run.error_message = ""
    run.source = "tfe-api"
    return run


# ───────────────────────── the fold, as a contrast ─────────────────────────


class TestTheFoldAppliesToTheFrozenSurfaceOnly:
    """The property is a RELATIONSHIP between two surfaces.

    A test that builds one of them passes whichever way the fold is written,
    including not written at all -- so every assertion here is a pair.

    **This class used to be named for `configuring` being the ONLY fold, and
    parametrised a hardcoded list of "every other status" to prove it.** That
    premise died with #2378, which added `canceling` and `queued` -- both had
    been going out verbatim and neither is a `tfe.RunStatus`, so a `go-tfe`
    client's `switch r.Status` fell through every case. A hardcoded list is why
    this file had to be edited to accept a correct change; the membership is
    DERIVED from `_TFE_STATUS_FOLD` now, so a legitimate new entry does not
    break it and an illegitimate one still does.
    """

    def test_the_same_run_reads_differently_per_surface(self):
        run = _run("configuring")
        assert _reported_run_status(run, tfe=False) == "configuring", (
            "the native API must report the real status; folding there would hide a "
            "phase the UI, provider and MCP are supposed to show"
        )
        assert _reported_run_status(run, tfe=True) == "applying", (
            "`/api/tfe/v2` is frozen and go-tfe switches on a fixed status set, so a "
            "value it does not know is treated as unrecognised"
        )

    def test_an_unfolded_status_is_identical_on_both_surfaces(self):
        """Derived, not listed: every stored status the fold does not name must
        read byte-identically on both prefixes. That is the half which keeps the
        fold from quietly widening -- an entry added without being added to
        `_TFE_STATUS_FOLD` would change the native surface too."""
        stored = set(VALID_TRANSITIONS) | set().union(*VALID_TRANSITIONS.values())
        unfolded = sorted(stored - set(_TFE_STATUS_FOLD))
        assert unfolded, "the fold cannot name every status"
        for status in unfolded:
            run = _run(status)
            assert _reported_run_status(run, tfe=False) == status, status
            assert _reported_run_status(run, tfe=True) == status, status

    def test_every_folded_status_actually_differs(self):
        """And the other direction, which a no-op entry would slip past: a status
        IN the fold must read differently on the two surfaces. An entry mapping a
        status to itself would be decorative, and would read as deliberate."""
        for status, folded in _TFE_STATUS_FOLD.items():
            assert folded != status, f"{status!r} folds to itself, which buys nothing"
            run = _run(status)
            assert _reported_run_status(run, tfe=False) == status
            assert _reported_run_status(run, tfe=True) == folded

    def test_the_serializer_folds_too(self):
        run = _run("configuring")
        native = _run_json(run, engine="terraform", tfe=False)["data"]["attributes"]["status"]
        tfe = _run_json(run, engine="terraform", tfe=True)["data"]["attributes"]["status"]
        assert (native, tfe) == ("configuring", "applying")

    def test_the_apply_sub_resource_stays_running_through_a_configure(self):
        """The concatenation design, and not an approximation.

        From the CLI's side the configure IS part of the apply, so the apply
        reads `running` until the whole run is terminal. `_apply_status` ends
        in `return s`, so an unlisted status would be handed to go-tfe
        verbatim -- and `configuring` is not a value it can switch on.
        """
        assert _apply_status(_run("configuring", apply_started_at=NOW)) == "running"


class TestTheFoldIsPassedAtEveryCallSite:
    """`tfe` is required with no default, and this is why.

    #1536 set the precedent: `engine` is required because a default is how a
    Pulumi run came to be reported as a Terraform one. Either default here is
    wrong in a way nothing would catch -- False leaks a status go-tfe cannot
    switch on, True hides the real one from the native API.
    """

    def test_every_run_json_call_passes_tfe(self):
        tree = ast.parse(pathlib.Path(runs_router.__file__).read_text())
        missing, total = [], 0
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            if fn.name == "_run_json":
                continue
            for call in ast.walk(fn):
                if isinstance(call, ast.Call) and "_run_json" in ast.unparse(call.func):
                    total += 1
                    if "tfe" not in {k.arg for k in call.keywords}:
                        missing.append(f"{fn.name}:{call.lineno}")
        assert total >= 8, f"found only {total} `_run_json` call sites; the gate has drifted"
        assert not missing, f"these serialize a run without saying which surface asked: {missing}"

    def test_the_two_native_callers_are_the_runner_protocol_ones(self):
        """`tfe=False` is correct for exactly two callers, and naming them is
        the point: a route handler that hardcoded False would be a silent leak
        of `configuring` onto the frozen surface."""
        tree = ast.parse(pathlib.Path(runs_router.__file__).read_text())
        hardcoded_false = set()
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef) or fn.name == "_run_json":
                continue
            for call in ast.walk(fn):
                if not (isinstance(call, ast.Call) and "_run_json" in ast.unparse(call.func)):
                    continue
                for k in call.keywords:
                    # The VALUE, not merely that it is a literal (#2425 §2.2).
                    # `isinstance(..., ast.Constant)` alone collects `tfe=True`
                    # into a set called `hardcoded_false`, so flipping
                    # `next_run`'s argument left this assertion satisfied -- and
                    # the runner protocol would then receive the TFE-folded
                    # `applying` where the listener needs the real `configuring`.
                    if k.arg == "tfe" and isinstance(k.value, ast.Constant):
                        assert k.value.value is False, (
                            f"{fn.name}:{call.lineno} hardcodes `tfe={k.value.value!r}`. Only "
                            "`False` may be hardcoded, and only by the runner-protocol "
                            "endpoints: `True` here serves the frozen surface's folded "
                            "status to the runner, which cannot act on it."
                        )
                        hardcoded_false.add(fn.name)
        assert hardcoded_false == {"next_run", "update_run_status"}, (
            "only the runner-protocol endpoints may hardcode the surface; a route handler "
            f"must derive it from the request. Found: {sorted(hardcoded_false)}"
        )


# ────────────────────────────── the state machine ──────────────────────────


class TestConfiguringSitsBetweenApplyingAndApplied:
    def test_the_composite_path_exists_and_the_run_does_not_go_terminal_first(self):
        assert "configuring" in VALID_TRANSITIONS["applying"]
        assert "applied" in VALID_TRANSITIONS["configuring"]
        # The whole mechanism: `_serve_log` closes the apply stream when the
        # RUN is terminal, so a non-terminal `configuring` keeps the CLI
        # attached through the configure and delivers the composite result.
        assert "configuring" not in TERMINAL_STATES

    def test_a_standalone_configure_enters_from_queued(self):
        assert "configuring" in VALID_TRANSITIONS["queued"]

    def test_a_failed_apply_is_not_followed_by_a_configure(self):
        """#1407 point 1a, as a property of the table rather than a comment."""
        assert "configuring" not in VALID_TRANSITIONS.get("errored", set())
        assert "configuring" not in VALID_TRANSITIONS["planned"]

    def test_a_configure_in_flight_cancels_through_canceling(self):
        """Not straight to `canceled`: a configure is mutating hosts, so the
        terminal has to come from the observed Job outcome."""
        assert "canceling" in VALID_TRANSITIONS["configuring"]
        assert "canceled" not in VALID_TRANSITIONS["configuring"]
        assert "configuring" not in run_service.PRE_EXECUTION_STATES

    def test_a_configure_run_ends_in_the_runs_own_terminal_states(self):
        """#1973 decided `succeeded`/`failed`/`canceled` under the superseded
        independent-operation shape; a Run has its own vocabulary (#1974).

        Widened for #2939: a configure can now also hand over to a compare, and
        can be UNCLAIMED back to whichever status it was claimed from. What the
        test is about is unchanged -- that no invented terminal creeps in -- so
        the edges are enumerated and the invented names still refused.
        """
        assert VALID_TRANSITIONS["configuring"] <= (
            TERMINAL_STATES | {"canceling", "comparing", "applying", "queued"}
        )
        for invented in ("succeeded", "failed", "configured"):
            assert invented not in VALID_TRANSITIONS["configuring"]
            assert invented not in TERMINAL_STATES

    def test_there_is_no_second_success_terminal(self):
        """`applied` means applied, configured AND deployed (#2939).

        The epic's working inventory named `deployed` as a fourth new state.
        Adding it would have meant teaching a second success terminal to
        `TERMINAL_STATES`, the TFE fold, run triggers, notifications, drift and
        `run_actions` -- and every existing consumer keying on `applied` as
        success would have silently stopped seeing Helm runs. `configuring ->
        applied` had already decided this question the same way.
        """
        assert "deployed" not in TERMINAL_STATES
        assert "deployed" not in VALID_TRANSITIONS
        assert "applied" in VALID_TRANSITIONS["deploying"]
        assert TERMINAL_STATES == {"applied", "errored", "discarded", "canceled"}


class TestTheConfigureTimestamps:
    @pytest.fixture(autouse=True)
    def _stub_post_plan_task_stages(self):
        """`create_run` and `transition_run` reserve and cancel a post-plan task
        stage now that `runs.tfe_post_plan_decisions` defaults on (#2425). These
        tests drive the run lifecycle against a narrow mocked DB and have no
        opinion about stages, so the side effect is stubbed rather than modelled
        -- see `tests/post_plan_stubs.py` for why, and for where it IS covered."""
        with stub_run_lifecycle_task_stages():
            yield

    async def test_entering_configuring_stamps_the_start(self):
        db = AsyncMock(spec=AsyncSession)
        run = _run("applying", apply_started_at=NOW)
        await run_service.transition_run(db, run, "configuring")
        assert run.configure_started_at is not None, (
            "the start stamp is what lets `_apply_status` tell a failed apply from a "
            "failed configure, so it must be set BEFORE anything can fail"
        )
        assert run.configure_finished_at is None

    async def test_the_terminal_stamps_the_finish(self):
        db = AsyncMock(spec=AsyncSession)
        run = _run("configuring", apply_started_at=NOW, configure_started_at=NOW)
        await run_service.transition_run(db, run, "applied")
        assert run.configure_finished_at is not None

    async def test_a_run_with_no_configure_gets_neither_stamp(self):
        """The contrast: a terraform/tofu run is untouched by any of this."""
        db = AsyncMock(spec=AsyncSession)
        run = _run("applying", apply_started_at=NOW)
        await run_service.transition_run(db, run, "applied")
        assert run.configure_started_at is None
        assert run.configure_finished_at is None


# ───────────────────────── one definition of a phase ───────────────────────


class TestEveryPlaceThatDecidesWhatAPhaseIsAgrees:
    """The drift this feature invites, gated rather than hoped for.

    Four places independently enumerated the phases and a fifth derived one
    from two statuses. Every one was correct while there were two.
    """

    def test_the_token_phases_and_the_live_states_are_the_same_set(self):
        assert set(RUNNER_PHASES) == set(LIVE_STATES_FOR_PHASE), (
            "a phase a token can claim but that has no live state fails every check that "
            "asks whether the token is still valid; the reverse mints nothing"
        )

    def test_the_reconciler_derives_the_phase_rather_than_restating_it(self):
        """`_phase_of` takes the RUN now (#2939), not a bare status.

        It had to: it used to end `return "apply"` for `canceling` and the
        terminals, conceding in its own comment that a status alone cannot say
        which phase was in flight. Survivable while `apply` was the last
        mutating phase; with a deploy in the sequence the default fetches the
        wrong log and revokes Vault leases under the wrong record.
        """
        for phase, states in LIVE_STATES_FOR_PHASE.items():
            for status in states:
                if status in ("confirmed", "deploy_confirmed"):
                    continue  # pre-claim; no Job exists to reconcile
                run = _run(status=status)
                assert _phase_of(run) == phase, (
                    f"the reconciler maps {status!r} to {_phase_of(run)!r}, not {phase!r} -- "
                    "a configure Job read as an apply fetches the wrong log and revokes "
                    "leases under the wrong record"
                )

    def test_a_cancelled_run_resolves_to_the_phase_that_was_IN_FLIGHT(self):
        """The case the old `return "apply"` got wrong, in both directions.

        `canceling` maps to no live phase, so the clocks decide -- the last
        phase to have stamped a start. Asserted for a cancelled deploy, which
        the default would have read as an apply, and for a cancelled plan,
        which it would have read as an apply too.
        """
        deploy = _run(
            status="canceling",
            plan_started_at=NOW,
            apply_started_at=NOW,
            deploy_started_at=NOW,
            phase_sequence=["plan", "apply", "compare", "deploy"],
        )
        assert _phase_of(deploy) == "deploy"

        plan = _run(status="canceling", plan_started_at=NOW)
        assert _phase_of(plan) == "plan"

    def test_a_run_whose_phase_cannot_be_told_RAISES(self):
        """No guess. The old default answered `apply` for anything unlisted."""
        with pytest.raises(ValueError, match="cannot tell which phase"):
            _phase_of(_run(status="canceling"))

    def test_the_reconciler_derives_no_phase_from_an_inline_conditional(self):
        """An AST check, not a text match.

        A text match on the old expression finds `_phase_of`'s own docstring,
        which quotes it as history -- the recorded trap where the comment
        explaining a removal defeats the gate against it coming back. So this
        looks for the SHAPE: a conditional whose two arms are phase names.
        """
        from terrapod.services import run_reconciler

        tree = ast.parse(pathlib.Path(run_reconciler.__file__).read_text())
        phases = set(LIVE_STATES_FOR_PHASE)
        offenders = [
            f"line {n.lineno}: {ast.unparse(n)}"
            for n in ast.walk(tree)
            if isinstance(n, ast.IfExp)
            and {
                getattr(n.body, "value", None),
                getattr(n.orelse, "value", None),
            }
            <= phases
        ]
        assert not offenders, (
            "a phase is being derived from an inline conditional rather than from "
            f"`LIVE_STATES_FOR_PHASE`, so a third phase is invisible to it: {offenders}"
        )

    def test_the_vault_lease_service_knows_every_phase(self):
        from terrapod.services.vault_lease_service import _PHASES

        assert set(_PHASES) == set(LIVE_STATES_FOR_PHASE), (
            "a phase missing here is not refused -- its leases are simply never revoked "
            "when the Job ends, which is the quiet direction"
        )

    def test_the_runner_config_accepts_every_phase(self):
        import dataclasses
        from typing import get_args, get_type_hints

        from terrapod.runner.runner_config import RunnerConfig

        # A frozen dataclass, so the Literal comes off the resolved type hints
        # rather than pydantic's `model_fields`.
        field = next(f for f in dataclasses.fields(RunnerConfig) if f.name == "phase")
        declared = set(get_args(get_type_hints(RunnerConfig)[field.name]))
        assert declared == set(LIVE_STATES_FOR_PHASE), (
            f"the runner accepts {sorted(declared)} but the state machine has "
            f"{sorted(LIVE_STATES_FOR_PHASE)}"
        )

    def test_there_is_a_log_key_per_phase(self):
        keys = {
            "plan": plan_log_key("ws", "run"),
            "apply": apply_log_key("ws", "run"),
            "configure": configure_log_key("ws", "run"),
            "compare": compare_log_key("ws", "run"),
            "deploy": deploy_log_key("ws", "run"),
        }
        assert set(keys) == set(LIVE_STATES_FOR_PHASE)
        # Derived from the phase set rather than a literal count, so a sixth
        # phase cannot quietly share a fifth phase's key.
        assert len(set(keys.values())) == len(LIVE_STATES_FOR_PHASE), (
            f"two phases share a log key: {keys}"
        )

    # ─── the claim sequence (#2768) ───

    def test_the_derived_claims_are_the_four_the_literal_list_named(self):
        """The refactor's no-behaviour-change property, and the ONLY place these
        four appear. `claim_next_run` used to carry them as a literal list whose
        correctness depended on its own order; they are now derived from
        `_PHASE_SEQUENCES`, and this asserts the derivation reproduces exactly
        what the list said, in the order it said it.

        A deliberate change to the claim order has to edit this test, which is
        the point: it should not be possible to change it by accident."""
        assert run_service.claim_tuples() == [
            # The four the literal list named, in the order it named them.
            # #2939 restructured how the predecessor is DERIVED and this is the
            # no-behaviour-change property: the first four are byte-identical.
            ("queued", "plan", "planning"),
            ("confirmed", "apply", "applying"),
            ("queued", "configure", "configuring"),
            ("applying", "configure", "configuring"),
            # The Helm pair's four, appended rather than interleaved so this
            # diff stays reviewable. `compare` has THREE predecessors, which is
            # why the declared `(predecessor, claimed)` pair had to go.
            ("queued", "compare", "comparing"),
            ("deploy_confirmed", "deploy", "deploying"),
            ("applying", "compare", "comparing"),
            ("configuring", "compare", "comparing"),
        ]

    def test_the_predecessor_is_derived_and_a_gate_is_never_skipped(self):
        """`_claim_predecessor`'s three rules, and the one that must come first.

        A gated phase is claimed out of its gate's cleared status, NOT out of
        its predecessor's -- so the gate rule has to be checked before the
        follows-the-previous-phase rule, or `apply` would be claimed straight
        out of `planning` and the confirm skipped entirely.
        """
        for sequence in run_service._PHASE_SEQUENCES:
            for position, phase in enumerate(sequence):
                predecessor = run_service._claim_predecessor(sequence, position)
                if phase in run_service._GATE_CLEARED_STATUS:
                    assert predecessor == run_service._GATE_CLEARED_STATUS[phase], (
                        f"{phase!r} in {sequence!r} is claimed out of {predecessor!r}, "
                        "skipping its review gate"
                    )
                elif position == 0:
                    assert predecessor == "queued"
                else:
                    assert predecessor == run_service._PHASE_CLAIM[sequence[position - 1]]

    def test_a_gated_phase_is_never_first_in_a_sequence(self):
        """Rule 1 returns `queued` unconditionally, so this is what keeps it safe."""
        for sequence in run_service._PHASE_SEQUENCES:
            assert sequence[0] not in run_service._GATE_CLEARED_STATUS, (
                f"{sequence!r} opens with a gated phase, which would be claimed out of "
                "`queued` with nobody having approved it"
            )

    def test_the_phase_sequence_comes_from_the_capability_booleans(self):
        """#2768's first acceptance item: derived, not enumerated.

        The two settings that decide what a workspace does (#1966) are the only
        input, so a shape cannot be written down beside them and drift."""
        assert run_service.phase_sequence(plan_apply_enabled=True, configure_enabled=False) == (
            "plan",
            "apply",
        )
        assert run_service.phase_sequence(plan_apply_enabled=False, configure_enabled=True) == (
            "configure",
        )
        assert run_service.phase_sequence(plan_apply_enabled=True, configure_enabled=True) == (
            "plan",
            "apply",
            "configure",
        )
        # The third capability (#2939), and the ORDER is the thing being
        # pinned: `compare` follows `configure` rather than preceding it,
        # because a gap-filling configure can be a prerequisite of a deploy.
        assert run_service.phase_sequence(
            plan_apply_enabled=False, configure_enabled=False, helm_enabled=True
        ) == ("compare", "deploy")
        assert run_service.phase_sequence(
            plan_apply_enabled=True, configure_enabled=True, helm_enabled=True
        ) == ("plan", "apply", "configure", "compare", "deploy")
        assert run_service.phase_sequence(
            plan_apply_enabled=True, configure_enabled=False, helm_enabled=True
        ) == ("plan", "apply", "compare", "deploy")

    def test_the_shapes_are_exactly_the_cross_product_of_the_booleans(self):
        """The gate against a hand-written row creeping back in.

        Derived on both sides -- the expected set comes from the booleans, not
        from a list here -- so adding a literal to `_PHASE_SEQUENCES` fails, which
        is the thing #2768 exists to prevent rather than to re-shape."""
        from itertools import product

        expected = tuple(
            seq
            for seq in (
                run_service.phase_sequence(
                    plan_apply_enabled=pa, configure_enabled=cf, helm_enabled=hl
                )
                for pa, cf, hl in product((True, False), repeat=3)
            )
            if seq
        )
        assert set(run_service._PHASE_SEQUENCES) == set(expected), (
            f"_PHASE_SEQUENCES holds {run_service._PHASE_SEQUENCES}, but the booleans "
            f"produce {expected} -- a shape written down rather than derived"
        )

    def test_a_workspace_with_neither_operation_has_no_phases(self):
        """And is refused where the value is SET, not here.

        `phase_sequence` stays a total function of its inputs: the empty tuple is
        the honest answer, and `validate_operations` is what stops a workspace
        ever holding it."""
        assert (
            run_service.phase_sequence(
                plan_apply_enabled=False, configure_enabled=False, helm_enabled=False
            )
            == ()
        )
        with pytest.raises(ValueError):
            workspace_settings.validate_operations(plan_apply=False, configure=False, helm=False)
        assert () not in run_service._PHASE_SEQUENCES

    def test_a_workspace_declaring_only_helm_is_accepted(self):
        """The capability is a third operation, so it satisfies the invariant
        on its own -- the same way `configure_enabled` does (#2939)."""
        workspace_settings.validate_operations(plan_apply=False, configure=False, helm=True)

    def test_the_helm_argument_is_required(self):
        """A default of False would make any call site that forgot it refuse a
        legitimate Helm-only workspace, naming two fields the caller never
        touched. Required makes a forgotten site a TypeError instead."""
        with pytest.raises(TypeError):
            workspace_settings.validate_operations(plan_apply=False, configure=False)

    def test_every_phase_has_a_claim_row_and_every_claim_row_is_a_phase(self):
        assert set(run_service._PHASE_CLAIM) == set(RUNNER_PHASES), (
            "a phase with no claim row can never be claimed, so a run carrying it "
            "sits for ever; a claim row for no phase mints a token nothing accepts"
        )

    def test_every_phase_appears_in_some_run_shape(self):
        """A phase with a claim row but in no sequence is unreachable -- the
        flag-nothing-reads shape, one level along."""
        in_a_sequence = {p for seq in run_service._PHASE_SEQUENCES for p in seq}
        assert in_a_sequence == set(run_service._PHASE_CLAIM), (
            f"phases in no run shape: {sorted(set(run_service._PHASE_CLAIM) - in_a_sequence)}; "
            f"shapes naming an unclaimable phase: {sorted(in_a_sequence - set(run_service._PHASE_CLAIM))}"
        )

    def test_a_run_shape_claims_each_of_its_phases_exactly_once(self):
        """Within one shape the claims must be distinct, or a run is claimable
        twice for the same phase from two different statuses."""
        for sequence in run_service._PHASE_SEQUENCES:
            claims = [
                (
                    run_service._claim_predecessor(sequence, position),
                    phase,
                    run_service._PHASE_CLAIM[phase],
                )
                for position, phase in enumerate(sequence)
            ]
            assert len(set(claims)) == len(claims), f"{sequence} claims something twice: {claims}"

    def test_every_shared_claim_status_is_discriminated_BY_SHAPE(self):
        """The failure the loop's own comment describes, asserted as a PROPERTY.

        "First matching tuple wins", so when two claims share a `target_status`
        something must separate them -- otherwise a standalone configure is
        claimed as a plan and a listener runs `tofu plan` against a directory of
        playbooks.

        **This used to be an AST check for a literal `target_status == "..."`
        branch, and #2939 replaced it with the thing it was standing in for.**
        An AST check asks whether a BRANCH EXISTS; the question is whether two
        claims can both match one run. Now that discrimination is derived from
        the run's own `phase_sequence`, the real property is directly
        checkable: for any two claims sharing a status, the shapes that produce
        them must be DISJOINT. That is strictly stronger -- it would fail on a
        branch that exists and does not separate -- and it cannot be satisfied
        by writing a comparison the loop does not act on.
        """
        by_status: dict[str, list[tuple[str, tuple[tuple[str, ...], ...]]]] = {}
        for predecessor, phase, _claimed in run_service.claim_tuples():
            by_status.setdefault(predecessor, []).append(
                (phase, run_service.shapes_producing(predecessor, phase))
            )

        assert run_service.shared_claim_statuses(), "no collisions at all -- gate is vacuous"

        for status, claims in by_status.items():
            for i, (phase_a, shapes_a) in enumerate(claims):
                for phase_b, shapes_b in claims[i + 1 :]:
                    overlap = set(shapes_a) & set(shapes_b)
                    assert not overlap, (
                        f"claims {status!r}->{phase_a!r} and {status!r}->{phase_b!r} both "
                        f"match shape(s) {sorted(overlap)}, so the first matching tuple wins "
                        "and a run is claimed for the wrong phase"
                    )

    def test_every_claim_a_LEGACY_run_can_reach_is_discriminated_too(self):
        """The NULL-`phase_sequence` branch has no shape to match on.

        A run created before #2939 falls back to the pre-#2939 predicates, so
        the collision argument above does not cover it. Only the four
        pre-#2939 claims have an entry -- the Helm claims deliberately have
        none, because a NULL column never matches the shape `IN` and no such
        replica could have created a Helm run -- and the two that share
        `queued` must be mutually exclusive, which `is_standalone_configure` and
        its negation are by construction.
        """
        legacy = run_service._LEGACY_SHAPE_DISCRIMINATOR
        assert set(legacy) == {
            ("queued", "plan"),
            ("queued", "configure"),
            ("confirmed", "apply"),
            ("applying", "configure"),
        }, "a legacy discriminator was added or removed without re-reading this gate"

        for predecessor, phase, _claimed in run_service.claim_tuples():
            if phase in ("compare", "deploy"):
                assert (predecessor, phase) not in legacy, (
                    f"{phase!r} has a legacy discriminator, but no pre-#2939 replica could "
                    "have created a run with Helm phases"
                )

    def test_the_claim_reads_the_runs_own_shape_rather_than_its_workspaces(self):
        """A standalone configure on a composite-capable workspace does ONLY the
        configure, so its recorded shape must be `(configure,)` -- otherwise it
        matches the plan claim and gets `tofu plan` over a directory of
        playbooks (#2939)."""

        class _WS:
            plan_apply_enabled = True
            configure_enabled = True
            helm_enabled = True

        standalone = run_service.resolved_phase_sequence(
            _WS(), is_configure=True, configure_after_apply=False
        )
        assert standalone == ("configure",)
        assert standalone not in run_service.shapes_producing("queued", "plan")

        composite = run_service.resolved_phase_sequence(
            _WS(), is_configure=True, configure_after_apply=True
        )
        assert composite == ("plan", "apply", "configure", "compare", "deploy")

        # F12's per-run "just the first two phases" drops the configure and
        # keeps the Helm pair, which is what the workspace still declares.
        ordinary = run_service.resolved_phase_sequence(
            _WS(), is_configure=False, configure_after_apply=False
        )
        assert ordinary == ("plan", "apply", "compare", "deploy")


# ─────────────────────────── plan_only is refused ──────────────────────────


class TestPlanOnlyIsRefusedOnAConfigureRun:
    @pytest.mark.parametrize(
        ("plan_only", "is_configure", "refused"),
        [
            (False, False, False),
            (True, False, False),
            (False, True, False),
            (True, True, True),
        ],
    )
    def test_only_the_combination_is_refused(self, plan_only, is_configure, refused):
        """A contrast across all four states, because refusing too much is the
        other failure: `plan_only` alone is the ordinary speculative plan every
        pull request makes, and refusing it would break every one of them."""
        if refused:
            with pytest.raises(PlanOnlyConfigureConflict):
                refuse_plan_only_configure(plan_only=plan_only, is_configure=is_configure)
        else:
            refuse_plan_only_configure(plan_only=plan_only, is_configure=is_configure)

    def test_it_subclasses_value_error(self):
        """So every HTTP surface that already turns a ValueError into a 4xx
        keeps working without learning a new type."""
        assert issubclass(PlanOnlyConfigureConflict, ValueError)

    def test_the_chokepoint_calls_it(self):
        """`create_run` is the only `Run` constructor on the live path, so one
        check there cannot be routed around -- the #2116 shape."""
        src = pathlib.Path(run_service.__file__).read_text()
        fn = next(
            n
            for n in ast.walk(ast.parse(src))
            if isinstance(n, ast.AsyncFunctionDef) and n.name == "create_run"
        )
        calls = [
            c
            for c in ast.walk(fn)
            if isinstance(c, ast.Call) and "refuse_plan_only_configure" in ast.unparse(c.func)
        ]
        assert len(calls) == 1, "create_run does not refuse the combination exactly once"
        passed = {k.arg for k in calls[0].keywords}
        assert passed == {"plan_only", "is_configure"}, (
            f"the rule is handed {sorted(passed)}; it needs both options to decide"
        )


class TestTheReconcilerSupervisesEveryExecutingState:
    """The query that picks up live runs must cover every state a phase can
    occupy, or a phase is added to the state machine and supervised by nothing.

    This gate exists because the query was a literal
    `["planning", "applying", "configuring", "canceling"]` and #2939 added two
    more states without it -- so a stuck compare or deploy Job would have sat
    live for ever: no Job-status check, no stale timeout, no unschedulable
    handling. The literal's own comment already carried the argument against
    itself, saying `configuring` is there "or nothing supervises a configure".

    A floor is no use here -- `len(states) >= 4` is as true at six as at four,
    which is exactly how the gap arose -- so this is an equality against the
    set the state machine itself declares.
    """

    def test_the_query_is_derived_from_EXECUTING_STATES(self):
        src = pathlib.Path(run_reconciler.__file__).read_text()
        tree = ast.parse(src)
        fn = next(
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.AsyncFunctionDef) and n.name == "reconcile_runs"
        )
        in_calls = [
            c
            for c in ast.walk(fn)
            if isinstance(c, ast.Call)
            and isinstance(c.func, ast.Attribute)
            and c.func.attr == "in_"
            and "Run.status" in ast.unparse(c.func.value)
        ]
        assert len(in_calls) == 1, (
            f"reconcile_runs has {len(in_calls)} `Run.status.in_(...)` filters; "
            "the supervising set must be decided in exactly one place"
        )
        argument = ast.unparse(in_calls[0].args[0])
        assert "EXECUTING_STATES" in argument, (
            f"the supervising query filters on {argument} -- a literal list, so a "
            "new phase is supervised by nothing until somebody remembers this line. "
            "Derive it from run_service.EXECUTING_STATES."
        )

    def test_every_executing_state_has_a_phase_clock(self):
        """Derived the other way round: whatever the query picks up reaches
        `_phase_start_of`, which raises on a status it cannot place. So the two
        sets have to agree, and this fails if a state joins one and not both."""
        for status in sorted(run_service.EXECUTING_STATES):
            run = _run(status=status)
            # `canceling` is placed by its clocks rather than by its name, so
            # give it one to read.
            run.apply_started_at = NOW
            try:
                run_reconciler._phase_start_of(run)
            except ValueError as exc:  # pragma: no cover - the failure path
                raise AssertionError(
                    f"{status!r} is supervised by the reconciler and has no phase "
                    f"clock, so every cycle raises on it: {exc}"
                ) from exc
