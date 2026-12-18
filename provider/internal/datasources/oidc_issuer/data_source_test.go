package oidc_issuer

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/hashicorp/terraform-plugin-framework/datasource"
	"github.com/hashicorp/terraform-plugin-framework/tfsdk"
	"github.com/hashicorp/terraform-plugin-go/tftypes"

	terrapod "github.com/mattrobinsonsre/terrapod/go-terrapod"
)

// ── Schema ───────────────────────────────────────────────────────────────────

// `name` is the one writable attribute and it is REQUIRED, which is what makes
// this the singular of the pair: `terrapod_oidc_issuers` takes nothing and
// returns the set. An Optional `name` would be a data source that sometimes
// selects and sometimes does not, and the "does not" branch would have to invent
// an answer.
func TestNameIsTheOnlyInputAndItIsRequired(t *testing.T) {
	ctx := context.Background()
	var resp datasource.SchemaResponse
	NewDataSource().Schema(ctx, datasource.SchemaRequest{}, &resp)
	if resp.Diagnostics.HasError() {
		t.Fatalf("schema: %v", resp.Diagnostics)
	}

	attrs := resp.Schema.Attributes
	// An exact count rather than a floor: a fourth attribute here is a surface
	// change nobody asked for, and a floor is structurally blind to growth.
	if len(attrs) != 3 {
		t.Errorf("unexpected attribute count %d: %v", len(attrs), attrs)
	}
	for _, name := range []string{"name", "issuer_url", "audience"} {
		if _, ok := attrs[name]; !ok {
			t.Errorf("attribute %q is missing", name)
		}
	}
	if !attrs["name"].IsRequired() {
		t.Error("name must be Required: this data source selects ONE issuer")
	}
	for _, name := range []string{"issuer_url", "audience"} {
		if !attrs[name].IsComputed() {
			t.Errorf("%q must be Computed", name)
		}
		if attrs[name].IsOptional() || attrs[name].IsRequired() {
			t.Errorf("%q must not be writable", name)
		}
	}
}

// ── Read ─────────────────────────────────────────────────────────────────────

func TestItSelectsTheNamedIssuer(t *testing.T) {
	ctx := context.Background()
	d := &oidcIssuerDataSource{tc: fakeClient(t, func(w http.ResponseWriter, _ *http.Request) {
		writeIssuers(w, `
		  {"type":"oidc-trust-issuers","id":"github","attributes":{
		     "name":"github","issuer-url":"https://token.actions.githubusercontent.com",
		     "audience":"https://tp.example","is-self":false}},
		  {"type":"oidc-trust-issuers","id":"gitlab","attributes":{
		     "name":"gitlab","issuer-url":"https://gitlab.com",
		     "audience":"https://other.example","is-self":false}}`)
	})}

	m := readWithName(t, ctx, d, "gitlab")
	// The SECOND entry deliberately, so a Read that returned the first match of
	// anything -- or simply the head of the list -- fails here.
	if got := m.IssuerURL.ValueString(); got != "https://gitlab.com" {
		t.Errorf("issuer_url = %q", got)
	}
	if got := m.Audience.ValueString(); got != "https://other.example" {
		t.Errorf("audience = %q, want the one belonging to the NAMED issuer", got)
	}
	if got := m.Name.ValueString(); got != "gitlab" {
		t.Errorf("name = %q: the configured value must survive into state", got)
	}
}

// `self` is selectable by name like any other entry. Asserted because this data
// source could plausibly have been written to refuse it -- `self` is not a
// federation partner -- and a grant may legitimately name it.
func TestSelfIsSelectableLikeAnyOtherIssuer(t *testing.T) {
	ctx := context.Background()
	d := &oidcIssuerDataSource{tc: fakeClient(t, func(w http.ResponseWriter, _ *http.Request) {
		writeIssuers(w, `
		  {"type":"oidc-trust-issuers","id":"self","attributes":{
		     "name":"self","issuer-url":"urn:terrapod:self",
		     "audience":"urn:terrapod:self","is-self":true}}`)
	})}

	m := readWithName(t, ctx, d, "self")
	// Verbatim: normalising the URN into an https URL would report something no
	// token will ever present.
	if got := m.IssuerURL.ValueString(); got != "urn:terrapod:self" {
		t.Errorf("issuer_url = %q, want the sentinel carried verbatim", got)
	}
}

// THE POINT OF THE DATA SOURCE. A name that is not declared must fail the PLAN,
// because the API accepts a grant naming an undeclared issuer and that grant
// then simply never matches -- a failure with no symptom until a pipeline cannot
// authenticate. Returning empty state here, or null attributes, would let that
// grant be applied.
func TestAnUndeclaredNameIsAnErrorRatherThanEmptyState(t *testing.T) {
	ctx := context.Background()
	d := &oidcIssuerDataSource{tc: fakeClient(t, func(w http.ResponseWriter, _ *http.Request) {
		writeIssuers(w, `
		  {"type":"oidc-trust-issuers","id":"github","attributes":{
		     "name":"github","issuer-url":"https://token.actions.githubusercontent.com",
		     "audience":"https://tp.example","is-self":false}}`)
	})}

	var config oidcIssuerModel
	resp := datasource.ReadResponse{State: emptyState(t)}
	d.Read(ctx, datasource.ReadRequest{Config: configWithName(t, "gitlab")}, &resp)
	_ = config

	if !resp.Diagnostics.HasError() {
		t.Fatal("an undeclared issuer must fail the plan, not yield empty state")
	}
	summary := resp.Diagnostics.Errors()[0].Summary()
	detail := resp.Diagnostics.Errors()[0].Detail()
	if !strings.Contains(summary, "gitlab") {
		t.Errorf("the error must name what was asked for: %q", summary)
	}
	// It lists what IS declared, so the practitioner can see a typo immediately
	// rather than going to someone's values.yaml to find out.
	if !strings.Contains(detail, "github") {
		t.Errorf("the error must list what is declared: %q", detail)
	}
	// And it says where the list comes from, because this is a chart change
	// rather than a Terraform one -- which is not obvious from the error alone.
	if !strings.Contains(detail, "oidc_trust.issuers") {
		t.Errorf("the error must say where the list comes from: %q", detail)
	}
}

// A deployment declaring nothing is the DEFAULT state, so the error has to be
// legible rather than an empty "declared: " with nothing after it.
func TestTheErrorIsLegibleWhenNothingIsDeclaredAtAll(t *testing.T) {
	ctx := context.Background()
	d := &oidcIssuerDataSource{tc: fakeClient(t, func(w http.ResponseWriter, _ *http.Request) {
		writeIssuers(w, "")
	})}

	resp := datasource.ReadResponse{State: emptyState(t)}
	d.Read(ctx, datasource.ReadRequest{Config: configWithName(t, "github")}, &resp)
	if !resp.Diagnostics.HasError() {
		t.Fatal("expected an error")
	}
	if detail := resp.Diagnostics.Errors()[0].Detail(); !strings.Contains(detail, "none") {
		t.Errorf("an empty deployment must be said in words, not left blank: %q", detail)
	}
}

// Distinct from the one above: a 403 is "we could not find out", where an
// undeclared name is "we found out, and it is not there". Reporting the first as
// the second would send a practitioner to fix a chart that is already correct.
func TestAServerErrorIsNotReportedAsAnUndeclaredIssuer(t *testing.T) {
	ctx := context.Background()
	d := &oidcIssuerDataSource{tc: fakeClient(t, func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusForbidden)
		_, _ = w.Write([]byte(`{"errors":[{"detail":"Admin access required","status":"403"}]}`))
	})}

	resp := datasource.ReadResponse{State: emptyState(t)}
	d.Read(ctx, datasource.ReadRequest{Config: configWithName(t, "github")}, &resp)
	if !resp.Diagnostics.HasError() {
		t.Fatal("a 403 must be reported")
	}
	if summary := resp.Diagnostics.Errors()[0].Summary(); strings.Contains(summary, "No OIDC issuer named") {
		t.Errorf("a 403 is being reported as an undeclared issuer: %q", summary)
	}
}

// ── Helpers ──────────────────────────────────────────────────────────────────

func readWithName(t *testing.T, ctx context.Context, d *oidcIssuerDataSource, name string) oidcIssuerModel {
	t.Helper()
	resp := datasource.ReadResponse{State: emptyState(t)}
	d.Read(ctx, datasource.ReadRequest{Config: configWithName(t, name)}, &resp)
	if resp.Diagnostics.HasError() {
		t.Fatalf("read: %v", resp.Diagnostics)
	}
	var m oidcIssuerModel
	if diag := resp.State.Get(ctx, &m); diag.HasError() {
		t.Fatalf("state: %v", diag)
	}
	return m
}

func fakeClient(t *testing.T, h http.HandlerFunc) *terrapod.Client {
	t.Helper()
	srv := httptest.NewServer(h)
	t.Cleanup(srv.Close)
	tc, err := terrapod.NewClient(terrapod.Options{BaseURL: srv.URL, Token: "test-token"})
	if err != nil {
		t.Fatalf("building a client against the fake: %v", err)
	}
	return tc
}

func writeIssuers(w http.ResponseWriter, resources string) {
	w.Header().Set("Content-Type", "application/vnd.api+json")
	_, _ = w.Write([]byte(`{"data":[` + resources + `],"meta":{"total-count":0}}`))
}

func schemaOf(t *testing.T) (datasource.SchemaResponse, tftypes.Object) {
	t.Helper()
	ctx := context.Background()
	var resp datasource.SchemaResponse
	NewDataSource().Schema(ctx, datasource.SchemaRequest{}, &resp)
	objType, ok := resp.Schema.Type().TerraformType(ctx).(tftypes.Object)
	if !ok {
		t.Fatal("the schema's terraform type is not an object")
	}
	return resp, objType
}

func emptyState(t *testing.T) tfsdk.State {
	t.Helper()
	resp, objType := schemaOf(t)
	return tfsdk.State{Schema: resp.Schema, Raw: tftypes.NewValue(objType, nil)}
}

// configWithName is what `data "terrapod_oidc_issuer" "x" { name = "..." }`
// produces: the one writable attribute set, the computed ones null.
func configWithName(t *testing.T, name string) tfsdk.Config {
	t.Helper()
	resp, objType := schemaOf(t)
	attrs := make(map[string]tftypes.Value, len(objType.AttributeTypes))
	for attr, ty := range objType.AttributeTypes {
		if attr == "name" {
			attrs[attr] = tftypes.NewValue(ty, name)
			continue
		}
		attrs[attr] = tftypes.NewValue(ty, nil)
	}
	return tfsdk.Config{Schema: resp.Schema, Raw: tftypes.NewValue(objType, attrs)}
}
