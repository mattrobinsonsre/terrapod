"""`encryption.state_enabled` splits state blobs from the columns (#2832).

State blobs are the one encrypted class that is not a database column, and the
expensive one: encrypting them means the API buffers a multi-MB blob and runs
AES-GCM over it instead of streaming it to the object store, on the write and on
the read. A deployment whose object store already encrypts at rest may want the
columns enveloped and the blobs left to the store -- which was not expressible,
because one flag governed both.

The property that makes the switch safe to turn OFF is that decryption never
consults it: a blob already written as ciphertext stays readable, so turning it
off is a migration rather than a cliff.
"""

import pytest
from structlog.testing import capture_logs

from terrapod.config import settings
from terrapod.crypto import envelope
from terrapod.crypto import service as svc_mod
from terrapod.crypto.columns import PURPOSE_COLUMN
from terrapod.crypto.service import EncryptionService, warn_about_encryption_posture


def _enabled_service() -> EncryptionService:
    """An enabled service with one loaded DEK (mirrors test_crypto.py)."""
    svc = EncryptionService()
    svc.enabled = True
    svc._deks = {1: envelope.new_dek()}
    svc._active_version = 1
    return svc


@pytest.fixture(autouse=True)
def _restore_singleton():
    """Nothing here may leak into another test's view of the service."""
    yield
    svc_mod.reset_encryption_for_tests()


class TestTheStateSwitch:
    """`None` follows `enabled`; `False` turns state writes off on their own."""

    def test_none_follows_enabled_when_on(self, monkeypatch):
        monkeypatch.setattr(settings.encryption, "state_enabled", None)
        assert _enabled_service().state_encryption_active is True

    def test_none_follows_enabled_when_off(self, monkeypatch):
        monkeypatch.setattr(settings.encryption, "state_enabled", None)
        assert EncryptionService().state_encryption_active is False

    def test_false_turns_state_writes_off(self, monkeypatch):
        monkeypatch.setattr(settings.encryption, "state_enabled", False)
        svc = _enabled_service()
        assert svc.state_encryption_active is False
        assert svc.encrypt_state(b"plain-state") == b"plain-state"

    def test_true_is_the_explicit_spelling_of_the_default(self, monkeypatch):
        monkeypatch.setattr(settings.encryption, "state_enabled", True)
        assert _enabled_service().state_encryption_active is True

    def test_true_cannot_turn_state_encryption_on_by_itself(self, monkeypatch):
        """With `encryption.enabled` off there is no DEK to encrypt under, so
        `True` has nothing to turn on. Accepted rather than refused -- a refusal
        for a combination that merely has no effect would be a refusal at
        startup -- but it must not be mistaken for a way to encrypt without a
        key."""
        monkeypatch.setattr(settings.encryption, "state_enabled", True)
        svc = EncryptionService()  # enabled is False
        assert svc.state_encryption_active is False
        assert svc.encrypt_state(b"plain-state") == b"plain-state"

    def test_no_active_dek_is_still_off_however_it_is_set(self, monkeypatch):
        """The floor the field does not move: a service with no loaded key
        cannot encrypt whatever the configuration says."""
        for value in (None, True, False):
            monkeypatch.setattr(settings.encryption, "state_enabled", value)
            svc = EncryptionService()
            svc.enabled = True
            svc._active_version = None
            assert svc.state_encryption_active is False, value


class TestTheColumnsAreUnaffected:
    """The whole purpose of splitting the switch: state off, columns still on."""

    def test_a_column_still_round_trips_with_state_off(self, monkeypatch):
        monkeypatch.setattr(settings.encryption, "state_enabled", False)
        svc = _enabled_service()
        stored = svc.encrypt("a-vcs-token", purpose=PURPOSE_COLUMN)
        assert envelope.is_encrypted(stored)
        assert svc.decrypt(stored, purpose=PURPOSE_COLUMN) == "a-vcs-token"
        # ...while the state path beside it is a passthrough.
        assert svc.encrypt_state(b"s") == b"s"


class TestDecryptionIsNeverGatedOnTheSwitch:
    """Turning the switch off must not orphan state already written as
    ciphertext -- it is exactly the state the operator stopped re-encrypting."""

    def test_existing_ciphertext_still_reads_after_the_switch_goes_off(self, monkeypatch):
        monkeypatch.setattr(settings.encryption, "state_enabled", None)
        svc = _enabled_service()
        ciphertext = svc.encrypt_state(b'{"serial": 7}')
        assert envelope.is_encrypted_blob(ciphertext)

        monkeypatch.setattr(settings.encryption, "state_enabled", False)
        assert svc.state_encryption_active is False
        assert svc.decrypt_state(ciphertext) == b'{"serial": 7}'

    async def test_the_async_helper_also_still_decrypts(self, monkeypatch):
        """`crypto.state.decrypt_state_bytes` is the entry point every state read
        goes through, so the guarantee has to hold there and not only on the
        service method."""
        from terrapod.crypto import state as state_mod

        monkeypatch.setattr(settings.encryption, "state_enabled", None)
        svc = _enabled_service()
        svc_mod._service = svc
        ciphertext = await state_mod.encrypt_state_bytes(b'{"k":"v"}')
        assert ciphertext.startswith(b"TPENC1")

        monkeypatch.setattr(settings.encryption, "state_enabled", False)
        assert state_mod.state_encryption_active() is False
        # Writes stop...
        assert await state_mod.encrypt_state_bytes(b"new") == b"new"
        # ...reads do not.
        assert await state_mod.decrypt_state_bytes(ciphertext) == b'{"k":"v"}'

    async def test_an_unreadable_version_still_fails_loud_with_the_switch_off(self, monkeypatch):
        """Unconditional decryption must not become unconditional passthrough:
        ciphertext we cannot read is an error, never bytes handed back as if
        they were state."""
        from terrapod.crypto import state as state_mod

        monkeypatch.setattr(settings.encryption, "state_enabled", False)
        svc = _enabled_service()
        svc_mod._service = svc
        foreign = envelope.encrypt_blob(b"x", envelope.new_dek(), 9)
        with pytest.raises(RuntimeError):
            await state_mod.decrypt_state_bytes(foreign)


class TestTheStartupPostureNotice:
    """`init_encryption` logged "Encryption at rest disabled" at INFO and stopped
    there -- the setting, never its consequence. An operator reading it learns a
    feature is off, not which of their secrets it was the only thing protecting.
    """

    @staticmethod
    def _warnings(svc: EncryptionService) -> list[dict]:
        svc_mod._service = svc
        with capture_logs() as logs:
            warn_about_encryption_posture()
        return [e for e in logs if e.get("log_level") == "warning"]

    def test_encryption_off_names_what_is_unprotected(self, monkeypatch):
        monkeypatch.setattr(settings.encryption, "state_enabled", None)
        warnings = self._warnings(EncryptionService())
        assert len(warnings) == 1, warnings
        said = warnings[0]["event"]
        # The classes, not just the fact. Each is a column in ENCRYPTED_COLUMNS
        # or the state blob; naming them is the difference between an operator
        # knowing a switch is off and knowing what it was covering.
        for phrase in ("variable", "VCS token", "signing key", "state-file"):
            assert phrase in said, (phrase, said)
        # And it points at how to change it rather than only complaining.
        assert "encryption.enabled" in said

    def test_columns_on_and_state_off_says_so(self, monkeypatch):
        """That asymmetry is a choice, so it is confirmed rather than passed
        over -- silence would look identical to never having set it."""
        monkeypatch.setattr(settings.encryption, "state_enabled", False)
        warnings = self._warnings(_enabled_service())
        assert len(warnings) == 1, warnings
        said = warnings[0]["event"]
        assert "encryption.state_enabled" in said
        assert "state" in said.lower()
        # It must not read as though the columns were exposed too.
        assert "column encryption is on" in said

    def test_both_on_is_silent(self, monkeypatch):
        """The pair for the two above: a fully-enveloped deployment has nothing
        to be told, and a warning on every start is how operators learn to
        ignore the channel."""
        monkeypatch.setattr(settings.encryption, "state_enabled", None)
        assert self._warnings(_enabled_service()) == []

    def test_it_warns_rather_than_raising(self, monkeypatch):
        """Off is the shipped default and a reasonable posture where the
        provider encrypts at rest. A raise here would be every API replica in
        CrashLoopBackOff over a supported configuration."""
        monkeypatch.setattr(settings.encryption, "state_enabled", None)
        svc_mod._service = EncryptionService()
        warn_about_encryption_posture()  # must simply return
