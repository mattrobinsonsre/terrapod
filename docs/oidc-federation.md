# Inbound OIDC federation

Let a CI pipeline authenticate to Terrapod with the OIDC token its own platform already
mints for it, instead of a long-lived API token stored as a secret.

This is the **inbound** direction. It is the inverse of
[per-workspace cloud identity](cloud-identity.md), which is Terrapod *publishing* an
issuer so a cloud can federate to it. The two are constantly confused, so:

| | direction | who verifies | configured in |
|---|---|---|---|
| [Cloud identity](cloud-identity.md) | **outbound** — Terrapod publishes an issuer | your cloud | `auth.oidc_issuer` |
| This page | **inbound** — Terrapod accepts tokens | Terrapod | `oidc_trust` + grants |

Nothing here is on by default. A deployment that declares no issuer accepts no federated
token, and declaring an issuer still grants nothing until a grant names a principal.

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

**A grant under an already-trusted issuer is ordinary data**, managed through the API, the
provider or MCP, because it names a pipeline inside an organization you have already
chosen to federate with.

```hcl
# The issuer list is the one half Terraform cannot manage, so look the name up
# rather than typing it into the grant. A name that is not declared fails the
# PLAN, which matters because the API accepts a grant naming an undeclared
# issuer and that grant then simply never matches -- a mistake with no symptom
# until a pipeline cannot authenticate.
data "terrapod_oidc_issuer" "github" {
  name = "github-actions"
}

resource "terrapod_oidc_grant" "release" {
  name = "release-publisher"

  # Taken from the data source rather than repeated as a literal, so the grant
  # cannot name something the lookup did not find.
  issuer = data.terrapod_oidc_issuer.github.name

  conditions = {
    repository_id = "123456"
    ref           = "refs/heads/main"
  }

  roles = ["registry-publisher"]
}

# What the pipeline must be configured to request, read off the deployment
# rather than copied out of someone's values.yaml.
output "audience_to_present" {
  value = data.terrapod_oidc_issuer.github.audience
}
```

Referencing the data source is doing real work: it makes the dependency explicit,
so removing the issuer from the chart breaks the plan instead of leaving a grant
that exists and never matches. A literal `issuer = "github-actions"` applies
cleanly either way.

To enumerate them instead -- a dashboard output, a `for_each` over every trusted
issuer -- use the plural, which takes no arguments:

```hcl
data "terrapod_oidc_issuers" "trusted" {}

output "trusted_issuers" {
  value = data.terrapod_oidc_issuers.trusted.names
}
```

A deployment that declares none is the normal default, so `names` comes back as
an empty list rather than null and `contains()` over it answers `false`.

## Why it is called a grant

A workload identity **assumes a grant** to obtain a short-lived API token. The name is
deliberate, because the obvious alternative inverts a relationship you probably already
hold.

AWS and Vault agree with each other that a *role* is the assumable thing and a *policy* is
the permission unit. Terrapod's `Role` plays the part both of them call a policy — it is
the permission unit you attach — so calling this object a trust policy made it sound like
the permissions rather than the thing you assume to get them.

The nearest prior art is **HashiCorp Vault's JWT auth role**: it binds claims and confers
token policies, exactly as a Terrapod grant binds conditions and confers roles.

| Vault JWT auth | AWS | Terrapod |
|---|---|---|
| role | role | **grant** |
| `bound_claims` | trust policy `Condition` | `conditions` |
| `token_policies` | the role's attached policies | `roles` |
| `role=` at login | `RoleArn` in the request | the grant the caller names |
| `token_ttl` on the role | a fixed one-hour default | `token-ttl-seconds` on the grant |
| `token_max_ttl` on the role | `MaxSessionDuration` on the role | `token-max-ttl-seconds` on the grant |
| `ttl` at login | `DurationSeconds` in the request | `duration-seconds` in the request |

The three duration rows follow Vault rather than AWS: the grant carries both the default
and the ceiling, because the operator who wrote the grant is better placed than the
pipeline to decide how long its credential lives. See
[How long an exchanged token lasts](#how-long-an-exchanged-token-lasts).

The one deliberate divergence from both is that a requested duration above the grant's
ceiling is **clamped** rather than refused — AWS refuses it — because the exchange answers
every refusal with one indistinguishable message and refusing would disclose the ceiling to
an unauthenticated caller.

## Conditions are the whole control

Every condition must hold, and each is matched by **exact equality** — never a pattern, so
there is no value meaning "any". A claim the presented token does not carry **refuses**.

That is the opposite of how login claim mapping works, where an absent claim skips its rule
and any one matching rule grants. Do not reason about one from the other: a grant *is* the
authentication, so it combines with AND and fails closed.

So a grant is exactly as narrow as the claims it names. Two consequences worth stating
before you write one:

- **Name claims that identify the pipeline, not its organization.** A condition on an
  organization every repository shares grants every one of them.
- **Prefer an id to a name.** A repository can be deleted and its name re-created by
  somebody else; `repository_id` cannot.

`roles` is the exchanged token's **ceiling**, not an addition to anything. A detached token
resolves no live roles at all, so what the grant names is the whole of its authority.

**A grant may confer any role, `admin` included.** Federating into an administrator role is
how a pipeline provisions the platform it runs on, and is what AWS and Vault both allow. Be
clear about what it means: a pipeline holding `admin` can rewrite the very grant that
conferred it, and no condition closes that loop. What bounds it is the pair this feature
already has -- only a platform admin may write a grant, and the grant's conditions decide
which workload may assume it. So condition an admin grant tightly, on a claim no other
pipeline satisfies.

An earlier release refused `admin` and `audit` outright. That was the wrong answer to a real
risk: an operator who needs an admin pipeline and cannot have one puts a static admin token
in a CI secret instead, which does not expire, is bound to no repository or branch, and
leaves no issuer in the audit trail.

## Exchanging the token

One request, and the presented token is the credential — there is no Terrapod credential to
hold yet, which is the point. **The caller names the grant it is assuming**, the way AWS
takes a `RoleArn` and Vault takes `role=`:

```sh
curl -sS -X POST "$TERRAPOD_HOST/api/v1/auth/oidc-exchange" \
  -H 'Content-Type: application/vnd.api+json' \
  --data @- <<JSON
{"data": {"attributes": {"token": "$CI_OIDC_TOKEN", "grant": "release-publisher"}}}
JSON
```

The response carries the token once, with its expiry, the roles it is pinned to, and the
grant it was issued under — so the job's own log records that rather than leaving an
operator to re-derive it:

```json
{"data": {"type": "authentication-tokens", "id": "at-...", "attributes": {
  "token": "...", "expires-at": "2026-01-01T01:00:00Z",
  "roles": ["registry-publisher"], "grant": "release-publisher"}}}
```

### From Terraform or OpenTofu, without doing it yourself

A `provider "terrapod"` block can assume the grant for you, so a pipeline that
runs `tofu apply` needs no Terrapod token at all:

```hcl
provider "terrapod" {
  hostname = "terrapod.example.com"

  oidc_grant      = "release-publisher"
  oidc_token_file = "/var/run/secrets/oidc/token"
}
```

`oidc_grant` is the grant's name — what `role_arn` is to AWS's
`assume_role_with_web_identity`. Every setting falls back to an environment
variable (`TERRAPOD_OIDC_GRANT`, `TERRAPOD_OIDC_TOKEN_FILE`,
`TERRAPOD_OIDC_TOKEN`), so a pipeline template that sets them once leaves only
`oidc_grant` to write.

Prefer `oidc_token_file` where the platform writes one. The token then never
passes through Terraform configuration or state, and most CI platforms write a
file precisely so it does not have to.

`oidc_duration` is optional and in seconds; omitting it takes the grant's own
default. A value above the grant's maximum is clamped rather than refused, for
the reason given below — so read the expiry rather than assuming you got what
you asked for.

**`token` and `oidc_grant` are mutually exclusive and setting both is refused.**
They are two ways to obtain the same credential, so one of them would silently
do nothing, and which one is not a thing a practitioner should have to know.

Two things are deliberately *not* conflicts. An exported `TERRAPOD_TOKEN` is
not, because every Terrapod run exports one and federating from inside a run is
an ordinary thing to want. And an exported `TERRAPOD_OIDC_GRANT` does not by
itself force the exchange — **setting the `oidc_grant` attribute is the
decision**, and the variables only fill in its details once that decision is
made. Otherwise a pipeline that exports the variable for some steps would force
the exchange on a step that meant to use a static token.

Pulumi gets the same four settings from the bridge, as `oidcGrant`,
`oidcToken`, `oidcTokenFile` and `oidcDuration`.

### Naming the grant can only narrow

Naming one **selects** among what the presented token already satisfies; it can never
widen anything. The named grant must still be for that token's issuer, must still be
enabled, and every one of its conditions must still hold — so a caller naming a grant it
does not satisfy is refused exactly as if it had named nothing at all.

Requiring the name is what makes that true. The alternative — accepting a token and
merging the roles of *every* grant it happens to satisfy — gives a subject satisfying two
the union of both: a set nobody wrote down, which widens on its own the moment a new grant
is added that an existing pipeline also matches. Both prior arts make the caller name one,
and this follows them.

### Refusals

**Every refusal of a presented token answers `401` with the same body** —
`The presented token was not accepted` — whatever went wrong: a malformed token, an issuer
this deployment does not declare, a signature that does not verify, no grant of that name,
a grant belonging to another issuer, one that is disabled, or one whose conditions do not
hold. That is deliberate: distinguishing them would tell anyone who can reach the API which
issuers are declared and which principals are trusted. The reason is in the API log, where
an operator can read it.

A request that omits `token` or `grant` is the one exception, answering `422` with
`token: required` or `grant: required`. That describes the shape of the request rather than
this deployment's trust configuration, so it discloses nothing — and a client that sent the
wrong body otherwise has no way to tell.

So when a pipeline is refused, diagnose from the deployment side rather than from the
response. Two fields answer most cases, and both are on the grant: `issuer-declared` is
false when the chart no longer declares that issuer, and `enabled` is false when somebody
turned the grant off on purpose.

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
| `api.config.auth.oidc_issuer.enabled` | with no issuer published there are no self-signed tokens, so there would be no subject to assume anything |
| `api.config.oidc_trust.self_trust` | the operator's switch. Writing a grant is RBAC-governed; turning on a trust root is the chart's |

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

Condition a `self` grant on a claim that tells runs apart (`workspace_id`, `agent_pool_id`
or `sub`). A grant matching only "a token from this deployment" would confer its roles on
every run, and is refused for that reason. Both halves are checked at the exchange as well as
when you write the grant, so turning `self_trust` off stops an existing grant working — the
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

**Narrowing a grant is not a revocation.** It applies to the next exchange; tokens already
minted keep the roles and the lifetime they were issued with until they expire. Where a
narrowing has to take effect sooner than that, delete the token.

## How long an exchanged token lasts

Three tiers, all in **seconds**, mirroring Vault's JWT auth role — which is the nearest
prior art for a grant-shaped object. AWS's equivalents are a fixed one-hour default and the
role's `MaxSessionDuration`.

| tier | where | omitted means |
|---|---|---|
| platform maximum | `auth.service_token_max_ttl_hours` (Helm) | — |
| grant ceiling | `token-max-ttl-seconds` on the grant | inherit the platform maximum |
| grant default | `token-ttl-seconds` on the grant | one hour, bounded by the grant ceiling |
| request | `duration-seconds` on the exchange | take the grant's default |

Resolved at the exchange, in that order:

```
grant_max = min(grant.token_max_ttl_seconds or platform_max, platform_max)
default   = min(grant.token_ttl_seconds   or 3600,           grant_max)
issued    = min(requested                 or default,        grant_max)
```

**A grant can only ever shorten.** The write boundary refuses a default above the grant's
own ceiling, and a ceiling above the platform maximum, each with a message naming the
field. The exchange then clamps again — not as belt-and-braces, but because a per-token
lifespan takes precedence over a token kind's cap, so without it a row written straight
into the database could mint a token outliving the maximum an operator set.

Nothing is copied into the grant when it is written. Lowering
`auth.service_token_max_ttl_hours` therefore shortens every grant that inherits it, rather
than only the ones created afterwards.

**Seconds, not hours, and that is a change from how a token's lifetime has been expressed
until now.** An hour floor on a credential that exists to be short-lived is the problem
rather than a constraint to design around, so the grant fields are second-granular and
`api_tokens` carries a seconds column alongside its hours one.

**A requested duration above the grant's ceiling is clamped, not refused.** That diverges
from AWS deliberately: every refusal of a presented token is one indistinguishable message,
so refusing a long request would tell an unauthenticated caller what the ceiling is. The
caller reads `expires-at` from the response to see what it was actually given, and learns
nothing about the limit.

**To hand a grant back to the deployment default**, send the attribute as an explicit
`null`. Omitting it on a `PATCH` leaves the stored value standing, which is the difference
between "leave this alone" and "clear it" — and `0` is refused as a lifetime, so it is not
the clear signal.
