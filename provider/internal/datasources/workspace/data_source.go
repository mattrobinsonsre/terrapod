// Package workspace implements the terrapod_workspace data source.
//
// API Contract: GET /api/v1/workspaces/{name}  (the native show takes an id or a name)
// Looks up a single workspace by name. Returns all workspace attributes.
// See resources/workspace/model.go for full attribute mapping.
package workspace

import (
	"context"
	"fmt"

	"github.com/hashicorp/terraform-plugin-framework/attr"
	"github.com/hashicorp/terraform-plugin-framework/datasource"
	"github.com/hashicorp/terraform-plugin-framework/datasource/schema"
	"github.com/hashicorp/terraform-plugin-framework/diag"
	"github.com/hashicorp/terraform-plugin-framework/types"

	terrapod "github.com/mattrobinsonsre/terrapod/go-terrapod"
	"github.com/mattrobinsonsre/terrapod/provider/internal/client"
)

var _ datasource.DataSource = &workspaceDataSource{}

type workspaceDataSource struct {
	tc *terrapod.Client
}

type workspaceDataSourceModel struct {
	ID                            types.String `tfsdk:"id"`
	Name                          types.String `tfsdk:"name"`
	ExecutionMode                 types.String `tfsdk:"execution_mode"`
	AutoApplyMode                 types.String `tfsdk:"auto_apply_mode"`
	ExecutionBackend              types.String `tfsdk:"execution_backend"`
	Engine                        types.String `tfsdk:"engine"`
	PulumiBindPlan                types.Bool   `tfsdk:"pulumi_bind_plan"`
	EngineVersion                 types.String `tfsdk:"engine_version"`
	StorageLocation               types.String `tfsdk:"storage_location"`
	TerraformVersion              types.String `tfsdk:"terraform_version"`
	TerragruntEnabled             types.Bool   `tfsdk:"terragrunt_enabled"`
	TerragruntVersion             types.String `tfsdk:"terragrunt_version"`
	AnsibleVersion                types.String `tfsdk:"ansible_version"`
	AnsibleExecutionEnvironment   types.String `tfsdk:"ansible_execution_environment"`
	PlanApplyEnabled              types.Bool   `tfsdk:"plan_apply_enabled"`
	ConfigureEnabled              types.Bool   `tfsdk:"configure_enabled"`
	HelmEnabled                   types.Bool   `tfsdk:"helm_enabled"`
	DefaultRunKind                types.String `tfsdk:"default_run_kind"`
	AutoConfigureEnabled          types.Bool   `tfsdk:"auto_configure_enabled"`
	ConfigureAfterApply           types.Bool   `tfsdk:"configure_after_apply"`
	ConfigureAllHosts             types.Bool   `tfsdk:"configure_all_hosts"`
	ScheduledConfigureEnabled     types.Bool   `tfsdk:"scheduled_configure_enabled"`
	ScheduledConfigureCron        types.String `tfsdk:"scheduled_configure_cron"`
	ScheduledConfigureTimezone    types.String `tfsdk:"scheduled_configure_timezone"`
	ScheduledConfigureLastAt      types.String `tfsdk:"scheduled_configure_last_at"`
	SSHHostKeyPolicy              types.String `tfsdk:"ssh_host_key_policy"`
	DynamicInventoryEnabled       types.Bool   `tfsdk:"dynamic_inventory_enabled"`
	InventoryScriptsEnabled       types.Bool   `tfsdk:"inventory_scripts_enabled"`
	ConfigDirectory               types.String `tfsdk:"config_directory"`
	InventoryPaths                types.List   `tfsdk:"inventory_paths"`
	AnsibleCollections            types.List   `tfsdk:"ansible_collections"`
	Playbooks                     types.List   `tfsdk:"playbooks"`
	DefaultPlaybook               types.String `tfsdk:"default_playbook"`
	DefaultLimit                  types.String `tfsdk:"default_limit"`
	HardLimit                     types.String `tfsdk:"hard_limit"`
	WorkingDirectory              types.String `tfsdk:"working_directory"`
	DebugMode                     types.Bool   `tfsdk:"debug_mode"`
	AllowForkPRPlans              types.Bool   `tfsdk:"allow_fork_pr_plans"`
	ResourceCPU                   types.String `tfsdk:"resource_cpu"`
	EEResourceCPU                 types.String `tfsdk:"ee_resource_cpu"`
	EEResourceMemory              types.String `tfsdk:"ee_resource_memory"`
	Parallelism                   types.Int64  `tfsdk:"parallelism"`
	ConfigureParallelism          types.Int64  `tfsdk:"configure_parallelism"`
	ResourceMemory                types.String `tfsdk:"resource_memory"`
	Labels                        types.Map    `tfsdk:"labels"`
	VCSRepoURL                    types.String `tfsdk:"vcs_repo_url"`
	VCSBranch                     types.String `tfsdk:"vcs_branch"`
	VCSConnectionID               types.String `tfsdk:"vcs_connection_id"`
	AgentPoolID                   types.String `tfsdk:"agent_pool_id"`
	AgentPoolIDs                  types.List   `tfsdk:"agent_pool_ids"`
	AgentPoolNames                types.List   `tfsdk:"agent_pool_names"`
	VarFiles                      types.List   `tfsdk:"var_files"`
	TriggerPrefixes               types.List   `tfsdk:"trigger_prefixes"`
	DriftIgnoreRules              types.List   `tfsdk:"drift_ignore_rules"`
	DriftDetectionEnabled         types.Bool   `tfsdk:"drift_detection_enabled"`
	DriftDetectionIntervalSeconds types.Int64  `tfsdk:"drift_detection_interval_seconds"`
	SecurityScanEnforcement       types.String `tfsdk:"security_scan_enforcement"`
	SecurityScanEngine            types.String `tfsdk:"security_scan_engine"`
	SecurityScanSeverityThreshold types.String `tfsdk:"security_scan_severity_threshold"`
	SecurityScanSkipRules         types.List   `tfsdk:"security_scan_skip_rules"`
	OIDCAudiences                 types.Map    `tfsdk:"oidc_audiences"`
	PlanExpirySeconds             types.Int64  `tfsdk:"plan_expiry_seconds"`
	AISummaryMode                 types.String `tfsdk:"ai_summary_mode"`
	AIPolicyMode                  types.String `tfsdk:"ai_policy_mode"`
	AISummaryContext              types.String `tfsdk:"ai_summary_context"`
	SlackChannel                  types.String `tfsdk:"slack_channel"`
	SlackTriggers                 types.List   `tfsdk:"slack_triggers"`
	SlackEnabled                  types.Bool   `tfsdk:"slack_enabled"`
	EffectiveSlackChannel         types.String `tfsdk:"effective_slack_channel"`
	EffectiveSlackTriggers        types.List   `tfsdk:"effective_slack_triggers"`
	SlackChannelSource            types.String `tfsdk:"slack_channel_source"`
	OwnerEmail                    types.String `tfsdk:"owner_email"`
	DriftStatus                   types.String `tfsdk:"drift_status"`
	DriftLastCheckedAt            types.String `tfsdk:"drift_last_checked_at"`
	DriftLatestRunID              types.String `tfsdk:"drift_latest_run_id"`
	StateDiverged                 types.Bool   `tfsdk:"state_diverged"`
	LifecycleState                types.String `tfsdk:"lifecycle_state"`
	LifecycleReason               types.String `tfsdk:"lifecycle_reason"`
	VCSLastPolledAt               types.String `tfsdk:"vcs_last_polled_at"`
	VCSLastAttemptedAt            types.String `tfsdk:"vcs_last_attempted_at"`
	VCSLastError                  types.String `tfsdk:"vcs_last_error"`
	VCSLastErrorAt                types.String `tfsdk:"vcs_last_error_at"`
	AgentPoolName                 types.String `tfsdk:"agent_pool_name"`
	VCSConnectionName             types.String `tfsdk:"vcs_connection_name"`
	Locked                        types.Bool   `tfsdk:"locked"`
	LockReason                    types.String `tfsdk:"lock_reason"`
	LockedBy                      types.String `tfsdk:"locked_by"`
	CreatedAt                     types.String `tfsdk:"created_at"`
	UpdatedAt                     types.String `tfsdk:"updated_at"`
}

// NewDataSource returns a new workspace data source.
func NewDataSource() datasource.DataSource {
	return &workspaceDataSource{}
}

func (d *workspaceDataSource) Metadata(_ context.Context, req datasource.MetadataRequest, resp *datasource.MetadataResponse) {
	resp.TypeName = req.ProviderTypeName + "_workspace"
}

func (d *workspaceDataSource) Schema(_ context.Context, _ datasource.SchemaRequest, resp *datasource.SchemaResponse) {
	resp.Schema = schema.Schema{
		Description: "Look up a Terrapod workspace by name.",
		Attributes: map[string]schema.Attribute{
			"id":                computedString("Workspace ID."),
			"name":              requiredString("Workspace name to look up."),
			"execution_mode":    computedString("Execution mode."),
			"auto_apply_mode":   computedString("Conditional auto-apply mode: never, always, create or create_update."),
			"execution_backend": computedString("Execution backend."),
			"engine": computedString(
				"The execution engine family this workspace belongs to — " +
					"\"terraform\" or \"pulumi\", or another engine the deployment " +
					"enables. Distinct from execution_backend, which picks the " +
					"binary within the Terraform engine."),
			"pulumi_bind_plan":              computedBool("Pulumi only: whether the update is bound to the approved preview."),
			"engine_version":                computedString("Version of the engine this workspace runs (OpenTofu/Terraform, or Pulumi)."),
			"storage_location":              computedString("The named object store holding this workspace's own objects — state, plans, logs, configuration versions and inventory. Null for the deployment's default store, which is every workspace unless an operator has configured named locations. Set when the workspace is created and not changeable afterwards."),
			"terraform_version":             computedString("The same version under its original name; `engine_version` is the current one."),
			"terragrunt_enabled":            computedBool("Whether terragrunt wraps tofu/terraform for agent-mode runs."),
			"terragrunt_version":            computedString("Terragrunt CLI version (when terragrunt_enabled)."),
			"ansible_version":               computedString("The ansible-core version this workspace pins. Null when it pins none and inherits the deployment default."),
			"ansible_execution_environment": computedString("The operator-supplied execution environment this workspace runs its configure operations in, by label. Overrides ansible_version. Null when it names none and runs the built-in image for its line."),
			"plan_apply_enabled":            computedBool("Whether this workspace has the plan/apply operation — the terraform, OpenTofu or Pulumi half. Defaults to true. A workspace with this and `configure_enabled` both false is refused, so at least one of the pair is always true."),
			"configure_enabled":             computedBool("Whether this workspace has the ansible configure operation. Defaults to false — configure is opt-in. This is what declares the operation, not the presence of a `config_directory`."),
			"helm_enabled":                  computedBool("Whether this workspace has the Helm compare and deploy operations. Defaults to false — the pair is opt-in, and the phases are stubs in this release. The compare gets its own review gate, so a deploy runs only what was approved."),
			"default_run_kind":              computedString("Which run kind gets the prominent button on this workspace. The UI ONLY — no API response is reordered by it: `full`, `plan_apply`, `configure`, `plan`, or empty for no preference — in which case the most complete kind the workspace has is offered. Ordering only; every kind the workspace offers stays available."),
			"auto_configure_enabled":        computedBool("Whether a push that changes the workspace's ansible config root queues a configure. Defaults to false. The run uses `default_playbook` and `default_limit`, because a push carries no run options."),
			"configure_all_hosts":           computedBool("Whether a derived configure — one an inventory change or an apply produced — targets every host rather than only the hosts that changed. Defaults to false, which narrows: a derived configure narrows when the ansible code under `config_directory` is unchanged since the last successful configure, and goes wide when it moved."),
			"configure_after_apply":         computedBool("Whether an apply on this workspace is followed by a configure on the same run — which is what lets a `terraform`/`tofu` CLI apply stream the configure's logs. Defaults to false. A destroy apply never chains one."),
			"scheduled_configure_enabled":   computedBool("Whether this workspace runs a configure on a cron schedule (#2538). Defaults to false. Needs `configure_enabled` and a non-empty `scheduled_configure_cron`; with either missing it is inert. The scheduled run carries no run options — it is `default_playbook` against `default_limit`."),
			"scheduled_configure_cron":      computedString("The five-field cron expression the schedule fires on, for example `0 2 * * 2`. Empty means no schedule whatever `scheduled_configure_enabled` holds. Stored exactly as written — the server validates it and normalises nothing."),
			"scheduled_configure_timezone":  computedString("The IANA time zone `scheduled_configure_cron` is read in. Defaults to `UTC`. A real zone rather than an offset is what keeps an overnight schedule overnight across a daylight-saving change."),
			"scheduled_configure_last_at":   computedString("When the schedule last fired, or null if it never has. It is what the next occurrence is measured from."),
			"ssh_host_key_policy":           computedString("How a configure verifies the SSH host keys of the hosts it targets: `strict`, `accept-new` or `off`. Defaults to `strict`, which is the behaviour that already existed — ansible's own default is on, so first contact with an unseen host fails closed. `accept-new` trusts a host on first contact and refuses it if its key later changes, which is what keeps an unpinned host reachable once approved keys exist; ansible cannot express it at all. The policy rides the run's own ssh anchor, so nothing in the inventory overrides it."),
			"dynamic_inventory_enabled":     computedBool("Whether ansible's `auto` inventory plugin — a declared plugin config, a YAML file with a top-level `plugin:` key — may run on the runner. Defaults to false. The API never executes a plugin in either state: off, a plugin source is refused by name rather than resolving partially; on, the API skips it and the runner re-resolves the inventory and is authoritative."),
			"inventory_scripts_enabled":     computedBool("Whether ansible's `script` inventory plugin — an executable inventory script — may run on the runner. Defaults to false, and the API never executes one in either state. Separate from dynamic_inventory_enabled so declared plugin configs can be permitted without also permitting arbitrary executables: a declared config names a collection that can be pinned and installed, a script names nothing."),
			"config_directory":              computedString("Repository-root-relative directory the ansible configure operation runs in. The empty string means the configuration version's root, exactly as it does for `working_directory`. It does not say whether the workspace has a configure operation; `configure_enabled` does."),
			"inventory_paths":               computedList("Inventory sources, each a file or a directory relative to the repository root. Ordered: the order is the precedence ansible applies."),
			"ansible_collections": schema.ListNestedAttribute{
				Description: "Collections a configure installs, declared on the workspace. " +
					"Installed after the configuration's own requirements.yml and with " +
					"--force, so an entry here overrides the repository's build of that " +
					"collection.",
				Computed: true,
				NestedObject: schema.NestedAttributeObject{
					Attributes: map[string]schema.Attribute{
						"name":    schema.StringAttribute{Computed: true, Description: "Galaxy coordinate, namespace.name."},
						"version": schema.StringAttribute{Computed: true, Description: "Version or range; null when none is pinned."},
					},
				},
			},
			"playbooks":             computedList("The playbooks a configure run on this workspace may name, each relative to `config_directory`. An allow-list: the server refuses a run whose playbook is outside it. Null means no restriction -- any playbook is allowed -- which is the state of every workspace that has not set one."),
			"default_playbook":      computedString("The playbook a configure run executes unless the run names another. Null when the workspace declares no default."),
			"default_limit":         computedString("The default `--limit` for a configure run. Null means the whole inventory."),
			"hard_limit":            computedString("A `--limit` no run may escape. Null means no ceiling. Unlike `default_limit`, which a run REPLACES when it supplies its own, this is intersected with whatever limit the run ends up with -- so a run may narrow within it and none may widen past it."),
			"working_directory":     computedString("Working directory."),
			"parallelism":           computedInt64("How many operations the engine performs at once in the plan/apply phase."),
			"configure_parallelism": computedInt64("How many hosts a configure drives at once (ansible's forks). Null means it inherits parallelism."),
			"debug_mode":            computedBool("Whether a failed run's pod is held open for inspection (#1764)."),
			"allow_fork_pr_plans":   computedBool("Whether a pull request opened from a fork gets a speculative plan. Off by default, because that plan runs the author's code with this workspace's credentials (GHSA-gp5w-76rw-c452); same-repository pull requests always plan regardless."),
			"resource_cpu":          computedString("CPU request."),
			"ee_resource_cpu": computedString(
				"CPU request for the Ansible execution-environment sidecar. Empty means " +
					"the workspace takes the deployment default."),
			"ee_resource_memory": computedString(
				"Memory request for the Ansible execution-environment sidecar. Empty " +
					"means the workspace takes the deployment default."),
			"resource_memory":                  computedString("Memory request."),
			"labels":                           computedMap("Labels."),
			"vcs_repo_url":                     computedString("VCS repo URL."),
			"vcs_branch":                       computedString("VCS branch."),
			"vcs_connection_id":                computedString("VCS connection ID."),
			"agent_pool_id":                    computedString("Agent pool ID — element 0 of `agent_pool_ids`, kept for callers written before multi-pool routing."),
			"agent_pool_names":                 computedList("Read-only. The pools' names, positionally matching `agent_pool_ids` — served so a consumer can render a pool without fetching the whole pool list just to turn ids into labels."),
			"agent_pool_ids":                   computedList("Agent pools this workspace's runs may execute on (#1085). Flat set: a queued run is offered to every pool at once and whichever has a live listener claims it, so losing one pool does not stop the workspace."),
			"var_files":                        computedList("Var files for -var-file arguments."),
			"trigger_prefixes":                 computedList("Repo-root-relative paths the VCS sparse-checkout must include in addition to working_directory (e.g. sibling modules referenced via `source = \"../foo\"`)."),
			"drift_ignore_rules":               computedList("Glob-aware patterns suppressed by the drift-result classifier (#482). See the resource attribute docs for syntax."),
			"drift_detection_enabled":          computedBool("Drift detection enabled."),
			"drift_detection_interval_seconds": computedInt64("Drift detection interval."),
			"security_scan_enforcement":        computedString("IaC security-scan enforcement (#1036): 'off', 'advisory' (default), or 'enforced'."),
			"security_scan_engine":             computedString("Security-scan engine (#1036): 'checkov' (default), 'trivy', or 'both'."),
			"security_scan_severity_threshold": computedString("Lowest severity that counts as a scan failure (#1036): 'critical', 'high' (default), 'medium', or 'low'."),
			"security_scan_skip_rules":         computedList("Scanner rule-ids to suppress (#1036; Checkov CKV_* / Trivy AVD-*)."),
			"oidc_audiences":                   computedAudienceMap("The EFFECTIVE audiences a run's identity token is minted for, per provider configuration (#1901) — the workspace's own override merged over the deployment's audience catalogue, which is the set its runs actually use. A key is the provider configuration the token is for, exactly as written in a `provider` block: `aws`, `vault`, or `aws.west` for one aliased configuration. Values are verbatim opaque strings the federation target itself named. Empty means this workspace mints nothing and its runs authenticate with the agent pool's own identity. This is the merged view on purpose: the `terrapod_workspace` RESOURCE records only the keys a configuration sets, so this data source is where a config reads the full set to cross-reference against its own federation trust policy."),
			"plan_expiry_seconds":              computedInt64("Per-workspace plan expiry TTL in seconds (#646); null/0 = disabled."),
			"ai_policy_mode":                   computedString("Per-workspace AI policy gate override: 'default', 'enabled', or 'disabled'. 'disabled' opts out of an advisory verdict only -- a mandatory gate ignores it."),
			"ai_summary_mode":                  computedString("Per-workspace AI plan-summary mode: 'default' (follow deployment global), 'enabled' (always summarise), or 'disabled' (never summarise)."),
			"ai_summary_context":               computedString("Workspace-specific context appended to the AI summariser prompt."),
			"slack_channel":                    computedString("This workspace's OWN Slack channel for run notifications (#556). Empty means it INHERITS the deployment-wide `slack.default_channel` (#2885) -- not that it is silent. Read `effective_slack_channel` for the channel that actually applies."),
			"slack_triggers":                   computedList("Which run events this workspace names for itself (#2865), from `run:needs_attention`, `run:completed`, `run:errored`, `run:drift_detected`. Null means it names none of its own and inherits `slack.default_triggers`; an EMPTY list means it posts nothing. Read `effective_slack_triggers` for the resolved set."),
			"slack_enabled":                    computedBool("Per-workspace Slack off switch (#2885). False silences this workspace whatever the deployment default says; the switch is checked before any fallback, so a default cannot override it."),
			"effective_slack_channel":          computedString("The channel this workspace actually posts to (#2885): its own `slack_channel`, else `slack.default_channel`, else empty. Empty means nothing is delivered -- `slack_channel_source` says which reason."),
			"effective_slack_triggers":         computedList("The resolved run events this workspace posts (#2885), after `slack_triggers` falls back to `slack.default_triggers`. Always concrete: an empty list means nothing posts and a four-element list means everything does. Read `slack_triggers` to tell whether anything narrowed it."),
			"slack_channel_source":             computedString("Why `effective_slack_channel` is what it is (#2885): `workspace`, `default`, `disabled` (the off switch) or `unset`. An empty effective channel is otherwise indistinguishable between a cleared workspace value, the switch being off, and a default nobody set."),
			"owner_email":                      computedString("Owner email."),
			"drift_status":                     computedString("Drift status."),
			"drift_last_checked_at":            computedString("Last drift check."),
			"drift_latest_run_id":              computedString("ID of the drift run that produced the current `drift_status`, prefixed `run-…`. Empty when drift has never run or was just cleared by a successful apply."),
			"state_diverged":                   computedBool("True when an apply Job succeeded but uploading the resulting state to Terrapod failed; the recorded state is out of sync with reality."),
			"lifecycle_state":                  computedString("Workspace lifecycle state (e.g. active, or flagged/destroying when its autodiscovery source directory was deleted)."),
			"lifecycle_reason":                 computedString("Human-readable reason for the current lifecycle state."),
			"vcs_last_polled_at":               computedString("Timestamp of the most recent successful VCS poll cycle."),
			"vcs_last_attempted_at":            computedString("Timestamp of the most recent VCS poll attempt, successful or not."),
			"vcs_last_error":                   computedString("Most recent VCS poll error message. Empty when the last poll succeeded."),
			"vcs_last_error_at":                computedString("Timestamp of `vcs_last_error`."),
			"agent_pool_name":                  computedString("Human-readable name of the assigned agent pool, server-derived from `agent_pool_id`."),
			"vcs_connection_name":              computedString("Human-readable name of the assigned VCS connection, server-derived from `vcs_connection_id`."),
			"locked":                           computedBool("Lock status."),
			"lock_reason":                      computedString("Why the workspace is locked, as given when the lock was taken. Null when unlocked or when no reason was given."),
			"locked_by":                        computedString("Identity that took the workspace lock. Null when unlocked."),
			"created_at":                       computedString("Creation timestamp."),
			"updated_at":                       computedString("Update timestamp."),
		},
	}
}

func (d *workspaceDataSource) Configure(_ context.Context, req datasource.ConfigureRequest, resp *datasource.ConfigureResponse) {
	if req.ProviderData == nil {
		return
	}
	c, ok := req.ProviderData.(*client.Client)
	if !ok {
		resp.Diagnostics.AddError("Unexpected provider data type", fmt.Sprintf("Expected *client.Client, got %T", req.ProviderData))
		return
	}
	tc, err := terrapod.NewClient(terrapod.Options{BaseURL: c.BaseURL, Token: c.Token})
	if err != nil {
		resp.Diagnostics.AddError("Failed to build go-terrapod client", err.Error())
		return
	}
	d.tc = tc
}

func (d *workspaceDataSource) Read(ctx context.Context, req datasource.ReadRequest, resp *datasource.ReadResponse) {
	var config workspaceDataSourceModel
	resp.Diagnostics.Append(req.Config.Get(ctx, &config)...)
	if resp.Diagnostics.HasError() {
		return
	}

	// Native, and only native. The TFE-compatible surface strips every
	// native-only attribute from its response (`_native_only` in
	// `api/routers/tfe_v2.py`), and this data source exposes a dozen of them --
	// the operation flags, the configure roots, the limits -- so reading it
	// there returned false and null for whatever the workspace actually held
	// (#2469). The native show route takes an id or a name.
	name := config.Name.ValueString()
	data, err := d.tc.Get(ctx, "/api/v1/workspaces/"+name)
	if err != nil {
		resp.Diagnostics.AddError("Failed to read workspace", err.Error())
		return
	}

	res, err := terrapod.ParseResource(data)
	if err != nil {
		resp.Diagnostics.AddError("Failed to parse response", err.Error())
		return
	}

	resp.Diagnostics.Append(readDataSourceModel(ctx, res, &config)...)
	resp.Diagnostics.Append(resp.State.Set(ctx, &config)...)
}

func readDataSourceModel(ctx context.Context, res *terrapod.Resource, m *workspaceDataSourceModel) diag.Diagnostics {
	var diags diag.Diagnostics

	m.ID = types.StringValue(res.ID)
	m.Name = types.StringValue(terrapod.GetStringAttr(res, "name"))
	m.ExecutionMode = types.StringValue(terrapod.GetStringAttr(res, "execution-mode"))
	// The mode is the setting (#2503). The boolean this used to read is gone
	// from the schema -- and the mode that replaces it was DECLARED here and
	// never assigned, so every read reported a blank one. Both halves were a
	// wrong answer rather than an error.
	m.AutoApplyMode = types.StringValue(terrapod.GetStringAttr(res, "auto-apply-mode"))
	m.ExecutionBackend = types.StringValue(terrapod.GetStringAttr(res, "execution-backend"))
	m.Engine = types.StringValue(terrapod.GetStringAttr(res, "engine"))
	m.PulumiBindPlan = types.BoolValue(terrapod.GetBoolAttr(res, "pulumi-bind-plan"))
	m.WorkingDirectory = types.StringValue(terrapod.GetStringAttr(res, "working-directory"))
	m.Parallelism = types.Int64Value(terrapod.GetIntAttr(res, "parallelism"))
	if v := terrapod.GetIntAttr(res, "configure-parallelism"); v != 0 {
		m.ConfigureParallelism = types.Int64Value(v)
	} else {
		m.ConfigureParallelism = types.Int64Null()
	}
	m.ResourceCPU = types.StringValue(terrapod.GetStringAttr(res, "resource-cpu"))
	m.ResourceMemory = types.StringValue(terrapod.GetStringAttr(res, "resource-memory"))
	m.OwnerEmail = types.StringValue(terrapod.GetStringAttr(res, "owner-email"))
	m.Locked = types.BoolValue(terrapod.GetBoolAttr(res, "locked"))
	m.CreatedAt = types.StringValue(terrapod.GetStringAttr(res, "created-at"))
	m.UpdatedAt = types.StringValue(terrapod.GetStringAttr(res, "updated-at"))
	m.DriftDetectionEnabled = types.BoolValue(terrapod.GetBoolAttr(res, "drift-detection-enabled"))
	// Security-scan (#1036)
	m.SecurityScanEnforcement = types.StringValue(terrapod.GetStringAttr(res, "security-scan-enforcement"))
	m.SecurityScanEngine = types.StringValue(terrapod.GetStringAttr(res, "security-scan-engine"))
	m.SecurityScanSeverityThreshold = types.StringValue(terrapod.GetStringAttr(res, "security-scan-severity-threshold"))
	// AI plan summary (#401)
	mode := terrapod.GetStringAttr(res, "ai-summary-mode")
	if mode == "" {
		mode = "default"
	}
	m.AISummaryMode = types.StringValue(mode)
	policyMode := terrapod.GetStringAttr(res, "ai-policy-mode")
	if policyMode == "" {
		policyMode = "default"
	}
	m.AIPolicyMode = types.StringValue(policyMode)
	m.AISummaryContext = types.StringValue(terrapod.GetStringAttr(res, "ai-summary-context"))
	m.SlackChannel = types.StringValue(terrapod.GetStringAttr(res, "slack-channel"))
	// Slack (#2865, #2885). Both lists are keyed on NIL rather than len(),
	// unlike the five above: GetListAttr returns nil for JSON null and a
	// non-nil empty slice for `[]`, and here those are two different answers
	// the attributes exist to report. On `slack_triggers` it is "inherits the
	// deployment default" against "posts nothing"; on
	// `effective_slack_triggers` the server always sends a concrete list, so
	// null only ever means "not read yet"; the nil handling below is tolerance
	// rather than a described state. A len() test on `slack_triggers` would
	// still report a silenced workspace as an inheriting one.
	if triggers := terrapod.GetListAttr(res, "slack-triggers"); triggers != nil {
		val, d := types.ListValueFrom(ctx, types.StringType, triggers)
		diags.Append(d...)
		m.SlackTriggers = val
	} else {
		m.SlackTriggers = types.ListNull(types.StringType)
	}
	m.SlackEnabled = types.BoolValue(terrapod.GetBoolAttr(res, "slack-enabled"))
	m.EffectiveSlackChannel = types.StringValue(
		terrapod.GetStringAttr(res, "effective-slack-channel"),
	)
	if eff := terrapod.GetListAttr(res, "effective-slack-triggers"); eff != nil {
		val, d := types.ListValueFrom(ctx, types.StringType, eff)
		diags.Append(d...)
		m.EffectiveSlackTriggers = val
	} else {
		m.EffectiveSlackTriggers = types.ListNull(types.StringType)
	}
	m.SlackChannelSource = types.StringValue(terrapod.GetStringAttr(res, "slack-channel-source"))

	// One version, both names — read whichever the server sent so this keeps
	// working against a server from before the rename (#1559).
	engineVersion := terrapod.GetStringAttr(res, "engine-version")
	if engineVersion == "" {
		engineVersion = terrapod.GetStringAttr(res, "terraform-version")
	}
	setOptionalString(&m.EngineVersion, engineVersion)
	// `setOptionalString`, so an unset location is null rather than "" -- the
	// same null-for-empty rule the resource applies, and what lets a caller
	// test `storage_location == null` for "the default store".
	setOptionalString(&m.StorageLocation, terrapod.GetStringAttr(res, "storage-location"))
	setOptionalString(&m.TerraformVersion, engineVersion)
	m.TerragruntEnabled = types.BoolValue(terrapod.GetBoolAttr(res, "terragrunt-enabled"))
	setOptionalString(&m.TerragruntVersion, terrapod.GetStringAttr(res, "terragrunt-version"))
	// Empty means the workspace names no ansible-core line of its own rather
	// than pinning one (#2010); the server does not substitute the platform's
	// default, so null is the honest reading.
	setOptionalString(&m.AnsibleVersion, terrapod.GetStringAttr(res, "ansible-version"))
	setOptionalString(
		&m.AnsibleExecutionEnvironment,
		terrapod.GetStringAttr(res, "ansible-execution-environment"),
	)
	// Empty means the workspace takes the deployment default rather than
	// sizing the EE itself (#2154); the server does not substitute, so null is
	// the honest reading -- the same shape as the ansible version above.
	setOptionalString(&m.EEResourceCPU, terrapod.GetStringAttr(res, "ee-resource-cpu"))
	setOptionalString(&m.EEResourceMemory, terrapod.GetStringAttr(res, "ee-resource-memory"))
	// Which operations the workspace has (#1966). Each falls back to its own
	// server-side default when the attribute is ABSENT, for two reasons: a
	// server predating #1966 sends neither, and a workspace read through
	// /api/tfe/v2 drops both. Reading absent as `false` would be wrong in the
	// dangerous direction for `plan-apply-enabled` -- it would report an
	// ordinary terraform workspace as having no plan/apply operation, i.e. as
	// a workspace that can never run.
	m.PlanApplyEnabled = types.BoolValue(true)
	if v := terrapod.GetBoolPtrAttr(res, "plan-apply-enabled"); v != nil {
		m.PlanApplyEnabled = types.BoolValue(*v)
	}
	m.ConfigureEnabled = types.BoolValue(false)
	if v := terrapod.GetBoolPtrAttr(res, "configure-enabled"); v != nil {
		m.ConfigureEnabled = types.BoolValue(*v)
	}
	// The third capability (#2939). Same default-false shape: the pair is
	// opt-in, and an older server omits the attribute entirely rather than
	// sending false, so the absent case has to mean off rather than unknown.
	m.HelmEnabled = types.BoolValue(false)
	if v := terrapod.GetBoolPtrAttr(res, "helm-enabled"); v != nil {
		m.HelmEnabled = types.BoolValue(*v)
	}
	// Which of the two is the prominent button (#2479). Native-only like the
	// pair above, so it reads as the empty string through the compatibility
	// route -- and "" is a real value here (no preference), so absent and
	// empty mean the same thing and there is no wrong default to fall to.
	m.DefaultRunKind = types.StringValue(terrapod.GetStringAttr(res, "default-run-kind"))
	m.AutoConfigureEnabled = types.BoolValue(false)
	if v := terrapod.GetBoolPtrAttr(res, "auto-configure-enabled"); v != nil {
		m.AutoConfigureEnabled = types.BoolValue(*v)
	}
	m.ConfigureAfterApply = types.BoolValue(false)
	if v := terrapod.GetBoolPtrAttr(res, "configure-after-apply"); v != nil {
		m.ConfigureAfterApply = types.BoolValue(*v)
	}
	m.ConfigureAllHosts = types.BoolValue(false)
	if v := terrapod.GetBoolPtrAttr(res, "configure-all-hosts"); v != nil {
		m.ConfigureAllHosts = types.BoolValue(*v)
	}
	// Scheduled configure (#2538). Falls back to its own server-side default --
	// FALSE -- for the reason the three above do: a server predating it sends
	// the attribute not at all, and absent has to read as off rather than as
	// a workspace that configures itself on a schedule nobody set.
	m.ScheduledConfigureEnabled = types.BoolValue(false)
	if v := terrapod.GetBoolPtrAttr(res, "scheduled-configure-enabled"); v != nil {
		m.ScheduledConfigureEnabled = types.BoolValue(*v)
	}
	// The host-key policy (#2592). Falls back to its own server-side default --
	// "strict" -- for exactly the reason `plan-apply-enabled` does above: a
	// server predating it sends the attribute not at all, and an absent value
	// read as "off" would be wrong in the dangerous direction. It would report a
	// workspace as verifying NOTHING when it verifies everything.
	//
	// An empty string is the only absent form to handle, because the server
	// stores one of three non-empty values and refuses "" on write.
	m.SSHHostKeyPolicy = types.StringValue("strict")
	if v := terrapod.GetStringAttr(res, "ssh-host-key-policy"); v != "" {
		m.SSHHostKeyPolicy = types.StringValue(v)
	}
	// #2033's pair. Both default FALSE, so a plain GetBoolAttr would answer
	// correctly for an absent key; the pointer form is here to state that
	// default at the read site, as the four above do, rather than leave it
	// implied by Go's zero value. /api/tfe/v2 serialises neither attribute,
	// and false -- refuse -- is the right answer when one is absent.
	m.DynamicInventoryEnabled = types.BoolValue(false)
	if v := terrapod.GetBoolPtrAttr(res, "dynamic-inventory-enabled"); v != nil {
		m.DynamicInventoryEnabled = types.BoolValue(*v)
	}
	m.InventoryScriptsEnabled = types.BoolValue(false)
	if v := terrapod.GetBoolPtrAttr(res, "inventory-scripts-enabled"); v != nil {
		m.InventoryScriptsEnabled = types.BoolValue(*v)
	}
	// #1929's remaining four. `config-directory` is an ordinary non-nullable
	// path now (#1966), so it reads as a plain string and NOT through
	// setOptionalString: that helper maps "" to null, and "" is a real value
	// here -- the configuration version's root -- so a data source using it
	// would report every root-rooted workspace as having no path at all.
	// Whether there is a configure operation is `configure-enabled` above.
	m.ConfigDirectory = types.StringValue(terrapod.GetStringAttr(res, "config-directory"))
	setOptionalString(&m.DefaultPlaybook, terrapod.GetStringAttr(res, "default-playbook"))
	setOptionalString(&m.DefaultLimit, terrapod.GetStringAttr(res, "default-limit"))
	setOptionalString(&m.HardLimit, terrapod.GetStringAttr(res, "hard-limit"))
	m.DebugMode = types.BoolValue(terrapod.GetBoolAttr(res, "debug-mode"))
	m.AllowForkPRPlans = types.BoolValue(terrapod.GetBoolAttr(res, "allow-fork-pr-plans"))
	setOptionalString(&m.VCSRepoURL, terrapod.GetStringAttr(res, "vcs-repo-url"))
	setOptionalString(&m.VCSBranch, terrapod.GetStringAttr(res, "vcs-branch"))
	setOptionalString(&m.AgentPoolID, terrapod.GetStringAttr(res, "agent-pool-id"))

	if poolIDs := terrapod.GetListAttr(res, "agent-pool-ids"); len(poolIDs) > 0 {
		val, d := types.ListValueFrom(ctx, types.StringType, poolIDs)
		diags.Append(d...)
		m.AgentPoolIDs = val
	} else {
		m.AgentPoolIDs = types.ListNull(types.StringType)
	}
	if poolNames := terrapod.GetListAttr(res, "agent-pool-names"); len(poolNames) > 0 {
		val, d := types.ListValueFrom(ctx, types.StringType, poolNames)
		diags.Append(d...)
		m.AgentPoolNames = val
	} else {
		m.AgentPoolNames = types.ListNull(types.StringType)
	}
	setOptionalString(&m.DriftStatus, terrapod.GetStringAttr(res, "drift-status"))
	setOptionalString(&m.DriftLastCheckedAt, terrapod.GetStringAttr(res, "drift-last-checked-at"))
	setOptionalString(&m.ScheduledConfigureCron, terrapod.GetStringAttr(res, "scheduled-configure-cron"))
	setOptionalString(&m.ScheduledConfigureTimezone, terrapod.GetStringAttr(res, "scheduled-configure-timezone"))
	setOptionalString(&m.ScheduledConfigureLastAt, terrapod.GetStringAttr(res, "scheduled-configure-last-at"))
	setOptionalString(&m.DriftLatestRunID, terrapod.GetStringAttr(res, "drift-latest-run-id"))
	setOptionalString(&m.LifecycleState, terrapod.GetStringAttr(res, "lifecycle-state"))
	setOptionalString(&m.LifecycleReason, terrapod.GetStringAttr(res, "lifecycle-reason"))
	setOptionalString(&m.LockReason, terrapod.GetStringAttr(res, "lock-reason"))
	setOptionalString(&m.LockedBy, terrapod.GetStringAttr(res, "locked-by"))
	setOptionalString(&m.VCSLastPolledAt, terrapod.GetStringAttr(res, "vcs-last-polled-at"))
	setOptionalString(&m.VCSLastAttemptedAt, terrapod.GetStringAttr(res, "vcs-last-attempted-at"))
	setOptionalString(&m.VCSLastError, terrapod.GetStringAttr(res, "vcs-last-error"))
	setOptionalString(&m.VCSLastErrorAt, terrapod.GetStringAttr(res, "vcs-last-error-at"))
	setOptionalString(&m.AgentPoolName, terrapod.GetStringAttr(res, "agent-pool-name"))
	setOptionalString(&m.VCSConnectionName, terrapod.GetStringAttr(res, "vcs-connection-name"))
	m.StateDiverged = types.BoolValue(terrapod.GetBoolAttr(res, "state-diverged"))

	if v := terrapod.GetRelationshipID(res, "vcs-connection"); v != "" {
		m.VCSConnectionID = types.StringValue(v)
	} else {
		m.VCSConnectionID = types.StringNull()
	}

	if v := terrapod.GetIntAttr(res, "drift-detection-interval-seconds"); v > 0 {
		m.DriftDetectionIntervalSeconds = types.Int64Value(v)
	} else {
		m.DriftDetectionIntervalSeconds = types.Int64Null()
	}

	if v := terrapod.GetIntAttr(res, "plan-expiry-seconds"); v > 0 {
		m.PlanExpirySeconds = types.Int64Value(v)
	} else {
		m.PlanExpirySeconds = types.Int64Null()
	}

	acObjType := types.ObjectType{AttrTypes: map[string]attr.Type{
		"name":    types.StringType,
		"version": types.StringType,
	}}
	if cols := terrapod.GetAnsibleCollectionsAttr(res, "ansible-collections"); len(cols) > 0 {
		elems := make([]attr.Value, 0, len(cols))
		for _, c := range cols {
			version := types.StringNull()
			if c.Version != "" {
				version = types.StringValue(c.Version)
			}
			ov, d := types.ObjectValue(acObjType.AttrTypes, map[string]attr.Value{
				"name":    types.StringValue(c.Name),
				"version": version,
			})
			diags.Append(d...)
			elems = append(elems, ov)
		}
		val, d := types.ListValue(acObjType, elems)
		diags.Append(d...)
		m.AnsibleCollections = val
	} else {
		m.AnsibleCollections = types.ListNull(acObjType)
	}

	if invPaths := terrapod.GetListAttr(res, "inventory-paths"); len(invPaths) > 0 {
		val, d := types.ListValueFrom(ctx, types.StringType, invPaths)
		diags.Append(d...)
		m.InventoryPaths = val
	} else {
		m.InventoryPaths = types.ListNull(types.StringType)
	}

	// The playbook allow-list (#2527). Empty collapses to null here, the way
	// every other list on this data source does: there is no prior state on a
	// read, so null and `[]` cannot be told apart and both mean the open state
	// in which any playbook may run.
	if playbooks := terrapod.GetListAttr(res, "playbooks"); len(playbooks) > 0 {
		val, d := types.ListValueFrom(ctx, types.StringType, playbooks)
		diags.Append(d...)
		m.Playbooks = val
	} else {
		m.Playbooks = types.ListNull(types.StringType)
	}

	if varFiles := terrapod.GetListAttr(res, "var-files"); len(varFiles) > 0 {
		val, d := types.ListValueFrom(ctx, types.StringType, varFiles)
		diags.Append(d...)
		m.VarFiles = val
	} else {
		m.VarFiles = types.ListNull(types.StringType)
	}

	if tp := terrapod.GetListAttr(res, "trigger-prefixes"); len(tp) > 0 {
		val, d := types.ListValueFrom(ctx, types.StringType, tp)
		diags.Append(d...)
		m.TriggerPrefixes = val
	} else {
		m.TriggerPrefixes = types.ListNull(types.StringType)
	}

	if rules := terrapod.GetListAttr(res, "drift-ignore-rules"); len(rules) > 0 {
		val, d := types.ListValueFrom(ctx, types.StringType, rules)
		diags.Append(d...)
		m.DriftIgnoreRules = val
	} else {
		m.DriftIgnoreRules = types.ListNull(types.StringType)
	}

	if skip := terrapod.GetListAttr(res, "security-scan-skip-rules"); len(skip) > 0 {
		val, d := types.ListValueFrom(ctx, types.StringType, skip)
		diags.Append(d...)
		m.SecurityScanSkipRules = val
	} else {
		m.SecurityScanSkipRules = types.ListNull(types.StringType)
	}

	// The FULL merged view, not the narrowed one the resource keeps (#1901). A
	// data source has no plan for its result to be consistent with and nothing
	// writes back through it, so the drift that forces the resource's selective
	// read cannot arise here — and a config cross-referencing a workspace
	// against its own federation trust policy needs the effective set, not the
	// subset some other configuration happens to declare.
	if auds := terrapod.GetAudienceMapAttr(res, "oidc-audiences"); len(auds) > 0 {
		val, d := types.MapValueFrom(ctx, audienceElemType, auds)
		diags.Append(d...)
		m.OIDCAudiences = val
	} else {
		m.OIDCAudiences = types.MapNull(audienceElemType)
	}

	if labels := terrapod.GetMapAttr(res, "labels"); len(labels) > 0 {
		val, d := types.MapValueFrom(ctx, types.StringType, labels)
		diags.Append(d...)
		m.Labels = val
	} else {
		m.Labels = types.MapNull(types.StringType)
	}

	return diags
}

func setOptionalString(target *types.String, value string) {
	if value != "" {
		*target = types.StringValue(value)
	} else {
		*target = types.StringNull()
	}
}

// Schema helpers
func computedString(desc string) schema.StringAttribute {
	return schema.StringAttribute{Description: desc, Computed: true}
}
func requiredString(desc string) schema.StringAttribute {
	return schema.StringAttribute{Description: desc, Required: true}
}
func computedBool(desc string) schema.BoolAttribute {
	return schema.BoolAttribute{Description: desc, Computed: true}
}
func computedInt64(desc string) schema.Int64Attribute {
	return schema.Int64Attribute{Description: desc, Computed: true}
}
func computedList(desc string) schema.ListAttribute {
	return schema.ListAttribute{Description: desc, Computed: true, ElementType: types.StringType}
}
func computedMap(desc string) schema.MapAttribute {
	return schema.MapAttribute{Description: desc, Computed: true, ElementType: types.StringType}
}

// audienceElemType is the element type of oidc_audiences (#1901): a LIST of
// audiences per provider configuration. One audience is still a one-element
// list, and several mean "interchangeable for this target" — so the shape never
// collapses to a scalar.
var audienceElemType = types.ListType{ElemType: types.StringType}

func computedAudienceMap(desc string) schema.MapAttribute {
	return schema.MapAttribute{Description: desc, Computed: true, ElementType: audienceElemType}
}
