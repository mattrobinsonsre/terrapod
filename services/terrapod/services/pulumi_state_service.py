"""A Pulumi stack's deployment, as Terrapod stores it and opens it (#1522, #1576).

Terrapod keeps a Pulumi stack's state as a state version holding the bare
deployment — the `deployment` object of `pulumi stack export`, with every secret
sealed by Terrapod's own encryption (the `service` secrets provider). The helpers
here are the pure half of reading and writing that, and they serve two callers:

- **the Pulumi service surface** (`routers/pulumi_service.py`), which seals and
  opens secrets **one value at a time** as the CLI asks — `seal_bytes` and
  `open_sealed` — and normalises the stored provider's URL on the way out
  (`with_canonical_service_url`). Every CLI reaches Terrapod this way: an
  operator's laptop after `pulumi login`, and, since #1881, the CLI inside a
  runner Job. Neither is ever handed the whole deployment with its secrets open;
- **the deployment hand-over routes** (`routers/run_artifacts.py`), which move a
  **whole** deployment in and out of a run — `reveal_secrets` opening every
  secret on the way out, `seal_secrets` sealing them again on the way back. That
  pair is what an agent run was built on before #1881, and is kept because
  retiring an API surface is its own decision; nothing in a run calls it now.

Whole-deployment transfer is what needs the provider block swapped: it is removed
on the way out, because the importer seals the stack under its own provider, and
set on the way in, because what is stored must name the provider that can
actually open the stored ciphertext.

Deliberately free of I/O, so it can run in a worker thread (CLAUDE.md #13) over a
multi-MB deployment without touching the event loop.
"""

from __future__ import annotations

import base64
from typing import Any

from cryptography.exceptions import InvalidTag

from terrapod.crypto import envelope

#: How Pulumi marks a secret inside a deployment: a map carrying this key with
#: this value, plus either `ciphertext` or `plaintext`. Both are fixed constants
#: of Pulumi's deployment format (`apitype.SecretV1`), not something we choose.
SECRET_SIG_KEY = "4dabf18193072939515e22adb298388d"
SECRET_SIG = "1b47061264138c4ac30d75fd1eb44270"

#: The provider whose ciphertext Terrapod can open — its own.
SERVICE_PROVIDER = "service"


class UnreadableSecretsError(Exception):
    """The stored deployment holds ciphertext Terrapod has no key for.

    A stack moved to a passphrase or cloud-KMS provider with
    `pulumi stack change-secrets-provider` keeps its secrets sealed under a key
    only the operator's CLI holds. Terrapod cannot open them on a caller's
    behalf, and handing over ciphertext it cannot open would only move the
    failure somewhere less clear.
    """

    def __init__(self, provider: str) -> None:
        self.provider = provider
        super().__init__(provider)


class SealedSecretInUploadError(ValueError):
    """An uploaded deployment still carries ciphertext.

    An uploaded deployment is sealed again under Terrapod's own provider, so
    ciphertext arriving from somewhere else is sealed under a key Terrapod has
    no way to reach — unrecoverable once stored. An export made without
    `--show-secrets` is refused rather than silently destroying every secret in
    the stack.
    """


def _is_secret(node: dict[str, Any]) -> bool:
    return node.get(SECRET_SIG_KEY) == SECRET_SIG


def _map_secrets(node: Any, fn: Any) -> Any:
    """A copy of `node` with every secret map replaced by `fn(secret)`.

    Secrets can appear anywhere a property value can — resource inputs and
    outputs, stack outputs, nested inside lists and objects — so the whole tree
    is walked rather than the handful of places they usually sit.
    """
    if isinstance(node, dict):
        if _is_secret(node):
            return fn(node)
        return {k: _map_secrets(v, fn) for k, v in node.items()}
    if isinstance(node, list):
        return [_map_secrets(v, fn) for v in node]
    return node


def has_plaintext_secrets(deployment: Any) -> bool:
    """Whether any secret in the deployment is in plaintext — `--show-secrets` output."""
    found = False

    def _check(secret: dict[str, Any]) -> dict[str, Any]:
        nonlocal found
        found = found or "plaintext" in secret
        return secret

    _map_secrets(deployment, _check)
    return found


def provider_of(deployment: dict[str, Any] | None) -> dict[str, Any] | None:
    """The deployment's `secrets_providers` block, if it has one."""
    if not deployment:
        return None
    provider = deployment.get("secrets_providers")
    return provider if isinstance(provider, dict) else None


def with_canonical_service_url(
    deployment: dict[str, Any] | None, canonical_url: str | None
) -> dict[str, Any] | None:
    """Serve a `service` provider block naming an address a client can reach.

    **The stored URL is the one the CLI uses, and it does not check it against
    the backend it is logged in to.** Verified against Pulumi's own source:
    `NewServiceSecretsManagerFromState` unmarshals the stored state and passes
    `s.URL` straight to `getServiceSecretsAccount`, which looks up the saved
    credential *for that exact URL*. There is no comparison with the current
    backend and no error on mismatch -- it simply fails later with
    ``could not find access token for <url>, have you logged in?``.

    That makes a stale URL unrecoverable rather than merely wrong, and an agent
    run is how a stack acquires one. A runner reaches the API at its in-cluster
    address, so a stack it writes names `http://terrapod-api:8000/...` in this
    block -- an address no laptop can resolve, let alone hold a token for, and
    one the operator cannot log in to to satisfy the lookup because it does not
    exist outside the cluster. That was true of the agent runs before #1576,
    which is what this was written for (#1580), and it is true again of the
    service-backed ones #1881 restored; nothing on the write path rewrites it,
    because `service_provider`
    keeps any prior block as it is and a checkpoint is stored as the CLI sent it.

    So the URL is normalised **on the way out**, not in storage:

      * every stack is fixed at once, including one that never takes another
        write -- a write-path fix alone would strand exactly the stacks that
        are finished and therefore most likely to be read;
      * nothing stored is altered, so this is reversible by configuration and
        cannot lose an operator's data.

    **Only when `external_url` is configured.** Without it the deployment has
    not declared the address it is reached at, and the fallback is whichever
    host the caller happened to use -- normalising to a guess could rewrite a
    working block to a worse one, so an unset `external_url` leaves the block
    exactly as stored.

    The one case this changes for an operator: a stack whose block names some
    *other* reachable address is normalised to `external_url`. They are not
    stranded, because `external_url` is by definition where this deployment
    answers, so `pulumi login` against it works. That is a far better failure
    than the one it replaces.
    """
    if not canonical_url or not deployment:
        return deployment
    provider = provider_of(deployment)
    if not provider or provider.get("type") != SERVICE_PROVIDER:
        return deployment
    state = provider.get("state")
    if not isinstance(state, dict) or state.get("url") == canonical_url:
        return deployment
    return {
        **deployment,
        "secrets_providers": {
            **provider,
            "state": {**state, "url": canonical_url},
        },
    }


#: Marks a value sealed byte-safely (#1573). The CLI encrypts binary values as
#: well as text, and the envelope layer seals text, so the bytes are base64'd
#: first and the envelope only ever sees ASCII. The marker sits OUTSIDE the
#: envelope, so a value can be told apart without decrypting it. Anything
#: without it was sealed before #1573 and is read the old way: as text, either
#: envelope-sealed or, with encryption at rest off, stored as it was.
BYTES_PREFIX = "terrapod-bytes:v1:"


def pulumi_purpose(workspace_id: Any) -> str:
    """The envelope purpose a Pulumi secret for this workspace is bound under.

    Keyed on the workspace's UUID rather than on the `org/project/stack` string
    the CLI addresses it by, for three reasons, each of which would otherwise be
    a defect:

    - **`org` is not validated on these routes.** `_find_stack` resolves
      `project::stack` against the workspace name and DISCARDS the org segment,
      and only `create_stack` and `get_organization` check it. Binding to the
      addressed triple would therefore let a caller choose part of their own
      binding, and a value sealed through one spelling could not be opened
      through another.
    - **A workspace can be renamed.** The id survives it; the triple does not,
      so a rename would orphan every secret sealed under the old name.
    - **A UUID cannot be ambiguous.** There is no separator to reason about and
      no question of two different workspaces producing one purpose.

    One producer, because the seal side and the open side must agree exactly --
    a mismatch fails the GCM tag, which reads as corruption rather than as a
    spelling difference.
    """
    return f"pulumi:{workspace_id}"


def seal_bytes(encrypt: Any, raw: bytes, workspace_id: Any) -> str:
    """Seal any value, binary included, bound to its workspace.

    `encrypt` is the encryption service's. The binding is carried in the
    envelope's AES-GCM tag as associated data (format 2), not beside the payload
    and not in the plaintext: there is nothing in the sealed string for a holder
    to rewrite, so the stack cannot be changed without destroying the tag.

    This closes GHSA-579q-r46q-9v65. Before it, one deployment-wide key opened
    everything: the `decrypt` endpoint authorized `state:read` on the stack in
    the URL and then opened whatever ciphertext was in the BODY, and the stack
    from that check was never used again. So any signed-in user who could create
    a Pulumi workspace of their own could have any other stack's `secure:` value
    opened for them. Those values are not secret in themselves -- the CLI writes
    them into `Pulumi.<stack>.yaml`, which is meant to be committed, and they are
    in the configuration archive any `config:read` holder can download. What was
    supposed to protect them is that only someone granted on the stack can have
    them opened.
    """
    return BYTES_PREFIX + encrypt(
        base64.b64encode(raw).decode("ascii"), purpose=pulumi_purpose(workspace_id)
    )


def open_sealed(decrypt: Any, sealed: str, workspace_id: Any) -> bytes:
    """The bytes behind a sealed value, whichever way it was sealed.

    Deliberately tolerant: this reads the secrets of a deployment the caller is
    already authorized on, rather than ciphertext a caller supplied, so a value
    that fails its binding is a value this deployment sealed for somewhere else
    and the honest thing is to surface it rather than to refuse the whole
    document. `open_sealed_for_stack` is the strict one, and it is what the
    endpoints taking caller-supplied ciphertext use.

    Before #1573 only text could be sealed -- a binary value failed on the way
    in -- so a value without the marker comes back as its UTF-8 bytes, which is
    exactly what the CLI sent.
    """
    if sealed.startswith(BYTES_PREFIX):
        return base64.b64decode(
            decrypt(sealed[len(BYTES_PREFIX) :], purpose=pulumi_purpose(workspace_id))
        )
    return decrypt(sealed, purpose=pulumi_purpose(workspace_id)).encode(
        "utf-8", errors="surrogateescape"
    )


class SecretNotForThisStack(ValueError):
    """A sealed value that this stack has no claim to."""


def _is_canonical_base64(text: str) -> bool:
    """Whether `text` is exactly what `base64.b64encode` would have produced.

    Used only to narrow the LEGACY (format 1) residual below. A genuine legacy
    Pulumi secret always satisfies this, because `seal_bytes` built its payload
    with `b64encode`. An arbitrary encrypted-column plaintext usually does not --
    notably a `token_urlsafe` value, which uses `-` and `_` and carries no
    padding, so it is rejected here while Python's default `b64decode` would
    have silently DISCARDED those characters and decoded the rest.

    A filter, not a proof, and it is not load-bearing: what actually closes the
    residual is re-encrypting the columns to format 2, after which they are
    refused on the version before any key touches them.
    """
    try:
        raw = base64.b64decode(text, validate=True)
    except Exception:
        return False
    return base64.b64encode(raw).decode("ascii") == text


def open_sealed_for_stack(decrypt: Any, sealed: str, workspace_id: Any) -> bytes:
    """Open a value only if THIS stack may, refusing anything else.

    This is the strict reader, for the endpoints that open ciphertext a CALLER
    supplied. Three populations reach it:

    - **bound** (envelope format 2): opened only under this stack's purpose. A
      value sealed elsewhere fails the GCM tag, so the refusal is the cipher's
      rather than a check of ours that could be shaped around.
    - **a legacy Pulumi secret** (format 1, or no envelope at all when
      encryption at rest is off): opened unbound, because it carries no binding
      and refusing it would stop every `secure:` value already committed to an
      operator's own `Pulumi.<stack>.yaml` from ever being read again. We cannot
      rewrite a value in somebody else's git repository, so this path is
      permanent rather than transitional.
    - **anything else**: REFUSED, and this is the half that is not about Pulumi
      at all. A bare `tpenc:` envelope is what the ENCRYPTED DATABASE COLUMNS
      hold -- VCS tokens, variable values, the CA key, the token signing key --
      and before format 2 they authenticated under the same key with no domain
      separation, so this endpoint would open one as happily as a stack secret.
      Encryption at rest exists for a leaked `pg_dump`; without this the API
      would decrypt that dump for anyone holding it.

    The residual, stated rather than hidden: a format-1 COLUMN value wrapped in
    `BYTES_PREFIX` by an attacker is indistinguishable from a format-1 Pulumi
    secret, because neither authenticates anything -- that is what format 1
    means. `_is_canonical_base64` narrows it and does not close it. It closes
    when the columns are re-encrypted to format 2, which is a migration over
    `ENCRYPTED_COLUMNS` and the only part of this that touches stored data.
    """
    if sealed.startswith(BYTES_PREFIX):
        inner = sealed[len(BYTES_PREFIX) :]
        legacy = envelope.is_encrypted(inner) and (
            envelope.parse_format_version(inner) == envelope.LEGACY_FORMAT_VERSION
        )
        try:
            payload = decrypt(inner, purpose=pulumi_purpose(workspace_id))
        except InvalidTag as exc:
            raise SecretNotForThisStack(
                "This value was sealed for a different stack, so it cannot be opened here."
            ) from exc
        if legacy and not _is_canonical_base64(payload):
            raise SecretNotForThisStack(
                "This value was not sealed as a Pulumi secret by this deployment, so it "
                "cannot be opened here."
            )
        return base64.b64decode(payload)
    raise SecretNotForThisStack(
        "This value was not sealed as a Pulumi secret by this deployment, so it "
        "cannot be opened here."
    )


def reveal_secrets(deployment: dict[str, Any], decrypt: Any, workspace_id: Any) -> dict[str, Any]:
    """The deployment with its secrets opened and its provider block removed.

    `decrypt` is the encryption service's `decrypt`. A secret's ciphertext is the
    base64 of what that service sealed — the same string the service surface's
    `encrypt` handed the CLI — and its plaintext is the JSON text Pulumi sealed.

    Raises `UnreadableSecretsError` when a secret is sealed by a provider other
    than Terrapod's own. A deployment with no secrets opens whatever its provider.
    """
    provider = (provider_of(deployment) or {}).get("type", "")

    def _open(secret: dict[str, Any]) -> dict[str, Any]:
        if "ciphertext" not in secret:
            return secret
        if provider != SERVICE_PROVIDER:
            raise UnreadableSecretsError(provider or "unknown")
        sealed = base64.b64decode(secret["ciphertext"]).decode()
        # A deployment secret is JSON text, so its bytes decode cleanly.
        return {
            SECRET_SIG_KEY: SECRET_SIG,
            "plaintext": open_sealed(decrypt, sealed, workspace_id).decode(),
        }

    body = {k: v for k, v in deployment.items() if k != "secrets_providers"}
    result: dict[str, Any] = _map_secrets(body, _open)
    return result


def seal_secrets(
    deployment: dict[str, Any], encrypt: Any, provider: dict[str, Any], workspace_id: Any
) -> dict[str, Any]:
    """The deployment with every plaintext secret sealed and `provider` set.

    The inverse of `reveal_secrets`, and the only form Terrapod stores: whatever
    provider block arrived is discarded, because it names the uploader's own
    provider and what is stored is sealed by Terrapod's.
    """

    def _seal(secret: dict[str, Any]) -> dict[str, Any]:
        if "plaintext" not in secret:
            raise SealedSecretInUploadError(
                "the deployment carries a sealed secret; export it with --show-secrets"
            )
        sealed = seal_bytes(encrypt, secret["plaintext"].encode(), workspace_id)
        return {
            SECRET_SIG_KEY: SECRET_SIG,
            "ciphertext": base64.b64encode(sealed.encode()).decode(),
        }

    body = {k: v for k, v in deployment.items() if k != "secrets_providers"}
    sealed_body: dict[str, Any] = _map_secrets(body, _seal)
    sealed_body["secrets_providers"] = provider
    return sealed_body


def service_provider(
    prior: dict[str, Any] | None, *, url: str, project: str, stack: str
) -> dict[str, Any]:
    """The provider block to store alongside a deployment sealed by Terrapod.

    The prior block is kept when it already names the service provider: a CLI
    reads it to find the backend that can open the secrets, so changing it under
    an operator who is logged in to that URL would break their next read. Only a
    stack with no service block yet — a first deployment, arriving through the
    hand-over upload route — gets a fresh one, pointing at the deployment's
    canonical surface.
    """
    if prior and prior.get("type") == SERVICE_PROVIDER:
        return prior
    return {
        "type": SERVICE_PROVIDER,
        "state": {"url": url, "owner": "default", "project": project, "stack": stack},
    }
