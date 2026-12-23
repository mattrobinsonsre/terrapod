"""The Pulumi service surface — what `pulumi login <terrapod>` talks to (#1522).

Implements the subset of Pulumi's service API that the CLI actually consumes, as
catalogued in `docs/pulumi-cli-surface.md`. That document is not a reading of
Pulumi's docs: #1502 drove a real `login → stack init → preview → up → refresh →
export → import → destroy → stack rm` cycle against a request-logging stub and
recorded the 19 endpoints and 101 requests it produced. This serves what the
capture observed and nothing beyond it.

**Scope.** Only what the CLI needs, exactly as the TFE surface is scoped. Pulumi
Cloud's management surface — Deployments, Policy Packs, Insights, ESC, Webhooks,
Registry, org management — is out; a full cycle completed without touching any
of it.

**Nothing here executes anything.** The CLI runs the language host, the engine
and the providers locally. This is a state store, a secrets oracle and an event
sink; `events/batch` is the CLI pushing what it already did.

Four things the capture found that shape the code below, each of which would
otherwise have been built wrong:

1. **Auth is `token <value>`, not `Bearer` — and it changes mid-run.** Calls
   addressed at a stack carry the user's API token; the three made *during* an
   update (`checkpoint`, `events/batch`, `complete`) carry
   `Authorization: update-token <lease>` instead. Two schemes on one surface, and
   the second is invisible to any test that injects its own authenticated client.
2. **The service is the stack's secrets provider.** `encrypt` is called during an
   ordinary `up`, not only when someone writes a secret. Terrapod holds the key
   that makes stack state readable — which is why the operator can decline that
   role and keep a passphrase or KMS provider instead.
3. **A preview is an update.** It is created, then started through the same
   `POST .../update/{id}` an `up` uses, and that call **must** return a lease or
   the CLI aborts with "persisted actions require a token".
4. **Concurrency is refuse-to-start.** There is no lock endpoint: a 409 on the
   begin call ends the CLI immediately and prints the service's `message`
   verbatim. Terrapod's existing per-workspace serialisation maps straight onto
   it.

**Authorization is the workspace's (#1550).** Authenticating a caller says who
they are, not what they may do to a given stack, and this surface first shipped
doing only the former. Every route addressed at a stack now resolves the caller's
capabilities on the workspace behind it — the same resolution the Terraform routes
use — through exactly two doors:

- `_authorized_stack` for calls made with the user's token. A caller who cannot
  read the workspace gets the same 404 as for a stack that does not exist, so
  names cannot be probed; one who can read it but lacks the capability the call
  needs gets a 403 saying which.
- `_require_lease` for the three in-update calls, which carry a lease instead of
  a user. A lease authorizes one update on one stack: it is checked before the
  stack is even looked up (so an unauthenticated caller learns nothing about which
  stacks exist) and then bound to the stack in the URL.

`_find_stack` is the lookup both are built on and is never called by a route
directly; `tests/api/test_pulumi_authz.py` enforces that, and pins which
capability each route requires.

**Mounted natively, not at the root.** The CLI appends `/api/...` to whatever
base URL it is given, path prefix included, so this lives under the Terrapod
prefix. Root space is reserved for the two surfaces genuinely forced there — the
OCI registry and the terraform discovery document.

**Engine-gated (#1429).** The router is not mounted at all when the Pulumi engine
is off: absent, not present-and-404ing. A surface that refuses every request is
still in the schema, still carries its dependencies, and still reads to an
auditor as something this deployment does.
"""

from __future__ import annotations

import gzip
import json
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.api.dependencies import AuthenticatedUser
from terrapod.auth import capabilities as cap
from terrapod.auth.capabilities import has_capability
from terrapod.config import settings
from terrapod.db.models import Run, Workspace
from terrapod.db.session import get_db
from terrapod.logging_config import get_logger
from terrapod.services.pulumi_checkpoint_service import (
    hold_checkpoint,
    promote_checkpoint,
    write_deployment,
)
from terrapod.services.pulumi_update_locks import (
    LEASE_TTL_SECONDS,
    LockRefused,
    decode_record,
    release_workspace_lock,
    take_workspace_lock,
    text_of,
)
from terrapod.services.pulumi_update_locks import stack_lock_key as _stack_lock_key
from terrapod.services.pulumi_update_locks import update_key as _update_key
from terrapod.services.remote_state_access import consumer_grant_id
from terrapod.services.workspace_rbac_service import resolve_workspace_capabilities_for

#: `Run.source` for an update driven from someone's own `pulumi` CLI (#1563).
#: Listed in `run_service.EXTERNALLY_EXECUTED_SOURCES`, which is what keeps the
#: reconciler from treating its absent Job as a failed launch.
_CLI_RUN_SOURCE = "pulumi-cli"


class PulumiError(HTTPException):
    """An error in the shape the Pulumi CLI actually reads.

    Terrapod's house envelope is `{"errors": [...], "detail": ...}`. The CLI reads
    `message` and prints it verbatim — so a plain HTTPException here surfaces to
    the user as `error: [0] ` with nothing after it, which is what a real run
    produced before this existed.

    That matters most for the 409: refuse-to-start is the whole concurrency
    model, and the message is the entire explanation the operator gets.
    """


router = APIRouter(prefix="/pulumi", tags=["pulumi-service"])
logger = get_logger(__name__)


async def pulumi_user(request: Request, db: AsyncSession = Depends(get_db)) -> AuthenticatedUser:
    """Authenticate a Pulumi CLI request.

    The scheme is `Authorization: token <api-token>` — NOT `Bearer`. That is the
    capture's first finding and it is easy to document and then not implement:
    reaching for the standard dependency gives a surface that 401s every request
    the CLI makes, while every test that injects its own client passes.

    So the header is normalised and handed to the ordinary dependency, which
    keeps one place resolving API tokens, sessions and roles. Bearer is accepted
    too, because `curl` against this surface is a reasonable thing for an
    operator to do while debugging and refusing it buys nothing.
    """
    from fastapi.security import HTTPAuthorizationCredentials

    from terrapod.api.dependencies import get_current_user as _get_current_user

    header = request.headers.get("authorization", "")
    scheme, _, value = header.partition(" ")
    if scheme.lower() not in ("token", "bearer") or not value:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Pulumi requests authenticate with `Authorization: token <api-token>`",
        )
    user = await _get_current_user(
        request,
        HTTPAuthorizationCredentials(scheme="Bearer", credentials=value),
        db,
    )
    # A runner token IS accepted here (#1880). It used to be refused at this door,
    # because agent runs kept their stack in a file backend inside the Job (#1576);
    # #1879 reverses that, so agent runs drive this surface like any other client.
    # What a runner may do is decided in `_runner_caps_on`, not here: authentication
    # says who is calling, and this surface has exactly one place that decides what
    # a caller may do.
    return user


#: Terrapod is single-organization; the CLI still addresses one by name.
DEFAULT_ORG = "default"

#: The engine discriminator a Pulumi-backed workspace carries (#1487).
PULUMI_ENGINE = "pulumi"

#: What each kind of update requires, the same verbs a Terraform run needs. Used
#: both where an update is begun and where it is started, so the two can never
#: disagree about what, say, a destroy costs.
_KIND_CAPABILITY: dict[str, str] = {
    "preview": cap.RUN_PLAN,
    "update": cap.RUN_APPLY,
    "refresh": cap.RUN_APPLY,
    "destroy": cap.RUN_APPLY_DESTROY,
}

_STACK_NOT_FOUND = "Stack not found"


def _stack_workspace_name(project: str, stack: str) -> str:
    """The workspace name backing a stack.

    A Pulumi stack is identified by `{org}/{project}/{stack}` while a Terrapod
    workspace has one flat name, so the two halves are joined. `Workspace.name`
    is globally unique, which is what makes this addressable — and the separator
    is a character neither Pulumi projects nor stacks admit, so the mapping
    cannot collide with a name a user could otherwise choose.

    **Do not "fix" this by adding `pulumi_project`/`pulumi_stack` columns.**
    Terrapod has no projects, deliberately — the same call as single-org, for the
    same reason (see the architecture docs). Pulumi requires one, because it
    lives in `Pulumi.yaml` and the CLI will not address a stack without it, so
    the platform has to accommodate the concept without adopting it. Folding it
    into the name is that accommodation: it confines "project" to a string
    convention inside this one engine's adapter, where columns would make it a
    thing the core model knows about — letting a minority engine reintroduce
    exactly the concept the model excludes, for every workspace of every engine.

    The cost is real and is paid deliberately: the name validator has to know
    this shape (`workspace_name.validate_workspace_name`), and so does restore.
    Both are small and contained, which is the trade.
    """
    return f"{project}::{stack}"


def _split_stack_id(stack_id: str) -> tuple[str, str, str]:
    """Split the CLI's `{org}/{project}/{stack}` path segment.

    Raises 400 rather than 404 on a malformed id: the client sent something this
    API cannot address at all, which is different from asking for a stack that
    does not exist — and the CLI treats 404 as "create it".
    """
    parts = stack_id.split("/")
    if len(parts) != 3 or not all(parts):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Malformed stack identifier: {stack_id!r}; expected org/project/stack",
        )
    return parts[0], parts[1], parts[2]


async def _find_stack(db: AsyncSession, stack_id: str) -> Workspace:
    """The workspace backing a stack, or 404. A lookup and NOTHING more.

    It authorizes no one, so no route calls it directly: user calls go through
    `_authorized_stack` and lease calls through `_require_lease`, both of which
    call this and then decide whether the caller may proceed. A guard test fails
    if a route reaches for it on its own — which is exactly how every handler here
    once ended up authenticated but unauthorized (#1550).

    404 is load-bearing: `stack init` probes with a GET first and reads a 404 as
    "does not exist, safe to create".
    """
    _, project, stack = _split_stack_id(stack_id)
    name = _stack_workspace_name(project, stack)
    result = await db.execute(
        select(Workspace).where(Workspace.name == name, Workspace.engine == PULUMI_ENGINE)
    )
    ws = result.scalar_one_or_none()
    if ws is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_STACK_NOT_FOUND)
    return ws


#: What a runner may do on the workspace its own run belongs to, before the run's
#: own kind narrows it further. Read the stack, read its state, and preview.
_RUNNER_OWN_BASE = frozenset({cap.WORKSPACE_READ, cap.RUN_READ, cap.STATE_READ, cap.RUN_PLAN})

#: What a runner may do on somebody else's stack: read it, and nothing more. This
#: is what serves a `StackReference`, and it is deliberately the smallest set that
#: does — a consumer reads outputs, it does not operate the stack it reads.
_RUNNER_CONSUMER = frozenset({cap.WORKSPACE_READ, cap.STATE_READ})


def _own_preview_caps(user: AuthenticatedUser, run: Run) -> frozenset[str]:
    """What a PLAN-phase token needs to preview THIS run's OWN operation.

    **Each Pulumi operation previews itself**, which is the fact that makes this
    necessary: `runner/phases/pulumi_exec.py` runs `destroy --preview-only` for
    a destroy run and `refresh --preview-only` for a refresh-only one, and those
    post to `/destroy` and `/refresh` -- the same endpoints the apply uses.
    `_KIND_CAPABILITY` prices them at `RUN_APPLY_DESTROY` and `RUN_APPLY`, so a
    plan-phase token holding neither cannot preview at all and the run 403s
    before any plan exists. `_may_mutate_own_stack` alone therefore broke every
    destroy and every refresh-only run, including the teardown of every
    Pulumi-backed catalog instance.

    Granted only while the run is actually PLANNING, and only the one capability
    that run's own operation needs:

    - a destroy run gets `RUN_APPLY_DESTROY` and **not** `RUN_APPLY`, so its
      preview Job can reach `/destroy` and cannot reach `/update`;
    - a refresh-only run gets `RUN_APPLY`, which `/refresh` is priced at.

    `STATE_WRITE` is granted to neither, because a preview does not need it: a
    preview lease is refused at `write_checkpoint` and skips `promote_checkpoint`
    at `complete_update`, so there is nothing for it to write.

    The accepted cost, stated rather than hidden: a destroy run's preview Job
    runs the repository's own program and could call `/destroy` for real,
    reaching the effect ahead of the approval. That is narrower than what
    `plan_only` alone permitted -- an ordinary run's preview could reach
    `/update`, `/refresh`, `/destroy` and `/import` -- and it is bounded to the
    operation the operator already chose when they queued a destroy. An
    ordinary run's preview Job still gets nothing.
    """
    if user.run_phase not in (None, "plan"):
        return frozenset()
    from terrapod.services import run_service

    if run.status not in run_service.LIVE_STATES_FOR_PHASE["plan"]:
        return frozenset()
    if run.is_destroy:
        return frozenset({cap.RUN_APPLY_DESTROY})
    if getattr(run, "refresh_only", False):
        return frozenset({cap.RUN_APPLY})
    return frozenset()


def _may_mutate_own_stack(user: AuthenticatedUser, run: Run) -> bool:
    """Whether a runner token may mutate its own run's stack.

    **`plan_only` is not sufficient, and believing it was is what this closes.**
    A run that is not plan-only still executes a *preview* Job first, that Job
    holds a `phase="plan"` token, and the program it previews is the
    repository's own code. Keying on `plan_only` alone therefore handed
    `RUN_APPLY` and `STATE_WRITE` to arbitrary code running *before* the
    approval, the policy checks and the run tasks the run is waiting on.

    GHSA-85hr-vqx4-2pqc fixed this class on the Terraform surface and cited
    this very function as the path that "rejects plan_only". Rejecting
    plan-ONLY is not rejecting the plan PHASE, and the remediation recorded
    there -- require the run to be executing an apply, and phase-bind the
    token -- is exactly what was missing here.

    Both halves are required and neither suffices alone:

    - **the claim**, matching `require_runner_for_run(phase="apply")`. An
      absent claim passes, for a listener predating it, exactly as every other
      phase test in the tree treats it.
    - **the state**, matching `LIVE_STATES_FOR_PHASE["apply"]`. A runner token
      is a stateless HMAC good for its TTL, so it outlives the status it was
      minted in; `create_runner_token` refuses to *issue* a plan-phase token
      outside `planning`, which bounds the mint and says nothing about what an
      already-issued token may do. That is this decision.

    The state half is also what bounds an unphased legacy token, which the
    claim half deliberately lets through. Note that asking only "is the run
    executing the token's own phase" -- `cloud_identity`'s question -- does
    *not* close this: a plan-phase token on a `planning` run is executing its
    own phase, so that test passes it.
    """
    from terrapod.services import run_service

    in_apply_phase = user.run_phase in (None, "apply")
    in_apply_state = run.status in run_service.LIVE_STATES_FOR_PHASE["apply"]
    return in_apply_phase and in_apply_state


async def _runner_caps_on(
    db: AsyncSession, user: AuthenticatedUser, ws: Workspace
) -> frozenset[str]:
    """What a runner token may do on a stack (#1880).

    **A runner token is a capability bound to one run, not a user.** It carries
    `roles=["everyone"]`, so resolving it through role-based RBAC yields nothing
    and every gate answers 404 — which is exactly how #1550 broke every
    agent-mode Pulumi run while all of its tests passed. Every runner-reachable
    surface therefore states its own allowance, keyed on `run_id`; this is the
    Pulumi one, and `tfe_v2._runner_state_read_allowed` is its Terraform sibling.

    Two cases, and the difference between them is the whole rule:

    - **The run's own workspace.** It may read, preview, and — only while it is
      actually executing an apply — update. `_may_mutate_own_stack` is that
      decision and carries its reasoning. The narrowing matters because a Job
      runs the author's own code: a token held during a *preview* must not be
      able to begin an update, whether or not the run it belongs to is one that
      will eventually apply. `RUN_APPLY_DESTROY` is granted only to a run that is
      actually a destroy, for the same reason.
    - **Any other workspace.** Read only, and only where that workspace's #344
      consumer allowlist names this run's workspace. That is what makes a Pulumi
      `StackReference` authorized exactly as `terraform_remote_state` is, which
      was the point of #1578.

    `WORKSPACE_DELETE` is granted in neither case, so `pulumi stack rm` from
    inside a Job is refused. The Job runs arbitrary program code; letting it
    delete the workspace it is running in would be a capability nobody asked for.

    Returns an empty set — never a partial one — when the run cannot be resolved,
    so an unknown run reads as "no access" rather than falling through to
    something more generous.
    """
    if not user.run_id:
        return frozenset()
    try:
        run_uuid = uuid.UUID(user.run_id)
    except (ValueError, TypeError):
        return frozenset()
    run = (await db.execute(select(Run).where(Run.id == run_uuid))).scalar_one_or_none()
    if run is None:
        return frozenset()

    if run.workspace_id == ws.id:
        caps = set(_RUNNER_OWN_BASE)
        if not run.plan_only:
            if _may_mutate_own_stack(user, run):
                caps |= {cap.RUN_APPLY, cap.STATE_WRITE}
                if run.is_destroy:
                    caps.add(cap.RUN_APPLY_DESTROY)
            else:
                # A destroy or refresh-only run previews itself through the
                # SAME endpoint its apply uses, so the plan phase needs that
                # endpoint's capability. `_own_preview_caps` carries the
                # reasoning and the bound.
                caps |= _own_preview_caps(user, run)
        return frozenset(caps)

    grant_id = await consumer_grant_id(
        db, producer_workspace_id=ws.id, consumer_workspace_id=run.workspace_id
    )
    if grant_id is not None:
        logger.info(
            "pulumi_cross_stack_read_authorized",
            producer_workspace_id=str(ws.id),
            consumer_workspace_id=str(run.workspace_id),
            grant_id=str(grant_id),
            run_id=user.run_id,
        )
        return _RUNNER_CONSUMER
    return frozenset()


async def _caps_on(db: AsyncSession, user: AuthenticatedUser, ws: Workspace) -> frozenset[str]:
    """The caller's capabilities on a stack's workspace.

    The same RBAC resolution the Terraform routes use. Every gate on this surface
    asks this, so no two handlers can decide it differently — which is also why a
    runner token is resolved here rather than per route: one function, one answer,
    whatever the caller is.
    """
    if user.auth_method == "runner_token":
        return await _runner_caps_on(db, user, ws)
    return await resolve_workspace_capabilities_for(db, user, ws)


async def _authorized_stack(
    db: AsyncSession, user: AuthenticatedUser, stack_id: str, required: str
) -> Workspace:
    """The workspace backing a stack, provided the caller holds `required` on it.

    The same capability resolution the Terraform routes use, so a Pulumi
    workspace is governed exactly as a Terraform one is — owner, label RBAC,
    platform roles and the `everyone` floor all apply unchanged.

    Two refusals, deliberately different. A caller who cannot even read the
    workspace gets the same 404, with the same message, as for a stack that does
    not exist: a 403 would confirm the name to someone with no access to it, and
    the CLI already reads 404 as "no such stack". A caller who can read it but
    lacks the capability this call needs gets a 403 naming it — they can see the
    stack, so saying what they are missing gives nothing away and tells them what
    to ask for. (The Terraform surface answers 403 in both cases; this one differs
    because of what a 404 means to the Pulumi CLI.)
    """
    ws = await _find_stack(db, stack_id)
    caps = await _caps_on(db, user, ws)
    if not has_capability(caps, cap.WORKSPACE_READ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_STACK_NOT_FOUND)
    if not has_capability(caps, required):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Requires the {required} capability on stack {ws.name}",
        )
    return ws


async def read_body(request: Request) -> dict[str, Any]:
    """Parse a request body, decompressing when the CLI gzipped it.

    Checkpoint and event bodies arrive with `Content-Encoding: gzip` — the
    capture found this, and a handler that parses the raw body sees binary and
    fails on what looks like malformed JSON. Starlette does not decompress
    request bodies, so it is done here.

    Falls back to the raw bytes when the header is absent, so the same helper
    serves every endpoint rather than each one guessing.
    """
    raw = await request.body()
    if not raw:
        return {}
    if request.headers.get("content-encoding", "").lower() == "gzip":
        try:
            raw = gzip.decompress(raw)
        except OSError as exc:  # a truncated or mislabelled body
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Body declared Content-Encoding: gzip but could not be decompressed: {exc}",
            ) from exc
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=f"Malformed JSON body: {exc}"
        ) from exc


# ── identity ─────────────────────────────────────────────────────────────────
# `pulumi login` calls /api/user and stops if it does not answer. The org list it
# returns is what the CLI offers as the default backend organisation.


@router.get("/api/user")
async def whoami(user: AuthenticatedUser = Depends(pulumi_user)) -> dict[str, Any]:
    """`pulumi login` and `pulumi whoami`."""
    return {
        "id": user.email,
        "githubLogin": user.email,
        "name": user.display_name or user.email,
        "email": user.email,
        "organizations": [{"name": DEFAULT_ORG, "githubLogin": DEFAULT_ORG}],
        # The CLI reads this to decide whether to offer org-scoped features.
        "identities": [DEFAULT_ORG],
    }


@router.get("/api/capabilities")
async def capabilities(
    user: AuthenticatedUser = Depends(pulumi_user),
) -> dict[str, Any]:
    """Feature negotiation. An empty list is accepted and means "nothing extra".

    Declaring capabilities Terrapod does not implement is how the CLI is led into
    calling an endpoint that is not there, so this stays empty until a capability
    is actually served.
    """
    return {"capabilities": []}


@router.get("/api/user/organizations/{org}")
async def get_organization(
    org: str, user: AuthenticatedUser = Depends(pulumi_user)
) -> dict[str, Any]:
    """Org lookup. Called constantly, so it stays cheap."""
    if org != DEFAULT_ORG:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Organization not found")
    return {"name": DEFAULT_ORG, "githubLogin": DEFAULT_ORG, "defaultStackName": ""}


# ── stacks ───────────────────────────────────────────────────────────────────
# A stack is a Terrapod workspace carrying the `pulumi` engine discriminator
# (#1487), so it inherits state versioning, RBAC and run serialisation rather
# than growing a parallel set of each.


@router.get("/api/user/stacks")
async def list_stacks(
    project: str = "",
    user: AuthenticatedUser = Depends(pulumi_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """`pulumi stack ls` — the stacks this caller can read, not every stack.

    RBAC-filtered the same way the workspace list is (#1550): a stack the caller
    cannot read is absent, not listed-then-refused. The project filter runs first
    so capabilities are only resolved for rows that would be shown.
    """
    query = select(Workspace).where(Workspace.engine == PULUMI_ENGINE).order_by(Workspace.name)
    rows = (await db.execute(query)).scalars().all()

    stacks = []
    visible: list[Workspace] = []
    for ws in rows:
        proj, _, _stack = ws.name.partition("::")
        if project and proj != project:
            continue
        caps = await _caps_on(db, user, ws)
        if not has_capability(caps, cap.WORKSPACE_READ):
            continue
        visible.append(ws)

    counts = await _latest_resource_counts(db, [ws.id for ws in visible])
    for ws in visible:
        proj, _, stack = ws.name.partition("::")
        stacks.append(
            {
                "orgName": DEFAULT_ORG,
                "projectName": proj,
                "stackName": stack,
                "lastUpdate": int(ws.updated_at.timestamp()) if ws.updated_at else 0,
                # Real, where the stack's newest version recorded one (#1568).
                # An uncounted version reports 0 as it always did — the CLI's
                # field is an int, so there is no way to say "unknown" here.
                "resourceCount": counts.get(ws.id) or 0,
            }
        )
    return {"stacks": stacks}


async def _latest_resource_counts(
    db: AsyncSession, workspace_ids: list[uuid.UUID]
) -> dict[uuid.UUID, int | None]:
    """Each workspace's newest state version's resource count (#1568).

    One query for the whole list rather than one per stack, and it reads a
    stored number rather than the state itself: counting properly would mean
    fetching, decrypting and parsing every stack's entire deployment to print
    one integer in `pulumi stack ls`.
    """
    if not workspace_ids:
        return {}
    from terrapod.db.models import StateVersion

    rows = (
        await db.execute(
            select(StateVersion.workspace_id, StateVersion.resource_count)
            .where(StateVersion.workspace_id.in_(workspace_ids))
            .order_by(StateVersion.workspace_id, StateVersion.serial.desc())
            .distinct(StateVersion.workspace_id)
        )
    ).all()
    return dict(rows)


@router.post("/api/stacks/{org}/{project}", status_code=status.HTTP_200_OK)
async def create_stack(
    org: str,
    project: str,
    request: Request,
    user: AuthenticatedUser = Depends(pulumi_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """`pulumi stack init` — body `{"stackName", "tags"}`.

    Always refuses. Kept as a route so the refusal carries a message naming where
    workspaces come from; unmounting it would leave the CLI reporting a bare 404
    from its own router, which tells the operator nothing about the fix.
    """
    if org != DEFAULT_ORG:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Organization not found")
    body = await read_body(request)
    stack = (body.get("stackName") or "").strip()
    if not stack:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="stackName is required")

    name = _stack_workspace_name(project, stack)
    existing = (
        await db.execute(select(Workspace).where(Workspace.name == name))
    ).scalar_one_or_none()
    if existing is not None:
        # "Already exists" is only said to someone who can read it (#1550).
        # Saying it to anyone would make this an oracle for which workspace names
        # are taken — the caller could probe names they have no access to. A
        # caller who cannot read it gets the ordinary refusal below instead.
        caps = await _caps_on(db, user, existing)
        if has_capability(caps, cap.WORKSPACE_READ):
            # The CLI probes with GET first, so reaching here means a genuine
            # race or a name already taken by another engine's workspace.
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Stack {project}/{stack} already exists",
            )

    # This endpoint will not create the stack (#1535).
    #
    # Terraform's CLI has never created a workspace — `init` looks one up and
    # fails if it is absent, and the operator creates it in Terrapod first. Doing
    # otherwise for Pulumi would let a CLI bring a platform resource into being
    # with no RBAC review and no record of where it came from, and would leave
    # the two engines governed differently for no reason a user could see.
    #
    # 404 rather than 403: the CLI already treats a 404 from the stack lookup as
    # "this stack is not here", so the shape is one it understands, and the
    # message carries the part it cannot infer — where stacks come from instead.
    logger.info("pulumi_stack_init_refused", stack=name, actor=user.email)
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=(
            f"Stack {project}/{stack} does not exist or is not visible to you, and "
            f"`pulumi stack init` cannot create it. Terrapod workspaces are created in "
            f"the UI, with the Terrapod Terraform provider, or via the API — then "
            f"select the stack with `pulumi stack select {org}/{project}/{stack}`."
        ),
    )


@router.get("/api/stacks/{org}/{project}/{stack}")
async def get_stack(
    org: str,
    project: str,
    stack: str,
    user: AuthenticatedUser = Depends(pulumi_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Stack lookup. A 404 here is how the CLI decides a stack needs creating.

    `activeUpdate` names the update in flight, if any. `pulumi cancel` reads it
    to know what to cancel, and without it stops at "stack has never been
    updated" (#1571).
    """
    ws = await _authorized_stack(db, user, f"{org}/{project}/{stack}", cap.WORKSPACE_READ)
    body: dict[str, Any] = {
        "orgName": org,
        "projectName": project,
        "stackName": stack,
        "tags": ws.labels or {},
    }
    try:
        from terrapod.redis.client import get_redis_client

        active = text_of(await get_redis_client().get(_stack_lock_key(str(ws.id))))
    except Exception:  # noqa: BLE001 — a lookup must not fail for want of this hint
        active = None
    if active:
        body["activeUpdate"] = active
    return body


@router.delete("/api/stacks/{org}/{project}/{stack}")
async def delete_stack(
    org: str,
    project: str,
    stack: str,
    user: AuthenticatedUser = Depends(pulumi_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """`pulumi stack rm` — the same recoverable delete as the native one.

    It used to delete the row directly, skipping the undelete marker and the
    index cleanup, so a removed stack could not be restored (#1564).
    """
    from terrapod.services import deleted_workspace_service

    ws = await _authorized_stack(db, user, f"{org}/{project}/{stack}", cap.WORKSPACE_DELETE)
    ws_name = ws.name
    await deleted_workspace_service.delete_workspace(db, ws, deleted_by=user.email)
    logger.info("pulumi_stack_deleted", stack=ws_name, actor=user.email)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ── state ────────────────────────────────────────────────────────────────────
# State is a whole document in both directions, so the existing state-version
# storage fits with no merge model. An empty stack's deployment is `null`: a
# synthetic empty one (`{}`, or a manifest with no resources) fails the CLI's
# snapshot integrity check, which is the kind of thing only a real run finds.

#: The deployment-schema version the CLI expects alongside a deployment body.
DEPLOYMENT_VERSION = 3


def _canonical_pulumi_service_url() -> str | None:
    """This deployment's declared Pulumi service address, or None if undeclared.

    Deliberately does NOT fall back to the request's host, unlike the upload
    path's `_pulumi_service_url`: that fallback is fine for filling in a block
    that has none, and wrong as a reason to overwrite one that already names a
    reachable address. No `external_url` means no opinion, and the stored block
    is served untouched.
    """
    base = settings.external_url
    return f"{base.rstrip('/')}/api/v1/pulumi" if base else None


def _runner_service_url(request: Request) -> str | None:
    """The Pulumi service base a RUNNER is talking to, read off its own request.

    Pulumi's secrets manager takes the URL out of the stored state and looks up a
    saved credential for that exact string — it never compares it with the
    backend the CLI is logged in to, and `PULUMI_ACCESS_TOKEN` authenticates the
    backend rather than that lookup. So the block a caller reads must name the
    address that caller is using, or it cannot open its own stack.

    There is no single address that satisfies everyone, which is what made
    `_canonical_pulumi_service_url` insufficient on its own (#1887): a runner
    reaches the API in-cluster and on the `/api/terrapod/v1` alias, deliberately,
    because only the alias is served on both sides of the N-2 skew guarantee; a
    laptop reaches the deployment's external address on the canonical prefix.
    Normalising everyone to `external_url` left the runner unable to open a stack
    it had itself written — the first agent run succeeded, and every one after it
    failed with `could not find access token for …`.

    A runner is the one caller whose request says this reliably. It talks to the
    API **directly**, with no BFF in between, so the request's own scheme, host
    and prefix are exactly the backend it has configured. A person's request has
    been through the BFF and its host is an internal one, which is why they keep
    the declared external address instead.

    Returns None if the path is not one of this router's, so an unexpected shape
    falls back to the declared address rather than inventing a base.
    """
    path = request.url.path
    marker = "/pulumi/api/"
    cut = path.find(marker)
    if cut == -1:
        return None
    return f"{request.url.scheme}://{request.url.netloc}{path[:cut]}/pulumi"


async def _read_deployment(ws: Workspace, db: AsyncSession) -> dict[str, Any] | None:
    """The stack's current deployment, or None when it has never been written."""
    from terrapod.crypto.state import decrypt_state_bytes
    from terrapod.db.models import StateVersion
    from terrapod.storage import get_storage
    from terrapod.storage.keys import state_key

    sv = (
        await db.execute(
            select(StateVersion)
            .where(StateVersion.workspace_id == ws.id)
            .order_by(StateVersion.serial.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if sv is None:
        return None

    storage = get_storage()
    try:
        raw = await storage.get(state_key(str(ws.id), str(sv.id)))
    except Exception:
        return None
    raw = await decrypt_state_bytes(raw)
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


@router.get("/api/stacks/{org}/{project}/{stack}/export")
async def export_stack(
    org: str,
    project: str,
    stack: str,
    request: Request,
    user: AuthenticatedUser = Depends(pulumi_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """`pulumi stack export`, and how the CLI reads state before an update.

    A stack with no state answers `deployment: null` — NOT an empty object. The
    capture found the CLI's snapshot integrity check rejects a synthetic empty
    deployment, so "nothing yet" has to be expressed as null rather than as an
    empty shape that looks tidier.

    The `service` secrets-provider block is served naming this deployment's
    canonical address rather than whatever is stored (#1580) — see
    `with_canonical_service_url` for why the stored one can be unreachable and
    why this is done on the way out instead of in storage.
    """
    from terrapod.services.pulumi_state_service import with_canonical_service_url

    ws = await _authorized_stack(db, user, f"{org}/{project}/{stack}", cap.STATE_READ)
    # The block must name the address THIS caller uses, not one address for
    # everyone (#1887). A runner's own request says what that is; a person's has
    # come through the BFF, so theirs stays the declared external address.
    url = (
        _runner_service_url(request)
        if user.auth_method == "runner_token"
        else _canonical_pulumi_service_url()
    ) or _canonical_pulumi_service_url()
    deployment = with_canonical_service_url(await _read_deployment(ws, db), url)
    return {"version": DEPLOYMENT_VERSION, "deployment": deployment}


@router.post("/api/stacks/{org}/{project}/{stack}/import")
async def import_stack(
    org: str,
    project: str,
    stack: str,
    request: Request,
    user: AuthenticatedUser = Depends(pulumi_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """`pulumi stack import` — writes state wholesale. Body may be gzipped."""
    ws = await _authorized_stack(db, user, f"{org}/{project}/{stack}", cap.STATE_WRITE)
    body = await read_body(request)
    await write_deployment(db, ws, body.get("deployment"), created_by=user.email)
    logger.info("pulumi_state_imported", stack=ws.name, actor=user.email)
    # `stack import` is asynchronous: the CLI takes this id and polls
    # GET .../update/{id} until it reports a terminal status. The id must be
    # non-empty — an empty one makes the poll URL `.../update/`, which matches no
    # route and answers 405, and the CLI reports "waiting for import: [405]".
    #
    # The write above already happened synchronously, so any id works: the poll
    # finds no record and reads that as succeeded, which is the honest answer.
    return {"updateID": str(uuid.uuid4())}


# ── secrets ──────────────────────────────────────────────────────────────────
# The capture's most consequential finding: in `httpstate` mode the CLI delegates
# secret encryption to the backend and calls `encrypt` during an ordinary `up` —
# six times in the captured run, with no secret config set. So this is not an
# optional convenience; standing up the surface means becoming the thing that
# holds the key making stack state readable.
#
# An operator who would rather Terrapod did not hold that key keeps a passphrase
# or KMS provider instead (`pulumi stack init --secrets-provider=...`), in which
# case the CLI encrypts locally and never calls these.
#
# All three require `state:read` (#1550). Decrypt returns secret values, which is
# exactly what reading raw state would reveal, so it costs the same. Encrypt
# reveals nothing, but it is called during `up` and `preview`, and `state:read`
# is held by every preset that can run either — so asking for it refuses nobody
# who needs it while keeping the oracle closed to someone with no grant at all.


@router.post("/api/stacks/{org}/{project}/{stack}/encrypt")
async def encrypt_secret(
    org: str,
    project: str,
    stack: str,
    request: Request,
    user: AuthenticatedUser = Depends(pulumi_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Encrypt one value for a stack — body `{"plaintext": "<base64>"}`.

    Rides Terrapod's existing envelope encryption rather than introducing a
    second scheme: the same DEK, the same rotation story, the same at-rest
    guarantees the rest of the platform already has.

    The value is bytes, not text. The CLI encrypts binary values too, and
    decoding one as UTF-8 made every `pulumi up` open with failed calls and broke
    `change-secrets-provider` (#1573). `seal_bytes` hands the envelope base64, so
    it only ever sees ASCII.
    """
    import base64

    from terrapod.crypto.service import get_encryption
    from terrapod.services.pulumi_state_service import seal_bytes_for_stack

    stack_id = f"{org}/{project}/{stack}"
    await _authorized_stack(db, user, stack_id, cap.STATE_READ)
    body = await read_body(request)
    plaintext = body.get("plaintext")
    if plaintext is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="plaintext is required")

    # The CLI sends and expects base64 on this surface. Sealed BOUND to this
    # stack (GHSA-579q-r46q-9v65): the deployment has one key, so without a
    # binding the decrypt endpoint opens any value for anyone holding
    # `state:read` on any stack at all.
    sealed = seal_bytes_for_stack(get_encryption().encrypt, base64.b64decode(plaintext), stack_id)
    return {"ciphertext": base64.b64encode(sealed.encode("ascii")).decode()}


@router.post("/api/stacks/{org}/{project}/{stack}/decrypt")
async def decrypt_secret(
    org: str,
    project: str,
    stack: str,
    request: Request,
    user: AuthenticatedUser = Depends(pulumi_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Decrypt one value.

    Not exercised by the capture — the captured program had no secret *config* to
    read back — so the shape here follows the CLI's own expectations and is
    covered by the round-trip test rather than by observed traffic.
    """
    import base64

    from terrapod.crypto.service import get_encryption
    from terrapod.services.pulumi_state_service import (
        SecretNotForThisStack,
        open_sealed_for_stack,
    )

    stack_id = f"{org}/{project}/{stack}"
    await _authorized_stack(db, user, stack_id, cap.STATE_READ)
    body = await read_body(request)
    ciphertext = body.get("ciphertext")
    if ciphertext is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="ciphertext is required"
        )
    sealed = base64.b64decode(ciphertext).decode()
    # Bytes back, whatever they are: a binary value is not text (#1573). Bound
    # to this stack, so authorizing `state:read` on the stack in the URL now
    # governs the value in the BODY too -- it did not, and the workspace from
    # that check was never used again (GHSA-579q-r46q-9v65).
    try:
        plaintext = open_sealed_for_stack(get_encryption().decrypt, sealed, stack_id)
    except SecretNotForThisStack as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e)) from e
    return {"plaintext": base64.b64encode(plaintext).decode()}


@router.post("/api/stacks/{org}/{project}/{stack}/batch-decrypt")
async def batch_decrypt(
    org: str,
    project: str,
    stack: str,
    request: Request,
    user: AuthenticatedUser = Depends(pulumi_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Decrypt many at once — the shape `pulumi config` uses on a stack with
    several secrets, so it is one round trip rather than N. Byte-safe, as
    `decrypt` is (#1573)."""
    import base64

    from terrapod.crypto.service import get_encryption
    from terrapod.services.pulumi_state_service import (
        SecretNotForThisStack,
        open_sealed_for_stack,
    )

    stack_id = f"{org}/{project}/{stack}"
    await _authorized_stack(db, user, stack_id, cap.STATE_READ)
    body = await read_body(request)
    decrypt = get_encryption().decrypt
    out: dict[str, str] = {}
    for ciphertext in body.get("ciphertexts") or []:
        sealed = base64.b64decode(ciphertext).decode()
        # Refuses the WHOLE batch rather than skipping the offending value:
        # a partial answer here would be a working oracle that merely takes
        # more calls, and the caller asked for values it has no claim to.
        try:
            out[ciphertext] = base64.b64encode(
                open_sealed_for_stack(decrypt, sealed, stack_id)
            ).decode()
        except SecretNotForThisStack as e:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e)) from e
    return {"plaintexts": out}


# ── the update lifecycle ─────────────────────────────────────────────────────
# An update has an explicit begin and end. `preview`, `update`, `refresh` and
# `destroy` all CREATE one; it is then STARTED through the same
# `POST .../update/{id}`, which must hand back a lease token — without one the
# CLI aborts with "persisted actions require a token".
#
# Leases live in Redis with a TTL, because expiry is the point: a CLI that dies
# mid-update leaves a started-but-never-completed update, and the lease timing
# out is what releases the stack.
#
# An update (not a preview) also holds the workspace lock, as a Terraform CLI
# apply does (#1562), so the rest of Terrapod — the UI, the run dispatcher —
# sees the stack as busy. That lock is a row with no TTL, so a periodic sweep in
# `services/pulumi_update_locks.py` releases it once the lease has lapsed. The
# lease constants, keys and record decoder live there too, shared with the sweep
# and with the trigger that ends an agent run's update the moment its run does
# (#1882) — one decoder, so nothing can disagree about how a record reads.


async def _cli_run_of(db: AsyncSession, record: dict[str, str]) -> Run | None:
    """The run recorded for a CLI-driven update, if this update has one (#1563).

    Absent for a preview, for an agent run (whose run is its own, under
    `run_id`), and for any update begun before this existed — so every caller
    treats None as "nothing to record against" rather than an error.

    A run already in a terminal state is also None: the sweep may have ended it
    when the lease lapsed, and the CLI can still come back afterwards with a
    `complete` for an update Terrapod has already written off. Ending it twice
    would move a finished run, so the first answer stands.
    """
    from terrapod.services import run_service

    raw = record.get("cli_run_id")
    if not raw:
        return None
    try:
        run_uuid = uuid.UUID(raw)
    except (ValueError, TypeError):
        return None
    run = (await db.execute(select(Run).where(Run.id == run_uuid))).scalar_one_or_none()
    if run is None or run.status in run_service.TERMINAL_STATES:
        return None
    return run


async def _end_cli_run(db: AsyncSession, run: Run, update_status: str | None) -> None:
    """End a CLI-driven run with the outcome Pulumi reported (#1563).

    Pulumi posts `{"status": "succeeded" | "failed"}` to `complete`. Anything
    that is not an explicit success is recorded as a failure, so a body Terrapod
    does not recognise errs towards saying so rather than claiming an apply
    worked.
    """
    from terrapod.services import run_service

    if update_status == "succeeded":
        await run_service.transition_run(db, run, "applied")
        return
    await run_service.transition_run(
        db,
        run,
        "errored",
        error_message=f"the update ended with status {update_status or 'unknown'}",
    )


async def _cancel_cli_run(db: AsyncSession, run: Run) -> None:
    """End a CLI-driven run that was cancelled out from under its CLI (#1563).

    Walked through `canceling` because `applying -> canceled` is not a legal
    transition, and resolved here rather than left for the reconciler: the
    reconciler deliberately ignores externally executed runs, so a `canceling`
    one left to it would sit there for ever.
    """
    from terrapod.services import run_service

    await run_service.transition_run(db, run, "canceling")
    await run_service.transition_run(db, run, "canceled")


async def _begin_update(
    ws: Workspace, kind: str, user: AuthenticatedUser, db: AsyncSession
) -> dict[str, Any]:
    """Create an update, refusing if the stack cannot take one now.

    Concurrency on this surface is refuse-to-start: a 409 here ends the CLI
    immediately, printing `message` verbatim. So the message is the whole of the
    user's explanation — it is worth writing for a person rather than a log.

    A preview takes no lock. It writes no state, and locking it made two
    previews of one stack collide (#1562). Everything else takes two:

    - the Redis stack mutex, SET NX, so a second Pulumi update loses atomically;
    - the workspace lock, as a Terraform CLI apply does, so the dispatcher holds
      agent applies back and a manual lock is respected.

    **An agent run takes the mutex and NOT the workspace lock (#1881), and both
    of the refusals below are for local callers only.** Every guard here was
    written when this surface served local CLIs alone, so each one reads an agent
    run as the thing to protect the stack *from*:

    - `take_workspace_lock` refuses while a run on this workspace is applying.
      An agent apply IS that run, so it would refuse itself — every agent-mode
      Pulumi apply would 409 on begin.
    - the VCS refusal exists because a VCS-connected agent workspace's changes
      come from the repository rather than someone's laptop. An agent run is the
      repository's change arriving, so refusing it refuses the only update such a
      workspace is ever supposed to get.

    Nothing is given up by skipping them. `run_service.get_next_run` already
    permits one apply-capable run per workspace, and `confirm_run` already 409s
    on a manual lock, so an agent apply is serialised and lock-respecting before
    it reaches this surface. The workspace lock stays what it is on the Terraform
    path — the CLI/manual lock — rather than becoming something run activity sets.

    Branching on the runner token alone is sufficient, and deliberately so: a
    runner is granted `RUN_APPLY` only on the workspace its own run belongs to
    (`_runner_caps_on`), and `_authorized_stack` has already required it. So by
    the time execution reaches here, a runner caller has been proven to be this
    stack's own apply-capable run.
    """
    from terrapod.redis.client import get_redis_client
    from terrapod.services import run_service

    is_runner = user.auth_method == "runner_token"

    redis = get_redis_client()
    update_id = str(uuid.uuid4())

    if kind != "preview":
        # Terraform's rule for a VCS-connected agent workspace: its changes come
        # from the repository, through Terrapod, not from someone's local CLI.
        # An agent run IS that repository change, so it is not the caller this
        # refuses (see the docstring).
        if not is_runner and ws.execution_mode == "agent" and ws.vcs_connection_id is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "this stack is connected to a VCS repository, so its updates run "
                    "through Terrapod from the repository, not from a local CLI"
                ),
            )

        # SET NX serialises Pulumi updates: the first begin wins, the rest are
        # told why. Same pattern the scheduler uses for its periodic-task mutex.
        # Taken by an agent run too — this is what keeps a local `pulumi up` from
        # starting alongside one.
        acquired = await redis.set(
            _stack_lock_key(str(ws.id)), update_id, nx=True, ex=LEASE_TTL_SECONDS
        )
        if not acquired:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="another update is currently in progress",
            )
        # Not for an agent run: it would refuse itself, since the check is "a run
        # on this workspace is applying" and that run is this one.
        if not is_runner:
            try:
                await take_workspace_lock(db, ws.id, update_id)
            except LockRefused as exc:
                await redis.delete(_stack_lock_key(str(ws.id)))
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT, detail=exc.message
                ) from None

    # A CLI-driven update becomes a run in the workspace's history (#1563), so
    # `pulumi up` from a laptop leaves the same trail an agent apply does:
    # who ran it, when, what came of it, and the state version it produced.
    #
    # **After the lock, necessarily.** `take_workspace_lock` refuses when an
    # apply-capable run on the workspace is already `applying`, so creating the
    # run first would make every update refuse itself.
    #
    # An agent run already has its own run and must not get a second one, so
    # this is the local caller's alone — the same `is_runner` the lock above
    # turns on.
    cli_run = None
    if kind != "preview" and not is_runner:
        try:
            cli_run = await run_service.create_run(
                db,
                workspace=ws,
                message=f"pulumi {kind} (CLI)",
                source=_CLI_RUN_SOURCE,
                plan_only=False,
                is_destroy=kind == "destroy",
                created_by=user.email,
            )
        except run_service.PlanApplyNotEnabled as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from exc
        await run_service.start_external_apply(db, cli_run)
        await db.commit()

    record = {
        "workspace_id": str(ws.id),
        "kind": kind,
        "status": "not-started",
        "actor": user.email,
        # Whether this update took the workspace lock, so the calls that end
        # it release exactly what was taken (#1881). An agent run takes only the
        # mutex (see the docstring), and a release it never took is not merely
        # wasted: `release_workspace_lock` rolls back when the lock is not its
        # own, and a rollback expires every ORM object on the session — so the
        # caller's `ws` then raises `MissingGreenlet` on the next attribute
        # read. Recorded rather than re-derived, because the calls that end an
        # update authenticate by lease and have no user to ask.
        "workspace_lock": "no" if (kind == "preview" or is_runner) else "yes",
    }
    # Whose update this is, when it is an agent run's (#1882). Terrapod learns
    # from the listener that a Job is gone, and can then end that run's update
    # itself instead of waiting up to a poll interval for the sweep to infer it
    # from a lapsed lease. It can only do that if it can tell the run's update
    # apart from a local CLI's on the same stack — releasing someone else's lock
    # would be worse than the delay — so the binding is recorded here, at the one
    # place an update is created, rather than guessed from the lock later.
    #
    # Same `is_runner` the line above uses: one answer to "is this an agent run",
    # so the two fields cannot disagree about what kind of caller wrote them.
    if is_runner and user.run_id:
        record["run_id"] = user.run_id
    # The CLI's run is recorded under a DIFFERENT key, and the difference is
    # load-bearing (#1563). `run_id` means "an agent Job owns this update", and
    # `handle_run_ended` finds an update by it so that a run reaching a terminal
    # state tears its update down (#1882). A CLI update reaches exactly that
    # code path — `complete_update` transitions its run, which is terminal, on a
    # Pulumi workspace, not plan-only — so sharing the key would have the run's
    # own completion end the update that is completing it, releasing a lock and
    # promoting a checkpoint a second time. Under its own name it cannot match.
    if cli_run is not None:
        record["cli_run_id"] = str(cli_run.id)
    await redis.hset(_update_key(update_id), mapping=record)
    await redis.expire(_update_key(update_id), LEASE_TTL_SECONDS)
    logger.info("pulumi_update_begun", stack=ws.name, kind=kind, update_id=update_id)
    return {"updateID": update_id}


async def _require_lease(
    request: Request, update_id: str, db: AsyncSession, stack_id: str
) -> tuple[dict[str, str], Workspace]:
    """Authenticate an in-update call by its lease, bound to the stack it names.

    The second auth scheme, and the reason it needs its own dependency: these
    calls are made with `Authorization: update-token <lease>` rather than the
    user's API token. A test that injects an authenticated client never exercises
    this path, so the scheme would look fine and be wrong.

    Two properties matter as much as the token check itself (#1550):

    - **Order.** The lease is checked BEFORE the stack is looked up. These calls
      carry no user, so answering 404 for a missing stack but 401 for a bad lease
      on an existing one would let anyone, unauthenticated, test which stacks
      exist. With the lease first, every bad-lease request gets the same 401.
    - **Binding.** A lease authorizes one update on one stack. It is refused when
      the stack in the URL is not the one the update was begun on, so a lease
      obtained for a stack the caller may write cannot be pointed at one they may
      not. The lookup and the comparison live here, in one function, so no route
      can do the first without the second.
    """
    from terrapod.redis.client import get_redis_client

    header = request.headers.get("authorization", "")
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "update-token" or not value:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="This endpoint requires an update-token lease",
        )

    record = decode_record(await get_redis_client().hgetall(_update_key(update_id)))
    if not record:
        # Expired or never existed — the same answer either way, because a lease
        # that has timed out is exactly as invalid as one that was invented.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Unknown or expired update"
        )
    if record.get("lease") != value:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid lease token")

    ws = await _find_stack(db, stack_id)
    if record.get("workspace_id") != str(ws.id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This lease was issued for a different stack",
        )
    return record, ws


@router.post("/api/stacks/{org}/{project}/{stack}/preview")
async def begin_preview(
    org: str,
    project: str,
    stack: str,
    user: AuthenticatedUser = Depends(pulumi_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """A preview IS an update — same creation, same start path, same lease."""
    ws = await _authorized_stack(db, user, f"{org}/{project}/{stack}", _KIND_CAPABILITY["preview"])
    return await _begin_update(ws, "preview", user, db)


@router.post("/api/stacks/{org}/{project}/{stack}/update")
async def begin_up(
    org: str,
    project: str,
    stack: str,
    user: AuthenticatedUser = Depends(pulumi_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    ws = await _authorized_stack(db, user, f"{org}/{project}/{stack}", _KIND_CAPABILITY["update"])
    return await _begin_update(ws, "update", user, db)


@router.post("/api/stacks/{org}/{project}/{stack}/refresh")
async def begin_refresh(
    org: str,
    project: str,
    stack: str,
    user: AuthenticatedUser = Depends(pulumi_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    ws = await _authorized_stack(db, user, f"{org}/{project}/{stack}", _KIND_CAPABILITY["refresh"])
    return await _begin_update(ws, "refresh", user, db)


@router.post("/api/stacks/{org}/{project}/{stack}/destroy")
async def begin_destroy(
    org: str,
    project: str,
    stack: str,
    user: AuthenticatedUser = Depends(pulumi_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    ws = await _authorized_stack(db, user, f"{org}/{project}/{stack}", _KIND_CAPABILITY["destroy"])
    return await _begin_update(ws, "destroy", user, db)


@router.post("/api/stacks/{org}/{project}/{stack}/update/{update_id}")
async def start_update(
    org: str,
    project: str,
    stack: str,
    update_id: str,
    user: AuthenticatedUser = Depends(pulumi_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Start a created update, and hand back the lease.

    The token is not optional decoration: without it the CLI aborts with
    `fatal: An assertion has failed: persisted actions require a token` before
    doing any work. That failure mode is why this is asserted in its own test.

    Starting costs what beginning cost — the capability the update's kind
    requires, looked up from the record rather than trusted from the URL — and
    the update must belong to the stack addressed (#1550). Otherwise the lease,
    which is what authorizes everything after this, could be minted for a stack
    other than the one the update was begun on.
    """
    from terrapod.redis.client import get_redis_client

    redis = get_redis_client()
    record = decode_record(await redis.hgetall(_update_key(update_id)))
    required = _KIND_CAPABILITY.get(record.get("kind", "")) if record else None
    if required is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown update")
    ws = await _authorized_stack(db, user, f"{org}/{project}/{stack}", required)
    if record.get("workspace_id") != str(ws.id):
        # Same answer as an update that does not exist: from this stack's point
        # of view, it doesn't.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown update")

    lease = str(uuid.uuid4())
    await redis.hset(_update_key(update_id), mapping={"lease": lease, "status": "running"})
    await redis.expire(_update_key(update_id), LEASE_TTL_SECONDS)
    return {"token": lease}


@router.get("/api/stacks/{org}/{project}/{stack}/update/{update_id}")
async def get_update_status(
    org: str,
    project: str,
    stack: str,
    update_id: str,
    user: AuthenticatedUser = Depends(pulumi_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Poll an update. `stack import` waits on this."""
    from terrapod.redis.client import get_redis_client

    ws = await _authorized_stack(db, user, f"{org}/{project}/{stack}", cap.RUN_READ)
    record = decode_record(await get_redis_client().hgetall(_update_key(update_id)))
    if not record:
        # A completed update's record is gone, and the CLI reads "succeeded" as
        # done rather than erroring — which is the right answer for anything it
        # is still polling after the fact.
        return {"status": "succeeded"}
    if record.get("workspace_id") != str(ws.id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown update")
    return {"status": record.get("status") or "running"}


@router.patch("/api/stacks/{org}/{project}/{stack}/update/{update_id}/checkpoint")
async def write_checkpoint(
    org: str,
    project: str,
    stack: str,
    update_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Write state mid-update. Lease-authenticated, and gzipped.

    A preview's lease may not write state (#1550). A preview never persists a
    checkpoint — on a live stack, previews leave no state version behind and
    every one that exists was written by an update — so refusing costs nothing.
    Accepting would let `run:plan`, the capability that begins a preview, buy a
    `state:write` its holder was never granted.

    The checkpoint is held against the update, replacing the one before it,
    and becomes a state version only when the update ends (#1564). One
    version per update, not one per checkpoint.
    """
    record, ws = await _require_lease(request, update_id, db, f"{org}/{project}/{stack}")
    if record.get("kind") == "preview":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="A preview does not write state; this lease cannot checkpoint",
        )
    body = await read_body(request)
    await hold_checkpoint(
        ws.id, update_id, body.get("deployment"), created_by=record.get("actor") or None
    )
    return {}


@router.post("/api/stacks/{org}/{project}/{stack}/update/{update_id}/events/batch")
async def post_events(
    org: str,
    project: str,
    stack: str,
    update_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Engine events. Lease-authenticated, gzipped, and accepted-and-dropped.

    The CLI pushes what it already did; nothing downstream consumes these yet, so
    they are acknowledged rather than stored. Refusing them would fail the run
    for no gain, and storing them without a reader would be storage nobody asked
    for — worth revisiting when there is a run view to feed.
    """
    await _require_lease(request, update_id, db, f"{org}/{project}/{stack}")
    await read_body(request)
    return {}


@router.post("/api/stacks/{org}/{project}/{stack}/update/{update_id}/complete")
async def complete_update(
    org: str,
    project: str,
    stack: str,
    update_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """End the update, store what it wrote, and release the stack.

    The last checkpoint becomes the update's one state version whatever status
    it ended with: a failed update's partial state is the only record of what
    it created (#1564). That happens before the lease is dropped, so if it
    fails the update is still findable, and the sweep promotes it once the
    lease lapses.

    **Nothing fallible happens after the update record is deleted** (#1885).
    Deleting it is what invalidates the lease, so it is the one step that turns
    any later failure into `401 Unknown or expired update` on the CLI's retry —
    a message that names neither what broke nor where, and is false besides.
    Keeping it last costs nothing: the sweep collects an update abandoned this
    way once its lease lapses, exactly as it collects one whose CLI died.
    """
    from terrapod.redis.client import get_redis_client

    record, ws = await _require_lease(request, update_id, db, f"{org}/{project}/{stack}")
    body = await read_body(request)
    # Read before anything commits or rolls back. `release_workspace_lock` rolls
    # back when the lock is not this update's, and a rollback expires every ORM
    # object on the session — so a later `ws.name` would try to refresh it and
    # raise `MissingGreenlet`. Holding the two values makes the rest of this
    # function independent of the session's state.
    ws_id, ws_name = ws.id, ws.name
    cli_run = await _cli_run_of(db, record)
    if record.get("kind") != "preview":
        # The version carries the run that produced it, so the run page can link
        # to the state it wrote (#1563).
        await promote_checkpoint(db, ws, update_id, run_id=cli_run.id if cli_run else None)

    redis = get_redis_client()
    # Release only if this update still holds it: a lease that expired may have
    # been replaced by a newer update, and deleting that one's lock would let a
    # third start alongside it.
    if text_of(await redis.get(_stack_lock_key(str(ws_id)))) == update_id:
        await redis.delete(_stack_lock_key(str(ws_id)))
    # Only what this update actually took (#1881): an agent run holds the mutex
    # and not the workspace lock.
    if record.get("workspace_lock") == "yes":
        await release_workspace_lock(db, ws_id, update_id)
    # The record dies LAST, and that ordering is the whole of #1885. Every line
    # above can fail, and while the record stands a failure is reportable: the
    # 500 names it, and the CLI's retry re-authenticates and is told the same
    # thing again. Delete it first — as this once did — and the retry finds no
    # record, so `_require_lease` answers `401 Unknown or expired update`. That
    # is unhelpful and also untrue, the lease having been valid when the call
    # arrived; and because it is the last thing the CLI prints, the real error
    # survives only in the API log. It masked three separate bugs during #1881.
    #
    # The CLI's own run ends with the update too (#1563), and for the same
    # reason sits above the delete rather than below it. Pulumi reports the
    # outcome in the body it posts here, so the run says what actually happened
    # rather than assuming success: a failed `pulumi up` leaves an `errored` run
    # whose checkpoint was still promoted, the same bargain #1564 struck for
    # state — a failed update's partial work is real, and is recorded.
    if cli_run is not None:
        await _end_cli_run(db, cli_run, body.get("status"))
    await redis.delete(_update_key(update_id))

    logger.info(
        "pulumi_update_completed",
        stack=ws_name,
        update_id=update_id,
        status=body.get("status"),
        kind=record.get("kind"),
    )
    return {}


@router.post("/api/stacks/{org}/{project}/{stack}/update/{update_id}/renew_lease")
async def renew_lease(
    org: str,
    project: str,
    stack: str,
    update_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Extend a lease, and hand it back.

    #1571 captured the call: `{"token": "", "duration": 300}`, part-way through
    an update of a few minutes. The CLI adopts the token in the response for
    every call after it, so answering `{}` — as this once did — made every one of
    them a 401, the update died, and its lock was held until the lease ran out.

    Both the update record and the stack mutex are extended, to at least the
    lease's own length, so a renewed update keeps the stack for as long as it
    keeps renewing.
    """
    from terrapod.redis.client import get_redis_client

    record, ws = await _require_lease(request, update_id, db, f"{org}/{project}/{stack}")
    body = await read_body(request)
    try:
        duration = int(body.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0
    ttl = max(LEASE_TTL_SECONDS, duration)

    redis = get_redis_client()
    await redis.expire(_update_key(update_id), ttl)
    if text_of(await redis.get(_stack_lock_key(str(ws.id)))) == update_id:
        await redis.expire(_stack_lock_key(str(ws.id)), ttl)
    return {"token": record.get("lease", "")}


@router.post("/api/stacks/{org}/{project}/{stack}/update/{update_id}/cancel")
async def cancel_update(
    org: str,
    project: str,
    stack: str,
    update_id: str,
    user: AuthenticatedUser = Depends(pulumi_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """`pulumi cancel` — end an update from outside it, and release the stack.

    The CLI finds the update from `activeUpdate` on the stack and posts here with
    an empty body (#1571). It carries the user's token, not the lease: the
    person cancelling is usually not the one whose update it is. Cancelling
    costs what beginning cost, read from the update rather than trusted from
    the URL, as starting one does.

    Deleting the record invalidates the lease, so the running CLI's next call is
    a 401 and it stops. Whatever it had checkpointed is kept, as a failed
    update's is (#1564).

    **The delete stays first here, unlike `complete_update` (#1885).** There it
    moved last so a late failure could not be reported as an expired lease; the
    same move would be wrong here, for two reasons. The update is still running,
    and `checkpoint` authenticates through `_require_lease` — so the record is
    the only thing stopping it writing another checkpoint, and one written after
    `promote_checkpoint` had already run would be staged against an update
    nothing will ever promote, which is lost state rather than a bad message. A
    failure after the delete is also not a dead end: the sweep finds the stack
    by its `pulumi-update:` lock with no record behind it, promotes, and lets
    go. Cancel is a person's own command rather than a loop, so that person sees
    the real 500 on the call they made — the masking `complete_update` suffered
    needs a retrying caller, and there isn't one.
    """
    from terrapod.redis.client import get_redis_client

    redis = get_redis_client()
    record = decode_record(await redis.hgetall(_update_key(update_id)))
    required = _KIND_CAPABILITY.get(record.get("kind", "")) if record else None
    if required is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown update")
    ws = await _authorized_stack(db, user, f"{org}/{project}/{stack}", required)
    if record.get("workspace_id") != str(ws.id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown update")

    # Held before anything commits or rolls back, for the reason given in
    # `complete_update`: a rollback inside the release expires every ORM object
    # on the session, and a later `ws.name` would then raise `MissingGreenlet`.
    ws_id, ws_name = ws.id, ws.name
    cli_run = await _cli_run_of(db, record)
    await redis.delete(_update_key(update_id))
    if record.get("kind") != "preview":
        await promote_checkpoint(db, ws, update_id, run_id=cli_run.id if cli_run else None)
    if text_of(await redis.get(_stack_lock_key(str(ws_id)))) == update_id:
        await redis.delete(_stack_lock_key(str(ws_id)))
    # Only what this update actually took (#1881).
    if record.get("workspace_lock") == "yes":
        await release_workspace_lock(db, ws_id, update_id)
    # The run the cancelled update was recorded as (#1563). Cancelled, not
    # errored: someone chose to stop this, which is not the same as it failing.
    if cli_run is not None:
        await _cancel_cli_run(db, cli_run)
    logger.info(
        "pulumi_update_cancelled",
        stack=ws_name,
        update_id=update_id,
        kind=record.get("kind"),
        actor=user.email,
    )
    return {}
