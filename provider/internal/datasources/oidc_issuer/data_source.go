// Package oidc_issuer implements the terrapod_oidc_issuer data source (#2782):
// ONE declared issuer, looked up by name.
//
// The sibling `terrapod_oidc_issuers` enumerates them; this one answers the
// question a practitioner actually has, which is "what must my pipeline present
// for THIS issuer" -- reading an audience out of the plural form means a `for`
// expression with an `if` and a `one()` around it, for a single value.
//
// The reason it is worth a second data source rather than a map attribute on the
// first is that THIS ONE IS THE ASSERTION. A name that is not declared fails the
// PLAN, naming the issuer and listing what is declared, so a grant written
// against it cannot be applied -- where a map lookup yields null and carries on,
// and a `precondition` over the plural form only helps the practitioner who
// remembered to write one. Referencing `data.terrapod_oidc_issuer.x.name` as the
// grant's `issuer` therefore makes the dependency real: an undeclared issuer
// stops the run rather than producing a grant that silently never matches.
//
// That mirrors `terrapod_workspace` beside `terrapod_workspaces`: singular takes
// a required argument and selects one, plural takes none and returns the set.
package oidc_issuer

import (
	"context"
	"fmt"
	"sort"
	"strings"

	"github.com/hashicorp/terraform-plugin-framework/datasource"
	"github.com/hashicorp/terraform-plugin-framework/datasource/schema"
	"github.com/hashicorp/terraform-plugin-framework/types"

	terrapod "github.com/mattrobinsonsre/terrapod/go-terrapod"
	"github.com/mattrobinsonsre/terrapod/provider/internal/client"
)

var _ datasource.DataSource = &oidcIssuerDataSource{}

type oidcIssuerDataSource struct {
	tc *terrapod.Client
}

type oidcIssuerModel struct {
	Name      types.String `tfsdk:"name"`
	IssuerURL types.String `tfsdk:"issuer_url"`
	Audience  types.String `tfsdk:"audience"`
}

// NewDataSource returns a new single-OIDC-issuer data source.
func NewDataSource() datasource.DataSource {
	return &oidcIssuerDataSource{}
}

func (d *oidcIssuerDataSource) Metadata(_ context.Context, req datasource.MetadataRequest, resp *datasource.MetadataResponse) {
	resp.TypeName = req.ProviderTypeName + "_oidc_issuer"
}

func (d *oidcIssuerDataSource) Schema(_ context.Context, _ datasource.SchemaRequest, resp *datasource.SchemaResponse) {
	resp.Schema = schema.Schema{
		Description: "One OIDC issuer this deployment trusts, by name — what a " +
			"`terrapod_oidc_grant`'s `issuer` may be set to, and the `audience` a pipeline " +
			"federating through it must present. A name that is not declared fails the plan, " +
			"so referencing this from a grant makes an undeclared issuer stop the run instead " +
			"of producing a grant that silently never matches. Use " +
			"`terrapod_oidc_issuers` to enumerate them instead.",
		Attributes: map[string]schema.Attribute{
			"name": schema.StringAttribute{
				Required: true,
				Description: "The issuer's name, as declared under `api.config.oidc_trust.issuers`. " +
					"Set a grant's `issuer` from this attribute rather than repeating the literal, " +
					"so the grant cannot name something this data source did not find.",
			},
			"issuer_url": schema.StringAttribute{
				Computed:    true,
				Description: "The `iss` a presented token must carry, exactly as the deployment declares it.",
			},
			"audience": schema.StringAttribute{
				Computed: true,
				Description: "The `aud` a presented token must carry — what the pipeline's own " +
					"OIDC configuration has to request. Never empty: an empty audience would read " +
					"as 'any audience', which is the one thing it must not mean.",
			},
		},
	}
}

func (d *oidcIssuerDataSource) Configure(_ context.Context, req datasource.ConfigureRequest, resp *datasource.ConfigureResponse) {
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

func (d *oidcIssuerDataSource) Read(ctx context.Context, req datasource.ReadRequest, resp *datasource.ReadResponse) {
	var config oidcIssuerModel
	resp.Diagnostics.Append(req.Config.Get(ctx, &config)...)
	if resp.Diagnostics.HasError() {
		return
	}
	wanted := config.Name.ValueString()

	// Read all and select here rather than asking the server for one: there is no
	// by-name route, the list is Helm configuration and therefore tiny, and doing
	// it this way is what lets the refusal below NAME what is declared.
	declared, err := d.tc.ListDeclaredOIDCIssuers(ctx)
	if err != nil {
		resp.Diagnostics.AddError("Failed to read the declared OIDC issuers", err.Error())
		return
	}

	names := make([]string, 0, len(declared))
	for _, iss := range declared {
		names = append(names, iss.Name)
		if iss.Name != wanted {
			continue
		}
		config.IssuerURL = types.StringValue(iss.IssuerURL)
		config.Audience = types.StringValue(iss.Audience)
		resp.Diagnostics.Append(resp.State.Set(ctx, &config)...)
		return
	}

	sort.Strings(names)
	declaredList := strings.Join(names, ", ")
	if declaredList == "" {
		declaredList = "none — api.config.oidc_trust.issuers is empty"
	}
	// An ERROR rather than empty state, and this is the whole point of the data
	// source: declaring an issuer is Helm configuration, so a grant naming one that
	// is not declared is accepted by the API and then simply never matches. Failing
	// the plan is the only moment that mistake is cheap to find.
	resp.Diagnostics.AddError(
		fmt.Sprintf("No OIDC issuer named %q is declared", wanted),
		"The issuer list comes from `api.config.oidc_trust.issuers` in the Helm chart and "+
			"cannot be changed through the API, so this is a chart change rather than a "+
			"Terraform one.\n\nDeclared on this deployment: "+declaredList,
	)
}
