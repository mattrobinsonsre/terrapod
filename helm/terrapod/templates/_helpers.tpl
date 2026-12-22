{{/*
Expand the name of the chart.
*/}}
{{- define "terrapod.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
*/}}
{{- define "terrapod.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Name for a CLUSTER-SCOPED object. Use this for every ClusterRole,
ClusterRoleBinding, PriorityClass, webhook configuration — anything without a
namespace — and never `terrapod.fullname` on its own.

Terrapod is single-organization by design, so separating business units means
running an instance per tenant, and two instances in one cluster is a topology
we actively recommend. `terrapod.fullname` is derived from the release name, so
two installs in different namespaces that share one — `helm install terrapod` in
each, the obvious thing to do — render the IDENTICAL cluster-scoped object.

Then either the second install fails outright (the object is owned by another
release), or, if it is adopted, the binding's subjects are replaced and the first
install silently loses the permission; and `helm uninstall` of either deletes the
shared object out from under the one still running. Qualifying with the namespace
makes the name unique by construction rather than by operator convention (#1181).
*/}}
{{- define "terrapod.clusterScopedName" -}}
{{- printf "%s-%s" (include "terrapod.fullname" .) .Release.Namespace | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "terrapod.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "terrapod.labels" -}}
helm.sh/chart: {{ include "terrapod.chart" . }}
{{ include "terrapod.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- with .Values.global.commonLabels }}
{{ toYaml . }}
{{- end }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "terrapod.selectorLabels" -}}
app.kubernetes.io/name: {{ include "terrapod.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
API selector labels
*/}}
{{- define "terrapod.api.selectorLabels" -}}
{{ include "terrapod.selectorLabels" . }}
app.kubernetes.io/component: api
{{- end }}

{{/*
Listener selector labels
*/}}
{{- define "terrapod.listener.selectorLabels" -}}
{{ include "terrapod.selectorLabels" . }}
app.kubernetes.io/component: listener
{{- end }}

{{/*
Create the name of the service account to use
*/}}
{{- define "terrapod.serviceAccountName" -}}
{{- if .Values.api.serviceAccount.create }}
{{- default (include "terrapod.fullname" .) .Values.api.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.api.serviceAccount.name }}
{{- end }}
{{- end }}

{{/*
Runner Job service account name.
When runners.serviceAccount.create=true: defaults to "<fullname>-runner".
When create=false: uses runners.serviceAccount.name, or "default" if unset.
*/}}
{{- define "terrapod.runnerServiceAccountName" -}}
{{- if .Values.runners.serviceAccount.create }}
{{- default (printf "%s-runner" (include "terrapod.fullname" .)) .Values.runners.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.runners.serviceAccount.name }}
{{- end }}
{{- end }}

{{/*
The APPLY phase's runner service account name (#2189), or "" when the feature
is off. Empty is the mechanism: the ConfigMap key and the ServiceAccount object
are both rendered only when this is non-empty, so a deployment that sets
nothing keeps one account for every phase and a byte-identical rendered spec.
*/}}
{{- define "terrapod.runnerApplyServiceAccountName" -}}
{{- $sa := .Values.runners.applyServiceAccount | default dict }}
{{- if $sa.create }}
{{- default (printf "%s-runner-apply" (include "terrapod.fullname" .)) $sa.name }}
{{- else }}
{{- default "" $sa.name }}
{{- end }}
{{- end }}

{{/*
The CONFIGURE phase's runner service account name (#2190), or "" when the
feature is off. Same mechanism as the apply one above: empty means the ConfigMap
key and the ServiceAccount object are both unrendered, so a deployment that sets
nothing keeps one account for every phase.

Absent means "use the PLAN's", not "use the apply's" -- a configure holds no
cloud-mutating role by nature, so falling back to the apply account would hand
every configure the cloud write principal.
*/}}
{{- define "terrapod.runnerConfigureServiceAccountName" -}}
{{- $sa := .Values.runners.configureServiceAccount | default dict }}
{{- if $sa.create }}
{{- default (printf "%s-runner-configure" (include "terrapod.fullname" .)) $sa.name }}
{{- else }}
{{- default "" $sa.name }}
{{- end }}
{{- end }}

{{/*
Listener service account name.
*/}}
{{- define "terrapod.listenerServiceAccountName" -}}
{{- if .Values.listener.serviceAccount.create }}
{{- default (printf "%s-listener" (include "terrapod.fullname" .)) .Values.listener.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.listener.serviceAccount.name }}
{{- end }}
{{- end }}

{{/*
Listener credentials Secret name. Tied to the listener Deployment name so the
Secret follows the Deployment's lifecycle (rename/delete cleans up naturally)
and is unique per Helm release even if multiple releases share `listener.name`.
*/}}
{{- define "terrapod.listenerCredentialsSecretName" -}}
{{- printf "%s-listener-credentials" (include "terrapod.fullname" .) -}}
{{- end -}}

{{/*
Name and key of the Secret holding the listener's JOIN token -- an operator's own
`listener.existingSecret` when they have one, otherwise the chart-managed Secret
rendered from `listener.joinToken` (GHSA-93m3-v3h4-4qvw).

Distinct from terrapod.listenerCredentialsSecretName above, which is the Secret
the LISTENER writes its issued certificate into. This one is the credential it
presents to be issued that certificate in the first place.

There is no empty case for the name and no literal fallback: the Deployment
renders the env var only when a token is configured at all, so these are only
consulted when one of the two paths applies.
*/}}
{{- define "terrapod.listener.joinTokenSecretName" -}}
{{- if .Values.listener.existingSecret -}}
{{- .Values.listener.existingSecret -}}
{{- else -}}
{{- printf "%s-listener-join-token" (include "terrapod.fullname" .) -}}
{{- end -}}
{{- end -}}

{{- define "terrapod.listener.joinTokenSecretKey" -}}
{{- if .Values.listener.existingSecret -}}
{{- .Values.listener.joinTokenKey | default "join_token" -}}
{{- else -}}
join_token
{{- end -}}
{{- end -}}

{{/*
Get the API image reference, defaulting tag to appVersion
*/}}
{{- define "terrapod.api.image" -}}
{{- $repo := .Values.api.image.repository -}}
{{- if .Values.global.imageRegistry -}}
{{- $repo = printf "%s/%s" .Values.global.imageRegistry (trimPrefix "ghcr.io/" $repo) -}}
{{- end -}}
{{- $tag := default .Chart.AppVersion .Values.api.image.tag -}}
{{- printf "%s:%s" $repo $tag -}}
{{- end }}

{{/*
Get the listener image reference, defaulting tag to appVersion
*/}}
{{- define "terrapod.listener.image" -}}
{{- $repo := .Values.listener.image.repository -}}
{{- if .Values.global.imageRegistry -}}
{{- $repo = printf "%s/%s" .Values.global.imageRegistry (trimPrefix "ghcr.io/" $repo) -}}
{{- end -}}
{{- $tag := default .Chart.AppVersion .Values.listener.image.tag -}}
{{- printf "%s:%s" $repo $tag -}}
{{- end }}

{{/*
Get the migrations image reference, defaulting tag to appVersion
*/}}
{{- define "terrapod.migrations.image" -}}
{{- $repo := .Values.migrations.image.repository -}}
{{- if .Values.global.imageRegistry -}}
{{- $repo = printf "%s/%s" .Values.global.imageRegistry (trimPrefix "ghcr.io/" $repo) -}}
{{- end -}}
{{- $tag := default .Chart.AppVersion .Values.migrations.image.tag -}}
{{- printf "%s:%s" $repo $tag -}}
{{- end }}

{{/*
Get the runner image repository with registry override applied.
Used in the runner ConfigMap (not a full image:tag ref since the ConfigMap
has separate repository and tag fields).
*/}}
{{- define "terrapod.runner.imageRepo" -}}
{{- $repo := .Values.runners.image.repository -}}
{{- if .Values.global.imageRegistry -}}
{{- $repo = printf "%s/%s" .Values.global.imageRegistry (trimPrefix "ghcr.io/" $repo) -}}
{{- end -}}
{{- $repo -}}
{{- end }}

{{/*
Get the runner namespace (defaults to release namespace)
*/}}
{{- define "terrapod.runnerNamespace" -}}
{{- default .Release.Namespace .Values.listener.runnerNamespace -}}
{{- end }}

{{/*
"true" when runner Jobs land in a namespace of their own, "" when they share the
release namespace with the control plane (GHSA-p8xx-7rwg-9f72).

Two things have to change shape in the separated topology and nothing else can
tell them apart: the API's NetworkPolicy peer for runners needs a
namespaceSelector, and the runner Namespace itself has to exist. An empty
`listener.runnerNamespace` and one set to the release namespace are the same
arrangement, so both answer "".
*/}}
{{- define "terrapod.runnerNamespaceIsSeparate" -}}
{{- if and .Values.listener.runnerNamespace (ne .Values.listener.runnerNamespace .Release.Namespace) -}}
true
{{- end -}}
{{- end }}

{{/*
The in-cluster API URL, fully qualified (GHSA-p8xx-7rwg-9f72).

**Fully qualified on purpose, and the FQDN is the point.** This becomes
`server_url` in runners.yaml, which the listener uses for its own calls AND
hands to every runner Job as `TP_API_URL`. A bare Service name resolves only
through the pod's own DNS search path, so it works from the release namespace
and fails from anywhere else -- which is to say it fails in exactly the topology
we recommend, where runner Jobs live in a namespace of their own. Making the
default depend on a name that only resolves while the isolation is OFF is the
wrong way round.

Resolving a FQDN costs nothing from the release namespace either, so there is
one form rather than a branch. `proxy.noProxy` already carries
`.svc.cluster.local`, so this stays proxy-exempt.
*/}}
{{- define "terrapod.inClusterAPIURL" -}}
{{- printf "http://%s-api.%s.svc.cluster.local:8000" (include "terrapod.fullname" .) .Release.Namespace -}}
{{- end }}

{{/*
Web selector labels
*/}}
{{- define "terrapod.web.selectorLabels" -}}
{{ include "terrapod.selectorLabels" . }}
app.kubernetes.io/component: web
{{- end }}

{{/*
Get the web image reference, defaulting tag to appVersion
*/}}
{{- define "terrapod.web.image" -}}
{{- $repo := .Values.web.image.repository -}}
{{- if .Values.global.imageRegistry -}}
{{- $repo = printf "%s/%s" .Values.global.imageRegistry (trimPrefix "ghcr.io/" $repo) -}}
{{- end -}}
{{- $tag := default .Chart.AppVersion .Values.web.image.tag -}}
{{- printf "%s:%s" $repo $tag -}}
{{- end }}

{{/*
Pod anti-affinity block.
Usage: {{ include "terrapod.podAntiAffinity" (dict "enabled" .Values.api.podAntiAffinity.enabled "affinity" .Values.api.affinity "labels" (include "terrapod.api.selectorLabels" .)) }}
When .affinity is non-empty it is used as a full override. Otherwise, if
.enabled is true, auto-generates required node anti-affinity + preferred AZ
anti-affinity using the provided selector labels.
*/}}
{{- define "terrapod.podAntiAffinity" -}}
{{- if .affinity }}
      affinity:
        {{- toYaml .affinity | nindent 8 }}
{{- else if .enabled }}
      affinity:
        podAntiAffinity:
          requiredDuringSchedulingIgnoredDuringExecution:
            - labelSelector:
                matchLabels:
                  {{- .labels | nindent 18 }}
              topologyKey: kubernetes.io/hostname
          preferredDuringSchedulingIgnoredDuringExecution:
            - weight: 100
              podAffinityTerm:
                labelSelector:
                  matchLabels:
                    {{- .labels | nindent 20 }}
                topologyKey: topology.kubernetes.io/zone
{{- end }}
{{- end -}}

{{/*
Web service account name.
*/}}
{{- define "terrapod.webServiceAccountName" -}}
{{- if .Values.web.serviceAccount.create }}
{{- default (printf "%s-web" (include "terrapod.fullname" .)) .Values.web.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.web.serviceAccount.name }}
{{- end }}
{{- end }}

{{/*
Validate storage configuration — exactly one backend must be configured.
*/}}
{{- define "terrapod.validateStorageConfig" -}}
{{- $backend := .Values.api.config.storage.backend -}}
{{- if not (or (eq $backend "s3") (eq $backend "azure") (eq $backend "gcs") (eq $backend "filesystem")) -}}
{{- fail (printf "Invalid storage backend: %s. Must be one of: s3, azure, gcs, filesystem" $backend) -}}
{{- end -}}
{{- if eq $backend "s3" -}}
  {{- if not .Values.api.config.storage.s3.bucket -}}
  {{- fail "storage.s3.bucket is required when backend is s3" -}}
  {{- end -}}
{{- end -}}
{{- if eq $backend "azure" -}}
  {{- if not .Values.api.config.storage.azure.account_name -}}
  {{- fail "storage.azure.account_name is required when backend is azure" -}}
  {{- end -}}
  {{- if not .Values.api.config.storage.azure.container_name -}}
  {{- fail "storage.azure.container_name is required when backend is azure" -}}
  {{- end -}}
{{- end -}}
{{- if eq $backend "gcs" -}}
  {{- if not .Values.api.config.storage.gcs.bucket -}}
  {{- fail "storage.gcs.bucket is required when backend is gcs" -}}
  {{- end -}}
{{- end -}}
{{- if eq $backend "filesystem" -}}
  {{- if and (or (gt (int .Values.api.replicas) 1) .Values.api.autoscaling.enabled) (not .Values.storage.filesystem.allowMultiReplica) -}}
  {{- fail "Filesystem storage backend does not support multiple API replicas. Set api.replicas=1 and api.autoscaling.enabled=false, or use a cloud storage backend (s3, azure, gcs). (Single-node dev/eval only: storage.filesystem.allowMultiReplica=true relaxes this — safe ONLY when every replica lands on the one node sharing the ReadWriteOnce PVC.)" -}}
  {{- end -}}
{{- end -}}
{{- end -}}

{{/*
Validate ingress requires web UI to be enabled.
*/}}
{{- define "terrapod.validateIngressWeb" -}}
{{- if and .Values.ingress.enabled (not .Values.web.enabled) -}}
{{- fail "Ingress is enabled but web.enabled is false. The Ingress routes to the web frontend — set web.enabled=true or disable the Ingress." -}}
{{- end -}}
{{- end -}}

{{/*
Validate the optional webhook Ingress:
  - hostname is required when enabled (every public-internet caller resolves it)
  - web.enabled is required (the webhook Ingress routes to the web BFF, same
    as the management Ingress)
  - the RESOLVED path set must be non-empty. That is not the same as the
    operator's list: when the OIDC issuer is enabled the chart adds its two
    paths itself, so `paths: []` is the supported way to publish the issuer
    and no webhook path at all — a first-class configuration for a deployment
    that polls VCS. Judging the operator's list alone would refuse exactly
    the arrangement values.yaml advertises.
*/}}
{{- define "terrapod.validateWebhookIngress" -}}
{{- if .Values.webhookIngress.enabled -}}
{{- if not .Values.webhookIngress.hostname -}}
{{- fail "webhookIngress.enabled is true but webhookIngress.hostname is empty. Set the public hostname VCS webhooks (and any run-task callbacks) will reach Terrapod at." -}}
{{- end -}}
{{- if not .Values.web.enabled -}}
{{- fail "webhookIngress.enabled is true but web.enabled is false. The webhook Ingress routes to the web frontend — set web.enabled=true." -}}
{{- end -}}
{{- if and (not .Values.webhookIngress.paths) (not ((.Values.api.config.auth).oidc_issuer).enabled) -}}
{{- fail "webhookIngress.enabled is true but webhookIngress.paths is empty and the OIDC issuer is disabled, so the Ingress would accept nothing. The default allow-list ships in values.yaml. To publish ONLY the issuer and no webhook path, set api.config.auth.oidc_issuer.enabled=true — the chart adds the two issuer paths itself." -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Resolve the public webhook URL (no trailing slash, with scheme). Used by
configmap-api.yaml to default `api.config.public_webhook_url` when the
operator hasn't set it explicitly. Returns empty when no webhook Ingress
is configured — the API server then falls back to `external_url` for
webhook URL generation.
*/}}
{{- define "terrapod.publicWebhookURL" -}}
{{- if and .Values.webhookIngress.enabled .Values.webhookIngress.hostname -}}
{{- $scheme := ternary "https" "http" .Values.webhookIngress.tls -}}
{{- printf "%s://%s" $scheme .Values.webhookIngress.hostname -}}
{{- end -}}
{{- end -}}

{{/*
Validate the optional internal Ingress:
  - hostname is required when enabled (the internal route resolves to it)
  - web.enabled is required (this Ingress routes to the web BFF, same as
    the management Ingress)
  - paths must be non-empty (default is "/")
*/}}
{{- define "terrapod.validateInternalIngress" -}}
{{- if .Values.internalIngress.enabled -}}
{{- if not .Values.internalIngress.hostname -}}
{{- fail "internalIngress.enabled is true but internalIngress.hostname is empty. Set the internal hostname that listener pods and runner Jobs will use to reach Terrapod." -}}
{{- end -}}
{{- if not .Values.web.enabled -}}
{{- fail "internalIngress.enabled is true but web.enabled is false. The internal Ingress routes to the web frontend — set web.enabled=true." -}}
{{- end -}}
{{- if not .Values.internalIngress.paths -}}
{{- fail "internalIngress.enabled is true but internalIngress.paths is empty. The default (paths: [\"/\"]) ships in values.yaml; an empty list would produce an Ingress that accepts nothing." -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Resolve the internal API URL (no trailing slash, with scheme). Returns
empty when the internal Ingress isn't configured. Operators wire this
into listener.apiUrl when they want listeners + runners to use the
internal route while users + CLI traffic continue to enter through the
primary `ingress`.
*/}}
{{- define "terrapod.internalAPIURL" -}}
{{- if and .Values.internalIngress.enabled .Values.internalIngress.hostname -}}
{{- $scheme := ternary "https" "http" .Values.internalIngress.tls -}}
{{- printf "%s://%s" $scheme .Values.internalIngress.hostname -}}
{{- end -}}
{{- end -}}

{{/*
Embedded-datastore helpers (eval/dev only — see postgresql.deploy / redis.deploy).
When the chart deploys its own Postgres/Redis, these resolve the connection
target so consumers (api, migrations, bootstrap) need no manual url/secret.
*/}}

{{/*
Name of the Secret holding the database URL: an operator-provided existingSecret
if set; the chart-managed embedded secret when postgresql.deploy=true; otherwise
the chart-managed secret this chart renders from `postgresql.url`.

**There is no longer a literal-env fallback, and that is the point
(GHSA-93m3-v3h4-4qvw).** A URL supplied in `postgresql.url` used to be rendered
straight into the env of the API Deployment and four Jobs, so anyone with read on
Deployments or Jobs -- or running `helm get values` -- read the database
credentials out of the manifest. It now goes into `secret-database-url.yaml` and
reaches every consumer by `secretKeyRef`, which is the same channel
`existingSecret` has always used.

So this returns empty only when there is no database configured at all, and the
`{{- else if .Values.postgresql.url }}` literal branch the consumers used to
carry is unreachable. Do not re-add one: it would put the DSN back in the
manifest for exactly the operators who did not supply their own Secret.
*/}}
{{- define "terrapod.postgresql.secretName" -}}
{{- if .Values.postgresql.existingSecret -}}
{{- .Values.postgresql.existingSecret -}}
{{- else if .Values.postgresql.deploy -}}
{{- printf "%s-postgresql" (include "terrapod.fullname" .) -}}
{{- else if .Values.postgresql.url -}}
{{- printf "%s-database-url" (include "terrapod.fullname" .) -}}
{{- end -}}
{{- end -}}

{{- define "terrapod.postgresql.secretKey" -}}
{{- if .Values.postgresql.existingSecret -}}
{{- .Values.postgresql.existingSecretKey | default "url" -}}
{{- else -}}
url
{{- end -}}
{{- end -}}

{{/*
Effective Redis URL: redis.url if set; otherwise the embedded service when
redis.deploy=true; otherwise empty.
*/}}
{{- define "terrapod.redis.url" -}}
{{- if .Values.redis.url -}}
{{- .Values.redis.url -}}
{{- else if .Values.redis.deploy -}}
{{- printf "redis://%s-redis:6379" (include "terrapod.fullname" .) -}}
{{- end -}}
{{- end -}}

{{/*
─── Egress: forward proxy + custom CA trust (#592) ──────────────────────────
Helpers shared by every component that makes outbound calls (api, web, listener,
migrations/bootstrap Jobs, runner Jobs). All take the ROOT context unless noted.
*/}}

{{/*
Forward-proxy env vars. Emits BOTH upper- and lower-case HTTP_PROXY/HTTPS_PROXY/
NO_PROXY when proxy.enabled. no_proxy = cluster-internal defaults + in-cluster
service names + the operator's proxy.noProxy list. Include inside a container
`env:` list.
*/}}
{{- define "terrapod.proxyEnv" -}}
{{- if .Values.proxy.enabled -}}
{{- $fn := include "terrapod.fullname" . -}}
{{- $defaults := list "localhost" "127.0.0.1" ".svc" ".svc.cluster.local" ".cluster.local" (printf "%s-api" $fn) (printf "%s-web" $fn) (printf "%s-postgresql" $fn) (printf "%s-redis" $fn) -}}
{{- $no := join "," (concat $defaults (.Values.proxy.noProxy | default (list))) -}}
- name: HTTP_PROXY
  value: {{ .Values.proxy.httpProxy | quote }}
- name: http_proxy
  value: {{ .Values.proxy.httpProxy | quote }}
- name: HTTPS_PROXY
  value: {{ .Values.proxy.httpsProxy | quote }}
- name: https_proxy
  value: {{ .Values.proxy.httpsProxy | quote }}
- name: NO_PROXY
  value: {{ $no | quote }}
- name: no_proxy
  value: {{ $no | quote }}
{{- end -}}
{{- end -}}

{{/* True ("true"/"") when a custom outbound CA bundle is configured. */}}
{{- define "terrapod.caBundle.enabled" -}}
{{- if and .Values.caBundle.enabled (or .Values.caBundle.inline .Values.caBundle.existingConfigMap .Values.caBundle.existingSecret) -}}true{{- end -}}
{{- end -}}

{{/* The custom CA filename (key within the ConfigMap/Secret). */}}
{{- define "terrapod.caBundle.key" -}}
{{- .Values.caBundle.key | default "ca-extra.pem" -}}
{{- end -}}

{{/*
Volumes for the merge components (Python/Go/git): the raw custom CA source
(ConfigMap or Secret) + an emptyDir for the init-container-merged bundle.
*/}}
{{- define "terrapod.caBundle.volumes" -}}
{{- if eq (include "terrapod.caBundle.enabled" .) "true" }}
- name: ca-src
  {{- if .Values.caBundle.existingSecret }}
  secret:
    secretName: {{ .Values.caBundle.existingSecret }}
  {{- else }}
  configMap:
    name: {{ .Values.caBundle.existingConfigMap | default (printf "%s-ca-bundle" (include "terrapod.fullname" .)) }}
  {{- end }}
- name: ca-merged
  emptyDir: {}
{{- end }}
{{- end -}}

{{/* Volume for web (Node): just the raw custom CA source (no merge). */}}
{{- define "terrapod.caBundle.volumesNode" -}}
{{- if eq (include "terrapod.caBundle.enabled" .) "true" }}
- name: ca-src
  {{- if .Values.caBundle.existingSecret }}
  secret:
    secretName: {{ .Values.caBundle.existingSecret }}
  {{- else }}
  configMap:
    name: {{ .Values.caBundle.existingConfigMap | default (printf "%s-ca-bundle" (include "terrapod.fullname" .)) }}
  {{- end }}
{{- end }}
{{- end -}}

{{/*
Init container that MERGES the image's system roots with the supplied CA(s) into
one bundle on the ca-merged emptyDir. Arg: dict "root" $ "image" <image string>.
*/}}
{{- define "terrapod.caBundle.initContainer" -}}
{{- $root := .root -}}
{{- if eq (include "terrapod.caBundle.enabled" $root) "true" }}
- name: ca-merge
  image: {{ .image }}
  imagePullPolicy: {{ .pullPolicy | default "IfNotPresent" }}
  command: ["/bin/sh", "-c", "cat /etc/ssl/certs/ca-certificates.crt /etc/terrapod-ca-src/{{ include "terrapod.caBundle.key" $root }} > /etc/terrapod-ca/ca-bundle.crt"]
  securityContext:
    allowPrivilegeEscalation: false
    readOnlyRootFilesystem: true
    capabilities:
      drop: ["ALL"]
    seccompProfile:
      type: RuntimeDefault
  volumeMounts:
    - name: ca-src
      mountPath: /etc/terrapod-ca-src
      readOnly: true
    - name: ca-merged
      mountPath: /etc/terrapod-ca
{{- end }}
{{- end -}}

{{/* Main-container volumeMount for the merged bundle (merge components). */}}
{{- define "terrapod.caBundle.volumeMounts" -}}
{{- if eq (include "terrapod.caBundle.enabled" .) "true" }}
- name: ca-merged
  mountPath: /etc/terrapod-ca
  readOnly: true
{{- end }}
{{- end -}}

{{/* Main-container volumeMount for web (Node): the raw CA source. */}}
{{- define "terrapod.caBundle.volumeMountsNode" -}}
{{- if eq (include "terrapod.caBundle.enabled" .) "true" }}
- name: ca-src
  mountPath: /etc/terrapod-ca-src
  readOnly: true
{{- end }}
{{- end -}}

{{/*
Raw-source CA mount for the LISTENER (#592). The listener needs the raw custom
CA (not just its own merged bundle) so it can ship it into a per-run Secret in
the runner namespace, where the runner Job merges it with the runner image's
roots. Same mount as the Node helper; named distinctly so the intent is clear.
*/}}
{{- define "terrapod.caBundle.volumeMountsSource" -}}
{{- if eq (include "terrapod.caBundle.enabled" .) "true" }}
- name: ca-src
  mountPath: /etc/terrapod-ca-src
  readOnly: true
{{- end }}
{{- end -}}

{{/* CA trust env for Python/Go/git/curl components → the merged bundle. */}}
{{- define "terrapod.caBundle.env" -}}
{{- if eq (include "terrapod.caBundle.enabled" .) "true" }}
- name: SSL_CERT_FILE
  value: /etc/terrapod-ca/ca-bundle.crt
- name: REQUESTS_CA_BUNDLE
  value: /etc/terrapod-ca/ca-bundle.crt
- name: CURL_CA_BUNDLE
  value: /etc/terrapod-ca/ca-bundle.crt
- name: GIT_SSL_CAINFO
  value: /etc/terrapod-ca/ca-bundle.crt
{{- end }}
{{- end -}}

{{/* CA trust env for web (Node): NODE_EXTRA_CA_CERTS appends to built-in roots. */}}
{{- define "terrapod.caBundle.envNode" -}}
{{- if eq (include "terrapod.caBundle.enabled" .) "true" }}
- name: NODE_EXTRA_CA_CERTS
  value: /etc/terrapod-ca-src/{{ include "terrapod.caBundle.key" . }}
{{- end }}
{{- end -}}

{{/*
Vault instance helpers (#1650). Each takes ONE entry of
api.config.vault.instances. The ConfigMap and the API Deployment both call
them, so the path the chart projects a token or CA to and the path the config
tells the client to read cannot drift apart.
*/}}
{{- define "terrapod.vault.method" -}}
{{- (.auth).method | default "kubernetes" -}}
{{- end -}}

{{/* "true" when the instance reads a projected, audience-scoped ServiceAccount
token: jwt always; kubernetes only when it sets an audience. */}}
{{- define "terrapod.vault.projectsToken" -}}
{{- $m := include "terrapod.vault.method" . -}}
{{- if or (eq $m "jwt") (and (eq $m "kubernetes") (.auth).audience) -}}true{{- end -}}
{{- end -}}

{{/* The auth mount: `jwt` for a jwt instance that does not name one. */}}
{{- define "terrapod.vault.mount" -}}
{{- (.auth).mount | default (ternary "jwt" "kubernetes" (eq (include "terrapod.vault.method" .) "jwt")) -}}
{{- end -}}

{{/* The projected token's audience: `vault` by default for jwt, none otherwise. */}}
{{- define "terrapod.vault.audience" -}}
{{- if eq (include "terrapod.vault.method" .) "jwt" -}}
{{- (.auth).audience | default "vault" -}}
{{- else -}}
{{- (.auth).audience | default "" -}}
{{- end -}}
{{- end -}}

{{/* The token file the client reads on each login. */}}
{{- define "terrapod.vault.tokenPath" -}}
{{- $m := include "terrapod.vault.method" . -}}
{{- if (.auth).token_path -}}
{{- (.auth).token_path -}}
{{- else if eq (include "terrapod.vault.projectsToken" .) "true" -}}
/var/run/secrets/terrapod/vault/{{ .name }}/token
{{- else if eq $m "kubernetes" -}}
/var/run/secrets/kubernetes.io/serviceaccount/token
{{- end -}}
{{- end -}}

{{/* Where the instance's custom CA is mounted, or "" when it pins none. */}}
{{- define "terrapod.vault.caFile" -}}
{{- if (.tls).ca_secret -}}/etc/terrapod/vault-ca/{{ .name }}/ca.crt{{- end -}}
{{- end -}}

{{/*
Resolved priorityClassName for a control-plane component (api/listener/web,
#751). The component's own explicit value always wins; otherwise, when
priorityClasses.create is true, fall back to the created control-plane class.
Empty string (falsy) when neither applies. Call with:
  (dict "explicit" .Values.api.priorityClassName "root" .)
*/}}
{{- define "terrapod.controlPlanePriorityClassName" -}}
{{- if .explicit -}}
{{- .explicit -}}
{{- else if .root.Values.priorityClasses.create -}}
{{- .root.Values.priorityClasses.controlPlane.name -}}
{{- end -}}
{{- end -}}

{{/*
Resolved priority_class_name for runner Jobs (#751). runners.priorityClassName
wins; otherwise, when priorityClasses.create AND the runner class is enabled,
fall back to the created runner class. Empty (falsy) when neither applies.
Call with the root context (.).
*/}}
{{- define "terrapod.runnerPriorityClassName" -}}
{{- if .Values.runners.priorityClassName -}}
{{- .Values.runners.priorityClassName -}}
{{- else if and .Values.priorityClasses.create .Values.priorityClasses.runner.enabled -}}
{{- .Values.priorityClasses.runner.name -}}
{{- end -}}
{{- end -}}

{{/*
The in-cluster API URL the web pod talks to.

A helper rather than a literal because TWO containers need the same value: the
web container reads it as `API_URL`, and the storage-rewrite init container
bakes it into the routes manifest. If they disagreed, the pod would proxy
storage reads to one host while serving everything else from another -- which is
#47 with the two halves of the deployment arguing.

`web.apiUrl` overrides the computed default, and overriding it does NOT weaken
that: both callers still resolve through this one helper, so they cannot
disagree whatever it returns. What it removes is an asymmetry -- `listener.apiUrl`
has always been an operator value and may be `https://`, while this was a
hardcoded `http://` with nothing explaining the difference (#2840).

Leave it empty in an ordinary cluster, and under a service mesh too: a mesh
intercepts at the network layer, so `http://` is already upgraded transparently
and needs no change here. It earns its keep where TLS is terminated by something
the mesh does not model -- an explicitly-configured TLS sidecar or proxy that
expects `https://`.
*/}}
{{- define "terrapod.web.apiUrl" -}}
{{- if .Values.web.apiUrl -}}
{{- .Values.web.apiUrl -}}
{{- else -}}
http://{{ include "terrapod.fullname" . }}-api:8000
{{- end -}}
{{- end }}
