"""Being able to comment on a pull request is not authorization to act on it.

Two things came out of auditing the comment surface.

The first is that `terrapod merge` existed at all. It was undocumented in the
command table everyone reads, was handled BEFORE the candidate check so it did
not need a workspace to be affected, and merged the pull request with the
GitHub App's own credentials. Anyone who could type a comment could merge.
It is removed, not gated -- a merge that should happen despite an incomplete
apply is made on the provider, by someone the repository trusts to merge.

The second is that the remaining commands -- `plan`, `apply`, `unlock` -- were
authorized by the ability to comment and nothing else. On a public repository
that is everyone. `terrapod apply` applies real infrastructure changes, and
`terrapod unlock` releases a workspace lock that branch protection has no
opinion about whatsoever. They now require push access to the repository,
asked of the provider at command time.

These drive `handle_vcs_comment_dispatch` rather than the helpers, for the
reason the sibling ack tests give: a correct helper nothing consults is the
failure mode this surface has actually shipped before.
"""

import inspect
import re
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from terrapod.auth import capabilities as cap
from terrapod.services import vcs_command_dispatcher as disp
from terrapod.services.vcs_command_parser import parse
from terrapod.services.vcs_identity_service import Commenter

CONN_ID = uuid.uuid4()


def _conn(provider="github"):
    return SimpleNamespace(id=CONN_ID, provider=provider)


def _sess(state="open"):
    return SimpleNamespace(
        id=uuid.uuid4(),
        vcs_connection_id=CONN_ID,
        repo="org/repo",
        pr_number=7,
        state=state,
        head_sha="deadbeef",
    )


def _ws(name="prod"):
    return SimpleNamespace(
        id=uuid.uuid4(),
        name=name,
        vcs_repo_url="https://github.com/org/repo",
        vcs_workflow="apply_then_merge",
    )


def _db(conn, sess, workspaces):
    sess_res = MagicMock()
    sess_res.scalar_one_or_none = MagicMock(return_value=sess)
    ws_res = MagicMock()
    ws_res.scalars = MagicMock(return_value=MagicMock(all=MagicMock(return_value=workspaces)))
    db = AsyncMock()
    db.get = AsyncMock(return_value=conn)
    db.execute = AsyncMock(side_effect=[sess_res, ws_res])
    return db


def _payload(body="terrapod apply", login="octocat", user_id="4242"):
    return {
        "connection_id": str(CONN_ID),
        "repo": "org/repo",
        "pr_number": 7,
        "comment_id": "99",
        "actor_login": login,
        "actor_user_id": user_id,
        "body": body,
    }


@asynccontextmanager
async def _session_cm(db):
    yield db


def _run(db):
    """Drive the handler with everything below the gate mocked out."""
    return patch.multiple(
        disp,
        get_db_session=MagicMock(return_value=_session_cm(db)),
        _react=AsyncMock(return_value=99),
        _unreact=AsyncMock(),
        _post_comment=AsyncMock(),
        _post_reply=AsyncMock(),
        _route=AsyncMock(return_value=True),
    )


# ── The gate, end to end through the dispatcher ──────────────────────


class TestTheGateDecidesWhetherACommandRuns:
    async def test_a_commenter_who_can_push_is_routed(self):
        db = _db(_conn(), _sess(), [_ws()])
        with (
            _run(db),
            patch.object(disp, "_actor_push_access", AsyncMock(return_value=True)) as gate,
        ):
            await disp.handle_vcs_comment_dispatch(_payload())
            routed = disp._route.await_count
            posted = disp._post_comment.await_count

        gate.assert_awaited_once()
        assert routed == 1
        assert posted == 0

    async def test_a_commenter_who_cannot_push_is_refused_and_told_why(self):
        """Refused, and NOT silently. Silence cannot be told apart from a
        command that was never received, which is the complaint the whole
        acknowledgement surface exists to answer."""
        db = _db(_conn(), _sess(), [_ws()])
        with (
            _run(db),
            patch.object(disp, "_actor_push_access", AsyncMock(return_value=False)),
        ):
            await disp.handle_vcs_comment_dispatch(_payload())
            routed = disp._route.await_count
            body = disp._post_comment.await_args.args[3]
            reactions = [c.args[4] for c in disp._react.await_args_list]

        assert routed == 0, "a commenter without push access had their command routed"
        assert body == disp._NO_PUSH_ACCESS_BODY
        assert "push to this repository" in body
        assert reactions == [disp.ACK_RECEIVED, disp.ACK_REJECTED]

    async def test_a_lookup_that_could_not_answer_refuses_rather_than_assuming_yes(self):
        """Fails CLOSED. A rate limit or a provider outage must not read as a
        grant -- that would make the gate removable by anyone able to make the
        provider slow."""
        db = _db(_conn(), _sess(), [_ws()])
        with (
            _run(db),
            patch.object(disp, "_actor_push_access", AsyncMock(return_value=None)),
        ):
            await disp.handle_vcs_comment_dispatch(_payload())
            routed = disp._route.await_count
            body = disp._post_comment.await_args.args[3]

        assert routed == 0
        # A different message from the refusal: "you cannot" and "we could not
        # tell" want opposite responses from the author -- ask someone else, or
        # try again.
        assert body == disp._UNKNOWN_ACCESS_BODY
        assert body != disp._NO_PUSH_ACCESS_BODY

    @pytest.mark.parametrize("verb", ["plan", "apply", "unlock"])
    async def test_every_acting_verb_is_gated(self, verb):
        """Every verb that does something. `help` is the one exemption, below."""
        db = _db(_conn(), _sess(), [_ws()])
        with (
            _run(db),
            patch.object(disp, "_actor_push_access", AsyncMock(return_value=False)),
        ):
            await disp.handle_vcs_comment_dispatch(_payload(body=f"terrapod {verb}"))
            routed = disp._route.await_count

        assert routed == 0, f"`terrapod {verb}` ran for someone who cannot push"

    async def test_help_is_exempt_and_costs_no_lookup(self):
        """The gate exists because commenting is a low bar to take an ACTION, and
        `help` takes none — it lists what the public docs list. Gating it would
        cost the thing that matters most: an unrecognised verb resolves to
        `help`, so a contributor who mistypes would get a permissions lecture
        instead of the usage table.

        Asserting the lookup is never made, not merely that the command ran:
        checking and then ignoring the answer would still spend a provider call
        on every passing typo.
        """
        db = _db(_conn(), _sess(), [_ws()])
        with (
            _run(db),
            patch.object(disp, "_actor_push_access", AsyncMock(return_value=False)) as gate,
        ):
            await disp.handle_vcs_comment_dispatch(_payload(body="terrapod help"))
            routed = disp._route.await_count

        assert routed == 1, "`terrapod help` was refused"
        gate.assert_not_awaited()

    async def test_an_unrecognised_verb_still_gets_the_usage_table(self):
        """The consequence of the exemption, and the reason for it: a mistyped
        verb resolves to `help`, so it must not draw a refusal."""
        db = _db(_conn(), _sess(), [_ws()])
        with (
            _run(db),
            patch.object(disp, "_actor_push_access", AsyncMock(return_value=False)) as gate,
        ):
            await disp.handle_vcs_comment_dispatch(_payload(body="terrapod aply"))

        gate.assert_not_awaited()

    async def test_prose_never_reaches_the_gate(self):
        """A passing mention is not a command, so it must not draw a
        permissions lecture onto an unrelated pull request -- the noise the
        prose guard was added to stop."""
        db = _db(_conn(), _sess(), [_ws()])
        with (
            _run(db),
            patch.object(disp, "_actor_push_access", AsyncMock(return_value=False)) as gate,
        ):
            await disp.handle_vcs_comment_dispatch(_payload(body="terrapod is working well now"))
            posted = disp._post_comment.await_count

        gate.assert_not_awaited()
        assert posted == 0


# ── `_actor_push_access`: provider dispatch + the switch ─────────────


class TestTheGateAsksTheRightProvider:
    async def test_github_is_asked_about_the_login(self):
        with patch(
            "terrapod.services.github_service.actor_has_push_access",
            new_callable=AsyncMock,
        ) as gh:
            gh.return_value = True
            assert await disp._actor_push_access(_conn("github"), "org/repo", "octocat", "42")
        gh.assert_awaited_once_with(gh.await_args.args[0], "org", "repo", "octocat")

    async def test_gitlab_is_asked_about_the_numeric_user_id(self):
        """GitLab's members API is keyed on the id, not the username -- and the
        id survives a rename, where a username would follow whoever took the
        handle."""
        with patch(
            "terrapod.services.gitlab_service.actor_has_push_access",
            new_callable=AsyncMock,
        ) as gl:
            gl.return_value = True
            assert await disp._actor_push_access(_conn("gitlab"), "grp/proj", "octocat", "42")
        gl.assert_awaited_once_with(gl.await_args.args[0], "grp", "proj", "42")

    async def test_an_unknown_provider_cannot_be_asked_so_it_is_refused(self):
        assert await disp._actor_push_access(_conn("svn"), "org/repo", "octocat", "42") is None

    async def test_a_malformed_repo_is_refused(self):
        assert await disp._actor_push_access(_conn(), "no-slash", "octocat", "42") is None

    async def test_the_switch_off_restores_the_old_behaviour_without_a_lookup(self):
        """The escape hatch for an operator who relied on the previous model.
        It must not merely ignore the ANSWER -- it must not ask, or a provider
        outage would start refusing commands on a deployment that opted out."""
        with (
            patch("terrapod.config.settings.vcs.require_push_permission_for_commands", False),
            patch(
                "terrapod.services.github_service.actor_has_push_access",
                new_callable=AsyncMock,
            ) as gh,
        ):
            assert await disp._actor_push_access(_conn(), "org/repo", "octocat", "42") is True
        gh.assert_not_awaited()

    def test_the_switch_is_on_by_default(self):
        from terrapod.config import VCSConfig

        assert VCSConfig().require_push_permission_for_commands is True


# ── The removed command stays removed ────────────────────────────────


class TestTerrapodMergeIsGone:
    def test_the_verb_is_not_recognised(self):
        from terrapod.services.vcs_command_parser import _KNOWN_VERBS

        # One set, so one assertion: the dispatcher no longer carries a second
        # copy for this to check (#2751). The chain is covered by the test
        # below, and by test_vcs_command_help's parser-vs-chain gate.
        assert "merge" not in _KNOWN_VERBS

    def test_the_dispatcher_routes_no_merge_verb(self):
        """Source-introspection, because the routing is a chain of
        `cmd.verb == "..."` that no list is consulted for: a branch added back
        to the chain alone would be routed, undocumented, and green."""

        routed = set(re.findall(r'cmd\.verb\s*==\s*"([a-z-]+)"', inspect.getsource(disp)))
        assert routed, "found no `cmd.verb == ...` comparisons; the routing shape changed"
        assert "merge" not in routed

    def test_nothing_offers_a_comment_driven_merge(self):
        """The dispatcher has no path to a provider merge, and the auto-merge
        module no longer exports one to it."""

        from terrapod.services import vcs_auto_merge

        assert not hasattr(vcs_auto_merge, "force_merge")
        # Matched on the import and the call, not on the module name: the
        # dispatcher NAMES `vcs_auto_merge` in a comment explaining that
        # workspace-configured auto-merge is a different thing and survives,
        # and a bare substring check would read that explanation as the
        # offence it warns against.
        src = inspect.getsource(disp)
        assert "from terrapod.services.vcs_auto_merge import" not in src
        assert "force_merge(" not in src
        assert "merge_pull_request" not in src

    def test_workspace_configured_auto_merge_is_untouched(self):
        """The feature that SHOULD merge is a different one, and this is the
        line between them: it fires from a completed apply, only for a
        workspace whose own `auto_merge` setting asked for it, and only once
        every affected workspace has met its gate. Removing the comment command
        must not have taken it with it."""

        from terrapod.services import vcs_auto_merge

        assert callable(vcs_auto_merge.handle_vcs_apply_completed)
        assert callable(vcs_auto_merge._execute_merge)
        src = inspect.getsource(vcs_auto_merge)
        assert "w.auto_merge for w in affected" in src
        assert "_meets_required_state" in src


# ── A linked commenter is checked against their Terrapod capabilities ──


def _preset(level):
    return frozenset(
        cap.expand_preset(
            workspace_permission=level,
            pool_permission=None,
            registry_permission=None,
            catalog_permission=None,
        )
    )


_ALICE = SimpleNamespace(email="alice@example.com")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


def _caps(caps):
    return patch(
        "terrapod.services.workspace_rbac_service.resolve_workspace_capabilities_for",
        AsyncMock(return_value=frozenset(caps)),
    )


def _as(caps, name="prod"):
    """The keyword arguments a `_route_*` takes for Alice holding `caps` on `name`."""
    return {"principal": _ALICE, "caps": {name: frozenset(caps)}}


def _key(on):
    return patch("terrapod.config.settings.vcs.require_identity_mapping_for_commands", on)


def _locked_ws(name="prod"):
    ws = _ws(name)
    ws.locked, ws.lock_id, ws.lock_reason, ws.locked_by = (
        True,
        "lock-ops@example.com",
        "maintenance",
        "ops@example.com",
    )
    return ws


def _planned(is_destroy=False):
    return SimpleNamespace(
        id=uuid.uuid4(), status="planned", is_destroy=is_destroy, workspace_id=uuid.uuid4()
    )


def _apply_db(run):
    res = MagicMock()
    res.scalar_one_or_none = MagicMock(return_value=run)
    db = AsyncMock()
    db.execute = AsyncMock(return_value=res)
    return db


def _savepoint_db():
    """An AsyncMock session whose `begin_nested()` is an async context manager."""
    db = AsyncMock()
    nested = MagicMock()
    nested.__aenter__ = AsyncMock(return_value=nested)
    nested.__aexit__ = AsyncMock(return_value=False)
    db.begin_nested = MagicMock(return_value=nested)
    return db


def _who(principal, *, linked=None):
    return Commenter(
        principal=principal, linked=principal is not None if linked is None else linked
    )


async def _route(body, candidates, principal, *, db=None, login="octocat", uid="4242", linked=None):
    """`_route` with the provider, the audit table and the status refresh mocked."""
    with (
        patch.object(
            disp, "_commenter_for", AsyncMock(return_value=_who(principal, linked=linked))
        ) as lookup,
        patch.object(disp, "_post_reply", AsyncMock()) as reply,
        patch.object(disp, "log_vcs_action", AsyncMock()) as audit,
        patch.object(disp, "enqueue_trigger", AsyncMock()),
    ):
        accepted = await disp._route(
            db or _savepoint_db(), parse(body), _conn(), _sess(), candidates, login, uid
        )
    return SimpleNamespace(
        accepted=accepted,
        lookup=lookup,
        replies=[c.args[2] for c in reply.await_args_list],
        audit=[c.kwargs for c in audit.await_args_list],
    )


class TestTheRulingTable:
    async def test_an_unlinked_commenter_with_the_key_off_behaves_as_before(self):
        ws = _locked_ws()
        with _key(False):
            out = await _route("terrapod unlock", [ws], None)

        assert ws.locked is False, "the push-access-only behaviour changed"
        assert out.accepted is True
        assert out.replies == []
        assert [a["status_code"] for a in out.audit] == [200]
        assert out.audit[0].get("actor_email", "") == ""

    async def test_an_unlinked_commenter_with_the_key_on_is_refused_with_the_account_named(self):
        ws = _locked_ws()
        with _key(True):
            out = await _route("terrapod unlock", [ws], None)

        assert ws.locked is True
        assert out.accepted is False
        (body,) = out.replies
        assert "`@octocat`" in body and "`4242`" in body
        assert "GitHub" in body
        assert [a["status_code"] for a in out.audit] == [401]

    async def test_the_lookup_is_keyed_on_the_numeric_id_alone(self):
        """No email or login fallback: the login never reaches the identity lookup."""
        with _key(False), _caps(_preset("write")):
            out = await _route("terrapod unlock", [_locked_ws()], _ALICE, uid="4242")

        assert out.lookup.await_args.args[2:] == ("4242",)
        assert "octocat" not in out.lookup.await_args.args

    async def test_an_identity_that_cannot_be_established_is_refused_whatever_the_key(self):
        ws = _locked_ws()
        db = _savepoint_db()
        with (
            _key(False),
            patch.object(disp, "_commenter_for", AsyncMock(side_effect=RuntimeError("db"))),
            patch.object(disp, "_post_reply", AsyncMock()) as reply,
            patch.object(disp, "log_vcs_action", AsyncMock()) as audit,
            patch.object(disp, "enqueue_trigger", AsyncMock()),
        ):
            accepted = await disp._route(
                db, parse("terrapod unlock"), _conn(), _sess(), [ws], "octocat", "4242"
            )

        assert accepted is False
        assert ws.locked is True
        assert "could not" in reply.await_args.args[2]
        db.begin_nested.assert_called_once()
        db.rollback.assert_not_awaited(), "a full rollback expires the rows the reply needs"
        assert [c.kwargs["status_code"] for c in audit.await_args_list] == [401]

    async def test_a_capability_lookup_failing_part_way_changes_nothing_and_still_answers(self):
        mine, theirs = _locked_ws("mine"), _locked_ws("theirs")
        mine.lock_id = "lock-alice@example.com"
        lookup = AsyncMock(side_effect=[_preset("admin"), RuntimeError("db aborted")])
        with (
            _key(False),
            patch(
                "terrapod.services.workspace_rbac_service.resolve_workspace_capabilities_for",
                lookup,
            ),
        ):
            out = await _route("terrapod unlock", [mine, theirs], _ALICE)

        assert (mine.locked, theirs.locked) == (True, True), "an unlock ran before the failure"
        assert out.accepted is False
        (body,) = out.replies
        assert "could not" in body and "alice" not in body
        assert [a["status_code"] for a in out.audit] == [401, 401]

    @pytest.mark.parametrize("key", [False, True])
    async def test_a_link_whose_owner_is_inactive_is_refused_and_told_so(self, key):
        """Not treated as unlinked: with the key off that would fall back to push access."""
        ws = _locked_ws()
        with _key(key):
            out = await _route("terrapod unlock", [ws], None, linked=True)

        assert ws.locked is True
        assert out.accepted is False
        (body,) = out.replies
        assert "not active" in body and "`@octocat`" in body
        assert "administrator must reactivate" in body and "idled out" in body
        assert "not linked" not in body
        assert [a["status_code"] for a in out.audit] == [403]

    async def test_a_linked_commenter_refused_everywhere_gets_a_thumbs_down_and_a_403_row(self):
        ws = _locked_ws()
        with _key(False), _caps(_preset("read")):
            out = await _route("terrapod unlock", [ws], _ALICE)

        assert ws.locked is True
        assert out.accepted is False
        assert "`workspace:lock`" in out.replies[0]
        assert [a["status_code"] for a in out.audit] == [403]
        assert out.audit[0]["actor_email"] == "alice@example.com"

    async def test_partial_success_acts_where_allowed_and_lists_the_rest_in_one_reply(self):
        mine, theirs = _locked_ws("mine"), _locked_ws("theirs")
        mine.lock_id = "lock-alice@example.com"
        with _key(False), _caps(_preset("plan")):
            out = await _route("terrapod unlock", [mine, theirs], _ALICE)

        assert (mine.locked, theirs.locked) == (False, True)
        assert out.accepted is True
        (body,) = out.replies
        assert "`theirs`" in body and "`mine`" not in body
        assert sorted(a["status_code"] for a in out.audit) == [200, 403]
        assert {a["actor_email"] for a in out.audit} == {"alice@example.com"}


class TestApplyNeedsWhatTheApiConfirmNeeds:
    async def test_a_write_user_may_apply(self):
        run = _planned()
        with patch.object(disp.run_service, "confirm_run", AsyncMock()) as confirm:
            refused, _ = await disp._route_apply(
                _apply_db(run), _sess(), [_ws()], "octocat", "4242", **_as(_preset("write"))
            )

        confirm.assert_awaited_once()
        assert not refused

    async def test_a_destroy_needs_apply_destroy(self):
        run = _planned(is_destroy=True)
        with patch.object(disp.run_service, "confirm_run", AsyncMock()) as confirm:
            refused, _ = await disp._route_apply(
                _apply_db(run), _sess(), [_ws()], "octocat", "4242", **_as({cap.RUN_APPLY})
            )

        confirm.assert_not_awaited()
        assert "`run:apply-destroy`" in refused["prod"]
        assert run.__dict__.get("vcs_actor_login") is None, "a refused run was stamped"

    async def test_a_plan_tier_user_is_refused_apply(self):
        with patch.object(disp.run_service, "confirm_run", AsyncMock()) as confirm:
            refused, _ = await disp._route_apply(
                _apply_db(_planned()), _sess(), [_ws()], "octocat", "4242", **_as(_preset("plan"))
            )

        confirm.assert_not_awaited()
        assert "`run:apply`" in refused["prod"]

    def test_apply_takes_its_rule_from_confirm_capability(self):
        src = inspect.getsource(disp._route_apply)
        assert "confirm_capability(" in src


def _apply_route_db(runs):
    """A session whose per-workspace planned-run lookup answers `runs` in order."""
    results = []
    for run in runs:
        res = MagicMock()
        res.scalar_one_or_none = MagicMock(return_value=run)
        results.append(res)
    db = _savepoint_db()
    db.execute = AsyncMock(side_effect=results)
    return db


def _confirm(outcomes):
    """`confirm_run` answering each call in turn: an exception is raised, else it succeeds."""
    return patch.object(disp.run_service, "confirm_run", AsyncMock(side_effect=outcomes))


class TestAnApplyTheMergeabilityGateBlocksIsAnsweredAndCountedAsRefused:
    async def test_a_blocked_apply_replies_with_the_reason_and_reads_as_refused(self):
        run = _planned()
        gate = disp.run_service.ApplyBlocked("Required reviews are missing.")
        with _key(False), _confirm([gate]):
            out = await _route("terrapod apply", [_ws()], None, db=_apply_route_db([run]))

        assert out.replies == ["Cannot apply `prod` yet — Required reviews are missing."]
        assert out.accepted is False
        assert [a["status_code"] for a in out.audit] == [403]

    async def test_the_reason_is_redacted_and_stays_on_one_line_without_backticks(self):
        run = _planned()
        gate = disp.run_service.ApplyBlocked("Could not verify (ops@exa`mple.com `x`\nnext line)")
        with _key(False), _confirm([gate]):
            out = await _route("terrapod apply", [_ws()], None, db=_apply_route_db([run]))

        (body,) = out.replies
        assert not _EMAIL.search(body), body
        assert body.count("`") == 2 and "\n" not in body
        assert "(a Terrapod user)" in body
        (detail,) = [a["detail"] for a in out.audit]
        assert not _EMAIL.search(detail), detail
        assert "`" not in detail and "\n" not in detail

    async def test_a_workspace_with_no_planned_run_stays_silent(self):
        with _key(False), _confirm([]) as confirm:
            out = await _route("terrapod apply", [_ws()], None, db=_apply_route_db([None]))

        confirm.assert_not_awaited()
        assert out.replies == []
        assert out.accepted is True
        assert [a["status_code"] for a in out.audit] == [200]

    async def test_a_blocked_workspace_beside_one_with_no_run_gets_the_only_reply(self):
        gate = disp.run_service.ApplyBlocked("PR is not mergeable (blocked).")
        db = _apply_route_db([None, _planned()])
        with _key(False), _confirm([gate]):
            out = await _route("terrapod apply", [_ws("idle"), _ws("prod")], None, db=db)

        assert out.replies == ["Cannot apply `prod` yet — PR is not mergeable (blocked)."]

    async def test_a_partly_blocked_apply_still_reads_as_acted(self):
        gate = disp.run_service.ApplyBlocked("PR is not mergeable (blocked).")
        db = _apply_route_db([_planned(), _planned()])
        with _key(False), _confirm([None, gate]) as confirm:
            out = await _route("terrapod apply", [_ws("one"), _ws("two")], None, db=db)

        assert confirm.await_count == 2
        assert out.accepted is True
        assert out.replies == ["Cannot apply `two` yet — PR is not mergeable (blocked)."]
        by_status = sorted(a["status_code"] for a in out.audit)
        assert by_status == [200, 403]

    async def test_when_every_workspace_is_blocked_each_is_named_and_the_command_is_refused(self):
        gates = [disp.run_service.ApplyBlocked("behind"), disp.run_service.ApplyBlocked("dirty")]
        db = _apply_route_db([_planned(), _planned()])
        with _key(False), _confirm(gates):
            out = await _route("terrapod apply", [_ws("one"), _ws("two")], None, db=db)

        assert out.replies == [
            "Cannot apply `one` yet — behind",
            "Cannot apply `two` yet — dirty",
        ]
        assert out.accepted is False
        assert [a["status_code"] for a in out.audit] == [403, 403]

    async def test_a_blocked_apply_is_one_reply_not_also_the_capability_refusal(self):
        run = _planned()
        gate = disp.run_service.ApplyBlocked("PR is not mergeable (blocked).")
        with _key(False), _caps(_preset("write")), _confirm([gate]):
            out = await _route("terrapod apply", [_ws()], _ALICE, db=_apply_route_db([run]))

        assert len(out.replies) == 1
        assert "did not act on these workspaces" not in out.replies[0]

    async def test_a_blocked_workspace_beside_a_capability_refused_one_gets_both_replies(self):
        gate = disp.run_service.ApplyBlocked("PR is not mergeable (blocked).")

        async def caps_for(db, user, ws):
            return frozenset() if ws.name == "denied" else frozenset(_preset("write"))

        resolve = "terrapod.services.workspace_rbac_service.resolve_workspace_capabilities_for"
        db = _apply_route_db([_planned(), _planned()])
        with (
            _key(False),
            patch(resolve, AsyncMock(side_effect=caps_for)),
            _confirm([gate]),
        ):
            out = await _route("terrapod apply", [_ws("denied"), _ws("prod")], _ALICE, db=db)

        assert len(out.replies) == 2
        assert sum("did not act on these workspaces" in r for r in out.replies) == 1
        assert "Cannot apply `prod` yet — PR is not mergeable (blocked)." in out.replies
        assert out.accepted is False
        assert [a["status_code"] for a in out.audit] == [403, 403]

    async def test_a_gate_refusing_with_a_value_error_keeps_its_reply_and_its_reaction(self):
        run = _planned()
        with _key(False), _confirm([ValueError("workspace is locked")]):
            out = await _route("terrapod apply", [_ws()], None, db=_apply_route_db([run]))

        assert out.replies == ["Cannot apply `prod` yet — workspace is locked"]
        assert out.accepted is True
        assert [a["status_code"] for a in out.audit] == [200]


class TestAnApplyStoppedByAnUnexpectedErrorSaysSoInsteadOfReportingSuccess:
    """The generic handler used to log a warning and nothing else (#2765).

    `_route` reads acceptance as `len(refused) < len(candidates)`, so a
    workspace that failed and was recorded nowhere left the comment with the
    SUCCESS reaction and a `200` audit row for an apply that never ran -- the
    defect #2760 reported, surviving in the one refusal path its fix did not
    reach, and covered by no test at all.
    """

    async def test_an_unexpected_error_replies_and_reads_as_refused(self):
        run = _planned()
        with _key(False), _confirm([RuntimeError("boom")]):
            out = await _route("terrapod apply", [_ws()], None, db=_apply_route_db([run]))

        assert out.accepted is False, "a failed apply reported success"
        assert [a["status_code"] for a in out.audit] == [403]
        (body,) = out.replies
        assert body.startswith("Cannot apply `prod` — an unexpected error")

    async def test_the_reply_and_the_audit_row_name_nothing_from_the_exception(self):
        """The security half. Every other reason here is a fixed vocabulary; this
        one is whatever went wrong, so interpolating it would put a DSN or a
        path on a pull request that may be from a fork and is world-readable."""
        run = _planned()
        secret = "postgresql://tp:s3cr3t@db.internal:5432/terrapod"
        with _key(False), _confirm([RuntimeError(secret)]):
            out = await _route("terrapod apply", [_ws()], None, db=_apply_route_db([run]))

        (body,) = out.replies
        (detail,) = [a["detail"] for a in out.audit]
        for leak in ("s3cr3t", "db.internal", "postgresql", secret):
            assert leak not in body, f"{leak!r} reached the pull request"
            assert leak not in detail, f"{leak!r} reached the audit row"

    async def test_one_failed_workspace_beside_one_applied_keeps_the_thumbs_up(self):
        """Partial failure is still a partial success: the reaction is about
        whether the command did anything, and it did."""
        with _key(False), _confirm([RuntimeError("boom"), None]):
            out = await _route(
                "terrapod apply",
                [_ws(), _ws("staging")],
                None,
                db=_apply_route_db([_planned(), _planned()]),
            )

        assert out.accepted is True
        assert len(out.replies) == 1
        assert sorted(a["status_code"] for a in out.audit) == [200, 403]

    def test_the_follower_replica_path_really_reaches_this_handler(self):
        """Why this is not a theoretical branch. `confirm_run` opens by claiming
        leadership, and that refusal is a `RuntimeError` rather than a
        `ValueError`, so it falls past the gate handler into the generic one --
        which on a follower replica is where EVERY `terrapod apply` went."""
        assert "ensure_leader" in inspect.getsource(disp.run_service.confirm_run)
        not_leader = disp.run_service.ha_role.NotLeaderError
        assert issubclass(not_leader, RuntimeError)
        assert not issubclass(not_leader, ValueError), "it would take the gate path instead"
        assert not issubclass(not_leader, disp.run_service.ApplyBlocked)


class TestARefusalReasonIsBounded:
    def test_a_long_reason_cannot_run_away_with_the_reply(self):
        # An equality derived from the constant, not a bound: the reason is cut
        # to exactly `_REASON_MAX_CHARS`, so moving the constant carries here
        # instead of leaving slack a bound would hide.
        body = disp._cannot_apply_body("prod", "x" * 4000)
        reason = body.split(" yet — ", 1)[1]
        assert len(reason) == disp._REASON_MAX_CHARS, len(reason)
        assert reason.endswith("…")

    def test_a_reason_carrying_control_characters_stays_one_line(self):
        body = disp._cannot_apply_body("prod", "first\r\n\tsecond\x00third")
        assert "\n" not in body and "\r" not in body and "\x00" not in body
        assert "first second third" in body


class TestPlanNeedsWhatTheApiCreateNeeds:
    def _db(self, live_runs):
        active = MagicMock()
        active.scalars = MagicMock(return_value=MagicMock(all=MagicMock(return_value=live_runs)))
        db = AsyncMock()
        db.execute = AsyncMock(return_value=active)
        return db

    async def _plan(self, caps, live_runs=()):
        ws = _ws()
        ws.allow_fork_pr_plans = True
        replan = AsyncMock()
        with (
            patch.object(disp, "_replan_pr", replan),
            patch.object(disp.run_service, "cancel_run", AsyncMock()) as cancel,
            patch("terrapod.services.vcs_poller._compute_paths_unions", AsyncMock(return_value={})),
        ):
            refused = await disp._route_plan(
                self._db(list(live_runs)),
                _sess(),
                [ws],
                "octocat",
                "4242",
                **_as(caps),
            )
        return refused, replan, cancel

    async def test_a_plan_tier_user_is_refused_because_the_pr_run_can_apply(self):
        refused, replan, cancel = await self._plan(_preset("plan"))

        replan.assert_not_awaited()
        cancel.assert_not_awaited()
        assert "`run:apply`" in refused["prod"]

    async def test_a_write_user_re_plans(self):
        refused, replan, _ = await self._plan(_preset("write"))

        replan.assert_awaited_once()
        assert not refused

    async def test_cancelling_a_live_run_also_needs_run_cancel(self):
        live = SimpleNamespace(id=uuid.uuid4())
        refused, replan, cancel = await self._plan({cap.RUN_APPLY}, live_runs=[live])

        cancel.assert_not_awaited()
        replan.assert_not_awaited()
        assert "`run:cancel`" in refused["prod"]

    def test_plan_takes_its_rule_from_create_run_capability(self):
        assert "create_run_capability(" in inspect.getsource(disp._route_plan)


# ── An edit only acts when its editor is its author ──────────────────


class TestAnEditByAnotherAccountIsIgnored:
    async def test_an_edit_by_someone_else_is_dropped_before_anything_happens(self):
        db = _db(_conn(), _sess(), [_ws()])
        payload = {**_payload(), "sender_user_id": "777"}
        with _run(db), patch.object(disp, "_actor_push_access", AsyncMock(return_value=True)):
            await disp.handle_vcs_comment_dispatch(payload)
            routed = disp._route.await_count
            reacted = disp._react.await_count

        assert routed == 0
        assert reacted == 0
        db.execute.assert_not_awaited()

    async def test_an_event_whose_sender_is_the_author_is_routed(self):
        db = _db(_conn(), _sess(), [_ws()])
        payload = {**_payload(), "sender_user_id": "4242"}
        with _run(db), patch.object(disp, "_actor_push_access", AsyncMock(return_value=True)):
            await disp.handle_vcs_comment_dispatch(payload)
            routed = disp._route.await_count

        assert routed == 1

    async def test_an_event_with_an_empty_sender_is_dropped(self):
        db = _db(_conn(), _sess(), [_ws()])
        with _run(db), patch.object(disp, "_actor_push_access", AsyncMock(return_value=True)):
            await disp.handle_vcs_comment_dispatch({**_payload(), "sender_user_id": ""})
            routed = disp._route.await_count

        assert routed == 0


# ── Terrapod's replies never leak an email and never read as a command ──

#: Sample arguments for every reply builder. A builder missing here fails
#: `test_every_reply_builder_is_covered`, so a new one cannot skip the check.
_BUILDER_ARGS = {
    "_no_workspace_body": ("prod",),
    "_unknown_verb_body": ("aply",),
    "_not_linked_body": ("github", "octocat", "4242"),
    "_identity_unknown_body": ("gitlab", "octocat", "4242"),
    "_link_inactive_body": ("github", "octocat", "4242"),
    "_refused_body": ("github", "octocat", "4242", ["`prod` needs `run:apply`"]),
    "_cannot_apply_body": ("prod", "PR is not mergeable (blocked)."),
    "_apply_failed_body": ("prod",),
    "_usage_error_body": ("\u2014W",),
    "_override_not_linked_body": ("github", "octocat", "4242"),
    "_override_no_reason_body": ("github", "octocat", "4242"),
    "_override_author_body": ("gitlab", "octocat", "4242"),
    "_override_body": (
        "github",
        "octocat",
        "4242",
        ["`prod`: overrode `policy` on run `run-1` at `abc1234`"],
        "terrapod apply now",
    ),
}


def _every_reply():
    bodies = [v for k, v in vars(disp).items() if k.endswith("_BODY") and isinstance(v, str)]
    bodies += [getattr(disp, name)(*args) for name, args in _BUILDER_ARGS.items()]
    return bodies


def test_every_reply_builder_is_covered():
    builders = {k for k, v in vars(disp).items() if k.endswith("_body") and callable(v)}
    assert builders == set(_BUILDER_ARGS)


@pytest.mark.parametrize("index", range(len(_every_reply())))
def test_no_reply_names_an_email_or_starts_a_line_with_the_prefix(index):
    body = _every_reply()[index]
    assert not _EMAIL.search(body), body
    assert parse(body) is None, f"a reply parses as a command: {body!r}"
    for line in body.splitlines():
        assert not line.lstrip().lower().startswith("terrapod"), line


async def test_a_gate_reason_carrying_a_lock_holder_email_is_not_posted_on_the_pr():
    """`confirm_run` names the lock id, which is `lock-<email>`, in its refusal."""
    run = _planned()
    with (
        patch.object(
            disp.run_service,
            "confirm_run",
            AsyncMock(
                side_effect=ValueError('workspace is locked (lock ID: "lock-ops@example.com")')
            ),
        ),
        patch.object(disp, "_post_reply", AsyncMock()) as reply,
    ):
        await disp._route_apply(_apply_db(run), _sess(), [_ws()], "octocat", "4242")

    body = reply.await_args.args[2]
    assert "workspace is locked" in body
    assert not _EMAIL.search(body), body
