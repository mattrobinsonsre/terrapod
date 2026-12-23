"""
SQLAlchemy database models for Terrapod.

All models use:
- UUIDv7 primary keys (time-sortable), except users (email PK)
- snake_case column names
- Plural table names
- TIMESTAMPTZ with UTC for all timestamps
- Hard deletes (no soft delete columns)
"""

import uuid
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    or_,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.orm.base import NO_VALUE

from terrapod.crypto.types import EncryptedText


def generate_uuid7() -> uuid.UUID:
    """Generate a UUIDv7 (time-sortable UUID)."""
    import time

    timestamp_ms = int(time.time() * 1000)
    rand_bytes = uuid.uuid4().bytes[6:]

    uuid_bytes = (
        timestamp_ms.to_bytes(6, "big")
        + bytes([0x70 | (rand_bytes[0] & 0x0F)])  # Version 7
        + bytes([0x80 | (rand_bytes[1] & 0x3F)])  # Variant
        + rand_bytes[2:]
    )
    return uuid.UUID(bytes=uuid_bytes)


def now_utc() -> datetime:
    """Get current UTC datetime."""
    return datetime.now(UTC)


class Base(DeclarativeBase):
    """Base class for all models."""

    type_annotation_map = {
        dict[str, Any]: JSONB,
    }


class User(Base):
    """User account model.

    PK is email (natural key). Users are identified by email across all
    authentication providers. Permissions live on roles, not on individual users.
    """

    __tablename__ = "users"

    email: Mapped[str] = mapped_column(String(255), primary_key=True)
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )


class Role(Base):
    """Custom role model for RBAC.

    Only admin-created roles live here. Built-in roles (admin, audit,
    everyone) are defined in terrapod.auth.builtin_roles — not in the database.
    """

    __tablename__ = "roles"

    name: Mapped[str] = mapped_column(String(63), primary_key=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Permissions
    allow_labels: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    allow_names: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    deny_labels: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    deny_names: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    #: Estate-wide grant: the allow side matches EVERY resource on every axis.
    #: Deny rules still win over it, so "everything except the sealed ones"
    #: stays expressible. It does NOT raise the role's capabilities — a role
    #: granting read still grants read, just everywhere.
    #:
    #: Exists because label and name rules are exact-match (no wildcards), so
    #: the only way to cover the estate was a shared label on every workspace —
    #: which fails in the dangerous direction: a workspace created without the
    #: label silently falls outside the role, so an operator believes they have
    #: coverage they do not. An explicit boolean cannot be granted by accident,
    #: which a magic "*" value could — a resource can legitimately be NAMED "*".
    allow_all: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.false()
    )

    # The role's grant is its explicit capability set (#585) — the SINGLE
    # persisted source of truth for enforcement. The legacy hierarchical
    # permission *levels* (workspace/pool/registry/catalog) are NOT stored: they
    # are only an authoring shorthand (expanded into `capabilities` on write) and
    # a derived summary computed on read (terrapod.auth.capabilities). A JSONB
    # list of "<resource>:<verb>" strings; never indexed/unique.
    # server_default mirrors the migration so schemas built from metadata
    # (integration tests, which bypass the ORM Python default on raw inserts)
    # also default to an empty list instead of violating NOT NULL.
    capabilities: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default="[]", nullable=False
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )


class RoleAssignment(Base):
    """Maps (provider, email) pairs to custom role names.

    FK to roles.name ensures only valid custom roles can be assigned.
    Platform roles (admin, audit) go in platform_role_assignments instead.
    """

    __tablename__ = "role_assignments"

    provider_name: Mapped[str] = mapped_column(String(63), primary_key=True)
    email: Mapped[str] = mapped_column(String(255), primary_key=True)
    role_name: Mapped[str] = mapped_column(
        String(63), ForeignKey("roles.name", ondelete="CASCADE"), primary_key=True
    )
    # Optionally pins this assignment to one IdP SUBJECT. The subject is the stable
    # half of an identity: it survives the user changing their email, and an
    # attacker who acquires the address cannot acquire it. NULL means the
    # assignment matches on (provider, email) as it always has -- which is what an
    # operator can actually type, since a `sub` is opaque. Set, it matches ONLY
    # that subject, so an email takeover at the same provider inherits nothing.
    # A restriction on an existing grant rather than a new kind of row, which is
    # why it is not part of the primary key (GHSA-3m8x-ff8g-7x8c).
    subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )


class PlatformRoleAssignment(Base):
    """Admin and audit role assignments.

    Separate from role_assignments (which has FK to custom roles) because
    admin and audit are built-in platform roles with no row in the roles table.
    """

    __tablename__ = "platform_role_assignments"

    provider_name: Mapped[str] = mapped_column(String(63), primary_key=True)
    email: Mapped[str] = mapped_column(String(255), primary_key=True)
    role_name: Mapped[str] = mapped_column(String(63), primary_key=True)
    # Optionally pins this assignment to one IdP SUBJECT. The subject is the stable
    # half of an identity: it survives the user changing their email, and an
    # attacker who acquires the address cannot acquire it. NULL means the
    # assignment matches on (provider, email) as it always has -- which is what an
    # operator can actually type, since a `sub` is opaque. Set, it matches ONLY
    # that subject, so an email takeover at the same provider inherits nothing.
    # A restriction on an existing grant rather than a new kind of row, which is
    # why it is not part of the primary key (GHSA-3m8x-ff8g-7x8c).
    subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )


class APIToken(Base):
    """Long-lived API tokens for terraform CLI and automation.

    Tokens are hashed at rest (SHA-256). The raw token value is only
    returned once at creation time. Lookup by hash on every request
    (indexed column).
    """

    __tablename__ = "api_tokens"

    id: Mapped[str] = mapped_column(String(63), primary_key=True)  # "at-{uuid7}"
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    description: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    # Token kind (#495): interactive (terraform login / UI), service_bound
    # (user-bound automation; perms = min(pinned, owner live)), service_detached
    # (admin-managed M2M; absolute pinned perms; exempt from idle-login rejection).
    kind: Mapped[str] = mapped_column(String(20), nullable=False, default="interactive")
    # Owning identity. NULL <=> detached (no user binding). Bare email string,
    # NOT an FK: SSO users have no `users` row (sso_service: "SSO users are NOT
    # stored in the users table"), so an FK would reject their tokens. Integrity
    # via live role-intersection + idle-login window + local is_active check.
    bound_to: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # The minter (audit). Always set, even for detached (its only creator record).
    created_by: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    # The IdP the owning identity authenticated with, matching
    # `RoleAssignment.provider_name` / `PlatformRoleAssignment.provider_name`.
    # Both assignment tables are keyed (provider, email), but token role
    # resolution used to query on email alone, so a token minted after a login at
    # a weak provider inherited every role assigned to that address under ANY
    # provider, up to platform admin (GHSA-3m8x-ff8g-7x8c). Resolution now joins
    # on this too. NULL means the token predates the column: it resolves to no
    # roles rather than to all of them, because guessing a provider is how the
    # original hole worked.
    identity_provider: Mapped[str | None] = mapped_column(String(63), nullable=True)
    # The IdP subject of the owning identity, where it was known at mint time. Lets a
    # subject-pinned role assignment be matched for a token, not only a session.
    identity_subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Token's own pinned role set (service tokens). Resolved through label-RBAC.
    pinned_roles: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    # Legacy TFE-shaped field, superseded by `kind`. Retained (unread) for
    # response back-compat; dropped in a later release.
    token_type: Mapped[str] = mapped_column(String(20), nullable=False, default="user")
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    # Set by the rotate action; expiry basis = rotated_at or created_at.
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lifespan_hours: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Lifetime in SECONDS, which takes precedence over `lifespan_hours` when set. Added so
    #: a token can express a sub-hour lifetime at all: `lifespan_hours` is an integer column
    #: in hours, so before this an hour was the floor for every token this platform mints --
    #: which is against the whole short-lived-credential argument. NULL on every row written
    #: before it existed, and `token_expires_at` only prefers it when set, so no existing
    #: token's expiry moves. Replacing `lifespan_hours` needs a deprecation window and is a
    #: separate arc (#2890).
    lifespan_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (Index("ix_api_tokens_bound_to", "bound_to"),)


class AgentPool(Base):
    """Named group of runner listeners.

    Workspaces are assigned to an agent pool for execution.
    Pools are created by admins via the API. Listeners join pools
    using join tokens and receive X.509 certificates for auth.
    """

    __tablename__ = "agent_pools"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    name: Mapped[str] = mapped_column(String(63), unique=True, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    # RBAC
    labels: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default="{}", nullable=False
    )
    owner_email: Mapped[str | None] = mapped_column(String(255), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    tokens: Mapped[list["AgentPoolToken"]] = relationship(
        back_populates="pool", passive_deletes=True
    )


class AgentPoolToken(Base):
    """Join token for listener registration.

    SHA-256 hashed at rest. The raw token is only returned once at creation.
    Supports expiry and optional max_uses.
    """

    __tablename__ = "agent_pool_tokens"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    pool_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_pools.id", ondelete="CASCADE"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    description: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    max_uses: Mapped[int | None] = mapped_column(Integer, nullable=True)
    use_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_revoked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    created_by: Mapped[str] = mapped_column(String(255), nullable=False)

    pool: Mapped[AgentPool] = relationship(back_populates="tokens")

    __table_args__ = (Index("ix_agent_pool_tokens_pool_id", "pool_id"),)


# --- Workspace Models ---


#: The ansible-core LINE a workspace selects when it names none (#2154).
#:
#: A **line**, `X.Y`, not a patch — every sibling default is written this way
#: (`default_terraform_version` "1.13", `default_pulumi_version` "3.208",
#: `default_go_version` "1.25"), and here it is load-bearing rather than
#: cosmetic: Terrapod publishes **one execution-environment image per
#: ansible-core line**, tagged by the line, so a value carrying a patch names
#: no image and would have to be reduced before it could select one. A line
#: also keeps the fleet on that line's newest patch as the EE is rebuilt,
#: which a pinned patch would freeze.
#:
#: Deliberately NOT a Helm value. What the line selects is the image a
#: workspace's playbooks run in, which is a per-workspace concern because the
#: line decides which target Pythons are supported; the API's own ansible is a
#: property of the API image and is not configurable at all.
DEFAULT_ANSIBLE_LINE = "2.22"


#: How a configure VERIFIES a host key, and the values are OpenSSH's three
#: behaviours rather than a boolean, because OpenSSH has three and ansible can only
#: express two (#2592).
#:
#: This replaced `ansible_host_key_checking`, a boolean that named ansible's own
#: `HOST_KEY_CHECKING` flag. The rename is the point rather than tidying: a
#: tri-state is not that flag, it is OpenSSH's `StrictHostKeyChecking`, and keeping
#: ansible's name on it would have been a third instance of modelling our own
#: feature on the weaker of the two tools. Ansible defers verification to OpenSSH;
#: so do we, and the setting now says which of OpenSSH's answers we want.
#:
#: * `strict` -- refuse an unknown host and a changed key. The default, and what
#:   the boolean's `true` meant.
#: * `accept-new` -- trust a host on FIRST contact, refuse it if its key later
#:   changes. **Ansible cannot express this at all**, and it is the state a growing
#:   fleet actually wants: approved keys are verified strictly while a host nobody
#:   has pinned yet is still reachable. Without it, declaring one approved key
#:   makes every unpinned ADDRESS in that inventory unreachable, because
#:   `ssh_args` is process-wide.
#: * `off` -- verify nothing. What the boolean's `false` meant.
SSH_HOST_KEY_POLICIES: tuple[str, ...] = ("strict", "accept-new", "off")

#: The default, and it is the behaviour that already existed rather than a new
#: restriction: ansible's own `HOST_KEY_CHECKING` defaults to true, so first
#: contact with an unseen host already failed closed.
DEFAULT_SSH_HOST_KEY_POLICY = "strict"

#: Policy -> the `StrictHostKeyChecking` value OpenSSH takes.
#:
#: TWO copies, not one, and deliberately: `known_hosts_render` carries its own
#: because the runner image installs no SQLAlchemy, so it cannot import this
#: module. `test_known_hosts_render` holds them equal, which is what stops them
#: disagreeing about what `accept-new` means -- the thing a single producer
#: would have given for free and cannot here.
#:
#: This comment used to claim one producer, and named the inventory resolver as
#: the second consumer. Neither half survived: the resolver's host-key
#: relaxation was deleted with the boolean (#2592), so it no longer reads the
#: mapping at all.
SSH_HOST_KEY_POLICY_TO_OPENSSH: dict[str, str] = {
    "strict": "yes",
    "accept-new": "accept-new",
    "off": "no",
}


class Workspace(Base):
    """Terraform workspace — isolates state, variables, and runs."""

    __tablename__ = "workspaces"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    name: Mapped[str] = mapped_column(String(90), nullable=False)
    execution_mode: Mapped[str] = mapped_column(
        String(20), nullable=False, default="local"
    )  # local, agent
    #: Auto-apply (#1274, #2503): never | always | create | create_update.
    #:
    #: The ONE setting. A separate `auto_apply` boolean used to sit beside it as
    #: a projection, which let a caller state a contradiction (`auto_apply =
    #: false` with `auto_apply_mode = "always"`) that resolved towards MORE
    #: automation than was asked for. One column cannot hold a contradiction.
    #:
    #: Read it through `run_service.resolve_auto_apply_mode`, which normalises a
    #: value this release does not recognise to `never` -- the only safe
    #: direction for a setting that applies infrastructure unattended.
    #:
    #: `/api/tfe/v2` still emits an `auto-apply` boolean, derived as
    #: `mode != "never"`: that surface is frozen for `go-tfe` and the cloud
    #: backend. `/api/v1` carries the mode alone.
    auto_apply_mode: Mapped[str] = mapped_column(String(20), nullable=False, default="never")
    execution_backend: Mapped[str] = mapped_column(
        String(20), nullable=False, default="tofu"
    )  # tofu, terraform
    #: The version of whichever engine `execution_backend` names (#1559).
    #: Partial versions resolve to the newest matching release; empty means the
    #: deployment's default for that engine.
    engine_version: Mapped[str] = mapped_column(String(20), nullable=False, default="1.13")
    #: ansible-core for this workspace's configure operations (#2010). A default
    #: overrideable per workspace, following `engine_version` above in every
    #: respect -- including that a bump to the deployment default moves only the
    #: server_default, never existing rows (see `3214ad466305`).
    #:
    #: That consistency is deliberate, and it is also the safer shape. An
    #: ansible-core minor changes behaviour as well as fixing bugs --
    #: deprecations, module changes, collection compatibility -- so a
    #: `helm upgrade` must not silently move an existing workspace onto one.
    #: Moving a fleet is a deliberate act, and bulk update is how.
    #:
    #: Empty means this workspace names no line of its own, which is how a row
    #: predating the column reads -- a restore from an older snapshot, say.
    ansible_version: Mapped[str] = mapped_column(
        String(20), nullable=False, default=DEFAULT_ANSIBLE_LINE
    )
    #: An operator-supplied execution environment, by **label** from
    #: `ansible.execution_environments`, which OVERRIDES `ansible_version`
    #: when set (#2154). Empty is the ordinary case: use the built-in image for
    #: the line above.
    #:
    #: A label rather than an image reference so a workspace cannot name an
    #: arbitrary image, and a separate column rather than an overloaded
    #: `ansible_version` for a measured reason: `is_pypi_version_allowed`
    #: screens only pre-releases, so a label passes it -- and a label named
    #: `2.21` would shadow a real line with no way to tell.
    ansible_execution_environment: Mapped[str] = mapped_column(
        String(100), nullable=False, default=""
    )
    #: The Ansible collections a configure installs, declared on the platform
    #: rather than only in the repository (#1931).
    #:
    #: `ansible-core` ships no collections, so every playbook beyond the
    #: builtins depends on content fetched at run time -- which makes this a
    #: supply-chain declaration, not a convenience. Declared here it is visible
    #: in a plan, governed by workspace RBAC, auditable, and settable across a
    #: fleet by bulk update; left only in the repository it is whatever someone
    #: committed.
    #:
    #: A list of `{"name": "ns.coll", "version": "1.2.3"}`, where `version` is
    #: optional and means "whatever resolves" exactly as it does in ansible's
    #: own `requirements.yml`. Stored as declared -- refused if malformed,
    #: never normalised -- because a provider writes the server's response back
    #: into state.
    #:
    #: **Merged OVER the repository's own requirements**, keyed on collection
    #: name: a workspace entry replaces the repository's entry for the same
    #: collection and every other repository entry stands. The platform is the
    #: later word, the same relationship a workspace variable has to a default
    #: committed in the configuration.
    ansible_collections: Mapped[list[dict[str, str]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default="[]"
    )
    # Terragrunt single-unit support (#534): when enabled the runner invokes
    # `terragrunt` wrapping the tofu/terraform binary (via TG_TF_PATH). Version
    # is partial (e.g. "0.67"), resolved via the binary cache like
    # engine_version; empty → latest stable.
    terragrunt_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    terragrunt_version: Mapped[str] = mapped_column(String(20), nullable=False, default="1.0")
    #: Which operations this workspace HAS: plan/apply, configure, Helm
    #: compare/deploy, or any combination (#1966, #2939). Independent booleans,
    #: and the independence is the point -- every combination is meaningful
    #: except all-false, which is refused at the write boundary rather than
    #: stored (see `workspace_settings.validate_operations`).
    #:
    #: **Booleans rather than an enum or a delimited string**, on the user's
    #: reasoning: a value that has to be parsed and kept in step across the API,
    #: the provider, MCP and the UI gets mistyped into a third meaning
    #: eventually, and a set of booleans cannot be. Reach for booleans over an
    #: enum whenever the states are genuinely independent.
    #:
    #: The defaults ARE the compatibility story -- plan/apply on, configure and
    #: helm off -- so every row that predates each column keeps exactly today's
    #: behaviour with no data step, and both later operations are opt-in.
    #:
    #: **Not surfaced on `/api/tfe/v2`**, which never learns about the other
    #: engines (#1407 §2); and the name `operations` was unavailable there in
    #: any case -- it is TFE's frozen boolean for whether the workspace uses
    #: remote operations, served from `execution_mode` and pinned by the
    #: attribute contract.
    plan_apply_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    configure_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    #: Whether this workspace has the Helm compare/deploy phase PAIR (#2939).
    #:
    #: One boolean for two phases, because they are not independently
    #: meaningful: a compare with no deploy is a diff nobody can act on, and a
    #: deploy with no compare is the unreviewed convergence #2719 exists to
    #: refuse. The pair is the unit, exactly as plan/apply is.
    #:
    #: **It names the tool rather than the phases**, which is the one place this
    #: column reads inconsistently with `configure_enabled`. `deploy_enabled`
    #: would match that spelling and was declined: `deploy` is badly overloaded
    #: here (a Kubernetes Deployment, a Helm release, the second gate's own
    #: capability), and #2719 decision 9 prefers the Helm name over a neutral
    #: abstraction while Helm is the only renderer -- `helm_releases` and
    #: `helm_release_id` are named on the same reasoning.
    #:
    #: Defaults FALSE. A Helm-enabled workspace is a third capability rather
    #: than a run shape (#2719): `phase_sequence` derives the ordered phases
    #: from these booleans, so a workspace declaring only this one has no plan
    #: or apply in its sequence and its compare is claimed out of `queued`
    #: exactly as a plan is.
    helm_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    #: Which run kind is the PRIMARY button on this workspace (#2479).
    #:
    #: `""` is the default and means "today's ordering", which offers the most
    #: complete kind the workspace declares. That is right almost always, and
    #: wrong for a workspace whose Terraform half only maintains the Ansible
    #: inventory: with auto-apply on and `configure_after_apply` off, the
    #: everyday action is Configure, and the composite sits behind the caret.
    #:
    #: An OVERRIDE rather than a replacement. It reorders what the workspace
    #: already offers and can neither add a kind nor remove one, so it cannot
    #: surface a button the API would refuse: a value naming an operation the
    #: workspace does not declare is refused at the write, and one that is
    #: merely unavailable to a particular caller -- or blocked right now, by a
    #: non-default `vcs-ref` -- falls back to the ordering for that caller.
    #:
    #: Stored in the API's own vocabulary (`plan_apply`, not the frontend's
    #: `planApply`), matching `auto_apply_mode`'s `create_update`. `run-kinds.ts`
    #: owns the one mapping to the ids the UI uses.
    default_run_kind: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="", default=""
    )
    #: How a configure STARTS on this workspace (#1974). Both opt-in, both
    #: default off, and neither means anything without `configure_enabled`.
    #:
    #: `auto_configure_enabled`: a push that changes the workspace's Ansible
    #: config root queues a configure, the same shape as a Terraform workspace
    #: auto-planning on a push to its directory. It fires the workspace's
    #: `default_playbook` against its `default_limit`, because a push carries
    #: no run options -- which is also what BOUNDS it: a workspace whose
    #: `default_limit` names a canary group cannot be made to fire wider by a
    #: git push. Deliberately broad where the limit is empty: at scale the
    #: hazard is hosts left unconfigured, not hosts configured, so the controls
    #: are visibility (`?limit=` answers what it would target) and
    #: reversibility (a configure in flight can be cancelled).
    #:
    #: `configure_after_apply`: an apply on this workspace is followed by a
    #: configure ON THE SAME RUN -- the composite.
    #:
    #: **A workspace setting rather than a run attribute, and the reason is the
    #: CLI** (user, 2026-10-22): a remote execution driven from
    #: `tofu`/`terraform` streams the configure's logs, which only works while
    #: the configure belongs to the run the CLI is attached to -- and the CLI
    #: has no way to ask for one, so the workspace is the only place the answer
    #: can live. `_serve_log` closes a phase stream when the RUN is terminal
    #: rather than when the apply ends, so the stream stays open through the
    #: configure with no change to that rule (#1988).
    #:
    #: It is NOT apply-derived targeting, which was declined three times: the
    #: host set comes from the inventory and the limit from `default_limit`,
    #: exactly as for a standalone configure. What the apply decides is only
    #: WHEN, and that ordering is forced by the data flow rather than chosen --
    #: an apply may write inventory rows, so a configure before it would target
    #: a stale host set. A DESTROY apply never chains one: the hosts are what
    #: it just removed.
    #:
    #: `Run.configure_after_apply` carries the same name deliberately. It is
    #: the run's snapshot of this setting, which is `auto_apply_mode`'s own
    #: shape -- the workspace holds the operator's intent and the run records
    #: what it was created under, so the answer survives the setting changing.
    #:
    #: A scheduled configure is a SEPARATE thing from this one and lives in the
    #: `scheduled_configure_*` columns below (#2538): this flag is about a
    #: configure derived from an inventory change, that one is about the
    #: calendar.
    auto_configure_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )

    #: Run a configure on a CALENDAR SCHEDULE (#2538).
    #:
    #: This reverses the 2026-10-22 decision that there is deliberately no
    #: scheduled configure, and why it was reversed is worth keeping. The
    #: original objection was to "a second scheduling vocabulary beside drift
    #: detection's" -- a design-surface argument. What beat it is a migration
    #: one: AWX schedules job templates as a first-class feature, so a team
    #: moving off it arrives with schedules they depend on, and "stand up your
    #: own cron" is a materially worse answer for them than for a greenfield
    #: user.
    #:
    #: CRON rather than drift detection's interval, which is the deliberate
    #: part. An interval cannot express "every Tuesday at 02:00" -- it drifts
    #: against the wall clock and is anchored to whenever it was enabled. AWX
    #: schedules are calendar-anchored, so an interval here would be the "thin
    #: version that misses the one property a team needs" the issue warns
    #: about: support in name only. The cost is accepted knowingly, because it
    #: IS the second vocabulary that was objected to.
    #:
    #: Drift detection is NOT moved to cron with it, and that is a decision
    #: rather than an omission. The two answer different questions: drift asks
    #: "how stale may my view of reality be", which is a duration, and a
    #: schedule asks "when do I want this to happen", which is a calendar.
    scheduled_configure_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )
    #: A five-field cron expression, read in `scheduled_configure_timezone`.
    #: Stored exactly as supplied -- validated, never normalised, so what an
    #: operator reads back is what they wrote.
    scheduled_configure_cron: Mapped[str] = mapped_column(
        String(200), nullable=False, server_default="", default=""
    )
    #: The IANA zone the expression is read in. UTC by default, because a
    #: schedule with no zone is one that moves twice a year without anybody
    #: deciding that it should.
    scheduled_configure_timezone: Mapped[str] = mapped_column(
        String(64), nullable=False, server_default="UTC", default="UTC"
    )
    #: When the schedule last FIRED, which the next occurrence is computed from.
    #: Replicated with the rest of the workspace, so a promoted node does not
    #: re-fire every schedule at once -- the argument the replication registry
    #: already makes for `drift_status`.
    scheduled_configure_last_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    #: Force a derived configure to target EVERY host rather than just the ones
    #: an inventory change affected (#2229).
    #:
    #: Narrowing is the default, and it is conditioned on the thing that actually
    #: justifies breadth: new playbook or role code must reach every host, while
    #: a changed HOST is no reason to touch the others. So a derived configure
    #: narrows when the ansible code under `config_directory` is unchanged since
    #: the last successful configure, and goes wide when it moved.
    #:
    #: This flag is the override, and it widens. That direction is deliberate --
    #: a flag someone forgets leaves them configuring more, not less.
    configure_all_hosts: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )
    configure_after_apply: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )

    #: How a configure run verifies the SSH host keys of the hosts it targets:
    #: `strict`, `accept-new` or `off`. See `SSH_HOST_KEY_POLICIES`.
    #:
    #: **It is delivered through the run's own ssh anchor, which nothing in the
    #: inventory can beat, and that is a deliberate change from the boolean this
    #: replaced.** That boolean was emitted as an `ansible_ssh_common_args`
    #: variable on `all` precisely SO a host variable could beat it -- a host
    #: re-enabling verification over a workspace-level relaxation was the only
    #: per-host exception available when the choice was all-or-nothing.
    #:
    #: `accept-new` is what makes that override unnecessary, which is why losing it
    #: is a trade rather than a regression: the mixed case is now expressible at
    #: the workspace -- pinned hosts verified strictly, unpinned ones reachable on
    #: first contact -- instead of needing a per-host escape from a blunt setting.
    #: And a trust anchor a host variable can override is not an anchor; measured,
    #: `ANSIBLE_SSH_ARGS` lands FIRST in argv and OpenSSH takes the first `-o` for
    #: each parameter, which is what makes this authoritative at all.
    ssh_host_key_policy: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        server_default=DEFAULT_SSH_HOST_KEY_POLICY,
        default=DEFAULT_SSH_HOST_KEY_POLICY,
    )

    #: Permit ansible's `auto` inventory plugin -- a declared plugin config, a
    #: YAML file carrying a top-level `plugin:` key -- ON THE RUNNER (#2033).
    #:
    #: **The API never runs one, in either state.** #1970's measured objection
    #: was entirely about WHERE the code runs: an inventory plugin is arbitrary
    #: code, and the API pod's environment holds the database URL, the token
    #: signing key, the KEK, the Redis URL and the pod's cloud identity. A runner
    #: Job has none of those, and it already executes the operator's playbook,
    #: which is strictly more powerful. So permitting one THERE concedes nothing
    #: that running the playbook has not already conceded.
    #:
    #: Off means a plugin source is REFUSED BY NAME rather than resolving
    #: partially -- a short host set read as the truth is the failure this whole
    #: surface exists to prevent. On means the API SKIPS it and says so per
    #: source, and the runner re-resolves and is authoritative.
    dynamic_inventory_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )

    #: Permit ansible's `script` inventory plugin -- an EXECUTABLE inventory
    #: script -- on the runner (#2033). Separate from `dynamic_inventory_enabled`
    #: deliberately, so an operator can take declared plugins without also
    #: permitting arbitrary executables.
    #:
    #: A declared plugin config is inspectable: it names a collection we can pin
    #: and install, and its `plugin:` key is what the API detects. A script has
    #: none of that -- no config to read, nothing to pin -- so the two are not
    #: one decision even though #1970's argument covers both.
    #:
    #: On the runner the ENVIRONMENT is the only control: `_safe_extract` uses
    #: `set_attrs=True`, so a committed executable arrives executable and the
    #: API-side exec-bit strip never reaches it. Measured.
    inventory_scripts_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )

    #: The inventory equality token the last auto-configure was created for
    #: (#2224). Server-managed, and never a setting: an operator sets
    #: `auto_configure_enabled`; this is how the platform remembers what it has
    #: already acted on, which is why it is in `NEVER_BULK_SETTABLE`.
    #:
    #: Compared against `inventory_resolve.platform_rev`, a COUNT and a maximum
    #: `updated_at` per contributing table. The count is what makes a DELETE
    #: visible, so "any inventory change" covers removing a host from a group --
    #: which a timestamp-only stamp would serve straight past.
    #:
    #: Written at run CREATION rather than on success, deliberately: one change
    #: produces one run, and a configure that keeps failing does not re-fire for
    #: ever against an inventory that has not moved. Retrying a failure is
    #: #1930's question, not this one.
    auto_configure_inventory_stamp: Mapped[str | None] = mapped_column(String(64), nullable=True)

    working_directory: Mapped[str] = mapped_column(String(500), nullable=False, default="")

    #: The Ansible config root -- `ansible.cfg`, playbooks, `roles/`,
    #: `group_vars/`, `host_vars/` -- relative to the configuration version's
    #: root (#1929), with `""` meaning that root. `working_directory`'s exact
    #: shape, deliberately: it is a PATH and carries no capability meaning.
    #:
    #: #1929 shipped it nullable, with NULL standing for "this workspace has no
    #: configure operation". That made one column mean both a location and a
    #: capability, and left `""` and NULL as two different things for a path
    #: whose natural default is the root of the tree it is relative to. The
    #: declaration is `configure_enabled` above (#1966); this is just where the
    #: configure operation's files are.
    #:
    #: It is also the resolver's and the executor's **working directory**, which
    #: is load-bearing twice over: `group_vars`/`host_vars` are found at the cwd
    #: as well as inside the inventory directory, and relative paths in
    #: `ansible.cfg` resolve against the cwd rather than against the config file.
    config_directory: Mapped[str] = mapped_column(String(500), nullable=False, default="")

    #: Inventory sources, in order, each a file OR a directory, relative to
    #: `config_directory` (#1929).
    #:
    #: A LIST because `inventory` in `ansible.cfg` is `type: pathlist` and the
    #: order is precedence -- a later source wins per variable -- so reading one
    #: entry would resolve a partial inventory and silently change the
    #: operator's merge. Entries may name a FILE because ansible's own
    #: documented layout puts `production` and `staging` side by side: pointing
    #: at the containing directory instead MERGES them, which for a staging
    #: workspace means holding production hosts.
    #:
    #: Empty defaults to the operator's own `ansible.cfg` `inventory` pathlist
    #: at resolution time, so the common case needs no configuration and our
    #: `-i` cannot disagree with what ansible itself would do.
    inventory_paths: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)

    #: The playbook a configure runs when the run names none (#1929).
    #:
    #: `vcs_branch`/`vcs-ref` in its exact shape: the workspace carries the
    #: default, a run may name something else, and nobody is prompted. Hitting
    #: Configure runs this against `default_limit`.
    default_playbook: Mapped[str] = mapped_column(String(500), nullable=False, default="")

    #: The default `--limit` for a configure; empty is the whole inventory.
    #:
    #: `--limit` is a run option in the shape of `-target` -- both narrow what
    #: the operation touches, both optional -- and this is its workspace
    #: default. It matters more than it looks: measured, 96 of 180 plays in a
    #: production repository target `hosts: all`, so targeting really is done
    #: per run rather than in the playbook.
    default_limit: Mapped[str] = mapped_column(String(500), nullable=False, default="")

    #: The playbooks this workspace may run, or `[]` for no restriction (#2527).
    #:
    #: An ALLOW-LIST over the `playbook` run option, in the same relationship to
    #: it that `hard_limit` has to `--limit`: the option stays a run option and
    #: keeps its workspace default, and this bounds what it may name. It is not
    #: a definition model -- there is nothing per playbook here, no credentials,
    #: no limit, no variables -- which is what separates it from #1971.
    #:
    #: Empty is OPEN, not closed. Every workspace that exists has no list, so
    #: reading absence as "nothing may run" would stop every configure on the
    #: deployment at upgrade; the field is opt-in and an empty list is exactly
    #: today's free-text behaviour.
    #:
    #: Entries are repo-relative paths under `config_directory`, the same root
    #: `inventory_paths` resolves against.
    playbooks: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default="[]"
    )

    #: A `--limit` no run may escape; empty is no ceiling (#2451).
    #:
    #: Deliberately NOT `default_limit` with a second meaning. A default is an
    #: operator convenience a run is entitled to override -- and overrides it
    #: does: `engines/terraform.py` reads `ansible-limit OR default-limit`, so a
    #: run that carries its own limit replaces the default outright and can
    #: target any host in the resolved inventory. That is correct for a default
    #: and useless as a control, which is why this is a second column rather
    #: than a flag on the first: one column carrying both meanings makes "may a
    #: run override this?" unanswerable.
    #:
    #: Combined with whatever limit the run ends up with by INTERSECTION, so a
    #: run may narrow within it and none may widen past it. Empty on either side
    #: means that side adds nothing.
    #:
    #: It bounds every path uniformly, including the three `default_limit`
    #: already bounds -- a push-triggered configure, a derived one, a composite.
    #: Intersecting an already-narrower limit is a no-op, so uniform is cheaper
    #: than special-casing and leaves nothing to reason about.
    hard_limit: Mapped[str] = mapped_column(String(500), nullable=False, default="")

    #: The Pulumi stack this workspace is, when it is one (#1570). NULL for
    #: Terraform, and for any Pulumi workspace created before this column.
    #:
    #: Stored rather than parsed out of the `project::stack` name because the
    #: lookups that need it are SQL `WHERE` clauses -- autodiscovery's
    #: reuse-by-directory and the lifecycle service's resolve-directory-to-
    #: workspace. A Pulumi directory normally holds several stacks, so those
    #: queries match several rows on the directory alone; splitting a name in
    #: SQL is neither portable nor safe, and a rename would silently change
    #: what the destroy path believes it is looking at.
    stack: Mapped[str | None] = mapped_column(String(255), nullable=True)
    locked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    lock_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Why the workspace is locked and who locked it (#1705). Set when a lock is
    # taken, cleared when it is released, and only reported while `locked` is
    # true — a lock released by a path that does not clear them never shows a
    # stale reason.
    lock_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    locked_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # The agent pools this workspace's runs may execute on (#1085, #1087).
    # A FLAT set: every pool in it is equally eligible to claim a run — there is
    # no primary and no dispatch preference. `ordinal` is display order only.
    #
    # A mapping table rather than columns, because both sides are real foreign
    # keys: deleting a pool detaches it from every workspace by CASCADE, with no
    # application-side sweeping to forget. Resolve via
    # `pool_set.workspace_pool_ids()` rather than walking the links by hand.
    agent_pool_links: Mapped[list["WorkspaceAgentPool"]] = relationship(
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="WorkspaceAgentPool.ordinal",
    )
    resource_cpu: Mapped[str] = mapped_column(String(20), nullable=False, default="1")
    resource_memory: Mapped[str] = mapped_column(String(20), nullable=False, default="2Gi")

    #: The Ansible execution-environment sidecar's own request (#2154), with
    #: limits computed at 2x exactly as the pair above. Separate from them
    #: because the two containers do different work: the orchestrator runs
    #: tofu, and the EE runs ansible against however many hosts the inventory
    #: resolves to, so one pair cannot size both.
    #:
    #: `""` means the deployment default (`api.config.default_ee_resource_*`),
    #: resolved by `workspace_settings.effective_ee_resources` at run creation
    #: and snapshotted onto the run. An empty string is a value, not an
    #: absence -- it means "inherit" -- so only the key being absent from a
    #: request falls through to this column default.
    ee_resource_cpu: Mapped[str] = mapped_column(String(20), nullable=False, default="")
    ee_resource_memory: Mapped[str] = mapped_column(String(20), nullable=False, default="")

    #: How many operations the engine performs at once (#1431). One setting for
    #: every engine: `-parallelism` for terraform/tofu, `--parallel` for Pulumi,
    #: `forks` for Ansible. The unit differs — the first two count concurrent
    #: resource operations, Ansible counts hosts — so the docs say which; what is
    #: shared is that this is the knob converting the workspace's CPU and memory
    #: allocation above into actual load.
    #:
    #: 10 because that is terraform's own default, so adding this column changed
    #: no existing workspace's behaviour. Held explicitly rather than left to the
    #: engine because Pulumi derives its default from the CPU count, and here CPU
    #: is itself a per-workspace setting — so resizing a runner would otherwise
    #: silently change concurrency, with nothing in the configuration saying so.
    #:
    #: Means the PLAN/APPLY phase specifically, and keeps the bare name because
    #: it cannot be renamed: `parallelism` is a frozen attribute on
    #: `tfe_v2._workspace_json` — which `go-tfe` parses — and a typed field on
    #: three go-terrapod structs. The configure phase has its own, below.
    parallelism: Mapped[int] = mapped_column(Integer, nullable=False, default=10)
    #: The same question for the CONFIGURE phase: ansible's `forks` (#2499).
    #:
    #: Split from the pair above on the same axis the EE's resources already
    #: are, and for the same reason. `parallelism` describes itself as the knob
    #: converting "the workspace's CPU and memory allocation above into actual
    #: load" — and since #2475 that is TWO allocations in two containers, so one
    #: number cannot convert both. By default the EE is sized at HALF the
    #: orchestrator (`500m`/`1Gi` against `1`/`2Gi`), and was then asked for the
    #: same concurrency.
    #:
    #: The quantities are bounded by different things, which is why one value is
    #: not right for both: plan/apply counts concurrent resource operations and
    #: is capped in practice by the provider's rate limit, while a configure
    #: counts concurrent HOSTS and is capped by the EE's own CPU and memory.
    #:
    #: `NULL` means inherit `parallelism`, so no existing workspace changed when
    #: this arrived. **Not `0` as the inherit marker**: `validate_parallelism`
    #: rejects `0` deliberately, because terraform reads `-parallelism=0` as "no
    #: limit", and reusing it here would make one setting's inherit marker
    #: another's unbounded.
    configure_parallelism: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    #: The named storage location holding this workspace's objects; `NULL` is
    #: `default`. Set at creation and never changed.
    storage_location: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    # Per-workspace cloud identity (#1901). **The workspace's OVERRIDE**, merged
    # over the deployment catalogue in `api.config.auth.oidc_issuer.audiences` —
    # see `services/cloud_identity_resolver.py`. Keyed on the provider name as
    # the configuration writes it, optionally with an alias
    # (`aws`, `vault`, `vault.eu`), each value the audiences for that one target.
    #
    # A map rather than a flat list because **one token is minted per target,
    # each carrying only that target's audience**: a token audienced for two
    # targets is replayable between them, and AWS refuses a multi-valued `aud`
    # outright (its `aud` condition key maps to `azp` when present, and the real
    # claim is exposed as `oaud`). A list *within* one entry is the deliberate
    # "these are interchangeable" statement, which is safe for a Vault-like
    # consumer whose `bound_audiences` intersects and unsafe for AWS — Terrapod
    # cannot tell which, so the docs say one audience per entry is the norm.
    #
    # Empty here does NOT mean "mints nothing": the catalogue still applies.
    # A workspace mints nothing only when the resolved merge is empty, in which
    # case its runs authenticate with the agent pool's own ServiceAccount
    # exactly as before — the permanent fall-through, not a degraded state.
    #
    # Nothing cloud-specific lives here on purpose. The audience is the one value
    # every federation target names for itself (`sts.amazonaws.com`,
    # `api://AzureADTokenExchange`, whatever a Vault role's `bound_audiences`
    # says), and which provider maps to which audience is entirely the
    # operator's — Terrapod assumes none of it.
    oidc_audiences: Mapped[dict[str, list[str]]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default="{}"
    )

    # RBAC
    labels: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    owner_email: Mapped[str] = mapped_column(String(255), nullable=False, default="")

    # VCS integration
    vcs_connection_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("vcs_connections.id", ondelete="SET NULL"),
        nullable=True,
    )
    vcs_connection: Mapped["VCSConnection | None"] = relationship(
        "VCSConnection", foreign_keys=[vcs_connection_id], lazy="joined"
    )
    vcs_repo_url: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    vcs_branch: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    vcs_last_commit_sha: Mapped[str] = mapped_column(String(40), nullable=False, default="")

    # VCS polling health.
    #
    # `vcs_last_polled_at` advances only on a SUCCESSFUL poll, so on its own it
    # cannot tell "not due yet" from "failing every cycle" — both look like a
    # timestamp that stopped moving. `vcs_last_attempted_at` is stamped at the
    # top of every poll before anything can fail, so a monitor can alert on
    # `attempted_at - polled_at > threshold` and catch a stall even when the
    # error field was never written (#1089).
    vcs_last_polled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    vcs_last_attempted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    vcs_last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    vcs_last_error_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # tfvars files — passed to runner as -var-file arguments
    var_files: Mapped[list[str]] = mapped_column(
        ARRAY(String(500)), nullable=False, server_default="{}"
    )

    # VCS trigger prefixes — directories that trigger runs (overrides working_directory filtering)
    trigger_prefixes: Mapped[list[str]] = mapped_column(
        ARRAY(String(255)), nullable=False, server_default="{}"
    )

    # VCS workflow mode — see #282 + docs/vcs-workflows.md
    # - merge_then_apply (default, TFE/HCP standard): PR runs are speculative;
    #   apply happens against the merged commit on the default branch.
    # - apply_then_merge (Atlantis standard, opt-in): PR runs are full
    #   plan-and-apply with saved tfplan; apply runs against the PR head and
    #   the user drives apply via PR comments.
    vcs_workflow: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="merge_then_apply", default="merge_then_apply"
    )

    # Whether a pull request opened from a FORK may trigger a speculative plan.
    #
    # OFF by default (GHSA-gp5w-76rw-c452). The control itself shipped in v1.7.7
    # and v1.8.2 defaulting ON, because a patch must not stop a fork pull request
    # that plans today; v1.9.0 flips the default for NEW rows and deliberately does
    # not rewrite existing ones, so an operator upgrading audits rather than being
    # surprised. A plan executes the PR
    # author's code — provider configuration, `external` data sources,
    # `local-exec` — with everything the run receives: env-category secrets,
    # sensitive variables, Vault-resolved values, minted git credentials and the
    # Job's cloud workload identity. There is no meaningful subset to hand it
    # instead, because a plan needs the credentials to refresh state and the
    # variables to evaluate the config at all.
    #
    # For a same-repository PR that is fine and is the entire point of the
    # product: the author already has write access, can already get code
    # applied by merging, and plan-on-PR is the safety property Terrapod
    # exists to provide. Gating them would ask a reviewer to merge blind.
    #
    # A fork author is outside that boundary. They have no write access and
    # cannot merge, so a speculative plan is the only path by which their code
    # ever runs against these credentials. An operator who genuinely wants fork
    # PRs planned — a public module repository taking community contributions,
    # with a workspace holding nothing worth stealing — turns it on here, the
    # same shape as naming a loopback destination in
    # `outbound_requests.allowed_hosts`.
    allow_fork_pr_plans: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )

    # Auto-merge after apply succeeds. Available in both modes; primary use is
    # apply_then_merge. When all PR-affected workspaces meet their per-mode
    # required state, the merge fires via the VCS provider's merge API.
    auto_merge: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )
    auto_merge_strategy: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="merge", default="merge"
    )  # merge, squash, rebase

    # Plan expiry (#646): an apply-capable run that has sat in `planned` longer than
    # this TTL (from plan_finished_at) can no longer be applied — it is auto-discarded
    # and must be re-planned. NULL / 0 = disabled (default) = current behaviour.
    plan_expiry_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Drift detection
    drift_detection_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    drift_detection_interval_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, default=86400
    )
    drift_last_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    drift_status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=""
    )  # "", "no_drift", "drifted", "errored"
    # The run that produced the current `drift_status`. Lets the workspace-list
    # UI link the Drifted / Errored badge straight to the run, instead of the
    # operator hunting through the runs list. Plain nullable UUID, no FK — a
    # later artifact-retention sweep may delete the run row, and we don't want
    # that to break workspace deletion via cascade. The UI handles a 404 on the
    # click-through gracefully.
    drift_latest_run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # Per-workspace allowlist of resource-address + attribute-path glob
    # patterns (#482). When a drift run reports `has_changes=True`, every
    # changed attribute is matched against this list before drift_status
    # is computed. If every change matches a rule → drift_status=no_drift.
    # Empty list (default) means classic behaviour: every change counts
    # as drift. Examples:
    #   "aws_iam_role.foo.tags.Environment"   (single attr on one resource)
    #   "module.eks*.argocd_cluster.*.config.tls_client_config.ca_data"
    #   "aws_autoscaling_group.workers[*]"   (any change to any workers[i])
    drift_ignore_rules: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default="[]", default=list
    )

    # Security scanning (#1036) — a deterministic Checkov/Trivy IaC-misconfig
    # scan stage on the plan JSON, per-run results in SecurityScanResult.
    #   off       — the scan is skipped
    #   advisory  — scan runs and findings surface, but NEVER block or wait;
    #               the run applies as soon as the plan completes (findings land
    #               moments later via the same plan Job's interim-POST pattern)
    #   enforced  — the run WAITS for the scan and findings ≥ threshold BLOCK
    #               apply (admin-override-able), exactly like a mandatory OPA
    #               policy
    # Default is `advisory` (valuable + non-blocking → on by default, like cost
    # estimation; the scanners ship prebuilt checks so there's no authoring
    # barrier). A workspace may opt out with `off`; there is no platform-wide
    # Helm switch — enablement is purely per-workspace.
    security_scan_enforcement: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="advisory", default="advisory"
    )
    # Which engine(s) run: checkov | trivy | both (union of findings, deduped).
    security_scan_engine: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="checkov", default="checkov"
    )
    # Minimum severity that BLOCKS under `enforced`: critical > high > medium >
    # low. A finding whose severity is unknown (e.g. Checkov OSS reports none)
    # fails closed — it counts as blocking, so an enforced gate can't be evaded
    # by an unclassified finding.
    security_scan_severity_threshold: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="high", default="high"
    )
    # Rule ids to skip (Checkov check ids like CKV_AWS_24 / Trivy AVD ids) —
    # silence false-positives or rules irrelevant to this workspace.
    security_scan_skip_rules: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default="[]", default=list
    )

    # State divergence — set when an apply Job succeeds but state upload fails
    state_diverged: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")

    # Slack app run notifications (#556): channel this workspace's interactive
    # approval / auto-apply / errored / drift messages post to. Only used when
    # the Slack app is enabled.
    #
    # **Empty means INHERIT `slack.default_channel`, not silence (#2885).** It
    # meant silence until a deployment-wide default existed, because with no
    # default to fall through to the two are the same thing. They part company
    # the moment an operator sets one, and empty takes the reading
    # `engine_version_attr` already gives it: "an empty string is a value, not an
    # absence: it means the deployment's default". Resolve through
    # `workspace_settings.effective_slack_channel` -- never read this column
    # directly, or a workspace that inherits reads as one that posts nothing.
    slack_channel: Mapped[str] = mapped_column(String(128), nullable=False, server_default="")

    # Which run events reach the channel (#2865). NULL means inherit
    # `slack.default_triggers`, and an empty list means this workspace posts no
    # events -- the `configure_parallelism` shape, because `[]` is a meaningful
    # thing to say about a list and so cannot double as "unset". A list is
    # validated against `SLACK_TRIGGERS`; anything outside it could never fire.
    slack_triggers: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)

    # The per-workspace off switch (#2885). FALSE silences this workspace
    # whatever the deployment default says.
    #
    # It exists because the column above changed meaning: clearing the channel
    # used to be how you silenced one workspace, and now it is how you opt into
    # the default. Without this the change would REMOVE that capability rather
    # than move it, which a release must not do -- so this is the thing that
    # keeps #2885 additive. A boolean rather than a sentinel channel value,
    # deliberately: a switch cannot be mistyped into a third meaning.
    slack_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")

    # AI plan summary (#401). `ai_summary_mode` is a three-state opt-in:
    # - "default": follow the global ai_summary.enabled toggle
    # - "enabled": always summarise (no-op if global is disabled — the UI
    #   does not offer this state when global is off)
    # - "disabled": never summarise, even when global is enabled
    # `ai_summary_context` is workspace-specific facts added as the last
    # layer of context before the plan JSON; it is ADDITIVE to the global
    # fleet_context rather than replacing it.
    ai_summary_mode: Mapped[str] = mapped_column(
        String(10), nullable=False, server_default="default", default="default"
    )
    ai_summary_context: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", default=""
    )
    # AI policy gate (#1766). Same three states as `ai_summary_mode`, but with
    # one deliberate asymmetry that is a security property rather than an
    # oversight: **"disabled" does not switch off a MANDATORY gate.** A
    # fleet-wide blocking control that any workspace admin could turn off is not
    # a control -- it is the same shape of hole as a `plan_only` run applying
    # past a mandatory policy set. "disabled" therefore opts out of an
    # *advisory* verdict only; `ai_policy_service.gate_applies_to` is the one
    # place that decides, and its tests pin both directions.
    ai_policy_mode: Mapped[str] = mapped_column(
        String(10), nullable=False, server_default="default", default="default"
    )
    #: Hold this workspace's failed runner pods open for inspection (#1764).
    #: How long is the deployment's call (`runners.debugLingerSeconds`), not
    #: the workspace's: the pod keeps the run's auth token and its decrypted
    #: tfvars for that window.
    debug_mode: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )

    # Autodiscovery lifecycle (#314). lifecycle_state: active (normal) |
    # pending_deletion (origin dir/PR gone — needs explicit operator
    # action; NEVER auto-destroyed) | archived (soft-deleted after a
    # successful opt-in destroy, or a never-applied orphan auto-cleaned).
    lifecycle_state: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="active", default="active"
    )
    lifecycle_reason: Mapped[str] = mapped_column(
        String(500), nullable=False, server_default="", default=""
    )
    # The PR that materialised this autodiscovered workspace (NULL for
    # non-autodiscovered or initial-scan-created). Lets the poller
    # reconcile when that PR is closed-unmerged / no longer matches.
    autodiscovery_pr_number: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Autodiscovery — set when this workspace was auto-created by an
    # AutodiscoveryRule rather than manually. Used to attribute
    # workspaces in the audit log and to skip re-creation on subsequent
    # poll cycles.
    autodiscovery_rule_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("autodiscovery_rules.id", ondelete="SET NULL"),
        nullable=True,
    )

    # Service Catalog provenance (#535). Set when this workspace was
    # provisioned from a catalog item — the workspace IS the instance. A
    # workspace is "catalog-managed" iff catalog_item_id is not NULL: such
    # workspaces are admin-managed (non-admins act on them only through the
    # catalog API). catalog_version_pin NULL = float (track latest module
    # version via the module_workspace_link); set = pinned. catalog_input_values
    # is the (sensitive-redacted) snapshot of the provision form values.
    catalog_item_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("catalog_items.id", ondelete="SET NULL"),
        nullable=True,
    )
    catalog_version_pin: Mapped[str | None] = mapped_column(String(63), nullable=True)
    catalog_input_values: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    # A publish that cannot safely update a floating root leaves its inputs unchanged.
    # Only the version and a non-sensitive reason code are exposed to consumers.
    catalog_update_block: Mapped[dict[str, str] | None] = mapped_column(JSONB, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    state_versions: Mapped[list["StateVersion"]] = relationship(
        back_populates="workspace", cascade="all, delete-orphan"
    )
    variables: Mapped[list["Variable"]] = relationship(
        back_populates="workspace", cascade="all, delete-orphan"
    )
    runs: Mapped[list["Run"]] = relationship(
        back_populates="workspace", cascade="all, delete-orphan"
    )
    #: Which IaC engine this belongs to (#1407). NOT `execution_backend`, which
    #: picks the *binary* within the Terraform family (tofu vs terraform); this
    #: names the family itself. A server default means every pre-existing row is
    #: correct with no backfill, and an older replica mid-rollout never reads a
    #: value it cannot interpret.
    engine: Mapped[str] = mapped_column(
        String(20), nullable=False, default="terraform", server_default="terraform"
    )
    #: Pulumi only (#1553): save the preview's plan and bind the update to it
    #: (`preview --save-plan` / `up --plan`). Off by default, because Pulumi's
    #: update plans are still experimental upstream; unbound, the update is a
    #: plain `pulumi up`, as Pulumi is normally run.
    pulumi_bind_plan: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.false()
    )

    __table_args__ = (
        sa.UniqueConstraint("name", name="uq_workspaces"),
        Index(
            "ix_workspaces_storage_location",
            "storage_location",
            postgresql_where=sa.text("storage_location IS NOT NULL"),
        ),
    )


@sa.event.listens_for(Workspace.storage_location, "set")
def _storage_location_is_fixed(
    target: Workspace, value: Any, oldvalue: Any, _initiator: Any
) -> None:
    """A stored workspace keeps its location: its objects and every cached lookup depend on it."""
    state = sa.inspect(target)
    if state.transient or state.pending:
        return
    # An expired or unloaded value cannot be compared, so it is refused rather than trusted.
    #
    # `NO_VALUE` alone, deliberately. This read `(NO_VALUE, NEVER_SET)`, and
    # `NEVER_SET is NO_VALUE` -- SQLAlchemy 2.0 collapsed the two into one member
    # of `LoaderCallableStatus` and kept the old name as an alias, so the second
    # arm could never match anything the first did not. It is not merely
    # redundant: the alias is deprecated, and a 2.1 that drops it breaks the
    # import at the top of this module, which is application start-up rather
    # than a failure at this line (#2623).
    unknown = oldvalue is NO_VALUE
    if unknown or (value or "default") != (oldvalue or "default"):
        raise ValueError("storage-location cannot be changed after the workspace is created")


class StateVersion(Base):
    """Versioned Terraform state for a workspace.

    State data (JSON) is stored in object storage at
    state/{workspace_id}/{serial}.json. This table tracks metadata.
    """

    __tablename__ = "state_versions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    serial: Mapped[int] = mapped_column(Integer, nullable=False)
    lineage: Mapped[str] = mapped_column(String(63), nullable=False, default="")
    # `md5` is part of the TFE/go-tfe state-version contract and is kept for
    # compatibility. `sha256` is Terrapod-internal and is the hash used for
    # the state-divergence equality check (an md5 collision must not be able
    # to suppress a genuine divergence flag). Nullable/empty for rows written
    # before the column existed — the divergence check falls back to md5 then.
    md5: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default="")
    state_size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: How many resources this version records, when the writer counted them
    #: (#1568). NULL means "not counted", which is every version written before
    #: this existed and every Terraform one — distinct from a genuine zero, so
    #: `pulumi stack ls` can say nothing rather than claim an empty stack.
    #:
    #: Stored rather than derived because the alternative is decrypting and
    #: parsing every stack's whole deployment to print one number in a list.
    resource_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )

    workspace: Mapped[Workspace] = relationship(back_populates="state_versions")

    __table_args__ = (
        sa.UniqueConstraint("workspace_id", "serial", name="uq_state_versions"),
        Index("ix_state_versions_workspace_id", "workspace_id"),
        Index("ix_state_versions_run_id", "run_id"),
    )


# --- Registry Models ---


class RegistryModule(Base):
    """Top-level module entity in the private registry.

    Identified by (namespace, name, provider).
    """

    __tablename__ = "registry_modules"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    namespace: Mapped[str] = mapped_column(String(63), nullable=False)
    name: Mapped[str] = mapped_column(String(63), nullable=False)
    provider: Mapped[str] = mapped_column(String(63), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    labels: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    owner_email: Mapped[str] = mapped_column(String(255), nullable=False, default="")

    # VCS source tracking
    source: Mapped[str] = mapped_column(String(20), nullable=False, default="upload")
    vcs_connection_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("vcs_connections.id", ondelete="SET NULL"),
        nullable=True,
    )
    vcs_repo_url: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    #: Path of the module within its repository — the `//subdir` of a
    #: Terraform/OpenTofu source (#1583). Empty for a module at the repository
    #: root, which every module was before this existed.
    subdirectory: Mapped[str] = mapped_column(
        String(500), nullable=False, default="", server_default=""
    )
    #: The module autodiscovery rule that registered this module, if any
    #: (#1584). Deleting the rule leaves the module; the reference goes NULL.
    module_autodiscovery_rule_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "module_autodiscovery_rules.id",
            ondelete="SET NULL",
            name="fk_registry_modules_module_autodiscovery_rule",
        ),
        nullable=True,
    )
    vcs_branch: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    vcs_tag_pattern: Mapped[str] = mapped_column(String(255), nullable=False, default="v*")
    vcs_last_tag: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    vcs_last_pr_shas: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    versions: Mapped[list["RegistryModuleVersion"]] = relationship(
        back_populates="module", cascade="all, delete-orphan"
    )
    workspace_links: Mapped[list["ModuleWorkspaceLink"]] = relationship(
        back_populates="module", cascade="all, delete-orphan"
    )

    __table_args__ = (
        sa.UniqueConstraint("namespace", "name", "provider", name="uq_registry_modules"),
        # One registration per subdirectory of a repository. Partial, so root
        # modules (empty subdirectory) are as unconstrained as they always were.
        Index(
            "uq_registry_modules_repo_subdirectory",
            "vcs_repo_url",
            "subdirectory",
            unique=True,
            postgresql_where=sa.text("subdirectory <> ''"),
        ),
    )


class RegistryModuleVersion(Base):
    """Semver version of a registry module, backed by a tarball in object storage."""

    __tablename__ = "registry_module_versions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    module_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("registry_modules.id", ondelete="CASCADE"),
        nullable=False,
    )
    version: Mapped[str] = mapped_column(String(63), nullable=False)
    upload_status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    vcs_commit_sha: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    vcs_tag: Mapped[str] = mapped_column(String(255), nullable=False, default="")

    inputs: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    outputs: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    # Why the interface above could not be read, or None when it was (#1707).
    # Without it a failed parse stored `[]`, which reads as a module that
    # genuinely declares nothing. Set on failure, cleared on success, by every
    # writer of `inputs`/`outputs`.
    interface_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    module: Mapped[RegistryModule] = relationship(back_populates="versions")

    __table_args__ = (
        sa.UniqueConstraint("module_id", "version", name="uq_registry_module_versions"),
    )


class ModuleWorkspaceLink(Base):
    """Links a registry module to a consuming workspace.

    When a PR is opened against the module's VCS repo, speculative plan-only
    runs are automatically queued on linked workspaces. When a new module
    version is published, standard runs are queued on linked workspaces.
    """

    __tablename__ = "module_workspace_links"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    module_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("registry_modules.id", ondelete="CASCADE"),
        nullable=False,
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    created_by: Mapped[str] = mapped_column(Text, nullable=False)

    module: Mapped[RegistryModule] = relationship(back_populates="workspace_links")
    workspace: Mapped[Workspace] = relationship(lazy="joined")

    __table_args__ = (
        sa.UniqueConstraint("module_id", "workspace_id", name="uq_module_workspace_links"),
        Index("ix_module_workspace_links_module_id", "module_id"),
        Index("ix_module_workspace_links_workspace_id", "workspace_id"),
    )


class ProviderTemplate(Base):
    """Admin-managed, parameterized provider configuration for the Service
    Catalog (#535).

    Managed like a policy set (CRUD + RBAC + audit), authored as code via the
    Terraform provider. `body` is an HCL `provider "x" { ... }` snippet that
    references `var.*`; `parameters` declares the inputs (region, account_id,
    …) the consumer fills at provision. The catalog wrapper renders the body
    into the generated ROOT module (never into the registry module) and
    declares the params as root variables — values flow as Terraform variables,
    so there is no server-side string interpolation.
    """

    __tablename__ = "provider_templates"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    name: Mapped[str] = mapped_column(String(63), nullable=False)
    provider_type: Mapped[str] = mapped_column(String(63), nullable=False)  # aws, gcp, azure, …
    body: Mapped[str] = mapped_column(Text, nullable=False)  # HCL provider block referencing var.*
    # [{name, type, required, default, sensitive}] — the consumer-supplied params.
    parameters: Mapped[list[Any]] = mapped_column(JSONB, default=list, nullable=False)
    labels: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    owner_email: Mapped[str] = mapped_column(String(255), nullable=False, default="")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    __table_args__ = (sa.UniqueConstraint("name", name="uq_provider_templates"),)


class CatalogItem(Base):
    """A blessed, version-pinnable designation over a registry module for
    no-code self-service provisioning (#535).

    NOT a copy of the module — a designation + form-constraint overlay. The
    provisioning form derives from the module version's extracted interface
    (RegistryModuleVersion.inputs) plus `variable_options`; provisioning
    creates an ordinary agent-mode, non-VCS workspace. Existing items use a
    server-generated wrapper; self-contained items will use the module as the root.
    """

    __tablename__ = "catalog_items"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    module_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("registry_modules.id", ondelete="CASCADE"),
        nullable=False,
    )
    # Item-level default pin (NULL = float / track latest; instances may override).
    default_version_pin: Mapped[str | None] = mapped_column(String(63), nullable=True)
    name: Mapped[str] = mapped_column(String(90), nullable=False)
    display_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    self_contained: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # None preserves unrestricted execution for catalog items created before #1990.
    # A declared map's keys name the supported tofu/terraform backends.
    execution_backend_constraints: Mapped[dict[str, str] | None] = mapped_column(
        JSONB, nullable=True
    )
    # FK lists kept as JSONB (not association tables) — always loaded with the item.
    provider_template_ids: Mapped[list[Any]] = mapped_column(JSONB, default=list, nullable=False)
    # NULL/empty = any pool the consumer can use; else scopes the offered pools.
    allowed_agent_pool_ids: Mapped[list[Any] | None] = mapped_column(JSONB, nullable=True)
    # Per-variable overlay: [{name, options[], default, sensitive, hidden}].
    # `hidden: true` (with a fixed `default`) removes the input from the
    # provision form and wires the default; `options` constrains the choice;
    # `default` presets an editable value.
    variable_options: Mapped[list[Any]] = mapped_column(JSONB, default=list, nullable=False)
    labels: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    owner_email: Mapped[str] = mapped_column(String(255), nullable=False, default="")

    # --- the Ansible half, templated onto the provisioned workspace (#2019) ---
    #
    # An item may provision a workspace that is primarily Ansible, carrying only
    # as much Terraform as it takes to declare the inventory. These four are
    # workspace-settings templating, exactly like `execution_mode` and
    # `engine_version` already are: nothing in the catalog is aware of Ansible,
    # and an item that sets none of them provisions what it provisions today.
    #
    # `configure_enabled` says WHETHER and `ansible_directory` says WHERE, and
    # that separation is deliberate rather than tidy. #1929 shipped
    # `config_directory` nullable with `None` meaning "no configure operation",
    # and #1966 corrected it precisely because that "made one field answer two
    # questions". Carrying "no configure" in this path's nullability would
    # reintroduce it one table over.
    configure_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )
    #: The subtree COPIED OUT OF THE MODULE into the generated configuration
    #: version, and the `config_directory` the provisioned workspace gets.
    #:
    #: It is copied rather than referenced, and that is forced rather than
    #: chosen. A composite run is **two runner Jobs** (`job_entrypoint`: "the
    #: composite case ... is two runner Jobs driven by one Run, not one Job
    #: doing both"), so the configure Job re-fetches the configuration version
    #: and never runs `init` -- `.terraform/modules/this/` does not exist in it.
    #: Pointing a `config_directory` there passes every validator and fails at
    #: run time on a directory that was never created.
    ansible_directory: Mapped[str] = mapped_column(
        String(255), nullable=False, server_default="", default=""
    )
    default_playbook: Mapped[str] = mapped_column(
        String(255), nullable=False, server_default="", default=""
    )
    default_limit: Mapped[str] = mapped_column(
        String(255), nullable=False, server_default="", default=""
    )

    #: The `hard_limit` to stamp on workspaces provisioned from this item
    #: (#2451). A ceiling matters MORE here than on a hand-made workspace: the
    #: provisioner picks an item from a catalog and never sees the settings it
    #: carries, so this is where the platform's own bound on a self-service
    #: workspace is written down.
    hard_limit: Mapped[str] = mapped_column(String(500), nullable=False, default="")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    module: Mapped[RegistryModule] = relationship(lazy="joined")

    __table_args__ = (
        sa.UniqueConstraint("name", name="uq_catalog_items"),
        Index("ix_catalog_items_module_id", "module_id"),
    )


class RegistryProvider(Base):
    """Top-level provider entity in the private registry."""

    __tablename__ = "registry_providers"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    namespace: Mapped[str] = mapped_column(String(63), nullable=False)
    name: Mapped[str] = mapped_column(String(63), nullable=False)
    labels: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    owner_email: Mapped[str] = mapped_column(String(255), nullable=False, default="")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    versions: Mapped[list["RegistryProviderVersion"]] = relationship(
        back_populates="provider", cascade="all, delete-orphan"
    )

    __table_args__ = (sa.UniqueConstraint("namespace", "name", name="uq_registry_providers"),)


class OIDCGrant(Base):
    """What a workload identity assumes to obtain a short-lived API token (#2782).

    A GRANT, not a policy, and the name is load-bearing. AWS and Vault agree with each
    other that a *role* is the assumable thing and a *policy* is the permission unit;
    Terrapod's `Role` plays the part both of them call a policy, so calling this a policy
    inverted the relationship a reader arriving from either product already holds. The
    nearest prior art is Vault's JWT auth ROLE: it binds claims and confers
    `token_policies`, exactly as this binds `conditions` and confers `roles`.

    The ISSUER list is Helm config -- adding one is adding a root of trust -- while a
    grant UNDER an already-trusted issuer is ordinary RBAC-governed data, because it
    names a pipeline inside an org the operator already chose to federate with.

    **The reference direction is grant -> role, never role -> grant.** Nothing is set on
    a role to mark it OIDC-trusted; a role stays an ordinary role and does not know it is
    referenced. So removing a grant withdraws it without touching the role, and a role's
    own definition is never a place a trust relationship can hide.
    """

    __tablename__ = "oidc_grants"
    __table_args__ = (
        UniqueConstraint("name", name="uq_oidc_grants_name"),
        Index("ix_oidc_grants_issuer", "issuer"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    #: Operator-facing handle. Unique so a policy can be referenced in prose, an audit row
    #: and a provider resource without carrying a uuid around.
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    #: The NAME of an entry in `oidc_trust.issuers`, or the reserved `self`. Stored as the
    #: name rather than the URL: the URL is Helm's to change, and a policy that pinned it
    #: would silently stop matching after a legitimate issuer migration.
    #:
    #: A name that has since left the config REFUSES at the exchange and is TOLERATED when
    #: editing the row. Those are deliberately different: removing an issuer IS the
    #: withdrawal of trust, so folding it would make the removal cosmetic -- but
    #: re-validating a stored value on the edit path is how a row becomes uneditable
    #: (#316). A stored value that is a PREFERENCE folds on read; one that is a GRANT
    #: refuses.
    issuer: Mapped[str] = mapped_column(String(32), nullable=False)
    #: Claim equality conditions, ALL of which must hold. Never empty -- a condition-free
    #: policy is "trust every repository on this issuer" written as an empty map, which is
    #: the mistake an empty issuer list exists to prevent, one level down. Refused at the
    #: write boundary and again by the matcher.
    conditions: Mapped[dict[str, str]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default="{}"
    )
    #: The roles an exchanged token is PINNED to. Absolute: the minted token is
    #: `service_detached`, so these are its ceiling rather than an addition to whatever
    #: the subject already has.
    roles: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default="[]"
    )
    description: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    #: The DEFAULT lifetime, in seconds, of the token this grant mints. NULL means one
    #: hour. Vault's JWT auth role calls this `token_ttl`; AWS has no equivalent, since its
    #: default is a fixed 3600.
    token_ttl_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: This grant's OWN ceiling, in seconds. NULL inherits the platform maximum
    #: (`auth.service_token_max_ttl_hours`). Vault calls this `token_max_ttl`; AWS puts it
    #: on the role as `MaxSessionDuration`.
    #:
    #: Three tiers, each clamped by the one above it, which is what a single value could
    #: not express: the platform's maximum, this grant's maximum, and the duration a
    #: caller asks for at the exchange. A grant can only ever NARROW.
    #:
    #: Seconds rather than hours, and `api_tokens.lifespan_seconds` is what makes that
    #: honest: `lifespan_hours` is an integer column in hours, so without it an hour was
    #: the floor for every token this platform mints and a seconds field here would have
    #: rounded silently.
    #:
    #: The write boundary refuses a default above this, and this above the platform's. The
    #: exchange clamps again rather than trusting either, because `token_expires_at` does
    #: not bound a per-token lifespan by the kind's cap (#2890), so a row written around
    #: the API would otherwise outlive the operator's maximum.
    token_max_ttl_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Set false to stop honouring a policy without deleting it -- the reversible half of
    #: a revocation, where deleting is the irreversible one.
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, onupdate=now_utc
    )
    #: Attribution for the audit trail, and the operator question "who trusted this".
    created_by: Mapped[str] = mapped_column(String(320), nullable=False, server_default="")
    #: Set at the exchange so an operator can see a policy nobody uses. Rate-limited the
    #: way `last_used_at` is elsewhere rather than written on every exchange.
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class GPGKey(Base):
    """GPG public key for provider signing verification."""

    __tablename__ = "gpg_keys"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    key_id: Mapped[str] = mapped_column(String(40), nullable=False)
    ascii_armor: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String(63), nullable=False, default="terrapod")
    source_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # The GPG **private** key, when Terrapod holds one for server-side signing.
    # The most sensitive column in this table by a wide margin: it is what proves
    # a published provider came from this registry. EncryptedText over the
    # existing TEXT column (#1140) — no migration, and the `IS NOT NULL`
    # predicates that select signing-capable keys still work, because NULL is
    # preserved rather than encrypted.
    private_key: Mapped[str | None] = mapped_column(EncryptedText, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    __table_args__ = (sa.UniqueConstraint("key_id", name="uq_gpg_keys"),)


class RegistryProviderVersion(Base):
    """Version of a registry provider with GPG key ref and shasums tracking."""

    __tablename__ = "registry_provider_versions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    provider_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("registry_providers.id", ondelete="CASCADE"),
        nullable=False,
    )
    version: Mapped[str] = mapped_column(String(63), nullable=False)
    gpg_key_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("gpg_keys.id"),
        nullable=True,
    )
    protocols: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=lambda: ["5.0"]
    )
    shasums_uploaded: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    shasums_sig_uploaded: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    provider: Mapped[RegistryProvider] = relationship(back_populates="versions")
    platforms: Mapped[list["RegistryProviderPlatform"]] = relationship(
        back_populates="version", cascade="all, delete-orphan"
    )
    gpg_key: Mapped[GPGKey | None] = relationship()

    __table_args__ = (
        sa.UniqueConstraint("provider_id", "version", name="uq_registry_provider_versions"),
    )


class RegistryProviderPlatform(Base):
    """Per-OS/arch binary for a provider version."""

    __tablename__ = "registry_provider_platforms"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("registry_provider_versions.id", ondelete="CASCADE"),
        nullable=False,
    )
    os: Mapped[str] = mapped_column(String(20), nullable=False)
    arch: Mapped[str] = mapped_column(String(20), nullable=False)
    shasum: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    filename: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    upload_status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    h1_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )

    version: Mapped[RegistryProviderVersion] = relationship(back_populates="platforms")

    __table_args__ = (
        sa.UniqueConstraint("version_id", "os", "arch", name="uq_registry_provider_platforms"),
    )


# --- Cache Models ---


class RegistryCollection(Base):
    """An Ansible collection published to Terrapod's own registry (#1482).

    Deliberately NOT a `CachedPackageFile`. A cached artifact is a copy of
    something upstream still has, so the retention sweep may evict it by
    `last_accessed_at` and refetch on demand. A *published* collection is the
    only copy there is — reaping it thirty days after someone last installed it
    would be silent data loss, so it lives in its own table alongside the module
    and provider registries, which are governed the same way.
    """

    __tablename__ = "registry_collections"
    __table_args__ = (sa.UniqueConstraint("namespace", "name", name="uq_registry_collections"),)

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    #: Galaxy names are `^[a-z0-9_]+$`; 63 matches the module registry's segments.
    namespace: Mapped[str] = mapped_column(String(63), nullable=False)
    name: Mapped[str] = mapped_column(String(63), nullable=False)
    #: Label RBAC, exactly as modules and providers use it.
    labels: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    owner_email: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    versions: Mapped[list["RegistryCollectionVersion"]] = relationship(
        back_populates="collection", cascade="all, delete-orphan"
    )


class RegistryCollectionVersion(Base):
    """One published version of a collection.

    `artifact_sha256` is the digest of the stored tarball and is what the
    version-detail response advertises. `ansible-galaxy` checks the bytes it
    receives against it, so it must be computed from what was actually stored
    rather than copied from anything the client asserted.
    """

    __tablename__ = "registry_collection_versions"
    __table_args__ = (
        sa.UniqueConstraint("collection_id", "version", name="uq_registry_collection_versions"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    collection_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("registry_collections.id", ondelete="CASCADE")
    )
    version: Mapped[str] = mapped_column(String(63), nullable=False)
    artifact_sha256: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    size: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    #: `collection_info` out of the tarball's MANIFEST.json. Dependency
    #: resolution reads `dependencies` from here, so a published collection
    #: without it resolves as though it had none.
    manifest: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    #: A detached OpenPGP signature over the collection's MANIFEST.json,
    #: ASCII-armored, exactly as the publisher produced it. Empty until one is
    #: attached. The server verifies it against a key already registered with
    #: the platform and never re-signs — the same trust shape as the provider
    #: registry, where the publisher owns the signature.
    signature: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: The registered GPG key the signature verified against. Advertised to the
    #: client as `pubkey_fingerprint` so it knows which key to check with.
    signing_key_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    collection: Mapped[RegistryCollection] = relationship(back_populates="versions")


class CachedProviderPackage(Base):
    """Cached upstream provider binary from a public registry."""

    __tablename__ = "cached_provider_packages"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    hostname: Mapped[str] = mapped_column(String(255), nullable=False)
    namespace: Mapped[str] = mapped_column(String(63), nullable=False)
    type: Mapped[str] = mapped_column(String(63), nullable=False)
    version: Mapped[str] = mapped_column(String(63), nullable=False)
    os: Mapped[str] = mapped_column(String(20), nullable=False)
    arch: Mapped[str] = mapped_column(String(20), nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    shasum: Mapped[str] = mapped_column(String(64), nullable=False)
    h1_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    #: Where the object actually is -- see `CachedBinary.storage_key`. NULL for
    #: a row written before #2599, whose object sits at the key its coordinates
    #: derive. Read it through `provider_storage_key`.
    storage_key: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    cached_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    last_accessed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )

    #: Provenance for a row an operator UPLOADED rather than one fetched (#2599),
    #: mirroring `CachedPackageFile` exactly -- same names, same widths, same
    #: meanings -- because an audit that has to learn a different vocabulary per
    #: cache is one nobody runs. NULL on a fetched row, which has no uploader.
    attestation: Mapped[str | None] = mapped_column(String(32), nullable=True)
    uploaded_by: Mapped[str | None] = mapped_column(String(320), nullable=True)
    #: Free text an uploader may attach -- their own ticket or approval record.
    upload_reference: Mapped[str | None] = mapped_column(String(500), nullable=True)
    #: What was at these coordinates before the last replacement, and when it was
    #: displaced. A replacement must be asked for explicitly and recorded: what is
    #: being overwritten may be what a run already depends on.
    replaced_digest: Mapped[str | None] = mapped_column(String(200), nullable=True)
    replaced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        sa.UniqueConstraint(
            "hostname",
            "namespace",
            "type",
            "version",
            "os",
            "arch",
            name="uq_cached_provider_packages",
        ),
        Index("ix_cached_provider_packages_lookup", "hostname", "namespace", "type"),
    )


class CachedBinary(Base):
    """Cached terraform/tofu CLI binary."""

    __tablename__ = "cached_binaries"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    tool: Mapped[str] = mapped_column(String(20), nullable=False)
    version: Mapped[str] = mapped_column(String(63), nullable=False)
    os: Mapped[str] = mapped_column(String(20), nullable=False)
    arch: Mapped[str] = mapped_column(String(20), nullable=False)
    shasum: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    download_url: Mapped[str] = mapped_column(String(1000), nullable=False, default="")
    #: Where the object actually is. NULL for a row written before #2599,
    #: whose object is at the key its coordinates derive. Recorded rather than
    #: derived so an operator upload can live under `uploads/` -- which it must,
    #: because `blob_classes.owning_class` resolves one class per key by longest
    #: prefix, so "irreplaceable upload" and "re-warmable cache" cannot share a
    #: prefix. Read it through `binary_storage_key`, never directly: that helper
    #: is the one place the NULL fallback lives.
    storage_key: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    cached_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    last_accessed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )

    #: Provenance for a row an operator UPLOADED rather than one fetched (#2599),
    #: mirroring `CachedPackageFile` exactly -- same names, same widths, same
    #: meanings -- because an audit that has to learn a different vocabulary per
    #: cache is one nobody runs. NULL on a fetched row, which has no uploader.
    attestation: Mapped[str | None] = mapped_column(String(32), nullable=True)
    uploaded_by: Mapped[str | None] = mapped_column(String(320), nullable=True)
    #: Free text an uploader may attach -- their own ticket or approval record.
    upload_reference: Mapped[str | None] = mapped_column(String(500), nullable=True)
    #: What was at these coordinates before the last replacement, and when it was
    #: displaced. A replacement must be asked for explicitly and recorded: what is
    #: being overwritten may be what a run already depends on.
    replaced_digest: Mapped[str | None] = mapped_column(String(200), nullable=True)
    replaced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        sa.UniqueConstraint("tool", "version", "os", "arch", name="uq_cached_binaries"),
    )


class CachedPackageFile(Base):
    """One cached artifact from a language package registry (#1417).

    A single table for every ecosystem, because the differences between them live
    in the *index* — PEP 503 HTML versus an npm packument — and not in the file.
    A file is a name, a version, a filename and some bytes whatever registry it
    came from, so a per-ecosystem table would be four copies of one shape.

    The digest is **upstream's**, recorded rather than computed: it is what the
    client checks our bytes against (npm's `dist.integrity`, PyPI's `#sha256=`
    link fragment), so re-deriving it would only prove we hashed what we stored.
    Kept so a purge decision or an audit can be made without fetching the object.
    """

    __tablename__ = "cached_package_files"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    #: "pypi" | "npm" | "galaxy" | "go" | "nuget" | "pulumi". Not an enum: a new
    #: ecosystem should be an adapter and a row, never a migration -- which is
    #: exactly why this comment drifted while four more were added.
    ecosystem: Mapped[str] = mapped_column(String(20), nullable=False)
    #: The package name as the ecosystem normalises it — PEP 503 normalisation
    #: for PyPI, the literal (scope-bearing) name for npm. Normalised on the way
    #: in so `Flask`, `flask` and `FLASK` are one cache entry rather than three.
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    #: How this artifact was admitted, and NULL is the load-bearing value.
    #:
    #: NULL means "admitted by a build that recorded nothing" -- i.e. before digest
    #: verification existed -- and `substrate.lookup_present` treats such a row as a
    #: MISS, so the artifact is re-fetched once and verified under the current rules.
    #: That is how a cache populated before #2589 stops being served unverified,
    #: lazily and per artifact rather than by a purge.
    #:
    #: The values are `substrate.ATTESTATIONS` and they are the vocabulary the
    #: artifact ledger uses, so this column is its first field rather than a
    #: throwaway marker.
    attestation: Mapped[str | None] = mapped_column(String(32), nullable=True)
    version: Mapped[str] = mapped_column(String(100), nullable=False)
    #: The artifact filename, which is what actually distinguishes one file from
    #: another: a PyPI version has an sdist and many wheels, all the same version.
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(500), nullable=False)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    #: The digest these bytes were admitted against, in the form its SOURCE
    #: expresses it ("sha256:..." or an SRI "sha512-..."). For a fetched row that
    #: is upstream's own, which is why it is not re-derived: it is what a client
    #: checks our bytes against. For an **operator upload** (#2599) there is no
    #: upstream to publish one, so it is the digest computed on receipt -- which
    #: is then the whole of that artifact's integrity story, because nothing
    #: exists to re-verify it against.
    #:
    #: `attestation` says which of the two it is, so no second column is needed
    #: to tell them apart and every surface that already shows a digest shows the
    #: right one. Empty only when the source published none and the ecosystem
    #: does not require one.
    digest: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    #: When this row's bytes were written, and therefore when an uploaded
    #: artifact was uploaded. Deliberately NOT paired with an `uploaded_at`:
    #: nothing rewrites this for an artifact row, so a second column meaning the
    #: same thing would only be a second thing to keep in step.
    cached_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    #: Retention is access-based, never write-based: evicting an artifact every
    #: run pulls merely for being old would re-fetch it immediately.
    last_accessed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    #: The admin principal who uploaded this artifact, for a row admitted by an
    #: operator rather than fetched (#2599). NULL for a fetched row, which has no
    #: uploader -- and that asymmetry is the point: a ledger that cannot name the
    #: attestor is not the audit trail this posture exists for.
    uploaded_by: Mapped[str | None] = mapped_column(String(320), nullable=True)
    #: Free text an uploader may attach -- their own ticket or approval record.
    #: Optional, because an operator who runs no ticketing process is still the
    #: attestor; never interpreted, only stored and shown.
    upload_reference: Mapped[str | None] = mapped_column(String(500), nullable=True)
    #: The digest that was at these coordinates before the last replacement, and
    #: when it was displaced. A replacement must be asked for explicitly (the
    #: upload route refuses one that was not) and recorded, because what is being
    #: overwritten may be what a run already depends on -- and without the
    #: previous digest that fact is gone the instant the row is rewritten.
    #:
    #: The IMMEDIATELY previous admission, not a history: a full one is the
    #: artifact ledger's job (#2589), which this column set is the first part of.
    replaced_digest: Mapped[str | None] = mapped_column(String(200), nullable=True)
    replaced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        sa.UniqueConstraint("ecosystem", "name", "filename", name="uq_cached_package_files"),
        Index("ix_cached_package_files_lookup", "ecosystem", "name"),
        Index("ix_cached_package_files_accessed", "last_accessed_at"),
    )


# --- Certificate Authority ---


class OIDCSigningKey(Base):
    """An RSA keypair Terrapod signs run identity tokens with (#1901).

    Several rows, not one: a published trust root cannot be swapped atomically,
    because the clouds fetch the JWKS on their own schedule and cache it. So a
    rotation adds a key, waits for it to propagate, and only then starts signing
    with it — which means more than one key is live at a time and the JWKS is a
    set rather than a single entry.

    Three timestamps say which is which:

    * `activates_at` — the earliest this key may SIGN. A freshly rotated key is
      published immediately and signs only once the propagation window passes,
      so no token is ever signed with a key the clouds have not had a chance to
      see. The signing key is the newest activated, unretired row.
    * `retired_at` — the moment it stopped signing. It stays in the JWKS for the
      grace window afterwards, because tokens it already signed are still valid.
    * `created_at` — ordering, and nothing else.

    An operator-supplied key (BYO) is never stored here at all: it wins on every
    startup and rotating it is something the operator does to their own secret.
    """

    __tablename__ = "oidc_signing_keys"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    #: RFC 7638 JWK thumbprint. Derived from the key itself rather than assigned,
    #: so it is stable, collision-free, and computed the same way for a generated
    #: key and an operator's own.
    kid: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    #: PKCS8 PEM. EncryptedText for the same reason as the CA key (#553) — this
    #: is the private half of a published trust root, so whoever holds it can
    #: mint an identity for any workspace in the deployment.
    private_key_pem: Mapped[str] = mapped_column(EncryptedText, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc
    )
    activates_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc
    )
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class CertificateAuthorityModel(Base):
    """CA certificate and key, persisted for cross-restart identity.

    Single row table. Created on first startup by init_ca().
    """

    __tablename__ = "certificate_authority"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    ca_cert: Mapped[str] = mapped_column(Text, nullable=False)
    # The CA private key as a PKCS8 PEM. Stored via EncryptedText (#553): when
    # app-layer encryption at rest is enabled it is envelope-encrypted, otherwise
    # it is plaintext and at-rest protection comes from the database's own
    # encryption (RDS/Azure/GCS-managed). The DB column is still TEXT either way.
    ca_key_pem: Mapped[str] = mapped_column(EncryptedText, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )


class TokenSigningKey(Base):
    """The HMAC key for stateless tokens, persisted so every replica agrees.

    Signs four stateless token families — runner tokens, run-task callback
    tokens, download tickets and Slack link tokens. Created on first startup by
    `init_token_signing_key()`, exactly as `init_ca()` creates the CA row, and
    for the same reason: the application owns the key so no rendered manifest
    has to contain a random value (GHSA-hc47-q72v-4vcm).

    **An operator-supplied key is NOT stored here.** `token_signing_key`
    (Helm: `api.tokenSigningKey`) wins on every startup and this table is not
    even read, so bring-your-own stays authoritative and a rotation of the
    operator's own Secret takes effect. Storing it would make the first value
    win for ever and silently ignore every later change.

    **Newest row wins**, mirroring the CA's read, so a future rotation can add
    a row without a schema change. Rotation is deliberately NOT implemented:
    nothing accepts a previous key, so adding a row today invalidates every
    token in flight.
    """

    __tablename__ = "token_signing_keys"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    #: The derived 32-byte HMAC key, hex-encoded. Stored via EncryptedText
    #: (#553) like the CA private key: envelope-encrypted when app-layer
    #: encryption at rest is on, otherwise plaintext with the database's own
    #: at-rest protection. The column is TEXT either way.
    key: Mapped[str] = mapped_column(EncryptedText, nullable=False)
    #: Where the key came from — "generated" (32 random bytes, strong by
    #: construction) or "database-url" (adopted from the pre-2.0
    #: sha256(database_url) derivation to keep in-flight tokens valid across
    #: the upgrade). Load-bearing, not bookkeeping: without it a stored key is
    #: an opaque blob and the weakness the adoption carries forward becomes
    #: invisible, which would silently close GHSA-hc47-q72v-4vcm rather than
    #: fix it.
    provenance: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )


class CryptoKey(Base):
    """Wrapped data-encryption keys for app-layer encryption at rest (#553).

    Each row is a DEK version, KEK-wrapped by the configured provider. The raw
    DEK is never stored — it is unwrapped into memory at startup. ``canary`` is a
    known plaintext encrypted under the DEK, verified on every boot.
    """

    __tablename__ = "crypto_keys"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)
    wrapped_dek: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    canary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )


# --- VCS Connections ---


class VCSConnection(Base):
    """VCS provider connection.

    Supports GitHub (App installation), GitLab (project/group access token),
    and generic git hosts. Provider-specific fields are nullable and only
    populated for their respective provider type.
    """

    __tablename__ = "vcs_connections"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    provider: Mapped[str] = mapped_column(
        String(20), nullable=False, default="github"
    )  # github, gitlab
    name: Mapped[str] = mapped_column(String(255), nullable=False)

    # Provider-agnostic fields
    server_url: Mapped[str] = mapped_column(
        String(500), nullable=False, default=""
    )  # e.g. https://gitlab.example.com, https://github.example.com
    token: Mapped[str | None] = mapped_column(
        EncryptedText, nullable=True
    )  # PAT (GitLab) or PEM private key (GitHub App) — app-encrypted at rest (#553)

    # GitHub-specific
    github_app_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    github_installation_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    github_account_login: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    github_account_type: Mapped[str] = mapped_column(
        String(20), nullable=False, default=""
    )  # Organization, User (GitHub only)

    # Per-connection webhook HMAC secret (GitHub). Optional: when set it is
    # used to validate this connection's inbound webhooks, falling back to the
    # global vcs.github.webhook_secret when null. Write-only via the API.
    # EncryptedText (#553): the DB column was widened VARCHAR(255)→TEXT so an
    # encryption envelope never overflows it. App-encrypted at rest when enabled.
    webhook_secret: Mapped[str | None] = mapped_column(EncryptedText, nullable=True)

    # GHSA-v8g7-pqrj-8mcm. A connection reaches every repository its credential
    # can reach, and its id is serialised to anyone with read on a workspace using
    # it — so the id is discoverable by design and naming one is a grant, not a
    # reference. v1.8.2 closed the worst of it by requiring the caller to already
    # own a workspace on the connection, which has a deliberate consequence: the
    # FIRST workspace on a connection has to be created by an admin. These two
    # columns are the general answer, so a connection can be delegated to a team
    # the same way every other labelled resource is.
    owner_email: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    labels: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)

    # The residual hole after per-connection RBAC: an entitled caller could still
    # point the connection at ANY repository its credential can read. A non-empty
    # list restricts it to these patterns (fnmatch against the repo URL and against
    # `owner/name`); empty keeps today's behaviour of any reachable repository, so
    # an existing deployment is unchanged until an operator narrows it.
    allowed_repositories: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)

    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="active"
    )  # active, suspended, removed

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    __table_args__ = (
        # One GitHub App installation, one connection — connecting the same
        # installation twice would mean two credentials over the same
        # repositories with no way to tell which a workspace is using.
        #
        # **Scoped to GitHub, and that is the whole point.** This was a blanket
        # `UniqueConstraint("provider", "github_installation_id")` from the
        # initial schema, and `github_installation_id` is `0` on every GitLab
        # row — the column has no meaning there. So the pair `("gitlab", 0)`
        # collided with itself and **a deployment could never hold more than
        # one GitLab connection**, which the create route reported as a bare
        # 409 "already exists" naming nothing. Nobody met it because nothing
        # created two, and it made the documented remedy for a saturated GitLab
        # token — give a busy repository its own connection, since the
        # allowance is per token — impossible to follow.
        sa.Index(
            "uq_vcs_connections_install",
            "provider",
            "github_installation_id",
            unique=True,
            postgresql_where=sa.text("provider = 'github'"),
        ),
    )


# --- Autodiscovery (Atlantis-style) ---


class AutodiscoveryRule(Base):
    """Connection-scoped rule that auto-creates a workspace when a PR
    or default-branch push touches a path matching `pattern`.

    Modelled on Atlantis's `repos.yaml` autodiscover block. Workspaces
    are created with the rule's template fields (execution mode, agent
    pool, terraform version, resources, labels, owner) inherited.
    """

    __tablename__ = "autodiscovery_rules"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )

    # Scoping
    vcs_connection_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("vcs_connections.id", ondelete="CASCADE"),
        nullable=False,
    )
    vcs_connection: Mapped[VCSConnection] = relationship(
        "VCSConnection", foreign_keys=[vcs_connection_id], lazy="joined"
    )
    repo_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    branch: Mapped[str] = mapped_column(String(255), nullable=False, default="")

    #: Which engine this rule discovers, and creates workspaces for (#1570).
    #: A rule is pinned to exactly ONE engine: it matches only that engine's
    #: files and ignores the rest, so a directory holding both a `Pulumi.yaml`
    #: and `.tf` files is discovered by whichever rule is looking for it and
    #: there is no tie to break. Discovering both means writing two rules.
    #:
    #: Defaults to `terraform`, which is what every rule written before this
    #: column already produced -- so no existing rule changes what it finds or
    #: what it creates.
    engine: Mapped[str] = mapped_column(
        String(32), nullable=False, default="terraform", server_default="terraform"
    )

    #: Pulumi's bind-plan setting, templated onto every workspace this rule
    #: creates (#1813). Meaningful only on a Pulumi rule; the API refuses it on
    #: a Terraform one rather than storing a value that could never apply.
    pulumi_bind_plan: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.false()
    )

    # Match
    pattern: Mapped[str] = mapped_column(String(1024), nullable=False)
    ignore_patterns: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)

    # Identity
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    name_template: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    # Workspace template — defaults inherited by auto-created workspaces.
    execution_mode: Mapped[str] = mapped_column(String(20), nullable=False, default="agent")
    agent_pool_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agent_pools.id", ondelete="SET NULL"),
        nullable=True,
    )
    execution_backend: Mapped[str] = mapped_column(String(20), nullable=False, default="tofu")
    engine_version: Mapped[str] = mapped_column(String(50), nullable=False, default="1.13")
    #: Template for a materialised workspace's ansible-core line (#2010),
    #: following `engine_version` above and taking the same literal default, so
    #: a rule that names none materialises workspaces on the platform's line.
    ansible_version: Mapped[str] = mapped_column(
        String(20), nullable=False, default=DEFAULT_ANSIBLE_LINE
    )
    #: Template for a materialised workspace's operator-supplied execution
    #: environment label (#2154), following `ansible_version` above. Empty means
    #: the materialised workspaces use the built-in image for their line.
    ansible_execution_environment: Mapped[str] = mapped_column(
        String(100), nullable=False, default=""
    )
    #: Template for a materialised workspace's declared collections (#1931),
    #: following `ansible_version` above. A rule without this could only ever
    #: produce workspaces whose collections come from their repository, so a
    #: fleet standardising on an internal collection would have to be edited one
    #: workspace at a time.
    ansible_collections: Mapped[list[dict[str, str]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default="[]"
    )

    #: The Ansible roots and run defaults a materialised workspace inherits
    #: (#1929), mirroring the workspace columns of the same names. A rule
    #: without these could only ever produce plan/apply workspaces, so a fleet
    #: of configure-capable ones would have to be edited one at a time.
    #:
    #: `configure_enabled` is what decides whether a rule materialises
    #: configure-capable workspaces, and it defaults FALSE -- so every rule that
    #: exists today keeps producing plan/apply workspaces exactly as it does
    #: now. `config_directory` is an ordinary templated path alongside it.
    #:
    #: `helm_enabled` is here for the identical reason one step along (#2939): a
    #: rule that cannot declare the Helm pair materialises workspaces which
    #: silently cannot deploy, so a fleet of them would have to be edited one at
    #: a time. It defaults FALSE, so every rule that exists today keeps
    #: producing exactly what it produces now.
    plan_apply_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    configure_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    helm_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    #: Templated onto every workspace the rule materialises (#2479), for the
    #: same reason every other run setting here is: a rule that can declare a
    #: configure operation and not say which button is primary would leave an
    #: operator editing each materialised workspace by hand.
    default_run_kind: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="", default=""
    )
    #: How a configure starts on the workspaces this rule materialises (#1974),
    #: templated for the same reason every other Ansible setting here is: a
    #: rule that can declare a configure operation and not say how it starts
    #: would leave an operator editing every materialised workspace by hand.
    auto_configure_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )

    #: Force a derived configure to target EVERY host rather than just the ones
    #: an inventory change affected (#2229).
    #:
    #: Narrowing is the default, and it is conditioned on the thing that actually
    #: justifies breadth: new playbook or role code must reach every host, while
    #: a changed HOST is no reason to touch the others. So a derived configure
    #: narrows when the ansible code under `config_directory` is unchanged since
    #: the last successful configure, and goes wide when it moved.
    #:
    #: This flag is the override, and it widens. That direction is deliberate --
    #: a flag someone forgets leaves them configuring more, not less.
    configure_all_hosts: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )
    configure_after_apply: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )

    #: How a configure run verifies SSH host keys: `strict`, `accept-new` or
    #: `off`. See `SSH_HOST_KEY_POLICIES` and the workspace column of the same
    #: name, which this templates onto the workspaces it materialises -- so a rule
    #: that says nothing creates workspaces that verify strictly.
    ssh_host_key_policy: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        server_default=DEFAULT_SSH_HOST_KEY_POLICY,
        default=DEFAULT_SSH_HOST_KEY_POLICY,
    )

    #: Templated onto the workspaces this rule materialises, like every other
    #: setting here. Both default off, so a rule that says nothing creates
    #: workspaces that refuse plugin sources -- the safe direction (#2033).
    dynamic_inventory_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )
    inventory_scripts_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )
    config_directory: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    inventory_paths: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    default_playbook: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    default_limit: Mapped[str] = mapped_column(String(500), nullable=False, default="")

    #: Templated onto the workspaces this rule materialises, like every other
    #: setting here (#2527). A rule creating dozens of Ansible workspaces out of
    #: one repository is exactly where an allow-list is worth writing once.
    playbooks: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default="[]"
    )

    #: The `hard_limit` to stamp on workspaces this rule creates (#2451).
    #: A ceiling matters MORE here than on a hand-made workspace: these are
    #: created in bulk, by a rule, with nobody looking at each one.
    hard_limit: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    resource_cpu: Mapped[str] = mapped_column(String(20), nullable=False, default="1")
    resource_memory: Mapped[str] = mapped_column(String(20), nullable=False, default="2Gi")
    #: The EE sidecar's request, templated like the pair above (#2154). `""`
    #: materialises a workspace that inherits the deployment default, which is
    #: what a rule wants unless the operator has sized it deliberately.
    ee_resource_cpu: Mapped[str] = mapped_column(String(20), nullable=False, default="")
    ee_resource_memory: Mapped[str] = mapped_column(String(20), nullable=False, default="")
    #: Templated onto workspaces this rule materialises (#1431), alongside the
    #: resources above — a monorepo's directories are rarely uniform in weight, so
    #: a rule that can size the runner should be able to say how hard to drive it.
    parallelism: Mapped[int] = mapped_column(Integer, nullable=False, default=10)
    #: The configure phase's own, templated alongside it (#2499). `NULL` means
    #: the materialised workspace inherits its `parallelism`, which is what a
    #: rule written before this existed keeps doing.
    configure_parallelism: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    #: Copied onto the workspaces this rule materialises; `NULL` is `default`.
    storage_location: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    # Templated onto workspaces this rule materialises (#1901). Same override
    # shape as `Workspace.oidc_audiences` — provider name (optionally
    # `provider.alias`) to that target's audiences — and merged over the
    # deployment catalogue the same way once materialised.
    oidc_audiences: Mapped[dict[str, list[str]]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default="{}"
    )
    # Templated onto workspaces this rule materialises (#1274). One setting,
    # as on `Workspace` -- the boolean beside it went with #2503.
    auto_apply_mode: Mapped[str] = mapped_column(String(20), nullable=False, default="never")
    labels: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    owner_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # #318: settings provisioned on every workspace this rule materialises,
    # so autodiscovered workspaces are fully configured at creation.
    var_files: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    run_task_templates: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, nullable=False
    )
    notification_templates: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, nullable=False
    )
    # #672: execution hooks (by id) to associate with every workspace this rule
    # materialises, so discovered workspaces inherit their hooks automatically.
    execution_hook_templates: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    # #1763: security scanning (#1036) and the AI plan summary (#401), templated
    # onto every workspace this rule materialises. Without these a rule covering
    # hundreds of directories could not opt them in at creation — which, with no
    # apply-to-existing path either, left no scalable way to set them at all.
    #
    # These are Terraform's, and since #1570 a rule can be Pulumi, so they are
    # guarded at the API rather than by the absence of an engine column. The
    # old reasoning here -- "a rule has no engine, so everything it materialises
    # is Terraform/OpenTofu, which is exactly what can be scanned" -- stopped
    # being true the moment `engine` existed. A Pulumi run is not scanned at all
    # (`evaluates_security_scans` is False), so templating an `enforced` scan
    # onto Pulumi workspaces would record a gate that never runs (#1567).
    security_scan_enforcement: Mapped[str] = mapped_column(
        String(20), nullable=False, default="advisory", server_default="advisory"
    )
    security_scan_engine: Mapped[str] = mapped_column(
        String(20), nullable=False, default="checkov", server_default="checkov"
    )
    security_scan_severity_threshold: Mapped[str] = mapped_column(
        String(20), nullable=False, default="high", server_default="high"
    )
    security_scan_skip_rules: Mapped[list[str]] = mapped_column(
        JSONB, default=list, nullable=False, server_default="[]"
    )
    ai_summary_mode: Mapped[str] = mapped_column(
        String(20), nullable=False, default="default", server_default="default"
    )
    ai_summary_context: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=""
    )
    #: Per-workspace AI policy gate override for created workspaces (#1766).
    #: Templating it is what stops every autodiscovered workspace needing a
    #: hand fix-up, which is the gap #1763 exists to close -- but note it can
    #: only opt a workspace out of an ADVISORY verdict. A mandatory gate
    #: ignores it, so a rule cannot be used to carve a whole repository out of
    #: a fleet-wide blocking control.
    ai_policy_mode: Mapped[str] = mapped_column(
        String(20), nullable=False, default="default", server_default="default"
    )
    # The remaining workspace settings a rule templates (#1763). What it
    # deliberately does NOT template is recorded, with reasons, in
    # `TestEveryWorkspaceSettingIsTemplatedOrLedgered`.
    terragrunt_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    terragrunt_version: Mapped[str] = mapped_column(
        String(50), nullable=False, default="1.0", server_default="1.0"
    )
    vcs_workflow: Mapped[str] = mapped_column(
        String(20), nullable=False, default="merge_then_apply", server_default="merge_then_apply"
    )
    auto_merge: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    auto_merge_strategy: Mapped[str] = mapped_column(
        String(20), nullable=False, default="merge", server_default="merge"
    )
    #: Defaults TRUE, unlike the workspace column's own default. Every
    #: autodiscovered workspace is VCS-connected, and the workspace-creation
    #: path turns drift detection on for those — so defaulting false here would
    #: have silently switched it off across every monorepo directory.
    drift_detection_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    drift_detection_interval_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, default=86400, server_default="86400"
    )
    drift_ignore_rules: Mapped[list[str]] = mapped_column(
        JSONB, default=list, nullable=False, server_default="[]"
    )
    #: Scheduled configure (#2538), templated onto every workspace the rule
    #: materialises. Defaults OFF, unlike `drift_detection_enabled` above: a
    #: schedule has no sensible default expression, so switching it on for a
    #: whole monorepo would be an empty schedule that can never fire.
    scheduled_configure_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    scheduled_configure_cron: Mapped[str] = mapped_column(
        String(200), nullable=False, default="", server_default=""
    )
    scheduled_configure_timezone: Mapped[str] = mapped_column(
        String(64), nullable=False, default="UTC", server_default="UTC"
    )
    #: NULL means no expiry, matching the workspace column.
    plan_expiry_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Empty inherits `slack.default_channel`, matching the workspace column
    #: (#2885) rather than meaning silence.
    slack_channel: Mapped[str] = mapped_column(
        String(128), nullable=False, default="", server_default=""
    )
    #: NULL inherits `slack.default_triggers`, matching the workspace column.
    slack_triggers: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    #: Defaults TRUE, matching the workspace column: a rule silences the
    #: workspaces it materialises only when an operator says so.
    slack_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    debug_mode: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    #: Defaults FALSE, matching the workspace column rather than overriding it
    #: like `drift_detection_enabled` above. An operator who decides fork PRs
    #: should plan has to say so, and a rule is how they say it once for every
    #: directory the repository grows later -- otherwise enabling it in bulk
    #: holds only until autodiscovery creates the next workspace, which looks
    #: exactly like the setting not working.
    allow_fork_pr_plans: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    # #314 deletion lifecycle: what to do when a discovered directory is
    # removed on the tracked branch. "flag" (default, safe) marks the
    # workspace pending_deletion and requires an explicit operator
    # action; "destroy" (opt-in, for ephemeral envs) queues a real
    # destroy run then archives. NEVER silently destroys.
    on_directory_delete: Mapped[str] = mapped_column(
        String(10), nullable=False, default="flag", server_default="flag"
    )

    # Set on first successful full-tree scan of the repo. NULL means the
    # rule has never been backfilled — the poll cycle picks rules where
    # this is NULL and walks the full repo tree once (in addition to its
    # normal changed-files walk) so existing matching directories get
    # workspaces without waiting for someone to touch each one. Cleared
    # to NULL whenever `enabled` flips false → true so a re-enable also
    # re-scans. See #309.
    first_scan_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Audit
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    __table_args__ = (
        sa.UniqueConstraint("vcs_connection_id", "name", name="uq_autodiscovery_rule_name"),
    )


class ModuleAutodiscoveryRule(Base):
    """A rule that finds modules in a repository and registers them (#1584).

    The module registry's counterpart to `AutodiscoveryRule`: scoped to one
    repository on a VCS connection, it matches Terraform files with `pattern`
    (minus `ignore_patterns`) and treats each matching file's directory as a
    module — the root or a submodule. A scan registers them as VCS-sourced
    modules with their `subdirectory`; the registry poller registers new ones
    when the tracked branch moves. It never deletes a module.
    """

    __tablename__ = "module_autodiscovery_rules"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )

    # Scoping
    vcs_connection_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("vcs_connections.id", ondelete="CASCADE"),
        nullable=False,
    )
    vcs_connection: Mapped["VCSConnection"] = relationship(
        "VCSConnection", foreign_keys=[vcs_connection_id], lazy="joined"
    )
    repo_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    branch: Mapped[str] = mapped_column(String(255), nullable=False, default="")

    # Match
    pattern: Mapped[str] = mapped_column(String(1024), nullable=False)
    ignore_patterns: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)

    # Identity
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    # Template for the modules it registers.
    #: `{repo}`, `{path}`, `{leaf}` and `{root}` placeholders; empty means the
    #: repository's module name, then the submodule's directory.
    name_template: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    #: Empty means taken from a `terraform-<provider>-<name>` repository name.
    provider: Mapped[str] = mapped_column(String(63), nullable=False, default="")
    vcs_tag_pattern: Mapped[str] = mapped_column(String(255), nullable=False, default="v*")
    labels: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    owner_email: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Polling. `first_scan_at` NULL means never scanned — cleared when the rule
    # is re-enabled, so a re-enable rescans. `last_scanned_sha` is the tracked
    # branch's head at the last full scan: a poll with the same head does nothing.
    first_scan_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_scanned_sha: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    #: Candidate directories the rule has already seen. Automatic registration
    #: takes only directories that are new to it, so candidates an operator
    #: left unregistered stay that way.
    seen_subdirectories: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    # `first_scan_at`, `last_scanned_sha` and `seen_subdirectories` predate the
    # per-repository state below (#1620). They are kept, and kept up to date
    # for repository-target rules, so a replica on older code during a rolling
    # upgrade reads what the new code wrote. Dropped in 1.8.

    # What `repo_url` names (#1620), decided when the rule is saved and never
    # changed by the poller: `repository`, `namespace` (an org, group or
    # installation account) or `pattern` (a glob over one namespace's
    # repositories). `target_id` is the provider's id for it, so the poller
    # follows a rename; empty for rules saved before it existed.
    target_kind: Mapped[str] = mapped_column(String(16), nullable=False, default="repository")
    target_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    #: When the namespace's repositories were last listed in full.
    last_enumerated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: Why the last poll could not do its work; empty when it could.
    last_error: Mapped[str] = mapped_column(Text, nullable=False, default="")

    #: Per-repository scan state. Loaded on purpose (the poller selects it
    #: eagerly); a list or show of rules never touches it.
    repositories: Mapped[list["ModuleAutodiscoveryRepository"]] = relationship(
        "ModuleAutodiscoveryRepository",
        back_populates="rule",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise_on_sql",
        order_by="ModuleAutodiscoveryRepository.repo_path",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    __table_args__ = (
        sa.UniqueConstraint("vcs_connection_id", "name", name="uq_module_autodiscovery_rule_name"),
        Index("ix_module_autodiscovery_rules_repo", "vcs_connection_id", "repo_url"),
    )


class ModuleAutodiscoveryRepository(Base):
    """One repository a module autodiscovery rule looks at (#1620).

    A repository-target rule has exactly one; a namespace or pattern rule has
    one per repository it has enumerated. The row carries that repository's
    scan state — what the rule has seen there, the head it last scanned, and
    the candidates it found — so each repository is baselined, scanned and
    backed off on its own.

    `origin` records how the repository entered the rule: `baseline` for one
    that already existed (nothing registers until someone scans it) and `new`
    for one created after the rule's baseline (everything it holds registers).
    Rows outlive the repository's presence: one that leaves scope is marked
    `out-of-scope`, and the modules it produced stay registered.
    """

    __tablename__ = "module_autodiscovery_repositories"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    rule_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("module_autodiscovery_rules.id", ondelete="CASCADE"),
        nullable=False,
    )
    rule: Mapped["ModuleAutodiscoveryRule"] = relationship(
        "ModuleAutodiscoveryRule", back_populates="repositories"
    )

    #: `owner/repo`, or `group/subgroup/project`, as the provider reports it.
    repo_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    repo_url: Mapped[str] = mapped_column(String(2048), nullable=False, default="")
    #: The provider's id, so a rename is followed; empty until known.
    vcs_repo_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    default_branch: Mapped[str] = mapped_column(String(255), nullable=False, default="")

    #: `baseline` or `new`.
    origin: Mapped[str] = mapped_column(String(16), nullable=False, default="baseline")
    #: `active`, `archived`, `empty`, `no-branch`, `out-of-scope`, `covered` or `error`.
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")

    #: The provider's "something changed" marker (GitHub `pushed_at`, GitLab
    #: `last_activity_at`). Unmoved means no branch lookup and no tree listing.
    change_marker: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    last_scanned_sha: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    #: Candidate directories already seen here: automatic registration takes
    #: only what is new, so candidates an operator left alone stay that way.
    seen_subdirectories: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    #: The candidates the last scan found, each `{subdirectory, name, provider}`.
    candidates: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, nullable=False)
    #: `{subdirectory, reason}` for each candidate the last registration skipped.
    last_skips: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, nullable=False)
    #: Paths (and their URLs) the repository had before a rename, oldest first.
    previous_paths: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, nullable=False
    )

    repo_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    #: When a branch head was last looked up here.
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: Round-robin order, and the end of any backoff. NULL sorts first.
    next_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failure_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str] = mapped_column(Text, nullable=False, default="")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    __table_args__ = (
        sa.UniqueConstraint("rule_id", "repo_path", name="uq_module_autodiscovery_repo_path"),
        # A rename is followed by id; two rows may not claim one repository.
        Index(
            "uq_module_autodiscovery_repo_id",
            "rule_id",
            "vcs_repo_id",
            unique=True,
            postgresql_where=sa.text("vcs_repo_id <> ''"),
        ),
        Index("ix_module_autodiscovery_repo_next_check", "rule_id", "next_check_at"),
    )


class PRSession(Base):
    """Conversation state for one PR/MR (#282).

    Tracks the edit-in-place status comment, the current head SHA, the poll
    cursors for comments/reviews, the lifecycle state of the PR, and the commit
    it merged as. One row per (connection, repo, pr_number).

    Created lazily by the poller the first time a workspace gets a run for the
    PR, in **either** workflow mode. The mode does not gate it, and that is
    deliberate: without a session there is no trigger, so a `merge_then_apply`
    PR got no status comment at all. This docstring said "apply-then-merge
    mode" long after that was fixed, and #1878 was written from it — a
    reminder that a stale docstring is read as the specification.
    """

    __tablename__ = "pr_sessions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )

    vcs_connection_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("vcs_connections.id", ondelete="CASCADE"),
        nullable=False,
    )
    vcs_connection: Mapped[VCSConnection] = relationship(
        "VCSConnection", foreign_keys=[vcs_connection_id], lazy="joined"
    )
    repo: Mapped[str] = mapped_column(String(500), nullable=False)  # owner/name
    pr_number: Mapped[int] = mapped_column(Integer, nullable=False)
    head_sha: Mapped[str] = mapped_column(String(40), nullable=False, default="")

    # Edit-in-place status comment id from the VCS provider (string because
    # GitHub uses int64s but GitLab and other providers may differ).
    status_comment_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Poll cursor — the last comment we've processed via webhook or poll, so
    # the poll fallback doesn't re-dispatch an already-handled command. A
    # string to accommodate provider-specific id shapes.
    #
    # A comment needs this because it IS an event: it can carry `terrapod
    # apply`, and dispatching one twice queues two applies. The poller filters
    # on the cursor, dispatches per comment under a comment-scoped dedup key,
    # and advances it (`vcs_poller._poll_pr_comments`).
    #
    # There is deliberately NO review cursor beside it, and the absence is the
    # answer rather than a gap (#2704). A review is never processed as an
    # individual item: nothing enumerates reviews at all, the only reaction to
    # one is a repo-scoped `vcs_immediate_poll` that any number of reviews
    # collapse into (`api/routers/vcs_events.py`), and approval reaches the
    # apply gate as a SNAPSHOT pulled at confirm time
    # (`run_service._check_mergeability_or_block`) rather than as an event
    # acted upon. Re-asking the provider yields the same answer, so the
    # property a cursor would protect is already structural.
    #
    # It could not be expressed on GitLab even if something wanted it: there
    # are no review ids there, only a snapshot of current approvers keyed by
    # user id, so a "last processed review id" has nothing to order.
    last_processed_comment_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # PR lifecycle state. Mirrors the VCS provider's notion: open, closed
    # (without merge), or merged. Closed/merged sessions are kept for
    # historical audit but don't dispatch commands.
    state: Mapped[str] = mapped_column(String(20), nullable=False, default="open")

    # The commit this PR merged as, once the poller has asked the provider
    # (#1878). It is what ties the post-merge plan+apply back to the PR that
    # caused it: those runs are branch runs, carrying `vcs_pull_request_number
    # IS NULL` — deliberately, since three places in the poller read that field
    # as "this is a speculative PR run" — so the commit is the only honest join.
    #
    # `state` alone cannot stand in for this. `merged` is only ever written when
    # Terrapod performed the merge itself (`vcs_auto_merge`); a PR merged by a
    # human in the web UI, which is the common case, is stamped `closed` by
    # `_reconcile_closed_pr_sessions` on set difference against the open list,
    # which never asks the provider why the PR left it.
    merge_commit_sha: Mapped[str | None] = mapped_column(String(40), nullable=True)

    # Last auto-merge evaluation outcome and human-readable reason for the
    # current head SHA (#2760). Shown in the PR status comment so a provider
    # rejection (e.g. 403/405), provider error, or unmet workspace gate is
    # visible on the pull request rather than only in API logs. Cleared when
    # the head SHA advances or the PR merges.
    auto_merge_outcome: Mapped[str | None] = mapped_column(String(32), nullable=True)
    auto_merge_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    __table_args__ = (
        sa.UniqueConstraint("vcs_connection_id", "repo", "pr_number", name="uq_pr_session"),
        sa.Index("ix_pr_sessions_open", "vcs_connection_id", "state"),
        sa.Index("ix_pr_sessions_merge_commit_sha", "vcs_connection_id", "merge_commit_sha"),
    )


# --- Variables ---


class Variable(Base):
    """Workspace-scoped variable (terraform or env).

    Sensitive values are stored in the value column with the sensitive flag
    set to True. API responses mask sensitive values.
    """

    __tablename__ = "variables"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    key: Mapped[str] = mapped_column(String(255), nullable=False)
    value: Mapped[str] = mapped_column(EncryptedText, nullable=False, default="")
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    category: Mapped[str] = mapped_column(
        String(20), nullable=False, default="terraform"
    )  # "terraform" or "env"
    #: Whether the value is a typed expression rather than a plain string
    #: (#1435). Named for the question it answers rather than for HCL, because
    #: the same question arises for every engine — structured config for Pulumi,
    #: a list or dict rather than a string for Ansible extra vars — and only the
    #: rendering differs.
    #:
    #: `/api/v2` still accepts and returns this as `hcl`, for ever: `tfci` and
    #: `go-tfe` send and read that name. The translation lives in the router.
    structured: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    #: Where this variable's value comes from (#1439): "static" (the literal in
    #: `value`) or "vault" (a reference resolved server-side at next_run). Kept
    #: orthogonal to `category` so a Vault-backed variable stays an ordinary env
    #: or terraform variable and inherits sets, scoping and precedence unchanged.
    value_source: Mapped[str] = mapped_column(String(20), nullable=False, default="static")
    sensitive: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    #: Withhold this variable from a plan and deliver it to an apply AND to an
    #: Ansible configure (#2189). Not "only to an apply", which this said until
    #: #2190: a configure runs the repository's playbooks against real hosts, so
    #: it is a write with apply-equivalent blast radius and receives these rows
    #: deliberately (`PHASES_SEEING_APPLY_ONLY`, #2200). To withhold a variable
    #: from an apply as well, use `configure_only` below. A credential only the apply needs — a write-capable token, a
    #: deploy key — is then never in the environment of a plan, which executes
    #: the configuration's code and so runs a pull request's code.
    #:
    #: The shape is DUPLICATION, not a phase attribute: "a different value per
    #: phase" is two rows with the same key, one flagged. That is why the flag
    #: joins the uniqueness tuple below — without it the pair cannot exist.
    #:
    #: Orthogonal to `category`, like `sensitive` and `value_source`: a category
    #: answers "what role does this value play", this answers "which phase
    #: receives it". Deliberately NOT a category, which would double every one.
    apply_only: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.false()
    )

    #: Withhold from a plan AND from an apply; deliver only to a configure
    #: (#2190). The fleet's own credential -- an SSH private key to the estate,
    #: a become password -- which nothing in a plan or an apply has any business
    #: holding.
    #:
    #: A THIRD slot rather than a rename of the second, because a configure
    #: already receives every apply-only row: `PHASES_SEEING_APPLY_ONLY` is
    #: `{"apply", "configure"}` (#2200), on the grounds that a configure runs
    #: the repository's playbooks against real hosts and is a write with
    #: apply-equivalent blast radius. So `apply_only` cannot express "not in an
    #: apply either", which is precisely what a machine credential wants.
    #:
    #: Two booleans rather than a three-valued field, following #2189 and the
    #: workspace operation flags (#1966): a parsed value kept in step across the
    #: API, the SDK, the provider, MCP and the UI gets mistyped into a third
    #: meaning eventually, and a boolean cannot be. Both-true is therefore
    #: representable and is refused at the write boundary, rather than being
    #: given a resolution nobody would predict.
    configure_only: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.false()
    )
    version_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    workspace: Mapped[Workspace] = relationship(back_populates="variables")

    __table_args__ = (
        # A variable is identified by (key, category, apply_only, configure_only),
        # not key alone.
        #
        # (key, category) is #1898: a workspace may hold `native:region` and
        # `env:region` at once -- an input variable and an environment variable of
        # the same name, which is ordinary and which the older constraint silently
        # refused. `apply_only` is #2189: the same key may ALSO be held twice with
        # one copy withheld from the plan, so a read-only role can serve plans
        # while a writing role serves applies. The two are orthogonal, so the
        # constraint carries both rather than choosing. `configure_only` is #2190,
        # a THIRD orthogonal dimension: the same key may be held once more as the
        # fleet's own credential, reaching neither a plan nor an apply. A later
        # migration that drops and recreates this constraint must list all three
        # -- #1898's did exactly that and silently took `apply_only` back out, and
        # only `tests/integration/test_migrated_schema_matches_models.py` can see
        # it, because every other tier builds its tables from this metadata rather
        # than by running the chain.
        sa.UniqueConstraint(
            "workspace_id",
            "key",
            "category",
            "apply_only",
            "configure_only",
            name="uq_variables_workspace_key",
        ),
        Index("ix_variables_workspace_id", "workspace_id"),
    )


class VariableSet(Base):
    """Organization-scoped variable set, applicable to multiple workspaces."""

    __tablename__ = "variable_sets"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    global_set: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    priority: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    #: Dynamic assignment (#1440): a `WorkspaceFilter` selecting which workspaces
    #: this set applies to, evaluated per run, so a workspace created later is
    #: picked up without anyone editing the set.
    #:
    #: NULL means the set uses explicit assignment or `global_set` — the two modes
    #: that existed before. A set with only those could be assigned one workspace
    #: at a time or to every workspace, and nothing in between, which pushed
    #: operators toward `global_set` for convenience and widened blast radius.
    assignment_rule: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    variables: Mapped[list["VariableSetVariable"]] = relationship(
        back_populates="variable_set", cascade="all, delete-orphan"
    )
    workspace_assignments: Mapped[list["VariableSetWorkspace"]] = relationship(
        cascade="all, delete-orphan"
    )

    __table_args__ = (sa.UniqueConstraint("name", name="uq_variable_sets"),)


class VariableSetVariable(Base):
    """Variable within a variable set."""

    __tablename__ = "variable_set_variables"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    variable_set_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("variable_sets.id", ondelete="CASCADE"),
        nullable=False,
    )
    key: Mapped[str] = mapped_column(String(255), nullable=False)
    value: Mapped[str] = mapped_column(EncryptedText, nullable=False, default="")
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    category: Mapped[str] = mapped_column(String(20), nullable=False, default="terraform")
    #: See `Variable.structured` (#1435).
    structured: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    #: Where this variable's value comes from (#1439): "static" (the literal in
    #: `value`) or "vault" (a reference resolved server-side at next_run). Kept
    #: orthogonal to `category` so a Vault-backed variable stays an ordinary env
    #: or terraform variable and inherits sets, scoping and precedence unchanged.
    value_source: Mapped[str] = mapped_column(String(20), nullable=False, default="static")
    sensitive: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    #: Withhold this variable from a plan and deliver it to an apply AND to an
    #: Ansible configure (#2189). Not "only to an apply", which this said until
    #: #2190: a configure runs the repository's playbooks against real hosts, so
    #: it is a write with apply-equivalent blast radius and receives these rows
    #: deliberately (`PHASES_SEEING_APPLY_ONLY`, #2200). To withhold a variable
    #: from an apply as well, use `configure_only` below. A credential only the apply needs — a write-capable token, a
    #: deploy key — is then never in the environment of a plan, which executes
    #: the configuration's code and so runs a pull request's code.
    #:
    #: The shape is DUPLICATION, not a phase attribute: "a different value per
    #: phase" is two rows with the same key, one flagged. That is why the flag
    #: joins the uniqueness tuple below — without it the pair cannot exist.
    #:
    #: Orthogonal to `category`, like `sensitive` and `value_source`: a category
    #: answers "what role does this value play", this answers "which phase
    #: receives it". Deliberately NOT a category, which would double every one.
    apply_only: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.false()
    )

    #: Withhold from a plan AND from an apply; deliver only to a configure
    #: (#2190). The fleet's own credential -- an SSH private key to the estate,
    #: a become password -- which nothing in a plan or an apply has any business
    #: holding.
    #:
    #: A THIRD slot rather than a rename of the second, because a configure
    #: already receives every apply-only row: `PHASES_SEEING_APPLY_ONLY` is
    #: `{"apply", "configure"}` (#2200), on the grounds that a configure runs
    #: the repository's playbooks against real hosts and is a write with
    #: apply-equivalent blast radius. So `apply_only` cannot express "not in an
    #: apply either", which is precisely what a machine credential wants.
    #:
    #: Two booleans rather than a three-valued field, following #2189 and the
    #: workspace operation flags (#1966): a parsed value kept in step across the
    #: API, the SDK, the provider, MCP and the UI gets mistyped into a third
    #: meaning eventually, and a boolean cannot be. Both-true is therefore
    #: representable and is refused at the write boundary, rather than being
    #: given a resolution nobody would predict.
    configure_only: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.false()
    )
    version_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    variable_set: Mapped[VariableSet] = relationship(back_populates="variables")

    __table_args__ = (
        # Same identity as a workspace variable (#1898, #2189, #2190).
        sa.UniqueConstraint(
            "variable_set_id",
            "key",
            "category",
            "apply_only",
            "configure_only",
            name="uq_variable_set_variables",
        ),
        Index("ix_variable_set_variables_set_id", "variable_set_id"),
    )


class WorkspaceAgentPool(Base):
    """Junction table linking workspaces to the agent pools they may run on.

    Multi-pool routing (#1085, #1087): a workspace's runs are offered to every
    pool in this set at once and whichever pool has a live listener claims
    first. The set is **flat** — ``ordinal`` fixes display order so the UI and
    API echo back what the operator typed, and carries no dispatch meaning.

    Both columns are real foreign keys with ``ON DELETE CASCADE``, which is the
    point: deleting an agent pool detaches it from every workspace that named
    it, with no application-side cleanup to forget. The composite primary key
    also makes a pool physically unable to appear twice in one set.
    """

    __tablename__ = "workspace_agent_pools"

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        primary_key=True,
    )
    agent_pool_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agent_pools.id", ondelete="CASCADE"),
        primary_key=True,
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    agent_pool: Mapped[AgentPool] = relationship(lazy="joined")


class VariableSetWorkspace(Base):
    """Junction table linking variable sets to workspaces."""

    __tablename__ = "variable_set_workspaces"

    variable_set_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("variable_sets.id", ondelete="CASCADE"),
        primary_key=True,
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        primary_key=True,
    )

    workspace: Mapped[Workspace] = relationship(lazy="joined")


# --- Execution Hooks (#619) ---

# Valid hook points, in execution order. A hook fires inside the runner Job at
# one of these boundaries with the run's env, working dir, and cloud identity
# already established.
EXECUTION_HOOK_POINTS = (
    "pre_init",
    "pre_plan",
    "post_plan",
    "pre_apply",
    "post_apply",
)


class ExecutionHook(Base):
    """A reusable custom-shell hook run inside the runner Job at a fixed point.

    Mirrors the variable-set model (a reusable library entry associated with
    workspaces), but with NO `global` flag — a hook only runs on workspaces it
    is explicitly associated with via ``ExecutionHookWorkspace``. That bounds
    the blast radius: no single hook object can touch every workspace's secrets
    or state. Managing hooks is platform-admin-gated. The script body is
    non-sensitive by contract (secrets a hook needs come via the per-run vars
    Secret, never inlined here).
    """

    __tablename__ = "execution_hooks"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # One of EXECUTION_HOOK_POINTS. Validated at the service layer (422).
    hook_point: Mapped[str] = mapped_column(String(20), nullable=False)
    # Operator-supplied shell body, run via `/bin/sh -c`. Non-sensitive.
    script: Mapped[str] = mapped_column(Text, nullable=False, default="")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Deterministic ordering when several associated hooks share a point:
    # (priority ASC, name ASC).
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    workspace_assignments: Mapped[list["ExecutionHookWorkspace"]] = relationship(
        cascade="all, delete-orphan"
    )

    __table_args__ = (sa.UniqueConstraint("name", name="uq_execution_hooks"),)


class ExecutionHookWorkspace(Base):
    """Junction table associating execution hooks with workspaces."""

    __tablename__ = "execution_hook_workspaces"

    hook_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("execution_hooks.id", ondelete="CASCADE"),
        primary_key=True,
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        primary_key=True,
    )

    workspace: Mapped[Workspace] = relationship(lazy="joined")


# --- Slack identity linking (#556) ---


class SlackIdentityLink(Base):
    """Durable binding of a Slack user to a Terrapod identity (#556).

    Established once via an explicit login (the "connect your account" flow), then
    reused for every subsequent Slack-initiated action. Long-lived **identity**,
    never entitlement: authorization (RBAC) is re-checked live on each action, so a
    persistent binding never grants standing permission. Keyed by
    (team, user) so one Terrapod can serve multiple Slack workspaces.
    """

    __tablename__ = "slack_identity_links"
    __table_args__ = (UniqueConstraint("slack_team_id", "slack_user_id", name="uq_slack_identity"),)

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    slack_team_id: Mapped[str] = mapped_column(String(32), nullable=False)
    slack_user_id: Mapped[str] = mapped_column(String(32), nullable=False)
    # The bound Terrapod principal. Email-first identity; no FK (a user row may not
    # exist for SSO-only identities, mirroring role_assignments' email keying).
    terrapod_email: Mapped[str] = mapped_column(String(320), nullable=False)
    # The IdP the linking principal authenticated with, matching
    # `RoleAssignment.provider_name`. Without it the Slack path resolved roles by
    # email across every provider, so a Slack action carried the union of what
    # that address was assigned anywhere (GHSA-3m8x-ff8g-7x8c). NULL (a link made
    # before the column) resolves to no roles and the action is refused, rather
    # than guessing a provider.
    identity_provider: Mapped[str | None] = mapped_column(String(63), nullable=True)
    # The IdP SUBJECT, for the same reason one step further on. Roles derived from
    # the identity -- an IdP group, a `claims_to_roles` rule -- are keyed
    # (provider, subject) because two principals can share an address at one
    # provider (#2913). Without it the Slack path resolved no derived roles at
    # all, so a claims-granted admin was refused here while holding an admin
    # console and admin API tokens (#2919). NULL (a link made before the column)
    # resolves from the assignment tables alone, as it did before -- the same
    # grant-nothing-rather-than-guess rule as the provider above.
    identity_subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    linked_via: Mapped[str] = mapped_column(String(32), nullable=False, default="slash_command")
    linked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc
    )


class VCSIdentityLink(Base):
    """A VCS account its owner declared may act as them on PR comments, keyed on the
    provider's immutable id and capped by `pinned_roles` (a `service_bound` ceiling)."""

    __tablename__ = "vcs_identity_links"
    __table_args__ = (
        UniqueConstraint("provider", "host", "vcs_user_id", name="uq_vcs_identity"),
        Index("ix_vcs_identity_links_owner", "terrapod_email", "identity_provider"),
        CheckConstraint(
            "CASE WHEN jsonb_typeof(pinned_roles) = 'array' "
            "THEN jsonb_array_length(pinned_roles) > 0 ELSE false END",
            name="ck_vcs_identity_links_pinned_roles",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    # From `vcs_provider.identity_host`, so one host is never spelled two ways.
    host: Mapped[str] = mapped_column(String(255), nullable=False)
    vcs_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    vcs_login: Mapped[str] = mapped_column(String(255), nullable=False)
    terrapod_email: Mapped[str] = mapped_column(String(320), nullable=False)
    # NOT NULL, unlike the Slack link: roles are keyed (provider, email).
    identity_provider: Mapped[str] = mapped_column(String(63), nullable=False)
    # Lets a subject-pinned role assignment match the declarer.
    identity_subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    pinned_roles: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    linked_via: Mapped[str] = mapped_column(String(32), nullable=False, default="declared")
    linked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc
    )


# --- Configuration Versions ---


class ConfigurationVersion(Base):
    """Configuration version — uploaded HCL source code for a run."""

    __tablename__ = "configuration_versions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    source: Mapped[str] = mapped_column(
        String(20), nullable=False, default="tfe-api"
    )  # tfe-api, vcs, cli
    # Internal, immutable classification of archive bytes, NOT the caller's `source`.
    # Unknown is unreadable by human download paths; admin-only wrappers can
    # contain verbatim provider-template HCL with inline credentials.
    archive_provenance: Mapped[str] = mapped_column(
        String(20), nullable=False, default="unknown", server_default="unknown"
    )
    # Keep the originating module ID even if the module is deleted (no FK).
    archive_module_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="pending"
    )  # pending, uploading, uploaded, errored
    auto_queue_runs: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    speculative: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    # No `engine` column, deliberately (#1536): a configuration version is reached
    # only through its workspace, which carries the engine. Read it from there.

    __table_args__ = (Index("ix_configuration_versions_workspace_id", "workspace_id"),)


# --- Runs ---


class Run(Base):
    """A plan/apply execution against a workspace.

    State machine: pending → queued → planning → planned → confirmed →
    applying → applied. Error/cancel transitions from any non-terminal state.
    """

    __tablename__ = "runs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    configuration_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("configuration_versions.id", ondelete="SET NULL"),
        nullable=True,
    )
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="pending")
    message: Mapped[str] = mapped_column(Text, nullable=False, default="")
    is_destroy: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    #: What THIS run decided, not a workspace setting -- which is why it
    #: survived #2503's removal of the workspace boolean of the same name. It
    #: records the outcome of resolving the mode below, so a consumer asking
    #: "did this run apply itself" needs no vocabulary for the modes, and the
    #: run API can answer `auto-apply` without re-deriving it per request.
    auto_apply: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Snapshotted from the workspace at run creation, together with the boolean
    # above, so editing the workspace mid-run cannot retroactively change how an
    # in-flight run decides (#1274).
    auto_apply_mode: Mapped[str] = mapped_column(String(20), nullable=False, default="never")
    # Why a conditional auto-apply declined ("2 destroys, 1 replace"), so the
    # UI can say why a run is sitting in `planned` instead of leaving the
    # operator to work it out from the counts (#1274). Null when it did not
    # decline — including when auto-apply was never in play.
    auto_apply_declined_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    plan_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    source: Mapped[str] = mapped_column(String(30), nullable=False, default="tfe-api")
    execution_backend: Mapped[str] = mapped_column(
        String(20), nullable=False, default="tofu"
    )  # tofu, terraform
    engine_version: Mapped[str] = mapped_column(String(20), nullable=False, default="")
    # Terragrunt snapshot (#534) — frozen from the workspace at run creation so
    # later workspace edits don't change an in-flight run's execution tool.
    terragrunt_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    terragrunt_version: Mapped[str] = mapped_column(String(20), nullable=False, default="")
    resource_cpu: Mapped[str] = mapped_column(String(20), nullable=False, default="1")
    resource_memory: Mapped[str] = mapped_column(String(20), nullable=False, default="2Gi")
    #: The EE sidecar's request, snapshotted **already resolved** (#2154) -- the
    #: workspace's value if it set one, otherwise the deployment default -- so
    #: the concrete numbers the Job ran with are recoverable from the run even
    #: after the deployment default moves.
    #:
    #: `""` here means a run created before this column existed, or by an API
    #: older than it. `build_job_spec` carries its own default for exactly that
    #: case, so an in-flight run across an upgrade renders a valid Job rather
    #: than an empty resource request.
    ee_resource_cpu: Mapped[str] = mapped_column(String(20), nullable=False, default="")
    ee_resource_memory: Mapped[str] = mapped_column(String(20), nullable=False, default="")
    #: The Ansible execution environment this run actually used, resolved to a
    #: full image reference (#2154). Recorded on the run because the built-in
    #: tags MOVE -- `terrapod-ee:2.21` is rebuilt whenever upstream patches the
    #: line or a base image is refreshed -- so without this a run could not be
    #: identified after the fact.
    #:
    #: `""` means no configure operation ran, which is every plan and apply.
    #: `build_job_spec` renders no sidecar at all for an empty value, so a
    #: terraform/tofu-only deployment never pulls an EE. It is also what
    #: `run_reconciler` names when the sidecar never becomes ready, which is
    #: why the reconciler needs it here rather than reading the Job back.
    ee_image: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    #: Snapshotted from the workspace at run creation, like the resources above,
    #: so editing the workspace mid-flight cannot change a run already under way.
    parallelism: Mapped[int] = mapped_column(Integer, nullable=False, default=10)
    #: The configure phase's own, RESOLVED at run creation (#2499) exactly as the
    #: EE's resources are -- so the run carries the concrete number rather than
    #: an inherit marker, and the figure survives the workspace being edited.
    #: `NULL` only on a run created before this column existed; the options
    #: builder falls back to `parallelism` for those, in one place.
    configure_parallelism: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)

    #: The host-key policy this run enforces, SNAPSHOTTED from the workspace at
    #: creation like `configure_parallelism` beside it -- so a run behaves as it was
    #: created and editing the workspace cannot change a queued run's posture.
    #:
    #: **Deliberately the opposite of how the approved KEYS are read**, and the
    #: asymmetry is principled rather than an oversight. Both choices are the safe
    #: direction: snapshotting the policy means a relaxation cannot weaken a run
    #: already in flight, while the keys are read LIVE so a key marked `revoked`
    #: while a run sits queued is refused BY THAT RUN. Pinning the keys would let a
    #: withdrawn key stay trusted for the length of a queue; making the policy live
    #: would let someone turn verification off under a running configure.
    ssh_host_key_policy: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        server_default=DEFAULT_SSH_HOST_KEY_POLICY,
        default=DEFAULT_SSH_HOST_KEY_POLICY,
    )
    # The **RESOLVED** map — the workspace's override already merged over the
    # deployment catalogue — snapshotted at creation like the resources above
    # (#1901).
    #
    # Snapshotted so a run executes against the configuration it was created
    # under: both phases mint from this, so a catalogue edit between a plan and
    # the apply a human spent twenty minutes reviewing cannot silently change
    # which identity the apply presents.
    #
    # **But the snapshot is what the apply CHECKS AGAINST, not a licence to use
    # a stale value.** Minting from it blindly would hand the apply a token that
    # agrees with the reviewed plan while the *cloud* has moved on, and it would
    # then be rejected at `AssumeRoleWithWebIdentity` deep inside the engine,
    # possibly after a partial apply. So the mint path re-resolves the requested
    # target and refuses when it no longer matches this snapshot — a controlled
    # failure before anything executes, the same shape as a saved plan refused
    # because the state serial moved.
    #
    # Each phase still mints its OWN tokens: the apply runs in its own Job and
    # presents `phase: apply`, which resolves to the base identity plus any
    # extra apply identity. Plan and apply are *supposed* to differ.
    oidc_audiences: Mapped[dict[str, list[str]]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default="{}"
    )
    # Which targets a token was ACTUALLY minted for on this run, appended by the
    # mint endpoint as it serves each one (#1901).
    #
    # Recorded rather than derived, because the two sets differ in a way that
    # matters. `oidc_audiences` above is the snapshot of CONFIGURED targets, and
    # it is the merged map — so it carries deployment-wide entries a workspace
    # may never use. Scoping the confirm-time staleness check to the configured
    # set would mean one edit to the deployment catalogue refusing every pending
    # apply in the fleet, including runs whose own identity had not moved. This
    # is the set the check is actually about: what the plan presented.
    #
    # Written sequentially by the runner -- one mint per phase, carrying the whole
    # batch of provider configurations the engine discovered -- so a retry
    # re-mints the SAME set and recomputes the same addition. That is what makes
    # it safe, and it is the premise to re-check before adding a caller: the
    # route appends with a read-modify-write over the whole JSONB column, so two
    # concurrent writers with DIFFERENT batches would lose one.
    #
    # The earlier note here said "a superset is still sound", which inverted the
    # risk: a lost update does not produce a superset, it produces a SUBSET. A
    # dropped target then falls outside the confirm-time staleness check
    # (`_cloud_identity_moved_since_plan` is scoped to this list), so an apply
    # could proceed under an identity its plan was never reviewed against. The
    # route re-reads under a row lock so that stays true of a future caller too.
    oidc_minted_targets: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default="[]"
    )
    # `pool_id` is the pool this run is currently associated with: at creation
    # it is element 0 of the workspace's pool set, and on claim it is rewritten
    # to the pool that actually took the run — so cancellation, job-status
    # queries and log streaming all address the cluster that is running it.
    pool_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agent_pools.id", ondelete="SET NULL"),
        nullable=True,
    )
    # The rest of the candidate pool set, snapshotted at run creation (#1085).
    # A listener in ANY candidate may claim this run; first claim wins. No FK —
    # this is a snapshot, and a pool deleted mid-flight must not rewrite it.
    pool_extra_ids: Mapped[list[Any]] = mapped_column(JSONB, default=list, nullable=False)
    listener_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
    )
    error_message: Mapped[str] = mapped_column(Text, nullable=False, default="")

    # Runner resource profile + OOM detection (#430).
    # peak_memory_bytes / peak_cpu_usec — captured by the runner at exit
    #   (cgroup v2 /sys/fs/cgroup/memory.peak + cpu.stat usage_usec).
    # runner_exit_code / runner_exit_reason — set by the listener when
    #   the K8s Job terminates (exit code + container.state.terminated.reason).
    # runner_exit_status — Terrapod-side typed bucket distinguishing
    #   "" (unset / pre-feature run), "clean" (runner exited 0),
    #   "oom" (OOMKilled), "killed" (other SIGKILL), "error" (nonzero exit).
    #   Lets the run UX and AI summary gate behave consistently regardless
    #   of which signal (cgroup vs K8s) actually triggered detection.
    peak_memory_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    peak_cpu_usec: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    runner_exit_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    runner_exit_reason: Mapped[str] = mapped_column(String(50), nullable=False, default="")
    runner_exit_status: Mapped[str] = mapped_column(String(20), nullable=False, default="")
    # The same figures kept PER PHASE (#2475), because the three scalars above
    # cannot be: a composite run is two runner Jobs, so the configure Job's
    # report overwrote the apply's and an operator sizing a runner read the
    # wrong number -- on exactly the runs that are hardest to size, which is
    # what #430 built this for.
    #
    # `{"plan": {"peak_memory_bytes": …, "peak_cpu_usec": …, "exit_code": …},
    #   "apply": {…}, "configure": {…}}`, with the inner keys named after the
    # columns rather than after the wire, so the serialiser converts and the two
    # shapes cannot drift into each other.
    #
    # One JSONB column rather than six more scalars. The read is always the
    # whole document -- nothing queries one phase's peak -- so there is nothing
    # to gain from columns, and a fourth phase would cost two more of them.
    # `module_overrides` above is the precedent for a snapshot-shaped run
    # column. The three scalars are LEFT ALONE and keep meaning "the last phase
    # to report", so every existing reader is untouched and the migration is
    # expand-only.
    phase_profiles: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)

    # Who overrode which gate on this run, and why: `{gate: {...}}` keyed on the
    # four gate kinds (`run-task`, `policy`, `security-scan`, `ai-policy`), so a
    # repeat override of one gate replaces its entry and the others stand.
    #
    # It exists because the reason had nowhere else to live (#2744). The pull
    # request status comment's attribution was recovered by PARSING the
    # `run.override` audit row's human-readable `detail`, which made an
    # operator-facing message's wording a wire contract and tied the attribution
    # to `audit.retention_days` -- so a long-lived pull request lost it after 90
    # days. The audit row is unchanged and still the audit trail; this is state.
    #
    # Written for EVERY origin, not only `pr_comment`, so the column means what
    # its name says and `comment_overriders` filters rather than the writer.
    #
    # Be precise about what the other origins get, because the obvious reading
    # overclaims it: the four HTTP routes pass no reason and `override_gates`
    # builds its actor as `(email, "", "")`, so an API or UI override records its
    # ORIGIN and the TIME and nothing else -- no login, no user id (the email is
    # deliberately excluded, below) and no reason, since no route can supply one.
    # That is a marker, not attribution. The audit row is where an API override's
    # actor lives, and it already carried `actor_email`; the attribution this
    # column exists to serve is the pull-request comment's.
    #
    # NO Terrapod email. `login` and `user_id` are the VCS account's, and the
    # status comment is forbidden from showing an email -- so this column cannot
    # leak one into a pull request by construction, rather than by a comment
    # asking it not to. The audit row keeps `actor_email`; that is its job.
    #
    # Merged with jsonb `||` in one statement, never read-modify-write: keying on
    # the gate lets `||` MERGE rather than concatenate, so two writers recording
    # DIFFERENT gates cannot lose each other's entry. That is the hazard
    # `oidc_minted_targets` above documents and defends with a row lock instead,
    # because a list append has no merge to reach for.
    #
    # `gate_override_service._apply` does still lock the run, for a different
    # reason that is easy to conflate with this one: recording here happens at the
    # END of an override, so without that lock the HTTP routes would take `runs`
    # and the gate rows in the opposite order from the pull-request verb and
    # deadlock. The lock is about ORDER; the `||` is about not losing an update.
    gate_overrides: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default="{}"
    )

    # Run options (CLI flags)
    target_addrs: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)
    replace_addrs: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)
    refresh_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    refresh: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    allow_empty_apply: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # `terraform plan -out=FILE` (#1903). A saved-plan run is apply-capable but
    # its apply is DEFERRED: it plans immediately without contending for the
    # workspace, and only takes the workspace's single apply slot when the
    # operator confirms it — which is what makes holding a plan file for a while
    # meaningful. See `is_deferred_saved_plan` in run_service for where that
    # distinction is enforced; it is a scheduling property, so the runner is
    # never told about it.
    save_plan: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    #: The CLI's `-var` / `-var-file` values for THIS run (#2377), as a JSON
    #: array of `{"key", "value"}`, snapshotted at creation like every other
    #: run option so a run executes against what it was created with.
    #:
    #: `EncryptedText` rather than JSONB, and that is the whole reason this is
    #: one column holding a document rather than a table: `go-tfe`'s
    #: `RunVariable` has no `sensitive` flag, so a value a practitioner typed
    #: after `-var` may be a secret and we cannot tell which. Encrypting the
    #: blob is the only honest default, and `EncryptedText` is a TEXT
    #: TypeDecorator -- it cannot wrap JSONB. Nothing queries an individual
    #: entry (the set is read whole in `next_run`), so losing queryability
    #: costs nothing.
    #:
    #: NOT replicated, and that is inherited rather than overlooked: `Run` is
    #: absent from `replication_registry`, so a run-scoped column has nothing
    #: to register against.
    run_variables: Mapped[str | None] = mapped_column(EncryptedText, nullable=True)

    # Module impact analysis overrides (maps module coords to override storage paths)
    module_overrides: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    # Durable identity for module PR status/cancellation; overrides expire after retention.
    module_impact_module_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )

    #: This run carries an Ansible configure operation (#1988, #1973).
    #:
    #: A configure is a `Run` with a flag, not its own object type (#1974,
    #: settled 2026-10-16) -- so this sits with `is_destroy`, `plan_only`,
    #: `refresh_only` and `is_drift_detection` as one more thing a run can be.
    #: The composite case already had to be one run: two objects would mean the
    #: run goes terminal at the end of the apply, the CLI disconnects, and the
    #: operator never sees the configure they asked for.
    #:
    #: **`plan_only` is refused alongside this** (422, `workspace_settings`): a
    #: configure mutates hosts and has no plan/apply split to be the plan half
    #: of, and ansible's dry run is `--check`, which is its own run option in
    #: the shape of `refresh_only` (#1407 point 14).
    #:
    #: Set by the triggers (#1974): the `is-configure` run attribute, and a
    #: push that touches the workspace's Ansible config root on a workspace
    #: with `auto_configure_enabled`.
    is_configure: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )
    #: The ordered phases THIS run executes, snapshotted at creation (#2939).
    #:
    #: Written by `run_service.create_run` from
    #: `phase_sequence(**workspace capability booleans)`, and the same shape of
    #: snapshot as `pool_extra_ids` beside it: a run's shape must not be
    #: rewritten by somebody editing the workspace mid-flight.
    #:
    #: **It exists because no set of booleans can express it.** The claim loop
    #: discriminates on RUN columns rather than the workspace's, deliberately,
    #: and with five phases `is_configure=False, helm_enabled=True` is ambiguous
    #: between `(plan, apply, compare, deploy)` and `(compare, deploy)`. A
    #: fourth boolean would resolve that one case and the next capability would
    #: need a fifth; the ordered list is the honest representation and it is
    #: what `_claim_predecessor` already reasons over.
    #:
    #: What it then buys, each of which was previously hand-written: the claim's
    #: discriminators derive from it rather than from a pile of per-collision
    #: subqueries, `_hand_over_to_next_phase` can answer "what follows this
    #: phase" at all (nothing could before -- `phase_sequence` had no runtime
    #: reader), and #2952's per-run decline of the Terraform half becomes a
    #: shorter sequence rather than another flag.
    #:
    #: **NULL means "created before this column", not "no phases".** A rolling
    #: upgrade has old replicas creating runs that never set it, so the claim
    #: keeps the pre-#2939 discriminators for a NULL sequence -- which give
    #: exactly today's behaviour, since an old replica could not have created a
    #: Helm run in any case. That branch is the contraction to drop in 3.0, and
    #: until then it is what stops an in-flight run stalling mid-rollout.
    phase_sequence: Mapped[list[Any] | None] = mapped_column(JSONB, nullable=True)
    #: Whether this configure FOLLOWS an apply on the same run (#1974) -- the
    #: composite -- rather than being the whole of what the run does.
    #:
    #: Written from the workspace's setting of the same name at creation --
    #: `auto_apply_mode`'s shape, where the workspace holds the intent and the
    #: run records what it was created under. There is deliberately no per-run
    #: override: a standalone configure is already reachable per invocation
    #: (`is-configure`), so an override here would be a second way to say the
    #: same thing with no caller asking for it.
    #:
    #: It is a second boolean rather than a third value on `is_configure` for
    #: the reason the workspace's own pair is two booleans (#1966): a value that
    #: has to be parsed and kept in step across the API, the provider, MCP and
    #: the UI gets mistyped into a third meaning eventually, and a pair of
    #: booleans cannot be. The three legal rows are `(False, False)` for an
    #: ordinary run, `(True, False)` for a standalone configure and
    #: `(True, True)` for a composite; `(False, True)` is refused at the one
    #: `Run` constructor.
    #:
    #: **It is what tells the claim loop whether this run needs a plan.** A
    #: standalone configure has no plan/apply half, so it is claimed straight
    #: from `queued` into `configuring`; a composite is claimed as a plan, then
    #: an apply, then a configure. Without the distinction the plan tuple's
    #: `is_configure IS false` clause means a composite can never plan at all.
    configure_after_apply: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )

    #: Snapshotted from the workspace at run creation, like `ee_image` and the
    #: resource requests: it is what THIS run was dispatched with, and it has to
    #: stay answerable after the workspace setting moves. The runner composes its
    #: `ANSIBLE_INVENTORY_ENABLED` from these two (#2033).
    dynamic_inventory_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )
    inventory_scripts_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )
    #: The playbook THIS run executes, relative to the workspace's
    #: `config_directory`. Empty means the workspace's `default_playbook`.
    #:
    #: On the run rather than read from the workspace at dispatch, for the
    #: reason `target_addrs` is on the run: it is what this run was asked to
    #: do, and it has to stay answerable after the workspace default moves.
    #: The relationship is `vcs_branch`'s -- the workspace holds the default
    #: and an invocation may name something else (#1407 point 14).
    playbook: Mapped[str] = mapped_column(
        String(500), nullable=False, server_default="", default=""
    )
    #: `--limit` for this run, narrowing it the way `target_addrs` narrows a
    #: plan. Empty means the workspace's `default_limit`, which may itself be
    #: empty, meaning the whole resolved inventory.
    #:
    #: A git-driven or otherwise platform-decided configure leaves `playbook`
    #: empty: a push carries no run options, so it runs the workspace's declared
    #: default, and that is what bounds its blast radius (#1974).
    #:
    #: It may, however, carry a COMPUTED `ansible_limit` (#2229). A configure the
    #: platform derived -- from an inventory change, or chained onto an apply --
    #: is narrowed to the hosts whose resolved configuration actually moved,
    #: intersected with the workspace's own `default_limit`, so the stored value
    #: is never wider than the default it replaces. Empty still means "the
    #: workspace's default", which is what a wide derived run and every
    #: operator-queued run without a limit both record.
    ansible_limit: Mapped[str] = mapped_column(
        String(500), nullable=False, server_default="", default=""
    )

    # Drift detection
    is_drift_detection: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    has_changes: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    # True once the runner has uploaded `tofu show -json` output to storage.
    # Drives the optional `json-output` URL in plan responses so we don't
    # advertise a 404 on errored / older / not-yet-uploaded runs.
    has_json_output: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )

    # Plan resource-change counts parsed from the JSON plan output on
    # upload. Null until parsed (older runs, or parse failed); zero means
    # parsed-and-no-resources-of-that-kind. The UI distinguishes the two.
    resource_additions: Mapped[int | None] = mapped_column(Integer, nullable=True)
    resource_changes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    resource_destructions: Mapped[int | None] = mapped_column(Integer, nullable=True)
    resource_replacements: Mapped[int | None] = mapped_column(Integer, nullable=True)
    resource_imports: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Which resources the plan changes, recorded with those counts (see
    # `plan_resource_list`): `{"entries": [...], "omitted": N}`, already bounded
    # and redacted so the PR status comment can render it without reading the
    # plan. Null = not recorded (older run, Pulumi preview, unreadable plan);
    # an empty `entries` is the true statement that nothing changes.
    plan_resources: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)

    # Cost estimation (#871). Set once the runner uploads `cost_estimate.json`
    # (the native cost estimate of this plan's monthly delta).
    # `has_cost_estimate` gates the download URL the same way `has_json_output`
    # does; the min/max are the plan-total monthly range cached for cheap list
    # display (the full per-resource breakdown lives in the stored artifact).
    # Null on runs that pre-date the feature, errored before plan, or had cost
    # estimation disabled for the run.
    has_cost_estimate: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )
    cost_currency: Mapped[str | None] = mapped_column(String(8), nullable=True)
    cost_monthly_min: Mapped[float | None] = mapped_column(Float, nullable=True)
    cost_monthly_max: Mapped[float | None] = mapped_column(Float, nullable=True)
    # The monthly delta this run introduces (positive adds, negative removes),
    # cached from the same `cost_estimate.json` as the totals above. The engine
    # already computes it; caching it lets the PR status comment show a
    # difference without re-deriving a value that is fixed once the plan ends.
    # Null = no `diff` block in the artifact (anything written before this), not
    # zero — same "don't know" vs "nothing" distinction as the resource counts.
    cost_diff_min: Mapped[float | None] = mapped_column(Float, nullable=True)
    cost_diff_max: Mapped[float | None] = mapped_column(Float, nullable=True)

    # Job tracking (populated by listener after launching K8s Job)
    job_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    job_namespace: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # VCS metadata
    vcs_commit_sha: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    vcs_branch: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    vcs_pull_request_number: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Apply-then-merge bookkeeping (#282)
    # Populated when the apply gate rejects (e.g. branch protection blocks merge);
    # surfaced on the run UI and on the PR status comment.
    vcs_apply_blocked_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # VCS-side actor for comment-driven actions. Recorded directly (no Terrapod
    # identity mapping) — see "Authorization model" in #282.
    vcs_actor_login: Mapped[str | None] = mapped_column(String(255), nullable=True)
    vcs_actor_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    plan_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    plan_finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # The workspace state-version serial this run planned against, captured when the
    # run enters `planning` (#647). NULL = no baseline (first apply, or a plan-only
    # run) → the state-staleness guard never fires. If the workspace's current serial
    # later advances past this, the plan is stale and the run is auto-discarded.
    plan_state_serial: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Human-readable reason a run was discarded (state changed / plan expired /
    # superseded), surfaced as `discard-reason` in the run serializer (#646/#647).
    discard_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    apply_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    apply_finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: When the configure phase started, and NOT merely symmetric with the pair
    #: above (#1988).
    #:
    #: `_apply_status` derives the TFE apply sub-resource's status entirely from
    #: the run, and a run whose apply SUCCEEDED and whose configure then FAILED
    #: is `errored` with both apply timestamps set and a state version
    #: committed -- indistinguishable, from those two columns alone, from a run
    #: whose apply failed. Reporting it as a failed apply would be the opposite
    #: of what happened on the one surface an operator reads to decide whether
    #: to re-run, so the discrimination needs a signal and this is it.
    configure_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    configure_finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: The Helm compare and deploy phases' own pairs (#2939), mirroring the
    #: three above for the same two reasons: `_phase_start_of` measures a
    #: phase's stale clock from when THAT phase began, and a run whose apply
    #: succeeded and whose deploy then failed must not report as a failed apply.
    #:
    #: `compare_finished_at` is what the deploy's gate hangs off, exactly as
    #: `apply_finished_at` is what the composite's configure claim matches on:
    #: the hand-over is expressed by stamping the finish and clearing the Job,
    #: never by moving the run into the next phase's status, because the status
    #: change IS the claim and performing it here is the double-claim race.
    compare_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    compare_finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    deploy_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    deploy_finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_by: Mapped[str] = mapped_column(String(255), nullable=False, default="")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    workspace: Mapped[Workspace] = relationship(back_populates="runs")
    # No `engine` column, deliberately (#1536): a run's engine is its workspace's.
    # Engine is identity and never changes, so unlike resource_cpu there is
    # nothing to snapshot — join to the workspace, or take it from one already
    # loaded. `workspaces.engine` is the only place the fact is stored.

    __table_args__ = (
        Index("ix_runs_workspace_id", "workspace_id"),
        Index("ix_runs_status", "status"),
    )


# --- Audit Logs ---


class AuditLog(Base):
    """Audit log entry for API requests.

    Captures who did what, when, and the result. Sensitive data is redacted
    before persistence. Retained for a configurable number of days (default 90).

    IMMUTABLE THROUGH THE API, AND ONLY THROUGH THE API. There is no update or
    delete surface for these rows -- the audit router reads, and the retention
    sweep is the one writer that removes anything -- so nothing a caller can
    reach edits history. The database is a different matter: a row changed or
    removed directly in Postgres leaves no trace here, because nothing chains,
    signs or checksums these rows.

    So this table is a sound record for the case where the database itself is
    well protected, and it is NOT a replacement for a full-fledged log indexer
    configured to handle audit logs. Where the threat model includes someone
    with database access, the copy that answers it is the `terrapod.audit`
    structured log line (#2833), shipped off the box to an index with its own
    retention and its own access control. That line is emitted for every audited
    REQUEST, by the middleware, alongside the row -- the detail rows staged by
    `add_audit_events` and the PR-comment rows from `log_vcs_action` are in this
    table only, so an indexer sees that an action was requested and its result,
    and reads this table for the domain detail behind it.
    """

    __tablename__ = "audit_logs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    timestamp: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    actor_email: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    actor_ip: Mapped[str] = mapped_column(String(45), nullable=False, default="")
    action: Mapped[str] = mapped_column(
        String(40), nullable=False
    )  # HTTP method for API events; verb (apply/plan/merge/...) for VCS events
    resource_type: Mapped[str] = mapped_column(String(63), nullable=False, default="")
    resource_id: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    status_code: Mapped[int] = mapped_column(Integer, nullable=False)
    request_id: Mapped[str] = mapped_column(String(63), nullable=False, default="")
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="")

    # Dual-actor model (#282).
    # - actor_type: "terrapod_user" (HTTP/UI/API), "vcs_user" (PR comment),
    #   "system" (background tasks).
    # - origin: "api", "terrapod_ui", "pr_comment", "system".
    # - actor_login: VCS-side display login (e.g. GitHub username) when
    #   actor_type is vcs_user; empty otherwise.
    # - actor_id: provider-side immutable user id (e.g. GitHub user id) when
    #   actor_type is vcs_user; empty otherwise.
    actor_type: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="terrapod_user"
    )
    origin: Mapped[str] = mapped_column(String(20), nullable=False, server_default="api")
    actor_login: Mapped[str] = mapped_column(String(255), nullable=False, server_default="")
    actor_id: Mapped[str] = mapped_column(String(64), nullable=False, server_default="")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )

    __table_args__ = (
        Index("ix_audit_logs_timestamp", "timestamp"),
        Index("ix_audit_logs_actor_email", "actor_email"),
        Index("ix_audit_logs_resource", "resource_type", "resource_id"),
        Index("ix_audit_logs_actor_type", "actor_type"),
    )


# --- Run Triggers ---


class RunTrigger(Base):
    """Cross-workspace run trigger.

    When the source workspace completes an apply, the destination workspace
    automatically gets a new run queued. No data is passed — downstream
    workspaces read outputs via terraform_remote_state independently.
    """

    __tablename__ = "run_triggers"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    source_workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )

    workspace: Mapped[Workspace] = relationship(foreign_keys=[workspace_id])
    source_workspace: Mapped[Workspace] = relationship(foreign_keys=[source_workspace_id])

    __table_args__ = (
        sa.UniqueConstraint("workspace_id", "source_workspace_id", name="uq_run_triggers"),
        Index("ix_run_triggers_source_workspace_id", "source_workspace_id"),
    )


class WorkspaceRemoteStateConsumer(Base):
    """Producer-controlled cross-workspace state-read grant (#344).

    A row ``(producer_workspace_id, consumer_workspace_id)`` authorizes
    the consumer workspace's agent runs to read the producer
    workspace's state via ``terraform_remote_state``. Producer-owned:
    only the producer workspace's admin may create/delete a row. No
    rows for a producer ⇒ its state is not shared (secure by default).

    Independent of ``RunTrigger`` — neither implies the other (a run
    trigger is "re-run me when A applies"; this is "B may read A's
    state"). Mirrors the run-trigger edge shape; the deliberate
    difference is producer-side authorization.
    """

    __tablename__ = "workspace_remote_state_consumers"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    producer_workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    consumer_workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    created_by: Mapped[str] = mapped_column(String(255), nullable=False, default="")

    producer_workspace: Mapped[Workspace] = relationship(foreign_keys=[producer_workspace_id])
    consumer_workspace: Mapped[Workspace] = relationship(foreign_keys=[consumer_workspace_id])

    __table_args__ = (
        sa.UniqueConstraint(
            "producer_workspace_id",
            "consumer_workspace_id",
            name="uq_workspace_remote_state_consumers",
        ),
        Index("ix_wrsc_consumer_workspace_id", "consumer_workspace_id"),
        Index("ix_wrsc_producer_workspace_id", "producer_workspace_id"),
    )


# --- Notification Configurations ---


class NotificationConfiguration(Base):
    """Workspace-scoped notification configuration.

    Fires notifications on run lifecycle events to generic webhooks,
    Slack channels, or email addresses.
    """

    __tablename__ = "notification_configurations"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    destination_type: Mapped[str] = mapped_column(
        String(20), nullable=False
    )  # generic, slack, email
    url: Mapped[str] = mapped_column(String(2000), nullable=False, default="")
    token: Mapped[str | None] = mapped_column(EncryptedText, nullable=True)  # app-encrypted (#553)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    triggers: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=list)
    email_addresses: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=list)
    delivery_responses: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=list)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    workspace: Mapped[Workspace] = relationship()

    __table_args__ = (Index("ix_notification_configurations_workspace_id", "workspace_id"),)


# --- Run Tasks ---


class RunTask(Base):
    """Workspace-scoped run task definition.

    Configures a webhook hook for external validation at a specific stage
    of the run lifecycle (pre_plan, post_plan, pre_apply).
    """

    __tablename__ = "run_tasks"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    url: Mapped[str] = mapped_column(String(2000), nullable=False)
    # The shared secret Terrapod signs task webhooks with. Anyone holding it can
    # forge a task result, and a task result gates the apply when the task is
    # mandatory — so it is exactly as sensitive as the notification token beside
    # it (#1140). EncryptedText over the existing TEXT column: no migration, and
    # reads pass legacy plaintext through unchanged.
    hmac_key: Mapped[str | None] = mapped_column(EncryptedText, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    stage: Mapped[str] = mapped_column(String(20), nullable=False)  # pre_plan, post_plan, pre_apply
    enforcement_level: Mapped[str] = mapped_column(
        String(20), nullable=False, default="mandatory"
    )  # mandatory, advisory

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    workspace: Mapped[Workspace] = relationship()

    __table_args__ = (Index("ix_run_tasks_workspace_id", "workspace_id"),)


class TaskStage(Base):
    """Per-run stage execution instance.

    Created when a run reaches a stage boundary that has applicable run tasks.
    Tracks overall pass/fail for the stage.
    """

    __tablename__ = "task_stages"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    stage: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="pending"
    )  # pending/running/passed/failed/errored/canceled/overridden

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    results: Mapped[list["TaskStageResult"]] = relationship(
        back_populates="task_stage", cascade="all, delete-orphan"
    )

    # A run has exactly one stage per boundary (one post_plan, one pre_apply, …).
    # Enforced at the DB level so a concurrent cross-replica insert can't create a
    # duplicate (the read-then-insert idempotency in run_task_service is racy on
    # its own) (#742).
    __table_args__ = (
        Index("ix_task_stages_run_id", "run_id"),
        UniqueConstraint("run_id", "stage", name="uq_task_stages_run_stage"),
    )


class TaskStageResult(Base):
    """Individual task result within a stage.

    Each result corresponds to one RunTask webhook call. The external
    service reports pass/fail via the callback endpoint using the
    callback_token.
    """

    __tablename__ = "task_stage_results"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    task_stage_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("task_stages.id", ondelete="CASCADE"),
        nullable=False,
    )
    run_task_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("run_tasks.id", ondelete="SET NULL"),
        nullable=True,
    )
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="pending"
    )  # pending/running/passed/failed/errored/unreachable
    message: Mapped[str] = mapped_column(Text, nullable=False, default="")
    callback_token: Mapped[str] = mapped_column(String(255), nullable=False, default="")

    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )

    task_stage: Mapped[TaskStage] = relationship(back_populates="results")
    run_task: Mapped[RunTask | None] = relationship()

    __table_args__ = (Index("ix_task_stage_results_task_stage_id", "task_stage_id"),)


class RunHostResult(Base):
    """One row per `(run, host)`: the summary ansible reported for that host.

    Ansible's unit of outcome is the HOST, not the resource, so a configure's
    result is a set of these rather than a single status (#1928). Written from
    the `v2_playbook_on_stats` event the callback plugin emits.

    **This is the recap and it cannot tell you a host was unreachable.**
    Measured on ansible-core 2.18.3: with `ignore_unreachable: true`,
    `v2_runner_on_unreachable` fires while the summary reads `unreachable=0
    ignored=1`. So `saw_unreachable` is taken from the EVENT and not derived from
    these counters, and the per-host failure rows in `run_host_events` are
    load-bearing rather than an optimisation.

    **It is also not the denominator.** `stats.processed` holds only the hosts
    ansible heard about: with `serial: 1` and `any_errors_fatal: true` over four
    hosts failing in the first batch, the PLAY RECAP, the callback stream and
    this table all hold ONE host while three were in scope. Who was in scope
    comes from the run's resolved-inventory artifact (#2021) and nowhere else,
    which is why a reader shows "not reached" from that artifact rather than
    treating an absent row as success.

    **Not replicated, and that is structural.** `runs` is deliberately not
    replicated -- a run row is live execution state, not history -- and this FKs
    to it, so a follower would have no run to attach these to. The event stream
    itself is a blob under `runs/`, which the existing `run_vars` blob class
    already covers.
    """

    __tablename__ = "run_host_results"
    __table_args__ = (
        UniqueConstraint("run_id", "host", name="uq_run_host_results_run_host"),
        Index("ix_run_host_results_run", "run_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    #: Denormalised from the run so a reader can scope by workspace without a
    #: join, matching how every other per-run table here is queried.
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    #: Ansible's `inventory_hostname`. Not validated against
    #: `validate_host_name`: a host arriving from a git inventory source never
    #: passes through it, so this records what ansible reported rather than what
    #: Terrapod would have accepted.
    host: Mapped[str] = mapped_column(String(255), nullable=False)

    ok: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    changed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    unreachable: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    skipped: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rescued: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    ignored: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    #: True when an unreachable EVENT was seen for this host, whatever the
    #: counters say. See the class docstring: the two disagree by design once
    #: `ignore_unreachable` is in play, and the event is the truthful one.
    saw_unreachable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )


class RunHostEvent(Base):
    """A failed or unreachable task event. Those two kinds and no others (#1928).

    Everything ansible reports goes to the event stream in object storage; only
    these come into Postgres, and they buy two things a blob cannot: a run's
    failures are readable without fetching an object, and "has this task ever
    failed, anywhere" is a query.

    **That cross-run query keys on the task NAME, not the uuid.** Measured:
    `task._uuid` differs between runs of the same playbook (`...-049a-9886-...`
    against `...-c605-e824-...`), so it correlates events within one run and
    nothing across runs. Both are stored; the index is on the name.

    `payload_ref` points into the run's oversized-payload sidecar rather than
    holding the body: a single `gather_facts` result is 16.5 KB and one measured
    command result was 140 KB, which is not something to put in a row.
    """

    __tablename__ = "run_host_events"
    __table_args__ = (
        Index("ix_run_host_events_run_host", "run_id", "host"),
        #: The cross-run "has this task ever failed" query, scoped to a
        #: workspace because that is the boundary a reader has access to.
        Index("ix_run_host_events_task", "workspace_id", "task_name"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    host: Mapped[str] = mapped_column(String(255), nullable=False)
    #: `failed` or `unreachable`. A string rather than an enum for the reason
    #: every other status column here is one: a new kind is a migration either
    #: way, and an enum adds a type to drop and recreate.
    kind: Mapped[str] = mapped_column(String(20), nullable=False)

    task_name: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    task_action: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    #: Within-run correlation only -- see the class docstring.
    task_uuid: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    play_name: Mapped[str] = mapped_column(String(500), nullable=False, default="")

    #: `ignore_errors: true` was set, so the run carried on. Recorded because an
    #: ignored failure is still a failure somebody may want to see, and the
    #: recap counts it under `ignored` rather than `failures`.
    ignored: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    msg: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: The id of this event's payload in the run's oversized-payload sidecar,
    #: or NULL when the payload was small enough to stay in the stream.
    payload_ref: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: The plugin's own sequence number, so a reader can order events exactly as
    #: ansible produced them rather than by timestamp, which ties under forks.
    seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )


class PolicySet(Base):
    """A named collection of OPA/Rego policies evaluated during a run (#343).

    Scoping reuses the label-RBAC allow/deny model (same shape as Role):
    a policy set applies to a workspace when ``global_scope`` is true, or
    when the workspace's labels/name match the allow rules and don't match
    the deny rules. There are no org/team/project concepts.

    Policies must be written in Rego v1 (OPA 1.x) — Terrapod is a new
    project with no legacy policies to support.
    """

    __tablename__ = "policy_sets"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    enforcement_level: Mapped[str] = mapped_column(
        String(20), nullable=False, default="advisory"
    )  # advisory, mandatory
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    # Scoping. global_scope=True → applies to every workspace. Otherwise the
    # label-RBAC allow/deny rules below decide (mirrors Role).
    global_scope: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    allow_labels: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    allow_names: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    deny_labels: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    deny_names: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)

    # Source discriminator. "inline" = policies managed via API/UI CRUD (default).
    # "vcs" = policies synced from a git repo; inline CRUD is rejected.
    source: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="inline", default="inline"
    )  # inline, vcs

    # VCS configuration (populated when source=vcs)
    vcs_connection_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("vcs_connections.id", ondelete="SET NULL"),
        nullable=True,
    )
    vcs_connection: Mapped[VCSConnection | None] = relationship(
        "VCSConnection", foreign_keys=[vcs_connection_id], lazy="joined"
    )
    vcs_repo_url: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    vcs_branch: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    policy_path: Mapped[str] = mapped_column(String(500), nullable=False, default="")

    # Evaluate a set's files together in one `opa eval` so policies can share
    # helper rules and data, rather than one `opa eval` per policy (#1842).
    # Opt-in: off leaves a set evaluating exactly as it always has.
    shared_evaluation: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # The files a set carries that are not themselves policies: `.yaml`/`.yml`/
    # `.json` data, and `.rego` helpers defining no `deny`/`warn`. Keyed by
    # filename WITH the extension — that is what tells OPA how to load each one.
    # Always synced, used only when `shared_evaluation` is on, so flipping the
    # flag takes effect without waiting for the next poll.
    support_files: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    vcs_last_commit_sha: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    vcs_last_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    vcs_last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)

    created_by: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    policies: Mapped[list["Policy"]] = relationship(
        back_populates="policy_set", cascade="all, delete-orphan"
    )

    __table_args__ = (Index("ix_policy_sets_name", "name"),)


class Policy(Base):
    """A single Rego policy belonging to a policy set (#343).

    The Rego source is stored inline — policies are small text documents,
    so there is no object-storage round trip.
    """

    __tablename__ = "policies"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    policy_set_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("policy_sets.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    rego: Mapped[str] = mapped_column(Text, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    policy_set: Mapped[PolicySet] = relationship(back_populates="policies")

    __table_args__ = (
        sa.UniqueConstraint("policy_set_id", "name", name="uq_policies_set_name"),
        Index("ix_policies_policy_set_id", "policy_set_id"),
    )


class PolicyEvaluation(Base):
    """The outcome of evaluating one policy set against one run (#343).

    One row per (run, policy set). ``result`` holds the per-policy detail
    (pass/fail, deny messages). ``policy_set_id`` is SET NULL on policy-set
    deletion so the evaluation history survives; ``policy_set_name`` is a
    snapshot kept for display in that case.
    """

    __tablename__ = "policy_evaluations"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    policy_set_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("policy_sets.id", ondelete="SET NULL"),
        nullable=True,
    )
    policy_set_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    # Enforcement level snapshotted at evaluation time — a later edit of the
    # policy set must not retroactively change a recorded run's gating.
    enforcement_level: Mapped[str] = mapped_column(String(20), nullable=False)
    outcome: Mapped[str] = mapped_column(String(20), nullable=False)  # passed, failed, errored
    result: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)

    overridden_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    overridden_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )

    __table_args__ = (
        sa.UniqueConstraint("run_id", "policy_set_id", name="uq_policy_evaluations_run_set"),
        Index("ix_policy_evaluations_run_id", "run_id"),
        Index("ix_policy_evaluations_policy_set_id", "policy_set_id"),
    )


class SecurityScanResult(Base):
    """The deterministic IaC-security-scan outcome for one run (#1036).

    One row per run (the scan may run one or both engines; each finding carries
    its own ``engine`` tag). Parallel to :class:`PolicyEvaluation` — the OPA
    policy gate's structural twin, but the rules are prebuilt (Checkov/Trivy)
    instead of operator-authored Rego. ``enforcement_level`` and
    ``severity_threshold`` are snapshotted at scan time so a later workspace
    edit can't retroactively change a recorded run's gating.
    """

    __tablename__ = "security_scan_results"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    # Engine(s) that produced this result: "checkov", "trivy", or "both".
    engine: Mapped[str] = mapped_column(String(20), nullable=False, default="")
    # Snapshotted at scan time (see class docstring).
    enforcement_level: Mapped[str] = mapped_column(String(20), nullable=False)
    severity_threshold: Mapped[str] = mapped_column(String(20), nullable=False, default="high")
    outcome: Mapped[str] = mapped_column(String(20), nullable=False)  # passed, failed, errored
    # Normalized findings: list of {engine, rule_id, severity, title, resource,
    # resource_type, file, start_line, end_line, remediation}.
    findings: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, nullable=False)
    # Severity histogram + counts: {critical, high, medium, low, unknown, total,
    # blocking}.
    summary: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    # Scanner error text when outcome == "errored" (surfaced to the operator).
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    overridden_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    overridden_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )

    __table_args__ = (
        sa.UniqueConstraint("run_id", name="uq_security_scan_results_run"),
        Index("ix_security_scan_results_run_id", "run_id"),
    )


class AIPolicyEvaluation(Base):
    """The AI policy gate's verdict for one run (#1766).

    One row per run, parallel to :class:`SecurityScanResult` and
    :class:`PolicyEvaluation`: three gates, one shape. `enforcement_level` and
    `risk_threshold` are snapshotted at evaluation time so a later config or
    workspace edit cannot retroactively change how a recorded run was gated.

    The verdict comes from the plan summary's own model call rather than a
    second one -- `summariser` extends its forced tool schema with a
    `policy_verdict` field when the gate applies -- so a row here always has a
    sibling `plan_summaries` row, and the token cost of gating is zero beyond
    the summary the deployment was already paying for.

    `outcome` is one of:
      * `passed`   -- allowed, and below the risk threshold.
      * `failed`   -- the model denied, or `risk_level` met the threshold.
      * `errored`  -- no usable verdict. A mandatory gate fails CLOSED on this,
                      so the reason matters to whoever has to clear it, and
                      `error` carries it in the operator's words rather than a
                      stack trace. Budget exhaustion is an `errored` outcome
                      with its own recognisable message, because "the fleet has
                      spent its tokens" and "the model refused this plan" need
                      different responses from an operator.
    """

    __tablename__ = "ai_policy_evaluations"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    # Snapshotted at evaluation time (see class docstring).
    enforcement_level: Mapped[str] = mapped_column(String(20), nullable=False)
    risk_threshold: Mapped[str] = mapped_column(String(20), nullable=False, default="off")
    outcome: Mapped[str] = mapped_column(String(20), nullable=False)  # passed, failed, errored
    #: The model's own words: {"decision": "allow"|"deny", "reasons": [...]}.
    #: Stored verbatim so an operator reading a block sees what the model was
    #: asked and what it answered, not a boolean we distilled from it.
    verdict: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    #: The summary's risk score at evaluation time, so a threshold block is
    #: explicable without joining to a `plan_summaries` row that a later
    #: regenerate may have replaced.
    risk_level: Mapped[str] = mapped_column(String(20), nullable=False, default="")
    #: Why the gate could not decide; surfaced to the operator verbatim.
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    overridden_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    overridden_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )

    __table_args__ = (
        sa.UniqueConstraint("run_id", name="uq_ai_policy_evaluations_run"),
        Index("ix_ai_policy_evaluations_run_id", "run_id"),
    )


class PlanSummary(Base):
    """LLM-generated summary attached to a plan (#401).

    One-to-one with Run, keyed by (run_id). The summariser fires once
    when the plan phase reaches a terminal state and stores the result
    here, then emits a `plan_summary_ready` SSE event. Stored separately
    from `runs` so the column footprint of a 50-million-row table
    doesn't grow for a feature only some deployments enable, and so the
    (potentially large) description text doesn't bloat cold reads.

    `kind` distinguishes two skills the API runs:
      - "plan_summary": successful plan → describe proposed changes
        and rate risk. Input: PLAN_JSON + code.
      - "failure_analysis": errored plan → explain why it failed and
        suggest fixes. Input: plan log + code.

    Field reuse across kinds:
      - description: change summary OR failure explanation.
      - risk_level: change-risk severity OR failure severity.
      - risk_factors: discrete risks ({severity,title,detail,address})
        OR suggested fixes (same shape — severity = "how critical to
        apply this fix"). The UI renders them differently per kind.

    Status values:
      - "pending": handler started, no result yet (transient)
      - "ready": model returned a parseable structured response
      - "skipped": daily budget hit, or workspace mode == "disabled"
      - "errored": model call failed (HTTP / parse / refusal)

    The handler upserts on (run_id) so retries on the same run are
    idempotent — a "ready" row is never overwritten by a later errored
    attempt for the same plan.
    """

    __tablename__ = "plan_summaries"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("runs.id", ondelete="CASCADE"),
        nullable=False,
    )

    kind: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="plan_summary", default="plan_summary"
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")

    # Model fields — populated when status == "ready"
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    risk_level: Mapped[str] = mapped_column(
        String(20), nullable=False, default=""
    )  # "low", "medium", "high", "critical", "" for non-ready
    risk_factors: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, nullable=False)

    # Telemetry / debugging
    model: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_message: Mapped[str] = mapped_column(Text, nullable=False, default="")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    __table_args__ = (sa.UniqueConstraint("run_id", name="uq_plan_summaries_run"),)


class PlanSummaryMessage(Base):
    """One turn in the AI plan-summary chat thread (#463).

    Attached to a PlanSummary; the initial structured summary stays on
    the parent `PlanSummary` row (description + risk_factors). This
    table only stores conversational follow-ups — user questions and
    assistant replies — that build on top of that initial summary.

    Roles:
      - "user": operator follow-up question
      - "assistant": model reply

    Each assistant row carries its own telemetry (model, token counts,
    error) so the daily-budget gate debits per turn and an operator
    can audit cost across the thread. User rows have zero tokens; the
    columns exist so the table shape is uniform.

    Ordering is by `(plan_summary_id, created_at)` — the SDK / API
    returns rows in chronological order. uuid7 IDs are time-ordered
    too, so PK order matches `created_at` order for any sane clock.
    """

    __tablename__ = "plan_summary_messages"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    plan_summary_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("plan_summaries.id", ondelete="CASCADE"),
        nullable=False,
    )
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")

    # Telemetry — meaningful on assistant rows, zero on user rows.
    model: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_message: Mapped[str] = mapped_column(Text, nullable=False, default="")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )

    __table_args__ = (
        sa.CheckConstraint(
            "role IN ('user', 'assistant')",
            name="ck_plan_summary_messages_role",
        ),
        sa.Index(
            "ix_plan_summary_messages_plan_created",
            "plan_summary_id",
            "created_at",
        ),
    )


class ArchitectureCritique(Base):
    """State-based, whole-system AI architecture critique (#1036 Part 2 / #963).

    Distinct from PlanSummary (which reviews a *change*, from a plan): this
    reviews the system **as it exists**, inferred from a workspace's current
    Terraform **state** — plus the state resource graph, the cost estimate,
    and the deterministic security-scan findings — and critiques it across
    resilience / security / cost / well-architected dimensions, grounded in
    that data (judgment is the model's; the facts are the deterministic
    inputs').

    One row per critiqued (workspace, state_version): regenerating over the
    same state version upserts (idempotent — a "ready" row is not overwritten
    by a later errored attempt for the same state), and a new state version
    gets a fresh row. Old rows CASCADE away with their state version when
    retention prunes it; the latest state version (hence the current critique)
    is never pruned.

    RBAC (hard): the critique is derived from the secret-bearing state blob, so
    reading it requires ``state:read`` — the same trust as downloading the
    state it comes from. Stored separately from ``workspaces`` so the large
    narrative doesn't bloat cold workspace reads and the feature's columns
    don't burden a table every deployment has.

    Status: "pending" (started, no result), "ready" (parseable result),
    "skipped" (daily budget hit or workspace mode disabled), "errored"
    (model HTTP / parse / refusal).
    """

    __tablename__ = "architecture_critiques"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    state_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("state_versions.id", ondelete="CASCADE"),
        nullable=False,
    )
    # Denormalised for display without a join to state_versions.
    state_serial: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")

    # Model fields — populated when status == "ready".
    # architecture: the inferred system ({summary, tiers, data_stores, blast_radius}).
    architecture: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    # risk_level: the overall grade ("low"/"medium"/"high"/"critical", "" for non-ready).
    risk_level: Mapped[str] = mapped_column(String(20), nullable=False, default="")
    # findings: discrete critique items, same shape as plan-summary risk_factors
    # plus a per-item category + recommendation + grounded_in provenance.
    findings: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, nullable=False)
    # deferred: concerns the critic could not judge from the data it was given
    # (the "needs attribute review" list) — surfaced so operators see the gaps.
    deferred: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)

    # Telemetry / debugging.
    model: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_message: Mapped[str] = mapped_column(Text, nullable=False, default="")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    __table_args__ = (
        sa.UniqueConstraint("state_version_id", name="uq_architecture_critiques_state_version"),
        sa.Index(
            "ix_architecture_critiques_workspace_created",
            "workspace_id",
            "created_at",
        ),
    )


class ArchitectureCritiqueMessage(Base):
    """One turn in the AI architecture-critique chat thread (#1036 Part 2).

    Attached to an ArchitectureCritique; the initial structured critique stays
    on the parent row (architecture + findings). This table stores only
    conversational follow-ups — operator questions and model replies — that
    build on that initial critique (e.g. "how would I make the data tier HA?").

    Roles: "user" (operator follow-up), "assistant" (model reply). Each
    assistant row carries its own telemetry so the daily-budget gate debits per
    turn; user rows have zero tokens. Ordering is by (critique_id, created_at).
    """

    __tablename__ = "architecture_critique_messages"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    critique_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("architecture_critiques.id", ondelete="CASCADE"),
        nullable=False,
    )
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")

    # Telemetry — meaningful on assistant rows, zero on user rows.
    model: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_message: Mapped[str] = mapped_column(Text, nullable=False, default="")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )

    __table_args__ = (
        sa.CheckConstraint(
            "role IN ('user', 'assistant')",
            name="ck_architecture_critique_messages_role",
        ),
        sa.Index(
            "ix_architecture_critique_messages_critique_created",
            "critique_id",
            "created_at",
        ),
    )


class CostSummary(Base):
    """LLM-generated *enhancement* of a run's cost estimate (#871).

    One-to-one with Run, keyed by (run_id). Rides the same switch as the
    plan summary (``ai_summary.enabled`` + the per-workspace mode) and is
    stored separately from ``runs`` for the same reasons ``plan_summaries``
    is (footprint + cold-read bloat).

    **Provenance is a hard invariant.** This row holds AI *polish* only —
    a plain-language narrative of the engine-derived cost estimate plus
    optional savings *advisories* (Savings Plans / reserved / spot /
    rightsizing). It NEVER holds, restates, or replaces the authoritative
    deterministic figures: those live in the ``cost_estimate.json`` artifact and the
    ``runs`` cost columns, and are served by the data-only cost-estimate
    endpoint. Any dollar amount an advisory carries is an AI *estimate*,
    tagged ``source: "ai-estimate"`` in the ``advisories`` JSON, is never a
    gate, and is always rendered distinctly from the data figures.

    ``advisories`` is a list of ``{kind, title, detail, monthly_saving:
    {min, max}, source}`` objects (``kind`` ∈ savings_plan / reserved /
    spot / rightsizing / other; ``source`` is always ``"ai-estimate"``).

    Status values mirror PlanSummary: pending / ready / skipped / errored.
    The handler upserts on (run_id) so retries are idempotent and a
    ``ready`` row is never overwritten by a later errored attempt.
    """

    __tablename__ = "cost_summaries"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("runs.id", ondelete="CASCADE"),
        nullable=False,
    )

    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")

    # Model fields — populated when status == "ready".
    #
    # estimated_resources is the PRIMARY output (#871 reframe): the model's own
    # monthly estimate for resources the deterministic engine could NOT
    # price — the "unpriced" bucket (unmapped types, and providers the engine doesn't
    # cover, e.g. Azure/GCP) plus usage-driven dimensions it omits. Each carries
    # `source: "ai-estimate"` (stamped server-side), is shown as a separate
    # overlay beside the authoritative deterministic figures, and is NEVER summed into the
    # deterministic total. narrative + advisories are the secondary, human-readable bonus.
    estimated_resources: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, nullable=False
    )
    narrative: Mapped[str] = mapped_column(Text, nullable=False, default="")
    advisories: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, nullable=False)

    # Telemetry / debugging
    model: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_message: Mapped[str] = mapped_column(Text, nullable=False, default="")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    __table_args__ = (sa.UniqueConstraint("run_id", name="uq_cost_summaries_run"),)


class CostSummaryMessage(Base):
    """One turn in the AI cost-estimate chat thread (#871).

    The cost analogue of :class:`PlanSummaryMessage` — attached to a
    ``CostSummary``, it stores conversational follow-ups (operator questions +
    model replies) that build on top of the initial estimate/advisories the
    parent ``CostSummary`` row holds. The chat is grounded in the derived cost
    estimate only (the same ``cost_estimate.json`` the summariser reads), never
    Terraform state or the plan JSON.

    Roles: ``"user"`` (operator question) / ``"assistant"`` (model reply). Each
    assistant row carries its own telemetry so the daily budget debits per turn;
    user rows have zero tokens (columns exist so the shape is uniform). Ordering
    is ``(cost_summary_id, created_at)`` — chronological; uuid7 IDs are
    time-ordered so PK order matches.
    """

    __tablename__ = "cost_summary_messages"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    cost_summary_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("cost_summaries.id", ondelete="CASCADE"),
        nullable=False,
    )
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")

    # Telemetry — meaningful on assistant rows, zero on user rows.
    model: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_message: Mapped[str] = mapped_column(Text, nullable=False, default="")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )

    __table_args__ = (
        sa.CheckConstraint(
            "role IN ('user', 'assistant')",
            name="ck_cost_summary_messages_role",
        ),
        sa.Index(
            "ix_cost_summary_messages_cost_created",
            "cost_summary_id",
            "created_at",
        ),
    )


# Onboarding session lifecycle (#824 P2). A session is workspace-scoped and
# discovers existing, unmanaged cloud resources, then generates copy-pasteable
# ``resource`` + ``import {}`` config. The stages map onto where each runs:
#   pending      created; nothing discovered yet
#   schema_ready D1 discovery surface captured (in the API, credential-less —
#                `tofu providers schema` needs no cloud creds)
#   querying     a runner discovery run is in flight (D2 query + D3 generate,
#                using the workspace's engine/version + the pool's cloud creds)
#   config_ready cleaned resource+import config generated and ready to review
#   run_created  an import-only run was created from the generated config (the
#                normal, gated plan path — a mis-guess fails safe as a
#                create/replace the operator sees and doesn't merge)
#   errored / canceled  terminal
ONBOARDING_STATUSES = (
    "pending",
    "schema_ready",
    "querying",
    "config_ready",
    "run_created",
    "errored",
    "canceled",
)

# The ``Run.source`` value for the D2/D3 runner discovery run a session
# dispatches. It reuses the whole run pipeline (pool dispatch, listener, Job,
# reconciler) but is handled specially: it is always plan-only, generates config
# from an empty dir (no configuration version), and never posts VCS status,
# notifications, run triggers, or mutates workspace state. run_service and
# run_reconciler key their onboarding-specific branches off this literal.
ONBOARDING_DISCOVERY_SOURCE = "onboarding-discovery"


class OnboardingSession(Base):
    """A workspace-scoped resource-onboarding discovery session (#824 P2).

    Drives the discovery engine (terrapod-query, #823): D1 schema in the API,
    D2/D3 query+generate on the runner, then a gated import-only run. Read-only
    throughout discovery — the only mutating step is the operator-confirmed
    import run, which goes through the normal run gate. Gated per workspace by
    the ``workspace:onboard`` capability; the AI mode (natural-language + config
    cleanup) is the optional part, keyed on ``ai_onboarding.enabled``.
    """

    __tablename__ = "onboarding_sessions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    # One of ONBOARDING_STATUSES. Validated at the service layer.
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="pending", server_default="pending"
    )
    # The terraform/tofu provider being onboarded, e.g. "aws". A session covers
    # one provider; onboard several by running several sessions.
    provider: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # The engine + resolved engine version D1 ran with — the other two-thirds of
    # the Redis surface-cache key (with `provider`). Small scalars only: the bulky
    # D1 discovery **surface** itself (the provider schema — generic, regenerable,
    # version-stable) is NEVER persisted here; it lives solely in a time-limited
    # Redis cache (see onboarding_service). These pin the key so a later change to
    # the workspace's engine/version doesn't orphan a session's surface.
    engine: Mapped[str] = mapped_column(String(20), nullable=False, default="")
    engine_version: Mapped[str] = mapped_column(String(50), nullable=False, default="")
    # Optional provider version *constraint* the discovery pins in its generated
    # ``providers.tf`` (e.g. "< 6.0", "~> 5.0"). Empty = unconstrained (latest).
    # Discovery writes its own minimal provider block (it does NOT read the
    # workspace's config), so without this it always resolves the newest provider;
    # pinning lets an operator match the version they actually run (e.g. AWS v5,
    # which lacks the per-resource `region` attribute v6 stamps on everything).
    # Part of the Redis surface-cache key — a v5 and a v6 schema differ.
    provider_version: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", server_default=""
    )

    # Operator/AI-selected data-source types to query in D2 (e.g. ["aws_vpcs"]).
    selected_types: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default="[]"
    )
    # D2: raw query results — the import-candidate ids found, per type.
    query_results: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)

    # D3: the generated, cleaned config. Split so the UI can show each: the
    # `resource {}` blocks (post-cleanup — null/empty ConflictsWith attributes
    # pruned so the config actually plans) and the `import {}` blocks. Text is
    # unbounded; a very large estate that outgrows a row is a follow-up (move to
    # object storage), not a foundation concern.
    generated_config: Mapped[str | None] = mapped_column(Text, nullable=True)
    import_blocks: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Optional AI-polished view of the discovery output (#824 Phase A). The AI
    # renames resources from their tags, groups, and comments — it NEVER alters
    # an attribute value or an import id (enforced by a local value-preservation
    # check, not trust). Stored SEPARATELY so the deterministic, guaranteed-
    # import-clean `generated_config`/`import_blocks` are never lost — the UI
    # toggles raw↔polished and apply can always fall back to raw. Both halves
    # move together: a rename in `polished_config` is mirrored into the
    # `to = <addr>` of `polished_import_blocks` deterministically (the AI supplies
    # a rename map, not edits to the import ids). Null until the polish lands (or
    # if it was rejected / AI disabled); `ai_assisted` gates whether it exists.
    polished_config: Mapped[str | None] = mapped_column(Text, nullable=True)
    polished_import_blocks: Mapped[str | None] = mapped_column(Text, nullable=True)

    # The runner discovery run that produced query_results/config (D2/D3), and
    # the resulting gated import-only run. Bare nullable UUIDs (no FK), matching
    # the Run.listener_id precedent — a deleted run must not cascade-delete the
    # onboarding history, and the serializer resolves them on read.
    discovery_run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    result_run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)

    # Whether the optional AI mode assisted this session (naming, cleanup, chat).
    ai_assisted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    # Human-readable failure detail when status == "errored".
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")

    created_by: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    __table_args__ = (sa.Index("ix_onboarding_sessions_workspace", "workspace_id", "created_at"),)


class ReplicationEvent(Base):
    """Outbox row: "this entity changed" (#960 phase 3, #1110).

    Deliberately a **notification, not a snapshot**. It records the class, the
    id and the operation — never the row's contents. The follower fetches the
    current state when it applies the event, which makes replay idempotent and
    self-healing: two stale events for the same row both deliver today's value,
    and an event whose row has since been deleted resolves to nothing rather
    than resurrecting an old copy. It also means the outbox never has to carry
    a versioned copy of every entity's schema.

    ``id`` is a plain autoincrementing bigint precisely because it is the
    replication cursor: it must be monotonic and densely ordered, which a UUIDv7
    primary key is not (concurrent transactions commit out of key order).
    """

    __tablename__ = "replication_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    entity_class: Mapped[str] = mapped_column(String(64), nullable=False)
    # String, not UUID: not every replicated entity is UUID-keyed (users are
    # keyed by email), and the cursor path never needs to interpret it.
    entity_id: Mapped[str] = mapped_column(String(255), nullable=False)
    op: Mapped[str] = mapped_column(String(10), nullable=False)  # upsert | delete
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc
    )
    # Which node produced the change. Applying a replicated write must not
    # generate an event attributed to the applier, or the pair ping-pongs.
    origin_node: Mapped[str] = mapped_column(String(255), nullable=False, default="")

    __table_args__ = (Index("ix_replication_events_class_id", "entity_class", "entity_id"),)


class ReplicationCursor(Base):
    """How far this node has consumed from its peer (#960 phase 3, #1110).

    Durable rather than Redis-held: losing it silently restarts replication from
    zero, and the operator would have no way to tell that from "nothing has
    changed yet". Per-class rather than global so a backfill can resume where it
    stopped instead of restarting a large class from the beginning.

    ``entity_class`` is the literal ``"*"`` for the shared event-stream cursor;
    a real class name means a backfill in progress.
    """

    __tablename__ = "replication_cursors"

    entity_class: Mapped[str] = mapped_column(String(64), primary_key=True)
    # Event id for "*"; last-seen primary key (as text) for a backfill.
    position: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    # Set while a backfill is running, cleared when the class is caught up. The
    # follower must not report itself in sync mid-backfill.
    backfilling: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # What the peer said its newest event was, at the last successful pull
    # (#1165). Stored rather than derived because the follower cannot work it
    # out alone: its page is capped, so a full page means "there is more" and
    # nothing about how much more. Nullable — a node that has never pulled, or
    # whose peer predates this, has no answer rather than a misleading zero.
    peer_latest_position: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # When the oldest event this node had NOT yet applied was recorded, as of
    # that same pull. Turns a count of events into a duration. Null when caught
    # up.
    oldest_unapplied_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, onupdate=now_utc
    )


# ── OCI Distribution registry (#1408) ──────────────────────────────────────


class OCIRepository(Base):
    """A container image repository, e.g. ``terrapod/ansible-ee``.

    A row exists once anything has been pushed or pulled through under the name.
    ``upstream`` distinguishes the two populations that share the surface: a
    locally pushed repository (``None``) versus a pull-through mirror of an
    upstream one, which records where its content came from. They differ in
    lifecycle — pulled-through content expires on TTL like every other Terrapod
    cache, while pushed content is operator-owned and only ever removed
    deliberately.
    """

    __tablename__ = "oci_repositories"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    #: Full repository name. 255 is the spec's limit, not an arbitrary choice.
    name: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    #: Upstream registry host for a pull-through mirror; NULL for pushed content.
    upstream: Mapped[str | None] = mapped_column(String(255), nullable=True)
    labels: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    owner_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )

    __table_args__ = (sa.Index("ix_oci_repositories_upstream", "upstream"),)


class OCIBlob(Base):
    """A content-addressed blob, shared across every repository that references it.

    Global by digest rather than per-repository, which is what makes
    cross-repository mount possible and stops two images with a common base
    layer storing those bytes twice. Access is mediated by
    :class:`OCIRepositoryBlob`, never by this row.
    """

    __tablename__ = "oci_blobs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    #: ``algorithm:hex``. Long enough for sha512 (7 + 128) with room to spare.
    digest: Mapped[str] = mapped_column(String(140), nullable=False, unique=True)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    storage_key: Mapped[str] = mapped_column(String(500), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    #: Drives TTL expiry of pulled-through content, and would inform a future
    #: reference-walk GC's grace period for pushed content.
    last_accessed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )


class OCIRepositoryBlob(Base):
    """Which repositories may serve which blobs.

    The spec scopes blob reads per repository, so this decides access: a blob
    existing is not permission to pull it from an arbitrary repository name.
    It is also the edge set a reference-walk GC traverses, and what a
    cross-repository mount writes rather than re-uploading bytes.
    """

    __tablename__ = "oci_repository_blobs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    repository_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("oci_repositories.id", ondelete="CASCADE"), nullable=False
    )
    blob_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("oci_blobs.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )

    __table_args__ = (
        sa.UniqueConstraint("repository_id", "blob_id", name="uq_oci_repo_blob"),
        sa.Index("ix_oci_repository_blobs_blob_id", "blob_id"),
    )


class OCIManifest(Base):
    """A manifest or manifest list, content-addressed within a repository.

    Repository-scoped where blobs are global, because a manifest is only
    meaningful alongside the layers of the repository that holds it, and because
    deleting a repository should take its manifests with it while leaving shared
    blobs for their other referents.
    """

    __tablename__ = "oci_manifests"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    repository_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("oci_repositories.id", ondelete="CASCADE"), nullable=False
    )
    digest: Mapped[str] = mapped_column(String(140), nullable=False)
    #: Returned verbatim on GET — a client that receives the wrong media type
    #: for a manifest list will fail to resolve the right architecture.
    media_type: Mapped[str] = mapped_column(String(140), nullable=False)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    storage_key: Mapped[str] = mapped_column(String(500), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    last_accessed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    #: The digest this manifest is attached to, when it declares a `subject` —
    #: a signature, an SBOM, an attestation. Denormalised out of the manifest
    #: body because the referrers API queries by it, and reading and parsing
    #: every manifest in a repository to answer one lookup does not scale.
    subject_digest: Mapped[str | None] = mapped_column(String(140), nullable=True)
    #: What kind of artifact this is, for the referrers API's `artifactType`
    #: filter. Taken from the manifest's own `artifactType`, falling back to
    #: `config.mediaType` as the spec directs for an image manifest.
    artifact_type: Mapped[str | None] = mapped_column(String(140), nullable=True)
    #: The manifest's annotations, returned in each referrers descriptor so a
    #: client can tell attachments apart without fetching every one of them.
    annotations: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        sa.UniqueConstraint("repository_id", "digest", name="uq_oci_manifest_repo_digest"),
        # The referrers API's only query shape. Without it, listing attachments
        # is a scan of every manifest in the repository.
        sa.Index("ix_oci_manifests_subject", "repository_id", "subject_digest"),
    )


class OCITag(Base):
    """A mutable name pointing at a manifest digest.

    Tags move; digests do not. Kept as its own row rather than a column on the
    manifest because several tags may point at one manifest, and because
    retagging must not disturb the manifest's own identity.
    """

    __tablename__ = "oci_tags"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    repository_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("oci_repositories.id", ondelete="CASCADE"), nullable=False
    )
    #: The spec caps tags at 128 characters.
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    manifest_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("oci_manifests.id", ondelete="CASCADE"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )
    #: When this tag was last confirmed against upstream (#1425). Distinct from
    #: `updated_at`, which moves only when the tag is repointed: a tag confirmed
    #: *unchanged* has been checked without having moved, and conflating the two
    #: would make every successful revalidation look like a retag.
    #:
    #: NULL is load-bearing rather than merely unset — it marks a tag as locally
    #: pushed, and locally pushed tags are never revalidated. A mirror repository
    #: can hold both kinds at once, and without this an upstream image sharing a
    #: name with a pushed one would replace it.
    revalidated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (sa.UniqueConstraint("repository_id", "name", name="uq_oci_tag_repo_name"),)


class OCIUploadSession(Base):
    """An in-progress chunked blob upload.

    In Postgres rather than memory because the API is multi-replica with no
    session affinity: `POST` opens the session on one replica and each `PATCH`
    may land on another. Holding this in process state would work in every test
    and fail in production under more than one replica — principle 11 applied to
    a new surface, and the single most likely thing here to be got wrong.
    """

    __tablename__ = "oci_upload_sessions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    repository_name: Mapped[str] = mapped_column(String(255), nullable=False)
    #: Bytes received so far. The spec requires each chunk's Content-Range to
    #: begin exactly here, so this is the authority for accepting a chunk.
    offset: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    #: Number of chunks written; also the next chunk's sequence number, which is
    #: what makes a lexicographic listing the concatenation order.
    chunk_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    #: Abandoned sessions are reaped on this, so a client that starts a push and
    #: disappears does not leak chunks into object storage indefinitely.
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    __table_args__ = (sa.Index("ix_oci_upload_sessions_updated_at", "updated_at"),)


def subject_matches(model, identity_subject: str | None):
    """SQL for "this assignment is unpinned, or pinned to exactly this subject".

    Shared by both role resolvers -- `dependencies._resolve_user_roles` for tokens and
    `sso_service._load_internal_assignments` for logins -- so the rule cannot drift
    between them. A rule applied in one and not the other is a hole, because the other
    path becomes the way around it (GHSA-3m8x-ff8g-7x8c).

    An unpinned assignment (``subject IS NULL``) is the normal case and always matches,
    because an operator types an address and a ``sub`` is opaque. A pinned one matches
    only its own subject, so an unknown subject matches unpinned assignments only --
    the fail-closed direction.
    """
    if identity_subject is None:
        return model.subject.is_(None)
    return or_(model.subject.is_(None), model.subject == identity_subject)


# --- Ansible inventory (#1967, #1968) ---
#
# Eight tables, one per structure ansible's inventory actually has, because the
# structures have one-to-many and many-to-many mappings and a faithful
# representation is what lets a second concern contribute to a group it does not
# own. The earlier shape put group membership in a JSONB array on the host and
# had no group entity at all, so `group_vars` and `[group:children]` could not
# be expressed at all.
#
# ## Everything is workspace-scoped, and the keys enforce it
#
# Each row carries `workspace_id`, and every link is a COMPOSITE foreign key
# `(workspace_id, <parent>_id)` against a `UNIQUE (workspace_id, id)` on the
# parent. That makes a membership spanning two workspaces structurally
# impossible rather than something application code has to remember, and gives
# every per-workspace query and ceiling one index to use.
#
# ## The joins carry a surrogate id rather than a composite primary key
#
# Both precedents exist here. `variable_set_workspaces` and
# `execution_hook_workspaces` use a composite primary key and consequently have
# no addressable route; `workspace_remote_state_consumers` chose a surrogate id,
# which is what buys it `GET /remote-state-consumers/{id}`. A Terraform resource
# needs a row it can address, so the joins follow the second.
#
# ## Three variable tables rather than one polymorphic table
#
# They are structurally alike -- key, value, structured, sensitive -- but one
# table would need a polymorphic parent reference, which cannot carry a real
# foreign key. Referential integrity is the whole reason for the composite keys
# above, so three tables with three honest FKs it is. Worth saying here because
# it reads as duplication to anyone later tempted to merge them.


class InventoryHost(Base):
    """One host. `name` is ansible's `inventory_hostname` (#1968).

    **Everything else about a host is a variable row.** There is no `address`
    column: `ansible_host` is a variable like any other, because that is what it
    is to ansible, and a promoted column would be a second home for one value
    with a precedence rule to explain.
    """

    __tablename__ = "inventory_hosts"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    #: Validated against `--limit`'s own operators -- see
    #: `inventory_resolution.validate_host_name`, which refuses the characters
    #: that would make a host unselectable or silently change which other hosts
    #: a pattern selects.
    name: Mapped[str] = mapped_column(String(255), nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    workspace: Mapped[Workspace] = relationship()

    __table_args__ = (
        UniqueConstraint("workspace_id", "name", name="uq_inventory_hosts_workspace_name"),
        # What the composite foreign keys below point at.
        UniqueConstraint("workspace_id", "id", name="uq_inventory_hosts_workspace_id"),
        Index("ix_inventory_hosts_workspace_id", "workspace_id"),
    )


class InventoryGroup(Base):
    """One ansible group (#1967).

    `all` and `ungrouped` are refused as names: ansible derives both, and the
    rendered document is rooted at `all:`, so a declared group of that name
    would collide with the document's own structure.
    """

    __tablename__ = "inventory_groups"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    workspace: Mapped[Workspace] = relationship()

    __table_args__ = (
        UniqueConstraint("workspace_id", "name", name="uq_inventory_groups_workspace_name"),
        UniqueConstraint("workspace_id", "id", name="uq_inventory_groups_workspace_id"),
        Index("ix_inventory_groups_workspace_id", "workspace_id"),
    )


class InventoryHostGroup(Base):
    """A host's membership of a group -- one `[groupname]` line (#1967).

    Many-to-many, and its own row rather than a list on either side, so a
    membership has an id a Terraform resource can address and two concerns can
    each put their own hosts in a shared group without owning it.
    """

    __tablename__ = "inventory_host_groups"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    host_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    group_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )

    __table_args__ = (
        UniqueConstraint("host_id", "group_id", name="uq_inventory_host_groups_pair"),
        # Composite, so a host in one workspace cannot be put in a group in
        # another. Enforced by the database rather than remembered in code.
        ForeignKeyConstraint(
            ["workspace_id", "host_id"],
            ["inventory_hosts.workspace_id", "inventory_hosts.id"],
            ondelete="CASCADE",
            name="fk_inventory_host_groups_host",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "group_id"],
            ["inventory_groups.workspace_id", "inventory_groups.id"],
            ondelete="CASCADE",
            name="fk_inventory_host_groups_group",
        ),
        Index("ix_inventory_host_groups_workspace_id", "workspace_id"),
        Index("ix_inventory_host_groups_group_id", "group_id"),
    )


class InventoryGroupChild(Base):
    """A `[groupname:children]` entry: one group nested inside another (#1967).

    A group may have several parents, which ansible allows, so this is
    many-to-many too. Terrapod does not resolve the resulting graph -- ansible
    does -- so a cycle is refused at the write for the operator's sake rather
    than because anything here would loop on one.
    """

    __tablename__ = "inventory_group_children"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    parent_group_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    child_group_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )

    __table_args__ = (
        UniqueConstraint(
            "parent_group_id", "child_group_id", name="uq_inventory_group_children_pair"
        ),
        # The one-step cycle, which the database can state. Longer ones are the
        # service's job, because a CHECK cannot walk a graph.
        CheckConstraint(
            "parent_group_id <> child_group_id",
            name="ck_inventory_group_children_not_self",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "parent_group_id"],
            ["inventory_groups.workspace_id", "inventory_groups.id"],
            ondelete="CASCADE",
            name="fk_inventory_group_children_parent",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "child_group_id"],
            ["inventory_groups.workspace_id", "inventory_groups.id"],
            ondelete="CASCADE",
            name="fk_inventory_group_children_child",
        ),
        Index("ix_inventory_group_children_workspace_id", "workspace_id"),
        Index("ix_inventory_group_children_child_group_id", "child_group_id"),
    )


# ## The three variable tables
#
# `value` is `EncryptedText` on all three, so a secret host variable is not
# plaintext in the database. That makes `sensitive` purely a display-masking
# flag in API, UI and MCP responses -- orthogonal, because a column cannot be
# conditionally encrypted.
#
# **All three MUST be listed in `crypto/columns.py::ENCRYPTED_COLUMNS`.** That
# list is the sole driver of `cli.encryption_migrate`, so an unlisted column is
# visited by neither `encrypt` nor `decrypt` and a DEK rotation never re-keys
# it. Two columns sat absent for two releases exactly that way.


class InventoryHostVar(Base):
    """One entry in a host's `host_vars` (#1967)."""

    __tablename__ = "inventory_host_vars"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    host_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    key: Mapped[str] = mapped_column(String(255), nullable=False)
    value: Mapped[str] = mapped_column(EncryptedText, nullable=False, default="")
    #: Whether `value` is a typed expression rather than a plain string, the
    #: same question `Variable.structured` answers (#1435). A list, a number or
    #: a nested object is what ansible's own `group_vars` carries, so the
    #: variable surface has to be able to say so.
    structured: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    sensitive: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    __table_args__ = (
        UniqueConstraint("host_id", "key", name="uq_inventory_host_vars_host_key"),
        ForeignKeyConstraint(
            ["workspace_id", "host_id"],
            ["inventory_hosts.workspace_id", "inventory_hosts.id"],
            ondelete="CASCADE",
            name="fk_inventory_host_vars_host",
        ),
        Index("ix_inventory_host_vars_workspace_id", "workspace_id"),
        Index("ix_inventory_host_vars_host_id", "host_id"),
    )


class InventoryGroupVar(Base):
    """One entry in a group's `group_vars` (#1967)."""

    __tablename__ = "inventory_group_vars"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    group_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    key: Mapped[str] = mapped_column(String(255), nullable=False)
    value: Mapped[str] = mapped_column(EncryptedText, nullable=False, default="")
    structured: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    sensitive: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    __table_args__ = (
        UniqueConstraint("group_id", "key", name="uq_inventory_group_vars_group_key"),
        ForeignKeyConstraint(
            ["workspace_id", "group_id"],
            ["inventory_groups.workspace_id", "inventory_groups.id"],
            ondelete="CASCADE",
            name="fk_inventory_group_vars_group",
        ),
        Index("ix_inventory_group_vars_workspace_id", "workspace_id"),
        Index("ix_inventory_group_vars_group_id", "group_id"),
    )


class InventoryGlobalVar(Base):
    """One entry in `group_vars/all` (#1967).

    **Parented on the workspace, not on a group row**, because `all` cannot be
    declared as a group: the rendered document is rooted at `all:`, so a group
    of that name would collide with it. These rows land at that root's `vars:`,
    which is what `group_vars/all` means in ansible -- a real structure, and the
    consequence of refusing `all` as a name rather than a way round it.
    """

    __tablename__ = "inventory_global_vars"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    key: Mapped[str] = mapped_column(String(255), nullable=False)
    value: Mapped[str] = mapped_column(EncryptedText, nullable=False, default="")
    structured: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    sensitive: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    workspace: Mapped[Workspace] = relationship()

    __table_args__ = (
        UniqueConstraint("workspace_id", "key", name="uq_inventory_global_vars_workspace_key"),
        Index("ix_inventory_global_vars_workspace_id", "workspace_id"),
    )


#: The host-key algorithms an approved key may be declared under, as OpenSSH names
#: them in a `known_hosts` line's second field.
#:
#: Validated rather than free text, and that is the point: a typo'd algorithm in a
#: declared TRUST ANCHOR silently never matches anything, and the symptom -- a host
#: whose key is refused -- reads as "the host changed its key" rather than as a
#: configuration error.
#:
#: `ssh-rsa` is here beside `rsa-sha2-*` because the two SIGNATURE algorithms both
#: present a key whose own type is `ssh-rsa`: measured against `x/crypto/ssh`,
#: `rsa-sha2-512` and `rsa-sha2-256` each yield a key whose `.Type()` is `ssh-rsa`.
#: A comparison keyed on the key's type therefore has to accept the key's spelling,
#: or an RSA pin could never match itself.
SSH_HOST_KEY_TYPES: frozenset[str] = frozenset(
    {
        "ssh-ed25519",
        "ecdsa-sha2-nistp256",
        "ecdsa-sha2-nistp384",
        "ecdsa-sha2-nistp521",
        "ssh-rsa",
        "rsa-sha2-256",
        "rsa-sha2-512",
    }
)

#: The optional first field of a `known_hosts` line, without its `@`.
#:
#: Per LINE rather than per key type, which is why this is a column on a row and not
#: a key in a map: ansible's own `known_hosts` module documents the field that way,
#: and `x/crypto/ssh/knownhosts` keys its revoked set on the MARSHALLED KEY rather
#: than on the algorithm. `revoked` is what makes a rotation safe -- the outgoing key
#: stays declared and refused, so a replay of it is rejected rather than silently
#: trusted as an unknown host.
SSH_HOST_KEY_MARKERS: frozenset[str] = frozenset({"cert-authority", "revoked"})


class InventoryHostKey(Base):
    """One approved SSH host key for an inventory host (#2592).

    The eighth inventory structure, and a structure rather than a host VARIABLE for
    two measured reasons. There is no reserved-name guard for inventory variables, so
    a magic variable name would need one built and applied at every write path; and a
    host variable lands in ansible's own variable namespace, where `setup` gathers
    `ansible_ssh_host_key_{rsa,ecdsa,ed25519}_public` from the node and ansible's
    `vars/clean.py` carves those names out of its restricted-key stripping so they
    survive -- putting a DECLARED trust anchor next to a GATHERED one with precedence
    deciding which a play sees.

    One row per `known_hosts` LINE, which is what makes the shape right: a marker
    belongs to a key rather than to an algorithm, and a host legitimately holds two
    keys of one type while it is being rotated.

    **Deliberately not encrypted**, unlike the sibling variable tables. A host's
    public key is public, and registering it with the run's log redactor would
    replace the one value an operator needs to read when a key does not match -- the
    same reasoning that keeps it out of `MACHINE_SECRET_FIELDS`. So it is absent from
    `crypto/columns.py::ENCRYPTED_COLUMNS` on purpose, not by omission.
    """

    __tablename__ = "inventory_host_keys"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=generate_uuid7
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    #: No standalone foreign key, exactly as the sibling tables do it: the composite
    #: constraint below carries it, which is what makes a key for a host in another
    #: workspace structurally impossible rather than merely refused in a service.
    host_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    key_type: Mapped[str] = mapped_column(String(64), nullable=False)
    #: The base64 blob alone -- no algorithm prefix and no host field. Those are the
    #: line's other two fields and storing them here would be storing the rendering.
    public_key: Mapped[str] = mapped_column(Text, nullable=False)
    marker: Mapped[str | None] = mapped_column(String(32), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    __table_args__ = (
        #: NOT `(host_id, key_type)`, which is what the sibling constraint
        #: `uq_inventory_host_vars_host_key` transliterates to and which would be
        #: wrong: two keys of one type is exactly the mid-rotation state this table
        #: exists to be able to hold. The identity of a `known_hosts` line is the
        #: host, the algorithm and the key.
        UniqueConstraint(
            "host_id", "key_type", "public_key", name="uq_inventory_host_keys_host_type_key"
        ),
        ForeignKeyConstraint(
            ["workspace_id", "host_id"],
            ["inventory_hosts.workspace_id", "inventory_hosts.id"],
            ondelete="CASCADE",
            name="fk_inventory_host_keys_host",
        ),
        Index("ix_inventory_host_keys_workspace_id", "workspace_id"),
        Index("ix_inventory_host_keys_host_id", "host_id"),
    )


class OrphanedObject(Base):
    """An object in storage that no row points at any more (#2599).

    Replacing a pulled artifact with an operator upload moves the row's
    `storage_key` from `cache/` to `uploads/`, which leaves the `cache/` object
    referenced by nothing. Every retention sweep in the tree is **row-driven**
    -- it walks rows and deletes the object each one names -- so an object with
    no row is invisible to all of them and would be kept for ever.

    Recorded rather than deleted inline, and the upload path's ordering is why:
    it changes the row, flushes, and only then streams the bytes, so that a
    failed put rolls back cleanly. The caller's transaction can still roll back
    *after* a successful put, reverting the row to the old key -- and if the old
    object had already been deleted, that is data loss rather than a leak. A row
    here is written in the same transaction as the key change, so a rollback
    takes it with it, correctly, because the old object is referenced again.

    The sweep re-checks that nothing references the key before deleting, so a
    stale row cannot destroy a live object.
    """

    __tablename__ = "orphaned_objects"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    storage_key: Mapped[str] = mapped_column(String(1024), nullable=False, unique=True)
    #: Why it was orphaned, for an operator reading the table during an
    #: incident. Free text rather than an enum: it is diagnostic, and a new
    #: caller should not need a migration to describe itself.
    reason: Mapped[str] = mapped_column(String(255), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )

    __table_args__ = (Index("ix_orphaned_objects_recorded_at", "recorded_at"),)


class ArtifactLedgerEntry(Base):
    """Every artifact a runner has ever been served, by digest (#2589 step 2).

    Not a scan report. A durable, auditable record of what executed, which is
    what an infosec team asks for: *show me everything that ran, and who vouched
    for each of it.*

    **Keyed on the digest, not on coordinates**, because the digest is the
    artifact's identity and coordinates are a name somebody chose for it. The
    same bytes reached under two names are one row with two sets of coordinates
    recorded; two different artifacts published under one name are two rows,
    which is the case a coordinate-keyed table cannot represent and is also the
    case worth catching.

    **Attestation is ONE field rather than a verification record beside an upload
    record**, and that is the modelling decision this table turns on. When
    Terrapod pulls an artifact through, it checks the publisher's provenance;
    when an operator uploads one (#2599), it trusts that they have. Neither path
    is unattested -- they have different attestors -- so the ledger's job is to
    say which, and "who vouched for this?" stays answerable in a single column:

        Every artifact that executes has an attestor on the record: either the
        publisher, verified cryptographically, or a named person in your
        organisation.

    One asymmetry follows and is recorded rather than smoothed over: a pulled
    artifact can be re-verified at any time, because the publisher's material is
    still upstream. An uploaded one cannot be re-verified by us at all -- there
    is nothing to check it against but the digest recorded on receipt. So for an
    upload that digest IS the integrity story, which is why `digest` is written
    once and never updated.
    """

    __tablename__ = "artifact_ledger"

    # --- identity -----------------------------------------------------------
    #: `sha256:<hex>`, as the rest of the tree spells a digest, and the PRIMARY
    #: KEY rather than a unique column beside a surrogate id.
    #:
    #: That is not a shortcut. Replication keys a class on `pk_attrs` and
    #: `test_replication_matrix_gate` requires those to equal the model's
    #: primary key exactly -- because a declared key shorter than the real one
    #: silently collapses sibling rows at a failover. With a surrogate `id` as
    #: the primary key, the honest declaration would be `("id",)`, and two nodes
    #: that each recorded the same artifact would hold two rows with different
    #: ids and never converge. Keying on the digest makes the table's identity
    #: and its replication identity the same thing, which is what the docstring
    #: above claims anyway.
    # 200, not 80: npm's digest is the SRI upstream publishes (`sha512-` plus
    # 88 base64 characters = 95), so 80 made every npm admission raise 22001 and
    # take the cache row down with it. Matches `cached_package_files.digest`.
    digest: Mapped[str] = mapped_column(String(200), primary_key=True)
    #: Which cache served it -- `package`, `binary`, `provider`, `oci`. Not a
    #: foreign key to any of them: a row must outlive the cache row it came
    #: from, because the question "what executed last quarter" does not stop
    #: being askable when retention reaps the artifact.
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    #: The coordinates it was served under, as that ecosystem spells them. A
    #: list, because one digest can legitimately arrive under several names.
    coordinates: Mapped[list] = mapped_column(
        JSONB, default=list, server_default="[]", nullable=False
    )

    # --- attestation: who vouched, and how ----------------------------------
    #: One of `substrate.ATTESTATIONS`. NULL is impossible here, unlike on the
    #: cache rows: a ledger entry is only ever written by code that knows.
    attestation: Mapped[str] = mapped_column(String(32), nullable=False)
    #: The detail behind `attestation`, shaped by which kind it is: a publisher
    #: identity, issuer and predicate for `upstream-publisher`; the uploading
    #: user, timestamp and any approval reference for `operator-upload`.
    #:
    #: JSONB rather than columns per kind, because the two kinds share no fields
    #: and a column that is always NULL for half the rows reads as missing data
    #: rather than as inapplicable.
    attestor: Mapped[dict] = mapped_column(JSONB, default=dict, server_default="{}", nullable=False)

    # --- admission ----------------------------------------------------------
    #: Which policy admitted it and when, so a reviewer can tell an artifact
    #: admitted under today's rules from one grandfathered in.
    admitted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, nullable=False
    )
    admission: Mapped[dict] = mapped_column(
        JSONB, default=dict, server_default="{}", nullable=False
    )

    # --- inventory and findings (populated by 2b/2c) -------------------------
    #: The Syft SBOM, or NULL where one has not been generated yet. Nullable on
    #: purpose: the ledger is useful before the inventory exists, and a row
    #: written now must not have to wait for Syft to be wired.
    sbom: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    #: Findings against the CURRENT vulnerability database epoch. Re-derivable
    #: from the SBOM alone, which is what makes re-matching cheap and means a
    #: stale findings list is never the only copy of anything.
    matches: Mapped[list] = mapped_column(JSONB, default=list, server_default="[]", nullable=False)

    # --- provenance of the verdict ------------------------------------------
    #: Tool versions, vulnerability-DB epoch, settings fingerprint and
    #: timestamps -- what makes a finding reproducible rather than merely
    #: asserted. Without it, "no findings" is undated and unattributable.
    verdict_provenance: Mapped[dict] = mapped_column(
        JSONB, default=dict, server_default="{}", nullable=False
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False
    )

    __table_args__ = (
        Index("ix_artifact_ledger_kind", "kind"),
        Index("ix_artifact_ledger_attestation", "attestation"),
        Index("ix_artifact_ledger_admitted_at", "admitted_at"),
    )
