package workspace

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strconv"
	"strings"

	"github.com/hashicorp/terraform-plugin-framework/attr"
	"github.com/hashicorp/terraform-plugin-framework/diag"
	"github.com/hashicorp/terraform-plugin-framework/path"
	"github.com/hashicorp/terraform-plugin-framework/resource"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema/boolplanmodifier"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema/int64planmodifier"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema/listplanmodifier"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema/mapplanmodifier"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema/planmodifier"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema/setplanmodifier"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema/stringdefault"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema/stringplanmodifier"
	"github.com/hashicorp/terraform-plugin-framework/schema/validator"
	"github.com/hashicorp/terraform-plugin-framework/types"

	terrapod "github.com/mattrobinsonsre/terrapod/go-terrapod"
	"github.com/mattrobinsonsre/terrapod/provider/internal/client"
	"github.com/mattrobinsonsre/terrapod/provider/internal/planmods"
	"github.com/mattrobinsonsre/terrapod/provider/internal/validators"
)

var (
	_ resource.Resource                   = &workspaceResource{}
	_ resource.ResourceWithImportState    = &workspaceResource{}
	_ resource.ResourceWithValidateConfig = &workspaceResource{}
)

// workspaceResource holds two clients during the provider's migration to
// go-terrapod (#347). Workspace CRUD uses the new typed methods on `tc`;
// the remote-state-consumers helpers below still use `client` because
// they live outside the workspaces resource and migrate in a later pass
// alongside the standalone terrapod_remote_state_consumer resource. Once
// both have migrated, the `client` field disappears.
type workspaceResource struct {
	client *client.Client
	tc     *terrapod.Client
}

// NewResource returns a new workspace resource.
func NewResource() resource.Resource {
	return &workspaceResource{}
}

func (r *workspaceResource) Metadata(_ context.Context, req resource.MetadataRequest, resp *resource.MetadataResponse) {
	resp.TypeName = req.ProviderTypeName + "_workspace"
}

// ValidateConfig rejects a config that sets both agent-pool attributes, or that
// disagrees with itself about the engine version.
//
// The server returns 422 for the same combinations (#1085, #1559); catching them
// at plan time turns an apply-time failure into an error the operator sees
// before anything is sent.
func (r *workspaceResource) ValidateConfig(ctx context.Context, req resource.ValidateConfigRequest, resp *resource.ValidateConfigResponse) {
	var m workspaceModel
	resp.Diagnostics.Append(req.Config.Get(ctx, &m)...)
	if resp.Diagnostics.HasError() {
		return
	}
	if !m.AgentPoolID.IsNull() && !m.AgentPoolIDs.IsNull() {
		resp.Diagnostics.AddError(
			"Conflicting agent pool attributes",
			"Set either agent_pool_id or agent_pool_ids, not both. agent_pool_id assigns a "+
				"single pool (replacing any set); agent_pool_ids assigns the whole set.",
		)
	}
	validateEngineVersionPair(m.EngineVersion, m.TerraformVersion, resp)
	validateOperationsPair(m.PlanApplyEnabled, m.ConfigureEnabled, m.HelmEnabled, resp)
	validatePlaybookAllowList(m.Playbooks, m.DefaultPlaybook, resp)
}

// validatePlaybookAllowList errors when a config's `playbooks` allow-list and
// its `default_playbook` contradict each other (#2527).
//
// Two rules, and both are about the PAIR rather than either attribute:
//
//   - a non-empty list must contain the default, because a bare Configure runs
//     the default and the server refuses a run whose playbook is outside the
//     list — a workspace whose own button cannot be pressed;
//   - a non-empty list needs a default at all, for the same reason.
//
// The server enforces both at the write boundary with a 422, so this catches
// nothing the API would let through. What it buys is WHEN: a typo in either
// attribute fails before Terraform has planned anything, rather than after it
// has decided to change a workspace.
//
// Note what this refuses that the server would accept: a config that sets
// `playbooks` and leaves `default_playbook` to a value the server already
// holds. That is deliberate — the two are one declaration, and an allow-list
// whose default lives somewhere this configuration cannot see is exactly the
// pair that goes wrong silently. The error says how to resolve it.
//
// Every skip below is an UNKNOWN, never a null. An unknown comes from an
// interpolation that has not resolved yet, so the pair is not decidable here
// and the API's 422 is the backstop; a null is a decision the practitioner
// made and is checked.
func validatePlaybookAllowList(playbooks types.List, def types.String, resp *resource.ValidateConfigResponse) {
	if playbooks.IsNull() || playbooks.IsUnknown() {
		return
	}
	els := playbooks.Elements()
	if len(els) == 0 {
		// The open state: an empty list allow-lists nothing and keeps today's
		// free-text behaviour, so there is no pair to contradict.
		return
	}
	allowed := make([]string, 0, len(els))
	for _, e := range els {
		s, ok := e.(types.String)
		if !ok || s.IsUnknown() {
			// One unresolved entry makes the whole membership question
			// undecidable: the default might be the value it resolves to.
			return
		}
		allowed = append(allowed, s.ValueString())
	}
	if def.IsUnknown() {
		return
	}
	quoted := make([]string, 0, len(allowed))
	for _, a := range allowed {
		quoted = append(quoted, strconv.Quote(a))
	}
	list := strings.Join(quoted, ", ")

	if def.IsNull() || def.ValueString() == "" {
		resp.Diagnostics.AddError(
			"playbooks allow-list has no default_playbook",
			"This configuration sets `playbooks` but leaves `default_playbook` empty, "+
				"so a bare Configure — one whose run options name no playbook — would "+
				"have no playbook to run. Set `default_playbook` to one of "+list+
				", or set `playbooks = []` to allow any playbook.",
		)
		return
	}
	if !slices.Contains(allowed, def.ValueString()) {
		resp.Diagnostics.AddError(
			"default_playbook is not in playbooks",
			"`default_playbook` is "+strconv.Quote(def.ValueString())+", which is not "+
				"one of the playbooks this workspace allows: "+list+". A bare Configure "+
				"runs the default, so the default has to be allowed. Correct whichever "+
				"of the two is wrong, or set `playbooks = []` to allow any playbook.",
		)
	}
}

// validateOperationsPair errors when a config turns BOTH operations off
// (#1966).
//
// Two independent booleans permit one combination nobody wants: a workspace
// that can never produce a run. The server refuses it too — against the merged
// row, which is the authority, because only the server knows what the other
// boolean currently holds. This catches the subset that is decidable from the
// configuration alone, and the precedent is `validateEngineVersionPair` above:
// catching it at plan is the difference between an error before Terraform
// decides anything and one after it has already planned.
//
// Both must be KNOWN and false. An unknown or omitted attribute is not a
// declaration — it plans as prior state or takes the server's default — so
// erroring on one would refuse `plan_apply_enabled = false` on a workspace
// whose `configure_enabled` the server already holds as true.
// validateOperationsPair errors when a config declares no operations at all.
//
// Three booleans since #2939, and the name is kept: a rename would be churn in
// every call site for a function whose job has not changed. Any attribute that
// is null or unknown short-circuits, because the stored value then decides and
// only the server can see it -- the all-false refusal lives there too, against
// the merged row.
func validateOperationsPair(
	planApply, configure, helm types.Bool, resp *resource.ValidateConfigResponse,
) {
	for _, declared := range []types.Bool{planApply, configure, helm} {
		if declared.IsNull() || declared.IsUnknown() {
			return
		}
	}
	if !planApply.ValueBool() && !configure.ValueBool() && !helm.ValueBool() {
		resp.Diagnostics.AddError(
			"Workspace declares no operations",
			"This configuration sets `plan_apply_enabled`, `configure_enabled` and "+
				"`helm_enabled` all to false, which leaves the workspace with nothing it "+
				"can run. Enable at least one. To park a workspace without removing it, "+
				"set `locked = true` instead — that is reversible and keeps its "+
				"operations declared.",
		)
	}
}

// validateEngineVersionPair errors when a config sets `engine_version` and
// `terraform_version` to different values (#1559).
//
// They are one version under two names, so a config that disagrees with itself
// has a bug. The server refuses the pair too, but that is apply-time; catching
// it at plan is the difference between an error before Terraform decides
// anything and one after it has already planned.
func validateEngineVersionPair(engine, terraform types.String, resp *resource.ValidateConfigResponse) {
	if engine.IsNull() || engine.IsUnknown() {
		return
	}
	if terraform.IsNull() || terraform.IsUnknown() {
		return
	}
	if engine.ValueString() != terraform.ValueString() {
		resp.Diagnostics.AddError(
			"engine_version and terraform_version disagree",
			"`engine_version` and `terraform_version` are the same version under two "+
				"names, and this configuration sets them to different values. Set only "+
				"`engine_version` — `terraform_version` is its deprecated alias.",
		)
	}
}

// unmanagedCollections are the Optional+Computed collection attributes whose
// plan value falls back to prior state when the config omits them
// (`UseStateForUnknown`). That fallback is deliberate — the server may hold a
// value this config does not manage, set through the UI or the bulk-update
// endpoint, and clobbering it on every apply would be worse. The cost is that
// *removing* the attribute from a config is indistinguishable from never having
// declared it, so it plans as no-change and the server-side value survives
// (#1091). ModifyPlan below makes that visible rather than silent.
// `empty` is the literal that clears the attribute, which differs by shape —
// `[]` for a list, `{}` for the map of lists that oidc_audiences is. It is
// carried here rather than derived because both the warning and the
// description guard have to name the one a practitioner can actually write.
var unmanagedCollections = []struct {
	name  string
	empty string
	value func(*workspaceModel) attr.Value
}{
	{"agent_pool_ids", "[]", func(m *workspaceModel) attr.Value { return m.AgentPoolIDs }},
	{"var_files", "[]", func(m *workspaceModel) attr.Value { return m.VarFiles }},
	{"trigger_prefixes", "[]", func(m *workspaceModel) attr.Value { return m.TriggerPrefixes }},
	{"drift_ignore_rules", "[]", func(m *workspaceModel) attr.Value { return m.DriftIgnoreRules }},
	{"security_scan_skip_rules", "[]", func(m *workspaceModel) attr.Value { return m.SecurityScanSkipRules }},
	{"inventory_paths", "[]", func(m *workspaceModel) attr.Value { return m.InventoryPaths }},
	{"playbooks", "[]", func(m *workspaceModel) attr.Value { return m.Playbooks }},
	{"oidc_audiences", "{}", func(m *workspaceModel) attr.Value { return m.OIDCAudiences }},
}

// ansibleCollectionModel carries the tfsdk tags ListValueFrom reflects over.
// The SDK's own terrapod.AnsibleCollection has json tags only, and reflection
// over it would not find the attribute names.
type ansibleCollectionModel struct {
	Name    types.String `tfsdk:"name"`
	Version types.String `tfsdk:"version"`
}

// ansibleCollectionsForRequest converts planned state to the SDK shape, or nil
// when the practitioner left the attribute out entirely.
//
// A nil return and an empty slice mean different things on the wire: nil omits
// the key and leaves the stored list alone, `[]` clears it. That is the same
// rule inventory_paths follows.
func ansibleCollectionsForRequest(blocks []ansibleCollectionModel) []terrapod.AnsibleCollection {
	// NON-NIL even when empty, deliberately. go-terrapod gates the payload key
	// on `req.AnsibleCollections != nil`, so a nil slice omits the key and an
	// empty one sends `[]` -- and sending `[]` is what "no blocks written" has
	// to mean now the three-state list is gone (#2681).
	out := make([]terrapod.AnsibleCollection, 0, len(blocks))
	for _, b := range blocks {
		entry := terrapod.AnsibleCollection{Name: b.Name.ValueString()}
		if !b.Version.IsNull() && !b.Version.IsUnknown() && b.Version.ValueString() != "" {
			entry.Version = b.Version.ValueString()
		}
		out = append(out, entry)
	}
	return out
}

// playbooksForRequest converts the planned allow-list to the SDK shape, or nil
// when the practitioner left the attribute out entirely (#2527).
//
// Same nil-versus-empty rule as inventory_paths and the collections above, and
// here it carries the whole of the feature's opt-out: nil omits the key and
// leaves the stored list alone, a non-nil `[]` clears it and restores the open
// state in which any playbook may run. Stored byte for byte — no trimming, no
// de-duplication, no sort — because the server returns this list verbatim and
// state has to equal what was planned.
func playbooksForRequest(l types.List) []string {
	if l.IsNull() || l.IsUnknown() {
		return nil
	}
	out := make([]string, 0, len(l.Elements()))
	for _, v := range l.Elements() {
		out = append(out, v.(types.String).ValueString())
	}
	return out
}

// ansibleCollectionsToState converts the API's answer back into state.
//
// An absent version becomes NULL rather than "": the practitioner wrote no
// version, and storing an empty string would show a diff on every plan against
// a configuration that still writes none.
func ansibleCollectionsToState(entries []terrapod.AnsibleCollection) []ansibleCollectionModel {
	if len(entries) == 0 {
		// nil, not an empty slice: the framework reads both as "no blocks", and
		// nil is what a configuration writing none produces, so a round trip is
		// byte-identical either way round.
		return nil
	}
	models := make([]ansibleCollectionModel, 0, len(entries))
	for _, e := range entries {
		m := ansibleCollectionModel{Name: types.StringValue(e.Name), Version: types.StringNull()}
		if e.Version != "" {
			m.Version = types.StringValue(e.Version)
		}
		models = append(models, m)
	}
	return models
}

// agentPoolIDsForRequest returns the pool set to put on the wire, or nil when it
// must be omitted (#1094).
//
// The server rejects a request carrying BOTH `agent-pool-id` and
// `agent-pool-ids` (422), and the singular already means "this one pool,
// replacing any existing set" — so when the singular is set, it travels alone.
//
// The guard cannot live in ValidateConfig. `agent_pool_ids` is Optional+Computed
// with UseStateForUnknown, so a config that omits it still gets a KNOWN,
// non-null planned value: the prior state. Updating a workspace that had a pool
// set therefore populated both fields and 422'd every time, while create (no
// prior state, so the plan value is unknown) worked. In the *configuration* only
// the singular is set — the collision is manufactured from state at
// request-build time, which is the only place it can be caught.
func agentPoolIDsForRequest(poolID types.String, poolIDs types.List) []string {
	if !poolID.IsNull() || poolIDs.IsNull() || poolIDs.IsUnknown() {
		return nil
	}
	out := make([]string, 0, len(poolIDs.Elements()))
	for _, v := range poolIDs.Elements() {
		out = append(out, v.(types.String).ValueString())
	}
	return out
}

// onlyPool reports whether a pool-set list holds exactly the one given pool —
// the case where a singular `agent_pool_id` config genuinely manages the set.
func onlyPool(v attr.Value, id string) bool {
	l, ok := v.(types.List)
	if !ok || l.IsNull() || l.IsUnknown() || len(l.Elements()) != 1 {
		return false
	}
	s, ok := l.Elements()[0].(types.String)
	return ok && s.ValueString() == id
}

// derivedNames is every Computed attribute whose value the SERVER derives from
// a configurable one, with the attributes it is derived from (#2110).
//
// A ledger, so `TestEveryDerivedNameIsGuarded` can check it against the schema
// rather than anyone having to remember. `agent_pool_name` shipped unguarded
// while the schema comment beside it listed the attribute as safe for
// `UseStateForUnknown` -- with the invariant "only changes when agent_pool_id
// changes", which is a statement of the bug rather than of stability.
var derivedNames = []planmods.Derived{
	// The pool name follows whichever of the two the config uses to assign
	// pools, so both are sources.
	{Name: "agent_pool_name", Sources: []string{"agent_pool_id", "agent_pool_ids"}},
	{Name: "vcs_connection_name", Sources: []string{"vcs_connection_id"}},
}

// poolSetSize reports how many pools a pool-set list holds, or 0 when it is
// null, unknown or not a list. It answers the question `onlyPool` cannot: that
// one conflates "holds more than the configured pool" with "holds one DIFFERENT
// pool", and only the first drops anything (#2110).
func poolSetSize(v attr.Value) int {
	l, ok := v.(types.List)
	if !ok || l.IsNull() || l.IsUnknown() {
		return 0
	}
	return len(l.Elements())
}

// hasElements reports whether a collection attribute holds at least one
// element. Both shapes in unmanagedCollections are covered: a list, and the map
// of lists that oidc_audiences is (#1901). A null, unknown or empty collection
// is not "a value the config is not managing", so none of them warn.
func hasElements(v attr.Value) bool {
	switch c := v.(type) {
	case types.List:
		return !c.IsNull() && !c.IsUnknown() && len(c.Elements()) > 0
	case types.Map:
		return !c.IsNull() && !c.IsUnknown() && len(c.Elements()) > 0
	default:
		return false
	}
}

// audienceMapForRequest converts a planned oidc_audiences map into the wire
// shape, returning nil when the attribute must be omitted from the request
// entirely (#1901).
//
// nil and an empty map are different instructions and both have to survive the
// trip. nil means "the configuration does not mention this attribute, leave the
// server's value alone"; an explicit `{}` is how a workspace drops every
// override and falls back to the deployment's audience catalogue. go-terrapod
// sends the attribute on `!= nil`, so collapsing the two here would make the
// opt-out a silent no-op — the shape of bug that leaves a workspace minting
// after an operator removed every audience.
func audienceMapForRequest(m types.Map) map[string][]string {
	if m.IsNull() || m.IsUnknown() {
		return nil
	}
	out := make(map[string][]string, len(m.Elements()))
	for k, v := range m.Elements() {
		l, ok := v.(types.List)
		if !ok || l.IsNull() || l.IsUnknown() {
			// Send the key with no audiences rather than dropping it. The
			// server refuses an empty list (422) because "none for this target"
			// is said by REMOVING the key, and its own error names the key —
			// which is more use than silently omitting what the config wrote.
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

// ownedAudiences narrows the server's MERGED oidc-audiences down to the keys
// this configuration owns (#1901).
//
// This attribute's read is wider than its write: the server merges the
// workspace's override over a deployment-wide audience catalogue and returns
// the result, so keys the practitioner never configured come back too. Writing
// that whole map into state would do two bad things at once — promote every
// inherited entry into a workspace override on the next apply, and make the
// planned value (the configuration's own map) disagree with the applied value
// (the merged map), which Terraform core reports as "Provider produced
// inconsistent result after apply" and which re-running never fixes.
//
// So the configuration decides WHICH keys are the practitioner's and the server
// decides their VALUES. That is the AWS provider's `tags` behaviour when
// provider-level `default_tags` is set: `tags` holds what the resource itself
// declared, and the merged view lives elsewhere — here, the terrapod_workspace
// data source, which has no plan to be consistent with.
//
// The accepted cost, which `tags` has lived with for years: an inherited entry
// and one set out-of-band (the UI, the bulk-update endpoint) are
// indistinguishable from here, so neither is adopted into state. ModifyPlan's
// #1091 warning still covers the case that matters — keys this configuration
// declared once and has since removed.
func ownedAudiences(ctx context.Context, owned types.Map, merged map[string][]string) (types.Map, diag.Diagnostics) {
	var diags diag.Diagnostics
	// Null means the configuration does not manage the attribute at all;
	// Unknown is what a create with no prior state plans. Either way nothing is
	// owned, so state records nothing rather than adopting the deployment's
	// catalogue — and a null state keeps the next plan from diffing against a
	// null config.
	if owned.IsNull() || owned.IsUnknown() {
		return types.MapNull(audienceElemType), diags
	}
	out := make(map[string][]string, len(owned.Elements()))
	for k := range owned.Elements() {
		// A key the merge does not answer is left OUT rather than written back
		// as empty. Terraform core then fails the apply with "inconsistent
		// result", which is the honest outcome: the server took the write and
		// did not store it.
		if v, ok := merged[k]; ok {
			out[k] = v
		}
	}
	val, d := types.MapValueFrom(ctx, audienceElemType, out)
	diags.Append(d...)
	return val, diags
}

// ModifyPlan warns when the workspace holds a value for an Optional+Computed
// collection that the configuration does not declare (#1091).
//
// Terraform would otherwise report "no changes" while the config and the remote
// object genuinely disagree — the shape that bites is deleting a `var_files`
// line to retire a tfvars file, reading the empty plan as confirmation, and
// deleting the file while the workspace still passes `-var-file` for it.
//
// This is a warning rather than a real diff on purpose. The framework cannot
// tell "removed from config" from "never in config": both arrive here as a null
// config value over a state value the read-back populated from the server.
// Planning a clear would therefore also clear values legitimately managed
// out-of-band — and, worse, would do it on the first plan after upgrading the
// provider, silently. A warning costs nothing and cannot destroy anything.
func (r *workspaceResource) ModifyPlan(ctx context.Context, req resource.ModifyPlanRequest, resp *resource.ModifyPlanResponse) {
	// Nothing to compare on create (no prior state) or destroy (no plan).
	if req.State.Raw.IsNull() || req.Plan.Raw.IsNull() {
		return
	}
	var cfg, state workspaceModel
	resp.Diagnostics.Append(req.Config.Get(ctx, &cfg)...)
	resp.Diagnostics.Append(req.State.Get(ctx, &state)...)
	if resp.Diagnostics.HasError() {
		return
	}

	// `storage_location` is create-only: the API refuses an update that changes
	// it, because nothing moves a workspace's existing objects between buckets.
	//
	// Refused HERE rather than left to the apply, and rather than modelled as
	// RequiresReplace. The apply-time 422 arrives after a plan the operator has
	// already approved and says nothing about which attribute; RequiresReplace
	// would instead show a plan that DESTROYS a workspace holding live state,
	// for someone whose intent was to move data. #2547's own position is that
	// moving is "a later, explicit copy-and-verify operation", so neither
	// outcome is what they asked for and the honest answer is to say so at plan
	// time.
	//
	// Compared only when the configuration declares it, so removing the
	// attribute is not read as "change it to null" -- that would refuse a plan
	// for a workspace whose location is simply no longer managed here, which is
	// the shape the `agent_pool_id` warning below exists for.
	if !cfg.StorageLocation.IsNull() && !state.StorageLocation.IsNull() &&
		cfg.StorageLocation.ValueString() != state.StorageLocation.ValueString() {
		resp.Diagnostics.AddAttributeError(
			path.Root("storage_location"),
			"storage_location cannot be changed after the workspace is created",
			"The workspace's objects -- its state, plans, logs, configuration versions "+
				"and inventory -- are held in `"+state.StorageLocation.ValueString()+
				"`, and this configuration sets `"+cfg.StorageLocation.ValueString()+
				"`. Nothing moves them between locations, so the API refuses the change.\n\n"+
				"To hold a workspace's data elsewhere, create a new workspace in that "+
				"location. Restore `storage_location = \""+state.StorageLocation.ValueString()+
				"\"` to plan this one again.",
		)
		return
	}
	for _, a := range unmanagedCollections {
		// `agent_pool_ids` reads back the set that `agent_pool_id` assigns, so a
		// config using the singular IS managing it — as long as the set is
		// exactly the one pool it names. When the workspace holds MORE pools
		// than that, the config does not manage the extras and the apply will
		// drop them (the singular replaces the whole set), so that case must
		// still warn. Exempting it unconditionally suppressed the warning in
		// precisely the situation it exists for (#1094).
		if a.name == "agent_pool_ids" && !cfg.AgentPoolID.IsNull() {
			if onlyPool(state.AgentPoolIDs, cfg.AgentPoolID.ValueString()) {
				continue
			}
			// The apply is about to replace the set, so the planned value must
			// NOT be the prior state that UseStateForUnknown supplied — the
			// framework would compare [A,B] against the applied [A] and fail
			// with "Provider produced inconsistent result after apply: element 1
			// has vanished". Mark it unknown so the read-back is authoritative.
			resp.Diagnostics.Append(
				resp.Plan.SetAttribute(ctx, path.Root("agent_pool_ids"),
					types.ListUnknown(types.StringType))...,
			)
			// The WARNING is narrower than the unknown marking above, and
			// conflating the two was the bug (#2110). `!onlyPool` is true in two
			// situations: the workspace holds more pools than the one
			// configured, and the workspace holds one DIFFERENT pool. Only the
			// first drops anything -- a 1->1 move of pool replaces a set of one
			// with a set of one -- so warning on the second told an operator
			// their workspace "runs on several agent pools" when it ran on
			// exactly one, about a change that loses nothing.
			//
			// The unknown marking still applies to both, because the set
			// genuinely changes either way.
			if poolSetSize(state.AgentPoolIDs) > 1 {
				resp.Diagnostics.AddAttributeWarning(
					path.Root("agent_pool_id"),
					"Applying agent_pool_id will drop the workspace's other agent pools",
					"The workspace runs on several agent pools, but this configuration sets the "+
						"singular `agent_pool_id`, which replaces the whole set with that one "+
						"pool. Terraform reports no change to `agent_pool_ids` because the "+
						"configuration does not declare it.\n\n"+
						"To keep the set, use `agent_pool_ids = [...]` instead. Losing pools "+
						"reduces this workspace to a single point of execution failure.",
				)
			}
			continue
		}
		if !a.value(&cfg).IsNull() || !hasElements(a.value(&state)) {
			continue
		}
		resp.Diagnostics.AddAttributeWarning(
			path.Root(a.name),
			"Workspace has "+a.name+" that this configuration does not manage",
			"The workspace has a non-empty `"+a.name+"` but the configuration does not "+
				"declare it, so Terraform will report no changes and the existing value "+
				"will be left in place.\n\n"+
				"If you removed `"+a.name+"` from the configuration intending to clear it, "+
				"set `"+a.name+" = "+a.empty+"` instead — omitting the attribute means \"leave "+
				"alone\", not \"clear\".\n\n"+
				"If the value is managed outside Terraform (the UI or the bulk-update "+
				"endpoint), this warning is expected; declare the attribute explicitly to "+
				"silence it.",
		)
	}

	// A Computed name derived from a configurable id must not be promised from
	// state on an apply that changes that id (#2110). Last, so it sees the
	// planned values the loop above may have altered.
	//
	// This is the whole of the class, derived rather than listed --
	// `TestEveryDerivedNameIsGuarded` walks the schema for Computed,
	// non-configurable, UseStateForUnknown attributes whose name is an
	// `<x>_name` beside a configurable `<x>_id`, and fails if one is missing
	// here. `agent_pool_name` shipped unguarded while the resource's own
	// safe-list named it as safe.
	planmods.UnknownStringWhenSourceChanges(ctx, req, resp, derivedNames)
}

func (r *workspaceResource) Schema(_ context.Context, _ resource.SchemaRequest, resp *resource.SchemaResponse) {
	resp.Schema = schema.Schema{
		Description: "Manages a Terrapod workspace.",
		Attributes: map[string]schema.Attribute{
			"id": schema.StringAttribute{
				Description: "The workspace ID (e.g. ws-abc123).",
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"name": schema.StringAttribute{
				Description: "The workspace name.",
				Required:    true,
			},
			"execution_mode": schema.StringAttribute{
				Description: "Execution mode: local or agent.",
				Optional:    true,
				Computed:    true,
				Default:     stringdefault.StaticString("local"),
			},
			// One setting, not two (#2503). The `auto_apply` boolean that used
			// to sit here was this setting's projection, and carrying both let a
			// configuration state a contradiction -- an explicit
			// `auto_apply = false` beside `auto_apply_mode = "always"` -- which
			// the server resolved towards MORE automation and then failed on,
			// with "Provider produced inconsistent result after apply", once the
			// workspace had already been changed. With one attribute the
			// contradiction cannot be written down.
			//
			// A configuration that still names the boolean gets Terraform's own
			// "An argument named auto_apply is not expected here" at plan time,
			// before any request is made; a state that still carries it is
			// ignored on read, because the framework skips prior-state fields
			// the current schema does not define.
			"auto_apply_mode": schema.StringAttribute{
				Description: "Conditional auto-apply: `never`, `always`, `create` (apply only plans that add resources) or `create_update` (also allow in-place updates). `create` and `create_update` never apply a plan that destroys or replaces a resource — that is left for a human. Optional + Computed with no default, so a configuration that does not set it inherits whatever the workspace has and never drifts.",
				Optional:    true,
				Computed:    true,
			},
			// Optional+Computed with no default, like auto_apply_mode above: a
			// config that never mentions it inherits the server value (false) and
			// never drifts.
			"pulumi_bind_plan": schema.BoolAttribute{
				Description: "Pulumi workspaces only: bind the update to the approved preview " +
					"(`preview --save-plan` then `up --plan`). Off by default, which runs a plain " +
					"`pulumi up`. Rests on Pulumi update plans, still experimental upstream. " +
					"Setting it true on any other engine is rejected.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"execution_backend": schema.StringAttribute{
				Description: "Which binary runs a Terraform-engine workspace: `terraform` or " +
					"`tofu`. Defaults to `terraform`. This is a choice WITHIN the Terraform " +
					"engine — Pulumi has one binary, so the attribute has no meaning on a " +
					"`pulumi` workspace and is left to the server there rather than defaulted.",
				Optional: true,
				Computed: true,
				// Not a `Default`: the default depends on `engine`, which a
				// default cannot see. See execution_backend.go.
				PlanModifiers: []planmodifier.String{
					engineAwareBackendDefault{},
				},
			},
			"engine": schema.StringAttribute{
				Description: "The execution engine family this workspace belongs to " +
					"(\"terraform\" by default, or another engine the deployment " +
					"enables). Distinct from execution_backend, which picks the " +
					"binary within the Terraform engine. Changing it replaces the " +
					"workspace.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.String{
					// Identity, not configuration: the engine decides which tool
					// runs against real infrastructure, and no in-place update can
					// carry a workspace's state from one engine to another.
					//
					// IfConfigured, not the bare RequiresReplace: the attribute is
					// Optional+Computed, so on every workspace whose config omits
					// it the value comes from state. A plain RequiresReplace can
					// read that as a change and propose destroying live
					// infrastructure for an attribute nobody set.
					stringplanmodifier.RequiresReplaceIfConfigured(),
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"storage_location": schema.StringAttribute{
				Description: "The named object store holding THIS workspace's own objects " +
					"— its state, plans, logs, configuration versions and inventory. " +
					"Omit it for the deployment's default store, which is every workspace " +
					"unless an operator has configured `storage.locations`. Read the valid " +
					"names from the `terrapod_storage_locations` data source; never set " +
					"`\"default\"`, which is the absence of a location rather than a " +
					"location and is refused. **Cannot be changed after the workspace is " +
					"created** — nothing moves existing objects between buckets, so a change " +
					"is refused at plan time rather than proposing to destroy the workspace.",
				Optional: true,
				// Optional ONLY, deliberately. The server never supplies a value
				// the operator did not set, so there is no unknown to resolve and
				// nothing for `UseStateForUnknown` to do -- and that modifier
				// belongs only on Computed-only attributes whose value cannot
				// change as a side effect of the apply (see the v0.35.5 note
				// further down). Computed here would also make an omitted
				// attribute read its value from state, which is how a plain
				// RequiresReplace comes to propose destroying live infrastructure
				// for a field nobody set.
				//
				// No RequiresReplace either, which IS what `engine` uses for the
				// same "cannot change in place" reason. Changing an engine means a
				// different KIND of workspace, so replacement is honest there;
				// changing a storage location means "move my data", and #2547 says
				// plainly that moving is "a later, explicit copy-and-verify
				// operation". A plan proposing to destroy a workspace holding live
				// state would be a destructive misreading of that intent, so
				// ModifyPlan refuses instead.
			},
			"engine_version": schema.StringAttribute{
				Description: "The version of the engine this workspace runs — OpenTofu or " +
					"Terraform, or Pulumi. A partial version like `1.12` means the latest " +
					"`1.12.*`; no HCL constraint operators.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"terraform_version": schema.StringAttribute{
				Description: "The Terraform/OpenTofu version to use. Superseded by " +
					"`engine_version`, which is the same version named for the fact that a " +
					"workspace may run an engine other than Terraform.",
				DeprecationMessage: "Use `engine_version` instead. `terraform_version` continues " +
					"to work and the API will accept it indefinitely, since the terraform CLI " +
					"tooling sends that name; only the provider attribute is deprecated.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"terragrunt_enabled": schema.BoolAttribute{
				Description: "Wrap tofu/terraform with terragrunt for agent-mode runs. See https://terrapod.dev for the agent-mode limitations.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"terragrunt_version": schema.StringAttribute{
				Description: "The terragrunt CLI version to use when terragrunt_enabled is true. Partial versions (e.g. \"1.0\") are resolved by the binary cache. Defaults to \"1.0\".",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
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
				Description: "One of the deployment's OWN execution environments, by label " +
					"— `rhel8-hardened`, say. Overrides `ansible_version` outright, so a " +
					"workspace carrying this ignores its line entirely. A label rather " +
					"than an image reference, so a workspace cannot name an arbitrary " +
					"image and so the whole estate can be re-pointed in one place. " +
					"Available labels come from the " +
					"`terrapod_ansible_execution_environments` data source; naming one " +
					"the deployment has not configured is refused at apply with a 422. " +
					"Leave unset to run the built-in image for `ansible_version`, which " +
					"is the ordinary case.",
				// Optional alone, NOT Optional+Computed like its neighbours: the
				// server returns "" when no label is set, and there is no value
				// for it to supply. Marking it Computed would put "" into state
				// against a null config and diff for ever.
				Optional: true,
			},
			"plan_apply_enabled": schema.BoolAttribute{
				MarkdownDescription: "Whether this workspace has the plan/apply operation — " +
					"the terraform, OpenTofu or Pulumi half. **Defaults to true**, so a " +
					"workspace that says nothing about its operations behaves exactly as " +
					"every workspace did before this attribute existed. Setting it false " +
					"makes the workspace configure-only. **A workspace with both " +
					"`plan_apply_enabled` and `configure_enabled` false is refused (422)**: " +
					"it could never produce a run, and `locked` is the reversible way to " +
					"park a workspace.",
				// Optional+Computed with UseStateForUnknown, following
				// `working_directory` and every other settable scalar here.
				// Optional alone would plan an omitted attribute as null while
				// the server answers with a concrete `true`, which is the
				// "inconsistent result after apply" shape. A schema Default of
				// true would be worse than wrong: it would make the provider's
				// idea of the default authoritative over the server's, send
				// `plan-apply-enabled` on every create nobody asked for, and
				// drift silently if the server's default ever moved.
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"configure_enabled": schema.BoolAttribute{
				MarkdownDescription: "Whether this workspace has the ansible configure " +
					"operation. **Defaults to false**, so configure is opt-in and no " +
					"existing workspace gains an operation by upgrading. This is what " +
					"declares the operation — not the presence of a `config_directory`, " +
					"which is now an ordinary path whose empty value means the " +
					"configuration version's root. **A workspace with both " +
					"`configure_enabled` and `plan_apply_enabled` false is refused (422).**",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"helm_enabled": schema.BoolAttribute{
				MarkdownDescription: "Whether this workspace has the Helm " +
					"compare/deploy phase pair. **Defaults to false**, so it is " +
					"opt-in and no existing workspace gains an operation by " +
					"upgrading. One attribute for two phases: `compare` renders the " +
					"declared charts and diffs them against the live cluster, " +
					"changing nothing, and `deploy` applies that comparison once it " +
					"has been approved at a second review gate — so a compare with " +
					"no deploy is a diff nobody can act on, and a deploy with no " +
					"compare is unreviewed convergence. Independent of " +
					"`plan_apply_enabled` and `configure_enabled`, so a workspace " +
					"may declare any combination; **all three false is refused " +
					"(422)**. The phase order is plan, apply, configure, compare, " +
					"deploy — the compare follows a configure rather than preceding " +
					"it, because a gap-filling configure can be a prerequisite of a " +
					"deploy.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"default_run_kind": schema.StringAttribute{
				MarkdownDescription: "Which run kind gets the prominent button on " +
					"this workspace. ORDERING IN THE UI ONLY -- no API response is " +
					"reordered by it. One of `full` " +
					"(plan + apply + configure), `plan_apply`, `configure` or `plan`. " +
					"**Omitted or empty means no preference**, and the platform " +
					"offers the most complete kind the workspace has — usually what " +
					"you want. Set it where the everyday action is not the biggest " +
					"one: a workspace whose Terraform half only maintains the Ansible " +
					"inventory, applying unattended and never configuring after an " +
					"apply, wants `configure` here. **Refused (422) when it names an " +
					"operation the workspace does not have** — `configure` needs " +
					"`configure_enabled` and `full` needs both — rather than being " +
					"stored and ignored, so declare the operation in the same " +
					"configuration. It changes only the ORDERING: every kind the " +
					"workspace offers stays available, and a caller whose role " +
					"cannot run the preferred kind falls back to the usual order.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"auto_configure_enabled": schema.BoolAttribute{
				MarkdownDescription: "Whether a push that changes this workspace's " +
					"ansible config root queues a configure. **Defaults to false.** " +
					"The run uses `default_playbook` and `default_limit`, because a " +
					"push carries no run options — which is also what bounds it: a " +
					"workspace whose `default_limit` names a canary group cannot be " +
					"made to fire wider by a git push. Needs `configure_enabled`; " +
					"without it the setting is inert.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"configure_after_apply": schema.BoolAttribute{
				MarkdownDescription: "Whether an apply on this workspace is followed " +
					"by a configure **on the same run**. **Defaults to false.** It is " +
					"a workspace setting rather than a per-run option because the " +
					"`terraform`/`tofu` CLI cannot pass one, and keeping the configure " +
					"attached to the run is what lets a remote execution keep " +
					"streaming through it. The hosts still come from the inventory and " +
					"the limit from `default_limit` — the apply decides only *when*. " +
					"A **destroy** apply never chains a configure.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"configure_all_hosts": schema.BoolAttribute{
				MarkdownDescription: "Whether a **derived** configure — one an inventory change or an apply produced, rather than one somebody asked for with a limit — targets **every** host rather than only the hosts that changed. **Defaults to false**, which narrows.\n\nNarrowing is conditioned on what justifies breadth: new playbook or role code has to reach every host, while a changed *host* is no reason to touch the others. So a derived configure narrows when the ansible code under `config_directory` is unchanged since the last successful configure, and goes wide when it moved. This flag is the override and it **widens** — a flag someone forgets leaves them configuring more, not less.",
				Optional:            true,
				Computed:            true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			// Scheduled configure (#2538): a cron schedule as a third way a
			// configure starts, beside a push and an apply. All three are
			// Optional+Computed with UseStateForUnknown, the shape every
			// workspace setting beside them has: the server holds a default the
			// configuration need not state, so omitting one means "leave alone"
			// rather than "force null" (#684).
			//
			// The two strings are read back VERBATIM because the server stores
			// them verbatim -- it validates the cron and refuses what it cannot
			// honour, and normalises nothing. That is what makes reading the
			// server's answer back safe here: an attribute whose value the
			// server rewrites cannot be Optional+Computed over the rewritten
			// value, because the plan would then disagree with the result and
			// the apply would fail with "Provider produced inconsistent result
			// after apply".
			"scheduled_configure_enabled": schema.BoolAttribute{
				MarkdownDescription: "Whether this workspace runs a configure on a **cron schedule**. " +
					"**Defaults to false.** Needs `configure_enabled`, and needs a non-empty " +
					"`scheduled_configure_cron`; with either missing the setting is inert. " +
					"Like a push-triggered configure the scheduled run carries no run options — " +
					"it is `default_playbook` against `default_limit`, which is what bounds it.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"scheduled_configure_cron": schema.StringAttribute{
				MarkdownDescription: "The schedule, as a **five-field** cron expression — " +
					"`minute hour day-of-month month day-of-week`, for example `0 2 * * 2` for " +
					"02:00 every Tuesday. **Defaults to the empty string, which is no schedule** " +
					"whatever `scheduled_configure_enabled` holds.\n\n" +
					"Stored exactly as written: a schedule has several spellings and the server " +
					"normalises none of them, so the value reads back as the configuration set it. " +
					"A **six-field** expression is refused rather than read as seconds-resolution, " +
					"and so is anything firing more often than the deployment's minimum interval — " +
					"a configure takes minutes to hours.\n\n" +
					"Omitting this attribute leaves any existing server-side value untouched; set " +
					"`scheduled_configure_cron = \"\"` to remove the schedule.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"scheduled_configure_timezone": schema.StringAttribute{
				MarkdownDescription: "The IANA time zone `scheduled_configure_cron` is read in — " +
					"`Europe/London`, `America/New_York`. **Defaults to `UTC`.** Naming a real zone " +
					"rather than an offset is what keeps an overnight schedule overnight across a " +
					"daylight-saving change.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"ssh_host_key_policy": schema.StringAttribute{
				MarkdownDescription: "How a configure **verifies the SSH host keys** of the hosts it targets: `strict`, `accept-new` or `off`. **Defaults to `strict`**, and that default is the behaviour that already existed rather than a new restriction — ansible's own `HOST_KEY_CHECKING` defaults on, so first contact with an unseen host already failed closed with `Host key verification failed`.\n\nThese are OpenSSH's `StrictHostKeyChecking` behaviours rather than ansible's boolean flag, and the middle one is the point:\n\n- `strict` — a host must already be approved. Verifies every host, refuses an unknown one.\n- `accept-new` — trust a host on **first contact**, refuse it if its key later **changes**. **Ansible cannot express this at all**, and it is what a growing fleet wants: approved keys are verified strictly while a host nobody has pinned yet is still reachable. Without it, declaring one approved key with `terrapod_inventory_host_keys` makes every unpinned **address** in that inventory unreachable, because `ssh_args` is process-wide.\n- `off` — verify nothing.\n\nThe policy rides the run's own SSH anchor, which **nothing in the inventory can override**. That is a deliberate change from the `ansible_host_key_checking` boolean this replaced, which was emitted as a group variable precisely so a host variable could beat it — the only per-host exception available when the choice was all-or-nothing. `accept-new` is what makes that override unnecessary, so losing it is a trade rather than a regression: the mixed case is now expressible on the workspace.",
				Optional:            true,
				Computed:            true,
				// Plan-time, so a value OpenSSH does not define is refused
				// before anything is applied rather than by the server's 422
				// mid-apply. The set cannot move underneath us, which is what
				// makes checking it here safe -- see the validator.
				Validators: []validator.String{validators.SSHHostKeyPolicy{}},
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"dynamic_inventory_enabled": schema.BoolAttribute{
				MarkdownDescription: "Whether ansible's `auto` inventory plugin — a **declared plugin config**, a YAML file with a top-level `plugin:` key — may run, and it runs **on the runner**. **Defaults to false.** The API never executes a plugin in either state; what this decides is what becomes of such a source when an inventory is resolved.\n\nOff, a plugin source is **refused by name** rather than resolving partially — a short host set read as the truth is the failure the inventory surface exists to prevent. On, the API **skips** it and says so per source, and the **runner re-resolves the inventory and is authoritative** for the hosts a configure reaches.\n\nSeparate from `inventory_scripts_enabled` so declared plugin configs can be permitted without also permitting arbitrary executables.",
				Optional:            true,
				Computed:            true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"inventory_scripts_enabled": schema.BoolAttribute{
				MarkdownDescription: "Whether ansible's `script` inventory plugin — an **executable inventory script** — may run, and it runs **on the runner**. **Defaults to false**, and the API never executes one in either state.\n\nOff, a script source is **refused by name** rather than resolving partially. On, the API **skips** it and the **runner re-resolves and is authoritative**.\n\nThe stricter half of the pair, and separate from `dynamic_inventory_enabled` for that reason: a declared plugin config names a collection that can be pinned and installed, a script names nothing — so an operator can take declared configs without permitting arbitrary executables.",
				Optional:            true,
				Computed:            true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"config_directory": schema.StringAttribute{
				MarkdownDescription: "Repository-root-relative directory the ansible " +
					"configure operation runs in: its fetch scope and the working " +
					"directory the inventory resolver and the playbook executor both run " +
					"from. **Defaults to the empty string, which is the configuration " +
					"version's root** — exactly what an empty `working_directory` means. " +
					"It does not decide whether the workspace *has* a configure " +
					"operation; `configure_enabled` does (#1966). Omitting this attribute " +
					"leaves any existing server-side value untouched rather than resetting " +
					"it to the root; set `config_directory = \"\"` to move it back to the " +
					"top of the repository.",
				// Optional+Computed with UseStateForUnknown, the shape
				// `working_directory` has always had and the one #1966 moves
				// this attribute to. It was Optional-only while null meant "no
				// configure operation": that third state is `configure_enabled`
				// now, the column is non-nullable, and the server refuses a
				// JSON null outright.
				//
				// Optional-only here would be the defect this change could
				// most easily ship. A practitioner who omits the attribute
				// plans null; the server stores and returns ""; the read-back
				// disagrees with the plan and EVERY apply of EVERY workspace
				// that does not set it fails with "Provider produced
				// inconsistent result after apply". Sending "" for a null
				// config instead cannot rescue it either -- the read would
				// then have to map "" back to null, which breaks the
				// practitioner who writes `config_directory = ""` explicitly.
				// Computed is the only shape that satisfies both.
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"inventory_paths": schema.ListAttribute{
				ElementType: types.StringType,
				Description: "Inventory sources, each a file or a directory relative to the " +
					"repository root. **Ordered — the order is the precedence ansible " +
					"applies**, so this is a list and not a set. Name the files or " +
					"directories you mean rather than a parent: `-i` over a directory " +
					"containing both `production` and `staging` merges them into one " +
					"inventory. Omitting this attribute leaves any existing server-side " +
					"value untouched — it does not clear it; set `inventory_paths = []` to clear.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.List{
					listplanmodifier.UseStateForUnknown(),
				},
			},
			"playbooks": schema.ListAttribute{
				ElementType: types.StringType,
				Description: "The playbooks a configure run on this workspace may name, " +
					"each relative to `config_directory`. An **allow-list**: the server " +
					"refuses a run whose playbook is outside it, and the UI offers these " +
					"as a select rather than a text box. The EMPTY list is the open " +
					"state — any playbook is allowed — so the attribute is opt-in and " +
					"every workspace that does not set it is unaffected. A non-empty " +
					"list must contain `default_playbook`, because a bare Configure runs " +
					"the default. Omitting this attribute leaves any existing " +
					"server-side value untouched — it does not clear it; set " +
					"`playbooks = []` to clear.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.List{
					listplanmodifier.UseStateForUnknown(),
				},
			},
			"default_playbook": schema.StringAttribute{
				Description: "The playbook a configure run executes unless the run names " +
					"another, the way `vcs_ref` overrides `vcs_branch` on a run. Relative " +
					"to `config_directory`. Empty means the workspace has no default and " +
					"every configure run must name its playbook. When `playbooks` is " +
					"non-empty this must be one of its entries.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"hard_limit": schema.StringAttribute{
				Description: "A `--limit` no run may escape; empty means no ceiling. " +
					"Distinct from `default_limit`, which a run REPLACES when it supplies " +
					"its own: this one is intersected with whatever limit the run ends up " +
					"with, so a run may narrow within it and none may widen past it. It " +
					"also bounds what a resolved-inventory read returns for the workspace.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"default_limit": schema.StringAttribute{
				Description: "The default `--limit` for a configure run, overridable per " +
					"run. Empty means the whole inventory, which is ansible's own default. " +
					"This narrows which hosts a run touches and is the configure " +
					"operation's equivalent of `-target` on a terraform plan.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"working_directory": schema.StringAttribute{
				Description: "Working directory relative to the repo root.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"parallelism": schema.Int64Attribute{
				Description: "How many operations the engine performs at once in the " +
					"PLAN/APPLY phase (-parallelism for terraform/tofu, --parallel for " +
					"Pulumi). Defaults to 10, terraform's own default. Raise it for a large " +
					"state on a well-resourced runner; lower " +
					"it to stay inside a provider's rate limit. The configure phase has " +
					"`configure_parallelism`.",
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.Int64{
					int64planmodifier.UseStateForUnknown(),
				},
			},
			"configure_parallelism": schema.Int64Attribute{
				Description: "How many HOSTS a configure drives at once (ansible's forks). " +
					"Separate from `parallelism`, which sizes the plan/apply phase, because " +
					"the two run in different containers: `ee_resource_cpu`/`_memory` size the " +
					"execution environment independently of the orchestrator, so one number " +
					"cannot convert both allocations into load. Unset inherits `parallelism`, " +
					"which is what every workspace did before this existed. Raise it for a large " +
					"inventory on a well-resourced EE; lowering `parallelism` for a rate-limited " +
					"provider no longer throttles the configure with it.",
				Optional: true,
			},
			"resource_cpu": schema.StringAttribute{
				Description: "CPU request for runner Jobs (K8s format, e.g. '1').",
				Optional:    true,
				Computed:    true,
				Default:     stringdefault.StaticString("1"),
			},
			"resource_memory": schema.StringAttribute{
				Description: "Memory request for runner Jobs (K8s format, e.g. '2Gi').",
				Optional:    true,
				Computed:    true,
				Default:     stringdefault.StaticString("2Gi"),
			},
			// NO `Default` on these two, unlike the pair above: `""` is a real
			// value meaning "take the deployment default", and a
			// StaticString default would make it impossible to express. The
			// server returns what is stored without substituting, so
			// Optional+Computed with UseStateForUnknown is the shape --
			// matching `ansible_version`.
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
			"labels": schema.MapAttribute{
				Description: "Labels for RBAC evaluation (key-value pairs).",
				Optional:    true,
				ElementType: types.StringType,
			},
			"vcs_repo_url": schema.StringAttribute{
				Description: "Git HTTPS URL for VCS integration.",
				Optional:    true, Computed: true, PlanModifiers: []planmodifier.String{stringplanmodifier.UseStateForUnknown()},
			},
			"vcs_branch": schema.StringAttribute{
				Description: "Branch to track (empty = repo default).",
				Optional:    true, Computed: true, PlanModifiers: []planmodifier.String{stringplanmodifier.UseStateForUnknown()},
			},
			"vcs_connection_id": schema.StringAttribute{
				Description: "VCS connection ID (e.g. vcs-abc123).",
				Optional:    true, Computed: true, PlanModifiers: []planmodifier.String{stringplanmodifier.UseStateForUnknown()},
			},
			"vcs_workflow": schema.StringAttribute{
				Description: "VCS workflow mode: `merge_then_apply` (default, TFE/HCP standard) or `apply_then_merge` (Atlantis-style; PR runs are full plan-and-apply that wait on a `terrapod apply` comment). Apply-then-merge requires a VCS connection and is incompatible with auto-applying, so `auto_apply_mode` must be `never`.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"auto_merge": schema.BoolAttribute{
				Description: "If true, Terrapod merges the PR/MR after a successful apply (subject to branch protection). Default: false.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"auto_merge_strategy": schema.StringAttribute{
				Description: "Merge strategy for auto-merge: `merge` (default), `squash`, or `rebase`.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"agent_pool_id": schema.StringAttribute{
				Description: "Agent pool ID for agent execution mode. Assigns exactly one pool, replacing any existing set — use `agent_pool_ids` to assign several. Reads back as element 0 of the set. Conflicts with `agent_pool_ids`.",
				// Optional + Computed, same #684 rationale as agent_pool_ids: the
				// server ALWAYS answers this attribute with element 0 of the pool
				// set (tfe_v2.py, "a projection, NOT a preference"). So a config
				// that assigns pools via the plural and omits this one plans null
				// and applies "apool-<first>" — "inconsistent result after apply",
				// which aborts the create outright. Computed lets the server own it.
				Optional: true,
				Computed: true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"agent_pool_names": schema.ListAttribute{
				Description: "Read-only. The pools' names, positionally matching `agent_pool_ids` — served so a consumer can render a pool without fetching the whole pool list just to turn ids into labels.",
				Computed:    true,
				ElementType: types.StringType,
			},
			"agent_pool_ids": schema.ListAttribute{
				Description: "Agent pools this workspace's runs may execute on (#1085). The set is flat: a queued run is offered to every pool at once and whichever pool has a live listener claims it first, so losing one pool does not stop the workspace. There is no primary and no ordering preference. `agent_pool_id` reads back as element 0. Conflicts with `agent_pool_id`. Omitting this attribute leaves any existing server-side value untouched — it does not clear it; set `agent_pool_ids = []` to clear.",
				// Optional + Computed with UseStateForUnknown — same rationale as
				// drift_ignore_rules (#684): the server may hold a set this config
				// doesn't manage (assigned via the UI or bulk-update), so omitting
				// it means "leave alone", not "clear".
				Optional:    true,
				Computed:    true,
				ElementType: types.StringType,
				PlanModifiers: []planmodifier.List{
					listplanmodifier.UseStateForUnknown(),
				},
			},
			"var_files": schema.ListAttribute{
				Description: "List of .tfvars file paths passed as -var-file arguments to plan/apply. Omitting this attribute leaves any existing server-side value untouched — it does not clear it; set `var_files = []` to clear.",
				// Optional + Computed with UseStateForUnknown — same rationale as
				// drift_ignore_rules (#684): tolerate a server-held value the
				// config doesn't set. Set `= []` to clear.
				Optional:    true,
				Computed:    true,
				ElementType: types.StringType,
				PlanModifiers: []planmodifier.List{
					listplanmodifier.UseStateForUnknown(),
				},
			},
			"trigger_prefixes": schema.ListAttribute{
				Description: "Repo-root-relative directories to include in the sparse VCS fetch in addition to `working_directory`. Required when the workspace's terraform crosses directory boundaries via relative module sources (`module \"foo\" { source = \"../foo\" }`) — sparse-checkout cone mode includes parents of the listed directories but NOT siblings, so the referenced sibling must be declared here or the runner will error with `Unable to evaluate directory symlink`. Omitting this attribute leaves any existing server-side value untouched — it does not clear it; set `trigger_prefixes = []` to clear.",
				Optional:    true,
				Computed:    true,
				ElementType: types.StringType,
				PlanModifiers: []planmodifier.List{
					listplanmodifier.UseStateForUnknown(),
				},
			},
			"drift_ignore_rules": schema.ListAttribute{
				Description: "Glob-aware patterns suppressed by the drift-result classifier (#482). Each entry is a Terraform resource address optionally suffixed with a dotted attribute path; `*` matches zero or more non-`.` characters (so it can span `[N]` indices but not segment boundaries), and `[*]` matches any bracketed index. A bare address with no attribute suffix silences any change to that resource — including destroys — so use carefully. Examples: `aws_iam_role.foo.tags.Environment`, `aws_autoscaling_group.workers[*].desired_capacity`, `module.eks*.argocd_cluster.*.config.tls_client_config.ca_data`, `aws_iam_role.foo`. Empty list (the default) means classic drift behaviour: every plan diff counts. Affects drift-detection runs only — regular plan/apply is untouched. Omitting this attribute leaves any existing server-side value untouched — it does not clear it; set `drift_ignore_rules = []` to clear.",
				// Optional + Computed: the server may hold a value this config
				// doesn't set (e.g. set out-of-band via the bulk-update endpoint),
				// so omitting it must mean "leave alone" (plan = unknown), not
				// "force null" — otherwise the read-back's non-null value fails
				// the framework's "inconsistent result after apply" check (#684).
				// Set `= []` to explicitly clear.
				Optional:    true,
				Computed:    true,
				ElementType: types.StringType,
				PlanModifiers: []planmodifier.List{
					listplanmodifier.UseStateForUnknown(),
				},
			},
			"drift_detection_enabled": schema.BoolAttribute{
				Description: "Enable drift detection for this workspace. Defaults to true for VCS-connected workspaces, false otherwise.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"drift_detection_interval_seconds": schema.Int64Attribute{
				Description: "Interval in seconds between drift detection checks.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.Int64{
					int64planmodifier.UseStateForUnknown(),
				},
			},
			// Security-scan (Checkov/Trivy IaC misconfig scanning, #1036). All four
			// are Optional+Computed with UseStateForUnknown for the same reason as
			// drift_ignore_rules (#684): the server holds defaults the config need
			// not set, so omitting one means "leave alone", not "force null".
			"security_scan_enforcement": schema.StringAttribute{
				Description: "IaC security-scan enforcement: `off` (skip), `advisory` (scan, never block — the default), or `enforced` (a failed/errored scan blocks apply until fixed or overridden).",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"security_scan_engine": schema.StringAttribute{
				Description: "Which scanner(s) run: `checkov` (default), `trivy`, or `both` (union of findings, deduped).",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"security_scan_severity_threshold": schema.StringAttribute{
				Description: "Lowest finding severity that counts as a failure: `critical`, `high` (default), `medium`, or `low`.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"security_scan_skip_rules": schema.ListAttribute{
				Description: "Scanner rule-ids to suppress (Checkov `CKV_*` / Trivy `AVD-*`). Empty list (default) skips nothing. Omitting this attribute leaves any existing server-side value untouched — it does not clear it; set `security_scan_skip_rules = []` to clear.",
				Optional:    true,
				Computed:    true,
				ElementType: types.StringType,
				PlanModifiers: []planmodifier.List{
					listplanmodifier.UseStateForUnknown(),
				},
			},
			"oidc_audiences": schema.MapAttribute{
				Description: "Per-provider-configuration audiences a run's identity token is minted for, and this workspace's cloud identity override (#1901). A key is the provider configuration the token is for, exactly as written in a `provider` block — `aws`, `vault`, or `aws.west` for one aliased configuration; the alias is part of the key, not a nested structure. The value is always a list, even for a single audience: a list of several is a deliberate \"these are interchangeable for this target\" statement, and some targets refuse a multi-valued `aud` outright. Each audience is an opaque string the federation target itself names — whatever your cloud's or secret store's trust configuration expects — and Terrapod stores it verbatim; nothing here is specific to any one cloud. Terrapod mints one OIDC JWT per key and the runner writes it to a file; which provider reads that file, and what it does with it, is your own provider configuration.\n\nThis attribute is an OVERRIDE over the deployment's own audience catalogue, so it holds only the keys you set here — a key the deployment supplies and this configuration does not is used by the workspace but is deliberately not recorded in state, exactly as the AWS provider's `tags` does not absorb `default_tags`. Read the effective merged set from the `terrapod_workspace` data source. Say \"no audiences for this target\" by REMOVING the key, which falls back to the deployment value; an empty list under a key is refused. At most 10 keys, 10 audiences each, 255 characters per audience. A token audienced for two targets is replayable between them, so name only the targets this workspace federates to. Omitting this attribute leaves any existing server-side value untouched — it does not clear it; set `oidc_audiences = {}` to clear every override, which falls the workspace back to the deployment catalogue alone.",
				Optional:    true,
				Computed:    true,
				ElementType: audienceElemType,
				// Plan-time, so an empty list is refused before anything is
				// applied rather than by the server's 422 mid-apply.
				Validators: []validator.Map{audienceListsAreNonEmpty{}},
				PlanModifiers: []planmodifier.Map{
					mapplanmodifier.UseStateForUnknown(),
				},
			},
			"plan_expiry_seconds": schema.Int64Attribute{
				Description: "Per-workspace plan expiry TTL in seconds (#646). An apply-capable planned run older than this is auto-discarded and must be re-planned. Unset / 0 = disabled (the default).",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.Int64{
					int64planmodifier.UseStateForUnknown(),
				},
			},
			"debug_mode": schema.BoolAttribute{
				Description: "Hold this workspace's failed runner pods open so they can be exec'd into. A failed run's container is normally terminated immediately, which is exactly when you want to look inside it. How long a pod lingers is the deployment's `runners.debugLingerSeconds`, not this resource's — the pod keeps the run's credentials for that window.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"allow_fork_pr_plans": schema.BoolAttribute{
				Description: "Give a pull request opened from a fork a speculative plan. Defaults to false: that plan runs the pull request author's code against this workspace's whole credential set — env variables, secret-manager-resolved values, minted git credentials and the runner Job's cloud workload identity — and a fork author cannot merge, so it is the only path by which their code ever reaches those credentials (GHSA-gp5w-76rw-c452). Pull requests opened from branches within the repository itself are unaffected and always plan; turn this on only for a workspace holding nothing worth taking, such as one backing a public module repository.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"ai_summary_mode": schema.StringAttribute{
				Description: "Per-workspace AI plan-summary opt-in (#401). One of \"default\" (follow the deployment's global `ai_summary.enabled` setting), \"enabled\" (always summarise this workspace's plans), or \"disabled\" (never summarise — overrides global). Defaults to \"default\".",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"ai_policy_mode": schema.StringAttribute{
				Description: "Per-workspace override for the AI policy gate (#1766). One of \"default\", \"enabled\", or \"disabled\". Note the asymmetry: \"disabled\" opts out of an *advisory* verdict only — a **mandatory** gate ignores it, because a fleet-wide blocking control any workspace admin could switch off would not be a control. Defaults to \"default\".",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"ai_summary_context": schema.StringAttribute{
				Description: "Workspace-specific facts appended to the AI summariser's prompt (#401). Additive to the deployment-wide fleet context. Use to flag blast-radius concerns or domain knowledge the model should weigh when describing changes for this workspace. Max 4000 characters.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"slack_channel": schema.StringAttribute{
				Description: "Slack channel this workspace's run notifications post to (#556). **Empty means this workspace INHERITS the deployment-wide `slack.default_channel` (#2885) — it does not mean silence.** To silence one workspace whatever the deployment default says, set `slack_enabled = false`. Read `effective_slack_channel` for the channel that actually applies and `slack_channel_source` for why. Requires the Slack app to be enabled server-side.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"slack_triggers": schema.ListAttribute{
				Description: "Which run events reach this workspace's Slack channel (#2865). Valid entries: `run:needs_attention`, `run:completed`, `run:errored`, `run:drift_detected`. Three states, all reachable: OMIT the attribute (or set `= null`) and the workspace INHERITS the deployment-wide `slack.default_triggers`; set `slack_triggers = []` and it posts NOTHING; name events and it posts exactly those. Read `effective_slack_triggers` for the resolved set. Note the asymmetry with `slack_channel`, which carries its inherit marker in-band as the empty string: `[]` is a real thing to say about a list, so it cannot double as \"unset\" and the inherit marker has to be null.",
				// Optional WITHOUT Computed, and deliberately unlike var_files,
				// trigger_prefixes and the rest of unmanagedCollections -- see
				// the model field's comment. In short: null is a MEANING here
				// (inherit), not an absence, and Optional+Computed cannot tell
				// `= null` from omitted, so that meaning would be unsayable.
				//
				// The cost, stated because it is the mirror of what those
				// attributes buy: a value set out of band through the UI or the
				// bulk-update endpoint IS clobbered on the next apply. That is
				// the correct reading of a declarative config whose attribute
				// means "inherit" rather than "I do not manage this".
				//
				// No client-side OneOf validator over the four events, against
				// the instinct and following validators.SSHHostKeyPolicy's own
				// stated test: the question is whether the set can move
				// underneath us. OpenSSH has three host-key behaviours and
				// three is all there are; Terrapod's run events are Terrapod's
				// own and a fifth is entirely plausible, so a validator here
				// would start refusing values the server had begun accepting.
				// The server's 422 names the valid set and is the authority.
				Optional:    true,
				ElementType: types.StringType,
			},
			"slack_enabled": schema.BoolAttribute{
				Description: "Per-workspace Slack off switch (#2885). Defaults to true. `false` silences this workspace whatever `slack.default_channel` says — the switch is checked FIRST, so a deployment default cannot override it: an operator who silences one workspace has said something more specific than the default. This is how a workspace goes quiet; clearing `slack_channel` only falls it back to the default.",
				Optional:    true,
				Computed:    true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"effective_slack_channel": schema.StringAttribute{
				Description: "**Read-only.** The channel this workspace actually posts to: its own `slack_channel`, else the deployment's `slack.default_channel`, else empty. Empty means nothing is delivered — read `slack_channel_source` to find out which of the three reasons applies.",
				Computed:    true,
			},
			"effective_slack_triggers": schema.ListAttribute{
				Description: "**Read-only.** The resolved run events this workspace posts, after `slack_triggers` falls back to `slack.default_triggers`. **Always the concrete set**, so it can be used without re-deriving the two-level rule: an empty list means nothing posts and a four-element list means everything does, however it got there. Whether anything narrowed it is a different question, and `slack_triggers` being null is what answers it.",
				Computed:    true,
				ElementType: types.StringType,
			},
			"slack_channel_source": schema.StringAttribute{
				Description: "**Read-only.** Why `effective_slack_channel` is what it is: `workspace` (this workspace names its own), `default` (it inherits `slack.default_channel`), `disabled` (`slack_enabled = false`, so nothing is delivered) or `unset` (neither names one). The attribute that makes \"why did my runs go quiet\" answerable — an empty effective channel is otherwise indistinguishable between a cleared workspace value, the switch being off, and a default nobody set.",
				Computed:    true,
			},
			"remote_state_consumers": schema.SetAttribute{
				Description: "Workspace IDs authorized to read this workspace's state via `terraform_remote_state` (#344). Optional + Computed: leave null to opt out of managing the set here (server side is left intact — useful when consumers are managed via standalone `terrapod_remote_state_consumer` resources elsewhere). Set to `[]` to explicitly remove all consumers. **Do not mix this attribute with standalone `terrapod_remote_state_consumer` resources targeting the same producer** — the two will drift on every plan and fight each other. Mutations require admin/write on this (producer) workspace; a consumer team cannot self-grant.",
				Optional:    true,
				Computed:    true,
				ElementType: types.StringType,
				PlanModifiers: []planmodifier.Set{
					setplanmodifier.UseStateForUnknown(),
				},
			},

			// Read-only
			"owner_email": schema.StringAttribute{
				Description: "Email of the workspace owner.",
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			// `UseStateForUnknown` ONLY belongs on Computed-only attrs
			// whose value definitely does NOT change as a side effect of
			// the apply. v0.35.5 applied it everywhere and broke apply
			// on every workspace because the server-volatile timestamps
			// (updated_at ticks on every PATCH; vcs_last_polled_at ticks
			// on every poll cycle) produced plan-vs-apply-time mismatches
			// → terraform-plugin-framework's consistency check aborted.
			//
			// Safe-for-UseStateForUnknown set (each field's invariant):
			//   created_at         — immutable after creation
			//   owner_email        — only the platform admin can change; PATCH never does
			//   state_diverged     — only set/cleared by a state upload pathway; not by PATCH
			//
			// Safe ONLY BECAUSE ModifyPlan marks them unknown when their source
			// changes (#2110). These two are derived from a configurable id, so
			// they DO change as a side effect of the applies that change it --
			// which is the very thing the rule above excludes. They were listed
			// in the safe set above with the invariant "only changes when
			// <x>_id changes", which reads as a stability argument and is
			// actually a statement of the bug: `UseStateForUnknown` then planned
			// the old name against a read-back of the new one and the framework
			// refused the apply, after the server-side change had succeeded.
			//   agent_pool_name     — guarded, sources agent_pool_id/agent_pool_ids
			//   vcs_connection_name — guarded, source vcs_connection_id
			//
			// Server-volatile set (NO UseStateForUnknown — plan will
			// honestly show `(known after apply)`; the diff noise is the
			// right answer because the value can legitimately change
			// between plan and apply):
			//   updated_at, vcs_last_polled_at, vcs_last_error,
			//   vcs_last_error_at, drift_status, drift_last_checked_at,
			//   drift_latest_run_id, lifecycle_state, lifecycle_reason,
			//   locked, lock_reason, locked_by
			"drift_status": schema.StringAttribute{
				Description: "Current drift status: \"\" (never checked), \"no_drift\", \"drifted\", or \"errored\". Server-volatile — updates when a drift run completes.",
				Computed:    true,
			},
			"drift_last_checked_at": schema.StringAttribute{
				Description: "Timestamp of the last drift check. Server-volatile.",
				Computed:    true,
			},
			// No UseStateForUnknown, deliberately, and for the reason the
			// server-volatile set above gives: the scheduler moves this
			// between plan and apply, so `(known after apply)` is the honest
			// plan output rather than diff noise to suppress.
			"scheduled_configure_last_at": schema.StringAttribute{
				Description: "Timestamp of the last time the cron schedule fired, or null if it never has. It is what the next occurrence is measured from. Server-volatile.",
				Computed:    true,
			},
			"drift_latest_run_id": schema.StringAttribute{
				Description: "ID of the drift run that produced the current `drift_status`, prefixed `run-…`. Empty when drift has never run or when cleared by a successful apply. Server-volatile.",
				Computed:    true,
			},
			"state_diverged": schema.BoolAttribute{
				Description: "True when an apply Job succeeded but uploading the resulting state to Terrapod failed; the recorded state is out of sync with reality. Stable across PATCHes — only the state-upload pathway changes this.",
				Computed:    true,
				PlanModifiers: []planmodifier.Bool{
					boolplanmodifier.UseStateForUnknown(),
				},
			},
			"lifecycle_state": schema.StringAttribute{
				Description: "Autodiscovery lifecycle state for managed workspaces: \"active\", \"pending_deletion\", or \"archived\". Server-volatile — autodiscovery lifecycle reconciler can move this between plan and apply.",
				Computed:    true,
			},
			"lifecycle_reason": schema.StringAttribute{
				Description: "Human-readable explanation of `lifecycle_state`. Empty for active workspaces. Server-volatile.",
				Computed:    true,
			},
			"vcs_last_polled_at": schema.StringAttribute{
				Description: "Timestamp of the most recent successful VCS poll cycle. Server-volatile — VCS poller writes this every `vcs.poll_interval_seconds` (default 60s).",
				Computed:    true,
			},
			"vcs_last_attempted_at": schema.StringAttribute{
				Description: "Timestamp of the most recent VCS poll attempt, successful or not. `vcs_last_polled_at` only advances on success, so a gap between the two identifies a workspace whose polls are failing. Server-volatile.",
				Computed:    true,
			},
			"vcs_last_error": schema.StringAttribute{
				Description: "Most recent VCS poll error message. Empty when the last poll succeeded. Server-volatile.",
				Computed:    true,
			},
			"vcs_last_error_at": schema.StringAttribute{
				Description: "Timestamp of `vcs_last_error`. Server-volatile.",
				Computed:    true,
			},
			"agent_pool_name": schema.StringAttribute{
				Description: "Human-readable name of the assigned agent pool, server-derived from `agent_pool_id`. Only changes when `agent_pool_id` changes.",
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"vcs_connection_name": schema.StringAttribute{
				Description: "Human-readable name of the assigned VCS connection, server-derived from `vcs_connection_id`. Only changes when `vcs_connection_id` changes.",
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"locked": schema.BoolAttribute{
				Description: "Whether the workspace is locked. Server-volatile — operators can lock/unlock via the API outside of Terraform.",
				Computed:    true,
			},
			"lock_reason": schema.StringAttribute{
				Description: "Why the workspace is locked, as given when the lock was taken. Null when unlocked or when no reason was given. Server-volatile.",
				Computed:    true,
			},
			"locked_by": schema.StringAttribute{
				Description: "Identity that took the workspace lock. Null when unlocked. Server-volatile.",
				Computed:    true,
			},
			"created_at": schema.StringAttribute{
				Description: "Creation timestamp.",
				Computed:    true,
				PlanModifiers: []planmodifier.String{
					stringplanmodifier.UseStateForUnknown(),
				},
			},
			"updated_at": schema.StringAttribute{
				Description: "Last update timestamp. Server-volatile — ticks on every PATCH and on every server-side write (drift detection, VCS poll, lifecycle reconciler).",
				Computed:    true,
			},
		},
		Blocks: map[string]schema.Block{
			"ansible_collection": schema.ListNestedBlock{
				Description: "Ansible collections installed before a configure runs. " +
					"Installed AFTER the configuration's own `requirements.yml` and with " +
					"`--force`, so an entry here overrides the repository's build of that " +
					"collection and leaves every other one standing. What the configuration " +
					"declares is what the workspace gets: writing no block CLEARS the list, " +
					"where the list attribute this replaces left a stored value alone (#2681).",
				NestedObject: schema.NestedBlockObject{
					Attributes: map[string]schema.Attribute{
						"name": schema.StringAttribute{
							Description: "Galaxy coordinate, `namespace.name`.",
							Required:    true,
						},
						"version": schema.StringAttribute{
							Description: "Version or range, as in ansible's own requirements " +
								"file. Omit for whatever resolves.",
							Optional: true,
						},
					},
				},
			},
		},
	}
}

func (r *workspaceResource) Configure(_ context.Context, req resource.ConfigureRequest, resp *resource.ConfigureResponse) {
	if req.ProviderData == nil {
		return
	}
	c, ok := req.ProviderData.(*client.Client)
	if !ok {
		resp.Diagnostics.AddError("Unexpected provider data type", fmt.Sprintf("Expected *client.Client, got %T", req.ProviderData))
		return
	}
	r.client = c

	// Build the go-terrapod client from the same BaseURL+Token. Both
	// clients share the operator's auth + endpoint configuration; only
	// the call shapes differ. SkipTLSVerify is captured indirectly via
	// the shared HTTPClient when the provider was configured with it
	// — we re-derive here so go-terrapod's defaults (TLS 1.3 minimum)
	// apply consistently with the rest of the SDK consumers.
	tc, err := terrapod.NewClient(terrapod.Options{
		BaseURL: c.BaseURL,
		Token:   c.Token,
	})
	if err != nil {
		resp.Diagnostics.AddError("Failed to build go-terrapod client", err.Error())
		return
	}
	r.tc = tc
}

func (r *workspaceResource) Create(ctx context.Context, req resource.CreateRequest, resp *resource.CreateResponse) {
	var plan workspaceModel
	resp.Diagnostics.Append(req.Plan.Get(ctx, &plan)...)
	if resp.Diagnostics.HasError() {
		return
	}

	createReq, dgs := buildCreateWorkspaceRequest(ctx, &plan)
	resp.Diagnostics.Append(dgs...)
	if resp.Diagnostics.HasError() {
		return
	}

	ws, err := r.tc.CreateWorkspace(ctx, createReq)
	if err != nil {
		resp.Diagnostics.AddError("Failed to create workspace", err.Error())
		return
	}

	resp.Diagnostics.Append(readWorkspaceIntoModel(ctx, ws, &plan)...)

	// Apply the consumer set from plan (if managed here), then refresh
	// the attribute from the server (#344, #348). Null in plan ⇒
	// unmanaged ⇒ no PUT but we still read for state consistency.
	if err := applyConsumersFromPlan(ctx, r.tc, plan.ID.ValueString(), plan.RemoteStateConsumers); err != nil {
		resp.Diagnostics.AddError("Failed to apply remote_state_consumers", err.Error())
		return
	}
	consumers, dgs := readRemoteStateConsumers(ctx, r.tc, plan.ID.ValueString())
	resp.Diagnostics.Append(dgs...)
	plan.RemoteStateConsumers = consumers

	resp.Diagnostics.Append(resp.State.Set(ctx, &plan)...)
}

func (r *workspaceResource) Read(ctx context.Context, req resource.ReadRequest, resp *resource.ReadResponse) {
	var state workspaceModel
	resp.Diagnostics.Append(req.State.Get(ctx, &state)...)
	if resp.Diagnostics.HasError() {
		return
	}

	ws, err := r.tc.GetWorkspace(ctx, state.ID.ValueString())
	if err != nil {
		var nf *terrapod.NotFoundError
		if errors.As(err, &nf) {
			resp.State.RemoveResource(ctx)
			return
		}
		resp.Diagnostics.AddError("Failed to read workspace", err.Error())
		return
	}

	resp.Diagnostics.Append(readWorkspaceIntoModel(ctx, ws, &state)...)

	// Refresh the consumer set from server (#344, #348). Always read,
	// even when the user manages this via standalone resources — the
	// Optional+Computed schema means a null config value falls back
	// to the state value during plan, so no spurious diff.
	consumers, dgs := readRemoteStateConsumers(ctx, r.tc, state.ID.ValueString())
	resp.Diagnostics.Append(dgs...)
	state.RemoteStateConsumers = consumers

	resp.Diagnostics.Append(resp.State.Set(ctx, &state)...)
}

func (r *workspaceResource) Update(ctx context.Context, req resource.UpdateRequest, resp *resource.UpdateResponse) {
	var plan workspaceModel
	resp.Diagnostics.Append(req.Plan.Get(ctx, &plan)...)
	if resp.Diagnostics.HasError() {
		return
	}

	var state workspaceModel
	resp.Diagnostics.Append(req.State.Get(ctx, &state)...)
	if resp.Diagnostics.HasError() {
		return
	}

	updateReq, dgs := buildUpdateWorkspaceRequest(ctx, &plan)
	resp.Diagnostics.Append(dgs...)
	if resp.Diagnostics.HasError() {
		return
	}

	ws, err := r.tc.UpdateWorkspace(ctx, state.ID.ValueString(), updateReq)
	if err != nil {
		resp.Diagnostics.AddError("Failed to update workspace", err.Error())
		return
	}

	resp.Diagnostics.Append(readWorkspaceIntoModel(ctx, ws, &plan)...)

	// Apply the consumer set from plan if managed here, then refresh.
	// Same null = unmanaged convention as Create (#344, #348).
	if err := applyConsumersFromPlan(ctx, r.tc, plan.ID.ValueString(), plan.RemoteStateConsumers); err != nil {
		resp.Diagnostics.AddError("Failed to apply remote_state_consumers", err.Error())
		return
	}
	consumers, dgs := readRemoteStateConsumers(ctx, r.tc, plan.ID.ValueString())
	resp.Diagnostics.Append(dgs...)
	plan.RemoteStateConsumers = consumers

	resp.Diagnostics.Append(resp.State.Set(ctx, &plan)...)
}

func (r *workspaceResource) Delete(ctx context.Context, req resource.DeleteRequest, resp *resource.DeleteResponse) {
	var state workspaceModel
	resp.Diagnostics.Append(req.State.Get(ctx, &state)...)
	if resp.Diagnostics.HasError() {
		return
	}

	// go-terrapod handles the Terrapod-native path (/api/v1/
	// rather than /api/v2/, which returns 405 — see #353). The 404-on-
	// idempotent-delete is unwrapped to match the original behaviour.
	err := r.tc.DeleteWorkspace(ctx, state.ID.ValueString())
	if err != nil {
		var nf *terrapod.NotFoundError
		if !errors.As(err, &nf) {
			resp.Diagnostics.AddError("Failed to delete workspace", err.Error())
		}
	}
}

func (r *workspaceResource) ImportState(ctx context.Context, req resource.ImportStateRequest, resp *resource.ImportStateResponse) {
	// Import by workspace name — resolve to ID via go-terrapod's
	// GetWorkspaceByName. Terraform then calls Read with the resolved
	// id to populate the rest of the state.
	ws, err := r.tc.GetWorkspaceByName(ctx, req.ID)
	if err != nil {
		resp.Diagnostics.AddError("Failed to import workspace", fmt.Sprintf("Could not find workspace %q: %s", req.ID, err))
		return
	}
	resp.Diagnostics.Append(resp.State.SetAttribute(ctx, path.Root("id"), ws.ID)...)
}

// buildCreateWorkspaceRequest translates a Terraform plan into the
// go-terrapod CreateWorkspaceRequest. Optional fields the operator
// didn't set (IsNull / IsUnknown) stay zero-valued in the struct so
// the SDK omits them from the JSON:API attributes — matching the
// previous map-based behaviour where only set keys were sent.
func buildCreateWorkspaceRequest(ctx context.Context, m *workspaceModel) (terrapod.CreateWorkspaceRequest, diag.Diagnostics) {
	var diags diag.Diagnostics
	req := terrapod.CreateWorkspaceRequest{Name: m.Name.ValueString()}

	// Only sent when the practitioner asked for one. Left empty the SDK keeps
	// the long-standing compatibility path, so a config that never mentions an
	// engine produces exactly the request it always did.
	if !m.Engine.IsNull() && !m.Engine.IsUnknown() {
		req.Engine = m.Engine.ValueString()
	}
	if !m.PulumiBindPlan.IsNull() && !m.PulumiBindPlan.IsUnknown() {
		v := m.PulumiBindPlan.ValueBool()
		req.PulumiBindPlan = &v
	}
	if !m.ExecutionMode.IsNull() && !m.ExecutionMode.IsUnknown() {
		req.ExecutionMode = m.ExecutionMode.ValueString()
	}
	// The mode is the whole setting (#2503); there is no boolean to send
	// beside it, and nothing left for the API's either/or 422 to catch.
	if !m.AutoApplyMode.IsNull() && !m.AutoApplyMode.IsUnknown() && m.AutoApplyMode.ValueString() != "" {
		v := m.AutoApplyMode.ValueString()
		req.AutoApplyMode = &v
	}
	if !m.ExecutionBackend.IsNull() && !m.ExecutionBackend.IsUnknown() {
		req.ExecutionBackend = m.ExecutionBackend.ValueString()
	}
	// `engine_version` wins when set; `terraform_version` is the same version
	// under its old name and keeps working for a config written before the
	// rename (#1559).
	if !m.StorageLocation.IsNull() && !m.StorageLocation.IsUnknown() {
		// Create only. There is no equivalent in the update builder, and the
		// SDK's UpdateWorkspaceRequest does not carry the field at all, so
		// neither this provider nor any other go-terrapod caller can attempt
		// the change the API refuses.
		req.StorageLocation = m.StorageLocation.ValueString()
	}
	if !m.EngineVersion.IsNull() && !m.EngineVersion.IsUnknown() {
		req.EngineVersion = m.EngineVersion.ValueString()
	} else if !m.TerraformVersion.IsNull() && !m.TerraformVersion.IsUnknown() {
		req.EngineVersion = m.TerraformVersion.ValueString()
	}
	if !m.TerragruntEnabled.IsNull() && !m.TerragruntEnabled.IsUnknown() {
		v := m.TerragruntEnabled.ValueBool()
		req.TerragruntEnabled = &v
	}
	if !m.TerragruntVersion.IsNull() && !m.TerragruntVersion.IsUnknown() {
		req.TerragruntVersion = m.TerragruntVersion.ValueString()
	}
	if !m.AnsibleVersion.IsNull() && !m.AnsibleVersion.IsUnknown() {
		req.AnsibleVersion = m.AnsibleVersion.ValueString()
	}
	if !m.AnsibleExecutionEnvironment.IsNull() && !m.AnsibleExecutionEnvironment.IsUnknown() {
		req.AnsibleExecutionEnvironment = m.AnsibleExecutionEnvironment.ValueString()
	}
	// Which operations the new workspace has (#1966). POINTERS on the request,
	// so an explicit `false` is distinguishable from an omitted attribute --
	// which matters most for `plan_apply_enabled`, whose server default is
	// TRUE: a plain bool would make "I did not say" and "turn it off" the same
	// request and silently create a configure-only workspace.
	if !m.PlanApplyEnabled.IsNull() && !m.PlanApplyEnabled.IsUnknown() {
		v := m.PlanApplyEnabled.ValueBool()
		req.PlanApplyEnabled = &v
	}
	if !m.ConfigureEnabled.IsNull() && !m.ConfigureEnabled.IsUnknown() {
		v := m.ConfigureEnabled.ValueBool()
		req.ConfigureEnabled = &v
	}
	if !m.HelmEnabled.IsNull() && !m.HelmEnabled.IsUnknown() {
		v := m.HelmEnabled.ValueBool()
		req.HelmEnabled = &v
	}
	// A plain string on the create request, so an empty one is simply not
	// sent: on create "" is both "no preference" and the server default,
	// which makes omitted and empty the same act (#2479).
	if !m.DefaultRunKind.IsNull() && !m.DefaultRunKind.IsUnknown() {
		req.DefaultRunKind = m.DefaultRunKind.ValueString()
	}
	if !m.AutoConfigureEnabled.IsNull() && !m.AutoConfigureEnabled.IsUnknown() {
		v := m.AutoConfigureEnabled.ValueBool()
		req.AutoConfigureEnabled = &v
	}
	if !m.ConfigureAfterApply.IsNull() && !m.ConfigureAfterApply.IsUnknown() {
		v := m.ConfigureAfterApply.ValueBool()
		req.ConfigureAfterApply = &v
	}
	if !m.ConfigureAllHosts.IsNull() && !m.ConfigureAllHosts.IsUnknown() {
		v := m.ConfigureAllHosts.ValueBool()
		req.ConfigureAllHosts = &v
	}
	// Scheduled configure (#2538). The flag is a pointer for the reason its
	// neighbours are; the two strings are plain on the CREATE request, because
	// there empty is the server default for both -- no schedule, and UTC -- so
	// an omitted attribute and an empty one are the same act.
	if !m.ScheduledConfigureEnabled.IsNull() && !m.ScheduledConfigureEnabled.IsUnknown() {
		v := m.ScheduledConfigureEnabled.ValueBool()
		req.ScheduledConfigureEnabled = &v
	}
	if !m.ScheduledConfigureCron.IsNull() && !m.ScheduledConfigureCron.IsUnknown() {
		req.ScheduledConfigureCron = m.ScheduledConfigureCron.ValueString()
	}
	if !m.ScheduledConfigureTimezone.IsNull() && !m.ScheduledConfigureTimezone.IsUnknown() {
		req.ScheduledConfigureTimezone = m.ScheduledConfigureTimezone.ValueString()
	}
	// The host-key policy (#2592). A plain string needs no pointer and loses
	// nothing, unlike the boolean it replaced: the SDK omits an empty field and
	// the server reads an absent attribute as "leave it alone", while "" is a
	// value the server refuses outright -- so there is no third state to
	// distinguish. The guard is still explicit rather than relying on
	// ValueString() answering "" for null, because an UNKNOWN value must not be
	// sent either.
	if !m.SSHHostKeyPolicy.IsNull() && !m.SSHHostKeyPolicy.IsUnknown() {
		req.SSHHostKeyPolicy = m.SSHHostKeyPolicy.ValueString()
	}
	// #2033's pair. Pointers for the same reason as the booleans above: a
	// plain bool would make "I did not say" and "refuse these sources" the
	// same request, so an omitted attribute would keep resetting a
	// workspace an operator had deliberately permitted.
	if !m.DynamicInventoryEnabled.IsNull() && !m.DynamicInventoryEnabled.IsUnknown() {
		v := m.DynamicInventoryEnabled.ValueBool()
		req.DynamicInventoryEnabled = &v
	}
	if !m.InventoryScriptsEnabled.IsNull() && !m.InventoryScriptsEnabled.IsUnknown() {
		v := m.InventoryScriptsEnabled.ValueBool()
		req.InventoryScriptsEnabled = &v
	}
	// #1929's remaining four.
	if !m.InventoryPaths.IsNull() && !m.InventoryPaths.IsUnknown() {
		// A non-nil empty slice, not nil: an empty list is how the operator
		// removes every source, so it has to reach the wire as `[]`.
		paths := []string{}
		for _, v := range m.InventoryPaths.Elements() {
			paths = append(paths, v.(types.String).ValueString())
		}
		req.InventoryPaths = paths
	}
	req.AnsibleCollections = ansibleCollectionsForRequest(m.AnsibleCollections)
	if pb := playbooksForRequest(m.Playbooks); pb != nil {
		req.Playbooks = pb
	}
	// An ordinary path now (#1966): a plain string on the request, like
	// `working_directory` below. An unknown -- which is what an omitted
	// Optional+Computed attribute plans as on a create -- is left off the
	// wire so the server supplies its own default of "", and the read-back
	// then fills state with that same "".
	if !m.ConfigDirectory.IsNull() && !m.ConfigDirectory.IsUnknown() {
		req.ConfigDirectory = m.ConfigDirectory.ValueString()
	}
	if !m.DefaultPlaybook.IsNull() && !m.DefaultPlaybook.IsUnknown() {
		req.DefaultPlaybook = m.DefaultPlaybook.ValueString()
	}
	if !m.HardLimit.IsNull() && !m.HardLimit.IsUnknown() {
		req.HardLimit = m.HardLimit.ValueString()
	}
	if !m.DefaultLimit.IsNull() && !m.DefaultLimit.IsUnknown() {
		req.DefaultLimit = m.DefaultLimit.ValueString()
	}
	if !m.WorkingDirectory.IsNull() && !m.WorkingDirectory.IsUnknown() {
		req.WorkingDirectory = m.WorkingDirectory.ValueString()
	}
	if !m.Parallelism.IsNull() && !m.Parallelism.IsUnknown() {
		req.Parallelism = m.Parallelism.ValueInt64()
	}
	if !m.ConfigureParallelism.IsNull() && !m.ConfigureParallelism.IsUnknown() {
		req.ConfigureParallelism = m.ConfigureParallelism.ValueInt64()
	}
	if !m.EEResourceCPU.IsNull() && !m.EEResourceCPU.IsUnknown() {
		req.EEResourceCPU = m.EEResourceCPU.ValueString()
	}
	if !m.EEResourceMemory.IsNull() && !m.EEResourceMemory.IsUnknown() {
		req.EEResourceMemory = m.EEResourceMemory.ValueString()
	}
	if !m.ResourceCPU.IsNull() && !m.ResourceCPU.IsUnknown() {
		req.ResourceCPU = m.ResourceCPU.ValueString()
	}
	if !m.ResourceMemory.IsNull() && !m.ResourceMemory.IsUnknown() {
		req.ResourceMemory = m.ResourceMemory.ValueString()
	}
	if !m.VCSRepoURL.IsNull() {
		req.VCSRepoURL = m.VCSRepoURL.ValueString()
	}
	if !m.VCSBranch.IsNull() {
		req.VCSBranch = m.VCSBranch.ValueString()
	}
	if !m.VCSWorkflow.IsNull() && !m.VCSWorkflow.IsUnknown() {
		req.VCSWorkflow = m.VCSWorkflow.ValueString()
	}
	if !m.AutoMerge.IsNull() && !m.AutoMerge.IsUnknown() {
		v := m.AutoMerge.ValueBool()
		req.AutoMerge = &v
	}
	if !m.AutoMergeStrategy.IsNull() && !m.AutoMergeStrategy.IsUnknown() {
		req.AutoMergeStrategy = m.AutoMergeStrategy.ValueString()
	}
	if !m.VCSConnectionID.IsNull() && !m.VCSConnectionID.IsUnknown() {
		req.VCSConnectionID = m.VCSConnectionID.ValueString()
	}
	if !m.AgentPoolID.IsNull() {
		req.AgentPoolID = m.AgentPoolID.ValueString()
	}
	req.AgentPoolIDs = agentPoolIDsForRequest(m.AgentPoolID, m.AgentPoolIDs)
	if !m.Labels.IsNull() && !m.Labels.IsUnknown() {
		labels := map[string]string{}
		for k, v := range m.Labels.Elements() {
			labels[k] = v.(types.String).ValueString()
		}
		req.Labels = labels
	}
	if !m.VarFiles.IsNull() && !m.VarFiles.IsUnknown() {
		varFiles := []string{}
		for _, v := range m.VarFiles.Elements() {
			varFiles = append(varFiles, v.(types.String).ValueString())
		}
		req.VarFiles = varFiles
	}
	if !m.TriggerPrefixes.IsNull() && !m.TriggerPrefixes.IsUnknown() {
		triggerPrefixes := []string{}
		for _, v := range m.TriggerPrefixes.Elements() {
			triggerPrefixes = append(triggerPrefixes, v.(types.String).ValueString())
		}
		req.TriggerPrefixes = triggerPrefixes
	}
	if !m.DriftIgnoreRules.IsNull() && !m.DriftIgnoreRules.IsUnknown() {
		rules := []string{}
		for _, v := range m.DriftIgnoreRules.Elements() {
			rules = append(rules, v.(types.String).ValueString())
		}
		req.DriftIgnoreRules = rules
	}
	if !m.DriftDetectionEnabled.IsNull() && !m.DriftDetectionEnabled.IsUnknown() {
		v := m.DriftDetectionEnabled.ValueBool()
		req.DriftDetectionEnabled = &v
	}
	if !m.DriftDetectionIntervalSeconds.IsNull() && !m.DriftDetectionIntervalSeconds.IsUnknown() {
		v := m.DriftDetectionIntervalSeconds.ValueInt64()
		req.DriftDetectionIntervalSeconds = &v
	}
	if !m.SecurityScanEnforcement.IsNull() && !m.SecurityScanEnforcement.IsUnknown() {
		req.SecurityScanEnforcement = m.SecurityScanEnforcement.ValueString()
	}
	if !m.SecurityScanEngine.IsNull() && !m.SecurityScanEngine.IsUnknown() {
		req.SecurityScanEngine = m.SecurityScanEngine.ValueString()
	}
	if !m.SecurityScanSeverityThreshold.IsNull() && !m.SecurityScanSeverityThreshold.IsUnknown() {
		req.SecurityScanSeverityThreshold = m.SecurityScanSeverityThreshold.ValueString()
	}
	req.OIDCAudiences = audienceMapForRequest(m.OIDCAudiences)
	if !m.SecurityScanSkipRules.IsNull() && !m.SecurityScanSkipRules.IsUnknown() {
		rules := []string{}
		for _, v := range m.SecurityScanSkipRules.Elements() {
			rules = append(rules, v.(types.String).ValueString())
		}
		req.SecurityScanSkipRules = rules
	}
	if !m.PlanExpirySeconds.IsNull() && !m.PlanExpirySeconds.IsUnknown() {
		v := m.PlanExpirySeconds.ValueInt64()
		req.PlanExpirySeconds = &v
	}
	if !m.DebugMode.IsNull() && !m.DebugMode.IsUnknown() {
		v := m.DebugMode.ValueBool()
		req.DebugMode = &v
	}
	if !m.AllowForkPRPlans.IsNull() && !m.AllowForkPRPlans.IsUnknown() {
		v := m.AllowForkPRPlans.ValueBool()
		req.AllowForkPRPlans = &v
	}
	if !m.AISummaryMode.IsNull() && !m.AISummaryMode.IsUnknown() {
		req.AISummaryMode = m.AISummaryMode.ValueString()
	}
	if !m.AIPolicyMode.IsNull() && !m.AIPolicyMode.IsUnknown() {
		req.AIPolicyMode = m.AIPolicyMode.ValueString()
	}
	if !m.AISummaryContext.IsNull() && !m.AISummaryContext.IsUnknown() {
		req.AISummaryContext = m.AISummaryContext.ValueString()
	}
	if !m.SlackChannel.IsNull() && !m.SlackChannel.IsUnknown() {
		req.SlackChannel = m.SlackChannel.ValueString()
	}
	// Slack triggers (#2865). A nil pointer omits the key, which on CREATE
	// leaves the column NULL -- exactly what a null config means here
	// (inherit slack.default_triggers), so there is nothing to send. A known
	// value goes as a non-nil slice, so `[]` arrives as `[]` and the
	// workspace is created posting nothing.
	if !m.SlackTriggers.IsNull() && !m.SlackTriggers.IsUnknown() {
		triggers := make([]string, 0, len(m.SlackTriggers.Elements()))
		for _, v := range m.SlackTriggers.Elements() {
			triggers = append(triggers, v.(types.String).ValueString())
		}
		req.SlackTriggers = &triggers
	}
	if !m.SlackEnabled.IsNull() && !m.SlackEnabled.IsUnknown() {
		v := m.SlackEnabled.ValueBool()
		req.SlackEnabled = &v
	}
	return req, diags
}

// optionalStringKeepingExplicitEmpty returns null only when the server is empty
// AND the configuration did not ask for a value, so an omitted attribute stays
// null while an explicit "" round-trips as "".
//
// It exists instead of Optional+Computed for the one attribute whose schema
// records a decision against Computed. `configured` is the model's own current
// value: the PLANNED value during create/update, prior state during a refresh.
func optionalStringKeepingExplicitEmpty(configured types.String, server string) types.String {
	if server == "" && (configured.IsNull() || configured.IsUnknown()) {
		return types.StringNull()
	}
	return types.StringValue(server)
}

// buildUpdateWorkspaceRequest is the partial-update counterpart to
// buildCreateWorkspaceRequest. Same translation logic; Name is
// included so a Terraform-driven rename round-trips via PATCH (the
// API supports rename — terrapod-vcs-test moves between names
// during e.g. the cutover smoke).
func buildUpdateWorkspaceRequest(ctx context.Context, m *workspaceModel) (terrapod.UpdateWorkspaceRequest, diag.Diagnostics) {
	var diags diag.Diagnostics
	req := terrapod.UpdateWorkspaceRequest{}

	if !m.Name.IsNull() && !m.Name.IsUnknown() {
		req.Name = m.Name.ValueString()
	}
	if !m.PulumiBindPlan.IsNull() && !m.PulumiBindPlan.IsUnknown() {
		v := m.PulumiBindPlan.ValueBool()
		req.PulumiBindPlan = &v
	}
	if !m.ExecutionMode.IsNull() && !m.ExecutionMode.IsUnknown() {
		req.ExecutionMode = m.ExecutionMode.ValueString()
	}
	// The mode is the whole setting (#2503); there is no boolean to send
	// beside it, and nothing left for the API's either/or 422 to catch.
	if !m.AutoApplyMode.IsNull() && !m.AutoApplyMode.IsUnknown() && m.AutoApplyMode.ValueString() != "" {
		v := m.AutoApplyMode.ValueString()
		req.AutoApplyMode = &v
	}
	if !m.ExecutionBackend.IsNull() && !m.ExecutionBackend.IsUnknown() {
		req.ExecutionBackend = m.ExecutionBackend.ValueString()
	}
	// `engine_version` wins when set; `terraform_version` is the same version
	// under its old name and keeps working for a config written before the
	// rename (#1559).
	if !m.EngineVersion.IsNull() && !m.EngineVersion.IsUnknown() {
		req.EngineVersion = m.EngineVersion.ValueString()
	} else if !m.TerraformVersion.IsNull() && !m.TerraformVersion.IsUnknown() {
		req.EngineVersion = m.TerraformVersion.ValueString()
	}
	if !m.TerragruntEnabled.IsNull() && !m.TerragruntEnabled.IsUnknown() {
		v := m.TerragruntEnabled.ValueBool()
		req.TerragruntEnabled = &v
	}
	if !m.TerragruntVersion.IsNull() && !m.TerragruntVersion.IsUnknown() {
		req.TerragruntVersion = m.TerragruntVersion.ValueString()
	}
	if !m.AnsibleVersion.IsNull() && !m.AnsibleVersion.IsUnknown() {
		req.AnsibleVersion = m.AnsibleVersion.ValueString()
	}
	if !m.AnsibleExecutionEnvironment.IsNull() && !m.AnsibleExecutionEnvironment.IsUnknown() {
		v := m.AnsibleExecutionEnvironment.ValueString()
		req.AnsibleExecutionEnvironment = &v
	}
	// Which operations the workspace has (#1966). Pointers for the same reason
	// as on create: an explicit `false` has to be distinguishable from an
	// omitted attribute. The server validates the pair against the MERGED row,
	// so turning one off while the other is only in state is refused there
	// rather than here.
	if !m.PlanApplyEnabled.IsNull() && !m.PlanApplyEnabled.IsUnknown() {
		v := m.PlanApplyEnabled.ValueBool()
		req.PlanApplyEnabled = &v
	}
	if !m.ConfigureEnabled.IsNull() && !m.ConfigureEnabled.IsUnknown() {
		v := m.ConfigureEnabled.ValueBool()
		req.ConfigureEnabled = &v
	}
	if !m.HelmEnabled.IsNull() && !m.HelmEnabled.IsUnknown() {
		v := m.HelmEnabled.ValueBool()
		req.HelmEnabled = &v
	}
	// A POINTER on the update request, unlike create: here clearing the
	// preference and leaving it alone are different acts, so an explicit ""
	// has to reach the wire. The SDK sends it on a non-nil pointer whatever
	// its value (#2479).
	if !m.DefaultRunKind.IsNull() && !m.DefaultRunKind.IsUnknown() {
		v := m.DefaultRunKind.ValueString()
		req.DefaultRunKind = &v
	}
	if !m.AutoConfigureEnabled.IsNull() && !m.AutoConfigureEnabled.IsUnknown() {
		v := m.AutoConfigureEnabled.ValueBool()
		req.AutoConfigureEnabled = &v
	}
	if !m.ConfigureAfterApply.IsNull() && !m.ConfigureAfterApply.IsUnknown() {
		v := m.ConfigureAfterApply.ValueBool()
		req.ConfigureAfterApply = &v
	}
	if !m.ConfigureAllHosts.IsNull() && !m.ConfigureAllHosts.IsUnknown() {
		v := m.ConfigureAllHosts.ValueBool()
		req.ConfigureAllHosts = &v
	}
	// Scheduled configure (#2538). All three are POINTERS on the UPDATE
	// request, the strings included: an empty cron is how an operator REMOVES
	// the schedule, and a plain string would drop it, so `cron = ""` would be
	// a silent no-op and the workspace would go on configuring every week.
	if !m.ScheduledConfigureEnabled.IsNull() && !m.ScheduledConfigureEnabled.IsUnknown() {
		v := m.ScheduledConfigureEnabled.ValueBool()
		req.ScheduledConfigureEnabled = &v
	}
	if !m.ScheduledConfigureCron.IsNull() && !m.ScheduledConfigureCron.IsUnknown() {
		v := m.ScheduledConfigureCron.ValueString()
		req.ScheduledConfigureCron = &v
	}
	if !m.ScheduledConfigureTimezone.IsNull() && !m.ScheduledConfigureTimezone.IsUnknown() {
		v := m.ScheduledConfigureTimezone.ValueString()
		req.ScheduledConfigureTimezone = &v
	}
	// The host-key policy (#2592). A plain string needs no pointer and loses
	// nothing, unlike the boolean it replaced: the SDK omits an empty field and
	// the server reads an absent attribute as "leave it alone", while "" is a
	// value the server refuses outright -- so there is no third state to
	// distinguish. The guard is still explicit rather than relying on
	// ValueString() answering "" for null, because an UNKNOWN value must not be
	// sent either.
	if !m.SSHHostKeyPolicy.IsNull() && !m.SSHHostKeyPolicy.IsUnknown() {
		req.SSHHostKeyPolicy = m.SSHHostKeyPolicy.ValueString()
	}
	// #2033's pair. Pointers for the same reason as the booleans above: a
	// plain bool would make "I did not say" and "refuse these sources" the
	// same request, so an omitted attribute would keep resetting a
	// workspace an operator had deliberately permitted.
	if !m.DynamicInventoryEnabled.IsNull() && !m.DynamicInventoryEnabled.IsUnknown() {
		v := m.DynamicInventoryEnabled.ValueBool()
		req.DynamicInventoryEnabled = &v
	}
	if !m.InventoryScriptsEnabled.IsNull() && !m.InventoryScriptsEnabled.IsUnknown() {
		v := m.InventoryScriptsEnabled.ValueBool()
		req.InventoryScriptsEnabled = &v
	}
	// #1929's remaining four.
	if !m.InventoryPaths.IsNull() && !m.InventoryPaths.IsUnknown() {
		// A non-nil empty slice, not nil: an empty list is how the operator
		// removes every source, so it has to reach the wire as `[]`.
		paths := []string{}
		for _, v := range m.InventoryPaths.Elements() {
			paths = append(paths, v.(types.String).ValueString())
		}
		req.InventoryPaths = paths
	}
	req.AnsibleCollections = ansibleCollectionsForRequest(m.AnsibleCollections)
	if pb := playbooksForRequest(m.Playbooks); pb != nil {
		req.Playbooks = pb
	}
	// Still a POINTER on the update request, where create takes a plain
	// string: that is what lets `&""` travel as an explicit "" and move the
	// root back to the top of the repository. There is no clear any more --
	// the attribute is non-nullable and the server refuses a JSON null -- so a
	// null or unknown plan value means "say nothing", which under
	// UseStateForUnknown is only ever reached before the attribute has a
	// value at all.
	if !m.ConfigDirectory.IsNull() && !m.ConfigDirectory.IsUnknown() {
		v := m.ConfigDirectory.ValueString()
		req.ConfigDirectory = &v
	}
	// Pointers, so &"" can clear either one.
	if !m.DefaultPlaybook.IsNull() && !m.DefaultPlaybook.IsUnknown() {
		v := m.DefaultPlaybook.ValueString()
		req.DefaultPlaybook = &v
	}
	if !m.HardLimit.IsNull() && !m.HardLimit.IsUnknown() {
		v := m.HardLimit.ValueString()
		req.HardLimit = &v
	}
	if !m.DefaultLimit.IsNull() && !m.DefaultLimit.IsUnknown() {
		v := m.DefaultLimit.ValueString()
		req.DefaultLimit = &v
	}
	if !m.WorkingDirectory.IsNull() && !m.WorkingDirectory.IsUnknown() {
		req.WorkingDirectory = m.WorkingDirectory.ValueString()
	}
	if !m.Parallelism.IsNull() && !m.Parallelism.IsUnknown() {
		req.Parallelism = m.Parallelism.ValueInt64()
	}
	if !m.ConfigureParallelism.IsNull() && !m.ConfigureParallelism.IsUnknown() {
		req.ConfigureParallelism = m.ConfigureParallelism.ValueInt64()
	}
	if !m.EEResourceCPU.IsNull() && !m.EEResourceCPU.IsUnknown() {
		req.EEResourceCPU = m.EEResourceCPU.ValueString()
	}
	if !m.EEResourceMemory.IsNull() && !m.EEResourceMemory.IsUnknown() {
		req.EEResourceMemory = m.EEResourceMemory.ValueString()
	}
	if !m.ResourceCPU.IsNull() && !m.ResourceCPU.IsUnknown() {
		req.ResourceCPU = m.ResourceCPU.ValueString()
	}
	if !m.ResourceMemory.IsNull() && !m.ResourceMemory.IsUnknown() {
		req.ResourceMemory = m.ResourceMemory.ValueString()
	}
	if !m.VCSRepoURL.IsNull() {
		v := m.VCSRepoURL.ValueString()
		req.VCSRepoURL = &v
	}
	if !m.VCSBranch.IsNull() {
		v := m.VCSBranch.ValueString()
		req.VCSBranch = &v
	}
	if !m.VCSWorkflow.IsNull() && !m.VCSWorkflow.IsUnknown() {
		req.VCSWorkflow = m.VCSWorkflow.ValueString()
	}
	if !m.AutoMerge.IsNull() && !m.AutoMerge.IsUnknown() {
		v := m.AutoMerge.ValueBool()
		req.AutoMerge = &v
	}
	if !m.AutoMergeStrategy.IsNull() && !m.AutoMergeStrategy.IsUnknown() {
		req.AutoMergeStrategy = m.AutoMergeStrategy.ValueString()
	}
	if !m.VCSConnectionID.IsNull() && !m.VCSConnectionID.IsUnknown() {
		v := m.VCSConnectionID.ValueString()
		req.VCSConnectionID = &v
	}
	if !m.AgentPoolID.IsNull() {
		req.AgentPoolID = m.AgentPoolID.ValueString()
	}
	req.AgentPoolIDs = agentPoolIDsForRequest(m.AgentPoolID, m.AgentPoolIDs)
	if !m.Labels.IsNull() && !m.Labels.IsUnknown() {
		labels := map[string]string{}
		for k, v := range m.Labels.Elements() {
			labels[k] = v.(types.String).ValueString()
		}
		req.Labels = labels
	}
	if !m.VarFiles.IsNull() && !m.VarFiles.IsUnknown() {
		varFiles := []string{}
		for _, v := range m.VarFiles.Elements() {
			varFiles = append(varFiles, v.(types.String).ValueString())
		}
		req.VarFiles = varFiles
	}
	if !m.TriggerPrefixes.IsNull() && !m.TriggerPrefixes.IsUnknown() {
		triggerPrefixes := []string{}
		for _, v := range m.TriggerPrefixes.Elements() {
			triggerPrefixes = append(triggerPrefixes, v.(types.String).ValueString())
		}
		req.TriggerPrefixes = triggerPrefixes
	}
	if !m.DriftIgnoreRules.IsNull() && !m.DriftIgnoreRules.IsUnknown() {
		rules := []string{}
		for _, v := range m.DriftIgnoreRules.Elements() {
			rules = append(rules, v.(types.String).ValueString())
		}
		req.DriftIgnoreRules = rules
	}
	if !m.DriftDetectionEnabled.IsNull() && !m.DriftDetectionEnabled.IsUnknown() {
		v := m.DriftDetectionEnabled.ValueBool()
		req.DriftDetectionEnabled = &v
	}
	if !m.DriftDetectionIntervalSeconds.IsNull() && !m.DriftDetectionIntervalSeconds.IsUnknown() {
		v := m.DriftDetectionIntervalSeconds.ValueInt64()
		req.DriftDetectionIntervalSeconds = &v
	}
	if !m.SecurityScanEnforcement.IsNull() && !m.SecurityScanEnforcement.IsUnknown() {
		req.SecurityScanEnforcement = m.SecurityScanEnforcement.ValueString()
	}
	if !m.SecurityScanEngine.IsNull() && !m.SecurityScanEngine.IsUnknown() {
		req.SecurityScanEngine = m.SecurityScanEngine.ValueString()
	}
	if !m.SecurityScanSeverityThreshold.IsNull() && !m.SecurityScanSeverityThreshold.IsUnknown() {
		req.SecurityScanSeverityThreshold = m.SecurityScanSeverityThreshold.ValueString()
	}
	req.OIDCAudiences = audienceMapForRequest(m.OIDCAudiences)
	if !m.SecurityScanSkipRules.IsNull() && !m.SecurityScanSkipRules.IsUnknown() {
		rules := []string{}
		for _, v := range m.SecurityScanSkipRules.Elements() {
			rules = append(rules, v.(types.String).ValueString())
		}
		req.SecurityScanSkipRules = rules
	}
	if !m.PlanExpirySeconds.IsNull() && !m.PlanExpirySeconds.IsUnknown() {
		v := m.PlanExpirySeconds.ValueInt64()
		req.PlanExpirySeconds = &v
	}
	if !m.DebugMode.IsNull() && !m.DebugMode.IsUnknown() {
		v := m.DebugMode.ValueBool()
		req.DebugMode = &v
	}
	if !m.AllowForkPRPlans.IsNull() && !m.AllowForkPRPlans.IsUnknown() {
		v := m.AllowForkPRPlans.ValueBool()
		req.AllowForkPRPlans = &v
	}
	if !m.AISummaryMode.IsNull() && !m.AISummaryMode.IsUnknown() {
		req.AISummaryMode = m.AISummaryMode.ValueString()
	}
	if !m.AIPolicyMode.IsNull() && !m.AIPolicyMode.IsUnknown() {
		req.AIPolicyMode = m.AIPolicyMode.ValueString()
	}
	if !m.AISummaryContext.IsNull() && !m.AISummaryContext.IsUnknown() {
		v := m.AISummaryContext.ValueString()
		req.AISummaryContext = &v
	}
	if !m.SlackChannel.IsNull() && !m.SlackChannel.IsUnknown() {
		v := m.SlackChannel.ValueString()
		req.SlackChannel = &v
	}
	// Slack triggers (#2865), and the one place all THREE of the SDK's states
	// are used. Unknown is the only case that omits the key.
	//
	// A null config MUST send JSON null rather than omit, which is where this
	// differs from every other collection in this builder. The attribute is
	// Optional-only, so a null config is a null PLAN, and the framework then
	// requires the post-apply state to equal it. Omitting the key leaves a
	// server-held list in place, the read-back writes that list into state,
	// and the apply fails with "Provider produced inconsistent result after
	// apply" -- having already changed the workspace. Sending null clears the
	// column, which is also what null means to a reader: inherit the default.
	switch {
	case m.SlackTriggers.IsUnknown():
		// Leave req.SlackTriggers nil: the key is omitted and the stored value
		// is left alone until the value resolves.
	case m.SlackTriggers.IsNull():
		// A non-nil POINTER to a NIL slice, which go-terrapod dereferences into
		// JSON null -- the only spelling of "go back to inheriting
		// slack.default_triggers". `&[]string{}` would send `[]`, which is the
		// different and equally real "post nothing".
		var inherit []string
		req.SlackTriggers = &inherit
	default:
		triggers := make([]string, 0, len(m.SlackTriggers.Elements()))
		for _, v := range m.SlackTriggers.Elements() {
			triggers = append(triggers, v.(types.String).ValueString())
		}
		req.SlackTriggers = &triggers
	}
	if !m.SlackEnabled.IsNull() && !m.SlackEnabled.IsUnknown() {
		v := m.SlackEnabled.ValueBool()
		req.SlackEnabled = &v
	}
	return req, diags
}

// readWorkspaceIntoModel populates the Terraform model from a typed
// go-terrapod Workspace. Replaces the previous Resource/Attribute-map
// based readResourceIntoModel — the SDK does the JSON:API parsing now.
func readWorkspaceIntoModel(ctx context.Context, ws *terrapod.Workspace, m *workspaceModel) diag.Diagnostics {
	var diags diag.Diagnostics

	m.ID = types.StringValue(ws.ID)
	m.Name = types.StringValue(ws.Name)
	m.ExecutionMode = types.StringValue(ws.ExecutionMode)
	m.AutoApplyMode = types.StringValue(ws.AutoApplyMode)
	m.ExecutionBackend = types.StringValue(ws.ExecutionBackend)
	m.Engine = types.StringValue(ws.Engine)
	m.PulumiBindPlan = types.BoolValue(ws.PulumiBindPlan)
	m.WorkingDirectory = types.StringValue(ws.WorkingDirectory)
	// Null rather than "" when the server reports nothing. The attribute is
	// Optional and not Computed, so a config that omits it plans null; writing
	// StringValue("") into state is the "provider produced inconsistent result
	// after apply" shape ConfigureParallelism carries a note about below.
	if ws.StorageLocation != "" {
		m.StorageLocation = types.StringValue(ws.StorageLocation)
	} else {
		m.StorageLocation = types.StringNull()
	}
	m.ResourceCPU = types.StringValue(ws.ResourceCPU)
	m.EEResourceCPU = types.StringValue(ws.EEResourceCPU)
	m.EEResourceMemory = types.StringValue(ws.EEResourceMemory)
	m.Parallelism = types.Int64Value(ws.Parallelism)
	// Null rather than 0 when the server reports nothing: 0 is not a legal
	// value (the server rejects it, because terraform reads -parallelism=0 as
	// "no limit"), so writing Int64Value(0) into state for an unset attribute
	// is the "provider produced inconsistent result after apply" shape.
	if ws.ConfigureParallelism != 0 {
		m.ConfigureParallelism = types.Int64Value(ws.ConfigureParallelism)
	} else {
		m.ConfigureParallelism = types.Int64Null()
	}
	m.ResourceMemory = types.StringValue(ws.ResourceMemory)
	m.VCSWorkflow = types.StringValue(ws.VCSWorkflow)
	m.AutoMerge = types.BoolValue(ws.AutoMerge)
	m.AutoMergeStrategy = types.StringValue(ws.AutoMergeStrategy)
	m.OwnerEmail = types.StringValue(ws.OwnerEmail)
	m.Locked = types.BoolValue(ws.Locked)
	m.CreatedAt = types.StringValue(ws.CreatedAt)
	m.UpdatedAt = types.StringValue(ws.UpdatedAt)

	// Nullable string fields — empty string from the SDK means absent
	// on the server; Terraform null preserves "computed-default" UX.
	// Both attributes take the server's one value, so a config using either
	// name reads back consistent and neither shows perpetual drift (#1559).
	if ws.EngineVersion != "" {
		m.EngineVersion = types.StringValue(ws.EngineVersion)
		m.TerraformVersion = types.StringValue(ws.EngineVersion)
	} else {
		m.EngineVersion = types.StringNull()
		m.TerraformVersion = types.StringNull()
	}
	m.TerragruntEnabled = types.BoolValue(ws.TerragruntEnabled)
	if ws.TerragruntVersion != "" {
		m.TerragruntVersion = types.StringValue(ws.TerragruntVersion)
	} else {
		m.TerragruntVersion = types.StringNull()
	}
	// Empty from the server means "inherit the deployment default" (#2010),
	// which is the normal case; null keeps an unpinned workspace out of the
	// diff for this Optional-only attribute.
	if ws.AnsibleVersion != "" {
		m.AnsibleVersion = types.StringValue(ws.AnsibleVersion)
	} else {
		m.AnsibleVersion = types.StringNull()
	}
	// Still null for an unset label -- the schema above records a deliberate
	// decision against Computed here -- but decided from what the configuration
	// asked for rather than only from the server's answer, so an EXPLICIT "" now
	// round-trips instead of failing the apply (#2310). Same shape as
	// `terrapod_autodiscovery_rule` and `terrapod_policy_set`.
	m.AnsibleExecutionEnvironment = optionalStringKeepingExplicitEmpty(
		m.AnsibleExecutionEnvironment, ws.AnsibleExecutionEnvironment)

	// Which operations the workspace has (#1966), read side. Straight
	// projections: both are Optional+Computed, so a null read-back is the
	// "inconsistent result after apply" shape, and `false` is a real value on
	// each. The SDK holds them as plain bools with no `omitempty`, precisely
	// so a false survives the round trip rather than vanishing as absent.
	m.PlanApplyEnabled = types.BoolValue(ws.PlanApplyEnabled)
	m.ConfigureEnabled = types.BoolValue(ws.ConfigureEnabled)
	m.HelmEnabled = types.BoolValue(ws.HelmEnabled)
	m.DefaultRunKind = types.StringValue(ws.DefaultRunKind)
	m.AutoConfigureEnabled = types.BoolValue(ws.AutoConfigureEnabled)
	m.ConfigureAfterApply = types.BoolValue(ws.ConfigureAfterApply)
	m.ConfigureAllHosts = types.BoolValue(ws.ConfigureAllHosts)
	// Host-key verification (#2318), read side. Unconditional like the five
	// above: Optional+Computed over a non-nullable column, so a null read-back is
	// the inconsistent-result shape and `false` is a real value rather than an
	// absence. The SDK holds it as a plain bool with no `omitempty`, which is
	// what lets an explicit `false` survive the round trip -- and a
	// default-TRUE attribute is where that visibly matters: if the write leg
	// dropped the false the server would answer `true` and the apply would FAIL,
	// where on a false-defaulting sibling the same bug agrees with itself and
	// goes unnoticed.
	// The host-key policy (#2592). Unconditional for the reason the lines above
	// give, and taken verbatim: the column is NOT NULL with a default and the
	// server stores what it was sent, so a configured value round-trips byte for
	// byte and there is no normalisation to make a configured policy differ from
	// the answer. That is what makes UseStateForUnknown safe here.
	m.SSHHostKeyPolicy = types.StringValue(ws.SSHHostKeyPolicy)
	// Scheduled configure (#2538), read side. Unconditional projections for
	// the reason the lines above give: all three are Optional+Computed over
	// non-nullable columns, so a null read-back is the inconsistent-result
	// shape, and the empty cron is a REAL value (no schedule) rather than an
	// absence. The strings are taken verbatim -- the server stores them that
	// way, and reshaping either here would make a configuration's own text
	// disagree with what comes back.
	m.ScheduledConfigureEnabled = types.BoolValue(ws.ScheduledConfigureEnabled)
	m.ScheduledConfigureCron = types.StringValue(ws.ScheduledConfigureCron)
	m.ScheduledConfigureTimezone = types.StringValue(ws.ScheduledConfigureTimezone)
	// #2033's pair, same shape: Optional+Computed over a non-nullable
	// column the SDK holds as a plain bool, so a false survives the round
	// trip and a null read-back is never the right answer.
	m.DynamicInventoryEnabled = types.BoolValue(ws.DynamicInventoryEnabled)
	m.InventoryScriptsEnabled = types.BoolValue(ws.InventoryScriptsEnabled)

	// #1929's remaining four, read side.
	//
	// `config_directory` is an ordinary non-nullable path now (#1966), so this
	// is an unconditional projection like `working_directory` below -- and it
	// must stay one. Mapping "" to null here, which is what the surrounding
	// `if x != ""` pattern would do, would make every workspace rooted at its
	// configuration version's root read back as null against a plan of "" and
	// fail the apply with "Provider produced inconsistent result after apply".
	m.ConfigDirectory = types.StringValue(ws.ConfigDirectory)
	// Empty is the server's own default for both, and these two are
	// Optional+Computed, so an empty value reads as null and keeps a workspace
	// that declares no default out of the diff -- the same arrangement as
	// `ansible_version` above.
	if ws.DefaultPlaybook != "" {
		m.DefaultPlaybook = types.StringValue(ws.DefaultPlaybook)
	} else {
		m.DefaultPlaybook = types.StringNull()
	}
	if ws.DefaultLimit != "" {
		m.DefaultLimit = types.StringValue(ws.DefaultLimit)
	} else {
		m.DefaultLimit = types.StringNull()
	}
	if ws.HardLimit != "" {
		m.HardLimit = types.StringValue(ws.HardLimit)
	} else {
		m.HardLimit = types.StringNull()
	}
	m.VCSRepoURL = types.StringValue(ws.VCSRepoURL)
	m.VCSBranch = types.StringValue(ws.VCSBranch)
	if ws.AgentPoolID != "" {
		m.AgentPoolID = types.StringValue(ws.AgentPoolID)
	} else {
		m.AgentPoolID = types.StringNull()
	}
	// Agent pool set (#1085) — same null-vs-empty rule as var_files above: a
	// config that never declared the attribute must not flip to `[]`, and a
	// config that declared `[]` must not flip to null.
	if m.AgentPoolIDs.IsNull() && len(ws.AgentPoolIDs) == 0 {
		m.AgentPoolIDs = types.ListNull(types.StringType)
	} else {
		apVal, apDiag := types.ListValueFrom(ctx, types.StringType, ws.AgentPoolIDs)
		diags.Append(apDiag...)
		m.AgentPoolIDs = apVal
	}
	// Computed-only, so it must ALWAYS be set from the server: leaving it
	// unknown after apply trips the framework's "inconsistent result after
	// apply" check (#684). Empty list rather than null when the workspace has
	// no pools, so the type is stable across reads.
	apnVal, apnDiag := types.ListValueFrom(ctx, types.StringType, ws.AgentPoolNames)
	diags.Append(apnDiag...)
	m.AgentPoolNames = apnVal
	m.VCSConnectionID = types.StringValue(ws.VCSConnectionID)

	// Drift detection
	m.DriftDetectionEnabled = types.BoolValue(ws.DriftDetectionEnabled)
	if ws.DriftDetectionIntervalSeconds != nil && *ws.DriftDetectionIntervalSeconds > 0 {
		m.DriftDetectionIntervalSeconds = types.Int64Value(*ws.DriftDetectionIntervalSeconds)
	} else {
		m.DriftDetectionIntervalSeconds = types.Int64Null()
	}

	// Security-scan (#1036) — server-provided, always defaulted.
	m.SecurityScanEnforcement = types.StringValue(ws.SecurityScanEnforcement)
	m.SecurityScanEngine = types.StringValue(ws.SecurityScanEngine)
	m.SecurityScanSeverityThreshold = types.StringValue(ws.SecurityScanSeverityThreshold)
	if ws.PlanExpirySeconds != nil && *ws.PlanExpirySeconds > 0 {
		m.PlanExpirySeconds = types.Int64Value(*ws.PlanExpirySeconds)
	} else {
		m.PlanExpirySeconds = types.Int64Null()
	}
	if ws.DriftStatus != "" {
		m.DriftStatus = types.StringValue(ws.DriftStatus)
	} else {
		m.DriftStatus = types.StringNull()
	}
	if ws.DriftLastCheckedAt != "" {
		m.DriftLastCheckedAt = types.StringValue(ws.DriftLastCheckedAt)
	} else {
		m.DriftLastCheckedAt = types.StringNull()
	}
	// Computed-only, so null is the right answer for "it has never fired" --
	// nothing in a configuration can disagree with it (#2538).
	if ws.ScheduledConfigureLastAt != "" {
		m.ScheduledConfigureLastAt = types.StringValue(ws.ScheduledConfigureLastAt)
	} else {
		m.ScheduledConfigureLastAt = types.StringNull()
	}
	if ws.DriftLatestRunID != "" {
		m.DriftLatestRunID = types.StringValue(ws.DriftLatestRunID)
	} else {
		m.DriftLatestRunID = types.StringNull()
	}

	// State + lifecycle + VCS poll status — read-only fields the server
	// surfaces for diagnostics and operator UX. Empty-string from the
	// SDK becomes Terraform null so a fresh workspace doesn't show
	// "empty string" values in the state diff.
	m.StateDiverged = types.BoolValue(ws.StateDiverged)
	if ws.LifecycleState != "" {
		m.LifecycleState = types.StringValue(ws.LifecycleState)
	} else {
		m.LifecycleState = types.StringNull()
	}
	if ws.LockReason != "" {
		m.LockReason = types.StringValue(ws.LockReason)
	} else {
		m.LockReason = types.StringNull()
	}
	if ws.LockedBy != "" {
		m.LockedBy = types.StringValue(ws.LockedBy)
	} else {
		m.LockedBy = types.StringNull()
	}
	if ws.LifecycleReason != "" {
		m.LifecycleReason = types.StringValue(ws.LifecycleReason)
	} else {
		m.LifecycleReason = types.StringNull()
	}
	if ws.VCSLastPolledAt != "" {
		m.VCSLastPolledAt = types.StringValue(ws.VCSLastPolledAt)
	} else {
		m.VCSLastPolledAt = types.StringNull()
	}
	if ws.VCSLastAttemptedAt != "" {
		m.VCSLastAttemptedAt = types.StringValue(ws.VCSLastAttemptedAt)
	} else {
		m.VCSLastAttemptedAt = types.StringNull()
	}
	if ws.VCSLastError != "" {
		m.VCSLastError = types.StringValue(ws.VCSLastError)
	} else {
		m.VCSLastError = types.StringNull()
	}
	if ws.VCSLastErrorAt != "" {
		m.VCSLastErrorAt = types.StringValue(ws.VCSLastErrorAt)
	} else {
		m.VCSLastErrorAt = types.StringNull()
	}
	if ws.AgentPoolName != "" {
		m.AgentPoolName = types.StringValue(ws.AgentPoolName)
	} else {
		m.AgentPoolName = types.StringNull()
	}
	if ws.VCSConnectionName != "" {
		m.VCSConnectionName = types.StringValue(ws.VCSConnectionName)
	} else {
		m.VCSConnectionName = types.StringNull()
	}

	// AI plan summary (#401). The server always returns a concrete
	// value for `ai-summary-mode` (defaulting to "default"); the
	// context is the empty string for new workspaces. Pin both to
	// concrete StringValues so Terraform doesn't see "unknown" drift.
	m.DebugMode = types.BoolValue(ws.DebugMode)
	m.AllowForkPRPlans = types.BoolValue(ws.AllowForkPRPlans)
	if ws.AISummaryMode != "" {
		m.AISummaryMode = types.StringValue(ws.AISummaryMode)
	} else {
		m.AISummaryMode = types.StringValue("default")
	}
	if ws.AIPolicyMode != "" {
		m.AIPolicyMode = types.StringValue(ws.AIPolicyMode)
	} else {
		m.AIPolicyMode = types.StringValue("default")
	}
	m.AISummaryContext = types.StringValue(ws.AISummaryContext)
	m.SlackChannel = types.StringValue(ws.SlackChannel)

	// Slack triggers (#2865). Keyed on NIL, never on len(): go-terrapod's
	// GetListAttr returns nil for JSON null and a non-nil empty slice for
	// `[]`, and those are the two DIFFERENT states this attribute exists to
	// carry -- inherit the deployment default, against post nothing. The
	// len() > 0 test the sibling lists above use would collapse them and make
	// "post nothing" unholdable in state, which is the shape that produces a
	// perpetual diff on a workspace that had deliberately gone quiet.
	if ws.SlackTriggers == nil {
		m.SlackTriggers = types.ListNull(types.StringType)
	} else {
		stVal, stDiag := types.ListValueFrom(ctx, types.StringType, ws.SlackTriggers)
		diags.Append(stDiag...)
		m.SlackTriggers = stVal
	}
	m.SlackEnabled = types.BoolValue(ws.SlackEnabled)
	m.EffectiveSlackChannel = types.StringValue(ws.EffectiveSlackChannel)
	// Null here is "every event, because nothing narrowed the set" rather than
	// an absence -- the server sends null only in that case and sends the
	// explicit list whenever a workspace or a default named one, even when it
	// names all four. Same nil test, for a different meaning.
	if ws.EffectiveSlackTriggers == nil {
		m.EffectiveSlackTriggers = types.ListNull(types.StringType)
	} else {
		etVal, etDiag := types.ListValueFrom(ctx, types.StringType, ws.EffectiveSlackTriggers)
		diags.Append(etDiag...)
		m.EffectiveSlackTriggers = etVal
	}
	m.SlackChannelSource = types.StringValue(ws.SlackChannelSource)

	// Var files — same null-vs-empty rule as trigger_prefixes above.
	if m.VarFiles.IsNull() && len(ws.VarFiles) == 0 {
		m.VarFiles = types.ListNull(types.StringType)
	} else {
		vfVal, vfDiag := types.ListValueFrom(ctx, types.StringType, ws.VarFiles)
		diags.Append(vfDiag...)
		m.VarFiles = vfVal
	}

	// Trigger prefixes — repo paths beyond `working_directory` that must
	// land in the sparse-checkout fetch.
	//
	// The null-vs-empty-list ambiguity is the most-bitten edge in the
	// terraform-plugin-framework Optional list pattern, and we've been
	// burned by both directions:
	//
	// - v0.35.4: Read coerced `[]` to null. A caller that declared
	//   `trigger_prefixes = []` got plan=[] / apply=null mismatch.
	// - v0.35.5: Read coerced null to `[]`. A caller that OMITTED the
	//   field got plan=null / apply=[] mismatch on the very first
	//   apply against the new provider.
	//
	// Right answer: respect what the prior state holds. The framework
	// passes the prior state into this function via `m`, so checking
	// `m.TriggerPrefixes.IsNull()` BEFORE we overwrite it lets us
	// preserve null when the caller's config + prior state were both
	// null and the API just returned its default empty list. Only
	// materialise as `[]` when the prior state already had a non-null
	// list (or when the API returned a populated list).
	if m.TriggerPrefixes.IsNull() && len(ws.TriggerPrefixes) == 0 {
		// prior null + server empty → preserve null (caller omitted it)
		m.TriggerPrefixes = types.ListNull(types.StringType)
	} else {
		tpVal, tpDiag := types.ListValueFrom(ctx, types.StringType, ws.TriggerPrefixes)
		diags.Append(tpDiag...)
		m.TriggerPrefixes = tpVal
	}

	// Drift-ignore rules (#482) — same null-vs-empty preservation rule
	// as trigger_prefixes. Server default `[]` is preserved as null in
	// state when the caller didn't declare the attribute.
	if m.DriftIgnoreRules.IsNull() && len(ws.DriftIgnoreRules) == 0 {
		m.DriftIgnoreRules = types.ListNull(types.StringType)
	} else {
		dirVal, dirDiag := types.ListValueFrom(ctx, types.StringType, ws.DriftIgnoreRules)
		diags.Append(dirDiag...)
		m.DriftIgnoreRules = dirVal
	}

	// Security-scan skip rules (#1036) — same null-vs-empty rule as drift_ignore_rules.
	if m.SecurityScanSkipRules.IsNull() && len(ws.SecurityScanSkipRules) == 0 {
		m.SecurityScanSkipRules = types.ListNull(types.StringType)
	} else {
		ssVal, ssDiag := types.ListValueFrom(ctx, types.StringType, ws.SecurityScanSkipRules)
		diags.Append(ssDiag...)
		m.SecurityScanSkipRules = ssVal
	}

	// Inventory paths (#1929) -- same null-vs-empty preservation rule as the
	// four lists above. Order is precedence, which ListValueFrom preserves.
	if m.InventoryPaths.IsNull() && len(ws.InventoryPaths) == 0 {
		m.InventoryPaths = types.ListNull(types.StringType)
	} else {
		ipVal, ipDiag := types.ListValueFrom(ctx, types.StringType, ws.InventoryPaths)
		diags.Append(ipDiag...)
		m.InventoryPaths = ipVal
	}
	// The playbook allow-list (#2527) -- same null-versus-empty rule. The
	// order carries no meaning here, unlike inventory_paths, but it is still
	// read back exactly as sent: re-ordering what the practitioner wrote is
	// "Provider produced inconsistent result after apply" however harmless
	// the new order would be at run time.
	if m.Playbooks.IsNull() && len(ws.Playbooks) == 0 {
		m.Playbooks = types.ListNull(types.StringType)
	} else {
		pbVal, pbDiag := types.ListValueFrom(ctx, types.StringType, ws.Playbooks)
		diags.Append(pbDiag...)
		m.Playbooks = pbVal
	}
	m.AnsibleCollections = ansibleCollectionsToState(ws.AnsibleCollections)

	// OIDC audiences (#1901) — a SELECTIVE read, unlike every other collection
	// here, because this is the one attribute whose read is wider than its
	// write. See ownedAudiences.
	oaVal, oaDiag := ownedAudiences(ctx, m.OIDCAudiences, ws.OIDCAudiences)
	diags.Append(oaDiag...)
	m.OIDCAudiences = oaVal

	// Labels — same null-vs-empty-map rule as trigger_prefixes above.
	// `len(nil-map) == 0` so an empty server map collapses to the
	// preserve-null branch when prior state was null.
	if m.Labels.IsNull() && len(ws.Labels) == 0 {
		m.Labels = types.MapNull(types.StringType)
	} else {
		val, d := types.MapValueFrom(ctx, types.StringType, ws.Labels)
		diags.Append(d...)
		m.Labels = val
	}
	return diags
}

// putRemoteStateConsumers declaratively replaces the producer's full
// consumer set via the #344 PUT endpoint. Empty `ids` means "remove
// all". Server-side enforces admin on the producer.
func putRemoteStateConsumers(ctx context.Context, c *terrapod.Client, workspaceID string, ids []string) error {
	items := make([]map[string]any, len(ids))
	for i, id := range ids {
		items[i] = map[string]any{"type": "workspaces", "id": id}
	}
	body, err := json.Marshal(map[string]any{"data": items})
	if err != nil {
		return err
	}
	_, err = c.Put(ctx, fmt.Sprintf("/api/v1/workspaces/%s/remote-state-consumers", workspaceID), body)
	return err
}

// readRemoteStateConsumers reads the producer's outbound consumer
// workspace IDs and returns them as a terraform Set<string>. A null
// Set is returned on error (caller decides whether to surface it).
func readRemoteStateConsumers(ctx context.Context, c *terrapod.Client, workspaceID string) (types.Set, diag.Diagnostics) {
	var diags diag.Diagnostics
	url := fmt.Sprintf("/api/v1/workspaces/%s/remote-state-consumers?filter[remote-state-consumer][type]=outbound", workspaceID)
	data, err := c.Get(ctx, url)
	if err != nil {
		diags.AddError("Failed to read remote_state_consumers", err.Error())
		return types.SetNull(types.StringType), diags
	}
	items, err := terrapod.ParseResourceList(data)
	if err != nil {
		diags.AddError("Failed to parse remote_state_consumers response", err.Error())
		return types.SetNull(types.StringType), diags
	}
	vals := make([]attr.Value, 0, len(items))
	for i := range items {
		if v := terrapod.GetRelationshipID(&items[i], "consumer"); v != "" {
			vals = append(vals, types.StringValue(v))
		}
	}
	s, d := types.SetValue(types.StringType, vals)
	diags.Append(d...)
	return s, diags
}

// applyConsumersFromPlan PUTs the plan's remote_state_consumers to the
// server iff the attribute is non-null. Null in plan ⇒ unmanaged here
// (server side left intact). Empty set ⇒ explicit "remove all".
func applyConsumersFromPlan(ctx context.Context, c *terrapod.Client, workspaceID string, plan types.Set) error {
	if plan.IsNull() || plan.IsUnknown() {
		return nil
	}
	elems := plan.Elements()
	ids := make([]string, 0, len(elems))
	for _, v := range elems {
		s, ok := v.(types.String)
		if !ok || s.IsNull() || s.IsUnknown() {
			continue
		}
		ids = append(ids, s.ValueString())
	}
	return putRemoteStateConsumers(ctx, c, workspaceID, ids)
}
