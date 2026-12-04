"""Declaring, listing, revoking and resolving VCS identity links; `AsyncMock` DB,
provider faked at `lookup_account` (its HTTP boundary is pinned in the service tests)."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.exc import IntegrityError

from terrapod.api.dependencies import AuthenticatedUser
from terrapod.services import vcs_identity_service as svc
from terrapod.services.vcs_provider import VCSAccount

_LOOKUP = "terrapod.services.vcs_identity_service.lookup_account"
_DB_ROLES = "terrapod.services.vcs_identity_service._resolve_user_roles"
_OWNER_ACTIVE = "terrapod.services.vcs_identity_service._bound_token_owner_active"


@pytest.fixture(autouse=True)
def _live_roles_and_active_owner():
    """The declarer's database-resolved roles, and an owner who is still active."""
    with (
        patch(_DB_ROLES, new=AsyncMock(return_value=["developers", "everyone", "readers"])),
        patch(_OWNER_ACTIVE, new=AsyncMock(return_value=True)),
    ):
        yield


def _user(**over) -> AuthenticatedUser:
    fields = {
        "email": "alice@example.com",
        "display_name": "Alice",
        "roles": ["developers", "everyone", "readers"],
        "provider_name": "okta",
        "auth_method": "session",
        "identity_provider": "okta",
        "identity_subject": "sub-alice",
    }
    fields.update(over)
    return AuthenticatedUser(**fields)


def _service_token(kind: str) -> AuthenticatedUser:
    return _user(
        provider_name="api_token", auth_method="api_token", kind=kind, pinned_roles=["readers"]
    )


def _conn(provider="github", server_url="", status="active"):
    return SimpleNamespace(
        id=uuid.uuid4(), provider=provider, server_url=server_url, status=status, name="c"
    )


def _db(*connections) -> AsyncMock:
    db = AsyncMock()
    db.add = MagicMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = list(connections)
    db.execute.return_value = result
    return db


def _account(kind="user", id_="583231", login="Alice") -> VCSAccount:
    return VCSAccount(id=id_, login=login, name="Alice Example", kind=kind, avatar_url="")


class TestOnlyAPersonActingAsThemselvesMayManageLinks:
    @pytest.mark.parametrize("kind", ["service_bound", "service_detached"])
    async def test_a_scoped_token_cannot_declare(self, kind):
        db = _db(_conn())
        with (
            patch(_LOOKUP, new=AsyncMock(return_value=_account())) as lookup,
            pytest.raises(svc.NotInteractive),
        ):
            await svc.declare(
                db, _service_token(kind), "github", "github.com", "alice", ["readers"]
            )
        lookup.assert_not_awaited()
        db.add.assert_not_called()

    @pytest.mark.parametrize("kind", ["service_bound", "service_detached"])
    async def test_a_scoped_token_cannot_revoke(self, kind):
        db = _db()
        with pytest.raises(svc.NotInteractive):
            await svc.revoke_own(db, _service_token(kind), uuid.uuid4())
        db.delete.assert_not_awaited()

    async def test_a_scoped_token_cannot_preview(self):
        with pytest.raises(svc.NotInteractive):
            await svc.preview(
                _db(_conn()), _service_token("service_bound"), "github", "github.com", "a"
            )

    async def test_a_runner_token_cannot_declare(self):
        runner = _user(auth_method="runner_token", provider_name="runner_token")
        with pytest.raises(svc.NotInteractive):
            await svc.declare(_db(_conn()), runner, "github", "github.com", "alice", ["readers"])

    async def test_an_interactive_token_may_declare(self):
        user = _user(auth_method="api_token", provider_name="api_token", kind="interactive")
        with patch(_LOOKUP, new=AsyncMock(return_value=_account())):
            link = await svc.declare(
                _db(_conn()), user, "github", "github.com", "alice", ["readers"]
            )
        assert link.vcs_user_id == "583231"

    async def test_a_principal_with_no_identity_provider_is_refused(self):
        user = _user(auth_method="api_token", kind="interactive", identity_provider=None)
        with (
            patch(_LOOKUP, new=AsyncMock(return_value=_account())),
            pytest.raises(svc.NoIdentityProvider),
        ):
            await svc.declare(_db(_conn()), user, "github", "github.com", "alice", ["readers"])


class TestTheLoginIsResolvedToAnImmutableId:
    async def test_declare_stores_the_looked_up_id_and_the_declarer(self):
        db = _db(_conn())
        lookup = AsyncMock(return_value=_account())
        with patch(_LOOKUP, new=lookup):
            link = await svc.declare(db, _user(), "github", "github.com", "alice", ["readers"])

        db.add.assert_called_once_with(link)
        db.flush.assert_awaited_once()
        db.commit.assert_not_awaited()
        assert (link.provider, link.host, link.vcs_user_id, link.vcs_login) == (
            "github",
            "github.com",
            "583231",
            "Alice",
        )
        assert link.terrapod_email == "alice@example.com"
        assert (link.identity_provider, link.identity_subject) == ("okta", "sub-alice")
        assert link.pinned_roles == ["readers"]
        assert link.linked_via == "declared"
        assert link.id is not None and link.linked_at is not None
        assert lookup.await_args.args[1] == "alice"

    async def test_preview_answers_the_account_without_writing(self):
        db = _db(_conn())
        with patch(_LOOKUP, new=AsyncMock(return_value=_account())):
            account = await svc.preview(db, _user(), "github", "github.com", "alice")
        assert account.id == "583231"
        db.add.assert_not_called()
        db.commit.assert_not_awaited()

    async def test_the_connection_is_chosen_by_its_identity_host(self):
        ghe = _conn(server_url="https://GHE.example.com/api/v3/")
        dotcom = _conn(server_url="https://api.github.com")
        lookup = AsyncMock(return_value=_account())
        with patch(_LOOKUP, new=lookup):
            await svc.preview(_db(dotcom, ghe), _user(), "github", "ghe.example.com", "alice")
        assert lookup.await_args.args[0] is ghe

    async def test_no_connection_for_the_host_is_refused_before_any_lookup(self):
        lookup = AsyncMock()
        with patch(_LOOKUP, new=lookup), pytest.raises(svc.NoConnectionForHost):
            await svc.preview(_db(_conn()), _user(), "github", "ghe.example.com", "alice")
        lookup.assert_not_awaited()

    async def test_a_connection_of_another_provider_does_not_count(self):
        gitlab = _conn(provider="gitlab", server_url="https://github.com")
        db = _db(gitlab)
        with pytest.raises(svc.NoConnectionForHost):
            await svc.preview(db, _user(), "github", "github.com", "alice")

    async def test_an_unknown_login_links_nothing(self):
        db = _db(_conn())
        with patch(_LOOKUP, new=AsyncMock(return_value=None)), pytest.raises(svc.AccountNotFound):
            await svc.declare(db, _user(), "github", "github.com", "nobody", ["readers"])
        db.add.assert_not_called()

    async def test_a_provider_failure_links_nothing(self):
        import httpx

        db = _db(_conn())
        boom = AsyncMock(side_effect=httpx.ConnectError("down"))
        with patch(_LOOKUP, new=boom), pytest.raises(svc.LookupFailed):
            await svc.declare(db, _user(), "github", "github.com", "alice", ["readers"])
        db.add.assert_not_called()

    async def test_a_failing_connection_falls_through_to_another_on_the_host(self):
        import httpx

        first, second = _conn(), _conn()
        lookup = AsyncMock(side_effect=[httpx.ConnectError("down"), _account()])
        with patch(_LOOKUP, new=lookup):
            account = await svc.preview(_db(first, second), _user(), "github", "github.com", "a")
        assert account.id == "583231"
        assert [c.args[0] for c in lookup.await_args_list] == [first, second]

    @pytest.mark.parametrize("kind", ["bot", "organization"])
    async def test_a_bot_or_an_organization_cannot_be_linked(self, kind):
        db = _db(_conn())
        with (
            patch(_LOOKUP, new=AsyncMock(return_value=_account(kind=kind))),
            pytest.raises(svc.BotAccount),
        ):
            await svc.declare(db, _user(), "github", "github.com", "ci-bot", ["readers"])
        db.add.assert_not_called()

    @pytest.mark.parametrize(
        "login",
        [
            "",
            "   ",
            "a b",
            "a/b",
            "..",
            "a..b",
            "%2e%2e",
            "a%2Fb",
            "a\nb",
            "ålice",
            "аlice",
            "-alice",
            "alice-",
            ".alice",
            "alice.",
            "ci[bot]",
            None,
            "x" * 40,
        ],
    )
    async def test_a_malformed_github_login_is_refused_before_any_lookup(self, login):
        lookup = AsyncMock()
        with patch(_LOOKUP, new=lookup), pytest.raises(svc.InvalidLogin):
            await svc.preview(_db(_conn()), _user(), "github", "github.com", login)
        lookup.assert_not_awaited()

    @pytest.mark.parametrize("login", ["john-", ".a", "_a", "a.b", "x", "_", "a.-"])
    async def test_gitlab_accepts_what_its_own_path_rules_accept(self, login):
        lookup = AsyncMock(return_value=_account())
        with patch(_LOOKUP, new=lookup):
            await svc.preview(_db(_conn(provider="gitlab")), _user(), "gitlab", "gitlab.com", login)
        assert lookup.await_args.args[1] == login

    @pytest.mark.parametrize(
        "login",
        ["..", ".", "a..b", "..a", "a..", "-a", "-", "a/b", "%2e%2e", "a%2Fb", "ålice", "a b", ""],
    )
    async def test_gitlab_still_refuses_traversal_and_what_its_rules_refuse(self, login):
        lookup = AsyncMock()
        with patch(_LOOKUP, new=lookup), pytest.raises(svc.InvalidLogin):
            await svc.preview(_db(_conn(provider="gitlab")), _user(), "gitlab", "gitlab.com", login)
        lookup.assert_not_awaited()

    async def test_gitlab_allows_a_longer_login_but_not_a_longer_than_255_one(self):
        gitlab = _conn(provider="gitlab")
        lookup = AsyncMock(return_value=_account())
        with patch(_LOOKUP, new=lookup):
            await svc.preview(_db(gitlab), _user(), "gitlab", "gitlab.com", "x" * 255)
            with pytest.raises(svc.InvalidLogin):
                await svc.preview(_db(gitlab), _user(), "gitlab", "gitlab.com", "x" * 256)
        assert lookup.await_count == 1

    @pytest.mark.parametrize(
        "login", ["alice", "Alice-Example", "a", "alice_acme", "a.b_c-d", "x" * 39]
    )
    async def test_an_ordinary_login_is_asked_for(self, login):
        lookup = AsyncMock(return_value=_account())
        with patch(_LOOKUP, new=lookup):
            await svc.preview(_db(_conn()), _user(), "github", "github.com", login)
        assert lookup.await_args.args[1] == login

    async def test_not_found_on_one_connection_falls_through_to_another_on_the_host(self):
        """A restricted-visibility token may not see a user another token can."""
        first, second = _conn(), _conn()
        lookup = AsyncMock(side_effect=[None, _account()])
        with patch(_LOOKUP, new=lookup):
            account = await svc.preview(_db(first, second), _user(), "github", "github.com", "a")
        assert account.id == "583231"
        assert [c.args[0] for c in lookup.await_args_list] == [first, second]

    async def test_a_bot_on_the_first_connection_is_refused_without_asking_another(self):
        lookup = AsyncMock(side_effect=[_account(kind="bot"), _account()])
        with patch(_LOOKUP, new=lookup), pytest.raises(svc.BotAccount):
            await svc.preview(_db(_conn(), _conn()), _user(), "github", "github.com", "a")
        assert lookup.await_count == 1

    async def test_not_found_everywhere_is_account_not_found(self):
        lookup = AsyncMock(side_effect=[None, None])
        with patch(_LOOKUP, new=lookup), pytest.raises(svc.AccountNotFound):
            await svc.preview(_db(_conn(), _conn()), _user(), "github", "github.com", "a")

    async def test_not_found_on_one_and_unreachable_on_the_other_is_a_lookup_failure(self):
        import httpx

        lookup = AsyncMock(side_effect=[None, httpx.ConnectError("down")])
        with patch(_LOOKUP, new=lookup), pytest.raises(svc.LookupFailed):
            await svc.preview(_db(_conn(), _conn()), _user(), "github", "github.com", "a")

    async def test_an_unsupported_provider_is_refused(self):
        with pytest.raises(svc.UnsupportedProvider):
            await svc.preview(_db(_conn()), _user(), "bitbucket", "bitbucket.org", "alice")


class TestThePinIsACeilingOfRolesHeldNow:
    @pytest.mark.parametrize("pin", [[], None, "readers", [""], [1]])
    async def test_an_empty_or_malformed_pin_is_refused(self, pin):
        db = _db(_conn())
        with patch(_LOOKUP, new=AsyncMock(return_value=_account())), pytest.raises(svc.InvalidPin):
            await svc.declare(db, _user(), "github", "github.com", "alice", pin)
        db.add.assert_not_called()

    async def test_a_role_the_declarer_does_not_hold_is_named_and_refused(self):
        db = _db(_conn())
        with (
            patch(_LOOKUP, new=AsyncMock(return_value=_account())),
            pytest.raises(svc.InvalidPin, match="admin, ops"),
        ):
            await svc.declare(
                db, _user(), "github", "github.com", "alice", ["readers", "ops", "admin"]
            )
        db.add.assert_not_called()

    async def test_the_pin_is_checked_against_database_roles_not_the_session(self):
        """A session can carry a role mapped from IdP claims that no assignment holds;
        the comment path resolves database roles only, so pinning it would do nothing."""
        db_roles = AsyncMock(return_value=["everyone", "readers"])
        user = _user(roles=["claims-admins", "everyone", "readers"])
        with (
            patch(_DB_ROLES, new=db_roles),
            patch(_LOOKUP, new=AsyncMock(return_value=_account())),
            pytest.raises(svc.InvalidPin, match="claims-admins"),
        ):
            await svc.declare(
                _db(_conn()), user, "github", "github.com", "alice", ["claims-admins"]
            )
        db_roles.assert_awaited_once()
        assert db_roles.await_args.args[1:] == ("alice@example.com", "okta", "sub-alice")

    async def test_a_database_role_the_session_lacks_can_be_pinned(self):
        db_roles = AsyncMock(return_value=["everyone", "ops"])
        with (
            patch(_DB_ROLES, new=db_roles),
            patch(_LOOKUP, new=AsyncMock(return_value=_account())),
        ):
            link = await svc.declare(
                _db(_conn()), _user(roles=["everyone"]), "github", "github.com", "alice", ["ops"]
            )
        assert link.pinned_roles == ["ops"]

    async def test_the_pin_is_stored_sorted_and_deduplicated(self):
        with patch(_LOOKUP, new=AsyncMock(return_value=_account())):
            link = await svc.declare(
                _db(_conn()),
                _user(),
                "github",
                "github.com",
                "alice",
                ["readers", "developers", "readers"],
            )
        assert link.pinned_roles == ["developers", "readers"]


class TestOneVCSAccountLinksOnce:
    async def test_a_claimed_account_is_409_without_naming_the_holder(self):
        db = _db(_conn())
        db.flush.side_effect = IntegrityError(
            "INSERT",
            {},
            Exception('duplicate key value violates unique constraint "uq_vcs_identity"'),
        )
        with (
            patch(_LOOKUP, new=AsyncMock(return_value=_account())),
            pytest.raises(svc.AlreadyLinked) as caught,
        ):
            await svc.declare(db, _user(), "github", "github.com", "alice", ["readers"])
        assert "@" not in str(caught.value)
        db.rollback.assert_awaited_once()
        # What was attempted, for the audit row; never who holds it.
        attempted = caught.value
        assert (attempted.provider, attempted.host, attempted.vcs_user_id, attempted.vcs_login) == (
            "github",
            "github.com",
            "583231",
            "Alice",
        )

    async def test_any_other_integrity_error_is_not_dressed_as_a_conflict(self):
        db = _db(_conn())
        db.flush.side_effect = IntegrityError("INSERT", {}, Exception("something else"))
        with (
            patch(_LOOKUP, new=AsyncMock(return_value=_account())),
            pytest.raises(IntegrityError),
        ):
            await svc.declare(db, _user(), "github", "github.com", "alice", ["readers"])


def _link(email="alice@example.com", idp="okta", **over):
    fields = {
        "id": uuid.uuid4(),
        "provider": "github",
        "host": "github.com",
        "vcs_user_id": "583231",
        "vcs_login": "Alice",
        "terrapod_email": email,
        "identity_provider": idp,
        "identity_subject": "sub-alice",
        "pinned_roles": ["readers"],
        "linked_via": "declared",
    }
    fields.update(over)
    return SimpleNamespace(**fields)


class TestOwnMeansEmailAndIdentityProvider:
    async def test_list_filters_on_both(self):
        db = _db()
        await svc.list_own(db, _user())
        sql = str(db.execute.await_args.args[0].compile(compile_kwargs={"literal_binds": True}))
        assert "terrapod_email = 'alice@example.com'" in sql
        assert "identity_provider = 'okta'" in sql

    async def test_a_principal_with_no_identity_provider_owns_nothing(self):
        db = _db()
        assert await svc.list_own(db, _user(identity_provider=None)) == []
        db.execute.assert_not_awaited()

    async def test_revoke_deletes_an_own_link(self):
        db = _db()
        link = _link()
        db.get.return_value = link
        assert await svc.revoke_own(db, _user(), link.id) is link
        db.delete.assert_awaited_once_with(link)
        db.flush.assert_awaited_once()
        db.commit.assert_not_awaited()

    @pytest.mark.parametrize(
        "link",
        [
            _link(email="bob@example.com"),
            _link(idp="github-sso"),
            None,
        ],
        ids=["another-user", "same-email-other-idp", "missing"],
    )
    async def test_revoke_of_a_link_that_is_not_yours_is_indistinguishable_from_missing(self, link):
        db = _db()
        db.get.return_value = link
        assert await svc.revoke_own(db, _user(), uuid.uuid4()) is None
        db.delete.assert_not_awaited()
        db.commit.assert_not_awaited()


class TestResolvePrincipal:
    async def test_a_linked_id_resolves_to_a_service_bound_principal_with_live_roles(self):
        db = AsyncMock()
        link = _link(pinned_roles=["readers"])
        db.execute.return_value.scalar_one_or_none = MagicMock(return_value=link)
        roles = AsyncMock(return_value=["developers", "everyone", "readers"])
        with patch("terrapod.services.vcs_identity_service._resolve_user_roles", new=roles):
            principal = await svc.resolve_principal(db, _conn(), "583231")

        assert principal is not None
        assert principal.email == "alice@example.com"
        assert principal.kind == "service_bound"
        assert principal.pinned_roles == ["readers"]
        assert principal.auth_method == "vcs_link"
        assert principal.roles == ["developers", "everyone", "readers"]
        assert (principal.identity_provider, principal.identity_subject) == ("okta", "sub-alice")
        roles.assert_awaited_once_with(db, "alice@example.com", "okta", "sub-alice")

    async def test_the_lookup_is_keyed_on_provider_host_and_id(self):
        db = AsyncMock()
        db.execute.return_value.scalar_one_or_none = MagicMock(return_value=None)
        conn = _conn(server_url="https://GHE.example.com/api/v3")
        assert await svc.resolve_principal(db, conn, "42") is None
        sql = str(db.execute.await_args.args[0].compile(compile_kwargs={"literal_binds": True}))
        assert "provider = 'github'" in sql
        assert "host = 'ghe.example.com'" in sql
        assert "vcs_user_id = '42'" in sql
        assert "vcs_login" not in sql.split("WHERE", 1)[1]

    async def test_an_offboarded_owner_resolves_to_nobody(self):
        """Deactivated, or idle past the window: the same test every bound token takes."""
        db = AsyncMock()
        db.execute.return_value.scalar_one_or_none = MagicMock(return_value=_link())
        inactive = AsyncMock(return_value=False)
        roles = AsyncMock(return_value=["readers"])
        with patch(_OWNER_ACTIVE, new=inactive), patch(_DB_ROLES, new=roles):
            assert await svc.resolve_principal(db, _conn(), "583231") is None
        inactive.assert_awaited_once_with(db, "alice@example.com")
        roles.assert_not_awaited()

    async def test_no_id_or_no_host_resolves_to_nobody(self):
        db = AsyncMock()
        assert await svc.resolve_principal(db, _conn(), "") is None
        assert await svc.resolve_principal(db, _conn(provider="bitbucket"), "42") is None
        db.execute.assert_not_awaited()


class TestLinkedEmail:
    """Who an account is linked to, for the self-override rule: an inactive owner still
    counts, so a second account cannot get round it by going idle."""

    async def test_it_names_the_linked_user_whether_or_not_they_are_active(self):
        db = AsyncMock()
        db.execute.return_value.scalar_one_or_none = MagicMock(return_value=_link())
        inactive = AsyncMock(return_value=False)
        with patch(_OWNER_ACTIVE, new=inactive):
            assert await svc.linked_email(db, _conn(), "583231") == "alice@example.com"
        inactive.assert_not_awaited()

    async def test_the_same_key_as_the_resolver(self):
        db = AsyncMock()
        db.execute.return_value.scalar_one_or_none = MagicMock(return_value=None)
        assert await svc.linked_email(db, _conn(server_url="https://GHE.example.com"), "42") is None
        sql = str(db.execute.await_args.args[0].compile(compile_kwargs={"literal_binds": True}))
        assert "host = 'ghe.example.com'" in sql and "vcs_user_id = '42'" in sql

    async def test_no_id_is_nobody(self):
        db = AsyncMock()
        assert await svc.linked_email(db, _conn(), "") is None
        db.execute.assert_not_awaited()


class TestThePinIsACeilingOnCapabilities:
    """Through the real resolver: live roles intersected with the pin."""

    @staticmethod
    def _role(name: str, caps: list[str]):
        return SimpleNamespace(
            name=name,
            capabilities=caps,
            allow_all=False,
            allow_labels={},
            allow_names=["ws"],
            deny_labels={},
            deny_names=[],
        )

    async def _caps(self, live: list[str], pin: list[str], owner: str | None = None):
        from terrapod.auth import capabilities as cap
        from terrapod.services.capability_resolver import resolve_capabilities_for

        roles = [
            self._role("readers", [cap.WORKSPACE_READ, cap.RUN_READ]),
            self._role("developers", [cap.WORKSPACE_READ, cap.RUN_PLAN, cap.RUN_APPLY]),
        ]
        db = AsyncMock()
        db.execute.return_value.scalar_one_or_none = MagicMock(return_value=_link(pinned_roles=pin))
        with patch(
            "terrapod.services.vcs_identity_service._resolve_user_roles",
            new=AsyncMock(return_value=live),
        ):
            principal = await svc.resolve_principal(db, _conn(), "583231")
        return await resolve_capabilities_for(
            db,
            principal,
            "ws",
            {},
            owner,
            axis="workspace",
            preloaded_roles=roles,
            token_preloaded_roles=roles,
        )

    async def test_the_pin_narrows_live_roles(self):
        from terrapod.auth import capabilities as cap

        caps = await self._caps(["developers", "readers", "everyone"], ["readers"])
        assert caps == frozenset({cap.WORKSPACE_READ, cap.RUN_READ})

    async def test_a_pinned_role_the_user_has_since_lost_grants_nothing(self):
        caps = await self._caps(["everyone"], ["developers"])
        assert caps == frozenset()

    async def test_ownership_derived_admin_does_not_pass_through_a_pin(self):
        from terrapod.auth import capabilities as cap

        caps = await self._caps(["readers", "everyone"], ["readers"], owner="alice@example.com")
        assert caps == frozenset({cap.WORKSPACE_READ, cap.RUN_READ})


class TestOffboarding:
    async def test_every_link_of_the_address_is_deleted_row_by_row(self):
        rows = [_link(), _link(idp="other")]
        db = _db(*rows)
        assert await svc.delete_all_for_email(db, "alice@example.com") == 2
        assert [c.args[0] for c in db.delete.await_args_list] == rows
        db.flush.assert_awaited_once()
        db.commit.assert_not_awaited()
        sql = str(db.execute.await_args.args[0].compile(compile_kwargs={"literal_binds": True}))
        assert "terrapod_email = 'alice@example.com'" in sql
        assert "identity_provider" not in sql.split("WHERE", 1)[1]


class TestHosts:
    async def test_the_distinct_identity_hosts_of_active_connections(self):
        db = _db(
            _conn(server_url=""),
            _conn(server_url="https://api.github.com/"),
            _conn(server_url="https://ghe.example.com/api/v3"),
            _conn(provider="gitlab", server_url="https://gitlab.example.com"),
        )
        assert await svc.hosts(db) == [
            ("github", "ghe.example.com"),
            ("github", "github.com"),
            ("gitlab", "gitlab.example.com"),
        ]


def test_no_http_route_resolves_a_link_to_a_principal():
    """A link is valid on the comment surface only, so no API module may turn one
    into a principal."""
    from pathlib import Path

    api_root = Path(svc.__file__).resolve().parents[1] / "api"
    files = list(api_root.rglob("*.py"))
    assert any(p.name == "app.py" for p in files), f"no API modules found under {api_root}"
    resolvers = ("resolve_principal", "resolve_commenter")
    assert all(callable(getattr(svc, name)) for name in resolvers)
    offenders = [str(p) for p in files if any(n in p.read_text() for n in resolvers)]
    assert offenders == []
