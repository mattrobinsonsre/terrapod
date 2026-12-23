"""Envelope format + the local AES-256-GCM data path.

A stored ciphertext is a self-describing, URL-safe string:

    tpenc:1:<dek_version>:<nonce_b64>:<ciphertext_b64>

- ``tpenc`` marks an application-encrypted value (anything without this prefix is
  treated as legacy plaintext and returned as-is on read — so enabling/disabling
  is a well-defined migration, not a hard cutover).
- ``1`` is the envelope format version.
- ``dek_version`` selects which data-encryption key (DEK) decrypts it — so DEK
  rotation and mixed-state during a migration are well-defined.

The DEK never appears in the envelope; it is held wrapped by the KEK provider and
cached (unwrapped) in memory after a one-time startup unwrap. These functions are
pure, synchronous, and operate on small secrets — safe on the async hot path
(no network, no large buffers).
"""

import base64

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MARKER = "tpenc"

# The format version is the dispatch point for how a ciphertext is AUTHENTICATED,
# not merely how it is laid out. Version 2 binds a PURPOSE into the AES-GCM tag
# as associated data; version 1 did not bind anything.
#
# Why that matters, and why the version field is the right place for it: before
# version 2 every ciphertext in the deployment was interchangeable, because they
# all authenticated under the same key with no domain separation. A ciphertext
# lifted from an encrypted DB column could therefore be presented to a surface
# that decrypts Pulumi secrets, which would open it and return the plaintext --
# a general-purpose decryption oracle for the DEK, reachable by anyone holding a
# stolen envelope and read access to any stack (GHSA-579q-r46q-9v65). Binding the
# purpose closes it in the cipher rather than by a filter: a column ciphertext
# presented under the Pulumi purpose fails the tag, with nothing for a caller to
# shape or guess around.
#
# Version 1 is READ FOR EVER and never written again. Values in that format sit
# in operators' own git repositories (a Pulumi `secure:` config value) where we
# cannot rewrite them, so refusing it would break their stacks permanently. It is
# accepted unbound, which is exactly what it was; what closes the oracle is that
# the surfaces reachable by an attacker stop MINTING it.
FORMAT_VERSION = "2"
LEGACY_FORMAT_VERSION = "1"
READABLE_FORMAT_VERSIONS = frozenset({LEGACY_FORMAT_VERSION, FORMAT_VERSION})
_NONCE_LEN = 12  # AES-GCM standard nonce length
DEK_LEN = 32  # AES-256


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


def is_encrypted(value: str) -> bool:
    """True if ``value`` is an application-encrypted envelope (vs legacy plaintext)."""
    return value.startswith(MARKER + ":")


def encrypt(plaintext: str, dek: bytes, dek_version: int, *, purpose: str) -> str:
    """Encrypt ``plaintext`` with ``dek`` (AES-256-GCM) into an envelope string.

    ``purpose`` is bound into the GCM tag as associated data, so the result can
    only be opened by a caller presenting the same purpose. It is REQUIRED and
    has no default: a default is how an unbound write gets back in, and an
    unbound write is the whole of the defect this exists to prevent.
    """
    if not purpose:
        raise ValueError("purpose must be a non-empty string")
    if len(dek) != DEK_LEN:
        raise ValueError(f"DEK must be {DEK_LEN} bytes, got {len(dek)}")
    import os

    # Always fresh. Both primitives used to take an injectable `nonce`;
    # nothing in the tree or the tests ever passed one, and a caller-supplied
    # nonce reused under a single DEK is AES-GCM's catastrophic failure mode.
    # So the seam carried that risk and bought nothing (#2715).
    n = os.urandom(_NONCE_LEN)
    ct = AESGCM(dek).encrypt(n, plaintext.encode("utf-8"), purpose.encode("utf-8"))
    return f"{MARKER}:{FORMAT_VERSION}:{dek_version}:{_b64e(n)}:{_b64e(ct)}"


def parse_version(envelope: str) -> int:
    """Return the DEK version an envelope was encrypted under."""
    parts = envelope.split(":", 4)
    if len(parts) != 5 or parts[0] != MARKER:
        raise ValueError("not a tpenc envelope")
    return int(parts[2])


def parse_format_version(envelope: str) -> str:
    """Return the ENVELOPE FORMAT version (not the DEK version) of ``envelope``.

    Callers that must distinguish a bound ciphertext from an unbound one read
    this rather than attempting a decryption: the surfaces that accept a legacy
    unbound value need to refuse a bound one WITHOUT trying the key on it, or
    the attempt is itself the oracle.
    """
    parts = envelope.split(":", 4)
    if len(parts) != 5 or parts[0] != MARKER:
        raise ValueError("not a tpenc envelope")
    return parts[1]


def decrypt(envelope: str, dek: bytes, *, purpose: str) -> str:
    """Decrypt a ``tpenc`` envelope with the matching ``dek``.

    Dispatches on the envelope's own format version, so a deployment holding a
    mixture reads all of it:

    - version 1 authenticated nothing, so ``purpose`` is not checked. Those
      values predate the binding and are read unbound for ever.
    - version 2 binds the purpose into the GCM tag, so a mismatch fails the tag
      rather than returning somebody else's plaintext.

    An unrecognised version raises rather than guessing -- a replica that meets
    a format newer than itself must say so, never hand back ciphertext as if it
    were plaintext.
    """
    if not purpose:
        raise ValueError("purpose must be a non-empty string")
    parts = envelope.split(":", 4)
    if len(parts) != 5 or parts[0] != MARKER:
        raise ValueError("not a tpenc envelope")
    _, fmt, _ver, nonce_b64, ct_b64 = parts
    if fmt not in READABLE_FORMAT_VERSIONS:
        raise ValueError(f"unsupported envelope format version {fmt!r}")
    aad = None if fmt == LEGACY_FORMAT_VERSION else purpose.encode("utf-8")
    pt = AESGCM(dek).decrypt(_b64d(nonce_b64), _b64d(ct_b64), aad)
    return pt.decode("utf-8")


def new_dek() -> bytes:
    """Generate a fresh 32-byte data-encryption key."""
    import os

    return os.urandom(DEK_LEN)


# ── Binary blob path (state files) ────────────────────────────────────────────
#
# State files are bytes, not small strings, so they get a compact *binary*
# envelope instead of the base64 string form above:
#
#     b"TPENC1" | version(4, big-endian) | nonce(12) | ciphertext+tag
#
# The 6-byte magic distinguishes an encrypted blob from a legacy plaintext state
# (terraform/tofu state is JSON, which always starts with ``{`` / whitespace, so
# it can never collide with the ``TPENC1`` magic) — exactly like the string
# ``tpenc:`` marker, so enabling/disabling stays a well-defined migration: a blob
# without the magic is read back unchanged. A single AES-GCM tag covers the whole
# state, so there is no chunk-reordering/truncation footgun — it decrypts whole or
# fails whole.

# Deliberately NOT purpose-bound, unlike the string path above. The oracle the
# binding closes is reached by submitting a ciphertext to a surface that decrypts
# Pulumi secrets, and that surface takes a base64 STRING envelope -- a TPENC1
# blob is a different format read by a different function from a different
# endpoint, so it cannot be presented there at all. Binding it would change the
# stored format of every state file for no reachable attacker, and state blobs
# are the one thing here measured in megabytes. The individual secret STRINGS
# inside a deployment are a different matter and are bound, because those do go
# through the string path.
_BLOB_MAGIC = b"TPENC1"
_BLOB_VER_LEN = 4


def is_encrypted_blob(blob: bytes) -> bool:
    """True if ``blob`` is an application-encrypted state envelope (vs plaintext)."""
    return blob[: len(_BLOB_MAGIC)] == _BLOB_MAGIC


def encrypt_blob(plaintext: bytes, dek: bytes, dek_version: int) -> bytes:
    """Encrypt ``plaintext`` bytes with ``dek`` (AES-256-GCM) into a binary envelope."""
    if len(dek) != DEK_LEN:
        raise ValueError(f"DEK must be {DEK_LEN} bytes, got {len(dek)}")
    import os

    # Always fresh. Both primitives used to take an injectable `nonce`;
    # nothing in the tree or the tests ever passed one, and a caller-supplied
    # nonce reused under a single DEK is AES-GCM's catastrophic failure mode.
    # So the seam carried that risk and bought nothing (#2715).
    n = os.urandom(_NONCE_LEN)
    ct = AESGCM(dek).encrypt(n, plaintext, None)
    return _BLOB_MAGIC + dek_version.to_bytes(_BLOB_VER_LEN, "big") + n + ct


def parse_blob_version(blob: bytes) -> int:
    """Return the DEK version a binary blob was encrypted under."""
    if not is_encrypted_blob(blob):
        raise ValueError("not a TPENC1 blob")
    start = len(_BLOB_MAGIC)
    return int.from_bytes(blob[start : start + _BLOB_VER_LEN], "big")


def decrypt_blob(blob: bytes, dek: bytes) -> bytes:
    """Decrypt a ``TPENC1`` binary envelope with the matching ``dek``."""
    if not is_encrypted_blob(blob):
        raise ValueError("not a TPENC1 blob")
    start = len(_BLOB_MAGIC) + _BLOB_VER_LEN
    nonce = blob[start : start + _NONCE_LEN]
    ct = blob[start + _NONCE_LEN :]
    return AESGCM(dek).decrypt(nonce, ct, None)
