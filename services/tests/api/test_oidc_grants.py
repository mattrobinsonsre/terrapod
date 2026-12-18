"""The OIDC trust-policy management router (#2782).

Admin for every mutation, admin-or-audit for every read. A policy grants roles, so whoever
can write one can grant whatever those roles reach -- platform-level by construction, the
same reasoning that keeps role assignments on `require_admin`.
"""

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from terrapod.api.app import create_application as create_app
from terrapod.api.dependencies import AuthenticatedUser, get_current_user
from terrapod.config import TrustedIssuerConfig, settings
from terrapod.db.models import OIDCGrant
from terrapod.db.session import get_db

_BASE = "http://test"
_AUTH = {"Authorization": "Bearer dummy"}
_P = "/api/v1/oidc-grants"
GH_URL = "https://token.actions.githubusercontent.com"


def _user(roles=None):
    return AuthenticatedUser(
        email="user@example.com",
        display_name="User",
        roles=roles or ["everyone"],
        provider_name="local",
        auth_method="session",
    )


def _declared(**extra):
    issuers = {"gh": TrustedIssuerConfig(issuer_url=GH_URL, audience="https://tp.example")}
    issuers.update(extra)
    return patch.object(settings.oidc_trust, "issuers", issuers)


def _policy(**kw):
    kw.setdefault("id", uuid.uuid4())
    kw.setdefault("name", "gh-publish")
    kw.setdefault("issuer", "gh")
    kw.setdefault("conditions", {"repository_id": "123"})
    kw.setdefault("roles", ["publisher"])
    kw.setdefault("description", "")
    kw.setdefault("enabled", True)
    kw.setdefault("created_by", "someone@example.com")
    kw.setdefault("created_at", datetime.now(UTC))
    kw.setdefault("updated_at", datetime.now(UTC))
    kw.setdefault("last_used_at", None)
    return OIDCGrant(**kw)


def _db(*, rows=None, scalar=None, get=None, roles=("publisher", "planner")):
    db = AsyncMock()

    async def _execute(stmt, *a, **k):
        res = MagicMock()
        text = str(stmt)
        if "roles.name" in text or "FROM roles" in text:
            res.all.return_value = [(r,) for r in roles]
        else:
            res.scalars.return_value.all.return_value = list(rows or [])
            res.all.return_value = []
        return res

    db.execute.side_effect = _execute
    # `Session.add` is sync in SQLAlchemy; an AsyncMock attribute makes it a coroutine
    # nobody awaits, which surfaces as a RuntimeWarning rather than a failure.
    db.add = MagicMock()
    db.scalar.return_value = scalar
    db.get.return_value = get
    return db


async def _client(user, db):
    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: db
    return app, AsyncClient(transport=ASGITransport(app=app), base_url=_BASE)


class TestTheGates:
    @pytest.mark.parametrize(
        "method,path,body",
        [
            ("get", _P, None),
            ("get", f"{_P}/issuers", None),
            ("post", _P, {"data": {"attributes": {"name": "x"}}}),
        ],
    )
    async def test_a_plain_user_is_refused(self, method, path, body):
        app, c = await _client(_user(), _db())
        async with c:
            r = await getattr(c, method)(path, headers=_AUTH, **({"json": body} if body else {}))
        assert r.status_code == 403

    async def test_audit_may_read_but_not_write(self):
        """Audit is read-only by design, and a trust policy is exactly the thing an
        auditor needs to be able to read without being able to change."""
        app, c = await _client(_user(roles=["audit"]), _db(rows=[_policy()]))
        with _declared():
            async with c:
                assert (await c.get(_P, headers=_AUTH)).status_code == 200
                created = await c.post(
                    _P,
                    headers=_AUTH,
                    json={
                        "data": {
                            "attributes": {
                                "name": "x",
                                "issuer": "gh",
                                "conditions": {"a": "1"},
                                "roles": ["publisher"],
                            }
                        }
                    },
                )
        assert created.status_code == 403


class TestCreate:
    async def test_a_valid_policy_is_created(self):
        app, c = await _client(_user(roles=["admin"]), _db(scalar=None))
        with _declared():
            async with c:
                r = await c.post(
                    _P,
                    headers=_AUTH,
                    json={
                        "data": {
                            "attributes": {
                                "name": "gh-publish",
                                "issuer": "gh",
                                "conditions": {"repository_id": "123"},
                                "roles": ["publisher"],
                            }
                        }
                    },
                )
        assert r.status_code == 201
        attrs = r.json()["data"]["attributes"]
        assert attrs["issuer"] == "gh"
        assert attrs["conditions"] == {"repository_id": "123"}
        assert attrs["created-by"] == "user@example.com"

    async def test_the_id_carries_the_house_prefix(self):
        app, c = await _client(_user(roles=["admin"]), _db(scalar=None))
        with _declared():
            async with c:
                r = await c.post(
                    _P,
                    headers=_AUTH,
                    json={
                        "data": {
                            "attributes": {
                                "name": "n",
                                "issuer": "gh",
                                "conditions": {"a": "1"},
                                "roles": ["publisher"],
                            }
                        }
                    },
                )
        assert r.json()["data"]["id"].startswith("ogr-")

    @pytest.mark.parametrize(
        "attrs,fragment",
        [
            (
                {
                    "name": "n",
                    "issuer": "nope",
                    "conditions": {"a": "1"},
                    "roles": ["publisher"],
                },
                "not a declared issuer",
            ),
            (
                {"name": "n", "issuer": "gh", "conditions": {}, "roles": ["publisher"]},
                "at least one is required",
            ),
            (
                {"name": "n", "issuer": "gh", "conditions": {"a": "1"}, "roles": []},
                "at least one is required",
            ),
            (
                {"name": "n", "issuer": "gh", "conditions": {"a": "1"}, "roles": ["ghost"]},
                "unknown role",
            ),
            (
                {
                    "name": "  ",
                    "issuer": "gh",
                    "conditions": {"a": "1"},
                    "roles": ["publisher"],
                },
                "name",
            ),
        ],
    )
    async def test_the_refusal_names_the_field(self, attrs, fragment):
        """422 with the reason, not a bare status: several refusals can fire on one
        input, so the MESSAGE is what distinguishes them."""
        app, c = await _client(_user(roles=["admin"]), _db(scalar=None))
        with _declared():
            async with c:
                r = await c.post(_P, headers=_AUTH, json={"data": {"attributes": attrs}})
        assert r.status_code == 422
        assert fragment in r.json()["detail"]

    async def test_a_duplicate_name_is_a_409(self):
        app, c = await _client(_user(roles=["admin"]), _db(scalar=_policy()))
        with _declared():
            async with c:
                r = await c.post(
                    _P,
                    headers=_AUTH,
                    json={
                        "data": {
                            "attributes": {
                                "name": "gh-publish",
                                "issuer": "gh",
                                "conditions": {"a": "1"},
                                "roles": ["publisher"],
                            }
                        }
                    },
                )
        assert r.status_code == 409


class TestRead:
    async def test_issuer_declared_is_reported(self):
        """An operator must be able to see which policies are inert without diffing the
        row against their values file."""
        app, c = await _client(
            _user(roles=["admin"]), _db(rows=[_policy(), _policy(issuer="gone")])
        )
        with _declared():
            async with c:
                r = await c.get(_P, headers=_AUTH)
        flags = {
            d["attributes"]["issuer"]: d["attributes"]["issuer-declared"] for d in r.json()["data"]
        }
        assert flags == {"gh": True, "gone": False}

    async def test_issuers_lists_what_helm_declared(self):
        app, c = await _client(_user(roles=["admin"]), _db())
        with _declared(), patch.object(settings.auth.oidc_issuer, "enabled", False):
            async with c:
                r = await c.get(f"{_P}/issuers", headers=_AUTH)
        data = r.json()["data"]
        assert [d["name"] for d in data] == ["gh"]
        assert data[0]["issuer-url"] == GH_URL

    async def test_self_appears_only_when_it_is_actually_AVAILABLE(self):
        """Both halves, and the audience is REPORTED rather than blanked."""
        app, c = await _client(_user(roles=["admin"]), _db())
        with (
            _declared(),
            patch.object(settings.auth.oidc_issuer, "enabled", True),
            patch.object(settings.oidc_trust, "self_trust", True),
        ):
            async with c:
                r = await c.get(f"{_P}/issuers", headers=_AUTH)
        data = r.json()["data"]
        assert [d["name"] for d in data] == ["gh", "self"]
        assert data[1]["is-self"] is True
        # Both are the sentinel: the token says "this deployment, for itself".
        assert data[1]["audience"] == "urn:terrapod:self"
        assert data[1]["issuer-url"] == "urn:terrapod:self"

    async def test_the_picker_NEVER_offers_what_the_write_would_refuse(self):
        """THE AGREEMENT PROPERTY, and the reason this test exists at all.

        This route restated the self-availability rule instead of deriving it, and drifted
        the moment self-trust gained its second requirement (#2782 phase 6): it offered
        `self` with no audience configured, and `validate_grant` then refused it. A picker
        that offers a value the write rejects is the exact defect a picker exists to
        prevent on this field.

        Asserted as agreement across every combination rather than as one case, so a THIRD
        producer of the rule fails here rather than being found by its divergence."""
        from terrapod.services.oidc_trust_service import GrantInvalid, validate_grant

        for enabled in (False, True):
            for self_trust in (False, True):
                app, c = await _client(_user(roles=["admin"]), _db())
                with (
                    _declared(),
                    patch.object(settings.auth.oidc_issuer, "enabled", enabled),
                    patch.object(settings.oidc_trust, "self_trust", self_trust),
                ):
                    async with c:
                        r = await c.get(f"{_P}/issuers", headers=_AUTH)
                    offered = "self" in [d["name"] for d in r.json()["data"]]
                    try:  # pure validation, no db
                        validate_grant(
                            issuer="self",
                            conditions={"workspace_id": "w"},
                            roles=["publisher"],
                            known_roles={"publisher"},
                        )
                        accepted = True
                    except GrantInvalid:
                        accepted = False
                assert offered == accepted, (
                    f"enabled={enabled} self_trust={self_trust}: offers self={offered} "
                    f"while the write accepts it={accepted}"
                )

    async def test_issuers_is_not_parsed_as_an_id(self):
        """FastAPI matches in declaration order, so the literal route must be declared
        before /{policy_id} or `issuers` is parsed as one."""
        app, c = await _client(_user(roles=["admin"]), _db(get=None))
        with _declared():
            async with c:
                r = await c.get(f"{_P}/issuers", headers=_AUTH)
        assert r.status_code == 200

    async def test_an_unparseable_id_is_a_404(self):
        app, c = await _client(_user(roles=["admin"]), _db(get=None))
        async with c:
            r = await c.get(f"{_P}/ogr-not-a-uuid", headers=_AUTH)
        assert r.status_code == 404


class TestUpdate:
    async def test_a_departed_issuer_does_not_make_the_row_uneditable(self):
        """#316: re-validating a stored value is how a row becomes uneditable -- and an
        operator editing such a policy is most likely repointing or disabling it."""
        p = _policy(issuer="gone")
        app, c = await _client(_user(roles=["admin"]), _db(get=p))
        with _declared():
            async with c:
                r = await c.patch(
                    f"{_P}/ogr-{p.id}",
                    headers=_AUTH,
                    json={"data": {"attributes": {"enabled": False}}},
                )
        assert r.status_code == 200
        assert p.enabled is False

    async def test_supplying_a_bad_issuer_is_still_refused(self):
        """Tolerating an UNTOUCHED departed issuer must not tolerate a NEW bad one."""
        p = _policy()
        app, c = await _client(_user(roles=["admin"]), _db(get=p))
        with _declared():
            async with c:
                r = await c.patch(
                    f"{_P}/ogr-{p.id}",
                    headers=_AUTH,
                    json={"data": {"attributes": {"issuer": "nope"}}},
                )
        assert r.status_code == 422
        assert "not a declared issuer" in r.json()["detail"]

    async def test_clearing_the_conditions_is_refused_on_edit_too(self):
        """The write boundary is both paths, or a policy can be widened by PATCH."""
        p = _policy()
        app, c = await _client(_user(roles=["admin"]), _db(get=p))
        with _declared():
            async with c:
                r = await c.patch(
                    f"{_P}/ogr-{p.id}",
                    headers=_AUTH,
                    json={"data": {"attributes": {"conditions": {}}}},
                )
        assert r.status_code == 422
        assert p.conditions == {"repository_id": "123"}

    async def test_a_BUILTIN_role_CAN_be_added_by_patch(self):
        """The write boundary is `require_admin`, so raising a grant to admin is always a
        deliberate act by a principal who already holds it. Asserted through the ROUTE
        rather than the validator because the route is what supplies `known_roles`, and
        a table-only query there would refuse a built-in however permissive the validator.
        """
        p = _policy()
        app, c = await _client(_user(roles=["admin"]), _db(get=p))
        with _declared():
            async with c:
                r = await c.patch(
                    f"{_P}/ogr-{p.id}",
                    headers=_AUTH,
                    json={"data": {"attributes": {"roles": ["admin"]}}},
                )
        assert r.status_code == 200, r.text
        assert p.roles == ["admin"]


class TestDelete:
    async def test_delete_is_204_and_removes_the_row(self):
        p = _policy()
        db = _db(get=p)
        app, c = await _client(_user(roles=["admin"]), db)
        async with c:
            r = await c.delete(f"{_P}/ogr-{p.id}", headers=_AUTH)
        assert r.status_code == 204
        db.delete.assert_awaited_once()
