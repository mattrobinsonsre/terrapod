# Support

Terrapod is free and open-source under [MPL-2.0](LICENSE), and most teams run
it without ever needing this page.

Every feature ships in this repository: ephemeral Kubernetes runners,
label-based RBAC, OPA policy sets, the Terraform and Pulumi providers,
`terrapod-mcp`, the registry, drift detection. There is no paid tier, no licence
key, and no feature held back.

It exists for the teams in between: you would rather not carry the whole thing
in-house, and you are not looking for a six-figure platform contract either.

**Most of the difficulty is at the start.** Getting state across, deciding how
workspaces map to your repositories, working out an RBAC model that matches how
your team is actually organised -- that is where a migration stalls, and it is
where paying for a few days of someone who has done it before is worth more than
a year of anything else. After that, most teams need nothing, which is the
intended outcome rather than a disappointing one.

So the services below are front-loaded on purpose. The first needs nobody's
approval, the migration work is a one-off, and the ongoing subscription is there
if you grow into wanting it -- not a toll on using Terrapod.

## Community support, free

Bug reports and feature requests go in
[GitHub Issues](https://github.com/mattrobinsonsre/terrapod/issues). A report
that includes the Terrapod version, the chart values that differ from the
defaults, the engine and its version, and the API or runner logs around the
failure is usually enough to reproduce and fix; one that does not usually costs a
round trip to get there.

Questions about setup and architecture are welcome as issues too. There is no
response-time commitment on community support, and in practice it has been days
rather than weeks.

## What paying changes, and what it does not

Paid engagements buy **time and accountability**, never access. Specifically,
none of the following is affected by whether you have a commercial agreement:

- **Which versions receive fixes.** The support window in
  [versioning and support](docs/versioning-and-support.md) and
  [`SECURITY.md`](SECURITY.md) applies to everyone identically. Security
  fixes are never held behind a paid tier, and a paid agreement does not extend
  a release line's life.
- **Which features you get.** All of them, to everyone, under MPL-2.0.
- **Whether your bug gets fixed.** Severity decides that, not procurement.

What it does buy varies by plan and is set out below: a private channel and
priority triage at the lower end, a response-time commitment and scheduled
reviews at the higher one. Read the table rather than assuming an SLA -- only one
plan carries one.

## Who does the work

A team of senior DevOps and platform engineers who know the codebase. Work is
assigned per engagement, and you are told who is on yours before it starts.

**This is not an incident response service, and nothing here is priced as
one.** There is no on-call rota and no hour-scale response. If your platform is
down and you need somebody inside the hour, buy that from someone who sells it;
saying so plainly now is cheaper for both of us than discovering it mid-incident.

What is on offer instead is unhurried access to people who know the code: a
question answered properly within a couple of days, and a standing slot in the
calendar for the Supported plan.

## Commercial services

Prices are in US dollars and exclude VAT where applicable.

### 1. Architectural review — $900

A written review of your intended Terrapod deployment: state layout and
migration path, runner isolation and network topology, the RBAC model against
your actual team structure, and the engine versions you need to support.

Delivered as a document you can circulate internally — findings, risks ranked by
blast radius, and a recommended sequence — based on a questionnaire and one live
session. Turnaround is one week from receipt of your answers.

This is the right starting point for most teams, and it is deliberately priced so
it needs nobody's sign-off.

### 2. Migration assessment — $3,000

For teams that have decided to move and need a plan specific enough to resource.

Covers an inventory of your existing workspaces and state, the order they should
move in, what breaks on the way, which parts of your current setup have no
Terrapod equivalent, and a worked estimate. The output is a migration plan and a
risk register, not a proposal.

Credited in full against a migration sprint booked within 90 days, so the
assessment costs nothing if you go ahead.

### 3. Migration sprint — $15,000 fixed, scoped

A two-week engagement covering runner deployment on your Kubernetes, state
migration for an agreed set of workspaces, RBAC and policy configuration, and
validation of the migrated workspaces against real plans.

The fixed fee covers up to **25 workspaces** and **2 GB of total state**, one
VCS provider, and one cloud identity integration. Beyond that is time and
materials at the review rate, agreed before any of it starts. State migration is
where migrations go wrong, so the boundary is explicit rather than discovered
halfway through.

A migration assessment is a prerequisite unless your estate is already
documented to that standard.

## Ongoing support

Two plans, and they differ by what is **promised** rather than by discount. The
expensive part of support is a commitment to get back to you by a particular
time, because reserving the capacity to honour it has a cost whether or not you
use it. The cheaper plan carries no such commitment, and is priced accordingly.

| | **Subscription** | **Supported** |
|---|---|---|
| | $350 / month | $1,500 / month |
| Private channel | yes | yes |
| Your reports triaged ahead of the community queue | yes | yes |
| Reply to a written question | no commitment | **within two business days** |
| Standing call | no | **monthly, 60 minutes** |
| Advisory and troubleshooting included | none | up to 4 hours per month |
| Architecture, upgrade and security review | annual check-in | quarterly |
| Minimum term | **none** | **none** |
| Availability | open | **four slots** |
| Cancel any time, slot released | yes | yes |

### Subscription — $350 per month

A private channel so an escalation does not have to start as a public issue, and
your reports looked at before the community queue. No response-time commitment:
in practice replies have been within a couple of days, but that is an
observation about the past rather than a promise about your question.

Deliberately **no bundled advisory hours**. Most subscribers need nothing in a
given quarter, and pre-paying for hours you will not use is how a support
contract comes to feel like a tax. Advisory and review work is available at the
rates above and billed as used.

**No minimum term, no notice period, no exit fee.** Cancel at the end of any
month and go back to self-serving; pick it up again later if you want to. An
annual prepay is available at $3,750 if your finance team prefers one invoice,
on the same cancellation terms pro rata.

### Supported — $1,500 per month

For organisations that have grown into needing commercial accountability rather
than goodwill:

- A **reply to any written question within two business days**, which is a
  commitment rather than an observation
- A **standing 60-minute call each month**, at a time agreed with you, whether or
  not you have anything urgent. Most of the value turns out to be here
- Quarterly architecture, upgrade and security reviews
- Up to four hours a month of advisory and troubleshooting beyond the call.
  Unused hours do not roll over

A reply means somebody engaging with your question, not a resolution commitment,
and two business days is a ceiling rather than a target.

Limited to **four active plans**, because a response commitment that is spread
too thin is not one. Ask about availability before planning around it.

**No minimum term here either.** Cancel at the end of any month and the slot is
released -- which is also why a slot may come free when the page says there are
none, so it is worth asking. An annual prepay at $16,500 is available if one
invoice suits your finance team better, refundable pro rata if you leave.

## Sponsored features and provider bridges — from $4,500

Need a specific authentication hook, a provider bridge, or a bug fixed on a
timeline you can plan around? Sponsor the work directly.

**Everything produced is merged upstream under MPL-2.0 and available to
everyone.** Sponsorship buys priority and a delivery date; it does not buy
exclusivity, and there is no arrangement under which sponsored code stays
private. Scope and price are agreed per piece of work.

## If this arrangement ends

Easy to leave, on purpose. Partly because nobody should have to justify an
escape route before they have even started, and partly because a supplier who
needs a minimum term to keep your business is telling you something.

Commercially there is nothing to unwind: no minimum term on any plan, no notice
period, no exit fee, and nothing that renews unless you choose it. Cancel at the
end of any month.

Technically there is nothing to unwind either. Terrapod is MPL-2.0 and every
feature is in the public repository, so if an agreement lapses -- or you simply
want to stop -- nothing stops working, nothing phones home, no licence expires,
and your estate carries on exactly as it did. Any competent platform engineer can
pick it up, and the documentation is written on the assumption that they will
have to.

That is a guarantee a proprietary vendor is not in a position to offer, and it is
the main reason to be comfortable buying this from a supplier of this size.

## Getting in touch

- Email: mattrobinsonsre@gmail.com
- LinkedIn: [matthew-robinson-15b535b9](https://www.linkedin.com/in/matthew-robinson-15b535b9)

For a Statement of Work, retainer availability, or a scoping call, either is
fine. Please include your estate size, your current platform, and your target
timeline — it makes the first reply useful rather than a list of questions.
