// Package oidc_trust_policy implements the terrapod_oidc_trust_policy resource (#2782).
package oidc_trust_policy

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

type oidcTrustPolicyModel struct {
	ID             types.String `tfsdk:"id"`
	Name           types.String `tfsdk:"name"`
	Issuer         types.String `tfsdk:"issuer"`
	Conditions     types.Map    `tfsdk:"conditions"`
	PinnedRoles    types.List   `tfsdk:"pinned_roles"`
	Description    types.String `tfsdk:"description"`
	Enabled        types.Bool   `tfsdk:"enabled"`
	IssuerDeclared types.Bool   `tfsdk:"issuer_declared"`
	CreatedAt      types.String `tfsdk:"created_at"`
	UpdatedAt      types.String `tfsdk:"updated_at"`
	CreatedBy      types.String `tfsdk:"created_by"`
	LastUsedAt     types.String `tfsdk:"last_used_at"`
}

var (
	_ resource.Resource                = &oidcTrustPolicyResource{}
	_ resource.ResourceWithImportState = &oidcTrustPolicyResource{}
)

type oidcTrustPolicyResource struct {
	client *client.Client
	tc     *terrapod.Client
}

func NewResource() resource.Resource { return &oidcTrustPolicyResource{} }

func (r *oidcTrustPolicyResource) Metadata(_ context.Context, req resource.MetadataRequest, resp *resource.MetadataResponse) {
	resp.TypeName = req.ProviderTypeName + "_oidc_trust_policy"
}

func (r *oidcTrustPolicyResource) Schema(_ context.Context, _ resource.SchemaRequest, resp *resource.SchemaResponse) {
	resp.Schema = schema.Schema{
		Description: "Manages an inbound OIDC trust policy — a principal Terrapod will mint a token for, under an issuer the Helm chart has declared. This is the GRANT half of federation; the issuer list itself is deliberately chart configuration, because adding one is adding a root of trust. A policy names a role and nothing is set on the role, so removing the policy withdraws the grant without touching the role. Requires platform admin.",
		Attributes: map[string]schema.Attribute{
			"id":   schema.StringAttribute{Computed: true, Description: "Policy ID.", PlanModifiers: []planmodifier.String{stringplanmodifier.UseStateForUnknown()}},
			"name": schema.StringAttribute{Required: true, Description: "Unique handle, so the policy can be referenced in an audit row and a resource address without carrying a UUID around.", PlanModifiers: []planmodifier.String{stringplanmodifier.RequiresReplace()}},
			"issuer": schema.StringAttribute{
				Required: true,
				// The NAME, not the URL -- the URL is the chart's to change, and a policy
				// pinning it would silently stop matching after a legitimate issuer
				// migration. A name the chart no longer declares is refused on CREATE and
				// tolerated on UPDATE, so a policy can still be repointed or disabled
				// after its issuer is withdrawn; read `issuer_declared` to see which.
				Description: "Name of an entry in api.config.oidc_trust.issuers, or the reserved \"self\". Not the issuer URL.",
			},
			"conditions": schema.MapAttribute{
				ElementType: types.StringType,
				Required:    true,
				// AND, and exact equality. The inverse of login claim mapping on both
				// axes, because a trust policy IS the authentication.
				Description: "Claim equality conditions, ALL of which must hold, matched by exact equality — never a pattern, so there is no value meaning \"any\". A claim the presented token does not carry REFUSES. At least one is required: a policy with none is \"trust every identity this issuer will mint\".",
			},
			"pinned_roles": schema.ListAttribute{
				ElementType: types.StringType,
				Required:    true,
				Description: "The exchanged token's absolute ceiling, not an addition to anything the subject already holds. At least one is required. A platform role (admin, audit) is refused: a pipeline that can administer the platform can rewrite the trust that granted it.",
			},
			"description":     schema.StringAttribute{Optional: true, Computed: true, Default: stringdefault.StaticString(""), Description: "Free-text note."},
			"enabled":         schema.BoolAttribute{Optional: true, Computed: true, Default: booldefault.StaticBool(true), Description: "Set false to stop honouring the policy without deleting it — the reversible half of a revocation."},
			"issuer_declared": schema.BoolAttribute{Computed: true, Description: "Whether the issuer this policy names is still declared in the chart. A policy whose issuer has been removed is kept and refused at the exchange, because removing an issuer IS the withdrawal of trust — so this is how an inert policy is visible without diffing against the values file."},
			"created_at":      schema.StringAttribute{Computed: true, Description: "Creation timestamp.", PlanModifiers: []planmodifier.String{stringplanmodifier.UseStateForUnknown()}},
			"updated_at":      schema.StringAttribute{Computed: true, Description: "Update timestamp."},
			"created_by":      schema.StringAttribute{Computed: true, Description: "Who created it.", PlanModifiers: []planmodifier.String{stringplanmodifier.UseStateForUnknown()}},
			"last_used_at":    schema.StringAttribute{Computed: true, Description: "When a token was last exchanged under it, so an unused policy is visible."},
		},
	}
}

func (r *oidcTrustPolicyResource) Configure(_ context.Context, req resource.ConfigureRequest, resp *resource.ConfigureResponse) {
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

func (r *oidcTrustPolicyResource) Create(ctx context.Context, req resource.CreateRequest, resp *resource.CreateResponse) {
	var plan oidcTrustPolicyModel
	resp.Diagnostics.Append(req.Plan.Get(ctx, &plan)...)
	if resp.Diagnostics.HasError() {
		return
	}
	p, err := r.tc.CreateOIDCTrustPolicy(ctx, terrapod.CreateOIDCTrustPolicyRequest{
		Name:        plan.Name.ValueString(),
		Issuer:      plan.Issuer.ValueString(),
		Conditions:  conditionsFrom(plan.Conditions),
		PinnedRoles: rolesFrom(plan.PinnedRoles),
		Description: plan.Description.ValueString(),
		Enabled:     plan.Enabled.ValueBool(),
	})
	if err != nil {
		resp.Diagnostics.AddError("Create failed", err.Error())
		return
	}
	readFromSDK(ctx, p, &plan, &resp.Diagnostics)
	resp.Diagnostics.Append(resp.State.Set(ctx, &plan)...)
}

func (r *oidcTrustPolicyResource) Read(ctx context.Context, req resource.ReadRequest, resp *resource.ReadResponse) {
	var state oidcTrustPolicyModel
	resp.Diagnostics.Append(req.State.Get(ctx, &state)...)
	if resp.Diagnostics.HasError() {
		return
	}
	p, err := r.tc.GetOIDCTrustPolicy(ctx, state.ID.ValueString())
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

func (r *oidcTrustPolicyResource) Update(ctx context.Context, req resource.UpdateRequest, resp *resource.UpdateResponse) {
	var plan oidcTrustPolicyModel
	resp.Diagnostics.Append(req.Plan.Get(ctx, &plan)...)
	if resp.Diagnostics.HasError() {
		return
	}
	issuer := plan.Issuer.ValueString()
	conds := conditionsFrom(plan.Conditions)
	roles := rolesFrom(plan.PinnedRoles)
	desc := plan.Description.ValueString()
	enabled := plan.Enabled.ValueBool()
	p, err := r.tc.UpdateOIDCTrustPolicy(ctx, plan.ID.ValueString(), terrapod.UpdateOIDCTrustPolicyRequest{
		Issuer:      &issuer,
		Conditions:  &conds,
		PinnedRoles: &roles,
		Description: &desc,
		Enabled:     &enabled,
	})
	if err != nil {
		resp.Diagnostics.AddError("Update failed", err.Error())
		return
	}
	readFromSDK(ctx, p, &plan, &resp.Diagnostics)
	resp.Diagnostics.Append(resp.State.Set(ctx, &plan)...)
}

func (r *oidcTrustPolicyResource) Delete(ctx context.Context, req resource.DeleteRequest, resp *resource.DeleteResponse) {
	var state oidcTrustPolicyModel
	resp.Diagnostics.Append(req.State.Get(ctx, &state)...)
	if resp.Diagnostics.HasError() {
		return
	}
	if err := r.tc.DeleteOIDCTrustPolicy(ctx, state.ID.ValueString()); err != nil {
		var nf *terrapod.NotFoundError
		if !errors.As(err, &nf) {
			resp.Diagnostics.AddError("Delete failed", err.Error())
		}
	}
}

func (r *oidcTrustPolicyResource) ImportState(ctx context.Context, req resource.ImportStateRequest, resp *resource.ImportStateResponse) {
	resource.ImportStatePassthroughID(ctx, path.Root("id"), req, resp)
}

func readFromSDK(ctx context.Context, p *terrapod.OIDCTrustPolicy, m *oidcTrustPolicyModel, diags *diag.Diagnostics) {
	m.ID = types.StringValue(p.ID)
	m.Name = types.StringValue(p.Name)
	// The server stores the issuer NAME verbatim and echoes it, so this round-trips. It is
	// deliberately NOT normalised server-side, which is what lets a configured value equal
	// the result and keeps every apply consistent.
	m.Issuer = types.StringValue(p.Issuer)

	// Both are REQUIRED, so neither is ever legitimately null -- an empty map or list
	// would be a policy the write boundary refuses. Emitting an empty collection rather
	// than a null keeps the result equal to any configuration that could have produced it.
	conds := p.Conditions
	if conds == nil {
		conds = map[string]string{}
	}
	cv, d := types.MapValueFrom(ctx, types.StringType, conds)
	diags.Append(d...)
	m.Conditions = cv

	roles := p.PinnedRoles
	if roles == nil {
		roles = []string{}
	}
	rv, d2 := types.ListValueFrom(ctx, types.StringType, roles)
	diags.Append(d2...)
	m.PinnedRoles = rv

	m.Description = types.StringValue(p.Description)
	m.Enabled = types.BoolValue(p.Enabled)
	m.IssuerDeclared = types.BoolValue(p.IssuerDeclared)
	m.CreatedAt = types.StringValue(p.CreatedAt)
	m.UpdatedAt = types.StringValue(p.UpdatedAt)
	m.CreatedBy = types.StringValue(p.CreatedBy)
	m.LastUsedAt = types.StringValue(p.LastUsedAt)
}
