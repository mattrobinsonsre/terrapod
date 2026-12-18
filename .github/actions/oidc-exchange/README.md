# Terrapod OIDC exchange

Exchange a GitHub Actions workflow's OIDC token for a short-lived Terrapod API token, so a
pipeline needs no long-lived credential in its secrets.

The operator side — declaring the issuer and writing the grant that decides which
pipelines are accepted and what roles they get — is under **OIDC Trust Policies** in
[the API reference](../../../docs/api-reference.md). This is only the client half.

## Use it

```yaml
jobs:
  publish:
    runs-on: ubuntu-latest
    permissions:
      id-token: write          # REQUIRED -- without it there is no token to exchange
    steps:
      - id: tp
        uses: mattrobinsonsre/terrapod/.github/actions/oidc-exchange@v2.0.0
        with:
          host: https://terrapod.example.com
          audience: https://terrapod.example.com
          grant: gh-publish
      - run: terrapod-publish provider ...
        env:
          TERRAPOD_TOKEN: ${{ steps.tp.outputs.token }}
```

`audience` must equal the `audience` the chart declares for this issuer. It is the only
input most callers set beyond `host`.

### Pinning

**Pin by commit SHA**, which is how this repository consumes all 169 of its own `uses:`:

```yaml
uses: mattrobinsonsre/terrapod/.github/actions/oidc-exchange@<sha> # v2.0.0
```

There is **no moving `v2` alias**, deliberately. The convention elsewhere is a major tag
re-pointed at each release; this repository's tags are immutable, and publishing a moving
tag while refusing to consume one would be inconsistent. So an exact release tag is the
readable form and a SHA is the strict one, and dependabot bumps either.

## Inputs

| input | required | |
|---|---|---|
| `host` | yes | Terrapod base URL. A trailing slash is fine. |
| `audience` | one of | Mint the workflow's OIDC token for this audience. |
| `token` | one of | Exchange a token you already hold, instead of minting one. Needs no `id-token: write`. |
| `retries` | no | Attempts per outbound call, default 3. Transient failures only. |

`audience` and `token` are mutually exclusive and one is required — a configuration that
could mean either is refused rather than resolved by precedence.

## Outputs

| output | |
|---|---|
| `token` | The API token. **Registered for log masking before it is written**, but still a secret — do not `echo` it. |
| `expires-at` | RFC3339, so a long job can tell whether it must exchange again. |
| `roles` | JSON array of the roles the token carries. Not a subset of anything — an exchanged token is detached, so these are the whole of its authority. |
| `grant` | The grant it was issued under, as the server reports it, so the job's own log records that rather than leaving an operator to re-derive it. |

## When it fails

**`No OIDC token is available to this job`** — the job is missing
`permissions: id-token: write`. This is the common one, and it is named rather than
surfaced as a null later.

**`Terrapod refused the token`** — the exchange was rejected. Terrapod's refusals are
deliberately indistinguishable, the same message whatever went wrong, so that a caller
cannot probe a deployment's trust configuration; this action does not pretend to diagnose
it. An operator can see the reason. The three things to check are that a policy matches
this pipeline's claims, that its issuer is still declared in the chart, and that the
audience minted here equals the one declared for that issuer.

Both outbound calls retry transient failures with backoff and **never** retry a
definitive 4xx.

## Why it has no dependencies

`@actions/core` is the conventional choice and would mean an `ncc` bundle committed to
`dist/`, plus a gate keeping it in step with source — a standing obligation, and a supply
chain, for a path that handles a credential. Everything needed from it here is two
documented workflow commands (`::add-mask::`, `$GITHUB_OUTPUT`) and `fetch`, which the
pinned runtime has natively. So there is no bundler, no `dist/`, no sync gate, and the
whole credential path is one readable file.

`scripts/docs-audit/check_action_runtime.py` holds that property, the pinned runtime, and
the versions named above.
