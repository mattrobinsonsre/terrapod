# Support

Terrapod is free and open-source under [MPL-2.0](LICENSE). Every feature ships in
this repository: ephemeral Kubernetes runners, label-based RBAC, OPA policy sets,
the Terraform and Pulumi providers, `terrapod-mcp`, the registry, drift detection.
There is no paid tier, no licence key, and no feature held back.

**There is also no support contract, and none is planned.** I work full time
elsewhere, so I cannot promise availability, and an agreement I cannot keep is
worse than no agreement. What follows is what support actually looks like, said
plainly enough that you can decide whether it is enough for you.

## Where to ask

Bugs, feature requests and questions go in
[GitHub Issues](https://github.com/mattrobinsonsre/terrapod/issues). Include the
Terrapod version, the chart values that differ from the defaults, the engine and
its version, and the API or runner logs around the failure.

There is no response-time commitment. In practice it has been days rather than
weeks, and a reproducible report with logs gets answered faster than a
description.

Security reports go through [`SECURITY.md`](SECURITY.md), not a public issue.

## Which versions get fixes

The window in [versioning and support](docs/versioning-and-support.md) and
[`SECURITY.md`](SECURITY.md) applies to everyone equally. Security fixes are
never held back, and nothing anyone pays for extends a release line's life or
changes which bugs get fixed. Severity decides that.

## If Terrapod is down, you can still ship

This is the part that matters most when nobody is on call, so it is worth
reading before you need it.

Terrapod orchestrates changes; it does not sit in the path of the infrastructure
it changes. Your code is in your VCS. Your state is in your own object storage as
ordinary `.tfstate`. The engine is the stock `tofu` or `terraform` binary,
unforked.

So when Terrapod is unavailable you lose the run queue, the UI, the policy gate,
drift detection and the audit trail. You do not lose the ability to apply. An
engineer with the repository, the bucket and cloud credentials can make the
change by hand, and [break-glass state recovery](docs/disaster-recovery.md) is
the documented procedure. It has real prerequisites:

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

## Consulting and architecture

Separately from the project, I am open to a limited amount of consulting and
architecture work: a review of a deployment you are planning, a second opinion on
a migration, or someone to think through a design with. Occasional and by
arrangement, around a full-time job.

This is not a support arrangement and does not become one. No retainer, no
response times, no availability commitment, and nothing that would put me in your
incident path. If what you need is somebody reachable when a run fails at 02:00,
I am not that, and you should plan accordingly.

If that still sounds useful, say what you are trying to do and roughly when, and
I will tell you honestly whether I can help and whether it is worth your money.
Where I cannot, I will say so rather than stretch.

Anything produced this way is merged upstream under MPL-2.0 like everything else.
There is no arrangement under which Terrapod code stays private.

## Contact

[LinkedIn](https://www.linkedin.com/in/matthew-robinson-15b535b9) is the place to
start, for consulting enquiries or anything else that does not belong in a public
issue.

Anything about the project itself is better as an issue, where the next person
with the same problem can find the answer.
