"""Unit tests for app-layer encryption at rest (#553): envelope + static KEK + service."""

import pytest
from cryptography.exceptions import InvalidTag

from terrapod.crypto import envelope
from terrapod.crypto.columns import PURPOSE_COLUMN
from terrapod.crypto.providers import StaticKEKProvider
from terrapod.crypto.service import PURPOSE_CANARY, EncryptionService

# ── Envelope (local AES-GCM data path) ────────────────────────────────────────


def test_envelope_round_trip():
    dek = envelope.new_dek()
    env = envelope.encrypt("s3cr3t-value", dek, 1, purpose=PURPOSE_COLUMN)
    assert envelope.is_encrypted(env)
    assert env.startswith("tpenc:2:1:")  # format 2 = purpose-bound
    assert envelope.parse_version(env) == 1
    assert envelope.decrypt(env, dek, purpose=PURPOSE_COLUMN) == "s3cr3t-value"


def test_is_encrypted_rejects_plaintext():
    assert not envelope.is_encrypted("just-a-plain-token")
    assert not envelope.is_encrypted("")


def test_decrypt_wrong_key_fails():
    dek = envelope.new_dek()
    env = envelope.encrypt("x", dek, 1, purpose=PURPOSE_COLUMN)
    with pytest.raises(InvalidTag):
        envelope.decrypt(
            env, envelope.new_dek(), purpose=PURPOSE_COLUMN
        )  # different DEK → GCM tag fail


def test_decrypt_tampered_ciphertext_fails():
    dek = envelope.new_dek()
    env = envelope.encrypt("x", dek, 1, purpose=PURPOSE_COLUMN)
    tampered = env[:-2] + ("AA" if not env.endswith("AA") else "BB")
    with pytest.raises(InvalidTag):
        envelope.decrypt(tampered, dek, purpose=PURPOSE_COLUMN)


def test_new_dek_is_32_bytes():
    assert len(envelope.new_dek()) == envelope.DEK_LEN == 32


# ── Static KEK provider ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_static_provider_wrap_unwrap():
    # `strict=False` because this is about the wrap mechanics, not strength: a typed
    # passphrase is refused by default from 2.0 (`require_strong_secrets`), and a
    # generated secret here would just be noise in a test that does not care.
    p = StaticKEKProvider("a-strong-master-passphrase", strict=False)
    dek = envelope.new_dek()
    wrapped = await p.wrap(dek)
    assert wrapped != dek.hex()  # opaque, not the raw key
    assert await p.unwrap(wrapped) == dek


@pytest.mark.asyncio
async def test_static_provider_wrong_master_cannot_unwrap():
    dek = envelope.new_dek()
    wrapped = await StaticKEKProvider("master-A", strict=False).wrap(dek)
    with pytest.raises(InvalidTag):
        await StaticKEKProvider("master-B", strict=False).unwrap(wrapped)


def test_static_provider_requires_key():
    with pytest.raises(ValueError):
        StaticKEKProvider("")


# ── EncryptionService (encrypt/decrypt + passthrough + canary semantics) ──────


def _enabled_service() -> EncryptionService:
    svc = EncryptionService()
    svc.enabled = True
    dek = envelope.new_dek()
    svc._deks = {1: dek}
    svc._active_version = 1
    return svc


def test_service_disabled_is_passthrough():
    svc = EncryptionService()  # disabled by default
    assert svc.encrypt("plain", purpose=PURPOSE_COLUMN) == "plain"
    assert svc.decrypt("plain", purpose=PURPOSE_COLUMN) == "plain"


def test_service_enabled_round_trip():
    svc = _enabled_service()
    enc = svc.encrypt("token-123", purpose=PURPOSE_COLUMN)
    assert envelope.is_encrypted(enc)
    assert svc.decrypt(enc, purpose=PURPOSE_COLUMN) == "token-123"


def test_service_decrypts_legacy_plaintext_passthrough():
    # An enabled service must still read un-prefixed legacy rows unchanged.
    svc = _enabled_service()
    assert svc.decrypt("legacy-plaintext", purpose=PURPOSE_COLUMN) == "legacy-plaintext"


def test_service_decrypt_unknown_version_fails_loud():
    svc = _enabled_service()
    # Envelope says version 9, which isn't in the cache → must raise, never
    # return ciphertext as if it were plaintext.
    foreign = envelope.encrypt("x", envelope.new_dek(), 9, purpose=PURPOSE_COLUMN)
    with pytest.raises(RuntimeError):
        svc.decrypt(foreign, purpose=PURPOSE_COLUMN)


def test_service_disabled_can_still_decrypt_loaded_versions():
    # Disabled-but-keys-loaded (mid disable migration): encrypt passthrough,
    # but marked values still decrypt.
    svc = _enabled_service()
    enc = svc.encrypt("v", purpose=PURPOSE_COLUMN)
    svc.enabled = False
    assert svc.encrypt("new", purpose=PURPOSE_COLUMN) == "new"  # no longer encrypts
    assert svc.decrypt(enc, purpose=PURPOSE_COLUMN) == "v"  # still reads old ciphertext


# ── Durability safety net (#553 Phase 2) ──────────────────────────────────────


def test_status_reports_decryptable():
    svc = _enabled_service()
    svc._provider_id = "static"
    st = svc.status()
    assert st["enabled"] is True
    assert st["provider"] == "static"
    assert st["active_version"] == 1
    assert st["dek_versions"] == [1]
    assert st["decryptable"] is True


def test_status_disabled_is_decryptable():
    svc = EncryptionService()  # disabled
    st = svc.status()
    assert st["enabled"] is False
    assert st["decryptable"] is True  # nothing encrypted → nothing at risk


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _FakeDB:
    """Minimal AsyncSession stand-in for init/verify_live tests."""

    def __init__(self, rows):
        self._rows = rows
        self.added = []

    async def execute(self, _stmt):
        return _FakeResult(list(self._rows))

    def add(self, obj):
        self.added.append(obj)
        self._rows.append(obj)

    async def commit(self):
        pass


class _GoodProvider:
    id = "static"

    def __init__(self):
        self._dek = envelope.new_dek()

    async def wrap(self, dek):
        self._dek = dek
        return "wrapped"

    async def unwrap(self, wrapped):
        return self._dek


class _BrokenUnwrapProvider:
    """Wraps fine but unwrap returns the WRONG key — the dangerous case."""

    id = "static"

    async def wrap(self, dek):
        return "wrapped"

    async def unwrap(self, wrapped):
        return envelope.new_dek()  # never equals the wrapped DEK


@pytest.mark.asyncio
async def test_enable_aborts_if_provider_cannot_unwrap(monkeypatch):
    """Death-by-encryption guard: enabling must abort (and write nothing) when
    the provider can't round-trip — never encrypt under an unusable key."""
    from terrapod.crypto import service as svc_mod

    monkeypatch.setattr(svc_mod.settings.encryption, "enabled", True)
    monkeypatch.setattr(svc_mod, "build_provider", lambda: _BrokenUnwrapProvider())
    db = _FakeDB(rows=[])
    with pytest.raises(RuntimeError, match="round-trip"):
        await svc_mod.init_encryption(db)
    assert db.added == []  # no DEK row was ever persisted


@pytest.mark.asyncio
async def test_enable_succeeds_with_good_provider(monkeypatch):
    from terrapod.crypto import service as svc_mod

    monkeypatch.setattr(svc_mod.settings.encryption, "enabled", True)
    monkeypatch.setattr(svc_mod, "build_provider", lambda: _GoodProvider())
    db = _FakeDB(rows=[])
    await svc_mod.init_encryption(db)
    svc = svc_mod.get_encryption()
    assert svc.enabled is True
    assert svc.status()["decryptable"] is True
    svc_mod.reset_encryption_for_tests()


@pytest.mark.asyncio
async def test_verify_live_ok_and_failure(monkeypatch):
    from terrapod.crypto import service as svc_mod
    from terrapod.db.models import CryptoKey

    good = _GoodProvider()
    dek = envelope.new_dek()
    good._dek = dek
    canary = envelope.encrypt(svc_mod._CANARY, dek, 1, purpose=PURPOSE_CANARY)
    row = CryptoKey(version=1, wrapped_dek="wrapped", provider="static", canary=canary, active=True)

    monkeypatch.setattr(svc_mod, "build_provider", lambda: good)
    res = await svc_mod.verify_live(_FakeDB(rows=[row]))
    assert res["ok"] is True
    assert res["checked_versions"] == [1]

    # A provider that returns the wrong key → canary won't decrypt → not ok.
    monkeypatch.setattr(svc_mod, "build_provider", lambda: _BrokenUnwrapProvider())
    res2 = await svc_mod.verify_live(_FakeDB(rows=[row]))
    assert res2["ok"] is False
    assert res2["failures"]


# ── Breadth: which columns are encrypted at rest (#553 Phase 3) ────────────────


def test_phase1_secret_columns_use_encrypted_text():
    """Hard invariant: the Phase-1 DB secret columns are EncryptedText, so they
    are app-encrypted when encryption is enabled. Guards against a future change
    silently dropping encryption from a secret column."""
    from terrapod.crypto.types import EncryptedText
    from terrapod.db.models import (
        CertificateAuthorityModel,
        NotificationConfiguration,
        Variable,
        VariableSetVariable,
        VCSConnection,
    )

    encrypted = [
        (CertificateAuthorityModel, "ca_key_pem"),
        (Variable, "value"),
        (VariableSetVariable, "value"),
        (VCSConnection, "token"),
        (VCSConnection, "webhook_secret"),
        (NotificationConfiguration, "token"),
    ]
    for model, col in encrypted:
        coltype = model.__table__.c[col].type
        assert isinstance(coltype, EncryptedText), f"{model.__name__}.{col} must be EncryptedText"


# ── Rotation (#553 Phase 4) ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_rotate_dek_mints_new_active_retains_old(monkeypatch):
    from terrapod.crypto import service as svc_mod
    from terrapod.db.models import CryptoKey

    # Start enabled with an active v1 service + one existing DEK row.
    svc = _enabled_service()
    svc.enabled = True
    svc_mod._service = svc
    good = _GoodProvider()
    monkeypatch.setattr(svc_mod, "build_provider", lambda: good)
    existing = CryptoKey(version=1, wrapped_dek="w", provider="static", canary="", active=True)
    db = _FakeDB(rows=[existing])

    new_version = await svc_mod.rotate_dek(db)
    assert new_version == 2
    assert svc._active_version == 2
    assert 1 in svc._deks and 2 in svc._deks  # old version retained for reads
    assert existing.active is False  # prior key deactivated
    svc_mod.reset_encryption_for_tests()


@pytest.mark.asyncio
async def test_rotate_dek_refused_when_disabled(monkeypatch):
    from terrapod.crypto import service as svc_mod

    svc_mod.reset_encryption_for_tests()  # disabled passthrough
    with pytest.raises(RuntimeError, match="not enabled"):
        await svc_mod.rotate_dek(_FakeDB(rows=[]))


# ── Multi-replica DEK propagation: refresh_keys (#553 audit) ───────────────────


@pytest.mark.asyncio
async def test_refresh_keys_picks_up_dek_rotated_on_another_replica(monkeypatch):
    """A DEK minted by rotate_dek on replica A must become usable on replica B
    after refresh_keys — without a restart. Otherwise B 500s on v2-written data."""
    from terrapod.crypto import service as svc_mod
    from terrapod.db.models import CryptoKey

    monkeypatch.setattr(svc_mod.settings.encryption, "enabled", True)
    # This replica only knows v1.
    svc = _enabled_service()
    dek = svc._deks[1]
    svc_mod._service = svc

    # Another replica rotated to v2 (active); the provider unwraps both to `dek`.
    good = _GoodProvider()
    good._dek = dek
    monkeypatch.setattr(svc_mod, "build_provider", lambda: good)
    rows = [
        CryptoKey(version=1, wrapped_dek="w1", provider="static", canary="", active=False),
        CryptoKey(
            version=2,
            wrapped_dek="w2",
            provider="static",
            canary=envelope.encrypt(svc_mod._CANARY, dek, 2, purpose=PURPOSE_CANARY),
            active=True,
        ),
    ]
    await svc_mod.refresh_keys(_FakeDB(rows=rows))

    refreshed = svc_mod.get_encryption()
    assert refreshed._active_version == 2
    assert {1, 2}.issubset(refreshed._deks)
    svc_mod.reset_encryption_for_tests()


@pytest.mark.asyncio
async def test_refresh_keys_noop_makes_no_kek_calls_when_nothing_new(monkeypatch):
    """Steady state: nothing changed → fast path returns before build_provider,
    so we don't hammer the KEM/KMS every interval."""
    from terrapod.crypto import service as svc_mod
    from terrapod.db.models import CryptoKey

    monkeypatch.setattr(svc_mod.settings.encryption, "enabled", True)
    svc = _enabled_service()  # has v1, active v1
    svc_mod._service = svc

    def _boom():
        raise AssertionError("build_provider must not be called on the no-op fast path")

    monkeypatch.setattr(svc_mod, "build_provider", _boom)
    rows = [CryptoKey(version=1, wrapped_dek="w", provider="static", canary="", active=True)]
    await svc_mod.refresh_keys(_FakeDB(rows=rows))  # must not raise
    svc_mod.reset_encryption_for_tests()


@pytest.mark.asyncio
async def test_refresh_keys_keeps_cache_on_provider_error(monkeypatch):
    """A blipped refresh must NOT tear down a working cache."""
    from terrapod.crypto import service as svc_mod
    from terrapod.db.models import CryptoKey

    monkeypatch.setattr(svc_mod.settings.encryption, "enabled", True)
    svc = _enabled_service()
    svc_mod._service = svc
    monkeypatch.setattr(svc_mod, "build_provider", lambda: _BrokenUnwrapProvider())
    # A new v2 row exists, so the fast path won't short-circuit; the broken
    # provider then fails the rebuild — but the existing cache must survive.
    rows = [
        CryptoKey(version=1, wrapped_dek="w1", provider="static", canary="", active=False),
        CryptoKey(version=2, wrapped_dek="w2", provider="static", canary="x", active=True),
    ]
    await svc_mod.refresh_keys(_FakeDB(rows=rows))
    assert svc_mod.get_encryption() is svc  # unchanged
    assert 1 in svc_mod.get_encryption()._deks
    svc_mod.reset_encryption_for_tests()


# ── Boot safety: disabled-but-keys-exist with an unusable KEK (#553 audit) ─────


@pytest.mark.asyncio
async def test_init_degraded_when_disabled_with_rows_and_broken_kek(monkeypatch):
    """Turning encryption off AND removing the KEK before the decrypt migration
    must NOT boot a clean passthrough that silently 500s on every encrypted read —
    it must surface decryptable:false so monitoring/the doctor catch it."""
    from terrapod.crypto import service as svc_mod
    from terrapod.db.models import CryptoKey

    monkeypatch.setattr(svc_mod.settings.encryption, "enabled", False)

    def _boom():
        raise RuntimeError("KEK unreachable")

    monkeypatch.setattr(svc_mod, "build_provider", _boom)
    rows = [CryptoKey(version=1, wrapped_dek="w", provider="static", canary="c", active=True)]
    await svc_mod.init_encryption(_FakeDB(rows=rows))  # must NOT raise (disabled)

    st = svc_mod.get_encryption().status()
    assert st["enabled"] is False
    assert st["decryptable"] is False  # the durability alarm fires
    svc_mod.reset_encryption_for_tests()


@pytest.mark.asyncio
async def test_init_active_row_empty_canary_is_not_decryptable(monkeypatch):
    """An active DEK row with no canary can't prove decryptability — status must
    not claim decryptable:true on an unverified key."""
    from terrapod.crypto import service as svc_mod
    from terrapod.db.models import CryptoKey

    monkeypatch.setattr(svc_mod.settings.encryption, "enabled", True)
    good = _GoodProvider()
    monkeypatch.setattr(svc_mod, "build_provider", lambda: good)
    rows = [CryptoKey(version=1, wrapped_dek="w", provider="static", canary="", active=True)]
    await svc_mod.init_encryption(_FakeDB(rows=rows))
    assert svc_mod.get_encryption().status()["decryptable"] is False
    svc_mod.reset_encryption_for_tests()


# ── Migration per-row planner (#553 Phase 4) ──────────────────────────────────


def test_plan_row_encrypt_and_decrypt_paths():
    from terrapod.cli.encryption_migrate import _plan_row

    svc = _enabled_service()  # active version 1
    active = svc._active_version

    # encrypt: legacy plaintext → gets encrypted to active version
    new, pt = _plan_row("legacy-plain", "encrypt", active, svc)
    assert pt == "legacy-plain" and envelope.is_encrypted(new)
    assert envelope.parse_version(new) == active

    # encrypt: already at active version → skip
    at_active = svc.encrypt("x", purpose=PURPOSE_COLUMN)
    assert _plan_row(at_active, "encrypt", active, svc) == (None, None)

    # encrypt: an older DEK version still in the cache → re-keyed to active
    dek0 = envelope.new_dek()
    svc._deks[0] = dek0
    older = envelope.encrypt("z", dek0, 0, purpose=PURPOSE_COLUMN)
    new2, pt2 = _plan_row(older, "encrypt", active, svc)
    assert pt2 == "z" and envelope.parse_version(new2) == active

    # decrypt: envelope → plaintext
    enc = svc.encrypt("secret", purpose=PURPOSE_COLUMN)
    new3, pt3 = _plan_row(enc, "decrypt", active, svc)
    assert new3 == "secret" and pt3 == "secret"

    # decrypt: already plaintext → skip
    assert _plan_row("plain", "decrypt", active, svc) == (None, None)


# ── State-file binary blob envelope (#635) ────────────────────────────────────


def test_blob_round_trip():
    dek = envelope.new_dek()
    blob = envelope.encrypt_blob(b'{"version":4,"serial":1}', dek, 3)
    assert envelope.is_encrypted_blob(blob)
    assert blob.startswith(b"TPENC1")
    assert envelope.parse_blob_version(blob) == 3
    assert envelope.decrypt_blob(blob, dek) == b'{"version":4,"serial":1}'


def test_is_encrypted_blob_rejects_plaintext_state():
    # Real tfstate is JSON — starts with '{' / whitespace, never the magic.
    assert not envelope.is_encrypted_blob(b'{"version": 4}')
    assert not envelope.is_encrypted_blob(b"")
    assert not envelope.is_encrypted_blob(b"  \n{")


def test_blob_decrypt_wrong_key_fails():
    dek = envelope.new_dek()
    blob = envelope.encrypt_blob(b"secret-state", dek, 1)
    with pytest.raises(InvalidTag):
        envelope.decrypt_blob(blob, envelope.new_dek())


def test_blob_decrypt_tampered_fails():
    dek = envelope.new_dek()
    blob = bytearray(envelope.encrypt_blob(b"secret-state", dek, 1))
    blob[-1] ^= 0x01  # flip a ciphertext bit
    with pytest.raises(InvalidTag):
        envelope.decrypt_blob(bytes(blob), dek)


def test_blob_empty_state_round_trips():
    dek = envelope.new_dek()
    blob = envelope.encrypt_blob(b"", dek, 1)
    assert envelope.is_encrypted_blob(blob)
    assert envelope.decrypt_blob(blob, dek) == b""


# ── EncryptionService state path (#635) ───────────────────────────────────────


def test_service_state_disabled_is_passthrough():
    svc = EncryptionService()  # disabled
    assert svc.state_encryption_active is False
    assert svc.encrypt_state(b"plain-state") == b"plain-state"
    assert svc.decrypt_state(b"plain-state") == b"plain-state"


def test_service_state_round_trip_when_enabled():
    svc = _enabled_service()
    assert svc.state_encryption_active is True
    enc = svc.encrypt_state(b'{"serial": 7}')
    assert envelope.is_encrypted_blob(enc)
    assert svc.decrypt_state(enc) == b'{"serial": 7}'


def test_service_decrypt_state_legacy_plaintext_passthrough():
    # An enabled service must still read pre-encryption (plaintext) state blobs.
    svc = _enabled_service()
    assert svc.decrypt_state(b'{"legacy": true}') == b'{"legacy": true}'


def test_service_decrypt_state_unknown_version_fails_loud():
    svc = _enabled_service()
    foreign = envelope.encrypt_blob(b"x", envelope.new_dek(), 9)  # version not in cache
    with pytest.raises(RuntimeError):
        svc.decrypt_state(foreign)


def test_service_disabled_can_still_decrypt_loaded_state():
    # Mid-disable migration: encrypt passthrough, but loaded blobs still decrypt.
    svc = _enabled_service()
    enc = svc.encrypt_state(b"s")
    svc.enabled = False
    assert svc.state_encryption_active is False
    assert svc.encrypt_state(b"new") == b"new"  # no longer encrypts
    assert svc.decrypt_state(enc) == b"s"  # still reads old ciphertext


# ── Async state helpers (crypto/state.py, #635) ───────────────────────────────


@pytest.mark.asyncio
async def test_state_async_helpers_round_trip(monkeypatch):
    from terrapod.crypto import service as svc_mod
    from terrapod.crypto import state as state_mod

    svc = _enabled_service()
    svc_mod._service = svc
    assert state_mod.state_encryption_active() is True
    enc = await state_mod.encrypt_state_bytes(b'{"k":"v"}')
    assert enc.startswith(b"TPENC1")
    assert await state_mod.decrypt_state_bytes(enc) == b'{"k":"v"}'
    svc_mod.reset_encryption_for_tests()


@pytest.mark.asyncio
async def test_state_async_helpers_passthrough_when_disabled(monkeypatch):
    from terrapod.crypto import service as svc_mod
    from terrapod.crypto import state as state_mod

    svc_mod.reset_encryption_for_tests()  # disabled passthrough singleton
    assert state_mod.state_encryption_active() is False
    assert await state_mod.encrypt_state_bytes(b"plain") == b"plain"
    assert await state_mod.decrypt_state_bytes(b"plain") == b"plain"


def test_every_state_io_call_site_routes_through_crypto_helpers():
    """Death-by-encryption tripwire: every call that reads or writes the CONTENT
    of a state object must apply the state-crypto helper TO THAT CALL'S OWN
    BYTES, or state is stored in plaintext or handed to the parser as ciphertext.

    Three things here are deliberate, because the first version had none of them
    and was blind in every one of these directions (#2715).

    The SUBJECT IS DERIVED. The first version listed three router filenames;
    twelve modules reference a state key, and `api/routers/pulumi_service.py` --
    which reads state content -- was not among the three, so deleting its
    `decrypt_state_bytes` kept the gate green. A new module is in scope the day
    it lands.

    It is PER CALL SITE AND STRUCTURAL, not a mention. Asking whether the
    helper's name appears in the module passes when one of four encrypt sites
    loses it; asking whether it appears in the FUNCTION passes when one of two
    does, which is the same defect one scope down and is what the second attempt
    at this gate did. So for a put, the value argument must BE the helper's
    result; for a get, the result must reach the helper.

    A STREAMED PUT UNDER `state_encryption_active() == False` is plaintext on
    purpose -- a stream cannot be wrapped in a bytes helper, and when encryption
    is off there is nothing to apply. That arm is recognised by its position in
    the `if` rather than by the file's name, so the two legitimate sites need no
    exemption entry and a third would be covered automatically.
    """
    import ast
    import pathlib

    import terrapod

    root = pathlib.Path(terrapod.__path__[0])
    builders = {"state_key", "pulumi_checkpoint_key"}
    ENC, DEC = "encrypt_state_bytes", "decrypt_state_bytes"
    WRITES, READS = ("put", "put_stream"), ("get", "get_stream")

    def bare(node):
        """The expression under an `await`, if there is one."""
        return node.value if isinstance(node, ast.Await) else node

    def is_key(node):
        node = bare(node)
        return (
            isinstance(node, ast.Call)
            and isinstance(node.func, (ast.Name, ast.Attribute))
            and (getattr(node.func, "id", None) or getattr(node.func, "attr", None)) in builders
        )

    def is_helper(node, helper):
        node = bare(node)
        return isinstance(node, ast.Call) and getattr(node.func, "id", None) == helper

    problems, sites, modules, plaintext_arms = [], 0, set(), 0
    for path in sorted(root.rglob("*.py")):
        src = path.read_text()
        if path.name == "keys.py" or not any(f"{b}(" in src for b in builders):
            continue
        modules.add(str(path.relative_to(root)))
        tree = ast.parse(src)

        # Calls sitting in the `else` of an `if state_encryption_active()`, i.e.
        # the arm that runs only when there is nothing to encrypt.
        unencrypted_ok = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.If):
                continue
            test = ast.dump(node.test)
            if "state_encryption_active" not in test:
                continue
            arm = node.orelse if "UnaryOp" not in test else node.body
            for stmt in arm:
                for c in ast.walk(stmt):
                    if isinstance(c, ast.Call):
                        unencrypted_ok.add(id(c))

        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            key_names = {
                t.id
                for n in ast.walk(fn)
                if isinstance(n, ast.Assign)
                for t in n.targets
                if isinstance(t, ast.Name) and is_key(n.value)
            }
            enc_names = {
                t.id
                for n in ast.walk(fn)
                if isinstance(n, ast.Assign)
                for t in n.targets
                if isinstance(t, ast.Name) and is_helper(n.value, ENC)
            }
            decrypted = {
                a.id
                for c in ast.walk(fn)
                if is_helper(c, DEC)
                for a in bare(c).args
                if isinstance(a, ast.Name)
            }
            assigned_to = {
                id(bare(n.value)): n.targets[0].id
                for n in ast.walk(fn)
                if isinstance(n, ast.Assign)
                and len(n.targets) == 1
                and isinstance(n.targets[0], ast.Name)
            }
            wrapped_by_dec = {
                id(bare(a)) for c in ast.walk(fn) if is_helper(c, DEC) for a in bare(c).args
            }

            for call in ast.walk(fn):
                if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)):
                    continue
                verb = call.func.attr
                if verb not in WRITES + READS or not call.args:
                    continue
                first = call.args[0]
                if not (is_key(first) or (isinstance(first, ast.Name) and first.id in key_names)):
                    continue
                sites += 1
                where = f"{path.relative_to(root)}:{call.lineno} {fn.name}().{verb}"

                if verb in WRITES:
                    if id(call) in unencrypted_ok:
                        plaintext_arms += 1
                        continue
                    value = call.args[1] if len(call.args) > 1 else None
                    ok = value is not None and (
                        is_helper(value, ENC)
                        or (isinstance(value, ast.Name) and value.id in enc_names)
                    )
                    if not ok:
                        problems.append(f"{where} — value is not {ENC}(...)")
                else:
                    target = assigned_to.get(id(call))
                    ok = (target in decrypted) or (id(call) in wrapped_by_dec)
                    if not ok:
                        problems.append(f"{where} — result never reaches {DEC}(...)")

    assert not problems, (
        "state content reaching storage without its crypto helper (#635, #2715):\n  "
        + "\n  ".join(problems)
    )
    # The other direction. These are equalities against what the tree holds, not
    # floors, so the set GROWING is visible too -- which is the half a `>=`
    # cannot see and the reason this gate was rewritten at all.
    assert sites == 22, f"expected 22 state content I/O sites, found {sites}"
    assert len(modules) == 12, f"expected 12 modules touching a state key, found {len(modules)}"
    assert plaintext_arms == 2, (
        f"expected 2 streamed puts on the encryption-off arm, found {plaintext_arms}"
    )


class TestFormatOneIsReadForEver:
    """Back compatibility, which is the whole constraint on this change.

    Format 1 bound nothing. Values in that format sit in operators' own git
    repositories -- a Pulumi `secure:` config value is committed by design -- so
    we cannot rewrite them and must read them for ever. These pin that, and pin
    that a format we do not know is refused loudly rather than guessed at.
    """

    @staticmethod
    def _format_one(plaintext: str, dek: bytes) -> str:
        """A format-1 envelope, built the way the shipped releases built one."""
        import base64 as _b64
        import os

        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        n = os.urandom(12)
        ct = AESGCM(dek).encrypt(n, plaintext.encode(), None)  # no AAD: that IS format 1
        e = lambda r: _b64.urlsafe_b64encode(r).decode().rstrip("=")  # noqa: E731
        return f"tpenc:1:1:{e(n)}:{e(ct)}"

    def test_a_format_one_value_still_opens_under_any_purpose(self) -> None:
        dek = envelope.new_dek()
        old = self._format_one("s3cr3t-from-2.0.1", dek)
        # Unbound by construction, so the purpose is not consulted -- which is
        # exactly why a shipped value keeps working whatever seals it now.
        assert envelope.decrypt(old, dek, purpose=PURPOSE_COLUMN) == "s3cr3t-from-2.0.1"
        assert envelope.decrypt(old, dek, purpose="pulumi:anything") == "s3cr3t-from-2.0.1"

    def test_a_format_two_value_is_refused_under_the_wrong_purpose(self) -> None:
        from cryptography.exceptions import InvalidTag

        dek = envelope.new_dek()
        bound = envelope.encrypt("x", dek, 1, purpose="pulumi:ws-1")
        with pytest.raises(InvalidTag):
            envelope.decrypt(bound, dek, purpose="pulumi:ws-2")

    def test_an_unknown_format_is_refused_loudly(self) -> None:
        """A replica meeting a format newer than itself must say so.

        Never hand back ciphertext as if it were plaintext -- the service's own
        stated contract, and the reason the version field is a dispatch point
        rather than decoration.
        """
        dek = envelope.new_dek()
        future = envelope.encrypt("x", dek, 1, purpose="p").replace("tpenc:2:", "tpenc:9:", 1)
        with pytest.raises(ValueError, match="unsupported envelope format version"):
            envelope.decrypt(future, dek, purpose="p")

    def test_the_format_version_is_readable_without_decrypting(self) -> None:
        """Reading the version must not require the key.

        A surface that accepts an unbound legacy value has to refuse a bound one
        WITHOUT attempting a decryption, because the attempt is itself the
        oracle that binding exists to close.
        """
        dek = envelope.new_dek()
        assert envelope.parse_format_version(envelope.encrypt("x", dek, 1, purpose="p")) == "2"
        assert envelope.parse_format_version(self._format_one("x", dek)) == "1"


class TestTheMigrationAdvancesTheFormat:
    """`encryption_migrate encrypt` is what completes the format advance.

    The skip test used to be the DEK version alone, so on a deployment whose DEK
    has not rotated -- the common case -- every row would be skipped for ever and
    none would ever become purpose-bound. Advancing them is what closes the
    residual in GHSA-579q-r46q-9v65 for values written before the binding
    existed, so this is the one property that decides whether the fix completes.
    """

    @staticmethod
    def _svc_with_dek():
        from terrapod.crypto.service import EncryptionService

        svc = EncryptionService()
        svc.enabled = True
        svc._deks = {1: envelope.new_dek()}
        svc._active_version = 1
        return svc

    def test_a_format_one_row_at_the_active_dek_is_REWRITTEN_not_skipped(self) -> None:
        from terrapod.cli.encryption_migrate import _plan_row

        svc = self._svc_with_dek()
        old = TestFormatOneIsReadForEver._format_one("a-vcs-token", svc._deks[1])
        assert envelope.parse_version(old) == 1, "same DEK, so only the FORMAT differs"

        new_value, plaintext = _plan_row(old, "encrypt", 1, svc)

        assert new_value is not None, "a format-1 row was skipped and can never advance"
        assert envelope.parse_format_version(new_value) == envelope.FORMAT_VERSION
        assert plaintext == "a-vcs-token"
        assert svc.decrypt(new_value, purpose=PURPOSE_COLUMN) == "a-vcs-token"

    def test_a_row_already_at_the_current_format_is_skipped(self) -> None:
        """The other direction: the run must stay idempotent and resumable."""
        from terrapod.cli.encryption_migrate import _plan_row

        svc = self._svc_with_dek()
        current = svc.encrypt("a-vcs-token", purpose=PURPOSE_COLUMN)
        assert _plan_row(current, "encrypt", 1, svc) == (None, None)
