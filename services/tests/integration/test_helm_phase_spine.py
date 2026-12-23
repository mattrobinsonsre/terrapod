"""Integration: a run walks every phase of its own sequence (#2939).

This is the piece-1 demonstration, written as a test rather than a one-off
script so it runs in CI for ever. It is the only thing that drives
`claim_next_run`'s real SQL -- the shape predicate, the readiness predicate and
the derived predecessor -- against real Postgres. The services-API tier mocks
`db.execute`, so there a claim can only be asserted by scripting the rows it
returns, which pins the test's own fixture rather than the query.

The runner phases themselves are stubs in this release, which is the point:
what piece 1 delivers is the spine, so the spine is what is proven here.
"""

import io
import tarfile
import uuid

import pytest

from terrapod.db.models import (
    AgentPool,
    ConfigurationVersion,
    Run,
    Workspace,
    WorkspaceAgentPool,
)
from terrapod.db.session import get_db_session
from terrapod.services import run_service
from terrapod.storage import get_storage, keys

pytestmark = pytest.mark.integration


async def _seed(*, plan_apply: bool, configure: bool, helm: bool, tag: str):
    """A workspace with a pool and an uploaded CV, ready to carry runs."""
    async with get_db_session() as db:
        pool = AgentPool(name=f"spine-pool-{tag}")
        db.add(pool)
        ws = Workspace(
            name=f"spine-{tag}",
            plan_apply_enabled=plan_apply,
            configure_enabled=configure,
            helm_enabled=helm,
            # A configure needs a config root to have anything to run; NULL
            # means "no configure operation" (#1929), which would make the
            # sequence disagree with the capability boolean.
            config_directory="" if configure else None,
            # Entries are relative to the config directory. Without this every
            # file in that directory is read as an inventory source, which is
            # what the resolver's own refusal says -- correctly, and it is the
            # fixture that has to answer it rather than the product.
            inventory_paths=["hosts.yml"] if configure else [],
        )
        db.add(ws)
        await db.flush()
        # Pools come from the `agent_pool_links` JOIN TABLE, which is what
        # `pool_set.workspace_pool_ids` reads and `create_run` snapshots onto
        # `run.pool_id`. Setting a scalar `agent_pool_id` leaves that NULL and
        # the run is never claimable -- silently, because a claim returning
        # None is the ordinary "nothing to do" answer. The row is added
        # directly rather than through `set_workspace_pools`, which assigns the
        # relationship collection and so lazy-loads it: `MissingGreenlet` under
        # async, several frames from anything that names the fixture.
        db.add(WorkspaceAgentPool(workspace_id=ws.id, agent_pool_id=pool.id, ordinal=0))
        cv = ConfigurationVersion(workspace_id=ws.id, status="uploaded", speculative=False)
        db.add(cv)
        await db.flush()
        ws_id, pool_id, cv_id = ws.id, pool.id, cv.id
        await db.commit()

    # A workspace declaring `configure_enabled` resolves its inventory when the
    # run is CREATED, so the CV needs real bytes behind it -- a row marked
    # `uploaded` with nothing stored fails in the storage layer, several frames
    # from anything that names the fixture.
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        if configure:
            hosts = b"all:\n  hosts:\n    spine-host:\n      ansible_connection: local\n"
            info = tarfile.TarInfo("hosts.yml")
            info.size = len(hosts)
            tar.addfile(info, io.BytesIO(hosts))
    storage = get_storage()
    await storage.put(keys.config_version_key(str(ws_id), str(cv_id)), buf.getvalue())

    # The fixture's own preconditions, asserted rather than assumed. A run with
    # no pool is never claimable and a claim returning None is the ordinary
    # "nothing to do" answer, so a mis-seeded link would read as a defect in
    # the claim itself.
    async with get_db_session() as db:
        ws = await db.get(Workspace, ws_id)
        linked = [link.agent_pool_id for link in ws.agent_pool_links]
        assert linked == [pool_id], (
            f"the workspace's pool links are {linked}, not [{pool_id}] -- "
            "nothing it creates will be claimable"
        )
    return ws_id, pool_id, cv_id


async def _claim(pool_id: uuid.UUID) -> tuple[Run, str] | None:
    async with get_db_session() as db:
        claimed = await run_service.claim_next_run(db, uuid.uuid4(), pool_id, "spine-listener")
        if claimed is None:
            return None
        run, phase = claimed
        await db.commit()
        return run, phase


class TestTheRunWalksItsWholeSequence:
    """plan -> apply -> configure -> compare -> deploy, claim by claim."""

    async def test_a_three_capability_run_is_claimed_for_every_phase_in_order(self):
        ws_id, pool_id, cv_id = await _seed(plan_apply=True, configure=True, helm=True, tag="full")

        async with get_db_session() as db:
            ws = await db.get(Workspace, ws_id)
            run = await run_service.create_run(
                db,
                workspace=ws,
                configuration_version_id=cv_id,
                created_by="spine@test.com",
                configure_after_apply=True,
            )
            # `create_run` leaves a run `pending`; `queue_run` is what moves it to
            # `queued`, which is the status the FIRST phase is claimed out of.
            run = await run_service.queue_run(db, run)
            await db.commit()
            run_id = run.id
            # The run records the sequence it was created under, so a later
            # workspace edit cannot retroactively change which phases it runs.
            assert run.phase_sequence == ["plan", "apply", "configure", "compare", "deploy"]

        walked: list[str] = []

        # 1. plan, claimed out of `queued`.
        claimed = await _claim(pool_id)
        assert claimed is not None, "a queued run was not claimed for its plan"
        run, phase = claimed
        assert phase == "plan"
        walked.append(phase)

        async with get_db_session() as db:
            run = await db.get(Run, run_id)
            await run_service.complete_plan(db, run, has_changes=True)
            await db.commit()
            assert run.status == "planned"

        # 2. apply -- gated, so nothing is claimable until the gate clears.
        assert await _claim(pool_id) is None, (
            "a planned run was claimed before its gate was confirmed"
        )

        async with get_db_session() as db:
            run = await db.get(Run, run_id)
            await run_service.confirm_run(db, run)
            await db.commit()
            assert run.status == "confirmed"

        claimed = await _claim(pool_id)
        assert claimed is not None, "a confirmed run was not claimed for its apply"
        run, phase = claimed
        assert phase == "apply"
        walked.append(phase)

        # 3. configure, handed over from the apply rather than going terminal.
        async with get_db_session() as db:
            run = await db.get(Run, run_id)
            await run_service.complete_apply(db, run)
            await db.commit()
            assert run.status == "applying", (
                "a composite went terminal at its apply instead of handing over"
            )
            assert run.apply_finished_at is not None

        claimed = await _claim(pool_id)
        assert claimed is not None, "the configure was not claimed after the apply finished"
        run, phase = claimed
        assert phase == "configure"
        walked.append(phase)

        # 4. compare, handed over from the configure.
        async with get_db_session() as db:
            run = await db.get(Run, run_id)
            await run_service.complete_configure(db, run)
            await db.commit()
            assert run.status == "configuring", (
                "a Helm workspace went terminal at its configure instead of handing over"
            )
            assert run.configure_finished_at is not None

        claimed = await _claim(pool_id)
        assert claimed is not None, "the compare was not claimed after the configure finished"
        run, phase = claimed
        assert phase == "compare"
        walked.append(phase)

        # 5. deploy -- the SECOND gate. The compare's result is reviewed before
        #    anything reaches the cluster, which is the whole reason the pair is
        #    two phases rather than one.
        async with get_db_session() as db:
            run = await db.get(Run, run_id)
            await run_service.transition_run(db, run, "compared")
            await db.commit()

        assert await _claim(pool_id) is None, (
            "a compared run was claimed for its deploy before the second gate cleared"
        )

        async with get_db_session() as db:
            run = await db.get(Run, run_id)
            await run_service.transition_run(db, run, "deploy_confirmed")
            await db.commit()

        claimed = await _claim(pool_id)
        assert claimed is not None, "the deploy was not claimed after its gate cleared"
        run, phase = claimed
        assert phase == "deploy"
        walked.append(phase)

        assert walked == ["plan", "apply", "configure", "compare", "deploy"]

        # The terminal is still `applied`. There is no second success state, so
        # everything that reads "did this run succeed" keeps working unchanged.
        async with get_db_session() as db:
            run = await db.get(Run, run_id)
            await run_service.transition_run(db, run, "applied")
            await db.commit()
            assert run.status == "applied"

    async def test_a_helm_only_run_starts_at_its_compare(self):
        """No plan, no apply, no first gate -- the sequence begins at compare."""
        ws_id, pool_id, cv_id = await _seed(
            plan_apply=False, configure=False, helm=True, tag="helmonly"
        )

        async with get_db_session() as db:
            ws = await db.get(Workspace, ws_id)
            run = await run_service.create_run(
                db,
                workspace=ws,
                configuration_version_id=cv_id,
                created_by="spine@test.com",
            )
            # `create_run` leaves a run `pending`; `queue_run` is what moves it to
            # `queued`, which is the status the FIRST phase is claimed out of.
            run = await run_service.queue_run(db, run)
            await db.commit()
            assert run.phase_sequence == ["compare", "deploy"]

        claimed = await _claim(pool_id)
        assert claimed is not None, "a Helm-only run was never claimable"
        _, phase = claimed
        assert phase == "compare", "a Helm-only run was claimed for a phase it does not have"

    async def test_a_plan_apply_only_run_is_untouched_by_any_of_this(self):
        """The shape that every existing deployment has keeps its old spine."""
        ws_id, pool_id, cv_id = await _seed(
            plan_apply=True, configure=False, helm=False, tag="classic"
        )

        async with get_db_session() as db:
            ws = await db.get(Workspace, ws_id)
            run = await run_service.create_run(
                db,
                workspace=ws,
                configuration_version_id=cv_id,
                created_by="spine@test.com",
            )
            # `create_run` leaves a run `pending`; `queue_run` is what moves it to
            # `queued`, which is the status the FIRST phase is claimed out of.
            run = await run_service.queue_run(db, run)
            await db.commit()
            run_id = run.id
            assert run.phase_sequence == ["plan", "apply"]
            # The fixture's own precondition, asserted rather than assumed: a
            # run with no pool is never claimable, and a claim returning None
            # is indistinguishable from "nothing to do".
            assert run.pool_id is not None, (
                "the run was created with no pool, so no claim can ever match it"
            )

        claimed = await _claim(pool_id)
        assert claimed is not None
        assert claimed[1] == "plan"

        async with get_db_session() as db:
            run = await db.get(Run, run_id)
            await run_service.complete_plan(db, run, has_changes=True)
            await db.commit()
            await run_service.confirm_run(db, run)
            await db.commit()

        claimed = await _claim(pool_id)
        assert claimed is not None
        assert claimed[1] == "apply"

        async with get_db_session() as db:
            run = await db.get(Run, run_id)
            await run_service.complete_apply(db, run)
            await db.commit()
            # No configure and no compare, so the apply IS the end.
            assert run.status == "applied"
