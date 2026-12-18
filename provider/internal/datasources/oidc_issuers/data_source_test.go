package oidc_issuers

import (
	"context"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/hashicorp/terraform-plugin-framework/datasource"
	"github.com/hashicorp/terraform-plugin-framework/tfsdk"
	"github.com/hashicorp/terraform-plugin-go/tftypes"

	terrapod "github.com/mattrobinsonsre/terrapod/go-terrapod"
)

// ── Schema ───────────────────────────────────────────────────────────────────

func TestSchemaShape(t *testing.T) {
	ctx := context.Background()
	var resp datasource.SchemaResponse
	NewDataSource().Schema(ctx, datasource.SchemaRequest{}, &resp)
	if resp.Diagnostics.HasError() {
		t.Fatalf("schema: %v", resp.Diagnostics)
	}

	attrs := resp.Schema.Attributes
	for _, name := range []string{"names", "issuers"} {
		if _, ok := attrs[name]; !ok {
			t.Errorf("attribute %q is missing", name)
		}
	}
	// An exact count, not a floor: a THIRD top-level attribute appearing here is a
	// surface change nobody asked for, and the two that exist are the whole of the
	// contract. Growth is the thing to notice, which a floor cannot see.
	if len(attrs) != 2 {
		t.Errorf("unexpected attribute count %d: %v", len(attrs), attrs)
	}

	// Everything is Computed: a practitioner writes nothing here. An Optional
	// attribute would be a filter, and a filter that silently returned a subset is
	// exactly how a precondition comes to assert over the wrong set.
	for name, a := range attrs {
		if !a.IsComputed() {
			t.Errorf("%q must be Computed", name)
		}
		if a.IsOptional() || a.IsRequired() {
			t.Errorf("%q must not be writable: this data source takes no input", name)
		}
	}
}

// The nested object is the contract an operator writes `for_each` over, so its
// keys are pinned by name and by count. `is_self` is deliberately ABSENT: every
// issuer is described by its own fields, and sorting them into kinds here would
// make one entry special in a report whose job is to say what is declared.
func TestTheNestedIssuerCarriesExactlyItsThreeFields(t *testing.T) {
	ctx := context.Background()
	_, objType := schemaOf(t)
	issuers, ok := objType.AttributeTypes["issuers"].(tftypes.List)
	if !ok {
		t.Fatalf("issuers is not a list: %T", objType.AttributeTypes["issuers"])
	}
	elem, ok := issuers.ElementType.(tftypes.Object)
	if !ok {
		t.Fatalf("issuers element is not an object: %T", issuers.ElementType)
	}
	for _, name := range []string{"name", "issuer_url", "audience"} {
		if _, ok := elem.AttributeTypes[name]; !ok {
			t.Errorf("issuers.%s is missing", name)
		}
	}
	if _, ok := elem.AttributeTypes["is_self"]; ok {
		t.Error("issuers.is_self is present: every issuer is described by its own fields, " +
			"so there is no per-issuer special case here")
	}
	if len(elem.AttributeTypes) != 3 {
		t.Errorf("unexpected nested attribute count %d: %v", len(elem.AttributeTypes), elem.AttributeTypes)
	}
	_ = ctx
}

// ── Driven through the data source ───────────────────────────────────────────

func TestReadCarriesEveryIssuerAndItsDetail(t *testing.T) {
	ctx := context.Background()
	var gotPath string
	d := &oidcIssuersDataSource{tc: fakeClient(t, func(w http.ResponseWriter, req *http.Request) {
		gotPath = req.URL.Path
		writeIssuers(w, `
		  {"type":"oidc-trust-issuers","id":"github","attributes":{
		     "name":"github","issuer-url":"https://token.actions.githubusercontent.com",
		     "audience":"https://tp.example","is-self":false}},
		  {"type":"oidc-trust-issuers","id":"self","attributes":{
		     "name":"self","issuer-url":"urn:terrapod:self",
		     "audience":"urn:terrapod:self","is-self":true}}`)
	})}

	resp := datasource.ReadResponse{State: emptyState(t)}
	d.Read(ctx, datasource.ReadRequest{Config: emptyConfig(t)}, &resp)
	if resp.Diagnostics.HasError() {
		t.Fatalf("read: %v", resp.Diagnostics)
	}
	if gotPath != "/api/v1/oidc-grants/issuers" {
		t.Errorf("unexpected path %q", gotPath)
	}

	var m oidcIssuersModel
	if d := resp.State.Get(ctx, &m); d.HasError() {
		t.Fatalf("state: %v", d)
	}
	if len(m.Names.Elements()) != 2 || len(m.Issuers.Elements()) != 2 {
		t.Fatalf("names = %v, issuers = %v", m.Names, m.Issuers)
	}

	// `self` is carried like any other entry rather than filtered out or flagged.
	// Asserted because the two halves pull in opposite directions: the data source
	// treats every issuer alike, and `self` is still a name a grant may use, so
	// dropping it would make the join key incomplete in the one case that needs it.
	names := m.Names.String()
	for _, want := range []string{"github", "self"} {
		if !contains(names, want) {
			t.Errorf("names does not carry %q: %s", want, names)
		}
	}
	// The URN reaches the practitioner verbatim. A data source that normalised it
	// into an https URL would report something no token will ever present.
	if !contains(m.Issuers.String(), "urn:terrapod:self") {
		t.Errorf("the self entry's issuer_url is not carried verbatim: %s", m.Issuers.String())
	}
}

// The ordering is the server's, and `names` and `issuers` must agree on it --
// otherwise `names[i]` and `issuers[i]` describe different issuers, which is the
// one way a reader could be misled while every individual value is correct.
func TestNamesAndIssuersAgreeOnOrder(t *testing.T) {
	ctx := context.Background()
	d := &oidcIssuersDataSource{tc: fakeClient(t, func(w http.ResponseWriter, _ *http.Request) {
		writeIssuers(w, `
		  {"type":"oidc-trust-issuers","id":"alpha","attributes":{
		     "name":"alpha","issuer-url":"https://a.example","audience":"aud-a","is-self":false}},
		  {"type":"oidc-trust-issuers","id":"beta","attributes":{
		     "name":"beta","issuer-url":"https://b.example","audience":"aud-b","is-self":false}},
		  {"type":"oidc-trust-issuers","id":"gamma","attributes":{
		     "name":"gamma","issuer-url":"https://c.example","audience":"aud-c","is-self":false}}`)
	})}

	resp := datasource.ReadResponse{State: emptyState(t)}
	d.Read(ctx, datasource.ReadRequest{Config: emptyConfig(t)}, &resp)
	if resp.Diagnostics.HasError() {
		t.Fatalf("read: %v", resp.Diagnostics)
	}
	var m oidcIssuersModel
	if d := resp.State.Get(ctx, &m); d.HasError() {
		t.Fatalf("state: %v", d)
	}

	gotNames := m.Names.String()
	gotIssuers := m.Issuers.String()
	for i, want := range []string{"alpha", "beta", "gamma"} {
		if indexOf(gotNames, want) < 0 {
			t.Fatalf("names is missing %q: %s", want, gotNames)
		}
		if i > 0 {
			prev := []string{"alpha", "beta", "gamma"}[i-1]
			if indexOf(gotNames, prev) > indexOf(gotNames, want) {
				t.Errorf("names is out of order: %s", gotNames)
			}
			if indexOf(gotIssuers, prev) > indexOf(gotIssuers, want) {
				t.Errorf("issuers is out of order: %s", gotIssuers)
			}
		}
	}
}

// A deployment that declares nothing is the DEFAULT state, not an error, and
// both attributes must come back as empty lists rather than null -- a
// practitioner running `contains(names, "github")` against it should get false,
// not an error about a null value.
func TestNoDeclaredIssuersIsAnEmptyListNeverNull(t *testing.T) {
	ctx := context.Background()
	d := &oidcIssuersDataSource{tc: fakeClient(t, func(w http.ResponseWriter, _ *http.Request) {
		writeIssuers(w, "")
	})}

	resp := datasource.ReadResponse{State: emptyState(t)}
	d.Read(ctx, datasource.ReadRequest{Config: emptyConfig(t)}, &resp)
	if resp.Diagnostics.HasError() {
		t.Fatalf("read: %v", resp.Diagnostics)
	}
	var m oidcIssuersModel
	if d := resp.State.Get(ctx, &m); d.HasError() {
		t.Fatalf("state: %v", d)
	}
	if m.Names.IsNull() || m.Issuers.IsNull() {
		t.Errorf("null rather than empty: names=%v issuers=%v", m.Names, m.Issuers)
	}
	if len(m.Names.Elements()) != 0 || len(m.Issuers.Elements()) != 0 {
		t.Errorf("expected empty, got names=%v issuers=%v", m.Names, m.Issuers)
	}
}

// A server error must surface as a diagnostic rather than as an empty list: an
// empty list is a real answer here, so swallowing the error would report "no
// issuers are declared" for a deployment that declares several -- and a
// precondition built on it would then refuse a perfectly good grant.
func TestAServerErrorIsADiagnosticAndNotAnEmptyList(t *testing.T) {
	ctx := context.Background()
	d := &oidcIssuersDataSource{tc: fakeClient(t, func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusForbidden)
		_, _ = w.Write([]byte(`{"errors":[{"detail":"Admin access required","status":"403"}]}`))
	})}

	resp := datasource.ReadResponse{State: emptyState(t)}
	d.Read(ctx, datasource.ReadRequest{Config: emptyConfig(t)}, &resp)
	if !resp.Diagnostics.HasError() {
		t.Fatal("a 403 must be reported, not read as an empty issuer list")
	}
}

// ── Helpers ──────────────────────────────────────────────────────────────────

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

// emptyConfig is what an empty `data "terrapod_oidc_issuers" "x" {}` block
// produces: every attribute null, because there is nothing a practitioner can
// write. Filling one here would let Read pass without having fetched anything.
func emptyConfig(t *testing.T) tfsdk.Config {
	t.Helper()
	resp, objType := schemaOf(t)
	attrs := make(map[string]tftypes.Value, len(objType.AttributeTypes))
	for name, ty := range objType.AttributeTypes {
		attrs[name] = tftypes.NewValue(ty, nil)
	}
	return tfsdk.Config{Schema: resp.Schema, Raw: tftypes.NewValue(objType, attrs)}
}

func contains(haystack, needle string) bool { return indexOf(haystack, needle) >= 0 }

func indexOf(haystack, needle string) int {
	for i := 0; i+len(needle) <= len(haystack); i++ {
		if haystack[i:i+len(needle)] == needle {
			return i
		}
	}
	return -1
}
