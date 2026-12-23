"""The Pulumi service's secrets are byte-safe (#1573).

The CLI encrypts binary values as well as text. Sealing a value that was not
valid UTF-8 used to fail with a 500 `UnicodeEncodeError`, so every `pulumi up`
opened with failed `encrypt` calls and `change-secrets-provider default` broke.
Decrypt could not hand back bytes that were not text either.

These use the real encryption service, on and off, rather than a stand-in:
the failure was in the envelope layer, which a fake would not have reached.
"""

from __future__ import annotations

import base64
import json
import os
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from terrapod.crypto import envelope
from terrapod.crypto.service import EncryptionService

pytestmark = pytest.mark.asyncio

MOD = "terrapod.api.routers.pulumi_service"

VALUES = [
    pytest.param(b"hunter2", id="text"),
    pytest.param("pässwörd ✓".encode(), id="non-ascii-text"),
    pytest.param(b"\xff\xfe\x00\x80", id="invalid-utf8"),
    pytest.param(bytes(range(256)), id="every-byte"),
    pytest.param(os.urandom(64), id="random"),
    pytest.param(b"", id="empty"),
]

MODES = pytest.mark.parametrize("enabled", [True, False], ids=["encryption-on", "encryption-off"])


def _svc(*, enabled: bool) -> EncryptionService:
    svc = EncryptionService()
    if enabled:
        svc.enabled = True
        svc._deks = {1: envelope.new_dek()}
        svc._active_version = 1
    return svc


def _request(body: dict) -> MagicMock:
    request = MagicMock()
    request.headers = {}
    request.body = AsyncMock(return_value=json.dumps(body).encode())
    return request


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


#: The workspace a round-trip happens on. A secret is bound to its WORKSPACE
#: (its uuid, not the `org/project/stack` the CLI addresses it by), so seal and
#: open must be told the same one or every value fails its tag -- which is the
#: property these exercise rather than something to work around: minting a fresh
#: uuid per call made the suite assert that a value sealed on one workspace
#: cannot be opened on another, by accident, in every test at once.
WS_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
OTHER_WS_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")


def _format_one_sealed(raw: bytes, svc: EncryptionService) -> str:
    """A sealed value in the format every SHIPPED release produced.

    Format 1 bound nothing, so it cannot be produced by `seal_bytes` any more --
    which is the point. These values live in operators' own git repositories (a
    Pulumi `secure:` value is committed by design), so they must keep opening for
    ever and cannot be rewritten by us. Built here the way the released code
    built one, rather than by calling today's sealer, so the test exercises the
    real back-compatibility path instead of a re-spelling of the new one.

    With encryption at rest off there is no envelope at all and the payload is
    stored as it was -- also a shipped shape, and also one that must keep working.
    """
    from terrapod.services.pulumi_state_service import BYTES_PREFIX

    payload = base64.b64encode(raw).decode("ascii")
    if not svc.enabled:
        return BYTES_PREFIX + payload
    import os as _os

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    dek = svc._deks[1]
    n = _os.urandom(12)
    ct = AESGCM(dek).encrypt(n, payload.encode(), None)  # no AAD: that IS format 1
    e = lambda r: base64.urlsafe_b64encode(r).decode().rstrip("=")  # noqa: E731
    return f"{BYTES_PREFIX}tpenc:1:1:{e(n)}:{e(ct)}"


async def _call(fn, body: dict, svc: EncryptionService, *, ws_id: uuid.UUID = WS_ID) -> dict:
    with (
        patch("terrapod.crypto.service.get_encryption", return_value=svc),
        patch(f"{MOD}._authorized_stack", AsyncMock(return_value=MagicMock(id=ws_id))),
    ):
        return await fn(
            "default", "proj", "dev", _request(body), MagicMock(email="a@b.c"), AsyncMock()
        )


async def _seal(raw: bytes, svc: EncryptionService, *, ws_id: uuid.UUID = WS_ID) -> str:
    from terrapod.api.routers.pulumi_service import encrypt_secret

    return (await _call(encrypt_secret, {"plaintext": _b64(raw)}, svc, ws_id=ws_id))["ciphertext"]


@MODES
class TestAnyValueRoundTrips:
    @pytest.mark.parametrize("raw", VALUES)
    async def test_through_decrypt(self, enabled: bool, raw: bytes) -> None:
        from terrapod.api.routers.pulumi_service import decrypt_secret

        svc = _svc(enabled=enabled)
        ciphertext = await _seal(raw, svc)
        back = await _call(decrypt_secret, {"ciphertext": ciphertext}, svc)
        assert base64.b64decode(back["plaintext"]) == raw

    @pytest.mark.parametrize("raw", VALUES)
    async def test_through_batch_decrypt(self, enabled: bool, raw: bytes) -> None:
        from terrapod.api.routers.pulumi_service import batch_decrypt

        svc = _svc(enabled=enabled)
        ciphertext = await _seal(raw, svc)
        out = await _call(batch_decrypt, {"ciphertexts": [ciphertext]}, svc)
        assert base64.b64decode(out["plaintexts"][ciphertext]) == raw

    async def test_a_batch_of_mixed_values(self, enabled: bool) -> None:
        from terrapod.api.routers.pulumi_service import batch_decrypt

        svc = _svc(enabled=enabled)
        values = [b"text", b"\xff\x00", os.urandom(32)]
        ciphertexts = [await _seal(v, svc) for v in values]
        out = await _call(batch_decrypt, {"ciphertexts": ciphertexts}, svc)
        assert [base64.b64decode(out["plaintexts"][c]) for c in ciphertexts] == values

    async def test_the_envelope_only_ever_sees_ascii(self, enabled: bool) -> None:
        svc = _svc(enabled=enabled)
        seen: list[str] = []
        real = svc.encrypt
        svc.encrypt = lambda p, **kw: seen.append(p) or real(p, **kw)  # type: ignore[method-assign]
        await _seal(b"\xff\x00\x80", svc)
        assert seen
        assert all(s.isascii() for s in seen)


class TestEncryptionOnHidesTheValue:
    async def test_the_ciphertext_does_not_carry_the_value(self) -> None:
        raw = b"a-recognisable-secret-value"
        ciphertext = base64.b64decode(await _seal(raw, _svc(enabled=True)))
        assert raw not in ciphertext
        assert base64.b64encode(raw) not in ciphertext


@MODES
class TestValuesSealedBeforeThisStillOpen:
    """What these endpoints will and will not open, and why the line is there.

    A value carrying the `terrapod-bytes:v1:` marker is a Pulumi secret this
    deployment sealed, and it still opens even though it carries no stack
    binding -- otherwise every `secure:` value already committed to a
    `Pulumi.<stack>.yaml` would stop being readable.

    A BARE envelope does not open any more, and that is the sharper half of
    GHSA-579q-r46q-9v65. A bare `tpenc:` value is exactly what the ENCRYPTED
    DATABASE COLUMNS hold -- VCS tokens, variable values, the CA key -- because
    they share this deployment's envelope, so the endpoint opened one as
    happily as a stack secret. Encryption at rest exists for a leaked
    `pg_dump`; anyone holding one and any account at all could have every
    column opened for them by the API.

    The two populations are indistinguishable, so this costs the pre-#1573
    text-sealed form. Measured before taking it: the Pulumi router appears in
    NO 1.x release, and every tag that has it (`v2.0.0-alpha.1`, `v2.0.0`,
    `v2.0.1`) already seals through `seal_bytes`. So no released version ever
    produced a bare-form Pulumi secret and nothing an operator holds is lost.
    """

    @pytest.mark.parametrize("raw", [b"hunter2", "pässwörd ✓".encode(), b""])
    async def test_a_marked_legacy_value_still_opens_unbound(
        self, enabled: bool, raw: bytes
    ) -> None:
        """The legacy form that genuinely exists: marked, but carrying no binding."""
        from terrapod.api.routers.pulumi_service import batch_decrypt, decrypt_secret

        svc = _svc(enabled=enabled)
        legacy = base64.b64encode(_format_one_sealed(raw, svc).encode("ascii")).decode()

        back = await _call(decrypt_secret, {"ciphertext": legacy}, svc)
        assert base64.b64decode(back["plaintext"]) == raw
        batch = await _call(batch_decrypt, {"ciphertexts": [legacy]}, svc)
        assert base64.b64decode(batch["plaintexts"][legacy]) == raw

    async def test_a_bare_envelope_is_refused_because_a_db_column_looks_the_same(
        self, enabled: bool
    ) -> None:
        """A column value must not be openable through the stack surface."""
        from fastapi import HTTPException

        from terrapod.api.routers.pulumi_service import batch_decrypt, decrypt_secret

        svc = _svc(enabled=enabled)
        # Indistinguishable from what `EncryptedText` stores for a VCS token.
        from terrapod.crypto.columns import PURPOSE_COLUMN

        column = base64.b64encode(
            svc.encrypt("a-vcs-token", purpose=PURPOSE_COLUMN).encode()
        ).decode()

        for fn, body in (
            (decrypt_secret, {"ciphertext": column}),
            (batch_decrypt, {"ciphertexts": [column]}),
        ):
            with pytest.raises(HTTPException) as e:
                await _call(fn, body, svc)
            assert e.value.status_code == 403
            assert "not sealed as a Pulumi secret" in str(e.value.detail)


@MODES
class TestASecretIsBoundToItsStack:
    """GHSA-579q-r46q-9v65: `state:read` on the stack in the URL now governs
    the value in the BODY as well.

    Before this the workspace from that check was never used again, so any
    signed-in user able to create a Pulumi workspace of their own could open
    another stack's `secure:` value -- and those values are not secret in
    themselves, being committed to `Pulumi.<stack>.yaml` and present in the
    configuration archive any `config:read` holder can download.
    """

    @pytest.mark.parametrize("raw", [b"hunter2", b"", bytes(range(256))])
    async def test_a_value_opens_on_the_stack_it_was_sealed_for(
        self, enabled: bool, raw: bytes
    ) -> None:
        """The legitimate path, including a binary value (#1573)."""
        from terrapod.api.routers.pulumi_service import decrypt_secret

        svc = _svc(enabled=enabled)
        sealed = await _seal(raw, svc)
        back = await _call(decrypt_secret, {"ciphertext": sealed}, svc)
        assert base64.b64decode(back["plaintext"]) == raw

    async def test_another_stack_cannot_open_it(self, enabled: bool) -> None:
        """The attack: a stack of one's own as a key to everybody else's."""
        if not enabled:
            pytest.skip(
                "the binding lives in the envelope's GCM tag, so with encryption at "
                "rest off there is no tag and nothing to bind -- which is covered "
                "explicitly by TestWithEncryptionOffThereIsNothingToBind rather than "
                "left to a passing test that would be asserting the wrong thing"
            )
        from fastapi import HTTPException

        from terrapod.api.routers.pulumi_service import decrypt_secret

        svc = _svc(enabled=enabled)
        sealed = await _seal(b"alices-production-secret", svc)  # default/proj/dev

        with (
            patch("terrapod.crypto.service.get_encryption", return_value=svc),
            patch(f"{MOD}._authorized_stack", AsyncMock(return_value=MagicMock(id=OTHER_WS_ID))),
            pytest.raises(HTTPException) as e,
        ):
            # Authorized on THIS stack -- which is the point: the caller holds
            # `state:read` here legitimately, on a workspace of their own.
            await decrypt_secret(
                "default",
                "mallory",
                "dev",
                _request({"ciphertext": sealed}),
                MagicMock(email="mallory@b.c"),
                AsyncMock(),
            )
        assert e.value.status_code == 403
        assert "sealed for a different stack" in str(e.value.detail)

    async def test_the_batch_endpoint_refuses_the_whole_batch(self, enabled: bool) -> None:
        if not enabled:
            pytest.skip("no envelope, so no tag to bind -- see the encryption-off class")
        """A partial answer would be a working oracle that merely takes more calls."""
        from fastapi import HTTPException

        from terrapod.api.routers.pulumi_service import batch_decrypt

        svc = _svc(enabled=enabled)
        mine = await _seal(b"mine", svc)
        theirs = await _seal(b"theirs", svc)

        with (
            patch("terrapod.crypto.service.get_encryption", return_value=svc),
            patch(f"{MOD}._authorized_stack", AsyncMock(return_value=MagicMock(id=OTHER_WS_ID))),
            pytest.raises(HTTPException) as e,
        ):
            await batch_decrypt(
                "default",
                "mallory",
                "dev",
                _request({"ciphertexts": [mine, theirs]}),
                MagicMock(email="mallory@b.c"),
                AsyncMock(),
            )
        assert e.value.status_code == 403


@MODES
class TestTheBindingIsTheWorkspaceNotTheAddress:
    """What the binding is keyed on, which is the part easiest to get wrong.

    An earlier form of this fix bound to the `org/project/stack` string the CLI
    addresses a stack by. These pin why that was replaced by the workspace's
    uuid -- each point below would otherwise be a live defect rather than a
    style preference.
    """

    async def test_the_unvalidated_org_segment_cannot_change_the_binding(
        self, enabled: bool
    ) -> None:
        """`org` is not validated on these routes and `_find_stack` discards it.

        Only `create_stack` and `get_organization` check it; the secret routes
        resolve `project::stack` against the workspace name and throw the org
        away. Binding to the addressed triple would therefore have let a caller
        choose part of their own binding, and a value sealed through one
        spelling could not be opened through another -- a self-inflicted outage
        on a surface the CLI drives.
        """
        from terrapod.api.routers.pulumi_service import decrypt_secret, encrypt_secret

        svc = _svc(enabled=enabled)
        with (
            patch("terrapod.crypto.service.get_encryption", return_value=svc),
            patch(f"{MOD}._authorized_stack", AsyncMock(return_value=MagicMock(id=WS_ID))),
        ):
            sealed = (
                await encrypt_secret(
                    "whatever-org-they-typed",
                    "proj",
                    "dev",
                    _request({"plaintext": _b64(b"s3cr3t")}),
                    MagicMock(email="a@b.c"),
                    AsyncMock(),
                )
            )["ciphertext"]
            # A different org, the SAME workspace -- must still open.
            back = await decrypt_secret(
                "default",
                "proj",
                "dev",
                _request({"ciphertext": sealed}),
                MagicMock(email="a@b.c"),
                AsyncMock(),
            )
        assert base64.b64decode(back["plaintext"]) == b"s3cr3t"

    async def test_renaming_the_workspace_does_not_orphan_its_secrets(self, enabled: bool) -> None:
        """The id survives a rename; the `project::stack` name does not.

        Bound to the name, every `secure:` value on a renamed workspace would
        have become unopenable -- silently, and only at the next run.
        """
        from terrapod.api.routers.pulumi_service import decrypt_secret

        svc = _svc(enabled=enabled)
        sealed = await _seal(b"survives-a-rename", svc)  # addressed as proj/dev
        with (
            patch("terrapod.crypto.service.get_encryption", return_value=svc),
            patch(f"{MOD}._authorized_stack", AsyncMock(return_value=MagicMock(id=WS_ID))),
        ):
            back = await decrypt_secret(
                "default",
                "renamed",  # same workspace, new name
                "dev",
                _request({"ciphertext": sealed}),
                MagicMock(email="a@b.c"),
                AsyncMock(),
            )
        assert base64.b64decode(back["plaintext"]) == b"survives-a-rename"


class TestWithEncryptionOffThereIsNothingToBind:
    """Stated rather than silently untested: the binding needs an envelope.

    With encryption at rest disabled -- the default -- `encrypt` is a
    passthrough, so a sealed value carries no envelope, no tag and therefore no
    binding. That is not a gap in this fix: with no ciphertext anywhere there is
    nothing for anyone to present to any surface, and a Pulumi `secure:` value
    is plaintext in the operator's own repository, which `docs/pulumi.md` says
    in as many words. The protection this fix adds exists exactly where the
    thing it protects does.
    """

    async def test_a_value_is_not_bound_when_encryption_is_off(self) -> None:
        from terrapod.api.routers.pulumi_service import decrypt_secret

        svc = _svc(enabled=False)
        sealed = await _seal(b"not-really-protected", svc)
        assert "tpenc:" not in base64.b64decode(sealed).decode(), (
            "no envelope, so nothing is authenticated"
        )
        # Another workspace opens it, because there is no tag to fail.
        back = await _call(decrypt_secret, {"ciphertext": sealed}, svc, ws_id=OTHER_WS_ID)
        assert base64.b64decode(back["plaintext"]) == b"not-really-protected"

    async def test_turning_encryption_on_binds_the_same_value(self) -> None:
        """The transition, which must not need a re-seal to take effect."""
        from fastapi import HTTPException

        from terrapod.api.routers.pulumi_service import decrypt_secret

        svc = _svc(enabled=True)
        sealed = await _seal(b"now-protected", svc)
        assert "tpenc:2:" in base64.b64decode(sealed).decode()
        with pytest.raises(HTTPException) as e:
            await _call(decrypt_secret, {"ciphertext": sealed}, svc, ws_id=OTHER_WS_ID)
        assert e.value.status_code == 403


@MODES
class TestTheTolerantOpenerUnderstandsBoundValues:
    """`open_sealed`'s own `STACK_PREFIX` branch, which had ZERO coverage.

    It is production code -- `reveal_secrets` reaches it, and a CLI-encrypted
    bound value lands in a deployment through `stack import` or
    `change-secrets-provider` -- and no test executed it, so any mutation inside
    it survived, including returning the stack id in place of the secret.
    """

    @pytest.mark.parametrize("raw", [b"hunter2", b"", bytes(range(256))])
    async def test_it_returns_the_payload_and_not_the_binding(
        self, enabled: bool, raw: bytes
    ) -> None:
        from terrapod.services.pulumi_state_service import open_sealed, seal_bytes

        svc = _svc(enabled=enabled)
        sealed = seal_bytes(svc.encrypt, raw, WS_ID)
        got = open_sealed(svc.decrypt, sealed, WS_ID)
        assert got == raw, "the tolerant opener returned the binding instead of the secret"
