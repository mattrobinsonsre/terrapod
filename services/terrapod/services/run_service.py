"""Run state machine and lifecycle management service."""

import json
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, func, not_, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from terrapod.api.metrics import (
    RUN_APPLY_DURATION,
    RUN_PLAN_DURATION,
    RUNS_CREATED,
    RUNS_TERMINAL,
    RUNS_TRANSITIONED,
)
from terrapod.db.models import (
    ConfigurationVersion,
    Run,
    RunTask,
    RunTrigger,
    StateVersion,
    TaskStage,
    VCSConnection,
    Workspace,
    now_utc,
)
from terrapod.logging_config import get_logger
from terrapod.services import (
    cloud_identity_resolver,
    github_service,
    gitlab_service,
    ha_role,
    pool_set,
    run_events,
    vcs_mergeability,
    workspace_settings,
)
from terrapod.services.notification_service import STATUS_TO_TRIGGER

# `PlanApplyNotEnabled` is re-exported deliberately. `create_run` is what raises
# it, so this is where a caller of `create_run` looks for it, and every one of the
# fifteen callers already imports this module -- so catching it costs them no new
# import. Sixteen call sites take it from here, which is what makes the re-export
# load-bearing rather than decorative. The rule itself lives next to
# `validate_operations` in `workspace_settings`, because that is where the
# declaration it enforces is validated on write.
#
# `WorkspaceLocked` is NOT re-exported, and that asymmetry is deliberate. It was,
# briefly, added here by analogy with its sibling (#1975) -- and nothing adopted
# it: all five consumers reach it as `workspace_settings.WorkspaceLocked`, because
# that is what the fan-out was written against. A re-export nothing reads is a
# second name for one thing, which is the flag-nothing-reads shape with an import
# in place of a flag; CodeQL flagged it as an unused import and was right
# (py/unused-import, alert 555). Take it from `workspace_settings`.
from terrapod.services.workspace_settings import PlanApplyNotEnabled  # noqa: F401

logger = get_logger(__name__)

# Conditional auto-apply (#1274). `never`/`always` are the historical
# boolean; `create`/`create_update` auto-apply only when the plan's shape is
# within the operator's declared comfort zone.
AUTO_APPLY_MODES = ("never", "always", "create", "create_update")

#: Modes whose decision needs the per-action counts, which are only parsed
#: once the plan JSON lands — strictly after the `plan-result` POST that
#: drives `complete_plan`. These defer to `evaluate_conditional_auto_apply`.
CONDITIONAL_AUTO_APPLY_MODES = ("create", "create_update")


def resolve_auto_apply_mode(obj: Any) -> str:
    """Resolve the effective auto-apply mode of a workspace, rule or run.

    `auto_apply_mode` is the whole of the setting (#2503). It used to sit
    beside an `auto_apply` boolean that was its projection, and this function
    composed the two — which is the composition that is gone, along with the
    column, because two columns for one setting let a caller state a
    contradiction and left this helper to resolve it.

    What survives is the direction it resolved in. A value this release does
    not recognise — an empty string, or a mode written by a newer replica
    mid-rolling-upgrade — reads as `never`, so the worst a skewed write can do
    is auto-apply LESS than the operator asked for, never more. Failing
    towards "a human looks at it" is the only safe direction for a setting
    that applies infrastructure changes unattended.

    `Run.auto_apply` is NOT this setting and is still a column: it records
    what one run decided, beside `auto_apply_declined_reason`. It is written
    from this function's answer at run creation and read directly.
    """
    mode = getattr(obj, "auto_apply_mode", None)
    return mode if mode in AUTO_APPLY_MODES else "never"


def plan_shape_permits_auto_apply(run: Run, mode: str) -> bool | None:
    """Does this run's plan satisfy `mode`?

    Returns None when the answer is not yet knowable — the plan JSON has not
    landed, or it failed to parse, so the counts are null. Callers must treat
    None as "do not auto-apply", not as a pass: a plan whose shape we cannot
    read is exactly the one a human should look at.

    A *replacement* is counted separately from a *destruction* by
    `plan_summary._count_changes` (it is the `{create, delete}` action pair),
    so both have to be zero or a recreate would sail through a naive
    "no destroys" check.
    """
    if mode not in CONDITIONAL_AUTO_APPLY_MODES:
        return None
    counts = (
        run.resource_additions,
        run.resource_changes,
        run.resource_destructions,
        run.resource_replacements,
    )
    if any(c is None for c in counts):
        return None
    additions, changes, destructions, replacements = counts
    if destructions or replacements:
        return False
    if mode == "create" and changes:
        return False
    # `additions` is deliberately unconstrained: an add-only plan of any size
    # is still add-only, and imports do not mutate infrastructure.
    _ = additions
    return True


def describe_plan_shape(run: Run) -> str:
    """Human-readable reason a conditional auto-apply declined, for the UI."""
    parts = []
    for label, value in (
        ("destroy", run.resource_destructions),
        ("replace", run.resource_replacements),
        ("update", run.resource_changes),
    ):
        if value:
            parts.append(f"{value} {label}{'s' if value != 1 else ''}")
    return ", ".join(parts) if parts else "plan shape unavailable"


# Valid state transitions
VALID_TRANSITIONS: dict[str, set[str]] = {
    "pending": {"queued", "canceled", "errored"},
    # `queued -> configuring` is a STANDALONE configure's entry, the twin of
    # `queued -> planning` (#1988). It does not pass through `confirmed`: the
    # settled design is that a configure has a default playbook and limit and
    # runs when asked, with nobody prompted (#1407 point 14), so there is no
    # plan to review and nothing to confirm. A configure that an operator
    # should have to approve is a gate on the trigger, which is #1974's.
    # `queued -> comparing` is a HELM-ONLY workspace's entry, the twin of
    # `queued -> configuring` (#2939). Whatever phase is FIRST in a run's
    # sequence is claimed out of `queued`, so a workspace declaring only
    # `helm_enabled` starts there exactly as a standalone configure does.
    "queued": {"planning", "configuring", "comparing", "canceled", "errored"},
    # `planning → queued` is the UNCLAIM: a listener claimed the run but the
    # API could not hand it a working environment — today, only a Vault that is
    # unreachable rather than misconfigured. Erroring instead would destroy
    # every queued run in the estate over a restart and leave an operator to
    # re-queue each by hand. The run goes back to the pool for the next claim.
    # `planning → discarded` is for a run HELD at a post-plan gate (#1725): its
    # plan has finished, but a run task, mandatory policy set or enforced scan
    # stopped it short of `planned`. It is a finished plan awaiting a decision,
    # so it can be discarded like a `planned` run -- see `is_held_at_gate`.
    "planning": {"planned", "errored", "canceled", "queued", "discarded"},
    # `planned → applied` is the no-op apply: when the plan reports
    # has_changes=False there is nothing for an apply Job to do and
    # no new state version to upload (tofu doesn't bump serial on a
    # zero-change apply, so the upload would 500 on the unique
    # constraint anyway). The reconciler short-circuits to applied
    # without launching a Job.
    #
    # `planned → applying` is that same no-op apply on a COMPOSITE (#2773),
    # and it exists because skipping the apply JOB and ending the RUN were
    # one thing only while `applied` was terminal for every run shape. A
    # composite's configure is claimed out of `applying` keyed on
    # `apply_finished_at`, so the no-op path has to reach that state rather
    # than step over it -- no apply Job is launched either way.
    "planned": {"confirmed", "applied", "applying", "discarded", "errored", "canceled"},
    # `confirmed → canceled` stays valid: the listener hasn't claimed
    # the run yet (the claim is atomic with `confirmed → applying`),
    # so there is no Job in flight to wait on. The cancel route picks
    # `canceled` for this branch.
    "confirmed": {"applying", "canceling", "canceled", "errored"},
    # `applying → canceled` is intentionally NOT included. Once an
    # apply Job is in flight, a cancel goes through `canceling` so the
    # reconciler can resolve the terminal from observable Job outcome
    # (state-version present → applied; clean kill → canceled;
    # otherwise → errored).
    # `applying → confirmed` is the apply-phase UNCLAIM, the twin of
    # `planning → queued`: the claim is `confirmed → applying`, so a claim the
    # API cannot serve (an unreachable Vault) is undone by going back to
    # `confirmed`, where the next listener picks it up. No Job has launched.
    # `applying -> configuring` is the COMPOSITE: the apply landed and the
    # configure follows (#1988). The run deliberately does NOT go terminal in
    # between, which is the whole mechanism -- `_serve_log` closes the apply
    # stream when the RUN is terminal rather than when the apply ends, so the
    # CLI stays attached through the configure and reads the composite result
    # with no change to that rule. A failed apply is not followed by a
    # configure (#1407 point 1a), so there is no `errored -> configuring`.
    # `applying -> comparing` is the hand-over on a Helm workspace with NO
    # configure (#2939) -- the same edge as `applying -> configuring` and for
    # the same reason. Which of the two a given run takes is decided by its own
    # `phase_sequence`, not by the table: both edges are valid here and the
    # claim's discriminator is what picks one.
    "applying": {"applied", "configuring", "comparing", "canceling", "errored", "confirmed"},
    # `configuring -> applied` is what makes `applied` mean applied AND
    # configured, which is the honest meaning for a run carrying both and is
    # what run triggers, notifications and drift all want to fire after
    # (decided 2026-10-07). `configuring -> canceling` rather than straight to
    # `canceled` for the same reason as `applying`: a configure in flight is
    # mutating hosts, so the terminal has to come from the observed Job
    # outcome, not from the request.
    # `configuring -> comparing` is the hand-over on a workspace declaring
    # both (#2939). The configure precedes the compare because a gap-filling
    # configure can be a PREREQUISITE of a deploy -- see `phase_sequence`.
    #
    # `configuring -> applying` and `configuring -> queued` are the
    # configure-phase UNCLAIMs, and they are a FIX rather than a Helm
    # consequence (#2939). The unclaim target used to be
    # `"queued" if phase == "plan" else "confirmed"`, so a configure claimed
    # while Vault was transiently unreachable attempted `configuring ->
    # confirmed` -- not a valid edge, so the run errored on the transition
    # instead of going back to the pool, which is the opposite of what the
    # unclaim exists for. Which of the two a given run takes is derived from its
    # own sequence by `claim_predecessor_for`.
    "configuring": {"applied", "comparing", "applying", "queued", "canceling", "errored"},
    # ── the Helm compare/deploy pair (#2939) ──
    #
    # `comparing -> compared` is the ordinary outcome: the compare Job has
    # written its document and the run is awaiting the SECOND decision.
    # `compared` is its own state because `planned` is spent by then -- the
    # compare's diff does not exist until the infrastructure does and the values
    # hold real apply outputs, so one `planned` cannot express both gates
    # (#2719).
    #
    # A compare is a pure READ -- a server-side dry run per object -- so like a
    # plan it can be cancelled straight to `canceled` with nothing in flight to
    # wait on.
    # The three unclaim targets are every status a compare can be claimed out
    # of -- `queued` on a Helm-only workspace, `applying` with no configure,
    # `configuring` with one. A compare resolves Vault-sourced Helm values, so
    # it is exposed to the same transient the other phases are.
    "comparing": {
        "compared",
        "queued",
        "applying",
        "configuring",
        "canceling",
        "canceled",
        "errored",
    },
    # `compared -> deploy_confirmed` is the second gate's confirm, the twin of
    # `planned -> confirmed`. `compared -> discarded` is a human declining the
    # deploy, exactly as a `planned` run can be discarded; the compare document
    # stays as the record of what was declined.
    "compared": {"deploy_confirmed", "discarded", "canceled", "errored"},
    # `deploy_confirmed -> deploying` is the claim, atomic for the same reason
    # `confirmed -> applying` is. `deploy_confirmed -> canceled` stays valid
    # because no Job has launched yet.
    "deploy_confirmed": {"deploying", "canceling", "canceled", "errored"},
    # `deploying -> applied` is what makes `applied` mean applied, configured
    # AND deployed -- the honest meaning for a run carrying all of them, and the
    # same choice `configuring -> applied` made. There is deliberately NO
    # `deployed` terminal: a second success terminal would have to be taught to
    # `TERMINAL_STATES`, the TFE fold, run triggers, notifications, drift and
    # `run_actions`, and every existing consumer keying on `applied` as success
    # would silently stop seeing Helm runs.
    #
    # `deploying -> deploy_confirmed` is the deploy-phase UNCLAIM, the twin of
    # `applying -> confirmed`: a claim the API could not serve (an unreachable
    # Vault) is undone by going back to where it was claimed from. No Job has
    # launched.
    #
    # `deploying -> canceling` rather than straight to `canceled`, for the same
    # reason as `applying`: a deploy in flight is applying objects to a live
    # cluster, so the terminal has to come from the observed Job outcome.
    "deploying": {"applied", "canceling", "errored", "deploy_confirmed"},
    # `canceling` is the intermediate status entered when a user cancels
    # a run that may have already launched (or be in the middle of) an
    # apply Job. We send the runner a cancel_job event but the Job's
    # actual terminal outcome decides this run's final status:
    #
    #   - state-version uploaded for this run → applied
    #       (apply landed; we cannot say "canceled" without lying about
    #       reality. Bookkeeping follows state, never the other way.)
    #   - Job ended with no state-version → canceled, and the workspace's
    #       state_diverged flag is set so the operator knows real infra
    #       may have moved without a state record.
    #   - Job errored without a state-version → errored.
    #
    # Pre-execution cancels (pending/queued/planning/planned/confirmed)
    # still go straight to `canceled` — no apply Job has run yet, so
    # there's no possible mid-apply outcome to honour.
    "canceling": {"canceled", "applied", "errored"},
}

TERMINAL_STATES = {"applied", "errored", "discarded", "canceled"}

#: `Run.created_by` on a module-impact run the POLLER created (#2425 §1.2).
#:
#: Here rather than in `module_impact_service`, where the two writers are,
#: because `vcs_status_comment` has to distinguish on it and cannot import that
#: module -- `module_impact_service` imports IT, so the dependency only runs one
#: way. This module is where the rest of the shared run vocabulary already lives.
#:
#: It answers exactly one question: which runs establish a module PR's head SHA.
#: A retry carries whatever SHA its original had and is created now, so it sorts
#: first by creation time while saying nothing about the head. Using it to decide
#: which runs are DISPLAYED is the defect §1.2 is about, so it belongs in a
#: comparison and never in a WHERE clause over the rows to show.
MODULE_IMPACT_POLLER_CREATED_BY = "module-impact-analysis"


class PlanOnlyConfigureConflict(ValueError):
    """`plan_only` was asked for on a configure run (#1988).

    A `ValueError` subclass for the reason `PlanApplyNotEnabled` and
    `LabelValidationError` give: a bare `except ValueError` still catches it,
    so every HTTP surface that already turns a ValueError into a 4xx keeps
    working without learning a new type.
    """


class SpeculativeConfigureRefused(ValueError):
    """A configure was asked for against a speculative configuration version.

    A `ValueError` subclass for the reason its siblings are: a bare
    `except ValueError` still catches it, and the explicit type lets a router
    answer 422 while a platform-decided trigger skips.
    """


def refuse_plan_only_configure(*, plan_only: bool, is_configure: bool) -> None:
    """Refuse `plan_only` together with `is_configure`.

    `plan_only` means "plan, and do not apply". A configure has no plan/apply
    split to be the plan half of -- it either runs the playbook against the
    hosts or it does not -- so the combination has no honest meaning, and
    accepting it would leave a caller's flag silently doing nothing, which is
    the defect class #2116 was the fourth instance of.

    **Ansible's dry run is `--check`**, which is its own run option in the
    shape of `refresh_only` (#1407 point 14). Letting `plan_only` mean
    `--check` was considered and declined: one flag would mean two different
    things depending on run kind, and `--check` would have two spellings.

    Kept as a free function beside the state machine rather than in
    `workspace_settings`: this is a rule about two RUN OPTIONS, not about a
    workspace's declaration, and filing it with its siblings there would put
    two different kinds of rule in one place.

    **One thing still owed, and it is #1975's**: `plan_only` currently also
    takes part in workspace-serialisation locking, so refusing it here must not
    be read as settling what a configure run serialises against. It does not.
    """
    if plan_only and is_configure:
        raise PlanOnlyConfigureConflict(
            "plan-only has no meaning on a configure run: a configure has no "
            "plan/apply split, and its dry run is the check option"
        )


class ConfigureOptionConflict(ValueError):
    """A run option that cannot mean anything on a standalone configure.

    `ValueError`, like its siblings, so a bare `except ValueError` still
    catches it and a router can answer 422.
    """


#: The run options that belong to a plan/apply and have no meaning on a
#: STANDALONE configure, each with the wire name an operator sent and why.
#:
#: Refused rather than ignored, which is the #2116 class: a caller's flag
#: silently doing nothing is the defect, and `-target` on a playbook run is
#: exactly the kind of thing somebody would reasonably expect to narrow it.
#: (`--limit` is what narrows a configure, and it has its own attribute.)
#:
#: A COMPOSITE is deliberately not held to this: it has a real plan/apply half,
#: so every one of these means what it always meant for that half.
_STANDALONE_CONFIGURE_CONFLICTS: dict[str, str] = {
    "is_destroy": "is-destroy",
    "refresh_only": "refresh-only",
    "save_plan": "save-plan",
    "allow_empty_apply": "allow-empty-apply",
    "target_addrs": "target-addrs",
    "replace_addrs": "replace-addrs",
}


def refuse_standalone_configure_conflicts(**options: object) -> None:
    """Refuse plan/apply run options asked for on a standalone configure.

    Takes the options by their PYTHON names and reports the WIRE names, so the
    message names what the caller actually sent. Called from `create_run` and
    nowhere else -- the one `Run` constructor, so no caller can route around it
    and none has to restate the rule.
    """
    offenders = sorted(
        wire for attr, wire in _STANDALONE_CONFIGURE_CONFLICTS.items() if options.get(attr)
    )
    if not offenders:
        return
    raise ConfigureOptionConflict(
        f"{', '.join(offenders)} cannot be used on a configure run: "
        "these narrow or alter a plan/apply, and a configure has neither. "
        "Use the limit attribute to narrow which hosts a configure reaches"
    )


def resolve_configure_shape(
    workspace,
    *,
    requested_configure: bool,
    requested_after_apply: bool | None = None,
    plan_only: bool,
    is_destroy: bool,
) -> tuple[bool, bool]:
    """The run's `(is_configure, configure_after_apply)` pair (#1974).

    One producer, called from `create_run` alone, so every one of the fifteen
    run creators gets the same answer without knowing the rule. Three outcomes:

    * **an explicit request** -- somebody passed `is-configure` -- is a
      STANDALONE configure, `(True, False)`, whatever the workspace's
      `configure_after_apply` says. Asking to configure now is not asking for
      an apply first, and reading the workspace setting here would turn
      "configure these hosts" into "apply this configuration, then configure",
      which is a different and much larger act than the caller requested;
    * **an apply on a workspace that declares `configure_after_apply`** becomes
      a COMPOSITE, `(True, True)`. No caller opts in and none can forget to:
      the CLI cannot send a flag, and a remote execution streaming the
      configure's logs is the whole reason the setting exists;
    * **anything else** is an ordinary run, `(False, False)`.

    `requested_after_apply` is the PER-RUN answer to the composite question
    (#2413 F12), and it is a TRISTATE rather than a boolean because all three
    of its states are things a caller means:

    * `None` -- nothing was asked, so the workspace's standing setting decides.
      Every caller that predates F12 passes this, which is why the default is
      here rather than at the call sites;
    * `True` -- a composite for THIS run, `(True, True)`, whatever the
      workspace says. The gap F12 exists to close: the composite came solely
      from a standing setting, so doing it once meant changing behaviour for
      every later apply including CLI ones, then changing it back;
    * `False` -- a plain apply for THIS run, `(False, False)`, overriding a
      workspace that declares `configure_after_apply`. This is the half that
      is easy to miss and was asked for in as many words: *"I still want a
      Plan+apply on workspaces which have configure so users have the option
      of just running the first 2 phases."* A boolean could not express it --
      absent and false would be the same value, and the workspace setting
      would win.

    It is read BEFORE `requested_configure`, because the two are not in
    conflict: `is-configure` means "this run carries a configure", which a
    composite also does, so a caller sending both is describing a composite and
    not contradicting itself. That is the same reading the run document's own
    attributes have.

    The two exclusions below are NOT applied to an explicit
    `requested_after_apply=True`: a composite asked for on a plan-only or
    destroy run is refused by the router with a 422 naming the reason, rather
    than silently resolved to something smaller. Dropping it here would be the
    #2116 class -- an attribute accepted and ignored -- and the caller asked
    for an apply they are not going to get.

    Two exclusions, and both are about there being no apply to follow:

    * `plan_only` -- a speculative plan, a CLI `plan`, a drift check. Nothing
      is applied, so nothing can follow it. This is also why the resolution
      runs AFTER the speculative-CV forcing rather than before: a run pointed
      at a speculative configuration version is made plan-only there, and
      resolving first would hand it a configure half it must not have;
    * `is_destroy` -- the hosts a configure would target are what the destroy
      just removed, so chaining one means a playbook against an inventory
      describing machines that no longer exist. It is excluded structurally
      rather than left to fail at ansible's own unreachable-host handling.
    """
    if requested_after_apply is True:
        return True, True
    if requested_configure:
        return True, False
    if plan_only or is_destroy:
        return False, False
    if requested_after_apply is False:
        # An explicit opt-out beats the workspace, which is the whole point of
        # it being a tristate.
        return False, False
    return (
        (True, True) if bool(getattr(workspace, "configure_after_apply", False)) else (False, False)
    )


def run_kind(run) -> str:
    """What KIND of run this is, as one word (#2507, #2509).

    `configure` -- a configure and nothing else; `full` -- a composite, an
    apply followed by a configure; `plan_apply` -- everything else, which is
    every run with a plan/apply half and no configure.

    DERIVED, never stored. There is no column and no migration: the two flags
    it reads are already on the row and already serialised, so a stored copy
    could only ever be a third thing to keep in step with them.

    It exists because three surfaces were each deriving it from
    `is-configure`, `configure-after-apply` and the workspace's
    `plan-apply-enabled`, and the run LIST got it wrong: a configure-only run
    is neither a destroy nor plan-only, so it fell through to the default
    branch and was labelled "plan + apply" **and** "configure", as if it were a
    composite (#2507). One producer instead -- and no gate can see three copies
    of a three-attribute predicate disagreeing.

    The vocabulary is `workspace_settings.RUN_KIND_REQUIREMENTS`'s, deliberately
    and not by coincidence: that dict already names the kinds a workspace can
    declare and a `default-run-kind` can name, so a second spelling here is how
    a UI reading one and a setting written in the other come to disagree about
    what a configure is. `plan` is in that dict and is NOT produced here: it is
    a workspace's *button* preference ("queue a speculative plan"), and whether
    a RUN is speculative is `plan-only`, which the run document already carries
    and every consumer already reads. Emitting `plan` would give that one fact
    two spellings on one document.

    Note what this deliberately does not read: the workspace. A run carries
    everything needed, so this answers the same way for a run whose workspace
    has since been re-pointed -- which matters most on exactly the surface that
    was wrong, a run list showing history.
    """
    if not run.is_configure:
        return "plan_apply"
    return "full" if run.configure_after_apply else "configure"


def is_standalone_configure(run) -> bool:
    """Whether this run is a configure and NOTHING else (#1974).

    The predicate the apply-only side effects key on, because a standalone
    configure reaches `applied` -- that is the status a configure ends in -- and
    reaching it does **not** mean tofu/terraform state moved. Three things on
    that transition are about state having moved and are wrong for one:
    firing cross-workspace run triggers, clearing `state_diverged`, and
    resetting `drift_status` to `no_drift`. The last two are wrong in the
    dangerous direction: both would report a reconciliation that did not
    happen, hiding a real divergence behind a playbook run.

    A COMPOSITE is deliberately not standalone: its apply genuinely moved
    state, so every one of those side effects is correct for it. That is also
    why this cannot be `run.is_configure` alone.
    """
    return bool(run.is_configure) and not bool(run.configure_after_apply)


def is_standalone_configure_sql(model) -> object:
    """`is_standalone_configure` as a SQL predicate over `model` (Run or alias).

    A pair for the same reason `pr_closure_cancels` has one: the rule is read
    both per-row and inside queries, and two hand-written copies of a predicate
    is how the four `vcs_repo_url` sites came to disagree (#2199).
    """
    return and_(model.is_configure.is_(True), model.configure_after_apply.is_(False))


#: The run states in which a runner token for each phase, and a cloud-identity
#: mint presenting one, are still LIVE.
#:
#: Here beside the transition table rather than in a router, because it is the
#: state machine's own vocabulary and two routers read it.
#:
#: **It replaces a `TERMINAL_STATES` check that could not do the job.** A
#: plan-only run never reaches a terminal state at all -- it finishes in
#: `planned` and stays there -- so a finished-run check never engaged for
#: speculative pull-request plans, module-impact plans or drift runs, which are
#: exactly the runs executing the least-trusted code: an unmerged branch
#: (GHSA-p9jh). `planned` is in neither set below, which is the fix.
#:
#: **`apply` deliberately keeps `confirmed` as well as `applying`.** The claim is
#: atomic -- `claim_next_run` moves `confirmed -> applying` as it hands the run
#: over, and the listener asks for its token only afterwards -- so in every path
#: observed the state is `applying` by then, and `{"applying"}` alone would be
#: the tighter rule. It is not taken, because this ships in a patch to a line
#: operators are running: if any path does request at `confirmed`, the tighter
#: rule fails every apply on it, and the looser one closes the finding just as
#: completely. A security fix must not cost a supported line its functionality.
#: The runs the deployment's queue is made of: waiting to be claimed, and being
#: worked on. Terraform Enterprise's organization run queue and capacity are
#: reported from these (#2378).
#:
#: `WAITING_STATES` is the pair `claim_next_run` selects a NEW run on --
#: `queued` for a plan or a standalone configure, `confirmed` for an apply --
#: plus `pending`, which is a run created against a configuration version that
#: has not finished uploading, so it is waiting for something even earlier. The
#: claim loop's fourth tuple claims a composite's configure out of `applying`,
#: which is NOT waiting: a runner is already working that run, which is why
#: `applying` belongs below and not here.
#:
#: Kept beside the transition table for the same reason
#: `LIVE_STATES_FOR_PHASE` is, and pinned against the claim loop by
#: `test_the_states_match_the_dispatcher`: a new waiting state added to the
#: dispatcher and not here would leave the queue silently short of the runs it
#: exists to report.
#: `deploy_confirmed` joins `confirmed` here (#2939) and for the identical
#: reason: it is a GATE'S CLEARED STATUS, so the run is waiting for a runner
#: to pick its next phase up. `compared` stays out, exactly as `planned`
#: does -- a run AT a gate is waiting for a person, not for a runner, and
#: the queue reports the latter.
WAITING_STATES: frozenset[str] = frozenset({"pending", "queued", "confirmed", "deploy_confirmed"})

#: And the states in which a runner is executing the run. `canceling` counts:
#: the Job is still winding down, and it is reached only from the apply side
#: (`confirmed`, `applying`, `configuring`), never from `planning`.
EXECUTING_STATES: frozenset[str] = frozenset(
    {"planning", "applying", "configuring", "comparing", "deploying", "canceling"}
)


LIVE_STATES_FOR_PHASE: dict[str, frozenset[str]] = {
    "plan": frozenset({"planning"}),
    "apply": frozenset({"confirmed", "applying"}),
    # `configure` takes `configuring` ALONE, and deliberately not the state
    # before it (#1988). The apply entry keeps `confirmed` for a stated
    # backward-compatibility reason -- it shipped in a patch to a line
    # operators were running, where a tighter rule risked failing every apply
    # on a path that might request its token early. Neither reason applies
    # here: nothing has ever minted a configure token, so there is no existing
    # behaviour to preserve and the tight rule is free.
    "configure": frozenset({"configuring"}),
    # `compare` takes `comparing` alone, like `configure`: nothing has ever
    # minted a compare token, so the tight rule is free and there is no existing
    # behaviour to preserve.
    "compare": frozenset({"comparing"}),
    # `deploy` takes its gate's cleared status as well as its own, matching
    # `apply` rather than `configure` -- a gated phase's token may legitimately
    # be requested between the confirm and the claim.
    "deploy": frozenset({"deploy_confirmed", "deploying"}),
}

# How many gated runs one pre-plan pass will open stages for (#1837). The pass
# runs on every listener poll, so it needs a ceiling: a workspace whose gate
# never resolves keeps accumulating `queued` runs (a gated run does not count
# as runner-busy, so drift checks go on queueing), and without a bound every
# listener re-walks that whole backlog on every poll. Anything past the limit
# is picked up on a later poll, oldest first.
_PRE_PLAN_SCAN_LIMIT = 50
# Statuses that mean a Job has not yet started any infra mutation.
# Cancelling from any of these can go straight to `canceled` — the
# canceling-intermediate state is only required when an apply Job
# may be mid-mutation. `planning` is a pure read; killing it doesn't
# affect infra. `confirmed` has been picked up logically but the
# listener has not yet transitioned it to `applying` and launched
# the Job (that's atomic in claim_next_run).
#: `comparing` is here and `deploying` is NOT, and the line is the same one
#: `planning` sits on: a compare is a server-side DRY RUN per object, so killing
#: it cannot have moved anything in the target cluster. A deploy applies
#: objects, so it must go through `canceling` and take its terminal from the
#: observed Job outcome. `compared` and `deploy_confirmed` have no Job at all.
PRE_EXECUTION_STATES = frozenset(
    {
        "pending",
        "queued",
        "planning",
        "planned",
        "confirmed",
        "comparing",
        "compared",
        "deploy_confirmed",
    }
)

#: The statuses in which a run holds its workspace's single mutating slot.
#:
#: ONE producer for two readers that have to agree: the dispatcher gate in
#: `claim_next_run`, which decides whether a queued run may START, and
#: `_apply_slot_holder`, which a saved-plan run consults at confirm time
#: because it deliberately skipped that gate in order to plan immediately
#: (#1903). They were written separately and agreed only by a docstring
#: asserting that they did -- a ledger with nothing checking it, which is how
#: the omission below survived.
#:
#: `configuring` is here per #1975, and its absence was silent in exactly one
#: direction. A standalone configure is `queued` with `plan_only` refused on
#: it (#2131), so it already met this gate and waited for an apply. Nothing
#: made the converse true: a configure mutates real hosts for as long as the
#: playbook runs, and an apply would start straight underneath one that was
#: part-way through a fleet.
#:
#: `planned` holds the slot as firmly as `applying` -- confirming it is one
#: click away -- and terminal states hold nothing.
#:
#: NOT to be merged with `inventory_auto_configure.CONFIGURE_IN_FLIGHT`,
#: which answers a different question ("is an auto-configure already on its
#: way for this workspace") and therefore counts `pending` while deliberately
#: excluding `planned`.
#: The Helm states are all here, including the read-only `comparing` and the
#: two that hold no Job (#2939). The set answers "does this run hold the
#: workspace's mutating slot", not "is it mutating right now" -- `planned` is
#: the precedent and holds it as firmly as `applying`, because confirming it is
#: one click away. A run sitting at the second gate is in exactly that position,
#: and letting another apply start underneath it is what this set exists to
#: prevent.
MUTATING_SLOT_STATES = frozenset(
    {
        "planning",
        "planned",
        "confirmed",
        "applying",
        "configuring",
        "comparing",
        "compared",
        "deploy_confirmed",
        "deploying",
        "canceling",
    }
)

#: Sources whose runs Terrapod RECORDS but does not EXECUTE (#1563).
#:
#: A `pulumi up` from a laptop runs on that laptop. Terrapod sees it only
#: because Pulumi's CLI drives its backend through a begin/checkpoint/complete
#: lifecycle, which is enough to write the run down — but there is no
#: configuration version, no agent pool, and above all **no Kubernetes Job**.
#:
#: That last point is why this set has to exist rather than being inferred.
#: Everything that supervises a running run keys off the Job: the reconciler
#: treats `job_name IS NULL` as "the Job failed to launch" and errors the run
#: after `launch_timeout_seconds` (five minutes by default), which would kill
#: any `pulumi up` slower than that, mid-apply, while it was going perfectly
#: well. For these runs the liveness signal is the Pulumi **lease** instead:
#: it is renewed while the CLI lives, and `sweep_abandoned_updates` ends the
#: run when it lapses. One heartbeat per kind of run, and this names which is
#: which.
EXTERNALLY_EXECUTED_SOURCES = frozenset({"pulumi-cli"})


def is_externally_executed(run: Run) -> bool:
    """Whether this run is executing somewhere Terrapod cannot see (#1563)."""
    return run.source in EXTERNALLY_EXECUTED_SOURCES


async def start_external_apply(db: AsyncSession, run: Run) -> Run:
    """Record that an externally executed run is already applying (#1563).

    **Deliberately not a `transition_run` call, and `pending -> applying` is
    deliberately not added to `VALID_TRANSITIONS`.** That table models a run
    Terrapod drives, where each state is something Terrapod is waiting to do
    next. An externally executed run has none of those states to be in: by the
    time Terrapod hears of it at all, the CLI holds the stack's lock and is
    changing infrastructure. There is nothing to queue, nothing to plan, and
    nothing to confirm.

    Walking it through the real states to reach the same place would be worse
    than inaccurate. `queued` publishes `run_available` to every candidate
    pool, and `claim_next_run` claims exactly `queued` and `confirmed` — so for
    as long as that hop lasted, a listener could pick the run up and execute
    someone's laptop apply a second time on a runner.

    So the row is placed directly in the state it is genuinely in, and the two
    things `transition_run` would have done for a real apply are done here: the
    phase clock starts, and the UI is told.
    """
    run.status = "applying"
    run.apply_started_at = now_utc()
    await db.flush()
    RUNS_TRANSITIONED.labels(from_status="pending", to_status="applying").inc()
    run_events.defer_status_change(
        db,
        run_id=str(run.id),
        workspace_id=str(run.workspace_id),
        old_status="pending",
        new_status="applying",
    )
    await _enqueue_notification(run, "applying")
    return run


async def _enqueue_notification(run: Run, target_status: str) -> None:
    """Enqueue a notification trigger for a run status change.

    Maps the status to a trigger event and enqueues via the distributed
    scheduler. Deduplication prevents duplicate notifications for the
    same run+trigger combination.
    """
    from terrapod.services.scheduler import enqueue_trigger

    trigger: str | None = None

    if target_status == "planned":
        # Distinguish between needs_attention and planned
        if not run.auto_apply and not run.plan_only:
            trigger = "run:needs_attention"
        else:
            trigger = "run:planned"
    else:
        trigger = STATUS_TO_TRIGGER.get(target_status)

    if not trigger:
        return

    try:
        await enqueue_trigger(
            "notification_deliver",
            {
                "run_id": str(run.id),
                "workspace_id": str(run.workspace_id),
                "trigger": trigger,
            },
            dedup_key=f"notif:{run.id}:{trigger}",
            dedup_ttl=60,
        )
    except Exception as e:
        # Never let notification enqueuing break the run state machine
        logger.warning("Failed to enqueue notification", error=str(e))

    # Mirror the actionable/terminal subset to the Slack app (#556). The handler
    # self-filters to needs_attention/completed/errored and no-ops unless the
    # workspace opted in with its own `slack_channel`, so this is safe to call
    # for every trigger.
    from terrapod.services.slack_notify_service import enqueue_slack_notify

    await enqueue_slack_notify(run, trigger)


async def _enqueue_gate_hold_status(run: Run) -> None:
    """Refresh the commit status when a post-plan gate takes hold (#1831).

    A held run stays in `planning` -- `complete_plan` returns without a
    transition -- so the ordinary `_enqueue_vcs_status` call in
    `transition_run` never fires for it. The only `planning` status a PR ever
    received was the one from `queued -> planning`, sent before
    `plan_finished_at` was set, when `blocked_by` still answers None.

    So the gate vocabulary #1798 added could never render: the check sat on
    "Plan in progress" for as long as the gate held, which is the bug it was
    written to fix. Verified by reading the call graph, not inferred.

    A DISTINCT dedup key is load-bearing. `_enqueue_vcs_status` keys on
    `vcs_status:{run}:{target}` with a 60s TTL, so any plan finishing within a
    minute of starting -- the common case -- would have this silently
    swallowed as a duplicate of its own plan-start status.
    """
    from terrapod.services.scheduler import enqueue_trigger

    if run.is_drift_detection or not run.vcs_commit_sha:
        return

    try:
        await enqueue_trigger(
            "vcs_commit_status",
            {
                "run_id": str(run.id),
                "workspace_id": str(run.workspace_id),
                "target_status": "planning",
                "has_changes": run.has_changes,
            },
            dedup_key=f"vcs_status:gate:{run.id}",
            dedup_ttl=60,
        )
    except Exception as e:  # pragma: no cover - best effort, never fail the gate
        logger.warning(
            "Could not enqueue the gate-hold commit status",
            run_id=str(run.id),
            error=str(e),
        )


async def _enqueue_vcs_status(run: Run, target_status: str) -> None:
    """Enqueue a VCS commit status update for a run state change.

    Only meaningful for VCS-sourced runs (those with a commit SHA).
    Posts commit status and optionally PR comments back to the provider.

    Drift-detection runs are skipped — their commit SHAs are the current
    default-branch HEAD (already merged), and posting "Has changes" /
    "No changes" statuses there would be noise on commits that aren't
    under review.

    `has_changes` is snapshotted into the payload so the dispatcher is
    independent of DB-commit timing (the trigger enqueue happens in the
    same transaction as the status transition, but the dispatcher in
    another replica may consume the trigger before the commit lands).
    """
    from terrapod.services.scheduler import enqueue_trigger

    if run.is_drift_detection:
        return

    try:
        await enqueue_trigger(
            "vcs_commit_status",
            {
                "run_id": str(run.id),
                "workspace_id": str(run.workspace_id),
                "target_status": target_status,
                "has_changes": run.has_changes,
            },
            dedup_key=f"vcs_status:{run.id}:{target_status}",
            dedup_ttl=60,
        )
    except Exception as e:
        logger.warning("Failed to enqueue VCS status", error=str(e))


async def _enqueue_module_test_status(run: Run, target_status: str) -> None:
    """Enqueue a module_test_completed trigger for VCS status posting."""
    from terrapod.services.scheduler import enqueue_trigger

    try:
        await enqueue_trigger(
            "module_test_completed",
            {
                "run_id": str(run.id),
                "target_status": target_status,
                # Snapshotted for the same reason as _enqueue_vcs_status: this
                # enqueue is inside the transaction that sets the status, so a
                # consumer on another replica can re-read the row BEFORE the
                # commit lands and see has_changes still unset. That rendered
                # "Plan finished" instead of "No changes" on module PRs, with
                # sibling workspaces disagreeing about identical runs (#1378).
                "has_changes": run.has_changes,
            },
            dedup_key=f"modtest:{run.id}:{target_status}",
            dedup_ttl=60,
        )
    except Exception as e:
        logger.warning("Failed to enqueue module test status", error=str(e))


async def _enqueue_ai_plan_summary(run: Run, kind: str) -> None:
    """Enqueue an ai_plan_summary trigger for the summariser handler.

    Fast-path no-op when the feature is globally disabled so we don't
    charge Redis traffic for runs that will never be summarised.
    """
    from terrapod.config import settings

    if not settings.ai_summary.enabled:
        return
    from terrapod.services.scheduler import enqueue_trigger

    try:
        await enqueue_trigger(
            "ai_plan_summary",
            {"run_id": str(run.id), "kind": kind},
            dedup_key=f"aisum:{run.id}:{kind}",
            dedup_ttl=300,
        )
    except Exception as e:
        logger.debug("Failed to enqueue ai_plan_summary", error=str(e))


async def _enqueue_drift_completed(run: Run) -> None:
    """Enqueue a drift_run_completed trigger when a drift run finishes."""
    from terrapod.services.scheduler import enqueue_trigger

    try:
        await enqueue_trigger(
            "drift_run_completed",
            {
                "run_id": str(run.id),
                "workspace_id": str(run.workspace_id),
            },
            dedup_key=f"drift:{run.id}",
            dedup_ttl=60,
        )
    except Exception as e:
        logger.warning("Failed to enqueue drift completion", error=str(e))


async def _enqueue_pulumi_run_ended(db: AsyncSession, run: Run) -> None:
    """Ask for this run's Pulumi update to be ended, now the run is over (#1882).

    An agent-mode Pulumi run drives Terrapod's own Pulumi service surface, so it
    holds an update lease and, once it is past preview, the stack. A run that
    ends without its CLI completing the update leaves both held until the sweep
    notices the lease has lapsed — up to a poll interval during which the
    workspace lock holds the next apply back. Terrapod already knows the Job is
    gone at this point, so it need not wait to be told again.

    Two gates, cheapest first, so a Terraform-only deployment pays nothing:

    - **not plan-only**, because a preview takes neither the stack mutex nor the
      workspace lock, and `_runner_caps_on` grants a plan-only run no capability
      to begin anything else;
    - the **workspace's engine**, which is where a run's engine is recorded
      (#1536). `db.get` is identity-mapped, so this shares the row with the
      blocks below rather than costing a second read — which is why dropping the
      engine gate that used to sit ahead of these (#1986) costs a Terraform
      deployment nothing: the row it reads is already in the session.

    Deliberately a triggered task rather than inline work: promoting a checkpoint
    and releasing a lock both commit, and the not-ours path rolls back — on this
    session that would commit the run transition early and, worse, could roll it
    back mid-flight. The handler gets its own session, the same way every other
    side effect enqueued from here does.

    Best-effort by construction: a failed enqueue is logged and the run
    transition carries on, with the sweep still the backstop.
    """
    from terrapod.services.scheduler import enqueue_trigger

    try:
        if run.plan_only:
            return
        ws = await db.get(Workspace, run.workspace_id)
        if ws is None or ws.engine != "pulumi":
            return
        from terrapod.services.pulumi_update_locks import RUN_ENDED_TRIGGER

        await enqueue_trigger(
            RUN_ENDED_TRIGGER,
            {"run_id": str(run.id), "workspace_id": str(run.workspace_id)},
            dedup_key=f"pulumi-run-ended:{run.id}",
            dedup_ttl=60,
        )
    except Exception as e:  # noqa: BLE001 — never break the transition; the sweep still runs
        logger.warning("Failed to enqueue pulumi run-ended", run_id=str(run.id), error=str(e))


async def _publish_run_available(run: Run) -> None:
    """Publish a run_available event to every candidate pool's SSE channel.

    Called when a run transitions to queued or confirmed, notifying listeners
    that there is claimable work.

    A run may name several pools (#1085) and they are all equally eligible, so
    every one is notified — whichever listener claims first runs it. The event
    carries the pool it was addressed to, because a listener uses it to decide
    whether the notification is for a pool it serves.
    """
    try:
        from terrapod.redis.client import publish_listener_event

        for pool_id in pool_set.run_pool_ids(run):
            await publish_listener_event(
                str(pool_id),
                {"event": "run_available", "pool_id": str(pool_id)},
            )
    except Exception as e:
        # Never let SSE publishing break the state machine
        logger.debug("Failed to publish run_available", error=str(e))


def can_transition(current: str, target: str) -> bool:
    """Check if a state transition is valid."""
    if current in TERMINAL_STATES:
        return False
    return target in VALID_TRANSITIONS.get(current, set())


# ── Auto-discard of superseded runs ────────────────────────────────────────
#
# A workspace can accumulate more than one un-applied run: a `planned` run
# sits awaiting confirmation (holding the workspace lock), and newer pushes /
# CLI / UI runs queue up behind it. The newest run reflects the current
# desired state, so the older un-applied ones are stale and should be
# auto-discarded — both to declutter and, crucially, to release the lock the
# stale `planned` run holds so the newest run can actually dispatch.
#
# States in which an older run is safe to auto-supersede. Deliberately
# EXCLUDES in-flight execution (`planning`, `confirmed`, `applying`,
# `canceling`): those are either actively running a Job or carry a committed
# apply intent and must finish on their own terms — never auto-discarded out
# from under a running plan/apply.
_SUPERSEDEABLE_STATES = frozenset({"pending", "queued", "planned", "planning"})
# `planning` is listed only so a run HELD at a post-plan gate can be found;
# `supersede_stale_runs` skips any `planning` run whose plan is still running.


def is_held_at_gate(run: Run) -> bool:
    """True for a run whose plan has finished but a post-plan gate holds it.

    `complete_plan` stamps `plan_finished_at` and then evaluates the post-plan
    run task, policy and security-scan gates; a gate that blocks returns early
    and leaves the run in `planning`. So `planning` with `plan_finished_at` set
    means "a finished plan waiting for a decision", not "a plan still running"
    -- and the run must be treated that way (#1725): its Job may be long gone,
    it can be discarded, and the CLI must not wait on it.
    """
    return run.status == "planning" and run.plan_finished_at is not None


def is_discardable_hold(run: Run) -> bool:
    """A held run that can be discarded: apply-capable, as `planned` requires."""
    return is_held_at_gate(run) and not run.plan_only


@dataclass(frozen=True)
class RunActions:
    """What can be done to a run right now. See `run_actions`."""

    confirmable: bool
    discardable: bool
    cancelable: bool
    retryable: bool


def run_actions(run: Run) -> RunActions:
    """What a run offers right now: the one producer behind `_run_json` and `latest-run`."""
    # Keyed on the resolved mode, not `Run.auto_apply`, which is set for every non-`never` mode.
    applicable = run.status == "planned" and not run.plan_only and run.has_changes is not False
    return RunActions(
        confirmable=applicable and resolve_auto_apply_mode(run) != "always",
        discardable=applicable or is_discardable_hold(run),
        cancelable=run.status in CANCELABLE_STATES,
        retryable=run.status in TERMINAL_STATES or (run.plan_only and run.status == "planned"),
    )


# Terraform Enterprise's statuses for a run stopped after its plan (#1704).
# Terrapod stores such a run as `planning`; these are only ever reported, to a
# client that asked for them, never written to the database.
POST_PLAN_RUNNING = "post_plan_running"
POST_PLAN_AWAITING_DECISION = "post_plan_awaiting_decision"
POLICY_OVERRIDE = "policy_override"
TFE_POST_PLAN_STATUSES = frozenset(
    {POST_PLAN_RUNNING, POST_PLAN_AWAITING_DECISION, POLICY_OVERRIDE}
)


@dataclass(frozen=True)
class PostPlanHold:
    """What holds a run whose plan has finished.

    `gate` is the read-only `blocked-by` attribute (#1725): `run-task`,
    `policy`, `security-scan` or `ai-policy`. `tfe_status` is the status
    Terraform Enterprise reports for the same situation, which the
    `tofu`/`terraform` CLI acts on.
    """

    gate: str
    tfe_status: str


async def post_plan_hold(db: AsyncSession, run: Run) -> PostPlanHold | None:
    """What holds a run whose plan has finished, or None if nothing does.

    Read-only, and checked in the order `complete_plan` evaluates the gates, so
    it names the gate actually holding the run. None for a run that is not held,
    and for a held run no gate still blocks (it moves on at the next re-drive).
    """
    if not is_held_at_gate(run):
        return None

    from terrapod.services import (
        ai_policy_service,
        policy_set_service,
        run_task_service,
        security_scan_service,
    )

    stage = await run_task_service._existing_stage(db, run.id, "post_plan")
    if stage is not None and stage.status not in ("passed", "overridden"):
        waiting = stage.status in ("pending", "running")
        return PostPlanHold(
            "run-task", POST_PLAN_RUNNING if waiting else POST_PLAN_AWAITING_DECISION
        )
    if await policy_set_service.run_is_policy_blocked(db, run.id):
        return PostPlanHold("policy", POLICY_OVERRIDE)
    if await security_scan_service.run_is_scan_blocked(db, run.id):
        return PostPlanHold("security-scan", POLICY_OVERRIDE)
    # Last, matching the order `complete_plan` evaluates the gates. Asks
    # whether the gate HOLDS the run, not whether a ruling went against it:
    # the gate's verdict is produced in the API after the plan, so a mandatory
    # gate holds a run while the verdict is still being produced as well as
    # once one has landed and denied.
    if await ai_policy_service.run_is_held_by_ai_policy(db, run):
        # A verdict that has not landed yet is the gate still working; one that
        # landed and denied is a decision waiting on a human. The run-task
        # branch above draws the same distinction, and for the same reason: the
        # CLI acts on it, and "awaiting your decision" is wrong for a run whose
        # evidence is still being produced.
        #
        # This branch was unreachable until the guard above changed. The old
        # predicate reads the row and answers False when there is none, which
        # is exactly the not-yet-landed case -- so `recorded` could never be
        # None here and POST_PLAN_RUNNING was never returned.
        recorded = await ai_policy_service.get_evaluation(db, run.id)
        return PostPlanHold(
            "ai-policy", POLICY_OVERRIDE if recorded is not None else POST_PLAN_RUNNING
        )
    return None


async def blocked_by(
    db: AsyncSession, run: Run, *, unresolved_gate: set | None = None
) -> str | None:
    """Which gate holds a run.

    One of `run-task`, `policy`, `security-scan`, `ai-policy`; None if nothing
    holds it.

    **The two #1837 boundaries answer here, NOT in `post_plan_hold`.** That
    function is about a run stopped *after* its plan and pairs each gate with a
    TFE post-plan status (#1704); a run held at `pre_plan` is `queued` and one
    held at `pre_apply` is `planned`, so neither has a post-plan status to
    report and neither belongs in that vocabulary.

    Answering here is what matters for safety: the commit-status dispatcher
    reads `blocked_by`, and a run held at `pre_apply` used to report no gate —
    so the PR check went green, a required check was satisfied, and the pull
    request looked mergeable while the run was held and would never apply.

    `unresolved_gate` lets a list endpoint answer for a whole page from one
    query instead of one per run.
    """
    if run.status in ("queued", "planned"):
        if unresolved_gate is not None:
            return "run-task" if run.id in unresolved_gate else None

        from terrapod.services import run_task_service

        boundary = "pre_plan" if run.status == "queued" else "pre_apply"
        stage = await run_task_service._existing_stage(db, run.id, boundary)
        if stage is not None and stage.status not in ("passed", "overridden"):
            return "run-task"
        return None

    hold = await post_plan_hold(db, run)
    return hold.gate if hold else None


#: The statuses a run passes through before anyone has said "apply this".
#: A saved-plan run is invisible to the workspace's apply slot throughout.
_PRE_CONFIRM_STATES = frozenset({"pending", "queued", "planning", "planned"})


def is_deferred_saved_plan(run: Run) -> bool:
    """Whether this is a saved-plan run whose apply nobody has asked for yet.

    `terraform plan -out=FILE` (#1903) is apply-capable but **deferred**: it
    plans immediately and takes the workspace's single apply slot only when the
    operator later confirms it. Holding a plan file is only meaningful if the
    workspace is not held meanwhile — an operator who reaches for `-out`
    precisely to avoid holding the workspace must not get the workspace held.

    So a run answering True here is excluded from every contention decision:
    it neither blocks another run from planning nor is discarded to make room
    for one. The moment it is confirmed the answer flips and it contends like
    any other apply.

    **Not to be confused with `_is_supersedeable_kind`**, immediately below,
    which answers a different question — "does this run represent the
    workspace's desired state", used for *staleness*. A deferred saved plan
    absolutely does go stale: a plan held across someone else's apply is
    exactly what the state-serial guard exists to refuse. Folding this into
    that predicate would have made saved plans the one run kind that never
    expires and never notices the state moving under it.
    """
    return bool(run.save_plan) and run.status in _PRE_CONFIRM_STATES


def _not_deferred_saved_plan(model) -> object:
    """`is_deferred_saved_plan` as a SQL predicate over `model` (Run or an alias)."""
    return or_(
        model.save_plan.is_(False),
        model.status.notin_(list(_PRE_CONFIRM_STATES)),
    )


def _is_supersedeable_kind(run: Run) -> bool:
    """True for apply-capable runs that represent the workspace's desired state.

    These are the "plan+apply" runs that mutate state and are serialized one at
    a time per workspace. Excludes:
      - plan-only runs (speculative / CLI `plan` — never apply, safe to run
        concurrently, so they are neither superseded nor superseders);
      - drift-detection runs (detection-only);
      - speculative PR/MR runs (plan-only anyway; the VCS poller already cancels
        stale ones per-PR on a new commit);
      - STANDALONE configures (#1974). A configure is not a statement about the
        workspace's desired state: it neither supersedes a queued apply nor is
        superseded by one, and treating it as one would mean asking for a
        configure silently discarded a pending apply. A COMPOSITE is a
        desired-state apply and stays eligible, which is why this cannot test
        `is_configure` alone.

    Both callers are asking the same question -- contention for the workspace's
    one apply slot, and staleness against the state serial -- and a configure
    reads no state, so the exclusion is right for both (#1903).
    """
    return (
        not run.plan_only
        and not run.is_drift_detection
        and run.vcs_pull_request_number is None
        and not is_standalone_configure(run)
    )


async def _has_newer_live_run(db: AsyncSession, run: Run) -> bool:
    """Whether a strictly-newer eligible full run is still live (non-terminal)
    on the same workspace — i.e. `run` has itself been superseded."""
    newer = await db.scalar(
        select(Run.id)
        .where(
            Run.workspace_id == run.workspace_id,
            Run.id != run.id,
            Run.plan_only.is_(False),
            Run.is_drift_detection.is_(False),
            Run.vcs_pull_request_number.is_(None),
            # A saved plan nobody has confirmed is not the desired state yet,
            # so it cannot be what supersedes an older run (#1903).
            _not_deferred_saved_plan(Run),
            # The SQL half of `_is_supersedeable_kind`'s configure exclusion
            # (#1974) -- one producer, because three hand-written copies of a
            # predicate is how four sites came to disagree (#2199).
            not_(is_standalone_configure_sql(Run)),
            Run.created_at > run.created_at,
            Run.status.notin_(list(TERMINAL_STATES)),
        )
        .limit(1)
    )
    return newer is not None


async def supersede_stale_runs(db: AsyncSession, newer: Run) -> int:
    """Auto-discard older un-applied full runs made stale by ``newer``.

    Finds strictly-older eligible runs on the same workspace that are still
    waiting (`pending`/`queued`) or unconfirmed (`planned`) and resolves them:
    `planned` → `discarded`, `pending`/`queued` → `canceled`. Discarding the
    stale `planned` run releases the workspace lock so ``newer`` can dispatch.

    Returns the number of runs superseded. No-op for ineligible ``newer``
    (drift / speculative PR runs).
    """
    if not _is_supersedeable_kind(newer) or is_deferred_saved_plan(newer):
        return 0

    result = await db.execute(
        select(Run).where(
            Run.workspace_id == newer.workspace_id,
            Run.id != newer.id,
            Run.status.in_(list(_SUPERSEDEABLE_STATES)),
            Run.plan_only.is_(False),
            Run.is_drift_detection.is_(False),
            Run.vcs_pull_request_number.is_(None),
            # A held plan file is not collateral (#1903). Every state in
            # `_SUPERSEDEABLE_STATES` is pre-confirm, so for a saved-plan run
            # this is the whole of its deferred life: queueing an ordinary run
            # must not silently invalidate a plan someone is holding. What DOES
            # invalidate it is the state moving, and `_staleness_reason`
            # refuses it at confirm for that reason instead.
            Run.save_plan.is_(False),
            # A queued standalone configure is not an older statement of the
            # desired state, so a new apply does not discard it (#1974) -- the
            # other half of `_is_supersedeable_kind`'s exclusion, which decides
            # whether `newer` supersedes at all.
            #
            # The two other queries over this same triple
            # (`discard_stale_plans_for_state_change` and
            # `expire_stale_plans_cycle`) deliberately do NOT carry it: both
            # are scoped to `status == "planned"`, and a configure never
            # reaches that status -- it goes `queued -> configuring` -- so
            # there is nothing for the clause to exclude.
            not_(is_standalone_configure_sql(Run)),
            Run.created_at < newer.created_at,
        )
    )
    superseded = 0
    for old in result.scalars().all():
        if old.status == "planning" and not is_held_at_gate(old):
            # Still planning: its Job is running. Only a HELD run is stale.
            continue
        reason = f"Superseded by run {str(newer.id)[:8]}"
        old.message = reason
        try:
            if old.status in ("planned", "planning"):
                await discard_run(db, old, reason=reason)
            else:  # pending / queued
                await cancel_run(db, old, force=True, reason=reason)
            superseded += 1
        except ValueError:
            # The run changed state under us (e.g. it just dispatched).
            # Leave it — the normal lifecycle or the next supersede pass
            # handles it. Never let a cleanup race break run creation.
            logger.warning(
                "Skipped superseding run in unexpected state",
                run_id=str(old.id),
                status=old.status,
            )
    if superseded:
        logger.info(
            "Superseded stale runs",
            workspace_id=str(newer.workspace_id),
            newer_run=str(newer.id),
            count=superseded,
        )
    return superseded


# ── Plan staleness guards (#646 time-based expiry, #647 state-version drift) ──
#
# A plan is computed against one state snapshot. Applying it later is unsafe if
# either the state has moved (correctness — #647, always on) or the plan has
# simply aged past a per-workspace TTL (policy — #646, opt-in). Both resolve an
# apply-capable `planned` run to `discarded` with a reason; whichever fires first
# wins, and they compose with supersede (the newer-run case).


async def current_state_serial(db: AsyncSession, workspace_id) -> int | None:
    """The latest state-version serial for a workspace, or None when it has no
    state yet (first apply — no baseline to compare a plan against)."""
    return await db.scalar(
        select(StateVersion.serial)
        .where(StateVersion.workspace_id == workspace_id)
        .order_by(StateVersion.serial.desc())
        .limit(1)
    )


async def _state_moved_since_plan(db: AsyncSession, run: Run) -> int | None:
    """If the workspace's current state serial has advanced past the serial this
    run planned against, return the current serial (the plan is stale, #647).
    None when still current — including the no-baseline case (``plan_state_serial``
    is None ⇒ first apply, never stale)."""
    if run.plan_state_serial is None:
        return None
    current = await current_state_serial(db, run.workspace_id)
    if current is not None and current > run.plan_state_serial:
        return current
    return None


def _plan_expired(run: Run, workspace: Workspace | None) -> bool:
    """Whether an apply-capable planned run has aged past its workspace's plan
    expiry TTL (#646). Off (never expired) when the TTL is unset/0, when there is
    no ``plan_finished_at``, or for plan-only runs."""
    if workspace is None or run.plan_only:
        return False
    ttl = workspace.plan_expiry_seconds
    if not ttl or ttl <= 0 or run.plan_finished_at is None:
        return False
    return (now_utc() - run.plan_finished_at).total_seconds() > ttl


def _cloud_identity_moved_since_plan(run: Run, workspace: Workspace | None) -> str | None:
    """The cloud identities this run's plan presented, if any have changed (#1901).

    The apply would otherwise run against real infrastructure under a different
    identity from the one its plan was reviewed under. The runner's mint path
    refuses this too, per target — but that happens inside a Job, after it has
    been scheduled and after `init`, so catching it here fails before anything
    exists and names what moved.

    **Scoped to what the run actually MINTED for, not what it was configured
    for.** The configured snapshot is the merged map, so it carries
    deployment-wide catalogue entries a workspace may never use; checking
    against that set would mean one edit to the catalogue refusing every pending
    apply in the fleet, including runs whose own identity had not moved at all.

    A target the catalogue has gained since the plan is deliberately NOT a
    staleness cause: the mint reads the run's snapshot, so a new target yields
    no token at apply exactly as it yielded none at plan, and the identity the
    apply presents is unchanged.
    """
    if workspace is None:
        return None
    minted = [str(t) for t in (run.oidc_minted_targets or [])]
    if not minted:
        return None

    from terrapod.config import settings
    from terrapod.services import cloud_identity_resolver

    live = cloud_identity_resolver.resolve_for_workspace(workspace, settings=settings)
    changed = cloud_identity_resolver.changed_targets(run.oidc_audiences or {}, live, minted)
    if not changed:
        return None
    return "cloud identity configuration changed since plan (" + ", ".join(changed) + ")"


async def _staleness_reason(db: AsyncSession, run: Run, workspace: Workspace | None) -> str | None:
    """The reason an apply-capable planned run may no longer be applied, or None
    if it is still fresh. State drift (#647) is a correctness guard checked first;
    cloud identity drift (#1901) second, because both are "the world moved" and a
    named cause beats a generic timeout; time-based expiry (#646) last. Plan-only
    / drift / speculative runs never go stale (they never apply)."""
    if not _is_supersedeable_kind(run):
        return None
    moved_to = await _state_moved_since_plan(db, run)
    if moved_to is not None:
        return f"state changed since plan (serial {run.plan_state_serial} -> {moved_to})"
    identity_moved = _cloud_identity_moved_since_plan(run, workspace)
    if identity_moved is not None:
        return identity_moved
    if _plan_expired(run, workspace):
        return f"plan expired after {workspace.plan_expiry_seconds}s"
    return None


async def discard_stale_plans_for_state_change(
    db: AsyncSession, workspace_id, new_serial: int, *, exclude_run_id=None
) -> int:
    """Event-driven counterpart to the confirm-time guard (#647): when a new state
    version lands for a workspace, auto-discard every *other* apply-capable
    ``planned`` run whose snapshot predates it (its plan is now stale). Composes
    with supersede (which handles the newer-run case); this handles the
    state-moved-underneath case — a CLI local apply pushing state, a rollback, a
    manual upload, or another run's apply completing."""
    conditions = [
        Run.workspace_id == workspace_id,
        Run.status == "planned",
        Run.plan_only.is_(False),
        Run.is_drift_detection.is_(False),
        Run.vcs_pull_request_number.is_(None),
        Run.plan_state_serial.isnot(None),
        Run.plan_state_serial < new_serial,
    ]
    if exclude_run_id is not None:
        conditions.append(Run.id != exclude_run_id)
    result = await db.execute(select(Run).where(*conditions))
    discarded = 0
    for run in result.scalars().all():
        reason = f"state changed since plan (serial {run.plan_state_serial} -> {new_serial})"
        try:
            await discard_run(db, run, reason=reason)
            discarded += 1
        except Exception:
            # Best-effort cleanup: a failure discarding ONE stale plan must never
            # abort the sweep OR propagate out to the caller — this hook runs
            # inside a state-version write transaction, and a state write must
            # not be lost because a stale-plan cleanup hiccupped (#665). Log and
            # move on to the next stale run.
            logger.warning(
                "Skipped discarding stale-state run",
                run_id=str(run.id),
                status=run.status,
                exc_info=True,
            )
    if discarded:
        logger.info(
            "Discarded plans stale against new state",
            workspace_id=str(workspace_id),
            new_serial=new_serial,
            count=discarded,
        )
    return discarded


async def expire_stale_plans_cycle() -> None:
    """Periodic task (#646): discard apply-capable ``planned`` runs that have aged
    past their workspace's ``plan_expiry_seconds``, so the run list reflects expiry
    promptly rather than only lazily at confirm time. Multi-replica-safe via the
    distributed scheduler's claim; opens its own short-lived session."""
    from terrapod.db.session import get_db_session

    async with get_db_session() as db:
        result = await db.execute(
            select(Run, Workspace)
            .join(Workspace, Run.workspace_id == Workspace.id)
            .where(
                Run.status == "planned",
                Run.plan_only.is_(False),
                Run.is_drift_detection.is_(False),
                Run.vcs_pull_request_number.is_(None),
                Run.plan_finished_at.isnot(None),
                Workspace.plan_expiry_seconds.isnot(None),
                Workspace.plan_expiry_seconds > 0,
            )
        )
        discarded = 0
        for run, ws in result.all():
            if _plan_expired(run, ws):
                try:
                    await discard_run(
                        db, run, reason=f"plan expired after {ws.plan_expiry_seconds}s"
                    )
                    discarded += 1
                except ValueError:
                    pass
        if discarded:
            await db.commit()
            logger.info("Expired stale plans", count=discarded)


async def create_run(
    db: AsyncSession,
    workspace: Workspace,
    message: str = "",
    is_destroy: bool = False,
    auto_apply: bool | None = None,
    plan_only: bool = False,
    source: str = "tfe-api",
    engine_version: str = "",
    configuration_version_id: uuid.UUID | None = None,
    created_by: str = "",
    is_drift_detection: bool = False,
    # An explicit request for a STANDALONE configure (#1974).
    is_configure: bool = False,
    # The PER-RUN answer to the composite question, as a tristate (#2413 F12).
    # `None` -- the default, and what every pre-F12 caller passes -- leaves the
    # workspace's standing `configure_after_apply` to decide, which is what the
    # CLI and the VCS poller need: neither can send a flag, and the composite
    # exists so a remote execution can stream the configure's logs. `True`
    # asks for a composite for this run alone; `False` asks for a plain apply
    # on a workspace that declares one. See `resolve_configure_shape` for why
    # a boolean cannot express the third state.
    configure_after_apply: bool | None = None,
    # What THIS run was asked to configure. Empty means the workspace's
    # `default_playbook` / `default_limit`, which is what a platform-decided
    # configure runs: a push carries no run options.
    playbook: str = "",
    ansible_limit: str = "",
    target_addrs: list[str] | None = None,
    replace_addrs: list[str] | None = None,
    refresh_only: bool = False,
    refresh: bool = True,
    allow_empty_apply: bool = False,
    save_plan: bool = False,
    #: This run's own `-var` / `-var-file` values (#2377), as the CLI sent
    #: them: a list of `{"key", "value"}`. Validated here rather than in the
    #: router because every internal caller -- run triggers, the VCS poller,
    #: drift detection, module impact, autodiscovery -- comes through this
    #: function, and the router was once the only guard (#661/#1396).
    run_variables: list[dict[str, str]] | None = None,
) -> Run:
    """Create a new run for a workspace.

    The run starts in 'pending' status and transitions to 'queued'
    when a configuration version is uploaded (or immediately if none needed).
    """
    # Imported here rather than at module scope, matching this module's own
    # convention for `settings` (see the other local import above).
    from terrapod.config import settings

    await ha_role.ensure_leader("create runs")

    # Refused first, and against the CALLER'S OWN values rather than the
    # resolved ones, so the message is about what they asked for (#1988). The
    # resolution below cannot produce this pair, which is asserted after it.
    refuse_plan_only_configure(plan_only=bool(plan_only), is_configure=bool(is_configure))

    # A run against a SPECULATIVE configuration version is always plan-only.
    #
    # A speculative CV is the artifact of a plan-only run — an unmerged pull
    # request, or a `tofu plan` upload from the CLI. Its code has not been
    # merged and may never be. Applying one would put unreviewed code into a
    # real workspace, so this is not a preference: there is no combination of
    # arguments that produces an apply-capable run against one.
    #
    # This lives HERE, in the service, because that is the one place every
    # caller passes through. It was previously enforced only in the HTTP
    # endpoint (#661), which left every internal caller — run triggers, the VCS
    # poller, drift detection, module impact, autodiscovery — able to create an
    # apply-capable run against a speculative CV by passing plan_only=False.
    # `fire_run_triggers` did exactly that (#1396).
    if configuration_version_id is not None and not plan_only:
        spec_cv = await db.get(ConfigurationVersion, configuration_version_id)
        if spec_cv is not None and spec_cv.speculative:
            # A configure is refused outright rather than forced plan-only,
            # because for a configure there is no such thing (#1974). The
            # forcing below exists to make an apply-capable run harmless; a
            # configure made "plan-only" would be the contradiction
            # `refuse_plan_only_configure` rejects, reached by a different door
            # and silently -- that refusal runs above this, on the caller's own
            # arguments, so it cannot see a value forced here.
            #
            # And it is the right answer on its own merits: a speculative CV is
            # an unmerged branch, and running its playbook against real hosts is
            # the fork-PR blast radius with no plan to review first.
            if is_configure:
                raise SpeculativeConfigureRefused(
                    "a configure cannot run against a speculative configuration "
                    "version: that code is unmerged, and a playbook has no "
                    "plan-only form -- its dry run is the check option"
                )
            logger.warning(
                "Forcing plan-only: run points at a speculative configuration version",
                workspace=workspace.name,
                configuration_version_id=str(configuration_version_id),
                source=source,
            )
            plan_only = True

    # The run's configure shape, resolved ONCE here (#1974). After the
    # speculative forcing above, deliberately: that forcing is what makes a run
    # plan-only, and a plan-only run has no apply for a configure to follow.
    is_configure, configure_after_apply = resolve_configure_shape(
        workspace,
        requested_configure=bool(is_configure),
        requested_after_apply=configure_after_apply,
        plan_only=bool(plan_only),
        is_destroy=bool(is_destroy),
    )
    # No second `refuse_plan_only_configure` here, deliberately. The resolution
    # above cannot produce the refused pair -- it returns no configure at all
    # when `plan_only` -- and a second call would be a runtime assertion that
    # can never fire while making the chokepoint gate
    # (`test_the_chokepoint_calls_it`) count two refusals where its whole
    # purpose is that there is exactly one. The invariant is pinned where it
    # belongs instead, on the resolver itself.
    if is_configure and not configure_after_apply:
        refuse_standalone_configure_conflicts(
            is_destroy=is_destroy,
            refresh_only=refresh_only,
            save_plan=save_plan,
            allow_empty_apply=allow_empty_apply,
            target_addrs=target_addrs,
            replace_addrs=replace_addrs,
        )

    # The ONLY enforcement of the workspace's operation declaration (#2116,
    # #1974), here because this is the only `Run` constructor on the live path
    # and so the only place fifteen callers cannot route around. It dispatches
    # on the kind resolved above: a standalone configure needs
    # `configure_enabled` and nothing else, a composite needs both. Raises
    # `PlanApplyNotEnabled` or `ConfigureNotEnabled`, both `ValueError`s; see
    # `require_run_operations` for why a caller either translates to a 4xx or
    # skips, and never re-states the rule itself.
    workspace_settings.require_run_operations(
        workspace,
        is_configure=is_configure,
        configure_after_apply=configure_after_apply,
    )

    # The manual padlock, enforced at the same chokepoint and for the same
    # reason (#1975). The dispatcher already refuses to START a queued run on a
    # locked workspace; this makes a configure say so at the point of asking
    # rather than handing back a run that silently never runs.
    workspace_settings.refuse_configure_on_locked_workspace(
        workspace,
        is_configure=is_configure,
    )

    # The workspace's playbook allow-list, at the same chokepoint and for the
    # same reason (#2527). A mistyped playbook name otherwise fails only once
    # the run has started, and a playbook that must never touch this workspace
    # was a convention rather than a control. Refuses the EFFECTIVE playbook --
    # the run's own, falling back to the workspace default -- so the bare
    # Configure path is checked too rather than only the one that names a file.
    # A no-op on every workspace with no list, which is all of them until
    # somebody writes one. Raises `PlaybookNotAllowed`, a `ValueError`; callers
    # react the way they react to the operation refusals above.
    workspace_settings.require_allowed_playbook(
        workspace,
        is_configure=is_configure,
        playbook=playbook,
    )

    # An explicit `auto_apply` argument (the CLI/API asking for a specific
    # behaviour on this one run) still means exactly what it says, so it maps
    # onto the flat modes. Only an unset argument inherits the workspace's
    # conditional mode (#1274).
    if auto_apply is None:
        auto_apply_mode = resolve_auto_apply_mode(workspace)
        # The run's own record of what it decided, derived here and nowhere
        # else — the workspace has no such boolean any more (#2503).
        auto_apply = auto_apply_mode != "never"
    else:
        auto_apply_mode = "always" if auto_apply else "never"

    # Snapshot the workspace's pool set (#1085). Element 0 lands in `pool_id`
    # and the rest in `pool_extra_ids`; they are equally eligible — the claim
    # rewrites `pool_id` to whichever pool actually takes the run.
    pool_id, pool_extra_ids = pool_set.split(pool_set.workspace_pool_ids(workspace))

    # Pin the execution version to an exact x.y.z at run creation, the
    # same way CPU/memory are snapshotted. The workspace stores the
    # operator's intent (e.g. "1.11" = "track the latest 1.11.x"); the
    # run must carry a concrete version because a bare "1.11" only
    # resolves inside the binary-cache API call — the runner's
    # upstream fallback interpolates it verbatim into a release-artifact
    # URL that requires x.y.z and 404s otherwise (#338). resolve_version
    # is Redis-cached and returns its input unchanged if it can't reach
    # the upstream index, so this never blocks run creation.
    requested_version = engine_version or workspace.engine_version
    from terrapod.services.binary_cache_service import resolve_version

    # Which tool's release list this resolves against. A Pulumi workspace's
    # `engine_version` is a Pulumi version, and `execution_backend` still says
    # "tofu" on one -- it names the Terraform-family binary and is not consulted
    # for Pulumi at all -- so resolving against it would look up "3.208" in
    # OpenTofu's index, find nothing, and pin the partial verbatim for the
    # runner to 404 on (#1559).
    version_tool = "pulumi" if workspace.engine == "pulumi" else workspace.execution_backend
    try:
        pinned_version = await resolve_version(version_tool, requested_version)
    except Exception:  # never block run creation on version resolution
        logger.warning(
            "Execution version resolution failed; pinning requested version as-is",
            requested=requested_version,
            backend=version_tool,
            exc_info=True,
        )
        pinned_version = requested_version

    # The execution environment the configure runs in. Resolved HERE because the
    # Job spec keys the entire EE sidecar on this one value: with it empty
    # `build_job_spec` adds no sidecar, no shared `tp` volume and no `fsGroup`,
    # and the configure phase then dies on its first write with
    # `[Errno 30] Read-only file system: '/tp'`. That is what EVERY configure did
    # -- the column, the wire key, the listener's read, the Job-spec branch and
    # the reconciler's EE timeout message were all built and NOTHING SET IT --
    # and it was unreachable until #1974 made a configure run creatable at all.
    #
    # `effective_ee_image` is the single resolver by design (its own docstring
    # and `test_ee_image_resolution.py` say so, and the availability endpoint
    # already states in a comment that the run path uses it, which was not true
    # until this call existed), so this calls it rather than composing a
    # reference of its own. It also owns the empty-string fallback, so
    # `ansible_version` is passed through untouched: `""` is the #2010
    # convention for "the deployment's default", not an absence.
    ee_image = ""
    if is_configure:
        from terrapod.services import ansible_ee_service

        ee_image = ansible_ee_service.effective_ee_image(
            ansible_version=workspace.ansible_version,
            ee_label=workspace.ansible_execution_environment,
        )

    # Refusals live here, not in the router (#661/#1396). An empty list stays
    # a no-op: OpenTofu sends `variables` on every run, empty when no `-var`
    # was given, so refusing on presence would 422 every CLI plan.
    from terrapod.services.variable_service import validated_run_variables

    validated_run_vars = await validated_run_variables(db, workspace.id, run_variables)

    run = Run(
        workspace_id=workspace.id,
        configuration_version_id=configuration_version_id,
        status="pending",
        message=message,
        is_destroy=is_destroy,
        is_configure=is_configure,
        configure_after_apply=configure_after_apply,
        # The shape this run executes, snapshotted from the workspace's
        # capability booleans at creation (#2939) -- the same snapshot discipline
        # as `pool_id`/`pool_extra_ids` above, and for the same reason: a run's
        # shape must not be rewritten by somebody editing the workspace while it
        # is in flight.
        #
        # Stored as a list because the column is JSONB; `run_phase_sequence` is
        # the one reader and hands back a tuple.
        #
        # NARROWED by this run's own options, which is the whole point: a
        # standalone configure created on a composite-capable workspace does
        # only the configure, and storing its workspace's full shape would make
        # it claimable as a plan -- the exact failure the claim's discriminator
        # has always existed to prevent.
        phase_sequence=list(
            resolved_phase_sequence(
                workspace,
                is_configure=is_configure,
                configure_after_apply=configure_after_apply,
            )
        ),
        ee_image=ee_image,
        playbook=playbook,
        ansible_limit=ansible_limit,
        auto_apply=auto_apply,
        auto_apply_mode=auto_apply_mode,
        plan_only=plan_only,
        source=source,
        # No engine here (#1536): a run has none of its own and always executes
        # with its workspace's. Storing a copy is what let #1523 happen — a copy
        # that defaulted to terraform sent Pulumi runs down the Terraform path.
        execution_backend=workspace.execution_backend,
        engine_version=pinned_version,
        terragrunt_enabled=workspace.terragrunt_enabled,
        terragrunt_version=workspace.terragrunt_version,
        resource_cpu=workspace.resource_cpu,
        parallelism=workspace.parallelism,
        # The configure phase's own concurrency (#2499), snapshotted ALREADY
        # RESOLVED for the same reason the EE's resources below are: `None` on
        # the workspace means "inherit `parallelism`", and a run that stored the
        # marker rather than the number could not tell you afterwards what the
        # Job was actually given.
        configure_parallelism=workspace_settings.effective_configure_parallelism(
            workspace.configure_parallelism, workspace.parallelism
        ),
        # The host-key policy, snapshotted for a reason the neighbours share and
        # one they do not. Shared: a run should behave as it was created. Its own:
        # this one is a SECURITY posture, so making it live would let someone
        # relax verification under a configure already in flight -- whereas the
        # approved KEYS are read live, so a revocation takes effect on a queued
        # run. Both are the safe direction, which is why they differ.
        ssh_host_key_policy=workspace.ssh_host_key_policy,
        # #2033's pair, snapshotted for the reason the neighbours are: the
        # runner composes its `ANSIBLE_INVENTORY_ENABLED` from what the run was
        # DISPATCHED with, so flipping the workspace setting mid-run cannot
        # widen or narrow what an already-running Job may execute -- and the
        # run stays answerable about what it was allowed to resolve.
        dynamic_inventory_enabled=workspace.dynamic_inventory_enabled,
        inventory_scripts_enabled=workspace.inventory_scripts_enabled,
        resource_memory=workspace.resource_memory,
        # The Ansible execution environment's own size (#2154), snapshotted
        # ALREADY RESOLVED: the workspace's value when it set one, otherwise the
        # deployment default. Resolved once here, by the single resolver, so the
        # concrete numbers the Job asked for stay recoverable from the run after
        # the deployment default moves -- which is exactly what the unresolved
        # `""` on the workspace could not tell you.
        **dict(
            zip(
                ("ee_resource_cpu", "ee_resource_memory"),
                workspace_settings.effective_ee_resources(
                    workspace.ee_resource_cpu, workspace.ee_resource_memory
                ),
                strict=True,
            )
        ),
        # The RESOLVED mapping — the workspace's override already merged over
        # the deployment catalogue — snapshotted for the same reason as the
        # resources above (#1901). Resolved here rather than at mint time so
        # both phases of a run agree, and so this is a record of what the plan
        # was reviewed under.
        #
        # It is NOT a licence to mint from a stale value: the mint path
        # re-resolves the requested target and refuses when it no longer matches
        # this, because minting from the snapshot alone would hand the apply a
        # token the cloud has since stopped accepting and the failure would land
        # inside the engine, possibly after a partial apply.
        oidc_audiences=cloud_identity_resolver.resolve_for_workspace(workspace, settings=settings),
        pool_id=pool_id,
        pool_extra_ids=pool_extra_ids,
        created_by=created_by,
        is_drift_detection=is_drift_detection,
        target_addrs=target_addrs or None,
        replace_addrs=replace_addrs or None,
        refresh_only=refresh_only,
        refresh=refresh,
        allow_empty_apply=allow_empty_apply,
        save_plan=save_plan,
        run_variables=(json.dumps(validated_run_vars) if validated_run_vars else None),
    )
    db.add(run)
    await db.flush()

    # The inventory this configure targets, pinned as the run's own artifact
    # (#2021). After the flush because it is keyed on the run id, and before
    # anything can dispatch the run.
    #
    # Nothing is fetched here. The git half comes from the run's configuration
    # version, which the VCS poller already collected when the code changed --
    # the same shape Terraform has always had, applied to Ansible code and
    # inventory. That is also what keeps the inventory and the playbook on ONE
    # commit: resolving the branch head instead would let a push between this
    # run's CV being built and the configure launching give it a playbook from
    # one commit and an inventory from another, with nothing to say so.
    #
    # It RAISES rather than degrading. A configure whose target set cannot be
    # resolved must not be dispatched -- the Job would start, fail inside the
    # phase, and have consumed a runner slot to report something that was
    # already knowable here. The refusal reaches whoever asked for the run.
    if is_configure:
        from terrapod.services import inventory_narrowing, inventory_resolve

        art_key, document = await inventory_resolve.write_run_artifact(db, run)

        # A configure the PLATFORM derived is narrowed to the hosts whose
        # resolved configuration actually moved (#2229). One somebody ASKED for
        # is not: a person who queues a configure without a limit means "the
        # workspace's default", so narrowing it would override a request rather
        # than bound a side effect.
        #
        # A COMPOSITE is excluded here and narrowed at the hand-over instead.
        # Its inventory is only knowable once the apply has finished moving the
        # estate (#2230), so a limit computed now would name a pre-apply host
        # set -- the exact staleness that fix exists to remove.
        #
        # Narrowed against the SAME document that was just written, never a
        # second resolution: the limit may only name hosts the artifact
        # contains, and a `--limit` matching nothing exits 1.
        if not ansible_limit and inventory_narrowing.is_derived_configure(run):
            run.ansible_limit = await inventory_narrowing.limit_for(
                db, run, workspace, current=document
            )

        # What that limit actually SELECTS, recorded on the artifact (#2690).
        # After the narrowing above, because that is what may have set the limit
        # in the first place.
        await inventory_resolve.stamp_targeted_hosts(db, run, document, art_key, workspace)

    # In the Terraform Enterprise vocabulary the run's post-plan task stage
    # exists from the start, as it does there: the CLI reads a run's stages
    # once, right after creating it, and never sees one added later (#1704).
    #
    # Not for a STANDALONE configure, which has no plan to follow. The only
    # caller of `create_task_stage(..., "post_plan")` is `complete_plan`, which
    # such a run never reaches -- so the stage would be reserved `pending`,
    # never start, and be cancelled when the run ended. That is visible: the
    # run document carries a task-stages relationship, so an operator with a
    # mandatory post-plan task sees a gate on a configure and is entitled to
    # read it as one having run. It never did (#2435).
    #
    # A COMPOSITE configure keeps its reservation, because its apply half does
    # plan and does reach `complete_plan`. That asymmetry is exactly why this
    # cannot be `run.is_configure` -- see `is_standalone_configure`.
    from terrapod.config import settings

    if settings.runs.tfe_post_plan_decisions and not is_standalone_configure(run):
        from terrapod.services import run_task_service

        await run_task_service.reserve_task_stage(db, run.id, workspace.id, "post_plan")

    RUNS_CREATED.labels(source=source, plan_only=str(plan_only)).inc()

    logger.info(
        "Run created",
        run_id=str(run.id),
        workspace=workspace.name,
        status=run.status,
    )

    # Enqueue run:created notification
    await _enqueue_notification(run, "pending")

    # Published after the commit, not here -- see `services/run_events.py`.
    run_events.defer_status_change(
        db,
        run_id=str(run.id),
        workspace_id=str(run.workspace_id),
        old_status="",
        new_status="pending",
    )

    return run


async def transition_run(
    db: AsyncSession,
    run: Run,
    target_status: str,
    error_message: str = "",
) -> Run:
    """Transition a run to a new status."""
    await ha_role.ensure_leader("transition runs")
    # A plan-only run can never reach an apply, whatever asks. The guard in
    # `confirm_run` was NOT enough and its comment claiming to cover "every
    # caller" was wrong: the listener status endpoint
    # (routers/runs.py, PATCH .../listeners/{lid}/runs/{rid}) passes a
    # caller-chosen `target_status` straight here, and plan-only runs are
    # deliberately routed down that branch. A listener that already owns the run
    # could PATCH it to `confirmed` and then `applying`, applying a
    # configuration a MANDATORY policy set had rejected — the whole point of
    # GHSA-w67x-7rf5-w65g — and in the process also skipping the workspace
    # manual lock, the #646/#647 staleness guards, the speculative-CV check and
    # the apply-then-merge mergeability gate, none of which live here either.
    #
    # So the invariant belongs at the one place every path funnels through. The
    # two pre-apply gates short-circuit on `run.plan_only` saying "there is no
    # apply to block"; this is what finally makes that true.
    if run.plan_only and target_status in ("confirmed", "applying"):
        raise ValueError(
            f"this run is plan-only and cannot be applied (refused transition to "
            f"{target_status!r}) — queue an apply run instead"
        )
    if not can_transition(run.status, target_status):
        raise ValueError(f"Invalid transition: {run.status} → {target_status}")

    now = now_utc()
    old_status = run.status
    run.status = target_status

    if error_message:
        run.error_message = error_message
    elif target_status in ("planned", "applied"):
        # A phase that completed has nothing to explain: drop a failure reason
        # its runner reported before being retried and succeeding (#1631).
        run.error_message = ""

    # Clear stale Job state when entering apply phase.
    # The plan phase's job_name and Redis job_status would otherwise cause
    # Phase-keyed Redis status prevents stale plan "succeeded" from leaking
    # into the apply phase (tp:job_status:{run_id}:plan vs :apply). We still
    # clear the plan key as hygiene and reset job_name so the reconciler
    # ignores this run until the new apply Job is reported.
    if target_status == "applying":
        run.job_name = None
        run.job_namespace = None
        try:
            from terrapod.redis.client import delete_job_status

            await delete_job_status(str(run.id), "plan")
        except Exception:
            pass  # Best-effort cleanup

    # Track phase timestamps
    if target_status == "planning":
        run.plan_started_at = now
        # Snapshot the state version this plan is computed against (#647): the
        # runner downloads the current state at plan start, so if the workspace's
        # serial later advances the plan is stale and the apply is blocked. None =
        # no baseline yet (first apply) → the state-staleness guard never fires.
        run.plan_state_serial = await current_state_serial(db, run.workspace_id)
    elif (
        target_status in ("planned", "errored") and run.plan_started_at and not run.plan_finished_at
    ):
        run.plan_finished_at = now
    elif target_status == "applying":
        run.apply_started_at = now
    elif target_status == "confirmed" and old_status == "applying":
        # The apply-phase unclaim (#1646): no apply ran, so it has no start
        # time — else a later error would record an apply that never happened.
        run.apply_started_at = None
    elif (
        target_status in ("applied", "errored")
        and run.apply_started_at
        and not run.apply_finished_at
    ):
        run.apply_finished_at = now

    # The configure phase's own pair (#1988), stamped on the same rules as the
    # two above so a configure run's timeline reads like any other.
    #
    # `configure_started_at` is NOT merely symmetric. `_apply_status` has to
    # tell "the apply failed" from "the apply succeeded and the configure
    # failed", and those two runs are both `errored` with both apply timestamps
    # set -- so this stamp is the only thing that distinguishes them. Set it on
    # ENTERING `configuring`, before anything can fail, or the discrimination
    # is unavailable exactly when it is needed.
    if target_status == "configuring" and not run.configure_started_at:
        run.configure_started_at = now
    elif (
        target_status in ("applied", "errored", "canceled")
        and run.configure_started_at
        and not run.configure_finished_at
    ):
        run.configure_finished_at = now

    # A run that ends before its reserved post-plan stage started never will
    # start it. Only the Terraform Enterprise vocabulary reserves stages, and
    # only it shows them to the CLI, which would otherwise poll one forever.
    from terrapod.config import settings

    if target_status in TERMINAL_STATES and settings.runs.tfe_post_plan_decisions:
        from terrapod.services import run_task_service

        await run_task_service.cancel_pending_stages(db, run.id)

    await db.flush()

    RUNS_TRANSITIONED.labels(from_status=old_status, to_status=target_status).inc()
    if target_status in TERMINAL_STATES:
        RUNS_TERMINAL.labels(status=target_status).inc()
    if run.plan_started_at and run.plan_finished_at and target_status in ("planned", "errored"):
        duration = (run.plan_finished_at - run.plan_started_at).total_seconds()
        RUN_PLAN_DURATION.labels(status=target_status).observe(duration)
    if run.apply_started_at and run.apply_finished_at and target_status in ("applied", "errored"):
        duration = (run.apply_finished_at - run.apply_started_at).total_seconds()
        RUN_APPLY_DURATION.labels(status=target_status).observe(duration)

    logger.info(
        "Run transitioned",
        run_id=str(run.id),
        from_status=old_status,
        to_status=target_status,
    )

    # Published after the commit, not here. A subscriber that refetches on
    # receipt must not be able to read the pre-transition row (#2720).
    run_events.defer_status_change(
        db,
        run_id=str(run.id),
        workspace_id=str(run.workspace_id),
        old_status=old_status,
        new_status=target_status,
    )

    # Notify listeners when a run becomes claimable
    if target_status in ("queued", "confirmed") and run.pool_id:
        await _publish_run_available(run)
    # A freed slot: when a run reaches a terminal state it releases the runner
    # capacity it held, so nudge its pool to re-drive any backlog immediately
    # rather than waiting for the listener's ~30s poll fallback (#750). The
    # listener drains everything that now fits in one pass; a spurious nudge on
    # an idle pool just yields a 204, so this is safe to fire unconditionally on
    # terminal transitions.
    elif target_status in TERMINAL_STATES and run.pool_id:
        await _publish_run_available(run)

    # Auto-discard superseded runs. When a full run becomes claimable
    # (`queued`), discard older un-applied full runs on the same workspace
    # that it supersedes — releasing the lock a stale `planned` run holds so
    # this run can dispatch. (The mirror "planning race" case — a run that
    # finishes planning only to find a newer run already waiting — is handled
    # at the end of complete_plan, once the run has fully settled into
    # `planned`, to avoid mutating it mid-transition.)
    if target_status == "queued":
        await supersede_stale_runs(db, run)

    # Fire run triggers when a non-speculative run completes apply.
    #
    # Not for a STANDALONE configure (#1974), which also ends in `applied`: a
    # run trigger means "this workspace's state changed, re-plan what depends
    # on it", and a playbook changed no state. A composite's apply did, so it
    # fires here as any apply does.
    if target_status == "applied" and not run.plan_only and not is_standalone_configure(run):
        await fire_run_triggers(db, run.workspace_id)

    # A successful (non-speculative) apply brings tofu/terraform state into
    # agreement with the recorded state — by definition there is no divergence
    # right now, so clear any stale state_diverged flag. This is the ONLY thing
    # that clears it for a workspace whose applies are serial-neutral no-ops (a
    # perpetual phantom diff — write-only attributes re-sent every apply, e.g.
    # auth0 client secrets): tofu doesn't bump the serial, the runner skips the
    # redundant state upload, so the upload-path clear (run_artifacts / tfe_v2
    # state-version content) never fires. Without this the flag — once set —
    # sticks forever even though every subsequent apply succeeds. db.get is
    # identity-mapped, so this shares the session-cached Workspace with the
    # drift-status block below (no extra round trip).
    # Excluded for a standalone configure for the same reason, and here the
    # direction matters: clearing the flag would report a reconciliation that
    # never happened, hiding a real divergence behind a playbook run (#1974).
    if target_status == "applied" and not run.plan_only and not is_standalone_configure(run):
        ws = await db.get(Workspace, run.workspace_id)
        if ws is not None and ws.state_diverged:
            ws.state_diverged = False

    # A successful non-speculative apply means tofu/terraform just
    # brought state into agreement with the configured infrastructure
    # — by definition, drift is zero right now. Reset drift_status to
    # "no_drift" (clearing any stale "errored" / "drifted" from a
    # prior check) AND advance drift_last_checked_at to the apply
    # time so the next periodic drift check fires after the configured
    # interval rather than racing immediately. Skips drift-detection
    # runs (they have their own status writer in
    # drift_detection_service.handle_drift_run_completed) and is
    # gated on drift_detection_enabled so the write is cheap on
    # workspaces that don't use the feature.
    # Standalone configures are excluded with the two blocks above: a playbook
    # run says nothing about whether state matches the configuration, so
    # recording `no_drift` and advancing the clock would suppress the next real
    # drift check on the strength of work that did not look at state (#1974).
    if (
        target_status == "applied"
        and not run.plan_only
        and run.source != "drift-detection"
        and not is_standalone_configure(run)
    ):
        ws = await db.get(Workspace, run.workspace_id)
        if ws is not None and ws.drift_detection_enabled:
            ws.drift_status = "no_drift"
            ws.drift_last_checked_at = now_utc()
            # Apply just reconciled state to the desired config — the previous
            # drift run is no longer the canonical "explain the current
            # status" link. Clear it so the workspace-list badge falls back
            # to the no-link state until the next drift run completes.
            ws.drift_latest_run_id = None

    # #314 / #535: a successful opt-in autodiscovery OR catalog destroy
    # archives the workspace (soft-delete; retained for audit). Literal
    # source compare avoids importing the lifecycle/catalog services (they
    # import us).
    if (
        target_status == "applied"
        and run.is_destroy
        and not run.plan_only
        and run.source in ("autodiscovery-lifecycle", "catalog-lifecycle")
    ):
        ws = await db.get(Workspace, run.workspace_id)
        if ws is not None and ws.lifecycle_state != "archived":
            ws.lifecycle_state = "archived"
            kind = "autodiscovery" if run.source == "autodiscovery-lifecycle" else "catalog"
            ws.lifecycle_reason = f"{kind} destroy completed — archived"

    # An agent Pulumi run that ended without its CLI completing the update leaves
    # the stack held (#1882). Every terminal state, `applied` included: a CLI that
    # died just after its last checkpoint leaves the same residue as one that was
    # killed, and the handler is a no-op when the update was completed properly.
    if target_status in TERMINAL_STATES:
        await _enqueue_pulumi_run_ended(db, run)

    # The run's own runner tokens stop working here (GHSA-xmrf-hxq9-m59m). A
    # runner token is a stateless HMAC good for its whole TTL — up to two hours —
    # so without this a token from a finished run, or one sitting in a lingering
    # debug pod, kept authenticating long after there was anything legitimate
    # left for it to do. Best-effort: the auth path also checks the run's status,
    # so this makes the revocation PROMPT rather than making it correct.
    if target_status in TERMINAL_STATES:
        from terrapod.auth.runner_token_state import revoke_run_tokens

        await revoke_run_tokens(run.id)

    # Enqueue notification for this status change
    await _enqueue_notification(run, target_status)

    # Enqueue VCS commit status for VCS-sourced runs
    if run.vcs_commit_sha:
        await _enqueue_vcs_status(run, target_status)

    # Enqueue module test status when a module-test run reaches a meaningful state
    if run.source == "module-test" and (run.module_impact_module_id or run.module_overrides):
        await _enqueue_module_test_status(run, target_status)

    # Enqueue drift status update when a drift detection run reaches a terminal state.
    # Plan-only drift runs end in "planned" (not in TERMINAL_STATES), so check that too.
    drift_terminal = TERMINAL_STATES | {"planned"}
    if run.is_drift_detection and target_status in drift_terminal:
        await _enqueue_drift_completed(run)

    # AI plan summariser (#401) — failure-analysis kind only.
    # The `plan_summary` kind is enqueued from
    # routers/run_artifacts.upload_plan_json_output AFTER the runner has
    # uploaded the structured plan JSON. Firing it here on the `planned`
    # transition raced the runner: transition_run runs on the
    # plan-result POST, but plan-json-output upload happens a few
    # operations later in the runner entrypoint, so the summariser
    # would hit `Object not found` half the time. Errored plans never
    # upload JSON, so failure-analysis still belongs here.
    # Fire failure-analysis for any errored run — plan-phase OR apply-
    # phase (#419). Apply failures are arguably the case where the
    # structured analysis helps most: they often leave infrastructure
    # in a partial state, and the operator needs to know what changed
    # and what didn't before retrying. The summariser reads the
    # apply log when apply_started_at is set, else the plan log.
    if target_status == "errored":
        await _enqueue_ai_plan_summary(run, "failure_analysis")

    return run


async def pre_apply_gate(db: AsyncSession, run: Run) -> tuple[str, str]:
    """Judge this run's `pre_apply` run task stage (#1837).

    The single predicate behind BOTH routes into `confirmed` — the human
    `confirm_run` and the automatic `_auto_apply_if_permitted`. It has to be
    shared: `_auto_apply_if_permitted` transitions straight to `confirmed`
    without going through `confirm_run`, so a gate written into `confirm_run`
    alone would be silently absent on every auto-applying workspace — enforced
    where a person is watching and skipped where nobody is. That is the defect
    class this boundary exists to close, so `test_run_task_stages.py` pins
    both call sites.

    Returns `(verdict, message)`. The callers differ in what they do with a
    non-passing verdict, which is why this returns rather than raises:
    `confirm_run` surfaces it as a 409 to the person who asked, while the
    auto-apply path records it and leaves the run `planned` — it must never
    raise into a reconciler tick.

    There is deliberately no override (see `run_task_service.OVERRIDABLE_STAGES`).
    """
    from terrapod.services import run_task_service

    verdict = await run_task_service.evaluate_gate(db, run, "pre_apply")
    if verdict == run_task_service.GATE_PASSED:
        return verdict, ""
    if verdict == run_task_service.GATE_RUNNING:
        return verdict, "a pre-apply run task is still running"
    names = await run_task_service.failed_task_summary(db, run.id, "pre_apply")
    detail = f" ({names})" if names else ""
    return verdict, (
        f"a mandatory pre-apply run task failed{detail} — this verdict is final; "
        "discard the run, fix the cause, and plan again"
    )


async def _auto_apply_if_permitted(db: AsyncSession, run: Run) -> Run:
    """Confirm a `planned` run on the auto-apply path, honouring the guards.

    Shared by both auto-apply entry points (`always` from `complete_plan`,
    and the conditional modes from `evaluate_conditional_auto_apply`) so the
    guard set cannot drift between them — the composition of staleness and
    the manual lock is the part that must stay identical.
    """
    locked_ws = await db.get(Workspace, run.workspace_id)
    # Defensive staleness guard on the auto-apply path (#646/#647): if the
    # state moved or the TTL lapsed between plan completion and this
    # transition, discard rather than auto-apply a stale plan.
    stale = await _staleness_reason(db, run, locked_ws)
    if stale is not None:
        run = await discard_run(db, run, reason=stale)
        logger.info("Auto-apply plan stale — discarded", run_id=str(run.id), reason=stale)
        return run
    # Respect a manual workspace lock even on auto-apply: leave the run
    # `planned` for a human to apply after unlocking, rather than
    # auto-applying past the operator's lock.
    if locked_ws is None or not locked_ws.locked:
        # Pre-apply run task gate (#1837). Last, so a run held here has already
        # cleared staleness and the lock — the wait only ever happens for a run
        # that would otherwise be about to apply.
        verdict, reason = await pre_apply_gate(db, run)
        if verdict != "passed":
            # Stay `planned` and SAY WHY. Declining silently is how a run parks
            # in `planned` forever with nothing to read, which is the failure
            # `evaluate_conditional_auto_apply` already had to be fixed for
            # once. A still-running gate re-drives from the callback; a failed
            # one is final and waits for a human to discard it.
            run.auto_apply_declined_reason = reason[:200]
            await db.flush()
            logger.info(
                "Auto-apply held by pre-apply run task gate",
                run_id=str(run.id),
                verdict=verdict,
            )
            return run
        run = await transition_run(db, run, "confirmed")
    return run


async def redrive_auto_apply(db: AsyncSession, run: Run) -> Run:
    """Re-decide auto-apply for a run already sitting in `planned` (#1837).

    The re-drive the `pre_apply` boundary needs, and the reason it needs its
    own: the reconciler only works runs in `planning`/`applying`, and
    `_complete_plan` returns early once a run is `planned`. So nothing
    re-enters the auto-apply decision after the plan has landed — a run held
    by a pre-apply gate would sit in `planned` forever with no error, which is
    the exact failure `evaluate_conditional_auto_apply` already had to be
    fixed for once. The run task callback calls this when the gate clears.

    Mirrors the two auto-apply calls at the tail of `_complete_plan` in the
    same order, so a run reaching `confirmed` by this route has been judged by
    the same guards as one reaching it the ordinary way. Idempotent and safe
    on a run that should not apply: every exit that is not an unambiguous
    "yes" leaves it `planned`.
    """
    if run.status != "planned" or run.plan_only:
        return run
    if resolve_auto_apply_mode(run) == "always":
        run = await _auto_apply_if_permitted(db, run)
    if run.status == "planned":
        run = await evaluate_conditional_auto_apply(db, run)
    return run


async def evaluate_conditional_auto_apply(db: AsyncSession, run: Run) -> Run:
    """Decide a `create` / `create_update` auto-apply once the counts exist.

    Called from the plan-JSON upload, which is the first moment the plan's
    shape is known (the runner POSTs `plan-result` — and so drives
    `complete_plan` — before it uploads the JSON).

    Every exit that is not an unambiguous "yes" leaves the run `planned` for
    a human. That includes the plan JSON never arriving at all: the upload is
    best-effort, so a failed upload simply means nobody auto-applies, which
    is the correct direction to fail.
    """
    if run.status != "planned" or run.plan_only:
        return run
    mode = resolve_auto_apply_mode(run)
    if mode not in CONDITIONAL_AUTO_APPLY_MODES:
        return run

    permitted = plan_shape_permits_auto_apply(run, mode)
    if permitted is None:
        # Recorded, not just logged (#1560): a run parked here looks identical
        # to one nobody configured to auto-apply, and an operator has no way to
        # tell which without the reason on the run.
        #
        # This runs twice on the normal path — once from `complete_plan`, before
        # the plan artifact carrying the counts has arrived, and again when it
        # does — so the reason is provisional and the second pass clears it. It
        # is what the run is left with only if the counts never come.
        run.auto_apply_declined_reason = (
            "The plan's changes were not reported, so a conditional auto-apply "
            "could not judge them. Confirm the run to apply it."
        )
        await db.commit()
        logger.info(
            "Conditional auto-apply skipped — plan shape unknown",
            run_id=str(run.id),
            mode=mode,
        )
        return run

    # The counts are here, so whatever an earlier pass said about not having
    # them is now wrong: a run that auto-applies must not carry a declined
    # reason, and one held below gets the real one.
    run.auto_apply_declined_reason = ""
    if not permitted:
        run.auto_apply_declined_reason = describe_plan_shape(run)
        await db.commit()
        logger.info(
            "Conditional auto-apply declined — held for review",
            run_id=str(run.id),
            mode=mode,
            reason=run.auto_apply_declined_reason,
        )
        return run

    logger.info("Conditional auto-apply permitted", run_id=str(run.id), mode=mode)
    return await _auto_apply_if_permitted(db, run)


def _holds_failed_run_tasks(run: Run) -> bool:
    """Whether a failed mandatory post-plan run task holds the run (#1704).

    Terraform Enterprise holds such a run for a decision, which is what the CLI
    expects; 1.x errors it. A plan-only run has nothing to apply, so there is no
    decision to wait for and it still errors.
    """
    from terrapod.config import settings

    return settings.runs.tfe_post_plan_decisions and not run.plan_only


async def complete_plan(
    db: AsyncSession,
    run: Run,
    has_changes: bool | None = None,
) -> Run:
    """Land the plan, then refresh the PR status comment.

    A thin wrapper over :func:`_complete_plan`, which holds the actual
    post-plan logic. The refresh lives out here because `_complete_plan` has
    six exits — three of them the gates holding the run — and the held exits
    are exactly the ones the comment needs to report ("blocked by policy").
    Hooking each one separately is how one gets missed.

    Only the racer that actually did the work reports: `_complete_plan` is
    idempotent and returns early when the run has already left `planning`, so
    the loser would otherwise re-post the same comment.
    """
    from terrapod.services import vcs_status_comment

    did_the_work = run.status == "planning"
    run = await _complete_plan(db, run, has_changes)
    if did_the_work:
        await vcs_status_comment.refresh_for_run(db, run, "plan")
    return run


async def _complete_plan(
    db: AsyncSession,
    run: Run,
    has_changes: bool | None = None,
) -> Run:
    """Drive a `planning` run to its post-plan terminal state.

    Idempotent landing point shared by the two paths that can authoritatively
    declare a plan finished:

    1. The runner Job posting `/plan-result` (runner is source of truth — it
       has the exit code and the diff in hand).
    2. The reconciler observing the K8s Job as Completed via the listener
       (indirect; covers the case where the runner died before posting).

    Either path can race the other. The first one to win does the work; the
    second sees `run.status != "planning"` and returns the run unchanged.

    Mirrors the previous behaviour of `_handle_succeeded` in the reconciler:
    optionally runs post-plan task stages, transitions to `planned`, releases
    the lock for plan-only runs, short-circuits zero-change non-speculative
    plans straight to `applied`, and auto-applies when configured.
    """
    from terrapod.services import run_task_service

    # Idempotency guard — both callers can race; later one is a no-op.
    if run.status != "planning":
        return run

    # Stamp the plan-phase end timestamp now, before the run-task and policy
    # gates can hold the run in `planning`. Semantically the plan phase is
    # done (the runner posted plan-result or its Job reported success); the
    # gates are a downstream platform concern. Doing this here keeps the
    # `planned-at` UI timestamp tied to "plan finished" rather than "gates
    # cleared", and makes the field available to anything else that wants
    # it (metrics, confirm_run, drift detection) regardless of how long
    # the run is held by a gate.
    if run.plan_finished_at is None and run.plan_started_at is not None:
        from terrapod.db.models import now_utc

        run.plan_finished_at = now_utc()

    if has_changes is not None:
        run.has_changes = has_changes

    # Post-plan task stage gate. If the stage isn't passed/overridden yet,
    # leave the run in `planning` for the next reconciler tick to re-check.
    ts = await run_task_service.create_task_stage(db, run.id, run.workspace_id, "post_plan")
    if ts is not None:
        stage_status = await run_task_service.resolve_stage(db, ts.id)
        if stage_status not in ("passed", "overridden"):
            if stage_status == "failed" and not _holds_failed_run_tasks(run):
                await transition_run(
                    db, run, "errored", error_message="Post-plan task stage failed"
                )
            # Otherwise the run stays in `planning`: its tasks are still running,
            # or a failed mandatory task holds it for an override or a discard
            # (#1704), exactly as a failed mandatory policy set does.
            else:
                # Still pending/running: the run is held, and the PR needs to
                # say so rather than showing a turning gear indefinitely.
                await _enqueue_gate_hold_status(run)
            return run

    # Post-plan OPA policy gate (#343). The runner has already evaluated
    # applicable policies and posted results to /policy-results before
    # posting plan-result — so by the time we get here the
    # policy_evaluation rows already exist (or there were no applicable
    # sets). A mandatory unoverridden failure keeps the run in
    # `planning` (surfaced via the run's policy-checks attribute) rather
    # than erroring it — the idempotent complete_plan then re-drives
    # the run once an admin overrides, with no reconciler race.
    from terrapod.services import policy_set_service

    gate = await policy_set_service.evaluate_post_plan(db, run)
    if gate != policy_set_service.GATE_PASSED:
        await _enqueue_gate_hold_status(run)
        return run

    # Post-plan security-scan gate (#1036) — the deterministic Checkov/Trivy
    # twin of the policy gate above, with identical semantics: an enforced
    # blocking/errored scan holds the run in `planning` (surfaced via the run's
    # security-scan attribute) so an admin override re-drives cleanly. off /
    # advisory never block.
    from terrapod.services import security_scan_service

    scan_gate = await security_scan_service.evaluate_post_plan(db, run)
    if scan_gate != security_scan_service.GATE_PASSED:
        await _enqueue_gate_hold_status(run)
        return run

    # Post-plan AI policy gate (#1766) — the judgement-call sibling of the two
    # gates above. It sits LAST because it is the only one whose evidence may
    # not exist yet: the summariser runs in the API and is enqueued from the
    # plan-JSON upload, after this function. A mandatory gate therefore holds
    # the run in `planning` until the verdict lands and the summariser
    # re-drives this idempotent function, rather than failing it for evidence
    # the runner was never asked to produce. Going last means a run held for a
    # verdict has already cleared OPA and the scan, so the wait only ever
    # happens for a run that would otherwise be about to apply.
    from terrapod.services import ai_policy_service

    ai_gate = await ai_policy_service.evaluate_post_plan(db, run)
    if ai_gate != ai_policy_service.GATE_PASSED:
        await _enqueue_gate_hold_status(run)
        return run

    run = await transition_run(db, run, "planned")

    # Zero-change non-speculative plans short-circuit straight to `applied`.
    # No apply Job is launched — the runner couldn't change anything anyway,
    # and an empty apply triggers the duplicate-serial 500 on state upload.
    #
    # A COMPOSITE still hands over to its configure (#2773). Skipping the apply
    # JOB is right; ending the RUN is not, and those were the same act when this
    # was written because `applied` was terminal for every shape. The workspace
    # asked for a configure after its apply, all four post-plan gates above have
    # passed, and a configure does not depend on the apply having changed
    # anything -- so a plan that finds nothing to do must not silently withdraw
    # it. `docs/ansible-configure.md` promises "every apply on this workspace",
    # and this run reports an `applied-at` timestamp either way.
    #
    # The question is the RUN'S OWN SEQUENCE (#2939): does anything follow the
    # apply? That used to be asked as `is_configure AND configure_after_apply`
    # to mirror the claim loop, which was the same answer while a configure was
    # the only thing that could follow -- and is now one of three.
    if not run.plan_only and run.has_changes is False:
        if next_phase_after(run, "apply") is not None:
            # Through `applying` rather than around it: the next phase is
            # claimed out of a status, so the no-op path has to REACH that
            # status rather than step over it (#2773). No apply Job launches
            # either way.
            run = await transition_run(db, run, "applying")
            handed_over = await _hand_over_to_next_phase(db, run, ended="apply")
            if handed_over is not None:
                logger.info(
                    "Plan succeeded — no changes, no apply Job, handed over",
                    run_id=str(run.id),
                    awaiting=next_phase_after(run, "apply"),
                )
                return handed_over
            return run
        run = await complete_planned_as_noop(db, run)
        logger.info("Plan succeeded — no changes, skipping apply", run_id=str(run.id))
        return run

    # `always` decides here, on the plan-result POST, exactly as it always
    # has. The conditional modes need the per-action counts, which only land
    # with the plan JSON (strictly later) — they are driven from
    # `evaluate_conditional_auto_apply` instead. Keeping `always` here means
    # an existing auto-applying workspace is untouched by #1274, including
    # its timing, and never becomes dependent on a best-effort upload.
    if resolve_auto_apply_mode(run) == "always" and not run.plan_only:
        run = await _auto_apply_if_permitted(db, run)

    # ...and the conditional modes get a second chance here, because the
    # plan-JSON upload is not always the last thing to happen.
    #
    # `evaluate_conditional_auto_apply` returns immediately unless the run
    # is already `planned`. When a post-plan gate is outstanding — a run
    # task stage, a mandatory OPA policy, an enforced security scan — this
    # function leaves the run in `planning`, and the runner uploads the
    # plan JSON *after* the plan-result POST. So on a gated workspace the
    # upload-side evaluation always fired against a `planning` run and
    # declined, and nothing evaluated again when the gate cleared and the
    # reconciler re-drove us to `planned`: the run parked in `planned`
    # forever with no error and no declined-reason. Re-running it here
    # covers every path that reaches `planned` late. It is idempotent —
    # the status guard makes the common (ungated) case a no-op, since the
    # upload-side call already settled it.
    if not run.plan_only and run.status == "planned":
        run = await evaluate_conditional_auto_apply(db, run)

    # Born-superseded (planning race): a run that settled into `planned`
    # awaiting confirmation, only to find a newer full run already waiting,
    # was superseded while it planned — the queued-time supersede couldn't
    # see it while it was still `planning`. Discard it now so the newer run
    # can take the workspace lock. Only applies to a run still sitting in
    # `planned` (not one that auto-applied or short-circuited to applied).
    if (
        run.status == "planned"
        and _is_supersedeable_kind(run)
        and not is_deferred_saved_plan(run)
        and await _has_newer_live_run(db, run)
    ):
        run = await discard_run(db, run)
        logger.info("Plan superseded by newer run — discarded", run_id=str(run.id))
        return run

    logger.info("Plan succeeded", run_id=str(run.id))
    return run


async def _evaluate_merge_gate(db: AsyncSession, run: Run) -> None:
    """Ask the cross-workspace auto-merge gate to re-evaluate this run's PR.

    **The one producer of the only automatic route to a provider merge.**
    `vcs_apply_completed` has exactly one other caller -- a PR comment command --
    and no periodic sweep, so a run that does not enqueue this is a run the gate
    is never asked about.

    Split out of :func:`_after_apply_landed` (#2775), which paired it with
    `_invalidate_sibling_pr_plans`. On a zero-change run those two want
    OPPOSITE answers, which is why the pair could not simply be called:

    * the gate **accepts** such a run explicitly -- `_meets_required_state` reads
      `run.status == "applied" or (run.status == "planned" and run.has_changes is
      False)`, commented "Apply succeeded, OR plan reported no changes
      (state-equivalent)". It was simply never asked, because the zero-change
      short-circuit reached `applied` without these follow-ups;
    * the invalidation is scoped by its own docstring to "after a successful
      **state-mutating** apply", and a zero-change apply moves no serial -- that
      is the whole reason the short-circuit exists -- so sibling plans against
      "pre-apply" state are still valid, and cancelling them would be a new
      defect rather than a fix.

    Asking is safe in a way merging would not be: the handler requires EVERY
    PR-affected workspace to have met its own bar, so an early ask on a PR whose
    other workspaces have not applied yet simply answers no.
    """
    if run.vcs_pull_request_number is None:
        return
    # A STANDALONE configure never earns it, because no apply landed. It can
    # carry a pull-request number: a push run is attributed to the PR whose
    # merge produced the commit (#1878), and a git-driven configure is a push
    # run. Without this guard such a configure would arm auto-merge on the
    # strength of a playbook run.
    if is_standalone_configure(run):
        return
    ws = await db.get(Workspace, run.workspace_id)
    if ws is None:
        return
    from terrapod.services.scheduler import enqueue_trigger

    # Enqueued rather than evaluated here, which keeps the transition
    # synchronous and the gate evaluation async.
    await enqueue_trigger(
        "vcs_apply_completed",
        {
            "run_id": str(run.id),
            "workspace_id": str(ws.id),
            "pr_number": run.vcs_pull_request_number,
        },
        dedup_key=f"vcs_apply_completed:{run.id}",
    )


async def _after_apply_landed(db: AsyncSession, run: Run) -> None:
    """The follow-ups a STATE-MUTATING apply earns once it has landed.

    Extracted because a COMPOSITE run earns them at the END of the run rather
    than at the end of its apply (#1974). Auto-merge is the one that matters:
    merging the pull request the moment the apply lands would merge it while
    the configure that apply exists to feed is still running, and a configure
    that then fails would have merged on the strength of half a run. `applied`
    means applied AND configured (#1988), so these fire there, which is also
    where run triggers, notifications and drift already fire.

    **State-mutating** is load-bearing in that first line (#2775). A run whose
    plan found no changes earns the merge-gate half and not the invalidation,
    so it calls :func:`_evaluate_merge_gate` directly rather than this.
    """
    if run.vcs_pull_request_number is None:
        return
    # A STANDALONE configure never earns them, because no apply landed. It can
    # carry a pull-request number: a push run is attributed to the PR whose
    # merge produced the commit (#1878), and a git-driven configure is a push
    # run. Without this guard such a configure would invalidate sibling PR
    # plans and arm auto-merge on the strength of a playbook run.
    if is_standalone_configure(run):
        return
    ws = await db.get(Workspace, run.workspace_id)
    if ws is None:
        return
    # Invalidate stale sibling-PR plans on the same workspace, then ask the
    # cross-workspace gate about the PR this run was associated with.
    await _invalidate_sibling_pr_plans(db, ws.id, run.id, run.vcs_pull_request_number)
    await _evaluate_merge_gate(db, run)


async def _hand_over_to_configure(db: AsyncSession, run: Run) -> Run:
    """Hand a composite run from its ended apply to its configure (#1974).

    **The one producer of "the apply phase has ended and the configure has
    not started"**, extracted (#2773) because there are two ways to reach it:
    an apply Job that finished, and a plan that found nothing for an apply Job
    to do. The second used to end the run instead, which withdrew the configure
    the workspace had asked for -- a divergence that was invisible because both
    paths looked complete on their own.

    **A COMPOSITE does not go terminal here.** Its apply has finished and its
    configure has not started, and the run has to stay live through both or the
    whole point is lost: `_serve_log` closes a phase stream when the RUN is
    terminal, so a run that reached `applied` here would disconnect the CLI
    before the configure it is attached to had run (#1988).

    It stays in `applying` rather than moving to `configuring`, deliberately:
    the status change is what the claim must perform, because a listener
    claiming work it has not been handed is the double-claim race. Marking the
    run `configuring` here would leave the claim with no state to change and
    two listeners could each launch a configure Job. So the hand-over is
    expressed exactly as the apply phase's own is -- the apply's Job state is
    cleared and `apply_finished_at` is stamped, which is what the claim loop
    matches on and what the stale clock then measures the wait from.

    The caller is responsible for the run being in `applying` first. Both
    callers get there differently -- one by a real apply, one by
    `planned -> applying` on a zero-change plan -- and neither may skip it,
    because `applying` is half of what the claim matches.
    """
    if run.apply_finished_at is not None:
        # Already handed over. Both the runner's POST and the reconciler
        # reach here, and the reconciler keeps reaching it until a listener
        # claims the configure, so this is the idempotency the docstring
        # above promises -- without it each pass would re-stamp the clock
        # the stale check is measuring and the wait could never time out.
        return run

    # RE-RESOLVE the inventory this configure will target, BEFORE the
    # hand-over becomes visible (#2230).
    #
    # The artifact was written at run creation -- before the plan, let alone
    # this apply -- and the runner FETCHES it rather than re-deriving it, on
    # purpose (`configure.py`: "the artifact is the answer; re-deriving it is
    # how the runner and the API come to disagree about what a configure
    # targeted"). So without this, a composite configures the inventory as it
    # stood before its own apply, and an apply that CREATES hosts never
    # configures them -- which is the provision-then-declare pattern the
    # Ansible story is built on.
    #
    # #2021 froze the resolution at creation to keep the playbook and the
    # hosts on ONE COMMIT, so a push landing mid-run cannot split them. That
    # argument is about the VCS source and still holds: this re-resolution
    # reads the same configuration version. What it picks up is the DECLARED
    # ROWS, which are not versioned with the code and which this run's own
    # apply deliberately changed.
    #
    # It runs BEFORE `apply_finished_at` is stamped because that stamp is
    # exactly what the claim loop matches on -- so resolving first is what
    # makes the fresh bytes unmissable, with no new column and no second
    # state for a listener to race against. Synchronous for the same reason
    # `create_run` resolves synchronously: it is the same operation in the
    # same kind of place, and deferring it would reintroduce the window.
    from terrapod.services import inventory_narrowing, inventory_resolve

    try:
        art_key, document = await inventory_resolve.write_run_artifact(db, run)
    except Exception as exc:  # noqa: BLE001
        # The apply SUCCEEDED and the configure cannot run. Never fall back
        # to the stale artifact: configuring a host set known to be wrong is
        # worse than refusing, and the refusal is the thing an operator can
        # act on.
        #
        # `configure_started_at` is stamped here by hand, which is the one
        # place outside `transition_run` that does so. It has to be: that
        # stamp is the ONLY thing `_apply_status` can use to tell "the apply
        # failed" from "the apply succeeded and the configure failed" (both
        # are `errored` with both apply timestamps set), and `transition_run`
        # sets it only on entering `configuring` -- which this run never
        # does, because the claim owns that transition. Without it the CLI is
        # told the apply failed when it landed, which is the exact lie #1988
        # exists to prevent.
        run.configure_started_at = now_utc()
        run.error_message = (
            f"the apply succeeded, but the inventory for its configure could not be resolved: {exc}"
        )
        logger.warning(
            "Apply succeeded; configure refused because its inventory could not be resolved",
            run_id=str(run.id),
            workspace_id=str(run.workspace_id),
            err=str(exc),
        )
        return await transition_run(db, run, "errored")

    # Narrow the composite's configure to the hosts the estate actually
    # moved on (#2229), against the document just resolved above -- which is
    # why it is computed HERE and not at creation: the apply has only now
    # finished changing what the inventory resolves to.
    #
    # Only when the run carries no limit of its own. A composite created
    # with an explicit limit was asked for that limit, and the apply
    # chaining a configure onto it does not make it the platform's choice.
    #
    # Read once, ABOVE the branch: the stamp below needs the same row to
    # resolve the workspace's `default_limit`, and two reads of one row are
    # two chances to read different rows.
    ws = await db.get(Workspace, run.workspace_id)
    if not run.ansible_limit and ws is not None:
        run.ansible_limit = await inventory_narrowing.limit_for(db, run, ws, current=document)

    # As at creation: record what the limit selects, after whatever set it.
    await inventory_resolve.stamp_targeted_hosts(db, run, document, art_key, ws)

    # `_end_phase` stamps `apply_finished_at` and clears the Job state -- see
    # there for why each of those is load-bearing rather than tidy.
    return await _end_phase(db, run, "apply", awaiting="configure")


async def _end_phase(db: AsyncSession, run: Run, phase: str, *, awaiting: str) -> Run:
    """End `phase` without ending the RUN, leaving the next phase to be claimed.

    **The generic half of every hand-over** (#2939), extracted from
    `_hand_over_to_configure` when a second hand-over needed exactly the same
    four things. Each of them is load-bearing and none is symmetry:

    * `{phase}_finished_at` is stamped, and THAT is what the claim loop matches
      on. It is also what `_phase_start_of` then measures the next phase's wait
      from, so a slow claim is judged against when the wait began rather than
      against the finished phase's own age.
    * the Job name and namespace are cleared, so the reconciler stops driving
      this run on the ended Job's status and cannot read that Job's cached
      "succeeded" as the next phase's.
    * the ended phase's Redis job status is deleted, for the same reason.
    * the browser is told. The run's STATUS deliberately does not move -- the
      status change is the claim, and performing it here would leave the claim
      with no state to change, so two listeners could each launch a Job -- which
      means nothing else would say that several columns moved. A composite whose
      configure was slow to start showed a finished apply as still running until
      #2720 added exactly this.

    `awaiting` names what the run is now waiting for, for the log line only.
    """
    setattr(run, f"{phase}_finished_at", now_utc())
    run.job_name = None
    run.job_namespace = None
    try:
        from terrapod.redis.client import delete_job_status

        await delete_job_status(str(run.id), phase)
    except Exception:
        pass  # Best-effort cleanup
    await db.flush()
    run_events.defer_run_updated(
        db,
        workspace_id=str(run.workspace_id),
        run_id=str(run.id),
        changed=f"{phase}-finished",
    )
    logger.info(
        "Phase ended; awaiting the next phase's claim",
        run_id=str(run.id),
        workspace_id=str(run.workspace_id),
        ended=phase,
        awaiting=awaiting,
    )
    return run


async def _hand_over_to_compare(db: AsyncSession, run: Run, *, ended: str) -> Run:
    """Hand a run from its ended `ended` phase to its compare (#2939).

    Three predecessors reach here -- an apply that finished, a configure that
    finished, and a zero-change plan that never launched an apply Job -- which
    is why the hand-over had to be generalised rather than copied: a second
    hard-wired path is how the apply's and the plan's came to disagree in the
    first place (#2773).

    **There is deliberately nothing to prepare here yet.** The configure's
    hand-over re-resolves its inventory because the apply may have changed what
    that resolves to; a compare's equivalent is RENDERING the charts, which is
    #2945's and runs in the compare Job rather than in the API. When that lands
    this is where its cache key is settled, and the comment is here so the
    emptiness reads as a boundary rather than an omission.
    """
    return await _end_phase(db, run, ended, awaiting="compare")


async def _hand_over_to_next_phase(db: AsyncSession, run: Run, *, ended: str) -> Run | None:
    """Hand a run from its ended phase to whatever its own sequence says follows.

    Returns None when nothing follows, which is the caller's signal to take the
    run terminal. **The one producer of "what happens after a phase ends"**, and
    the thing `phase_sequence` could not previously answer at all: before #2939
    its only readers were the static claim tuples, so every hand-over was
    hard-wired to the configure.
    """
    following = next_phase_after(run, ended)
    if following is None:
        return None
    if following == "configure":
        return await _hand_over_to_configure(db, run)
    if following == "compare":
        return await _hand_over_to_compare(db, run, ended=ended)
    # `deploy` never arrives here: it sits behind the second gate, so what
    # follows a compare is a human rather than a hand-over. Raising names the
    # phase rather than silently ending the run.
    raise ValueError(
        f"run {run.id}: no hand-over from {ended!r} to {following!r} -- a gated phase is "
        "reached by its confirm, not by a hand-over"
    )


async def complete_apply(db: AsyncSession, run: Run) -> Run:
    """Drive an `applying` run to `applied` -- or to its configure (#1974).

    Idempotent counterpart to :func:`complete_plan`. Same dual-path rationale
    — either the runner's `/apply-result` POST or the reconciler's listener
    round-trip can win; whichever lands first does the transition.

    **A COMPOSITE does not go terminal here**, and why is in
    :func:`_hand_over_to_configure`, which owns that reasoning because a
    zero-change plan reaches the same hand-over without an apply Job (#2773).
    Stating it in both places is how the two came to disagree in the first
    place.
    """
    if run.status != "applying":
        return run

    # Whatever this run's own sequence says follows the apply -- a configure, a
    # compare, or nothing (#2939). `configure_after_apply` used to be asked
    # directly here, which was the same answer while the configure was the only
    # thing that could follow.
    handed_over = await _hand_over_to_next_phase(db, run, ended="apply")
    if handed_over is not None:
        return handed_over

    run = await transition_run(db, run, "applied")

    logger.info("Apply succeeded", run_id=str(run.id))

    await _after_apply_landed(db, run)
    return run


async def complete_configure(db: AsyncSession, run: Run) -> Run:
    """Drive a `configuring` run to `applied` (#1974).

    `complete_plan`/`complete_apply`'s third sibling, and the thing whose
    absence meant a SUCCESSFUL configure drove nothing at all: both engines'
    `resolve_terminal` derived a phase of `apply`, matched neither `planning`
    nor `applying`, and returned "nothing to do" -- so the run sat in
    `configuring` until the stale check errored it, reporting a timeout for a
    playbook that had finished cleanly.

    `applied` is the terminal for both shapes, which is what makes it mean
    applied AND configured (#1988). A composite's apply follow-ups are claimed
    here rather than when its apply finished, for the reason
    `_after_apply_landed` gives.

    Idempotent, like its siblings: the reconciler and a runner POST can race.
    """
    if run.status != "configuring":
        return run

    # A Helm workspace's compare follows the configure (#2939) -- a gap-filling
    # configure can be a PREREQUISITE of a deploy, so the ordering is
    # `plan -> apply -> configure -> compare -> deploy`. The run must not go
    # terminal in between, for the reason a composite must not: `_serve_log`
    # closes a phase stream when the RUN is terminal, so reaching `applied`
    # here would disconnect a CLI from the compare it is attached to.
    #
    # Done BEFORE the baseline below, because that is the success record for a
    # configure that is finished either way -- but the run is not, so the
    # terminal and its follow-ups wait.
    handed_over = await _hand_over_to_next_phase(db, run, ended="configure")
    if handed_over is not None:
        await _store_configure_baseline(db, handed_over)
        return handed_over

    run = await transition_run(db, run, "applied")

    logger.info(
        "Configure succeeded",
        run_id=str(run.id),
        standalone=is_standalone_configure(run),
    )

    # Record what this configure targeted, as the next derived one's baseline
    # (#2229). ONLY on success, and that is the whole design: a failed configure
    # leaves hosts in a state no diff can describe, so the next run finds no new
    # baseline, cannot prove narrowing is safe, and goes wide.
    #
    # Best-effort. A baseline we failed to store is a baseline the next run does
    # not have, and the consequence of that is a WIDER run -- so failing the
    # configure over it would turn a safe degradation into a reported failure on
    # a playbook that had already succeeded.
    await _store_configure_baseline(db, run)

    await _after_apply_landed(db, run)
    return run


async def _store_configure_baseline(db: AsyncSession, run: Run) -> None:
    """The successful configure's host set, for the next one to diff against."""
    try:
        from terrapod.services import inventory_narrowing, inventory_resolve

        ws = await db.get(Workspace, run.workspace_id)
        if ws is None:
            return
        document = await inventory_resolve.resolve_for_run(db, run)
        await inventory_narrowing.store_baseline(
            str(run.workspace_id),
            document=document,
            config_version_id=(
                str(run.configuration_version_id) if run.configuration_version_id else None
            ),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Could not record the configure baseline; the next derived configure "
            "will target every host",
            run_id=str(run.id),
            workspace_id=str(run.workspace_id),
            err=str(exc),
        )


async def _invalidate_sibling_pr_plans(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    just_applied_run_id: uuid.UUID,
    just_applied_pr_number: int,
) -> None:
    """Cancel any other-PR `planned` runs on this workspace.

    After a successful state-mutating apply, sibling PR plans against
    pre-apply state are no longer valid — `tofu apply tfplan` would
    refuse with a state-lineage error. We cancel them proactively
    (#282 cross-PR lock race section); the poller's next cycle will
    re-plan against the new state once the workspace lock allows.
    """
    sibling_q = await db.execute(
        select(Run).where(
            Run.workspace_id == workspace_id,
            Run.status == "planned",
            Run.vcs_pull_request_number.isnot(None),
            Run.vcs_pull_request_number != just_applied_pr_number,
            Run.id != just_applied_run_id,
        )
    )
    for sibling in sibling_q.scalars().all():
        sibling.vcs_apply_blocked_reason = (
            f"Plan superseded by apply of PR #{just_applied_pr_number}."
        )
        try:
            await cancel_run(db, sibling, force=True)
            logger.info(
                "invalidated sibling-PR plan",
                run_id=str(sibling.id),
                workspace_id=str(workspace_id),
                superseded_by_pr=just_applied_pr_number,
            )
        except Exception as e:
            logger.warning(
                "failed to cancel sibling-PR plan",
                run_id=str(sibling.id),
                error=str(e),
            )


async def complete_planned_as_noop(db: AsyncSession, run: Run) -> Run:
    """Transition a planned run directly to `applied` without an apply Job.

    Used when the plan reports `has_changes=False`: tofu apply on a
    zero-change plan does no work and doesn't bump the state serial, so
    launching an apply Job is wasted compute and triggers the duplicate-
    serial 500 on state upload. Skip straight to `applied`.

    **Only for a run with no phase after its apply.** A composite takes
    `_hand_over_to_configure` instead (#2773): `applied` is terminal, so
    arriving here withdraws a configure the workspace asked for -- which is
    what this function did for every shape until the sequence stopped ending
    at the apply.

    Sets `apply_started_at` before transitioning so `transition_run` sets
    `apply_finished_at` in turn — the resulting run reports an
    `applied-at` status timestamp, keeping the API response coherent for
    UI timelines and TFE clients that expect both timestamps on a
    terminal `applied` run. Apply duration recorded as 0s, which is
    accurate (the apply phase was a no-op).

    Releases the workspace lock since no Job will run.

    **It still asks the auto-merge gate** (#2775). The gate accepts a
    zero-change run explicitly and was simply never asked about one, so a pull
    request whose Terraform change is a no-op -- a comment, a variable
    description, a refactor that changes nothing -- sat unmerged with a green
    `applied` run and nothing to explain why. What it does NOT do is invalidate
    sibling PR plans: no serial moved, so those plans are still valid. The two
    used to be one call; :func:`_evaluate_merge_gate` says why they are not.
    """
    run.apply_started_at = now_utc()
    run = await transition_run(db, run, "applied")
    await _evaluate_merge_gate(db, run)
    return run


async def queue_run(db: AsyncSession, run: Run) -> Run:
    """Queue a run for execution."""
    await ha_role.ensure_leader("queue runs")
    return await transition_run(db, run, "queued")


async def fire_run_triggers(
    db: AsyncSession,
    source_workspace_id: uuid.UUID,
) -> None:
    """Fire run triggers for downstream workspaces after a successful apply.

    Queries all RunTrigger rows where this workspace is the source,
    then creates and queues a new run on each destination workspace
    against its latest successfully-uploaded configuration version.

    Without a CV attached, the runner has no code to plan against:
    its first action is `GET /api/terrapod/v1/runs/{id}/artifacts/config`,
    which the API answers with 404 when `run.configuration_version_id`
    is null. The runner then exits 1 in ~8 seconds and the run shows
    as errored — exactly the failure that #439 fixed (this code path
    used to call `create_run` with no CV reference at all).

    If the destination has never had a CV uploaded, the trigger is
    skipped with a warning: there is nothing the runner could
    sensibly do, and queueing a doomed run is just noise.
    """
    from sqlalchemy.orm import selectinload

    result = await db.execute(
        select(RunTrigger)
        .options(selectinload(RunTrigger.workspace))
        .where(RunTrigger.source_workspace_id == source_workspace_id)
    )
    triggers = list(result.scalars().all())

    if not triggers:
        return

    # Get source workspace name for the run message
    source_ws = await db.get(Workspace, source_workspace_id)
    source_name = source_ws.name if source_ws else str(source_workspace_id)

    for trigger in triggers:
        dest_ws = trigger.workspace
        if dest_ws is None:
            continue

        # Where the destination's code comes from.
        #
        # VCS-connected: FETCH IT. A trigger means "the thing upstream of you
        # changed, reconcile" — reconcile against the tracked branch, which is
        # the workspace's declared desired state. This used to reuse whichever
        # configuration version happened to be newest, which is not the same
        # thing and was wrong in three separate ways: it could be days stale
        # (a drift check uploads a CV daily, so on a quiet repo every one of
        # the newest CVs is a drift artifact); it could be a drift CV, which
        # the apply guard then refuses, leaving the trigger permanently unable
        # to apply; and it could be a SPECULATIVE CV from an open pull request,
        # whose source is "vcs" so the guard waved it straight through — an
        # apply of unmerged code (#1396).
        #
        # If the fetch fails, the trigger fails. There is no fallback, because
        # every available fallback is "apply some other code instead", and
        # applying code nobody asked for is worse than not running.
        #
        # Non-VCS: the CLI is the only producer of code, so the last upload is
        # the desired state. Via get_latest_uploaded_cv, which excludes
        # speculative CVs — the open-coded query it replaces did not.
        latest_cv_id = None
        vcs_sha = ""
        vcs_ref = ""
        if dest_ws.vcs_connection_id is not None and dest_ws.vcs_repo_url:
            try:
                from terrapod.services import vcs_config_service

                latest_cv_id, vcs_sha, vcs_ref = await vcs_config_service.fetch_config_version(
                    db, dest_ws
                )
            except Exception as e:
                logger.error(
                    "Run trigger failed: could not fetch code from VCS",
                    source_workspace=source_name,
                    destination_workspace=dest_ws.name,
                    repo=dest_ws.vcs_repo_url,
                    error=str(e),
                    exc_info=True,
                )
                continue
        else:
            cv = await get_latest_uploaded_cv(db, dest_ws.id)
            latest_cv_id = cv.id if cv else None

        if latest_cv_id is None:
            logger.warning(
                "Run trigger skipped: destination workspace has no uploaded CV",
                source_workspace=source_name,
                destination_workspace=dest_ws.name,
            )
            continue

        try:
            run = await create_run(
                db,
                workspace=dest_ws,
                message=f"Triggered by successful apply in workspace '{source_name}'",
                # No `auto_apply=` (#2503). An explicit argument means "this one
                # run behaves this way" and flattens onto `always`/`never`, so
                # passing the destination's own setting through it turned a
                # `create` or `create_update` workspace into an unconditional
                # auto-apply for every triggered run — past the guardrail its
                # operator set. Omitting it inherits the destination's mode
                # whole, which is what the line was reaching for.
                plan_only=False,
                # Its own source (#1307). `tfe-api` is the CLI-upload source, and
                # labelling a triggered run with it made it indistinguishable from
                # a CLI run in the UI, the API, the audit log and the SDK — so
                # "why did this workspace just apply?" had no answer on the run
                # itself. Every other non-CLI origin already has its own source.
                source="run-trigger",
                configuration_version_id=latest_cv_id,
            )
        except PlanApplyNotEnabled:
            logger.info(
                "Run trigger skipped: destination declares no plan/apply operation",
                source_workspace=source_name,
                destination_workspace=dest_ws.name,
            )
            continue

        # Record where the code came from. Beyond provenance in the UI, this is
        # what marks the run as carrying VCS-fetched code, which the apply guard
        # reads to exempt it — the same signal a poller-created run carries.
        if vcs_sha:
            run.vcs_commit_sha = vcs_sha
            run.vcs_branch = vcs_ref
        await queue_run(db, run)

        logger.info(
            "Run trigger fired",
            source_workspace=source_name,
            destination_workspace=dest_ws.name,
            run_id=str(run.id),
            configuration_version_id=str(latest_cv_id),
        )


class ApplyBlocked(Exception):
    """Raised when confirm_run rejects an apply because the underlying
    PR/MR isn't mergeable per the VCS provider's gate (#282).

    The reason string is what gets surfaced on the PR status comment.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


async def _check_mergeability_or_block(db: AsyncSession, run: Run) -> None:
    """For apply-then-merge runs, query the VCS provider's mergeability
    gate before allowing confirm. If blocked, persist the reason on the
    run and raise ApplyBlocked.

    No-op for runs that aren't PR-associated apply-then-merge runs
    (default-mode runs, drift-detection runs, CLI runs). The branch is
    gated to keep the default-mode `confirm_run` path zero-cost.
    """
    if run.vcs_pull_request_number is None:
        return
    workspace = await db.get(Workspace, run.workspace_id)
    if workspace is None or workspace.vcs_workflow != "apply_then_merge":
        return
    if workspace.vcs_connection_id is None or not workspace.vcs_repo_url:
        return
    conn = await db.get(VCSConnection, workspace.vcs_connection_id)
    if conn is None:
        return

    # Provider dispatch — github_service / gitlab_service expose
    # get_pull_request_mergeability with the same signature.
    if conn.provider == "github":
        parsed = github_service.parse_repo_url(workspace.vcs_repo_url)
        check = github_service.get_pull_request_mergeability
    elif conn.provider == "gitlab":
        parsed = gitlab_service.parse_repo_url(workspace.vcs_repo_url)
        check = gitlab_service.get_pull_request_mergeability
    else:
        logger.warning(
            "confirm_run: unknown VCS provider, skipping mergeability check",
            provider=conn.provider,
        )
        return
    if parsed is None:
        logger.warning(
            "confirm_run: could not parse repo URL, skipping mergeability check",
            repo_url=workspace.vcs_repo_url,
        )
        return
    owner, repo = parsed

    try:
        status = await check(conn, owner, repo, run.vcs_pull_request_number)
    except Exception as e:
        # If the provider call fails we don't want to silently apply —
        # surface the error as a transient block so the user retries.
        reason = f"Could not verify mergeability ({e}); retry shortly."
        run.vcs_apply_blocked_reason = reason
        raise ApplyBlocked(reason) from e

    if status.unknown:
        # GitHub returns mergeable=null for a few seconds after a push
        # while it computes the merge check. Surface this as a transient
        # block — caller / user retries within seconds.
        reason = status.reason or "Mergeability is still being computed; retry shortly."
        run.vcs_apply_blocked_reason = reason
        raise ApplyBlocked(reason)
    if not status.mergeable:
        # The self-reference (#2707): with `terrapod/apply` a required check it
        # is `pending` until this very apply lands, which is enough on its own
        # to make GitHub report the pull request as blocked. Refusing here would
        # mean the apply waits on a status only the apply can clear. The module
        # carries why this is sound rather than a loosened gate; the short of it
        # is that the merge call after the apply is the real enforcement, and
        # every other refusing state still refuses.
        if vcs_mergeability.block_is_self_inflicted(conn.provider, status.state):
            from terrapod.config import settings

            logger.info(
                "confirm_run: disregarding a merge block attributable to our own required status",
                run_id=str(run.id),
                provider=conn.provider,
                state=status.state,
                apply_status=settings.vcs.commit_statuses.apply_name,
            )
            run.vcs_apply_blocked_reason = None
            return
        run.vcs_apply_blocked_reason = status.reason or f"PR is not mergeable ({status.state})."
        raise ApplyBlocked(run.vcs_apply_blocked_reason)
    # Mergeable now — clear any stale block reason from a previous attempt.
    run.vcs_apply_blocked_reason = None


async def _apply_slot_holder(db: AsyncSession, run: Run) -> Run | None:
    """The other run currently holding this workspace's single apply slot, if any.

    Only a saved-plan run needs to ask (#1903). Every other apply-capable run
    was already refused the slot at dispatch, by the gate in `claim_next_run`;
    a saved-plan run skipped that gate deliberately so it could plan straight
    away, so this is where it pays for it — at the moment its apply begins.

    The status set is the dispatcher's, so the two agree on what "in flight"
    means: a run that has planned and is awaiting confirmation holds the slot
    just as firmly as one mid-apply, because confirming it is one click away.
    """
    other = aliased(Run)
    return await db.scalar(
        select(other)
        .where(
            other.workspace_id == run.workspace_id,
            other.id != run.id,
            other.plan_only.is_(False),
            other.is_drift_detection.is_(False),
            _not_deferred_saved_plan(other),
            other.status.in_(list(MUTATING_SLOT_STATES)),
        )
        .limit(1)
    )


async def confirm_run(db: AsyncSession, run: Run) -> Run:
    """Confirm a planned run for apply.

    For apply-then-merge runs, the VCS provider's mergeability gate
    fires first — if the PR isn't mergeable, this raises `ApplyBlocked`
    with the provider's own language (`dirty` / `blocked` / `behind` /
    `draft` / etc.) attached to the run for the status comment.
    """
    await ha_role.ensure_leader("confirm runs")
    if run.status != "planned":
        raise ValueError(f"Can only confirm runs in 'planned' status, got '{run.status}'")
    # Manual lock blocks apply — a locked workspace must not start an apply.
    # (Surfaces as 409 via the router's ValueError handler.)
    workspace = await db.get(Workspace, run.workspace_id)
    if workspace is not None and workspace.locked:
        raise ValueError(
            f'workspace is locked (lock ID: "{workspace.lock_id}") — unlock before applying'
        )
    # A saved-plan run deferred this question at dispatch so it could plan
    # without holding the workspace (#1903). Confirming it is the moment the
    # apply starts, so the serialization it skipped applies now: one mutating
    # run per workspace, as for every other apply.
    #
    # Refused rather than queued or superseded, deliberately. Queueing would
    # make `terraform apply FILE` block on somebody else's run with no way to
    # say so; superseding would discard their planned run to make room for a
    # plan made before theirs. Refusing says what is true and leaves both
    # decisions with the operator — and if the other run applies, the
    # state-serial guard below will correctly refuse this plan anyway.
    if run.save_plan:
        holder = await _apply_slot_holder(db, run)
        if holder is not None:
            raise ValueError(
                f"another run ({str(holder.id)[:8]}, {holder.status}) is already "
                "in flight on this workspace — a saved plan can only be applied "
                "when the workspace is free"
            )
    # Staleness guards (#646 expiry, #647 state drift): a plan that no longer
    # reflects the current state, or has aged past the workspace TTL, must not be
    # applied. Auto-discard it and surface a 409 so the
    # caller re-plans. State drift is the always-on correctness guard.
    # A plan-only run is never applicable, and two pre-apply gates depend on it.
    # `policy_set_service` and `security_scan_service` both short-circuit to
    # GATE_PASSED on `run.plan_only`, each saying the same thing in a comment:
    # "there is no apply to block". Nothing established that. `plan-only` is set
    # by the caller at create time and costs only `run:apply` to confirm, so a
    # caller could apply a configuration a MANDATORY policy set had rejected —
    # reaching the outcome that `POST /actions/override-policy` exists to gate,
    # with no override requested and none recorded in the audit trail.
    #
    # The guard belongs here rather than in the router so it covers every caller,
    # and it is deliberately separate from the speculative-CV check below: a
    # speculative *configuration version* and a plan-only *run* are different
    # flags, and a plan-only run against an ordinary CV passed every guard.
    if run.plan_only:
        raise ValueError("this run is plan-only and cannot be applied — queue an apply run instead")
    # Second line of defence for the speculative invariant. `create_run` forces
    # plan-only for a speculative CV, so a run reaching here with one should not
    # exist — but "should not exist" is not a guarantee for rows already in the
    # database, written before that guard, or by any future path that builds a
    # Run without going through it. Applying unmerged pull-request code is bad
    # enough to be worth checking twice (#1396).
    if run.configuration_version_id is not None:
        cv = await db.get(ConfigurationVersion, run.configuration_version_id)
        if cv is not None and cv.speculative:
            raise ValueError(
                "this run's configuration version is speculative (a plan-only "
                "artifact of an unmerged change) and cannot be applied"
            )

    stale = await _staleness_reason(db, run, workspace)
    if stale is not None:
        await discard_run(db, run, reason=stale)
        # Commit the discard before raising: the ValueError below surfaces as a
        # 409, and the router's error path would otherwise roll back the session,
        # losing the discard and leaving the run stuck `planned`. Persist it so
        # the caller both sees the 409 and finds the run correctly discarded.
        await db.commit()
        raise ValueError(f"{stale} — re-plan required")
    await _check_mergeability_or_block(db, run)
    # Pre-apply run task gate (#1837), last — so a run held here has cleared
    # every other guard and the wait only ever happens for a run that would
    # otherwise be about to apply. Mirrors the ordering in
    # `_auto_apply_if_permitted`, which shares `pre_apply_gate` with us.
    #
    # The run stays `planned`: the plan is still good, only the go/no-go said
    # no. `create_task_stage` has already committed the stage and dispatched
    # its webhooks by this point, so the 409 the router raises from this
    # ValueError does not roll the stage back — re-confirming re-reads the
    # SAME stage rather than starting a second round of webhooks.
    verdict, reason = await pre_apply_gate(db, run)
    if verdict != "passed":
        raise ValueError(reason)
    return await transition_run(db, run, "confirmed")


async def discard_run(db: AsyncSession, run: Run, *, reason: str | None = None) -> Run:
    """Discard a planned run. ``reason`` (state changed / plan expired /
    superseded) is recorded on the run and surfaced to the UI/SDK."""
    await ha_role.ensure_leader("discard runs")
    if run.status != "planned" and not is_discardable_hold(run):
        raise ValueError(f"Can only discard runs in 'planned' status, got '{run.status}'")
    if reason:
        run.discard_reason = reason
    return await transition_run(db, run, "discarded")


# User-cancelable states: only in-progress. `planned` is awaiting user
# confirm/discard and should be resolved that way — cancelling a
# planned-awaiting-confirm run leaves the workspace in an ambiguous state
# (plan exists, nothing applied, no record of user decision). Terminal
# states have nothing left to cancel.
#
# Internal callers (vcs_poller, module_impact) legitimately cancel stale
# `planned` speculative runs when a newer commit supersedes them; they
# pass `force=True` below to bypass the user-action gate.
CANCELABLE_STATES = frozenset(
    {
        "pending",
        "queued",
        "planning",
        "confirmed",
        "applying",
        "configuring",
        "comparing",
        "deploy_confirmed",
        "deploying",
    }
)
#: `planned` is deliberately absent: a run that has finished planning has no work
#: in flight to cancel. The PR-closure sweeps do NOT use this set -- they must
#: still cancel an apply-capable `planned` run, or it holds the workspace for
#: ever. See `pr_closure_cancels`.
#:
#: `configuring` is here because stopping a configure in flight is one of the
#: two controls the trigger design rests on (#1974): auto-configure is
#: deliberately broad, so visibility and reversibility are what make it
#: tolerable, and a configure that could not be stopped would leave an operator
#: watching a playbook walk through a fleet with nothing to do about it.


def pr_closure_cancels(run: Run) -> bool:
    """Whether a pull request going away should cancel this run.

    The two PR-closure sweeps asked "is this run not terminal", and `planned` is
    not terminal, so they cancelled every run that had already FINISHED planning
    (#2173) -- including the speculative plan a reviewer was reading, and the
    module-impact analysis somebody merged the PR in order to act on. A finished
    speculative plan is a RESULT, not work in flight, and nothing is waiting on
    it: `planned` is where a plan-only run stays for ever, because nothing
    supersedes it and plan expiry is off by default.

    **An apply-capable run in `planned` is the opposite case and must still be
    cancelled.** `claim_next_run`'s dispatch gate blocks a workspace on any
    other run that is `plan_only=False` and in
    `planning/planned/confirmed/applying/canceling`, so an apply-then-merge plan
    abandoned by a closed PR would hold that workspace against every other pull
    request, for ever, with nothing else to clear it. `docs/vcs-workflows.md`
    states that lock; excluding all finished plans rather than only speculative
    ones is the mistake this docstring exists to stop someone repeating.

    A speculative run still RUNNING is cancelled too -- that really is work
    nobody is waiting for any more.
    """
    if run.status in TERMINAL_STATES:
        return False
    return not (run.status == "planned" and bool(run.plan_only))


def pr_closure_cancels_sql(model) -> object:
    """`pr_closure_cancels` as a SQL predicate over `model` (Run or an alias)."""
    return and_(
        model.status.notin_(list(TERMINAL_STATES)),
        or_(model.status != "planned", model.plan_only.is_(False)),
    )


def pr_closed_cancel_reason(pr_number: int) -> str:
    """Why a run was cancelled when the pull request driving it went away.

    Shared by `vcs_poller._reconcile_closed_pr_sessions` and
    `module_impact_service._cancel_stale_module_runs` so the two cannot drift
    into describing one event two ways. It claims only what those sweeps know:
    both detect a closure by set difference against the provider's open-PR list,
    which cannot tell a merge from a close.
    """
    return f"Pull request #{pr_number} is no longer open"


async def cancel_run(
    db: AsyncSession, run: Run, *, force: bool = False, reason: str | None = None
) -> Run:
    """Cancel a run.

    By default only in-progress states (`CANCELABLE_STATES`) are cancelable.
    Pass `force=True` to bypass that check — only for internal callers
    that need to cancel superseded `planned` runs as part of cleanup.
    Terminal states are always rejected. ``reason`` (e.g. "superseded by …") is
    recorded on the run and surfaced to the UI/SDK.

    Behaviour by source state:

      - `applying` → `canceling`. The Job may already be mid-apply.
        We publish `cancel_job` so the listener
        deletes the K8s Job, but we DO NOT prejudge the terminal status
        — the reconciler resolves canceling → applied / canceled /
        errored based on whether a state-version was uploaded for this
        run (see [resolve_canceling_run] in run_reconciler.py). If
        infra mutated, the truth (applied) wins over the cancel intent.

      - Anything else in CANCELABLE_STATES → `canceled` directly. No
        apply Job has launched, so there is no possible mid-apply
        outcome to honour. A
        `cancel_job` event is still published (the listener may have a
        plan-phase Job running; killing it is cheap and correct).
    """
    if run.status in TERMINAL_STATES:
        raise ValueError(f"Cannot cancel run in terminal state '{run.status}'")
    if not force and run.status not in CANCELABLE_STATES:
        raise ValueError(f"Cannot cancel run in state '{run.status}'")
    if reason:
        run.discard_reason = reason

    # Choose the target status. `applying` and `configuring` are the states
    # where a Job may already be mutating something real -- infrastructure for
    # one, the hosts themselves for the other -- so the terminal has to come
    # from the observed Job outcome rather than from the request. Everything
    # else is safe to mark terminal-canceled immediately.
    if run.status in ("applying", "configuring"):
        target = "canceling"
    else:
        target = "canceled"

    # Tell the listener to delete the K8s Job, best-effort. Publish
    # before transitioning so a same-tick run_status_change observer
    # sees the cancel intent reflected when it polls. The publish path
    # is wrapped — SSE plumbing failures must never break the cancel.
    await publish_cancel_job(run)

    return await transition_run(db, run, target)


async def resolve_canceling_run(db: AsyncSession, run: Run, *, job_status: str) -> Run:
    """Pick the terminal status for a `canceling` run from observable reality.

    Called by the reconciler when a Job-completion signal (`succeeded`,
    `failed`, or `deleted`) lands for a run that the user previously
    asked to cancel mid-`applying`.

    Ground truth for "did the apply land?" is whether a StateVersion was
    uploaded for this run_id — state-version creation is the runner's
    last act after a successful (or partially successful) apply, and
    Terrapod **never** rejects a state upload based on tracking status
    (see the cancel-zombie design note: tracking must follow reality,
    not the other way around). Outcomes:

      - State exists → `applied`. Apply landed before the kill, or
        completed naturally before the cancel arrived. We can't claim
        the run was canceled when real infra changed and we recorded
        the change.
      - `job_status == "deleted"` (listener killed the Job) and no
        state → `canceled`. Workspace `state_diverged` is set: in the
        worst case, tofu apply was already mid-mutation when SIGKILL
        landed, so real resources may have changed without a state
        record. The flag is the existing operator-visible drift
        signal; it's how the runner entrypoint reports failed state
        uploads, and it interacts correctly with retention sweeps.
      - Anything else (Job `failed` with no state, or any unrecognised
        terminal) → `errored`. Workspace `state_diverged` set for the
        same drift-warning reason.
    """
    if run.status != "canceling":
        return run

    # A cancel that landed during the CONFIGURE is resolved from the Job alone
    # (#1974). The state-version test below answers "did the apply land?", and
    # for a configure that question is either meaningless or actively
    # misleading:
    #
    #   * a STANDALONE configure uploads no state version, so the test would
    #     fall through to the `deleted`/else arms -- and those set the
    #     workspace's `state_diverged` flag, reporting that real
    #     infrastructure may have moved without a state record. A playbook
    #     cannot move tofu/terraform state, so that is a false drift signal on
    #     a workspace whose state is provably untouched;
    #   * a COMPOSITE has one, uploaded by the apply that already succeeded, so
    #     the test would resolve the run to `applied` -- which on a run
    #     carrying both phases means applied AND configured (#1988), claiming a
    #     configure completed that was killed mid-fleet.
    #
    # `configure_started_at` is the discriminator, as it is in `_apply_status`:
    # it is stamped on entering `configuring`, and the state machine has no
    # edge from a failed apply to a configure, so its presence means the apply
    # half (if any) succeeded and the configure had begun.
    if run.configure_started_at and not run.configure_finished_at:
        # A COMPOSITE is never reported `canceled`, and that follows the rule
        # the state-version test below exists to serve: do not claim a run was
        # canceled when real work landed and we recorded it. Its apply applied,
        # so `canceled` would read as "nothing happened" on a run that changed
        # infrastructure -- while `applied` would claim the configure finished.
        # `errored` is the honest remainder, and `_apply_status` already maps
        # `errored` plus `configure_started_at` to an apply that FINISHED, so
        # the CLI is told the infrastructure change landed and the configure
        # did not. A standalone configure has no such half, so there `canceled`
        # is exactly true.
        if job_status == "deleted" and is_standalone_configure(run):
            return await transition_run(db, run, "canceled")
        landed = "" if is_standalone_configure(run) else "The apply had already succeeded. "
        return await transition_run(
            db,
            run,
            "errored",
            error_message=(
                f"Configure canceled; Job ended with status {job_status!r}. {landed}"
                "Hosts the playbook had already reached keep the changes it made."
            ),
        )

    from terrapod.db.models import StateVersion

    sv_result = await db.execute(select(StateVersion).where(StateVersion.run_id == run.id).limit(1))
    state_uploaded = sv_result.scalar_one_or_none() is not None

    if state_uploaded:
        run = await transition_run(db, run, "applied")
        target = "applied"
    elif job_status == "deleted":
        run = await transition_run(db, run, "canceled")
        target = "canceled"
    else:
        run = await transition_run(
            db,
            run,
            "errored",
            error_message=(
                f"Run canceled mid-apply; Job ended with status "
                f"{job_status!r} and no state-version was uploaded."
            ),
        )
        target = "errored"

    # Workspace lock + drift bookkeeping. Lock releases on any terminal
    # exit from `canceling`. state_diverged is set on the non-applied
    # exits because we can't tell from here whether tofu apply ran any
    # of its planned mutations before the kill signal landed.
    ws = await db.get(Workspace, run.workspace_id)
    if ws:
        if target != "applied":
            ws.state_diverged = True

    logger.info(
        "Canceling run resolved",
        run_id=str(run.id),
        terminal=target,
        state_uploaded=state_uploaded,
        job_status=job_status,
    )
    return run


async def publish_cancel_job(run: Run) -> None:
    """Send a `cancel_job` SSE event to the pool's listeners.

    The reconciler's check_job_status / stream_logs events publish on
    `tp:listener_events:<pool_id>`; the listener consumes them via its
    SSE loop. `cancel_job` follows the same channel so the same
    listener that claimed the run (or any listener in the pool — they
    can all answer cancellation, since the K8s Job is named on the
    run row and the listener has cluster-wide CRUD on Jobs in the
    runner namespace) deletes the Job promptly.

    No-op when there's no Job (`run.job_name` empty / null) or no pool
    (`run.pool_id` null) — that means the cancel landed before claim
    + Job-launch, and there's nothing for a listener to do.
    """
    if not run.pool_id or not getattr(run, "job_name", None):
        return
    try:
        from terrapod.redis.client import LISTENER_EVENTS_PREFIX, publish_event

        payload = json.dumps(
            {
                "event": "cancel_job",
                "run_id": str(run.id),
                "job_name": run.job_name,
            }
        )
        await publish_event(f"{LISTENER_EVENTS_PREFIX}{run.pool_id}", payload)
    except Exception as e:
        logger.warning("Failed to publish cancel_job event", error=str(e), run_id=str(run.id))


async def get_run(db: AsyncSession, run_id: uuid.UUID) -> Run | None:
    """Get a run by ID."""
    result = await db.execute(select(Run).where(Run.id == run_id))
    return result.scalar_one_or_none()


async def list_workspace_runs(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    page_number: int = 1,
    page_size: int = 20,
) -> list[Run]:
    """List runs for a workspace, ordered by creation time desc."""
    result = await db.execute(
        select(Run)
        .where(Run.workspace_id == workspace_id)
        .order_by(Run.created_at.desc())
        .offset((page_number - 1) * page_size)
        .limit(page_size)
    )
    return list(result.scalars().all())


async def organization_run_queue(db: AsyncSession) -> list[tuple[Run, int]]:
    """Every Terraform run waiting for a runner, oldest first, with its position.

    Terraform Enterprise's organization run queue (#2378), which the
    `terraform`/`tofu` cloud backend reads to tell a waiting practitioner how
    far down the queue their run is.

    **Oldest first, because the position is the point.** Every other run listing
    in Terrapod is newest-first -- that is what a person reading history wants --
    and this one is the opposite: a queue is served in the order it was joined,
    so position 1 is the run that has been waiting longest.

    **Terraform only**, via the shared `engine_filter`. The queue document is
    serialised with the TFE run vocabulary, and a Pulumi or Ansible run's status
    is not a value `go-tfe` can switch on (#1905) -- so letting one in would
    hand a `terraform` CLI a status it cannot parse, which is the defect that
    filter exists to prevent.

    The position is over the WHOLE queue, not the caller's visible slice: it is
    the number the feature exists to produce, and a position computed over a
    filtered list understates the wait. The route filters which runs it *lists*;
    see `tfe_v2.organization_run_queue` for that half.
    """
    from terrapod.api.engine_scope import engine_filter

    result = await db.execute(
        select(Run)
        .where(Run.status.in_(sorted(WAITING_STATES)), engine_filter(Run))
        .order_by(Run.created_at.asc(), Run.id.asc())
    )
    return [(run, i) for i, run in enumerate(result.scalars().all(), start=1)]


async def organization_run_capacity(db: AsyncSession) -> tuple[int, int]:
    """`(pending, running)` Terraform runs across the deployment (#2378).

    Terraform Enterprise's organization capacity. The cloud backend subtracts
    `running` from a run's queue position to say how many runs are ahead of it,
    so the two numbers have to describe the same population as
    `organization_run_queue` -- same engine filter, and both unfiltered by who
    is asking, because a count is what makes the figure true and it carries no
    identities.

    Counted in SQL rather than by loading the rows: `pending` is bounded by what
    is actually waiting, but there is no reason to materialise it to count it.
    """
    from terrapod.api.engine_scope import engine_filter

    async def _count(states: frozenset[str]) -> int:
        result = await db.execute(
            select(func.count())
            .select_from(Run)
            .where(Run.status.in_(sorted(states)), engine_filter(Run))
        )
        return int(result.scalar_one())

    return await _count(WAITING_STATES), await _count(EXECUTING_STATES)


async def count_workspace_runs(db: AsyncSession, workspace_id: uuid.UUID) -> int:
    """Total run count for a workspace (for pagination meta.total-count)."""
    result = await db.execute(
        select(func.count()).select_from(Run).where(Run.workspace_id == workspace_id)
    )
    return int(result.scalar_one())


async def _open_pre_plan_stages(db: AsyncSession, pool_id: uuid.UUID) -> None:
    """Open and judge the `pre_plan` stage of every queued run on this pool.

    The counterpart to the dispatcher's SQL exclusion: that stops a gated run
    being claimed, this is what gets it un-stopped. A mandatory failure errors
    the run — there is no override at this boundary (#1837), and nothing has
    executed yet, so the escape is simply to fix the cause and queue again.

    **The listener's own poll loop is the re-drive here**, which is why this
    sits in the dispatcher rather than at the point a run is queued. The three
    boundaries each need a driver that will come back and ask again, and they
    do not share one: `post_plan` has the reconciler (it re-enters the
    idempotent `complete_plan` on every tick), `pre_apply` has the run task
    callback, and `pre_plan` has this — a listener polling for work.
    Re-entry is safe because `evaluate_gate` is idempotent per (run, stage).

    Runs BEFORE any `FOR UPDATE SKIP LOCKED` is taken, deliberately:
    `create_task_stage` commits internally (it must, so the row is visible to
    the webhook consumer before the trigger fires), and a commit inside the
    claim transaction would release the row locks that make the claim
    exactly-once.
    """
    from terrapod.services import run_task_service

    # Only runs that actually want a gate and have not cleared one. Without
    # this filter the common case — no pre_plan tasks anywhere — would still
    # walk every queued run on every poll from every listener.
    wants = (
        select(RunTask.id)
        .where(
            RunTask.workspace_id == Run.workspace_id,
            RunTask.stage == "pre_plan",
            RunTask.enabled.is_(True),
        )
        .exists()
    )
    cleared = (
        select(TaskStage.id)
        .where(
            TaskStage.run_id == Run.id,
            TaskStage.stage == "pre_plan",
            TaskStage.status.in_(["passed", "overridden"]),
        )
        .exists()
    )
    # Bounded and ordered. Unbounded, a workspace whose gate never resolves
    # accumulates gated runs (drift checks in particular keep queueing, since
    # `queued` does not count as runner-busy), and every listener then re-walks
    # the entire backlog — two or three queries per run — on every poll.
    # Oldest-first means a steady backlog still drains rather than starving its
    # head, and anything not reached this poll is reached on the next one.
    candidates = await db.execute(
        select(Run)
        .where(
            Run.status == "queued",
            or_(
                Run.pool_id == pool_id,
                Run.pool_extra_ids.contains([str(pool_id)]),
            ),
            wants,
            not_(cleared),
        )
        .order_by(Run.created_at.asc())
        .limit(_PRE_PLAN_SCAN_LIMIT)
    )

    for run in candidates.scalars().all():
        try:
            verdict = await run_task_service.evaluate_gate(db, run, "pre_plan")
            if verdict == run_task_service.GATE_FAILED:
                names = await run_task_service.failed_task_summary(db, run.id, "pre_plan")
                detail = f" ({names})" if names else ""
                # Re-read under a row lock rather than trusting the candidate
                # object. Sessions are `expire_on_commit=False` and
                # `create_task_stage` commits internally, so this instance can
                # be several seconds stale — long enough for a user to have
                # cancelled the run, which `can_transition` would then happily
                # overwrite with `errored`.
                locked = await db.execute(
                    select(Run).where(Run.id == run.id).with_for_update(skip_locked=True)
                )
                fresh = locked.scalar_one_or_none()
                if fresh is None or fresh.status != "queued":
                    await db.rollback()
                    continue
                await transition_run(
                    db,
                    fresh,
                    "errored",
                    error_message=(
                        f"A mandatory pre-plan run task failed{detail}. This verdict is "
                        "final — fix the cause and queue a new run."
                    ),
                )
                await db.commit()
        except Exception:
            # Never let one run's gate stop the listener being given other
            # work. The run stays `queued` and is retried on the next poll.
            #
            # **The rollback is the load-bearing half.** `evaluate_gate` flushes
            # and commits (`create_task_stage`), and `transition_run` fans out
            # to notification enqueues — so a failure anywhere in here can leave
            # the session needing a rollback. Without it the NEXT candidate's
            # first query raises `PendingRollbackError`, and so does the claim
            # query below, which means this endpoint 500s and NO listener in the
            # pool is handed ANY work — including runs on workspaces that have
            # no run tasks at all. A deterministic fault would be an
            # estate-wide dispatch outage with no run-level signal.
            #
            # `vcs_command_dispatcher._replan_pr` carries the same rollback for
            # the same reason; this loop is the other multi-candidate loop in
            # the release and needs it just as much.
            logger.exception("failed to evaluate pre-plan gate", run_id=str(run.id))
            try:
                await db.rollback()
            except Exception:
                logger.exception("rollback after pre-plan gate failure also failed")
            continue


#: Per phase: the status claiming it moves the run INTO.
#:
#: **The predecessor used to be declared here beside it and is now DERIVED**
#: (#2939). It had to stop being declared: `compare` has THREE predecessors --
#: `queued` on a Helm-only workspace, `applying` on one with no configure, and
#: `configuring` on one with -- and a single value per phase cannot express
#: that. Deriving it also removes the thing that made the old pair fragile,
#: which is that `("applying", "configuring")` silently encoded "configure
#: follows apply" in a second place from `phase_sequence`.
#:
#: The rule is `_claim_predecessor` below, and it reproduces every tuple the
#: declared form produced -- asserted by `test_run_spine`.
_PHASE_CLAIM: dict[str, str] = {
    "plan": "planning",
    "apply": "applying",
    "configure": "configuring",
    "compare": "comparing",
    "deploy": "deploying",
}

#: The phases that sit behind a REVIEW GATE, and the status the gate leaves the
#: run in once a human has cleared it -- which is what the claim matches on
#: instead of the preceding phase's own status.
#:
#: Two gates, not one, and that is structural rather than stylistic (#2719): a
#: compare's diff does not exist until the infrastructure does and the values
#: hold real apply outputs, so by then `planned` is spent. There is no way to
#: express "awaiting the SECOND decision" with one `planned` and one
#: `confirmed`.
#:
#: **`deploy_confirmed` rather than reusing `confirmed`**, deliberately. Reusing
#: it would be fewer states and would make `VALID_TRANSITIONS` looser than
#: reality -- `confirmed -> applying` would have to stay valid for a run whose
#: next phase is actually `deploy`, leaving the claim's SQL discriminator as the
#: only thing standing between a deploy-confirmed run and an apply Job. It also
#: makes a status ambiguous in exactly the places that are read under pressure:
#: a log line, an audit row, a support conversation. The underscore breaks the
#: single-word convention every other status keeps; that is the price, and the
#: UI never shows it because statuses are rendered through `status.*`.
_GATE_CLEARED_STATUS: dict[str, str] = {
    "apply": "confirmed",
    "deploy": "deploy_confirmed",
}


def _claim_predecessor(sequence: tuple[str, ...], position: int) -> str:
    """The status a run sits in immediately before `sequence[position]`.

    Three rules, in order, and between them they reproduce every claim the
    declared `_PHASE_CLAIM` tuples produced:

    1. the FIRST phase in a sequence is claimed out of `queued`, whatever it is
       -- which is why `plan`, a standalone `configure` and a Helm-only
       `compare` all share that status and all need a discriminator in
       `claim_next_run`;
    2. a GATED phase is claimed out of its gate's cleared status, because a
       human has to pass between the preceding phase and it;
    3. anything else is claimed out of the preceding phase's own claimed
       status, which is what "the apply landed and the configure follows"
       actually means.

    Rule 2 is checked before rule 3 rather than after, because `apply` follows
    `plan` and is gated -- taking rule 3 first would claim it out of `planning`
    and skip the confirm entirely.
    """
    phase = sequence[position]
    if position == 0:
        # A gated phase can never BE first -- `apply` follows `plan` and
        # `deploy` follows `compare` -- so this cannot silently skip a gate.
        # Asserted rather than assumed, because a future sequence that put one
        # first would hand a listener work nobody approved.
        assert phase not in _GATE_CLEARED_STATUS, (
            f"{phase!r} is gated and first in {sequence!r}: claiming it out of "
            "`queued` would skip its review gate"
        )
        return "queued"
    if phase in _GATE_CLEARED_STATUS:
        return _GATE_CLEARED_STATUS[phase]
    return _PHASE_CLAIM[sequence[position - 1]]


def phase_sequence(
    *, plan_apply_enabled: bool, configure_enabled: bool, helm_enabled: bool = False
) -> tuple[str, ...]:
    """The ordered phases a workspace's runs execute, from its capability booleans.

    The one producer of "what does this workspace do, in what order", derived from
    the settings that decide it (#1966, #2939) rather than enumerated beside them
    -- because a second list is a second place for the answer to live, and the
    drift would be invisible since both would still look complete (#2768).

    **The order is `plan -> apply -> configure -> compare -> deploy`**, and each
    step of it is a consequence rather than a convention:

    - `configure` follows the apply, for two reasons rather than one. The
      obvious one is that it configures what the apply produced -- and the apply
      may create the very inventory rows it reads. The other is gap-filling: an
      API call or action with no decent provider behind it, or one not stateful
      enough to model as a resource, which would otherwise be a `null_resource`
      and a provisioner that the plan cannot see. A workspace with
      `configure_enabled` and no plan/apply is the standalone configure: #1974
      settled that shape as one Run carrying a flag rather than a second object
      type, so it starts from `queued` exactly as a plan does.
    - `compare` follows the CONFIGURE, not merely the apply, on the user's
      reasoning (2026-12-23): Ansible is what completes a deployment where
      Terraform is awkward, so a configure can be a PREREQUISITE of a Helm
      deploy rather than a neighbour of it -- the worked case being a workspace
      that provisions a VM, has configure install Kubernetes on it, and has
      deploy install charts into that cluster. The converse does not hold,
      because a configure produces no outputs for a later phase to read; a
      deploy's products are Kubernetes objects, which is the operations console
      rather than a configure. `configure` therefore stops being LAST, and that
      word was always incidental -- "follows the apply" is the part that was
      load-bearing.
    - `deploy` follows `compare` through the second review gate, which is why
      the two are one capability rather than two.

    No combination yields a phase twice, so the sequence doubles as the run's
    own ordering. All-false yields `()`, which is refused at the write boundary
    by `workspace_settings.validate_operations` -- so no workspace reaches the
    claim with no phases. Returning it rather than raising keeps this a total
    function of its inputs: the refusal belongs where the value is SET, and a
    producer that raised would make every caller handle a state the database
    cannot hold.

    `helm_enabled` is keyword-with-a-default rather than required, deliberately
    and narrowly: every caller in the tree passes it, and the default exists so
    that a call site added on a release line -- where the column does not exist
    -- cannot be a TypeError. `test_run_spine` asserts the cross product, so a
    caller that forgets it still fails there rather than silently dropping the
    Helm phases.
    """
    sequence = ("plan", "apply") if plan_apply_enabled else ()
    if configure_enabled:
        sequence += ("configure",)
    if helm_enabled:
        sequence += ("compare", "deploy")
    return sequence


#: The boolean combinations, in the order a listener tries the claims they
#: produce. A literal ordering rather than `itertools.product`, because the
#: ORDER is the thing being fixed: the default shape has to come first so
#: `claim_tuples()` still reproduces the claim order the loop had before #2768,
#: and the three shapes #2939 adds are appended rather than interleaved so that
#: diff is reviewable.
#:
#: Read as (plan_apply, configure, helm). The defaults are (True, False, False).
_CAPABILITY_COMBINATIONS: tuple[tuple[bool, bool, bool], ...] = (
    (True, False, False),  # the default: plan, apply
    (False, True, False),  # standalone configure
    (True, True, False),  # the composite
    (False, False, True),  # Helm-only: compare, deploy
    (True, False, True),  # plan, apply, compare, deploy
    (False, True, True),  # configure, compare, deploy
    (True, True, True),  # all five
    (False, False, False),  # refused at the write boundary; dropped below
)

#: Every phase sequence a workspace can have. Derived from the cross product of
#: the capability booleans, so a new capability extends `phase_sequence` and this
#: ordering rather than being written out as a shape.
_PHASE_SEQUENCES: tuple[tuple[str, ...], ...] = tuple(
    sequence
    for sequence in (
        phase_sequence(
            plan_apply_enabled=plan_apply,
            configure_enabled=configure,
            helm_enabled=helm,
        )
        for plan_apply, configure, helm in _CAPABILITY_COMBINATIONS
    )
    if sequence
)


def run_phase_sequence(run: Any) -> tuple[str, ...]:
    """The ordered phases THIS run executes -- its own snapshot, not its workspace's.

    **The one producer of "what does this run do, in what order"** (#2939), and
    the only reader of `Run.phase_sequence`. Everything that needs to know what
    follows a phase goes through here: the claim's discriminators, the
    hand-over, and the reconciler's "which phase was in flight".

    **A NULL column means "created before #2939", not "no phases".** A rolling
    upgrade has old replicas still creating runs and they will never set it, so
    this derives the pre-#2939 shape from the flags that WERE recorded -- which
    is exact rather than a guess, because an old replica could not have created
    a run with Helm phases:

      * a standalone configure recorded `is_configure` with
        `configure_after_apply` false, and its shape was `(configure,)`;
      * a composite recorded both, and its shape was `(plan, apply, configure)`;
      * anything else was `(plan, apply)`.

    That fallback is the contraction to drop once every supported line writes
    the column -- 3.0 at the earliest, per expand/contract -- and until then it
    is what stops an in-flight run stalling mid-rollout.

    Returns a tuple rather than the stored list so callers cannot mutate a
    run's recorded shape by accident, and so it compares equal to what
    `phase_sequence` produces.
    """
    stored = getattr(run, "phase_sequence", None)
    if stored:
        return tuple(str(phase) for phase in stored)
    if getattr(run, "is_configure", False):
        if getattr(run, "configure_after_apply", False):
            return ("plan", "apply", "configure")
        return ("configure",)
    return ("plan", "apply")


def next_phase_after(run: Any, phase: str) -> str | None:
    """The phase that follows `phase` in this run's own sequence, or None.

    None means "this phase is the last one", which is what makes a run
    terminal rather than handing over. A phase that is not in the sequence at
    all raises: it means the run is executing something its own snapshot says
    it does not do, and continuing from there would hand over to whichever
    phase happened to be first.
    """
    sequence = run_phase_sequence(run)
    if phase not in sequence:
        raise ValueError(
            f"run {getattr(run, 'id', '?')} is in phase {phase!r}, which is not in its "
            f"recorded sequence {sequence!r}"
        )
    position = sequence.index(phase)
    return sequence[position + 1] if position + 1 < len(sequence) else None


def resolved_phase_sequence(
    workspace: Any, *, is_configure: bool, configure_after_apply: bool
) -> tuple[str, ...]:
    """The phases THIS run will execute: the workspace's declaration, narrowed.

    The workspace declares what it CAN do; the run's options say which of that
    this invocation wants. `Run.phase_sequence` records the second, because that
    is what the claim has to discriminate on -- a standalone configure created
    on a composite-capable workspace does only the configure, and storing its
    workspace's full shape would make it claimable as a plan.

    Two narrowings, both from `resolve_configure_shape`'s own vocabulary:

    * a STANDALONE configure (`is_configure` without `configure_after_apply`) is
      the whole of what the run does. Not "configure, then deploy": asking to
      configure now is not asking for anything else, which is the same reasoning
      that keeps it from implying an apply.
    * an ordinary run on a workspace that declares `configure_enabled` drops the
      configure, which is #2413 F12's per-run "just the first two phases".

    The Helm pair has no such narrowing yet and is therefore never dropped --
    a Helm-enabled workspace's every run compares and deploys. #2952 owns the
    per-run decline, and when it lands this is the function it changes.
    """
    sequence = phase_sequence(
        plan_apply_enabled=workspace.plan_apply_enabled,
        configure_enabled=workspace.configure_enabled,
        helm_enabled=getattr(workspace, "helm_enabled", False),
    )
    if is_configure and not configure_after_apply:
        return ("configure",)
    if not is_configure:
        sequence = tuple(phase for phase in sequence if phase != "configure")
    return sequence


#: Which phase owns each live status, inverted from `LIVE_STATES_FOR_PHASE`.
#:
#: Well defined because no status appears under two phases -- `apply` owns both
#: `confirmed` and `applying`, `deploy` both `deploy_confirmed` and `deploying`,
#: and nothing overlaps. Derived rather than written out so it cannot disagree
#: with the set it inverts.
_PHASE_OWNING_STATUS: dict[str, str] = {
    status: phase for phase, states in LIVE_STATES_FOR_PHASE.items() for status in states
}

#: How the claim discriminates a run whose `phase_sequence` is NULL -- one
#: created before #2939, by a replica mid-rolling-upgrade.
#:
#: Only the three pre-#2939 claims have an entry. The Helm claims have none and
#: need none: a NULL column never matches the shape `IN`, so they are
#: unreachable for a legacy run, which is exactly right because no such replica
#: could have created a run with Helm phases.
#:
#: This whole mapping is the contraction to drop once every supported line
#: writes the column.
_LEGACY_SHAPE_DISCRIMINATOR: dict[tuple[str, str], Any] = {
    ("queued", "plan"): lambda m: not_(is_standalone_configure_sql(m)),
    ("queued", "configure"): is_standalone_configure_sql,
    ("confirmed", "apply"): lambda _m: true(),
    ("applying", "configure"): lambda m: and_(
        m.is_configure.is_(True), m.configure_after_apply.is_(True)
    ),
}


def claim_predecessor_for(run: Any, phase: str) -> str:
    """The status this run's `phase` was claimed OUT OF -- its unclaim target.

    The public face of `_claim_predecessor`, for the one caller that has to undo
    a claim: a Vault that is transiently unreachable puts the run back rather
    than erroring every queued run in the estate over a restart (#1646).

    **This replaces `"queued" if phase == "plan" else "confirmed"`**, which was
    the fourth of the silent `apply` defaults #2939 set out to remove and the
    only one that was already broken rather than merely fragile: a configure
    claimed during a Vault blip attempted `configuring -> confirmed`, which
    `transition_run` refuses outright, so the run errored on an invalid
    transition instead of going back to the pool.
    """
    sequence = run_phase_sequence(run)
    if phase not in sequence:
        raise ValueError(
            f"run {getattr(run, 'id', '?')} cannot unclaim phase {phase!r}: it is not in "
            f"the run's recorded sequence {sequence!r}"
        )
    return _claim_predecessor(sequence, sequence.index(phase))


def shapes_producing(predecessor: str, phase: str) -> tuple[tuple[str, ...], ...]:
    """Every phase sequence in which `phase` is claimed out of `predecessor`.

    This is what lets the claim DISCRIMINATE without a hand-written predicate
    per collision (#2939). With five phases, `queued` is the claim status of
    three different first-phases and `applying` of two, and the question "is
    this run one where a compare follows an apply" is answered by its own
    recorded shape rather than by a pile of boolean subqueries that can
    disagree.

    Both halves are derived -- the shapes from the capability cross product, the
    predecessor from `_claim_predecessor` -- so a new phase, or a reordering,
    changes what this returns rather than needing a new branch in the loop.
    """
    return tuple(
        sequence
        for sequence in _PHASE_SEQUENCES
        for position, candidate in enumerate(sequence)
        if candidate == phase and _claim_predecessor(sequence, position) == predecessor
    )


def claim_tuples() -> list[tuple[str, str, str]]:
    """Every (predecessor status, phase, claimed status) a listener may claim.

    Derived, so a phase cannot be added without `_PHASE_CLAIM` and
    `_PHASE_SEQUENCES` knowing about it -- which is the whole point (#2768). The
    loop this feeds used to carry the four tuples as a literal list whose
    correctness depended on its own ORDER, on each shared `target_status`
    having been given a discriminator, and on whoever added a phase noticing
    both. The failure mode was recorded in the loop's own comment: a configure
    claimed as a plan, so a listener runs `tofu plan` against a directory of
    playbooks.

    Deduplicated, because shapes overlap -- a composite and an ordinary
    apply-capable run share `plan` and `apply` -- and first-seen order is kept
    so the result is stable and reviewable against what the literal list said.
    """
    out: list[tuple[str, str, str]] = []
    for sequence in _PHASE_SEQUENCES:
        for position, phase in enumerate(sequence):
            claim = (_claim_predecessor(sequence, position), phase, _PHASE_CLAIM[phase])
            if claim not in out:
                out.append(claim)
    return out


def shared_claim_statuses() -> set[str]:
    """The `target_status`es more than one claim shares.

    Each one needs a discriminator in `claim_next_run`, or the first matching
    tuple wins and a run is claimed for the wrong phase. Derived so a new
    collision shows up rather than being noticed.
    """
    seen: dict[str, int] = {}
    for target_status, _phase, _claimed in claim_tuples():
        seen[target_status] = seen.get(target_status, 0) + 1
    return {status for status, n in seen.items() if n > 1}


async def claim_next_run(
    db: AsyncSession,
    listener_id: uuid.UUID,
    pool_id: uuid.UUID,
    listener_name: str = "",
) -> tuple[Run, str] | None:
    """Claim the next available run for a listener.

    Returns (run, phase) where phase is any member of the run's own
    `phase_sequence`, or None if no runs are available. It used to say "plan or
    apply", which was true until a run could carry five phases (#2939); the
    claim is derived from the sequence now, so hardcoding the pair here would
    be a second producer of the thing `_claim_predecessor` owns.

    Every phase is picked up even if the listener that ran the previous one is
    no longer available — listeners are stateless, so the claim is keyed on the
    run's recorded shape and clocks rather than on who ran what.

    Uses SELECT ... FOR UPDATE SKIP LOCKED for Postgres job queue pattern.

    A run may name several pools (#1085) and every one of them is equally
    eligible, so the match is "this pool is anywhere in the run's candidate
    set". Exactly-once execution is unaffected: the run is still a single row
    claimed under SKIP LOCKED, so offering it to N pools cannot produce N
    claims. The winning pool is written back to `run.pool_id` below.
    """
    # A follower has no work to give, and that is not a failure — it is the
    # steady state. Raising here turned every poll from an attached listener
    # into a 503 it retried forever, which is how a listener ended up needing
    # to know which node it was talking to (#1191). Returning "nothing to do"
    # says the same thing in the vocabulary the caller already speaks.
    if not await ha_role.is_leader():
        return None

    # Open the pre-plan gate for anything queued here before looking for work
    # (#1837). Must precede the claim loop below: it commits, and the loop
    # holds row locks. See `_open_pre_plan_stages`.
    #
    # Belt and braces over the per-candidate handling inside: opening gates is
    # a side errand, and NOTHING it can do should stop this listener being
    # handed work. The failure being guarded against is not one run's gate
    # failing — it is that this runs before the claim loop, so an escape here
    # 500s the endpoint and starves the whole pool of every run, gated or not.
    try:
        await _open_pre_plan_stages(db, pool_id)
    except Exception:
        logger.exception("pre-plan gate pass failed; continuing to claim")
        try:
            await db.rollback()
        except Exception:
            logger.exception("rollback after pre-plan gate pass failure also failed")

    # Derived from the phase sequences rather than written out (#2768). Order is
    # the order a listener tries them; see `claim_tuples`.
    for target_status, phase, next_status in claim_tuples():
        conditions = [
            Run.status == target_status,
            or_(
                Run.pool_id == pool_id,
                Run.pool_extra_ids.contains([str(pool_id)]),
            ),
        ]

        # What separates the two tuples that share `queued` is whether the run
        # is a configure AND NOTHING ELSE. Without the discriminator a configure
        # is claimed as a plan -- the first matching tuple wins -- so a listener
        # launches a Job that runs `tofu plan` against a directory of
        # playbooks. And it has to be the standalone predicate rather than
        # `is_configure`: a COMPOSITE is `is_configure=True` and DOES need a
        # plan, so `is_configure IS false` on the plan tuple would mean a
        # composite could never plan at all (#1974).
        #
        # The apply tuple is deliberately NOT constrained, for the same reason:
        # a composite must still be claimable as an apply from `confirmed`.
        #
        # The composite's configure is claimed out of `applying` and keyed on
        # `apply_finished_at`, which `complete_apply` stamps when it hands over.
        # Claiming on the status alone would hand a listener a run whose apply
        # Job is still running; and the transition to `configuring` is what
        # makes the claim atomic, since two listeners cannot both move a row
        # out of `applying`.
        #
        # Per-workspace serialization + manual-lock gate, applied to everything
        # STARTING from `queued` -- a plan (queued → planning) and now a
        # standalone configure (queued → configuring) alike. An apply-capable
        # (plan+apply) run may not start if its workspace is manually locked OR
        # already has another apply-capable run in flight — only one mutating run
        # executes per workspace at a time. Plan-only runs (speculative / CLI
        # `plan`, drift) never mutate state, so they bypass the gate and run
        # concurrently. The apply phase is the continuation of an
        # already-serialized run, so it is not re-gated here.
        #
        # A configure IS gated, and that is the conservative reading rather than
        # a decided one: it mutates hosts, and `plan_only` is refused on a
        # configure run (#2131), so it reads as apply-capable and the existing
        # gate catches it without a special case. **What a configure should
        # actually serialise against is #1975's**, which also owns the recorded
        # cost that `plan_only` is dishonest in both directions here. Serialising
        # too much is a throughput question; serialising too little is a
        # correctness one, so this errs that way until #1975 decides.
        # ── 1. SHAPE. Is this a run in which `phase` follows `target_status`?
        #
        # Derived from the run's own `phase_sequence` snapshot (#2939) rather
        # than from a predicate per collision. A NULL column means the run
        # predates that snapshot, so it falls back to the pre-#2939
        # discriminators below -- and a NULL never matches `IN`, which is what
        # makes the Helm claims correctly unreachable for a legacy run without
        # needing to say so.
        shapes = shapes_producing(target_status, phase)
        shape_conditions = [Run.phase_sequence.in_([list(s) for s in shapes])] if shapes else []
        legacy_shape = _LEGACY_SHAPE_DISCRIMINATOR.get((target_status, phase))
        if legacy_shape is not None:
            shape_conditions.append(and_(Run.phase_sequence.is_(None), legacy_shape(Run)))
        if shape_conditions:
            conditions.append(or_(*shape_conditions))

        # ── 2. READINESS. Has the phase we are following actually finished?
        #
        # Derived from which phase owns `target_status`. `queued` follows
        # nothing, and a gate's cleared status IS the readiness signal, so
        # neither needs a clock. This reproduces exactly the
        # `apply_finished_at IS NOT NULL` the configure claim carried, and the
        # reason is unchanged: claiming on the status alone hands a listener a
        # run whose predecessor Job is still running.
        preceding = _PHASE_OWNING_STATUS.get(target_status)
        if preceding is not None and target_status not in _GATE_CLEARED_STATUS.values():
            conditions.append(getattr(Run, f"{preceding}_finished_at").is_not(None))

        # ── 3. BELT AND BRACES on the one failure that is catastrophic.
        #
        # The run options are ALREADY folded into the snapshot by
        # `resolved_phase_sequence`, so for any run created by this release
        # step 1 is sufficient and this predicate is redundant. It is kept
        # anyway, for one claim only, because of what it defends: a standalone
        # configure claimed as a plan makes a listener run `tofu plan` against a
        # directory of playbooks, which is the failure the claim loop's own
        # comment has recorded since #1974. A snapshot written wrongly by some
        # future path would reopen it, and one predicate is a cheap price for
        # the thing that cannot be allowed to happen.
        #
        # Deliberately NOT generalised to every claim: re-stating the whole
        # shape here would be the second producer this snapshot exists to
        # remove.
        if phase == "plan":
            conditions.append(not_(is_standalone_configure_sql(Run)))

        if target_status == "queued":
            other = aliased(Run)
            in_flight = (
                select(other.id)
                .where(
                    other.workspace_id == Run.workspace_id,
                    other.id != Run.id,
                    other.plan_only.is_(False),
                    other.is_drift_detection.is_(False),
                    # A saved-plan run holds nothing until it is confirmed
                    # (#1903), so it must not be what blocks somebody else.
                    # Once confirmed its status leaves the pre-confirm set and
                    # it counts here like any other apply.
                    _not_deferred_saved_plan(other),
                    other.status.in_(list(MUTATING_SLOT_STATES)),
                )
                .exists()
            )
            ws_locked = (
                select(Workspace.id)
                .where(Workspace.id == Run.workspace_id, Workspace.locked.is_(True))
                .exists()
            )
            conditions.append(
                or_(
                    Run.plan_only.is_(True),
                    # The other half of the same rule: a saved-plan run plans
                    # immediately rather than queueing behind the workspace,
                    # which is what `-out` is for. It is apply-capable, so it
                    # meets this gate — at confirm, in `confirm_run`, where the
                    # apply it was deferring actually begins.
                    Run.save_plan.is_(True),
                    and_(not_(ws_locked), not_(in_flight)),
                )
            )

            # Pre-plan run task gate (#1837). A run whose workspace has an
            # enabled `pre_plan` task is claimable only once its stage has
            # PASSED.
            #
            # Phrased as "the workspace wants a gate and this run has not
            # cleared one" rather than "a stage row exists and is unresolved",
            # because those differ in the window that matters: between a run
            # becoming `queued` and `_open_pre_plan_stages` creating its stage
            # there IS no stage row, so the row-based form would find nothing
            # to exclude and hand the run straight to a listener — running the
            # plan the gate exists to hold. This form is race-proof on its own
            # and does not depend on the pre-pass below having run first.
            wants_pre_plan = (
                select(RunTask.id)
                .where(
                    RunTask.workspace_id == Run.workspace_id,
                    RunTask.stage == "pre_plan",
                    RunTask.enabled.is_(True),
                )
                .exists()
            )
            cleared_pre_plan = (
                select(TaskStage.id)
                .where(
                    TaskStage.run_id == Run.id,
                    TaskStage.stage == "pre_plan",
                    TaskStage.status.in_(["passed", "overridden"]),
                )
                .exists()
            )
            conditions.append(or_(not_(wants_pre_plan), cleared_pre_plan))

        query = (
            select(Run)
            .where(*conditions)
            .order_by(Run.created_at.asc())
            .limit(1)
            .with_for_update(skip_locked=True, of=Run)
        )

        result = await db.execute(query)
        run = result.scalar_one_or_none()

        if run is not None:
            run.listener_id = listener_id
            # Record where the run is actually executing (#1085). Everything
            # downstream — cancel_job, check_job_status, log streaming, the
            # terminal queue re-drive — addresses `run.pool_id`, so on a
            # multi-pool workspace it must name the pool that won the claim,
            # not whichever pool happened to be element 0.
            # The candidate set is preserved, only re-ordered around the
            # winner: the apply phase is claimed separately and must still be
            # able to fall through if this pool goes dark between plan and
            # apply. (Artifacts come from the API, so the apply need not run in
            # the same cluster as the plan.)
            claimed_elsewhere = run.pool_id != pool_id
            candidates = pool_set.run_pool_ids(run)
            run.pool_id = pool_id
            run.pool_extra_ids = [str(p) for p in candidates if p != pool_id]
            run = await transition_run(db, run, next_status)
            await db.flush()

            logger.info(
                "Run claimed by listener",
                run_id=str(run.id),
                listener=listener_name,
                phase=phase,
                pool_id=str(pool_id),
                fell_through=claimed_elsewhere,
            )

            return run, phase

    return None


# --- Configuration Versions ---


async def create_configuration_version(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    source: str = "tfe-api",
    auto_queue_runs: bool = True,
    speculative: bool = False,
    *,
    archive_provenance: str = "unknown",
    archive_module_id: uuid.UUID | None = None,
) -> ConfigurationVersion:
    """Create a CV; trusted producers classify bytes independently of `source`."""
    if archive_provenance not in ("unknown", "unprotected", "protected", "admin-only"):
        raise ValueError("Invalid configuration archive provenance")
    if (archive_provenance == "protected") != isinstance(archive_module_id, uuid.UUID):
        raise ValueError("Protected archives require exactly one originating module UUID")
    cv = ConfigurationVersion(
        workspace_id=workspace_id,
        source=source,
        archive_provenance=archive_provenance,
        archive_module_id=archive_module_id,
        status="pending",
        auto_queue_runs=auto_queue_runs,
        speculative=speculative,
    )
    db.add(cv)
    await db.flush()
    return cv


async def get_configuration_version(
    db: AsyncSession, cv_id: uuid.UUID
) -> ConfigurationVersion | None:
    """Get a configuration version by ID."""
    result = await db.execute(select(ConfigurationVersion).where(ConfigurationVersion.id == cv_id))
    return result.scalar_one_or_none()


async def mark_configuration_uploaded(
    db: AsyncSession, cv: ConfigurationVersion
) -> ConfigurationVersion:
    """Mark a configuration version as uploaded."""
    cv.status = "uploaded"
    await db.flush()
    return cv


async def get_latest_uploaded_cv(
    db: AsyncSession, workspace_id: uuid.UUID
) -> ConfigurationVersion | None:
    """Return the most recent fully-uploaded, non-speculative CV for a
    workspace, or None.

    Used by UI-queued runs on non-VCS workspaces (#358): there's no VCS
    to auto-fetch from and the CLI is the only producer of CVs, so the
    last successful CLI upload is the right default for "Queue Plan".
    Speculative CVs are excluded — they belong to PR/MR speculative runs
    and don't reflect the workspace's apply-able state.
    """
    result = await db.execute(
        select(ConfigurationVersion)
        .where(
            ConfigurationVersion.workspace_id == workspace_id,
            ConfigurationVersion.status == "uploaded",
            ConfigurationVersion.speculative.is_(False),
        )
        .order_by(ConfigurationVersion.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def find_orphaned_runs(
    db: AsyncSession,
    listener_ids: list[uuid.UUID],
) -> list[Run]:
    """Find runs stuck in planning/applying for listeners that are offline."""
    result = await db.execute(
        select(Run).where(
            Run.status.in_(["planning", "applying"]),
            Run.listener_id.in_(listener_ids),
        )
    )
    return list(result.scalars().all())
