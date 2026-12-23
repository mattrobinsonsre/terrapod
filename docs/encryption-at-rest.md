# Encryption at rest (application-layer, optional)

> **Most deployments do not need this.** If your platform encrypts data at rest
> natively — RDS / Cloud SQL / Azure Database encryption for Postgres, and S3
> SSE / Azure Storage / GCS default encryption for the object store — that is the
> recommended baseline and Terrapod relies on it by default. Turning on
> application-layer encryption *on top* of that is **belt-and-braces**.
>
> **Where it earns its keep:** deployments **without a usable CSP at-rest
> switch** — bare-metal, on-prem, a niche cloud that doesn't offer it, or
> air-gapped — where you can't just tick a box in a console. There, this is your
> path to encryption at rest at all. It's deliberately for the fussy and the
> fringe; it is **off by default**.

When enabled, sensitive values are envelope-encrypted **before** they hit
Postgres, so a leaked database dump exposes ciphertext, not plaintext. The key
that protects them is held by a key manager you choose — "we hold the key, not
just the platform."

## What's encrypted

`encryption.enabled` covers two kinds of secret at rest, and
`encryption.state_enabled` lets you take only the half you need.

**Prefer the provider's own encryption as the baseline.** Bucket SSE and managed-database
encryption are free, automatic, key-managed, rotate themselves and carry the attestations —
and there is no key for you to lose. This feature protects the one thing they do not: a
**logical `pg_dump`**. Provider encryption guards a stolen disk; it does nothing about a
backup file, a migration job, a DBA, or anyone holding the database URL, all of whom read
the columns below in plaintext without it.

That asymmetry is why the two halves differ in value:

- **the database columns are secrets by construction** — the CA key, the signing keys, VCS
  tokens. There is no arrangement in which they are not sensitive;
- **state files should not contain long-lived secrets in the first place.** They sometimes
  do, and the fix for that is upstream of encryption — see *Keeping secrets out of state*
  below. Where your bucket is already encrypted, state encryption here is close to
  redundant, and it is not free: it switches the runner's download from a presigned
  redirect to an API-proxied decrypt and buffers the whole file instead of streaming.

So `encryption.state_enabled: false` with `encryption.enabled: true` is a supported and
often sensible combination: the credential columns are enveloped, state is left to the
object store. Unset, it follows `encryption.enabled`, which is the behaviour every existing
deployment already has.

**DB-stored secrets** (envelope-encrypted *before* they reach Postgres):

- the **CA private key** (`certificate_authority.ca_key_pem`) — the single most sensitive blob;
- the **OIDC issuer signing key** (`oidc_signing_keys.private_key_pem`) — mints the tokens a cloud federates to;
- the **token signing key** (`token_signing_keys.key`) — signs runner tokens, run-task callbacks, download tickets and Slack link tokens, so it is forgery of all four;
- **workspace + variable-set variable values** (`variables.value`, `variable_set_variables.value`) — this also covers catalog inputs, which are stored as workspace variables;
- **a run's resolved variables** (`runs.run_variables`) — the snapshot a runner is handed;
- **VCS connection credentials** (`vcs_connections.token` — GitHub App PEM / GitLab PAT) and the per-connection **webhook secret** (`vcs_connections.webhook_secret`);
- **notification tokens** (`notification_configurations.token`);
- **provider signing keys** (`gpg_keys.private_key`);
- **run-task HMAC keys** (`run_tasks.hmac_key`) — what a receiver verifies a callback against;
- **Ansible inventory variables**, at all three scopes (`inventory_host_vars.value`,
  `inventory_group_vars.value`, `inventory_global_vars.value`).

That is the complete set — fourteen columns across thirteen tables, and
`scripts/docs-audit/check_encrypted_columns_doc.py` fails the build if this list and
`services/terrapod/crypto/columns.py` disagree. It had drifted eight behind before that
gate existed, which is the direction nobody catches: a security document that understates
its own coverage reads as conservative.

**State files** (envelope-encrypted *before* they reach object storage) — state
routinely contains secrets (any attribute a provider persisted in plaintext), so
when encryption is on, new state writes are encrypted too. Because the stored
object is then ciphertext, the runner's state download switches from a presigned
redirect to an **API-proxied decrypt** (the CLI's `cloud`-backend download +
manual upload + rollback already go through the API, so those just decrypt/encrypt
in place). The integrity metadata (`md5`, `sha256`, `serial`, `state_size`) is
always computed over the **plaintext**, so divergence detection and the TFE
protocol are unaffected.

> **State encryption buffers, it doesn't stream.** A state blob is sealed under a
> single AES-GCM tag (so it decrypts whole or fails whole — no chunk-reordering
> footgun), which means the encrypt/decrypt path holds the whole state file in
> memory (off the event loop) instead of streaming it. For the typical few-MB
> state this is a non-issue; if you have very large state *and* a CSP that
> already encrypts the bucket, prefer leaving state encryption to the object
> store. The plaintext-streaming path is unchanged when encryption is off (the
> default). (The plan binary + plan-JSON artifacts are not yet app-encrypted —
> keep object-store SSE for those.)

## Keeping secrets out of state

State encryption is a mitigation, not the fix. A credential in state is a credential in
every copy of that state — your bucket, your backups, anyone who can read a state version
through the API — and encrypting it at rest does not change how many places it exists.

The engine-level fix is to keep it out:

- **`ephemeral` resources** (OpenTofu 1.10+, Terraform 1.10+) produce values that are never
  written to state at all. Reach for these for anything fetched at apply time — a short-lived
  token, a generated password handed straight to a consumer.
- **Write-only attributes** (`*_wo`, OpenTofu 1.11+, Terraform 1.11+) accept a value, send it
  to the provider, and persist nothing. Pair them with a `_wo_version` attribute when you
  need to trigger an update.
- **Reference a secrets manager rather than storing the secret.** Terrapod's own variables
  can hold a Vault or OpenBao reference instead of a value, so the credential never reaches
  Terrapod's database either.

Terrapod does nothing special for any of these: they are engine features and they work on a
Terrapod-orchestrated run exactly as they do locally. They are listed here because the
advice above — leave state encryption to your object store — is only sound advice if state
is not where your secrets live.

Encrypted columns are `TEXT` (the one length-bounded column, `webhook_secret`,
was widened `VARCHAR(255)→TEXT` so an envelope can never overflow it). Values
written **before** you enable encryption stay readable — they pass through
untouched until re-written or migrated — so enabling/disabling is a migration,
not a hard cutover. The same is true of state: state versions written before you
enabled encryption stay readable (plaintext blobs pass through), and each new
apply writes an encrypted version. Encrypted columns are never indexed or
unique-constrained (ciphertext is non-deterministic).

## How it works — envelope encryption

- A random **DEK** (data-encryption key) encrypts the data with AES-256-GCM.
- A **KEK** (key-encryption key), held by your chosen provider, *wraps* the DEK.
  The KEK never reaches the data path: the DEK is unwrapped **once at startup**
  and cached in memory, so per-row crypto is local and fast.
- Every encrypted value is self-describing (`tpenc:<format>:<dek_version>:…`) so DEK
  rotation and mixed state during a migration are well-defined.
- A **decryptability canary** (a known value encrypted at enable time) is checked
  on every boot. If the key is wrong or missing, the API **fails to start and
  refuses writes** — it never stores data it can't read back.

## Choosing a KEK provider

| Provider | Key custody | Best for |
|---|---|---|
| `vault_transit` | HashiCorp Vault Transit (key never leaves Vault) | **on-prem / multi-cloud / air-gapped** — the CSP-agnostic KMS, and the recommended choice when you have no cloud KMS |
| `static` | an operator-held master key (K8s Secret) | bare-metal / dev / the universal fallback when there is **no** key manager at all |
| `awskms` | AWS KMS | deployments already on AWS (belt-and-braces) |

> **`static` is a footgun — read this.** With `static`, **you** own key
> durability. If you lose the master key, **all encrypted data is
> unrecoverable** — there is no recovery path. Back it up out-of-band, in more
> than one place, under multi-person control, *before* you enable encryption.
> Prefer `vault_transit` (or a cloud KMS) whenever you have one, because they
> own durability, rotation, and audit for you.

## Enabling it

The KEK secret (the `static` master key and/or the Vault token) is injected via
a K8s Secret — never a ConfigMap. Create it first:

```bash
# static: a strong master key (passphrase or base64 — it's hashed to a 256-bit KEK)
kubectl -n terrapod create secret generic terrapod-encryption \
  --from-literal=static_key="$(openssl rand -base64 48)"

# vault_transit: a Vault token with encrypt/decrypt on the transit key
kubectl -n terrapod create secret generic terrapod-encryption \
  --from-literal=vault_token="$VAULT_TOKEN"
```

Then opt in via Helm values:

```yaml
api:
  config:
    encryption:
      enabled: true
      provider: vault_transit          # or: static | awskms
      existingSecret: terrapod-encryption
      # vault_transit:
      vault_address: "https://vault.internal:8200"
      vault_mount: transit
      vault_key_name: terrapod
      # awskms:
      # provider: awskms
      # aws_kms_key_id: "arn:aws:kms:…:key/…"   # auth via the API pod's IRSA
```

On first enable the API mints DEK v1, wraps it with your KEK, stores it (wrapped)
in the `crypto_keys` table, and writes the canary. From then on, new writes to
covered columns are encrypted; the API refuses to start if the KEK can't unwrap
the DEK (canary fail-closed).

## Operational notes

- **Back up the KEK first** (`static` especially) — see the footgun box above.
- The DB backup CronJob and your object store are unaffected: encrypted columns
  are ciphertext in the dump, which is the point.
- **Break-glass DR** — when state encryption is on, the state objects in your
  bucket (and the `state/index.yaml` break-glass index points at them) are
  `TPENC1` ciphertext. Recovering state out-of-band therefore needs the KEK and
  the envelope format, not just the bucket — factor the KEK into your DR runbook
  exactly as you would the database.
- **Disabling** stops new encryption immediately; existing ciphertext stays
  readable as long as the provider + key remain configured. To fully revert,
  run the decrypt migration **before** removing the key (see below).

## Encrypt existing data / revert (resumable migration)

Enabling encryption only encrypts **new** writes; rows written earlier stay
plaintext until re-written. To encrypt everything now — or to decrypt back before
disabling — run the resumable migration. It is **verify-readback per row** (a row
is only overwritten once the new value is proven decryptable), resumable, and
idempotent:

```bash
# encrypt all existing secrets under the active DEK (run with encryption enabled)
kubectl exec deploy/terrapod-api -- python -m terrapod.cli.encryption_migrate encrypt

# decrypt everything back to plaintext BEFORE disabling / removing the key
kubectl exec deploy/terrapod-api -- python -m terrapod.cli.encryption_migrate decrypt
```

`encrypt` skips rows already at the active DEK version **and in the current
envelope format**, so it's safe to re-run after an interruption.

### Advancing the envelope format

The number after `tpenc:` is the envelope **format** version, and it says how a
value is authenticated rather than only how it is laid out. Format 2 binds a
**purpose** into the AES-GCM tag — `column` for a database column, the workspace
for a Pulumi secret — so a ciphertext can only be opened by the thing it was
sealed for. Format 1 bound nothing, which meant every ciphertext in a deployment
was interchangeable: one lifted from a database column could be presented to the
surface that opens Pulumi secrets, and would be opened
(GHSA-579q-r46q-9v65). Encryption at rest exists for a leaked `pg_dump`, so that
mattered.

New writes are format 2 from this release. Values written earlier stay format 1
and are still read correctly — that is deliberate and permanent, because a Pulumi
`secure:` value lives in your own git repository where Terrapod cannot rewrite
it. **But a format-1 column can still be presented to the Pulumi surface, so if
you have encryption enabled, run `encryption_migrate encrypt` to advance your
existing rows.** On a deployment whose DEK has never rotated that run is the only
thing that advances them, and until it has run the residual above stands.

```bash
kubectl exec deploy/terrapod-api -- python -m terrapod.cli.encryption_migrate encrypt
```

It is the same resumable, verify-readback run as above and needs no downtime.
With encryption **disabled** there is nothing to do: no envelope is written, so
there is no ciphertext for anyone to present anywhere. **Run `decrypt` while the key is still available** — once
the key is gone, encrypted rows can't be converted back.

## Key rotation

- **DEK rotation** — mint a new active data-encryption key via
  `POST /api/v1/admin/encryption/rotate-dek` (admin). Prior DEK versions
  are **retained** so existing ciphertext stays decryptable; new writes use the
  new key. To re-encrypt old rows under the new key, run
  `encryption_migrate encrypt` afterwards. The new key is wrapped **and unwrapped
  (round-trip verified)** before it's activated — a broken provider aborts with
  nothing changed.
  - **Multi-replica propagation** — the new DEK is minted on whichever replica
    served the request; the others pick it up automatically within ~30s via the
    `encryption_key_refresh` background task (no leader election, no restart). In
    that short window a replica that hasn't refreshed yet may transiently fail to
    read data just written under the new key. It's harmless (fail-loud, no data
    loss) but if you want zero-window propagation, do a rolling restart after
    rotating, or rotate during low traffic.
- **KEK rotation** — for `awskms` / `vault_transit`, the provider manages its own
  key versions transparently; Terrapod's wrapped DEKs keep working across the
  CSP/Vault key rotation as long as the old version remains decryptable.

  For `static`, rotating the master key means re-wrapping the DEKs under the new
  one, and there is a command for it:

  ```sh
  TERRAPOD_ENCRYPTION__STATIC_KEY="<your current key>" \
  TERRAPOD_KEK_ROTATE_NEW_SECRET="$(openssl rand -base64 32)" \
    python -m terrapod.cli.kek_rotate
  ```

  Then set `encryption.static_key` to the new secret and restart. **Keep the old
  secret until that restart is confirmed** — backups taken before the rotation are
  still wrapped under it, and it is the only thing that reads them. Verify with the
  [encryption doctor](#monitoring-decryptability--dont-get-surprised) afterwards.

  It is **bounded work, not a re-encryption**: `crypto_keys` holds one row per DEK
  version and the DEKs themselves do not change, so nothing encrypted under them is
  touched. Contrast `encryption_migrate`, which re-keys *columns* and walks the
  estate.

  It writes nothing until every new wrap has been read back — each DEK is unwrapped
  under the old secret, its canary checked, re-wrapped, and the re-wrap unwrapped
  again and compared — and only then are the rows replaced, in one transaction. A
  partial rotation would leave some DEKs under each secret with no single secret that
  reads them all, so it is all or nothing. It also refuses a weak *new* secret, since
  rotating to one leaves you where you started.

  This is the remedy that lets `require_strong_secrets` default on from 2.0; if your
  static key is a typed passphrase, see
  [Upgrading to 2.0](upgrading-to-2.0.md#a-weak-supplied-secret-now-fails-startup-and-the-kek-has-a-remedy-now).

## Monitoring decryptability — don't get surprised

Losing decryptability is data loss, so treat "can we still decrypt?" as a
first-class health signal, the same way you'd treat a backup you've never tested.

- **Status endpoint** (admin): `GET /api/v1/admin/encryption` returns
  `{enabled, provider, active_version, dek_versions, canary_ok, decryptable}`.
  `decryptable: false` means the platform is running but can't read the canary
  back — page on it.
- **Encryption doctor** — an on-demand drill that independently re-builds the
  KEK provider and re-unwraps **every** DEK version live (catching a KMS
  permission revoked, a Vault key deleted, or a static key rotated away *after*
  startup) and verifies each canary. Exit code is non-zero on any failure:

  ```bash
  kubectl exec deploy/terrapod-api -- python -m terrapod.cli.encryption_doctor
  ```

  Run it after any change to the KEK/IAM/Vault policy, and consider scheduling it
  (a CronJob using the same image + entrypoint) so a broken key path is caught
  *before* an outage forces a restart that then can't decrypt.

## Recovery

There is **no recovery without the KEK** — that is the whole point of the
feature and the whole danger. Plan for it:

1. **Before enabling**, back up the KEK out-of-band:
   - `static` — copy the master secret to a separate secret manager / offline
     vault, under multi-person control. This is the only copy that matters.
   - `vault_transit` / `awskms` — ensure the Vault key / KMS key has the
     provider's own durable backup + a deletion-protection / key-recovery window
     enabled, and that the Terrapod identity retains decrypt permission.
2. **If the doctor or status reports `decryptable: false`:**
   - Do **not** delete or rotate anything. First restore the *exact* prior key
     material / permissions (re-grant KMS decrypt, undelete the Vault key,
     restore the `static` secret from your out-of-band copy).
   - The API fails closed on a bad key, so a misconfigured restart won't corrupt
     data — fix the key, then restart; the boot canary confirms recovery.
3. **Never** change `encryption.provider` or the key on a deployment that already
   has encrypted rows without first proving the new path can unwrap the existing
   DEKs — otherwise existing ciphertext becomes unreadable. (Safe KEK/DEK
   rotation that re-wraps existing DEKs is a separate, guarded operation.)

See the [encryption key recovery runbook](runbooks.md#encryption-key-lost-or-unusable-decryptable-false).

## See also

- [Post-quantum readiness](post-quantum.md) — the DEK path is AES-256-GCM, so it is already quantum-resistant; that page says what is not
- [Cloud Credentials](cloud-credentials.md) — the at-rest encryption baseline this sits on top of.
- [Security Hardening](security-hardening.md) — the broader posture.
- [Supply-chain verification](supply-chain-verification.md) — signed releases + verified dependencies.
