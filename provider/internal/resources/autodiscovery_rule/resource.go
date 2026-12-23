// Package autodiscovery_rule implements the terrapod_autodiscovery_rule
// resource. See terrapod #283 and docs/autodiscovery.md.
//
// API Contract (Terrapod API <-> Terraform Provider):
//
//	JSON:API type: "autodiscovery-rules"
//	ID format: bare UUID (no prefix)
//	Create:  POST   /api/v1/autodiscovery-rules
//	Read:    GET    /api/v1/autodiscovery-rules/{id}
//	Update:  PATCH  /api/v1/autodiscovery-rules/{id}
//	Delete:  DELETE /api/v1/autodiscovery-rules/{id}
//
// Attribute mapping (JSON:API attribute -> Terraform schema attribute):
//
//	"name"               -> name                (string, required)
//	"name-template"      -> name_template       (string, optional)
//	"vcs-connection-id"  -> vcs_connection_id   (string, required)
//	"repo-url"           -> repo_url            (string, required)
//	"branch"             -> branch              (string, optional, "" = default branch)
//	"pattern"            -> pattern             (string, required)
//	"ignore-patterns"    -> ignore_patterns     (list of strings, optional)
//	"enabled"            -> enabled             (bool, optional, default true)
//	"execution-mode"     -> execution_mode      (string, optional, default "agent")
//	"execution-backend"  -> execution_backend   (string, optional, default "tofu")
//	"agent-pool-id"      -> agent_pool_id       (string, optional)
//	"engine-version"     -> engine_version      (string, optional+computed; `terraform_version` is its deprecated alias)
//	"terraform-version"  -> terraform_version   (string, optional+computed, deprecated)
//	"ansible-version"    -> ansible_version     (string, optional; empty inherits the deployment default)
//	"ssh-host-key-policy" -> ssh_host_key_policy (string, optional+computed; strict|accept-new|off)
//	"ansible-execution-environment" -> ansible_execution_environment (string, optional; overrides the line)
//	"ansible-collections" -> ansible_collection blocks (each {name, version})
//	"plan-apply-enabled" -> plan_apply_enabled  (bool, optional+computed, default true)
//	"configure-enabled"  -> configure_enabled   (bool, optional+computed, default false)
//	"helm-enabled"       -> helm_enabled        (bool, optional+computed, default false)
//	"config-directory"   -> config_directory    (string, optional+computed; "" is the config version's root)
//	"inventory-paths"    -> inventory_paths     (list of strings, optional+computed; ordered, order is precedence)
//	"playbooks"          -> playbooks           (list of strings, optional+computed; the allow-list)
//	"default-playbook"   -> default_playbook    (string, optional+computed)
//	"default-limit"      -> default_limit       (string, optional+computed)
//	"parallelism"        -> parallelism
//	"resource-cpu"       -> resource_cpu        (string, optional, default "1")
//	"resource-memory"    -> resource_memory     (string, optional, default "2Gi")
//	"auto-apply-mode"    -> auto_apply_mode     (string, optional+computed)
//	"labels"             -> labels              (map[string]string, optional)
//	"owner-email"        -> owner_email         (string, optional)
//	"on-directory-delete" -> on_directory_delete (string, optional;
//	    "flag" (default, safe) or "destroy" (tears down infra then archives))
//	"var-files"          -> var_files           (list of strings, optional)
//	"run-task-templates" -> run_task_template blocks
//	    each: name (string, req), url (string, req), hmac-key (string, opt),
//	          stage (string, req), enforcement-level (string, opt),
//	          enabled (bool, opt)
//	"notification-templates" -> notification_templates (list of objects, optional)
//	    each: name (string, req), destination-type (string, req),
//	          url (string, opt), token (string, opt),
//	          triggers (list of strings, opt),
//	          email-addresses (list of strings, opt), enabled (bool, opt)
//
// Read-only:
//
//	"created-at"         -> created_at          (string, computed)
//	"updated-at"         -> updated_at          (string, computed)
//
// Import: by rule ID (bare UUID).
package autodiscovery_rule

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"

	"github.com/hashicorp/terraform-plugin-framework/attr"
	"github.com/hashicorp/terraform-plugin-framework/diag"
	"github.com/hashicorp/terraform-plugin-framework/path"
	"github.com/hashicorp/terraform-plugin-framework/resource"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema/booldefault"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema/boolplanmodifier"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema/int64planmodifier"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema/listplanmodifier"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema/mapplanmodifier"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema/planmodifier"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema/stringdefault"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema/stringplanmodifier"
	"github.com/hashicorp/terraform-plugin-framework/schema/validator"
	"github.com/hashicorp/terraform-plugin-framework/types"

	terrapod "github.com/mattrobinsonsre/terrapod/go-terrapod"
	"github.com/mattrobinsonsre/terrapod/provider/internal/client"
	"github.com/mattrobinsonsre/terrapod/provider/internal/ids"
	"github.com/mattrobinsonsre/terrapod/provider/internal/validators"
)

var (
	_ resource.Resource                   = &autodiscoveryRuleResource{}
	_ resource.ResourceWithImportState    = &autodiscoveryRuleResource{}
	_ resource.ResourceWithValidateConfig = &autodiscoveryRuleResource{}
)

type autodiscoveryRuleModel struct {
	ID types.String `tfsdk:"id"`

	Name                        types.String          `tfsdk:"name"`
	NameTemplate                types.String          `tfsdk:"name_template"`
	VCSConnectionID             types.String          `tfsdk:"vcs_connection_id"`
	RepoURL                     types.String          `tfsdk:"repo_url"`
	Branch                      types.String          `tfsdk:"branch"`
	Pattern                     types.String          `tfsdk:"pattern"`
	IgnorePatterns              types.List            `tfsdk:"ignore_patterns"`
	Enabled                     types.Bool            `tfsdk:"enabled"`
	ExecutionMode               types.String          `tfsdk:"execution_mode"`
	ExecutionBackend            types.String          `tfsdk:"execution_backend"`
	AgentPoolID                 types.String          `tfsdk:"agent_pool_id"`
	EngineVersion               types.String          `tfsdk:"engine_version"`
	StorageLocation             types.String          `tfsdk:"storage_location"`
	TerraformVersion            types.String          `tfsdk:"terraform_version"`
	AnsibleVersion              types.String          `tfsdk:"ansible_version"`
	AnsibleExecutionEnvironment types.String          `tfsdk:"ansible_execution_environment"`
	AnsibleCollections          []ruleCollectionModel `tfsdk:"ansible_collection"`
	// Which operations a materialised workspace has (#1966), and the roots
	// each one uses (#1929). Templated onto every workspace this rule
	// creates, exactly like the settings further down -- the rule carries the
	// same columns the workspace does, with the same defaults, so a rule
	// written before any of this goes on producing plan/apply workspaces
	// rooted at the configuration version's root.
	PlanApplyEnabled     types.Bool   `tfsdk:"plan_apply_enabled"`
	ConfigureEnabled     types.Bool   `tfsdk:"configure_enabled"`
	HelmEnabled          types.Bool   `tfsdk:"helm_enabled"`
	AutoConfigureEnabled types.Bool   `tfsdk:"auto_configure_enabled"`
	ConfigureAfterApply  types.Bool   `tfsdk:"configure_after_apply"`
	ConfigureAllHosts    types.Bool   `tfsdk:"configure_all_hosts"`
	ConfigDirectory      types.String `tfsdk:"config_directory"`
	InventoryPaths       types.List   `tfsdk:"inventory_paths"`
	Playbooks            types.List   `tfsdk:"playbooks"`
	DefaultPlaybook      types.String `tfsdk:"default_playbook"`
	DefaultLimit         types.String `tfsdk:"default_limit"`
	ResourceCPU          types.String `tfsdk:"resource_cpu"`
	EEResourceCPU        types.String `tfsdk:"ee_resource_cpu"`
	EEResourceMemory     types.String `tfsdk:"ee_resource_memory"`
	Parallelism          types.Int64  `tfsdk:"parallelism"`
	ConfigureParallelism types.Int64  `tfsdk:"configure_parallelism"`
	SSHHostKeyPolicy     types.String `tfsdk:"ssh_host_key_policy"`
	ResourceMemory       types.String `tfsdk:"resource_memory"`
	AutoApplyMode        types.String `tfsdk:"auto_apply_mode"`
	Labels               types.Map    `tfsdk:"labels"`
	OwnerEmail           types.String `tfsdk:"owner_email"`
	OnDirectoryDelete    types.String `tfsdk:"on_directory_delete"`

	// Templated onto every workspace this rule materialises (#1763).
	SecurityScanEnforcement       types.String `tfsdk:"security_scan_enforcement"`
	SecurityScanEngine            types.String `tfsdk:"security_scan_engine"`
	SecurityScanSeverityThreshold types.String `tfsdk:"security_scan_severity_threshold"`
	SecurityScanSkipRules         types.List   `tfsdk:"security_scan_skip_rules"`
	OIDCAudiences                 types.Map    `tfsdk:"oidc_audiences"`
	AISummaryMode                 types.String `tfsdk:"ai_summary_mode"`
	AIPolicyMode                  types.String `tfsdk:"ai_policy_mode"`
	AISummaryContext              types.String `tfsdk:"ai_summary_context"`
	DebugMode                     types.Bool   `tfsdk:"debug_mode"`
	AllowForkPRPlans              types.Bool   `tfsdk:"allow_fork_pr_plans"`
	TerragruntEnabled             types.Bool   `tfsdk:"terragrunt_enabled"`
	TerragruntVersion             types.String `tfsdk:"terragrunt_version"`
	VCSWorkflow                   types.String `tfsdk:"vcs_workflow"`
	AutoMerge                     types.Bool   `tfsdk:"auto_merge"`
	AutoMergeStrategy             types.String `tfsdk:"auto_merge_strategy"`
	DriftDetectionEnabled         types.Bool   `tfsdk:"drift_detection_enabled"`
	DriftDetectionIntervalSeconds types.Int64  `tfsdk:"drift_detection_interval_seconds"`
	DriftIgnoreRules              types.List   `tfsdk:"drift_ignore_rules"`
	PlanExpirySeconds             types.Int64  `tfsdk:"plan_expiry_seconds"`
	SlackChannel                  types.String `tfsdk:"slack_channel"`
	// Which run events the materialised workspaces post (#2865) and their
	// Slack off switch (#2885). `SlackTriggers` is Optional-only for the
	// same reason as on `terrapod_workspace`: the column is nullable and
	// null MEANS "inherit slack.default_triggers", which Optional+Computed
	// could not distinguish from an absent attribute. `SlackEnabled` is
	// Optional+Computed like every other templated boolean.
	SlackTriggers types.List `tfsdk:"slack_triggers"`
	SlackEnabled  types.Bool `tfsdk:"slack_enabled"`
	// Scheduled configure (#2538), templated like every setting above it.
	// The rule carries the three columns the workspace does and no
	// fourth: `scheduled-configure-last-at` is runtime state a workspace
	// accrues, not something a rule can template.
	ScheduledConfigureEnabled  types.Bool   `tfsdk:"scheduled_configure_enabled"`
	ScheduledConfigureCron     types.String `tfsdk:"scheduled_configure_cron"`
	ScheduledConfigureTimezone types.String `tfsdk:"scheduled_configure_timezone"`

	VarFiles               types.List             `tfsdk:"var_files"`
	RunTaskTemplates       []runTaskTemplateModel `tfsdk:"run_task_template"`
	NotificationTemplates  types.List             `tfsdk:"notification_templates"`
	ExecutionHookTemplates types.List             `tfsdk:"execution_hook_templates"`

	// Propagate is a request OPTION rather than a stored field: it is sent on
	// update and never read back, so it has no `Computed` counterpart and never
	// appears in the rule's own attributes.
	Propagate types.Bool `tfsdk:"propagate"`

	CreatedAt types.String `tfsdk:"created_at"`
	UpdatedAt types.String `tfsdk:"updated_at"`
}

// notificationTemplateAttrTypes is the object attribute type map for a
// single element of notification_templates.
var notificationTemplateAttrTypes = map[string]attr.Type{
	"name":             types.StringType,
	"destination_type": types.StringType,
	"url":              types.StringType,
	"token":            types.StringType,
	"triggers":         types.ListType{ElemType: types.StringType},
	"email_addresses":  types.ListType{ElemType: types.StringType},
	"enabled":          types.BoolType,
}

// ruleCollectionModel is one `ansible_collection` block. Singular: a repeated
// block is named for what one of them is, and the plural was the
// list-attribute spelling this input had before #2681.
type ruleCollectionModel struct {
	Name    types.String `tfsdk:"name"`
	Version types.String `tfsdk:"version"`
}

// runTaskTemplateModel is one `run_task_template` block. Singular, for the
// same reason.
type runTaskTemplateModel struct {
	Name             types.String `tfsdk:"name"`
	URL              types.String `tfsdk:"url"`
	HMACKey          types.String `tfsdk:"hmac_key"`
	Stage            types.String `tfsdk:"stage"`
	EnforcementLevel types.String `tfsdk:"enforcement_level"`
	Enabled          types.Bool   `tfsdk:"enabled"`
}

type autodiscoveryRuleResource struct {
	client *client.Client
	tc     *terrapod.Client
}

func NewResource() resource.Resource {
	return &autodiscoveryRuleResource{}
}

func (r *autodiscoveryRuleResource) Metadata(_ context.Context, req resource.MetadataRequest, resp *resource.MetadataResponse) {
	resp.TypeName = req.ProviderTypeName + "_autodiscovery_rule"
}

// ValidateConfig errors when a config sets `engine_version` and
// `terraform_version` to different values (#1559).
//
// They are one version under two names, so a config that disagrees with itself
// has a bug. The server refuses the pair too, but that is apply-time; catching
// it at plan is the difference between an error before Terraform decides
// anything and one after it has already planned.
func (r *autodiscoveryRuleResource) ValidateConfig(
	ctx context.Context,
	req resource.ValidateConfigRequest,
	resp *resource.ValidateConfigResponse,
) {
	var m autodiscoveryRuleModel
	resp.Diagnostics.Append(req.Config.Get(ctx, &m)...)
	if resp.Diagnostics.HasError() {
		return
	}
	validateRuleEngineVersionPair(&m, resp)
}

// validateRuleEngineVersionPair holds the comparison, apart from reading the
// config, so a test can drive it without a framework config object.
func validateRuleEngineVersionPair(m *autodiscoveryRuleModel, resp *resource.ValidateConfigResponse) {
	if m.EngineVersion.IsNull() || m.EngineVersion.IsUnknown() {
		return
	}
	if m.TerraformVersion.IsNull() || m.TerraformVersion.IsUnknown() {
		return
	}
	if m.EngineVersion.ValueString() != m.TerraformVersion.ValueString() {
		resp.Diagnostics.AddError(
			"engine_version and terraform_version disagree",
			"`engine_version` and `terraform_version` are the same version under two "+
				"names, and this configuration sets them to different values. Set only "+
				"`engine_version` — `terraform_version` is its deprecated alias.",
		)
	}
}

func (r *autodiscoveryRuleResource) Schema(_ context.Context, _ resource.SchemaRequest, resp *resource.SchemaResponse) {
	resp.Schema = schema.Schema{
		Description: "Manages a Terrapod workspace autodiscovery rule. " +
			"When the VCS poller detects a PR or default-branch push that touches " +
			"a path matching this rule's pattern (and not matching ignore_patterns), " +
			"it auto-creates a workspace using the rule's template fields. " +
			"See https://github.com/mattrobinsonsre/terrapod/blob/main/docs/autodiscovery.md.",
		Attributes: map[string]schema.Attribute{
			"id": schema.StringAttribute{
				Description: "The autodiscovery rule ID (UUID).",
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"name": schema.StringAttribute{
				Description: "Display name for the rule. Unique per VCS connection.",
				Required:    true,
			},
			"name_template": schema.StringAttribute{
				Description: "Optional template for derived workspace names. Use {path} for the dashed working_directory or {root} to keep slashes. Defaults to {path}.",
				Optional:    true,
				Computed:    true,
				Default:     stringdefault.StaticString(""),
			},
			"vcs_connection_id": schema.StringAttribute{
				Description: "The VCS connection ID this rule scopes to (e.g. \"vcs-abc123\").",
				Required:    true,
			},
			"repo_url": schema.StringAttribute{
				Description: "Full repository URL (e.g. https://github.com/myorg/monorepo).",
				Required:    true,
			},
			"branch": schema.StringAttribute{
				Description: "Branch the rule scopes to. Empty (default) tracks the repo's default branch.",
				Optional:    true,
				Computed:    true,
				Default:     stringdefault.StaticString(""),
			},
			"pattern": schema.StringAttribute{
				Description: "Glob matched against changed file paths (gitignore-style with ** support).",
				Required:    true,
			},
			"ignore_patterns": schema.ListAttribute{
				Description: "Globs filtered out before pattern matching.",
				Optional:    true,
				Computed:    true,
				ElementType: types.StringType,
				PlanModifiers: []planmodifier.List{
					listplanmodifier.UseStateForUnknown(),
				},
			},
			"enabled": schema.BoolAttribute{
				Description: "Whether the rule is active. Defaults to true.",
				Optional:    true,
				Computed:    true,
				Default:     booldefault.StaticBool(true),
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"execution_mode": schema.StringAttribute{
				Description: "Default execution mode for created workspaces (\"agent\" or \"local\"). Defaults to \"agent\".",
				Optional:    true,
				Computed:    true,
				Default:     stringdefault.StaticString("agent"),
			},
			"execution_backend": schema.StringAttribute{
				Description: "Default execution backend for created workspaces (\"tofu\" or \"terraform\"). Defaults to \"tofu\".",
				Optional:    true,
				Computed:    true,
				Default:     stringdefault.StaticString("tofu"),
			},
			"agent_pool_id": schema.StringAttribute{
				Description: "Default agent pool ID for created workspaces (e.g. \"apool-abc123\"). Optional.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"engine_version": schema.StringAttribute{
				Description: "Default engine version for created workspaces — OpenTofu or " +
					"Terraform, or Pulumi. Unset, the server's default (\"1.12\") applies.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"terraform_version": schema.StringAttribute{
				Description: "Default terraform/tofu version for created workspaces. " +
					"Superseded by `engine_version`, which is the same version named for the " +
					"fact that a workspace may run an engine other than Terraform.",
				DeprecationMessage: "Use `engine_version` instead. `terraform_version` continues " +
					"to work and the API will accept it indefinitely, since the terraform CLI " +
					"tooling sends that name; only the provider attribute is deprecated.",
				Optional: true,
				Computed: true,
				// Neither attribute carries a client-side Default: the two are one
				// version, so a default on either would fill it in while the operator
				// set the other, and the value read back after apply would not match
				// the plan. The server's column default ("1.13") supplies it instead
				// — which also fixes this attribute having defaulted to "1.11",
				// contradicting the server, since the rule resource shipped (#1559).
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"storage_location": schema.StringAttribute{
				Description: "The named object store that workspaces this rule creates " +
					"hold their objects in — state, plans, logs, configuration versions " +
					"and inventory. Omit it for the deployment's default store. Read the " +
					"valid names from the `terrapod_storage_locations` data source.\n\n" +
					"Changing it is allowed and affects only workspaces discovered " +
					"AFTERWARDS: a workspace's own location is fixed when it is created, " +
					"because nothing moves existing objects between buckets. So this is a " +
					"template for future workspaces rather than a setting propagated to " +
					"the ones that already exist.",
				Optional: true,
				// Optional ONLY -- deliberately NOT the Optional+Computed+
				// `Default: stringdefault.StaticString("")` shape that `branch` and
				// several siblings here use. The server refuses "" for this
				// attribute: it is neither None, nor the reserved "default", nor a
				// configured location name, so `validate_storage_location` raises
				// and a static "" default would 422 every rule create.
			},
			"ansible_version": schema.StringAttribute{
				Description: "The ansible-core LINE whose execution environment this " +
					"workspace's configure operations run in — `2.21`, say. Terrapod " +
					"publishes one execution-environment image per line, and the line is " +
					"what decides which Python versions a managed host may have, so it is " +
					"the unit to pin. An exact patch (`2.21.5`) is accepted and names its " +
					"own line. No HCL constraint operators and not `latest`. Left unset " +
					"the server supplies the platform's current line at creation, which is " +
					"then the workspace's own value — changing the platform default moves " +
					"only workspaces created afterwards, exactly as `engine_version` " +
					"behaves. This does not affect how Terrapod reads the workspace's " +
					"inventory: that is done server-side with the ansible in the API image.",
				// Optional+Computed with UseStateForUnknown, following
				// `engine_version` above. The server always returns a concrete
				// version, so Optional alone would put the server's value into
				// state against a null config and diff for ever.
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"ansible_execution_environment": schema.StringAttribute{
				Description: "Template for a materialised workspace's operator-supplied " +
					"execution environment, by label. Overrides `ansible_version` on the " +
					"workspaces this rule creates. Available labels come from the " +
					"`terrapod_ansible_execution_environments` data source. Leave unset " +
					"and materialised workspaces run the built-in image for their line.",
				// Optional alone, not Optional+Computed: the server returns ""
				// when no label is templated and has no value to supply, so
				// Computed would put "" into state against a null config.
				Optional: true,
			},
			// Which operations a materialised workspace has (#1966) and the
			// roots each one uses (#1929). Optional+Computed with
			// UseStateForUnknown throughout, the convention for every
			// templated workspace setting on this resource: a rule that never
			// sets one keeps the server's default rather than planning a
			// change on every run (#684), and the server always answers with a
			// concrete value so Optional alone would diff for ever.
			"plan_apply_enabled": schema.BoolAttribute{
				MarkdownDescription: "Whether workspaces this rule creates have the " +
					"plan/apply operation. **Defaults to true**, so a rule that says " +
					"nothing about operations goes on producing ordinary plan/apply " +
					"workspaces. Set it false alongside `configure_enabled = true` for a " +
					"rule that materialises configure-only workspaces. **A materialised " +
					"workspace with both booleans false is refused (422)** — it could " +
					"never produce a run — so do not set both false here.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"auto_configure_enabled": schema.BoolAttribute{
				MarkdownDescription: "Whether workspaces this rule creates queue a " +
					"configure when a push changes their ansible config root. " +
					"**Defaults to false.** Templated here so a fleet of " +
					"configure-capable workspaces can be materialised with their " +
					"trigger already on, rather than switched on one at a time.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"configure_after_apply": schema.BoolAttribute{
				MarkdownDescription: "Whether an apply on a workspace this rule " +
					"creates is followed by a configure on the same run. **Defaults to " +
					"false.** A destroy apply never chains one.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"configure_all_hosts": schema.BoolAttribute{
				MarkdownDescription: "Whether derived configures on the workspaces this rule creates target **every** host rather than only the hosts an inventory change affected. **Defaults to false**, which narrows.",
				Optional:            true,
				Computed:            true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"configure_enabled": schema.BoolAttribute{
				MarkdownDescription: "Whether workspaces this rule creates have the " +
					"ansible configure operation. **Defaults to false** — configure is " +
					"opt-in, so an existing rule gains no operation by upgrading. This is " +
					"what declares the operation on the workspaces it creates, not the " +
					"presence of a `config_directory`. **A materialised workspace with " +
					"both this and `plan_apply_enabled` false is refused (422).**",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"helm_enabled": schema.BoolAttribute{
				MarkdownDescription: "Whether workspaces this rule creates have the " +
					"Helm compare and deploy operations. **Defaults to false** — the pair " +
					"is opt-in, so an existing rule gains no operations by upgrading, and " +
					"**the phases are stubs in this release**. The compare has its own " +
					"review gate, so a deploy runs only what was approved. **A " +
					"materialised workspace with this, `plan_apply_enabled` and " +
					"`configure_enabled` all false is refused (422).**",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"config_directory": schema.StringAttribute{
				MarkdownDescription: "Repository-root-relative directory the ansible " +
					"configure operation runs in on workspaces this rule creates: its " +
					"fetch scope and the working directory the inventory resolver and the " +
					"playbook executor both run from. **Defaults to the empty string, " +
					"which is the configuration version's root**, exactly as an empty " +
					"`working_directory` means. It does not decide whether those " +
					"workspaces have a configure operation; `configure_enabled` does.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"inventory_paths": schema.ListAttribute{
				ElementType: types.StringType,
				MarkdownDescription: "Inventory sources templated onto workspaces this " +
					"rule creates, each a file or a directory relative to the repository " +
					"root. **Ordered — the order is the precedence ansible applies**, so " +
					"this is a list and not a set. Name the files or directories you mean " +
					"rather than a parent: `-i` over a directory holding both " +
					"`production` and `staging` merges them into one inventory. Defaults " +
					"to empty. Omitting this attribute leaves any existing server-side " +
					"value untouched; set `inventory_paths = []` to clear it.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.List{
					listplanmodifier.UseStateForUnknown(),
				},
			},
			"playbooks": schema.ListAttribute{
				ElementType: types.StringType,
				MarkdownDescription: "The playbooks a configure run may name on workspaces " +
					"this rule creates, each relative to `config_directory`. An " +
					"**allow-list**: the server refuses a run whose playbook is outside " +
					"it. **Defaults to empty**, which is the open state — any playbook " +
					"is allowed. A non-empty list templates a `default_playbook` that " +
					"has to be one of its entries, because a bare Configure runs the " +
					"default; the pair is checked when each workspace is written, not " +
					"here, so a rule is free to be edited one attribute at a time. " +
					"Omitting this attribute leaves any existing server-side value " +
					"untouched; set `playbooks = []` to clear it.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.List{
					listplanmodifier.UseStateForUnknown(),
				},
			},
			"default_playbook": schema.StringAttribute{
				MarkdownDescription: "The playbook a configure run executes on workspaces " +
					"this rule creates, unless the run names another — the way `vcs_ref` " +
					"overrides `vcs_branch` on a run. Relative to `config_directory`. " +
					"**Defaults to empty**, meaning those workspaces declare no default " +
					"and every configure run must name its playbook.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"default_limit": schema.StringAttribute{
				MarkdownDescription: "The default `--limit` for a configure run on " +
					"workspaces this rule creates, overridable per run. **Defaults to " +
					"empty**, which is the whole inventory and ansible's own default. It " +
					"narrows which hosts a run touches and is the configure operation's " +
					"equivalent of `-target` on a terraform plan.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"parallelism": schema.Int64Attribute{
				Description: "How many operations the engine performs at once on " +
					"workspaces this rule creates, in the plan/apply phase. Defaults to 10.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.Int64{
					int64planmodifier.UseStateForUnknown(),
				},
			},
			"ssh_host_key_policy": schema.StringAttribute{
				Description: "How a configure verifies the SSH host keys of the hosts it " +
					"targets, templated onto the workspaces this rule creates: `strict`, " +
					"`accept-new` or `off`. Defaults to `strict`, so a rule that says " +
					"nothing creates workspaces that verify. These are OpenSSH's " +
					"StrictHostKeyChecking behaviours; `accept-new` trusts a host on first " +
					"contact and refuses it once its key CHANGES, which is what keeps an " +
					"unpinned host reachable on a fleet that has begun declaring approved " +
					"keys. Optional + Computed, so a rule that does not set it never drifts.",
				Optional: true,
				Computed: true,
				// Plan-time, so a value OpenSSH does not define is refused before
				// anything is applied. Shared with terrapod_workspace rather than
				// restated: two copies of a value set is how two surfaces come to
				// disagree about what they accept.
				Validators: []validator.String{validators.SSHHostKeyPolicy{}},
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"configure_parallelism": schema.Int64Attribute{
				Description: "How many hosts a configure drives at once (ansible's forks) on " +
					"workspaces this rule creates. Unset means they inherit `parallelism`, " +
					"which is what a rule written before this existed keeps doing.",
				Optional: true,
			},
			"ee_resource_cpu": schema.StringAttribute{
				Description: "CPU request for the Ansible execution-environment sidecar (K8s format, " +
					"e.g. '500m'), the container a configure's playbooks run in. Separate " +
					"from `resource_cpu`, which sizes the orchestrator, because the two do " +
					"different work: one runs tofu, the other runs ansible against however " +
					"many hosts the inventory resolves to. The limit is 2x the request. " +
					"Leave unset to take the deployment default.",
				Optional:      true,
				Computed:      true,
				PlanModifiers: []planmodifier.String{stringplanmodifier.UseStateForUnknown()},
			},
			"ee_resource_memory": schema.StringAttribute{
				Description: "Memory request for the Ansible execution-environment sidecar (K8s " +
					"format, e.g. '1Gi'). Limit is 2x. See `ee_resource_cpu`.",
				Optional:      true,
				Computed:      true,
				PlanModifiers: []planmodifier.String{stringplanmodifier.UseStateForUnknown()},
			},
			"resource_cpu": schema.StringAttribute{
				Description: "Default CPU request for runner Jobs in created workspaces. Defaults to \"1\".",
				Optional:    true,
				Computed:    true,
				Default:     stringdefault.StaticString("1"),
			},
			"resource_memory": schema.StringAttribute{
				Description: "Default memory request for runner Jobs in created workspaces. Defaults to \"2Gi\".",
				Optional:    true,
				Computed:    true,
				Default:     stringdefault.StaticString("2Gi"),
			},
			// One setting, not two (#2503) -- see the matching note on
			// terrapod_workspace. A rule is the worse place for a contradictory
			// pair, because it materialises FUTURE workspaces with a setting its
			// author cannot see in the rule they wrote.
			"auto_apply_mode": schema.StringAttribute{
				Description: "Conditional auto-apply mode templated onto created workspaces: `never`, `always`, `create` (apply only plans that add resources) or `create_update` (also allow in-place updates). Optional + Computed with no default so a rule that does not set it never drifts.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"labels": schema.MapAttribute{
				Description: "Labels inherited by created workspaces — feeds Terrapod's label-based RBAC and filtering.",
				Optional:    true,
				Computed:    true,
				ElementType: types.StringType,
				PlanModifiers: []planmodifier.Map{
					mapplanmodifier.UseStateForUnknown(),
				},
			},
			"owner_email": schema.StringAttribute{
				Description: "Email used as owner_email on created workspaces. Empty = no owner; label-RBAC alone determines access.",
				Optional:    true,
				Computed:    true,
				Default:     stringdefault.StaticString(""),
			},
			"on_directory_delete": schema.StringAttribute{
				Description: "What to do with a discovered workspace when its source directory is deleted from the repository. " +
					"\"flag\" (default, safe) marks the workspace and leaves infrastructure intact; " +
					"\"destroy\" (opt-in) tears down the infrastructure then archives the workspace. " +
					"Only \"flag\" or \"destroy\" are accepted; the server rejects other values with HTTP 422.",
				Optional: true,
			},

			"var_files": schema.ListAttribute{
				Description: "List of .tfvars file paths inherited by created workspaces as -var-file arguments.",
				Optional:    true,
				ElementType: types.StringType,
			},
			"execution_hook_templates": schema.ListAttribute{
				Description: "Execution hook ids (hook-<uuid>) associated with every workspace this rule creates.",
				Optional:    true,
				ElementType: types.StringType,
			},
			// Templated onto every workspace this rule materialises (#1763).
			// Optional+Computed so a rule that never sets one keeps the
			// server's default without planning a change every run (#684).
			//
			// No engine constraint here, unlike `terrapod_workspace`: a rule
			// has no engine, so everything it creates is Terraform/OpenTofu,
			// which is exactly what can be scanned.
			"security_scan_enforcement": schema.StringAttribute{
				Description: "IaC security-scan enforcement for workspaces this rule creates: `off` (skip), `advisory` (scan, never block — the default), or `enforced` (a failed/errored scan blocks apply until fixed or overridden).",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"security_scan_engine": schema.StringAttribute{
				Description: "Which scanner(s) run on workspaces this rule creates: `checkov` (default), `trivy`, or `both`.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"security_scan_severity_threshold": schema.StringAttribute{
				Description: "Lowest severity that counts as a finding on workspaces this rule creates: `critical`, `high` (default), `medium`, or `low`.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"security_scan_skip_rules": schema.ListAttribute{
				Description: "Scanner rule ids (Checkov `CKV_*` / Trivy `AVD-*`) to ignore on workspaces this rule creates.",
				Optional:    true,
				ElementType: types.StringType,
			},
			"oidc_audiences": schema.MapAttribute{
				Description: "Per-provider-configuration audiences templated onto workspaces this rule creates (#1901), and their cloud identity override. A key is the provider configuration the token is for, exactly as written in a `provider` block — `aws`, `vault`, or `aws.west` for one aliased configuration; the alias is part of the key, not a nested structure. The value is always a list, even for a single audience, because several mean \"these are interchangeable for this target\" and some targets refuse a multi-valued `aud`. Each audience is an opaque string the federation target itself names; nothing here is specific to any one cloud. Unset (the default) means those workspaces take the deployment's audience catalogue alone. Changing it affects workspaces the rule creates from now on, not ones it has already created.",
				Optional:    true,
				Computed:    true,
				ElementType: audienceElemType,
				PlanModifiers: []planmodifier.Map{
					mapplanmodifier.UseStateForUnknown(),
				},
			},
			"ai_summary_mode": schema.StringAttribute{
				Description: "AI plan-summary opt-in for workspaces this rule creates: `default` (follow the deployment setting), `enabled`, or `disabled`.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"ai_policy_mode": schema.StringAttribute{
				Description: "AI policy gate override for workspaces this rule creates: `default`, `enabled`, or `disabled`. `disabled` opts out of an *advisory* verdict only -- a **mandatory** gate ignores it, so a rule cannot carve a repository out of a fleet-wide blocking control.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"ai_summary_context": schema.StringAttribute{
				Description: "Free-text context given to the AI plan summariser for workspaces this rule creates (max 4000 characters).",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			// The remaining templated workspace settings (#1763). Optional+Computed
			// throughout, so a rule that never sets one keeps the server's
			// default instead of planning a change on every run (#684).
			"debug_mode": schema.BoolAttribute{
				Description: "Hold failed runner pods open for inspection on workspaces this rule creates.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"allow_fork_pr_plans": schema.BoolAttribute{
				Description: "Give fork pull requests a speculative plan on workspaces this rule creates. Defaults to false: such a plan runs the pull request author's code with the workspace's full credential set, and a fork author cannot merge, so it is the only path by which their code reaches those credentials (GHSA-gp5w-76rw-c452). Pull requests opened from branches within the repository itself are unaffected and always plan.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"terragrunt_enabled": schema.BoolAttribute{
				Description: "Run Terragrunt on workspaces this rule creates.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"terragrunt_version": schema.StringAttribute{
				Description: "Terragrunt version for workspaces this rule creates.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"vcs_workflow": schema.StringAttribute{
				Description: "VCS workflow for workspaces this rule creates: `merge_then_apply` (default) or `apply_then_merge`.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"auto_merge": schema.BoolAttribute{
				Description: "Merge the PR automatically after a successful apply, on workspaces this rule creates.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"auto_merge_strategy": schema.StringAttribute{
				Description: "How an auto-merge merges on workspaces this rule creates: `merge` (default), `squash` or `rebase`.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"drift_detection_enabled": schema.BoolAttribute{
				Description: "Run scheduled drift checks on workspaces this rule creates. Defaults true, as every autodiscovered workspace is VCS-connected.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"drift_detection_interval_seconds": schema.Int64Attribute{
				Description: "Seconds between drift checks on workspaces this rule creates. Clamped to the deployment minimum.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.Int64{
					int64planmodifier.UseStateForUnknown(),
				},
			},
			"drift_ignore_rules": schema.ListAttribute{
				Description: "Resource-address/attribute-path patterns whose drift is ignored on workspaces this rule creates.",
				Optional:    true,
				ElementType: types.StringType,
			},
			"plan_expiry_seconds": schema.Int64Attribute{
				Description: "Seconds a plan stays applicable on workspaces this rule creates. Unset means no expiry.",
				Optional:    true,
			},
			"slack_channel": schema.StringAttribute{
				Description: "Slack channel for run notifications on workspaces this rule creates (#556). **Empty means those workspaces INHERIT the deployment-wide `slack.default_channel` (#2885) — it does not mean silent.** To template silence, set `slack_enabled = false`.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"slack_triggers": schema.ListAttribute{
				Description: "Which run events reach Slack on workspaces this rule creates (#2865). Valid entries: `run:needs_attention`, `run:completed`, `run:errored`, `run:drift_detected`. OMIT the attribute (or set `= null`) and the materialised workspaces inherit the deployment-wide `slack.default_triggers`; set `slack_triggers = []` and they post NOTHING; name events and they post exactly those.",
				// Optional WITHOUT Computed, matching `terrapod_workspace` and
				// unlike the templated lists above it, because the column is
				// nullable and null is the inherit marker rather than an
				// absence -- see the model field. No client-side validator over
				// the four event names: the set is Terrapod's own and can grow,
				// which is the case validators.SSHHostKeyPolicy's docstring
				// says to leave to the server's 422.
				Optional:    true,
				ElementType: types.StringType,
			},
			"slack_enabled": schema.BoolAttribute{
				Description: "Slack off switch templated onto workspaces this rule creates (#2885). Defaults to true. `false` silences them whatever `slack.default_channel` says — the switch is checked before any fallback, so a deployment default cannot override it.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			// Scheduled configure (#2538), templated onto every workspace this
			// rule materialises. Optional+Computed with UseStateForUnknown,
			// matching `terrapod_workspace`'s own three and every templated
			// setting above: the server holds a default the configuration need
			// not state, so omitting one means "leave alone" rather than "force
			// null" (#684).
			//
			// The two strings read back VERBATIM because the server stores them
			// verbatim -- it validates the zone and the cron and refuses what it
			// cannot honour, and normalises neither. That is what makes reading
			// the server's answer back safe over a configured value.
			"scheduled_configure_enabled": schema.BoolAttribute{
				Description: "Whether workspaces this rule creates run a configure on a cron schedule. " +
					"Defaults to false. Needs `configure_enabled`, and needs a non-empty " +
					"`scheduled_configure_cron`; with either missing the setting is inert.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"scheduled_configure_cron": schema.StringAttribute{
				Description: "The schedule templated onto workspaces this rule creates, as a five-field " +
					"cron expression — `minute hour day-of-month month day-of-week`, for example " +
					"`0 2 * * 2` for 02:00 every Tuesday. Defaults to the empty string, which is no " +
					"schedule whatever `scheduled_configure_enabled` holds. Stored exactly as written. " +
					"A six-field expression is refused rather than read as seconds-resolution, and so " +
					"is anything firing more often than the deployment's minimum interval. Omitting " +
					"this attribute leaves the rule's existing value untouched; set " +
					"`scheduled_configure_cron = \"\"` to remove the schedule.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"scheduled_configure_timezone": schema.StringAttribute{
				Description: "The IANA time zone `scheduled_configure_cron` is read in on workspaces this " +
					"rule creates — `Europe/London`, `America/New_York`. Defaults to `UTC`. Naming a " +
					"real zone rather than an offset is what keeps an overnight schedule overnight " +
					"across a daylight-saving change.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"notification_templates": schema.ListNestedAttribute{
				Description: "Notification configurations auto-applied to workspaces created by this rule.",
				Optional:    true,
				NestedObject: schema.NestedAttributeObject{
					Attributes: map[string]schema.Attribute{
						"name": schema.StringAttribute{
							Description: "Notification name.",
							Required:    true,
						},
						"destination_type": schema.StringAttribute{
							Description: "Destination type: generic, slack, or email.",
							Required:    true,
						},
						"url": schema.StringAttribute{
							Description: "Webhook URL (for generic/slack destination types).",
							Optional:    true,
						},
						"token": schema.StringAttribute{
							Description: "Optional HMAC or auth token.",
							Optional:    true,
							Sensitive:   true,
						},
						"triggers": schema.ListAttribute{
							Description: "Run event triggers.",
							Optional:    true,
							ElementType: types.StringType,
						},
						"email_addresses": schema.ListAttribute{
							Description: "Email addresses (for the email destination type).",
							Optional:    true,
							ElementType: types.StringType,
						},
						"enabled": schema.BoolAttribute{
							Description: "Whether the notification is enabled. Defaults to true.",
							Optional:    true,
						},
					},
				},
			},

			// Read-only
			// A request option on update, not a stored field (#2621 item 53).
			//
			// It is NOT the imperative action it reads as. The API computes the
			// propagated fields THIS update changed and pushes only those down to
			// the workspaces the rule created; an update that changes none of them
			// propagates nothing. So on a second apply with no diff it is a no-op,
			// which is what makes a declarative attribute the right shape rather
			// than a trigger or a separate resource.
			//
			// Optional with no Computed counterpart: the server never returns it,
			// so there is nothing to read back and nothing to drift.
			"propagate": schema.BoolAttribute{
				Description: "On update, also apply the rule's changed settings to the " +
					"workspaces it created. Only the fields this update changes are " +
					"propagated, so an apply with no changes to them does nothing. " +
					"Workspaces whose value was customised away from the rule's previous " +
					"value are skipped. Defaults to false.",
				Optional: true,
			},

			"created_at": schema.StringAttribute{
				Description: "Creation timestamp.",
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"updated_at": schema.StringAttribute{
				Description: "Last update timestamp.",
				Computed:    true,
			},
		},
		Blocks: map[string]schema.Block{
			// BLOCKS (#2681). Both were repeated nested ATTRIBUTES, and this is a
			// deliberate change of meaning as well as of shape: a list attribute
			// distinguished null ("leave the stored value alone") from `[]`
			// ("clear it"), and a block list cannot -- what the configuration
			// writes is what the rule gets. That is the declarative model blocks
			// and `for_each` assume, and `docs/upgrading-to-2.0.md` carries it,
			// because a configuration that omits these today stops meaning
			// "leave alone".
			"ansible_collection": schema.ListNestedBlock{
				Description: "The Ansible collections a workspace created by this rule " +
					"declares. Installed after the configuration's own `requirements.yml` " +
					"and with `--force`, so an entry here overrides the repository's build " +
					"of that collection. A fleet standardising on an internal collection " +
					"is the case this exists for.",
				NestedObject: schema.NestedBlockObject{
					Attributes: map[string]schema.Attribute{
						"name": schema.StringAttribute{
							Description: "Galaxy coordinate, `namespace.name`.",
							Required:    true,
						},
						"version": schema.StringAttribute{
							Description: "Version or range; omit for whatever resolves.",
							Optional:    true,
						},
					},
				},
			},
			"run_task_template": schema.ListNestedBlock{
				Description: "Run task definitions auto-applied to workspaces created by this rule.",
				NestedObject: schema.NestedBlockObject{
					Attributes: map[string]schema.Attribute{
						"name": schema.StringAttribute{
							Description: "Run task name.",
							Required:    true,
						},
						"url": schema.StringAttribute{
							Description: "Run task webhook URL.",
							Required:    true,
						},
						"hmac_key": schema.StringAttribute{
							Description: "Optional HMAC signing key for the run task webhook.",
							Optional:    true,
							Sensitive:   true,
						},
						"stage": schema.StringAttribute{
							Description: "Run stage the task runs at (e.g. pre_plan, post_plan, pre_apply).",
							Required:    true,
						},
						"enforcement_level": schema.StringAttribute{
							Description: "Enforcement level: mandatory or advisory. Defaults to mandatory.",
							Optional:    true,
						},
						"enabled": schema.BoolAttribute{
							Description: "Whether the run task is enabled. Defaults to true.",
							Optional:    true,
						},
					},
				},
			},
		},
	}
}

func (r *autodiscoveryRuleResource) Configure(_ context.Context, req resource.ConfigureRequest, resp *resource.ConfigureResponse) {
	if req.ProviderData == nil {
		return
	}
	c, ok := req.ProviderData.(*client.Client)
	if !ok {
		resp.Diagnostics.AddError("Unexpected provider data type", fmt.Sprintf("Expected *client.Client, got %T", req.ProviderData))
		return
	}
	r.client = c

	tc, err := terrapod.NewClient(terrapod.Options{BaseURL: c.BaseURL, Token: c.Token})
	if err != nil {
		resp.Diagnostics.AddError("Failed to build go-terrapod client", err.Error())
		return
	}
	r.tc = tc
}

func (r *autodiscoveryRuleResource) Create(ctx context.Context, req resource.CreateRequest, resp *resource.CreateResponse) {
	var plan autodiscoveryRuleModel
	resp.Diagnostics.Append(req.Plan.Get(ctx, &plan)...)
	if resp.Diagnostics.HasError() {
		return
	}

	attrs := buildAutodiscoveryRuleAttrs(&plan)

	body, err := terrapod.MarshalResource("autodiscovery-rules", attrs, nil)
	if err != nil {
		resp.Diagnostics.AddError("Failed to marshal request", err.Error())
		return
	}

	data, err := r.tc.Post(ctx, "/api/v1/autodiscovery-rules", body)
	if err != nil {
		resp.Diagnostics.AddError("Failed to create autodiscovery rule", err.Error())
		return
	}

	res, err := terrapod.ParseResource(data)
	if err != nil {
		resp.Diagnostics.AddError("Failed to parse response", err.Error())
		return
	}

	resp.Diagnostics.Append(readAutodiscoveryRuleIntoModel(ctx, res, &plan)...)
	resp.Diagnostics.Append(resp.State.Set(ctx, &plan)...)
}

func (r *autodiscoveryRuleResource) Read(ctx context.Context, req resource.ReadRequest, resp *resource.ReadResponse) {
	var state autodiscoveryRuleModel
	resp.Diagnostics.Append(req.State.Get(ctx, &state)...)
	if resp.Diagnostics.HasError() {
		return
	}

	data, err := r.tc.Get(ctx, "/api/v1/autodiscovery-rules/"+state.ID.ValueString())
	if err != nil {
		var nf *terrapod.NotFoundError
		if errors.As(err, &nf) {
			resp.State.RemoveResource(ctx)
			return
		}
		resp.Diagnostics.AddError("Failed to read autodiscovery rule", err.Error())
		return
	}

	res, err := terrapod.ParseResource(data)
	if err != nil {
		resp.Diagnostics.AddError("Failed to parse response", err.Error())
		return
	}

	resp.Diagnostics.Append(readAutodiscoveryRuleIntoModel(ctx, res, &state)...)
	resp.Diagnostics.Append(resp.State.Set(ctx, &state)...)
}

func (r *autodiscoveryRuleResource) Update(ctx context.Context, req resource.UpdateRequest, resp *resource.UpdateResponse) {
	var plan autodiscoveryRuleModel
	resp.Diagnostics.Append(req.Plan.Get(ctx, &plan)...)
	if resp.Diagnostics.HasError() {
		return
	}

	var state autodiscoveryRuleModel
	resp.Diagnostics.Append(req.State.Get(ctx, &state)...)
	if resp.Diagnostics.HasError() {
		return
	}

	attrs := buildAutodiscoveryRuleAttrs(&plan)

	// `propagate` is a top-level request option, not a rule field, so it is
	// never in `attrs`. The SDK owns the document shape (#2621 item 53).
	var options map[string]any
	if plan.Propagate.ValueBool() {
		options = map[string]any{"propagate": true}
	}

	body, err := terrapod.MarshalResourceWithOptions(
		state.ID.ValueString(), "autodiscovery-rules", attrs, nil, options,
	)
	if err != nil {
		resp.Diagnostics.AddError("Failed to marshal request", err.Error())
		return
	}

	data, err := r.tc.Patch(ctx, "/api/v1/autodiscovery-rules/"+state.ID.ValueString(), body)
	if err != nil {
		resp.Diagnostics.AddError("Failed to update autodiscovery rule", err.Error())
		return
	}

	res, err := terrapod.ParseResource(data)
	if err != nil {
		resp.Diagnostics.AddError("Failed to parse response", err.Error())
		return
	}

	resp.Diagnostics.Append(readAutodiscoveryRuleIntoModel(ctx, res, &plan)...)
	resp.Diagnostics.Append(resp.State.Set(ctx, &plan)...)
}

func (r *autodiscoveryRuleResource) Delete(ctx context.Context, req resource.DeleteRequest, resp *resource.DeleteResponse) {
	var state autodiscoveryRuleModel
	resp.Diagnostics.Append(req.State.Get(ctx, &state)...)
	if resp.Diagnostics.HasError() {
		return
	}

	err := r.tc.Delete(ctx, "/api/v1/autodiscovery-rules/"+state.ID.ValueString())
	if err != nil {
		var nf *terrapod.NotFoundError
		if !errors.As(err, &nf) {
			resp.Diagnostics.AddError("Failed to delete autodiscovery rule", err.Error())
		}
	}
}

func (r *autodiscoveryRuleResource) ImportState(ctx context.Context, req resource.ImportStateRequest, resp *resource.ImportStateResponse) {
	resource.ImportStatePassthroughID(ctx, path.Root("id"), req, resp)
}

// audienceElemType is the element type of oidc_audiences (#1901): a LIST of
// audiences per provider configuration. One audience is still a one-element
// list; several mean "interchangeable for this target", which some federation
// targets refuse — so the shape never collapses to a scalar.
var audienceElemType = types.ListType{ElemType: types.StringType}

// audienceMapForAttrs converts a planned oidc_audiences map into the wire
// shape, returning nil when the attribute must be omitted from the request
// (#1901).
//
// nil and an empty map are different instructions: nil means "the configuration
// does not mention this, leave the rule's value alone", while an explicit `{}`
// drops every templated override so new workspaces take the deployment's
// audience catalogue alone. The caller sends on `!= nil`, so collapsing them
// would make the opt-out a silent no-op.
func audienceMapForAttrs(m types.Map) map[string][]string {
	if m.IsNull() || m.IsUnknown() {
		return nil
	}
	out := make(map[string][]string, len(m.Elements()))
	for k, v := range m.Elements() {
		l, ok := v.(types.List)
		if !ok || l.IsNull() || l.IsUnknown() {
			// Send the key with no audiences rather than dropping it: the
			// server refuses an empty list (422) and names the key, which is
			// more use than silently omitting what the config wrote.
			out[k] = []string{}
			continue
		}
		auds := make([]string, 0, len(l.Elements()))
		for _, e := range l.Elements() {
			auds = append(auds, e.(types.String).ValueString())
		}
		out[k] = auds
	}
	return out
}

// buildAutodiscoveryRuleAttrs converts the Terraform model into JSON:API
// attributes for create/update. Computed-only attributes are omitted.
func buildAutodiscoveryRuleAttrs(m *autodiscoveryRuleModel) map[string]any {
	attrs := map[string]any{
		"name":              m.Name.ValueString(),
		"vcs-connection-id": m.VCSConnectionID.ValueString(),
		"repo-url":          m.RepoURL.ValueString(),
		"pattern":           m.Pattern.ValueString(),
	}

	if !m.NameTemplate.IsNull() && !m.NameTemplate.IsUnknown() {
		attrs["name-template"] = m.NameTemplate.ValueString()
	}
	if !m.Branch.IsNull() && !m.Branch.IsUnknown() {
		attrs["branch"] = m.Branch.ValueString()
	}
	if !m.StorageLocation.IsNull() && !m.StorageLocation.IsUnknown() {
		// Omitted rather than sent as "" when unset -- the server refuses the
		// empty string, and omitting the key is how it stores None.
		attrs["storage-location"] = m.StorageLocation.ValueString()
	}

	if !m.IgnorePatterns.IsNull() && !m.IgnorePatterns.IsUnknown() {
		patterns := make([]string, 0, len(m.IgnorePatterns.Elements()))
		for _, v := range m.IgnorePatterns.Elements() {
			patterns = append(patterns, v.(types.String).ValueString())
		}
		attrs["ignore-patterns"] = patterns
	} else {
		attrs["ignore-patterns"] = []string{}
	}

	if !m.Enabled.IsNull() && !m.Enabled.IsUnknown() {
		attrs["enabled"] = m.Enabled.ValueBool()
	}
	if !m.ExecutionMode.IsNull() && !m.ExecutionMode.IsUnknown() {
		attrs["execution-mode"] = m.ExecutionMode.ValueString()
	}
	if !m.ExecutionBackend.IsNull() && !m.ExecutionBackend.IsUnknown() {
		attrs["execution-backend"] = m.ExecutionBackend.ValueString()
	}
	if !m.AgentPoolID.IsNull() && !m.AgentPoolID.IsUnknown() {
		v := m.AgentPoolID.ValueString()
		if v == "" {
			attrs["agent-pool-id"] = nil
		} else {
			attrs["agent-pool-id"] = v
		}
	}
	// Canonical key only, whichever attribute carried it — sending both risks a
	// pair that disagrees, which the server refuses with a 422 (#1559).
	if !m.EngineVersion.IsNull() && !m.EngineVersion.IsUnknown() {
		attrs["engine-version"] = m.EngineVersion.ValueString()
	} else if !m.TerraformVersion.IsNull() && !m.TerraformVersion.IsUnknown() {
		attrs["engine-version"] = m.TerraformVersion.ValueString()
	}
	if !m.AnsibleVersion.IsNull() && !m.AnsibleVersion.IsUnknown() {
		attrs["ansible-version"] = m.AnsibleVersion.ValueString()
	}
	// The host-key policy (#2592). Guarded against the empty string as well as
	// null, like auto-apply-mode: the server refuses "", so sending it would
	// fail the apply rather than mean "take the default".
	if !m.SSHHostKeyPolicy.IsNull() && !m.SSHHostKeyPolicy.IsUnknown() &&
		m.SSHHostKeyPolicy.ValueString() != "" {
		attrs["ssh-host-key-policy"] = m.SSHHostKeyPolicy.ValueString()
	}
	if !m.AnsibleExecutionEnvironment.IsNull() && !m.AnsibleExecutionEnvironment.IsUnknown() {
		attrs["ansible-execution-environment"] = m.AnsibleExecutionEnvironment.ValueString()
	}
	// ALWAYS SENT, empty included: a block list is declarative, so writing no
	// block means the rule declares no collections. The attribute this replaces
	// omitted the key when null, which meant "leave whatever is stored".
	cols := make([]map[string]any, 0, len(m.AnsibleCollections))
	for _, c := range m.AnsibleCollections {
		col := map[string]any{"name": c.Name.ValueString()}
		if v := c.Version.ValueString(); v != "" {
			col["version"] = v
		}
		cols = append(cols, col)
	}
	attrs["ansible-collections"] = cols
	if !m.Parallelism.IsNull() && !m.Parallelism.IsUnknown() {
		attrs["parallelism"] = m.Parallelism.ValueInt64()
	}
	if !m.ConfigureParallelism.IsNull() && !m.ConfigureParallelism.IsUnknown() {
		attrs["configure-parallelism"] = m.ConfigureParallelism.ValueInt64()
	}
	if !m.EEResourceCPU.IsNull() && !m.EEResourceCPU.IsUnknown() {
		attrs["ee-resource-cpu"] = m.EEResourceCPU.ValueString()
	}
	if !m.EEResourceMemory.IsNull() && !m.EEResourceMemory.IsUnknown() {
		attrs["ee-resource-memory"] = m.EEResourceMemory.ValueString()
	}
	if !m.ResourceCPU.IsNull() && !m.ResourceCPU.IsUnknown() {
		attrs["resource-cpu"] = m.ResourceCPU.ValueString()
	}
	if !m.ResourceMemory.IsNull() && !m.ResourceMemory.IsUnknown() {
		attrs["resource-memory"] = m.ResourceMemory.ValueString()
	}
	// The mode is the whole setting (#2503); there is no boolean alternative
	// left for it to be gated behind, which is what used to stop it being
	// sent at all whenever the boolean happened to be unknown.
	if !m.AutoApplyMode.IsNull() && !m.AutoApplyMode.IsUnknown() && m.AutoApplyMode.ValueString() != "" {
		attrs["auto-apply-mode"] = m.AutoApplyMode.ValueString()
	}

	if !m.Labels.IsNull() && !m.Labels.IsUnknown() {
		labels := map[string]string{}
		for k, v := range m.Labels.Elements() {
			labels[k] = v.(types.String).ValueString()
		}
		attrs["labels"] = labels
	} else {
		attrs["labels"] = map[string]string{}
	}

	if !m.OwnerEmail.IsNull() && !m.OwnerEmail.IsUnknown() {
		attrs["owner-email"] = m.OwnerEmail.ValueString()
	}

	// Optional (#314): omit entirely when unset so a rule that never set
	// it is left unchanged on the server (server defaults to "flag").
	if !m.OnDirectoryDelete.IsNull() && !m.OnDirectoryDelete.IsUnknown() {
		attrs["on-directory-delete"] = m.OnDirectoryDelete.ValueString()
	}

	// Templated scan / AI-summary settings (#1763). Omitted when unset, on
	// the same rule as every other optional template field: a rule that
	// never set one must be left as the server has it, not reset to a
	// provider-side default.
	for _, f := range []struct {
		key string
		val types.String
	}{
		{"security-scan-enforcement", m.SecurityScanEnforcement},
		{"security-scan-engine", m.SecurityScanEngine},
		{"security-scan-severity-threshold", m.SecurityScanSeverityThreshold},
		{"ai-summary-mode", m.AISummaryMode},
		{"ai-policy-mode", m.AIPolicyMode},
		{"ai-summary-context", m.AISummaryContext},
		{"terragrunt-version", m.TerragruntVersion},
		{"vcs-workflow", m.VCSWorkflow},
		{"auto-merge-strategy", m.AutoMergeStrategy},
		{"slack-channel", m.SlackChannel},
		// Scheduled configure (#2538). Present whenever KNOWN, including
		// empty: the server membership-tests the key, and "" is a real value
		// on the cron -- it is how a schedule is removed. A truthiness guard
		// here would leave no way to say it.
		{"scheduled-configure-cron", m.ScheduledConfigureCron},
		{"scheduled-configure-timezone", m.ScheduledConfigureTimezone},
	} {
		if !f.val.IsNull() && !f.val.IsUnknown() {
			attrs[f.key] = f.val.ValueString()
		}
	}
	if !m.SecurityScanSkipRules.IsNull() && !m.SecurityScanSkipRules.IsUnknown() {
		rules := make([]string, 0, len(m.SecurityScanSkipRules.Elements()))
		for _, v := range m.SecurityScanSkipRules.Elements() {
			rules = append(rules, v.(types.String).ValueString())
		}
		attrs["security-scan-skip-rules"] = rules
	}
	// The ansible roots and run defaults (#1929). `config-directory`,
	// `default-playbook` and `default-limit` go in the map whenever they are
	// KNOWN -- including when empty -- because the server membership-tests
	// (`if "config-directory" in attrs`) rather than testing truthiness, and
	// "" is a real value on each: the configuration version's root, no
	// default playbook, the whole inventory. A truthiness guard here would
	// leave no way to say any of those three.
	for _, f := range []struct {
		key string
		val types.String
	}{
		{"config-directory", m.ConfigDirectory},
		{"default-playbook", m.DefaultPlaybook},
		{"default-limit", m.DefaultLimit},
	} {
		if !f.val.IsNull() && !f.val.IsUnknown() {
			attrs[f.key] = f.val.ValueString()
		}
	}
	// The list reaches the wire as a non-nil `[]string`, so an explicit empty
	// list arrives as `[]` and clears. Order is precedence for ansible, so it
	// may not be treated as a set anywhere along the path.
	for _, f := range []struct {
		key string
		val types.List
	}{
		{"inventory-paths", m.InventoryPaths},
		{"playbooks", m.Playbooks},
	} {
		if !f.val.IsNull() && !f.val.IsUnknown() {
			paths := make([]string, 0, len(f.val.Elements()))
			for _, v := range f.val.Elements() {
				paths = append(paths, v.(types.String).ValueString())
			}
			attrs[f.key] = paths
		}
	}
	if auds := audienceMapForAttrs(m.OIDCAudiences); auds != nil {
		attrs["oidc-audiences"] = auds
	}
	for _, f := range []struct {
		key string
		val types.Bool
	}{
		{"debug-mode", m.DebugMode},
		{"allow-fork-pr-plans", m.AllowForkPRPlans},
		// The ansible booleans (#1966). Membership-tested by the server too, so
		// an explicit `false` is honoured rather than read as "not supplied" --
		// which is the direction that matters for `plan-apply-enabled`, whose
		// default is TRUE.
		{"plan-apply-enabled", m.PlanApplyEnabled},
		{"configure-enabled", m.ConfigureEnabled},
		{"helm-enabled", m.HelmEnabled},
		{"auto-configure-enabled", m.AutoConfigureEnabled},
		{"configure-after-apply", m.ConfigureAfterApply},
		{"configure-all-hosts", m.ConfigureAllHosts},
		{"terragrunt-enabled", m.TerragruntEnabled},
		{"auto-merge", m.AutoMerge},
		{"drift-detection-enabled", m.DriftDetectionEnabled},
		{"scheduled-configure-enabled", m.ScheduledConfigureEnabled},
		// The Slack off switch (#2885). Membership-tested server-side like the
		// ansible booleans above, so an explicit `false` is honoured -- which is
		// the direction that matters here too, because the default is TRUE and
		// `false` is the whole point of the attribute.
		{"slack-enabled", m.SlackEnabled},
	} {
		if !f.val.IsNull() && !f.val.IsUnknown() {
			attrs[f.key] = f.val.ValueBool()
		}
	}
	// Slack triggers (#2865). NOT in the list loop above, which cannot express
	// this attribute: that loop omits the key when the value is null, and here
	// null is a MEANING -- "inherit slack.default_triggers" -- rather than
	// "leave alone". The server membership-tests the key, so an explicit nil
	// arrives as JSON null and clears the column; omitting it would leave a
	// stored list in place while the Optional-only plan said null, which fails
	// the apply with "Provider produced inconsistent result after apply".
	// Unknown is the only state that omits the key.
	if !m.SlackTriggers.IsUnknown() {
		if m.SlackTriggers.IsNull() {
			// Explicitly nil, which marshals to JSON null.
			attrs["slack-triggers"] = nil
		} else {
			triggers := make([]string, 0, len(m.SlackTriggers.Elements()))
			for _, v := range m.SlackTriggers.Elements() {
				triggers = append(triggers, v.(types.String).ValueString())
			}
			// Non-nil even when empty, so `[]` arrives as `[]` -- an explicit
			// "post nothing" rather than the null that means "inherit".
			attrs["slack-triggers"] = triggers
		}
	}
	for _, f := range []struct {
		key string
		val types.Int64
	}{
		{"drift-detection-interval-seconds", m.DriftDetectionIntervalSeconds},
		{"plan-expiry-seconds", m.PlanExpirySeconds},
	} {
		if !f.val.IsNull() && !f.val.IsUnknown() {
			attrs[f.key] = f.val.ValueInt64()
		}
	}
	if !m.DriftIgnoreRules.IsNull() && !m.DriftIgnoreRules.IsUnknown() {
		rules := make([]string, 0, len(m.DriftIgnoreRules.Elements()))
		for _, v := range m.DriftIgnoreRules.Elements() {
			rules = append(rules, v.(types.String).ValueString())
		}
		attrs["drift-ignore-rules"] = rules
	}

	// Optional templating fields (#318): omit entirely when unset so a
	// rule without them is left unchanged on the server.
	if !m.VarFiles.IsNull() && !m.VarFiles.IsUnknown() {
		varFiles := make([]string, 0, len(m.VarFiles.Elements()))
		for _, v := range m.VarFiles.Elements() {
			varFiles = append(varFiles, v.(types.String).ValueString())
		}
		attrs["var-files"] = varFiles
	}

	if !m.ExecutionHookTemplates.IsNull() && !m.ExecutionHookTemplates.IsUnknown() {
		hooks := make([]string, 0, len(m.ExecutionHookTemplates.Elements()))
		for _, v := range m.ExecutionHookTemplates.Elements() {
			hooks = append(hooks, v.(types.String).ValueString())
		}
		attrs["execution-hook-templates"] = hooks
	}

	// Always sent, empty included -- see the note on `ansible-collections`.
	tasks := make([]map[string]any, 0, len(m.RunTaskTemplates))
	for _, t := range m.RunTaskTemplates {
		task := map[string]any{
			"name":  t.Name.ValueString(),
			"url":   t.URL.ValueString(),
			"stage": t.Stage.ValueString(),
		}
		// Server validators read the hyphenated input keys.
		if !t.HMACKey.IsNull() && !t.HMACKey.IsUnknown() {
			task["hmac-key"] = t.HMACKey.ValueString()
		}
		if !t.EnforcementLevel.IsNull() && !t.EnforcementLevel.IsUnknown() && t.EnforcementLevel.ValueString() != "" {
			task["enforcement-level"] = t.EnforcementLevel.ValueString()
		}
		if !t.Enabled.IsNull() && !t.Enabled.IsUnknown() {
			task["enabled"] = t.Enabled.ValueBool()
		}
		tasks = append(tasks, task)
	}
	attrs["run-task-templates"] = tasks

	if !m.NotificationTemplates.IsNull() && !m.NotificationTemplates.IsUnknown() {
		notifs := make([]map[string]any, 0, len(m.NotificationTemplates.Elements()))
		for _, e := range m.NotificationTemplates.Elements() {
			obj := e.(types.Object)
			a := obj.Attributes()
			notif := map[string]any{
				"name":             objStr(a, "name"),
				"destination-type": objStr(a, "destination_type"),
			}
			if s, ok := a["url"].(types.String); ok && !s.IsNull() && !s.IsUnknown() {
				notif["url"] = s.ValueString()
			}
			if s, ok := a["token"].(types.String); ok && !s.IsNull() && !s.IsUnknown() {
				notif["token"] = s.ValueString()
			}
			if l, ok := a["triggers"].(types.List); ok && !l.IsNull() && !l.IsUnknown() {
				notif["triggers"] = objStrList(l)
			}
			if l, ok := a["email_addresses"].(types.List); ok && !l.IsNull() && !l.IsUnknown() {
				notif["email-addresses"] = objStrList(l)
			}
			if b, ok := a["enabled"].(types.Bool); ok && !b.IsNull() && !b.IsUnknown() {
				notif["enabled"] = b.ValueBool()
			}
			notifs = append(notifs, notif)
		}
		attrs["notification-templates"] = notifs
	}

	return attrs
}

// objStr reads a required string field out of a nested object's attribute
// map, returning "" if absent/null.
func objStr(a map[string]attr.Value, key string) string {
	if s, ok := a[key].(types.String); ok && !s.IsNull() && !s.IsUnknown() {
		return s.ValueString()
	}
	return ""
}

// objStrList flattens a types.List of strings into a []string.
func objStrList(l types.List) []string {
	out := make([]string, 0, len(l.Elements()))
	for _, v := range l.Elements() {
		out = append(out, v.(types.String).ValueString())
	}
	return out
}

// readAutodiscoveryRuleIntoModel maps a JSON:API resource into the
// Terraform model.
func readAutodiscoveryRuleIntoModel(ctx context.Context, res *terrapod.Resource, m *autodiscoveryRuleModel) diag.Diagnostics {
	var diags diag.Diagnostics

	m.ID = types.StringValue(res.ID)

	m.Name = types.StringValue(terrapod.GetStringAttr(res, "name"))
	m.NameTemplate = types.StringValue(terrapod.GetStringAttr(res, "name-template"))
	// Both id attributes keep the form the configuration wrote. This endpoint
	// serialises them bare while a data source's `.id` -- the obvious thing to
	// interpolate here -- is prefixed, so storing the server's answer verbatim
	// failed every apply with "inconsistent result after apply" (#1748).
	m.VCSConnectionID = ids.Keep(
		m.VCSConnectionID, terrapod.GetStringAttr(res, "vcs-connection-id"), "vcs-")
	m.RepoURL = types.StringValue(terrapod.GetStringAttr(res, "repo-url"))
	m.Branch = types.StringValue(terrapod.GetStringAttr(res, "branch"))
	m.Pattern = types.StringValue(terrapod.GetStringAttr(res, "pattern"))

	patterns := terrapod.GetListAttr(res, "ignore-patterns")
	if patterns == nil {
		patterns = []string{}
	}
	v, d := types.ListValueFrom(ctx, types.StringType, patterns)
	diags.Append(d...)
	m.IgnorePatterns = v

	m.Enabled = types.BoolValue(terrapod.GetBoolAttr(res, "enabled"))
	m.ExecutionMode = types.StringValue(terrapod.GetStringAttr(res, "execution-mode"))
	m.ExecutionBackend = types.StringValue(terrapod.GetStringAttr(res, "execution-backend"))
	m.AgentPoolID = ids.Keep(m.AgentPoolID, terrapod.GetStringAttr(res, "agent-pool-id"), "apool-")
	// One version, both names — read whichever the server sent, and fill both
	// so a config using either name reads back consistent (#1559).
	engineVersion := terrapod.GetStringAttr(res, "engine-version")
	if engineVersion == "" {
		engineVersion = terrapod.GetStringAttr(res, "terraform-version")
	}
	m.EngineVersion = types.StringValue(engineVersion)
	m.TerraformVersion = types.StringValue(engineVersion)
	// Optional-only (#2010): empty means a created workspace pins no version
	// and inherits the deployment default, so an unset rule stays null and
	// produces no spurious diff.
	if v := terrapod.GetStringAttr(res, "ansible-version"); v != "" {
		m.AnsibleVersion = types.StringValue(v)
	} else {
		m.AnsibleVersion = types.StringNull()
	}
	// Optional-only for the same reason, and because the server refuses "":
	// an unset rule stays null and produces no spurious diff.
	if v := terrapod.GetStringAttr(res, "storage-location"); v != "" {
		m.StorageLocation = types.StringValue(v)
	} else {
		m.StorageLocation = types.StringNull()
	}
	// Still null for an unset label, so a rule that templates none produces no
	// diff -- but now by consulting what the configuration asked for rather than
	// only what the server answered, so an EXPLICIT "" round-trips as "" instead
	// of failing the apply with "Provider produced inconsistent result after
	// apply" (#2310).
	//
	// NOT Optional+Computed, which is how the rest of that class was fixed: the
	// schema above records a deliberate decision against Computed here, because
	// the server returns "" when no label is templated and has no value to
	// supply. This shape honours that decision and still fixes the round trip --
	// the trade `terrapod_policy_set` already makes with its own `optionalString`.
	m.AnsibleExecutionEnvironment = optionalStringKeepingExplicitEmpty(
		m.AnsibleExecutionEnvironment,
		terrapod.GetStringAttr(res, "ansible-execution-environment"))
	m.AnsibleCollections = nil
	for _, c := range parseRawObjectList(res, "ansible-collections") {
		m.AnsibleCollections = append(m.AnsibleCollections, ruleCollectionModel{
			Name:    rawStr(c, "name"),
			Version: rawStr(c, "version"),
		})
	}
	m.Parallelism = types.Int64Value(terrapod.GetIntAttr(res, "parallelism"))
	if v := terrapod.GetIntAttr(res, "configure-parallelism"); v != 0 {
		m.ConfigureParallelism = types.Int64Value(v)
	} else {
		m.ConfigureParallelism = types.Int64Null()
	}
	m.ResourceCPU = types.StringValue(terrapod.GetStringAttr(res, "resource-cpu"))
	m.EEResourceCPU = types.StringValue(terrapod.GetStringAttr(res, "ee-resource-cpu"))
	m.EEResourceMemory = types.StringValue(terrapod.GetStringAttr(res, "ee-resource-memory"))
	m.ResourceMemory = types.StringValue(terrapod.GetStringAttr(res, "resource-memory"))
	m.AutoApplyMode = types.StringValue(terrapod.GetStringAttr(res, "auto-apply-mode"))
	// The host-key policy (#2592). Falls back to the server's own default rather
	// than projecting "": the column is NOT NULL with a default of "strict", so an
	// empty read means a server that predates the attribute -- and reading that as
	// "" would make an Optional+Computed attribute null against a configured value
	// and fail the apply. Falling back to the STRICTEST value is also the safe
	// direction: it never reports a rule as templating less verification than it does.
	policy := terrapod.GetStringAttr(res, "ssh-host-key-policy")
	if policy == "" {
		policy = "strict"
	}
	m.SSHHostKeyPolicy = types.StringValue(policy)

	labels := terrapod.GetMapAttr(res, "labels")
	if labels == nil {
		labels = map[string]string{}
	}
	mv, dl := types.MapValueFrom(ctx, types.StringType, labels)
	diags.Append(dl...)
	m.Labels = mv

	m.OwnerEmail = types.StringValue(terrapod.GetStringAttr(res, "owner-email"))

	// Optional (#314). Tolerate missing/empty: an absent attribute leaves
	// the model field null so a rule that never set it produces no
	// spurious diff.
	if v := terrapod.GetStringAttr(res, "on-directory-delete"); v != "" {
		m.OnDirectoryDelete = types.StringValue(v)
	} else {
		m.OnDirectoryDelete = types.StringNull()
	}

	// Templated scan / AI-summary settings (#1763). These are
	// Optional+Computed (the #684 pattern, matching `terrapod_workspace`'s
	// own scan attributes), so the server's column default is legitimately
	// stored for a rule that never set one and produces no perpetual diff.
	// The skip-rule list stays null when empty -- a Computed empty list and
	// a null one are different values to Terraform.
	m.SecurityScanEnforcement = types.StringValue(
		terrapod.GetStringAttr(res, "security-scan-enforcement"),
	)
	m.SecurityScanEngine = types.StringValue(terrapod.GetStringAttr(res, "security-scan-engine"))
	m.SecurityScanSeverityThreshold = types.StringValue(
		terrapod.GetStringAttr(res, "security-scan-severity-threshold"),
	)
	m.AISummaryMode = types.StringValue(terrapod.GetStringAttr(res, "ai-summary-mode"))
	m.AIPolicyMode = types.StringValue(terrapod.GetStringAttr(res, "ai-policy-mode"))
	m.AISummaryContext = types.StringValue(terrapod.GetStringAttr(res, "ai-summary-context"))
	m.TerragruntVersion = types.StringValue(terrapod.GetStringAttr(res, "terragrunt-version"))
	m.VCSWorkflow = types.StringValue(terrapod.GetStringAttr(res, "vcs-workflow"))
	m.AutoMergeStrategy = types.StringValue(terrapod.GetStringAttr(res, "auto-merge-strategy"))
	m.SlackChannel = types.StringValue(terrapod.GetStringAttr(res, "slack-channel"))
	// Slack triggers (#2865), keyed on NIL rather than len() -- unlike
	// `drift-ignore-rules` and `security-scan-skip-rules` below, whose columns
	// are NOT NULL so null and `[]` are the same answer. This column is
	// nullable and the two are different: null inherits
	// `slack.default_triggers`, `[]` templates "post nothing". A len() test
	// would read a rule that had deliberately silenced its workspaces as one
	// that never named any events, and plan a diff back to it on every run.
	if triggers := terrapod.GetListAttr(res, "slack-triggers"); triggers != nil {
		v, d := types.ListValueFrom(ctx, types.StringType, triggers)
		diags.Append(d...)
		m.SlackTriggers = v
	} else {
		m.SlackTriggers = types.ListNull(types.StringType)
	}
	m.SlackEnabled = types.BoolValue(terrapod.GetBoolAttr(res, "slack-enabled"))
	// Scheduled configure (#2538). Unconditional projections: the server
	// answers with a concrete value for all three on every read, and the
	// two strings are stored verbatim, so reading them back cannot
	// disagree with a configured value.
	m.ScheduledConfigureEnabled = types.BoolValue(
		terrapod.GetBoolAttr(res, "scheduled-configure-enabled"),
	)
	m.ScheduledConfigureCron = types.StringValue(
		terrapod.GetStringAttr(res, "scheduled-configure-cron"),
	)
	m.ScheduledConfigureTimezone = types.StringValue(
		terrapod.GetStringAttr(res, "scheduled-configure-timezone"),
	)
	m.DebugMode = types.BoolValue(terrapod.GetBoolAttr(res, "debug-mode"))
	m.AllowForkPRPlans = types.BoolValue(terrapod.GetBoolAttr(res, "allow-fork-pr-plans"))
	m.TerragruntEnabled = types.BoolValue(terrapod.GetBoolAttr(res, "terragrunt-enabled"))
	m.AutoMerge = types.BoolValue(terrapod.GetBoolAttr(res, "auto-merge"))
	m.DriftDetectionEnabled = types.BoolValue(terrapod.GetBoolAttr(res, "drift-detection-enabled"))
	m.DriftDetectionIntervalSeconds = types.Int64Value(
		terrapod.GetIntAttr(res, "drift-detection-interval-seconds"),
	)
	if v := terrapod.GetIntAttr(res, "plan-expiry-seconds"); v > 0 {
		m.PlanExpirySeconds = types.Int64Value(v)
	} else {
		m.PlanExpirySeconds = types.Int64Null()
	}
	if rules := terrapod.GetListAttr(res, "drift-ignore-rules"); len(rules) > 0 {
		v, d := types.ListValueFrom(ctx, types.StringType, rules)
		diags.Append(d...)
		m.DriftIgnoreRules = v
	} else {
		m.DriftIgnoreRules = types.ListNull(types.StringType)
	}
	if rules := terrapod.GetListAttr(res, "security-scan-skip-rules"); len(rules) > 0 {
		v, d := types.ListValueFrom(ctx, types.StringType, rules)
		diags.Append(d...)
		m.SecurityScanSkipRules = v
	} else {
		m.SecurityScanSkipRules = types.ListNull(types.StringType)
	}
	// Which operations a materialised workspace has (#1966), read side. Each
	// falls back to its own server-side default when the attribute is ABSENT,
	// rather than to Go's zero value: a server predating #1966 sends neither,
	// and reading absent as `false` would be wrong in the dangerous direction
	// for `plan-apply-enabled` -- it would report a rule as materialising
	// workspaces that can never run, and then plan a change to "fix" it.
	m.PlanApplyEnabled = types.BoolValue(true)
	if v := terrapod.GetBoolPtrAttr(res, "plan-apply-enabled"); v != nil {
		m.PlanApplyEnabled = types.BoolValue(*v)
	}
	m.HelmEnabled = types.BoolValue(false)
	if v := terrapod.GetBoolPtrAttr(res, "helm-enabled"); v != nil {
		m.HelmEnabled = types.BoolValue(*v)
	}
	m.ConfigureEnabled = types.BoolValue(false)
	if v := terrapod.GetBoolPtrAttr(res, "configure-enabled"); v != nil {
		m.ConfigureEnabled = types.BoolValue(*v)
	}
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
	// The ansible roots and run defaults (#1929), read side. The three
	// strings are non-nullable columns whose empty value is meaningful, so
	// these are unconditional projections -- no empty-means-null treatment,
	// which for `config-directory` would report every workspace rooted at its
	// configuration version's root as having no path and fail the apply that
	// set it.
	m.ConfigDirectory = types.StringValue(terrapod.GetStringAttr(res, "config-directory"))
	m.DefaultPlaybook = types.StringValue(terrapod.GetStringAttr(res, "default-playbook"))
	m.DefaultLimit = types.StringValue(terrapod.GetStringAttr(res, "default-limit"))
	// The list keeps a PRIOR NULL when the server holds nothing, so a rule
	// that never declared the attribute does not plan a diff against `[]`.
	// Collapsing an empty server answer to null unconditionally -- which is
	// what the two Optional-only lists above do -- would instead fail the
	// apply of a rule that writes `inventory_paths = []` explicitly, because
	// the plan would be `[]` and the result null.
	for _, f := range []struct {
		key  string
		into *types.List
	}{
		{"inventory-paths", &m.InventoryPaths},
		{"playbooks", &m.Playbooks},
	} {
		paths := terrapod.GetListAttr(res, f.key)
		if len(paths) == 0 && f.into.IsNull() {
			continue
		}
		if paths == nil {
			// GetListAttr returns a NIL slice for an absent attribute and a
			// non-nil empty one for `[]`, and ListValueFrom turns a nil slice
			// into a NULL list rather than an empty one. Without this the
			// prior-`[]`-and-absent case -- a rule that wrote
			// `inventory_paths = []` read back from a server predating #1929
			// -- would read as null against a plan of `[]` and fail the apply.
			paths = []string{}
		}
		v, d := types.ListValueFrom(ctx, types.StringType, paths)
		diags.Append(d...)
		*f.into = v
	}
	// A FULL read, unlike the workspace resource's selective one (#1901). A rule
	// is a template, not a workspace: the server stores and returns the rule's
	// own map with nothing merged into it, so every key that comes back is one
	// this configuration wrote. The deployment catalogue is merged per workspace
	// at mint time, which is downstream of here.
	//
	// An EMPTY answer must not collapse to null, because the practitioner can
	// write `oidc_audiences = {}` — the workspace resource's own description
	// tells them to, to clear an inherited entry. Planning `{}` and applying
	// null is "Provider produced inconsistent result after apply", which no
	// re-run fixes. So an empty answer preserves whatever the model already
	// holds: null on a refresh or an import where the practitioner wrote
	// nothing, and the empty map on an apply where they wrote one.
	if auds := terrapod.GetAudienceMapAttr(res, "oidc-audiences"); len(auds) > 0 {
		v, d := types.MapValueFrom(ctx, audienceElemType, auds)
		diags.Append(d...)
		m.OIDCAudiences = v
	} else if m.OIDCAudiences.IsNull() || m.OIDCAudiences.IsUnknown() {
		m.OIDCAudiences = types.MapNull(audienceElemType)
	} else {
		v, d := types.MapValueFrom(ctx, audienceElemType, map[string][]string{})
		diags.Append(d...)
		m.OIDCAudiences = v
	}

	// Optional templating fields (#318). Tolerate missing/empty: an
	// absent attribute leaves the model field null so a rule that never
	// set them produces no spurious diff.
	if varFiles := terrapod.GetListAttr(res, "var-files"); len(varFiles) > 0 {
		v, d := types.ListValueFrom(ctx, types.StringType, varFiles)
		diags.Append(d...)
		m.VarFiles = v
	} else {
		m.VarFiles = types.ListNull(types.StringType)
	}

	if hooks := terrapod.GetListAttr(res, "execution-hook-templates"); len(hooks) > 0 {
		v, d := types.ListValueFrom(ctx, types.StringType, hooks)
		diags.Append(d...)
		m.ExecutionHookTemplates = v
	} else {
		m.ExecutionHookTemplates = types.ListNull(types.StringType)
	}

	m.RunTaskTemplates = nil
	for _, t := range parseRawObjectList(res, "run-task-templates") {
		m.RunTaskTemplates = append(m.RunTaskTemplates, runTaskTemplateModel{
			Name:             rawStr(t, "name"),
			URL:              rawStr(t, "url"),
			HMACKey:          rawStr(t, "hmac_key", "hmac-key"),
			Stage:            rawStr(t, "stage"),
			EnforcementLevel: rawStr(t, "enforcement_level", "enforcement-level"),
			Enabled:          rawBool(t, "enabled"),
		})
	}

	ntObjType := types.ObjectType{AttrTypes: notificationTemplateAttrTypes}
	if rawNotifs := parseRawObjectList(res, "notification-templates"); len(rawNotifs) > 0 {
		elems := make([]attr.Value, 0, len(rawNotifs))
		for _, n := range rawNotifs {
			trig, dt := rawStrList(ctx, n, "triggers")
			diags.Append(dt...)
			emails, de := rawStrList(ctx, n, "email_addresses", "email-addresses")
			diags.Append(de...)
			ov, d := types.ObjectValue(notificationTemplateAttrTypes, map[string]attr.Value{
				"name":             rawStr(n, "name"),
				"destination_type": rawStr(n, "destination_type", "destination-type"),
				"url":              rawStr(n, "url"),
				"token":            rawStr(n, "token"),
				"triggers":         trig,
				"email_addresses":  emails,
				"enabled":          rawBool(n, "enabled"),
			})
			diags.Append(d...)
			elems = append(elems, ov)
		}
		lv, d := types.ListValue(ntObjType, elems)
		diags.Append(d...)
		m.NotificationTemplates = lv
	} else {
		m.NotificationTemplates = types.ListNull(ntObjType)
	}

	m.CreatedAt = types.StringValue(terrapod.GetStringAttr(res, "created-at"))
	m.UpdatedAt = types.StringValue(terrapod.GetStringAttr(res, "updated-at"))

	return diags
}

// parseRawObjectList decodes a JSON:API attribute that is a list of
// objects into a slice of generic maps. Returns nil on missing/empty/
// non-list so callers can null the model field.
func parseRawObjectList(res *terrapod.Resource, key string) []map[string]any {
	raw, ok := res.Attributes[key]
	if !ok || len(raw) == 0 || string(raw) == "null" {
		return nil
	}
	var out []map[string]any
	if err := json.Unmarshal(raw, &out); err != nil {
		return nil
	}
	return out
}

// rawStr reads the first present string key from a decoded object,
// returning a null types.String if none of the keys are present or the
// value is not a string.
func rawStr(m map[string]any, keys ...string) types.String {
	for _, k := range keys {
		if v, ok := m[k]; ok && v != nil {
			if s, ok := v.(string); ok {
				return types.StringValue(s)
			}
		}
	}
	return types.StringNull()
}

// optionalStringKeepingExplicitEmpty returns null only when the server is empty
// AND the configuration did not ask for a value, so an omitted attribute stays
// null (no spurious diff) while an explicit "" round-trips as "".
//
// `configured` is the model's own current value, which holds the PLANNED value
// during create/update and prior state during a refresh -- correct in both, and
// the same call shape `terrapod_policy_set` uses.
//
// This exists instead of Optional+Computed because the schema records a
// deliberate decision against Computed for the one attribute that uses it.
func optionalStringKeepingExplicitEmpty(configured types.String, server string) types.String {
	if server == "" && (configured.IsNull() || configured.IsUnknown()) {
		return types.StringNull()
	}
	return types.StringValue(server)
}

// rawBool reads a bool key from a decoded object, returning a null
// types.Bool if absent or not a bool.
func rawBool(m map[string]any, key string) types.Bool {
	if v, ok := m[key]; ok && v != nil {
		if b, ok := v.(bool); ok {
			return types.BoolValue(b)
		}
	}
	return types.BoolNull()
}

// rawStrList reads the first present list-of-strings key from a decoded
// object into a types.List. Absent/empty yields a null list.
func rawStrList(ctx context.Context, m map[string]any, keys ...string) (types.List, diag.Diagnostics) {
	for _, k := range keys {
		v, ok := m[k]
		if !ok || v == nil {
			continue
		}
		arr, ok := v.([]any)
		if !ok || len(arr) == 0 {
			continue
		}
		strs := make([]string, 0, len(arr))
		for _, e := range arr {
			if s, ok := e.(string); ok {
				strs = append(strs, s)
			}
		}
		return types.ListValueFrom(ctx, types.StringType, strs)
	}
	return types.ListNull(types.StringType), nil
}
