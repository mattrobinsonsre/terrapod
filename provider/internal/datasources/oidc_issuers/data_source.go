// Package oidc_issuers implements the terrapod_oidc_issuers data source (#2782):
// the issuer names a `terrapod_oidc_grant` may name, read back from the
// deployment rather than copied out of a chart or a document.
//
// It exists because the issuer list is the ONE half of inbound OIDC federation
// that Terraform cannot manage. Declaring an issuer is adding a root of trust,
// so it is Helm configuration deliberately; writing a grant under an
// already-trusted issuer is ordinary RBAC-governed data and is a resource. That
// split leaves the resource's `issuer` field referring to something no
// configuration in the same workspace can produce, which is the shape that goes
// wrong quietly: a grant naming an issuer that is later REMOVED from the chart
// keeps existing and stops matching, with nothing in Terraform saying so.
//
// So this is the join key rather than a convenience. It lets a practitioner
// assert in a precondition that the issuer they are about to name is actually
// declared, and it lets `for_each` drive a grant per declared issuer.
//
// `audience` is the operationally interesting field and is why this carries more
// than names: a pipeline must present the audience its issuer entry declares or
// the exchange refuses it, and that value lives only in the chart -- so without
// this, configuring the pipeline half means reading someone's values.yaml.
//
// Every issuer is treated identically. There is no per-issuer special case here
// and deliberately so: a data source whose job is to report what is declared
// should describe each entry by its own fields, not sort them into kinds. An
// entry naming itself tells a reader what it is.
package oidc_issuers

import (
	"context"
	"fmt"

	"github.com/hashicorp/terraform-plugin-framework/attr"
	"github.com/hashicorp/terraform-plugin-framework/datasource"
	"github.com/hashicorp/terraform-plugin-framework/datasource/schema"
	"github.com/hashicorp/terraform-plugin-framework/types"

	terrapod "github.com/mattrobinsonsre/terrapod/go-terrapod"
	"github.com/mattrobinsonsre/terrapod/provider/internal/client"
)

var _ datasource.DataSource = &oidcIssuersDataSource{}

type oidcIssuersDataSource struct {
	tc *terrapod.Client
}

type issuerModel struct {
	Name      types.String `tfsdk:"name"`
	IssuerURL types.String `tfsdk:"issuer_url"`
	Audience  types.String `tfsdk:"audience"`
}

type oidcIssuersModel struct {
	Names   types.List `tfsdk:"names"`
	Issuers types.List `tfsdk:"issuers"`
}

// NewDataSource returns a new OIDC issuer data source.
func NewDataSource() datasource.DataSource {
	return &oidcIssuersDataSource{}
}

func (d *oidcIssuersDataSource) Metadata(_ context.Context, req datasource.MetadataRequest, resp *datasource.MetadataResponse) {
	resp.TypeName = req.ProviderTypeName + "_oidc_issuers"
}

func (d *oidcIssuersDataSource) Schema(_ context.Context, _ datasource.SchemaRequest, resp *datasource.SchemaResponse) {
	resp.Schema = schema.Schema{
		Description: "The OIDC issuers this deployment trusts, which is what a " +
			"`terrapod_oidc_grant`'s `issuer` may name. Declaring an issuer is adding a root " +
			"of trust and is therefore Helm configuration rather than a resource — so read it " +
			"back here instead of copying a name out of someone's values.yaml, and assert in " +
			"a precondition that the issuer you are about to name is actually declared.",
		Attributes: map[string]schema.Attribute{
			"names": schema.ListAttribute{
				Computed:    true,
				ElementType: types.StringType,
				Description: "Every name valid in a grant's `issuer`, sorted. This is the flat " +
					"list because `issuer` takes a NAME: it is the join key between this data " +
					"source and the resource, which is why it is here rather than left to a " +
					"`for` expression over `issuers`.",
			},
			"issuers": schema.ListNestedAttribute{
				Computed: true,
				Description: "The same issuers with their detail, in the same order. " +
					"`audience` is the field that earns this: a pipeline must present the " +
					"audience its entry declares or the exchange refuses it, and that value " +
					"lives only in the chart.",
				NestedObject: schema.NestedAttributeObject{
					Attributes: map[string]schema.Attribute{
						"name": schema.StringAttribute{
							Computed:    true,
							Description: "What a grant's `issuer` names.",
						},
						"issuer_url": schema.StringAttribute{
							Computed: true,
							Description: "The `iss` a presented token must carry, exactly as the " +
								"deployment declares it.",
						},
						"audience": schema.StringAttribute{
							Computed: true,
							Description: "The `aud` a presented token must carry. Never empty: an " +
								"empty audience would read as 'any audience', which is the one " +
								"thing it must not mean.",
						},
					},
				},
			},
		},
	}
}

func (d *oidcIssuersDataSource) Configure(_ context.Context, req datasource.ConfigureRequest, resp *datasource.ConfigureResponse) {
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

func (d *oidcIssuersDataSource) Read(ctx context.Context, req datasource.ReadRequest, resp *datasource.ReadResponse) {
	var config oidcIssuersModel
	resp.Diagnostics.Append(req.Config.Get(ctx, &config)...)
	if resp.Diagnostics.HasError() {
		return
	}

	declared, err := d.tc.ListDeclaredOIDCIssuers(ctx)
	if err != nil {
		resp.Diagnostics.AddError("Failed to read the declared OIDC issuers", err.Error())
		return
	}

	// An empty list, never null. A deployment that declares no issuer at all is a
	// legitimate state -- it is the default -- and `contains(...names, "github")`
	// against it must answer false rather than erroring about a null value.
	names := make([]string, 0, len(declared))
	issuers := make([]issuerModel, 0, len(declared))
	for _, iss := range declared {
		names = append(names, iss.Name)
		issuers = append(issuers, issuerModel{
			Name:      types.StringValue(iss.Name),
			IssuerURL: types.StringValue(iss.IssuerURL),
			Audience:  types.StringValue(iss.Audience),
		})
	}

	nameList, diags := types.ListValueFrom(ctx, types.StringType, names)
	resp.Diagnostics.Append(diags...)
	issuerList, diags := types.ListValueFrom(ctx, issuerObjectType(), issuers)
	resp.Diagnostics.Append(diags...)
	if resp.Diagnostics.HasError() {
		return
	}
	config.Names = nameList
	config.Issuers = issuerList

	resp.Diagnostics.Append(resp.State.Set(ctx, &config)...)
}

// issuerObjectType is the element type of `issuers`, kept beside `issuerModel`
// so the two cannot drift: a mismatch between them is a runtime conversion error
// rather than a compile error, which is the one failure mode a reader cannot see
// by looking at either half alone.
func issuerObjectType() types.ObjectType {
	return types.ObjectType{AttrTypes: map[string]attr.Type{
		"name":       types.StringType,
		"issuer_url": types.StringType,
		"audience":   types.StringType,
	}}
}
