# Support

Terrapod is free and open-source under [MPL-2.0](LICENSE). Every feature ships in
this repository: ephemeral Kubernetes runners, label-based RBAC, OPA policy sets,
the Terraform and Pulumi providers, `terrapod-mcp`, the registry, drift
detection. There is no paid tier, no licence key, and no feature held back.

The paid work below is for teams who would rather not carry the whole thing
in-house and are not looking for a six-figure platform contract. Most of the
difficulty is at the start, so that is where it is weighted.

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

**I do.** I started Terrapod in February 2026, I have written the large majority
of it, and I release it weekly — the commit history is public, so check it before
you spend anything. What you are buying is somebody who can tell you in an
afternoon what would take a stranger a week of reading the code.

That is also the limit of it, and it is better said than discovered. This is not
a support desk, there is no on-call rota, and work here is scheduled rather than
paged. Where an engagement needs more hands than mine I bring in a senior
platform engineer I have worked with, and you are told who before it starts. When
I cannot take something on, you are told that too — a booked session moves rather
than quietly slipping.

## If Terrapod is down, you can still ship

Terrapod orchestrates changes; it does not sit in the path of the infrastructure
it changes. Your code is in your VCS. Your state is in your own object storage as
ordinary `.tfstate`. The engine is the stock `tofu` or `terraform` binary,
unforked.

So when Terrapod is unavailable you lose the run queue, the UI, the policy gate,
drift detection and the audit trail. You do not lose the ability to apply. An
engineer with the repository, the bucket and cloud credentials can make the
change by hand, and [break-glass state recovery](docs/disaster-recovery.md) is
the documented procedure. Read it before you need it, because it has real
prerequisites:

- **The variables**, which live in the database rather than the bucket. If the
  database is what failed, that means restoring a backup of it or re-supplying
  them by hand.
- **Cloud credentials that work from outside the cluster.** Workload identity is
  tied to the runner's ServiceAccount, so break-glass needs another route in.
- **The key-encryption key, if you have turned on application-layer state
  encryption.** With it on, the objects in your bucket are ciphertext and the
  bucket alone is not enough.
- **An agreement about who is applying**, because there is no state locking while
  you are outside the platform.

`state/index.yaml` maps each workspace to its current state file, so the right
one can be found without the database. It is best-effort by design — a failed
update is logged rather than failing the write — so treat it as a shortcut and
fall back to listing the workspace's own directory.

An outage still costs you. A blocked platform team blocks every team queued
behind it, and that is real money in salary-hours even though no customer
notices. What it does not need is standby: this failure mode bites during the
working day, because that is when people are trying to ship, so a rota would
mostly bill for hours in which nothing is being lost.

## One-off work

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

Four weeks elapsed, worked **alongside one of your engineers** rather than
instead of them: runner deployment on your Kubernetes, state migration for an
agreed set of workspaces, RBAC and policy configuration, and validation of the
migrated workspaces against real plans.

Paired deliberately. At the end your own engineer has done it once with me beside
them, which is worth more than having watched me do it — it is the difference
between a platform your team runs and one they inherited.

The fixed fee covers up to **25 workspaces**, **2 GB of total state**, one VCS
provider and one cloud identity integration. Beyond that is time and materials at
the hourly rate below, agreed before work starts.

An assessment is a prerequisite unless your estate is already documented to that
standard.

## Sponsored features and provider bridges — from $4,500

An authentication hook, a provider bridge, or a bug fixed to a date you can plan
around.

**Everything produced is merged upstream under MPL-2.0.** Sponsorship buys
priority and a delivery date, not exclusivity. There is no arrangement under
which sponsored code stays private. Scope and price are agreed per piece of work.

## Scheduled time

Neither of these is standby. You book them; I am not sitting waiting for a call.
That is what makes them commitments I can keep.

### A standing hour — $350 per month

- **A 60-minute session each month**, at a time agreed with you, whether or not
  anything is urgent. It is in the diary and it happens.
- **A private channel**, so a question need not start as a public issue.
- **Your deployment on file** — engines, storage backend, cloud, scale, agent
  pool topology, what you have changed from the defaults — kept current, so a
  question starts from a known deployment rather than twenty of mine.
- **A written note on each minor release**: what in it touches your deployment,
  what to do about it, and what to ignore. Release notes tell everyone what
  changed; this tells you which of it is yours.
- Advance warning of a deprecation or breaking change that affects you
  specifically.

No response-time commitment between sessions. If you are blocked and the next
session is three weeks away, buy hours.

No minimum term. Cancel at the end of any month.

### Hours, booked ahead — $1,750 for ten

Ten hours of my time, used within six months, booked at least three business days
in advance. Diagnosis, pairing, a review, a second opinion on a migration, or
somebody on the call while you cut over.

Unused hours are refunded at the end of the six months.

## Leaving

No minimum term on anything above, no notice period, no exit fee, and nothing
renews unless you choose it.

Terrapod is MPL-2.0 and every feature is in the public repository, so nothing
stops working when an agreement ends. Nothing phones home and no licence expires,
so the decision to stop buying support is separate from the decision to keep
running it.

## Contact

- Email: mattrobinsonsre@gmail.com
- LinkedIn: [matthew-robinson-15b535b9](https://www.linkedin.com/in/matthew-robinson-15b535b9)

Either is fine for a scoping call. Include your estate size, your current
platform and your target timeline.
