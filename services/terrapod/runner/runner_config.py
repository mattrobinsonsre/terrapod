"""Configuration model for the runner Job entrypoint.

Parses the env vars the listener injects on Job spec — see
runner/job_template.py for the producer side. Each migrated phase
reads the same model so the contract is in one place and unit-test-
able without spinning up a Job pod.

This module is intentionally Pydantic-light. We only need a typed
view over os.environ; no .env file loading, no nested models.
"""

from __future__ import annotations

import os
import platform
from dataclasses import dataclass
from typing import Literal

from terrapod.api.prefixes import NATIVE_PREFIX


@dataclass(frozen=True)
class RunnerConfig:
    """Runtime contract between the listener and the Job pod.

    Field names match the TP_* env-var names exactly, lowercased and
    de-prefixed where unambiguous. Adding a field here is a contract
    change with the listener; mirror in runner/job_template.py.
    """

    # Identity + auth — present on every Job
    api_url: str
    public_api_url: str
    auth_token: str
    run_id: str
    # `configure` is the third phase (#1988). A Literal rather than a plain
    # str so a typo in the Job spec fails at config load with the value named,
    # rather than reaching a phase dispatch that would silently do nothing.
    phase: Literal["plan", "apply", "configure", "compare", "deploy"]

    # Onboarding discovery (#824 P2). A discovery run is a normal plan-phase run
    # as far as all infra is concerned (Job naming, per-phase Redis status keys,
    # the reconciler) — so ``phase`` stays "plan". What makes it discovery is a
    # non-empty ``onboard_session_id``: the entrypoint branches on that to run
    # D2/D3 (write its own providers.tf for `onboard_provider`, query
    # `onboard_types` via terrapod-query, generate + clean config, upload to the
    # session) instead of a workspace plan. There is no configuration version or
    # state.
    onboard_session_id: str
    onboard_provider: str
    onboard_provider_version: str
    onboard_types: list[str]

    # Backend selection
    backend: Literal["terraform", "tofu"]
    version: str

    # The Pulumi CLI version for an engine=pulumi run (#1559). Partial, resolved
    # against the binary cache like `version`; empty means the API sent none.
    # Separate from `version` because a Pulumi run has no tofu/terraform version
    # and vice versa -- one field carrying both would make "which engine is
    # this?" load-bearing in every reader. Declared without a default because
    # every field above it has none and a dataclass cannot go back.
    pulumi_version: str

    # Terragrunt (#534): when enabled, the runner invokes `terragrunt` wrapping
    # the cached tofu/terraform binary (via --tf-path). version is partial,
    # resolved against the binary cache like `version`.
    terragrunt_enabled: bool
    terragrunt_version: str

    # Workspace context
    workspace_id: str
    working_dir: str

    # Plan/apply options
    target_addrs: list[str]
    replace_addrs: list[str]
    var_files: list[str]
    #: The collections this workspace declares, already flattened by the API to
    #: `ansible-galaxy`'s own `name[:version]` argument form (#1931). Installed
    #: AFTER the configuration's own requirements file and with `--force`, so a
    #: workspace entry overrides the repository's build of that collection and
    #: leaves every other one standing.
    ansible_collections: list[str]
    #: #2033's pair, snapshotted onto the run rather than read from the
    #: workspace at dispatch, so a setting that moves mid-run cannot change
    #: what this Job is permitted to resolve. They compose
    #: `ANSIBLE_INVENTORY_ENABLED`; see `phases/configure._forced_env`.
    dynamic_inventory_enabled: bool
    inventory_scripts_enabled: bool
    #: Where the Ansible configuration root sits inside the fetched tree -- the
    #: operator's `ansible.cfg`, their playbooks, their `roles/` (#1929). It is
    #: the configure's WORKING DIRECTORY and nothing else will do: `group_vars`
    #: beside an inventory is found cwd-relative, and relative paths in their own
    #: `ansible.cfg` (`inventory`, `roles_path`, `library`) resolve against the
    #: cwd rather than against the file. Empty on a plan or apply.
    config_directory: str
    #: The playbook this run executes, relative to `config_directory`. The run's
    #: own choice where it made one, otherwise the workspace's `default_playbook`
    #: -- resolved by the API, because "there is always a default and you
    #: override it" is the platform's rule and the runner should not re-derive it.
    playbook: str
    #: `--limit`, narrowing THIS run the way `-target` narrows a plan. Empty means
    #: the whole resolved inventory.
    ansible_limit: str
    #: How many operations the engine runs at once (#1431). Set on every run
    #: by the API, so the runner never has to know an engine's own default.
    #:
    #: The PLAN/APPLY phase's. The configure phase reads the field below, and
    #: the two are separate because the containers are sized separately (#2499).
    parallelism: int
    #: The configure phase's `forks` (#2499). Already resolved by the API, so the
    #: runner never falls back -- a fallback here is a second place deciding the
    #: number, which is how a run's recorded concurrency comes to differ from
    #: the one its Job was given.
    configure_parallelism: int
    #: How this run verifies host keys: `strict`, `accept-new` or `off` (#2592).
    ssh_host_key_policy: str
    refresh: bool
    refresh_only: bool
    allow_empty_apply: bool
    destroy: bool
    plan_only: bool

    # Cost estimation (#871). The API instructs each run whether to estimate
    # cost (never the runner self-deciding) — the listener relays the API's
    # `cost-estimation` / `cost-default-region` per-run instruction. Absent env
    # (a lagging listener) falls back to enabled, matching the API default.
    # `cost_default_region` is only the *fallback* region for a resource whose
    # region can't be resolved from its own attributes/provider config.
    cost_estimation: bool
    cost_default_region: str

    # Misc behaviours
    termination_grace_period_seconds: int
    upload_timeout_seconds: int
    download_retries: int
    download_retry_delay_seconds: int

    # Runner-side executable verification (#607): "off" | "checksum" |
    # "signature" (default). The runner re-verifies the terraform/tofu/
    # terragrunt binary against the publisher's signed SHA256SUMS with its own
    # pinned key before executing it. Set by job_template from binary_cache.verify.
    verify_binaries: str

    # Platform — derived locally, exposed here so phases can branch
    # without re-shelling out to uname.
    os: str
    arch: str

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> RunnerConfig:
        e = env if env is not None else os.environ

        def _bool(name: str, default: bool = False) -> bool:
            v = e.get(name, "")
            if not v:
                return default
            return v.lower() in ("1", "true", "yes", "on")

        def _int(name: str, default: int) -> int:
            v = e.get(name)
            if not v:
                return default
            try:
                return int(v)
            except ValueError:
                return default

        def _json_list(name: str) -> list[str]:
            import json

            raw = e.get(name, "")
            if not raw or raw == "[]":
                return []
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                return []
            return [str(x) for x in parsed if isinstance(x, str | int | float)]

        # uname → terraform release-naming convention
        os_name = platform.system().lower()  # "linux", "darwin"
        arch_raw = platform.machine()
        arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(arch_raw, arch_raw)

        return cls(
            api_url=e.get("TP_API_URL", "").rstrip("/"),
            public_api_url=e.get("TP_PUBLIC_API_URL", "").rstrip("/"),
            auth_token=e.get("TP_AUTH_TOKEN", ""),
            run_id=e.get("TP_RUN_ID", ""),
            phase=e.get("TP_PHASE", "plan"),  # type: ignore[arg-type]
            onboard_session_id=e.get("TP_ONBOARD_SESSION_ID", ""),
            onboard_provider=e.get("TP_ONBOARD_PROVIDER", ""),
            onboard_provider_version=e.get("TP_ONBOARD_PROVIDER_VERSION", ""),
            onboard_types=_json_list("TP_ONBOARD_TYPES"),
            backend=e.get("TP_BACKEND", "tofu"),  # type: ignore[arg-type]
            version=e.get("TP_VERSION", ""),
            pulumi_version=e.get("TP_PULUMI_VERSION", ""),
            terragrunt_enabled=_bool("TP_TERRAGRUNT_ENABLED"),
            terragrunt_version=e.get("TP_TERRAGRUNT_VERSION", ""),
            workspace_id=e.get("TP_WORKSPACE_ID", ""),
            working_dir=e.get("TP_WORKING_DIR", ""),
            target_addrs=_json_list("TP_TARGET_ADDRS"),
            replace_addrs=_json_list("TP_REPLACE_ADDRS"),
            var_files=_json_list("TP_VAR_FILES"),
            ansible_collections=_json_list("TP_ANSIBLE_COLLECTIONS"),
            dynamic_inventory_enabled=_bool("TP_DYNAMIC_INVENTORY_ENABLED"),
            inventory_scripts_enabled=_bool("TP_INVENTORY_SCRIPTS_ENABLED"),
            config_directory=e.get("TP_CONFIG_DIRECTORY", ""),
            playbook=e.get("TP_PLAYBOOK", ""),
            ansible_limit=e.get("TP_ANSIBLE_LIMIT", ""),
            refresh=_bool("TP_REFRESH", default=True),
            parallelism=_int("TP_PARALLELISM", 10),
            configure_parallelism=_int("TP_CONFIGURE_PARALLELISM", 10),
            # `strict` when absent, which is the safe direction for a runner
            # claiming a run from an API that predates the policy: it enforces
            # rather than relaxing.
            ssh_host_key_policy=e.get("TP_SSH_HOST_KEY_POLICY") or "strict",
            refresh_only=_bool("TP_REFRESH_ONLY"),
            allow_empty_apply=_bool("TP_ALLOW_EMPTY_APPLY"),
            destroy=_bool("TP_DESTROY"),
            plan_only=_bool("TP_PLAN_ONLY"),
            cost_estimation=_bool("TP_COST_ESTIMATION", default=True),
            cost_default_region=e.get("TP_COST_DEFAULT_REGION", "") or "us-east-1",
            termination_grace_period_seconds=_int("TP_TERMINATION_GRACE", 120),
            upload_timeout_seconds=_int("TP_UPLOAD_TIMEOUT", 60),
            download_retries=_int("TP_DOWNLOAD_RETRIES", 3),
            download_retry_delay_seconds=_int("TP_DOWNLOAD_RETRY_DELAY", 5),
            verify_binaries=e.get("TP_VERIFY_BINARIES", "signature"),  # type: ignore[arg-type]
            os=os_name,
            arch=arch,
        )

    @property
    def api_base(self) -> str:
        """`api_url` plus the canonical native prefix.

        ONE producer for a string 33 call sites used to inline. They each wrote
        `f"{cfg.api_url}/api/terrapod/v1/..."`, so moving the runner off the
        deprecated alias meant editing every one of them and the prefix had as
        many producers as there were URLs (#2817).

        Not a plain attribute: `RunnerConfig` is frozen and built from the
        environment, and a derived value belongs with the thing it derives from
        rather than in `from_env`.
        """
        return f"{self.api_url}{NATIVE_PREFIX}"

    @property
    def has_api(self) -> bool:
        """Whether API-backed phases (binary cache, artifact uploads,
        state download) are reachable. False in degenerate test/dev
        invocations that run the entrypoint with no listener context."""
        return bool(self.api_url) and bool(self.run_id)

    @property
    def is_discovery(self) -> bool:
        """An onboarding discovery run (#824 P2). Keyed on the session id, not
        ``phase`` — the run is plan-phase for all infra; only the entrypoint's
        behaviour branch differs."""
        return bool(self.onboard_session_id)
