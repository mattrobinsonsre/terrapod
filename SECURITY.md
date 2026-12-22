# Security Policy

## Supported Versions

| Version | Supported |
|---------|-----------|
| Latest release | Yes |
| Previous minor | Security fixes, and obvious bug fixes |
| A line named in [`extended-support.json`](extended-support.json) | Security fixes, and obvious bug fixes, for as long as it is listed |

We recommend always running the latest release.

The first two rows are **version-relative**, so a line leaves support when newer
ones ship rather than on a date. That is the right default and it has one bad
edge: across a MAJOR boundary every line of the old major would drop the moment
the new one had two minors, with no announcement and nothing to notice it.

The third row exists for that case. A held line stays supported **while 2.x
advances past it**:

| after | supported |
|---|---|
| 2.0.0 | 2.0.x, 1.11.x |
| 2.1.0 | 2.1.x, 2.0.x, 1.11.x |
| 2.2.0 | 2.2.x, 2.1.x, 1.11.x |

**A held line does not stop being supported because a date passed.** Retiring it
is a deliberate decision, taken by deleting its entry, and the
`earliest_retirement` date recorded beside it is a **floor** on when that may
happen — the commitment is at least twelve weeks — rather than a deadline on
which support lapses. `extended-support.json` is the only place a held line is
named, and the scheduled re-scan reads it to decide what it still scans.

## Reporting a Vulnerability

**Do not open a public issue for security vulnerabilities.**

To report a security vulnerability, please use GitHub's private vulnerability
reporting:

1. Go to the [Security Advisories page](https://github.com/mattrobinsonsre/terrapod/security/advisories/new)
2. Click **"Report a vulnerability"**
3. Fill in the description, steps to reproduce, and affected versions

This ensures the vulnerability is disclosed privately to maintainers and can be
fixed before public disclosure. You will receive updates on the advisory as it
is triaged and resolved.

If you are unable to use GitHub's reporting, email the maintainer directly.

## Security Design

### Key Security Properties

- **Encryption at rest via CSP services**: Sensitive variables and VCS tokens
  are stored in PostgreSQL and protected by database encryption-at-rest (e.g.
  RDS encryption, Cloud SQL encryption, Azure Database encryption). State files
  are stored in object storage and protected by object store encryption-at-rest
  (S3 SSE, Azure Storage encryption, GCS default encryption). This is the
  recommended baseline.
- **Optional application-layer encryption**: fourteen credential columns, and
  optionally state objects, can additionally be envelope-encrypted before they
  reach Postgres or the bucket (`encryption.enabled`, off by default). It covers
  the one thing provider encryption does not — a logical `pg_dump`, which a
  backup file, a migration job, or anyone holding the database URL can read. See
  [Encryption at Rest](docs/encryption-at-rest.md).
- **Audit log**: every API request is recorded, and no API route can change the
  rows. That makes it trustworthy where the database is well protected; it is
  **not** a replacement for a log indexer configured to handle audit logs, which
  is where tamper evidence, independent retention and estate-wide correlation
  live. The trail is emitted on a dedicated `terrapod.audit` logger so it can be
  routed to one.
  For filesystem-backed storage, enable volume encryption at the infrastructure
  level.
- **Session-based auth**: Web sessions are server-side (Redis) with 12-hour
  sliding TTL. Revoking a session takes effect instantly.
- **API tokens**: Long-lived tokens for CLI and automation are SHA-256 hashed
  at rest. Only the raw token value is returned once at creation time.
  Configurable max TTL via `auth.api_token_max_ttl_hours`.
- **Label-based RBAC**: Hierarchical workspace permissions (read/plan/write/admin); the presets expand to fine-grained `resource:verb` capabilities for precise scoping (#585)
  with label-based access control. No teams — labels replace teams entirely.
- **MFA delegated to IdP**: Terrapod never implements MFA directly. Your
  identity provider (Auth0, Okta, Azure AD) handles MFA enforcement.
- **RFC3339 timestamps**: All datetimes are timezone-aware UTC, serialized with
  trailing `Z`. No naive datetimes anywhere in the codebase.
- **Multi-replica safe**: No leader election. All background tasks coordinate
  via Redis-based distributed scheduler with mutual exclusion.
- **Certificate-based runner auth**: Runner listeners authenticate via
  Ed25519 certificates issued by the built-in CA after joining a pool with a token.

### Dependency Security

- Container images are scanned with Trivy for HIGH/CRITICAL CVEs, and the scan
  **blocks publication** — an image carrying a fixable HIGH/CRITICAL never
  becomes a published tag.
- `pip-audit` (Python) and `npm audit` (frontend) gate dependencies; Dependabot
  raises upgrade pull requests continuously.
- Static analysis via CodeQL and Semgrep with OWASP Top 10 and custom project rules.
- Dynamic application security testing via Nuclei with custom templates — run
  on demand against a live stack, **not** in CI, because no CI job stands one
  up. Treat it as a tool a maintainer reaches for, not a gate every change passes.

**If you gate on HIGH/CRITICAL CVEs, read the [CVE policy](docs/cve-policy.md).**
It states exactly what the image gate guarantees, the honest limits of
`ignore-unfixed` (a vulnerability becomes visible to the gate when a fix ships,
which may be after disclosure — we answer that with roughly weekly releases, not
a lower bar), why a scan of an older release legitimately reports findings a
newer one has already fixed, and the reasoning behind every entry in the
accepted-risk register. Those suppressions are local to our pipeline and
suppress nothing in your scanners, so each is written to be evaluated — and
disagreed with — from outside the project.

### Release Artifact Provenance

Every release is cryptographically verifiable. Each container image and the
Helm chart are **keyless-signed with [cosign](https://github.com/sigstore/cosign)**
(via GitHub OIDC — no long-lived signing key), and each image carries an
**SBOM (SPDX)** attestation and a **SLSA build-provenance** attestation,
discoverable as OCI referrers on the image digest. SBOMs and a checksums file
are also attached to every GitHub Release.

Verify before deploying:

```zsh
# Image (or chart) signature — identity pinned to the release workflow's OIDC:
cosign verify ghcr.io/mattrobinsonsre/terrapod-api:vX.Y.Z \
  --certificate-identity-regexp '^https://github.com/mattrobinsonsre/terrapod/\.github/workflows/ci\.yml@refs/tags/v.*$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com

# SBOM + build provenance:
gh attestation verify oci://ghcr.io/mattrobinsonsre/terrapod-api:vX.Y.Z --repo mattrobinsonsre/terrapod
```

Full verification details, the complete artifact list, and admission-time
enforcement patterns (e.g. Kyverno) are in
[Supply-chain Verification](docs/supply-chain-verification.md#verifying-terrapods-own-release-artifacts).
That guide also covers the *other* direction — how Terrapod verifies the
upstream terraform/tofu binaries and provider archives it caches against the
publisher's GPG-signed `SHA256SUMS`, with the runner re-verifying the
executable before it runs.

## Security Testing

Terrapod includes a three-layer security testing framework. The first two layers also run in CI on every change; the third needs a live deployment to point at, so it is run on demand:

| Layer | Tool | What it covers |
|-------|------|----------------|
| SAST | Semgrep | Source code analysis, OWASP Top 10, secrets detection, project-specific rules |
| Container scanning | Trivy | CVEs in Docker images (HIGH/CRITICAL) |
| DAST | Nuclei | Auth bypass, header injection, CORS, state endpoint security — **local only, needs a running stack** |

Run with:

```zsh
make pentest-sast     # Static analysis
make pentest-images   # Container image CVE scan
make pentest-dast     # Dynamic testing (requires running stack)
make pentest          # All three layers
```

## Security-Related Configuration

See the [Security Hardening Guide](docs/security-hardening.md) for production
hardening, including:

- TLS configuration (database, Redis, ingress)
- Authentication hardening (disable local auth, token TTL, SSO enforcement)
- Secrets management (Kubernetes Secrets, External Secrets Operator)
- Network policies (pod-to-pod traffic restriction)
- Pod Security Standards (namespace-level enforcement)
- Rate limiting (API and auth endpoint protection)
- Audit log retention and SIEM export
- Database and object storage hardening
- Runner isolation (dedicated nodes, security contexts)
- Backup strategy

See also the [Deployment Guide](docs/deployment.md) for general production
deployment guidance.
