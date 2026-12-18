// Package oidc_grant implements the terrapod_oidc_grant resource (#2782).
package oidc_grant

import (
	"context"
	"errors"
	"fmt"

	"github.com/hashicorp/terraform-plugin-framework/diag"
	"github.com/hashicorp/terraform-plugin-framework/path"
	"github.com/hashicorp/terraform-plugin-framework/resource"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema/booldefault"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema/planmodifier"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema/stringdefault"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema/stringplanmodifier"
	"github.com/hashicorp/terraform-plugin-framework/types"

	terrapod "github.com/mattrobinsonsre/terrapod/go-terrapod"
	"github.com/mattrobinsonsre/terrapod/provider/internal/client"
)

type oidcGrantModel struct {
	ID             types.String `tfsdk:"id"`
	Name           types.String `tfsdk:"name"`
	Issuer         types.String `tfsdk:"issuer"`
	Conditions     types.Map    `tfsdk:"conditions"`
	Roles          types.List   `tfsdk:"roles"`
	Description    types.String `tfsdk:"description"`
	Enabled        types.Bool   `tfsdk:"enabled"`
	IssuerDeclared types.Bool   `tfsdk:"issuer_declared"`
	// Both NULLABLE and both Optional-only -- see the schema below for why neither is
	// Computed. A null here is a real, round-tripping value meaning "inherit".
	TokenTTLSeconds    types.Int64  `tfsdk:"token_ttl_seconds"`
	TokenMaxTTLSeconds types.Int64  `tfsdk:"token_max_ttl_seconds"`
	CreatedAt          types.String `tfsdk:"created_at"`
	UpdatedAt          types.String `tfsdk:"updated_at"`
	CreatedBy          types.String `tfsdk:"created_by"`
	LastUsedAt         types.String `tfsdk:"last_used_at"`
}

var (
	_ resource.Resource                = &oidcGrantResource{}
	_ resource.ResourceWithImportState = &oidcGrantResource{}
)

type oidcGrantResource struct {
	client *client.Client
	tc     *terrapod.Client
}

func NewResource() resource.Resource { return &oidcGrantResource{} }

func (r *oidcGrantResource) Metadata(_ context.Context, req resource.MetadataRequest, resp *resource.MetadataResponse) {
	resp.TypeName = req.ProviderTypeName + "_oidc_grant"
}

func (r *oidcGrantResource) Schema(_ context.Context, _ resource.SchemaRequest, resp *resource.SchemaResponse) {
	resp.Schema = schema.Schema{
		Description: "Manages an inbound OIDC grant — the thing a workload identity ASSUMES to obtain a short-lived Terrapod token, under an issuer the Helm chart has declared. A Vault JWT auth role is the nearest prior art: it binds claims and confers roles, exactly as this does. The issuer LIST stays chart configuration, deliberately, because adding one is adding a root of trust; a grant under an already-trusted issuer is ordinary RBAC-governed data. A grant names roles and nothing is set on a role, so deleting the grant withdraws it without touching them. Requires platform admin.",
		Attributes: map[string]schema.Attribute{
			"id":   schema.StringAttribute{Computed: true, Description: "Grant ID.", PlanModifiers: []planmodifier.String{stringplanmodifier.UseStateForUnknown()}},
			"name": schema.StringAttribute{Required: true, Description: "Unique handle, and what the exchange names — a client must send `grant: \"<name>\"` to say which grant it is assuming — so this is also what the audit row and the resource address carry, rather than a UUID.", PlanModifiers: []planmodifier.String{stringplanmodifier.RequiresReplace()}},
			"issuer": schema.StringAttribute{
				Required: true,
				// The NAME, not the URL -- the URL is the chart's to change, and a grant
				// pinning it would silently stop matching after a legitimate issuer
				// migration. A name the chart no longer declares is refused on CREATE and
				// tolerated on UPDATE, so a grant can still be repointed or disabled
				// after its issuer is withdrawn; read `issuer_declared` to see which.
				Description: "Name of an entry in api.config.oidc_trust.issuers, or the reserved \"self\". Not the issuer URL.",
			},
			"conditions": schema.MapAttribute{
				ElementType: types.StringType,
				Required:    true,
				// AND, and exact equality. The inverse of login claim mapping on both
				// axes, because assuming a grant IS the authentication.
				Description: "Claim equality conditions, ALL of which must hold, matched by exact equality — never a pattern, so there is no value meaning \"any\". A claim the presented token does not carry REFUSES. At least one is required: a grant with none is \"trust every identity this issuer will mint\".",
			},
			"roles": schema.ListAttribute{
				ElementType: types.StringType,
				Required:    true,
				// Conferred, not narrowed: an exchanged token has no owner whose roles it
				// could be a subset of, which is why this is `roles` and not the
				// `pinned_roles` an API token carries.
				Description: "The roles the exchanged token carries, and the whole of what it can do. At least one is required. A platform role (admin, audit) is refused: a pipeline that can administer the platform can rewrite the grant that let it in.",
			},
			"description": schema.StringAttribute{Optional: true, Computed: true, Default: stringdefault.StaticString(""), Description: "Free-text note."},
			"enabled":     schema.BoolAttribute{Optional: true, Computed: true, Default: booldefault.StaticBool(true), Description: "Set false to stop honouring the grant without deleting it — the reversible half of a revocation."},
			// Optional WITHOUT Computed, deliberately, and this is the one decision on
			// these attributes worth stating. The server stores exactly what is sent and
			// echoes it back verbatim INCLUDING null -- `_grant_json` returns the column
			// with no default resolved into it, because the default is applied at the
			// exchange so that lowering a deployment-wide setting moves every inheriting
			// grant. So a null configuration round-trips to a null result and the apply is
			// consistent.
			//
			// Adding Computed would make an absent attribute "known after apply", which
			// invites the provider to leave the stored value alone rather than clear it --
			// and that is exactly how an attribute becomes impossible to unset once it has
			// been set once. There is no server-side value for Computed to carry here.
			"token_ttl_seconds": schema.Int64Attribute{
				Optional: true,
				// SECONDS, as both prior arts express it: Vault's `token_ttl` and AWS's
				// `DurationSeconds`.
				Description: "Default lifetime, in seconds, of the token an exchange under this grant mints — Vault's `token_ttl`. Omit to inherit one hour. Bounded by `token_max_ttl_seconds` when that is set, and by the deployment's `auth.service_token_max_ttl_hours` either way: a grant may only ever narrow a lifetime, never extend one, and a value above either ceiling is refused when the grant is written.",
			},
			"token_max_ttl_seconds": schema.Int64Attribute{
				Optional: true,
				// The grant's own ceiling, which is what a requested duration is clamped
				// to -- Vault's `token_max_ttl`, AWS's `MaxSessionDuration`.
				Description: "This grant's own ceiling, in seconds, on the lifetime of a token exchanged under it — Vault's `token_max_ttl`, AWS's `MaxSessionDuration`. Omit to inherit the deployment's `auth.service_token_max_ttl_hours`; a value above it is refused when the grant is written. A pipeline may ask the exchange for a shorter duration than the grant's default, and a request longer than this ceiling is CLAMPED to it rather than refused — the exchange's refusals are deliberately one indistinguishable message, so refusing would tell an unauthenticated caller what the ceiling is. The caller reads what it actually got from the response's `expires-at`.",
			},
			"issuer_declared": schema.BoolAttribute{Computed: true, Description: "Whether the issuer this grant names is still declared in the chart. A grant whose issuer has been removed is kept and refused at the exchange, because removing an issuer IS the withdrawal of trust — so this is how an inert grant is visible without diffing against the values file."},
			"created_at":      schema.StringAttribute{Computed: true, Description: "Creation timestamp.", PlanModifiers: []planmodifier.String{stringplanmodifier.UseStateForUnknown()}},
			"updated_at":      schema.StringAttribute{Computed: true, Description: "Update timestamp."},
			"created_by":      schema.StringAttribute{Computed: true, Description: "Who created it.", PlanModifiers: []planmodifier.String{stringplanmodifier.UseStateForUnknown()}},
			"last_used_at":    schema.StringAttribute{Computed: true, Description: "When a token was last exchanged under it, so an unused grant is visible."},
		},
	}
}

func (r *oidcGrantResource) Configure(_ context.Context, req resource.ConfigureRequest, resp *resource.ConfigureResponse) {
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

func conditionsFrom(m types.Map) map[string]string {
	out := map[string]string{}
	if m.IsNull() || m.IsUnknown() {
		return out
	}
	for k, v := range m.Elements() {
		if s, ok := v.(types.String); ok {
			out[k] = s.ValueString()
		}
	}
	return out
}

func rolesFrom(m types.List) []string {
	if m.IsNull() || m.IsUnknown() {
		return nil
	}
	out := make([]string, 0, len(m.Elements()))
	for _, v := range m.Elements() {
		if s, ok := v.(types.String); ok {
			out = append(out, s.ValueString())
		}
	}
	return out
}

// secondsFrom reads a nullable lifetime out of the plan. nil means the configuration
// names none, which on a create omits the attribute and on an update sends JSON null --
// the two acts the server distinguishes, and both of which must resolve to "inherit".
//
// NO transform and NO clamping here: the server refuses a value above the grant's or the
// deployment's ceiling with a 422 naming the field, and coercing one into range would
// store something other than what was configured, which is the shape that fails an apply
// with "Provider produced inconsistent result".
func secondsFrom(v types.Int64) *int64 {
	if v.IsNull() || v.IsUnknown() {
		return nil
	}
	n := v.ValueInt64()
	return &n
}

func (r *oidcGrantResource) Create(ctx context.Context, req resource.CreateRequest, resp *resource.CreateResponse) {
	var plan oidcGrantModel
	resp.Diagnostics.Append(req.Plan.Get(ctx, &plan)...)
	if resp.Diagnostics.HasError() {
		return
	}
	p, err := r.tc.CreateOIDCGrant(ctx, terrapod.CreateOIDCGrantRequest{
		Name:        plan.Name.ValueString(),
		Issuer:      plan.Issuer.ValueString(),
		Conditions:  conditionsFrom(plan.Conditions),
		Roles:       rolesFrom(plan.Roles),
		Description: plan.Description.ValueString(),
		Enabled:     plan.Enabled.ValueBool(),
		// nil where the configuration names none, which the server reads as "inherit".
		// NOT a zero: 0 is refused by the write boundary, so sending one would turn an
		// unset attribute into a 422.
		TokenTTLSeconds:    secondsFrom(plan.TokenTTLSeconds),
		TokenMaxTTLSeconds: secondsFrom(plan.TokenMaxTTLSeconds),
	})
	if err != nil {
		resp.Diagnostics.AddError("Create failed", err.Error())
		return
	}
	readFromSDK(ctx, p, &plan, &resp.Diagnostics)
	resp.Diagnostics.Append(resp.State.Set(ctx, &plan)...)
}

func (r *oidcGrantResource) Read(ctx context.Context, req resource.ReadRequest, resp *resource.ReadResponse) {
	var state oidcGrantModel
	resp.Diagnostics.Append(req.State.Get(ctx, &state)...)
	if resp.Diagnostics.HasError() {
		return
	}
	p, err := r.tc.GetOIDCGrant(ctx, state.ID.ValueString())
	if err != nil {
		var nf *terrapod.NotFoundError
		if errors.As(err, &nf) {
			resp.State.RemoveResource(ctx)
			return
		}
		resp.Diagnostics.AddError("Read failed", err.Error())
		return
	}
	readFromSDK(ctx, p, &state, &resp.Diagnostics)
	resp.Diagnostics.Append(resp.State.Set(ctx, &state)...)
}

func (r *oidcGrantResource) Update(ctx context.Context, req resource.UpdateRequest, resp *resource.UpdateResponse) {
	var plan oidcGrantModel
	resp.Diagnostics.Append(req.Plan.Get(ctx, &plan)...)
	if resp.Diagnostics.HasError() {
		return
	}
	issuer := plan.Issuer.ValueString()
	conds := conditionsFrom(plan.Conditions)
	roles := rolesFrom(plan.Roles)
	desc := plan.Description.ValueString()
	enabled := plan.Enabled.ValueBool()
	// Both lifetimes are ALWAYS sent, which is what the double pointer is for. This
	// resource sends its whole desired state on every update, so an attribute removed
	// from the configuration plans as null and must reach the server AS null: omitting
	// it would leave the stored value standing, the next read would return it, and the
	// apply would fail with "Provider produced inconsistent result after apply".
	ttl := secondsFrom(plan.TokenTTLSeconds)
	maxTTL := secondsFrom(plan.TokenMaxTTLSeconds)
	p, err := r.tc.UpdateOIDCGrant(ctx, plan.ID.ValueString(), terrapod.UpdateOIDCGrantRequest{
		Issuer:             &issuer,
		Conditions:         &conds,
		Roles:              &roles,
		Description:        &desc,
		Enabled:            &enabled,
		TokenTTLSeconds:    &ttl,
		TokenMaxTTLSeconds: &maxTTL,
	})
	if err != nil {
		resp.Diagnostics.AddError("Update failed", err.Error())
		return
	}
	readFromSDK(ctx, p, &plan, &resp.Diagnostics)
	resp.Diagnostics.Append(resp.State.Set(ctx, &plan)...)
}

func (r *oidcGrantResource) Delete(ctx context.Context, req resource.DeleteRequest, resp *resource.DeleteResponse) {
	var state oidcGrantModel
	resp.Diagnostics.Append(req.State.Get(ctx, &state)...)
	if resp.Diagnostics.HasError() {
		return
	}
	if err := r.tc.DeleteOIDCGrant(ctx, state.ID.ValueString()); err != nil {
		var nf *terrapod.NotFoundError
		if !errors.As(err, &nf) {
			resp.Diagnostics.AddError("Delete failed", err.Error())
		}
	}
}

func (r *oidcGrantResource) ImportState(ctx context.Context, req resource.ImportStateRequest, resp *resource.ImportStateResponse) {
	resource.ImportStatePassthroughID(ctx, path.Root("id"), req, resp)
}

func readFromSDK(ctx context.Context, p *terrapod.OIDCGrant, m *oidcGrantModel, diags *diag.Diagnostics) {
	m.ID = types.StringValue(p.ID)
	m.Name = types.StringValue(p.Name)
	// The server stores the issuer NAME verbatim and echoes it, so this round-trips. It is
	// deliberately NOT normalised server-side, which is what lets a configured value equal
	// the result and keeps every apply consistent.
	m.Issuer = types.StringValue(p.Issuer)

	// Both are REQUIRED, so neither is ever legitimately null -- an empty map or list
	// would be a grant the write boundary refuses. Emitting an empty collection rather
	// than a null keeps the result equal to any configuration that could have produced it.
	conds := p.Conditions
	if conds == nil {
		conds = map[string]string{}
	}
	cv, d := types.MapValueFrom(ctx, types.StringType, conds)
	diags.Append(d...)
	m.Conditions = cv

	roles := p.Roles
	if roles == nil {
		roles = []string{}
	}
	rv, d2 := types.ListValueFrom(ctx, types.StringType, roles)
	diags.Append(d2...)
	m.Roles = rv

	// A nil lifetime is a NULL in state, not a zero: the grant names none and inherits,
	// and that is what the configuration said. Writing 0 here would disagree with every
	// configuration that could have produced it.
	m.TokenTTLSeconds = types.Int64PointerValue(p.TokenTTLSeconds)
	m.TokenMaxTTLSeconds = types.Int64PointerValue(p.TokenMaxTTLSeconds)

	m.Description = types.StringValue(p.Description)
	m.Enabled = types.BoolValue(p.Enabled)
	m.IssuerDeclared = types.BoolValue(p.IssuerDeclared)
	m.CreatedAt = types.StringValue(p.CreatedAt)
	m.UpdatedAt = types.StringValue(p.UpdatedAt)
	m.CreatedBy = types.StringValue(p.CreatedBy)
	m.LastUsedAt = types.StringValue(p.LastUsedAt)
}
