# Inbound OIDC federation

Let a CI pipeline authenticate to Terrapod with the OIDC token its own platform already
mints for it, instead of a long-lived API token stored as a secret.

This is the **inbound** direction. It is the inverse of
[per-workspace cloud identity](cloud-identity.md), which is Terrapod *publishing* an
issuer so a cloud can federate to it. The two are constantly confused, so:

| | direction | who verifies | configured in |
|---|---|---|---|
| [Cloud identity](cloud-identity.md) | **outbound** — Terrapod publishes an issuer | your cloud | `auth.oidc_issuer` |
| This page | **inbound** — Terrapod accepts tokens | Terrapod | `oidc_trust` + trust policies |

Nothing here is on by default. A deployment that declares no issuer accepts no federated
token, and declaring an issuer still grants nothing until a policy names a principal.

## What it replaces

A pipeline that publishes a module, queues a run, or updates a variable needs a Terrapod
credential. Without this, that is an API token pasted into a CI secret: long-lived,
copyable, and rotated by whoever remembers. With this, the pipeline presents the token its
platform mints for that job — short-lived, scoped to the job, and never stored anywhere.

## The two halves, and why they are separate

**The issuer list is Helm configuration.** Adding one is adding a root of trust: it says
this deployment will believe tokens signed by that issuer. That is an operator's act, not
an API call, and there is deliberately no endpoint that changes it.

```yaml
api:
  config:
    oidc_trust:
      issuers:
        github-actions:
          issuer_url: https://token.actions.githubusercontent.com
          audience: https://terrapod.example.com
```

`audience` is what Terrapod demands in the token's `aud`. Pick a value that names *this
deployment* — the pipeline asks its platform for a token with that audience, and a token
minted for anything else is refused. Reusing a value another system also accepts is how a
token intended for one place becomes usable in another.

**A policy under an already-trusted issuer is ordinary data**, managed through the API, the
provider or MCP, because it names a pipeline inside an organization you have already
chosen to federate with.

```hcl
resource "terrapod_oidc_trust_policy" "release" {
  name   = "release-publisher"
  issuer = "github-actions"

  conditions = {
    repository_id = "123456"
    ref           = "refs/heads/main"
  }

  pinned_roles = ["registry-publisher"]
}
```

## Conditions are the whole control

Every condition must hold, and each is matched by **exact equality** — never a pattern, so
there is no value meaning "any". A claim the presented token does not carry **refuses**.

That is the opposite of how login claim mapping works, where an absent claim skips its rule
and any one matching rule grants. Do not reason about one from the other: a trust policy
*is* the authentication, so it combines with AND and fails closed.

So a policy is exactly as narrow as the claims it names. Two consequences worth stating
before you write one:

- **Name claims that identify the pipeline, not its organization.** A condition on an
  organization every repository shares grants every one of them.
- **Prefer an id to a name.** A repository can be deleted and its name re-created by
  somebody else; `repository_id` cannot.

`pinned_roles` is the exchanged token's **ceiling**, not an addition to anything. A
platform role (`admin`, `audit`) is refused: a pipeline that can administer the platform
can rewrite the trust that granted it, which is a loop no condition can close.

## Exchanging the token

One request, and the presented token is the credential — there is no Terrapod credential to
hold yet, which is the point.

```sh
curl -sS -X POST "$TERRAPOD_HOST/api/v1/auth/oidc-exchange" \
  -H 'Content-Type: application/vnd.api+json' \
  --data @- <<JSON
{"data": {"attributes": {"token": "$CI_OIDC_TOKEN"}}}
JSON
```

The response carries the token once, with its expiry and the roles it was pinned to:

```json
{"data": {"type": "authentication-tokens", "id": "at-...", "attributes": {
  "token": "...", "expires-at": "2026-01-01T01:00:00Z",
  "pinned-roles": ["registry-publisher"], "policies": ["release-publisher"]}}}
```

**Every refusal answers `401` with the same body**, whatever went wrong — a malformed
token, an issuer this deployment does not declare, a signature that does not verify, no
matching policy. That is deliberate: distinguishing them would tell anyone who can reach
the API which issuers are declared and which principals are trusted. The reason is in the
API log, where an operator can read it.

So when a pipeline is refused, diagnose from the deployment side rather than from the
response. Two fields answer most cases, and both are on the policy: `issuer-declared` is
false when the chart no longer declares that issuer, and `enabled` is false when somebody
turned the policy off on purpose.

## Per provider

The mechanism is generic — an issuer and a claim matcher covers every platform that issues
OIDC tokens, with no per-provider code anywhere in Terrapod. What differs is the claims
each one puts in the token, so this section is the only per-provider part.

### GitHub Actions

Issuer `https://token.actions.githubusercontent.com`. The job needs `id-token: write`.

```yaml
permissions:
  id-token: write
steps:
  - id: tok
    run: |
      echo "token=$(curl -sS -H "Authorization: bearer $ACTIONS_ID_TOKEN_REQUEST_TOKEN" \
        "$ACTIONS_ID_TOKEN_REQUEST_URL&audience=https://terrapod.example.com" \
        | jq -r .value)" >> "$GITHUB_OUTPUT"
```

Useful claims: `repository_id` (immutable — prefer it to `repository`), `ref`,
`environment`, `workflow_ref`, `job_workflow_ref`, `actor`. The `sub` is composite and
documented by GitHub; conditioning on the discrete claims is clearer than parsing it.

### GitLab CI

Issuer is your GitLab instance's URL. The token arrives in a job-defined ID token.

Useful claims: `project_id` (immutable), `ref`, `ref_type`, `environment`,
`user_login`, `namespace_id`.

### Others

Buildkite, CircleCI and any other platform that issues OIDC tokens work the same way:
declare the issuer, read which claims it publishes, and condition on the ones that identify
the pipeline rather than the account. No Terrapod change is needed for a new platform.

### Terrapod itself (`self`)

A run can exchange the token **this** deployment signed for an API token, so it can call back
with roles you pinned instead of carrying a long-lived one. `self` is the one issuer name
that is not in the `issuers` map, and its token is verified **in process** against the key
set this deployment publishes.

That is not an optimisation. A pod cannot fetch its own discovery document — egress permits
5432, 6379, 443 and 53 only, API-to-API is not an admitted ingress peer, and the public
hostname commonly resolves to loopback inside the cluster — so the ordinary path would hang
or fail on a token Terrapod can verify from memory. It also means self-trust is the one form
that works when your issuer is not publicly reachable, which is the limitation the last
section of this page describes.

It needs **both** of these, and neither implies the other:

| | why |
|---|---|
| `api.config.auth.oidc_issuer.enabled` | with no issuer published there are no self-signed tokens, so the grant would have no subject |
| `api.config.oidc_trust.self_trust` | the operator's switch. Writing a policy is RBAC-governed; turning on a trust root is the chart's |

**The issuer and the audience are one fixed value, and it is not a URL.** A self token
carries `urn:terrapod:self` as both its `iss` and its `aud`, so it says exactly one thing:
this deployment, for itself.

That is the whole security control. A run's identity token for a cloud carries its *cloud
target's* audience — `sts.amazonaws.com`, say — so a token minted for AWS can never satisfy
this, and neither can anything else a cloud holds. It is the same shape as
`sts.amazonaws.com` itself, or Azure's `api://AzureADTokenExchange`: the relying party names
itself, and that name is not somewhere you fetch from.

Three things follow, and they are the reason it is fixed rather than configured:

- **Nothing to choose means nothing to choose wrongly.** This used to be an audience string
  an operator supplied. The value did no work beyond being equal to itself, and inventing
  one meant you could pick an audience a cloud also accepts and silently re-open the hole
  the check exists to close.
- **It cannot collide with a declared issuer**, because an `issuers` entry must have an
  `https://` URL. So declaring this deployment's own public URL as an ordinary issuer is
  simply a different issuer, with no interaction with `self` and no precedence to reason
  about.
- **It needs no reachability.** A self token is never sent anywhere; the only thing that
  validates it is Terrapod, in process, against the key set it already publishes.

A run obtains one through the catalogue it already has. The key name is yours; only the
value is fixed:

```yaml
api:
  config:
    auth:
      oidc_issuer:
        enabled: true
        audiences:
          terrapod-self: ["urn:terrapod:self"]
    oidc_trust:
      self_trust: true
```

The token then appears at `<token dir>/terrapod-self/token` alongside the run's cloud ones,
and that is what you exchange.

Condition a `self` policy on a claim that tells runs apart (`workspace_id`, `agent_pool_id`
or `sub`). A policy matching only "a token from this deployment" would grant its roles to
every run, and is refused for that reason. Both halves are checked at the exchange as well as
when you write the policy, so turning `self_trust` off stops an existing policy working — the
same way removing an issuer does.

## What this does not fix, stated plainly

**Verifying a federated token needs outbound reach to the issuer.** Terrapod fetches the
issuer's discovery document and its JWKS, because that fetch is how it learns which keys to
trust. Terrapod optimises for outbound-only networking, so that is consistent with the rest
of the product — but an installation whose API cannot reach the issuer at all **cannot use
this** for an external pipeline, and a long-lived API token remains its answer there. There
is no air-gapped variant for an external issuer, because there is no way to verify a
signature from an issuer you cannot fetch keys from.

`self` is the exception, and the only one. A token this deployment signed is verified in
process against the key set it publishes, so self-trust needs no reach at all — which is why
an air-gapped installation can still replace its runs' long-lived API tokens even though it
cannot federate with anything outside.

**An exchanged token is bounded by RBAC, not by workspace.** It reaches whatever its pinned
roles reach. Scoping an exchange to a single workspace, or to plan-only, is not built.

**Narrowing a policy is not a revocation.** It applies to the next exchange; tokens already
minted keep their roles until they expire. Where that matters, keep the exchanged lifetime
short — it is capped by `auth.service_token_max_ttl_hours`.
