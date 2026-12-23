package mcpserver

import (
	"context"
	"errors"
	"fmt"
	"strings"

	terrapod "github.com/mattrobinsonsre/terrapod/go-terrapod"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

// registerCRUD adds the workspace + variable management tools — the config
// surface an agent needs to *shape* the estate, distinct from the run-lifecycle
// Act tools. Everything is an ordinary go-terrapod call bounded by the user's
// RBAC: a create/update/delete only succeeds if the token's capabilities allow
// it. Mutating tools that remove config or infrastructure carry the
// `destructive` hint so an MCP host prompts for confirmation, mirroring the
// UI's confirm-on-destructive-action policy.
// engineVersionIn resolves the two names an agent may use for the engine
// version (#1559), returning the version to send and an error message when the
// call disagrees with itself.
//
// `engine_version` is canonical; `terraform_version` is the name the terraform
// CLI tooling uses, which the API accepts indefinitely. Because only one key
// reaches the server, a disagreeing pair would otherwise be resolved silently —
// so it is refused here, matching the 422 the server gives a client that sends
// both.
// ansibleCollectionInput is one declared collection on a workspace (#1931).
// Ansible's own requirements entry minus the fields Terrapod does not accept.
type ansibleCollectionInput struct {
	Name    string `json:"name" jsonschema:"galaxy coordinate, namespace.name, lowercase"`
	Version string `json:"version,omitempty" jsonschema:"version or range; omit for whatever resolves"`
}

func engineVersionIn(engine, terraform string) (version, errMsg string) {
	if engine != "" && terraform != "" && engine != terraform {
		return "", "engine_version and terraform_version are the same version under two " +
			"names and disagree; pass either one, or both with the same value"
	}
	if engine != "" {
		return engine, ""
	}
	return terraform, ""
}

func registerCRUD(s *mcp.Server, c *terrapod.Client) {
	// ── terrapod_workspace_create ────────────────────────────────────
	type workspaceCreateIn struct {
		Name                        string                   `json:"name" jsonschema:"the workspace name (unique within the org)"`
		StorageLocation             string                   `json:"storage_location,omitempty" jsonschema:"the named object store to hold THIS workspace's own objects -- its state, plans, logs, configuration versions and inventory. Omit for the deployment's default store, which is every workspace unless an operator has configured named locations. SET IT HERE OR NEVER: this is create-only and the update tool does not accept it, because nothing moves a workspace's existing objects between buckets. Read terrapod_storage_locations for the valid names and NEVER send \"default\", which is the absence of a location rather than a location and is refused"`
		Engine                      string                   `json:"engine,omitempty" jsonschema:"the execution engine family: terraform (default) or another engine this deployment enables, such as pulumi. NOT execution_backend, which picks tofu vs terraform within the Terraform engine. Workspaces are created here, in the UI or with the Terraform provider — never by an engine's own CLI"`
		ExecutionMode               string                   `json:"execution_mode,omitempty" jsonschema:"local or agent (default: server default)"`
		ExecutionBackend            string                   `json:"execution_backend,omitempty" jsonschema:"which binary runs a Terraform-engine workspace: tofu or terraform. A choice WITHIN the Terraform engine — Pulumi has one binary, so this has no meaning on a pulumi workspace (default: server default)"`
		EngineVersion               string                   `json:"engine_version,omitempty" jsonschema:"version of the engine this workspace runs; partial like 1.15 (means 1.15.*), no HCL operators"`
		TerraformVersion            string                   `json:"terraform_version,omitempty" jsonschema:"the same version under its original name; prefer engine_version. Setting both to different values is rejected"`
		AnsibleVersion              string                   `json:"ansible_version,omitempty" jsonschema:"ansible-core LINE whose execution environment this workspace's configure operations run in, e.g. 2.21; an exact patch is accepted and names its own line; omit or empty to inherit the deployment default"`
		AnsibleExecutionEnvironment string                   `json:"ansible_execution_environment,omitempty" jsonschema:"label of one of the deployment's own execution environments; OVERRIDES ansible_version when set, so the line is then ignored; omit or empty to use the built-in image for the line"`
		AnsibleCollections          []ansibleCollectionInput `json:"ansible_collections,omitempty" jsonschema:"the ansible collections installed before a configure runs, declared on the platform. Each entry is {\"name\": \"namespace.name\"} with an optional \"version\" (a pin or a range, as in ansible's own requirements.yml; omit for whatever resolves). These are installed AFTER the configuration's own requirements.yml and with --force, so an entry here OVERRIDES the repository's build of that collection and leaves every other one standing. Collections come from this deployment's own Galaxy surface -- its published ones and a pull-through proxy of upstream -- so source and type are deliberately not settable. ROLES are a different mechanism and are not declared here: they come from git, using the workspace's git credentials, declared in the configuration's own requirements.yml"`
		AutoApplyMode               *string                  `json:"auto_apply_mode,omitempty" jsonschema:"conditional auto-apply: never (the default -- a plan waits for a human), always, create (only plans that add resources), create_update (also in-place updates). create and create_update never auto-apply a destroy or replace."`
		AgentPoolID                 string                   `json:"agent_pool_id,omitempty" jsonschema:"agent pool id (apool-...) for agent execution mode; assigns exactly one pool. Mutually exclusive with agent_pool_ids"`
		AgentPoolIDs                []string                 `json:"agent_pool_ids,omitempty" jsonschema:"agent pools this workspace may run on (apool-...). Flat set: a run is offered to every pool at once and whichever has a live runner claims it first, so losing one does not stop the workspace. Mutually exclusive with agent_pool_id"`
		WorkingDirectory            string                   `json:"working_directory,omitempty" jsonschema:"subdirectory within the repo"`
		OIDCAudiences               map[string][]string      `json:"oidc_audiences,omitempty" jsonschema:"the per-provider audiences this workspace's run identity tokens are minted with -- its cloud identity opt-in (#1901). Omit it (the default) and the workspace overrides nothing, inheriting the deployment's catalogue; a deployment that configures no audiences mints nothing and its runs authenticate with the agent pool's own identity, exactly as before. A MAP keyed on the provider configuration a token is for, never a flat list: the bare provider type exactly as a provider block writes it (aws, vault), or type.alias for one aliased configuration (aws.west). The alias is part of the KEY -- do not split on the dot and do not fold aws.west into aws; they are separate targets, and the runner asks for whichever its configuration actually uses. Each value is ALWAYS a list even for a single entry, because a federation target's audience is one value and a list of several is a deliberate these-are-interchangeable statement; the runner mints one token per target carrying only that target's audiences. An audience is an opaque string the federation target itself names -- whatever your cloud's or secret store's trust configuration expects -- and Terrapod stores it verbatim; nothing here is specific to any one cloud, because Terrapod only mints an OIDC JWT and the runner writes it to a file. What you pass is this workspace's OVERRIDE, merged per key OVER the deployment's own catalogue, so naming one target does not restate the rest. The read side differs and this is the trap: a workspace reports its oidc-audiences as the MERGED view, so writing back what you read would promote every inherited entry into an override. A key whose list is EMPTY is refused (422) -- express no-audiences-for-this-target by leaving the key out, which falls back to the deployment's value, because an empty list is indistinguishable from a typo. A token audienced for two targets is replayable between them, so give a target only its own audiences. Setting this does NOT by itself grant anything: the federation target's own trust policy decides what a token bearing these audiences may do."`
		VCSConnectionID             string                   `json:"vcs_connection_id,omitempty" jsonschema:"VCS connection id to wire this workspace to a repo"`
		VCSRepoURL                  string                   `json:"vcs_repo_url,omitempty" jsonschema:"git repo URL (requires vcs_connection_id)"`
		VCSBranch                   string                   `json:"vcs_branch,omitempty" jsonschema:"tracked branch (empty = repo default)"`
		AllowForkPRPlans            *bool                    `json:"allow_fork_pr_plans,omitempty" jsonschema:"allow a pull request opened from a FORK to get a speculative plan. **Off by default**, which is the safe setting: such a plan runs the fork author's code with this workspace's full credential set (env variables, secret-manager values, git credentials, the runner's cloud identity), and that author has no write access and cannot merge, so the plan is the only path by which their code reaches those credentials. Pull requests from branches in the repository itself always plan and are unaffected. Set it true only on a workspace that holds nothing worth taking, and note that an autodiscovery rule carries its own value for the workspaces it creates (GHSA-gp5w-76rw-c452)"`
		OwnerEmail                  string                   `json:"owner_email,omitempty" jsonschema:"workspace owner email (defaults to the caller)"`
		Labels                      map[string]string        `json:"labels,omitempty" jsonschema:"key/value labels for RBAC + filtering (reserved keys rejected)"`
		PulumiBindPlan              *bool                    `json:"pulumi_bind_plan,omitempty" jsonschema:"Pulumi workspaces only: bind the update to the approved preview (preview --save-plan then up --plan). Off by default; setting it true is rejected on any other engine"`
		// Which operations the new workspace has (#1966). Both are *bool so
		// unset stays distinguishable from false: a plain bool would make
		// every caller that left the field alone send false, and on
		// PlanApplyEnabled -- whose default is TRUE -- that would disable
		// plan/apply on the workspaces least expecting it.
		PlanApplyEnabled *bool `json:"plan_apply_enabled,omitempty" jsonschema:"whether this workspace has a PLAN/APPLY operation -- the terraform, tofu or pulumi lifecycle. DEFAULTS TO TRUE, so omit it for an ordinary infrastructure workspace. Pass false only for a configure-only workspace, and pass configure_enabled=true in the same call when you do: both operations off is refused (422), because a workspace that can do nothing is not a state anyone wants -- lock the workspace instead, which parks it reversibly. Independent of configure_enabled, so a workspace may have both"`
		ConfigureEnabled *bool `json:"configure_enabled,omitempty" jsonschema:"whether this workspace has an ansible CONFIGURE operation. DEFAULTS TO FALSE, so the operation is opt-in and this is what turns it on -- setting config_directory alone does NOT (#1966), and a workspace with configure_enabled false has no configure operation and no ansible inventory however its roots are set. With it true, config_directory says WHERE the operation runs and inventory_paths says what it targets. Independent of plan_apply_enabled, so a workspace may have both; both off is refused (422)"`
		// Which of the operations above gets the prominent button (#2479).
		// A plain string rather than a *bool-style tri-state: "" is a real
		// value meaning "no preference", so on CREATE omitted and empty mean
		// the same thing and there is no third state left to express.
		HelmEnabled    *bool  `json:"helm_enabled,omitempty" jsonschema:"whether this workspace has the Helm COMPARE/DEPLOY phase pair (#2939). DEFAULTS TO FALSE, so it is opt-in and this is what turns it on. ONE boolean for TWO phases, because they are not independently meaningful: compare renders the declared charts and diffs them against the live cluster, changing nothing, and deploy applies that comparison once a human has approved it at a SECOND review gate -- so a compare with no deploy is a diff nobody can act on, and a deploy with no compare is unreviewed convergence. Independent of plan_apply_enabled and configure_enabled, so a workspace may have any combination; all three off is refused (422). The phase order is plan, apply, configure, compare, deploy -- the compare follows a configure rather than preceding it, because a gap-filling configure can be a PREREQUISITE of a deploy"`
		DefaultRunKind string `json:"default_run_kind,omitempty" jsonschema:"which run kind gets the PROMINENT button on this workspace. ORDERING IN THE WEB UI ONLY -- no API or tool response is reordered by it, so setting this changes nothing an agent observes. Empty or omitted means NO PREFERENCE, and the platform offers the most complete kind the workspace has -- which is usually right. Set it where the everyday action is not the biggest one: a workspace whose terraform half only maintains the ansible inventory, applying unattended and never configuring after an apply, wants 'configure' here. One of 'full' (plan+apply+configure), 'plan_apply', 'configure' or 'plan'. REFUSED (422) when it names an operation the workspace does not have -- 'configure' needs configure_enabled and 'full' needs both -- rather than being stored and ignored, so pass the operation flags it needs in the same call. It changes only the ORDERING: every kind the workspace offers stays available, and a caller whose role cannot run the preferred kind falls back to the ordinary order"`
		// The ansible configure operation's roots and run defaults (#1929).
		// ConfigDirectory is a plain string: it is an ordinary path whose ""
		// means the configuration version's root, so on CREATE "" and omitted
		// mean the same thing and there is no third state left to express
		// (#1966). The declaration lives in ConfigureEnabled above.
		AutoConfigureEnabled *bool    `json:"auto_configure_enabled,omitempty" jsonschema:"whether a PUSH that changes this workspace's ansible config root queues a configure. DEFAULTS TO FALSE. It runs the workspace's default_playbook against its default_limit, because a push carries no run options -- which is also what BOUNDS it: a workspace whose default_limit names a canary group cannot be made to fire wider by a git push. Needs configure_enabled; without it this is inert"`
		ConfigureAllHosts    *bool    `json:"configure_all_hosts,omitempty" jsonschema:"whether a DERIVED configure -- one an inventory change or an apply produced, rather than one somebody asked for with a limit -- targets EVERY host rather than only the hosts that changed. DEFAULTS TO FALSE, which narrows. Narrowing is conditioned on what justifies breadth: new playbook or role code has to reach every host, while a changed HOST is no reason to touch the others, so a derived configure narrows when the ansible code under config_directory is unchanged since the last successful configure and goes wide when it moved. This flag is the override and it WIDENS -- a flag someone forgets leaves you configuring more, not less. It does not affect a configure you create with an explicit limit, which targets what you asked for"`
		ConfigureAfterApply  *bool    `json:"configure_after_apply,omitempty" jsonschema:"whether an APPLY on this workspace is followed by a configure ON THE SAME RUN. DEFAULTS TO FALSE. It is a workspace setting rather than a per-run option because the terraform/tofu CLI cannot pass one, and keeping the configure attached to the run means a remote execution keeps streaming its logs. The host set still comes from the inventory and the limit from default_limit -- the apply decides only WHEN. A DESTROY apply never chains one. Needs configure_enabled"`
		ConfigDirectory      string   `json:"config_directory,omitempty" jsonschema:"the directory the ansible CONFIGURE operation runs in, relative to the configuration version's root: its fetch scope and the working directory both the inventory resolver and the playbook executor run from. An ordinary path, exactly like working_directory -- empty or omitted means the configuration version's ROOT, and a subdirectory means rooted there. It does NOT declare whether the workspace HAS a configure operation: configure_enabled does (#1966), so setting this alone turns nothing on, and leaving it empty on a configure-enabled workspace is the ordinary way to say \"at the root\" rather than a missing value. Distinct from working_directory, which is the terraform/pulumi root; one repository can have both, at different directories"`
		InventoryPaths       []string `json:"inventory_paths,omitempty" jsonschema:"the ansible inventory sources, each a FILE or a DIRECTORY relative to the repository root. ORDERED -- the order IS the precedence ansible applies, so this is a list and not a set, and reordering it changes which value wins. Name the files or directories you mean rather than a parent: -i over a directory holding both production and staging MERGES them into one inventory, which is how a staging workspace ends up carrying production hosts. Pass an empty list to remove every source"`
		DefaultPlaybook      string   `json:"default_playbook,omitempty" jsonschema:"the playbook a configure run executes unless the run names another, the way vcs_ref overrides vcs_branch on a run. Relative to config_directory. Empty means the workspace has no default and every configure run must name its playbook"`
		Playbooks            []string `json:"playbooks,omitempty" jsonschema:"the playbooks a configure on this workspace may name -- an ALLOW-LIST over the playbook run option, each entry relative to config_directory. An EMPTY OR OMITTED list means NO RESTRICTION, which is what every workspace has today, so this is opt-in and setting it is what narrows the workspace. With a list set the API refuses a configure naming anything outside it (422, listing what is allowed), and default_playbook MUST be one of the entries -- a bare configure runs the default, so a default outside the list would leave the workspace unable to run its own button. Entries are stored exactly as written: nothing is trimmed or de-duplicated, and a duplicate is refused. At most 50"`
		HardLimit            string   `json:"hard_limit,omitempty" jsonschema:"a --limit NO RUN MAY ESCAPE; empty means no ceiling. Distinct from default_limit, which a run replaces outright when it supplies its own -- this one is INTERSECTED with whatever limit the run ends up with, so a run may narrow within it and none may widen past it. It also bounds what the resolved inventory shows for this workspace"`
		DefaultLimit         string   `json:"default_limit,omitempty" jsonschema:"the default --limit for a configure run, overridable per run. Empty means the whole inventory, which is ansible's own default. This narrows which HOSTS a run touches and is the configure operation's equivalent of -target on a plan"`
		// The third way a configure starts: a cron SCHEDULE (#2538). The
		// other two are above -- a push to config_directory
		// (auto_configure_enabled) and an apply (configure_after_apply) --
		// and this one is the calendar.
		//
		// Enabled is a POINTER like its neighbours, so unset stays
		// distinguishable from false. The two strings are PLAIN, because on
		// CREATE empty is the server's own default for both -- no schedule,
		// and UTC -- so "" and omitted mean the same thing and there is no
		// third state left to express, the shape ConfigDirectory and
		// DefaultPlaybook have here. On UPDATE the cron is a *string, where
		// an explicit "" is what REMOVES a stored schedule; there is nothing
		// stored to remove at creation.
		ScheduledConfigureEnabled  *bool  `json:"scheduled_configure_enabled,omitempty" jsonschema:"run a configure on a CRON SCHEDULE. DEFAULTS TO FALSE. Distinct from auto_configure_enabled, which fires on a push to config_directory: this one is the calendar. Needs scheduled_configure_cron set to do anything, and needs configure_enabled, without which it is inert. Creating a workspace with it already true stamps the schedule clock at creation, so the first configure is the next OCCURRENCE rather than one fired the moment the workspace exists"`
		ScheduledConfigureCron     string `json:"scheduled_configure_cron,omitempty" jsonschema:"when the scheduled configure runs, as a FIVE-FIELD cron expression read in scheduled_configure_timezone -- for example 0 2 * * 2 for 02:00 every Tuesday. Refused (422) if it does not parse, if it has six fields (a seconds-resolution schedule cannot be honoured), or if it fires more often than every 300 seconds. Stored exactly as you write it, never reformatted. Empty or omitted means NO SCHEDULE, which is the server default"`
		ScheduledConfigureTimezone string `json:"scheduled_configure_timezone,omitempty" jsonschema:"the IANA zone the cron expression is read in, e.g. Europe/London; UTC by default. This is what makes it a schedule rather than an interval -- 0 2 * * * in Europe/London is 02:00 there in January AND in July, which are different instants in UTC. Empty or omitted takes the default"`
		// How a configure verifies the SSH host keys of the hosts it targets
		// (#2592): `strict`, `accept-new` or `off`. A plain string rather than
		// the `*bool` this replaced (#2318), and it loses nothing -- `omitempty`
		// drops an empty field, the server reads an absent attribute as "take
		// the default", and "" is a value the server REFUSES, so there is no
		// third state a pointer would be needed to express.
		//
		// A tri-state because OpenSSH has three behaviours and ansible's flag
		// could only say two. `accept-new` is the one the boolean could not
		// reach, and it is what a growing fleet needs: `ssh_args` is
		// process-wide, so declaring one approved key under `strict` makes
		// every unpinned ADDRESS in that inventory unreachable.
		//
		// Unlike the boolean, the policy rides the run's own ssh anchor, which
		// nothing in the inventory can override.
		SSHHostKeyPolicy string `json:"ssh_host_key_policy,omitempty" jsonschema:"how a configure on this workspace VERIFIES the SSH host key of each host it targets. One of strict, accept-new or off; DEFAULTS TO strict, which is ansible's own behaviour and what every workspace already had -- with no approved keys declared, first contact with an unseen host fails closed with Host key verification failed. These are OpenSSH's StrictHostKeyChecking behaviours rather than a boolean, and accept-new is the one worth knowing about: it trusts a host on FIRST CONTACT and refuses it once its key CHANGES. Reach for accept-new rather than off on a fleet that has begun declaring approved host keys with terrapod_inventory_host_declare -- Terrapod renders those into a known_hosts ALLOW-LIST and points ssh at it -- because ssh_args is process-wide -- declaring one approved key under strict makes every address nobody has pinned yet unreachable, and off would then be the only alternative, which verifies nothing for ever. The policy rides the run's own ssh anchor, so unlike the ansible_host_key_checking boolean it replaced, nothing in the inventory can override it"`
		// Which ansible inventory PLUGINS this workspace permits on the
		// runner (#2033). Two independent booleans rather than one switch or a
		// delimited value, for #1966's reasoning: a value that has to be parsed
		// and kept in step across the API, the provider, this tool and the UI
		// gets mistyped into a third meaning eventually, and two booleans
		// cannot be. Pointers so unset stays distinguishable from false, like
		// the declarations above; both default FALSE on the server, so omitting
		// them creates a workspace that refuses plugin sources.
		DynamicInventoryEnabled *bool `json:"dynamic_inventory_enabled,omitempty" jsonschema:"permit ansible's auto inventory plugin -- a DECLARED plugin config, which is a YAML file carrying a top-level plugin: key -- for this workspace's configure operations. DEFAULTS TO FALSE, so a workspace that says nothing refuses plugin sources. The API NEVER executes a plugin in either state: with it off the API refuses a plugin source BY NAME rather than resolving the other sources and reporting the short host set that results as the truth, and with it on the API SKIPS that source and says so per source, leaving the RUNNER to re-resolve the inventory as the authoritative answer. Independent of inventory_scripts_enabled on purpose, so declared configs can be permitted without also permitting arbitrary executables: a declared config is inspectable and names a collection that can be pinned and installed, where a script names nothing. Only meaningful with configure_enabled"`
		InventoryScriptsEnabled *bool `json:"inventory_scripts_enabled,omitempty" jsonschema:"permit ansible's script inventory plugin -- an EXECUTABLE inventory script -- for this workspace's configure operations. DEFAULTS TO FALSE. The API NEVER executes a script in either state: with it off the API refuses such a source BY NAME rather than resolving partially and reporting a short host set as the truth, and with it on the API skips it, leaving the RUNNER to re-resolve and be authoritative. The STRICTER of the two switches and deliberately separate from dynamic_inventory_enabled: a script carries no config to read and nothing to pin, so permitting declared plugin configs does not imply permitting executables, and on the runner the environment is the only control because a committed script arrives executable. Only meaningful with configure_enabled"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name: "terrapod_workspace_create",
		Description: "Create a workspace. Only `name` is required; everything else falls back to the instance default. " +
			"For agent execution set execution_mode=agent + agent_pool_id; for VCS-driven runs set vcs_connection_id + vcs_repo_url. " +
			"For a Pulumi workspace set engine=pulumi, and pulumi_bind_plan to bind its update to the approved preview. " +
			"A workspace declares which OPERATIONS it has, as two independent booleans: plan_apply_enabled (the terraform/tofu/pulumi lifecycle, default TRUE) and configure_enabled (the ansible configure operation, default FALSE). " +
			"So an ansible CONFIGURE operation needs configure_enabled=true — config_directory alone does not turn one on; it only says where it runs — plus inventory_paths and the run defaults; there is no separate inventory-settings object, these are workspace settings. " +
			"playbooks ALLOW-LISTS what a configure may run: leave it out and any playbook may be named, as today; set it and default_playbook has to be one of the entries, because a bare configure runs the default. " +
			"A configure can also run on a CRON SCHEDULE from the moment the workspace exists (scheduled_configure_enabled, scheduled_configure_cron, scheduled_configure_timezone), which is distinct from auto_configure_enabled: that one fires on a push to config_directory, this one on the calendar. " +
			"Both operations off is refused (422). default_run_kind picks which of them gets the prominent button; leave it out and the most complete kind the workspace has is offered first. " +
			"Returns the created workspace.",
		Annotations: mutating,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in workspaceCreateIn) (*mcp.CallToolResult, *terrapod.Workspace, error) {
		if in.Name == "" {
			return errText("name is required"), nil, nil
		}
		version, verr := engineVersionIn(in.EngineVersion, in.TerraformVersion)
		if verr != "" {
			return errText(verr), nil, nil
		}
		ws, err := c.CreateWorkspace(ctx, terrapod.CreateWorkspaceRequest{
			Name:                        in.Name,
			Engine:                      in.Engine,
			StorageLocation:             in.StorageLocation,
			ExecutionMode:               in.ExecutionMode,
			ExecutionBackend:            in.ExecutionBackend,
			EngineVersion:               version,
			AnsibleVersion:              in.AnsibleVersion,
			AnsibleExecutionEnvironment: in.AnsibleExecutionEnvironment,
			AnsibleCollections:          toSDKCollections(in.AnsibleCollections),
			AutoApplyMode:               in.AutoApplyMode,
			AgentPoolID:                 in.AgentPoolID,
			AgentPoolIDs:                in.AgentPoolIDs,
			WorkingDirectory:            in.WorkingDirectory,
			VCSConnectionID:             in.VCSConnectionID,
			VCSRepoURL:                  in.VCSRepoURL,
			VCSBranch:                   in.VCSBranch,
			OIDCAudiences:               in.OIDCAudiences,
			OwnerEmail:                  in.OwnerEmail,
			Labels:                      in.Labels,
			// Passed straight through rather than pre-checked against
			// `in.Engine`: the server refuses true on a non-Pulumi engine, and
			// a second copy of that rule here would be one to keep in step for
			// no gain — and would answer for an engine list only the server
			// knows. Omitted when unset, so a Terraform create is unchanged.
			PulumiBindPlan: in.PulumiBindPlan,
			// A pointer all the way through, so "leave it alone" stays
			// distinguishable from "turn it off" (GHSA-gp5w-76rw-c452). Unset
			// is omitted from the request, leaving the server's default — which
			// is OFF — rather than asserting a value over whatever the operator
			// chose.
			AllowForkPRPlans: in.AllowForkPRPlans,
			// #1966's two. Pointers straight through, so an omitted field
			// leaves the server's own default -- TRUE for plan/apply and
			// FALSE for configure -- rather than asserting a value. Both
			// false is refused by the server against the resulting row; not
			// re-checked here, for the reason PulumiBindPlan gives above.
			PlanApplyEnabled:     in.PlanApplyEnabled,
			ConfigureEnabled:     in.ConfigureEnabled,
			HelmEnabled:          in.HelmEnabled,
			DefaultRunKind:       in.DefaultRunKind,
			AutoConfigureEnabled: in.AutoConfigureEnabled,
			ConfigureAfterApply:  in.ConfigureAfterApply,
			ConfigureAllHosts:    in.ConfigureAllHosts,
			// #2538's three. Enabled is a pointer straight through, so a
			// create that leaves it out takes the server's FALSE -- no
			// schedule -- rather than asserting a value. The two strings are
			// dropped by the SDK when empty, which is the same as not sending
			// them: no schedule, and UTC.
			ScheduledConfigureEnabled:  in.ScheduledConfigureEnabled,
			ScheduledConfigureCron:     in.ScheduledConfigureCron,
			ScheduledConfigureTimezone: in.ScheduledConfigureTimezone,
			// #1929's four. ConfigDirectory is an ordinary path now, so "" and
			// omitted mean the same thing on create and a plain string is the
			// honest type; the SDK drops an empty one, which costs nothing
			// because "" is also the server's default (#1966).
			ConfigDirectory: in.ConfigDirectory,
			InventoryPaths:  in.InventoryPaths,
			DefaultPlaybook: in.DefaultPlaybook,
			// A slice straight through: nil omits the key and leaves the
			// stored list, a non-nil empty slice clears it -- the SDK's own
			// `!= nil` convention, the same one InventoryPaths uses, so no
			// pointer is needed to tell the two apart (#2527).
			Playbooks:    in.Playbooks,
			DefaultLimit: in.DefaultLimit,
			HardLimit:    in.HardLimit,
			// #2592's one. Straight through: the SDK takes a plain string and
			// omits it when empty, so a create that leaves it out sends nothing
			// and takes the server's "strict", which verifies.
			SSHHostKeyPolicy: in.SSHHostKeyPolicy,
			// #2033's two. Pointers straight through, so a create that mentions
			// neither sends neither and takes the server's own default, which is
			// OFF for both -- the safe direction, and the behaviour a workspace
			// had before these existed.
			DynamicInventoryEnabled: in.DynamicInventoryEnabled,
			InventoryScriptsEnabled: in.InventoryScriptsEnabled,
		})
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, ws, nil
	})

	// ── terrapod_workspace_update ────────────────────────────────────
	type workspaceUpdateIn struct {
		WorkspaceID                 string                   `json:"workspace_id" jsonschema:"the workspace id (ws-...) to update"`
		Name                        string                   `json:"name,omitempty" jsonschema:"rename the workspace (empty = leave)"`
		ExecutionMode               string                   `json:"execution_mode,omitempty" jsonschema:"local or agent"`
		ExecutionBackend            string                   `json:"execution_backend,omitempty" jsonschema:"which binary runs a Terraform-engine workspace: tofu or terraform. A choice WITHIN the Terraform engine — Pulumi has one binary, so this has no meaning on a pulumi workspace"`
		EngineVersion               string                   `json:"engine_version,omitempty" jsonschema:"version of the engine this workspace runs; partial like 1.15 (means 1.15.*)"`
		TerraformVersion            string                   `json:"terraform_version,omitempty" jsonschema:"the same version under its original name; prefer engine_version. Setting both to different values is rejected"`
		AnsibleVersion              string                   `json:"ansible_version,omitempty" jsonschema:"ansible-core LINE whose execution environment this workspace's configure operations run in, e.g. 2.21; an exact patch is accepted and names its own line; omit or empty to inherit the deployment default"`
		AnsibleExecutionEnvironment *string                  `json:"ansible_execution_environment,omitempty" jsonschema:"label of one of the deployment's own execution environments; OVERRIDES ansible_version when set, so the line is then ignored. OMIT to leave the stored value alone; pass an empty string to CLEAR it, after which the built-in image for the line is used again"`
		AnsibleCollections          []ansibleCollectionInput `json:"ansible_collections,omitempty" jsonschema:"the ansible collections installed before a configure runs, declared on the platform. Each entry is {\"name\": \"namespace.name\"} with an optional \"version\" (a pin or a range, as in ansible's own requirements.yml; omit for whatever resolves). These are installed AFTER the configuration's own requirements.yml and with --force, so an entry here OVERRIDES the repository's build of that collection and leaves every other one standing. Collections come from this deployment's own Galaxy surface -- its published ones and a pull-through proxy of upstream -- so source and type are deliberately not settable. ROLES are a different mechanism and are not declared here: they come from git, using the workspace's git credentials, declared in the configuration's own requirements.yml. Omitting the field leaves the stored list alone; pass an empty list to clear it"`
		AutoApplyMode               *string                  `json:"auto_apply_mode,omitempty" jsonschema:"conditional auto-apply: never, always, create (only plans that add resources), create_update (also in-place updates). create and create_update never auto-apply a destroy or replace. Setting always on a workspace an operator deliberately put on create or create_update removes that guardrail -- say so before doing it."`
		AgentPoolID                 string                   `json:"agent_pool_id,omitempty" jsonschema:"agent pool id (apool-...); assigns exactly one pool, REPLACING any existing set. Mutually exclusive with agent_pool_ids"`
		AgentPoolIDs                []string                 `json:"agent_pool_ids,omitempty" jsonschema:"replace the workspace''s agent-pool set (apool-...). Flat set — every pool is equally eligible to claim a run. Mutually exclusive with agent_pool_id"`
		WorkingDirectory            string                   `json:"working_directory,omitempty" jsonschema:"subdirectory within the repo"`
		Labels                      map[string]string        `json:"labels,omitempty" jsonschema:"replace the label set (reserved keys rejected)"`
		PulumiBindPlan              *bool                    `json:"pulumi_bind_plan,omitempty" jsonschema:"Pulumi workspaces only: bind the update to the approved preview (preview --save-plan then up --plan). Off by default; rejected on any other engine"`
		AllowForkPRPlans            *bool                    `json:"allow_fork_pr_plans,omitempty" jsonschema:"allow a pull request opened from a FORK to get a speculative plan. **Off by default**, which is the safe setting: such a plan runs the fork author's code with this workspace's full credential set (env variables, secret-manager values, git credentials, the runner's cloud identity), and that author has no write access and cannot merge, so the plan is the only path by which their code reaches those credentials. Pull requests from branches in the repository itself always plan and are unaffected. Set it true only on a workspace that holds nothing worth taking, and note that an autodiscovery rule carries its own value for the workspaces it creates (GHSA-gp5w-76rw-c452)"`
		OIDCAudiences               map[string][]string      `json:"oidc_audiences,omitempty" jsonschema:"replace this workspace's per-provider audience overrides for its run identity tokens -- its cloud identity opt-in (#1901). Omitting the field leaves the existing overrides alone; pass an EMPTY object to clear every one of them, which drops the workspace back to inheriting the deployment's catalogue wholesale. A MAP keyed on the provider configuration a token is for, never a flat list: the bare provider type exactly as a provider block writes it (aws, vault), or type.alias for one aliased configuration (aws.west). The alias is part of the KEY -- do not split on the dot and do not fold aws.west into aws; they are separate targets, and the runner asks for whichever its configuration actually uses. Each value is ALWAYS a list even for a single entry, because a federation target's audience is one value and a list of several is a deliberate these-are-interchangeable statement; the runner mints one token per target carrying only that target's audiences. An audience is an opaque string the federation target itself names -- whatever your cloud's or secret store's trust configuration expects -- and Terrapod stores it verbatim; nothing here is specific to any one cloud, because Terrapod only mints an OIDC JWT and the runner writes it to a file. What you pass is this workspace's OVERRIDE, merged per key OVER the deployment's own catalogue, so naming one target does not restate the rest. The read side differs and this is the trap: a workspace reports its oidc-audiences as the MERGED view, so writing back what you read would promote every inherited entry into an override. A key whose list is EMPTY is refused (422) -- express no-audiences-for-this-target by leaving the key out, which falls back to the deployment's value, because an empty list is indistinguishable from a typo. A token audienced for two targets is replayable between them, so give a target only its own audiences. Setting this does NOT by itself grant anything: the federation target's own trust policy decides what a token bearing these audiences may do."`
		// Which operations the workspace has (#1966). The pair REPLACED the
		// old `clear_config_directory` flag: turning the configure operation
		// off is `configure_enabled: false`, and it deliberately leaves
		// config_directory where it is so re-enabling later resumes in the
		// same directory.
		PlanApplyEnabled     *bool   `json:"plan_apply_enabled,omitempty" jsonschema:"turn this workspace's PLAN/APPLY operation -- the terraform, tofu or pulumi lifecycle -- on or off. Omitting the field leaves the stored value alone. Turning it off is refused (422) unless the workspace has, or this same call gives it, a configure operation: the refusal is checked against the MERGED row, so passing plan_apply_enabled=false alone on an ordinary workspace fails rather than leaving it able to do nothing. Lock the workspace instead to park it reversibly. Independent of configure_enabled"`
		AutoConfigureEnabled *bool   `json:"auto_configure_enabled,omitempty" jsonschema:"turn the GIT trigger for this workspace's configure on or off: a push that changes its ansible config root queues one, running default_playbook against default_limit. Omitting the field leaves the stored value alone"`
		ConfigureAllHosts    *bool   `json:"configure_all_hosts,omitempty" jsonschema:"turn the host narrowing off or back on: true makes every derived configure on this workspace sweep the whole inventory, false lets one an inventory change produced target only the hosts that changed. Omitting the field leaves the stored value alone"`
		ConfigureAfterApply  *bool   `json:"configure_after_apply,omitempty" jsonschema:"turn CONFIGURE-AFTER-APPLY on or off: an apply on this workspace is followed by a configure on the same run, which is what lets a terraform/tofu CLI apply stream the configure's logs. A destroy apply never chains one. Omitting the field leaves the stored value alone"`
		HelmEnabled          *bool   `json:"helm_enabled,omitempty" jsonschema:"turn this workspace's Helm COMPARE/DEPLOY phase pair on or off (#2939). Omitting the field leaves the stored value alone. Turning it OFF removes both phases from every future run; it does not touch a run already in flight, whose shape was snapshotted at creation"`
		ConfigureEnabled     *bool   `json:"configure_enabled,omitempty" jsonschema:"turn this workspace's ansible CONFIGURE operation on or off. Omitting the field leaves the stored value alone. This is the ONLY way to turn the operation off (#1966), and it deliberately does NOT move config_directory, so a later configure_enabled=true resumes in the same directory. Turning it on does not need config_directory: empty means the configuration version's root. Turning it off is refused (422) if the workspace has no plan/apply operation either, checked against the merged row. Independent of plan_apply_enabled"`
		DefaultRunKind       *string `json:"default_run_kind,omitempty" jsonschema:"which run kind gets the PROMINENT button on this workspace. ORDERING IN THE WEB UI ONLY -- no API or tool response is reordered by it, so setting this changes nothing an agent observes. Omitting the field leaves the stored value alone; passing an EMPTY STRING clears the preference, after which the platform offers the most complete kind the workspace has. One of 'full' (plan+apply+configure), 'plan_apply', 'configure' or 'plan'. Checked against the MERGED row, so a kind this workspace does not have is refused (422) unless the same call gives it the operation -- and conversely, turning an operation OFF is refused while this still names it, so clear it in the same call. It changes only the ORDERING: every kind the workspace offers stays available"`
		// The ansible configure operation's roots and run defaults (#1929).
		// ConfigDirectory stays a POINTER here for a different reason from
		// the booleans above and from the create tool's plain string: a PATCH
		// has to tell "leave the stored root alone" from "move it to the
		// configuration version's root", and on a workspace rooted at
		// `ansible` those are different requests. It no longer carries a
		// third state -- turning the operation off is ConfigureEnabled.
		ConfigDirectory *string  `json:"config_directory,omitempty" jsonschema:"the directory the ansible CONFIGURE operation runs in, relative to the configuration version's root: its fetch scope and the working directory both the inventory resolver and the playbook executor run from. An ordinary path, exactly like working_directory -- empty means the configuration version's ROOT and a subdirectory means rooted there. It does NOT declare whether the workspace HAS a configure operation: configure_enabled does (#1966), so this cannot turn one on or off. On an update, OMITTING it leaves the stored value alone and passing an EMPTY STRING moves the operation to the configuration version's root, which is why this is the one ansible root that still distinguishes unset from empty. Distinct from working_directory, which is the terraform/pulumi root; one repository can have both, at different directories"`
		InventoryPaths  []string `json:"inventory_paths,omitempty" jsonschema:"the ansible inventory sources, each a FILE or a DIRECTORY relative to the repository root. ORDERED -- the order IS the precedence ansible applies, so this is a list and not a set, and reordering it changes which value wins. Name the files or directories you mean rather than a parent: -i over a directory holding both production and staging MERGES them into one inventory, which is how a staging workspace ends up carrying production hosts. Pass an empty list to remove every source. Omitting the field leaves the stored list alone"`
		DefaultPlaybook *string  `json:"default_playbook,omitempty" jsonschema:"the playbook a configure run executes unless the run names another, the way vcs_ref overrides vcs_branch on a run. Relative to config_directory. Empty means the workspace has no default and every configure run must name its playbook. Pass an empty string to stop defaulting to a playbook"`
		Playbooks       []string `json:"playbooks,omitempty" jsonschema:"the playbooks a configure on this workspace may name -- an ALLOW-LIST over the playbook run option, each entry relative to config_directory. An EMPTY OR OMITTED list means NO RESTRICTION, which is what every workspace has today, so this is opt-in and setting it is what narrows the workspace. With a list set the API refuses a configure naming anything outside it (422, listing what is allowed), and default_playbook MUST be one of the entries -- a bare configure runs the default, so a default outside the list would leave the workspace unable to run its own button. Entries are stored exactly as written: nothing is trimmed or de-duplicated, and a duplicate is refused. At most 50. Omitting the field leaves the stored list alone; pass an empty list to clear it, which removes the restriction"`
		HardLimit       *string  `json:"hard_limit,omitempty" jsonschema:"a --limit NO RUN MAY ESCAPE; empty means no ceiling. Unlike default_limit, which a run replaces when it supplies its own, this is INTERSECTED with the run's limit -- narrowing is allowed, widening is not. Pass an empty string to REMOVE the ceiling, which widens every run on this workspace"`
		DefaultLimit    *string  `json:"default_limit,omitempty" jsonschema:"the default --limit for a configure run, overridable per run. Empty means the whole inventory, which is ansible's own default. This narrows which HOSTS a run touches and is the configure operation's equivalent of -target on a plan. Pass an empty string to widen a run back to the whole inventory"`
		// The host-key policy, settable here for the reason the block below
		// gives at length: this server is not an authorization boundary, so an
		// attribute a workspace read reports and this tool cannot set is an
		// asymmetry rather than a control (#2592). A plain string, where the
		// boolean it replaced needed a pointer: omitting it leaves the stored
		// value alone, and so does an explicit "" -- which costs nothing,
		// because "" is not a policy the server would have stored either way.
		SSHHostKeyPolicy string `json:"ssh_host_key_policy,omitempty" jsonschema:"move how this workspace's configure runs verify SSH host keys: strict, accept-new or off. Omitting the field leaves the stored value alone; an empty string is REFUSED rather than read as the default. strict verifies every host and refuses an unknown one, accept-new trusts a host on first contact and refuses it once its key CHANGES, off verifies nothing. strict is the default and the pre-existing behaviour, so before reaching for off consider accept-new first: it is what keeps an unpinned host reachable on a workspace that has begun declaring approved keys with terrapod_inventory_host_declare, where strict would otherwise make every unpinned address unreachable. A RUN SNAPSHOTS the policy at creation, so changing this cannot weaken a run already in flight -- while the approved keys themselves are read live, so a revocation does reach a queued run"`
		// Which ansible inventory PLUGINS this workspace permits on the runner
		// (#2033). Settable here for the reason the block below gives at
		// length: this server is not an authorization boundary, so an
		// attribute a workspace read reports and this tool cannot set is an
		// asymmetry rather than a control. Risk is signalled by the mutating
		// annotation, never by absence.
		DynamicInventoryEnabled *bool `json:"dynamic_inventory_enabled,omitempty" jsonschema:"turn ansible's auto inventory plugin -- a DECLARED plugin config, which is a YAML file carrying a top-level plugin: key -- on or off for this workspace. Omitting the field leaves the stored value alone. The API NEVER executes a plugin in either state: false makes the API refuse a plugin source BY NAME rather than resolving the other sources and reporting the short host set that results as the truth, and true makes it SKIP that source and say so per source, leaving the RUNNER to re-resolve the inventory as the authoritative answer. Independent of inventory_scripts_enabled on purpose, so declared configs can be permitted without also permitting arbitrary executables: a declared config is inspectable and names a collection that can be pinned and installed, where a script names nothing. A run SNAPSHOTS both switches at creation, so changing this cannot move the answer under a run already in flight"`
		InventoryScriptsEnabled *bool `json:"inventory_scripts_enabled,omitempty" jsonschema:"turn ansible's script inventory plugin -- an EXECUTABLE inventory script -- on or off for this workspace. Omitting the field leaves the stored value alone. The API NEVER executes a script in either state: false refuses such a source BY NAME rather than resolving partially and reporting a short host set as the truth, and true makes the API skip it, leaving the RUNNER to re-resolve and be authoritative. The STRICTER of the two switches and deliberately separate from dynamic_inventory_enabled: a script carries no config to read and nothing to pin, so permitting declared plugin configs does not imply permitting executables, and on the runner the environment is the only control because a committed script arrives executable. A run SNAPSHOTS both switches at creation"`
		// Resource sizing (#2154). Absent from this tool until #2154, so an
		// agent could read a workspace's sizing with terrapod_workspace_get and
		// not change it. That asymmetry is now closed for EVERY settable
		// workspace attribute -- see the block below for why the four that
		// were held back are no longer held back. A count is not restated
		// here, because a number in prose has no gate behind it and this
		// comment carried a stale one.
		//
		// The two PAIRS are deliberately separate, because the two containers
		// of a configure Job do different work: the orchestrator runs tofu
		// while the execution environment runs ansible against however many
		// hosts the inventory resolves to. One pair cannot size both.
		ResourceCPU      string `json:"resource_cpu,omitempty" jsonschema:"CPU request for this workspace's runner Jobs, as a Kubernetes quantity: a whole number of CPUs (1, 4) or millicores (500m). The LIMIT is twice this, computed automatically. Decimals (0.5) and decimal SI suffixes are refused (422), because the limit is 2x the request and those forms cannot be doubled -- accepting one would silently leave the limit equal to the request. Omit to leave the stored value alone"`
		ResourceMemory   string `json:"resource_memory,omitempty" jsonschema:"memory request for this workspace's runner Jobs, as a Kubernetes quantity in binary bytes (256Mi, 2Gi). Limit is 2x. Same refusals as resource_cpu"`
		EEResourceCPU    string `json:"ee_resource_cpu,omitempty" jsonschema:"CPU request for the Ansible EXECUTION ENVIRONMENT -- the sidecar container a configure run's playbooks execute in -- not the orchestrator, which resource_cpu sizes. Same quantity rules and the same 2x limit. EMPTY means this workspace takes the deployment default rather than sizing the environment itself, so passing an empty string is how a workspace rejoins that default; omitting the field leaves the stored value alone"`
		EEResourceMemory string `json:"ee_resource_memory,omitempty" jsonschema:"memory request for the Ansible execution-environment sidecar. Limit is 2x. Empty takes the deployment default. See ee_resource_cpu"`
		// The AI overrides (#2174). `ai_policy_mode` is here because the parity
		// gate demands it by NAME and refuses to let it be excused: this file's
		// own history is that attribute shipping "on three surfaces out of
		// four", and MCP was the fourth. Its two siblings come with it because
		// half a feature on a tool surface is worse than none -- an agent that
		// can set the gate but not the summary has to explain the asymmetry.
		//
		// All three are three-state strings rather than booleans: a workspace
		// may defer to the deployment rather than choosing, which is what
		// `inherit` means and what an empty value leaves alone.
		AIPolicyMode  string `json:"ai_policy_mode,omitempty" jsonschema:"this workspace's override for the AI POLICY GATE -- whether a run's plan is reviewed by a model before it may apply: enabled, disabled or inherit. inherit defers to the deployment setting, which is the default and is NOT the same as disabled. Omit to leave the stored value alone. Distinct from ai_summary_mode: the gate can BLOCK a run, the summary only describes one"`
		AISummaryMode string `json:"ai_summary_mode,omitempty" jsonschema:"this workspace's override for AI PLAN SUMMARIES -- prose describing what a plan will do, which blocks nothing: enabled, disabled or inherit. inherit defers to the deployment setting. Omit to leave the stored value alone"`
		// A POINTER, unlike the two above, and the SDK is right to make it one:
		// the modes are three-state enums where "" means "leave alone", while
		// this is free prose where "" is a real value meaning "clear what is
		// stored". A plain string could not express the difference.
		AISummaryContext *string `json:"ai_summary_context,omitempty" jsonschema:"workspace-specific facts given to the model on top of the deployment's own context -- what this estate is for, naming conventions, which resources are load-bearing. Prose, not configuration: it changes what a summary SAYS, never what a run does. A hint rather than a repository, and capped at 4000 characters. Omitting the field leaves the stored value alone; pass an EMPTY STRING to clear it"`
		// The fourteen #2174 called wire plumbing: nothing was decided against
		// them, MCP simply had no parity gate until #2175 and so drifted for as
		// long as that gate had existed. An agent could READ every one of these
		// with terrapod_workspace_get and change none, which is the asymmetry
		// worth closing -- a tool surface that reports a setting it cannot set
		// invites an agent to describe a change it is unable to make.
		//
		// The FOUR held back as judgements now ship too, and how that
		// reasoning was wrong is worth recording, because it was wrong in one
		// specific way: every reason given was a property of the SETTING --
		// debug_mode arms a credential-holding pod, auto_merge reaches the
		// repository, security_scan_enforcement is a governance gate -- and
		// not one was a property of the CALLER.
		//
		// This server is not an authorization boundary. It carries the user's
		// own token and the API applies RBAC identically whatever the client
		// is, so a user RBAC permits reaches all four through curl, the
		// provider or the UI, and a user RBAC forbids is refused at every
		// door. Withholding a property therefore protected nobody. What it
		// did do is let an agent READ a setting it could not SET, which is
		// precisely the asymmetry this whole block exists to close.
		//
		// The measurement that settles it, had anyone drawn the conclusion:
		// this same server already ships terrapod_policy_check_override,
		// terrapod_run_security_scan_override and
		// terrapod_run_ai_policy_override, every one annotated destructive. An
		// agent could already defeat a MANDATORY policy check on a blocked run
		// while being unable to edit that workspace's scan setting.
		//
		// So risk is signalled by ANNOTATION -- mutating, destructive -- never
		// by absence. A reason that would apply equally to the UI, the provider
		// and the API is an argument about the FEATURE and belongs on the
		// feature, not a reason to omit it from one client.
		//
		// Pointers where the zero value is a real request (a false, a 0, an
		// empty channel name); plain strings and slices where "" and nil mean
		// "leave the stored value alone", matching the fields above.
		AutoMerge                     *bool     `json:"auto_merge,omitempty" jsonschema:"merge the pull request once every workspace it affects has reached its required state. It fires through the VCS provider's own merge API, so the effect is on the REPOSITORY rather than on this workspace. Available in both vcs_workflow modes and most useful with apply_then_merge. Omit to leave the stored value alone"`
		AutoMergeStrategy             string    `json:"auto_merge_strategy,omitempty" jsonschema:"how auto_merge merges: merge, squash or rebase. Only meaningful with auto_merge true. Omit to leave the stored value alone"`
		DebugMode                     *bool     `json:"debug_mode,omitempty" jsonschema:"hold this workspace's FAILED runner pods open for inspection rather than letting them be cleaned up. The pod keeps the run's auth token and its decrypted tfvars for that window, so this trades an exposure window for debuggability; how long the window lasts is the deployment's call (runners.debugLingerSeconds), not the workspace's. Omit to leave the stored value alone"`
		DriftDetectionEnabled         *bool     `json:"drift_detection_enabled,omitempty" jsonschema:"whether Terrapod plans this workspace on a schedule to detect drift -- infrastructure that no longer matches the recorded state. A drift run is plan-only and never applies. Omit to leave the stored value alone"`
		DriftDetectionIntervalSeconds *int64    `json:"drift_detection_interval_seconds,omitempty" jsonschema:"how often a drift check runs, in seconds; 86400 (daily) by default. Only meaningful with drift_detection_enabled true. Omit to leave the stored value alone"`
		DriftIgnoreRules              []string  `json:"drift_ignore_rules,omitempty" jsonschema:"resource addresses or attribute paths whose drift is not reported -- for the perpetual phantom diffs a provider produces on write-only attributes. Pass an empty list to remove every rule; omitting the field leaves the stored list alone"`
		Parallelism                   int64     `json:"parallelism,omitempty" jsonschema:"the engine's -parallelism for this workspace's PLAN/APPLY runs; 10 by default, which is the engine's own. Lower it for a provider that rate-limits; raising it rarely helps and can trip API quotas. The configure phase has configure_parallelism. Omit to leave the stored value alone"`
		ConfigureParallelism          int64     `json:"configure_parallelism,omitempty" jsonschema:"how many HOSTS a configure drives at once -- ansible's forks. Separate from parallelism because the two phases run in different containers: the execution environment is sized independently of the orchestrator (ee_resource_cpu, ee_resource_memory), so one number cannot convert both allocations into load. Unset inherits parallelism, which is what every workspace did before this setting existed. Raise it for a large inventory on a well-resourced EE; note that lowering parallelism for a rate-limited provider no longer throttles the configure with it. Omit to leave the stored value alone"`
		PlanExpirySeconds             *int64    `json:"plan_expiry_seconds,omitempty" jsonschema:"how long an apply-capable plan may wait for confirmation before it is expired; unset means never, which is the default. It does NOT expire speculative plans. Omit to leave the stored value alone"`
		ScheduledConfigureEnabled     *bool     `json:"scheduled_configure_enabled,omitempty" jsonschema:"run a configure on a CRON SCHEDULE. Distinct from auto_configure_enabled, which fires on a push to config_directory: this one is the calendar. Needs scheduled_configure_cron set to do anything. Omit to leave the stored value alone"`
		ScheduledConfigureCron        *string   `json:"scheduled_configure_cron,omitempty" jsonschema:"when the scheduled configure runs, as a FIVE-FIELD cron expression read in scheduled_configure_timezone -- for example 0 2 * * 2 for 02:00 every Tuesday. Refused (422) if it does not parse, if it has six fields (a seconds-resolution schedule cannot be honoured), or if it fires more often than every 300 seconds. Stored exactly as you write it, never reformatted. Pass an EMPTY STRING to remove the schedule; omitting the field leaves the stored value alone"`
		ScheduledConfigureTimezone    *string   `json:"scheduled_configure_timezone,omitempty" jsonschema:"the IANA zone the cron expression is read in, e.g. Europe/London; UTC by default. This is what makes it a schedule rather than an interval -- 0 2 * * * in Europe/London is 02:00 there in January AND in July, which are different instants in UTC. Omit to leave the stored value alone"`
		SecurityScanEnforcement       string    `json:"security_scan_enforcement,omitempty" jsonschema:"what a security-scan finding DOES: off (do not scan at all), advisory (report and let the run continue) or enforced (hold the apply until the finding is overridden). Distinct from security_scan_severity_threshold, which decides what is REPORTED rather than what blocks. A workspace whose engine produces no Terraform plan JSON -- a pulumi one -- accepts only off, because a scanner has nothing to read there. Omit to leave the stored value alone"`
		SecurityScanEngine            string    `json:"security_scan_engine,omitempty" jsonschema:"which scanner reviews a plan: checkov or trivy. Omit to leave the stored value alone"`
		SecurityScanSeverityThreshold string    `json:"security_scan_severity_threshold,omitempty" jsonschema:"the lowest severity a scan finding must reach to be reported: critical, high, medium or low. This is what gets REPORTED, not what blocks -- security_scan_enforcement is the separate setting that decides that. Omit to leave the stored value alone"`
		SecurityScanSkipRules         []string  `json:"security_scan_skip_rules,omitempty" jsonschema:"scanner rule ids this workspace does not report, as the scanner itself names them (e.g. CKV_AWS_18). Pass an empty list to remove every skip; omitting the field leaves the stored list alone"`
		SlackChannel                  *string   `json:"slack_channel,omitempty" jsonschema:"the Slack channel this workspace's run notifications go to, overriding the deployment default. Pass an EMPTY STRING to drop back to the default; omitting the field leaves the stored value alone"`
		SlackTriggers                 *[]string `json:"slack_triggers,omitempty" jsonschema:"which run events reach this workspace's Slack channel -- any of run:needs_attention, run:completed, run:errored, run:drift_detected. Pass a list to narrow it (the usual case is dropping run:completed on an auto-applying workspace, where every merge applies and the applied messages are noise); pass an EMPTY LIST so it posts nothing; omitting the field leaves the stored value alone. A run the list excludes still threads its result under an existing approval message, so an approver never loses the follow-up"`
		SlackEnabled                  *bool     `json:"slack_enabled,omitempty" jsonschema:"whether this workspace posts to Slack at all. False silences it whatever the deployment default says, and is checked BEFORE the default -- so this, not an empty slack_channel, is how one workspace is kept quiet. Omit to leave the stored value alone"`
		TerragruntEnabled             *bool     `json:"terragrunt_enabled,omitempty" jsonschema:"run this workspace through terragrunt rather than the engine binary directly. Omit to leave the stored value alone"`
		TerragruntVersion             string    `json:"terragrunt_version,omitempty" jsonschema:"which terragrunt version this workspace runs; only meaningful with terragrunt_enabled true. Omit to leave the stored value alone"`
		TriggerPrefixes               []string  `json:"trigger_prefixes,omitempty" jsonschema:"the repository paths that make a push or pull request create a run here, each a directory prefix from the repository root. It REPLACES working_directory for the trigger decision and UNIONS with it for the fetch, so a monorepo workspace watching several directories names them all. A push touching no matching path creates no run at all. Pass an empty list to remove every prefix, which falls back to working_directory; omitting the field leaves the stored list alone"`
		VarFiles                      []string  `json:"var_files,omitempty" jsonschema:".tfvars files from the repository, applied in order, relative to the working directory. Pass an empty list to remove every one; omitting the field leaves the stored list alone"`
		VCSWorkflow                   string    `json:"vcs_workflow,omitempty" jsonschema:"when a pull request's run applies: merge_then_apply (the default -- the PR gets a speculative plan, and the apply happens after it merges) or apply_then_merge (the PR's plan is applied BEFORE the merge, which holds the workspace lock while the PR is open and is what Atlantis does). Omit to leave the stored value alone"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name: "terrapod_workspace_update",
		Description: "Update a workspace's settings. Only the fields you pass change; omitted fields are left alone. " +
			"This is a config change (the new settings apply on the workspace's next run) — it does not itself queue a run. " +
			"Which OPERATIONS the workspace has lives here as two independent booleans: plan_apply_enabled (the terraform/tofu/pulumi lifecycle) and configure_enabled (the ansible configure operation). configure_enabled=false is how you turn a configure operation off, and it leaves config_directory where it is so re-enabling resumes in the same directory; turning BOTH off is refused (422) against the resulting row. " +
			"default_run_kind moves the prominent button between them, and is refused (422) against the resulting row — so turning an operation off while it still names that operation fails, and clearing it in the same call is what you want. " +
			"The ansible configure operation's roots live here too (config_directory, inventory_paths, default_playbook, default_limit, and playbooks, which allow-lists what a configure may name) — there is no separate inventory-settings object to configure. " +
			"A configure can also run on a CRON SCHEDULE (scheduled_configure_enabled, scheduled_configure_cron, scheduled_configure_timezone), which is distinct from auto_configure_enabled: that one fires on a push to config_directory, this one on the calendar. The zone is what makes it a schedule rather than an interval. Setting playbooks non-empty requires default_playbook to be one of its entries, judged against the RESULTING row, so narrowing the list past the stored default fails unless you move the default in the same call.",
		Annotations: mutating,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in workspaceUpdateIn) (*mcp.CallToolResult, *terrapod.Workspace, error) {
		if in.WorkspaceID == "" {
			return errText("workspace_id is required"), nil, nil
		}
		version, verr := engineVersionIn(in.EngineVersion, in.TerraformVersion)
		if verr != "" {
			return errText(verr), nil, nil
		}
		ws, err := c.UpdateWorkspace(ctx, in.WorkspaceID, terrapod.UpdateWorkspaceRequest{
			Name:                        in.Name,
			ExecutionMode:               in.ExecutionMode,
			ExecutionBackend:            in.ExecutionBackend,
			EngineVersion:               version,
			AnsibleVersion:              in.AnsibleVersion,
			AnsibleExecutionEnvironment: in.AnsibleExecutionEnvironment,
			AnsibleCollections:          toSDKCollections(in.AnsibleCollections),
			AutoApplyMode:               in.AutoApplyMode,
			AgentPoolID:                 in.AgentPoolID,
			AgentPoolIDs:                in.AgentPoolIDs,
			WorkingDirectory:            in.WorkingDirectory,
			Labels:                      in.Labels,
			PulumiBindPlan:              in.PulumiBindPlan,
			OIDCAudiences:               in.OIDCAudiences,
			AllowForkPRPlans:            in.AllowForkPRPlans,
			// #1966's two. Pointers straight through, so a PATCH that
			// mentions neither sends neither and cannot disturb a stored
			// declaration. The both-false refusal is the server's, checked
			// against the merged row -- a copy here could only see the
			// payload, which is the half that cannot answer the question.
			PlanApplyEnabled:     in.PlanApplyEnabled,
			ConfigureEnabled:     in.ConfigureEnabled,
			HelmEnabled:          in.HelmEnabled,
			DefaultRunKind:       in.DefaultRunKind,
			AutoConfigureEnabled: in.AutoConfigureEnabled,
			ConfigureAfterApply:  in.ConfigureAfterApply,
			ConfigureAllHosts:    in.ConfigureAllHosts,
			// #1929's four. ConfigDirectory keeps its pointer so "leave the
			// stored root alone" stays distinguishable from "move it to the
			// configuration version's root"; a nil sends nothing, which is
			// what makes turning the operation off leave the path untouched.
			ConfigDirectory: in.ConfigDirectory,
			InventoryPaths:  in.InventoryPaths,
			DefaultPlaybook: in.DefaultPlaybook,
			// A slice straight through: nil omits the key and leaves the
			// stored list, a non-nil empty slice clears it -- the SDK's own
			// `!= nil` convention, the same one InventoryPaths uses, so no
			// pointer is needed to tell the two apart (#2527).
			Playbooks:    in.Playbooks,
			DefaultLimit: in.DefaultLimit,
			HardLimit:    in.HardLimit,
			// #2592's one. A plain string here where the boolean it replaced
			// needed a pointer, and HardLimit beside it still does: a pointer
			// exists to tell "leave it alone" from "set it to the empty value",
			// and this setting has no empty value -- the column is NOT NULL with
			// a default and the server refuses "". So empty and omitted are the
			// same request, which is the whole of what the pointer bought.
			SSHHostKeyPolicy: in.SSHHostKeyPolicy,
			// #2033's two. Pointers straight through, so a PATCH that mentions
			// neither sends neither and cannot disturb a stored switch.
			DynamicInventoryEnabled: in.DynamicInventoryEnabled,
			InventoryScriptsEnabled: in.InventoryScriptsEnabled,
			// #2154's two pairs. Plain strings, so the SDK's own `!= ""` guards
			// decide what reaches the wire -- which means an empty value cannot
			// be SENT, and clearing an EE size back to the deployment default is
			// therefore not expressible here. That is the same limitation
			// `ansible_version` has had since #2010 and the sibling fields above
			// share; a pointer for these two alone would make the tool
			// inconsistent for a case nothing has asked for yet.
			ResourceCPU:      in.ResourceCPU,
			ResourceMemory:   in.ResourceMemory,
			EEResourceCPU:    in.EEResourceCPU,
			EEResourceMemory: in.EEResourceMemory,
			AIPolicyMode:     in.AIPolicyMode,
			AISummaryMode:    in.AISummaryMode,
			AISummaryContext: in.AISummaryContext,
			// #2174's eighteen -- the fourteen it called wire plumbing plus the
			// four it had reserved as judgements. The SDK already carried every
			// one of these; the gap was only ever this tool, so each is a
			// straight pass through, typed to the SDK's own int64 so nothing
			// needs converting.
			AutoMerge:                     in.AutoMerge,
			AutoMergeStrategy:             in.AutoMergeStrategy,
			DebugMode:                     in.DebugMode,
			ScheduledConfigureEnabled:     in.ScheduledConfigureEnabled,
			ScheduledConfigureCron:        in.ScheduledConfigureCron,
			ScheduledConfigureTimezone:    in.ScheduledConfigureTimezone,
			SecurityScanEnforcement:       in.SecurityScanEnforcement,
			DriftDetectionEnabled:         in.DriftDetectionEnabled,
			DriftDetectionIntervalSeconds: in.DriftDetectionIntervalSeconds,
			DriftIgnoreRules:              in.DriftIgnoreRules,
			Parallelism:                   in.Parallelism,
			ConfigureParallelism:          in.ConfigureParallelism,
			PlanExpirySeconds:             in.PlanExpirySeconds,
			SecurityScanEngine:            in.SecurityScanEngine,
			SecurityScanSeverityThreshold: in.SecurityScanSeverityThreshold,
			SecurityScanSkipRules:         in.SecurityScanSkipRules,
			SlackChannel:                  in.SlackChannel,
			SlackTriggers:                 in.SlackTriggers,
			SlackEnabled:                  in.SlackEnabled,
			TerragruntEnabled:             in.TerragruntEnabled,
			TerragruntVersion:             in.TerragruntVersion,
			TriggerPrefixes:               in.TriggerPrefixes,
			VarFiles:                      in.VarFiles,
			VCSWorkflow:                   in.VCSWorkflow,
		})
		if err != nil {
			return errResult(err), nil, nil
		}
		return nil, ws, nil
	})

	// ── terrapod_workspace_delete ────────────────────────────────────
	type workspaceDeleteIn struct {
		WorkspaceID string `json:"workspace_id" jsonschema:"the workspace id (ws-...) to delete"`
	}
	type deleteOut struct {
		Deleted bool   `json:"deleted"`
		ID      string `json:"id"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name:        "terrapod_workspace_delete",
		Description: "Delete a workspace and its Terrapod-side records (variables, run history, state versions). This does NOT destroy the real infrastructure the state tracks — to tear that down, queue a destroy run first (terrapod_run_create is_destroy=true) and apply it. Catalog-managed workspaces are rejected (409); destroy the catalog instance instead. Confirm with the user before calling it. The state blobs outlive the delete for a limited window (default 30 days), so a platform admin can SALVAGE them with terrapod_deleted_workspace_restore — but that is a recovery operation, not an undo: it yields a NEW workspace with a new id, it comes back inert with auto-apply and VCS off, the variables and run history do not come back, and once the window passes the state is reaped for good. Do not offer the delete as something easily reversed.",
		Annotations: destructive,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in workspaceDeleteIn) (*mcp.CallToolResult, *deleteOut, error) {
		if in.WorkspaceID == "" {
			return errText("workspace_id is required"), nil, nil
		}
		if err := c.DeleteWorkspace(ctx, in.WorkspaceID); err != nil {
			return errResult(err), nil, nil
		}
		return nil, &deleteOut{Deleted: true, ID: in.WorkspaceID}, nil
	})

	// ── terrapod_variable_list ───────────────────────────────────────
	type variableListIn struct {
		WorkspaceID string `json:"workspace_id" jsonschema:"the workspace id (ws-...) whose variables to list"`
	}
	type variableListOut struct {
		Count     int                 `json:"count"`
		Variables []terrapod.Variable `json:"variables"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name:        "terrapod_variable_list",
		Description: "List a workspace's variables — EVERY category, not just terraform and env: git_http_auth, git_ssh_auth, ansible_machine_auth and ansible_vault_auth come back too. Sensitive values are masked by the server (never returned), but a row's PRESENCE is what tells you a credential of that name already exists. Read this before terrapod_variable_set, which upserts on (category, key) and would otherwise replace a working credential silently.",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in variableListIn) (*mcp.CallToolResult, variableListOut, error) {
		if in.WorkspaceID == "" {
			return errText("workspace_id is required"), variableListOut{}, nil
		}
		vars, err := c.ListAllVariables(ctx, in.WorkspaceID)
		if err != nil {
			return errResult(err), variableListOut{}, nil
		}
		return nil, variableListOut{Count: len(vars), Variables: vars}, nil
	})

	// ── terrapod_workspace_varsets ───────────────────────────────────
	type workspaceVarsetsIn struct {
		WorkspaceID string `json:"workspace_id" jsonschema:"the workspace id (ws-...) whose variable sets to list"`
	}
	type workspaceVarsetsOut struct {
		Count   int                        `json:"count"`
		Varsets []terrapod.WorkspaceVarset `json:"varsets"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name: "terrapod_workspace_varsets",
		Description: "List the variable sets applying to a workspace, and how each one came to apply " +
			"(explicit assignment, global, or matched by an assignment rule). " +
			"terrapod_variable_list shows only the workspace's own variables, so when a run sees a " +
			"variable that is not among them, it came from one of these sets.",
		Annotations: readOnly,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in workspaceVarsetsIn) (*mcp.CallToolResult, workspaceVarsetsOut, error) {
		if in.WorkspaceID == "" {
			return errText("workspace_id is required"), workspaceVarsetsOut{}, nil
		}
		sets, err := c.ListWorkspaceVarsets(ctx, in.WorkspaceID)
		if err != nil {
			return errResult(err), workspaceVarsetsOut{}, nil
		}
		return nil, workspaceVarsetsOut{Count: len(sets), Varsets: sets}, nil
	})

	// ── terrapod_variable_set ────────────────────────────────────────
	type variableSetIn struct {
		WorkspaceID   string `json:"workspace_id" jsonschema:"the workspace id (ws-...)"`
		Key           string `json:"key" jsonschema:"the variable key"`
		Value         string `json:"value,omitempty" jsonschema:"the value (empty is legal, e.g. flag-shaped env vars)"`
		Category      string `json:"category,omitempty" jsonschema:"terraform, env, git_http_auth, git_ssh_auth, ansible_machine_auth or ansible_vault_auth (default terraform); native is accepted as an equivalent name for terraform. terraform is the engine's own parameter channel -- Terraform input variables, Pulumi stack config, Ansible extra vars -- one category, delivered by whichever engine the workspace runs; Terrapod's own API calls it native, and this tool reads the compatibility surface, which calls it terraform. The other four are credential categories: the value is a JSON envelope rather than a literal, all four are always sensitive whatever you ask for, and none accepts an OpenBao/Vault value source. In the two ansible_* categories the key is the credential's NAME. For ansible_machine_auth the INVENTORY says where it is used, with a ${terrapod:<name>.<field>} placeholder the runner substitutes while rendering, so it can fill any connection variable; for ansible_vault_auth the name is also the vault ID label"`
		Structured    *bool  `json:"structured,omitempty" jsonschema:"the value is a typed expression rather than a plain string (lists/objects/numbers/bools); default false"`
		HCL           *bool  `json:"hcl,omitempty" jsonschema:"deprecated alias for structured; both are the same flag"`
		Sensitive     *bool  `json:"sensitive,omitempty" jsonschema:"mark sensitive — masked at rest and in responses; default false"`
		ApplyOnly     *bool  `json:"apply_only,omitempty" jsonschema:"withhold this variable from a plan and deliver it to an apply AND to an Ansible configure; default false. A plan executes the configuration's code, so a credential only the apply needs should not be in a plan's environment; a configure runs the repository's playbooks against real hosts, so it receives apply-only rows too. To withhold a variable from an apply as well, use configure_only instead. For a different value per phase, set TWO variables with the same key — one ordinary, one apply_only — and the apply-only one wins on an apply"`
		ConfigureOnly *bool  `json:"configure_only,omitempty" jsonschema:"withhold this variable from a plan AND from an apply, delivering it only to an Ansible configure; default false. For the fleet's own credential — an SSH private key to the estate, a become password — which nothing in a plan or an apply has any business holding. A THIRD slot rather than a variant of apply_only, because apply_only already means apply AND configure, so it cannot express withholding from an apply too. Setting both apply_only and configure_only is REFUSED by the server with a 422 rather than resolved"`
		Description   string `json:"description,omitempty" jsonschema:"optional human description"`
		ValueSource   string `json:"value_source,omitempty" jsonschema:"static (default — value is the literal) or vault, where value is a JSON reference {\"mount\":…,\"path\":…,\"field\":…} that Terrapod reads from OpenBao (or HashiCorp Vault) at run time; a vault-sourced variable is always sensitive and the secret is never stored in Terrapod. Add \"file\":{\"name\":\"gcp/adc.json\"} to the reference to deliver the secret as a file on the runner: the variable then holds the file's absolute path (usable as file(var.x), or by a tool reading a path from an env var). name defaults to the key; a relative name lands under /var/run/terrapod/files/, a name starting ~/ in the runner's home (e.g. ~/.aws/credentials). Not allowed with structured=true (or its alias hcl=true). The file's content is exactly one of: the reference's field (add \"encoding\":\"base64\" inside file to decode it to UTF-8 text); \"template\" inside file with no field, a logic-less template over the one read such as \"[default]\\naws_access_key_id = {{ access_key }}\\n\" (dotted names reach into maps; filters json, base64decode, trim, lines, indent N; _lease.ttl, _lease.renewable, _lease.expires_at when the secret has a lease; at most 16 KiB); or \"format\" inside file with no field, json or env for the whole secret, optionally narrowed by \"fields\":[...]"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name: "terrapod_variable_set",
		Description: "Set a workspace variable — creates it if the key is new, updates it in place if it exists (an upsert keyed on `key`). " +
			"category defaults to terraform; set category=env for an environment variable, git_http_auth/git_ssh_auth for private-git-module credentials, or ansible_machine_auth/ansible_vault_auth for the credentials a configure connects and decrypts with. All four credential categories take a JSON envelope and are always sensitive, and `key` means something different in each: a host or URL pattern for the two git categories, and the credential's own NAME for the two ansible ones -- for ansible_machine_auth the INVENTORY says where it is used, with a ${terrapod:<name>.<field>} placeholder the runner substitutes. Set structured=true for non-string values (lists/objects/numbers); `hcl` is its deprecated alias. " +
			"category=terraform is the right answer on EVERY engine — it is the engine's own parameter channel, not Terraform's alone. On a Pulumi workspace it becomes stack config: the key passes through verbatim (including a namespaced form such as aws:region), sensitive=true makes it a real Pulumi secret so the engine renders it as [secret] in previews and state, and structured=true sets a nested value rather than a literal dotted key. It overrides a committed Pulumi.<stack>.yaml key of the same name and leaves the rest of that file alone. " +
			"Set value_source=vault to store a reference to an OpenBao (or HashiCorp Vault) secret instead of a literal, so the secret stays in OpenBao/Vault and is read per run — an unresolvable reference fails the run rather than delivering nothing. " +
			"A reference with a \"file\" object delivers the secret as a file and the variable holds its path, for providers and tools that only read credentials from a file. " +
			"Set apply_only=true to withhold the variable from a plan and deliver it to an apply AND to an Ansible configure, so a write-capable credential is never in the environment of a plan that runs a pull request's code; a configure runs the repository's playbooks against real hosts, so it receives apply-only rows too. " +
			"Set configure_only=true for the third slot: withheld from a plan AND from an apply, delivered only to a configure — the fleet's own credential, such as an SSH private key to the estate or a become password. The two flags are mutually exclusive; setting both is refused with a 422. Returns the variable.",
		Annotations: mutating,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in variableSetIn) (*mcp.CallToolResult, *terrapod.Variable, error) {
		if in.WorkspaceID == "" || in.Key == "" {
			return errText("workspace_id and key are required"), nil, nil
		}
		category := in.Category
		if category == "" {
			category = "terraform"
		}
		// Upsert: look up (category, key); update if present, else create. A
		// NotFound on the lookup is the create path, not an error.
		//
		// The category is part of the identity (#1898). Looking up by key alone
		// found a variable in ANY category and then PATCHed it with this
		// category -- so setting category=env on a workspace that already had a
		// terraform variable of the same key silently re-categorised the
		// terraform one instead of creating the env one.
		existing, err := c.GetVariableByKey(ctx, in.WorkspaceID, category, in.Key)
		switch {
		case err == nil && existing != nil:
			v, uerr := c.UpdateVariable(ctx, in.WorkspaceID, existing.ID, terrapod.UpdateVariableRequest{
				Value:         &in.Value,
				Category:      category,
				Structured:    firstSet(in.Structured, in.HCL),
				Sensitive:     in.Sensitive,
				ApplyOnly:     in.ApplyOnly,
				ConfigureOnly: in.ConfigureOnly,
				Description:   strPtrOrNil(in.Description),
				ValueSource:   strPtrOrNil(in.ValueSource),
			})
			if uerr != nil {
				return errResult(uerr), nil, nil
			}
			return nil, v, nil
		case err != nil && !isNotFound(err):
			return errResult(err), nil, nil
		}
		v, cerr := c.CreateVariable(ctx, in.WorkspaceID, terrapod.CreateVariableRequest{
			Key:           in.Key,
			Value:         in.Value,
			Category:      category,
			Structured:    boolOrFalse(firstSet(in.Structured, in.HCL)),
			Sensitive:     boolOrFalse(in.Sensitive),
			ApplyOnly:     boolOrFalse(in.ApplyOnly),
			ConfigureOnly: boolOrFalse(in.ConfigureOnly),
			Description:   in.Description,
			ValueSource:   in.ValueSource,
		})
		if cerr != nil {
			return errResult(cerr), nil, nil
		}
		return nil, v, nil
	})

	// ── terrapod_variable_delete ─────────────────────────────────────
	type variableDeleteIn struct {
		WorkspaceID string `json:"workspace_id" jsonschema:"the workspace id (ws-...)"`
		Key         string `json:"key" jsonschema:"the variable key to delete"`
		Category    string `json:"category,omitempty" jsonschema:"which category to delete the key from (terraform, env, git_http_auth, git_ssh_auth, ansible_machine_auth, ansible_vault_auth; native is accepted for terraform). Optional: needed only when the same key exists in more than one category, which is refused rather than guessed"`
	}
	mcp.AddTool(s, &mcp.Tool{
		Name:        "terrapod_variable_delete",
		Description: "Delete a workspace variable by key. Irreversible (the value, if not sensitive, is gone) and it changes what the next run sees — confirm with the user. A variable is identified by category and key together, so if the key exists in more than one category the delete is refused and the categories listed; pass category to choose.",
		Annotations: destructive,
	}, func(ctx context.Context, _ *mcp.CallToolRequest, in variableDeleteIn) (*mcp.CallToolResult, *deleteOut, error) {
		if in.WorkspaceID == "" || in.Key == "" {
			return errText("workspace_id and key are required"), nil, nil
		}
		// A variable is identified by (category, key), so a bare key can name
		// more than one (#1898). This is a destructive tool, so an ambiguous key
		// is refused with the categories listed rather than resolved by a
		// default -- deleting the wrong variable is not recoverable, and an
		// agent that meant the other one has no way to tell afterwards.
		all, err := c.ListVariables(ctx, in.WorkspaceID)
		if err != nil {
			return errResult(err), nil, nil
		}
		var matches []terrapod.Variable
		for _, v := range all {
			// SameCategory, not ==: the SDK folds `terraform`, `native` and the
			// retired `pulumi_config` onto one category, and ListVariables reads
			// the native surface, so `v.Category` is `native`. An agent passing
			// the primary documented spelling `terraform` -- which this tool's
			// own field description tells it to -- matched nothing under `==`,
			// and the tool answered "not found" for a variable that is plainly
			// there (#2715). The provider has always used the helper; this was
			// the one consumer comparing by hand.
			if v.Key == in.Key && (in.Category == "" || terrapod.SameCategory(v.Category, in.Category)) {
				matches = append(matches, v)
			}
		}
		switch {
		case len(matches) == 0:
			return errResult(&terrapod.NotFoundError{Resource: "variable", ID: in.Key}), nil, nil
		case len(matches) > 1:
			cats := make([]string, 0, len(matches))
			for _, v := range matches {
				cats = append(cats, v.Category)
			}
			return errText(fmt.Sprintf(
				"%q names %d variables on this workspace, in categories: %s. "+
					"Pass category to say which one to delete.",
				in.Key, len(matches), strings.Join(cats, ", "))), nil, nil
		}
		existing := matches[0]
		if err := c.DeleteVariable(ctx, in.WorkspaceID, existing.ID); err != nil {
			return errResult(err), nil, nil
		}
		return nil, &deleteOut{Deleted: true, ID: existing.ID}, nil
	})
}

// isNotFound reports whether err is a go-terrapod not-found (the upsert
// create-path signal), without conflating it with auth/other errors.
func isNotFound(err error) bool {
	var nf *terrapod.NotFoundError
	return errors.As(err, &nf)
}

func boolOrFalse(b *bool) bool { return b != nil && *b }

func strPtrOrNil(s string) *string {
	if s == "" {
		return nil
	}
	return &s
}

// firstSet prefers the new name and falls back to its deprecated alias, so an
// agent written against either keeps working (#1435).
func firstSet(preferred, fallback *bool) *bool {
	if preferred != nil {
		return preferred
	}
	return fallback
}

// toSDKCollections converts the tool input to the SDK shape, nil for absent so
// the key is omitted and the stored list is left alone.
func toSDKCollections(in []ansibleCollectionInput) []terrapod.AnsibleCollection {
	if in == nil {
		return nil
	}
	out := make([]terrapod.AnsibleCollection, 0, len(in))
	for _, c := range in {
		out = append(out, terrapod.AnsibleCollection{Name: c.Name, Version: c.Version})
	}
	return out
}
