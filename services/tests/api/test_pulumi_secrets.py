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


async def _call(fn, body: dict, svc: EncryptionService) -> dict:
    with (
        patch("terrapod.crypto.service.get_encryption", return_value=svc),
        patch(f"{MOD}._authorized_stack", AsyncMock(return_value=MagicMock(id=uuid.uuid4()))),
    ):
        return await fn(
            "default", "proj", "dev", _request(body), MagicMock(email="a@b.c"), AsyncMock()
        )


async def _seal(raw: bytes, svc: EncryptionService) -> str:
    from terrapod.api.routers.pulumi_service import encrypt_secret

    return (await _call(encrypt_secret, {"plaintext": _b64(raw)}, svc))["ciphertext"]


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
        svc.encrypt = lambda p: seen.append(p) or real(p)  # type: ignore[method-assign]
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
        from terrapod.services.pulumi_state_service import seal_bytes

        svc = _svc(enabled=enabled)
        legacy = base64.b64encode(seal_bytes(svc.encrypt, raw).encode("ascii")).decode()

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
        column = base64.b64encode(svc.encrypt("a-vcs-token").encode()).decode()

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
        from fastapi import HTTPException

        from terrapod.api.routers.pulumi_service import decrypt_secret

        svc = _svc(enabled=enabled)
        sealed = await _seal(b"alices-production-secret", svc)  # default/proj/dev

        with (
            patch("terrapod.crypto.service.get_encryption", return_value=svc),
            patch(f"{MOD}._authorized_stack", AsyncMock(return_value=MagicMock(id=uuid.uuid4()))),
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
        """A partial answer would be a working oracle that merely takes more calls."""
        from fastapi import HTTPException

        from terrapod.api.routers.pulumi_service import batch_decrypt

        svc = _svc(enabled=enabled)
        mine = await _seal(b"mine", svc)
        theirs = await _seal(b"theirs", svc)

        with (
            patch("terrapod.crypto.service.get_encryption", return_value=svc),
            patch(f"{MOD}._authorized_stack", AsyncMock(return_value=MagicMock(id=uuid.uuid4()))),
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
class TestTheBindingIsAnEquality:
    """Three properties of the binding that nothing pinned, each separately.

    The review's mutations showed the cross-stack test passing under
    *containment* and *prefix* comparisons, and under carrying the stack id in
    CLEARTEXT outside the envelope -- which is the whole advisory reintroduced.
    The single negative fixture differed in the project component, so it could
    not distinguish any of them.
    """

    async def test_a_stack_whose_id_is_a_prefix_cannot_open_it(self, enabled: bool) -> None:
        """`default/proj/dev` must not open `default/proj/dev-2`, either way round.

        Pins EQUALITY rather than any looser comparison. Under a containment or
        startswith mutant a secret sealed for `prod` opens from `prod-dr`.
        """
        from fastapi import HTTPException

        from terrapod.api.routers.pulumi_service import decrypt_secret
        from terrapod.services.pulumi_state_service import seal_bytes_for_stack

        svc = _svc(enabled=enabled)
        # `_call` opens at default/proj/dev, so seal for a strict EXTENSION of it.
        sealed = seal_bytes_for_stack(svc.encrypt, b"prod-secret", "default/proj/dev-2")
        ct = base64.b64encode(sealed.encode("ascii")).decode()
        with pytest.raises(HTTPException) as e:
            await _call(decrypt_secret, {"ciphertext": ct}, svc)
        assert e.value.status_code == 403
        assert "sealed for a different stack" in str(e.value.detail)

    async def test_a_stack_whose_id_is_an_extension_cannot_open_it(self, enabled: bool) -> None:
        """And the other direction: sealed for a PREFIX of the opening stack."""
        from fastapi import HTTPException

        from terrapod.api.routers.pulumi_service import decrypt_secret
        from terrapod.services.pulumi_state_service import seal_bytes_for_stack

        svc = _svc(enabled=enabled)
        sealed = seal_bytes_for_stack(svc.encrypt, b"prod-secret", "default/proj/de")
        ct = base64.b64encode(sealed.encode("ascii")).decode()
        with pytest.raises(HTTPException) as e:
            await _call(decrypt_secret, {"ciphertext": ct}, svc)
        assert e.value.status_code == 403

    async def test_the_binding_is_sealed_with_the_payload_not_beside_it(
        self, enabled: bool
    ) -> None:
        """The integrity claim, which no test asserted.

        The docstring says the stack id is sealed WITH the payload so altering
        it breaks the GCM tag. A mutant carrying it in cleartext outside the
        envelope passed every test, because neither the round-trip nor the
        cross-stack case tampers. Asserted structurally: the stack id must NOT
        appear in the sealed string outside the envelope.

        With encryption at rest OFF the envelope is passthrough, so the id is
        genuinely readable -- which is why this asserts the id is inside the
        part the envelope owns rather than asserting it is unreadable.
        """
        from terrapod.services.pulumi_state_service import (
            STACK_PREFIX,
            seal_bytes_for_stack,
        )

        svc = _svc(enabled=enabled)
        sealed = seal_bytes_for_stack(svc.encrypt, b"x", "default/proj/dev")
        assert sealed.startswith(STACK_PREFIX)
        if enabled:
            # The property, and it is only meaningful with encryption on: with
            # it off the envelope is passthrough, so the id is legitimately
            # readable and asserting otherwise would be asserting nothing.
            assert "default/proj/dev" not in sealed, (
                "the stack id is carried OUTSIDE the envelope, so a holder can rewrite it"
            )
            # Tampering must not merely change the answer -- it must fail.
            body = sealed[len(STACK_PREFIX) :]
            flipped = body[:-2] + ("A" if body[-2] != "A" else "B") + body[-1]
            from terrapod.services.pulumi_state_service import open_sealed_for_stack

            with pytest.raises(Exception) as e:  # noqa: PT011 -- any refusal will do
                open_sealed_for_stack(svc.decrypt, STACK_PREFIX + flipped, "default/proj/dev")
            assert e.type is not AssertionError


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
        from terrapod.services.pulumi_state_service import open_sealed, seal_bytes_for_stack

        svc = _svc(enabled=enabled)
        sealed = seal_bytes_for_stack(svc.encrypt, raw, "default/proj/dev")
        got = open_sealed(svc.decrypt, sealed)
        assert got == raw, "the tolerant opener returned the binding instead of the secret"
