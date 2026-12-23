"""Workspace autodiscovery — Atlantis-style.

When a VCS poll detects changes to terraform files in a monorepo and
none of the existing workspaces' `trigger_prefixes` claim the path,
this service consults `AutodiscoveryRule` rows for the connection. A
rule whose `pattern` matches the file (and whose `ignore_patterns`
don't) auto-creates a workspace pointed at the file's directory.

The auto-created workspace inherits the rule's template fields:
execution mode, agent pool, terraform version, resources, labels,
owner. It carries `autodiscovery_rule_id` so subsequent poll cycles
recognise it and don't recreate.

Pattern syntax (gitignore-style):
- `*`  matches any sequence within a single path segment
- `**` matches any number of path segments (including zero)
- `?`  matches one character
- Patterns are matched against the *full file path* (e.g.
  `accounts/alpha/network/main.tf`).

Only terraform files (`*.tf`, `*.tfvars`) trigger autodiscovery —
README and other non-terraform changes are filtered out before rule
evaluation.

See terrapod #283.
"""

from __future__ import annotations

import re
import uuid
from functools import lru_cache
from pathlib import PurePosixPath
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.db.models import (
    AutodiscoveryRule,
    ExecutionHook,
    ExecutionHookWorkspace,
    NotificationConfiguration,
    RunTask,
    Workspace,
    now_utc,
)
from terrapod.logging_config import get_logger
from terrapod.services import pool_set, workspace_settings
from terrapod.services.label_validation import sanitize_labels

logger = get_logger(__name__)


# ── Pattern matching ─────────────────────────────────────────────────────

# File extensions that count as terraform configuration. Matches
# Atlantis's default `when_modified: ["*.tf*"]` semantics.
_TF_EXTENSIONS = (".tf", ".tfvars", ".tf.json", ".tfvars.json", ".hcl")

#: A Pulumi project is declared by this file; the stacks beside it are
#: `Pulumi.<stack>.yaml` (#1570). Both spellings, because Pulumi accepts
#: either and a repository may use whichever.
_PULUMI_PROJECT_FILES = ("Pulumi.yaml", "Pulumi.yml")
_PULUMI_STACK_RE = re.compile(r"^Pulumi\.(?P<stack>[^.]+)\.ya?ml$")


@lru_cache(maxsize=512)
def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Translate a gitignore-style glob to a compiled regex.

    Cached: a module autodiscovery walk tests the same handful of patterns
    against every path in the tree, and an uncached translate-and-compile per
    path is tens of thousands of compiles for one poll of one large repository.

    Semantics:
    - `**`  → match any number of path segments (including zero), with
              optional trailing slash
    - `*`   → match anything within a single path segment (no `/`)
    - `?`   → match a single non-`/` character
    - everything else is treated literally (re.escape)
    """
    # Walk the pattern and emit regex pieces. Two-pass to handle the
    # double-star token before single-star.
    out: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*" and i + 1 < n and pattern[i + 1] == "*":
            # `**` — match zero or more path segments.
            # Consume an optional `/` immediately after.
            i += 2
            if i < n and pattern[i] == "/":
                # `**/` — match zero or more segments with trailing slash
                out.append(r"(?:.*/)?")
                i += 1
            else:
                # bare `**` — match anything, including across segments
                out.append(r".*")
        elif ch == "*":
            # Single segment wildcard.
            out.append(r"[^/]*")
            i += 1
        elif ch == "?":
            out.append(r"[^/]")
            i += 1
        elif ch == "[":
            # Character class — find the closing bracket and copy the
            # contents through. gitignore also allows negation via `!`.
            j = pattern.find("]", i + 1)
            if j == -1:
                # Unclosed — escape literally.
                out.append(re.escape(ch))
                i += 1
            else:
                cls = pattern[i + 1 : j]
                if cls.startswith("!"):
                    cls = "^" + cls[1:]
                out.append(f"[{cls}]")
                i = j + 1
        else:
            out.append(re.escape(ch))
            i += 1
    return re.compile(r"\A" + "".join(out) + r"\Z")


def _match_glob(path: str, pattern: str) -> bool:
    """Return True if `path` matches the glob `pattern`."""
    return bool(_glob_to_regex(pattern).match(path))


def _is_terraform_file(path: str) -> bool:
    """True if the path looks like a terraform configuration file."""
    return any(path.endswith(ext) for ext in _TF_EXTENSIONS)


def pulumi_stack_of(path: str) -> str | None:
    """The stack a `Pulumi.<stack>.yaml` path names, or None.

    `Pulumi.yaml` itself declares the PROJECT and names no stack, so it
    returns None -- a project with no stack file has nothing to create a
    workspace for, since a Terrapod workspace is one unit of state and a
    Pulumi stack is that unit.
    """
    name = PurePosixPath(path).name
    if name in _PULUMI_PROJECT_FILES:
        return None
    m = _PULUMI_STACK_RE.match(name)
    return m.group("stack") if m else None


def _is_pulumi_file(path: str) -> bool:
    """True if the path is a Pulumi stack file this rule could act on."""
    return pulumi_stack_of(path) is not None


def _claims_file(engine: str, path: str) -> bool:
    """Whether a rule for `engine` looks at this file at all (#1570).

    A rule is pinned to one engine and **ignores every other engine's files**,
    which is what removes the tie-break: a directory holding both a
    `Pulumi.yaml` and `.tf` files is claimed by whichever rule is looking for
    it, and a rule never has to decide what it is looking at.

    An unrecognised engine claims nothing, rather than falling back to
    Terraform. Silently discovering the wrong engine's files would create
    workspaces that cannot run.
    """
    if engine == "pulumi":
        return _is_pulumi_file(path)
    if engine in ("terraform", "tofu", "opentofu", ""):
        return _is_terraform_file(path)
    return False


def _is_ignored(path: str, ignore_patterns: list[str]) -> bool:
    """True if any ignore pattern matches the path."""
    return any(_match_glob(path, p) for p in ignore_patterns)


def rule_claims_path(rule: AutodiscoveryRule, path: str) -> bool:
    """Decide whether `rule` would auto-create a workspace for `path`.

    Pure-logic; no I/O. Three checks: the file belongs to the rule's
    engine (#1570), matches the rule's pattern, and is not ignored.
    """
    if not _claims_file(getattr(rule, "engine", "") or "terraform", path):
        return False
    if _is_ignored(path, rule.ignore_patterns or []):
        return False
    return _match_glob(path, rule.pattern)


# ── Workspace derivation ─────────────────────────────────────────────────


def derive_root_directory(file_path: str) -> str:
    """Compute the workspace's `working_directory` from a matched file.

    By Atlantis's convention the root is the directory containing the
    terraform file. We just return the dirname.

    >>> derive_root_directory("accounts/alpha/network/main.tf")
    'accounts/alpha/network'
    >>> derive_root_directory("main.tf")
    ''
    """
    parent = PurePosixPath(file_path).parent
    return "" if str(parent) == "." else str(parent)


# Workspaces are 1..90 chars; legal set is letters/digits/`-`/`_`.
# We map disallowed chars to `-` and trim to fit.
_NAME_SANITISE_RE = re.compile(r"[^A-Za-z0-9_-]+")


def candidate_of(rule: AutodiscoveryRule, path: str) -> tuple[str, str | None]:
    """The (directory, stack) unit this path belongs to, for `rule` (#1570).

    One place, because the preview and the create loop MUST agree: a preview
    that groups by directory while creation groups by (directory, stack) would
    show one workspace and make several.

    `stack` is None for Terraform, where the directory is the whole unit.
    """
    root = derive_root_directory(path)
    if (getattr(rule, "engine", "") or "terraform") == "pulumi":
        return root, pulumi_stack_of(path)
    return root, None


def derive_pulumi_workspace_name(root_directory: str, stack: str) -> str:
    """`project::stack` for a discovered Pulumi stack (#1570).

    **The project is the directory name, not the `name:` inside `Pulumi.yaml`.**
    That is a deliberate constraint, not an oversight: everything in this module
    is pure path logic with no I/O (`rule_claims_path` is called for every path
    in a PR diff), and reading the project name would mean fetching and parsing
    a file from the VCS inside the matching loop. The directory is also what
    `derive_root_directory` already uses as the unit of work, so the two agree.

    The consequence to know: a `Pulumi.yaml` whose `name:` differs from its
    directory produces a workspace named after the directory. The stack half is
    always exact -- it comes from the filename.

    The `::` separator is the form the rest of Terrapod already uses for a
    Pulumi workspace (`_run_pulumi_phase` splits it back into project and stack
    with `ws.name.partition("::")`), so a discovered workspace is indistinguishable
    from a hand-created one.
    """
    project = PurePosixPath(root_directory).name if root_directory else ""
    project = _NAME_SANITISE_RE.sub("-", project).strip("-")
    stack = _NAME_SANITISE_RE.sub("-", stack).strip("-")
    if not project:
        # A stack file at the repository root has no directory to name the
        # project after. The stack alone is still a valid unit of state.
        return stack[:90]
    return f"{project}::{stack}"[:90]


def derive_workspace_name(rule: AutodiscoveryRule, root_directory: str) -> str:
    """Derive a workspace name from the rule + root directory.

    Default behaviour (no `name_template` set): replace each `/` in the
    root_directory with `-` and sanitise. e.g.
        accounts/alpha/network → accounts-alpha-network

    If `name_template` is set, it can contain `{path}` (dashed root_dir)
    or `{root}` (the root_dir as-is). Useful when a single rule wants
    a prefix:
        name_template = "ws-{path}"
        accounts/alpha/network → ws-accounts-alpha-network
    """
    dashed = root_directory.replace("/", "-") or rule.name
    if rule.name_template:
        candidate = rule.name_template.format(path=dashed, root=root_directory)
    else:
        candidate = dashed

    # Sanitise + truncate to the workspaces.name 90-char column limit.
    candidate = _NAME_SANITISE_RE.sub("-", candidate).strip("-")
    return candidate[:90] or rule.name[:90]


# ── Find-or-autocreate ───────────────────────────────────────────────────


async def find_or_autocreate_workspace(
    db: AsyncSession,
    rule: AutodiscoveryRule,
    root_directory: str,
    baseline_sha: str | None = None,
    pr_number: int | None = None,
    stack: str | None = None,
) -> tuple[Workspace, bool]:
    """Look up the workspace this rule + directory should map to, or
    create it if it doesn't exist.

    Returns `(workspace, created)`.

    `baseline_sha` seeds the new workspace's `vcs_last_commit_sha`
    (#313). Autodiscovery is driven by *open PRs* — the directory
    exists on the PR branch but not yet on the tracked branch. Without
    a baseline, the next branch poll sees `vcs_last_commit_sha = NULL`,
    treats the tracked-branch HEAD as "new", and fires a full
    plan+apply for a directory that doesn't exist there yet — which
    errors, racing the legitimate plan-only PR run. Seeding the current
    tracked-branch HEAD baselines the branch path so the first real run
    fires when the branch actually advances (the PR merge), and also
    arms the subdirectory-change filter (skipped while `old_sha` is
    None).

    Idempotent — concurrent autodiscovery on the same rule + path
    will not create duplicates. We commit the new workspace
    immediately so subsequent poller passes within the same poll
    cycle see it.
    """
    # Lookup #1: any workspace already claiming the (connection, repo,
    # working_directory) tuple? If so we reuse it regardless of how it
    # was created (rule, manual, etc.) — autodiscovery never replaces
    # an explicit workspace.
    #
    # The stack is part of that tuple, not an afterthought (#1570). A Pulumi
    # directory normally holds several stacks, so filtering on the directory
    # alone would match every sibling stack at once and `scalar_one_or_none`
    # would RAISE rather than reuse. `stack IS NULL` is the Terraform case and
    # every workspace that predates the column.
    stack_filter = Workspace.stack.is_(None) if stack is None else Workspace.stack == stack
    existing = await db.execute(
        select(Workspace).where(
            Workspace.vcs_connection_id == rule.vcs_connection_id,
            Workspace.vcs_repo_url == rule.repo_url,
            Workspace.working_directory == root_directory,
            stack_filter,
        )
    )
    ws = existing.scalar_one_or_none()
    if ws is not None:
        return ws, False

    name = (
        derive_pulumi_workspace_name(root_directory, stack)
        if stack is not None
        else derive_workspace_name(rule, root_directory)
    )

    # Lookup #2: the derived name might collide with an unrelated
    # workspace (different repo or working_directory) — refuse and let
    # the operator pick a more specific `name_template`. We log and
    # skip rather than mangle the name silently.
    name_clash = await db.execute(select(Workspace).where(Workspace.name == name))
    if name_clash.scalar_one_or_none() is not None:
        logger.warning(
            "Autodiscovery name collision — skipping",
            rule_id=str(rule.id),
            rule_name=rule.name,
            derived_name=name,
            working_directory=root_directory,
        )
        raise AutodiscoveryNameCollision(name)

    # Defensive reserved-key guard (#316). Rule create/update rejects
    # reserved label keys at the source, but a rule that predates that
    # guard may still carry one — copying it verbatim would create a
    # workspace that's uneditable via PATCH. Strip-and-log rather than
    # raise, so a legacy rule doesn't break the autodiscovery poll cycle.
    safe_labels, dropped = sanitize_labels(rule.labels)
    if dropped:
        logger.warning(
            "Autodiscovery dropped reserved/invalid label keys from rule",
            rule_id=str(rule.id),
            rule_name=rule.name,
            dropped_keys=dropped,
            working_directory=root_directory,
        )

    # The rule was valid when saved; its location may have left the config since.
    try:
        storage_location = workspace_settings.stored_storage_location(rule.storage_location)
    except ValueError as exc:
        logger.warning(
            "Autodiscovery rule names a storage location that is not configured — skipping",
            rule_id=str(rule.id),
            rule_name=rule.name,
            storage_location=rule.storage_location,
            working_directory=root_directory,
        )
        raise AutodiscoveryUnusableLocation(str(exc)) from exc

    ws = Workspace(
        id=uuid.uuid4(),  # generate_uuid7 default also fine; explicit for log clarity
        name=name,
        # The engine the rule discovers is the engine the workspace runs. A
        # rule that finds `Pulumi.<stack>.yaml` and then created a Terraform
        # workspace would produce something that cannot run what was found.
        engine=getattr(rule, "engine", "") or "terraform",
        # NULL for Terraform, so the (connection, repo, directory, stack)
        # lookup above keeps matching exactly one workspace per directory.
        stack=stack,
        # Pulumi's own setting (#1813). A Terraform rule cannot set it -- the
        # API refuses -- so the default carries through untouched there.
        pulumi_bind_plan=getattr(rule, "pulumi_bind_plan", False),
        execution_mode=rule.execution_mode,
        execution_backend=rule.execution_backend,
        engine_version=rule.engine_version,
        oidc_audiences=dict(rule.oidc_audiences or {}),
        resource_cpu=rule.resource_cpu,
        parallelism=rule.parallelism,
        configure_parallelism=rule.configure_parallelism,
        storage_location=storage_location,
        ansible_version=rule.ansible_version,
        ansible_execution_environment=rule.ansible_execution_environment,
        ansible_collections=list(rule.ansible_collections or []),
        # Host-key verification, templated like the rest of the ansible cluster
        # (#2318). It defaults TRUE on the rule, so a rule written before this
        # materialises a workspace that verifies -- which is the direction a
        # default must fail in, since relaxing it is what needs a decision.
        ssh_host_key_policy=rule.ssh_host_key_policy,
        # Which operations the materialised workspace has, and the roots each
        # one uses (#1966, #1929). `configure_enabled` defaults FALSE on the
        # rule, so every rule that existed before this goes on producing
        # plan/apply workspaces.
        plan_apply_enabled=rule.plan_apply_enabled,
        configure_enabled=rule.configure_enabled,
        # And the Helm pair (#2939). `getattr` with a FALSE default, so a rule
        # row that predates the column materialises exactly what it did before
        # rather than raising -- the same reading its two siblings take.
        helm_enabled=getattr(rule, "helm_enabled", False),
        # Templated like every other run setting (#2479). Validated on the RULE,
        # so a materialised workspace cannot carry a preference its own
        # operations do not support.
        default_run_kind=rule.default_run_kind,
        auto_configure_enabled=rule.auto_configure_enabled,
        configure_all_hosts=rule.configure_all_hosts,
        dynamic_inventory_enabled=rule.dynamic_inventory_enabled,
        inventory_scripts_enabled=rule.inventory_scripts_enabled,
        configure_after_apply=rule.configure_after_apply,
        config_directory=rule.config_directory,
        inventory_paths=list(rule.inventory_paths or []),
        default_playbook=rule.default_playbook,
        playbooks=list(rule.playbooks or []),
        default_limit=rule.default_limit,
        hard_limit=rule.hard_limit,
        resource_memory=rule.resource_memory,
        # Templated like the orchestrator's pair (#2154); `""` materialises a
        # workspace that inherits the deployment default, which is what a rule
        # wants unless the operator sized it deliberately.
        ee_resource_cpu=rule.ee_resource_cpu,
        ee_resource_memory=rule.ee_resource_memory,
        # The whole of the setting (#1274, #2503). It used to carry a boolean
        # beside this, and carrying only the boolean would have turned a
        # `create_update` rule into `always` on every workspace it
        # materialises — which is one column fewer to get wrong now.
        auto_apply_mode=getattr(rule, "auto_apply_mode", "never"),
        working_directory=root_directory,
        labels=safe_labels,
        owner_email=rule.owner_email or "",
        var_files=list(rule.var_files or []),
        # Security scanning and the AI plan summary (#1763). `getattr` with the
        # column default, like `auto_apply_mode` above: a rule row loaded from
        # a database that predates the migration has no attribute to read, and
        # the poll cycle must not break on one.
        security_scan_enforcement=getattr(rule, "security_scan_enforcement", "advisory"),
        security_scan_engine=getattr(rule, "security_scan_engine", "checkov"),
        security_scan_severity_threshold=getattr(rule, "security_scan_severity_threshold", "high"),
        security_scan_skip_rules=list(getattr(rule, "security_scan_skip_rules", None) or []),
        ai_summary_mode=getattr(rule, "ai_summary_mode", "default"),
        ai_policy_mode=getattr(rule, "ai_policy_mode", "default"),
        ai_summary_context=getattr(rule, "ai_summary_context", ""),
        # The rest of the templated settings (#1763), same `getattr` guard: a
        # rule row from a database that predates the migration has no attribute
        # to read, and the poll cycle must not break on one.
        terragrunt_enabled=getattr(rule, "terragrunt_enabled", False),
        terragrunt_version=getattr(rule, "terragrunt_version", "1.0"),
        vcs_workflow=getattr(rule, "vcs_workflow", "merge_then_apply"),
        auto_merge=getattr(rule, "auto_merge", False),
        auto_merge_strategy=getattr(rule, "auto_merge_strategy", "merge"),
        drift_detection_enabled=getattr(rule, "drift_detection_enabled", True),
        drift_detection_interval_seconds=getattr(rule, "drift_detection_interval_seconds", 86400),
        drift_ignore_rules=list(getattr(rule, "drift_ignore_rules", None) or []),
        scheduled_configure_enabled=getattr(rule, "scheduled_configure_enabled", False),
        scheduled_configure_cron=getattr(rule, "scheduled_configure_cron", ""),
        scheduled_configure_timezone=getattr(rule, "scheduled_configure_timezone", "UTC"),
        # Stamped when the rule templates a schedule ON, for the same reason the
        # workspace PATCH stamps it: otherwise the next occurrence is computed
        # from a `created_at` in the past and every materialised workspace
        # configures itself the moment it is discovered.
        scheduled_configure_last_at=(
            now_utc() if getattr(rule, "scheduled_configure_enabled", False) else None
        ),
        plan_expiry_seconds=getattr(rule, "plan_expiry_seconds", None),
        slack_channel=getattr(rule, "slack_channel", ""),
        slack_triggers=getattr(rule, "slack_triggers", None),
        slack_enabled=getattr(rule, "slack_enabled", True),
        debug_mode=getattr(rule, "debug_mode", False),
        allow_fork_pr_plans=getattr(rule, "allow_fork_pr_plans", False),
        vcs_connection_id=rule.vcs_connection_id,
        vcs_repo_url=rule.repo_url,
        vcs_branch=rule.branch,
        # Baseline against the tracked-branch HEAD so the branch poll
        # doesn't fire a premature plan+apply before the PR merges (#313).
        vcs_last_commit_sha=baseline_sha or None,
        autodiscovery_rule_id=rule.id,
        # PR provenance (#314) — lets the poller reconcile this workspace
        # if its origin PR is later closed unmerged / no longer matches.
        autodiscovery_pr_number=pr_number,
        # trigger_prefixes scoped tightly to the discovered directory so
        # the regular VCS poller treats this workspace as a normal
        # working_directory-targeted one from now on.
        trigger_prefixes=[root_directory] if root_directory else [],
    )
    # The rule's pool template seeds the workspace's pool set (#1087).
    if rule.agent_pool_id:
        pool_set.set_workspace_pools(ws, [rule.agent_pool_id])
    db.add(ws)
    try:
        await db.flush()
    except IntegrityError as exc:
        # Race: another poll cycle / replica autocreated the same
        # workspace between our lookup and flush. Roll back and
        # return the now-existing row.
        await db.rollback()
        existing = await db.execute(
            select(Workspace).where(
                Workspace.vcs_connection_id == rule.vcs_connection_id,
                Workspace.vcs_repo_url == rule.repo_url,
                Workspace.working_directory == root_directory,
            )
        )
        ws = existing.scalar_one_or_none()
        if ws is not None:
            return ws, False
        # Different integrity violation we don't expect — surface it.
        raise exc

    # #318: materialise the rule's run-task / notification templates onto
    # the new workspace, so it's fully configured at creation (same spec
    # shape the bulk-update endpoint applies to existing workspaces).
    for spec in rule.run_task_templates or []:
        db.add(RunTask(workspace_id=ws.id, **spec))
    for spec in rule.notification_templates or []:
        db.add(NotificationConfiguration(workspace_id=ws.id, **spec))

    # #672: associate the rule's execution-hook templates with the new
    # workspace. Non-interactive path — skip (log) any hook that no longer
    # exists rather than aborting the poll cycle.
    for hook_id_str in rule.execution_hook_templates or []:
        try:
            hook_uuid = uuid.UUID(str(hook_id_str).removeprefix("hook-"))
        except ValueError:
            logger.warning("autodiscovery: skipping invalid hook id", hook_id=hook_id_str)
            continue
        hook = await db.get(ExecutionHook, hook_uuid)
        if hook is None:
            logger.warning("autodiscovery: skipping missing hook", hook_id=hook_id_str)
            continue
        db.add(ExecutionHookWorkspace(hook_id=hook_uuid, workspace_id=ws.id))

    await db.commit()

    logger.info(
        "Autodiscovery created workspace",
        rule_id=str(rule.id),
        rule_name=rule.name,
        workspace_id=str(ws.id),
        workspace_name=ws.name,
        working_directory=root_directory,
        repo_url=rule.repo_url,
    )
    return ws, True


class AutodiscoveryNameCollision(RuntimeError):
    """Raised when the derived workspace name collides with an
    existing unrelated workspace. Operator action required: tighten
    the rule's `name_template` to disambiguate.
    """

    def __init__(self, name: str) -> None:
        super().__init__(
            f"Autodiscovery would create a workspace named {name!r}, but an unrelated workspace with that name already exists"
        )
        self.name = name


class AutodiscoveryUnusableLocation(RuntimeError):
    """Raised when the rule's storage location is no longer configured."""


# ── Top-level entry point ────────────────────────────────────────────────


# Side-effect-free preview entry. Same matching logic as
# `autodiscover_for_paths`, but returns what *would* be created rather
# than persisting. The UI's "Scan repo" preview hits this; an operator
# can then confirm to fall through to materialisation.
async def preview_for_paths(
    db: AsyncSession,
    rule: AutodiscoveryRule,
    file_paths: list[str],
) -> list[dict[str, Any]]:
    """For a single rule + a walked file list, return the preview rows
    the UI renders:

    - `workspace_name` (post `name_template`, sanitised, truncated)
    - `working_directory` (the file's dirname)
    - `collision` — True iff this row would NOT create a workspace
      (it would reuse a workspace already bound to the directory, or
      it would be skipped because the derived name clashes with an
      unrelated workspace). False iff the scan would create it.
    - `existing_autodiscovered` — True iff the no-op is a reuse of a
      workspace this same rule already materialised (the common
      already-backfilled case — distinct from a "real" name clash with
      a user- or other-rule-created workspace)

    This must predict `find_or_autocreate_workspace` exactly so the
    "Provision N" count matches what the scan creates. That function
    resolves in two stages and so must this preview:
      1. reuse any workspace already claiming
         `(vcs_connection_id, vcs_repo_url, working_directory)` —
         regardless of its name;
      2. otherwise, if the derived name is taken by an unrelated
         workspace, skip (name collision);
      3. otherwise, create.

    The output is grouped by `(rule, root_directory)` so multiple files
    in the same directory only appear once, matching the materialise path.
    """
    # Same grouping rule as autodiscover_for_paths.
    # Keyed by (root, stack), not root: a Pulumi directory holding
    # `Pulumi.dev.yaml` and `Pulumi.prod.yaml` is TWO workspaces, and keying by
    # directory alone would preview one and create two (#1570).
    roots: dict[tuple[str, str | None], str] = {}
    for path in file_paths:
        if not rule.enabled:
            break
        if not rule_claims_path(rule, path):
            continue
        root, stack = candidate_of(rule, path)
        if (root, stack) in roots:
            continue
        roots[(root, stack)] = (
            derive_pulumi_workspace_name(root, stack)
            if stack is not None
            else derive_workspace_name(rule, root)
        )

    if not roots:
        return []

    # Stage 1 (mirrors find_or_autocreate_workspace Lookup #1): one SELECT
    # for every workspace already bound to this rule's (connection, repo)
    # at any of the candidate directories — reuse-by-directory wins over
    # name regardless of how the workspace was created.
    dir_bound_result = await db.execute(
        select(Workspace.working_directory, Workspace.autodiscovery_rule_id).where(
            Workspace.vcs_connection_id == rule.vcs_connection_id,
            Workspace.vcs_repo_url == rule.repo_url,
            Workspace.working_directory.in_([r for r, _ in roots]),
        )
    )
    dir_bound: dict[str, uuid.UUID | None] = {row[0]: row[1] for row in dir_bound_result.all()}

    # Stage 2 (mirrors Lookup #2): names already taken by *any* workspace.
    names = list(set(roots.values()))
    name_taken_result = await db.execute(select(Workspace.name).where(Workspace.name.in_(names)))
    name_taken: set[str] = {row[0] for row in name_taken_result.all()}

    try:
        workspace_settings.stored_storage_location(rule.storage_location)
        location_usable = True
    except ValueError:
        location_usable = False

    preview: list[dict[str, Any]] = []
    for (root, _stack), name in roots.items():
        if root in dir_bound:
            # Reuse-by-directory: scan no-ops, no workspace created.
            collision = True
            existing_autodiscovered = dir_bound[root] == rule.id
        elif name in name_taken:
            # Derived name clashes with an unrelated workspace: scan
            # raises AutodiscoveryNameCollision and skips this row.
            collision = True
            existing_autodiscovered = False
        else:
            # Scan creates this workspace, unless the rule's location is gone.
            collision = not location_usable
            existing_autodiscovered = False
        preview.append(
            {
                "workspace_name": name,
                "working_directory": root,
                "collision": collision,
                "existing_autodiscovered": existing_autodiscovered,
            }
        )
    # Stable ordering by working_directory so the UI table is deterministic.
    preview.sort(key=lambda r: r["working_directory"])
    return preview


async def autodiscover_for_paths(
    db: AsyncSession,
    rules: list[AutodiscoveryRule],
    changed_files: list[str],
    baseline_sha: str | None = None,
    pr_number: int | None = None,
    skip_roots: set[str] | None = None,
) -> list[Workspace]:
    """For a set of changed files, return the list of workspaces that
    were *newly created* this call. Existing workspaces that the rule
    would map to are looked up (so subsequent VCS polls bind their runs
    to the right workspace) but excluded from the return — callers
    use the return length as a "created this cycle" count.

    `baseline_sha` is the current tracked-branch HEAD; it seeds new
    workspaces' `vcs_last_commit_sha` so the branch poll doesn't fire a
    premature plan+apply before the PR merges (#313).

    `skip_roots` are directory roots that must NOT get a fresh
    speculative workspace: they are the *new* side of a detected rename
    of an existing autodiscovered workspace (#314). Creating one here
    would duplicate the workspace and make the merge-time rename hit a
    clash — the rename is reconciled by moving the existing workspace
    in place instead.

    Idempotent across repeated calls with the same inputs.
    """
    skip_roots = skip_roots or set()
    # Group `(rule, root_directory)` so multiple files in the same
    # directory only fire once.
    matches: dict[tuple[uuid.UUID, str, str | None], AutodiscoveryRule] = {}
    for path in changed_files:
        for rule in rules:
            if not rule.enabled:
                continue
            if not rule_claims_path(rule, path):
                continue
            root, stack = candidate_of(rule, path)
            if root in skip_roots:
                # Rename target — handled by the merge-time in-place
                # move, not by speculative creation (#314).
                break
            matches[(rule.id, root, stack)] = rule
            # First matching rule wins — don't fan out to multiple
            # rules for the same file.
            break

    created: list[Workspace] = []
    for (_rule_id, root, stack), rule in matches.items():
        try:
            ws, was_created = await find_or_autocreate_workspace(
                db, rule, root, baseline_sha=baseline_sha, pr_number=pr_number, stack=stack
            )
            if was_created:
                created.append(ws)
        except (AutodiscoveryNameCollision, AutodiscoveryUnusableLocation):
            # Logged inside; skip to next match.
            continue
    return created
