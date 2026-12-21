# Support

Terrapod is free and open-source under [MPL-2.0](LICENSE). Every feature ships in
this repository: ephemeral Kubernetes runners, label-based RBAC, OPA policy sets,
the Terraform and Pulumi providers, `terrapod-mcp`, the registry, drift
detection. There is no paid tier, no licence key, and no feature held back.

The paid services below are for teams who would rather not carry the whole thing
in-house and are not looking for a six-figure platform contract. Most of the
difficulty is at the start, so they are weighted there.

## Community support

Bugs, feature requests and questions go in
[GitHub Issues](https://github.com/mattrobinsonsre/terrapod/issues). Include the
Terrapod version, the chart values that differ from the defaults, the engine and
its version, and the API or runner logs around the failure.

There is no response-time commitment. In practice it has been days rather than
weeks.

## What paying does not change

- **Which versions receive fixes.** The window in
  [versioning and support](docs/versioning-and-support.md) and
  [`SECURITY.md`](SECURITY.md) is identical for everyone. Security fixes are
  never held behind a paid tier, and no agreement extends a release line's life.
- **Which features you get.** All of them, to everyone, under MPL-2.0.
- **Whether a bug gets fixed.** Severity decides that.

## Who does the work

A team of senior DevOps and platform engineers who know the codebase. Work is
assigned per engagement and you are told who is on yours before it starts.

**This is not an incident response service.** There is no on-call rota and no
hour-scale response. If your platform is down and you need somebody inside the
hour, buy that from a supplier who sells it.

## One-off engagements

Prices are in US dollars and exclude VAT where applicable.

### Architectural review — $900

A written review of your intended deployment: state layout and migration path,
runner isolation and network topology, the RBAC model against your team
structure, and the engine versions you need to support.

Based on a questionnaire and one live session. Delivered as a document —
findings, risks ranked by blast radius, a recommended sequence — one week from
receipt of your answers.

### Migration assessment — $3,000

An inventory of your existing workspaces and state, the order they should move
in, what breaks on the way, which parts of your current setup have no Terrapod
equivalent, and a worked estimate.

Output is a migration plan and a risk register. Credited in full against a
migration sprint booked within 90 days.

### Migration sprint — $15,000

Two weeks: runner deployment on your Kubernetes, state migration for an agreed
set of workspaces, RBAC and policy configuration, and validation of the migrated
workspaces against real plans.

The fixed fee covers up to **25 workspaces**, **2 GB of total state**, one VCS
provider and one cloud identity integration. Beyond that is time and materials at
the review rate, agreed before work starts.

An assessment is a prerequisite unless your estate is already documented to that
standard.

## Ongoing support

| | **Subscription** | **Supported** |
|---|---|---|
| | $350 / month | $1,500 / month |
| Private channel | yes | yes |
| Reports triaged ahead of the community queue | yes | yes |
| Reply to a written question | no commitment | **within two business days** |
| Standing call | no | **monthly, 60 minutes** |
| Advisory included | none | up to 4 hours per month |
| Architecture, upgrade and security review | annual | quarterly |
| Minimum term | **none** | **none** |
| Availability | open | **four at a time** |

### Subscription — $350 per month

A private channel, so an escalation need not start as a public issue, and your
reports read before the community queue. No response-time commitment.

No bundled advisory hours. Advisory and review work is available at the rates
above, billed as used.

Annual prepay $3,750.

### Supported — $1,500 per month

- A reply to any written question **within two business days**. A reply means
  somebody engaging with the question, not a resolution, and two business days is
  a ceiling rather than a target
- A **standing 60-minute call each month**, at a time agreed with you, whether or
  not anything is urgent
- Quarterly architecture, upgrade and security reviews
- Up to four hours a month of advisory beyond the call. Unused hours do not roll
  over

Four at a time, so that the reply commitment is one that can be kept. Ask about
availability before planning around it.

Annual prepay $16,500, refundable pro rata.

## Sponsored features and provider bridges — from $4,500

An authentication hook, a provider bridge, or a bug fixed to a date you can plan
around.

**Everything produced is merged upstream under MPL-2.0.** Sponsorship buys
priority and a delivery date, not exclusivity. There is no arrangement under
which sponsored code stays private. Scope and price are agreed per piece of work.

## Leaving

No minimum term on any plan, no notice period, no exit fee, and nothing renews
unless you choose it. Cancel at the end of any month.

Terrapod is MPL-2.0 and every feature is in the public repository, so nothing
stops working when an agreement ends. Nothing phones home, no licence expires,
and any competent platform engineer can pick it up.

## Contact

- Email: mattrobinsonsre@gmail.com
- LinkedIn: [matthew-robinson-15b535b9](https://www.linkedin.com/in/matthew-robinson-15b535b9)

For a Statement of Work, slot availability or a scoping call, either is fine.
Include your estate size, your current platform and your target timeline.
