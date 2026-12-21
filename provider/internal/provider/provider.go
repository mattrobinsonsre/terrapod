package provider

import (
	"context"
	"errors"
	"os"

	"github.com/hashicorp/terraform-plugin-framework/datasource"
	"github.com/hashicorp/terraform-plugin-framework/provider"
	"github.com/hashicorp/terraform-plugin-framework/provider/schema"
	"github.com/hashicorp/terraform-plugin-framework/resource"
	"github.com/hashicorp/terraform-plugin-framework/types"

	terrapod "github.com/mattrobinsonsre/terrapod/go-terrapod"
	"github.com/mattrobinsonsre/terrapod/provider/internal/client"
	agentPoolDS "github.com/mattrobinsonsre/terrapod/provider/internal/datasources/agent_pool"
	ansibleEEDS "github.com/mattrobinsonsre/terrapod/provider/internal/datasources/ansible_execution_environments"
	architectureCritiqueDS "github.com/mattrobinsonsre/terrapod/provider/internal/datasources/architecture_critique"
	catalogInstancesDS "github.com/mattrobinsonsre/terrapod/provider/internal/datasources/catalog_instances"
	catalogItemInterfaceDS "github.com/mattrobinsonsre/terrapod/provider/internal/datasources/catalog_item_interface"
	inventoryResolvedDS "github.com/mattrobinsonsre/terrapod/provider/internal/datasources/inventory_resolved"
	moduleRuleRepositoriesDS "github.com/mattrobinsonsre/terrapod/provider/internal/datasources/module_autodiscovery_rule_repositories"
	oidcAudienceDefaultsDS "github.com/mattrobinsonsre/terrapod/provider/internal/datasources/oidc_audience_defaults"
	oidcIssuerDS "github.com/mattrobinsonsre/terrapod/provider/internal/datasources/oidc_issuer"
	oidcIssuersDS "github.com/mattrobinsonsre/terrapod/provider/internal/datasources/oidc_issuers"
	roleDS "github.com/mattrobinsonsre/terrapod/provider/internal/datasources/role"
	sshHostKeysDS "github.com/mattrobinsonsre/terrapod/provider/internal/datasources/ssh_host_keys"
	storageLocationsDS "github.com/mattrobinsonsre/terrapod/provider/internal/datasources/storage_locations"
	userDS "github.com/mattrobinsonsre/terrapod/provider/internal/datasources/user"
	vcsConnectionDS "github.com/mattrobinsonsre/terrapod/provider/internal/datasources/vcs_connection"
	workspaceDS "github.com/mattrobinsonsre/terrapod/provider/internal/datasources/workspace"
	workspaceCostDS "github.com/mattrobinsonsre/terrapod/provider/internal/datasources/workspace_cost"
	workspacesDS "github.com/mattrobinsonsre/terrapod/provider/internal/datasources/workspaces"
	agentPoolRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/agent_pool"
	agentPoolTokenRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/agent_pool_token"
	autodiscoveryRuleRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/autodiscovery_rule"
	catalogInstanceRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/catalog_instance"
	catalogItemRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/catalog_item"
	executionHookRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/execution_hook"
	executionHookWsRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/execution_hook_workspace"
	gpgKeyRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/gpg_key"
	inventoryGlobalVarRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/inventory_global_var"
	inventoryGroupRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/inventory_group"
	inventoryGroupChildRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/inventory_group_child"
	inventoryGroupVarRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/inventory_group_var"
	inventoryHostRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/inventory_host"
	inventoryHostGroupRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/inventory_host_group"
	inventoryHostKeysRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/inventory_host_keys"
	inventoryHostVarRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/inventory_host_var"
	moduleAutodiscoveryRuleRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/module_autodiscovery_rule"
	moduleWorkspaceLinkRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/module_workspace_link"
	notificationConfigRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/notification_configuration"
	oidcGrantRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/oidc_grant"
	policyRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/policy"
	policySetRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/policy_set"
	providerTemplateRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/provider_template"
	registryModuleRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/registry_module"
	registryProviderRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/registry_provider"
	remoteStateConsumerRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/remote_state_consumer"
	roleRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/role"
	roleAssignmentRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/role_assignment"
	runTaskRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/run_task"
	runTriggerRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/run_trigger"
	userRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/user"
	variableRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/variable"
	variableSetRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/variable_set"
	variableSetVarRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/variable_set_variable"
	variableSetWsRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/variable_set_workspace"
	vcsConnectionRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/vcs_connection"
	workspaceRes "github.com/mattrobinsonsre/terrapod/provider/internal/resources/workspace"
)

var _ provider.Provider = &terrapodProvider{}

type terrapodProvider struct {
	version string
}

type terrapodProviderModel struct {
	Hostname      types.String `tfsdk:"hostname"`
	Token         types.String `tfsdk:"token"`
	SkipTLSVerify types.Bool   `tfsdk:"skip_tls_verify"`
	Workspace     types.String `tfsdk:"workspace"`
	OIDCGrant     types.String `tfsdk:"oidc_grant"`
	OIDCToken     types.String `tfsdk:"oidc_token"`
	OIDCTokenFile types.String `tfsdk:"oidc_token_file"`
	OIDCDuration  types.Int64  `tfsdk:"oidc_duration"`
}

// New returns a new provider.Provider.
//
// Hands our build-time version to the SDK so the compatibility check in
// Configure has something to compare against. Without this it can never fire:
// VersionCheck returns nil immediately when SDKVersion is "dev", SDKVersion
// defaults to "dev", and the provider's GoReleaser stamps main.version — not
// the SDK's variable. terrapod-mcp already does the same assignment; this
// brings the provider in line (#1287).
//
// A source build passes "dev", which the SDK treats as "cannot compare" and
// skips, so local provider development is unaffected.
func New(version string) func() provider.Provider {
	terrapod.SDKVersion = version
	return func() provider.Provider {
		return &terrapodProvider{version: version}
	}
}

func (p *terrapodProvider) Metadata(_ context.Context, _ provider.MetadataRequest, resp *provider.MetadataResponse) {
	resp.TypeName = "terrapod"
	resp.Version = p.version
}

func (p *terrapodProvider) Schema(_ context.Context, _ provider.SchemaRequest, resp *provider.SchemaResponse) {
	resp.Schema = schema.Schema{
		Description: "Manage Terrapod resources (workspaces, variables, roles, etc.).",
		Attributes: map[string]schema.Attribute{
			"hostname": schema.StringAttribute{
				Description: "The hostname of the Terrapod instance (e.g. terrapod.example.com). Can also be set via TERRAPOD_HOSTNAME.",
				Optional:    true,
			},
			"token": schema.StringAttribute{
				Description: "API token for authentication. Can also be set via TERRAPOD_TOKEN.",
				Optional:    true,
				Sensitive:   true,
			},
			"skip_tls_verify": schema.BoolAttribute{
				Description: "Skip TLS certificate verification. Can also be set via TERRAPOD_SKIP_TLS_VERIFY.",
				Optional:    true,
			},
			"workspace": schema.StringAttribute{
				Description: "The workspace a resource uses when its own `workspace_id` is not set " +
					"(e.g. \"ws-abc123\"). Can also be set via TERRAPOD_WORKSPACE, which a Terrapod run " +
					"exports from its own workspace in both the plan and the apply phase — so inside a run " +
					"`provider \"terrapod\" {}` needs nothing and inventory resources need no workspace id. " +
					"Supply it yourself for a local apply, where there is no run to export it.",
				Optional: true,
			},
			"oidc_grant": schema.StringAttribute{
				Optional: true,
				Description: "Authenticate by ASSUMING THIS GRANT with an OIDC token the surrounding " +
					"platform already mints for the job, instead of putting a long-lived Terrapod token " +
					"in a CI secret. The grant's name — as `role_arn` is to AWS's " +
					"assume_role_with_web_identity. Naming it SELECTS among the grants the presented " +
					"token already satisfies; it can never widen what that token reaches. Can also be " +
					"set via TERRAPOD_OIDC_GRANT. Mutually exclusive with `token`.",
			},
			"oidc_token": schema.StringAttribute{
				Optional:  true,
				Sensitive: true,
				Description: "The OIDC token to present. Prefer `oidc_token_file` where the platform " +
					"writes one, so the value never passes through Terraform configuration or state. " +
					"Can also be set via TERRAPOD_OIDC_TOKEN. Exactly one of `oidc_token` or " +
					"`oidc_token_file` is required when `oidc_grant` is set.",
			},
			"oidc_token_file": schema.StringAttribute{
				Optional: true,
				Description: "Path to a file holding the OIDC token, read at configure time — the form " +
					"most CI platforms provide. Can also be set via TERRAPOD_OIDC_TOKEN_FILE. Exactly " +
					"one of `oidc_token` or `oidc_token_file` is required when `oidc_grant` is set.",
			},
			"oidc_duration": schema.Int64Attribute{
				Optional: true,
				Description: "How long the exchanged token should last, in SECONDS. Omitting it takes " +
					"the grant's own default. A value above the grant's maximum is CLAMPED rather than " +
					"refused, deliberately — the exchange answers every refusal with one " +
					"indistinguishable message, so refusing here would disclose the ceiling to an " +
					"unauthenticated caller. Read the token's expiry rather than assuming.",
			},
		},
	}
}

func (p *terrapodProvider) Configure(ctx context.Context, req provider.ConfigureRequest, resp *provider.ConfigureResponse) {
	var config terrapodProviderModel
	resp.Diagnostics.Append(req.Config.Get(ctx, &config)...)
	if resp.Diagnostics.HasError() {
		return
	}

	hostname := os.Getenv("TERRAPOD_HOSTNAME")
	if !config.Hostname.IsNull() {
		hostname = config.Hostname.ValueString()
	}
	if hostname == "" {
		resp.Diagnostics.AddError("Missing hostname", "Set the hostname attribute or TERRAPOD_HOSTNAME environment variable.")
		return
	}

	skipTLSForExchange := os.Getenv("TERRAPOD_SKIP_TLS_VERIFY") == "true" || os.Getenv("TERRAPOD_SKIP_TLS_VERIFY") == "1"
	if !config.SkipTLSVerify.IsNull() {
		skipTLSForExchange = config.SkipTLSVerify.ValueBool()
	}

	// Both halves are EXPLICIT configuration, and one of them would silently do
	// nothing. Refusing is the point: a practitioner who writes both has made a
	// decision that cannot be honoured, and picking one for them is how the other
	// comes to look like it is working.
	//
	// The env var is deliberately NOT part of this: `TERRAPOD_TOKEN` is exported
	// by every Terrapod run, so treating its presence as a conflict would refuse
	// a perfectly ordinary `oidc_grant` block written inside one.
	if oidcGrantRequested(&config) && !config.Token.IsNull() {
		resp.Diagnostics.AddError(
			"Both `token` and `oidc_grant` are set",
			"These are two ways to obtain the same credential and only one can be used, so "+
				"whichever was ignored would look as though it were working.\n\n"+
				"Remove `token` to authenticate by assuming a grant, or remove `oidc_grant` "+
				"to use the token directly.",
		)
		return
	}

	token := os.Getenv("TERRAPOD_TOKEN")
	if !config.Token.IsNull() {
		token = config.Token.ValueString()
	}
	if oidcGrantRequested(&config) {
		// An explicit attribute beats the ambient env var, which is the same
		// precedence every attribute above follows: configuration is a decision,
		// an environment variable is a default.
		exchanged, diags := exchangeForToken(ctx, hostname, skipTLSForExchange, &config)
		resp.Diagnostics.Append(diags...)
		if resp.Diagnostics.HasError() {
			return
		}
		token = exchanged
	}
	if token == "" {
		resp.Diagnostics.AddError("Missing token", "Set the token attribute, the TERRAPOD_TOKEN environment variable, or an oidc_grant block.")
		return
	}

	skipTLS := os.Getenv("TERRAPOD_SKIP_TLS_VERIFY") == "true" || os.Getenv("TERRAPOD_SKIP_TLS_VERIFY") == "1"
	if !config.SkipTLSVerify.IsNull() {
		skipTLS = config.SkipTLSVerify.ValueBool()
	}

	// No all-or-nothing rule here, unlike the hostname/token pair the runner
	// exports. That rule exists because the token is a credential and the
	// hostname decides where it is sent, so supplying one while deferring the
	// other redirects the run's real token. A workspace id is neither: it is a
	// request parameter the server authorises independently, and the inventory
	// routes refuse a runner token on any workspace but its own run's — so a
	// wrong value answers 403 rather than writing somewhere it should not.
	// It is therefore plainly overridable (#2036).
	workspace := os.Getenv("TERRAPOD_WORKSPACE")
	if !config.Workspace.IsNull() {
		workspace = config.Workspace.ValueString()
	}

	c := client.NewClient(hostname, token, skipTLS, workspace)

	// Compatibility check (#550): warn — never block — if this provider build
	// is incompatible with the target Terrapod API version (different major, or
	// an API older than the provider was built against). A warning keeps a
	// version-skew from silently causing confusing downstream errors, without
	// failing the plan on a probe that might itself be misconfigured.
	if tc, err := terrapod.NewClient(terrapod.Options{
		BaseURL: c.BaseURL, Token: c.Token, SkipTLSVerify: c.SkipTLSVerify,
	}); err == nil {
		if verr := tc.VersionCheck(ctx); verr != nil && errors.Is(verr, terrapod.ErrVersionMismatch) {
			resp.Diagnostics.AddWarning("Terrapod provider/API version mismatch", verr.Error())
		}
	}

	resp.DataSourceData = c
	resp.ResourceData = c
}

func (p *terrapodProvider) Resources(_ context.Context) []func() resource.Resource {
	return []func() resource.Resource{
		workspaceRes.NewResource,
		variableRes.NewResource,
		variableSetRes.NewResource,
		variableSetVarRes.NewResource,
		variableSetWsRes.NewResource,
		executionHookRes.NewResource,
		executionHookWsRes.NewResource,
		runTriggerRes.NewResource,
		remoteStateConsumerRes.NewResource,
		notificationConfigRes.NewResource,
		runTaskRes.NewResource,
		policySetRes.NewResource,
		policyRes.NewResource,
		roleRes.NewResource,
		roleAssignmentRes.NewResource,
		userRes.NewResource,
		vcsConnectionRes.NewResource,
		agentPoolRes.NewResource,
		agentPoolTokenRes.NewResource,
		autodiscoveryRuleRes.NewResource,
		moduleAutodiscoveryRuleRes.NewResource,
		providerTemplateRes.NewResource,
		catalogItemRes.NewResource,
		catalogInstanceRes.NewResource,
		registryModuleRes.NewResource,
		registryProviderRes.NewResource,
		moduleWorkspaceLinkRes.NewResource,
		gpgKeyRes.NewResource,
		oidcGrantRes.NewResource,
		// Ansible inventory: seven of the eight structures an inventory has, one
		// resource each (#1968), so a second concern can contribute a host to
		// a group, or a variable to a host, without owning the thing it
		// attaches to.
		inventoryHostRes.NewResource,
		inventoryGroupRes.NewResource,
		inventoryHostGroupRes.NewResource,
		inventoryGroupChildRes.NewResource,
		inventoryHostVarRes.NewResource,
		inventoryGroupVarRes.NewResource,
		inventoryGlobalVarRes.NewResource,
		// The eighth structure (#2592), and the one exception to the rule
		// above: a host's approved SSH host keys are one resource per HOST
		// with a `key` block per key, because the trust set is the thing that
		// has to be complete. A key nobody declared becoming trusted is the
		// failure it exists to prevent, so the whole set has one owner.
		inventoryHostKeysRes.NewResource,
	}
}

func (p *terrapodProvider) DataSources(_ context.Context) []func() datasource.DataSource {
	return []func() datasource.DataSource{
		workspaceDS.NewDataSource,
		workspaceCostDS.NewDataSource,
		architectureCritiqueDS.NewDataSource,
		workspacesDS.NewDataSource,
		roleDS.NewDataSource,
		agentPoolDS.NewDataSource,
		catalogInstancesDS.NewDataSource,
		catalogItemInterfaceDS.NewDataSource,
		moduleRuleRepositoriesDS.NewDataSource,
		vcsConnectionDS.NewDataSource,
		userDS.NewDataSource,
		oidcAudienceDefaultsDS.NewDataSource,
		oidcIssuerDS.NewDataSource,
		oidcIssuersDS.NewDataSource,
		inventoryResolvedDS.NewDataSource,
		ansibleEEDS.NewDataSource,
		storageLocationsDS.NewDataSource,
		sshHostKeysDS.NewDataSource,
	}
}
