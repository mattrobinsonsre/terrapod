"""The VCS identity link table as the migration (not `Base.metadata`) creates it."""

import asyncio
import json

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from tests.integration.test_migrated_schema_matches_models import (
    _alembic,
    _drop_database,
    _throwaway_database,
)

pytestmark = pytest.mark.integration

_REVISION = "15e17866da0d"
_BEFORE = "80499ff0ef90"

_INSERT = text(
    "INSERT INTO vcs_identity_links (id, provider, host, vcs_user_id, vcs_login, "
    "terrapod_email, identity_provider, identity_subject, pinned_roles, linked_via, linked_at) "
    "VALUES (gen_random_uuid(), :provider, :host, :uid, :login, :email, :idp, NULL, "
    "CAST(:pin AS JSONB), 'declared', now())"
)


def _row(**over):
    row = {
        "provider": "github",
        "host": "github.com",
        "uid": "1001",
        "login": "alice",
        "email": "alice@example.com",
        "idp": "okta",
        "pin": json.dumps(["developers"]),
    }
    row.update(over)
    return row


async def _insert(engine, **over) -> None:
    async with engine.begin() as conn:
        await conn.execute(_INSERT, _row(**over))


@pytest.fixture
async def migrated(app, monkeypatch):
    from alembic import command  # see _alembic for why this is not at module level

    url, base = await _throwaway_database(monkeypatch)
    engine = create_async_engine(url)
    try:
        await asyncio.to_thread(command.upgrade, _alembic(url), _REVISION)
        yield engine, url
    finally:
        await engine.dispose()
        await _drop_database(base, url)


async def test_one_vcs_account_can_be_linked_once(migrated):
    engine, _ = migrated
    await _insert(engine)
    with pytest.raises(IntegrityError, match="uq_vcs_identity"):
        await _insert(engine, email="mallory@example.com", login="alice-renamed")


async def test_the_same_id_on_another_host_or_provider_is_a_different_account(migrated):
    engine, _ = migrated
    await _insert(engine)
    await _insert(engine, host="github.example.com")
    await _insert(engine, provider="gitlab", host="gitlab.com")


async def test_a_link_always_names_its_identity_provider(migrated):
    engine, _ = migrated
    with pytest.raises(IntegrityError, match="identity_provider"):
        await _insert(engine, idp=None)


async def test_a_link_never_carries_an_empty_pin(migrated):
    engine, _ = migrated
    with pytest.raises(IntegrityError, match="ck_vcs_identity_links_pinned_roles"):
        await _insert(engine, pin="[]")
    with pytest.raises(IntegrityError, match="ck_vcs_identity_links_pinned_roles"):
        await _insert(engine, pin='{"a": 1}')


async def test_the_downgrade_drops_the_table_and_the_upgrade_recreates_it(migrated):
    from alembic import command

    engine, url = migrated
    await _insert(engine)
    await asyncio.to_thread(command.downgrade, _alembic(url), _BEFORE)
    async with engine.connect() as conn:
        exists = (await conn.execute(text("SELECT to_regclass('vcs_identity_links')"))).scalar()
    assert exists is None
    await asyncio.to_thread(command.upgrade, _alembic(url), _REVISION)
    await _insert(engine)
