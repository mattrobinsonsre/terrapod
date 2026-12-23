// Package workspace implements the terrapod_workspace resource.
//
// API Contract (Terrapod API ↔ Terraform Provider):
//
//	JSON:API type: "workspaces"
//	ID prefix: "ws-"
//	Create:  POST   /api/v1/workspaces
//	Read:    GET    /api/v1/workspaces/{id}
//	Update:  PATCH  /api/v1/workspaces/{id}
//	Delete:  DELETE /api/v1/workspaces/{id}
//	By name: GET    /api/v1/workspaces/{name}       (the native show takes either)
//	List:    GET    /api/v1/workspaces
//
// All of them native, and that is the contract rather than an implementation
// detail: the TFE-compatible surface strips every native-only attribute from
// its responses, so a workspace read there comes back without the operation
// flags, the configure roots or the limits -- and a provider writes its own
// read into state, so it saw them as null and every apply failed with
// "Provider produced inconsistent result after apply" (#2469). This comment
// listed the `/api/v2` spellings until then.
//
// go-terrapod asks these natively and falls back to the TFE spelling only on a
// 405, for a server that predates them.
//
// THAT FALLBACK IS GONE (#2478). go-terrapod addresses the native routes and
// nothing else; `nativeFirst`, `routeAbsent` and the `*Dual` helpers were
// deleted, and `go-terrapod/tfe_surface_test.go` now FAILS if any of them is
// reintroduced -- so a reader chasing the helper this comment used to name
// will find a test banning it. A 405 produces no fallback.
//
// Attribute mapping (JSON:API attribute → Terraform schema attribute):
//
//	"name"                              → name                (string, required, supports rename)
//	"execution-mode"                    → execution_mode      (string, optional, default "local")
//	"auto-apply-mode"                   → auto_apply_mode     (string, optional+computed)
//	"execution-backend"                 → execution_backend   (string, optional; defaults to "terraform" on the Terraform engine, server-assigned on Pulumi)
//	"engine"                            → engine              (string, read-only)
//	"pulumi-bind-plan"                  → pulumi_bind_plan    (bool,   optional+computed)
//	"engine-version"                    → engine_version      (string, optional; `terraform_version` is its deprecated alias)
//	"terraform-version"                 → terraform_version   (string, optional, deprecated)
//	"ansible-version"                   → ansible_version     (string, optional; empty inherits the deployment default)
//	"config-directory"                  → config_directory    (string, optional; NULL and "" differ — see below)
//	"inventory-paths"                   → inventory_paths     (list,   optional+computed; ordered)
//	"ansible-collections"               → ansible_collection blocks (each {name, version})
//	"playbooks"                         → playbooks           (list,   optional+computed; the allow-list)
//	"default-playbook"                  → default_playbook    (string, optional+computed)
//	"default-limit"                     → default_limit       (string, optional+computed)
//	"hard-limit"                        → hard_limit          (string, optional+computed)
//	"working-directory"                 → working_directory   (string, optional)
//	"parallelism"                       → parallelism
//	"resource-cpu"                      → resource_cpu        (string, optional, default "1")
//	"resource-memory"                   → resource_memory     (string, optional, default "2Gi")
//	"labels"                            → labels              (map,    optional)
//	"vcs-repo-url"                      → vcs_repo_url        (string, optional)
//	"vcs-branch"                        → vcs_branch          (string, optional)
//	"agent-pool-id"                     → agent_pool_id       (string, optional)
//	"agent-pool-ids"                    → agent_pool_ids      (list, optional+computed)
//	"var-files"                         → var_files           (list,   optional)
//	"trigger-prefixes"                  → trigger_prefixes    (list,   optional)
//	"oidc-audiences"                    → oidc_audiences      (map of lists, optional+computed)
//	"drift-detection-enabled"           → drift_detection_enabled (bool, optional)
//	"drift-detection-interval-seconds"  → drift_detection_interval_seconds (int, optional)
//	"scheduled-configure-enabled"       → scheduled_configure_enabled (bool, optional+computed)
//	"scheduled-configure-cron"          → scheduled_configure_cron (string, optional+computed)
//	"scheduled-configure-timezone"      → scheduled_configure_timezone (string, optional+computed)
//
// Read-only attributes:
//
//	"owner-email"                       → owner_email         (string, computed)
//	"drift-status"                      → drift_status        (string, computed)
//	"drift-last-checked-at"             → drift_last_checked_at (string, computed)
//	"scheduled-configure-last-at"       → scheduled_configure_last_at (string, computed)
//	"locked"                            → locked              (bool,   computed)
//	"lock-reason"                       → lock_reason         (string, computed)
//	"locked-by"                         → locked_by           (string, computed)
//	"created-at"                        → created_at          (string, computed)
//	"updated-at"                        → updated_at          (string, computed)
//
// Relationships:
//
//	"vcs-connection" → vcs_connection_id (string, optional, to-one)
//
// Import: by workspace name (resolved via GET by-name endpoint).
package workspace

import (
	"github.com/hashicorp/terraform-plugin-framework/types"
)

// audienceElemType is the element type of oidc_audiences (#1901): a LIST of
// audiences per provider configuration, never a bare string.
//
// One audience is the common case and is still a one-element list. A list of
// several is a deliberate "these are interchangeable for this target"
// statement, and some federation targets refuse a multi-valued `aud` outright —
// so the shape must not collapse to a scalar on the one-entry case, or the
// multi-entry one stops being expressible.
var audienceElemType = types.ListType{ElemType: types.StringType}

// workspaceModel maps the Terraform schema to Go types.
type workspaceModel struct {
	ID types.String `tfsdk:"id"`

	// Writable attributes
	Name                        types.String `tfsdk:"name"`
	ExecutionMode               types.String `tfsdk:"execution_mode"`
	AutoApplyMode               types.String `tfsdk:"auto_apply_mode"`
	ExecutionBackend            types.String `tfsdk:"execution_backend"`
	Engine                      types.String `tfsdk:"engine"`
	PulumiBindPlan              types.Bool   `tfsdk:"pulumi_bind_plan"`
	EngineVersion               types.String `tfsdk:"engine_version"`
	StorageLocation             types.String `tfsdk:"storage_location"`
	TerraformVersion            types.String `tfsdk:"terraform_version"`
	TerragruntEnabled           types.Bool   `tfsdk:"terragrunt_enabled"`
	TerragruntVersion           types.String `tfsdk:"terragrunt_version"`
	AnsibleVersion              types.String `tfsdk:"ansible_version"`
	AnsibleExecutionEnvironment types.String `tfsdk:"ansible_execution_environment"`
	// Which operations this workspace has (#1966). Two independent booleans
	// rather than one parsed value, because the states are genuinely
	// independent and a delimited string has to be kept in step across the
	// API, this provider, MCP and the UI -- which is how it eventually means
	// a third thing. The server defaults PlanApplyEnabled TRUE and
	// ConfigureEnabled FALSE, and refuses the one combination two booleans
	// permit and nobody wants: both false, which can never produce a run.
	PlanApplyEnabled types.Bool `tfsdk:"plan_apply_enabled"`
	ConfigureEnabled types.Bool `tfsdk:"configure_enabled"`
	// HelmEnabled is the third operation (#2939): the Helm compare/deploy phase
	// PAIR. One attribute for two phases, because they are not independently
	// meaningful -- a compare with no deploy is a diff nobody can act on.
	HelmEnabled types.Bool `tfsdk:"helm_enabled"`
	// Which of the two gets the prominent button (#2479). The server stores
	// what it is given byte for byte -- it validates and never normalises --
	// so Optional+Computed with UseStateForUnknown is safe here: a configured
	// value reads straight back, and an omitted one takes whatever the server
	// holds.
	DefaultRunKind types.String `tfsdk:"default_run_kind"`
	// How a configure STARTS (#1974). Both default false on the server, both
	// need ConfigureEnabled to mean anything, and neither has a cross-field
	// invariant of its own -- a trigger declared on a workspace whose configure
	// operation is not (yet) on is inert rather than incoherent, which is what
	// lets a configuration declare them in any order.
	AutoConfigureEnabled types.Bool `tfsdk:"auto_configure_enabled"`
	ConfigureAfterApply  types.Bool `tfsdk:"configure_after_apply"`
	ConfigureAllHosts    types.Bool `tfsdk:"configure_all_hosts"`

	// Scheduled configure (#2538): the third configure trigger, a cron
	// schedule read in an IANA zone. ScheduledConfigureLastAt sits with the
	// read-only attributes further down -- it is when the schedule last
	// fired, which is server state rather than a setting.
	ScheduledConfigureEnabled  types.Bool   `tfsdk:"scheduled_configure_enabled"`
	ScheduledConfigureCron     types.String `tfsdk:"scheduled_configure_cron"`
	ScheduledConfigureTimezone types.String `tfsdk:"scheduled_configure_timezone"`
	// Whether a configure verifies the SSH host key of the hosts it targets
	// (#2318). The server defaults it TRUE -- ansible's own default, and the
	// behaviour that already existed rather than a new restriction. A STRING
	// rather than the pointer-to-bool this replaced (#2318), because the value
	// set is OpenSSH's three `StrictHostKeyChecking` behaviours and a boolean
	// could not say `accept-new` -- trust on first contact, refuse on change.
	//
	// Optional+Computed, and the empty string needs no special handling here
	// because the server REFUSES it: a configuration that never mentions the
	// attribute plans UNKNOWN and takes the server's `strict`, and one that does
	// mention it is validated at plan time against the three.
	//
	// Unlike the boolean, the policy rides the run's own ssh anchor, which
	// nothing in the inventory can override. `accept-new` is what makes that
	// override unnecessary.
	SSHHostKeyPolicy types.String `tfsdk:"ssh_host_key_policy"`
	// Whether ansible's inventory PLUGINS may run, and they run ON THE
	// RUNNER only (#2033). Both default false on the server, and the API
	// never executes a plugin or a script in either state -- so neither
	// widens what the API does. What they decide is what becomes of such a
	// source when an inventory is resolved: refused by name, or skipped for
	// the runner to resolve and be authoritative about.
	//
	// Two booleans rather than one because a declared plugin config names a
	// collection that can be pinned and installed while a script names
	// nothing, so an operator can take the first without the second.
	DynamicInventoryEnabled types.Bool `tfsdk:"dynamic_inventory_enabled"`
	InventoryScriptsEnabled types.Bool `tfsdk:"inventory_scripts_enabled"`
	// The ansible configure operation's roots and run defaults (#1929).
	//
	// ConfigDirectory is Optional+Computed with UseStateForUnknown, exactly
	// like WorkingDirectory, and that is the whole of #1966's change here. It
	// used to be Optional-only to keep null and "" apart, because null meant
	// "this workspace has no configure operation" and "" meant the repository
	// root -- one field answering two questions. ConfigureEnabled answers the
	// first one now, so this is an ordinary non-nullable path where "" is the
	// configuration version's root. The server stores and returns a concrete
	// string and REFUSES a JSON null, so Optional-only would plan an omitted
	// attribute as null against a server answer of "" and fail every apply of
	// every workspace that does not set it with "Provider produced
	// inconsistent result after apply".
	ConfigDirectory               types.String             `tfsdk:"config_directory"`
	InventoryPaths                types.List               `tfsdk:"inventory_paths"`
	AnsibleCollections            []ansibleCollectionModel `tfsdk:"ansible_collection"`
	Playbooks                     types.List               `tfsdk:"playbooks"`
	DefaultPlaybook               types.String             `tfsdk:"default_playbook"`
	DefaultLimit                  types.String             `tfsdk:"default_limit"`
	HardLimit                     types.String             `tfsdk:"hard_limit"`
	WorkingDirectory              types.String             `tfsdk:"working_directory"`
	ResourceCPU                   types.String             `tfsdk:"resource_cpu"`
	EEResourceCPU                 types.String             `tfsdk:"ee_resource_cpu"`
	EEResourceMemory              types.String             `tfsdk:"ee_resource_memory"`
	Parallelism                   types.Int64              `tfsdk:"parallelism"`
	ConfigureParallelism          types.Int64              `tfsdk:"configure_parallelism"`
	ResourceMemory                types.String             `tfsdk:"resource_memory"`
	Labels                        types.Map                `tfsdk:"labels"`
	VCSRepoURL                    types.String             `tfsdk:"vcs_repo_url"`
	VCSBranch                     types.String             `tfsdk:"vcs_branch"`
	VCSConnectionID               types.String             `tfsdk:"vcs_connection_id"`
	VCSWorkflow                   types.String             `tfsdk:"vcs_workflow"`
	AutoMerge                     types.Bool               `tfsdk:"auto_merge"`
	AutoMergeStrategy             types.String             `tfsdk:"auto_merge_strategy"`
	AgentPoolID                   types.String             `tfsdk:"agent_pool_id"`
	AgentPoolIDs                  types.List               `tfsdk:"agent_pool_ids"`
	AgentPoolNames                types.List               `tfsdk:"agent_pool_names"`
	VarFiles                      types.List               `tfsdk:"var_files"`
	TriggerPrefixes               types.List               `tfsdk:"trigger_prefixes"`
	DriftIgnoreRules              types.List               `tfsdk:"drift_ignore_rules"`
	DriftDetectionEnabled         types.Bool               `tfsdk:"drift_detection_enabled"`
	DriftDetectionIntervalSeconds types.Int64              `tfsdk:"drift_detection_interval_seconds"`
	SecurityScanEnforcement       types.String             `tfsdk:"security_scan_enforcement"`
	SecurityScanEngine            types.String             `tfsdk:"security_scan_engine"`
	SecurityScanSeverityThreshold types.String             `tfsdk:"security_scan_severity_threshold"`
	SecurityScanSkipRules         types.List               `tfsdk:"security_scan_skip_rules"`
	OIDCAudiences                 types.Map                `tfsdk:"oidc_audiences"`
	PlanExpirySeconds             types.Int64              `tfsdk:"plan_expiry_seconds"`
	DebugMode                     types.Bool               `tfsdk:"debug_mode"`
	AllowForkPRPlans              types.Bool               `tfsdk:"allow_fork_pr_plans"`
	AISummaryMode                 types.String             `tfsdk:"ai_summary_mode"`
	AIPolicyMode                  types.String             `tfsdk:"ai_policy_mode"`
	AISummaryContext              types.String             `tfsdk:"ai_summary_context"`
	SlackChannel                  types.String             `tfsdk:"slack_channel"`

	// Which run events reach the Slack channel (#2865), and the
	// per-workspace off switch (#2885).
	//
	// SlackTriggers is Optional-only rather than Optional+Computed, unlike
	// every other collection on this resource. The column is NULLABLE and
	// null is a MEANING -- "inherit slack.default_triggers" -- where
	// var_files and its siblings are NOT NULL with an empty default, so
	// for them null-in-config and []-on-server are the same thing and
	// "leave alone" costs nothing. Here it would cost the only way to say
	// "go back to inheriting": Optional+Computed cannot distinguish an
	// explicit `= null` from an absent attribute, so that state would be
	// unreachable from HCL and the SDK's three-state pointer unusable.
	SlackTriggers types.List `tfsdk:"slack_triggers"`
	SlackEnabled  types.Bool `tfsdk:"slack_enabled"`

	// Resolved Slack delivery, read-only (#2885). None of the three carries
	// UseStateForUnknown: each is a function of this workspace's settings
	// AND the deployment defaults, so all three change when the config
	// changes and when an operator moves `slack.default_channel`. Pinning
	// a planned value to prior state would plan a stale answer and then
	// fail the apply with "Provider produced inconsistent result".
	EffectiveSlackChannel  types.String `tfsdk:"effective_slack_channel"`
	EffectiveSlackTriggers types.List   `tfsdk:"effective_slack_triggers"`
	SlackChannelSource     types.String `tfsdk:"slack_channel_source"`

	// Set of workspace IDs authorized to read this workspace's state
	// via `terraform_remote_state` (#344). Producer-controlled
	// allowlist; mutations require admin/write on this (producer)
	// workspace. Optional + Computed: leave null to opt out of
	// managing the set here (server side is left intact); set to []
	// to explicitly remove all consumers. See #348.
	RemoteStateConsumers types.Set `tfsdk:"remote_state_consumers"`

	// Read-only attributes
	OwnerEmail         types.String `tfsdk:"owner_email"`
	DriftStatus        types.String `tfsdk:"drift_status"`
	DriftLastCheckedAt types.String `tfsdk:"drift_last_checked_at"`
	// When the cron schedule last fired (#2538). Server-volatile: the
	// scheduler moves it, and it is what the next occurrence is measured
	// from, so it is never settable from a configuration.
	ScheduledConfigureLastAt types.String `tfsdk:"scheduled_configure_last_at"`
	DriftLatestRunID         types.String `tfsdk:"drift_latest_run_id"`
	StateDiverged            types.Bool   `tfsdk:"state_diverged"`
	LifecycleState           types.String `tfsdk:"lifecycle_state"`
	LifecycleReason          types.String `tfsdk:"lifecycle_reason"`
	VCSLastPolledAt          types.String `tfsdk:"vcs_last_polled_at"`
	VCSLastAttemptedAt       types.String `tfsdk:"vcs_last_attempted_at"`
	VCSLastError             types.String `tfsdk:"vcs_last_error"`
	VCSLastErrorAt           types.String `tfsdk:"vcs_last_error_at"`
	AgentPoolName            types.String `tfsdk:"agent_pool_name"`
	VCSConnectionName        types.String `tfsdk:"vcs_connection_name"`
	Locked                   types.Bool   `tfsdk:"locked"`
	LockReason               types.String `tfsdk:"lock_reason"`
	LockedBy                 types.String `tfsdk:"locked_by"`
	CreatedAt                types.String `tfsdk:"created_at"`
	UpdatedAt                types.String `tfsdk:"updated_at"`
}
