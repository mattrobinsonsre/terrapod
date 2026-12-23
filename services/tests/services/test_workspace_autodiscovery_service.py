"""Tests for workspace autodiscovery service (terrapod #283).

The pure-logic functions (`rule_claims_path`, `derive_root_directory`,
`derive_workspace_name`, `_glob_to_regex`) are exercised here without
hitting the DB. The find-or-autocreate path is covered by the API +
integration tests that run against a real session.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from terrapod.config import S3Config, StorageBackend, StorageLocationConfig, settings
from terrapod.services.workspace_autodiscovery_service import (
    AutodiscoveryUnusableLocation,
    _is_terraform_file,
    _match_glob,
    autodiscover_for_paths,
    derive_root_directory,
    derive_workspace_name,
    preview_for_paths,
    rule_claims_path,
)


def _rule(
    pattern: str = "accounts/*/**/*.tf",
    ignore_patterns: list[str] | None = None,
    name: str = "monorepo",
    name_template: str = "",
    enabled: bool = True,
    engine: str = "terraform",
):
    r = MagicMock()
    r.id = uuid.uuid4()
    r.pattern = pattern
    r.ignore_patterns = ignore_patterns or []
    r.name = name
    r.name_template = name_template
    r.enabled = enabled
    # A real string, not the MagicMock attribute: matching now branches on the
    # rule's engine (#1570), and a MagicMock is neither "terraform" nor
    # "pulumi", so the rule would claim nothing and every assertion here would
    # fail for a reason unrelated to what it is testing.
    r.engine = engine
    r.storage_location = None
    return r


# ── Glob translation ─────────────────────────────────────────────────────


class TestGlobMatching:
    def test_single_star_within_segment(self):
        assert _match_glob("foo/bar.tf", "foo/*.tf")
        assert not _match_glob("foo/sub/bar.tf", "foo/*.tf")  # `*` not crossing /

    def test_double_star_crosses_segments(self):
        assert _match_glob("a/b/c/main.tf", "a/**/*.tf")
        assert _match_glob("a/main.tf", "a/**/*.tf")  # ** matches zero segments
        assert _match_glob("modules/vpc/inner/foo.tf", "modules/**")

    def test_question_mark_single_char(self):
        assert _match_glob("a/b.tf", "a/?.tf")
        assert not _match_glob("a/bb.tf", "a/?.tf")

    def test_character_class(self):
        assert _match_glob("v1/main.tf", "v[123]/main.tf")
        assert not _match_glob("v9/main.tf", "v[123]/main.tf")

    def test_full_path_anchored(self):
        # Patterns are anchored to the whole path.
        assert _match_glob("accounts/alpha/main.tf", "accounts/*/main.tf")
        assert not _match_glob("subdir/accounts/alpha/main.tf", "accounts/*/main.tf")

    def test_double_star_at_end(self):
        assert _match_glob("modules/vpc/main.tf", "modules/**")
        assert _match_glob("modules/vpc/sub/foo.tf", "modules/**")

    def test_literal_segments_escaped(self):
        # Dots inside path segments are literal — not regex metacharacters.
        assert _match_glob("a.b/c.tf", "a.b/*.tf")
        assert not _match_glob("aXb/c.tf", "a.b/*.tf")


# ── Terraform file detection ─────────────────────────────────────────────


class TestIsTerraformFile:
    def test_tf_files_recognised(self):
        assert _is_terraform_file("main.tf")
        assert _is_terraform_file("a/b/main.tf")
        assert _is_terraform_file("variables.tf")
        assert _is_terraform_file("a/b/c.tfvars")
        assert _is_terraform_file("override.tf.json")

    def test_non_tf_files_rejected(self):
        assert not _is_terraform_file("README.md")
        assert not _is_terraform_file("Makefile")
        assert not _is_terraform_file(".github/workflows/ci.yml")
        assert not _is_terraform_file("scripts/main.py")


# ── rule_claims_path ─────────────────────────────────────────────────────


class TestRuleClaimsPath:
    def test_matches_pattern(self):
        rule = _rule(pattern="accounts/*/**/*.tf")
        assert rule_claims_path(rule, "accounts/alpha/network/main.tf")

    def test_pattern_miss(self):
        rule = _rule(pattern="accounts/*/**/*.tf")
        assert not rule_claims_path(rule, "infrastructure/network/main.tf")

    def test_ignore_pattern_excludes(self):
        rule = _rule(
            pattern="**/*.tf",
            ignore_patterns=["modules/**"],
        )
        assert rule_claims_path(rule, "accounts/alpha/main.tf")
        assert not rule_claims_path(rule, "modules/vpc/main.tf")

    def test_non_terraform_file_rejected(self):
        rule = _rule(pattern="**/*")  # very permissive
        assert not rule_claims_path(rule, "accounts/alpha/README.md")

    def test_multiple_ignore_patterns(self):
        rule = _rule(
            pattern="**/*.tf",
            ignore_patterns=["modules/**", "deprecated/**", "**/_archive/**"],
        )
        assert rule_claims_path(rule, "accounts/alpha/main.tf")
        assert not rule_claims_path(rule, "modules/vpc/main.tf")
        assert not rule_claims_path(rule, "deprecated/old/main.tf")
        assert not rule_claims_path(rule, "accounts/alpha/_archive/main.tf")


# ── derive_root_directory ────────────────────────────────────────────────


class TestDeriveRootDirectory:
    def test_nested_file(self):
        assert derive_root_directory("accounts/alpha/network/main.tf") == "accounts/alpha/network"

    def test_top_level_file(self):
        # main.tf at repo root → empty working_directory (matches the
        # workspace model's default — repo root is "").
        assert derive_root_directory("main.tf") == ""

    def test_two_levels(self):
        assert derive_root_directory("a/b/c.tf") == "a/b"


# ── derive_workspace_name ────────────────────────────────────────────────


class TestDeriveWorkspaceName:
    def test_default_template_dashes_path(self):
        rule = _rule(name="monorepo")
        assert derive_workspace_name(rule, "accounts/alpha/network") == "accounts-alpha-network"

    def test_root_directory_empty_falls_back_to_rule_name(self):
        rule = _rule(name="monorepo-root")
        assert derive_workspace_name(rule, "") == "monorepo-root"

    def test_explicit_template_with_path_placeholder(self):
        rule = _rule(name="monorepo", name_template="ws-{path}")
        assert derive_workspace_name(rule, "accounts/alpha/network") == "ws-accounts-alpha-network"

    def test_explicit_template_with_root_placeholder(self):
        # {root} preserves the slashes; sanitiser maps them to dashes.
        rule = _rule(name="monorepo", name_template="prefix.{root}")
        assert derive_workspace_name(rule, "accounts/alpha") == "prefix-accounts-alpha"

    def test_sanitisation_drops_invalid_chars(self):
        rule = _rule(name="monorepo", name_template="ws/{path}@latest")
        # `/` and `@` are not allowed in workspace names; collapse to dashes.
        result = derive_workspace_name(rule, "a/b")
        assert result == "ws-a-b-latest"

    def test_truncation_to_90_chars(self):
        # Workspace names are capped at 90 chars (matches the schema).
        long_path = "a/" + "verylongsegment/" * 10  # well over 90 chars when dashed
        rule = _rule(name="monorepo")
        result = derive_workspace_name(rule, long_path.rstrip("/"))
        assert len(result) <= 90


# ── Preview (#311) ───────────────────────────────────────────────────────


def _preview_db(
    dir_bound: dict[str, uuid.UUID | None] | None = None,
    name_taken: set[str] | None = None,
) -> AsyncMock:
    """Build a mock AsyncSession for `preview_for_paths`, which issues
    two queries in order, mirroring `find_or_autocreate_workspace`:

    1. Stage 1 — workspaces already bound to the rule's
       (connection, repo, working_directory). `dir_bound` maps
       working_directory → autodiscovery_rule_id (or None for a
       manually-created workspace at that directory).
    2. Stage 2 — names already taken by any workspace. `name_taken`
       is the set of colliding names.
    """
    dir_bound = dir_bound or {}
    name_taken = name_taken or set()
    db = AsyncMock()
    r1 = MagicMock()
    r1.all = MagicMock(return_value=list(dir_bound.items()))
    r2 = MagicMock()
    r2.all = MagicMock(return_value=[(n,) for n in name_taken])
    db.execute = AsyncMock(side_effect=[r1, r2])
    return db


class TestPreviewForPaths:
    @pytest.mark.asyncio
    async def test_groups_files_by_directory(self):
        rule = _rule(pattern="accounts/*/**/*.tf")
        files = [
            "accounts/alpha/network/main.tf",
            "accounts/alpha/network/variables.tf",  # same directory; should collapse
            "accounts/beta/compute/main.tf",
        ]
        db = _preview_db({})
        preview = await preview_for_paths(db, rule, files)
        names = sorted(e["working_directory"] for e in preview)
        assert names == ["accounts/alpha/network", "accounts/beta/compute"]

    @pytest.mark.asyncio
    async def test_flags_collision_with_user_workspace(self):
        """The derived name is taken by an unrelated workspace (not bound
        to this directory). `find_or_autocreate_workspace` would raise
        AutodiscoveryNameCollision, so the row is a no-op: colliding but
        NOT existing_autodiscovered.
        """
        rule = _rule(pattern="accounts/*/**/*.tf")
        files = ["accounts/alpha/network/main.tf"]
        db = _preview_db(name_taken={"accounts-alpha-network"})
        preview = await preview_for_paths(db, rule, files)
        assert len(preview) == 1
        assert preview[0]["collision"] is True
        assert preview[0]["existing_autodiscovered"] is False

    @pytest.mark.asyncio
    async def test_flags_existing_autodiscovered(self):
        """The common already-backfilled case — this rule already
        materialised a workspace for this directory. Mirrors Lookup #1
        (reuse-by-directory), so the preview must read the
        directory-bound query, not a name match.
        """
        rule = _rule(pattern="accounts/*/**/*.tf")
        files = ["accounts/alpha/network/main.tf"]
        db = _preview_db(dir_bound={"accounts/alpha/network": rule.id})
        preview = await preview_for_paths(db, rule, files)
        assert preview[0]["collision"] is True
        assert preview[0]["existing_autodiscovered"] is True

    @pytest.mark.asyncio
    async def test_directory_bound_under_different_name_is_noop(self):
        """Regression (#312): a workspace already bound to this
        (connection, repo, directory) under a DIFFERENT name. The scan
        reuses it (creates nothing), so preview must report collision —
        not a phantom "will create". Before the fix, preview only
        checked by name and mispredicted this as creatable, breaking the
        "Provision N workspaces" promise.
        """
        rule = _rule(pattern="accounts/*/**/*.tf")
        files = ["accounts/alpha/network/main.tf"]
        # Directory bound (to this rule) but the derived name is free.
        db = _preview_db(dir_bound={"accounts/alpha/network": rule.id}, name_taken=set())
        preview = await preview_for_paths(db, rule, files)
        assert len(preview) == 1
        assert preview[0]["collision"] is True
        assert preview[0]["existing_autodiscovered"] is True

    @pytest.mark.asyncio
    async def test_directory_bound_to_other_rule_is_noop_not_ours(self):
        """Directory already claimed by a *different* rule (or a manual
        workspace with no rule). Scan reuses it; preview must show a
        no-op that is NOT flagged as discovered by this rule.
        """
        rule = _rule(pattern="accounts/*/**/*.tf")
        files = ["accounts/alpha/network/main.tf"]
        db = _preview_db(dir_bound={"accounts/alpha/network": uuid.uuid4()})
        preview = await preview_for_paths(db, rule, files)
        assert preview[0]["collision"] is True
        assert preview[0]["existing_autodiscovered"] is False

    @pytest.mark.asyncio
    async def test_clean_row_would_be_created(self):
        """Neither directory-bound nor name-taken → scan creates it.
        This is the row the 'Provision N' count must include."""
        rule = _rule(pattern="accounts/*/**/*.tf")
        files = ["accounts/alpha/network/main.tf"]
        db = _preview_db()
        preview = await preview_for_paths(db, rule, files)
        assert preview[0]["collision"] is False
        assert preview[0]["existing_autodiscovered"] is False

    @pytest.mark.asyncio
    async def test_disabled_rule_returns_nothing(self):
        """A disabled rule has nothing to preview — short-circuit the
        whole walk. The /scan endpoint force-enables for explicit user
        action, but /preview should reflect the rule's actual state.
        """
        rule = _rule(enabled=False, pattern="accounts/*/**/*.tf")
        files = ["accounts/alpha/network/main.tf"]
        db = _preview_db({})
        preview = await preview_for_paths(db, rule, files)
        assert preview == []

    @pytest.mark.asyncio
    async def test_no_matches_returns_empty_without_db_query(self):
        """If the matcher rejects everything we shouldn't even query the
        DB for collisions. Saves a round trip on a misconfigured rule
        against a huge repo."""
        rule = _rule(pattern="this-prefix-matches-nothing/*.tf")
        files = ["accounts/alpha/network/main.tf"]
        db = _preview_db({})
        preview = await preview_for_paths(db, rule, files)
        assert preview == []
        db.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_ignore_pattern_filters_out_matches(self):
        rule = _rule(
            pattern="accounts/*/**/*.tf",
            ignore_patterns=["accounts/*/modules/**"],
        )
        files = [
            "accounts/alpha/network/main.tf",
            "accounts/alpha/modules/vpc/main.tf",  # ignored
        ]
        db = _preview_db({})
        preview = await preview_for_paths(db, rule, files)
        assert len(preview) == 1
        assert preview[0]["working_directory"] == "accounts/alpha/network"


class TestAutodiscoverBaselineSha:
    """#313: the tracked-branch HEAD must be forwarded to
    find_or_autocreate_workspace so new workspaces are baselined and
    the branch poll doesn't fire a premature plan+apply.
    """

    @pytest.mark.asyncio
    async def test_baseline_sha_forwarded_to_find_or_autocreate(self):
        rule = _rule(pattern="accounts/*/**/*.tf")
        db = AsyncMock()
        with patch(
            "terrapod.services.workspace_autodiscovery_service.find_or_autocreate_workspace",
            new_callable=AsyncMock,
        ) as foc:
            foc.return_value = (MagicMock(), True)
            await autodiscover_for_paths(
                db,
                [rule],
                ["accounts/alpha/network/main.tf"],
                baseline_sha="deadbeefcafe",
            )
        assert foc.await_count == 1
        assert foc.await_args.kwargs["baseline_sha"] == "deadbeefcafe"

    @pytest.mark.asyncio
    async def test_baseline_sha_defaults_none(self):
        rule = _rule(pattern="accounts/*/**/*.tf")
        db = AsyncMock()
        with patch(
            "terrapod.services.workspace_autodiscovery_service.find_or_autocreate_workspace",
            new_callable=AsyncMock,
        ) as foc:
            foc.return_value = (MagicMock(), True)
            await autodiscover_for_paths(db, [rule], ["accounts/a/network/main.tf"])
        assert foc.await_args.kwargs["baseline_sha"] is None


def _materialise_rule(**overrides):
    """A rule with every field materialisation reads, as real values.

    MagicMock defaults would let a missing assignment pass silently — the
    Workspace would carry a mock rather than the rule's value, and nothing
    would notice until an operator looked at the workspace.
    """
    r = _rule()
    defaults = {
        "execution_mode": "agent",
        "execution_backend": "tofu",
        "engine_version": "1.12",
        "ansible_version": "2.21.5",
        "ansible_collections": [],
        "resource_cpu": "1",
        "parallelism": 10,
        "configure_parallelism": 50,
        "storage_location": None,
        "resource_memory": "2Gi",
        "ee_resource_cpu": "",
        "ee_resource_memory": "",
        "auto_apply_mode": "create_update",
        "owner_email": "platform@example.com",
        "var_files": [],
        "vcs_connection_id": uuid.uuid4(),
        "repo_url": "https://example.invalid/org/repo",
        "branch": "main",
        "labels": {},
        "run_task_templates": [],
        "notification_templates": [],
        "execution_hook_ids": [],
        "agent_pool_id": None,
        "terragrunt_enabled": False,
        "terragrunt_version": "1.0",
        "drift_detection_enabled": False,
        "drift_detection_interval_seconds": 300,
        "on_directory_delete": "flag",
    }
    for k, v in {**defaults, **overrides}.items():
        setattr(r, k, v)
    return r


def _autocreate_db() -> AsyncMock:
    """A session where neither the directory nor the name is taken, so
    `find_or_autocreate_workspace` takes the create branch."""
    db = AsyncMock()
    empty = MagicMock()
    empty.all = MagicMock(return_value=[])
    empty.scalar_one_or_none = MagicMock(return_value=None)
    db.execute = AsyncMock(return_value=empty)
    db.add = MagicMock()
    return db


class TestMaterialisationInheritsTheRule:
    """The read half of the autodiscovery template.

    `test_auto_apply_mode_admin.py` covers the *write* half — the rule's two
    columns staying consistent — but nothing asserted the workspace actually
    inherits the mode when the rule materialises one. Carrying only the
    boolean would silently turn a `create_update` rule into `always` on every
    workspace it creates: the operator configured "apply additions and updates
    only" and gets "apply anything", including destroys (#1297).
    """

    @pytest.mark.asyncio
    async def test_the_conditional_mode_is_carried_across(self):
        from terrapod.services.workspace_autodiscovery_service import (
            find_or_autocreate_workspace,
        )

        rule = _materialise_rule(auto_apply_mode="create_update")
        db = _autocreate_db()

        ws, created = await find_or_autocreate_workspace(db, rule, "accounts/prod/vpc")

        assert created is True
        assert ws.auto_apply_mode == "create_update"

    @pytest.mark.asyncio
    async def test_a_never_rule_materialises_a_never_workspace(self):
        from terrapod.services.workspace_autodiscovery_service import (
            find_or_autocreate_workspace,
        )

        rule = _materialise_rule(auto_apply_mode="never")
        db = _autocreate_db()

        ws, _ = await find_or_autocreate_workspace(db, rule, "accounts/dev/vpc")

        assert ws.auto_apply_mode == "never"

    @pytest.mark.asyncio
    async def test_a_legacy_rule_without_the_column_defaults_to_never(self):
        """A rule row written before the column existed reads as absent. The
        safe reading is `never` — inventing `always` from a missing field
        would auto-apply workspaces nobody configured to."""
        from terrapod.services.workspace_autodiscovery_service import (
            find_or_autocreate_workspace,
        )

        rule = _materialise_rule()
        del rule.auto_apply_mode
        db = _autocreate_db()

        ws, _ = await find_or_autocreate_workspace(db, rule, "accounts/legacy/vpc")

        assert ws.auto_apply_mode == "never"


class TestMaterialisationCarriesTheStorageLocation:
    @pytest.fixture(autouse=True)
    def _locations(self, monkeypatch):
        eu = StorageLocationConfig(backend=StorageBackend.S3, s3=S3Config(bucket="eu-bucket"))
        monkeypatch.setattr(settings.storage, "locations", {"eu-west": eu})

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("location", "expected"),
        [("eu-west", "eu-west"), (None, None), ("default", None)],
    )
    async def test_the_rules_location_reaches_the_workspace(self, location, expected):
        from terrapod.services.workspace_autodiscovery_service import (
            find_or_autocreate_workspace,
        )

        rule = _materialise_rule(storage_location=location)

        ws, created = await find_or_autocreate_workspace(
            _autocreate_db(), rule, "accounts/prod/vpc"
        )

        assert created is True
        assert ws.storage_location == expected

    @pytest.mark.asyncio
    async def test_a_location_removed_since_the_rule_was_saved_creates_nothing(self):
        from terrapod.services.workspace_autodiscovery_service import (
            find_or_autocreate_workspace,
        )

        rule = _materialise_rule(storage_location="removed-location")
        db = _autocreate_db()

        with patch("terrapod.services.workspace_autodiscovery_service.logger") as log:
            with pytest.raises(AutodiscoveryUnusableLocation):
                await find_or_autocreate_workspace(db, rule, "accounts/prod/vpc")

        db.add.assert_not_called()
        log.warning.assert_called_once()
        assert log.warning.call_args.kwargs["storage_location"] == "removed-location"

    @pytest.mark.asyncio
    async def test_the_scan_skips_that_directory_and_carries_on(self):
        stale = _materialise_rule(storage_location="removed-location", pattern="a/**/*.tf")
        good = _materialise_rule(storage_location="eu-west", pattern="b/**/*.tf")
        db = _autocreate_db()

        created = await autodiscover_for_paths(db, [stale, good], ["a/x/main.tf", "b/y/main.tf"])

        assert [w.working_directory for w in created] == ["b/y"]

    @pytest.mark.asyncio
    async def test_an_existing_workspace_is_still_reused_whatever_the_rule_says(self):
        from terrapod.services.workspace_autodiscovery_service import (
            find_or_autocreate_workspace,
        )

        rule = _materialise_rule(storage_location="removed-location")
        found = MagicMock()
        found.scalar_one_or_none = MagicMock(return_value=MagicMock())
        db = _autocreate_db()
        db.execute = AsyncMock(return_value=found)

        _, created = await find_or_autocreate_workspace(db, rule, "accounts/prod/vpc")

        assert created is False

    @pytest.mark.asyncio
    async def test_a_reused_workspace_keeps_its_own_location(self):
        from terrapod.db.models import Workspace
        from terrapod.services.workspace_autodiscovery_service import (
            find_or_autocreate_workspace,
        )

        existing = Workspace(name="vpc", storage_location=None)
        found = MagicMock()
        found.scalar_one_or_none = MagicMock(return_value=existing)
        db = _autocreate_db()
        db.execute = AsyncMock(return_value=found)

        ws, created = await find_or_autocreate_workspace(
            db, _materialise_rule(storage_location="eu-west"), "accounts/prod/vpc"
        )

        assert ws is existing and created is False
        assert ws.storage_location is None

    @pytest.mark.asyncio
    async def test_the_preview_does_not_promise_a_workspace_it_cannot_create(self):
        rule = _rule(pattern="accounts/*/**/*.tf")
        rule.storage_location = "removed-location"
        preview = await preview_for_paths(_preview_db(), rule, ["accounts/alpha/network/main.tf"])

        assert preview[0]["collision"] is True


class TestEveryTemplatedSettingReachesTheWorkspace:
    """A template column that isn't passed through silently does nothing (#1763).

    This is the failure mode the issue describes, one level down: the column
    exists on the rule, the API accepts it, the UI shows it — and the workspace
    it materialises never receives it. Nothing errors; the setting just has no
    effect, which is indistinguishable from the feature working until someone
    checks a created workspace.

    Reads the materialisation source rather than driving the function, because
    what is being asserted is the *wiring* — that each column is named at the
    one place the `Workspace` is constructed.
    """

    #: Columns the rule templates onto every workspace it creates. Adding a
    #: template column means adding it here and passing it through; that is the
    #: point of the test.
    TEMPLATED = (
        "scheduled_configure_enabled",
        "scheduled_configure_cron",
        "scheduled_configure_timezone",
        # The engine the rule discovers is the engine its workspaces run
        # (#1570) -- a rule that found `Pulumi.<stack>.yaml` and created a
        # Terraform workspace would produce something that cannot run it.
        "engine",
        # Pulumi's own setting, templatable now that a rule has an engine
        # (#1813). On a Terraform rule the API refuses it.
        "pulumi_bind_plan",
        "execution_mode",
        "execution_backend",
        "engine_version",
        "ansible_version",
        "ansible_execution_environment",
        # Which run kind the materialised workspaces make primary (#2479).
        # Templated for the same reason as the rest: a fleet whose Terraform
        # half only maintains an inventory wants Configure as its everyday
        # action on every one of its workspaces, not on each one by hand.
        "default_run_kind",
        # HOW a configure verifies its targets' SSH host keys -- `strict`,
        # `accept-new` or `off` (#2592). Templated for the same reason as the
        # version above: a fleet reached through a bastion that rewrites host keys
        # should not be edited one workspace at a time. It defaults `strict`, so a
        # rule that says nothing creates workspaces that verify.
        "ssh_host_key_policy",
        # The collections a configure installs (#1931). Templated for the same
        # reason as the version above: a fleet standardising on an internal
        # collection should not have to be edited one workspace at a time.
        "ansible_collections",
        # Which operations a materialised workspace has (#1966). Templated for
        # the same reason as the roots below: turning configure on for a fleet
        # the rule discovers is the operation, and doing it per workspace
        # afterwards is what the rule exists to avoid.
        "plan_apply_enabled",
        "configure_enabled",
        # And the Helm compare/deploy pair (#2939), for the identical reason one
        # capability along: a rule that can declare the operation is how a fleet
        # of Helm-deploying workspaces gets created, and one that cannot means
        # every workspace it makes has to be switched on by hand.
        "helm_enabled",
        # And how a configure starts on them (#1974). A rule that could declare
        # the operation but not its trigger would materialise workspaces an
        # operator then has to switch on one at a time, which is the gap this
        # gate exists for.
        "auto_configure_enabled",
        "configure_after_apply",
        # And whether those configures narrow to the hosts that changed
        # (#2229). A fleet that wants every configure to sweep all hosts is
        # declaring a policy, not fixing up a workspace, so the rule carries it.
        "configure_all_hosts",
        # The Ansible roots and run defaults (#1929). A rule carries them so a
        # fleet of configure-capable workspaces can be materialised rather than
        # edited one at a time afterwards -- the user's call when the parity
        # gate named autodiscovery as a missing surface.
        "config_directory",
        "inventory_paths",
        "default_playbook",
        # And the allow-list that bounds what a configure on those workspaces
        # may name (#2527). A rule creating dozens of Ansible workspaces out of
        # one repository is exactly where a list is worth writing once rather
        # than on each workspace afterwards -- and, like the ceiling below,
        # adding it afterwards leaves a window in which every discovered
        # workspace has none.
        "playbooks",
        "default_limit",
        # And the ceiling those defaults sit under (#2451). A rule materialises
        # workspaces in bulk with nobody looking at each one, so the ceiling is
        # the setting a fleet most needs stamped at creation rather than added
        # afterwards -- adding it afterwards leaves a window in which every
        # discovered workspace has none.
        "hard_limit",
        # Whether the repository's own dynamic inventory sources are resolved on
        # the runner (#2033). A fleet decides this once -- it is a security
        # posture rather than a per-workspace detail -- so a rule carries both.
        "dynamic_inventory_enabled",
        "inventory_scripts_enabled",
        "resource_cpu",
        "resource_memory",
        # The EE sidecar's own pair (#2154). A rule that can size the
        # orchestrator should be able to size the EE too: a monorepo's
        # directories differ in how many hosts they configure as much as in how
        # much terraform they hold.
        "ee_resource_cpu",
        "ee_resource_memory",
        "parallelism",
        "configure_parallelism",
        # Where the workspace's objects live. Fixed at creation, so the rule is
        # the only place a fleet can choose it.
        "storage_location",
        "auto_apply_mode",
        "labels",
        "owner_email",
        "var_files",
        "security_scan_enforcement",
        "security_scan_engine",
        "security_scan_severity_threshold",
        "security_scan_skip_rules",
        "ai_summary_mode",
        "ai_policy_mode",
        "ai_summary_context",
        "terragrunt_enabled",
        "terragrunt_version",
        "vcs_workflow",
        "auto_merge",
        "auto_merge_strategy",
        "drift_detection_enabled",
        "drift_detection_interval_seconds",
        "drift_ignore_rules",
        "plan_expiry_seconds",
        "slack_channel",
        "slack_triggers",
        "slack_enabled",
        "debug_mode",
        "allow_fork_pr_plans",
        "oidc_audiences",
    )

    def _materialisation_source(self) -> str:
        import inspect

        from terrapod.services import workspace_autodiscovery_service as svc

        return inspect.getsource(svc.find_or_autocreate_workspace)

    def test_each_templated_column_is_read_when_materialising(self):
        src = self._materialisation_source()
        missing = [c for c in self.TEMPLATED if c not in src]
        assert not missing, (
            f"AutodiscoveryRule column(s) {missing} are templated but never read where the "
            "Workspace is constructed in `find_or_autocreate_workspace`, so a rule setting "
            "them would have no effect on the workspaces it creates."
        )

    def test_every_templated_column_exists_on_the_rule(self):
        """Keeps the list above honest if a column is renamed or dropped."""
        from terrapod.db.models import AutodiscoveryRule

        columns = {c.key for c in AutodiscoveryRule.__table__.columns}
        stale = [c for c in self.TEMPLATED if c not in columns]
        assert not stale, f"TEMPLATED names non-existent AutodiscoveryRule column(s): {stale}"


class TestEveryWorkspaceSettingIsTemplatedOrLedgered:
    """The rule's template is accounted for, column by column (#1763).

    The sibling gate above checks that what the rule *has* reaches the
    workspace. This checks the other direction: that a workspace setting the
    rule does NOT template is a decision someone wrote down, rather than
    something nobody got to. That asymmetry is how the two feature sets in
    #1763 went missing here in the first place.
    """

    #: Workspace columns an autodiscovery rule deliberately does not template.
    NOT_TEMPLATED: dict[str, str] = {
        "auto_configure_inventory_stamp": (
            "not a setting (#2224) — it is the inventory equality token the "
            "platform last acted on, and a rule cannot know a workspace's token "
            "before the workspace exists. A materialised workspace starts NULL, "
            "which the cycle reads as 'adopt the current inventory as the "
            "baseline', so a freshly discovered workspace does not configure a "
            "fleet the moment it appears"
        ),
        "trigger_prefixes": (
            "computed at materialisation — scoped to the discovered directory, so a "
            "templated value would break the poller's targeting"
        ),
        "scheduled_configure_last_at": (
            "not a setting (#2538) -- it is when the schedule last FIRED, and a "
            "rule cannot know that before the workspace exists. Materialisation "
            "stamps it to `now` when the rule templates a schedule ON, for the "
            "same reason `auto_configure_inventory_stamp` starts NULL: otherwise "
            "the next occurrence is computed from a `created_at` already in the "
            "past and every discovered workspace configures itself on sight"
        ),
        "working_directory": "the discovered directory itself",
        "stack": (
            "derived at materialisation from the discovered `Pulumi.<stack>.yaml`, "
            "not templated — one rule discovers many stacks (#1570)"
        ),
        "name": "derived from the rule's name template and the directory",
        "vcs_connection_id": "the rule's own connection",
        "vcs_repo_url": "the rule's own repo",
        "vcs_branch": "the rule's own branch",
        "autodiscovery_rule_id": "provenance, written at materialisation",
        "autodiscovery_pr_number": "provenance, written at materialisation",
        "vcs_last_commit_sha": "the baseline seeded at materialisation (#313)",
        # Identity, audit and runtime state — never template material.
        "id": "primary key",
        "created_at": "audit timestamp",
        "updated_at": "audit timestamp",
        "locked": "lock protocol",
        "lock_id": "lock protocol",
        "lock_reason": "lock protocol",
        "locked_by": "lock protocol",
        "vcs_last_polled_at": "poller state",
        "vcs_last_attempted_at": "poller state",
        "vcs_last_error": "poller state",
        "vcs_last_error_at": "poller state",
        "drift_last_checked_at": "drift result",
        "drift_status": "drift result",
        "drift_latest_run_id": "drift result",
        "state_diverged": "runtime state",
        "lifecycle_state": "owned by the autodiscovery lifecycle service",
        "lifecycle_reason": "owned by the autodiscovery lifecycle service",
        "catalog_item_id": "catalog provenance; a rule never creates a catalog workspace",
        "catalog_version_pin": "catalog provenance",
        "catalog_input_values": "catalog provenance",
        "catalog_update_block": "catalog publish outcome; a rule never creates a catalog workspace",
    }

    def test_every_workspace_setting_is_templated_or_written_down(self):
        from terrapod.db.models import Workspace

        # The explicit list, not `workspace_columns & rule_columns`: `id`,
        # `name`, `created_at`, `updated_at` and `vcs_connection_id` exist on
        # both models and mean the RULE's own, not a template. Intersecting
        # would read those as templated and hide five real answers.
        templated = set(TestEveryTemplatedSettingReachesTheWorkspace.TEMPLATED)
        workspace_columns = {c.key for c in Workspace.__table__.columns}
        unaccounted = workspace_columns - templated - set(self.NOT_TEMPLATED)
        assert not unaccounted, (
            f"Workspace setting(s) {sorted(unaccounted)} are neither templated by an "
            "autodiscovery rule nor listed in NOT_TEMPLATED. A rule that cannot set a "
            "setting means every workspace it creates has to be fixed up by hand — "
            "which is the gap #1763 is about. Add the column to AutodiscoveryRule and "
            "pass it through at materialisation, or record why it does not belong."
        )

    def test_the_ledger_does_not_name_a_templated_or_dropped_column(self):
        from terrapod.db.models import Workspace

        workspace_columns = {c.key for c in Workspace.__table__.columns}
        templated = set(TestEveryTemplatedSettingReachesTheWorkspace.TEMPLATED)
        contradictory = sorted(set(self.NOT_TEMPLATED) & templated)
        assert not contradictory, (
            f"{contradictory} is templated by the rule but listed as NOT_TEMPLATED"
        )
        stale = sorted(set(self.NOT_TEMPLATED) - workspace_columns)
        assert not stale, f"NOT_TEMPLATED names dropped Workspace column(s): {stale}"
