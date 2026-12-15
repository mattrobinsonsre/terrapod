# Runners

Runners are ephemeral Kubernetes Jobs that execute `terraform` or `tofu` plan and apply operations. The default runner image is a slim Debian (`python:3.14-slim`) container with `git`, `openssh-client` and `ca-certificates` -- no terraform/tofu binary baked in, and since #1208 no `opa`, `trivy` or `checkov` either. Every one of them is downloaded at runtime from the [binary cache](registry.md). The whole runner orchestrator is Python; nothing from the bash era survives.

---

## Custom Runner Images

The default image covers most use cases, but you may need additional tools -- cloud CLIs (`aws`, `az`, `gcloud`), custom providers, policy tools, or language runtimes for scripts called by `local-exec` provisioners.

### Building a Custom Image

Base your image on the default runner and add what you need. The base is Debian, so use `apt-get` (not `apk`).

**Pin the base to the version your deployment runs** -- `helm list` reports it as the release's APP VERSION. Do not base it on `:latest`: that tag floats, so an otherwise unchanged rebuild can move your runner to a different Terrapod version, including across a major or onto a pre-release, and take it outside the supported
[skew window](versioning-and-support.md#component-version-skew).

```dockerfile
FROM ghcr.io/mattrobinsonsre/terrapod-runner:v1.11.7

USER root

# `curl` and `unzip` aren't in the base image; install them just for
# the duration of this layer and remove afterwards.
RUN apt-get update && apt-get install -y --no-install-recommends \
        curl unzip \
    && rm -rf /var/lib/apt/lists/*

# Example: AWS CLI v2
RUN curl -sSL "https://awscli.amazonaws.com/awscli-exe-linux-$(dpkg --print-architecture).zip" -o /tmp/awscliv2.zip \
    && unzip -q /tmp/awscliv2.zip -d /tmp \
    && /tmp/aws/install \
    && rm -rf /tmp/awscliv2.zip /tmp/aws

# Example: Azure CLI (via apt repo)
RUN curl -sSL https://packages.microsoft.com/keys/microsoft.asc \
    | gpg --dearmor -o /usr/share/keyrings/microsoft.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/microsoft.gpg] https://packages.microsoft.com/repos/azure-cli/ $(. /etc/os-release && echo $VERSION_CODENAME) main" \
       > /etc/apt/sources.list.d/azure-cli.list \
    && apt-get update && apt-get install -y --no-install-recommends azure-cli \
    && rm -rf /var/lib/apt/lists/*

# Example: gcloud CLI
RUN curl -sSL https://dl.google.com/dl/cloudsdk/channels/rapid/downloads/google-cloud-cli-linux-$(uname -m).tar.gz \
    | tar -xz -C /opt \
    && /opt/google-cloud-sdk/install.sh --quiet \
    && ln -s /opt/google-cloud-sdk/bin/gcloud /usr/local/bin/gcloud

# Drop the install-time tools so they don't sit in the final image.
RUN apt-get purge -y curl unzip && apt-get autoremove -y

USER 1000:1000
```

Important:
- Switch back to `USER 1000:1000` -- runner Jobs run as non-root
- The canonical entrypoint is `python -m terrapod.runner.job_entrypoint` -- it drives signal forwarding, graceful shutdown, phase orchestration, and artifact uploads. Custom images should not override `ENTRYPOINT`; layer additional tooling on top via `RUN` and let the inherited entrypoint stand.
- The working directory is `/workspace/src` and `/tmp` is writable (both are on emptyDir volumes). The checkout is a **subdirectory** rather than the volume's own mount point, because the kubelet creates an `emptyDir` world-writable and some tools refuse to read configuration from a world-writable directory — ansible is one, and it ignores a committed `ansible.cfg` there

### Using a Custom Image

Set `runners.image` in your Helm values:

```yaml
runners:
  image:
    repository: registry.example.com/my-org/terrapod-runner-custom
    tag: "1.0.0"
    pullPolicy: IfNotPresent
```

### Private Registries

If your custom image is in a private registry, create a Kubernetes pull secret in the runner namespace and reference it:

```bash
kubectl -n terrapod-runners create secret docker-registry my-registry-secret \
  --docker-server=registry.example.com \
  --docker-username=user \
  --docker-password=token
```

```yaml
runners:
  imagePullSecrets:
    - my-registry-secret
```

Note: `runners.imagePullSecrets` is separate from `global.imagePullSecrets`. The global setting covers Helm-managed workloads (API, listener, web). Runner Jobs are created dynamically by the listener and need their own pull secrets configured here.

---

## Injecting Environment Variables

There are two ways to get environment variables into runner Jobs:

### Workspace Variables (per-workspace)

Set variables on individual workspaces via the UI or API. Variables with `category=env` are injected as container environment variables. Sensitive variables are masked in API responses but the actual value is passed to the runner. Variable sets can share the same variables across multiple workspaces.

### Helm Values (global, all runners)

Use `runners.extraEnv` for individual env vars (literal values or from Secrets/ConfigMaps) and `runners.extraEnvFrom` to inject all keys from a Secret or ConfigMap:

```yaml
runners:
  # Individual env vars
  extraEnv:
    - name: AWS_DEFAULT_REGION
      value: eu-west-1
    - name: AWS_ACCESS_KEY_ID
      valueFrom:
        secretKeyRef:
          name: aws-credentials
          key: access-key-id
    - name: AWS_SECRET_ACCESS_KEY
      valueFrom:
        secretKeyRef:
          name: aws-credentials
          key: secret-access-key

  # Bulk inject all keys from a Secret or ConfigMap
  extraEnvFrom:
    - secretRef:
        name: aws-credentials
    - configMapRef:
        name: runner-config
```

Create the Secret in the runner namespace:

```bash
kubectl -n terrapod-runners create secret generic aws-credentials \
  --from-literal=access-key-id=AKIA... \
  --from-literal=secret-access-key=...
```

Helm-injected env vars apply to **all** runner Jobs globally. Use workspace variables when different workspaces need different credentials.

### Mounting secrets as files

Some configuration wants a **path**, not an environment variable — `file("/path/to/token")` in a provider block, a CA bundle a provider must trust by path, or a PEM keypair passed to a module. Mount it:

```yaml
runners:
  extraVolumes:
    - name: provider-creds
      secret:
        secretName: my-provider-creds
  extraVolumeMounts:
    - name: provider-creds
      mountPath: /etc/terrapod/creds
      readOnly: true
```

Prefer this over the env-var round-trip (expose the secret as an env var, then write it back out to a file in a `pre_init` hook). That workaround puts the value in the runner's **process environment** — readable via `/proc` and `env` — when a file was all that was ever wanted, and it handles multiline material like PEM keys and CA bundles awkwardly.

These are **appended** to the volumes each Job already builds (workspace, variables, auth), never replacing them.

### Resolving hostnames cluster DNS does not serve

When a runner must reach an internal name that is not in cluster DNS — an admin or API endpoint reachable only by IP — add static `/etc/hosts` entries:

```yaml
runners:
  hostAliases:
    - ip: "10.0.0.1"
      hostnames: ["admin.example.internal"]
```

This is a straight pass-through to the pod's `hostAliases`, so it takes the shape Kubernetes documents.

---

## Where runner Jobs run

Runner Jobs are created in `listener.runnerNamespace`, which **defaults to the
release namespace** — the same namespace as the API, the listener and the web
pod.

**Give them a namespace of their own.** Runner Jobs execute arbitrary
Terraform/Tofu, and while they share the release namespace the listener's
`jobs: create` and `secrets: create` grants cover every Secret the control plane
holds, and (with NetworkPolicies off) runner code can reach Postgres and Redis
directly. `namespace.createRunner: true` has the chart create the namespace;
everything else the topology needs — the listener's `Role` and `RoleBinding`, the
runner `ServiceAccount`, the runner `NetworkPolicy` — already renders there.

The full rationale, the exact values, and what you must create yourself if you do
not let the chart do it are in
[Security hardening → Separate the runner namespace](security-hardening.md#separate-the-runner-namespace).

Two details worth knowing if you are debugging a separated deployment:

- The runner's `TP_API_URL` is the **fully qualified** in-cluster Service name
  (`<release>-api.<release-namespace>.svc.cluster.local:8000`) rather than a bare
  one, because a bare name resolves only from the release namespace. Override it
  with `runners.serverUrl` (or `listener.apiUrl`) if runners reach the API by
  some other route.
- With NetworkPolicies on, the API policy admits runners via a
  `namespaceSelector` on the runner namespace. If you hand-write that policy,
  remember that a bare `podSelector` matches only pods in the policy's own
  namespace.

## Job Configuration

All runner Jobs inherit the following settings from `runners.*` in Helm values:

| Value | Default | Description |
|---|---|---|
| `runners.image.repository` | `ghcr.io/mattrobinsonsre/terrapod-runner` | Runner container image |
| `runners.image.tag` | `""` (appVersion) | Image tag |
| `runners.image.pullPolicy` | `IfNotPresent` | Image pull policy |
| `runners.imagePullSecrets` | `[]` | Pull secrets for private registries |
| `runners.extraEnv` | `[]` | Extra env vars for all runner Jobs |
| `runners.extraEnvFrom` | `[]` | Inject env vars from Secrets/ConfigMaps |
| `runners.extraVolumes` | Extra volumes for the Job pod — appended to the ones it already builds |
| `runners.extraVolumeMounts` | Extra mounts for the runner container |
| `runners.hostAliases` | Static `/etc/hosts` entries, for names cluster DNS does not serve |
| `runners.nodeSelector` | `{}` | Node selector for Job pods |
| `runners.tolerations` | `[]` | Tolerations for Job pods |
| `runners.affinity` | `{}` | Affinity rules for Job pods. A **configure** Job can be placed differently -- see `runners.configure` below |
| `runners.podAnnotations` | `{}` | Annotations added to Job pods |
| `runners.configure.nodeSelector` | `{}` | Overrides `runners.nodeSelector` for **configure** Jobs only |
| `runners.configure.tolerations` | `[]` | Overrides `runners.tolerations` for **configure** Jobs only |
| `runners.configure.affinity` | `{}` | Overrides `runners.affinity` for **configure** Jobs only |

The `runners.configure.*` block exists because a configure is the one phase
that is **not safely restartable** (#2524): an interruption leaves hosts
half-configured, mid-release. A plan or an apply that loses its node is
re-run and nothing is worse for it, so spot or preemptible capacity is a
reasonable place for those -- and the wrong place for a playbook that has
already changed half a fleet. Set the three keys above to keep configure Jobs
on on-demand nodes while everything else stays where it is; each one
**replaces** its `runners.*` sibling for configure Jobs rather than merging
with it, so state the whole value you want.

| `runners.priorityClassName` | `""` | Priority class for Job pods |
| `runners.topologySpreadConstraints` | `[]` | Topology spread constraints |
| `runners.podSecurityContext` | `{}` | Pod-level security context override |
| `runners.ttlSecondsAfterFinished` | `600` | Clean up completed Jobs after this many seconds |
| `runners.debugLingerSeconds` | `1800` | How long a **failed** Job's pod is held open when its workspace has `debug_mode` on (see [Debug mode](#debug-mode-inspecting-a-failed-runner-pod)). `0` disables debug mode deployment-wide regardless of any workspace setting; maximum `14400` (4 hours) |
| `runners.terminationGracePeriodSeconds` | `120` | Time budget for graceful shutdown + artifact uploads |
| `runners.tokenTTLSeconds` | `3600` | Runner token TTL (1 hour). The fallback for a listener old enough not to say how long its Job needs; a current one asks for its Job's own deadline plus the launch and termination windows, and that is clamped by `maxTokenTTLSeconds` |
| `runners.hooksEnabled` | `true` | Master kill-switch for execution hooks. When `false`, the listener never delivers execution hooks to runner Jobs (for sealed/security-conscious deployments) |
| `runners.maxTokenTTLSeconds` | `14400` | Maximum runner token TTL (4 hours). **This has to clear the longest Job the deployment permits**, which is `configureTimeoutMinutes` below: a token capped shorter than its Job means the Job finishes with a dead credential and every upload it makes at exit answers `401` — the log, the per-host events and the resource profile that carries why the run failed. The API warns at startup when the pair is inconsistent |
| `runners.staleTimeoutSeconds` | `3600` | Mark run as errored if no Job status after this long |
| `runners.driftMaxDurationSeconds` | `1800` | Max time a drift run may spend in `planning` before the reconciler errors it. Independent of `staleTimeoutSeconds` (which fires on dead listeners) — this one fires on terraform legitimately running too long for a background plan-only check. Set to `0` to disable |
| `runners.configureTimeoutMinutes` | `180` | Minutes an Ansible **configure** Job may run before Kubernetes ends it. Sent only for a configure, so plan, apply, preview and up keep the Job builder's own 60 minutes and are unaffected. A backstop rather than a prediction — a playbook walking a few hundred hosts legitimately runs for hours |
| `runners.configureNoProgressSeconds` | `1800` | Seconds a configure may produce **no new output** before the reconciler errors it. `0` disables. This is what distinguishes "still working" from "stuck", which a duration ceiling cannot. Deliberately generous: ansible prints nothing while a single task runs, so a legitimate forty-minute `command` looks exactly like a wedge |

### Per-Workspace Resources

Each workspace has `resource_cpu` and `resource_memory` settings (default: 1 CPU / 2Gi memory) that control the resource **requests** for its runner Jobs. Limits are computed as 2x the requests automatically. These are set via the workspace API or UI.

A **configure** run adds a second container to the Job — the Ansible execution
environment, where the playbooks actually run — and it is sized separately by
`ee_resource_cpu` and `ee_resource_memory`, with the same 2x limit rule. One pair
cannot size both, because the two containers do different work: the orchestrator
runs tofu, while the execution environment runs ansible against however many
hosts the inventory resolves to. A directory with little terraform in it and a
thousand managed hosts wants the opposite sizing from its neighbour.

Leave the EE pair unset and the workspace takes the deployment default
(`api.config.default_ee_resource_cpu` / `_memory`, 500m / 1Gi). An empty value is
a real value meaning "follow the deployment", so clearing it is how a workspace
rejoins the default — and the value a run **records** is the resolved one, so
moving the deployment default never rewrites what a finished run ran with.

**Both are refused if they are not quantities Terrapod can double.** A whole
number of CPUs (`1`, `4`), millicores (`500m`) and binary bytes (`256Mi`, `2Gi`)
are accepted; decimals (`0.5`) and decimal SI suffixes (`1G`, `512M`) are not,
because the limit is computed as 2x the request and those forms cannot be
doubled — accepting one would silently leave the limit equal to the request. The
same rule now applies to `resource_cpu` and `resource_memory`, which were
previously stored unchecked and surfaced only as the Kubernetes API server
refusing the Job.

### The Job a configure runs in

A configure run is a **three-container pod**, and the shape is worth knowing
because it is what makes an execution environment replaceable:

| container | kind | what it is |
|---|---|---|
| `agent-copy` | init container | copies a small static agent out of the runner image onto a shared volume |
| `ee` | **native sidecar** (`restartPolicy: Always`) | the execution environment, started with a `command` override so its own entrypoint is never used |
| `runner` | main container | the orchestrator, exactly as for a plan or an apply |

**The execution environment contributes its filesystem, not its entrypoint.**
Terrapod wants `ansible-core`, its collections and the system libraries they link
against at a path; it does not want to program against an arbitrary image's shell,
`CMD` or user setup. That is what lets an operator supply their own image without
it carrying any Terrapod code — and what keeps an image insensitive to Terrapod
releases.

Two properties follow from the sidecar form, and neither is incidental:

* **the orchestrator does not start until the environment is ready.** A native
  sidecar holds every later init container until its startup probe passes, so
  there is no retry loop and no handshake file.
* **the Job still completes.** Kubernetes terminates a native sidecar when the
  main container exits. A plain second container that never exits would hang the
  Job for ever.

The two containers share a volume for the agent, the installed collections and
ansible's temporary files, plus the workspace volume carrying the playbook
directory and the resolved inventory. `fsGroup` is what makes the volume
readable without the EE having to chown anything — **but the Job also pins
`runAsUser`/`runAsGroup` to 1000 (#1928)**, so the contract an image must meet is
that specific uid, not merely "a uid that can read the shared volume". That
looser wording was 1.x's and is recorded as a 2.0 breaking change in the contract
table below; pinning is what lets the two containers exchange files at `0600`
rather than group-readable.

**If the environment never becomes ready the run is failed with a message naming
it.** An image that cannot be pulled, or whose reference is wrong, fails
immediately — waiting changes nothing about either. A sidecar that is running but
whose startup probe never passes gets `runners.eeStartupTimeoutSeconds` (default
600) first, which covers pulling a large image onto a cold node. Without this the
Job's own counters would report the pod as active and the run would hang to the
one-hour stale timeout, reporting nothing an operator could act on.

**Upgrade the runner and listener images together.** Both default to the chart's
`appVersion`, so this only arises if you pin `runners.image.tag` or
`listener.image.tag` independently — but if you do, note that the two images
each supply half of this pod. The listener is what adds the sidecar and the shared
volume; the runner image is what carries the agent copied onto it. So a listener
that predates configure runs gives a newer runner no environment to drive, and a
runner that predates them fails the `agent-copy` init container, which looks for
an agent its image does not contain. Either way only configure runs are affected
— the sidecar is added only for a workspace that has a configure operation — and
either way the pod fails at startup rather than part way through a playbook. See
[component version skew](versioning-and-support.md#component-version-skew).

### Choosing an execution environment

There are two kinds, and the difference is who vouches for the image.

**Built-in.** Terrapod publishes one image per ansible-core line, builds and
smoke-tests each one, scans them with the release re-scan and rebuilds them when
an upstream patch lands. **The floor is pinned at `2.12` and the ceiling
floats**: a scheduled job asks PyPI which lines exist and builds any new one with
no Terrapod release at all, so the set is whatever
`GET /api/v1/ansible/execution-environments` reports rather than a list written
down here. A workspace selects one
with `ansible_version`, which names a **line** (`2.21`), not a patch: the line's
tag moves as that line is rebuilt, and the run records the reference it actually
used so a finished run stays identifiable afterwards.

They come from `api.config.ansible.ee_repository`, which defaults to the public
repository and is pulled **directly by the kubelet** — the same arrangement as
the five component images. So mirroring them for a restricted network is the
same operation you already perform for those: re-point the value, including at
Terrapod's own registry, which makes the layers a pull-through cached artifact
like any other.

```yaml
api:
  config:
    ansible:
      ee_repository: terrapod.example.com/ghcr.io/mattrobinsonsre/terrapod-ee
```

**Your own.** Add images under a label and a workspace selects one with
`ansible_execution_environment`, which **overrides `ansible_version`** — a
workspace carrying a label ignores its line entirely, so setting a line on such
a workspace changes nothing about what runs.

```yaml
api:
  config:
    ansible:
      execution_environments:
        rhel8-hardened: registry.internal/platform/ee-rhel8:2026.10
```

A label rather than a raw image reference, for two reasons: a workspace cannot
then name an arbitrary image, and the whole estate is re-pointed in one place
when the image moves.

Three things to be clear about before you add one. An environment you supply is
**trusted code**, on the same footing as the custom runner image you can already
set. Its **URI is used exactly as given** and is never rewritten through the
pull-through cache. And it is **not covered by Terrapod's own image scanning** —
the release re-scan reports on the built-in images only.

#### What your image must provide

Five things, and all five are asserted at the sidecar's startup probe — so a
non-conforming image fails at **pod start, naming what is wrong**, rather than
part-way through a playbook.

| Requirement | Why |
|---|---|
| `ansible-playbook` on `PATH` | runs the configure |
| `ansible-galaxy` on `PATH` | installs collections and roles. In the EE because the core that installs content must be the core that runs it — `requires_ansible` is not enforced at install time, so installing with one and running with another fails mid-play |
| `ansible` on `PATH` **and runnable** | the probe runs `ansible --version`, because a console script whose shebang cannot be resolved is present, executable, and fails with "not found" |
| `ssh` on `PATH` | reaches a managed node |
| `git` on `PATH` | clones a git-sourced role, which `ansible-galaxy` does itself |
| **able to run as uid 1000** | the orchestrator and your image exchange files on the shared volume — the callback plugin one way, its event stream the other — and both run as this uid so those files are `0600` rather than readable by a group |

**The uid is not about your image's `USER`.** The Job sets `runAsUser: 1000`, so
Kubernetes starts your image as that uid whatever its `USER` line says. The
question is whether it can *function* as it, and there are exactly two ways it
cannot — both measured while building Terrapod's own images, and both invisible
to a `command -v` check:

- **no `/etc/passwd` entry for 1000** — a task dies `KeyError: getpwuid(): uid
  not found`;
- **a `HOME` that uid cannot write** — `DEFAULT_LOCAL_TMP` resolves under `/` and
  ansible dies inside `import ansible.constants`. (Terrapod points `HOME` at the
  shared volume, so this only bites an image that overrides it.)

**Your image needs no writable root filesystem.** Everything ansible writes —
temporary directories, collections, roles — is redirected onto the shared volume
by the Job, and the sidecar runs with `readOnlyRootFilesystem: true`.

A minimal conforming image:

```dockerfile
FROM registry.internal/base/rhel8:2026.10

RUN dnf install -y python3.12 openssh-clients git \
 && python3.12 -m pip install --no-cache-dir 'ansible-core~=2.21' \
 && useradd --uid 1000 --create-home --shell /sbin/nologin ansible

# Not what grants the uid — the Job does that — but it keeps the image
# runnable the same way by hand, which is how you test it.
USER 1000
```

**Check it before you add the label**, as the uid Kubernetes will use:

```sh
docker run --rm --user 1000:1000 registry.internal/platform/ee-rhel8:2026.10 sh -c '
  id -u                                              &&
  for b in ansible-playbook ansible-galaxy ansible ssh git; do
    command -v "$b" >/dev/null || { echo "missing: $b"; exit 1; }
  done                                               &&
  ansible --version >/dev/null                       &&
  echo CONFORMS'
```

If that prints `1000` and `CONFORMS`, the startup probe will pass.

**A requirement here is only ever added in a major release.** Widening this
contract breaks images built against the older one, so a new requirement waits
for a major or arrives as something the probe tolerates the absence of. The uid
requirement is itself new in 2.0 — 1.x asked only for "a uid that can read the
shared volume" — and
[upgrading-to-2.0.md](upgrading-to-2.0.md#an-execution-environment-must-run-as-uid-1000)
covers that change for an image you already have.

#### Which environments this deployment can run

```
GET /api/v1/ansible/execution-environments
```

Both kinds, tagged, each with the image reference it resolves to. The UI and the
`terrapod_ansible_execution_environments` data source read this, and so does the
check that **refuses a workspace naming a line with no published image** — so
you get the error at the write rather than at the first run.

**Read `meta.listing` before concluding anything from an empty list.** The
built-in set is read from a container registry, so it can be unavailable:

| `listing` | what it means |
|---|---|
| `complete` | the registry answered. A line that is absent does not exist, and naming it is refused. |
| `unknown` | the set could not be determined. **Any** line is accepted, because refusing one Terrapod cannot confirm would make an ordinary workspace edit depend on registry reachability. |

An empty list with `complete` is a real answer — this deployment publishes
nothing and every line will be refused. An empty list with `unknown` means
nothing at all. Operator-supplied environments are authoritative either way:
they come from your own configuration, not from a registry.

In a sealed deployment (`registry.cache_only`) the answer is whatever is already
cached, and that is `complete` rather than degraded — there, what is cached is
exactly what can run.

The listing is cached for `api.config.ansible.availability_ttl_seconds`
(default 300). It is a **tag listing**, which is mutable in a way the immutable
layers beneath it are not, so it needs a bound; short, because the case that
matters is an operator waiting for a newly published line to appear in a form.

### What a configure actually runs

> How a configure **starts** — manually, on a push, on an inventory change, or on the same run as an
> apply — is [Running a Configure](ansible-configure.md). This section is what
> happens once one has been started.


One command, in the execution environment, from the workspace's Ansible config
root:

```
ansible-playbook -i <the run's resolved inventory> [--limit <pattern>] <playbook>
```

**The inventory is exactly one source, and it is the run's own artifact.** The
API resolves the inventory when the run is created — merging the declared rows
with the inventory files in the run's configuration version — stores the result
as an artifact belonging to that run, and the phase fetches it with the run's
own token. So the playbook and the hosts it targets come from one commit by
construction: a push between the configuration version being built and the
configure launching cannot give a run a playbook from one commit and an
inventory from another.

The workspace's `inventory_paths` are **not** passed here. They tell the API
which files to read when it resolves; by the time the phase runs, those files
have already been merged into the artifact. Passing them as well would hand
ansible the same hosts from two sources and let `-i` ordering decide a variable
precedence nobody expressed.

`--limit` **is** passed, because the artifact is the whole inventory. It comes
from the run, falling back to the workspace's `default_limit`, and ansible
expands it through group nesting — so limiting to a parent group reaches the
hosts it holds only through its children.

**`ansible.cfg` is the operator's, untouched.** Terrapod writes none and sets
`ANSIBLE_CONFIG` nowhere, so a committed `ansible.cfg` at the config root is
read normally, with its `roles_path`, `forks`, `strategy` and
`inventory_ignore_extensions` intact.

That depends on the checkout not being world-writable, which is why it is a
subdirectory of the volume rather than the volume's own mount point. Ansible
refuses to read `ansible.cfg` from a world-writable working directory, and the
kubelet creates an `emptyDir` world-writable — so while the checkout was the
mount point itself this paragraph was not true: the file was ignored, with only
ansible's own warning to say so, and `library`, `roles_path`, `become`,
`remote_user`, `strategy`, `forks` and `gathering` went with it. A missing
`library` fails at parse time; the rest fail silently, and a play can then run as
the wrong user or without privilege escalation.

Six settings are forced through the **environment**, which beats the file:

| variable | why |
|---|---|
| `ANSIBLE_INVENTORY_ENABLED=yaml,ini` | no `auto` and no `script`, so no inventory plugin and no executable inventory can run |
| `ANSIBLE_INVENTORY_ANY_UNPARSED_IS_FAILED=True` | an unreadable source fails the run rather than resolving a partial host set |
| `ANSIBLE_FORCE_COLOR=1` | the log viewer renders ANSI and offers a colour toggle, so a configure reads like every other phase. This said `=0` with the reason "nothing reads this log in a terminal", which was backwards: redaction operates on the whole stream, so colour never threatened it (#2413 F18) |
| `ANSIBLE_RETRY_FILES_ENABLED=False` | a retry file would be written into the fetched tree, and nothing reads it back |
| `ANSIBLE_FORKS` | the workspace's own `configure_parallelism`, so the platform's per-workspace setting governs rather than the file's `forks`. Falls back to `parallelism` when the workspace pins no configure value. Set only when the workspace declares one |
| `ANSIBLE_SSH_ARGS` | **only when the workspace declares [approved host keys](ansible-configure.md#approve-the-key-host-keys-on-the-inventory)**, and then it carries `-o UserKnownHostsFile=` for the file Terrapod built from them, `-o StrictHostKeyChecking=yes`, and ansible's own default (`-C -o ControlMaster=auto -o ControlPersist=60s`) after them. `ssh_args` is the one channel ansible emits FIRST, and OpenSSH takes the first value for each parameter — so an anchor placed there outranks a later `UserKnownHostsFile` from anywhere else. A workspace with no approved keys has this unset, and its `[ssh_connection] ssh_args` is read normally |

Three more are **forwarded** rather than decided: `TMPDIR`,
`ANSIBLE_LOCAL_TEMP` and `ANSIBLE_REMOTE_TEMP` are passed through from the Job's
own environment when it supplies them. The value is the Job's, not a choice made
here — the root filesystem is read-only, and without a writable temp directory
ansible exits `rc 250` with "No usable temporary directory found", which names
nothing about the cause.

Every other inherited `ANSIBLE_*` variable is **stripped** before these are
set. Overriding them would not be enough: environment beats `ansible.cfg`, so an
`ANSIBLE_INVENTORY_ENABLED=auto` reaching the pod from anywhere would re-enable
the plugin dispatcher that the second layer above exists to disable, and the set
of ansible settings is far larger than the set anyone thinks about.

**Host-key verification is not in that set**, and an earlier version of this page
said it was. `ANSIBLE_HOST_KEY_CHECKING` is never set for a configure, and
nothing a configure does forces it either way, so ansible's own default stands
and verification is **on**. The one place Terrapod sets it is the API's own
`ansible-inventory` run, which parses inventory files and connects to nothing —
a parse-time setting, and the reason this page used to give for it ("an
unattended run has no one to answer a host-key prompt") was a connection-time
one. An unattended run does not hang on a prompt, because there is no terminal
to prompt at: first contact with an unseen host fails closed as
`Host key verification failed`. Relaxing it, or supplying the key through a
credential, is
[a workspace setting and a credential field](ansible-configure.md#host-key-verification-and-how-to-satisfy-it)
rather than anything in this table — deliberately, because a forced environment
variable would sit above a per-host override and make the exception unreachable.

**`ANSIBLE_HOST_KEY_CHECKING` is still never set, and the paragraph above still
holds — but a workspace with [approved host keys](ansible-configure.md#approve-the-key-host-keys-on-the-inventory)
does force the policy, through `ANSIBLE_SSH_ARGS` in the table.** The reasoning
is not in tension with it: the objection to forcing was that it would sit above
a per-host override and make a per-host *exception* unreachable, which is right
for a workspace-wide toggle and is exactly what an approved-keys anchor is
instead of. The anchor is **per host** — a line per host per key — so it needs no
exception to be reachable through, and the hosts it pins are the ones an operator
named. It is also why the two cannot both be set: a run whose inventory states a
host-key policy of its own while the workspace has approved keys is refused
rather than quietly losing, which is the one case where this table and that page
would otherwise disagree about what is enforced.

**Collections install first, in the same environment.** `requires_ansible` is
not enforced at install time, so installing with one ansible-core and running
with another produces a set that fails part way through a fleet — the worst time
to find out. The install's failure stops the configure for the same reason.

**Three things are refused rather than worked around**, because each alternative
is a configure that appears to succeed against hosts nobody chose:

* **no playbook** — neither the run nor the workspace's `default_playbook` names
  one. Guessing would run something nobody asked for.
* **no execution environment** — the orchestrator ships no ansible by design, so
  there is nowhere for a playbook to run.
* **an unreadable inventory** — the artifact is missing or is not an inventory
  document.

None of the three returns an exit code, because every caller above reads one as
ansible's own verdict on the estate.

### Routing a workspace to several pools

Within a pool, multiple listener replicas already give you HA — a listener pod
dying loses nothing, because a peer claims the run. Across pools there was none:
if a pool had no healthy listener (a dead cluster, a lost region, a pool scaled
to zero) every run for its workspaces waited indefinitely.

A workspace can name **several** agent pools. The set is **flat**: a queued run
is offered to every pool at once and whichever pool has a live listener claims
it first. There is no primary, no ordering preference and no rotation — order is
display-only.

**Exactly-once execution is unaffected.** A run is a single row claimed under
`SELECT … FOR UPDATE SKIP LOCKED`, so offering it to N pools cannot produce N
claims. On claim the run records the pool that took it, so cancelling, log
streaming and job-status queries all address the cluster actually running it.
If that pool goes dark between plan and apply, the apply phase can still fall
through to another pool in the set.

Set it in the workspace UI (Configuration → Agent pools), or:

```hcl
resource "terrapod_workspace" "core" {
  name           = "core"
  execution_mode = "agent"

  # Both pools are equally eligible. Losing either one does not stop this
  # workspace — whichever has a live runner picks the work up.
  agent_pool_ids = [
    terrapod_agent_pool.eu.id,
    terrapod_agent_pool.us.id,
  ]
}
```

`pool:assign` is required on **every** pool in the set — a caller may not attach
a workspace to a pool they could not have attached it to on its own.

The singular `agent_pool_id` still works and reads back as the first pool in the
set. On write it means "this workspace has exactly this one pool", so it
**replaces** the set: if you manage `agent_pool_id` from a tool that predates
multi-pool routing while adding pools elsewhere, that tool will drop them on its
next apply. Manage the set with `agent_pool_ids` when more than one thing writes
to it.

**Losing every pool is the alertable condition**, since losing one is now
survivable. A workspace whose pools have all gone dark raises a
`no_live_agent_pool` health condition on its overview and is counted by the
[`terrapod_workspaces_without_live_pool`](monitoring.md) gauge; per-pool
liveness is `terrapod_pool_live`.

### Concurrency (`listener.maxConcurrent`)

`listener.maxConcurrent` (default **3**, set in Helm values) is the **pool-wide** ceiling on concurrent runner Jobs, not a per-pod one — strictly it is scoped to the runner **namespace** (`listener.runnerNamespace`), so two pools sharing one namespace share one ceiling and each other's occupancy. Give a pool its own namespace if you want its cap to be its own: every listener replica admits against the same namespace-wide Job count, so replicas give you high availability rather than extra concurrency. Raise `maxConcurrent`, not `listener.replicas`, for more. See [Deployment → Sizing runner concurrency](deployment.md#sizing-runner-concurrency-on-a-fixed-resource-cluster).

Admission is gated on the **real** count of runner Jobs queried from Kubernetes — not an in-memory launch counter — and a Job occupies a slot while it has a **pod** — Pending, unschedulable or running, since that pod will take a node — and for a short grace after creation before its pod exists, which is the window a burst used to walk through. A Job being deleted, or one that still has no pod after that grace, does **not** — a Job whose pods are refused outright (a `ResourceQuota`, a rejecting admission webhook) would otherwise hold its slot until the reconciler's hour-long stale timeout and stall the pool silently. A backlog drains as fast as slots free, rather than one run per poll. Watch the per-pool backlog with the [`terrapod_pool_queued_runs`](monitoring.md) gauge.

One caveat if you run several replicas. Each is exact about the Jobs it is creating itself, and sees another replica's as soon as they exist — a Kubernetes list with no `resourceVersion` is a consistent read, so a Job is visible to every other replica the instant its creation returns. What remains is the window between one replica deciding it has room and its Job existing, during which another replica can decide the same. That is bounded by **one Job per extra replica**: two replicas can momentarily reach `maxConcurrent + 1`, four `maxConcurrent + 3`. Size a fixed pool with the [`ResourceQuota` backstop](deployment.md#sizing-runner-concurrency-on-a-fixed-resource-cluster) as well, so capacity is bounded even if admission is briefly generous.

The bound also does not hold *during* an upgrade from a release before 2.0.0-beta.1 / 1.11.4 / 1.10.9 (measured: `v1.11.4` and `v1.10.9` carry it, `v2.0.0-alpha.1` does not — the backport reached the release lines before any 2.x release did): a replica still running the older code admits without it, so while the rollout has one old pod the pool can exceed `maxConcurrent` as it did before. Multi-replica pools under load should expect that window, which is why the quota is the backstop rather than the cap.

`maxConcurrent` is the primary knob for **sizing a fixed-resource cluster**: on an autoscaling pool the scheduler just adds nodes, but on a fixed pool `(maxConcurrent + replicas - 1) × per-workspace requests` must fit within node allocatable, or the extra runner Jobs sit **Pending / unschedulable** (a schedule-time failure, distinct from the runtime OOMKilled case below). The `replicas - 1` term is the admission overshoot described above — two replicas can momentarily reach `maxConcurrent + 1`, four `maxConcurrent + 3` — so at the default `replicas: 1` it is zero and the formula reduces to `maxConcurrent × requests`. The reconciler fails an unplaceable run after `runners.launchTimeoutSeconds` with a message naming the requested CPU/memory. See [Deployment → Sizing runner concurrency on a fixed-resource cluster](deployment.md#sizing-runner-concurrency-on-a-fixed-resource-cluster) for the formula, a worked example, and the recommended ResourceQuota backstop.

### Memory Pressure & OOM Visibility (#430)

Terraform/OpenTofu provider plugins can consume substantial memory — particularly the AWS provider when refreshing thousands of resources, or any provider that pulls a large module tarball into memory. If a runner Job hits its memory limit (`2 × resource_memory`), Kubernetes OOM-kills the container. Without explicit surfacing, the symptom is just a "Job failed" with no signal that memory was the cause — leaving an operator to guess + incrementally bump the limit. Terrapod surfaces it explicitly.

**Every run records its actual usage.** The runner entrypoint reads `/sys/fs/cgroup/memory.peak` (and `/sys/fs/cgroup/cpu.stat` for future use) at exit and POSTs them to `/api/v1/runs/{run_id}/resource-profile`. The Run detail page renders a **Resource usage** panel showing peak memory **alongside the workspace's request and limit** — peak alone has no meaning, so it's always anchored. The memory bar turns amber at ≥80% of the limit and red at ≥95%, so high-water marks that are approaching the cliff are visible before they push a run over the edge.

The profile also records `peak_cpu_usec` from cgroup v2, available through the
resource-profile API. It is *cumulative* core-time rather than an instantaneous
peak, so it answers "how much CPU did this run consume" rather than "did it hit
the limit".

**OOM-killed runs are tagged explicitly.** SIGKILL is uncatchable, so the runner's own EXIT trap doesn't fire on OOM. The complementary signal comes from the **listener**: when a Job fails, the listener queries the pod's `container.state.terminated` field and reports the `reason` (`OOMKilled`) and `exit_code` (`137`) back via the job-status endpoint. The reconciler maps that to a typed `runner_exit_status`:

| `runner_exit_status` | Trigger | Error message points at |
|---|---|---|
| `oom` | K8s reason == `OOMKilled` | `resource_memory` (bump it + retry) |
| `killed` | Exit 137 with no explicit reason (pod GCed before we could read terminated state) | `resource_memory` as most likely cause, node eviction as the alternative |
| `error` | Non-zero exit, not 137 | Exit code |
| `clean` | Exit 0 (success path) | — |

The Run detail page surfaces an **OOM-killed / Killed (likely OOM)** badge when the status is `oom` or `killed`, and the error message itself names the actionable knob ("Workspace resource_memory is 1Gi … Increase resource_memory + retry") rather than the historical generic "Job failed".

**AI plan summary is skipped on abnormal exit.** When the runner is OOM-killed, the plan JSON upload usually never happens — summarising from a missing/empty plan would produce a confidently-wrong "no changes here" narrative. The summariser detects `runner_exit_status in {"oom", "killed"}` and marks the summary as `skipped` with an explicit reason, instead of generating a hallucinated one.

**Tuning workflow.** If a workspace OOMs, the operator's playbook is:

1. Check the Run detail page — confirm the OOM badge + peak memory shown.
2. The error message will name the current `resource_memory` value.
3. Bump it (UI workspace settings, or API `PATCH /api/tfe/v2/workspaces/{id}`) and retry. The limit will be `2 × resource_memory` automatically.
4. After the next successful run, re-check the Resource usage panel — the memory bar should be in the amber or green band, not red.

The peak data accumulates across runs (per-run snapshot on the row, plus visible on each Run detail page), so right-sizing the workspace is a matter of looking at a few representative runs' peaks and setting `resource_memory` to roughly half-again the typical peak. **On a composite run, read the PER-PHASE breakdown rather than the single peak** (#2475): an apply-then-configure run reports a profile per phase, the bar shows the maximum across them, and the figure you want for `resource_memory` is the *apply's* — a configure's playbook is usually far smaller, so sizing off a combined or last-phase number is how a workspace ends up provisioned for the wrong half of its own run. Anything tracking ≥95% (red) is one provider-schema change away from OOMing.

### Debug mode: inspecting a failed runner pod

Some failures are only answerable from **inside** the pod that hit them: the
credential that was not what you thought, the private endpoint that did not
resolve, the mount that was not there, the egress a NetworkPolicy blocked. The
run log tells you the call failed; it cannot tell you what the runner could see.

A runner Job's pod runs `restartPolicy: Never`, so the moment the orchestrator
exits non-zero the container is **terminated** — and you cannot `kubectl exec`
into a terminated container at any TTL. `runners.ttlSecondsAfterFinished` does
not help: it governs how long a *finished* Job is kept, not whether the process
is still running, and it is deployment-wide so it cannot be raised for one
workspace.

**Debug mode is the per-workspace, opt-in answer.** With it on, a failed run
reports its failure to the API exactly as it always does, and only *then* holds
the container open instead of exiting:

```hcl
resource "terrapod_workspace" "core" {
  name           = "core"
  execution_mode = "agent"
  debug_mode     = true
}
```

or the **Debug mode** toggle in the workspace UI (Configuration), the
`debug-mode` attribute on the workspace API, the bulk-update endpoint, or an
autodiscovery rule's template.

Then, while the window is open:

```sh
kubectl -n <runner-namespace> get pods -l terrapod.io/run-id=<run-id>
kubectl -n <runner-namespace> exec -it <pod> -- sh
```

The run id is on the Run detail page; the pods also carry a
`terrapod.io/phase` label (`plan` / `apply`) if a run has both.

Things worth knowing before you turn it on:

- **The run stays in progress for the length of the hold — budget for it.**
  The failure reason and the resource profile are posted before the hold, so
  the run page already shows *why* it failed. But a failed phase is reported
  as errored via the Job going terminal, and the Job cannot go terminal while
  its pod is deliberately still running. So for up to the debug window the run
  reads `planning` (or `applying`) in the UI, the API and notifications — and
  because Terrapod runs at most one apply-capable run per workspace at a time,
  **the next plan-and-apply run on that workspace waits.** On a busy
  production workspace with the default 30-minute window, one failed plan
  stalls the queue for 30 minutes.

  Both end as soon as the hold does. `kubectl delete pod <pod>` ends it
  immediately — the runner traps the signal and exits — so the ordinary
  workflow is: look at what you needed, delete the pod, and the run errors
  within a reconciler tick. Prefer a short `debugLingerSeconds` on shared
  workspaces, and turn debug mode off again once you have your answer.
- **A successful run is not held — its Job is just kept longer.** Nothing sleeps
  on the success path, so a workspace left in debug mode does not accumulate
  *running* pods. What changes is teardown: the Job's
  `ttlSecondsAfterFinished` becomes the debug window when that is longer than
  the deployment default, so a finished run's pod survives long enough to
  `kubectl describe` or `kubectl logs` it. The container has exited, so you
  cannot `exec` into that one — for that you need the failure path above.
- **Deleting the pod ends the hold immediately.** The orchestrator waits on a
  signal as well as the clock, so `kubectl delete pod` releases it at once
  rather than waiting out the window — the operator says they are finished by
  deleting it.
- **It expires on its own, and the cluster enforces that.** The window is
  `runners.debugLingerSeconds` (default 30 minutes, maximum 4 hours), and the
  Job's `activeDeadlineSeconds` already covers the run plus that window — so
  even if the runner process misbehaves, Kubernetes ends the pod. Expiry is a
  safety property, not a convenience.
- **Who can reach a held pod is decided by Kubernetes, not by Terrapod.** The
  pod keeps the run's auth token and its decrypted `terraform.tfvars.json` — the
  same material it holds while running — for the whole window, so anyone with
  `pods/exec` in the runner namespace can read that workspace's secrets during
  it. The longer TTL on the success path extends the *Secrets'* lifetime the
  same way, because they are garbage-collected with the Job that owns them.
  The exposure is to your cluster operators, not to Terrapod users: a
  workspace admin can ask for a debug pod, but only the deployment operator
  decides how long one may survive, and `runners.debugLingerSeconds: 0` refuses
  the request outright no matter what any workspace is set to.

  **The token in a held pod is still live, and the terminal-state revocation
  does not change that** — the hold is precisely the window in which the run has
  *not* reached a terminal state, so there is nothing to revoke yet. What the
  phase binding does change is its reach: a held plan pod's token is a
  plan-phase token, so it cannot write state or post an apply result for that
  run. It is still the full plan-phase credential until the pod is deleted,
  which is the point of `debugLingerSeconds` being bounded and opt-in.
- **It does not catch an OOM, deliberately.** An OOMKill is a SIGKILL from the
  kernel — nothing in the runner gets to run, so nothing could hold the
  container. It does not need to: an OOM is already answerable from the run page
  via `runner_exit_status` and the peak-memory panel above, without a shell.

---

## Cloud Workload Identity

Runner Jobs can assume cloud provider identities via Kubernetes ServiceAccount annotations. See [Cloud Credentials](cloud-credentials.md) for setup instructions.

```yaml
runners:
  serviceAccount:
    create: true
    annotations:
      # AWS IRSA
      eks.amazonaws.com/role-arn: arn:aws:iam::123456789012:role/terrapod-runner
      # OR GCP WIF
      # iam.gke.io/gcp-service-account: runner@project.iam.gserviceaccount.com
      # OR Azure WI
      # azure.workload.identity/client-id: <client-id>
  # Required for Azure WI (adds pod label)
  azureWorkloadIdentity: false
```

### Separate ServiceAccounts per phase

A run's `plan`, its `apply` and any `configure` are **separate Jobs**, and the
apply and configure phases can each be given their own ServiceAccount:

| Helm value | Default | What it does |
|---|---|---|
| `runners.serviceAccount.create` | `true` | Create the runner ServiceAccount (only when `listener.enabled: true`). |
| `runners.serviceAccount.name` | `""` | The account **every** Job uses. Empty resolves to `<release>-runner` when `create: true`, and to `default` when `create: false`. |
| `runners.serviceAccount.annotations` | `{}` | Its cloud-identity annotations. |
| `runners.applyServiceAccount.create` | **`false`** | Create a second account for the apply phase. |
| `runners.applyServiceAccount.name` | **`""`** | The apply account. Empty resolves to `<release>-runner-apply` when `create: true`, and to **nothing at all** when `create: false` — which is what keeps the feature off. Set it with `create: false` to adopt an account you manage elsewhere. |
| `runners.applyServiceAccount.annotations` | `{}` | Its own cloud-identity annotations — **set these**, or the apply has no cloud identity. |
| `runners.configureServiceAccount.create` | **`false`** | Create a third account for the configure phase. |
| `runners.configureServiceAccount.name` | **`""`** | The configure account. Empty resolves to `<release>-runner-configure` when `create: true`, and to **nothing at all** when `create: false` — which is what keeps the feature off. Set it with `create: false` to adopt an account you manage elsewhere. |
| `runners.configureServiceAccount.annotations` | `{}` | Its own cloud-identity annotations — **set these**, or the configure has no cloud identity. |

The resolution is one line: **a Job uses its phase's own account when that
resolves to a non-empty name, and `runners.serviceAccount` when it does not.**
There are three Job phases — `plan`, `apply` and `configure` — and two of them
have an account of their own to set, so in practice that is "plan on one
account, apply on another, and a configure on a third if you give it one".

**An unset `configureServiceAccount` falls back to the PLAN's account, not the
apply's.** A configure is not a Terraform apply and holds no cloud-mutating role
by nature, so defaulting it to the apply account would quietly hand every
configure the cloud write principal. Note this is the opposite direction from
[apply-only variables](cloud-identity.md#apply-only-variables), which *are*
delivered to a configure — see [the asymmetry, and why both are
right](cloud-identity.md#the-variables-go-the-other-way-and-both-are-right).

With `applyServiceAccount` and `configureServiceAccount` left at their defaults
**nothing renders** — no extra ServiceAccount, and no `apply_service_account_name`
or `configure_service_account_name` in the runner ConfigMap — and
the Job spec is identical to what it was before the values existed. The point of
configuring it is to put the plan phase on a narrower cloud role, because a
speculative pull-request plan runs unreviewed code; see [Security Hardening →
Give the plan phase a narrower identity than the
apply](security-hardening.md#give-the-plan-phase-a-narrower-identity-than-the-apply),
and [Cloud Identity](cloud-identity.md#separate-serviceaccounts-per-phase)
for a worked example per cloud.

**The Job spec is built by the listener**, which reads
`apply_service_account_name` and `configure_service_account_name` from the runner
ConfigMap — and `RunnerConfig`
ignores keys it does not recognise, so a listener image older than either value
runs every phase on `runners.serviceAccount` without reporting anything. An
ordinary `helm upgrade` rolls the listener alongside the ConfigMap (the
Deployment carries a `checksum/runner-config` annotation), so this is a concern
only where `listener.image.tag` is pinned to an older release.

`automountServiceAccountToken` is computed from the account the Job **actually
runs as** — true when a name resolved for that phase, false when none did — so
configuring the apply account cannot leave an apply Job named after one account
and mounting the token of another.

---

## Graceful Termination

Runner Jobs implement time-budgeted graceful shutdown for spot instance preemption:

1. Kubernetes sends SIGTERM to the entrypoint
2. Entrypoint forwards **SIGINT** to terraform/tofu (HashiCorp's recommended signal for containers)
3. Watchdog monitors the child process -- if it doesn't exit within the grace period minus 25 seconds (upload budget), SIGKILL is sent
4. After terraform exits, artifact uploads (logs, plan, state) run with time-bounded `curl` calls
5. **State upload is fatal** -- if state upload fails after a successful apply, the workspace is flagged as state-diverged

The time budget adapts to the configured `terminationGracePeriodSeconds`. The default 120 seconds gives terraform 95 seconds to shut down gracefully and 25 seconds for artifact uploads.

---

## Backend Neutralisation (Override File)

A workspace's committed configuration normally declares a `cloud {}` or `backend "remote" {}` block pointing at Terrapod. When that same configuration runs **inside a runner Job**, that block must not take effect — the runner executes locally and ships state back through the artifact endpoint. If the remote backend were honoured, the run would recursively call back into Terrapod.

The runner neutralises the backend with a **terraform-native override file** rather than editing the user's `.tf` files. Before `init`, the entrypoint writes `zzzz_terrapod_backend_override.tf` into the working directory:

```hcl
terraform {
  backend "local" {}
}
```

Terraform and OpenTofu merge any file matching `*_override.tf` over the main configuration with *replacement* semantics, so this single block displaces whatever the main config declared — `cloud {}`, `backend "remote" {}`, `backend "s3" {}`, or nothing at all. The user's committed files are never modified, which keeps "why does my plan differ locally" diagnosable.

---

## Plan → Apply File Bridging (plan-artifacts)

The plan and apply phases run as **separate K8s Jobs**, so anything plan generates on disk — `data.archive_file` outputs, `null_resource` local-exec scratch, dynamically rendered `local_file` content — is gone by the time apply starts, even though the saved `tfplan` references those exact paths. The runner bridges them with a **workspace-diff snapshot**:

1. After `tofu init` (and lock-file upload), the plan phase snapshots the relative-path set of the workspace tree.
2. It runs `tofu plan -out=tfplan`, snapshots again, and computes `new_files = post_plan − post_init` (pure set difference; ignores existing-file mutations).
3. New files are tarred and uploaded to `plans/{workspace_id}/{run_id}.plan-artifacts.tar`.
4. The apply phase downloads the tarball after its own `tofu init -lockfile=readonly` and extracts it over the workspace before `tofu apply tfplan`.

Excluded from the snapshot: `tfplan` (separate endpoint), `.terraform.lock.hcl` (separate endpoint, modified by the lock-extender), and `.terraform/terraform.tfstate` (apply's fresh init re-creates it). Symlinks are skipped — we don't try to restore symlinks across the pod boundary.

The plan phase **always uploads**, even an empty tar when plan produced nothing new. That makes the apply-side contract explicit: a 404 on download means a real upload failure, not "no new files". For runs created by a pre-v0.34.0 runner where no tarball was ever uploaded, the apply phase logs the missing artifact and proceeds — the contract is enforced once both phases run feature-aware images.

The cap is set by `runners.planArtifactsMaxBytes` in Helm values (default 256 MiB; minimum 10240 bytes). Uploads exceeding the cap are rejected with HTTP 413 and the run errors. Tune up for runs that build big lambda zips or other large generated archives.

**Our override always wins.** Local execution is a hard correctness requirement, so the override is written unconditionally — the runner never defers to a user-supplied backend declaration (deferring to a committed `cloud {}` or `backend "remote"` would hand the runner a remote backend and recurse). Two mechanisms enforce this:

1. **Merge order.** Override files are merged in lexical order with the *last* file winning. The `zzzz` filename prefix sorts after `override.tf` and the overwhelming majority of `*_override.tf` names, so Terrapod's `backend "local"` is the one that takes effect. If the workspace does ship its own override file declaring a backend/cloud block, the runner logs a `takes precedence` note so the override is visible — but still writes and wins with its own.
2. **Post-init backstop.** Merge order alone is not a hard guarantee — a user file sorting even later than `zzzz_…` would still win — so this is the real safety net. After `init`, the entrypoint reads the backend type that terraform/tofu actually configured (recorded in `.terraform/terraform.tfstate`). If it is anything other than `local`, the run **fails immediately** with a clear error rather than executing against a remote backend.

---

## OPA Policy Evaluation

Policy-as-code evaluation runs **on the runner**, between the plan phase and posting plan-result. The plan JSON is already on disk (just produced by `tofu show -json tfplan`), so the runner can evaluate OPA policies against it without a round-trip to storage and without any server-side concurrent-eval load. See [`docs/policies.md`](policies.md) for the authoring contract.

Sequence inside the Python runner orchestrator (`services/terrapod/runner/job_entrypoint.py`), after `tofu plan` completes successfully:

1. `plan_apply.run_plan_show_json` runs `tofu show -json tfplan` and writes `/tmp/plan.json` — the JSON form used by both OPA and the `plan-json-output` artifact.
2. `phases.opa.evaluate_policies`:
   - `GET /api/v1/runs/{id}/policy-bundle` — fetches the policy sets in scope for this workspace, plus the run/workspace context. Bounded retries (3 attempts, 3s backoff); a persistent fetch failure is **fatal** to the run, never silently skipped.
   - For each applicable set, for each policy: `opa eval --format json --stdin-input --data <rego> --data <context> 'data.terrapod' < /tmp/plan.json`. Parses `deny` / `warn` from the OPA output with defensive coercion (a misauthored `deny := "msg"` scalar is not allowed to silently pass). One eval per policy preserves per-policy attribution in the UI.
   - `POST /api/v1/runs/{id}/policy-results` — uploads the aggregated results. Persisted via Postgres `ON CONFLICT DO NOTHING` on `(run_id, policy_set_id)` so retries are idempotent.
3. The runner posts `plan-result`. The API's post-plan gate is now a pure DB query — by this point the policy_evaluation rows already exist (or there were no applicable sets, which is the right answer too).

If `tofu show -json` failed but the plan succeeded, the runner records an `errored` outcome for every applicable set (fail-closed for mandatory sets). The OPA binary is **not in the runner image** (#1208). It is pulled through the binary cache and checksum-verified against the sibling `.sha256` OPA publishes, and its version is an ordinary Helm value — `api.config.registry.platform_tools.opa_version` — so bumping it is a `helm upgrade`, not a Terrapod release. The fetch happens **only when a policy set actually applies to the run**, so a deployment with no policies never downloads it, and a fetch failure is **fatal to the run** rather than a silently skipped gate. Rego must be **v1 syntax** (`package … if {}` form).

This places eval workload exactly where the plan workload already lives — same pod, same resource budget, same K8s autoscaling. The API server stays out of the per-run hot path entirely; its only policy responsibilities are CRUD, write-time validation, the bundle endpoint, the results endpoint, and the gate query.

---

## Environment Variables

The entrypoint reads the following environment variables (set automatically by the listener):

| Variable | Description |
|---|---|
| `TP_RUN_ID` | Run UUID |
| `TP_PHASE` | `plan` or `apply` |
| `TP_API_URL` | API base URL for artifact upload/download |
| `TP_AUTH_TOKEN` | Short-lived runner token (from K8s Secret) |
| `TP_VERSION` | Terraform/tofu version to download |
| `TP_BACKEND` | `terraform` or `tofu` |
| `TP_PLAN_ONLY` | `true` for plan-only runs |
| `TP_WORKING_DIR` | Subdirectory within the repo to run in |
| `TP_TARGET_ADDRS` | JSON array of `-target` addresses |
| `TP_REPLACE_ADDRS` | JSON array of `-replace` addresses |
| `TP_REFRESH_ONLY` | `true` for refresh-only mode |
| `TP_REFRESH` | `false` to disable refresh |
| `TP_ALLOW_EMPTY_APPLY` | `true` to allow empty applies |
| `TP_TERMINATION_GRACE` | Termination grace period in seconds |

Workspace variables (env and terraform) are NOT passed as plaintext env in the Job spec — they are delivered via the per-run vars Secret described below.

### Per-phase auth Secret

Each runner Job phase gets its own short-lived runner token, stored in a Kubernetes Secret with an `ownerReference` to the Job (so the Secret is garbage-collected when the Job's TTL expires). The Secret is named per phase to avoid collisions when plan and apply Jobs overlap during a fast transition:

```
tprun-<run-short-id>-plan-auth     # plan-phase Job consumes this
tprun-<run-short-id>-apply-auth    # apply-phase Job consumes this
```

The Job's pod spec references the token via `secretKeyRef` and exposes it as `TP_AUTH_TOKEN` — the raw token never appears in the Job spec, the listener logs, or `kubectl describe` output.

**The token is scoped to one `run_id`, to one phase of that run, and to the time that run is live** (GHSA-xmrf-hxq9-m59m, from 2.0):

```
runtok:{run_id}:{phase}:{ttl}:{timestamp}:{signature}
```

- **Run.** A leaked token cannot be replayed against an unrelated run or used to download a different workspace's state. This has always held.
- **Phase.** `phase` is `plan` or `apply`, it is inside the signed message so the holder cannot edit it, and each endpoint that belongs to one phase checks it. So a plan-phase token can no longer post an apply result, upload an apply log, write state, or fetch the saved plan — and an apply-phase token cannot post a plan result or a policy/scan result. Five endpoints are not phase-checked: the four both phases genuinely use (config download, state download, Pulumi deployment read, resource profile), which say so at the call site, **and the cloud-identity mint** (`POST /runs/{run_id}/cloud-identity-tokens`), which does not. The mint stamps the presented token's phase into the JWT it issues, so a cloud trust policy on the `phase` claim still discriminates — but the endpoint itself accepts a runner token of either phase, and it is the one that converts a runner token into a cloud credential.
- **Lifetime.** The run's tokens are revoked when it reaches a terminal state, so a token sitting in a finished Job — or in a [debug-linger](#debug-mode-inspecting-a-failed-runner-pod) pod — stops working at that moment rather than at the end of its TTL. The auth path also refuses a token whose run is terminal or gone, which is what covers a token whose revocation was never recorded.
- **One narrow exception, and it is why your apply log is there at all.** The runner writes the combined phase log and the resource profile *at exit*, after the result it posts has already moved the run to `applied`. Taken literally, revocation therefore refused the last two uploads of every successful run: the run page showed the last live snapshot until that expired and then showed nothing, and a failed phase lost the log most worth having. So for **two minutes** after a run goes terminal, a token still scoped to that run and phase may `PUT` or `POST` to exactly four routes — `artifacts/plan-log`, `artifacts/apply-log`, `artifacts/configure-log` and `resource-profile` — and nothing else. Reads are refused, every other route is refused, and a run whose end time is not recorded gets no window at all, so what this permits is finishing an upload rather than acting.

`runners.maxTokenTTLSeconds` (default 4h) is the outer bound. A listener asks for the lifetime its Job needs — the Job's own deadline plus its launch and termination windows — and `runners.tokenTTLSeconds` (default 1h) is the fallback for a listener too old to ask. **A token must outlive the Job it belongs to**, so the ceiling has to clear `runners.configureTimeoutMinutes`; the shipped pair did not, and a configure past two hours lost its log, its per-host events and its resource profile to `401`s at exit.

**Version skew.** The phase claim is additive on the wire in both directions. A listener older than it sends no `phase` when it asks for a token, gets the four-field unphased form, and works exactly as before — an absent claim is read as "no claim" and the phase check is skipped, never as a mismatch. A listener newer than its API sends a `phase` the API ignores, and gets an unphased token. **The run-lifetime check is server-side only, so it applies whatever the runner and listener images are.** Upgrade the API first, then the listeners, to get the phase binding; neither order breaks a run.

Earlier text here claimed the phase binding before it existed. The per-phase Secret naming above is still collision avoidance between overlapping Jobs; it is now matched by a real per-phase scope.

### Per-phase vars Secret

Workspace variable **values** are delivered to the Job through a second per-phase Secret, created and named with the identical `ownerReference`→Job lifecycle as the auth Secret (so it cascade-GCs when the Job's TTL expires; the listener needs only `secrets: create` RBAC, no sweeper):

```
tprun-<run-short-id>-plan-vars     # plan-phase Job consumes this
tprun-<run-short-id>-apply-vars    # apply-phase Job consumes this
```

It holds:

- a `terraform.tfvars.json` blob — every native-category variable (sensitive and not), with its `hcl`/`structured` and `sensitive` flags. The Secret is **mounted read-only** at `/var/run/terrapod/vars`, and the runner dispatches its delivery on the workspace's engine: a Terraform run renders a `terrapod.auto.tfvars` from it before `init` (`hcl=true` → raw HCL expression, otherwise → quoted string), while a Pulumi run sets each key with `pulumi config set` on the selected stack (`sensitive` → `--secret`, `structured` → `--path`) and renders no file at all. One blob for every engine, because they carry one role; only the delivery differs. A `.auto.tfvars` file parses **identically on terraform and tofu** for any variable type — which is why the Terraform delivery uses a file rather than `TF_VAR_*` env (the env form diverges across engines for untyped complex values). The key keeps its Terraform name because a runner up to N-2 minors behind reads exactly this one.
- one key per env-category variable, each injected into the Job container via `secretKeyRef`.

No variable value — sensitive or not — ever appears in the Job spec, the listener logs, or `kubectl describe` output. Sensitive variables are protected by living only in this short-lived, cascade-GC'd Secret, not by masking.

**Each phase's Secret holds the variables resolved for that phase**, which is what
makes [apply-only variables](cloud-identity.md#apply-only-variables) work: a
variable marked `apply-only` is written into the `-apply-vars` Secret and is
absent from the `-plan-vars` one, so a plan Job never holds it on disk or in its
environment. The API resolves variables per phase when the listener claims the
run, so the narrowing happens server-side and the listener has nothing to decide.
Everything else about delivery is unchanged — same Secret, same mount, same
`secretKeyRef` injection, same `ownerReference` lifecycle.

---

## What a listener may and may not do

A listener **reports outcomes; it does not decide them**. Three boundaries enforce
that, and each closed a path that reached further than it looks.

**A listener may only report the transitions its Job can have produced.** The
status PATCH took a free `status`, and `planned -> confirmed` is a valid
transition — so a listener could confirm its own pool's planned runs, which skips
the `run:apply` capability check, the human confirmation itself, the staleness and
plan-expiry guards, the cloud-identity staleness check, the
CLI-configuration-version-on-a-VCS-workspace block and the mergeability gate. The
allowed set is now keyed on the `(from, to)` pair:

| from | to |
|---|---|
| `planning` | `planned`, `errored`, `queued` (the plan-phase unclaim) |
| `applying` | `applied`, `errored`, `confirmed` (the apply-phase unclaim) |
| `canceling` | `canceled`, `applied`, `errored` |

Anything else answers **403**. The pair matters: `confirmed` is the bypass from
`planned` and the legitimate unclaim from `applying`, so a rule keyed on the
target alone would either reopen the first or break the second. Re-reporting a
status a run already has is untouched, because that is a retry.

**The runner-token endpoint checks the caller's certificate.** It compared only
the path's listener id — which the caller chooses — so any holder of a valid
listener certificate from **any** pool could name another pool's listener and one
of its runs and be issued a runner token for it. Since per-workspace cloud
identity that reached the target workspace's federated credentials with claims no
cloud-side trust policy can distinguish from legitimate ones, so a low-trust pool
reached a high-trust pool's apply identity. The certificate is checked first, and
before the run-ownership check.

**A runner token is issued, and mints cloud identity, only while its phase is
running.** Both endpoints refused only terminal runs — and a **plan-only run
never reaches a terminal state**: it finishes in `planned` and stays there.
Speculative pull-request plans, module-impact plans and drift runs are all
plan-only, and are exactly the runs executing unmerged code, so for them the check
never engaged and an exfiltrated token kept working for its whole lifetime. The
rule is now the run's state: `planning` for a plan-phase token, `confirmed` or
`applying` for apply. Anything else answers **409**.

A requested `ttl` must be a positive integer, and
`runners.maxTokenTTLSeconds: 0` now means *the shipped default cap* rather than
*no cap at all*.

## Listener Identity

A listener is the long-lived Deployment that watches for runs and creates Job pods. It authenticates to the API with a short-lived X.509 certificate issued by the built-in CA. This section describes how that identity is bootstrapped, persisted, and renewed.

### Deployment-level identity

**Every pod in a listener Deployment shares one identity.** The cert/key/CA/listener-id live in a Kubernetes Secret named after the Deployment (`{release-fullname}-listener-credentials`) in the listener's own namespace. Multiple replicas read and write the same Secret using `resourceVersion` CAS, so pod replacement, rolling updates, and HPA scale-out never invalidate the identity. The Secret name is tied to the Deployment rather than `listener.name` so renaming the listener (changing its API-registered identity) doesn't orphan the Secret.

This is intentional: scaling the Deployment must not require new join tokens or new listener registrations on the API side. From the API's perspective a single `listener.name` corresponds to a single registered listener, regardless of replica count. (Each pod still heartbeats with a unique `{base_name}-{pod_name}` so stale pods can be tracked and aged out independently.)

### Bootstrap

On startup each pod runs the same flow:

1. Read the credentials Secret (name supplied via `TERRAPOD_CREDENTIALS_SECRET_NAME`, set by Helm to the Deployment fullname + `-credentials`). If it exists and has a valid cert/key/listener-id, adopt that identity and skip everything below.
2. If no Secret, call `POST /api/v1/agent-pools/join` with `TERRAPOD_JOIN_TOKEN`. The API issues a short-lived cert and returns the full identity.
3. Try to `create` the credentials Secret with that identity. On `409 AlreadyExists` another pod won the race — re-read the Secret and adopt the winner's identity instead. The cert this pod was just issued is silently dropped.
4. If the join token is exhausted (`401`/`403`) before this pod gets a chance, the pod backs off (1, 2, 4, ... up to 30s, ~3 min total budget) and re-reads the Secret. As soon as a peer pod's bootstrap completes, the loser adopts that identity. This is why the default `max_uses: 2` is enough even for large replica counts — only the first two pods ever consume token uses, the rest discover the Secret.

The default join token policy (`api.config.agent_pools.default_join_token_*`) creates tokens with `max_uses: 2` and a 1h expiry. Set either field to `null` via the API for unlimited uses or no expiry. Setting `max_uses: 1` is also fine for single-replica deployments — the bootstrap-race retry only matters when you scale up before the first pod completes.

**A token seeded by the bootstrap Job is bounded too** — one use and 24 hours, via
`bootstrap.poolTokenMaxUses` / `poolTokenTTLSeconds`. Step 1 above is why one use
is enough: the credentials Secret survives pod replacement, so only a listener
with no Secret to read ever presents the join token. The case for raising it to 2
is the same one the API's default exists for — the winning pod dying between
step 2 and step 3, with no use left for another to take over. An expired or spent
bootstrap token is not re-armed by a later `helm upgrade`; issue a replacement
through the API. See
[Security hardening → Bootstrap join tokens expire](security-hardening.md#bootstrap-join-tokens-expire).

### Renewal

Each pod independently runs a renewal loop:

- The renewal threshold is `cert_validity_seconds / 2 + pod_splay_seconds`, where `pod_splay_seconds` is a deterministic SHA-256 hash of `POD_NAME` in the range `[0, 30)`. The splay desynchronises pods that started in lockstep so they don't all hit `/renew` simultaneously.
- When a pod reaches its threshold, it **re-reads the Secret first**. If the cert in the Secret still has more remaining lifetime than this pod's threshold (plus a 30s skew margin), another pod has already renewed it — adopt and reset the timer.
- Otherwise call `POST /api/v1/listeners/{id}/renew` with up to 3 attempts (exponential backoff on 5xx / network errors; immediate failure on 401/403).
- On success, write the Secret with `resourceVersion` CAS. If another pod beat us to it (`409 Conflict`), re-read and adopt the peer's cert.
- On `401`/`403` from `/renew`, the cert is rejected (revoked, listener deleted, etc.) — clear the Secret and fall back to the join-token bootstrap flow.

The splay sits on the **renewal trigger**, not on startup. Adding sleeps to startup would fight Kubernetes scheduling and `minReadySeconds`; staggering renewal cycles is the right knob.

### Configuration

```yaml
# helm/terrapod/values.yaml
api:
  config:
    agent_pools:
      # Listener cert lifetime. Lower values surface bugs faster (default 1h).
      listener_cert_ttl_seconds: 3600
      # Defaults applied when admins create new join tokens via the API.
      # null = unlimited uses / no expiry.
      default_join_token_max_uses: 2
      default_join_token_ttl_seconds: 3600

listener:
  # Rolling update + minReadySeconds give the renewal cycles natural
  # stagger after a deploy: maxUnavailable=1 means one pod at a time,
  # minReadySeconds=30 spaces their POD_NAME-derived splays apart.
  strategy:
    maxSurge: 0
    maxUnavailable: 1
  minReadySeconds: 30
```

For Tilt local development, `values-local.yaml` overrides `listener_cert_ttl_seconds: 300` so a full bootstrap → renew → rotate cycle completes in a few minutes instead of an hour.

### Re-join after persistent auth failures

Renewal cannot recover from every rejection: an expired certificate cannot renew
itself, and a Redis listener registration that has aged out leaves a perfectly
valid cert that the API no longer recognises. The listener's last automatic
recovery is to **re-join the pool** — which consumes a join-token use, so it is
deliberately hard to trigger and bounded once triggered.

- **Three authoritative rejections**, not one. A single `401` can be a flap. The
  count survives transport failures on purpose: a listener whose cert has expired
  is usually failing to connect as well, and a counter reset by any error at all
  never reaches the threshold. A `401` from `/renew` and a `401` from the SSE
  stream count towards the same threshold.
- **One attempt a minute at most.** The count deliberately survives a *failed*
  re-join, so without a floor on the interval every later rejection would spend
  another token use.
- **The join happens before the Secret is written.** A re-join that fails leaves
  the listener exactly where it was, still holding the cert the API is rejecting.
  It does not destroy its own credential in order to discover that the join token
  is spent — which matters because an exhausted, revoked and **expired** token are
  indistinguishable from the listener's side, and the default token TTL is one
  hour.
- **A sibling's re-join is adopted, not duplicated.** The credentials Secret is
  read first, and a `resourceVersion` that has moved past the one this pod holds
  means another pod has already re-joined (or renewed); its identity is adopted
  instead of spending a second token use. So a fleet-wide registration expiry
  costs the deployment roughly one token use rather than one per pod. On a lost
  write race the winner is adopted, exactly as in renewal.

What an operator sees: `Forcing re-join due to persistent auth failures` at error
level, then either `Re-joined pool via token and wrote the credentials Secret` or
`Re-join failed`. Repeated re-joins eventually exhaust `max_uses` — worth an
alert on that first line.

If the join token is spent or expired, no automatic recovery is possible and the
listener keeps reporting the rejection until a usable token exists. Issue a
replacement through the API; see
[Manual identity reset](#operational-notes) below if you also want to force every
pod onto a fresh identity.

### Operational notes

- **Manual identity reset.** Delete the credentials Secret to force a fresh join on the next pod start: `kubectl -n terrapod delete secret {release-fullname}-listener-credentials` (find the exact name with `kubectl get secret -l app.kubernetes.io/component=listener`). This invalidates all running pods' certs on the next renewal. Rotate the join token first if the old one is no longer trusted.
- **Listener rename.** Because the Secret name follows the Deployment, changing `listener.name` rolls the API-registered identity but keeps the same Secret — the new identity simply overwrites it on next renewal. The old listener record in the API ages out of Redis when its heartbeats stop.
- **A listener name cannot move between pools.** Names live in one global namespace, so a join under a name already registered to a **different** pool is refused with `409` rather than moving the listener. Re-joining the *same* pool is unaffected — that is what the re-join path is for — and so is a rename, which takes a new name with it. What this stops is the Helm-driven way of moving a listener between pools: swapping the join token while keeping `listener.name` now fails permanently. Delete the old registration first (`DELETE /api/terrapod/v1/listeners/{id}`, which needs admin on the pool currently holding the name — plausibly another team's), or give the listener a new name. A listener image older than v1.9.0 has never seen a `409` on join and will most likely retry rather than surface it, so check the listener's own logs if a move seems not to take.
- **RBAC scope.** The listener ServiceAccount has `create` on Secrets in its own namespace and `get/list/watch/patch/update/delete` scoped by `resourceNames` to just the credentials Secret. The runner-namespace RBAC (Jobs, Pods, run-token Secrets) is separate.

---

## Troubleshooting

**`sts:TagSession` denied on a cross-account assume.** The deployment uses EKS Pod Identity and the workspace assumes a further role; both ends need that action granted. See the [runbook entry](runbooks.md#plan-fails-with-ststagsession-after-switching-to-eks-pod-identity).

## See Also

- [Architecture](architecture.md) -- runner listener, reconciler, ARC pattern
- [Cloud Credentials](cloud-credentials.md) -- workload identity setup
- [Deployment](deployment.md) -- full Helm configuration reference
- [Agent Pools](api-reference.md) -- pool and listener management

## Listener request signing

A listener's certificate is public material and is sent on every request, so the
certificate alone cannot prove who is calling — a captured header would be
replayable until it expired. Each listener request is therefore also signed with
the private key the CA issues at join:

| header | contents |
|---|---|
| `X-Terrapod-Client-Cert-Fingerprint` | the certificate's SHA-256 fingerprint, hex — **preferred** |
| `X-Terrapod-Client-Cert` | the certificate, base64 PEM — still accepted |
| `X-Terrapod-Listener-Timestamp` | unix seconds, accepted within 60s of the API's clock |
| `X-Terrapod-Listener-Nonce` | single-use random value, remembered for 120s |
| `X-Terrapod-Listener-Signature` | Ed25519 over `v1\n<METHOD>\n<path>\n<timestamp>\n<nonce>` |

### Rotating the listener CA

The CA that issues listener certificates can be replaced without taking the pool
offline:

```sh
curl -X POST -H "Authorization: Bearer $TOKEN" \
  https://terrapod.example.com/api/v1/listener-ca/actions/rotate
```

The new CA signs from that moment and **the previous one stays trusted for one
`listener_cert_ttl_seconds`** — exactly as long as a certificate it issued can still
be live. Listeners renew at half that, so the whole pool is on the new chain within
about half a certificate lifetime, with no re-join and no restart. `GET
/api/v1/listener-ca` lists the trust set, says which CA is signing, and reports
`meta.rotation-in-progress`.

Both are admin-only: the trust set is deployment-wide, not workspace-scoped.

Two things worth knowing. **Capability URLs minted before the rotation stop verifying
once the window closes**, because that signing key is derived from the CA private key
— so a log being streamed across a rotation may need re-opening. And **the CA is
node-local**, so in an HA pair you rotate each node and the two legitimately report
different fingerprints ([HA](high-availability.md)).

This is also how a deployment moves to a post-quantum CA, since
`api.config.agent_pools.ca_algorithm` is read only when a CA is generated — see
[post-quantum readiness](post-quantum.md).

### Identifying by fingerprint rather than by certificate

A listener sends **one** of the first two headers. The fingerprint is preferred and is
what a current listener sends; the certificate form is still accepted and is what an
older one sends, so a mixed pool works either way.

The API issued that certificate, so it already holds everything the certificate was
being used to carry. At issuance it records the public key and the expiry against the
fingerprint, which means a fingerprint alone identifies the listener, proves the
certificate is one we issued, and gives proof-of-possession a key to verify against.
Sending the certificate as well adds nothing.

**Nothing is weakened by the shorter form.** Expiry is still checked against the
recorded `not_after`, by the same clock, rather than being left to the cache's TTL —
that TTL carries 60 seconds of deliberate clock-skew slack, so relying on it would make
the boundary a property of the cache instead of the certificate. Proof of possession is
enforced identically, because a fingerprint is public material travelling on every
request and is replayable in exactly the way a certificate is. What the shorter form
*removes* is X.509 parsing of attacker-supplied bytes in the authentication path.

**There is nothing to configure and no upgrade order.** A listener learns which form to
send from the same join and renew responses that give it its identity (`cert_header_mode`
in the response body). An API that does not send that field — anything older — is simply
not asking, so the listener keeps sending its certificate. A listener that does not
understand the field ignores it, and the API still accepts certificates. After a restart
a listener sends certificates again until its next renewal, at most half the certificate
TTL, because the mode is deliberately not persisted in the credentials Secret.

**Why it matters beyond the saving.** With an Ed25519 CA this trades a 584-byte header
for a 64-character one. The reason it is load-bearing is post-quantum readiness: an
ML-DSA-65 certificate is roughly 10 KB once base64-encoded, which exceeds nginx's
default 8 KB per-header buffer, and ML-DSA-87 together with its signature header exceeds
Node's 16 KiB total. Sending the fingerprint leaves only the signature header, which
fits comfortably at every ML-DSA size — so this is what makes a post-quantum CA possible
at all. See [post-quantum readiness](post-quantum.md).

The signature binds the request to one method and one path, so a captured
signature cannot be pointed at a different endpoint, and the nonce means it
cannot be presented twice. Each retry re-signs, because the nonce is spent by the
first attempt.

The request body is deliberately not part of the signature. The weakness being
closed is replay of a credential rather than tampering with a payload — TLS
already covers integrity — and hashing bodies would mean buffering pod-log
uploads in an async handler.

Controlled by `api.config.agent_pools.require_listener_proof_of_possession`,
on by default. Turn it off only while a pool still runs pre-2.0 listeners, which
do not sign; see [upgrading to 2.0](upgrading-to-2.0.md).
