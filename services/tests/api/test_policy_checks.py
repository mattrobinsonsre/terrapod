"""The policy-checks router: what the CLI reads and overrides after a plan (#1704).

Handlers are called directly with a mocked session, as in
``test_security_scanning.py``; the check contents themselves are covered in
``tests/services/test_post_plan_decisions.py``.
"""

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from terrapod.api.dependencies import AuthenticatedUser
from terrapod.api.routers import policy_checks as router
from terrapod.auth import capabilities as cap
from terrapod.services import policy_check_service
from terrapod.services.policy_check_service import PolicyCheck


def _tfe_request(
    path: str = "/api/tfe/v2/runs/run-x/policy-checks",
    reason: str = "accepted for this test",
):
    """A stand-in Request carrying only what the handlers read: its path.

    They are called directly here rather than over HTTP, so nothing injects one
    — and the path is not incidental. It decides which engines the surface may
    serve (#1904), so a test that omitted it would be exercising a different
    code path from the one the app runs.
    """
    req = MagicMock()
    req.url.path = path
    # A real dict: the list handler iterates its query params, and a MagicMock
    # attribute would be an object that quietly is not empty.
    req.query_params = {}
    # An async `json()` returning a real body. The override handlers read a reason
    # from it (#2749) and a reason is required, so a MagicMock here -- whose
    # `json()` is not awaitable -- makes every override refuse 422 for a reason
    # the test is not about. `reason=""` gives a body with none, which is how a
    # test exercises the refusal itself.
    req.json = AsyncMock(return_value={"data": {"attributes": {"reason": reason}}})
    return req


STAMP = datetime(2026, 9, 17, 12, 30, tzinfo=UTC)
READ = {cap.RUN_READ}
ADMIN = {cap.RUN_READ, cap.RUN_OVERRIDE}


def _user() -> AuthenticatedUser:
    return AuthenticatedUser(
        email="user@example.com",
        display_name=None,
        roles=["everyone"],
        provider_name="local",
        auth_method="session",
    )


def _setup(status="planning"):
    # A REAL engine string, not a bare MagicMock attribute: the run handlers
    # refuse a run whose workspace belongs to another engine on the TFE surface
    # (#1904), and a MagicMock compares unequal to "terraform", so every test
    # would 404 for a reason that exists only in the fixture.
    ws = MagicMock(id=uuid.uuid4(), engine="terraform")
    run = MagicMock(id=uuid.uuid4(), workspace_id=ws.id, status=status)

    async def _get(model, key):
        from terrapod.db.models import Run, Workspace

        if model is Run and key == run.id:
            return run
        if model is Workspace and key == ws.id:
            return ws
        return None

    db = MagicMock()
    db.get = AsyncMock(side_effect=_get)
    db.commit = AsyncMock()
    # `gate_override_service._apply` locks the run row before any gate row
    # (#2744), so the fake has to serve that query the way production does --
    # the lock returns the run. Without it `db.execute` is a bare MagicMock and
    # the await fails with a TypeError naming the mock rather than this fixture.
    lock = MagicMock()
    lock.scalar_one_or_none = MagicMock(return_value=run)
    db.execute = AsyncMock(return_value=lock)
    return db, run


def _check(run, kind="opa", status="soft_failed"):
    return PolicyCheck(
        kind=kind,
        run_id=run.id,
        status=status,
        scope="organization" if kind == "opa" else "workspace",
        soft_failed=1 if status == "soft_failed" else 0,
        queued_at=STAMP,
        output="Policy set 'baseline' (mandatory): failed",
    )


def _caps(value):
    return patch.object(router, "resolve_workspace_capabilities_for", AsyncMock(return_value=value))


class TestReading:
    async def test_lists_a_runs_checks_in_the_shape_the_cli_reads(self):
        db, run = _setup()
        with (
            _caps(READ),
            patch.object(
                policy_check_service,
                "list_checks",
                AsyncMock(return_value=[_check(run), _check(run, "scan", "passed")]),
            ),
        ):
            resp = await router.list_policy_checks(
                request=_tfe_request(), run_id=f"run-{run.id}", user=_user(), db=db
            )
        import json

        body = json.loads(resp.body)
        assert [d["id"] for d in body["data"]] == [
            f"polchk-opa-{run.id}",
            f"polchk-scan-{run.id}",
        ]
        first = body["data"][0]["attributes"]
        assert first["status"] == "soft_failed"
        assert first["actions"] == {"is-overridable": True}
        # A reader who may not override is told so, which is what stops the CLI
        # offering an override it cannot perform.
        assert first["permissions"] == {"can-override": False}
        assert first["status-timestamps"]["soft-failed-at"] == "2026-09-17T12:30:00Z"
        assert body["meta"]["pagination"]["total-count"] == 2

    async def test_output_is_plain_text(self):
        db, run = _setup()
        with (
            _caps(READ),
            patch.object(policy_check_service, "get_check", AsyncMock(return_value=_check(run))),
        ):
            resp = await router.policy_check_output(
                request=_tfe_request(), check_id=f"polchk-opa-{run.id}", user=_user(), db=db
            )
        assert resp.media_type == "text/plain"
        assert b"(mandatory): failed" in resp.body

    @pytest.mark.parametrize(
        "check_id",
        ["polchk-opa-not-a-uuid", "pc-123", "polchk-opa-01a0af8c-79a0-759c-86e3-3607f5b419e6"],
    )
    async def test_an_unknown_check_is_404(self, check_id):
        db, _ = _setup()
        with _caps(READ), pytest.raises(HTTPException) as exc:
            await router.show_policy_check(
                request=_tfe_request(), check_id=check_id, user=_user(), db=db
            )
        assert exc.value.status_code == 404

    async def test_a_caller_who_cannot_read_the_workspace_gets_404_not_403(self):
        db, run = _setup()
        with _caps(set()), pytest.raises(HTTPException) as exc:
            await router.show_policy_check(
                request=_tfe_request(), check_id=f"polchk-opa-{run.id}", user=_user(), db=db
            )
        assert exc.value.status_code == 404

    async def test_a_gate_that_recorded_nothing_has_no_check(self):
        db, run = _setup()
        with (
            _caps(READ),
            patch.object(policy_check_service, "get_check", AsyncMock(return_value=None)),
            pytest.raises(HTTPException) as exc,
        ):
            await router.show_policy_check(
                request=_tfe_request(), check_id=f"polchk-scan-{run.id}", user=_user(), db=db
            )
        assert exc.value.status_code == 404


class TestOverriding:
    async def test_overrides_then_moves_the_run_on_at_once(self):
        db, run = _setup()
        after = _check(run, status="overridden")
        with (
            _caps(ADMIN),
            patch.object(
                policy_check_service, "get_check", AsyncMock(side_effect=[_check(run), after])
            ),
            patch.object(policy_check_service, "override_check", AsyncMock(return_value=1)) as ov,
            patch.object(router.run_service, "complete_plan", AsyncMock(return_value=run)) as cp,
        ):
            resp = await router.override_policy_check(
                request=_tfe_request(), check_id=f"polchk-opa-{run.id}", user=_user(), db=db
            )
        ov.assert_awaited_once_with(db, run, "opa", "user@example.com")
        cp.assert_awaited_once_with(db, run)
        assert b'"overridden"' in resp.body

    async def test_needs_the_override_permission(self):
        db, run = _setup()
        with (
            _caps(READ),
            patch.object(policy_check_service, "get_check", AsyncMock(return_value=_check(run))),
            patch.object(policy_check_service, "override_check", AsyncMock()) as ov,
            pytest.raises(HTTPException) as exc,
        ):
            await router.override_policy_check(
                request=_tfe_request(), check_id=f"polchk-opa-{run.id}", user=_user(), db=db
            )
        assert exc.value.status_code == 403
        ov.assert_not_awaited()

    @pytest.mark.parametrize("status", ["passed", "overridden"])
    async def test_only_a_soft_failed_check_can_be_overridden(self, status):
        db, run = _setup()
        with (
            _caps(ADMIN),
            patch.object(
                policy_check_service,
                "get_check",
                AsyncMock(return_value=_check(run, status=status)),
            ),
            patch.object(policy_check_service, "override_check", AsyncMock()) as ov,
            pytest.raises(HTTPException) as exc,
        ):
            await router.override_policy_check(
                request=_tfe_request(), check_id=f"polchk-opa-{run.id}", user=_user(), db=db
            )
        assert exc.value.status_code == 409
        ov.assert_not_awaited()

    async def test_a_run_no_longer_held_is_not_re_driven(self):
        db, run = _setup(status="discarded")
        with (
            _caps(ADMIN),
            patch.object(
                policy_check_service,
                "get_check",
                AsyncMock(side_effect=[_check(run), _check(run, status="overridden")]),
            ),
            patch.object(policy_check_service, "override_check", AsyncMock(return_value=1)),
            patch.object(router.run_service, "complete_plan", AsyncMock()) as cp,
        ):
            await router.override_policy_check(
                request=_tfe_request(), check_id=f"polchk-opa-{run.id}", user=_user(), db=db
            )
        cp.assert_not_awaited()


class TestTheOverrideCoversWhatTheCheckCovers:
    async def test_opa_overrides_the_policy_evaluations(self):
        run = MagicMock(id=uuid.uuid4())
        with patch(
            "terrapod.services.policy_set_service.override_run_policies", AsyncMock(return_value=2)
        ) as ov:
            assert await policy_check_service.override_check(AsyncMock(), run, "opa", "a@b") == 2
        ov.assert_awaited_once()

    async def test_scan_overrides_the_scan(self):
        run = MagicMock(id=uuid.uuid4())
        with patch(
            "terrapod.services.security_scan_service.override_run_scan", AsyncMock(return_value=1)
        ) as ov:
            assert await policy_check_service.override_check(AsyncMock(), run, "scan", "a@b") == 1
        ov.assert_awaited_once()


class TestWhyARunHasNoPolicyEvaluations:
    """The run-evaluations meta says why there are none, and for a configure
    there is no longer a why.

    `meta.not-evaluated-reason` is the operator's signal that a mandatory set
    in scope was never applied. This class used to assert that a configure
    carries one, and that was right while a configure was ungated. #2435 gated
    it -- on the runner, before the playbook -- so the reason became a false
    claim that the configure was unenforced.

    It was also acted on rather than merely reported, in two places that both
    failed OPEN: the runner's policy bundle was emptied whenever it was truthy,
    and `evaluate_post_plan` short-circuits to `GATE_PASSED` on it, which
    skipped the safety net on the apply half of every COMPOSITE run (a
    composite carries `is_configure=True` and does have a plan). So the signal
    this class was built to provide was being paid for with the enforcement it
    was reporting on.

    What survives from the original reasoning is the PAIR: a reason must never
    fire for a run whose apply is gated. That is now asserted across all three
    legal run shapes rather than two.
    """

    @staticmethod
    def _db(run, ws):
        db = MagicMock()

        async def _get(model, _id):
            return ws if model.__name__ == "Workspace" else run

        db.get = AsyncMock(side_effect=_get)
        return db

    @staticmethod
    def _user():
        # Built the way this file already builds one, rather than invented.
        return AuthenticatedUser(
            email="op@example.com",
            display_name=None,
            roles=["admin"],
            provider_name="local",
            auth_method="session",
        )

    async def _meta(self, *, is_configure: bool, composite: bool = False) -> dict:
        from terrapod.api.routers import policy_sets as ps_router

        ws_id, run_id = uuid.uuid4(), uuid.uuid4()
        ws = MagicMock(id=ws_id, engine="terraform", labels={}, owner_email=None)
        run = MagicMock(
            id=run_id,
            workspace_id=ws_id,
            plan_only=False,
            is_configure=is_configure,
            configure_after_apply=composite,
        )
        with (
            patch.object(
                ps_router.policy_set_service, "get_run_evaluations", AsyncMock(return_value=[])
            ),
            patch.object(
                ps_router.policy_set_service, "run_policy_summary", AsyncMock(return_value={})
            ),
            patch.object(ps_router, "_get_run_for_read", AsyncMock(return_value=run)),
        ):
            resp = await ps_router.list_run_policy_evaluations(
                run_id=f"run-{run_id}", user=self._user(), db=self._db(run, ws)
            )
        import json as _json

        return _json.loads(resp.body)["meta"]

    async def test_no_run_shape_is_told_a_configure_is_unevaluated(self) -> None:
        """All three legal shapes, because each one reached a different bug.

        A blanket reason would pass a single-case test, and a blanket reason is
        exactly the shape that makes `evaluate_post_plan` short-circuit to
        `GATE_PASSED` and let every apply through -- which is what actually
        happened to composites.
        """
        for label, kw in (
            ("standalone configure", {"is_configure": True}),
            ("composite", {"is_configure": True, "composite": True}),
            ("ordinary plan/apply", {"is_configure": False}),
        ):
            meta = await self._meta(**kw)
            assert "not-evaluated-reason" not in meta, label
