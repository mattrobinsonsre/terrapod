package provider

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/hashicorp/terraform-plugin-framework/diag"
	"github.com/hashicorp/terraform-plugin-framework/provider"
	"github.com/hashicorp/terraform-plugin-framework/tfsdk"
	"github.com/hashicorp/terraform-plugin-framework/types"
	"github.com/hashicorp/terraform-plugin-go/tftypes"
)

// ── Resolving the presented token ────────────────────────────────────────────

// EXACTLY ONE source, asserted in both directions. Neither cannot work; both
// means one is silently unused, and which one would be an implementation detail
// a practitioner should never have to know.
func TestBothTokenAndTokenFileIsRefused(t *testing.T) {
	clearOIDCEnv(t)
	_, diags := oidcTokenFromConfig(&terrapodProviderModel{
		OIDCToken:     types.StringValue("a-token"),
		OIDCTokenFile: types.StringValue("/tmp/does-not-matter"),
	})
	if !diags.HasError() {
		t.Fatal("two sources for one value must be refused, not silently resolved")
	}
	if s := diags.Errors()[0].Summary(); !strings.Contains(s, "token_file") {
		t.Errorf("the refusal must name both: %q", s)
	}
}

func TestNeitherTokenNorTokenFileIsRefused(t *testing.T) {
	clearOIDCEnv(t)
	_, diags := oidcTokenFromConfig(&terrapodProviderModel{})
	if !diags.HasError() {
		t.Fatal("no token must be refused")
	}
	// It names the env vars, because in CI the value almost always comes from
	// the job rather than from the configuration.
	if d := diags.Errors()[0].Detail(); !strings.Contains(d, envOIDCTokenFile) {
		t.Errorf("the refusal must name the environment fallback: %q", d)
	}
}

// A file written by a shell carries a trailing newline, and a JWT with one
// appended is not a JWT -- it fails signature verification at the server with
// the same indistinguishable message as a genuinely untrusted token, which is
// the worst possible place to discover a whitespace bug.
func TestTheTokenFileIsTrimmed(t *testing.T) {
	clearOIDCEnv(t)
	dir := t.TempDir()
	path := filepath.Join(dir, "token")
	if err := os.WriteFile(path, []byte("  the.jwt.value\n\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	got, diags := oidcTokenFromConfig(&terrapodProviderModel{OIDCTokenFile: types.StringValue(path)})
	if diags.HasError() {
		t.Fatalf("read: %v", diags)
	}
	if got != "the.jwt.value" {
		t.Errorf("got %q, want the trimmed value", got)
	}
}

// The path is the one thing here that is a property of this job's filesystem
// rather than of the deployment, so it is the one a practitioner can act on.
func TestAnUnreadableTokenFileNamesThePath(t *testing.T) {
	clearOIDCEnv(t)
	_, diags := oidcTokenFromConfig(&terrapodProviderModel{
		OIDCTokenFile: types.StringValue("/nonexistent/terrapod-oidc-token"),
	})
	if !diags.HasError() {
		t.Fatal("expected an error")
	}
	if d := diags.Errors()[0].Detail(); !strings.Contains(d, "/nonexistent/terrapod-oidc-token") {
		t.Errorf("the error must name the path: %q", d)
	}
}

// An explicit attribute beats the ambient variable, the same precedence every
// provider attribute follows. Asserted with BOTH set and DIFFERENT, so a
// resolution that read the environment unconditionally fails here.
func TestTheAttributeBeatsTheEnvironment(t *testing.T) {
	clearOIDCEnv(t)
	t.Setenv(envOIDCToken, "from-the-environment")
	got, diags := oidcTokenFromConfig(&terrapodProviderModel{OIDCToken: types.StringValue("from-the-block")})
	if diags.HasError() {
		t.Fatalf("resolve: %v", diags)
	}
	if got != "from-the-block" {
		t.Errorf("got %q: an explicit attribute must beat the environment", got)
	}
}

// And the converse, which is the shape most CI configuration wants: an empty
// `oidc_grant {}` block filled entirely from the job's own variables.
func TestTheEnvironmentFillsTheDetails(t *testing.T) {
	clearOIDCEnv(t)
	t.Setenv(envOIDCToken, "from-the-environment")
	got, diags := oidcTokenFromConfig(&terrapodProviderModel{})
	if diags.HasError() {
		t.Fatalf("resolve: %v", diags)
	}
	if got != "from-the-environment" {
		t.Errorf("got %q, want the environment value", got)
	}
}

// ── Assuming the grant ───────────────────────────────────────────────────────

func TestTheGrantIsRequired(t *testing.T) {
	clearOIDCEnv(t)
	_, diags := exchangeForToken(context.Background(), "tp.example", false,
		&terrapodProviderModel{OIDCToken: types.StringValue("a.jwt.value")})
	if !diags.HasError() {
		t.Fatal("no grant must be refused")
	}
	if s := diags.Errors()[0].Summary(); !strings.Contains(s, "grant") {
		t.Errorf("the refusal must name what is missing: %q", s)
	}
}

func TestTheGrantComesFromTheEnvironmentToo(t *testing.T) {
	clearOIDCEnv(t)
	t.Setenv(envOIDCGrant, "release-publisher")

	var gotBody map[string]any
	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewDecoder(r.Body).Decode(&gotBody)
		w.Header().Set("Content-Type", "application/vnd.api+json")
		_, _ = w.Write([]byte(`{"data":{"type":"exchanged-tokens","id":"at-1","attributes":{
		    "token":"tp-token","expires-at":"2030-01-01T00:00:00Z","roles":["audit"],
		    "grant":"release-publisher"}}}`))
	}))
	t.Cleanup(srv.Close)

	token, diags := exchangeForTokenAgainst(t, srv.URL, &terrapodProviderModel{
		OIDCToken: types.StringValue("a.jwt.value"),
	})
	if diags.HasError() {
		t.Fatalf("exchange: %v", diags)
	}
	if token != "tp-token" {
		t.Errorf("got %q, want the exchanged token", token)
	}
	// The grant reaches the wire from the environment, which is the whole claim.
	if attrs(t, gotBody)["grant"] != "release-publisher" {
		t.Errorf("the request did not carry the grant from the environment: %v", gotBody)
	}
}

// A requested duration must reach the wire, or the attribute is decorative --
// and it is the one thing a caller can ask for, so a dropped value means every
// exchange silently takes the grant's default.
func TestTheDurationReachesTheWire(t *testing.T) {
	clearOIDCEnv(t)
	var gotBody map[string]any
	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewDecoder(r.Body).Decode(&gotBody)
		w.Header().Set("Content-Type", "application/vnd.api+json")
		_, _ = w.Write([]byte(`{"data":{"type":"exchanged-tokens","id":"at-1","attributes":{
		    "token":"tp-token","expires-at":"2030-01-01T00:00:00Z","roles":["audit"],
		    "grant":"g"}}}`))
	}))
	t.Cleanup(srv.Close)

	_, diags := exchangeForTokenAgainst(t, srv.URL, &terrapodProviderModel{
		OIDCGrant:    types.StringValue("g"),
		OIDCToken:    types.StringValue("a.jwt.value"),
		OIDCDuration: types.Int64Value(900),
	})
	if diags.HasError() {
		t.Fatalf("exchange: %v", diags)
	}
	if got, ok := attrs(t, gotBody)["duration-seconds"].(float64); !ok || int(got) != 900 {
		t.Errorf("duration did not reach the wire: %v", gotBody)
	}
}

// The exchange answers every refusal with one indistinguishable message, so the
// value this error adds is WHERE TO LOOK rather than what went wrong. Asserted
// because the tempting "improvement" is to guess at a cause, which would state
// something the response cannot support.
func TestARefusalPointsAtTheDeploymentRatherThanGuessing(t *testing.T) {
	clearOIDCEnv(t)
	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusUnauthorized)
		_, _ = w.Write([]byte(`{"errors":[{"detail":"The presented token was not accepted","status":"401"}]}`))
	}))
	t.Cleanup(srv.Close)

	_, diags := exchangeForTokenAgainst(t, srv.URL, &terrapodProviderModel{
		OIDCGrant: types.StringValue("release-publisher"),
		OIDCToken: types.StringValue("a.jwt.value"),
	})
	if !diags.HasError() {
		t.Fatal("a refused exchange must be an error")
	}
	e := diags.Errors()[0]
	if !strings.Contains(e.Summary(), "release-publisher") {
		t.Errorf("the error must name the grant: %q", e.Summary())
	}
	if !strings.Contains(e.Detail(), "issuer-declared") {
		t.Errorf("the error must point at what an operator can actually check: %q", e.Detail())
	}
}

// ── Helpers ──────────────────────────────────────────────────────────────────

// clearOIDCEnv isolates each test from the developer's own shell AND from a
// Terrapod run, which exports these. Without it a machine that happens to carry
// one would pass a test that should fail -- the venv-vs-container trap, in
// environment variables.
func clearOIDCEnv(t *testing.T) {
	t.Helper()
	for _, k := range []string{envOIDCGrant, envOIDCToken, envOIDCTokenFile} {
		t.Setenv(k, "")
		_ = os.Unsetenv(k)
	}
}

// exchangeForTokenAgainst drives the REAL exchangeForToken against a fake
// server, with no seam: the SDK builds its base URL as `https://<hostname>`, so
// a TLS test server plus skipTLSVerify reaches it through exactly the path a
// pipeline takes. An injectable base URL would have been a shape the production
// call never uses.
func exchangeForTokenAgainst(t *testing.T, serverURL string, config *terrapodProviderModel) (string, diag.Diagnostics) {
	t.Helper()
	return exchangeForToken(context.Background(), strings.TrimPrefix(serverURL, "https://"), true, config)
}

// attrs reaches into the JSON:API envelope the exchange sends. Written as a
// helper rather than inline so a test asserting on the wire cannot quietly
// start asserting on a flat body that the server would reject.
func attrs(t *testing.T, body map[string]any) map[string]any {
	t.Helper()
	data, ok := body["data"].(map[string]any)
	if !ok {
		t.Fatalf("the request body is not JSON:API shaped: %v", body)
	}
	a, ok := data["attributes"].(map[string]any)
	if !ok {
		t.Fatalf("the request carries no attributes: %v", body)
	}
	return a
}

// ── The precedence rule, driven through Configure ────────────────────────────

// Found by mutation: deleting this refusal left every test green, so the rule
// that decides which of two credentials is used was enforced by nothing.
//
// It has to be driven through Configure rather than tested as a predicate,
// because the refusal IS a property of Configure -- the two values live on
// different parts of the model and nothing below Configure sees both.
func TestBothTokenAndOIDCGrantIsRefused(t *testing.T) {
	clearOIDCEnv(t)
	var resp provider.ConfigureResponse
	New("test")().Configure(context.Background(), provider.ConfigureRequest{
		Config: providerConfig(t, map[string]tftypes.Value{
			"hostname":        tftypes.NewValue(tftypes.String, "tp.example"),
			"token":           tftypes.NewValue(tftypes.String, "a-static-token"),
			"skip_tls_verify": tftypes.NewValue(tftypes.Bool, nil),
			"workspace":       tftypes.NewValue(tftypes.String, nil),
			"oidc_grant":      tftypes.NewValue(tftypes.String, "release-publisher"),
			"oidc_token":      tftypes.NewValue(tftypes.String, "a.jwt.value"),
			"oidc_token_file": tftypes.NewValue(tftypes.String, nil),
			"oidc_duration":   tftypes.NewValue(tftypes.Number, nil),
		}),
	}, &resp)

	if !resp.Diagnostics.HasError() {
		t.Fatal("two explicit credentials must be refused: one of them would silently do nothing")
	}
	e := resp.Diagnostics.Errors()[0]
	if !strings.Contains(e.Summary(), "oidc_grant") || !strings.Contains(e.Summary(), "token") {
		t.Errorf("the refusal must name both: %q", e.Summary())
	}
	// It says how to resolve it in both directions, because which one the
	// practitioner meant is not ours to guess.
	if !strings.Contains(e.Detail(), "Remove") {
		t.Errorf("the refusal must say how to resolve it: %q", e.Detail())
	}
}

// The converse, and the reason the env var is deliberately NOT part of that
// rule: every Terrapod run exports TERRAPOD_TOKEN, so treating its presence as
// a conflict would refuse a perfectly ordinary `oidc_grant` block written
// inside one -- which is exactly where a practitioner would write it.
func TestTheEnvironmentTokenIsNotTreatedAsAConflict(t *testing.T) {
	clearOIDCEnv(t)
	t.Setenv("TERRAPOD_TOKEN", "exported-by-the-run")

	var resp provider.ConfigureResponse
	New("test")().Configure(context.Background(), provider.ConfigureRequest{
		Config: providerConfig(t, map[string]tftypes.Value{
			"hostname":        tftypes.NewValue(tftypes.String, "127.0.0.1:1"),
			"token":           tftypes.NewValue(tftypes.String, nil),
			"skip_tls_verify": tftypes.NewValue(tftypes.Bool, true),
			"workspace":       tftypes.NewValue(tftypes.String, nil),
			"oidc_grant":      tftypes.NewValue(tftypes.String, "release-publisher"),
			"oidc_token":      tftypes.NewValue(tftypes.String, "a.jwt.value"),
			"oidc_token_file": tftypes.NewValue(tftypes.String, nil),
			"oidc_duration":   tftypes.NewValue(tftypes.Number, nil),
		}),
	}, &resp)

	// The exchange itself fails -- there is no server on that port -- and that
	// is the point: it got as far as ATTEMPTING the exchange rather than being
	// refused as a conflict.
	for _, e := range resp.Diagnostics.Errors() {
		if strings.Contains(e.Summary(), "Both `token` and `oidc_grant`") {
			t.Fatalf("an exported TERRAPOD_TOKEN was treated as a conflict: %q", e.Summary())
		}
	}
}

func providerConfig(t *testing.T, attrs map[string]tftypes.Value) tfsdk.Config {
	t.Helper()
	var sresp provider.SchemaResponse
	New("test")().Schema(context.Background(), provider.SchemaRequest{}, &sresp)
	objType, ok := sresp.Schema.Type().TerraformType(context.Background()).(tftypes.Object)
	if !ok {
		t.Fatal("the provider schema's terraform type is not an object")
	}
	return tfsdk.Config{Schema: sresp.Schema, Raw: tftypes.NewValue(objType, attrs)}
}

// Found by mutation: widening `oidcGrantRequested` to accept the environment
// variable left every test green, so the rule that decides WHICH credential
// path a configuration takes was enforced by nothing.
//
// The scenario it protects is ordinary: a pipeline exports TERRAPOD_OIDC_GRANT
// for the steps that federate, and a different step uses a static token. If the
// ambient variable decided, that step would be forced down the exchange path --
// and because it also sets `token`, it would be refused as a conflict it never
// expressed. Setting the ATTRIBUTE is the decision; the variables only fill in
// its details once that decision is made.
func TestAnExportedGrantVariableDoesNotForceTheExchange(t *testing.T) {
	clearOIDCEnv(t)
	t.Setenv(envOIDCGrant, "release-publisher")
	t.Setenv(envOIDCToken, "a.jwt.value")

	var resp provider.ConfigureResponse
	New("test")().Configure(context.Background(), provider.ConfigureRequest{
		Config: providerConfig(t, map[string]tftypes.Value{
			"hostname":        tftypes.NewValue(tftypes.String, "127.0.0.1:1"),
			"token":           tftypes.NewValue(tftypes.String, "a-static-token"),
			"skip_tls_verify": tftypes.NewValue(tftypes.Bool, true),
			"workspace":       tftypes.NewValue(tftypes.String, nil),
			"oidc_grant":      tftypes.NewValue(tftypes.String, nil),
			"oidc_token":      tftypes.NewValue(tftypes.String, nil),
			"oidc_token_file": tftypes.NewValue(tftypes.String, nil),
			"oidc_duration":   tftypes.NewValue(tftypes.Number, nil),
		}),
	}, &resp)

	// No error at all: the static token is used, nothing is exchanged, and the
	// conflict refusal does not fire for a conflict the configuration never
	// expressed. Asserted as "no errors" rather than "not this error", because
	// attempting the exchange against 127.0.0.1:1 would fail too -- and that
	// failure is exactly the symptom this guards against.
	if resp.Diagnostics.HasError() {
		t.Fatalf("an exported %s forced the exchange path: %v", envOIDCGrant, resp.Diagnostics.Errors())
	}
}
